"""Live crash filters for the dip scanner: is now a sane moment to sell puts?

This is the scanner-facing counterpart to ``market_regime`` (Section B), not a
replacement. ``market_regime`` classifies and persists the pipeline's macro
state from FRED credit spreads + stored breadth, and returns an exposure
multiplier. This module is narrower and live-only: it answers one question for
one decision --

    "Are the crash filters passing right now, so selling a 7DTE put spread is
    a dip trade rather than a knife-catch?"

The dip scanner's edge is short-volatility mean reversion. It is fine in
normal and even in "caution" tape, but it is exactly wrong during a liquidity
crash: the 5-session dip signal fires repeatedly, spreads gap, and the
occasional max loss becomes a cluster of max losses. Nothing here predicts
crashes. It reads observable end-of-day filters and reports stress.

Two layers, deliberately separate:

1. Risk-off score (0-6). Slow regime: VIX level, VIX term structure, QQQ and
   HYG versus their 200-day averages, 20-day breadth, 20-day realized vol.
   A high score means "shrink", not "the crash has started".
2. Crash override (0-4). Acute regime: VIX > 35, VIX/VIX3M > 1.1, HYG down
   more than 2% over five sessions, average pairwise sector correlation
   above 0.75. Two or more true = crash conditions.

The output is advisory. It never blocks a signal by itself; the caller decides
whether to gate new risk. Back-of-envelope history (2007-2026): the crash
override first fired 2020-02-27 (six sessions into the COVID selloff) and on
Lehman day 2008, and almost never in the 2022 grind -- which is the intended
behaviour, because 2022 was a slow bear, not a liquidity crash.

Usage:
    PYTHONPATH=src python -m stock_hunter.crash_filters
    PYTHONPATH=src python -m stock_hunter.crash_filters --json
    PYTHONPATH=src python -m stock_hunter.dip_scanner --regime
"""
from __future__ import annotations

import argparse
import json
import math

import numpy as np
import pandas as pd

from .yfinance_throttle import throttle_yfinance

try:
    import yfinance as yf
except Exception:  # pragma: no cover - yfinance is an optional dependency
    yf = None

TRADING_DAYS_PER_YEAR = 252

# ---- thresholds ------------------------------------------------------------
VIX_ELEVATED = 25.0
VIX_CRASH = 35.0
TERM_INVERTED = 1.0
TERM_CRASH = 1.1
DMA_WINDOW = 200
BREADTH_LOOKBACK = 20
BREADTH_STRESS_PCT = -3.0
RV_LOOKBACK = 20
RV_STRESS_PCT = 30.0
HYG_CRASH_LOOKBACK = 5
HYG_CRASH_PCT = -2.0
CORRELATION_LOOKBACK = 20
CORRELATION_CRASH = 0.75

SECTOR_ETFS = [
    "XLK", "XLF", "XLE", "XLV", "XLI",
    "XLP", "XLY", "XLU", "XLB", "XLRE",
]
REGIME_TICKERS = ["QQQ", "SPY", "RSP", "HYG", "^VIX", "^VIX3M"] + SECTOR_ETFS

# Score at which the report moves from "normal" to "shrink" and "stop".
CAUTION_SCORE = 3
RISK_OFF_SCORE = 5
# Fewer than this many usable filters and the verdict is not trustworthy.
MIN_USABLE_FILTERS = 4

VERDICT_NORMAL = "NORMAL"
VERDICT_CAUTION = "CAUTION"
VERDICT_RISK_OFF = "RISK-OFF"
VERDICT_CRASH = "CRASH"
VERDICT_UNKNOWN = "UNKNOWN"

RECOMMENDATIONS = {
    VERDICT_NORMAL: "full size; normal rules",
    VERDICT_CAUTION: "half size; NEW signals only; cap concurrent positions",
    VERDICT_RISK_OFF: "no new put spreads; manage existing positions",
    VERDICT_CRASH: "no new risk; defined-risk hedges only",
    VERDICT_UNKNOWN: "regime data incomplete; treat as CAUTION (half size)",
}


# ---------------------------------------------------------------------------
# Metric helpers (kept Series-agnostic so tests can feed plain values)
# ---------------------------------------------------------------------------
def _pct_change(series, periods):
    if series is None or len(series) <= periods:
        return None
    start = float(series.iloc[-1 - periods])
    end = float(series.iloc[-1])
    if start <= 0:
        return None
    return (end / start - 1.0) * 100.0


def _sma(series, window):
    if series is None or len(series) < window:
        return None
    return float(series.iloc[-window:].mean())


def _realized_vol(series, window=RV_LOOKBACK):
    if series is None or len(series) < window + 1:
        return None
    rets = series.pct_change().dropna().iloc[-window:]
    if len(rets) < window:
        return None
    return float(rets.std(ddof=1) * math.sqrt(TRADING_DAYS_PER_YEAR) * 100.0)


