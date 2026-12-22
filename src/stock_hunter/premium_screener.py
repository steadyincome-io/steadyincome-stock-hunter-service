"""Weekly options premium-selling screener.

Reads the analytics already computed by the pipeline (risk/quality/distress/
insider/drawdown scores) to build an "avoid list" of names too dangerous to
sell short-dated options against, then narrows survivors by:

1. Upcoming-earnings exclusion (an earnings print inside the option's life is
   the single most common way a short-premium trade blows up).
2. A live yfinance options-chain pull for the nearest weekly expiration,
   picking a near-the-money contract and comparing its implied volatility to
   trailing realized volatility (from stored price_history) as a rough
   "is premium rich enough to bother selling" signal.
3. A correlation check across survivors (using stored price_history) so the
   final candidate list isn't 10 names that all move together.

This is a screening aid, not a trade-execution or profit-guarantee tool: it
has no view on macro risk, broad-market direction, or true options-market
liquidity (bid/ask spread and open interest are reported but not scored).

Usage:
    PYTHONPATH=src python -m stock_hunter.premium_screener
    PYTHONPATH=src python -m stock_hunter.premium_screener --strategy cash_secured_put
    PYTHONPATH=src python -m stock_hunter.premium_screener --strategy covered_call --max-picks 8
    PYTHONPATH=src python -m stock_hunter.premium_screener --ignore-fomc-gate
"""
import argparse
import math
import sqlite3
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd

from .schema import DB_NAME
from .logger import banner, step, info, success, warning, error
from .ai_narrative import score_news_sentiment
from .yfinance_throttle import throttle_yfinance

try:
    import yfinance as yf
except Exception:
    yf = None

# ---- avoid-list thresholds -------------------------------------------------
RISK_SCORE_AVOID_THRESHOLD = 65
# Insider selling is deliberately NOT a hard avoid-list criterion (see
# get_insider_selling_summary) -- it's shown informationally on the report
# instead, since it correlates weakly with near-term price direction for
# this mega-cap-only universe.
EIGHT_K_LOOKBACK_DAYS = 180
EARNINGS_LOOKAHEAD_DAYS = 7
CORRELATION_LOOKBACK_DAYS = 90
CORRELATION_MAX_THRESHOLD = 0.70

# ---- option-leg selection ---------------------------------------------------
# How far out-of-the-money to target the short leg: below current price for
# puts (cash_secured_put, put_credit_spread), above current price for calls
# (covered_call). 5% is a common starting point for short-dated premium
# selling; adjust via --short-otm-pct for a more/less aggressive strike.
SHORT_LEG_OTM_PCT = 0.05
# put_credit_spread only: the protective long leg's distance from the short
# leg is sized dynamically off the short leg's own IV -- a stock priced to
# move a lot over the trade's life gets a wider spread than one priced to
# barely move, rather than the same width regardless of volatility. Formula:
# expected_move = short_strike * (IV/100) * sqrt(days_to_expiration/365)
# (the standard 1-standard-deviation "expected move" used across the options
# industry), then width_target = expected_move * EXPECTED_MOVE_WIDTH_FRACTION.
# 0.35 is a judgment call, not derived from a backtest -- roughly matches the
# old fixed 2-strike default for a "normal" ~30% IV name, while scaling up
# for genuinely high-IV names and down for low-IV ones. Walks the real chain
# outward from the short strike until this dollar target is met (minimum 1
# strike away, always), so it's never a fractional/impossible width.
EXPECTED_MOVE_WIDTH_FRACTION = 0.35
# Fallback only, used when IV data is missing for the short leg (rare) --
# same "how many strikes away" mechanism this project used before dynamic
# width existed.
SPREAD_WIDTH_STRIKES = 2
# put_credit_spread only: hard ceiling on per-contract max loss (dollars, i.e.
# real trading dollars -- one contract = 100 shares -- not the per-share
# figures the rest of this module works in internally). None (default) = no
# cap, width is whatever the expected-move formula above says. When set, this
# overrides that formula: the spread gets narrowed one strike at a time,
# regardless of what --expected-move-width-fraction targeted, until max loss
# fits under the cap or the narrowest possible (1-strike) spread is reached.
# This exists because wider != proportionally more premium -- the long leg
# gets cheaper as it moves further OTM, so extra width adds much less credit
# than it adds to max loss (return_on_risk_pct actually gets worse, not
# better, the wider you go). A ratio-based nudge (return_potential in
# EDGE_SCORE_WEIGHTS) discourages this but doesn't cap it outright -- this
# does, as an explicit position-sizing guardrail ("never let one trade lose
# more than $X") rather than a ranking preference.
MAX_LOSS_DOLLARS_CAP = None

# ---- short-strike selection -------------------------------------------------
# How the short leg's strike is chosen. "otm_pct" preserves the original
# behaviour (a flat --short-otm-pct below/above spot). "sigma" targets a strike
# N standard deviations out using the chain's ATM implied volatility -- the
# same percentage distance is a very different real-world risk on a 20%-IV
# name than on a 60%-IV one. "delta" targets a Black-Scholes delta directly,
# using each strike's own IV, which is the convention options desks quote.
SHORT_STRIKE_METHOD = "otm_pct"  # otm_pct | sigma | delta
SHORT_TARGET_SIGMA = 1.0
SHORT_TARGET_DELTA = 0.15

# ---- fixed-width / ETF spread mode -----------------------------------------
# "expected_move" keeps the original IV-scaled width. "fixed" uses
# --fixed-spread-width for every ticker. "etf" applies the fixed width only to
# ETFs (universe.asset_type == "ETF") and the expected-move width to stocks,
# because broad-index chains have wide strike spacing and deep-OTM strikes
# with thin open interest, where the IV-scaled width tends to land on an
# untradeable long leg. In fixed/ETF mode the long leg is chosen by open
# interest inside a tolerance band around the target width, not by exact
# arithmetic distance.
SPREAD_WIDTH_MODE = "expected_move"  # expected_move | fixed | etf
FIXED_SPREAD_WIDTH = None  # dollars; None -> auto tier (see ETF_WIDTH_*)
ETF_WIDTH_SMALL = 5.0
ETF_WIDTH_LARGE = 10.0
ETF_WIDTH_PRICE_CUTOFF = 100.0
# How far around the target width a long strike may sit and still be
# considered when picking the leg with the best open interest.
LONG_LEG_WIDTH_TOLERANCE = 0.25

# ---- single-leg strike walk-in (cash_secured_put / covered_call) ----------
# --short-otm-pct is only a STARTING point for single-leg strategies: broad,
# liquid names (e.g. VOO) can have a literal $0.00 bid at a 5%-OTM strike --
# not conservatively priced, just not tradeable at any price. Rather than
# reporting a dead $0 premium, _walk_to_viable_strike steps one strike at a
# time toward the money (never crossing into it) until the bid clears this
# floor (as a fraction of the strike price), or the money is reached first.
MIN_PREMIUM_PCT_OF_STRIKE = 0.005  # 0.5% of strike (the ROI% column) -- floor for "worth collecting"
MAX_STRIKE_WALK_STEPS = 15

# ---- expiration window (weekly-style single-leg trades) -------------------
# 10 days is the soft/preferred target; 4 and 20 are the hard floor/ceiling.
# Widened from a flat 4-10 day window so a ticker whose near-term expirations
# all price too thin (see MIN_PREMIUM_PCT_OF_STRIKE) can retry a later
# expiration's larger premium instead of being dropped outright.
SOFT_TARGET_DAYS = 10
MIN_DTE_DAYS = 4
MAX_DTE_DAYS = 20

# ---- trend filter -------------------------------------------------------
# Require price above its trailing SMA for bullish/neutral strategies (you
# want the stock to stay flat-to-up), sourced from stored price_history.
TREND_FAST_SMA_PERIOD = 20
SMA_TREND_FILTER_PERIOD = 50
# Pullback filter for bullish premium-selling entries:
# prefer names that are currently pulling back toward 20DMA support rather
# than names that have just run straight up and are extended.
PULLBACK_LOOKBACK_DAYS = 10
PULLBACK_DROP_MIN_PCT = 1.0
PULLBACK_DROP_MAX_PCT = 3.0
PULLBACK_SMA20_DISTANCE_MAX_PCT = 1.5

# ---- probability-of-profit model -----------------------------------------
# Approximate short-term risk-free rate used in the Black-Scholes probability
# estimate below. Not fetched live; adjust via --risk-free-rate if it drifts.
RISK_FREE_RATE = 0.045

# ---- macro/regime filters ---------------------------------------------------
# These gate the ENTIRE run for bullish/neutral strategies (require_uptrend),
# not individual tickers -- no amount of stock-picking protects a single-name
# short-premium position from a genuine systemic shock, so instead of trying
# to score "recession risk" per ticker, we just refuse to open new bullish/
# neutral trades when the broad market itself is unhealthy.
MARKET_INDEX_TICKER = "SPY"
MARKET_SMA_PERIOD = 200  # standard "bull vs. bear market" threshold
VIX_TICKER = "^VIX"
VIX_PAUSE_THRESHOLD = 30  # elevated/crisis-level volatility

# FOMC rate-decision gate: same "gate the whole run" idea as the market
# regime/VIX checks above, but applied to EVERY strategy including
# covered_call (require_uptrend=False), not just bullish/neutral ones -- a
# rate-decision gap risk threatens a short premium position on either side
# of the market (short put OR short call), unlike the SMA/VIX checks which
# are specifically about protecting bullish/neutral entries from a bear
# market. Deliberately does NOT try to model hike-vs-cut sentiment/direction
# -- that needs a live data feed (CME FedWatch, fed funds futures) to do
# reliably, and even then "hike -> stocks down" is often wrong in practice
# (moves are usually priced in ahead of the meeting; the surprise relative to
# consensus matters far more than the raw direction). This only flags
# elevated event-risk/volatility during the option's life, the same
# treatment has_earnings_within() already gives an earnings print -- just
# applied market-wide instead of per-ticker.
# Decision-day dates (the second day of each 2-day meeting, when the rate
# decision is announced) per the Fed's published calendar as of this
# writing -- update this list when the Fed publishes a new year's calendar
# (typically the prior autumn), and periodically re-verify: an occasional
# meeting date does get rescheduled.
FOMC_MEETING_DATES = {
    date(2025, 1, 29), date(2025, 3, 19), date(2025, 5, 7), date(2025, 6, 18),
    date(2025, 7, 30), date(2025, 9, 17), date(2025, 10, 29), date(2025, 12, 10),
    date(2026, 1, 28), date(2026, 3, 18), date(2026, 4, 29), date(2026, 6, 17),
    date(2026, 7, 29), date(2026, 9, 16), date(2026, 10, 28), date(2026, 12, 9),
    date(2027, 1, 27), date(2027, 3, 17), date(2027, 4, 28), date(2027, 6, 9),
    date(2027, 7, 28), date(2027, 9, 15), date(2027, 10, 27), date(2027, 12, 8),
}
# Matches _find_weekly_expiration's MIN_DTE_DAYS-MAX_DTE_DAYS window -- a
# meeting further out than the widest weekly expiration this screener would
# pick isn't actually inside any option's life yet.
FOMC_LOOKAHEAD_DAYS = MAX_DTE_DAYS

# ---- day-of-week entry backtest (informational, opt-in) -------------------
# yfinance only provides intraday bars for the trailing ~60 days, so a 5-year
# lookback can only use daily OHLC -- there is no way to know what a stock was
# doing at, say, 2pm on a Tuesday three years ago. This backtest is therefore
# a day-level approximation: "entering on a Tuesday/Wednesday" uses that day's
# close as the hypothetical strike reference, and "breached before expiration"
# checks the daily low (puts) / high (calls) against that strike through the
# next weekly-style expiration, not a specific intraday hour.
DAY_OF_WEEK_BACKTEST_YEARS = 5
_BACKTEST_ENTRY_WEEKDAYS = {1: "Tuesday", 2: "Wednesday"}  # datetime.weekday(): Mon=0

# ---- liquidity filter ---------------------------------------------------
# ~100 open interest is the widely-cited practitioner threshold for options
# sellers (below it, bid/ask spreads commonly blow out past 10-20% of the
# option's value and closing a position can be difficult at a fair price).
# Lowered to 20 deliberately to admit thinner names -- fills are still
# possible below 100, just less reliably at a fair price, and thin OI here
# is a liquidity *warning*, not a hard fill guarantee either way. Applies to
# every leg (both legs of a spread must individually clear the bar).
MIN_OPEN_INTEREST = 20

# ---- short interest (informational; scored only for calls-side strategies) --
# Short interest is a genuinely two-sided signal, not simply "more downside
# risk": if short sellers get squeezed, they buy back shares, which pushes
# the price UP -- bad for a short call (covered_call), but actually favorable
# for a short put (pushes price away from the strike). The bearish-thesis-is-
# right risk on the put side is real too, but it's directionally ambiguous
# enough that we don't score it -- only display it. 10% of float is a common
# practitioner line for "elevated" (GME-style squeeze candidates are well
# above this; most large-caps sit under 2-3%).
SHORT_INTEREST_ELEVATED_THRESHOLD = 0.10

STRATEGIES = {
    "cash_secured_put": {
        "description": "Sell a put on a name you'd be happy to own at a lower price.",
        "option_side": "puts",
        "min_quality_score": 55,
        "prefer_drawdown_opportunity": True,
        "require_uptrend": True,
    },
    "put_credit_spread": {
        "description": "Defined-risk put spread; slightly lower quality bar since you don't want assignment.",
        "option_side": "puts",
        "min_quality_score": 40,
        "prefer_drawdown_opportunity": True,
        "require_uptrend": True,
    },
    "covered_call": {
        "description": "Sell a call against a name you hold or want moderate, capped upside on.",
        "option_side": "calls",
        "min_quality_score": 55,
        "prefer_drawdown_opportunity": False,
        # Not trend-gated: a covered call is often written specifically to
        # generate income on a name that's lagging while you wait it out.
        "require_uptrend": False,
    },
}


def _connect(db_path):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def get_insider_selling_summary(conn, ticker, days_back=EIGHT_K_LOOKBACK_DAYS):
    """Informational only -- NOT used to exclude candidates. Insider-selling
    volume/breadth turned out to correlate weakly with near-term price
    direction for this mega-cap-only universe (executives are paid largely
    in equity, so routine diversification sales are common regardless of
    outlook), so it's surfaced for the trader to eyeball rather than used
    as a filter. Returns distinct open-market sellers, total dollar value
    sold, and the single largest sale in the trailing window."""
    cutoff = (datetime.now() - timedelta(days=days_back)).strftime("%Y-%m-%d")
    cursor = conn.cursor()
    cursor.execute("""
        SELECT COUNT(DISTINCT insider_name), COALESCE(SUM(total_value), 0), COALESCE(MAX(total_value), 0)
        FROM insider_trades
        WHERE ticker = ? AND code = 'S' AND filing_date >= ?
    """, (ticker, cutoff))
    sellers, total_value, max_sale = cursor.fetchone()
    return {
        "insider_sellers": sellers or 0,
        "insider_sale_value": total_value or 0.0,
        "insider_largest_sale": max_sale or 0.0,
    }


