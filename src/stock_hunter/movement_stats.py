"""Per-ticker movement statistics, materialized at pipeline time.

Why this module exists
----------------------
The Market page used to compute "average daily move" in the browser: a window
function over the entire ``price_history`` table (~544k rows) executed through
sql.js on the main thread. Measured at ~0.9s per page visit, re-deriving a
number that only changes when the pipeline runs.

Moving it here buys three things beyond speed:

* **Windowed horizons.** A 5-year average is not what you size an option
  position against -- the last 60 sessions are. Both are stored, so the UI
  can show how far current movement has drifted from the long-run average.
* **Corporate-action exclusion.** ``price_history.close_price`` is an
  unadjusted close, so a 2:1 split reads as a -50% "move" and a 1:8 forward
  split as -88%. Any single-session return at or above
  ``CORP_ACTION_MOVE_PCT`` is excluded from the averages and counted in
  ``corporate_action_rows`` instead of being averaged in.
* **An observation floor.** A ticker with four price rows produced a
  confident-looking average from three returns. Below
  ``MIN_OBSERVATIONS`` the averages are stored as NULL, so the UI shows
  "--" instead of noise.

These are realized-move estimates, not forecasts: they describe how far this
ticker has actually moved per session, and say nothing about direction.

The 60-day realized volatility column is the annualized standard deviation of
daily log returns. It is the number to compare against an option chain's
implied volatility -- if IV is well above realized, premium is rich.

Run standalone to backfill an existing database without a full pipeline run::

    PYTHONPATH=src python -m stock_hunter.movement_stats --db drawdown_analyzer.db
"""
from __future__ import annotations

import argparse
import math
import sqlite3
import statistics
from datetime import date, datetime

from .logger import info, success, warning
from .schema import DB_NAME, migrate_db

# A single-session move this large is a corporate action (split, spinoff,
# reverse split) or a data glitch, not a tradeable daily move. Excluded from
# the averages; counted separately so the exclusion is visible, not silent.
CORP_ACTION_MOVE_PCT = 20.0

# Fewer clean returns than this and the average is noise, not a statistic.
MIN_OBSERVATIONS = 20

# Trailing sessions used for the "current" horizon.
RECENT_WINDOW = 60

# Trading days per year, for annualizing the 60-day volatility.
TRADING_DAYS = 252

# A price series older than this is worth shouting about in the run log.
STALE_WARNING_DAYS = 7


def _read_series(cursor):
    """Yield ``(ticker, [(trade_date, close), ...])`` per active ticker.

    Streams a single ordered scan instead of materializing all ~544k rows, so
    memory stays flat in the pipeline's already-heavy crawl.
    """
    cursor.execute(
        """
        SELECT ph.ticker, ph.trade_date, ph.close_price
        FROM price_history ph
        JOIN universe u ON u.ticker = ph.ticker
        WHERE u.status = 'active'
        ORDER BY ph.ticker, ph.trade_date
        """
    )
    current_ticker = None
    series = []
    for ticker, trade_date, close in cursor:
        if ticker != current_ticker:
            if current_ticker is not None:
                yield current_ticker, series
            current_ticker, series = ticker, []
        if close is not None and close > 0:
            series.append((trade_date, float(close)))
    if current_ticker is not None:
        yield current_ticker, series


def _daily_returns(closes):
    return [cur / prev - 1.0 for prev, cur in zip(closes, closes[1:]) if prev > 0]


def summarize_ticker(series):
    """Compute the movement statistics for one ticker's ``(date, close)`` list.

    Returns ``None`` when there is nothing to summarize (fewer than two usable
    closes). Individual fields are ``None`` when their window lacks enough
    clean observations -- that is deliberate; the caller stores NULL.
    """
    if not series or len(series) < 2:
        return None

    dates = [d for d, _ in series]
    closes = [c for _, c in series]
    returns = _daily_returns(closes)
    if not returns:
        return None

    threshold = CORP_ACTION_MOVE_PCT / 100.0
    # Epsilon so a return reconstructed from two prices lands on the same side
    # of the boundary as the arithmetic that produced it (100 -> 120 divides
    # out to 0.19999999999999996, not 0.2).
    is_corp_action = [abs(r) >= threshold - 1e-12 for r in returns]
    clean = [r for r, ca in zip(returns, is_corp_action) if not ca]

    recent_returns = returns[-RECENT_WINDOW:]
    recent_flags = is_corp_action[-RECENT_WINDOW:]
    recent_clean = [r for r, ca in zip(recent_returns, recent_flags) if not ca]

    avg_5y = (
        round(sum(abs(r) for r in clean) / len(clean) * 100, 3)
        if len(clean) >= MIN_OBSERVATIONS
        else None
    )
    avg_60d = (
        round(sum(abs(r) for r in recent_clean) / len(recent_clean) * 100, 3)
        if len(recent_clean) >= MIN_OBSERVATIONS
        else None
    )

    vol_60d = None
    if len(recent_clean) >= MIN_OBSERVATIONS:
        log_returns = [math.log1p(r) for r in recent_clean if r > -1.0]
        if len(log_returns) >= 2:
            vol_60d = round(
                statistics.stdev(log_returns) * math.sqrt(TRADING_DAYS) * 100, 1
            )

    return {
        "avg_abs_move_5y_pct": avg_5y,
        "avg_abs_move_60d_pct": avg_60d,
        "realized_vol_60d_pct": vol_60d,
        "observations_5y": len(returns),
        "observations_60d": len(recent_returns),
        "corporate_action_rows": sum(is_corp_action),
        "last_price_date": dates[-1],
    }


