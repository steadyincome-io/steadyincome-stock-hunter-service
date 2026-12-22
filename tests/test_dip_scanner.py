"""Tests for the daily dip scanner. No network access: yfinance and the
option-chain layer are monkeypatched where needed."""
import json
import math
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), "src"))

from stock_hunter import dip_scanner as ds


# ---- signal detection ------------------------------------------------------

def test_evaluate_dip_flags_five_percent_drop():
    closes = [100.0, 100.0, 100.0, 100.0, 100.0, 95.0]
    result = ds.evaluate_dip(closes)
    assert result["is_signal"] is True
    assert result["is_new_signal"] is True
    assert result["streak_days"] == 1
    assert result["ret5_pct"] == pytest.approx(-5.0)
    assert len(result["daily_path_pct"]) == 5


def test_evaluate_dip_ignores_three_percent_drop():
    closes = [100.0, 100.0, 100.0, 100.0, 100.0, 97.0]
    result = ds.evaluate_dip(closes)
    assert result["is_signal"] is False
    assert result["to_trigger_pct"] == pytest.approx(1.0)  # 1 pt more to reach -4


def test_evaluate_dip_threshold_is_inclusive():
    closes = [100.0, 100.0, 100.0, 100.0, 100.0, 96.0]
    assert ds.evaluate_dip(closes)["is_signal"] is True


def test_evaluate_dip_tracks_ongoing_streak():
    # The 5-day return stays below -4% for four consecutive sessions.
    closes = [100, 100, 100, 100, 100, 95.0, 94.5, 94.0, 93.5]
    result = ds.evaluate_dip(closes)
    assert result["is_signal"] is True
    assert result["streak_days"] == 4
    assert result["is_new_signal"] is False


def test_evaluate_dip_returns_none_without_enough_bars():
    assert ds.evaluate_dip([100.0, 99.0, 98.0]) is None


def test_evaluate_dip_respects_custom_lookback():
    closes = [100.0] * 10 + [95.0]
    result = ds.evaluate_dip(closes, lookback_days=10)
    assert result["ret5_pct"] == pytest.approx(-5.0)
    assert len(result["daily_path_pct"]) == 10


# ---- width / volatility helpers -------------------------------------------

def test_realized_vol_pct_is_positive():
    closes = [100.0]
    for i in range(30):
        closes.append(closes[-1] * (1.01 if i % 2 else 0.99))
    assert ds.realized_vol_pct(closes) > 0


def test_resolve_width_auto_tiers():
    assert ds.resolve_width("IWM", 271.0) == 10.0       # ETF >= $100
    assert ds.resolve_width("SCHD", 28.0) == 5.0        # ETF < $100
    assert ds.resolve_width("KO", 62.0) == 1.0          # stock: 2% of spot
    assert ds.resolve_width("MCD", 300.0) == 6.0        # stock: 2% of spot


def test_resolve_width_overrides():
    assert ds.resolve_width("KO", 62.0, width_mode="tier") == 5.0
    assert ds.resolve_width("KO", 62.0, width_mode="pct", width_pct=0.05) == 3.0
    assert ds.resolve_width("KO", 62.0, width_mode="fixed", fixed_width=2.5) == 2.5


def test_is_etf():
    assert ds.is_etf("iwm") is True
    assert ds.is_etf("KO") is False


# ---- trade-plan construction ----------------------------------------------

def _snapshot():
    return {
        "expiration": "2026-12-14",
        "days_to_expiration": 7,
        "short_strike": 60.0,
        "long_strike": 59.0,
        "spread_width": 1.0,
        "net_credit": 0.20,
        "mid_credit": 0.22,
        "max_profit": 0.20,
        "max_loss": 0.80,
        "breakeven": 59.80,
        "return_on_risk_pct": 25.0,
        "confidence_pct": 85.0,
        "implied_volatility_pct": 22.0,
        "iv_premium_vs_realized_pct": -3.0,
        "short_open_interest": 500,
        "long_open_interest": 800,
        "width_basis": "fixed_width",
        "expected_move_dollars": None,
        "width_target_dollars": 1.0,
        "trimmed_for_max_loss_cap": False,
        "asset_type": "Stock",
        "strike_method": "delta",
        "strike_method_requested": "delta",
        "short_delta": 0.15,
        "short_sigma_distance": 1.2,
        "short_otm_pct": 3.2,
    }


