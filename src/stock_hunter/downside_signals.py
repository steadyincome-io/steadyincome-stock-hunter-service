"""Section C: per-stock downside triggers (architecture notes, Section C).

Direction-free risk features, not a forecast. A high score means the stock is
*structurally fragile right now* (broken trend, negative estimate revisions,
crowded short base, insider selling, an upcoming catalyst) -- it does NOT
mean "will fall". Use it to size down, avoid adding, or trigger a review.

Data:
  * Technicals / relative strength / volume -- computed from the project's own
    price_history. No network calls, works for the whole universe.
  * Short interest -- from the same yfinance `stock.info` dict the pipeline
    already fetches for PE/dividend yield (zero extra requests).
  * Insider selling cluster -- from insider_trades.
  * Estimate revisions -- yfinance `eps_trend` / `eps_revisions`, two extra
    per-ticker requests, so they only run when the next earnings date is
    inside DOWNSIDE_EARNINGS_LOOKAHEAD_DAYS (default 30) and revisions are
    enabled via DOWNSIDE_ENABLE_REVISIONS (default on); always best-effort.
  * Pre-earnings run-up -- price_history, same earnings-window gate.

Implied move / IV skew are deliberately left NULL here: they need per-ticker
Alpaca option-chain calls and belong in an event-driven earnings workflow,
not a 285-ticker weekly loop. The columns exist so that workflow can fill
them without another migration.
"""
from __future__ import annotations

import json
import os
import statistics
from datetime import datetime, timezone

from .logger import warning
from .yfinance_throttle import throttle_yfinance

try:
    import yfinance as yf
except Exception:  # pragma: no cover
    yf = None

from .distress_analytics import compute_insider_sell_cluster


COMPONENT_WEIGHTS = {
    "trend": 15,
    "relative_strength": 15,
    "near_low": 10,
    "volume": 10,
    "short": 10,
    "revisions": 15,
    "analyst_cuts": 10,
    "runup": 10,
    "insider": 5,
}

_BENCHMARK_CACHE = {"fetched": False, "value": None}


def _env_flag(name, default=True):
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


def _clamp(value, lo=0, hi=100):
    return max(lo, min(hi, value))


def _linear(value, low, high, invert=True):
    """Map value from [low, high] to [0, 100] (or [100, 0] when inverted).
    Values outside the range clamp."""
    if value is None or low == high:
        return None
    pct = (value - low) / (high - low) * 100
    if invert:
        pct = 100 - pct
    return _clamp(pct)


def _pct_change(latest, earlier):
    try:
        if latest is None or earlier in (None, 0):
            return None
        return (float(latest) - float(earlier)) / abs(float(earlier)) * 100
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def risk_tier(score):
    if score is None:
        return None
    if score < 25:
        return "Low"
    if score < 45:
        return "Moderate"
    if score < 65:
        return "High"
    return "Severe"


def _price_stats(cursor, ticker):
    """Technicals from price_history. Returns {} when there is not enough
    history to say anything meaningful (fewer than 20 closes)."""
    try:
        cursor.execute("""
            SELECT trade_date, close_price, volume
            FROM price_history
            WHERE ticker = ?
            ORDER BY trade_date ASC, id ASC
        """, (ticker,))
        rows = cursor.fetchall()
    except Exception:
        return {}

    rows = rows[-260:]
    closes = [float(r[1]) for r in rows if r[1] is not None]
    volumes = [r[2] for r in rows]
    if len(closes) < 20:
        return {}

    latest = closes[-1]
    stats = {
        "latest_close": latest,
        "_closes": closes,
        "pct_from_200dma": None,
        "below_200dma": None,
        "return_3m_pct": _pct_change(latest, closes[-64]) if len(closes) >= 64 else None,
        "near_52w_low": None,
        "realized_vol_ratio": None,
        "down_volume_ratio": None,
    }

    if len(closes) >= 200:
        sma200 = sum(closes[-200:]) / 200
        if sma200:
            stats["pct_from_200dma"] = round((latest - sma200) / sma200 * 100, 2)
            stats["below_200dma"] = 1 if latest < sma200 else 0

    window = closes[-252:]
    low = min(window)
    if low:
        distance_from_low = (latest - low) / low * 100
        stats["near_52w_low"] = 1 if distance_from_low <= 10 else 0
        stats["distance_from_52w_low_pct"] = round(distance_from_low, 2)

    returns = []
    for prev, cur in zip(closes, closes[1:]):
        if prev:
            returns.append((cur - prev) / prev)

    if len(returns) >= 60:
        vol20 = statistics.pstdev(returns[-20:])
        vol60 = statistics.pstdev(returns[-60:])
        if vol60 > 0:
            stats["realized_vol_ratio"] = round(vol20 / vol60, 2)

    # Average volume on down days vs up days over the last 20 sessions.
    down_vols, up_vols = [], []
    tail = rows[-21:]
    for prev_row, row in zip(tail, tail[1:]):
        if prev_row[1] is None or row[1] is None or row[2] is None:
            continue
        change = float(row[1]) - float(prev_row[1])
        if change < 0:
            down_vols.append(float(row[2]))
        elif change > 0:
            up_vols.append(float(row[2]))
    if down_vols and up_vols:
        down_avg = sum(down_vols) / len(down_vols)
        up_avg = sum(up_vols) / len(up_vols)
        if up_avg > 0:
            stats["down_volume_ratio"] = round(down_avg / up_avg, 2)

    return stats