def compute_movement_stats(cursor):
    """Build one stats row per active ticker with usable price history."""
    results = []
    for ticker, series in _read_series(cursor):
        stats = summarize_ticker(series)
        if stats is None:
            continue
        stats["ticker"] = ticker
        results.append(stats)
    return results


def store_movement_stats(cursor, rows):
    """Upsert every row, then prune tickers that are no longer active.

    Upsert + prune rather than a full DELETE/replace: a crash before the
    pipeline's commit leaves the previous table intact either way, but this
    keeps an unchanged ticker's row stable across runs.
    """
    cursor.executemany(
        """
        INSERT INTO movement_stats (
            ticker, avg_abs_move_5y_pct, avg_abs_move_60d_pct,
            realized_vol_60d_pct, observations_5y, observations_60d,
            corporate_action_rows, last_price_date, computed_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
        ON CONFLICT(ticker) DO UPDATE SET
            avg_abs_move_5y_pct = excluded.avg_abs_move_5y_pct,
            avg_abs_move_60d_pct = excluded.avg_abs_move_60d_pct,
            realized_vol_60d_pct = excluded.realized_vol_60d_pct,
            observations_5y = excluded.observations_5y,
            observations_60d = excluded.observations_60d,
            corporate_action_rows = excluded.corporate_action_rows,
            last_price_date = excluded.last_price_date,
            computed_at = datetime('now')
        """,
        [
            (
                r["ticker"],
                r["avg_abs_move_5y_pct"],
                r["avg_abs_move_60d_pct"],
                r["realized_vol_60d_pct"],
                r["observations_5y"],
                r["observations_60d"],
                r["corporate_action_rows"],
                r["last_price_date"],
            )
            for r in rows
        ],
    )
    cursor.execute(
        """
        DELETE FROM movement_stats
        WHERE ticker NOT IN (SELECT ticker FROM universe WHERE status = 'active')
        """
    )


def _log_summary(rows):
    if not rows:
        warning("movement_stats: no active tickers with price history -- table left empty")
        return

    corporates = sum(r["corporate_action_rows"] or 0 for r in rows)
    suppressed = sum(1 for r in rows if r["avg_abs_move_5y_pct"] is None)

    latest = max((r["last_price_date"] for r in rows if r["last_price_date"]), default=None)
    if latest:
        try:
            age = (date.today() - date.fromisoformat(str(latest))).days
        except ValueError:
            age = None
        if age is not None and age > STALE_WARNING_DAYS:
            warning(
                f"movement_stats: newest price_history row is {age} days old ({latest}). "
                "The dashboard will show stale movement figures -- check that the "
                "market-data step ran and that yfinance returned recent bars."
            )

    info(
        f"movement_stats: {len(rows)} tickers, {corporates} corporate-action return(s) "
        f"excluded (>={CORP_ACTION_MOVE_PCT:g}%), {suppressed} ticker(s) below the "
        f"{MIN_OBSERVATIONS}-observation floor"
    )


def refresh_movement_stats(db_path=DB_NAME, cursor=None):
    """Compute and persist the table. Opens its own connection unless given one."""
    if cursor is not None:
        rows = compute_movement_stats(cursor)
        store_movement_stats(cursor, rows)
        _log_summary(rows)
        return len(rows)

    conn = sqlite3.connect(db_path)
    try:
        cur = conn.cursor()
        rows = compute_movement_stats(cur)
        store_movement_stats(cur, rows)
        conn.commit()
        _log_summary(rows)
        return len(rows)
    finally:
        conn.close()


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Recompute the materialized per-ticker movement statistics table."
    )
    parser.add_argument("--db", default=DB_NAME, help=f"SQLite database path (default: {DB_NAME})")
    args = parser.parse_args(argv)

    migrate_db(args.db)
    started = datetime.now()
    count = refresh_movement_stats(args.db)
    success(
        f"movement_stats refreshed for {count} tickers in "
        f"{(datetime.now() - started).total_seconds():.2f}s"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
