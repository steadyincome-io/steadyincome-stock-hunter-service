# ETF Dip Strategy Monitor

This monitor evaluates the candidate ETFs for a possible dip-entry setup. It does not place orders.

## Run

From the repository root:

```bash
source venv/bin/activate
python etf_dip_strategy/etf_dip_strategy.py
```

To run a smaller universe:

```bash
python etf_dip_strategy/etf_dip_strategy.py --tickers SPY,VOO,VTI
```

The script downloads daily prices from yfinance and displays both tables directly in the terminal. It does not create report files.

## Signal checks

- `three_day_streak`: today’s close is below yesterday’s close, which is below the prior two closes.
- `above_sma200`: current price is above its 200-day simple moving average.
- `eligible_signal`: both checks are `YES`.
- `current_drawdown_percentile`: the rank of the current drawdown magnitude among prior nonzero drawdowns. This is not an option delta percentile.

## Reference strikes

The level table calculates:

```text
reference price = current price × (1 − historical drawdown magnitude)
```

It reports the 50th, 75th, 90th, 95th-percentile, and maximum historical drawdown levels. The table contains two separate calculations:

- `level_from_prior_peak`: prior running peak × (1 − historical drawdown). This shows where the ETF would be at that historical drawdown magnitude from the peak.
- `additional_downside_from_current`: current price × (1 − historical drawdown). This is a scenario for an additional decline of that size from today.

The corresponding `*_strike` fields round down to a whole-dollar reference strike.

These are historical price-reference levels, not guaranteed support levels and not live option quotes. The script does not place trades and does not infer that a drawdown will reverse.
