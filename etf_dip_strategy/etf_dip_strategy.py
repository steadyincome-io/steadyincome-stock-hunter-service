"""ETF dip-entry monitor.

Checks the candidate ETFs for:
  * three consecutive lower daily closes;
  * price above the 200-day SMA;
  * current drawdown from the prior running high;
  * historical drawdown percentile; and
  * reference put-strike levels derived from historical drawdown magnitudes.

The historical drawdown levels are price-reference levels, not option deltas
or trade recommendations. Run from the repository root with the project's
venv activated:

    source venv/bin/activate
    python etf_dip_strategy/etf_dip_strategy.py
"""
from __future__ import annotations

import argparse

import numpy as np
import pandas as pd
import yfinance as yf

DEFAULT_TICKERS = "SCHD,VYM,VIG,VT,SPY,QQQ,QQQM,VOO,VTI,IVV,BND,BNDX,BSV,VCSH"
LEVELS = (0.50, 0.75, 0.90, 0.95)


def download_prices(tickers: list[str], period: str) -> pd.DataFrame:
    data = yf.download(
        tickers,
        period=period,
        interval="1d",
        auto_adjust=False,
        group_by="column",
        progress=False,
        threads=True,
    )
    if data.empty:
        raise RuntimeError("yfinance returned no daily price data")
    close = data["Close"]
    if isinstance(close, pd.Series):
        close = close.to_frame(tickers[0])
    close.columns = [str(c).upper() for c in close.columns]
    close.index = pd.to_datetime(close.index).tz_localize(None).normalize()
    return close.dropna(how="all")


def historical_levels(close: pd.Series) -> tuple[pd.Series, dict[str, float]]:
    running_high = close.cummax()
    drawdowns = (1 - close / running_high).clip(lower=0)
    # Exclude zero drawdowns: a new high is not a drawdown observation.
    nonzero = drawdowns[drawdowns > 0]
    if nonzero.empty:
        levels = {f"p{int(p * 100)}": 0.0 for p in LEVELS}
        levels["max"] = 0.0
    else:
        qs = nonzero.quantile(LEVELS)
        levels = {f"p{int(p * 100)}": float(qs.loc[p]) for p in LEVELS}
        levels["max"] = float(nonzero.max())
    return drawdowns, levels


def current_percentile(value: float, history: pd.Series) -> float | None:
    prior = history[history > 0]
    if value <= 0 or prior.empty:
        return None
    return float((prior <= value).mean() * 100)


def run(tickers: list[str], period: str) -> tuple[pd.DataFrame, pd.DataFrame]:
    close = download_prices(tickers, period)
    status_rows = []
    level_rows = []
    for ticker in tickers:
        if ticker not in close:
            print(f"WARNING {ticker}: no data returned")
            continue
        c = close[ticker].dropna()
        if len(c) < 205:
            print(f"WARNING {ticker}: only {len(c)} daily bars; need at least 205")
            continue
        drawdowns, levels = historical_levels(c)
        price = float(c.iloc[-1])
        prior_close = float(c.iloc[-2])
        two_days_ago = float(c.iloc[-3])
        three_days_ago = float(c.iloc[-4])
        streak = price < prior_close < two_days_ago < three_days_ago
        sma200 = float(c.rolling(200).mean().iloc[-1])
        current_dd = float(drawdowns.iloc[-1])
        pctile = current_percentile(current_dd, drawdowns.iloc[:-1])
        status_rows.append({
            "ticker": ticker,
            "price": price,
            "previous_close": prior_close,
            "three_day_streak": "YES" if streak else "NO",
            "sma200": sma200,
            "above_sma200": "YES" if price > sma200 else "NO",
            "prior_running_high": float(c.cummax().iloc[-1]),
            "current_drawdown_pct": current_dd * 100,
            "current_drawdown_percentile": pctile,
            "eligible_signal": "YES" if streak and price > sma200 else "NO",
        })
        for label, magnitude in levels.items():
            peak_based_level = float(c.cummax().iloc[-1]) * (1 - magnitude)
            additional_downside_level = price * (1 - magnitude)
            level_rows.append({
                "ticker": ticker,
                "level": label,
                "historical_drawdown_pct": magnitude * 100,
                # Where this drawdown magnitude would place price measured
                # from the prior running peak. This may already be above the
                # current price when today's drawdown exceeds that percentile.
                "level_from_prior_peak": peak_based_level,
                "peak_based_strike": np.floor(peak_based_level),
                # A separate scenario: another drawdown of this size from
                # today's price, useful as a conservative future reference.
                "additional_downside_from_current": additional_downside_level,
                "additional_downside_strike": np.floor(additional_downside_level),
            })
    return pd.DataFrame(status_rows), pd.DataFrame(level_rows)


def main() -> None:
    parser = argparse.ArgumentParser(description="ETF three-down-day and historical drawdown monitor")
    parser.add_argument("--tickers", default=DEFAULT_TICKERS, help="Comma-separated ETF symbols")
    parser.add_argument("--period", default="5y", help="yfinance history period, e.g. 5y or max")
    args = parser.parse_args()
    tickers = [t.strip().upper() for t in args.tickers.split(",") if t.strip()]
    status, levels = run(tickers, args.period)

    pd.set_option("display.width", 220)
    pd.set_option("display.max_columns", 20)
    print("\nETF signal checks")
    print(status.round(2).to_string(index=False))
    print("\nHistorical drawdown reference strike levels")
    print(levels.round(2).to_string(index=False))


if __name__ == "__main__":
    main()