def test_build_trade_plan_uses_delta_and_seven_dte(monkeypatch):
    captured = {}

    def fake_snapshot(*args, **kwargs):
        captured.update(kwargs)
        captured["ticker"] = args[0]
        captured["price"] = args[1]
        return _snapshot(), None

    monkeypatch.setattr(ds.ps, "fetch_weekly_option_snapshot", fake_snapshot)

    plan, reason = ds.build_trade_plan(
        "KO", 62.0, 20.0, asset_class="Stock", check_earnings=False,
    )
    assert reason is None
    assert captured["short_strike_method"] == "delta"
    assert captured["short_target_delta"] == 0.15
    assert captured["soft_target_days"] == 7
    assert captured["spread_width_mode"] == "fixed"
    assert captured["fixed_spread_width"] == 1.0
    assert captured["asset_type"] == "Stock"

    assert plan["credit_per_contract"] == 20.0
    assert plan["max_loss_per_contract"] == 80.0
    assert plan["take_profit_exit_price"] == 0.10
    assert plan["take_profit_profit_per_contract"] == 10.0
    assert plan["spot"] == 62.0


def test_build_trade_plan_returns_reason_when_chain_fails(monkeypatch):
    monkeypatch.setattr(
        ds.ps, "fetch_weekly_option_snapshot",
        lambda *a, **k: (None, "Open interest too thin"),
    )
    plan, reason = ds.build_trade_plan(
        "KO", 62.0, 20.0, check_earnings=False,
    )
    assert plan is None
    assert "Open interest too thin" in reason
    assert "no fillable width" in reason


def test_width_retry_ladder():
    assert ds._width_retry_ladder(10) == [10.0, 5.0, 1.0]
    assert ds._width_retry_ladder(3) == [3.0, 1.5, 1.0]
    assert ds._width_retry_ladder(1) == [1.0]


def test_build_trade_plan_retries_narrower_width(monkeypatch):
    calls = []

    def fake_snapshot(*args, **kwargs):
        calls.append(kwargs["fixed_spread_width"])
        if len(calls) == 1:
            return None, "non-positive credit at a realistic bid/ask fill"
        return _snapshot(), None

    monkeypatch.setattr(ds.ps, "fetch_weekly_option_snapshot", fake_snapshot)
    plan, reason = ds.build_trade_plan(
        "IWM", 271.0, 20.0, asset_class="ETF", check_earnings=False,
    )
    assert reason is None
    assert calls == [10.0, 5.0]
    assert plan["width_retry_used"] is True
    assert plan["requested_width_dollars"] == 10.0
    assert plan["target_width_dollars"] == 5.0


def test_build_trade_plan_skips_earnings_for_etf(monkeypatch):
    called = []
    monkeypatch.setattr(
        ds.ps, "fetch_weekly_option_snapshot",
        lambda *a, **k: (_snapshot(), None),
    )
    monkeypatch.setattr(
        ds.ps, "has_earnings_within",
        lambda *a, **k: called.append(1) or (False, None),
    )
    plan, reason = ds.build_trade_plan(
        "IWM", 271.0, 20.0, asset_class="ETF", check_earnings=True,
    )
    assert reason is None
    assert called == []
    assert plan["earnings_within_expiry"] is None


def test_build_trade_plan_flags_earnings(monkeypatch):
    from datetime import date

    monkeypatch.setattr(
        ds.ps, "fetch_weekly_option_snapshot",
        lambda *a, **k: (_snapshot(), None),
    )
    monkeypatch.setattr(
        ds.ps, "has_earnings_within",
        lambda ticker, days=7: (True, date(2026, 12, 10)),
    )
    plan, reason = ds.build_trade_plan("KO", 62.0, 20.0, check_earnings=True)
    assert reason is None
    assert plan["earnings_within_expiry"] is True
    assert plan["earnings_date"] == "2026-12-10"


# ---- scan orchestration ----------------------------------------------------

def test_scan_plans_only_signals(monkeypatch):
    rows = {
        "KO": {"ticker": "KO", "is_signal": True, "streak_days": 1,
               "ret5_pct": -5.0, "price": 62.0, "rv20_pct": 20.0,
               "asset_class": "Stock", "daily_path_pct": [-1] * 5},
        "PEP": {"ticker": "PEP", "is_signal": False, "streak_days": 0,
                "ret5_pct": -1.0, "price": 150.0, "rv20_pct": 18.0,
                "asset_class": "Stock", "daily_path_pct": [-0.2] * 5},
    }
    monkeypatch.setattr(ds, "scan_ticker", lambda ticker, **kwargs: dict(rows[ticker]))
    calls = []

    def fake_plan(ticker, price, rv, asset_class="Stock", **kwargs):
        calls.append(ticker)
        return {"ticker": ticker}, None

    monkeypatch.setattr(ds, "build_trade_plan", fake_plan)

    results = ds.scan(watchlist=["KO", "PEP"])
    assert calls == ["KO"]
    by_ticker = {r["ticker"]: r for r in results}
    assert by_ticker["KO"]["plan"] == {"ticker": "KO"}
    assert "plan" not in by_ticker["PEP"]