def build_avoid_list(conn):
    """Hard excludes: elevated financial distress, any bankruptcy-related 8-K,
    or top-quartile risk score. Insider selling is intentionally NOT a hard
    exclude here -- see get_insider_selling_summary for why -- but it still
    contributes a small weight inside daily_snapshot.risk_score itself, so
    it isn't entirely ignored, just not treated as disqualifying on its own."""
    cutoff = (datetime.now() - timedelta(days=EIGHT_K_LOOKBACK_DAYS)).strftime("%Y-%m-%d")
    cursor = conn.cursor()

    avoid = {}

    cursor.execute("""
        SELECT ticker, risk_level FROM distress_scores
        WHERE risk_level = 'Material solvency concerns'
    """)
    for row in cursor.fetchall():
        avoid[row["ticker"]] = "Material solvency concerns (distress model)"

    cursor.execute("""
        SELECT DISTINCT ticker FROM eight_k_events
        WHERE is_bankruptcy_related = 1 AND filing_date >= ?
    """, (cutoff,))
    for row in cursor.fetchall():
        avoid[row["ticker"]] = "Bankruptcy-related 8-K in trailing window"

    cursor.execute("""
        SELECT ticker, risk_score FROM daily_snapshot
    """)
    for row in cursor.fetchall():
        ticker = row["ticker"]
        if ticker in avoid:
            continue
        if row["risk_score"] is not None and row["risk_score"] >= RISK_SCORE_AVOID_THRESHOLD:
            avoid[ticker] = f"Risk score {row['risk_score']} >= {RISK_SCORE_AVOID_THRESHOLD}"

    return avoid


def load_all_active_candidates(conn):
    """Every active stock and ETF, regardless of whether it's eligible for
    options screening -- a LEFT JOIN so tickers with no daily_snapshot/
    drawdown_summary row yet still show up (with those fields as None) rather
    than silently disappearing, which matters for reporting a complete
    rejection list.

    Also pulls structural concentration risk (product/customer/supplier/
    geographic) from the latest 10-K -- stocks only, since ETFs don't file
    10-Ks; will be None for every ETF row, which callers should render as
    "N/A" rather than a numeric 0 (0 would misleadingly imply "verified no
    concentration" rather than "not applicable/not scored")."""
    cursor = conn.cursor()
    cursor.execute("""
        SELECT
            u.ticker, u.name, u.asset_type, u.sector,
            ds.price, ds.quality_score, ds.investment_score, ds.risk_score,
            ds.drawdown_opportunity_score, ds.insider_sentiment_score,
            ds.current_drawdown_pct, ds.dividend_yield_pct, ds.low_52w, ds.high_52w,
            ds.short_percent_of_float,
            ds.dcf_fair_value_low, ds.dcf_fair_value_base, ds.dcf_fair_value_high, ds.dcf_margin_of_safety_pct,
            dsum.avg_drawdown_pct, dsum.worst_drawdown_pct,
            conc.concentration_risk_score, conc.concentration_risk_summary, conc.concentration_risk_type
        FROM universe u
        LEFT JOIN daily_snapshot ds ON ds.ticker = u.ticker
        LEFT JOIN drawdown_summary dsum ON dsum.ticker = u.ticker
        LEFT JOIN (
            SELECT sf1.ticker, sf1.concentration_risk_score, sf1.concentration_risk_summary, sf1.concentration_risk_type
            FROM sec_financials sf1
            WHERE sf1.form_type = '10-K'
              AND sf1.filing_date = (
                  SELECT MAX(sf2.filing_date) FROM sec_financials sf2
                  WHERE sf2.ticker = sf1.ticker AND sf2.form_type = '10-K'
              )
        ) conc ON conc.ticker = u.ticker
        WHERE u.status = 'active' AND u.asset_type IN ('Stock', 'ETF')
    """)
    return [dict(row) for row in cursor.fetchall()]


# Leveraged/inverse ETFs have structural volatility decay (well documented:
# compounding daily rebalancing means NAV erodes over multi-day holds even if
# the underlying index round-trips to its starting price) that makes them
# generally unsuitable for premium-selling strategies. None are in this
# project's default universe today, but this guards against future additions
# rather than assuming the universe never changes. Detected by name pattern
# since we don't store an explicit leverage-factor field.
LEVERAGED_INVERSE_KEYWORDS = [
    "2x", "3x", "-1x", "ultrapro", "ultra ", "ultrashort", "inverse", "bear ",
    "leveraged", "daily target", "triple", "double short", "short etf",
]


def is_leveraged_or_inverse_etf(name):
    if not name:
        return False
    lower = f" {name.lower()} "
    return any(kw in lower for kw in LEVERAGED_INVERSE_KEYWORDS)


def compute_sma(conn, ticker, period=SMA_TREND_FILTER_PERIOD, live_closes=None):
    """Simple moving average of the last `period` daily closes.

    Prefers live closes when the caller supplies them (see
    fetch_live_close_series); falls back to stored price_history otherwise.
    Returns None if there isn't enough history either way.
    """
    if live_closes is not None and len(live_closes) >= period:
        return round(float(np.mean(live_closes[-period:])), 2)
    cursor = conn.cursor()
    cursor.execute("""
        SELECT close_price FROM price_history
        WHERE ticker = ? ORDER BY trade_date DESC LIMIT ?
    """, (ticker, period))
    closes = [row["close_price"] for row in cursor.fetchall()]
    if len(closes) < period:
        return None
    return round(sum(closes) / len(closes), 2)