def get_benchmark_3m_return():
    """^GSPC 3-month price return, fetched at most once per process."""
    if _BENCHMARK_CACHE["fetched"]:
        return _BENCHMARK_CACHE["value"]
    _BENCHMARK_CACHE["fetched"] = True
    if yf is None:
        return None
    try:
        throttle_yfinance()
        hist = yf.Ticker("^GSPC").history(period="1y")
        closes = hist["Close"].dropna() if hist is not None and not hist.empty else None
        if closes is not None and len(closes) >= 64:
            _BENCHMARK_CACHE["value"] = round(
                (float(closes.iloc[-1]) - float(closes.iloc[-64])) / float(closes.iloc[-64]) * 100, 2
            )
    except Exception as exc:
        warning(f"downside signals: benchmark ^GSPC fetch failed: {exc}")
    return _BENCHMARK_CACHE["value"]


def _frame_value(frame, row_keys, col_keys):
    """Read one cell from a yfinance DataFrame-or-dict, tolerating the label
    changes between yfinance releases. Returns None on any shape mismatch."""
    if frame is None:
        return None
    try:
        index = list(frame.index) if hasattr(frame, "index") else list(frame.keys())
        cols = None
        if hasattr(frame, "columns"):
            cols = list(frame.columns)
        for row in row_keys:
            if row not in index:
                continue
            try:
                sub = frame.loc[row]
            except Exception:
                continue
            if cols is None or hasattr(sub, "get"):
                for col in col_keys:
                    try:
                        value = sub.get(col) if hasattr(sub, "get") else sub[col]
                    except Exception:
                        continue
                    if value is not None:
                        try:
                            return float(value)
                        except (TypeError, ValueError):
                            continue
        return None
    except Exception:
        return None


def _fetch_revisions(yf_stock):
    """Best-effort estimate-revision snapshot. Returns {} when unavailable."""
    if yf_stock is None or yf is None:
        return {}
    try:
        throttle_yfinance()
        trend = getattr(yf_stock, "eps_trend", None)
        revisions = getattr(yf_stock, "eps_revisions", None)
    except Exception as exc:
        warning(f"downside signals: revision fetch failed: {exc}")
        return {}

    rows = ["0y", "Current Year", "+1y"]
    result = {}

    current = _frame_value(trend, rows, ["current"])
    ago30 = _frame_value(trend, rows, ["30daysAgo"])
    ago90 = _frame_value(trend, rows, ["90daysAgo"])
    if current is not None and ago30 not in (None, 0):
        result["eps_revision_30d_pct"] = round((current - ago30) / abs(ago30) * 100, 2)
    if current is not None and ago90 not in (None, 0):
        result["eps_revision_90d_pct"] = round((current - ago90) / abs(ago90) * 100, 2)

    up30 = _frame_value(revisions, rows, ["upLast30days"])
    down30 = _frame_value(revisions, rows, ["downLast30days"])
    if up30 is not None:
        result["analyst_up_count"] = int(up30)
    if down30 is not None:
        result["analyst_cut_count"] = int(down30)

    return {k: v for k, v in result.items()}


def _next_earnings_date(stock_info):
    info = stock_info or {}
    for key in ("earningsTimestamp", "earningsTimestampStart", "earningsDate"):
        raw = info.get(key)
        if raw is None:
            continue
        try:
            if isinstance(raw, (list, tuple)):
                raw = raw[0] if raw else None
            if raw is None:
                continue
            ts = float(raw)
            # yfinance sometimes returns milliseconds.
            if ts > 10_000_000_000:
                ts /= 1000.0
            return datetime.fromtimestamp(ts, tz=timezone.utc).date()
        except (TypeError, ValueError, OSError):
            continue
    return None


def _preearnings_runup(stats, days_until_earnings):
    """21-trading-day price change into the next print. Only meaningful while
    earnings are inside the configured lookahead window."""
    if days_until_earnings is None or days_until_earnings < 0:
        return None
    # 21-trading-day price change is the standard short pre-earnings run-up
    # window; use closes already loaded by _price_stats.
    closes = stats.get("_closes") or []
    if len(closes) < 22 or not closes[-22]:
        return None
    return round((closes[-1] - closes[-22]) / closes[-22] * 100, 2)