def test_scan_records_errors_without_aborting(monkeypatch):
    def fake_scan_ticker(ticker, **kwargs):
        if ticker == "BAD":
            raise RuntimeError("no price history")
        return {"ticker": ticker, "is_signal": False, "ret5_pct": -1.0,
                "to_trigger_pct": 3.0, "rv20_pct": 20.0, "price": 100.0,
                "asset_class": "Stock", "daily_path_pct": [0] * 5,
                "streak_days": 0}

    monkeypatch.setattr(ds, "scan_ticker", fake_scan_ticker)
    results = ds.scan(watchlist=["BAD", "KO"])
    assert results[0]["error"] == "no price history"
    assert results[1]["ticker"] == "KO"


# ---- report / CLI ----------------------------------------------------------

def test_print_report_with_no_signals(capsys):
    rows = [{"ticker": "KO", "is_signal": False, "ret5_pct": -1.2,
             "to_trigger_pct": 2.8, "rv20_pct": 18.0, "price": 62.0,
             "daily_path_pct": [-0.2] * 5, "streak_days": 0}]
    ds.print_report(rows, alert_only=True)
    out = capsys.readouterr().out
    assert "No signals today" in out


def test_main_json_payload(monkeypatch, capsys):
    fake_results = [{
        "ticker": "KO", "is_signal": True, "streak_days": 1,
        "ret5_pct": -4.5, "price": 62.0, "rv20_pct": 20.0,
        "asset_class": "Stock", "daily_path_pct": [-1] * 5,
        "as_of": "2026-12-07", "to_trigger_pct": -0.5,
    }]

    monkeypatch.setattr(ds, "scan", lambda *a, **k: fake_results)
    code = ds.main(["--json", "--tickers", "KO", "--threshold", "-4"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["signal_count"] == 1
    assert payload["rule"]["threshold_pct"] == -4.0
    assert payload["results"][0]["ticker"] == "KO"


def test_main_watchlist_override(monkeypatch):
    captured = {}

    def fake_scan(**kwargs):
        captured.update(kwargs)
        return []

    monkeypatch.setattr(ds, "scan", fake_scan)
    ds.main(["--tickers", "iwm, qqq", "--alert-only"])
    assert captured["watchlist"] == ["IWM", "QQQ"]


# ---- regime integration ----------------------------------------------------

def _fake_regime(verdict="CAUTION"):
    return {
        "as_of": "2026-12-09",
        "verdict": verdict,
        "recommendation": "half size; NEW signals only; cap concurrent positions",
        "risk_off_score": 3,
        "risk_off_max": 6,
        "crash_override": False,
        "crash_checks": 1,
        "crash_detail": {"corr>0.75": True},
        "filters": [{
            "key": "vix", "label": "VIX", "value": 28.0,
            "rule": "stress if > 25", "ok": False, "available": True,
            "display": "28.0",
        }],
        "metrics": {},
    }


def test_main_json_includes_regime(monkeypatch, capsys):
    monkeypatch.setattr(ds, "scan", lambda *a, **k: [])
    monkeypatch.setattr(ds.cf, "fetch_regime", lambda **k: _fake_regime())
    ds.main(["--json", "--regime", "--tickers", "KO"])
    payload = json.loads(capsys.readouterr().out)
    assert payload["regime"]["verdict"] == "CAUTION"
    assert payload["regime"]["risk_off_score"] == 3


def test_print_report_includes_regime(capsys):
    ds.print_report([], alert_only=True, regime=_fake_regime())
    out = capsys.readouterr().out
    assert "MARKET REGIME" in out
    assert "half size" in out


def test_regime_failure_does_not_abort(monkeypatch, capsys):
    def boom(**kwargs):
        raise RuntimeError("network down")

    monkeypatch.setattr(ds, "scan", lambda *a, **k: [])
    monkeypatch.setattr(ds.cf, "fetch_regime", boom)
    code = ds.main(["--json", "--regime", "--tickers", "KO"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["regime"] is None