def compute_trend_pullback_context(
    conn,
    ticker,
    fast_period=TREND_FAST_SMA_PERIOD,
    slow_period=SMA_TREND_FILTER_PERIOD,
    pullback_lookback_days=PULLBACK_LOOKBACK_DAYS,
    live_closes=None,
):
    """Returns a trend/pullback snapshot derived from daily closes.

    Uses `live_closes` (ascending, from fetch_live_close_series) when there
    are enough of them to cover the requested window, and stored price_history
    otherwise. Never mixes the two: a live window is internally consistent, so
    a dividend/split adjustment difference between Yahoo and the stored series
    can't create a fake discontinuity mid-window.

    Trend states:
      - green: price > 20DMA > 50DMA
      - yellow: price > 50DMA but below 20DMA
      - red: price < 50DMA

    Pullback states:
      - ready: trend is green, price pulled back 1-3% from the recent peak,
        sits near 20DMA support, and has started to rebound
      - extended: trend is green but the price is too far above 20DMA / the
        recent pullback is too shallow
      - wait: trend is yellow
      - rejected: trend is red

    Returns None when there isn't enough price history yet; callers should
    fail open in that case so a young ticker isn't excluded solely for
    missing trailing averages.
    """
    lookback = max(fast_period, slow_period, pullback_lookback_days)
    price_source = "stored"
    closes = []
    if live_closes is not None and len(live_closes) >= lookback:
        # Live series is oldest -> newest; the rest of this function wants
        # newest -> oldest, same as the stored query below.
        closes = [float(c) for c in live_closes[-lookback:][::-1]]
        price_source = "live"
    if not closes:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT trade_date, close_price
            FROM price_history
            WHERE ticker = ?
            ORDER BY trade_date DESC
            LIMIT ?
        """, (ticker, lookback))
        closes = [float(row["close_price"]) for row in cursor.fetchall()]
    if len(closes) < slow_period:
        return None

    latest = closes[0]
    prev_close = closes[1] if len(closes) > 1 else latest
    sma20 = round(sum(closes[:fast_period]) / fast_period, 2) if len(closes) >= fast_period else None
    sma50 = round(sum(closes[:slow_period]) / slow_period, 2)
    recent_peak = max(closes[:min(pullback_lookback_days, len(closes))])
    pullback_drop_pct = round(((recent_peak - latest) / recent_peak) * 100, 1) if recent_peak else None
    sma20_distance_pct = round(((latest - sma20) / sma20) * 100, 1) if sma20 else None
    bullish_reversal = latest > prev_close

    if latest > sma20 and sma20 > sma50:
        trend_state = "green"
        trend_label = "Green"
    elif latest > sma50:
        trend_state = "yellow"
        trend_label = "Yellow"
    else:
        trend_state = "red"
        trend_label = "Red"

    if trend_state == "green":
        in_pullback_band = (
            pullback_drop_pct is not None
            and PULLBACK_DROP_MIN_PCT <= pullback_drop_pct <= PULLBACK_DROP_MAX_PCT
        )
        near_sma20 = sma20_distance_pct is not None and abs(sma20_distance_pct) <= PULLBACK_SMA20_DISTANCE_MAX_PCT
        if in_pullback_band and near_sma20 and bullish_reversal:
            pullback_state = "ready"
            pullback_label = "Ready"
        elif pullback_drop_pct is not None and pullback_drop_pct < PULLBACK_DROP_MIN_PCT:
            pullback_state = "extended"
            pullback_label = "Extended"
        elif pullback_drop_pct is not None and pullback_drop_pct > PULLBACK_DROP_MAX_PCT:
            pullback_state = "wait"
            pullback_label = "Deeper"
        else:
            pullback_state = "wait"
            pullback_label = "Wait"
    elif trend_state == "yellow":
        pullback_state = "wait"
        pullback_label = "Wait"
    else:
        pullback_state = "rejected"
        pullback_label = "Reject"

    return {
        "sma20": sma20,
        "sma50": sma50,
        "trend_state": trend_state,
        "trend_label": trend_label,
        "pullback_state": pullback_state,
        "pullback_label": pullback_label,
        "pullback_drop_pct": pullback_drop_pct,
        "sma20_distance_pct": sma20_distance_pct,
        "recent_peak": recent_peak,
        "bullish_reversal": bullish_reversal,
        "price_source": price_source,
    }


def check_market_regime(conn, index_ticker=MARKET_INDEX_TICKER, sma_period=MARKET_SMA_PERIOD, live_closes=None):
    """Gate the whole run, not a single ticker: is the broad market itself
    healthy enough to sell bullish/neutral premium into? Compares the latest
    price for `index_ticker` against its trailing SMA.

    Both legs come from the same live series when the caller supplies one, so
    the comparison isn't today's quote against a 200-DMA whose newest point is
    up to a week old (price_history is refreshed weekly by the pipeline). Falls
    back to stored price_history when live history is unavailable.

    Returns (is_healthy, detail_dict). Fails open (treats the market as
    healthy) if data is unavailable, since blocking every run on a data
    hiccup would defeat the screener's purpose -- the detail dict still
    reports what happened so this isn't a silent assumption.
    """
    sma_source = "stored"
    if live_closes is not None and len(live_closes) >= sma_period:
        live_price = float(live_closes[-1])
        sma = round(float(np.mean(live_closes[-sma_period:])), 2)
        sma_source = "live"
    else:
        live_price = fetch_live_price(index_ticker)
        sma = compute_sma(conn, index_ticker, sma_period)

    if live_price is None or sma is None:
        return True, {
            "index": index_ticker, "price": live_price, "sma": sma, "sma_source": sma_source,
            "note": "Insufficient data to evaluate market regime; failing open (treating as healthy)",
        }
    is_healthy = live_price >= sma
    return is_healthy, {
        "index": index_ticker, "price": live_price, "sma": sma,
        "sma_period": sma_period, "sma_source": sma_source,
    }


def check_vix_level(threshold=VIX_PAUSE_THRESHOLD, vix_ticker=VIX_TICKER):
    """Systemic-stress gate: is the VIX (market's own fear gauge) elevated
    enough to warrant pausing new bullish/neutral premium sales? Fails open
    (treats VIX as calm) if the fetch fails, for the same reason as
    check_market_regime -- reported in the detail dict, not silently assumed.
    """
    vix_level = fetch_live_price(vix_ticker)
    if vix_level is None:
        return True, {"vix": None, "threshold": threshold, "note": "VIX fetch failed; failing open (treating as calm)"}
    is_calm = vix_level < threshold
    return is_calm, {"vix": vix_level, "threshold": threshold}


def check_fomc_proximity(lookahead_days=FOMC_LOOKAHEAD_DAYS):
    """Gate the whole run for EVERY strategy (unlike check_market_regime/
    check_vix_level, which only gate require_uptrend strategies): is an FOMC
    rate decision happening within the option's life? See FOMC_MEETING_DATES
    above for why this deliberately doesn't try to model hike-vs-cut
    direction, just proximity as an event-risk flag.

    Returns (is_clear, detail_dict). No fail-open case here (unlike the live
    yfinance-backed checks above) -- FOMC_MEETING_DATES is a static, locally-
    known list, not a fetch that can fail.
    """
    today = date.today()
    upcoming = sorted(d for d in FOMC_MEETING_DATES if today <= d <= today + timedelta(days=lookahead_days))
    if not upcoming:
        return True, {"next_meeting": None}
    return False, {"next_meeting": upcoming[0], "days_away": (upcoming[0] - today).days}


def rank_and_filter_pool(conn, all_rows, avoid_list, strategy_key, pool_size, sma_period=SMA_TREND_FILTER_PERIOD, live_series=None):
    """Split all active stocks into an eligible, ranked pool (up to pool_size,
    or the entire eligible set when pool_size is 0/None -- no cap) and a
    rejections dict {ticker: reason} covering everyone else: avoid-list hits,
    missing snapshot data, below the strategy's quality bar, below its trend
    filter (for strategies that require one), or ranked outside the
    evaluated pool."""
    strategy = STRATEGIES[strategy_key]
    rejections = {}
    for ticker, reason in avoid_list.items():
        rejections[ticker] = f"Avoid list: {reason}"

    eligible = []
    for row in all_rows:
        ticker = row["ticker"]
        if ticker in rejections:
            continue
        if row["asset_type"] == "ETF" and is_leveraged_or_inverse_etf(row.get("name")):
            rejections[ticker] = "Leveraged/inverse ETF -- structural volatility decay makes these unsuitable for premium selling"
            continue
        if row["price"] is None or row["quality_score"] is None:
            rejections[ticker] = "No daily_snapshot data yet (pipeline hasn't scored this ticker)"
            continue
        if row["quality_score"] < strategy["min_quality_score"]:
            rejections[ticker] = f"Quality score {row['quality_score']} below strategy minimum {strategy['min_quality_score']}"
            continue
        if strategy["require_uptrend"]:
            series = (live_series or {}).get(ticker)
            if series is not None and len(series) >= 1:
                # Keep the row's price in step with the live series so the
                # rejection text and get_price_context agree with the trend.
                row["price"] = float(series[-1])
            trend_ctx = compute_trend_pullback_context(
                conn, ticker, fast_period=TREND_FAST_SMA_PERIOD, slow_period=sma_period,
                live_closes=series,
            )
            if trend_ctx is None:
                row["trend_state"] = "unavailable"
                row["trend_label"] = "N/A"
                row["pullback_state"] = "unavailable"
                row["pullback_label"] = "N/A"
            else:
                row.update(trend_ctx)
                if trend_ctx["trend_state"] == "red":
                    rejections[ticker] = (
                        f"Price ${row['price']:.2f} below {sma_period}-day SMA (${trend_ctx['sma50']:.2f}) -- "
                        "trend filter says don't sell put spreads"
                    )
                    continue
                if trend_ctx["trend_state"] == "yellow":
                    rejections[ticker] = (
                        f"Price ${row['price']:.2f} above {sma_period}-day SMA but below {TREND_FAST_SMA_PERIOD}-day SMA "
                        f"(${trend_ctx['sma20']:.2f}) -- trend filter says wait"
                    )
                    continue
                if trend_ctx["pullback_state"] != "ready":
                    rejections[ticker] = (
                        f"Trend is green, but pullback setup is {trend_ctx['pullback_label'].lower()} "
                        f"(drop {trend_ctx['pullback_drop_pct']:.1f}% from recent peak, "
                        f"{trend_ctx['sma20_distance_pct']:+.1f}% vs {TREND_FAST_SMA_PERIOD}-day SMA) -- "
                        "waiting for a cleaner pullback/reversal"
                    )
                    continue
        eligible.append(row)

    if strategy["prefer_drawdown_opportunity"]:
        eligible.sort(key=lambda r: (r["drawdown_opportunity_score"] or 0), reverse=True)
    else:
        eligible.sort(key=lambda r: (r["investment_score"] or 0), reverse=True)

    no_cap = not pool_size or pool_size <= 0
    pool = eligible if no_cap else eligible[:pool_size]
    if not no_cap:
        for row in eligible[pool_size:]:
            rejections[row["ticker"]] = (
                f"Passed quality/avoid filters but ranked outside the top {pool_size} candidates "
                "evaluated (raise --pool-size to consider more)"
            )
    return pool, rejections


def _yf_symbol(ticker):
    """Yahoo Finance uses a hyphen where our tickers use a period (e.g. our
    'BRK.B' is Yahoo's 'BRK-B'). Without this, yfinance 404s / reports the
    ticker as delisted -- not an actual data gap, just an unnormalized
    symbol. Matches the same normalization pipeline.py already applies."""
    return ticker.replace(".", "-")


def has_earnings_within(ticker, days=EARNINGS_LOOKAHEAD_DAYS):
    """Returns (has_upcoming_earnings, earnings_date_or_None). Fails open
    (assumes no upcoming earnings) if yfinance can't answer, since blocking
    every candidate on an API hiccup would defeat the screener's purpose."""
    if yf is None:
        return False, None
    try:
        throttle_yfinance()
        calendar = yf.Ticker(_yf_symbol(ticker)).calendar
        earnings_dates = calendar.get("Earnings Date") if calendar else None
        if not earnings_dates:
            return False, None
        next_date = min(earnings_dates)
        days_out = (next_date - datetime.now().date()).days
        if 0 <= days_out <= days:
            return True, next_date
        return False, next_date
    except Exception as exc:
        warning(f"{ticker}: earnings calendar lookup failed, assuming no upcoming earnings: {exc}")
        return False, None


def _normal_cdf(x):
    """Standard normal CDF via math.erf (stdlib only, no scipy dependency)."""
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def probability_finishes_otm(option_side, spot, strike, days_to_expiration, iv_pct, risk_free_rate=RISK_FREE_RATE):
    """Black-Scholes estimate of the probability this specific contract
    expires out-of-the-money, using the contract's own implied volatility.
    For a put, that means the probability of achieving max profit on a short
    put / put credit spread (spot finishes above the strike). For a call, the
    probability of keeping the full covered-call premium (spot finishes below
    the strike).

    This is a model-based estimate, not an empirical/backtested figure -- it
    assumes lognormal returns (the Black-Scholes assumption), which is a
    simplification real markets don't perfectly obey, and it estimates the
    probability of finishing OTM at expiration specifically, not the
    probability that this strategy's actual exit rules end up profitable.
    Returns None if the inputs can't support the calculation (no time left,
    no IV, etc).
    """
    if not spot or not strike or not days_to_expiration or not iv_pct or iv_pct <= 0:
        return None
    T = days_to_expiration / 365.0
    sigma = iv_pct / 100.0
    if T <= 0 or sigma <= 0:
        return None
    try:
        d1 = (math.log(spot / strike) + (risk_free_rate + 0.5 * sigma ** 2) * T) / (sigma * math.sqrt(T))
        d2 = d1 - sigma * math.sqrt(T)
    except (ValueError, ZeroDivisionError):
        return None
    if option_side == "puts":
        prob_otm = _normal_cdf(d2)       # spot finishes above strike
    else:
        prob_otm = _normal_cdf(-d2)      # spot finishes below strike
    return round(prob_otm * 100, 1)


def _row_iv_pct(row):
    """Implied volatility for one option-chain row, as a percentage (32.5
    rather than 0.325), or None when the row has no usable IV."""
    if row is None:
        return None
    try:
        iv = row.get("impliedVolatility")
    except AttributeError:
        return None
    if iv is None or pd.isna(iv):
        return None
    iv = float(iv) * 100
    return iv if iv > 0 else None


def _atm_implied_vol_pct(table, current_price):
    """ATM implied volatility as a percentage: the usable-IV strike closest to
    spot. Used as the single reference vol for sigma-based strike selection,
    since no strike has been chosen yet at that point."""
    if table is None or table.empty or not current_price:
        return None
    usable = table[table["impliedVolatility"].notna() & (table["impliedVolatility"] > 0)]
    source = usable if not usable.empty else table
    source = source.copy()
    source["_atm_distance"] = (source["strike"] - current_price).abs()
    return _row_iv_pct(source.sort_values("_atm_distance").iloc[0])


def option_delta(option_side, spot, strike, days_to_expiration, iv_pct, risk_free_rate=RISK_FREE_RATE):
    """Absolute Black-Scholes delta (0-1) for one option. For puts this is
    N(-d1), i.e. the familiar positive magnitude of the negative delta a chain
    shows (a "15-delta put" is 0.15 here). Returns None when the inputs can't
    support the calculation."""
    if not spot or not strike or not days_to_expiration or not iv_pct or iv_pct <= 0:
        return None
    T = days_to_expiration / 365.0
    sigma = iv_pct / 100.0
    if T <= 0 or sigma <= 0 or spot <= 0 or strike <= 0:
        return None
    try:
        d1 = (math.log(spot / strike) + (risk_free_rate + 0.5 * sigma ** 2) * T) / (sigma * math.sqrt(T))
    except (ValueError, ZeroDivisionError):
        return None
    return _normal_cdf(-d1) if option_side == "puts" else _normal_cdf(d1)


def sigma_distance(spot, strike, days_to_expiration, iv_pct):
    """How many IV-implied standard deviations the strike sits away from spot
    over the option's life, using the standard expected-move formula:
    spot * IV * sqrt(days/365). This is the number that makes a "5% OTM"
    strike comparable across a 20%-IV utility and a 60%-IV growth name."""
    if not spot or not strike or not days_to_expiration or not iv_pct or iv_pct <= 0:
        return None
    move = spot * (iv_pct / 100.0) * math.sqrt(days_to_expiration / 365.0)
    if move <= 0:
        return None
    return abs(spot - strike) / move


def select_short_strike(table, current_price, days_to_expiration, option_side,
                        method=SHORT_STRIKE_METHOD, short_otm_pct=SHORT_LEG_OTM_PCT,
                        target_sigma=SHORT_TARGET_SIGMA, target_delta=SHORT_TARGET_DELTA,
                        risk_free_rate=RISK_FREE_RATE, min_open_interest=0):
    """Pick the short leg of a spread or single-leg sale.

    method="otm_pct": legacy flat-percentage strike (default, unchanged).
    method="sigma":   strike `target_sigma` expected moves OTM, using the
                      chain's ATM IV as the reference volatility.
    method="delta":   strike whose |Black-Scholes delta| is closest to
                      `target_delta`, using each strike's own IV.

    `min_open_interest`, when set, keeps the search on strikes that clear the
    liquidity floor so a delta-perfect strike nobody trades isn't selected.
    Falls back to the flat-percentage method when sigma/delta can't be
    computed (missing IV, no OTM strikes, etc).

    Returns (row, info_dict) or (None, None).
    """
    if table is None or table.empty or not current_price:
        return None, None
    table = table.sort_values("strike").reset_index(drop=True)

    otm_mask = table["strike"] < current_price if option_side == "puts" else table["strike"] > current_price
    candidates = table[otm_mask]
    if candidates.empty:
        return None, None
    if min_open_interest:
        liquid = candidates[candidates["openInterest"].fillna(0) >= min_open_interest]
        if not liquid.empty:
            candidates = liquid

    effective_method = method
    row = None

    if method == "sigma":
        atm_iv = _atm_implied_vol_pct(table, current_price)
        if atm_iv:
            move = current_price * (atm_iv / 100.0) * math.sqrt(days_to_expiration / 365.0) * target_sigma
            target_price = current_price - move if option_side == "puts" else current_price + move
            row = _pick_strike_near_target(candidates, target_price)
        else:
            effective_method = "otm_pct"
    elif method == "delta":
        scored = []
        for _, candidate in candidates.iterrows():
            delta = option_delta(
                option_side, current_price, float(candidate["strike"]),
                days_to_expiration, _row_iv_pct(candidate), risk_free_rate,
            )
            if delta is not None:
                # Tie-break by distance from spot so two equal-delta strikes
                # resolve to the one closer to the money.
                scored.append((abs(delta - target_delta), abs(float(candidate["strike"]) - current_price), candidate))
        if scored:
            scored.sort(key=lambda item: (item[0], item[1]))
            row = scored[0][2]
        else:
            effective_method = "otm_pct"

    if row is None:
        target_price = current_price * (1 - short_otm_pct) if option_side == "puts" else current_price * (1 + short_otm_pct)
        row = _pick_strike_near_target(candidates, target_price)

    strike = float(row["strike"])
    iv_pct = _row_iv_pct(row)
    delta = option_delta(option_side, current_price, strike, days_to_expiration, iv_pct, risk_free_rate)
    sig = sigma_distance(current_price, strike, days_to_expiration, iv_pct)
    info = {
        "strike_method": effective_method,
        "strike_method_requested": method,
        "short_delta": round(delta, 3) if delta is not None else None,
        "short_sigma_distance": round(sig, 2) if sig is not None else None,
        "short_otm_pct": round(abs(current_price - strike) / current_price * 100, 2),
    }
    return row, info


def _resolve_fixed_width(fixed_spread_width, current_price):
    """Dollar width for fixed-width mode. An explicit --fixed-spread-width
    always wins; otherwise auto-tier: $5 for ETFs under $100 and $10 above,
    which keeps the width meaningful without swallowing a cheap ETF whole."""
    if fixed_spread_width is not None and fixed_spread_width > 0:
        return float(fixed_spread_width)
    return ETF_WIDTH_SMALL if current_price < ETF_WIDTH_PRICE_CUTOFF else ETF_WIDTH_LARGE


def pick_long_strike_by_oi(table, short_idx, target_width, min_open_interest=0,
                           width_tolerance=LONG_LEG_WIDTH_TOLERANCE):
    """Choose the protective long leg near `target_width` away from the short
    strike, preferring the strike with the most open interest inside a
    +/-width_tolerance band around that width. This is what makes fixed-width
    ETF spreads usable: the arithmetic "exactly $10 lower" strike is often a
    dead contract, while a strike $11 lower can carry thousands of contracts
    of open interest.

    Falls back to the strike closest to the target width when nothing in the
    band is liquid (the caller's OI floor will then reject it explicitly
    rather than silently picking a dead leg).
    Returns an integer index into `table`, or None.
    """
    if table is None or table.empty:
        return None
    short_strike = float(table.iloc[short_idx]["strike"])
    options = []
    for idx in range(short_idx - 1, -1, -1):
        width = short_strike - float(table.iloc[idx]["strike"])
        if width <= 0:
            continue
        oi = int(table.iloc[idx]["openInterest"]) if pd.notna(table.iloc[idx]["openInterest"]) else 0
        options.append((idx, width, oi))
    if not options:
        return None

    low, high = target_width * (1 - width_tolerance), target_width * (1 + width_tolerance)
    band = [item for item in options if low <= item[1] <= high and item[2] >= min_open_interest]
    if band:
        band.sort(key=lambda item: (-item[2], abs(item[1] - target_width)))
        return band[0][0]

    # Nothing in the width band is liquid enough. Keep the width target honest
    # and let the caller's OI floor reject it explicitly, rather than silently
    # doubling the width to chase a liquid strike somewhere else on the chain.
    options.sort(key=lambda item: abs(item[1] - target_width))
    return options[0][0]


def fetch_live_price(ticker):
    """Latest live price via yfinance, used instead of daily_snapshot.price so
    OTM strike targeting matches the current market rather than whatever
    price the last full pipeline run happened to store (which can be a day
    or more stale for the option chain being pulled right now). Returns None
    on any failure so the caller can fall back to the stored snapshot price
    rather than aborting the whole ticker."""
    if yf is None:
        return None
    try:
        throttle_yfinance()
        hist = yf.Ticker(_yf_symbol(ticker)).history(period="1d")
        if hist.empty:
            return None
        return float(hist["Close"].iloc[-1])
    except Exception as exc:
        warning(f"{ticker}: live price fetch failed, falling back to stored snapshot price: {exc}")
        return None


def fetch_live_close_series(tickers, period="1y", batch_size=100):
    """Batched live daily closes for many tickers at once, oldest -> newest.

    The screener's gates read `price_history`, which the pipeline refreshes
    once a week. That meant a Monday run compared today's live quote against a
    200-DMA whose newest observation could be seven days old, and the
    per-ticker trend/pullback gate couldn't see anything that happened since
    the last pipeline run -- a stock that turned green this morning was still
    being judged on last week's close.

    Batched because one `yf.download` for the whole ~280-name universe takes a
    few seconds, where per-ticker `history()` calls would be hundreds of
    throttled requests.

    Returns ``{our_ticker: np.ndarray of closes, ascending by date}``. Any
    ticker yfinance can't answer for is simply absent, and every caller falls
    back to stored `price_history` for it -- one bad symbol or a partial batch
    must never fail the run.
    """
    if yf is None or not tickers:
        return {}

    # Yahoo needs BRK-B where this project stores BRK.B. Keep the reverse map
    # so results come back keyed by our own symbols.
    symbols = {}
    for ticker in tickers:
        symbols.setdefault(_yf_symbol(ticker), ticker)

    throttle_yfinance()
    series = {}
    unique = sorted(symbols)
    for start in range(0, len(unique), batch_size):
        batch = unique[start:start + batch_size]
        try:
            frame = yf.download(
                batch,
                period=period,
                auto_adjust=True,
                progress=False,
                group_by="ticker",
                threads=True,
            )
        except Exception as exc:
            warning(f"live history batch failed for {len(batch)} ticker(s): {exc}")
            continue
        if frame is None or frame.empty:
            continue

        # One ticker comes back with flat columns (Open/High/Low/Close);
        # multiple tickers come back MultiIndexed by symbol.
        multi = isinstance(frame.columns, pd.MultiIndex)
        for symbol in batch:
            try:
                block = frame[symbol] if multi else frame
                closes = block["Close"].dropna().to_numpy(dtype=float)
            except Exception:
                continue
            if closes.size >= 2:
                series[symbols[symbol]] = closes
    return series


NEWS_HEADLINE_COUNT = 8


def fetch_recent_news_headlines(ticker, limit=NEWS_HEADLINE_COUNT):
    """Recent news title+summary text for a ticker, via yfinance's free
    Ticker.news (real Yahoo Finance news feed, verified live -- returns
    genuinely current headlines, not cached/stale data). Returns "" on any
    failure or empty result, so the caller can treat that the same as
    "nothing notable" rather than crashing the whole candidate."""
    if yf is None:
        return ""
    try:
        throttle_yfinance()
        news = yf.Ticker(_yf_symbol(ticker)).news
        if not news:
            return ""
        parts = []
        for item in news[:limit]:
            content = item.get("content", {})
            title = content.get("title", "")
            summary = content.get("summary", "")
            if title:
                parts.append(f"{title}: {summary}" if summary else title)
        return "\n\n".join(parts)
    except Exception as exc:
        warning(f"{ticker}: news fetch failed: {exc}")
        return ""


def _find_weekly_expiration(stock, soft_target_days=SOFT_TARGET_DAYS, min_days=MIN_DTE_DAYS, max_days=MAX_DTE_DAYS):
    """Single best expiration: closest to soft_target_days, within [min_days, max_days].
    Returns (exp_str, days_out) or (None, None). Kept for callers (e.g.
    put_credit_spread) that only ever try one expiration; single-leg strategies
    use _candidate_weekly_expirations instead so a thin-premium reject at the
    soft target can retry a later date instead of failing the ticker outright."""
    candidates = _candidate_weekly_expirations(stock, soft_target_days, min_days, max_days)
    return candidates[0] if candidates else (None, None)


def _candidate_weekly_expirations(stock, soft_target_days=SOFT_TARGET_DAYS, min_days=MIN_DTE_DAYS, max_days=MAX_DTE_DAYS):
    """All expirations within [min_days, max_days], nearest-to-soft_target_days
    first. 10 days is the soft/preferred target (best liquidity/theta decay
    trade-off for a 'weekly'); 20 is the strict outer limit -- widened from a
    flat 4-10 so a ticker whose nearby expirations all price too thin (see
    MIN_PREMIUM_PCT_OF_STRIKE) can fall back to a later date's larger premium
    instead of being dropped outright."""
    throttle_yfinance()
    expirations = stock.options
    if not expirations:
        return []
    today = datetime.now().date()
    in_range = []
    for exp_str in expirations:
        exp_date = datetime.strptime(exp_str, "%Y-%m-%d").date()
        days_out = (exp_date - today).days
        if min_days <= days_out <= max_days:
            in_range.append((exp_str, days_out))
    in_range.sort(key=lambda pair: abs(pair[1] - soft_target_days))
    return in_range


def _pick_strike_near_target(table, target_price):
    table = table.copy()
    table["distance"] = (table["strike"] - target_price).abs()
    return table.sort_values("distance").iloc[0]


def _walk_to_viable_strike(table, current_price, option_side, start_otm_pct,
                            min_premium_pct_of_strike=MIN_PREMIUM_PCT_OF_STRIKE,
                            max_steps=MAX_STRIKE_WALK_STEPS,
                            start_strike=None):
    """Start at `start_otm_pct` OTM (single-leg strategies only) and, if that
    strike's bid is dead or too small to be worth collecting, step one strike
    at a time toward the money (never past it -- crossing to ITM changes the
    position's whole risk character) until the bid clears `min_premium_pct_of_strike`
    of the strike price, or the money is reached without finding one.

    `start_strike`, when given, overrides the percentage-derived starting
    point -- used by sigma/delta-based selection so the walk begins at the
    strike the chosen method actually targeted.

    `table` must already be sorted by strike ascending with a reset index
    (as fetch_weekly_option_snapshot prepares it).

    Returns (row, otm_pct_used, steps_walked) on success, or (None, None, None)
    if nothing between the starting strike and the money clears the floor.
    """
    if start_strike is not None:
        start_row = _pick_strike_near_target(table, start_strike)
    elif option_side == "puts":
        start_row = _pick_strike_near_target(table, current_price * (1 - start_otm_pct))
    else:
        start_row = _pick_strike_near_target(table, current_price * (1 + start_otm_pct))
    idx = table.index[table["strike"] == start_row["strike"]][0]
    step_dir = 1 if option_side == "puts" else -1  # toward the money: higher strike for puts, lower for calls

    for steps_walked in range(max_steps + 1):
        if idx < 0 or idx >= len(table):
            break
        row = table.iloc[idx]
        strike = float(row["strike"])
        # Stop walking once we'd cross into the money -- this is meant to find
        # a *fillable OTM* strike, not to creep into a different position type.
        if (option_side == "puts" and strike >= current_price) or (option_side != "puts" and strike <= current_price):
            break
        bid = float(row["bid"]) if pd.notna(row["bid"]) else 0.0
        if bid > 0 and strike > 0 and (bid / strike) >= min_premium_pct_of_strike:
            otm_pct_used = abs(current_price - strike) / current_price
            return row, otm_pct_used, steps_walked
        idx += step_dir

    return None, None, None


def fetch_weekly_option_snapshot(ticker, current_price, strategy_key, realized_vol_pct,
                                  short_otm_pct=SHORT_LEG_OTM_PCT, spread_width_strikes=SPREAD_WIDTH_STRIKES,
                                  risk_free_rate=RISK_FREE_RATE, min_open_interest=MIN_OPEN_INTEREST,
                                  min_premium_pct_of_strike=MIN_PREMIUM_PCT_OF_STRIKE,
                                  expected_move_width_fraction=EXPECTED_MOVE_WIDTH_FRACTION,
                                  max_loss_dollars=MAX_LOSS_DOLLARS_CAP,
                                  short_strike_method=SHORT_STRIKE_METHOD,
                                  short_target_sigma=SHORT_TARGET_SIGMA,
                                  short_target_delta=SHORT_TARGET_DELTA,
                                  spread_width_mode=SPREAD_WIDTH_MODE,
                                  fixed_spread_width=FIXED_SPREAD_WIDTH,
                                  asset_type=None,
                                  soft_target_days=SOFT_TARGET_DAYS,
                                  min_dte_days=MIN_DTE_DAYS,
                                  max_dte_days=MAX_DTE_DAYS):
    """Pick an expiration near SOFT_TARGET_DAYS out for a 'weekly' (single-leg
    strategies retry later expirations up to MAX_DTE_DAYS if the closer ones
    all fail the ROI floor; put_credit_spread tries only the single nearest one).

    For single-leg strategies (cash_secured_put, covered_call), targets a
    strike out-of-the-money rather than pure at-the-money, matching how these
    are normally sold. The short strike can be selected three ways (see
    `short_strike_method`): a flat `short_otm_pct` (legacy default), a
    volatility-normalized `target_sigma` distance, or a Black-Scholes
    `target_delta`. For put_credit_spread, the protective long leg's distance
    from the short leg is sized dynamically off the short leg's own IV (an
    "expected move" calculation, see EXPECTED_MOVE_WIDTH_FRACTION) rather
    than a fixed strike count, falling back to `spread_width_strikes` only
    when IV is unavailable. In `spread_width_mode="fixed"` (or `"etf"` for
    asset_type == "ETF") a fixed dollar width is used instead and the long
    leg is chosen by open interest within a tolerance band around that width.
    The expiration window defaults to the screener's 10-day soft target within
    4-20 days, but `soft_target_days` / `min_dte_days` / `max_dte_days` let a
    caller (e.g. the dip scanner) target a different horizon such as 7DTE.
    Economics are priced off a conservative bid/ask fill (sell the short leg
    at its bid, buy the long leg at its ask) rather than the more optimistic
    mid-price -- that's the realistic price a marketable limit order could
    expect to get filled at, not what you'd get in a best-case scenario. Also
    attaches a Black-Scholes probability-of-finishing-OTM estimate to every
    candidate.

    Returns (snapshot_dict, None) on success, or (None, reason_str) when no
    usable weekly expiration/contract(s)/viable spread can be found.
    """
    if yf is None:
        return None, "yfinance unavailable"
    strategy = STRATEGIES[strategy_key]
    option_side = strategy["option_side"]
    try:
        stock = yf.Ticker(_yf_symbol(ticker))

        if strategy_key != "put_credit_spread":
            # Single-leg: try candidate expirations nearest-to-soft-target
            # first, falling back to a later one (up to MAX_DTE_DAYS) if the
            # closer ones all fail the ROI floor -- see _candidate_weekly_expirations.
            candidates = _candidate_weekly_expirations(
                stock, soft_target_days, min_dte_days, max_dte_days
            )
            if not candidates:
                return None, (
                    f"No weekly expiration ({min_dte_days}-{max_dte_days} days out) available"
                )

            last_reason = None
            for exp_idx, (target_exp, target_days) in enumerate(candidates):
                throttle_yfinance()
                chain = stock.option_chain(target_exp)
                table = chain.puts if option_side == "puts" else chain.calls
                if table.empty:
                    last_reason = f"No {option_side} contracts available for {target_exp}"
                    continue
                table = table.sort_values("strike").reset_index(drop=True)

                short_row, strike_info = select_short_strike(
                    table, current_price, target_days, option_side,
                    method=short_strike_method, short_otm_pct=short_otm_pct,
                    target_sigma=short_target_sigma, target_delta=short_target_delta,
                    risk_free_rate=risk_free_rate, min_open_interest=min_open_interest,
                )
                contract, otm_pct_used, steps_walked = _walk_to_viable_strike(
                    table, current_price, option_side, short_otm_pct,
                    min_premium_pct_of_strike=min_premium_pct_of_strike,
                    start_strike=float(short_row["strike"]) if short_row is not None else None,
                )
                if contract is None:
                    start_desc = (
                        f"{short_otm_pct * 100:.1f}% OTM" if short_strike_method == "otm_pct"
                        else f"the {short_strike_method}-selected strike"
                    )
                    last_reason = (
                        f"No strike from {start_desc} toward the money cleared the "
                        f"{min_premium_pct_of_strike * 100:.2f}%-of-strike (ROI) floor at {target_exp} ({target_days}d)"
                    )
                    continue

                contract_oi = int(contract["openInterest"]) if pd.notna(contract["openInterest"]) else 0
                if contract_oi < min_open_interest:
                    last_reason = f"Open interest too thin at {target_exp}: {contract_oi} (minimum {min_open_interest} required)"
                    continue

                iv_pct = float(contract["impliedVolatility"]) * 100 if pd.notna(contract["impliedVolatility"]) else None
                iv_premium_pct = (iv_pct - realized_vol_pct) if (iv_pct is not None and realized_vol_pct is not None) else None
                strike = float(contract["strike"])
                confidence_pct = probability_finishes_otm(option_side, current_price, strike, target_days, iv_pct, risk_free_rate)

                bid = float(contract["bid"]) if pd.notna(contract["bid"]) else 0.0
                ask = float(contract["ask"]) if pd.notna(contract["ask"]) else 0.0
                mid = (bid + ask) / 2 if (bid or ask) else 0.0
                spread_pct = ((ask - bid) / mid * 100) if mid else None

                premium = round(bid, 2)
                breakeven = round(strike - premium, 2) if option_side == "puts" else round(strike + premium, 2)
                roi_pct = round((premium / strike) * 100, 3) if strike else None

                return {
                    "expiration": target_exp,
                    "days_to_expiration": target_days,
                    "strike": strike,
                    "bid": bid,
                    "ask": ask,
                    "premium": premium,
                    "mid_price": round(mid, 2),
                    "breakeven": breakeven,
                    "roi_pct": roi_pct,
                    "confidence_pct": confidence_pct,
                    "implied_volatility_pct": round(iv_pct, 1) if iv_pct is not None else None,
                    "iv_premium_vs_realized_pct": round(iv_premium_pct, 1) if iv_premium_pct is not None else None,
                    "open_interest": contract_oi,
                    "volume": int(contract["volume"]) if pd.notna(contract["volume"]) else 0,
                    "bid_ask_spread_pct": round(spread_pct, 1) if spread_pct is not None else None,
                    "otm_pct_used": round(otm_pct_used * 100, 1),
                    "otm_pct_requested": round(short_otm_pct * 100, 1),
                    "strike_walk_steps": steps_walked,
                    "expiration_walk_steps": exp_idx,
                    **(strike_info or {}),
                }, None

            warning(f"{ticker}: {last_reason or 'no viable single-leg contract found in the expiration window'}")
            return None, last_reason or "No viable contract found in the expiration window"

        target_exp, target_days = _find_weekly_expiration(
            stock, soft_target_days, min_dte_days, max_dte_days
        )
        if target_exp is None:
            return None, f"No weekly expiration ({min_dte_days}-{max_dte_days} days out) available"

        throttle_yfinance()
        chain = stock.option_chain(target_exp)
        table = chain.puts if option_side == "puts" else chain.calls
        if table.empty:
            return None, f"No {option_side} contracts available for the nearest weekly expiration"
        table = table.sort_values("strike").reset_index(drop=True)

        # Short-strike selection: flat % OTM (legacy), IV-normalized sigma,
        # or delta-targeted -- see select_short_strike.
        if strategy_key == "put_credit_spread":
            short_row, strike_info = select_short_strike(
                table, current_price, target_days, option_side,
                method=short_strike_method, short_otm_pct=short_otm_pct,
                target_sigma=short_target_sigma, target_delta=short_target_delta,
                risk_free_rate=risk_free_rate, min_open_interest=min_open_interest,
            )
            if short_row is None:
                return None, "No out-of-the-money strike available for the short leg"
            short_idx = table.index[table["strike"] == short_row["strike"]][0]
            short_strike = float(short_row["strike"])
            iv_pct = _row_iv_pct(short_row)
            short_bid = float(short_row["bid"]) if pd.notna(short_row["bid"]) else 0.0
            short_ask = float(short_row["ask"]) if pd.notna(short_row["ask"]) else 0.0

            use_fixed_width = (
                spread_width_mode == "fixed"
                or (spread_width_mode == "etf" and (asset_type or "").strip().upper() == "ETF")
            )

            if use_fixed_width:
                expected_move_dollars = None
                width_target_dollars = _resolve_fixed_width(fixed_spread_width, current_price)
                width_basis = "fixed_width_etf" if spread_width_mode == "etf" else "fixed_width"
                long_idx = pick_long_strike_by_oi(table, short_idx, width_target_dollars, min_open_interest)
            elif iv_pct is not None and iv_pct > 0:
                expected_move_dollars = short_strike * (iv_pct / 100) * math.sqrt(target_days / 365)
                width_target_dollars = expected_move_dollars * expected_move_width_fraction
                width_basis = "dynamic"
                long_idx = short_idx - 1
                while long_idx >= 0 and (short_strike - float(table.iloc[long_idx]["strike"])) < width_target_dollars:
                    long_idx -= 1
            else:
                expected_move_dollars = None
                width_target_dollars = None
                width_basis = "fixed"
                long_idx = short_idx - spread_width_strikes

            if long_idx is None or long_idx < 0:
                if width_basis == "dynamic":
                    reason = (
                        f"Not enough strikes below the short leg to reach the IV-based width target "
                        f"(${width_target_dollars:.2f}, from a ${expected_move_dollars:.2f} expected move)"
                    )
                elif width_basis in ("fixed_width", "fixed_width_etf"):
                    reason = (
                        f"Not enough strikes below the short leg to build a "
                        f"${width_target_dollars:.2f}-wide spread"
                    )
                else:
                    reason = f"Not enough strikes below the short leg to build a {spread_width_strikes}-strike-wide spread (IV unavailable)"
                warning(f"{ticker}: {reason}")
                return None, reason

            # --max-loss-dollars is a hard ceiling, not a suggestion -- overrides
            # the width-target formula above by narrowing one strike at a time
            # (long_idx moves toward short_idx) until per-contract max loss fits
            # under the cap, or the narrowest possible (1-strike) spread is
            # reached. Deliberately checked with the same bid/ask economics used
            # for the final candidate below, not the mid-price, so the cap holds
            # under a realistic fill too.
            trimmed_for_max_loss_cap = False
            if max_loss_dollars is not None:
                floor_idx = short_idx - 1
                while True:
                    candidate_row = table.iloc[long_idx]
                    candidate_ask = float(candidate_row["ask"]) if pd.notna(candidate_row["ask"]) else 0.0
                    candidate_credit = short_bid - candidate_ask
                    candidate_width = short_strike - float(candidate_row["strike"])
                    candidate_max_loss = candidate_width - candidate_credit
                    if candidate_max_loss * 100 <= max_loss_dollars:
                        break
                    if long_idx >= floor_idx:
                        reason = (
                            f"Even the narrowest 1-strike-wide spread has a max loss of "
                            f"${candidate_max_loss * 100:.2f}/contract, over the --max-loss-dollars cap of "
                            f"${max_loss_dollars:.2f}"
                        )
                        warning(f"{ticker}: {reason}")
                        return None, reason
                    long_idx += 1
                    trimmed_for_max_loss_cap = True

            long_row = table.iloc[long_idx]

            short_oi = int(short_row["openInterest"]) if pd.notna(short_row["openInterest"]) else 0
            long_oi = int(long_row["openInterest"]) if pd.notna(long_row["openInterest"]) else 0
            if short_oi < min_open_interest or long_oi < min_open_interest:
                reason = (
                    f"Open interest too thin: short leg {short_oi}, long leg {long_oi} "
                    f"(minimum {min_open_interest} required on both legs)"
                )
                warning(f"{ticker}: {reason}")
                return None, reason

            long_bid = float(long_row["bid"]) if pd.notna(long_row["bid"]) else 0.0
            long_ask = float(long_row["ask"]) if pd.notna(long_row["ask"]) else 0.0
            long_strike = float(long_row["strike"])

            # Primary: conservative bid/ask fill -- sell the short leg at its
            # bid, buy the long leg at its ask. This is what a marketable
            # limit order could realistically expect to fill at, not the
            # optimistic mid-to-mid assumption used previously.
            net_credit = round(short_bid - long_ask, 2)
            # Secondary reference only: what a mid-to-mid fill would look
            # like, i.e. the upside if you get a better-than-guaranteed fill.
            mid_credit = round(((short_bid + short_ask) / 2) - ((long_bid + long_ask) / 2), 2)

            if net_credit <= 0:
                # Not a viable credit spread at a realistic fill -- this
                # strike/width combination would cost money to open, not earn it.
                # Mid credit is included so a rejection caused by a wide
                # bid/ask is distinguishable from a genuinely bad strike.
                reason = (
                    f"{short_strike}/{long_strike} put spread has non-positive credit "
                    f"at a realistic bid/ask fill ({net_credit}; mid {mid_credit})"
                )
                warning(f"{ticker}: {reason}, skipping as not viable")
                return None, reason

            spread_width = round(short_strike - long_strike, 2)
            max_loss = round(spread_width - net_credit, 2)
            max_profit = net_credit
            breakeven = round(short_strike - net_credit, 2)
            return_on_risk_pct = round((max_profit / max_loss) * 100, 1) if max_loss > 0 else None

            iv_premium_pct = (iv_pct - realized_vol_pct) if (iv_pct is not None and realized_vol_pct is not None) else None
            confidence_pct = probability_finishes_otm(
                "puts", current_price, short_strike, target_days, iv_pct, risk_free_rate
            )

            return {
                "expiration": target_exp,
                "days_to_expiration": target_days,
                "short_strike": short_strike,
                "long_strike": long_strike,
                "spread_width": spread_width,
                "net_credit": net_credit,
                "mid_credit": mid_credit,
                "max_profit": max_profit,
                "max_loss": max_loss,
                "breakeven": breakeven,
                "return_on_risk_pct": return_on_risk_pct,
                "confidence_pct": confidence_pct,
                "implied_volatility_pct": round(iv_pct, 1) if iv_pct is not None else None,
                "iv_premium_vs_realized_pct": round(iv_premium_pct, 1) if iv_premium_pct is not None else None,
                "short_open_interest": short_oi,
                "long_open_interest": long_oi,
                "width_basis": width_basis,
                "expected_move_dollars": round(expected_move_dollars, 2) if expected_move_dollars is not None else None,
                "width_target_dollars": round(width_target_dollars, 2) if width_target_dollars is not None else None,
                "trimmed_for_max_loss_cap": trimmed_for_max_loss_cap,
                "asset_type": asset_type,
                **(strike_info or {}),
            }, None

        # Single-leg strategies (cash_secured_put, covered_call) never reach
        # here -- they return earlier via the multi-expiration loop above.
        raise AssertionError(f"unreachable: strategy_key={strategy_key!r} should have returned earlier")
    except Exception as exc:
        warning(f"{ticker}: option chain lookup failed: {exc}")
        return None, f"Option chain lookup failed: {exc}"


def compute_realized_volatility_pct(conn, ticker, lookback_days=30, live_closes=None):
    """Annualized realized volatility (%) from daily closes.

    Prefers live closes when supplied; falls back to stored price_history.
    """
    if live_closes is not None and len(live_closes) >= lookback_days + 1:
        closes = np.array(list(live_closes[-(lookback_days + 1):]), dtype=float)
    else:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT close_price FROM price_history
            WHERE ticker = ? ORDER BY trade_date DESC LIMIT ?
        """, (ticker, lookback_days + 1))
        closes = [row["close_price"] for row in cursor.fetchall()]
        if len(closes) < 5:
            return None
        closes = np.array(list(reversed(closes)), dtype=float)
    if len(closes) < 5:
        return None
    log_returns = np.diff(np.log(closes))
    if len(log_returns) < 5:
        return None
    annualized_pct = log_returns.std() * math.sqrt(252) * 100
    return round(annualized_pct, 1)


def _expiration_for_entry_date(entry_date):
    """Nearest-to-SOFT_TARGET_DAYS Friday that would be a valid 'weekly'
    expiration under the same MIN_DTE_DAYS-MAX_DTE_DAYS window
    _find_weekly_expiration uses live -- e.g. a Tuesday entry (Friday only 3
    days out) rolls to the following Friday, matching how the live screener
    would actually roll to next week's expiration rather than picking one
    that's too close."""
    candidates = []
    for days_ahead in range(1, MAX_DTE_DAYS + 5):
        candidate = entry_date + timedelta(days=days_ahead)
        if candidate.weekday() == 4:  # Friday
            days_out = (candidate - entry_date).days
            if MIN_DTE_DAYS <= days_out <= MAX_DTE_DAYS:
                candidates.append((candidate, days_out))
    if not candidates:
        return None
    candidates.sort(key=lambda pair: abs(pair[1] - SOFT_TARGET_DAYS))
    return candidates[0][0]


def backtest_day_of_week_breach(ticker, option_side, otm_pct, lookback_years=DAY_OF_WEEK_BACKTEST_YEARS):
    """For each of the last `lookback_years` years, checks -- had a short
    strike been set `otm_pct` away from that day's close on every historical
    Tuesday and every historical Wednesday -- how often the daily low (puts)
    or high (calls) breached that strike before the next weekly-style
    expiration (see _expiration_for_entry_date). Day-level only; see the
    DAY_OF_WEEK_BACKTEST_YEARS comment above for why intraday isn't possible
    over a 5-year lookback.

    Returns {"Tuesday": stats_or_None, "Wednesday": stats_or_None}, where
    stats is {"total_trades": int, "breached": int, "breach_rate_pct": float},
    or None overall if yfinance/history is unavailable.
    """
    if yf is None:
        return None
    try:
        throttle_yfinance()
        hist = yf.Ticker(_yf_symbol(ticker)).history(period=f"{lookback_years}y")
    except Exception as exc:
        warning(f"{ticker}: day-of-week backtest history fetch failed: {exc}")
        return None
    if hist.empty:
        return None

    rows = sorted(
        (idx.date(), float(r["Low"]), float(r["High"]))
        for idx, r in hist.iterrows()
    )
    all_dates = [d for d, _, _ in rows]
    by_date = {d: (lo, hi) for d, lo, hi in rows}
    last_available_date = all_dates[-1]
    closes_by_date = {idx.date(): float(r["Close"]) for idx, r in hist.iterrows()}

    results = {}
    for wd, label in _BACKTEST_ENTRY_WEEKDAYS.items():
        total = 0
        breached = 0
        for entry_date in all_dates:
            if entry_date.weekday() != wd:
                continue
            expiration = _expiration_for_entry_date(entry_date)
            if expiration is None or expiration > last_available_date:
                continue  # trade isn't fully observable within our history window yet

            entry_close = closes_by_date[entry_date]
            if option_side == "puts":
                strike = entry_close * (1 - otm_pct)
            else:
                strike = entry_close * (1 + otm_pct)

            window_dates = [d for d in all_dates if entry_date < d <= expiration]
            if not window_dates:
                continue

            total += 1
            for d in window_dates:
                lo, hi = by_date[d]
                if (option_side == "puts" and lo <= strike) or (option_side != "puts" and hi >= strike):
                    breached += 1
                    break

        results[label] = None if total == 0 else {
            "total_trades": total,
            "breached": breached,
            "breach_rate_pct": round((breached / total) * 100, 1),
        }
    return results


def load_return_series(conn, tickers, lookback_days=CORRELATION_LOOKBACK_DAYS):
    cutoff = (datetime.now() - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    placeholders = ",".join("?" for _ in tickers)
    df = pd.read_sql_query(
        f"""
        SELECT ticker, trade_date, close_price FROM price_history
        WHERE ticker IN ({placeholders}) AND trade_date >= ?
        ORDER BY trade_date ASC
        """,
        conn,
        params=(*tickers, cutoff),
    )
    if df.empty:
        return pd.DataFrame()
    pivot = df.pivot(index="trade_date", columns="ticker", values="close_price")
    return pivot.pct_change().dropna(how="all")


def diversify_by_correlation(ranked_tickers, returns_df, max_picks, max_correlation=CORRELATION_MAX_THRESHOLD):
    """Greedy selection: walk the ranked list in order, only keep a candidate
    if its correlation with every already-picked name stays under the
    threshold. Falls back to keeping a candidate if correlation can't be
    computed (missing return history) rather than silently dropping it.

    Returns (picked_tickers, rejections) where rejections maps every
    not-picked ticker to a specific reason (too correlated with which peer,
    or simply not evaluated because --max-picks was already reached).
    max_picks of 0/None means no cap -- every candidate that clears the
    correlation check is kept.
    """
    no_cap = not max_picks or max_picks <= 0
    picked = []
    rejections = {}
    for ticker in ranked_tickers:
        if not no_cap and len(picked) >= max_picks:
            rejections[ticker] = f"Not evaluated for correlation -- --max-picks={max_picks} already reached"
            continue
        if ticker not in returns_df.columns:
            picked.append(ticker)
            continue
        too_correlated = False
        correlated_with, correlated_value = None, None
        for chosen in picked:
            if chosen not in returns_df.columns:
                continue
            pair = returns_df[[ticker, chosen]].dropna()
            if len(pair) < 20:
                continue
            corr = pair[ticker].corr(pair[chosen])
            if pd.notna(corr) and corr >= max_correlation:
                too_correlated = True
                correlated_with, correlated_value = chosen, corr
                break
        if too_correlated:
            rejections[ticker] = (
                f"Correlated {correlated_value:.2f} with already-picked {correlated_with} over trailing "
                f"{CORRELATION_LOOKBACK_DAYS} days (threshold {max_correlation:.2f})"
            )
        else:
            picked.append(ticker)
    return picked, rejections


# ---- return_potential annualization ----------------------------------------
# Raw yield alone silently favors whichever DTE a candidate happened to land
# on -- the weekly expiration window now ranges MIN_DTE_DAYS-MAX_DTE_DAYS days
# out (_find_weekly_expiration/_candidate_weekly_expirations), so two
# candidates with identical raw yield but different DTE within that window
# aren't actually equally good: the shorter-dated one earns the same return in
# less time, i.e. capital could be redeployed sooner. compute_edge_score
# annualizes before scoring (raw_pct * 365 / days_to_expiration), the same
# normalization "annualized return" generally means in options screening, so a
# 4-day and a 20-day candidate are genuinely comparable instead of the score
# being blind to DTE.
#
# The two raw-yield thresholds below (used pre-annualization, one for
# spreads' return-on-risk%, one for single-leg premium-as-%-of-strike) are
# scaled by 365/SOFT_TARGET_DAYS (the preferred/typical DTE, not the window's
# flat midpoint) so a "typical" weekly candidate still lands near the same
# score as before this change -- not a silent re-calibration of what counts
# as a good return, just removing the DTE-blindness.
RETURN_ANNUALIZATION_REFERENCE_DAYS = SOFT_TARGET_DAYS
RETURN_ON_RISK_PCT_THRESHOLD_RAW = 50.0
PREMIUM_PCT_OF_STRIKE_THRESHOLD_RAW = 3.0
RETURN_ON_RISK_ANNUALIZED_THRESHOLD = RETURN_ON_RISK_PCT_THRESHOLD_RAW * 365 / RETURN_ANNUALIZATION_REFERENCE_DAYS
PREMIUM_PCT_ANNUALIZED_THRESHOLD = PREMIUM_PCT_OF_STRIKE_THRESHOLD_RAW * 365 / RETURN_ANNUALIZATION_REFERENCE_DAYS

# ---- composite ranking score -----------------------------------------------
# Weights are a judgment call, not derived from a backtest of the score
# itself -- documented here and in the README so they're inspectable and
# adjustable, not a black box. They sum to 1.0.
EDGE_SCORE_WEIGHTS = {
    "prob_otm": 0.30,     # Black-Scholes P(finishes OTM) -- most direct "will this work out" signal
    "quality": 0.20,      # fundamental quality_score
    "risk": 0.15,         # inverse of the composite risk_score (distress/8-K/insider)
    "iv_premium": 0.15,   # IV vs. realized volatility -- richer premium relative to actual recent movement
    "return_potential": 0.10,  # return-on-risk (spreads) or premium-as-%-of-strike (single-leg)
    "concentration": 0.05,     # inverse of concentration_risk_score, neutral (not bonus) when unscored/ETF
    "liquidity": 0.05,         # log-scaled open interest, diminishing returns above ~500 OI
}


def compute_edge_score(row):
    """Composite 0-100 ranking score combining every quality/risk/pricing
    signal already computed for a candidate -- higher means more expected
    profit with more support against an adverse move, per EDGE_SCORE_WEIGHTS.
    This is a screening aid for ranking already-filtered candidates against
    each other, not a standalone probability or return estimate. Does NOT
    include the day-of-week breach backtest -- see apply_day_of_week_penalty,
    applied separately since that backtest only runs on final candidates.
    """
    prob_otm = row.get("confidence_pct")
    prob_component = prob_otm if prob_otm is not None else 50.0

    quality_component = row.get("quality_score") if row.get("quality_score") is not None else 50.0

    risk_score = row.get("risk_score")
    risk_component = (100 - risk_score) if risk_score is not None else 50.0

    iv_prem = row.get("iv_premium_vs_realized_pct")
    # Clips a -10%..+40% range to 0-100 -- richer-than-realized IV is good,
    # but there's no benefit to rewarding an extreme reading beyond that band.
    iv_component = 50.0 if iv_prem is None else max(0.0, min(100.0, (iv_prem + 10) / 50 * 100))

    # Return potential: put_credit_spread already expresses this as return-on-
    # risk (max profit / max loss, i.e. relative to actual capital at risk).
    # Single-leg strategies don't post collateral against a defined max loss,
    # so premium-as-%-of-strike is the closest equivalent. Annualized before
    # scoring -- see RETURN_ANNUALIZATION_REFERENCE_DAYS above for why.
    days = row.get("days_to_expiration")
    annualize = (365 / days) if days else 1.0

    ror_pct = row.get("return_on_risk_pct")
    if ror_pct is not None:
        return_component = max(0.0, min(100.0, (ror_pct * annualize) / RETURN_ON_RISK_ANNUALIZED_THRESHOLD * 100))
    else:
        premium = row.get("premium")
        strike = row.get("strike")
        if premium is not None and strike:
            raw_pct = premium / strike * 100
            return_component = max(0.0, min(100.0, (raw_pct * annualize) / PREMIUM_PCT_ANNUALIZED_THRESHOLD * 100))
        else:
            return_component = 50.0

    conc_score = row.get("concentration_risk_score")
    conc_component = 50.0 if (row.get("asset_type") == "ETF" or conc_score is None) else (100 - conc_score)

    oi = row.get("open_interest")
    if oi is None:
        short_oi, long_oi = row.get("short_open_interest"), row.get("long_open_interest")
        if short_oi is not None and long_oi is not None:
            oi = min(short_oi, long_oi)  # the thinner leg is the binding constraint
    oi = oi or 0
    liquidity_component = max(0.0, min(100.0, math.log10(oi + 1) / math.log10(500) * 100))

    w = EDGE_SCORE_WEIGHTS
    score = (
        w["prob_otm"] * prob_component
        + w["quality"] * quality_component
        + w["risk"] * risk_component
        + w["iv_premium"] * iv_component
        + w["return_potential"] * return_component
        + w["concentration"] * conc_component
        + w["liquidity"] * liquidity_component
    )
    return round(score, 1)


def apply_day_of_week_penalty(base_score, dow_backtest, penalty_factor=0.5):
    """Scales the composite edge score down based on the day-of-week breach
    backtest's average historical breach rate (Tuesday + Wednesday averaged)
    -- an empirical "how often did a similarly-struck trade get breached
    historically" signal that compute_edge_score doesn't otherwise see.
    penalty_factor=0.5 means a 100% historical breach rate halves the score;
    a 0% breach rate leaves it unchanged. Returns base_score unmodified if no
    backtest data is available (e.g. the yfinance history fetch failed)."""
    if base_score is None or not dow_backtest:
        return base_score
    rates = [v["breach_rate_pct"] for v in dow_backtest.values() if v]
    if not rates:
        return base_score
    avg_breach_pct = sum(rates) / len(rates)
    return round(base_score * (1 - (avg_breach_pct / 100) * penalty_factor), 1)


def apply_short_squeeze_penalty(base_score, row, strategy_key, penalty_factor=0.5):
    """Only applies to covered_call -- the only calls-side strategy this
    screener itself produces (see SHORT_INTEREST_ELEVATED_THRESHOLD above for
    why puts-side strategies are deliberately left unscored). Scales down
    proportionally to how far short_percent_of_float sits above the elevated
    threshold, capped at penalty_factor (e.g. 0.5 = never more than a 50% cut,
    reached once short interest hits 2x the threshold or more)."""
    if base_score is None or strategy_key != "covered_call":
        return base_score
    pct = row.get("short_percent_of_float")
    if pct is None or pct < SHORT_INTEREST_ELEVATED_THRESHOLD:
        return base_score
    excess = min((pct - SHORT_INTEREST_ELEVATED_THRESHOLD) / SHORT_INTEREST_ELEVATED_THRESHOLD, 1.0)
    return round(base_score * (1 - excess * penalty_factor), 1)


def run_screener(db_path=DB_NAME, strategy_key="cash_secured_put", max_picks=0, pool_size=0,
                  short_otm_pct=SHORT_LEG_OTM_PCT, spread_width_strikes=SPREAD_WIDTH_STRIKES,
                  sma_period=SMA_TREND_FILTER_PERIOD, risk_free_rate=RISK_FREE_RATE,
                  market_index=MARKET_INDEX_TICKER, market_sma_period=MARKET_SMA_PERIOD,
                  vix_threshold=VIX_PAUSE_THRESHOLD, min_open_interest=MIN_OPEN_INTEREST,
                  show_day_of_week_backtest=True, min_premium_pct_of_strike=MIN_PREMIUM_PCT_OF_STRIKE,
                  expected_move_width_fraction=EXPECTED_MOVE_WIDTH_FRACTION,
                  max_loss_dollars=MAX_LOSS_DOLLARS_CAP, fomc_lookahead_days=FOMC_LOOKAHEAD_DAYS,
                  show_news_sentiment=True, ignore_fomc_gate=False,
                  short_strike_method=SHORT_STRIKE_METHOD, short_target_sigma=SHORT_TARGET_SIGMA,
                  short_target_delta=SHORT_TARGET_DELTA, spread_width_mode=SPREAD_WIDTH_MODE,
                  fixed_spread_width=FIXED_SPREAD_WIDTH, live_history=True):
    if strategy_key not in STRATEGIES:
        raise ValueError(f"Unknown strategy '{strategy_key}'. Choose from: {list(STRATEGIES)}")

    banner(f"Premium screener: strategy={strategy_key}")
    conn = _connect(db_path)
    strategy = STRATEGIES[strategy_key]

    # Unconditional -- unlike the market regime/VIX gate below, this applies
    # to every strategy including covered_call (require_uptrend=False), since
    # rate-decision volatility isn't a directional risk the way a bear market
    # is (see check_fomc_proximity).
    step("Step 0: checking for an FOMC rate decision within the option's life")
    fomc_clear, fomc_detail = check_fomc_proximity(lookahead_days=fomc_lookahead_days)
    if not fomc_clear and not ignore_fomc_gate:
        warning(
            f"FOMC meeting on {fomc_detail['next_meeting']} is {fomc_detail['days_away']} day(s) away, inside "
            f"the weekly option window -- no new trades this run (any strategy). Event-risk gate, not a "
            "directional hike/cut bet -- see FOMC_MEETING_DATES for why."
        )
        conn.close()
        return {
            "strategy": strategy_key, "avoid_list": {}, "candidates": [], "rejected": [],
            "blocked_reason": f"FOMC meeting on {fomc_detail['next_meeting']} within the weekly option window",
        }
    if not fomc_clear:
        warning(
            f"FOMC gate overridden by --ignore-fomc-gate: continuing evaluation despite the meeting on "
            f"{fomc_detail['next_meeting']} in {fomc_detail['days_away']} day(s)."
        )
    else:
        success(f"No FOMC meeting within the next {fomc_lookahead_days} days")

    # Live daily closes, fetched once for the whole active universe and reused
    # by every gate below: the market 200-DMA, the per-ticker 20/50-DMA and
    # pullback geometry, the 30-day realized vol, and the spot price used for
    # strike targeting. price_history is only refreshed weekly by the pipeline,
    # so a Monday run was otherwise judging today's market against closes up
    # to a week old -- and the trend gate couldn't see anything that happened
    # since the last pipeline run. Batched because ~280 per-ticker history()
    # calls would be hundreds of throttled requests.
    live_series = {}
    if live_history and yf is not None:
        step("Step 0a: fetching live daily closes for the active universe")
        cursor = conn.cursor()
        cursor.execute("SELECT ticker FROM universe WHERE status = 'active'")
        wanted = [r[0] for r in cursor.fetchall()]
        if market_index not in wanted:
            wanted.append(market_index)
        live_series = fetch_live_close_series(wanted)
        if live_series:
            success(
                f"Live closes for {len(live_series)}/{len(wanted)} tickers "
                f"(the rest fall back to stored price_history)"
            )
        else:
            warning("Live close fetch returned nothing; every gate falls back to stored price_history")
    elif not live_history:
        info("Live history disabled (--no-live-history); every gate uses stored price_history")

    if strategy["require_uptrend"]:
        step(f"Step 0b: checking market regime ({market_index} trend) and VIX before screening individual names")
        market_healthy, market_detail = check_market_regime(
            conn, index_ticker=market_index, sma_period=market_sma_period,
            live_closes=live_series.get(market_index),
        )
        vix_calm, vix_detail = check_vix_level(threshold=vix_threshold)

        if not market_healthy:
            warning(
                f"Market regime check failed: {market_detail['index']} price ${market_detail['price']:.2f} "
                f"is below its {market_detail['sma_period']}-day SMA (${market_detail['sma']:.2f}) -- "
                "no new bullish/neutral trades this run regardless of individual ticker quality."
            )
            conn.close()
            return {
                "strategy": strategy_key, "avoid_list": {}, "candidates": [], "rejected": [],
                "blocked_reason": (
                    f"Market regime unhealthy: {market_detail['index']} (${market_detail['price']:.2f}) "
                    f"is below its {market_detail['sma_period']}-day SMA (${market_detail['sma']:.2f})"
                ),
            }
        if not vix_calm:
            warning(
                f"VIX check failed: {vix_detail['vix']:.1f} is at/above the {vix_detail['threshold']} pause "
                "threshold -- no new bullish/neutral trades this run regardless of individual ticker quality."
            )
            conn.close()
            return {
                "strategy": strategy_key, "avoid_list": {}, "candidates": [], "rejected": [],
                "blocked_reason": f"VIX elevated: {vix_detail['vix']:.1f} >= pause threshold {vix_detail['threshold']}",
            }
        success(
            f"Market regime OK ({market_detail['index']} ${market_detail['price']:.2f} above "
            f"{market_detail['sma_period']}-day SMA ${market_detail['sma']:.2f}); "
            f"VIX calm ({vix_detail['vix']:.1f} < {vix_detail['threshold']})"
        )

    step("Step 1: building avoid list from distress/8-K/risk-score signals")
    avoid_list = build_avoid_list(conn)
    success(f"Avoid list: {len(avoid_list)} tickers excluded")

    step("Step 2: applying trend and pullback filters, then ranking remaining candidates")
    all_rows = load_all_active_candidates(conn)
    by_ticker = {row["ticker"]: row for row in all_rows}
    pool, rejections = rank_and_filter_pool(
        conn, all_rows, avoid_list, strategy_key, pool_size,
        sma_period=sma_period, live_series=live_series,
    )
    success(f"Candidate pool after quality/avoid/trend/pullback filters: {len(pool)} tickers")

    if yf is None:
        warning("yfinance unavailable; skipping earnings/options checks")

    step("Step 3: excluding names with earnings in the next week")
    survivors = []
    for row in pool:
        ticker = row["ticker"]
        has_earnings, earnings_date = has_earnings_within(ticker)
        if has_earnings:
            reason = f"Earnings on {earnings_date} within {EARNINGS_LOOKAHEAD_DAYS}-day lookahead"
            rejections[ticker] = reason
            info(f"{ticker}: skipped, {reason.lower()}")
            continue
        row["next_earnings_date"] = str(earnings_date) if earnings_date else None
        survivors.append(row)
    success(f"Survivors after earnings filter: {len(survivors)} tickers")

    step("Step 4: pulling live price, weekly option chain, and realized volatility")
    enriched = []
    stale_price_count = 0
    for row in survivors:
        ticker = row["ticker"]
        # Prefer the already-fetched live series; only pay for an extra
        # per-ticker quote when that ticker was missing from the batch.
        series = live_series.get(ticker)
        if series is not None and len(series) >= 1:
            live_price = float(series[-1])
        else:
            live_price = fetch_live_price(ticker)
        if live_price is not None:
            row["price"] = live_price
            row["price_source"] = "live"
        else:
            row["price_source"] = "stored (live fetch failed)"
            stale_price_count += 1

        # Drawdown/52-week-low context for the report: how far the (now
        # possibly live) price sits above its 52-week low. Smaller = closer
        # to the low, which for a bullish/neutral strategy like cash-secured
        # puts or put credit spreads can suggest more room to bounce.
        if row.get("low_52w"):
            row["pct_above_52w_low"] = round((row["price"] - row["low_52w"]) / row["low_52w"] * 100, 1)
        else:
            row["pct_above_52w_low"] = None

        row.update(get_insider_selling_summary(conn, ticker))

        realized_vol = compute_realized_volatility_pct(conn, ticker, live_closes=series)
        option_snapshot, reason = fetch_weekly_option_snapshot(
            ticker, row["price"], strategy_key, realized_vol,
            short_otm_pct=short_otm_pct, spread_width_strikes=spread_width_strikes,
            risk_free_rate=risk_free_rate, min_open_interest=min_open_interest,
            min_premium_pct_of_strike=min_premium_pct_of_strike,
            expected_move_width_fraction=expected_move_width_fraction,
            max_loss_dollars=max_loss_dollars,
            short_strike_method=short_strike_method, short_target_sigma=short_target_sigma,
            short_target_delta=short_target_delta, spread_width_mode=spread_width_mode,
            fixed_spread_width=fixed_spread_width, asset_type=row.get("asset_type"),
        )
        if option_snapshot is None:
            rejections[ticker] = reason or "No usable weekly option data"
            info(f"{ticker}: no usable weekly option chain found, skipping ({reason})")
            continue
        row["realized_volatility_pct"] = realized_vol
        row.update(option_snapshot)
        enriched.append(row)
    success(f"Survivors with usable option data: {len(enriched)} tickers")
    if stale_price_count:
        warning(
            f"{stale_price_count} ticker(s) fell back to the stored daily_snapshot price "
            "because a live yfinance quote could not be fetched; OTM strike targeting for "
            "those rows may be off from the current market."
        )

    step("Step 4b: ranking by composite edge score")
    for row in enriched:
        row["edge_score"] = compute_edge_score(row)
        row["edge_score"] = apply_short_squeeze_penalty(row["edge_score"], row, strategy_key)
    enriched.sort(key=lambda r: (r.get("edge_score") if r.get("edge_score") is not None else -999), reverse=True)

    step("Step 5: cross-position correlation check")
    ranked_tickers = [r["ticker"] for r in enriched]
    returns_df = load_return_series(conn, ranked_tickers) if ranked_tickers else pd.DataFrame()
    final_tickers, correlation_rejections = diversify_by_correlation(ranked_tickers, returns_df, max_picks)
    rejections.update(correlation_rejections)
    final_rows = [r for r in enriched if r["ticker"] in final_tickers]
    final_rows.sort(key=lambda r: final_tickers.index(r["ticker"]))
    success(f"Final candidates after correlation diversification: {len(final_rows)}")

    if show_day_of_week_backtest:
        step(f"Step 6: day-of-week entry backtest ({DAY_OF_WEEK_BACKTEST_YEARS}y history) and edge-score adjustment")
        for row in final_rows:
            row["dow_backtest"] = backtest_day_of_week_breach(row["ticker"], strategy["option_side"], short_otm_pct)
            row["edge_score"] = apply_day_of_week_penalty(row.get("edge_score"), row["dow_backtest"])
        # Re-sort now that the day-of-week penalty has adjusted scores --
        # this is the only re-sort of final_rows, so it's still the final
        # printed order.
        final_rows.sort(key=lambda r: (r.get("edge_score") if r.get("edge_score") is not None else -999), reverse=True)

    if show_news_sentiment:
        step("Step 7: recent-news sentiment + event-risk check (final candidates only)")
        for row in final_rows:
            headlines = fetch_recent_news_headlines(row["ticker"])
            try:
                row["news_sentiment"] = score_news_sentiment(headlines, label=f"{row['ticker']}_news")
            except Exception as exc:
                warning(f"{row['ticker']}: news sentiment scoring failed: {exc}")
                row["news_sentiment"] = None

    rejected_rows = []
    for ticker, reason in rejections.items():
        base = by_ticker.get(ticker, {})
        rejected_rows.append({"ticker": ticker, "name": base.get("name"), "sector": base.get("sector"), "reason": reason})
    rejected_rows.sort(key=lambda r: r["ticker"])

    conn.close()
    return {
        "strategy": strategy_key,
        "avoid_list": avoid_list,
        "candidates": final_rows,
        "rejected": rejected_rows,
        "blocked_reason": None,
    }


def _ticker_label(r):
    """Ticker with a trailing '*' when its price fell back to the stored
    daily_snapshot value instead of a live yfinance quote."""
    marker = "*" if r.get("price_source", "live") != "live" else ""
    return f"{r['ticker']}{marker}"


def _format_insider_value_m(r):
    value = r.get("insider_sale_value") or 0
    return round(value / 1_000_000, 1)


def _format_concentration_risk(r):
    """N/A for ETFs (no 10-K, so genuinely not scored) rather than a numeric
    0, which would misleadingly read as "verified no concentration"."""
    if r.get("asset_type") == "ETF":
        return "N/A"
    score = r.get("concentration_risk_score")
    return str(score) if score is not None else "N/A"


def _format_short_interest(r):
    """N/A when yfinance doesn't have this ticker's short interest (common
    for smaller/newer names, and for any ETF) -- distinct from 0%."""
    pct = r.get("short_percent_of_float")
    return f"{pct * 100:.1f}" if pct is not None else "N/A"


def _print_concentration_detail(candidates):
    """Supplementary list (not a table column, too much width) of the actual
    concentration disclosure text for any candidate with a meaningful score."""
    flagged = [r for r in candidates if (r.get("concentration_risk_score") or 0) >= 30 and r.get("concentration_risk_summary")]
    if not flagged:
        return
    print()
    print("Concentration risk detail (score >= 30):")
    for r in flagged:
        ctype = r.get("concentration_risk_type") or "none"
        print(f"  {r['ticker']} [{ctype}, score {r['concentration_risk_score']}]: {r['concentration_risk_summary']}")


def _print_short_squeeze_detail(candidates, strategy_key):
    """covered_call only -- see SHORT_INTEREST_ELEVATED_THRESHOLD/
    apply_short_squeeze_penalty for why this doesn't apply to puts-side
    strategies."""
    if strategy_key != "covered_call":
        return
    flagged = [r for r in candidates if (r.get("short_percent_of_float") or 0) >= SHORT_INTEREST_ELEVATED_THRESHOLD]
    if not flagged:
        return
    print()
    print(
        f"Short squeeze risk (>= {SHORT_INTEREST_ELEVATED_THRESHOLD * 100:.0f}% of float short -- already "
        "factored into Edge above; a squeeze pushes the price UP, which can breach a short call strike):"
    )
    for r in flagged:
        print(f"  {r['ticker']}: {_format_short_interest(r)}% of float short")


def _print_dcf_detail(candidates):
    """Growth-adjusted DCF fair-value sensitivity range (see dcf_valuation.py
    and README "DCF fair value" for the full methodology). Shown as a
    separate detail section, not main-table columns -- a 3-point range
    doesn't fit a fixed-width column cleanly, and it's currently sparse
    (needs at least a 1-year revenue comparison, ideally 3+ years, from
    ingested SEC 10-K history to compute a growth rate) so most rows won't
    have one yet. Purely informational -- not factored into Edge Score."""
    valued = [r for r in candidates if r.get("dcf_fair_value_base") is not None]
    if not valued:
        return
    print()
    print("DCF fair value (growth-adjusted, low/base/high sensitivity range from a WACC/terminal-growth grid --")
    print("see README for the full methodology; NOT a single confident price target, informational only):")
    for r in valued:
        mos = r.get("dcf_margin_of_safety_pct")
        mos_str = f"{mos:+.1f}%" if mos is not None else "N/A"
        print(
            f"  {r['ticker']}: ${r['dcf_fair_value_low']:.2f} / ${r['dcf_fair_value_base']:.2f} / "
            f"${r['dcf_fair_value_high']:.2f} (low/base/high) vs current ${r['price']:.2f} "
            f"(margin of safety {mos_str})"
        )


_NEWS_THEME_LABELS = {
    "war_geopolitical": "War/geopolitical",
    "oil_commodity": "Oil/commodity",
    "supply_chain": "Supply chain",
    "tariff_trade": "Tariff/trade",
    "regulatory_legal": "Regulatory/legal",
    "other_macro": "Other macro",
}


def _print_news_sentiment_detail(candidates):
    """--show-news-sentiment (on by default): recent-news sentiment + event-
    risk themes for final candidates only, via score_news_sentiment
    (ai_narrative.py). Purely informational -- headlines are a noisy,
    time-sensitive signal, not something to filter candidates on
    automatically. Always prints every scored candidate (not just flagged
    ones), so a quiet "nothing notable" result is visible too, not just
    negative surprises."""
    scored = [r for r in candidates if r.get("news_sentiment") is not None]
    if not scored:
        return
    print()
    print("Recent-news sentiment (final candidates only, via LLM on real yfinance headlines --")
    print("informational only, not factored into Edge Score; see README for methodology):")
    for r in scored:
        ns = r["news_sentiment"]
        print(f"  {r['ticker']}: [{ns['sentiment']}] {ns['summary'] or '(no summary)'}")
        for theme in ns.get("flagged_themes", []):
            label = _NEWS_THEME_LABELS.get(theme["theme"], theme["theme"])
            print(f"      -- {label}: {theme['evidence']}")


def _print_strike_selection_detail(candidates):
    """Notes which candidates had to fall back from the requested sigma/delta
    strike method to the flat --short-otm-pct one (usually missing IV), so the
    fallback is never silent."""
    fallback = [r for r in candidates if r.get("strike_method_requested") not in (None, "otm_pct")
                and r.get("strike_method") == "otm_pct"]
    if not fallback:
        return
    print()
    print("Strike selection fell back to --short-otm-pct (requested method had no usable IV/strikes):")
    for r in fallback:
        print(f"  {r['ticker']}: requested {r['strike_method_requested']}, used otm_pct "
              f"({r.get('short_otm_pct')}% OTM)")


def _print_spread_width_detail(candidates):
    """put_credit_spread only: notes which candidates used a fixed-width basis
    (explicit --spread-width-mode, or the IV-unavailable fallback) instead of
    the normal IV-based dynamic width -- and separately, which candidates got
    narrowed below their width target by --max-loss-dollars."""
    fallback = [r for r in candidates if r.get("width_basis") == "fixed"]
    if fallback:
        print()
        print("Width basis (IV unavailable for these -- used the fixed --spread-width-strikes fallback instead of the dynamic IV-based width):")
        for r in fallback:
            print(f"  {r['ticker']}")

    fixed = [r for r in candidates if r.get("width_basis") in ("fixed_width", "fixed_width_etf")]
    if fixed:
        print()
        print("Fixed-width spreads (long leg chosen by open interest within a tolerance band):")
        for r in fixed:
            mode = "ETF mode" if r.get("width_basis") == "fixed_width_etf" else "fixed mode"
            print(f"  {r['ticker']}: {r['spread_width']:.2f}-wide ({mode}, target ${r.get('width_target_dollars')}), "
                  f"long-leg OI {r.get('long_open_interest')}")

    capped = [r for r in candidates if r.get("trimmed_for_max_loss_cap")]
    if capped:
        print()
        print("Narrowed below the width target by --max-loss-dollars (max loss would've otherwise exceeded the cap):")
        for r in capped:
            print(f"  {r['ticker']}: {r['spread_width']:.2f}-wide, max loss ${r['max_loss'] * 100:.2f}/contract")


def _print_strike_walk_detail(candidates):
    """Single-leg only: notes which candidates didn't use the requested
    --short-otm-pct strike as-is because it had a dead/too-thin bid, and how
    far _walk_to_viable_strike had to step toward the money to find one."""
    walked = [r for r in candidates if (r.get("strike_walk_steps") or 0) > 0]
    if not walked:
        return
    print()
    print("Strike walk-in (requested OTM strike had a dead/too-thin bid, stepped toward the money instead):")
    for r in walked:
        print(
            f"  {r['ticker']}: requested {r['otm_pct_requested']}% OTM -> used {r['otm_pct_used']}% OTM "
            f"({r['strike_walk_steps']} strike(s) closer to the money)"
        )


def _print_expiration_walk_detail(candidates):
    """Single-leg only: notes which candidates didn't use the expiration
    nearest SOFT_TARGET_DAYS because every strike there (even after walking
    toward the money) still failed the ROI floor, so a later expiration (up
    to MAX_DTE_DAYS out) was tried instead -- see _candidate_weekly_expirations."""
    walked = [r for r in candidates if (r.get("expiration_walk_steps") or 0) > 0]
    if not walked:
        return
    print()
    print(f"Expiration walk-in (nearest {SOFT_TARGET_DAYS}-day expiration's premium too thin even after strike walk-in,")
    print("tried a later expiration instead):")
    for r in walked:
        print(f"  {r['ticker']}: used {r['expiration']} ({r['days_to_expiration']}d out, {r['expiration_walk_steps']} expiration(s) further out)")


def _print_day_of_week_backtest(candidates):
    """Only present when --show-day-of-week-backtest was passed (see
    backtest_day_of_week_breach for what this does and does not measure)."""
    flagged = [r for r in candidates if r.get("dow_backtest")]
    if not flagged:
        return
    print()
    print(
        f"Day-of-week entry backtest ({DAY_OF_WEEK_BACKTEST_YEARS}y daily history -- breach = daily "
        "low/high crossed that day's hypothetical short strike before the next weekly-style expiration; "
        "day-level only, not a specific intraday hour, since 5y of intraday history isn't available):"
    )
    for r in flagged:
        parts = []
        for label in ("Tuesday", "Wednesday"):
            stats = r["dow_backtest"].get(label)
            if stats is None:
                parts.append(f"{label}: not enough history to evaluate")
            else:
                parts.append(
                    f"{label} entries {stats['breached']}/{stats['total_trades']} "
                    f"breached ({stats['breach_rate_pct']}%)"
                )
        print(f"  {r['ticker']}: " + " | ".join(parts))


def _print_single_leg_report(candidates, strategy_key):
    header = (
        f"{'Ticker':<8}{'Edge':>7}  {'Sector':<16}{'Price':>9}{'Qual':>6}{'Risk':>6}"
        f"{'CurrDD%':>8}{'AvgDD%':>7}{'Lo52wGap%':>10}{'Trend':>7}{'PBK':>8}"
        f"{'#Sellers':>9}{'InsSel$M':>9}{'ConcRisk':>9}{'ShortFlt%':>10}"
        f"{'Exp':>12}{'Strike':>8}{'Premium':>8}{'ROI%':>7}{'Mid':>7}{'BrkEven':>9}"
        f"{'IV%':>7}{'RV%':>7}{'IVprem':>8}{'ProbOTM%':>9}{'OI':>7}{'Sentiment':>10}"
    )
    print(header)
    print("-" * len(header))
    for r in candidates:
        sentiment = (r.get("news_sentiment") or {}).get("sentiment", "--")
        print(
            f"{_ticker_label(r):<8}{(r.get('edge_score') if r.get('edge_score') is not None else 0):>7.1f}  "
            f"{(r['sector'] or '')[:14]:<16}{r['price']:>9.2f}"
            f"{r['quality_score']:>6}{r['risk_score']:>6}"
            f"{(r.get('current_drawdown_pct') if r.get('current_drawdown_pct') is not None else 0):>8.1f}"
            f"{(r.get('avg_drawdown_pct') if r.get('avg_drawdown_pct') is not None else 0):>7.1f}"
            f"{(r.get('pct_above_52w_low') if r.get('pct_above_52w_low') is not None else 0):>10.1f}"
            f"{(r.get('trend_label') or 'N/A'):>7}{(r.get('pullback_label') or 'N/A'):>8}"
            f"{(r.get('insider_sellers') or 0):>9}{_format_insider_value_m(r):>9.1f}"
            f"{_format_concentration_risk(r):>9}{_format_short_interest(r):>10}"
            f"{r['expiration']:>12}{r['strike']:>8.1f}{r['premium']:>8.2f}{(r.get('roi_pct') or 0):>7.2f}"
            f"{r['mid_price']:>7.2f}{r['breakeven']:>9.2f}"
            f"{(r.get('implied_volatility_pct') or 0):>7.1f}{(r.get('realized_volatility_pct') or 0):>7.1f}"
            f"{(r.get('iv_premium_vs_realized_pct') or 0):>8.1f}"
            f"{(r.get('confidence_pct') if r.get('confidence_pct') is not None else 0):>9.1f}{(r.get('open_interest') or 0):>7}"
            f"{sentiment:>10}"
        )
    print()
    print("Edge = composite 0-100 ranking score (this table's sort order) blending ProbOTM%, quality_score,")
    print("risk_score, IV-vs-realized premium, return potential, concentration risk, and liquidity, then")
    print("scaled down by the day-of-week breach backtest below -- see README for the exact weights. A")
    print("screening aid for ranking filtered candidates against each other, not a probability/return estimate.")
    print("CurrDD% = current drawdown from 52w high (negative), AvgDD% = this ticker's historical average")
    print("drawdown magnitude, Lo52wGap% = how far the price sits above its 52-week low (smaller = closer to the low).")
    print("Trend = 20DMA/50DMA regime: Green = price > 20DMA > 50DMA, Yellow = price > 50DMA but below 20DMA,")
    print("Red = price < 50DMA. PBK = pullback state: Ready = 1-3% pullback toward 20DMA support plus bullish")
    print("reversal, Extended = trend is green but not pulled back enough yet, Wait = still setting up / deeper pullback.")
    print("#Sellers/InsSel$M = distinct insiders who sold on the open market / total $ sold, trailing 180 days --")
    print("informational only, not used to filter candidates (see README for why).")
    print("ConcRisk = LLM-derived 0-100 estimate of structural product/customer/supplier/geographic")
    print("concentration from the latest 10-K -- informational only, not used to filter candidates.")
    print("ShortFlt% = % of float sold short (FINRA settlement data via yfinance, stale by ~2-4 weeks by nature).")
    print("Only factored into Edge for covered_call (a squeeze pushes price UP, risking the short call) --")
    print("informational only for cash_secured_put, since the same squeeze would push price away from that strike.")
    print("Premium = bid price at a realistic fill (what a buyer is currently offering, i.e. what you as the")
    print("seller could realistically collect right now) -- the primary, conservative figure, same philosophy")
    print("as put_credit_spread's Credit. ROI% = Premium / Strike x 100 -- the actual return on the cash/stock")
    print(f"backing this trade (collateral = strike x 100 x qty), gated at a {MIN_PREMIUM_PCT_OF_STRIKE * 100:.2f}% floor")
    print("(--min-premium-pct-of-strike): candidates below it are walked to a closer strike and/or a later")
    print(f"expiration (up to {MAX_DTE_DAYS} days out, see Exp) before being dropped, rather than shown with a")
    print("near-zero premium. Mid = mid-to-mid price, shown only as an upside reference, not what you should")
    print("plan around. BrkEven = strike - Premium (puts) or strike + Premium (calls).")
    print("ProbOTM% = Black-Scholes model estimate of the probability this strike finishes out-of-the-money at")
    print("expiration (using the contract's own implied volatility) -- a model estimate, not a guarantee.")
    print("OI = open interest for this specific contract (not daily volume) -- already cleared --min-open-interest.")
    print("Sentiment = LLM-derived recent-news sentiment (positive/neutral/negative) via score_news_sentiment --")
    print("informational only, not factored into Edge Score; see the detail section below for the summary/themes.")
    if any(r.get("price_source", "live") != "live" for r in candidates):
        print("* price is the stored daily_snapshot value, not a live quote (yfinance fetch failed for this ticker).")
    _print_concentration_detail(candidates)
    _print_short_squeeze_detail(candidates, strategy_key)
    _print_strike_walk_detail(candidates)
    _print_expiration_walk_detail(candidates)
    _print_dcf_detail(candidates)
    _print_news_sentiment_detail(candidates)
    _print_day_of_week_backtest(candidates)


def _print_spread_report(candidates):
    header = (
        f"{'Ticker':<8}{'Edge':>7}  {'Sector':<11}{'Price':>9}{'Qual':>6}{'Risk':>6}"
        f"{'CurrDD%':>8}{'AvgDD%':>7}{'Lo52wGap%':>10}{'Trend':>7}{'PBK':>8}"
        f"{'#Sellers':>9}{'InsSel$M':>9}{'ConcRisk':>9}{'ShortFlt%':>10}"
        f"{'Exp':>12}{'Short':>7}{'Long':>7}{'Width':>7}{'Credit':>8}{'MidCr':>7}"
        f"{'MaxLoss':>9}{'RoR%':>7}{'BrkEven':>9}{'IV%':>7}{'Delta':>7}{'Sig':>6}{'ProbOTM%':>9}"
    )
    print(header)
    print("-" * len(header))
    for r in candidates:
        delta_txt = f"{r['short_delta']:>7.2f}" if r.get("short_delta") is not None else f"{'-':>7}"
        sigma_txt = f"{r['short_sigma_distance']:>6.2f}" if r.get("short_sigma_distance") is not None else f"{'-':>6}"
        print(
            f"{_ticker_label(r):<8}{(r.get('edge_score') if r.get('edge_score') is not None else 0):>7.1f}  "
            f"{(r['sector'] or '')[:9]:<11}{r['price']:>9.2f}"
            f"{r['quality_score']:>6}{r['risk_score']:>6}"
            f"{(r.get('current_drawdown_pct') if r.get('current_drawdown_pct') is not None else 0):>8.1f}"
            f"{(r.get('avg_drawdown_pct') if r.get('avg_drawdown_pct') is not None else 0):>7.1f}"
            f"{(r.get('pct_above_52w_low') if r.get('pct_above_52w_low') is not None else 0):>10.1f}"
            f"{(r.get('trend_label') or 'N/A'):>7}{(r.get('pullback_label') or 'N/A'):>8}"
            f"{(r.get('insider_sellers') or 0):>9}{_format_insider_value_m(r):>9.1f}"
            f"{_format_concentration_risk(r):>9}{_format_short_interest(r):>10}"
            f"{r['expiration']:>12}{r['short_strike']:>7.1f}{r['long_strike']:>7.1f}{r['spread_width']:>7.1f}"
            f"{r['net_credit']:>8.2f}{r['mid_credit']:>7.2f}{r['max_loss']:>9.2f}"
            f"{(r.get('return_on_risk_pct') or 0):>7.1f}{r['breakeven']:>9.2f}"
            f"{(r.get('implied_volatility_pct') or 0):>7.1f}"
            f"{delta_txt}{sigma_txt}"
            f"{(r.get('confidence_pct') if r.get('confidence_pct') is not None else 0):>9.1f}"
        )
    print()
    print("Edge = composite 0-100 ranking score (this table's sort order) blending ProbOTM%, quality_score,")
    print("risk_score, IV-vs-realized premium, return-on-risk, concentration risk, and liquidity, then scaled")
    print("down by the day-of-week breach backtest below -- see README for the exact weights. A screening aid")
    print("for ranking filtered candidates against each other, not a probability/return estimate.")
    print("CurrDD% = current drawdown from 52w high (negative), AvgDD% = this ticker's historical average")
    print("drawdown magnitude, Lo52wGap% = how far the price sits above its 52-week low (smaller = closer to the low).")
    print("Trend = 20DMA/50DMA regime: Green = price > 20DMA > 50DMA, Yellow = price > 50DMA but below 20DMA,")
    print("Red = price < 50DMA. PBK = pullback state: Ready = 1-3% pullback toward 20DMA support plus bullish")
    print("reversal, Extended = trend is green but not pulled back enough yet, Wait = still setting up / deeper pullback.")
    print("#Sellers/InsSel$M = distinct insiders who sold on the open market / total $ sold, trailing 180 days --")
    print("informational only, not used to filter candidates (see README for why).")
    print("ConcRisk = LLM-derived 0-100 estimate of structural product/customer/supplier/geographic")
    print("concentration from the latest 10-K -- informational only, not used to filter candidates.")
    print("ShortFlt% = % of float sold short (FINRA settlement data via yfinance, stale by ~2-4 weeks by nature)")
    print("-- purely informational here (a squeeze would push price away from a short put, not toward it),")
    print("never factored into Edge for put_credit_spread.")
    print("Short = short put strike (sold), Long = protective put strike (bought), Width = strike distance --")
    print("sized dynamically off the short leg's own IV-implied expected move (--expected-move-width-fraction,")
    print("default 0.35), not a fixed strike count; falls back to --spread-width-strikes only when IV is")
    print("unavailable (see the Width basis detail below if any candidate used the fallback). With")
    print("--spread-width-mode fixed/etf the width is a fixed dollar amount instead, and the long leg is")
    print("chosen by open interest inside a tolerance band around that width (see the Width basis detail).")
    print("Credit = net credit at a realistic bid/ask fill (sell short at bid, buy long at ask) -- the primary,")
    print("conservative figure everything else here is computed from. MidCr = what a mid-to-mid fill would give,")
    print("shown only as an upside reference, not what you should plan around. MaxLoss = width - Credit,")
    print("RoR% = max profit / max loss (both on the Credit basis), BrkEven = short strike - Credit.")
    print("Delta = |Black-Scholes delta| of the short leg (0.15 = a '15-delta' put), Sig = how many IV-implied")
    print("standard deviations the short strike sits OTM over the trade's life. Both are the same risk measured")
    print("two ways; a flat 5% OTM strike is ~0.6-0.8 sigma on a low-IV name and ~0.3-0.4 sigma on a high-IV one.")
    print("ProbOTM% = Black-Scholes model estimate of the probability the short strike finishes out-of-the-money")
    print("at expiration (using the contract's own implied volatility) -- a model estimate, not a guarantee.")
    if any(r.get("price_source", "live") != "live" for r in candidates):
        print("* price is the stored daily_snapshot value, not a live quote (yfinance fetch failed for this ticker).")
    _print_strike_selection_detail(candidates)
    _print_concentration_detail(candidates)
    _print_spread_width_detail(candidates)
    _print_dcf_detail(candidates)
    _print_news_sentiment_detail(candidates)
    _print_day_of_week_backtest(candidates)


def _print_rejections_table(rejected_rows):
    if not rejected_rows:
        return
    header = f"{'Ticker':<8}{'Sector':<20}{'Reason':<95}"
    print(header)
    print("-" * len(header))
    for r in rejected_rows:
        print(f"{r['ticker']:<8}{(r['sector'] or '')[:18]:<20}{r['reason']:<95}")


def print_report(result, show_rejected=True):
    strategy_key = result["strategy"]
    strategy = STRATEGIES[strategy_key]
    banner(f"Premium screener report: {strategy_key}")
    info(strategy["description"])
    print()

    if result.get("blocked_reason"):
        warning(f"No screening was run this cycle -- {result['blocked_reason']}.")
        info("This is a whole-run gate, not a per-ticker rejection: no individual stock's quality can "
             "override a market-wide regime/volatility signal for a bullish/neutral strategy.")
        return

    candidates = result["candidates"]
    if not candidates:
        warning("No candidates survived all filters. Consider loosening thresholds or checking the log for skip reasons.")
    elif strategy_key == "put_credit_spread":
        _print_spread_report(candidates)
    else:
        _print_single_leg_report(candidates, strategy_key)

    print()
    info(f"{len(result['avoid_list'])} tickers were excluded by the avoid list (distress/8-K/risk-score signals).")
    info("This is a screening aid, not a trade recommendation: it has no view on broad-market risk, "
         "true options liquidity beyond open interest, or position sizing.")

    if show_rejected:
        rejected = result.get("rejected") or []
        print()
        banner(f"Filtered out: {len(rejected)} ticker(s) and why")
        _print_rejections_table(rejected)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Weekly options premium-selling screener")
    parser.add_argument("--db-path", default=DB_NAME, help="Path to drawdown_analyzer.db")
    parser.add_argument("--strategy", choices=list(STRATEGIES), default="cash_secured_put")
    parser.add_argument("--max-picks", type=int, default=0,
                         help="Max final candidates after diversification. 0 (default) = no cap, keep every "
                              "candidate that clears the correlation check")
    parser.add_argument("--pool-size", type=int, default=0,
                         help="How many top-ranked names to run option/earnings checks on. 0 (default) = no cap, "
                              "evaluate the entire eligible universe")
    parser.add_argument("--short-otm-pct", type=float, default=SHORT_LEG_OTM_PCT,
                         help="How far OTM to target the short leg, e.g. 0.05 = 5%% below price for puts, above for calls")
    parser.add_argument("--short-strike-method", choices=["otm_pct", "sigma", "delta"], default=SHORT_STRIKE_METHOD,
                         help="How to choose the short leg: otm_pct (flat --short-otm-pct, legacy default), sigma "
                              "(a volatility-normalized distance using ATM IV), or delta (a Black-Scholes delta "
                              "target using each strike's own IV). Sigma/delta fall back to otm_pct when IV is "
                              "missing")
    parser.add_argument("--short-sigma", type=float, default=SHORT_TARGET_SIGMA,
                         help="--short-strike-method sigma only: how many IV-implied standard deviations OTM the "
                              "short strike should sit (default 1.0)")
    parser.add_argument("--short-delta", type=float, default=SHORT_TARGET_DELTA,
                         help="--short-strike-method delta only: target |delta| for the short leg (default 0.15, "
                              "i.e. a 15-delta put)")
    parser.add_argument("--spread-width-mode", choices=["expected_move", "fixed", "etf"], default=SPREAD_WIDTH_MODE,
                         help="put_credit_spread only: expected_move (default, IV-scaled width), fixed (use "
                              "--fixed-spread-width for every ticker), or etf (fixed width for ETFs only, "
                              "expected-move width for stocks). Fixed/ETF modes also pick the long leg by open "
                              "interest around the target width")
    parser.add_argument("--fixed-spread-width", type=float, default=FIXED_SPREAD_WIDTH,
                         help="put_credit_spread only: dollar width for --spread-width-mode fixed/etf. Default: "
                              "auto-tier ($5 for an under-$100 underlying, else $10)")
    parser.add_argument("--expected-move-width-fraction", type=float, default=EXPECTED_MOVE_WIDTH_FRACTION,
                         help="put_credit_spread only: protective long leg's distance from the short leg, as a "
                              "fraction of the short leg's own IV-implied expected move over the trade's life "
                              "(default 0.35). Higher = wider spreads on volatile names, lower = narrower")
    parser.add_argument("--spread-width-strikes", type=int, default=SPREAD_WIDTH_STRIKES,
                         help="put_credit_spread only: fallback fixed strike-count width, used only when the "
                              "short leg's IV is unavailable (rare)")
    parser.add_argument("--max-loss-dollars", type=float, default=MAX_LOSS_DOLLARS_CAP,
                         help="put_credit_spread only: hard ceiling on per-contract max loss in real dollars "
                              "(one contract = 100 shares). Default: unset, no cap. When set, overrides "
                              "--expected-move-width-fraction by narrowing the spread one strike at a time until "
                              "max loss fits under this cap, or rejects the candidate if even the narrowest "
                              "1-strike-wide spread still exceeds it")
    parser.add_argument("--sma-period", type=int, default=SMA_TREND_FILTER_PERIOD,
                         help="Trend filter: require price above this N-day SMA for bullish/neutral strategies")
    parser.add_argument("--risk-free-rate", type=float, default=RISK_FREE_RATE,
                         help="Approximate risk-free rate used in the Black-Scholes probability-of-profit estimate")
    parser.add_argument("--market-index", default=MARKET_INDEX_TICKER,
                         help="Market-regime gate: which broad-market ticker to check the trend of")
    parser.add_argument("--market-sma-period", type=int, default=MARKET_SMA_PERIOD,
                         help="Market-regime gate: block new bullish/neutral trades if --market-index is below this N-day SMA")
    parser.add_argument("--vix-threshold", type=float, default=VIX_PAUSE_THRESHOLD,
                         help="Block new bullish/neutral trades if VIX is at/above this level")
    parser.add_argument("--fomc-lookahead-days", type=int, default=FOMC_LOOKAHEAD_DAYS,
                         help="Block new trades this run (every strategy, not just bullish/neutral) if an FOMC "
                              "rate decision falls within this many days -- event-risk gate, not a directional "
                              "hike/cut bet (default 10, matching the weekly option window)")
    parser.add_argument("--ignore-fomc-gate", action="store_true",
                         help="Continue evaluating candidates even when an FOMC meeting falls within the option window. "
                              "The default whole-run FOMC safety gate remains enabled unless this is explicitly set.")
    parser.add_argument("--min-open-interest", type=int, default=MIN_OPEN_INTEREST,
                         help="Minimum open interest required on every leg (liquidity floor)")
    parser.add_argument("--min-premium-pct-of-strike", type=float, default=MIN_PREMIUM_PCT_OF_STRIKE,
                         help="cash_secured_put/covered_call only: this is also the ROI%% column/floor -- if the "
                              "--short-otm-pct strike's bid is dead or below this fraction of the strike price "
                              "(ROI), walk toward the money (never past it), then try a later expiration (up to "
                              "MAX_DTE_DAYS out) if no strike at the current one clears it either "
                              "(default 0.005 = 0.5%%)")
    parser.add_argument("--show-rejected", action=argparse.BooleanOptionalAction, default=True,
                         help="Print a table of every filtered-out ticker and why (default: on)")
    parser.add_argument("--live-history", action=argparse.BooleanOptionalAction, default=True,
                         help="Fetch today's live daily-close history (one batched yfinance call for the whole "
                              "active universe) and use it for the market 200-DMA, each ticker's 20/50-DMA and "
                              "pullback setup, 30-day realized vol, and spot price. price_history is refreshed "
                              "only weekly by the pipeline, so without this a run early in the week compares "
                              "today's market against closes up to a week old. Falls back per ticker to stored "
                              "price_history for any symbol yfinance can't answer. Disable with --no-live-history "
                              "to force the stored series everywhere.")
    parser.add_argument("--show-day-of-week-backtest", action=argparse.BooleanOptionalAction, default=True,
                         help=f"For final candidates only, backtest {DAY_OF_WEEK_BACKTEST_YEARS}y of daily history: "
                              "how often a Tuesday- vs. Wednesday-entered short strike (at --short-otm-pct) would "
                              "have been breached before the next weekly-style expiration. Day-level approximation "
                              "only (no 5y intraday data exists). On by default (adds one extra yfinance history "
                              "fetch per final candidate, not per pool candidate, so the added cost is small); "
                              "disable with --no-show-day-of-week-backtest.")
    parser.add_argument("--show-news-sentiment", action=argparse.BooleanOptionalAction, default=True,
                         help="For final candidates only, fetch recent news headlines (yfinance) and score "
                              "sentiment + event-risk themes (war/geopolitical, oil/commodity, supply chain, "
                              "tariff/trade, regulatory/legal) via LLM (GEMINI_API_KEY, same as concentration "
                              "risk scoring). On by default (one extra LLM call per final candidate, not per "
                              "pool candidate); disable with --no-show-news-sentiment.")
    args = parser.parse_args()

    result = run_screener(
        db_path=args.db_path,
        strategy_key=args.strategy,
        max_picks=args.max_picks,
        pool_size=args.pool_size,
        short_otm_pct=args.short_otm_pct,
        short_strike_method=args.short_strike_method,
        short_target_sigma=args.short_sigma,
        short_target_delta=args.short_delta,
        spread_width_mode=args.spread_width_mode,
        fixed_spread_width=args.fixed_spread_width,
        spread_width_strikes=args.spread_width_strikes,
        expected_move_width_fraction=args.expected_move_width_fraction,
        max_loss_dollars=args.max_loss_dollars,
        sma_period=args.sma_period,
        risk_free_rate=args.risk_free_rate,
        market_index=args.market_index,
        market_sma_period=args.market_sma_period,
        vix_threshold=args.vix_threshold,
        fomc_lookahead_days=args.fomc_lookahead_days,
        ignore_fomc_gate=args.ignore_fomc_gate,
        min_open_interest=args.min_open_interest,
        show_day_of_week_backtest=args.show_day_of_week_backtest,
        min_premium_pct_of_strike=args.min_premium_pct_of_strike,
        show_news_sentiment=args.show_news_sentiment,
        live_history=args.live_history,
    )
    print_report(result, show_rejected=args.show_rejected)