def _avg_pairwise_corr(frame, window=CORRELATION_LOOKBACK):
    if frame is None or frame.shape[1] < 2 or len(frame) < window + 1:
        return None
    rets = frame.pct_change().dropna(how="all").iloc[-window:]
    if len(rets) < window:
        return None
    corr = rets.corr()
    n = corr.shape[0]
    pairs = [corr.iloc[i, j] for i in range(n) for j in range(i + 1, n)]
    pairs = [p for p in pairs if pd.notna(p)]
    if not pairs:
        return None
    return float(np.mean(pairs))


def _filter(key, label, value, rule, ok, display):
    return {
        "key": key,
        "label": label,
        "value": round(value, 3) if value is not None else None,
        "rule": rule,
        "ok": bool(ok) if ok is not None else None,
        "available": ok is not None,
        "display": display,
    }


# ---------------------------------------------------------------------------
# Core evaluation (pure: no network)
# ---------------------------------------------------------------------------
def evaluate_regime(closes: pd.DataFrame, as_of: str | None = None) -> dict:
    """Evaluate the crash filters from a DataFrame of adjusted daily closes.

    Expected columns: QQQ, SPY, RSP, HYG, ^VIX, ^VIX3M, plus optional sector
    ETFs for the correlation check. Missing columns degrade individual
    filters to "n/a" rather than failing the whole report.
    """
    if closes is None or closes.empty:
        raise ValueError("no closes supplied")
    if "QQQ" not in closes.columns:
        raise ValueError("QQQ column is required")

    df = closes.ffill()
    df = df[df["QQQ"].notna()]
    if df.empty:
        raise ValueError("no usable QQQ closes")

    filters = []
    metrics = {}

    # 1. VIX level
    vix = df["^VIX"] if "^VIX" in df.columns else None
    vix_last = float(vix.dropna().iloc[-1]) if vix is not None and vix.notna().any() else None
    metrics["vix"] = vix_last
    filters.append(_filter(
        "vix", "VIX", vix_last, "stress if > 25",
        None if vix_last is None else vix_last <= VIX_ELEVATED,
        f"{vix_last:.1f}" if vix_last is not None else "n/a",
    ))

    # 2. VIX term structure
    vix3m = df["^VIX3M"] if "^VIX3M" in df.columns else None
    vix3m_last = float(vix3m.dropna().iloc[-1]) if vix3m is not None and vix3m.notna().any() else None
    term = (vix_last / vix3m_last) if (vix_last is not None and vix3m_last) else None
    metrics["vix_term"] = term
    filters.append(_filter(
        "vix_term", "VIX term", term, "stress if > 1.00 (inverted)",
        None if term is None else term <= TERM_INVERTED,
        f"{term:.2f}" if term is not None else "n/a",
    ))

    # 3/4. Price versus 200-day average
    for key, ticker, label in (
        ("qqq_dma", "QQQ", "QQQ vs 200dma"),
        ("hyg_dma", "HYG", "HYG vs 200dma"),
    ):
        series = df[ticker].dropna() if ticker in df.columns else None
        sma = _sma(series, DMA_WINDOW)
        pct = None
        if sma and sma > 0:
            pct = (float(series.iloc[-1]) / sma - 1.0) * 100.0
        metrics[key] = pct
        filters.append(_filter(
            key, label, pct, "stress if below 200dma",
            None if pct is None else pct >= 0.0,
            f"{pct:+.1f}%" if pct is not None else "n/a",
        ))

    # 5. Breadth: equal-weight versus cap-weight over the last 20 sessions
    breadth = None
    if "RSP" in df.columns and "SPY" in df.columns:
        ratio = (df["RSP"] / df["SPY"]).dropna()
        breadth = _pct_change(ratio, BREADTH_LOOKBACK)
    metrics["breadth_20d_pct"] = breadth
    filters.append(_filter(
        "breadth", "Breadth 20d", breadth, "stress if < -3%",
        None if breadth is None else breadth > BREADTH_STRESS_PCT,
        f"{breadth:+.1f}%" if breadth is not None else "n/a",
    ))

    # 6. Realized volatility
    rv = _realized_vol(df["QQQ"].dropna())
    metrics["qqq_rv20_pct"] = rv
    filters.append(_filter(
        "rv20", "QQQ RV20", rv, "stress if > 30%",
        None if rv is None else rv <= RV_STRESS_PCT,
        f"{rv:.0f}%" if rv is not None else "n/a",
    ))

    # Crash-override inputs (separate from the score)
    hyg5 = None
    if "HYG" in df.columns:
        hyg5 = _pct_change(df["HYG"].dropna(), HYG_CRASH_LOOKBACK)
    metrics["hyg_5d_pct"] = hyg5

    sectors = [c for c in SECTOR_ETFS if c in df.columns]
    corr = _avg_pairwise_corr(df[sectors]) if sectors else None
    metrics["avg_sector_corr"] = corr

    crash_specs = [
        ("vix>35", "VIX > 35", vix_last, "crash if > 35",
         vix_last is not None and vix_last > VIX_CRASH,
         f"{vix_last:.1f}" if vix_last is not None else "n/a"),
        ("term>1.1", "VIX/VIX3M > 1.1", term, "crash if > 1.10",
         term is not None and term > TERM_CRASH,
         f"{term:.2f}" if term is not None else "n/a"),
        ("hyg5<-2%", "HYG 5d < -2%", hyg5, "crash if < -2%",
         hyg5 is not None and hyg5 < HYG_CRASH_PCT,
         f"{hyg5:+.1f}%" if hyg5 is not None else "n/a"),
        ("corr>0.75", "Sector corr > 0.75", corr, "crash if > 0.75",
         corr is not None and corr > CORRELATION_CRASH,
         f"{corr:.2f}" if corr is not None else "n/a"),
    ]
    crash_filters = [
        {
            "key": key,
            "label": label,
            "value": round(value, 3) if value is not None else None,
            "rule": rule,
            "hit": bool(hit),
            "available": value is not None,
            "display": display,
        }
        for key, label, value, rule, hit, display in crash_specs
    ]
    crash_count = sum(1 for f in crash_filters if f["hit"])
    crash_override = crash_count >= 2

    usable = [f for f in filters if f["available"]]
    score = sum(1 for f in usable if f["ok"] is False)
    max_score = len(usable)

    if len(usable) < MIN_USABLE_FILTERS:
        verdict = VERDICT_UNKNOWN
    elif crash_override:
        verdict = VERDICT_CRASH
    elif score >= RISK_OFF_SCORE:
        verdict = VERDICT_RISK_OFF
    elif score >= CAUTION_SCORE:
        verdict = VERDICT_CAUTION
    else:
        verdict = VERDICT_NORMAL

    return {
        "as_of": as_of or df.index[-1].date().isoformat(),
        "verdict": verdict,
        "recommendation": RECOMMENDATIONS[verdict],
        "risk_off_score": score,
        "risk_off_max": max_score,
        "crash_override": crash_override,
        "crash_checks": crash_count,
        "crash_detail": {f["key"]: f["hit"] for f in crash_filters},
        "crash_filters": crash_filters,
        "filters": filters,
        "metrics": metrics,
    }


