"""Section B: market-wide regime snapshot (architecture notes, Section B).

One row per pipeline run, not one per stock. The goal is *fragility
measurement*, not crash forecasting: these are state variables that say
whether the market is risk-on, neutral, fragile or in stress, plus an
exposure multiplier a position-sizing layer can use. Nothing here claims to
predict the date of a decline.

Data sources, all free and keyless:
  * VIX / VIX3M / VIX9D, ^GSPC, ^TNX, ^IRX -- yfinance (throttled like every
    other yfinance call in the project).
  * HY OAS / IG OAS / 10y-2y curve -- FRED's public CSV endpoint
    (fredgraph.csv?id=...), no API key required.
  * Breadth -- computed from this project's own price_history, so it is a
    large-cap (~$50B+) breadth proxy, not whole-market breadth.

Every external fetch is best-effort: a missing series degrades that one
field to NULL rather than failing the pipeline.
"""
from __future__ import annotations

import json
import os
from datetime import datetime

import requests

from .logger import info, warning
from .yfinance_throttle import throttle_yfinance

try:
    import yfinance as yf
except Exception:  # pragma: no cover - optional dependency
    yf = None


FRED_SERIES = {
    "hy_oas_pct": "BAMLH0A0HYM2",
    "ig_oas_pct": "BAMLC0A0CM",
    "yield_curve_10y2y_pct": "T10Y2Y",
}

REGIME_RISK_ON = "risk_on"
REGIME_NEUTRAL = "neutral"
REGIME_FRAGILE = "fragile"
REGIME_STRESS = "stress"

EXPOSURE_MULTIPLIERS = {
    REGIME_RISK_ON: 1.0,
    REGIME_NEUTRAL: 0.8,
    REGIME_FRAGILE: 0.6,
    REGIME_STRESS: 0.4,
}


def classify_regime(vix, vix3m, hy_oas_pct, breadth_pct, spx_vs_200dma_pct):
    """Pure threshold classifier, kept separate from all network access so it
    can be unit-tested. Any input may be None; missing inputs simply don't
    contribute to the decision.

    Returns (regime, exposure_multiplier, reasons).
    """
    reasons = []

    term_inverted = vix is not None and vix3m is not None and vix >= vix3m

    stress = False
    if vix is not None and vix >= 30:
        stress = True
        reasons.append(f"VIX {vix:.1f} >= 30")
    if term_inverted and vix is not None and vix >= 25:
        stress = True
        reasons.append("VIX term structure inverted with VIX >= 25")
    if hy_oas_pct is not None and hy_oas_pct >= 5.0:
        stress = True
        reasons.append(f"HY OAS {hy_oas_pct:.2f}% >= 5.0%")
    if breadth_pct is not None and breadth_pct < 30:
        stress = True
        reasons.append(f"Breadth {breadth_pct:.0f}% < 30%")
    if spx_vs_200dma_pct is not None and spx_vs_200dma_pct <= -10:
        stress = True
        reasons.append(f"SPX {spx_vs_200dma_pct:.1f}% below its 200-DMA")

    if stress:
        return REGIME_STRESS, EXPOSURE_MULTIPLIERS[REGIME_STRESS], reasons

    fragile = False
    if vix is not None and vix >= 25:
        fragile = True
        reasons.append(f"VIX {vix:.1f} >= 25")
    if term_inverted:
        fragile = True
        reasons.append("VIX term structure inverted")
    if hy_oas_pct is not None and hy_oas_pct >= 4.0:
        fragile = True
        reasons.append(f"HY OAS {hy_oas_pct:.2f}% >= 4.0%")
    if breadth_pct is not None and breadth_pct < 40:
        fragile = True
        reasons.append(f"Breadth {breadth_pct:.0f}% < 40%")
    if spx_vs_200dma_pct is not None and spx_vs_200dma_pct < 0:
        fragile = True
        reasons.append(f"SPX {spx_vs_200dma_pct:.1f}% below its 200-DMA")

    if fragile:
        return REGIME_FRAGILE, EXPOSURE_MULTIPLIERS[REGIME_FRAGILE], reasons

    risk_on = (
        vix is not None and vix < 18
        and not term_inverted
        and (hy_oas_pct is None or hy_oas_pct < 4.0)
        and (breadth_pct is None or breadth_pct >= 60)
        and (spx_vs_200dma_pct is None or spx_vs_200dma_pct >= 0)
    )
    if risk_on:
        reasons.append(f"VIX {vix:.1f} < 18 with supportive credit/breadth")
        return REGIME_RISK_ON, EXPOSURE_MULTIPLIERS[REGIME_RISK_ON], reasons

    reasons.append("No stress thresholds breached")
    return REGIME_NEUTRAL, EXPOSURE_MULTIPLIERS[REGIME_NEUTRAL], reasons


