"""Tests for sigma/delta short-strike selection and fixed-width ETF spreads
in premium_screener.py. No network access: the integration test swaps in a
fake yfinance module with a synthetic option chain."""
import math
import os
import sys
from datetime import date, timedelta

import pandas as pd
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), "src"))

from stock_hunter import premium_screener as ps


def _chain(strikes, iv=0.30, oi=500, bid=None, ask=None):
    rows = []
    for strike in strikes:
        rows.append({
            "strike": float(strike),
            "bid": bid if bid is not None else 0.60,
            "ask": ask if ask is not None else 0.65,
            "impliedVolatility": iv,
            "openInterest": oi,
            "volume": 10,
        })
    return pd.DataFrame(rows).sort_values("strike").reset_index(drop=True)


# ---- Black-Scholes helpers -------------------------------------------------

def test_option_delta_ordering():
    spot, days, iv = 100.0, 10, 30.0
    atm = ps.option_delta("puts", spot, 100.0, days, iv)
    otm = ps.option_delta("puts", spot, 90.0, days, iv)
    deep_otm = ps.option_delta("puts", spot, 80.0, days, iv)
    assert 0.45 < atm < 0.55
    assert otm < atm
    assert deep_otm < otm
    # Put deltas are a magnitude in [0, 1].
    assert 0.0 <= deep_otm <= 1.0


def test_option_delta_missing_inputs_returns_none():
    assert ps.option_delta("puts", 100.0, 95.0, 10, None) is None
    assert ps.option_delta("puts", 100.0, 95.0, 0, 30.0) is None


def test_sigma_distance_shrinks_as_iv_rises():
    # The same 5% OTM distance is a much bigger cushion on a low-IV name.
    low_iv = ps.sigma_distance(100.0, 95.0, 10, 15.0)
    high_iv = ps.sigma_distance(100.0, 95.0, 10, 60.0)
    assert low_iv > high_iv > 0
    assert low_iv > 1.0  # 5% OTM at 15% IV over 10 days is > 1 sigma
    assert high_iv < 0.6  # ...and well under 1 sigma at 60% IV


# ---- short-strike selection ------------------------------------------------

def test_select_short_strike_otm_pct_is_legacy_default():
    table = _chain([80, 85, 90, 95, 100, 105, 110])
    row, info = ps.select_short_strike(table, 100.0, 10, "puts", method="otm_pct", short_otm_pct=0.05)
    assert float(row["strike"]) == 95.0
    assert info["strike_method"] == "otm_pct"
    assert info["short_otm_pct"] == 5.0


def test_select_short_strike_delta_targets_requested_delta():
    table = _chain([80, 85, 90, 91, 92, 93, 94, 95, 96, 97, 98, 99])
    row, info = ps.select_short_strike(
        table, 100.0, 10, "puts", method="delta", target_delta=0.15,
    )
    selected = float(row["strike"])
    assert info["strike_method"] == "delta"
    # Recompute every delta independently and confirm the chosen strike is
    # the closest one to 0.15.
    expected = min(
        table["strike"].tolist(),
        key=lambda k: abs(ps.option_delta("puts", 100.0, k, 10, 30.0) - 0.15),
    )
    assert selected == expected
    assert abs(info["short_delta"] - 0.15) < 0.05


def test_select_short_strike_sigma_uses_atm_iv():
    table = _chain([80, 85, 90, 91, 92, 93, 94, 95, 96, 97, 98, 99, 100], iv=0.30)
    row, info = ps.select_short_strike(
        table, 100.0, 10, "puts", method="sigma", target_sigma=1.0,
    )
    move = 100.0 * 0.30 * math.sqrt(10 / 365)
    expected = min(table["strike"].tolist(), key=lambda k: abs(k - (100.0 - move)))
    assert float(row["strike"]) == expected
    assert info["strike_method"] == "sigma"
    assert info["short_sigma_distance"] == pytest.approx(1.0, abs=0.15)


def test_select_short_strike_falls_back_when_iv_missing():
    table = _chain([80, 85, 90, 95, 100], iv=float("nan"))
    row, info = ps.select_short_strike(
        table, 100.0, 10, "puts", method="sigma", short_otm_pct=0.05,
    )
    assert float(row["strike"]) == 95.0
    assert info["strike_method"] == "otm_pct"
    assert info["strike_method_requested"] == "sigma"


def test_select_short_strike_respects_liquidity_floor():
    table = _chain([90, 91, 92, 93, 94, 95, 96])
    # Make the delta-target strikes (95/96) dead, and only 93/94 liquid.
    table.loc[table["strike"].isin([95.0, 96.0]), "openInterest"] = 0
    table.loc[table["strike"] == 94.0, "openInterest"] = 400
    table.loc[table["strike"] == 93.0, "openInterest"] = 400
    row, info = ps.select_short_strike(
        table, 100.0, 10, "puts", method="delta", target_delta=0.15,
        min_open_interest=100,
    )
    assert float(row["strike"]) in (93.0, 94.0)
    assert info["strike_method"] == "delta"