def _score(stats, revisions, short_pct, short_ratio, runup, insider_cluster):
    components = {}
    available_weight = 0

    def add(name, value):
        nonlocal available_weight
        if value is None:
            return
        components[name] = round(_clamp(value), 1)
        available_weight += COMPONENT_WEIGHTS[name]

    # Trend: below the 200-DMA is the primary breakdown flag; a stock that is
    # above but only just above still gets partial risk (60 at the line,
    # tapering to 0 once it is 15% above).
    if stats.get("below_200dma") is not None:
        if stats["below_200dma"] == 1:
            add("trend", 100)
        else:
            pct_above = stats.get("pct_from_200dma")
            if pct_above is not None:
                add("trend", _clamp(60 * (1 - _clamp(pct_above, 0, 15) / 15)))

    rel = stats.get("return_3m_pct")
    benchmark = stats.get("_benchmark_3m_return")
    if rel is not None and benchmark is not None:
        excess = rel - benchmark
        # -20% excess -> 100 risk, +20% excess -> 0 risk
        add("relative_strength", _linear(excess, -20, 20, invert=True))

    if stats.get("near_52w_low") is not None:
        if stats["near_52w_low"] == 1:
            add("near_low", 100)
        else:
            distance = stats.get("distance_from_52w_low_pct")
            if distance is not None:
                # Just outside the 10% "near low" band is still fragile; 40%+
                # above the low carries no near-low penalty.
                add("near_low", _linear(distance, 10, 40, invert=True))

    if stats.get("down_volume_ratio") is not None:
        add("volume", _linear(stats["down_volume_ratio"], 1.0, 2.0, invert=False))

    if short_pct is not None:
        # Values are percent of float (13.54 means 13.54%).
        add("short", _linear(short_pct, 2, 20, invert=False))
    elif short_ratio is not None:
        add("short", _linear(short_ratio, 1, 10, invert=False))

    if revisions.get("eps_revision_90d_pct") is not None:
        # -10% revision -> 100 risk, +10% -> 0 risk.
        add("revisions", _linear(revisions["eps_revision_90d_pct"], -10, 10, invert=True))
    elif revisions.get("eps_revision_30d_pct") is not None:
        add("revisions", _linear(revisions["eps_revision_30d_pct"], -5, 5, invert=True))

    if revisions.get("analyst_cut_count") is not None:
        add("analyst_cuts", _linear(revisions["analyst_cut_count"], 0, 5, invert=False))

    if runup is not None:
        # A large run-up into the print is asymmetric downside if it disappoints.
        add("runup", _linear(runup, 0, 20, invert=False))

    if insider_cluster is not None:
        add("insider", 100 if insider_cluster == 1 else 0)

    if not components:
        return None, None, None, {}

    total_weight = sum(COMPONENT_WEIGHTS[name] for name in components)
    score = sum(COMPONENT_WEIGHTS[name] * value for name, value in components.items()) / total_weight
    coverage = round(total_weight / sum(COMPONENT_WEIGHTS.values()) * 100, 1)
    return int(round(score)), risk_tier(score), coverage, components