def _yf_close_series(symbol, period="1y"):
    if yf is None:
        return None
    try:
        throttle_yfinance()
        hist = yf.Ticker(symbol).history(period=period)
        if hist is None or hist.empty or "Close" not in hist:
            return None
        close = hist["Close"].dropna()
        return close if not close.empty else None
    except Exception as exc:
        warning(f"market regime: {symbol} fetch failed: {exc}")
        return None


def _fred_latest(series_id):
    """Latest non-missing observation from FRED's public CSV endpoint."""
    try:
        resp = requests.get(
            f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}",
            headers={"User-Agent": "stock-hunter-research/1.0"},
            timeout=20,
        )
        resp.raise_for_status()
        for line in reversed(resp.text.strip().splitlines()[1:]):
            parts = line.split(",")
            if len(parts) >= 2 and parts[1].strip() not in ("", "."):
                return float(parts[1])
    except Exception as exc:
        warning(f"market regime: FRED {series_id} fetch failed: {exc}")
    return None


def _breadth_pct(cursor):
    """Percent of the active stock universe trading above its own 200-day
    moving average. Uses only rows already in price_history."""
    try:
        cursor.execute("""
            WITH ranked AS (
                SELECT ph.ticker, ph.close_price,
                       ROW_NUMBER() OVER (
                           PARTITION BY ph.ticker ORDER BY ph.trade_date DESC, ph.id DESC
                       ) AS rn
                FROM price_history ph
                JOIN universe u ON u.ticker = ph.ticker
                WHERE u.status = 'active' AND u.asset_type = 'Stock'
            )
            SELECT ticker,
                   MAX(CASE WHEN rn = 1 THEN close_price END) AS latest,
                   AVG(close_price) AS sma200,
                   COUNT(*) AS n
            FROM ranked
            WHERE rn <= 200
            GROUP BY ticker
        """)
        rows = cursor.fetchall()
    except Exception as exc:
        warning(f"market regime: breadth query failed: {exc}")
        return None

    above = total = 0
    for _ticker, latest, sma200, n in rows:
        if n is None or n < 200 or latest is None or sma200 in (None, 0):
            continue
        total += 1
        if latest > sma200:
            above += 1
    if total == 0:
        return None
    return round(above / total * 100, 1)