# ---- long-leg selection ----------------------------------------------------

def test_pick_long_strike_by_oi_prefers_liquid_strike_in_band():
    # Short is strike 100 (index 4). Target width 10 -> band 7.5-12.5.
    table = _chain([83, 85, 87, 89, 90, 100], oi=50)
    table.loc[table["strike"] == 87.0, "openInterest"] = 5000   # width 13, outside band
    table.loc[table["strike"] == 89.0, "openInterest"] = 4000   # width 11, inside band
    table.loc[table["strike"] == 90.0, "openInterest"] = 10     # width 10, illiquid
    idx = ps.pick_long_strike_by_oi(table, 5, 10.0, min_open_interest=20)
    assert float(table.iloc[idx]["strike"]) == 89.0


def test_pick_long_strike_by_oi_falls_back_to_closest_width():
    table = _chain([80, 90, 95, 100], oi=5)
    idx = ps.pick_long_strike_by_oi(table, 3, 10.0, min_open_interest=20)
    assert float(table.iloc[idx]["strike"]) == 90.0


def test_resolve_fixed_width_auto_tiers_and_override():
    assert ps._resolve_fixed_width(None, 60.0) == ps.ETF_WIDTH_SMALL
    assert ps._resolve_fixed_width(None, 200.0) == ps.ETF_WIDTH_LARGE
    assert ps._resolve_fixed_width(7.5, 200.0) == 7.5


# ---- integration through fetch_weekly_option_snapshot ----------------------

class _FakeChain:
    def __init__(self, puts):
        self.puts = puts
        self.calls = pd.DataFrame()


class _FakeTicker:
    def __init__(self, expiration, puts):
        self._expiration = expiration
        self._puts = puts

    @property
    def options(self):
        return [self._expiration]

    def option_chain(self, expiration):
        return _FakeChain(self._puts)


class _FakeYF:
    def __init__(self, ticker):
        self._ticker = ticker

    def Ticker(self, symbol):
        return self._ticker


@pytest.fixture()
def etf_chain(monkeypatch):
    expiration = (date.today() + timedelta(days=10)).isoformat()
    table = pd.DataFrame([
        # strike, bid, ask, IV, OI
        (83.0, 0.02, 0.05, 0.30, 40),
        (85.0, 0.05, 0.08, 0.30, 3),
        (87.0, 0.15, 0.20, 0.30, 5000),
        (89.0, 0.25, 0.30, 0.30, 4000),
        (90.0, 0.35, 0.40, 0.30, 10),
        (91.0, 0.22, 0.27, 0.30, 700),
        (92.0, 0.28, 0.33, 0.30, 700),
        (93.0, 0.35, 0.40, 0.30, 700),
        (94.0, 0.45, 0.50, 0.30, 700),
        (95.0, 0.55, 0.65, 0.30, 900),
        (96.0, 0.70, 0.80, 0.30, 900),
        (100.0, 2.00, 2.20, 0.30, 900),
    ], columns=["strike", "bid", "ask", "impliedVolatility", "openInterest"])
    monkeypatch.setattr(ps, "yf", _FakeYF(_FakeTicker(expiration, table)))
    monkeypatch.setattr(ps, "throttle_yfinance", lambda: None)
    return table


def test_etf_fixed_width_picks_long_leg_by_open_interest(etf_chain):
    snapshot, reason = ps.fetch_weekly_option_snapshot(
        "TEST", 100.0, "put_credit_spread", realized_vol_pct=25.0,
        short_strike_method="delta", short_target_delta=0.15,
        spread_width_mode="etf", asset_type="ETF", min_open_interest=20,
    )
    assert reason is None
    assert snapshot["short_strike"] == 95.0          # ~15-delta strike
    assert snapshot["long_strike"] == 87.0           # 8-wide, 5,000 OI in the 7.5-12.5 band
    assert snapshot["width_basis"] == "fixed_width_etf"
    assert snapshot["net_credit"] == pytest.approx(0.35, abs=0.01)


def test_stock_in_etf_mode_still_uses_expected_move_width(etf_chain):
    snapshot, reason = ps.fetch_weekly_option_snapshot(
        "TEST", 100.0, "put_credit_spread", realized_vol_pct=25.0,
        short_strike_method="otm_pct", short_otm_pct=0.05,
        spread_width_mode="etf", asset_type="Stock", min_open_interest=20,
    )
    assert reason is None
    assert snapshot["width_basis"] == "dynamic"
    # Expected-move width for 30% IV / 10 DTE is ~1.65, so the first strike
    # at least that far away (93) is used rather than the high-OI 87.
    assert snapshot["long_strike"] == 93.0
