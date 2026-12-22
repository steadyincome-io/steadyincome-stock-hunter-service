"""Tests for movement_stats.py -- the materialized Market-page movement table.

The point of this module is that the dashboard stops computing a 544k-row
window function in the browser, so the tests care about three things: the
corporate-action exclusion is real, the two horizons measure different
windows, and re-running the step is idempotent.
"""
import math
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), "src"))

from stock_hunter.schema import init_db, migrate_db
from stock_hunter.movement_stats import (
    CORP_ACTION_MOVE_PCT,
    MIN_OBSERVATIONS,
    compute_movement_stats,
    store_movement_stats,
    summarize_ticker,
)


def _series_from_returns(returns, start=100.0):
    """Build (date, close) pairs whose daily returns are exactly `returns`."""
    prices = [start]
    for r in returns:
        prices.append(prices[-1] * (1 + r))
    return [(f"2026-01-{i:02d}", p) for i, p in enumerate(prices)]


def _db_with_prices(tmp_path, rows):
    """rows: list of (ticker, asset_type, trade_date, close, status)."""
    db = str(tmp_path / "test.db")
    init_db(db)
    migrate_db(db)
    conn = sqlite3.connect(db)
    cur = conn.cursor()
    for ticker, asset_type, trade_date, close, status in rows:
        cur.execute(
            "INSERT OR IGNORE INTO universe (ticker, name, asset_type, status) VALUES (?, ?, ?, ?)",
            (ticker, ticker, asset_type, status),
        )
        cur.execute(
            "INSERT OR REPLACE INTO price_history (ticker, trade_date, close_price, volume) "
            "VALUES (?, ?, ?, 1000)",
            (ticker, trade_date, close),
        )
    conn.commit()
    return db, conn, cur


def test_flat_series_has_near_zero_move_and_vol():
    stats = summarize_ticker(_series_from_returns([0.0] * 30))
    assert stats["avg_abs_move_5y_pct"] == 0.0
    assert stats["avg_abs_move_60d_pct"] == 0.0
    assert stats["realized_vol_60d_pct"] == 0.0
    assert stats["observations_5y"] == 30
    assert stats["corporate_action_rows"] == 0


def test_base_case_average_absolute_move():
    stats = summarize_ticker(_series_from_returns([0.01] * 30))
    assert stats["avg_abs_move_5y_pct"] == pytest.approx(1.0, abs=1e-6)
    assert stats["avg_abs_move_60d_pct"] == pytest.approx(1.0, abs=1e-6)
    assert stats["observations_5y"] == 30


def test_average_uses_absolute_value_not_signed_drift():
    # A pure downtrend still has a positive "average daily move".
    stats = summarize_ticker(_series_from_returns([-0.01] * 30))
    assert stats["avg_abs_move_5y_pct"] == pytest.approx(1.0, abs=1e-6)


def test_corporate_action_return_is_excluded_and_counted():
    returns = [0.01] * 30 + [-0.50] + [0.01] * 30
    stats = summarize_ticker(_series_from_returns(returns))

    assert stats["corporate_action_rows"] == 1
    assert stats["observations_5y"] == 61
    # The -50% split would drag the mean to ~0.16%; excluding it keeps 1.0%.
    assert stats["avg_abs_move_5y_pct"] == pytest.approx(1.0, abs=1e-6)


def test_threshold_boundary_is_inclusive():
    at_threshold = CORP_ACTION_MOVE_PCT / 100.0
    just_under = at_threshold - 0.001

    flagged = summarize_ticker(_series_from_returns([just_under] * 30 + [at_threshold] + [just_under] * 30))
    assert flagged["corporate_action_rows"] == 1

    not_flagged = summarize_ticker(_series_from_returns([just_under] * 30 + [at_threshold - 0.001] + [just_under] * 30))
    assert not_flagged["corporate_action_rows"] == 0


def test_thin_history_stores_null_instead_of_noise():
    stats = summarize_ticker(_series_from_returns([0.02] * (MIN_OBSERVATIONS - 1)))
    assert stats["observations_5y"] == MIN_OBSERVATIONS - 1
    assert stats["avg_abs_move_5y_pct"] is None
    assert stats["avg_abs_move_60d_pct"] is None
    assert stats["realized_vol_60d_pct"] is None


def test_single_price_row_returns_none():
    assert summarize_ticker([("2026-01-01", 100.0)]) is None
    assert summarize_ticker([]) is None