# ---------------------------------------------------------------------------
# Data fetch
# ---------------------------------------------------------------------------
def fetch_regime(period="2y") -> dict:
    """One bulk yfinance pull, then evaluate. Raises if data is unavailable."""
    if yf is None:
        raise RuntimeError("yfinance unavailable")
    throttle_yfinance()
    raw = yf.download(
        REGIME_TICKERS,
        period=period,
        auto_adjust=True,
        progress=False,
        group_by="column",
        threads=False,
    )
    if raw is None or raw.empty:
        raise RuntimeError("no regime price history returned")

    if isinstance(raw.columns, pd.MultiIndex):
        if "Close" in raw.columns.get_level_values(0):
            closes = raw["Close"]
        else:
            closes = raw.xs("Close", axis=1, level=1)
    else:
        closes = raw[["Close"]]

    closes = closes.dropna(how="all")
    if closes.empty:
        raise RuntimeError("no usable regime closes returned")
    return evaluate_regime(closes)


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------
def format_regime_report(regime: dict, compact: bool = False) -> str:
    """Human-readable block, e.g. for the dip scanner header."""
    head = (f"MARKET REGIME: {regime['verdict']}  "
            f"({regime['risk_off_score']}/{regime['risk_off_max']} risk-off, "
            f"crash override: {'YES' if regime['crash_override'] else 'no'})  "
            f"as of {regime['as_of']}")

    if compact:
        failed = [f["label"] for f in regime["filters"] if f["available"] and not f["ok"]]
        stress = ", ".join(failed) if failed else "none"
        return (f"{head}\n"
                f"  filters failing: {stress}\n"
                f"  -> {regime['recommendation']}")

    lines = [head]
    for f in regime["filters"]:
        if not f["available"]:
            mark = "n/a "
        elif f["ok"]:
            mark = "PASS"
        else:
            mark = "FAIL"
        lines.append(f"  [{mark}] {f['label']:<14} {f['display']:>8}   ({f['rule']})")

    lines.append("  crash override (need 2 of 4):")
    crash_filters = regime.get("crash_filters")
    if crash_filters:
        for f in crash_filters:
            if not f["available"]:
                mark = "n/a "
            elif f["hit"]:
                mark = "HIT "
            else:
                mark = "ok  "
            lines.append(f"  [{mark}] {f['label']:<18} {f['display']:>8}   ({f['rule']})")
    else:
        detail = ", ".join(k for k, v in regime.get("crash_detail", {}).items() if v)
        lines.append(f"    {regime['crash_checks']}/4" + (f" ({detail})" if detail else ""))
    lines.append(f"  -> crash override: {'YES' if regime['crash_override'] else 'no'} "
                 f"({regime['crash_checks']}/4)")

    lines.append(f"  -> {regime['recommendation']}")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Crash-filter / market-regime check for short-premium scanning."
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON")
    parser.add_argument("--period", default="2y", help="yfinance history window (default 2y)")
    args = parser.parse_args(argv)

    try:
        regime = fetch_regime(period=args.period)
    except Exception as exc:
        print(f"market regime unavailable: {exc}")
        return 1

    if args.json:
        print(json.dumps(regime, indent=2, default=str))
    else:
        print(format_regime_report(regime))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
