"""Tests for the market-regime / crash-filter module. No network access."""
import json
import math
import os
import sys

import pandas as pd
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), "src"))

from stock_hunter import crash_filters as mr


DAYS = 280


def _path(start, drift, noise=0.0, phase=0.0, days=DAYS):
    values = []
    level = start
    for i in range(days):
        ret = drift + noise * math.sin(i * 0.7 + phase)
        level *= 1.0 + ret
        values.append(level)
    return values


def _frame(calm=True, sectors_identical=True):
    idx = pd.date_range("2025-01-01", periods=DAYS, freq="B")
    cols = {}
    if calm:
        cols["QQQ"] = _path(400, 0.0005, 0.002)
        cols["SPY"] = _path(450, 0.0004, 0.002)
        cols["RSP"] = _path(150, 0.0005, 0.002)
        cols["HYG"] = _path(80, 0.0001, 0.0005)
        cols["^VIX"] = [15.0] * DAYS
        cols["^VIX3M"] = [17.0] * DAYS
        qqq_drift = 0.0005
    else:
        cols["QQQ"] = _path(400, -0.0025, 0.004)
        cols["SPY"] = _path(450, -0.0020, 0.004)
        cols["RSP"] = _path(150, -0.0040, 0.004)
        # Last five sessions get an extra -1%/day to trigger the credit check.
        hyg = _path(80, -0.0010, 0.001)
        for i in range(DAYS - 5, DAYS):
            hyg[i] = hyg[i - 1] * 0.99 if i else hyg[i] * 0.99
        cols["HYG"] = hyg
        cols["^VIX"] = [40.0] * DAYS
        cols["^VIX3M"] = [30.0] * DAYS
        qqq_drift = -0.0025

    for i, ticker in enumerate(mr.SECTOR_ETFS):
        if sectors_identical:
            cols[ticker] = _path(100, qqq_drift, 0.004)
        else:
            cols[ticker] = _path(100, qqq_drift, 0.004, phase=i * 0.9)

    return pd.DataFrame(cols, index=idx)


# ---- metric helpers --------------------------------------------------------

def test_pct_change():
    s = pd.Series([100.0, 101.0, 102.0])
    assert mr._pct_change(s, 1) == pytest.approx(100 * (102 / 101 - 1))


def test_sma_and_realized_vol():
    s = pd.Series([100.0] * 30)
    assert mr._sma(s, 20) == pytest.approx(100.0)
    assert mr._realized_vol(s, 20) == pytest.approx(0.0)


def test_pairwise_corr_identical_series_is_one():
    frame = pd.DataFrame({"a": _path(100, 0.001, 0.002), "b": _path(100, 0.001, 0.002)})
    assert mr._avg_pairwise_corr(frame) == pytest.approx(1.0)


# ---- verdicts --------------------------------------------------------------

def test_calm_market_is_normal():
    result = mr.evaluate_regime(_frame(calm=True))
    assert result["verdict"] == mr.VERDICT_NORMAL
    assert result["risk_off_score"] == 0
    assert result["crash_override"] is False
    assert all(f["available"] for f in result["filters"])


def test_risk_off_market_scores_and_warns():
    result = mr.evaluate_regime(_frame(calm=False))
    assert result["risk_off_score"] >= mr.CAUTION_SCORE
    assert result["verdict"] in (mr.VERDICT_CAUTION, mr.VERDICT_RISK_OFF, mr.VERDICT_CRASH)
    failed = [f["key"] for f in result["filters"] if f["available"] and not f["ok"]]
    assert "vix" in failed and "vix_term" in failed


def test_crash_override_requires_two_checks():
    result = mr.evaluate_regime(_frame(calm=False))
    assert result["crash_checks"] >= 2
    assert result["crash_override"] is True
    assert result["verdict"] == mr.VERDICT_CRASH


def test_missing_data_degrades_filters():
    frame = _frame(calm=True).drop(columns=["^VIX3M", "HYG", "RSP"])
    result = mr.evaluate_regime(frame)
    by_key = {f["key"]: f for f in result["filters"]}
    assert by_key["vix_term"]["available"] is False
    assert by_key["hyg_dma"]["available"] is False
    assert by_key["breadth"]["available"] is False
    # Still enough usable filters (vix, qqq_dma, rv20) to be below the minimum.
    assert result["verdict"] == mr.VERDICT_UNKNOWN


def test_evaluate_regime_requires_qqq():
    with pytest.raises(ValueError):
        mr.evaluate_regime(pd.DataFrame({"SPY": [1.0, 2.0]}))


# ---- reporting -------------------------------------------------------------

def test_report_lists_every_filter():
    result = mr.evaluate_regime(_frame(calm=False))
    text = mr.format_regime_report(result)
    assert "MARKET REGIME" in text
    assert "crash override" in text
    assert result["recommendation"] in text
    for key in ("VIX", "VIX term", "QQQ vs 200dma", "HYG vs 200dma",
                "Breadth 20d", "QQQ RV20"):
        assert key in text
    for key in ("VIX > 35", "VIX/VIX3M > 1.1", "HYG 5d < -2%",
                "Sector corr > 0.75"):
        assert key in text


def test_crash_filters_are_reported_individually():
    calm = mr.evaluate_regime(_frame(calm=True, sectors_identical=False))
    assert len(calm["crash_filters"]) == 4
    assert all(f["available"] for f in calm["crash_filters"])
    assert all(f["hit"] is False for f in calm["crash_filters"])
    assert calm["crash_checks"] == 0

    stressed = mr.evaluate_regime(_frame(calm=False))
    assert stressed["crash_checks"] == sum(1 for f in stressed["crash_filters"] if f["hit"])
    assert {f["key"] for f in stressed["crash_filters"]} == set(stressed["crash_detail"])


def test_compact_report_names_failing_filters():
    result = mr.evaluate_regime(_frame(calm=False))
    text = mr.format_regime_report(result, compact=True)
    assert "filters failing:" in text
    assert "VIX" in text


def test_result_is_json_serialisable():
    payload = mr.evaluate_regime(_frame(calm=True))
    json.dumps(payload, default=str)
    assert payload["risk_off_max"] == 6