def test_60d_and_5y_horizons_measure_different_windows():
    # 40 calm sessions, then 60 twice-as-volatile ones.
    stats = summarize_ticker(_series_from_returns([0.01] * 40 + [0.02] * 60))
    assert stats["avg_abs_move_60d_pct"] == pytest.approx(2.0, abs=1e-6)
    assert stats["avg_abs_move_5y_pct"] == pytest.approx((40 * 1.0 + 60 * 2.0) / 100, abs=1e-6)
    assert stats["observations_60d"] == 60
    assert stats["observations_5y"] == 100


def test_realized_vol_is_annualized():
    returns = ([0.01, -0.01] * 15)
    stats = summarize_ticker(_series_from_returns(returns))

    log_returns = [math.log1p(r) for r in returns]
    mean = sum(log_returns) / len(log_returns)
    variance = sum((x - mean) ** 2 for x in log_returns) / (len(log_returns) - 1)
    expected = math.sqrt(variance) * math.sqrt(252) * 100

    assert stats["realized_vol_60d_pct"] == pytest.approx(expected, abs=0.05)


def test_unordered_price_history_is_sorted_before_returns(tmp_path):
    # Insert newest-first: a naive read would produce garbage returns.
    rows = [
        ("AAA", "Stock", "2026-01-01", 100.0, "active"),
        ("AAA", "Stock", "2026-01-02", 110.0, "active"),
        ("AAA", "Stock", "2026-01-03", 121.0, "active"),
    ]
    _, _, cur = _db_with_prices(tmp_path, list(reversed(rows)))
    stats = {r["ticker"]: r for r in compute_movement_stats(cur)}
    assert stats["AAA"]["avg_abs_move_5y_pct"] is None  # only 2 returns, below the floor
    assert stats["AAA"]["observations_5y"] == 2
    assert stats["AAA"]["last_price_date"] == "2026-01-03"


def test_compute_skips_inactive_tickers(tmp_path):
    rows = [
        ("AAA", "Stock", f"2026-01-{i:02d}", 100.0 + i, "active") for i in range(1, 25)
    ] + [
        ("OLD", "Stock", f"2026-01-{i:02d}", 50.0 + i, "inactive") for i in range(1, 25)
    ]
    _, _, cur = _db_with_prices(tmp_path, rows)
    tickers = {r["ticker"] for r in compute_movement_stats(cur)}
    assert tickers == {"AAA"}


def test_store_is_idempotent_and_stores_last_price_date(tmp_path):
    rows = [
        ("AAA", "Stock", f"2026-01-{i:02d}", 100.0 + i, "active") for i in range(1, 25)
    ]
    db, conn, cur = _db_with_prices(tmp_path, rows)

    store_movement_stats(cur, compute_movement_stats(cur))
    conn.commit()
    store_movement_stats(cur, compute_movement_stats(cur))
    conn.commit()

    count = cur.execute("SELECT COUNT(*) FROM movement_stats").fetchone()[0]
    assert count == 1

    row = cur.execute(
        "SELECT observations_5y, last_price_date, corporate_action_rows FROM movement_stats WHERE ticker = 'AAA'"
    ).fetchone()
    assert row[0] == 23
    assert row[1] == "2026-01-24"
    assert row[2] == 0


def test_store_prunes_tickers_that_are_no_longer_active(tmp_path):
    rows = [
        ("AAA", "Stock", f"2026-01-{i:02d}", 100.0 + i, "active") for i in range(1, 25)
    ]
    _, conn, cur = _db_with_prices(tmp_path, rows)

    cur.execute(
        "INSERT INTO movement_stats (ticker, avg_abs_move_5y_pct) VALUES ('GONE', 5.0)"
    )
    store_movement_stats(cur, compute_movement_stats(cur))
    conn.commit()

    tickers = {r[0] for r in cur.execute("SELECT ticker FROM movement_stats").fetchall()}
    assert tickers == {"AAA"}


def test_migration_creates_movement_stats_table(tmp_path):
    db = str(tmp_path / "test.db")
    init_db(db)
    migrate_db(db)
    conn = sqlite3.connect(db)
    columns = {r[1] for r in conn.execute("PRAGMA table_info(movement_stats)")}
    conn.close()

    assert {
        "ticker",
        "avg_abs_move_5y_pct",
        "avg_abs_move_60d_pct",
        "realized_vol_60d_pct",
        "observations_5y",
        "observations_60d",
        "corporate_action_rows",
        "last_price_date",
        "computed_at",
    } <= columns


def test_migration_is_safe_to_run_twice(tmp_path):
    db = str(tmp_path / "test.db")
    init_db(db)
    migrate_db(db)
    migrate_db(db)  # CREATE TABLE IF NOT EXISTS -- must not raise
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM movement_stats").fetchone()[0] == 0
    conn.close()