def compute_market_regime(cursor, run_id=None):
    """Collect every Section B input and classify the regime. Never raises:
    individual failures become NULL fields."""
    vix_series = _yf_close_series("^VIX")
    vix3m_series = _yf_close_series("^VIX3M")
    vix9d_series = _yf_close_series("^VIX9D")
    spx_series = _yf_close_series("^GSPC")

    vix = round(float(vix_series.iloc[-1]), 2) if vix_series is not None else None
    vix3m = round(float(vix3m_series.iloc[-1]), 2) if vix3m_series is not None else None
    vix9d = round(float(vix9d_series.iloc[-1]), 2) if vix9d_series is not None else None
    vix_term_slope = round(vix / vix3m, 3) if vix is not None and vix3m else None

    spx_vs_200dma_pct = None
    if spx_series is not None and len(spx_series) >= 200:
        sma200 = float(spx_series.tail(200).mean())
        if sma200:
            spx_vs_200dma_pct = round((float(spx_series.iloc[-1]) - sma200) / sma200 * 100, 2)

    hy_oas_pct = _fred_latest(FRED_SERIES["hy_oas_pct"])
    ig_oas_pct = _fred_latest(FRED_SERIES["ig_oas_pct"])
    curve_10y2y = _fred_latest(FRED_SERIES["yield_curve_10y2y_pct"])
    breadth_pct = _breadth_pct(cursor)

    regime, exposure_multiplier, reasons = classify_regime(
        vix, vix3m, hy_oas_pct, breadth_pct, spx_vs_200dma_pct,
    )

    detail = {
        "reasons": reasons,
        "hy_oas_pct": hy_oas_pct,
        "ig_oas_pct": ig_oas_pct,
        "yield_curve_10y2y_pct": curve_10y2y,
        "breadth_definition": "active stock universe above its own 200-DMA (large-cap proxy)",
        "thresholds": {
            "vix_stress": 30, "vix_fragile": 25, "vix_risk_on": 18,
            "hy_oas_fragile_pct": 4.0, "hy_oas_stress_pct": 5.0,
            "breadth_fragile_pct": 40, "breadth_stress_pct": 30,
        },
    }

    return {
        "as_of_date": datetime.now().strftime("%Y-%m-%d"),
        "run_id": run_id or os.getenv("PIPELINE_RUN_ID") or None,
        "vix": vix,
        "vix3m": vix3m,
        "vix9d": vix9d,
        "vix_term_slope": vix_term_slope,
        "hy_oas_bp": round(hy_oas_pct * 100, 1) if hy_oas_pct is not None else None,
        "ig_oas_bp": round(ig_oas_pct * 100, 1) if ig_oas_pct is not None else None,
        "breadth_pct_above_200dma": breadth_pct,
        "spx_vs_200dma_pct": spx_vs_200dma_pct,
        "yield_curve_10y2y_bp": round(curve_10y2y * 100, 1) if curve_10y2y is not None else None,
        "regime": regime,
        "exposure_multiplier": exposure_multiplier,
        "detail_json": json.dumps(detail),
    }


def store_market_regime(cursor, result):
    cursor.execute("""
        INSERT INTO market_regime (
            as_of_date, run_id, vix, vix3m, vix9d, vix_term_slope,
            hy_oas_bp, ig_oas_bp, breadth_pct_above_200dma, spx_vs_200dma_pct,
            yield_curve_10y2y_bp, regime, exposure_multiplier, detail_json, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
        ON CONFLICT(as_of_date) DO UPDATE SET
            run_id=excluded.run_id,
            vix=excluded.vix,
            vix3m=excluded.vix3m,
            vix9d=excluded.vix9d,
            vix_term_slope=excluded.vix_term_slope,
            hy_oas_bp=excluded.hy_oas_bp,
            ig_oas_bp=excluded.ig_oas_bp,
            breadth_pct_above_200dma=excluded.breadth_pct_above_200dma,
            spx_vs_200dma_pct=excluded.spx_vs_200dma_pct,
            yield_curve_10y2y_bp=excluded.yield_curve_10y2y_bp,
            regime=excluded.regime,
            exposure_multiplier=excluded.exposure_multiplier,
            detail_json=excluded.detail_json,
            updated_at=datetime('now')
    """, (
        result["as_of_date"], result["run_id"], result["vix"], result["vix3m"],
        result["vix9d"], result["vix_term_slope"], result["hy_oas_bp"],
        result["ig_oas_bp"], result["breadth_pct_above_200dma"],
        result["spx_vs_200dma_pct"], result["yield_curve_10y2y_bp"],
        result["regime"], result["exposure_multiplier"], result["detail_json"],
    ))
    info(
        f"Market regime: {result['regime']} "
        f"(exposure x{result['exposure_multiplier']}, VIX={result['vix']}, "
        f"HY OAS={result['hy_oas_bp']}bp, breadth={result['breadth_pct_above_200dma']}%)"
    )