def compute_downside_signals(cursor, ticker, stock_info=None, yf_stock=None,
                             benchmark_3m_return=None, include_revisions=None):
    """Compute and return one Section C row. Never raises for missing data."""
    stats = _price_stats(cursor, ticker)
    stats["_stock_info"] = stock_info or {}
    stats["_benchmark_3m_return"] = (
        benchmark_3m_return if benchmark_3m_return is not None
        else get_benchmark_3m_return()
    )

    info = stock_info or {}
    short_pct_raw = info.get("shortPercentOfFloat")
    short_pct = round(float(short_pct_raw) * 100, 2) if short_pct_raw is not None else None
    short_ratio = info.get("shortRatio")
    try:
        short_ratio = round(float(short_ratio), 2) if short_ratio is not None else None
    except (TypeError, ValueError):
        short_ratio = None

    try:
        lookahead = int(os.getenv("DOWNSIDE_EARNINGS_LOOKAHEAD_DAYS", "30"))
    except ValueError:
        lookahead = 30

    earnings_date = _next_earnings_date(info)
    days_until_earnings = (
        (earnings_date - datetime.now(timezone.utc).date()).days
        if earnings_date is not None else None
    )
    in_earnings_window = (
        days_until_earnings is not None and 0 <= days_until_earnings <= lookahead
    )
    runup = _preearnings_runup(stats, days_until_earnings) if in_earnings_window else None

    # Estimate revisions are the expensive tier of Section C (two extra
    # yfinance calls per ticker), so unlike the technicals they only run for
    # tickers already inside the earnings window.
    if include_revisions is None:
        include_revisions = _env_flag("DOWNSIDE_ENABLE_REVISIONS", True) and in_earnings_window
    revisions = _fetch_revisions(yf_stock) if include_revisions else {}

    insider_cluster = compute_insider_sell_cluster(cursor, ticker)

    score, tier, coverage, components = _score(
        stats, revisions, short_pct, short_ratio, runup, insider_cluster,
    )

    detail = {
        "components": components,
        "component_weights": COMPONENT_WEIGHTS,
        "days_until_earnings": days_until_earnings,
        "in_earnings_window": in_earnings_window,
        "revisions_fetched": bool(revisions),
        "notes": [
            "Score is structural fragility, not a price forecast.",
            "Technicals/breadth use close+volume from price_history.",
            "Estimate revisions only run for tickers inside the earnings window.",
            "Implied move / IV skew are populated by the earnings workflow, not here.",
        ],
    }

    return {
        "ticker": ticker,
        "below_200dma": stats.get("below_200dma"),
        "pct_from_200dma": stats.get("pct_from_200dma"),
        "rel_strength_3m_pct": (
            round(stats["return_3m_pct"] - stats["_benchmark_3m_return"], 2)
            if stats.get("return_3m_pct") is not None and stats.get("_benchmark_3m_return") is not None
            else None
        ),
        "near_52w_low": stats.get("near_52w_low"),
        "realized_vol_ratio": stats.get("realized_vol_ratio"),
        "down_volume_ratio": stats.get("down_volume_ratio"),
        "short_pct_float": short_pct,
        "short_ratio_days": short_ratio,
        "eps_revision_30d_pct": revisions.get("eps_revision_30d_pct"),
        "eps_revision_90d_pct": revisions.get("eps_revision_90d_pct"),
        "analyst_cut_count": revisions.get("analyst_cut_count"),
        "analyst_up_count": revisions.get("analyst_up_count"),
        "pre_earnings_runup_pct": runup,
        "implied_move_pct": None,
        "implied_move_vs_hist_ratio": None,
        "insider_sell_cluster": insider_cluster,
        "downside_risk_score": score,
        "risk_tier": tier,
        "coverage_pct": coverage,
        "detail_json": json.dumps(detail),
    }


def store_downside_signals(cursor, result):
    cursor.execute("""
        INSERT INTO downside_signals (
            ticker, below_200dma, pct_from_200dma, rel_strength_3m_pct,
            near_52w_low, realized_vol_ratio, down_volume_ratio,
            short_pct_float, short_ratio_days, eps_revision_30d_pct,
            eps_revision_90d_pct, analyst_cut_count, analyst_up_count,
            pre_earnings_runup_pct, implied_move_pct,
            implied_move_vs_hist_ratio, insider_sell_cluster,
            downside_risk_score, risk_tier, coverage_pct, detail_json, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
        ON CONFLICT(ticker) DO UPDATE SET
            below_200dma=excluded.below_200dma,
            pct_from_200dma=excluded.pct_from_200dma,
            rel_strength_3m_pct=excluded.rel_strength_3m_pct,
            near_52w_low=excluded.near_52w_low,
            realized_vol_ratio=excluded.realized_vol_ratio,
            down_volume_ratio=excluded.down_volume_ratio,
            short_pct_float=excluded.short_pct_float,
            short_ratio_days=excluded.short_ratio_days,
            eps_revision_30d_pct=excluded.eps_revision_30d_pct,
            eps_revision_90d_pct=excluded.eps_revision_90d_pct,
            analyst_cut_count=excluded.analyst_cut_count,
            analyst_up_count=excluded.analyst_up_count,
            pre_earnings_runup_pct=excluded.pre_earnings_runup_pct,
            implied_move_pct=excluded.implied_move_pct,
            implied_move_vs_hist_ratio=excluded.implied_move_vs_hist_ratio,
            insider_sell_cluster=excluded.insider_sell_cluster,
            downside_risk_score=excluded.downside_risk_score,
            risk_tier=excluded.risk_tier,
            coverage_pct=excluded.coverage_pct,
            detail_json=excluded.detail_json,
            updated_at=datetime('now')
    """, (
        result["ticker"], result["below_200dma"], result["pct_from_200dma"],
        result["rel_strength_3m_pct"], result["near_52w_low"],
        result["realized_vol_ratio"], result["down_volume_ratio"],
        result["short_pct_float"], result["short_ratio_days"],
        result["eps_revision_30d_pct"], result["eps_revision_90d_pct"],
        result["analyst_cut_count"], result["analyst_up_count"],
        result["pre_earnings_runup_pct"], result["implied_move_pct"],
        result["implied_move_vs_hist_ratio"], result["insider_sell_cluster"],
        result["downside_risk_score"], result["risk_tier"],
        result["coverage_pct"], result["detail_json"],
    ))
