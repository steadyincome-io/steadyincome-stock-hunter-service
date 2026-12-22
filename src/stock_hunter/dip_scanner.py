"""Daily dip scanner for the "down 4%+ over 5 days -> sell a put spread" rule.

This is the operational version of the backtest that found a 7DTE, 15-delta
put credit spread entered after IWM fell at least 4% over the trailing five
sessions won ~98% of the time with a 50% take-profit (and ~95% held to
expiry). The same rule tested well on a subset of low-volatility, mean-
reverting dividend names (KO, PEP, MO, KMB, JNJ, MRK, ABBV, MCD, WMT, CL,
T, VZ, PFE) and on broad equity/tech ETFs (IWM, QQQ, XLK, SCHD, VWO), and
poorly on utilities, REITs and commodity/EM cyclicals.

What it does, once per run:

1. Pulls the last few months of adjusted daily closes for every watchlist
   ticker (adjusted so an ex-dividend drop doesn't look like a selloff).
2. Computes the trailing 5-session return and flags it when it is <= the
   threshold (-4% by default). Tracks how many consecutive sessions the
   signal has been true, so a persistent selloff is reported as "day N"
   instead of looking like a fresh entry every morning.
3. For each signal (or every ticker with --plan-all), pulls the live option
   chain and builds a concrete put-credit-spread plan: expiration near 7DTE,
   short leg solved to 0.15 delta, protective long leg $5/$10 (or 2% of
   price for stocks) lower, chosen by open interest. Reports the real
   bid/ask credit, max loss, breakeven, RoR, delta, sigma distance, OI and
   the 50%-take-profit exit price.
4. Flags upcoming earnings inside the spread's life, since an earnings print
   is the most common way a short-dated short-premium trade blows up.
5. With --regime, prints a crash-filter / market-regime block first (VIX,
   VIX term structure, QQQ/HYG vs 200dma, breadth, realized vol, sector
   correlation) and a suggested action: NORMAL / CAUTION / RISK-OFF / CRASH.
   It is advisory only and never suppresses a signal.

This is a screening/analysis aid, not investment advice and not an order
router. The historical win rate is a backtest statistic, not a promise; the
2% of trades that become max losses are what actually determine survival.

Usage:
    PYTHONPATH=src python -m stock_hunter.dip_scanner
    PYTHONPATH=src python -m stock_hunter.dip_scanner --alert-only
    PYTHONPATH=src python -m stock_hunter.dip_scanner --json
    PYTHONPATH=src python -m stock_hunter.dip_scanner --regime
    PYTHONPATH=src python -m stock_hunter.dip_scanner --tickers IWM,QQQ,KO --threshold -3
    PYTHONPATH=src python -m stock_hunter.dip_scanner --plan-all --dte 10
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import datetime

from . import crash_filters as cf
from . import premium_screener as ps
from .logger import warning
from .schema import DB_NAME

# The names the dip rule was actually validated on. Deliberately excludes
# utilities (D, AEP, SO, DUK, XEL), O, VNQ and energy/EM cyclicals, where a
# 4% weekly drop tended to persist rather than mean-revert.
DEFAULT_WATCHLIST = [
    "KO", "PEP", "MO", "KMB", "JNJ", "MRK", "ABBV", "MCD", "WMT", "CL",
    "T", "VZ", "PFE",
    "IWM", "QQQ", "XLK", "SCHD", "VWO",
]

ETF_TICKERS = {
    "IWM", "QQQ", "XLK", "SCHD", "VWO", "SPY", "DIA", "IVV", "VOO", "VTI",
    "ITOT", "RSP", "VYM", "VIG", "VTV", "IVE", "IWD", "VBR", "VNQ", "XLF",
    "IJH", "IJR", "AGG", "BND", "VCIT", "VCSH", "SGOV", "GLD", "EFA", "EEM",
}

DIP_THRESHOLD_PCT = -4.0
DIP_LOOKBACK_DAYS = 5
TARGET_DELTA = 0.15
TARGET_DTE = 7
MIN_DTE = 3
MAX_DTE = 14
TAKE_PROFIT_PCT = 0.5
MIN_OPEN_INTEREST = 20
STOCK_WIDTH_PCT = 0.02
RV_LOOKBACK_DAYS = 20
TRADING_DAYS_PER_YEAR = 252


def is_etf(ticker):
    return ticker.upper() in ETF_TICKERS


def resolve_width(ticker, price, width_mode="auto", fixed_width=None, width_pct=STOCK_WIDTH_PCT):
    """Dollar width for the spread.

    auto:  ETFs use the $5 (<$100) / $10 tier; stocks use ~2% of spot rounded
           to the nearest dollar, which keeps the width comparable to the
           backtest instead of giving a $60 stock a 8%-wide spread.
    tier:  always the ETF $5/$10 price tier.
    pct:   always a fixed percentage of spot.
    fixed: the explicit --fixed-spread-width (falls back to the tier).
    """
    if width_mode == "fixed":
        if fixed_width and fixed_width > 0:
            return float(fixed_width)
        return ps._resolve_fixed_width(None, price)
    if width_mode == "tier":
        return ps._resolve_fixed_width(None, price)
    if width_mode == "pct":
        return max(1.0, round(price * width_pct))
    if is_etf(ticker):
        return ps._resolve_fixed_width(None, price)
    return max(1.0, round(price * width_pct))


def realized_vol_pct(closes, lookback=RV_LOOKBACK_DAYS):
    """Annualized realized volatility from daily closes, in percent."""
    if len(closes) < lookback + 1:
        return None
    rets = [closes[i] / closes[i - 1] - 1.0 for i in range(len(closes) - lookback, len(closes))]
    mean = sum(rets) / len(rets)
    variance = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
    return math.sqrt(variance * TRADING_DAYS_PER_YEAR) * 100.0


def evaluate_dip(closes, threshold_pct=DIP_THRESHOLD_PCT, lookback_days=DIP_LOOKBACK_DAYS):
    """Trailing-return signal on a list of closes (oldest first).

    Returns None when there aren't enough bars. Otherwise a dict with the
    trailing return, whether it clears the threshold, how many consecutive
    sessions the condition has been true (1 = fresh signal), and the last
    five daily returns for display.
    """
    if not closes or len(closes) < lookback_days + 1:
        return None

    last = len(closes) - 1
    ret5 = (closes[last] / closes[last - lookback_days] - 1.0) * 100.0

    streak = 0
    idx = last
    while idx >= lookback_days:
        r = (closes[idx] / closes[idx - lookback_days] - 1.0) * 100.0
        if r <= threshold_pct:
            streak += 1
            idx -= 1
        else:
            break

    path = [
        (closes[k] / closes[k - 1] - 1.0) * 100.0
        for k in range(last - lookback_days + 1, last + 1)
    ]

    return {
        "ret5_pct": ret5,
        "is_signal": ret5 <= threshold_pct,
        "streak_days": streak,
        "is_new_signal": ret5 <= threshold_pct and streak == 1,
        "to_trigger_pct": ret5 - threshold_pct,
        "daily_path_pct": path,
    }


def fetch_history(ticker, period="6mo"):
    if ps.yf is None:
        raise RuntimeError("yfinance unavailable")
    ps.throttle_yfinance()
    history = ps.yf.Ticker(ps._yf_symbol(ticker)).history(period=period, auto_adjust=True)
    if history is None or history.empty:
        raise RuntimeError("no price history returned")
    history = history.dropna(subset=["Close"])
    if history.empty:
        raise RuntimeError("no usable closes returned")
    return history


def scan_ticker(ticker, threshold_pct=DIP_THRESHOLD_PCT, lookback_days=DIP_LOOKBACK_DAYS,
                live_price=False):
    """One watchlist name: price/return signal plus the context the report needs."""
    history = fetch_history(ticker)
    closes = [float(x) for x in history["Close"]]
    signal = evaluate_dip(closes, threshold_pct=threshold_pct, lookback_days=lookback_days)
    if signal is None:
        raise RuntimeError(f"need at least {lookback_days + 1} closes, got {len(closes)}")

    price = float(closes[-1])
    if live_price:
        refreshed = ps.fetch_live_price(ticker)
        if refreshed:
            price = refreshed

    signal.update({
        "ticker": ticker.upper(),
        "as_of": history.index[-1].date().isoformat(),
        "price": price,
        "rv20_pct": realized_vol_pct(closes),
        "asset_class": "ETF" if is_etf(ticker) else "Stock",
    })
    return signal


def _width_retry_ladder(target_width):
    """Widths to try, widest first: the target, half the target, then $1.

    A delta-perfect short strike can still produce a non-positive credit if
    the arithmetic long leg sits on a wide bid/ask or a dead strike. Rather
    than reporting "no plan" on a valid signal, step down to a narrower
    spread that can actually be opened. The ladder stops at $1, the narrowest
    useful defined-risk structure.
    """
    candidates = []
    for width in (float(target_width), round(float(target_width) / 2, 2), 1.0):
        if width >= 1.0 and width not in candidates:
            candidates.append(width)
    return candidates


def build_trade_plan(ticker, price, rv20_pct, asset_class="Stock",
                     dte_target=TARGET_DTE, min_dte=MIN_DTE, max_dte=MAX_DTE,
                     target_delta=TARGET_DELTA, width_mode="auto",
                     fixed_width=None, width_pct=STOCK_WIDTH_PCT,
                     min_open_interest=MIN_OPEN_INTEREST,
                     take_profit_pct=TAKE_PROFIT_PCT, check_earnings=True,
                     risk_free_rate=ps.RISK_FREE_RATE):
    """Concrete put-credit-spread suggestion for one ticker, from the live chain."""
    requested_width = resolve_width(ticker, price, width_mode=width_mode,
                                    fixed_width=fixed_width, width_pct=width_pct)

    snapshot = None
    reason = None
    width_used = requested_width
    attempted = []
    reasons = []
    for width_used in _width_retry_ladder(requested_width):
        attempted.append(width_used)
        snapshot, reason = ps.fetch_weekly_option_snapshot(
            ticker, price, "put_credit_spread", rv20_pct,
            short_strike_method="delta",
            short_target_delta=target_delta,
            spread_width_mode="fixed",
            fixed_spread_width=width_used,
            risk_free_rate=risk_free_rate,
            min_open_interest=min_open_interest,
            asset_type=asset_class,
            soft_target_days=dte_target,
            min_dte_days=min_dte,
            max_dte_days=max_dte,
        )
        if snapshot is not None:
            break
        reasons.append(f"${width_used:g} wide: {reason}")

    if snapshot is None:
        detail = "; ".join(reasons) if reasons else reason
        return None, f"no fillable width ({detail})"

    credit = snapshot["net_credit"]
    plan = dict(snapshot)
    plan.update({
        "ticker": ticker.upper(),
        "spot": round(price, 2),
        "requested_width_dollars": round(requested_width, 2),
        "target_width_dollars": round(width_used, 2),
        "width_retry_used": width_used != requested_width,
        "width_attempts": attempted,
        "credit_per_contract": round(credit * 100, 2),
        "max_loss_per_contract": round(snapshot["max_loss"] * 100, 2),
        "take_profit_pct": take_profit_pct,
        "take_profit_exit_price": round(credit * (1.0 - take_profit_pct), 2),
        "take_profit_profit_per_contract": round(credit * take_profit_pct * 100, 2),
    })

    plan["earnings_within_expiry"] = None
    plan["earnings_date"] = None
    # ETFs have no earnings calendar; asking yfinance for one just produces a
    # 404 noise line for every fund in the watchlist.
    if check_earnings and asset_class != "ETF":
        try:
            has_earnings, earnings_date = ps.has_earnings_within(
                ticker, days=snapshot.get("days_to_expiration", dte_target)
            )
            plan["earnings_within_expiry"] = has_earnings
            plan["earnings_date"] = earnings_date.isoformat() if earnings_date else None
        except Exception as exc:  # fail open -- same policy as the screener
            warning(f"{ticker}: earnings check failed: {exc}")

    return plan, None


def scan(watchlist=None, threshold_pct=DIP_THRESHOLD_PCT,
         lookback_days=DIP_LOOKBACK_DAYS, live_price=False, plan_all=False,
         **plan_kwargs):
    """Scan every ticker, attach a plan to signals (and to all with plan_all)."""
    watchlist = [t.strip().upper() for t in (watchlist or DEFAULT_WATCHLIST) if t.strip()]
    results = []

    for ticker in watchlist:
        try:
            row = scan_ticker(
                ticker, threshold_pct=threshold_pct,
                lookback_days=lookback_days, live_price=live_price,
            )
        except Exception as exc:
            results.append({"ticker": ticker, "error": str(exc)})
            continue

        if row["is_signal"] or plan_all:
            plan, reason = build_trade_plan(
                ticker, row["price"], row["rv20_pct"],
                asset_class=row["asset_class"], **plan_kwargs,
            )
            row["plan"] = plan
            row["plan_error"] = reason
        results.append(row)

    return results


def _status(row):
    if row.get("error"):
        return "ERROR"
    if not row["is_signal"]:
        return "-"
    if row["streak_days"] <= 1:
        return "SIGNAL (new)"
    return f"SIGNAL day {row['streak_days']}"


def print_report(results, threshold_pct=DIP_THRESHOLD_PCT, lookback_days=DIP_LOOKBACK_DAYS,
                 target_delta=TARGET_DELTA, alert_only=False, regime=None):
    signals = [r for r in results if r.get("is_signal")]
    errors = [r for r in results if r.get("error")]

    if regime:
        print(cf.format_regime_report(regime))
        print()

    if not alert_only:
        print(f"{lookback_days}-session return <= {threshold_pct:+.1f}% -> "
              f"{target_delta:g}-delta put credit spread "
              f"(entry after the close of the signal day)")
        print()
        header = (f"{'TICKER':<7}{'PRICE':>9}{'5D %':>8}{'STATUS':>17}"
                  f"{'TO TRIGGER':>12}{'RV20':>7}")
        print(header)
        print("-" * len(header))
        for row in results:
            ticker = row["ticker"]
            if row.get("error"):
                print(f"{ticker:<7}{'--':>9}{'--':>8}{'ERROR':>17}"
                      f"{row['error'][:46]}")
                continue
            status = _status(row)
            need = "-" if row["is_signal"] else f"{row['to_trigger_pct']:.2f} pts"
            rv = f"{row['rv20_pct']:.1f}%" if row.get("rv20_pct") else "n/a"
            print(f"{ticker:<7}{row['price']:>9.2f}{row['ret5_pct']:>+8.2f}"
                  f"{status:>17}{need:>12}{rv:>7}")
        print()

    if errors and alert_only:
        for row in errors:
            print(f"{row['ticker']}: ERROR {row['error']}")

    if not signals:
        print(f"No signals today: no watchlist name is <= {threshold_pct:+.1f}% "
              f"over {lookback_days} sessions.")
        return

    print(f"{len(signals)} signal(s):")
    if regime and regime["verdict"] != cf.VERDICT_NORMAL:
        print(f"  regime note: {regime['verdict']} -- {regime['recommendation']}")
    print()
    for row in sorted(signals, key=lambda r: r["ret5_pct"]):
        _print_plan(row)


def _print_plan(row):
    ticker = row["ticker"]
    fresh = "NEW" if row["streak_days"] <= 1 else f"day {row['streak_days']} of the same selloff"
    path = " ".join(f"{x:+.2f}%" for x in row["daily_path_pct"])
    print(f"{ticker}  {row['as_of']}  close {row['price']:.2f}  "
          f"5d {row['ret5_pct']:+.2f}%  ({fresh})")
    print(f"  daily path: {path}   RV20 {row.get('rv20_pct') or 0:.1f}%")

    if row.get("plan_error"):
        print(f"  no spread plan: {row['plan_error']}")
        print()
        return

    plan = row.get("plan")
    if not plan:
        print("  no spread plan (option chain unavailable)")
        print()
        return

    iv = plan.get("implied_volatility_pct")
    iv_text = f"{iv}%" if iv is not None else "n/a"
    print(f"  expiry {plan['expiration']} ({plan['days_to_expiration']}d)   "
          f"IV {iv_text}   RV20 {row.get('rv20_pct') or 0:.1f}%")
    width_note = ""
    if plan.get("width_retry_used"):
        width_note = (f"   (narrowed from ${plan['requested_width_dollars']:.2f}"
                      f" to keep the credit fillable)")
    print(f"  SELL {plan['short_strike']:g}P / BUY {plan['long_strike']:g}P   "
          f"width ${plan['spread_width']:.2f}{width_note}")
    ror = plan.get("return_on_risk_pct")
    ror_text = f"{ror:.1f}%" if ror is not None else "n/a"
    print(f"  credit ${plan['net_credit']:.2f} (mid ${plan['mid_credit']:.2f})   "
          f"max loss ${plan['max_loss']:.2f}   "
          f"RoR {ror_text}   breakeven {plan['breakeven']:.2f}")
    prob = plan.get("confidence_pct")
    prob_text = f"{prob}%" if prob is not None else "n/a"
    print(f"  short delta {plan.get('short_delta')}   "
          f"OTM {plan.get('short_otm_pct')}%   "
          f"{plan.get('short_sigma_distance')} sigma   "
          f"ProbOTM {prob_text}")
    print(f"  OI short {plan['short_open_interest']} / long {plan['long_open_interest']}   "
          f"credit/contract ${plan['credit_per_contract']:.2f}   "
          f"max loss/contract ${plan['max_loss_per_contract']:.2f}")
    print(f"  TP{int(plan['take_profit_pct'] * 100)}: buy back at "
          f"${plan['take_profit_exit_price']:.2f} -> "
          f"+${plan['take_profit_profit_per_contract']:.2f}/contract")

    if plan.get("earnings_within_expiry") is True:
        print(f"  WARNING: earnings {plan.get('earnings_date')} falls inside this "
              f"expiration -- the spread was not priced for that event")
    elif plan.get("earnings_within_expiry") is False:
        print("  earnings inside expiry: no")
    print()


def build_payload(results, threshold_pct=DIP_THRESHOLD_PCT,
                  lookback_days=DIP_LOOKBACK_DAYS, regime=None, **settings):
    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "rule": {
            "lookback_days": lookback_days,
            "threshold_pct": threshold_pct,
            "entry": "close of the signal day",
        },
        "settings": settings,
        "regime": regime,
        "results": results,
        "signal_count": sum(1 for r in results if r.get("is_signal")),
    }


def _split_tickers(value):
    if not value:
        return None
    return [t.strip().upper() for t in value.split(",") if t.strip()]


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Daily '-4% over 5 days -> 15-delta put credit spread' scanner "
                    "for a validated watchlist of low-vol dividend stocks and ETFs."
    )
    parser.add_argument("--tickers", default=None,
                        help="Comma-separated override for the watchlist "
                             f"(default: {','.join(DEFAULT_WATCHLIST)})")
    parser.add_argument("--threshold", type=float, default=DIP_THRESHOLD_PCT,
                        help="Trailing-return trigger in percent (default -4.0; "
                             "signals when return <= this)")
    parser.add_argument("--lookback", type=int, default=DIP_LOOKBACK_DAYS,
                        help="Sessions in the trailing return (default 5)")
    parser.add_argument("--dte", type=int, default=TARGET_DTE,
                        help="Soft target days-to-expiration (default 7)")
    parser.add_argument("--min-dte", type=int, default=MIN_DTE,
                        help="Earliest acceptable expiration in days (default 3)")
    parser.add_argument("--max-dte", type=int, default=MAX_DTE,
                        help="Latest acceptable expiration in days (default 14)")
    parser.add_argument("--delta", type=float, default=TARGET_DELTA,
                        help="Target absolute delta of the short put (default 0.15)")
    parser.add_argument("--width-mode", choices=["auto", "tier", "pct", "fixed"],
                        default="auto",
                        help="Spread width: auto (ETF $5/$10 tier, stocks 2%% of "
                             "spot), tier, pct, or fixed (default auto)")
    parser.add_argument("--fixed-spread-width", type=float, default=None,
                        help="Dollar width for --width-mode fixed")
    parser.add_argument("--width-pct", type=float, default=STOCK_WIDTH_PCT,
                        help="Fraction of spot for --width-mode pct/auto stocks "
                             "(default 0.02)")
    parser.add_argument("--min-open-interest", type=int, default=MIN_OPEN_INTEREST,
                        help="Minimum open interest on both legs (default 20)")
    parser.add_argument("--take-profit-pct", type=float, default=TAKE_PROFIT_PCT,
                        help="Profit target as a fraction of credit (default 0.50)")
    parser.add_argument("--risk-free-rate", type=float, default=ps.RISK_FREE_RATE,
                        help="Risk-free rate for delta/ProbOTM math (default 0.045)")
    parser.add_argument("--plan-all", action="store_true",
                        help="Build a spread plan for every ticker, not just signals "
                             "(slower: one option-chain pull per name)")
    parser.add_argument("--live-price", action="store_true",
                        help="Refresh the spot with a live quote instead of using "
                             "the last daily close")
    parser.add_argument("--no-earnings-check", action="store_true",
                        help="Skip the earnings-inside-expiry check")
    parser.add_argument("--alert-only", action="store_true",
                        help="Only print signals, no watchlist status table")
    parser.add_argument("--regime", dest="regime", action="store_true",
                        help="Print the crash-filter / market-regime block "
                             "(one extra bulk yfinance pull)")
    parser.add_argument("--no-regime", dest="regime", action="store_false",
                        help="Skip the market-regime block")
    parser.set_defaults(regime=False)
    parser.add_argument("--json", action="store_true",
                        help="Emit JSON instead of the text report")
    parser.add_argument("--db-path", default=DB_NAME,
                        help="Accepted for interface consistency; the scanner uses "
                             "live yfinance data, not stored analytics")
    args = parser.parse_args(argv)

    watchlist = _split_tickers(args.tickers)

    regime = None
    if args.regime:
        try:
            regime = cf.fetch_regime()
        except Exception as exc:
            print(f"warning: market regime unavailable: {exc}", file=sys.stderr)

    results = scan(
        watchlist=watchlist,
        threshold_pct=args.threshold,
        lookback_days=args.lookback,
        live_price=args.live_price,
        plan_all=args.plan_all,
        dte_target=args.dte,
        min_dte=args.min_dte,
        max_dte=args.max_dte,
        target_delta=args.delta,
        width_mode=args.width_mode,
        fixed_width=args.fixed_spread_width,
        width_pct=args.width_pct,
        min_open_interest=args.min_open_interest,
        take_profit_pct=args.take_profit_pct,
        check_earnings=not args.no_earnings_check,
        risk_free_rate=args.risk_free_rate,
    )

    settings = {
        "dte_target": args.dte,
        "min_dte": args.min_dte,
        "max_dte": args.max_dte,
        "target_delta": args.delta,
        "width_mode": args.width_mode,
        "width_pct": args.width_pct,
        "fixed_spread_width": args.fixed_spread_width,
        "min_open_interest": args.min_open_interest,
        "take_profit_pct": args.take_profit_pct,
        "live_price": args.live_price,
    }

    if args.json:
        print(json.dumps(
            build_payload(results, args.threshold, args.lookback,
                          regime=regime, **settings),
            indent=2, default=str,
        ))
    else:
        print_report(results, args.threshold, args.lookback,
                     target_delta=args.delta, alert_only=args.alert_only,
                     regime=regime)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
