"""Company & ETF resilience scorecard.

Answers the six core questions for each stock and ETF -- and the follow-up
questions flagged during the design review -- with explicit evidence rather
than a single black-box score:

  Q1 Could it go bankrupt / close / decay badly over 5-10 years?
     Split into three honest lenses -- 0-24m solvency, 2-5y durability and
     5-10y terminal resilience. No single 5-10y bankruptcy probability is
     claimed; the lenses, inputs and caveats are all written out.
  Q2 Housing-crash exposure
  Q3 Supply-chain exposure
  Q4 War / oil exposure
  Q5 Insider selling
  Q6 Profitability

Follow-ups include: 30% revenue-shock survival, dividend/buyback safety,
profit quality (OCF/NI, accruals, Beneish), growth vs sector peers, customer/
supplier/geographic concentration, AI-capex derivative exposure, tariff/China
exposure, valuation vs its own 5-year history, balance-sheet direction,
shareholder dilution, refinancing wall, and (for ETFs) closure / leverage
decay / look-through overlap.

All component scores are 0-100. Higher means stronger / more resilient
(higher-is-better) EXCEPT ``concentration_risk_score``, where higher means
more concentrated / riskier. Missing inputs yield ``None`` and lower
``confidence_pct``; nothing is fabricated to fill a score.

Phase 1 deterministic financial/insider/market metrics; Phase 2 keyword
exposure scan over the stored 10-K narrative sections (with quoted snippets
and an explicit "narrative mention, not revenue-weighted" caveat); Phase 3
market betas against SPY / SMH / homebuilders / energy / defence and ETF
holdings look-through; Phase 4 ``validate_scorecard`` diagnostic.

CLI:
    python -m stock_hunter.company_scorecard --watchlist
    python -m stock_hunter.company_scorecard --tickers KO,PEP,QQQ --format markdown
    python -m stock_hunter.company_scorecard --all --refresh-benchmarks --refresh-fund-meta
    python -m stock_hunter.company_scorecard --validate
"""
from __future__ import annotations

import argparse
import bisect
import contextlib
import difflib
import json
import math
import os
import re
import sqlite3
import statistics
import sys
from datetime import date, datetime, timedelta, timezone

from .logger import info, success, warning, error
from .schema import DB_NAME, migrate_db

try:  # imported lazily by tests that inject synthetic history
    from .sec_financials_worker import get_companyfacts_cached
except Exception:  # pragma: no cover - defensive when pandas missing
    get_companyfacts_cached = None

MODEL_VERSION = "scorecard-v2"

WATCHLIST_TICKERS = [
    "KO", "PEP", "MO", "KMB", "JNJ", "MRK", "ABBV", "MCD", "WMT", "CL",
    "T", "VZ", "PFE", "IWM", "QQQ", "XLK", "SCHD", "VWO",
]

# Benchmarks fetched on demand into scorecard_benchmarks (SPY/SMH/QQQ also
# live in price_history, so they still work offline).
BENCHMARK_SYMBOLS = ("SPY", "SMH", "ITB", "XHB", "XLE", "USO", "ITA", "QQQ", "GLD", "TLT", "HYG", "NVDA")

# Historical daily bars at/above this absolute move are treated as corporate
# actions / split artefacts (same convention as movement_stats.py).
CORP_ACTION_MOVE_PCT = 0.20

# ---------------------------------------------------------------------------
# Exposure keyword definitions (Phase 2 narrative scan)
# ---------------------------------------------------------------------------
EXPOSURE_DEFINITIONS = {
    "housing": {
        "label": "Housing / construction cycle",
        "patterns": [
            r"housing market", r"homebuilding", r"home building", r"home construction",
            r"residential construction", r"new home", r"existing home", r"mortgage rate",
            r"housing downturn", r"housing crash", r"foreclosure", r"home improvement",
            r"real estate market", r"housing starts", r"building products",
            r"construction activity", r"housing affordability",
        ],
    },
    "oil_energy": {
        "label": "Oil / energy prices",
        "patterns": [
            r"\boil\b", r"\bcrude\b", r"petroleum", r"natural gas", r"gasoline",
            r"diesel", r"fuel (?:cost|price|expense)", r"energy (?:cost|price)",
            r"refin(?:ing|ery)", r"oil and gas", r"\bopec\b", r"per barrel", r"barrel",
        ],
    },
    "war_geopolitical": {
        "label": "War / geopolitical conflict",
        "patterns": [
            r"\bwar\b", r"armed conflict", r"geopolitical", r"military conflict",
            r"invasion", r"sanction", r"terror", r"hostilities", r"international conflict",
            r"defense spending", r"national security", r"\bukraine\b",
            r"\brussia\b", r"\bisrael\b", r"taiwan strait", r"red sea",
            r"shipping routes?", r"military action",
        ],
    },
    "supply_chain": {
        "label": "Supply chain / logistics",
        "patterns": [
            r"supply chain", r"suppliers?", r"single source", r"sole source",
            r"contract manufacturer", r"raw materials?", r"component shortages?",
            r"logistics", r"shipping", r"port congestion", r"freight",
            r"distribution network", r"manufacturing (?:facility|facilities|operations)",
            r"inventory",
        ],
    },
    "tariffs_trade": {
        "label": "Tariffs / trade policy",
        "patterns": [
            r"tariffs?", r"trade (?:policy|war|restrictions?|tensions?)",
            r"import (?:duties|tariffs|restrictions)", r"export controls?", r"customs",
            r"protectionis[mt]", r"world trade organization", r"\bwto\b",
            r"most favored nation", r"trade agreement",
        ],
    },
    "china_asia": {
        "label": "China / Asia exposure",
        "patterns": [
            r"\bchina\b", r"chinese", r"hong kong", r"\btaiwan\b", r"\bkorea\b",
            r"asia[- ]pacific", r"\basia\b", r"emerging markets?", r"\bindia\b",
            r"\bjapan\b",
        ],
    },
    "ai_capex": {
        "label": "AI / data-centre capex",
        "patterns": [
            r"artificial intelligence", r"\bai\b", r"machine learning",
            r"data cent(?:er|re)s?", r"cloud (?:computing|infrastructure|services)",
            r"semiconductors?", r"\bchips?\b", r"\bgpu", r"accelerated computing",
            r"high[- ]performance computing", r"hyperscal", r"digital transformation",
            r"automation",
        ],
    },
    "regulation_legal": {
        "label": "Regulation / litigation",
        "patterns": [
            r"regulat(?:ion|ory|ions)", r"litigation", r"lawsuit", r"class action",
            r"antitrust", r"compliance", r"\bfda\b", r"patent", r"intellectual property",
            r"tax (?:law|legislation|reform|rate)", r"\bsec\b", r"privacy",
            r"environmental", r"\bepa\b", r"product liability",
        ],
    },
    "patent_cliff": {
        "label": "Patent cliff / exclusivity loss",
        "patterns": [
            r"patent (?:expir|cliff|protection|lawsuit|challenge)", r"loss of exclusivity",
            r"generic (?:competition|entry|erosion)", r"biosimilar",
            r"expiration of patents?", r"\bloe\b",
        ],
    },
    "customer_concentration": {
        "label": "Customer concentration",
        "patterns": [
            r"largest customers?", r"major customers?", r"top (?:ten|10|five|5) customers?",
            r"significant customer", r"customer concentration", r"one customer",
            r"walmart", r"represent(?:ed|s) .{0,30}(?:of|%) (?:our )?(?:net )?(?:revenue|sales)",
        ],
    },
    "supplier_concentration": {
        "label": "Supplier concentration",
        "patterns": [
            r"sole supplier", r"single supplier", r"single source", r"sole source",
            r"supplier concentration", r"limited (?:number of )?suppliers",
            r"depend(?:s|ent)? on .{0,30}suppliers?", r"raw material shortages?",
        ],
    },
    "geographic_concentration": {
        "label": "Geographic concentration",
        "patterns": [
            r"geographic concentration", r"substantially all of (?:our )?(?:revenue|sales)",
            r"international (?:operations|sales|revenue)", r"outside the united states",
            r"foreign (?:operations|exchange|currency)",
        ],
    },
}

for _k, _v in EXPOSURE_DEFINITIONS.items():
    _v["compiled"] = [re.compile(p, re.IGNORECASE) for p in _v["patterns"]]

# ---------------------------------------------------------------------------
# Companyfacts annual-history field definitions
# (tags, allowed units, flow=True needs a full-year 340-386 day duration)
# ---------------------------------------------------------------------------
HISTORY_FIELDS = {
    "revenue": (
        ["Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax",
         "SalesRevenueNet", "RevenueFromContractWithCustomerExcludingTax"],
        ["USD"], True),
    "net_income": (
        ["NetIncomeLoss", "NetIncomeLossAvailableToCommonStockholdersBasic", "ProfitLoss"],
        ["USD"], True),
    "operating_income": (["OperatingIncomeLoss"], ["USD"], True),
    "gross_profit": (["GrossProfit"], ["USD"], True),
    "ocf": (
        ["NetCashProvidedByUsedInOperatingActivities",
         "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations"],
        ["USD"], True),
    "capex": (
        ["PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireProductiveAssets"],
        ["USD"], True),
    "dividends_paid": (
        ["PaymentsOfDividendsCommonStock", "PaymentsOfDividends",
         "DividendsCommonStockCash", "PaymentsOfOrdinaryDividends"],
        ["USD"], True),
    "eps_diluted": (
        ["EarningsPerShareDiluted", "EarningsPerShareDilutedAndBasic",
         "EarningsPerShareBasicAndDiluted"],
        ["USD/shares", "USD/share", "pure", "USD"], True),
    "equity": (
        ["StockholdersEquity", "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"],
        ["USD"], False),
    "total_assets": (["Assets"], ["USD"], False),
    "total_debt": (
        ["LongTermDebtAndCapitalLeaseObligations", "LongTermDebtAndFinanceLeaseObligations",
         "LongTermDebtNoncurrent", "DebtAndCapitalLeaseObligations", "LongTermDebtCurrent",
         "ShortTermBorrowings", "CurrentPortionOfLongTermDebt"],
        ["USD"], False),
    "cash": (
        ["CashAndCashEquivalentsAtCarryingValue",
         "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents"],
        ["USD"], False),
    "current_assets": (["AssetsCurrent"], ["USD"], False),
    "current_liabilities": (["LiabilitiesCurrent"], ["USD"], False),
    "receivables": (
        ["AccountsReceivableNetCurrent", "AccountsReceivableNet", "ReceivablesNetCurrent"],
        ["USD"], False),
    "inventory": (["InventoryNet", "InventoryGross"], ["USD"], False),
    "shares_diluted": (["WeightedAverageNumberOfDilutedSharesOutstanding"], ["shares"], True),
    "shares_outstanding": (
        ["CommonStockSharesOutstanding", "EntityCommonStockSharesOutstanding"],
        ["shares"], False),
    "debt_due_1y": (
        ["LongTermDebtMaturitiesRepaymentsOfPrincipalInNextTwelveMonths", "LongTermDebtCurrent"],
        ["USD"], False),
    "debt_due_2y": (["LongTermDebtMaturitiesRepaymentsOfPrincipalInYearTwo"], ["USD"], False),
    "debt_due_3y": (["LongTermDebtMaturitiesRepaymentsOfPrincipalInYearThree"], ["USD"], False),
    "debt_due_4y": (["LongTermDebtMaturitiesRepaymentsOfPrincipalInYearFour"], ["USD"], False),
    "debt_due_5y": (["LongTermDebtMaturitiesRepaymentsOfPrincipalInYearFive"], ["USD"], False),
    "debt_after_5y": (
        ["LongTermDebtMaturitiesRepaymentsOfPrincipalAfterYearFive"], ["USD"], False),
    # --- dilution / buybacks / capital allocation (companyfacts, 10-K annual)
    "sbc": (
        ["ShareBasedCompensation", "AllocatedShareBasedCompensationExpense"],
        ["USD"], True),
    "buybacks": (
        ["PaymentsForRepurchaseOfCommonStock"], ["USD"], True),
    "share_issuance_proceeds": (
        ["ProceedsFromIssuanceOfCommonStock", "ProceedsFromStockOptionsExercised"],
        ["USD"], True),
    "dps": (
        ["CommonStockDividendsPerShareDeclared", "CommonStockDividendsPerShareCashPaid"],
        ["USD/shares", "USD/share", "pure", "USD"], True),
    # --- income statement / credit trends (companyfacts, 10-K annual)
    "depreciation_amortization": (
        ["DepreciationDepletionAndAmortization", "DepreciationAmortizationAndAccretionNet",
         "DepreciationAndAmortization", "Depreciation"],
        ["USD"], True),
    "interest_expense": (
        ["InterestExpense", "InterestExpenseNonoperating", "InterestAndDebtExpense",
         "InterestExpenseDebt"],
        ["USD"], True),
}

SHARE_FIELDS = {"shares_diluted", "shares_outstanding"}


# ---------------------------------------------------------------------------
# Small numeric / formatting helpers
# ---------------------------------------------------------------------------
def _num(value):
    try:
        if value is None:
            return None
        f = float(value)
        if not math.isfinite(f):
            return None
        return f
    except (TypeError, ValueError):
        return None


def _safe_div(numerator, denominator):
    n = _num(numerator)
    d = _num(denominator)
    if n is None or d is None or d == 0:
        return None
    return n / d


def _pct_change(new, old):
    n, o = _num(new), _num(old)
    if n is None or o is None or o == 0:
        return None
    return (n - o) / abs(o)


def _clamp(value, lo=0.0, hi=100.0):
    return max(lo, min(hi, float(value)))


def _round(value, digits=2):
    if value is None:
        return None
    try:
        f = float(value)
        if not math.isfinite(f):
            return None
        return round(f, digits)
    except (TypeError, ValueError):
        return None


def _fmt_money(value):
    v = _num(value)
    if v is None:
        return "n/a"
    sign = "-" if v < 0 else ""
    v = abs(v)
    if v >= 1e12:
        return f"{sign}${v / 1e12:.2f}T"
    if v >= 1e9:
        return f"{sign}${v / 1e9:.2f}B"
    if v >= 1e6:
        return f"{sign}${v / 1e6:.2f}M"
    if v >= 1e3:
        return f"{sign}${v / 1e3:.1f}K"
    return f"{sign}${v:.2f}"


def _fmt_pct(fraction, digits=1):
    v = _num(fraction)
    if v is None:
        return "n/a"
    return f"{v * 100:.{digits}f}%"


def _fmt_ratio(value, digits=2):
    v = _num(value)
    return "n/a" if v is None else f"{v:.{digits}f}x"


def _fmt_opt(value, digits=None):
    """Render an optional metric without leaking Python None into evidence."""
    if value is None:
        return "n/a"
    v = _num(value)
    if v is None:
        return str(value)
    if digits is not None:
        return f"{v:.{digits}f}"
    if float(v).is_integer():
        return str(int(v))
    return f"{v:.2f}".rstrip("0").rstrip(".")


def _apply_confidence_adjustments(base_pct, adjustments):
    """Apply transparent reliability discounts to a coverage percentage.

    ``adjustments`` is a list of ``(reason, factor)`` pairs. The notes are
    stored/rendered so the final confidence number is explainable.
    """
    pct = float(base_pct or 0.0)
    notes = []
    for reason, factor in adjustments:
        if pct <= 0:
            break
        pct = pct * factor
        notes.append(f"x{factor:.2f} {reason}")
    return round(pct, 1), notes


def _decode_round(value, digits=2):
    """Round floats recursively for JSON evidence (keeps None / strings)."""
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return round(value, digits)
    if isinstance(value, dict):
        return {k: _decode_round(v, digits) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_decode_round(v, digits) for v in value]
    return value


# ---------------------------------------------------------------------------
# Phase 1 -- annual history from cached SEC companyfacts
# ---------------------------------------------------------------------------
def _series_for_tag(payload, units, flow, normalize_shares=False):
    """Return {end_date: value} for one us-gaap tag payload."""
    best = {}
    for unit in units:
        entries = payload.get("units", {}).get(unit)
        if not entries:
            continue
        by_end = {}
        for entry in entries:
            form = entry.get("form")
            if form not in ("10-K", "10-K/A"):
                continue
            end = entry.get("end")
            val = entry.get("val")
            if end is None or val is None:
                continue
            if flow:
                start = entry.get("start")
                if not start:
                    continue
                try:
                    days = (date.fromisoformat(str(end)[:10]) - date.fromisoformat(str(start)[:10])).days
                except ValueError:
                    continue
                if not (340 <= days <= 386):
                    continue
            try:
                val = float(val)
            except (TypeError, ValueError):
                continue
            if normalize_shares and 0 < val < 100_000:
                val = val * 1_000_000.0  # some filers report millions
            filed = str(entry.get("filed") or "")
            prev = by_end.get(end)
            if prev is None or filed >= prev[0]:
                by_end[end] = (filed, val)
        if len(by_end) > len(best):
            best = {k: v[1] for k, v in by_end.items()}
        elif len(by_end) == len(best) and by_end and best:
            if max(by_end) > max(best):
                best = {k: v[1] for k, v in by_end.items()}
    return best


def extract_annual_history(facts, max_years=6):
    """Extract annual XBRL series from a companyfacts payload.

    Returns ``{field: {end_date: value}}`` keeping at most ``max_years``
    fiscal years. For each field the US-GAAP tag whose history reaches the
    most recent fiscal year wins (companies rename revenue/dividend concepts
    over time; mixing tags would splice different definitions together).
    """
    if not facts or "facts" not in facts:
        return {}
    usgaap = facts.get("facts", {}).get("us-gaap", {})
    if not usgaap:
        return {}
    result = {}
    for field, (tags, units, flow) in HISTORY_FIELDS.items():
        best = {}
        for tag in tags:
            payload = usgaap.get(tag)
            if not payload:
                continue
            series = _series_for_tag(
                payload, units, flow, normalize_shares=(field in SHARE_FIELDS)
            )
            if not series:
                continue
            if (not best) or (max(series) > max(best)) or (
                max(series) == max(best) and len(series) > len(best)
            ):
                best = series
        if best:
            ordered = sorted(best.items())[-max_years:]
            result[field] = {k: v for k, v in ordered}
    return result


def load_annual_history(ticker, cik, max_age_days=30):
    """Load multi-year annual history from cached SEC companyfacts.

    If the current filer CIK yields no annual observations (for example a
    successor holding company created after a reorganisation), fall back to
    other cached companyfacts snapshots for the same ticker and keep the one
    reaching the latest fiscal year.
    """
    if get_companyfacts_cached is None or not ticker or not cik:
        return {}
    primary = str(cik).zfill(10)
    candidates = [primary]
    try:
        from .sec_financials_worker import COMPANYFACTS_CACHE_DIR
        prefix = f"{ticker.upper()}_"
        if COMPANYFACTS_CACHE_DIR.is_dir():
            for name in sorted(os.listdir(COMPANYFACTS_CACHE_DIR)):
                if name.startswith(prefix) and name.endswith(".json"):
                    alt = name[len(prefix):-5]
                    if alt != primary:
                        candidates.append(alt)
    except Exception:
        pass
    best = {}
    best_end = ""
    for candidate in candidates:
        try:
            facts = get_companyfacts_cached(ticker, candidate, max_age_days=max_age_days)
        except Exception:
            continue
        if not facts:
            continue
        try:
            hist = extract_annual_history(facts)
        except Exception:
            continue
        if not hist:
            continue
        ends = [max(series) for series in hist.values() if series]
        latest = max(ends) if ends else ""
        if (not best or latest > best_end
                or (latest == best_end and len(hist) > len(best))):
            best, best_end = hist, latest
    return best


def _hist_pairs(history, field):
    series = (history or {}).get(field)
    if not series:
        return []
    pairs = []
    for end, val in series.items():
        v = _num(val)
        if v is not None:
            pairs.append((str(end)[:10], v))
    pairs.sort()
    return pairs


def _hist_latest(history, field):
    pairs = _hist_pairs(history, field)
    return (pairs[-1][1], pairs[-1][0]) if pairs else (None, None)


def _hist_prior(history, field):
    pairs = _hist_pairs(history, field)
    return (pairs[-2][1], pairs[-2][0]) if len(pairs) >= 2 else (None, None)


def _hist_yoy(history, field):
    pairs = _hist_pairs(history, field)
    if len(pairs) < 2:
        return None
    return _pct_change(pairs[-1][1], pairs[-2][1])


def _hist_cagr(history, field, max_years=5):
    pairs = _hist_pairs(history, field)[-max_years:]
    if len(pairs) < 2:
        return None
    first_d, first_v = pairs[0]
    last_d, last_v = pairs[-1]
    if first_v <= 0 or last_v <= 0:
        return None
    try:
        span = (date.fromisoformat(last_d) - date.fromisoformat(first_d)).days / 365.25
    except ValueError:
        return None
    if span < 1:
        return None
    return (last_v / first_v) ** (1.0 / span) - 1.0


def _hist_growth_vol(history, field):
    pairs = _hist_pairs(history, field)
    growths = []
    for (_, prev), (_, cur) in zip(pairs, pairs[1:]):
        g = _pct_change(cur, prev)
        if g is not None:
            growths.append(g)
    if len(growths) < 2:
        return None
    return statistics.pstdev(growths)


# ---------------------------------------------------------------------------
# Narrative text + keyword exposure scan (Phase 2)
# ---------------------------------------------------------------------------
def _parse_narrative_blob(value):
    if value is None:
        return None
    if isinstance(value, (list, dict)):
        if isinstance(value, list):
            return "\n".join(str(x) for x in value if x)
        return value.get("text") or value.get("summary")
    text = str(value).strip()
    if not text:
        return None
    if text[0] in "{[":
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                return parsed.get("text") or parsed.get("summary") or text
            if isinstance(parsed, list):
                return "\n".join(str(x) for x in parsed if x)
        except Exception:
            return text
    return text


def _narrative_columns(form_type):
    q = "10-Q" if form_type == "10-Q" else "10-K"
    return q


def read_narrative_texts(cursor, ticker):
    """Read stored narrative sections for the latest 10-K (fallback 10-Q).

    Returns ``(filing_date, form_type, [(label, text), ...])``. The stored
    sections are truncated to ~5,000 characters per field by the extractor, so
    the callers always caveat the keyword scan as partial coverage.
    """
    columns = [
        ("narrative_business", "business"),
        ("narrative_risk_factors", "risk factors"),
        ("narrative_mda", "MD&A"),
        ("comprehensive_summary", "comprehensive summary"),
        ("risk_summary", "risk summary"),
        ("md_a_summary", "MD&A summary"),
    ]
    for form_type in ("10-K", "10-Q"):
        try:
            row = cursor.execute(
                f"""SELECT filing_date, {', '.join(c for c, _ in columns)}
                    FROM sec_financials
                    WHERE ticker = ? AND form_type = ?
                    ORDER BY filing_date DESC, id DESC LIMIT 1""",
                (ticker, form_type),
            ).fetchone()
        except sqlite3.OperationalError:
            row = None
        if not row:
            continue
        texts = []
        seen = set()
        filing_date = row[0]
        for idx, (_, label) in enumerate(columns, start=1):
            parsed = _parse_narrative_blob(row[idx])
            if not parsed:
                continue
            parsed = str(parsed).strip()
            if len(parsed) < 20:
                continue
            norm = parsed[:200].lower()
            if norm in seen:
                continue
            seen.add(norm)
            texts.append((f"{form_type} {label} ({filing_date})", parsed))
        if texts:
            return filing_date, form_type, texts
    return None, None, []


def _snippet(sentence, match, max_len=240):
    if len(sentence) <= max_len:
        return sentence
    center = match.start() if match else 0
    start = max(0, center - max_len // 2)
    end = min(len(sentence), start + max_len)
    start = max(0, end - max_len)
    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(sentence) else ""
    return f"{prefix}{sentence[start:end].strip()}{suffix}"


def scan_exposures(texts, max_quotes=3):
    """Keyword-scan narrative sections. Returns per-exposure counts + quotes."""
    result = {}
    for key, definition in EXPOSURE_DEFINITIONS.items():
        result[key] = {
            "label": definition["label"],
            "mention_count": 0,
            "quotes": [],
        }
    seen_quotes = set()
    for source, raw in texts or []:
        try:
            sentences = re.split(r"(?<=[.!?])\s+|\n+", str(raw))
        except Exception:
            continue
        for sentence in sentences:
            sentence = " ".join(sentence.split())
            if len(sentence) < 12:
                continue
            for key, definition in EXPOSURE_DEFINITIONS.items():
                matched = None
                for pattern in definition["compiled"]:
                    matched = pattern.search(sentence)
                    if matched:
                        break
                if not matched:
                    continue
                result[key]["mention_count"] += 1
                if len(result[key]["quotes"]) < max_quotes:
                    quote = _snippet(sentence, matched)
                    dedupe_key = (key, quote.lower())
                    if dedupe_key not in seen_quotes:
                        seen_quotes.add(dedupe_key)
                        result[key]["quotes"].append({"source": source, "quote": quote})
    return result


_DISCLOSED_PCT_SPECS = {
    "top_customer_pct": {
        "required": r"(top\s+(?:ten|10|five|5)\s+customers?|largest\s+customers?|one\s+customer|single\s+customer|"
                    r"customer\s+concentration|customers?\s+(?:accounted|represented|comprised))",
        "context": r"(revenue|sales|accounts\s+receivable)",
    },
    "data_center_revenue_pct": {
        "required": r"data\s+cent(?:er|re)s?",
        "context": r"(revenue|sales|net\s+sales)",
    },
    "china_revenue_pct": {
        "required": r"\bchina\b",
        "context": r"(revenue|sales|net\s+sales)",
    },
    "taiwan_revenue_pct": {
        "required": r"\btaiwan\b",
        "context": r"(revenue|sales|net\s+sales)",
    },
    "mexico_revenue_pct": {
        "required": r"\bmexico\b",
        "context": r"(revenue|sales|net\s+sales)",
    },
    "non_us_revenue_pct": {
        "required": r"(outside\s+(?:of\s+)?the\s+united\s+states|international\s+customers?|foreign\s+customers?)",
        "context": r"(revenue|sales|net\s+sales)",
    },
    "import_cost_pct": {
        "required": r"(tariffs?|import\s+(?:costs?|duties|prices?))",
        "context": r"(cost|expense|margin|price)",
    },
    "top_supplier_pct": {
        "required": r"(top\s+(?:supplier|vendors?)|largest\s+(?:supplier|vendors?)|single\s+supplier|sole\s+supplier|supplier\s+concentration)",
        "context": r"(purchases?|cost|supplier|vendor|materials?)",
    },
    "asia_revenue_pct": {
        "required": r"(asia(?:[- ]pacific)?|asian)",
        "context": r"(revenue|sales|net\s+sales)",
    },
    "fixed_rate_debt_pct": {
        "required": r"(fixed[- ]rate\s+(?:debt|notes|borrowings)|debt[^.\n]{0,40}fixed[- ]rate)",
        "context": r"(debt|borrowings|principal|total)",
    },
    "variable_rate_debt_pct": {
        "required": r"(variable[- ]rate\s+(?:debt|notes|borrowings)|floating[- ]rate\s+(?:debt|notes|borrowings)|debt[^.\n]{0,40}variable[- ]rate)",
        "context": r"(debt|borrowings|principal|total)",
    },
}
_PCT_RE = re.compile(r"(\d{1,3}(?:\.\d+)?)\s*%")
for _spec in _DISCLOSED_PCT_SPECS.values():
    _spec["compiled"] = re.compile(_spec["required"], re.IGNORECASE)
    _spec["ctx_compiled"] = re.compile(_spec["context"], re.IGNORECASE)


def extract_disclosed_pct_quotes(texts, max_quotes=2):
    """Pull percentage disclosures from the stored narrative excerpts.

    The stored 10-K sections are truncated (~5k chars each), so most filers
    will not have a given metric here. We return the *quoted sentence* and the
    raw percentage(s) exactly as written rather than turning it into a clean
    structured field -- the user can see the context and judge it.
    """
    result = {}
    for key, spec in _DISCLOSED_PCT_SPECS.items():
        found = []
        seen = set()
        for source, raw in texts or []:
            if len(found) >= max_quotes:
                break
            try:
                sentences = re.split(r"(?<=[.!?])\s+|\n+", str(raw))
            except Exception:
                continue
            for sentence in sentences:
                sentence = " ".join(sentence.split())
                if len(sentence) < 20 or len(found) >= max_quotes:
                    continue
                if not spec["compiled"].search(sentence):
                    continue
                if not spec["ctx_compiled"].search(sentence):
                    continue
                pcts = [float(m) for m in _PCT_RE.findall(sentence)]
                if not pcts:
                    continue
                quote = _snippet(sentence, spec["compiled"].search(sentence), max_len=260)
                dedupe = quote.lower()
                if dedupe in seen:
                    continue
                seen.add(dedupe)
                found.append({
                    "pcts": pcts,
                    "quote": quote,
                    "source": source,
                })
        result[key] = found
    return result


def _disclosed_evidence(disclosed, key, label):
    items = (disclosed or {}).get(key) or []
    if not items:
        return [f"{label}: no explicit percentage found in the stored (truncated) 10-K narrative excerpts."]
    out = []
    for item in items[:2]:
        pct_txt = ", ".join(f"{p:g}%" for p in item.get("pcts", []))
        out.append(f"{label} ({pct_txt}) -- \"{item['quote']}\" [{item.get('source', 'n/a')}]")
    return out


def _mention_label(count):
    if count <= 0:
        return "none detected"
    if count <= 2:
        return "low (narrative mention)"
    if count <= 6:
        return "moderate (narrative mention)"
    return "elevated (narrative mention)"


# ---------------------------------------------------------------------------
# Insider trading profile
# ---------------------------------------------------------------------------
def _parse_iso_date(value):
    if value is None:
        return None
    text = str(value)[:10]
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def compute_insider_profile(cursor, ticker, as_of=None):
    """Open-market insider activity (code S sale / P purchase).

    Grants (A), option exercises (M), tax withholding (F), etc. are counted
    separately and excluded from the net signal. Window = rolling days back
    from ``as_of`` (default today). Tenb5-1 plan flags are not in the data.
    """
    as_of_date = _parse_iso_date(as_of) or date.today()
    try:
        rows = cursor.execute(
            """SELECT trade_date, filing_date, insider_name, title, code,
                      transaction_type, shares, price_per_share, total_value
               FROM insider_trades WHERE ticker = ?""",
            (ticker,),
        ).fetchall()
    except sqlite3.OperationalError:
        rows = []

    windows = {w: {"sales_usd": 0.0, "purchases_usd": 0.0, "n_sales": 0,
                   "n_purchases": 0, "distinct_sellers": set(), "distinct_buyers": set(),
                   "other_tx": 0} for w in (90, 180, 365)}
    latest_trade = None
    for row in rows:
        trade_date = _parse_iso_date(row[0]) or _parse_iso_date(row[1])
        if trade_date is None:
            continue
        if latest_trade is None or trade_date > latest_trade:
            latest_trade = trade_date
        code = (row[4] or "").strip().upper()
        tx = (row[5] or "").strip().lower()
        is_sale = code == "S" or (not code and "sale" in tx and "purchase" not in tx)
        is_purchase = code == "P" or (not code and "purchase" in tx)
        value = _num(row[8])
        if value is None:
            shares = _num(row[6])
            price = _num(row[7])
            value = shares * price if shares is not None and price is not None else 0.0
        name = (row[2] or "unknown").strip()
        for w in windows:
            if (as_of_date - trade_date).days > w:
                continue
            bucket = windows[w]
            if is_sale and not is_purchase:
                bucket["sales_usd"] += float(value or 0.0)
                bucket["n_sales"] += 1
                bucket["distinct_sellers"].add(name)
            elif is_purchase:
                bucket["purchases_usd"] += float(value or 0.0)
                bucket["n_purchases"] += 1
                bucket["distinct_buyers"].add(name)
            else:
                bucket["other_tx"] += 1

    serialised = {}
    for w, bucket in windows.items():
        serialised[str(w)] = {
            "sales_usd": round(bucket["sales_usd"], 2),
            "purchases_usd": round(bucket["purchases_usd"], 2),
            "net_usd": round(bucket["purchases_usd"] - bucket["sales_usd"], 2),
            "n_sales": bucket["n_sales"],
            "n_purchases": bucket["n_purchases"],
            "distinct_sellers": len(bucket["distinct_sellers"]),
            "distinct_buyers": len(bucket["distinct_buyers"]),
            "other_tx": bucket["other_tx"],
        }
    return {
        "ticker": ticker,
        "as_of": as_of_date.isoformat(),
        "latest_trade_date": latest_trade.isoformat() if latest_trade else None,
        "windows": serialised,
    }


def score_insider(profile):
    """0-100 higher = healthier insider behaviour; returns (score, confidence)."""
    if not profile:
        return None, "low"
    w = profile["windows"].get("180", {})
    total = (w.get("sales_usd") or 0.0) + (w.get("purchases_usd") or 0.0)
    if total <= 0:
        w = profile["windows"].get("365", {})
        total = (w.get("sales_usd") or 0.0) + (w.get("purchases_usd") or 0.0)
    if total <= 0:
        return 50.0, "low"
    net_ratio = ((w.get("purchases_usd") or 0.0) - (w.get("sales_usd") or 0.0)) / total
    score = 50.0 + 40.0 * net_ratio
    if (w.get("distinct_sellers") or 0) >= 3 and (w.get("distinct_buyers") or 0) == 0:
        score -= 10.0
    if (w.get("distinct_buyers") or 0) >= 3 and w.get("n_sales", 0) == 0:
        score += 5.0
    n_tx = (w.get("n_sales") or 0) + (w.get("n_purchases") or 0)
    confidence = "high" if n_tx >= 3 else ("medium" if n_tx >= 1 else "low")
    return round(_clamp(score, 5, 95), 1), confidence


# ---------------------------------------------------------------------------
# Market profile (Phase 3): betas, drawdowns, volatility
# ---------------------------------------------------------------------------
def _load_close_series(cursor, ticker):
    series = {}
    try:
        rows = cursor.execute(
            "SELECT trade_date, close_price FROM price_history WHERE ticker = ? ORDER BY trade_date",
            (ticker,),
        ).fetchall()
        for d, c in rows:
            val = _num(c)
            if val is not None and val > 0:
                series[str(d)[:10]] = val
    except sqlite3.OperationalError:
        pass
    return series


def load_benchmark_series(cursor, symbols=BENCHMARK_SYMBOLS):
    """Load benchmark closes from scorecard_benchmarks, fallback price_history.

    Once a symbol has been refreshed into ``scorecard_benchmarks`` the fetched
    (adjusted) series is used on its own rather than spliced onto unadjusted
    ``price_history`` closes -- mixing the two would corrupt returns on any
    dividend/split day.
    """
    out = {}
    for symbol in symbols:
        fetched = {}
        try:
            rows = cursor.execute(
                "SELECT trade_date, close_price FROM scorecard_benchmarks WHERE benchmark = ?",
                (symbol,),
            ).fetchall()
            for d, c in rows:
                val = _num(c)
                if val is not None and val > 0:
                    fetched[str(d)[:10]] = val
        except sqlite3.OperationalError:
            pass
        if fetched:
            out[symbol] = fetched
            continue
        stored = _load_close_series(cursor, symbol)
        if stored:
            out[symbol] = stored
    return out


def _returns_from_closes(closes_by_date, min_date=None):
    dates = sorted(closes_by_date)
    if min_date:
        dates = [d for d in dates if d >= min_date]
    rets = {}
    for prev_d, d in zip(dates, dates[1:]):
        prev = closes_by_date[prev_d]
        cur = closes_by_date[d]
        if prev <= 0:
            continue
        r = cur / prev - 1.0
        if abs(r) >= CORP_ACTION_MOVE_PCT:
            continue  # corporate action / split artefact
        rets[d] = r
    return rets


def _align_returns(a, b):
    keys = sorted(set(a) & set(b))
    return [a[k] for k in keys], [b[k] for k in keys]


def _beta_corr(asset_rets, bench_rets):
    if len(asset_rets) < 40:
        return None, None
    ma = sum(asset_rets) / len(asset_rets)
    mb = sum(bench_rets) / len(bench_rets)
    cov = sum((x - ma) * (y - mb) for x, y in zip(asset_rets, bench_rets))
    var_b = sum((y - mb) ** 2 for y in bench_rets)
    var_a = sum((x - ma) ** 2 for x in asset_rets)
    if var_b <= 0 or var_a <= 0:
        return None, None
    beta = cov / var_b
    corr = cov / math.sqrt(var_a * var_b)
    return round(beta, 3), round(corr, 3)


def _max_drawdown_pct(closes_by_date, min_date=None):
    dates = sorted(closes_by_date)
    if min_date:
        dates = [d for d in dates if d >= min_date]
    if not dates:
        return None
    peak = None
    worst = 0.0
    for d in dates:
        c = closes_by_date[d]
        peak = c if peak is None or c > peak else peak
        if peak and peak > 0:
            dd = c / peak - 1.0
            if dd < worst:
                worst = dd
    return round(worst * 100.0, 2)


def compute_market_profile(cursor, ticker, benchmarks=None, as_of=None):
    """Trailing betas / vol / drawdowns from stored price history.

    Housing beta uses ITB (fallback XHB); oil uses XLE (fallback USO); war /
    defence uses ITA. If a benchmark was never fetched, that beta is None and
    the answer says so rather than guessing.
    """
    benchmarks = benchmarks if benchmarks is not None else load_benchmark_series(cursor)
    closes = _load_close_series(cursor, ticker)
    if not closes:
        return {"available": False}
    today = _parse_iso_date(as_of) or date.today()
    cutoff_2y = (today - timedelta(days=760)).isoformat()
    rets = _returns_from_closes(closes, min_date=cutoff_2y)
    profile = {
        "available": True,
        "as_of_price_date": max(closes),
        "observations_2y": len(rets),
    }
    for name, symbols in (
        ("spy", ["SPY"]),
        ("qqq", ["QQQ"]),
        ("smh", ["SMH"]),
        ("nvda", ["NVDA"]),
        ("housing", ["ITB", "XHB"]),
        ("oil", ["XLE", "USO"]),
        ("defense", ["ITA"]),
        ("gold", ["GLD"]),
    ):
        for symbol in symbols:
            bench = benchmarks.get(symbol)
            if not bench:
                continue
            bench_rets = _returns_from_closes(bench, min_date=cutoff_2y)
            a, b = _align_returns(rets, bench_rets)
            beta, corr = _beta_corr(a, b)
            if beta is not None:
                profile[f"beta_{name}"] = beta
                profile[f"corr_{name}"] = corr
                profile[f"benchmark_{name}"] = symbol
                break
    # Volatility (last ~252 sessions) and multi-horizon drawdowns
    ordered_dates = sorted(closes)
    last_252 = [d for d in ordered_dates if d >= (today - timedelta(days=380)).isoformat()]
    rets_1y = list(_returns_from_closes({d: closes[d] for d in last_252}).values())
    if len(rets_1y) >= 30:
        mean = sum(rets_1y) / len(rets_1y)
        var = sum((r - mean) ** 2 for r in rets_1y) / max(len(rets_1y) - 1, 1)
        profile["realized_vol_1y_pct"] = round(math.sqrt(var) * math.sqrt(252) * 100.0, 2)
    profile["max_drawdown_1y_pct"] = _max_drawdown_pct(closes, min_date=(today - timedelta(days=380)).isoformat())
    profile["max_drawdown_5y_pct"] = _max_drawdown_pct(closes)
    # Trailing price returns (dividends excluded)
    for label, days in (("1y", 365), ("3y", 1095)):
        cutoff = (today - timedelta(days=days)).isoformat()
        prior = [d for d in ordered_dates if d <= cutoff]
        if prior:
            start_d = prior[-1]
            profile[f"return_{label}_pct"] = round((closes[max(closes)] / closes[start_d] - 1.0) * 100.0, 2)
    # Liquidity (average daily dollar volume) from price_history's volume field
    try:
        vol_rows = cursor.execute(
            """SELECT trade_date, close_price, volume FROM price_history
               WHERE ticker = ? AND trade_date <= ?
               ORDER BY trade_date DESC, id DESC LIMIT 65""",
            (ticker, today.isoformat()),
        ).fetchall()
    except sqlite3.OperationalError:
        vol_rows = []
    valid_dv = []
    for _, c, v in vol_rows:
        cn, vn = _num(c), _num(v)
        if cn is not None and cn > 0 and vn is not None and vn > 0:
            valid_dv.append((cn, vn))
    if valid_dv:
        d20 = valid_dv[:20]
        d60 = valid_dv[:60]
        profile["latest_volume"] = int(round(valid_dv[0][1]))
        profile["avg_volume_20d"] = int(round(sum(v for _, v in d20) / len(d20)))
        profile["avg_dollar_volume_20d"] = round(
            sum(c * v for c, v in d20) / len(d20), 0
        )
        profile["avg_dollar_volume_60d"] = round(
            sum(c * v for c, v in d60) / len(d60), 0
        )
        profile["liquidity_observations_20d"] = len(d20)
    return profile


def etf_tracking_profile(cursor, ticker, benchmarks, market, as_of=None):
    """Tracking error vs SPY and NAV-vs-price premium/discount.

    ``tracking_error_vs_spy_pct`` is the annualized standard deviation of
    daily return differences against SPY (a broad-market proxy, *not* the
    fund's own index -- index benchmarks are not stored). NAV premium/discount
    uses official ``etf_nav_history`` rows matched to ``price_history`` dates
    and is available for a subset of funds.
    """
    out = {}
    spy = (benchmarks or {}).get("SPY") or {}
    if spy:
        closes = _load_close_series(cursor, ticker)
        today = _parse_iso_date(as_of) or date.today()
        cutoff = (today - timedelta(days=380)).isoformat()
        asset_rets = _returns_from_closes(closes, min_date=cutoff)
        spy_rets = _returns_from_closes(spy, min_date=cutoff)
        a, b = _align_returns(asset_rets, spy_rets)
        if len(a) >= 40:
            diffs = [x - y for x, y in zip(a, b)]
            ma = sum(diffs) / len(diffs)
            var = sum((d - ma) ** 2 for d in diffs) / max(len(diffs) - 1, 1)
            out["tracking_error_vs_spy_pct"] = round(math.sqrt(var) * math.sqrt(252) * 100.0, 2)
            out["return_gap_vs_spy_1y_pct"] = round(sum(
                (math.log1p(x) - math.log1p(y)) for x, y in zip(a, b)
            ) * 100.0, 2)
            out["tracking_observations"] = len(a)
    try:
        rows = cursor.execute(
            """SELECT nav_date, nav_per_share FROM etf_nav_history
               WHERE ticker = ? AND nav_date <= ? ORDER BY nav_date DESC LIMIT 260""",
            (ticker, (_parse_iso_date(as_of) or date.today()).isoformat()),
        ).fetchall()
    except sqlite3.OperationalError:
        rows = []
    if rows:
        closes = _load_close_series(cursor, ticker)
        pairs = []
        for d, nav in rows:
            ds = str(d)[:10]
            price = closes.get(ds)
            nav = _num(nav)
            if price is not None and price > 0 and nav is not None and nav > 0:
                pairs.append((ds, price / nav - 1.0))
        if pairs:
            latest_d, latest_prem = pairs[0]
            window = pairs[:60]
            out["latest_nav_date"] = latest_d
            out["latest_nav_premium_pct"] = round(latest_prem * 100.0, 3)
            out["avg_abs_premium_60d_pct"] = round(
                sum(abs(p) for _, p in window) / len(window) * 100.0, 3
            )
            out["nav_observations"] = len(pairs)
    return out


# ---------------------------------------------------------------------------
# Valuation context (sector medians) + per-ticker own-history multiples
# ---------------------------------------------------------------------------
def build_sector_context(cursor):
    """Median PE / EV-EBITDA / FCF-yield and revenue growth by sector."""
    sectors = {}
    try:
        rows = cursor.execute(
            """SELECT u.sector, s.pe_ratio, s.ev_ebitda, s.fcf_yield_pct, u.ticker
               FROM daily_snapshot s JOIN universe u ON u.ticker = s.ticker
               WHERE u.asset_type = 'Stock'"""
        ).fetchall()
    except sqlite3.OperationalError:
        rows = []
    for sector, pe, ev, fcf, ticker in rows:
        bucket = sectors.setdefault(sector or "Unknown", {
            "pe": [], "ev": [], "fcf": [], "growth": [],
        })
        p = _num(pe)
        if p is not None and 0 < p < 200:
            bucket["pe"].append(p)
        e = _num(ev)
        if e is not None and 0 < e < 80:
            bucket["ev"].append(e)
        f = _num(fcf)
        if f is not None and -20 < f < 40:
            bucket["fcf"].append(f)
    # Sector revenue growth from latest two 10-K rows
    growth_by_ticker = {}
    try:
        growth_rows = cursor.execute(
            """SELECT u.sector, f.ticker, f.filing_date, f.revenue_usd
               FROM sec_financials f JOIN universe u ON u.ticker = f.ticker
               WHERE f.form_type = '10-K' AND u.asset_type = 'Stock'
               ORDER BY f.ticker, f.filing_date"""
        ).fetchall()
    except sqlite3.OperationalError:
        growth_rows = []
    per_ticker = {}
    for sector, ticker, filing_date, revenue in growth_rows:
        per_ticker.setdefault((sector or "Unknown", ticker), []).append(_num(revenue))
    for (sector, _), values in per_ticker.items():
        values = [v for v in values if v is not None]
        if len(values) >= 2 and values[-2] and values[-2] > 0:
            g = values[-1] / values[-2] - 1.0
            if -0.9 < g < 5:
                growth_by_ticker.setdefault(sector, []).append(g)
    out = {}
    for sector, bucket in sectors.items():
        out[sector] = {
            "pe_median": round(statistics.median(bucket["pe"]), 2) if bucket["pe"] else None,
            "ev_ebitda_median": round(statistics.median(bucket["ev"]), 2) if bucket["ev"] else None,
            "fcf_yield_median_pct": round(statistics.median(bucket["fcf"]), 2) if bucket["fcf"] else None,
            "revenue_growth_median": (
                round(statistics.median(growth_by_ticker[sector]), 4)
                if growth_by_ticker.get(sector) else None
            ),
            "n_peers": len(bucket["pe"]) or len(growth_by_ticker.get(sector, [])),
        }
    return out


def _price_on_or_before(sorted_dates, target_date):
    if not sorted_dates or not target_date:
        return None
    idx = bisect.bisect_right(sorted_dates, target_date) - 1
    if idx < 0:
        return None
    return sorted_dates[idx]


def compute_valuation(ticker, metrics, history, closes, snapshot, sector_context):
    """Current multiples vs own 5-year history and sector medians."""
    sector = metrics.get("sector") or "Unknown"
    sector_ctx = (sector_context or {}).get(sector, {})
    snapshot = snapshot or {}
    price = _num(snapshot.get("price"))
    price_date = snapshot.get("updated_at")
    if price is None and closes:
        price_date = max(closes)
        price = closes[price_date]

    eps_hist = _hist_pairs(history, "eps_diluted")
    latest_eps = eps_hist[-1][1] if eps_hist else _num(metrics.get("eps_diluted"))
    fcf_hist = []
    for end_date, _ in _hist_pairs(history, "ocf"):
        ocf = (history.get("ocf") or {}).get(end_date)
        capex = (history.get("capex") or {}).get(end_date)
        if _num(ocf) is not None and _num(capex) is not None:
            fcf_hist.append((end_date, float(ocf) - float(capex)))
    shares_hist = _hist_pairs(history, "shares_diluted")
    shares_latest = shares_hist[-1][1] if shares_hist else _num(metrics.get("shares_outstanding"))

    pe_history = []
    pfcf_history = []
    price_dates = sorted(closes)
    for end_date, eps in eps_hist:
        if eps <= 0:
            continue
        target = (date.fromisoformat(end_date) + timedelta(days=7)).isoformat()
        pd = _price_on_or_before(price_dates, target)
        if pd is not None:
            pe_history.append((end_date, round(closes[pd] / eps, 2)))
    for end_date, fcf in fcf_hist:
        if fcf <= 0 or not shares_latest:
            continue
        sh = dict(shares_hist).get(end_date) or shares_latest
        target = (date.fromisoformat(end_date) + timedelta(days=7)).isoformat()
        pd = _price_on_or_before(price_dates, target)
        if pd is not None:
            pfcf_history.append((end_date, round(closes[pd] * sh / fcf, 2)))

    current_pe = None
    if price is not None and latest_eps is not None and latest_eps > 0:
        current_pe = round(price / latest_eps, 2)
    elif _num(snapshot.get("pe_ratio")) is not None and _num(snapshot.get("pe_ratio")) > 0:
        current_pe = round(_num(snapshot.get("pe_ratio")), 2)

    current_fcf = metrics.get("fcf")
    current_pfcf = None
    if price is not None and shares_latest and current_fcf is not None and current_fcf > 0:
        current_pfcf = round(price * shares_latest / current_fcf, 2)

    pe_values = [v for _, v in pe_history if v > 0]
    pfcf_values = [v for _, v in pfcf_history if v > 0]
    pe_percentile = None
    if pe_values and current_pe is not None:
        below = sum(1 for v in pe_values if v <= current_pe)
        pe_percentile = round(below / len(pe_values) * 100.0, 1)
    pfcf_percentile = None
    if pfcf_values and current_pfcf is not None:
        below = sum(1 for v in pfcf_values if v <= current_pfcf)
        pfcf_percentile = round(below / len(pfcf_values) * 100.0, 1)

    return {
        "price": round(price, 2) if price is not None else None,
        "price_as_of": price_date,
        "current_pe": current_pe,
        "pe_history_median": round(statistics.median(pe_values), 2) if pe_values else None,
        "pe_history_years": len(pe_values),
        "pe_percentile": pe_percentile,
        "current_pfcf": current_pfcf,
        "pfcf_history_median": round(statistics.median(pfcf_values), 2) if pfcf_values else None,
        "pfcf_percentile": pfcf_percentile,
        "sector_pe_median": sector_ctx.get("pe_median"),
        "sector_ev_ebitda_median": sector_ctx.get("ev_ebitda_median"),
        "fwd_pe": _round(snapshot.get("forward_pe"), 2),
        "ev_ebitda": _round(snapshot.get("ev_ebitda"), 2),
        "fcf_yield_pct": _round(snapshot.get("fcf_yield_pct"), 2),
        "dividend_yield_pct": _round(snapshot.get("dividend_yield_pct"), 2),
    }


# ---------------------------------------------------------------------------
# Company metrics assembly
# ---------------------------------------------------------------------------
_ANNUAL_COLUMNS = [
    "id", "filing_date", "period_end_date", "fiscal_year",
    "revenue_usd", "net_income_usd", "operating_income_usd", "gross_profit_usd",
    "operating_cash_flow_usd", "capex_usd", "dividends_paid_usd", "eps_diluted",
    "total_assets_usd", "total_liabilities_usd", "stockholders_equity_usd",
    "total_debt_usd", "cash_usd", "current_assets_usd", "current_liabilities_usd",
    "retained_earnings_usd", "interest_expense_usd", "long_term_debt_current_usd",
    "receivables_usd", "inventory_usd", "ppe_usd", "sga_usd",
    "depreciation_amortization_usd", "shares_outstanding",
    "risk_score", "risk_summary", "md_a_summary",
    "concentration_risk_score", "concentration_risk_summary", "concentration_risk_type",
]


def _annual_rows(cursor, ticker, limit=2):
    try:
        rows = cursor.execute(
            f"""SELECT {', '.join(_ANNUAL_COLUMNS)}
                FROM sec_financials
                WHERE ticker = ? AND form_type = '10-K'
                ORDER BY filing_date DESC, id DESC LIMIT ?""",
            (ticker, limit),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [dict(zip(_ANNUAL_COLUMNS, row)) for row in rows]


def _row_field_map(row):
    if not row:
        return {}
    return {
        "revenue": _num(row.get("revenue_usd")),
        "net_income": _num(row.get("net_income_usd")),
        "operating_income": _num(row.get("operating_income_usd")),
        "gross_profit": _num(row.get("gross_profit_usd")),
        "ocf": _num(row.get("operating_cash_flow_usd")),
        "capex": _num(row.get("capex_usd")),
        "dividends_paid": _num(row.get("dividends_paid_usd")),
        "eps_diluted": _num(row.get("eps_diluted")),
        "total_assets": _num(row.get("total_assets_usd")),
        "total_liabilities": _num(row.get("total_liabilities_usd")),
        "equity": _num(row.get("stockholders_equity_usd")),
        "total_debt": _num(row.get("total_debt_usd")),
        "cash": _num(row.get("cash_usd")),
        "current_assets": _num(row.get("current_assets_usd")),
        "current_liabilities": _num(row.get("current_liabilities_usd")),
        "retained_earnings": _num(row.get("retained_earnings_usd")),
        "interest_expense": _num(row.get("interest_expense_usd")),
        "long_term_debt_current": _num(row.get("long_term_debt_current_usd")),
        "receivables": _num(row.get("receivables_usd")),
        "inventory": _num(row.get("inventory_usd")),
        "ppe": _num(row.get("ppe_usd")),
        "sga": _num(row.get("sga_usd")),
        "depreciation_amortization": _num(row.get("depreciation_amortization_usd")),
        "shares_outstanding": _num(row.get("shares_outstanding")),
        "risk_score": _num(row.get("risk_score")),
        "concentration_risk_score": _num(row.get("concentration_risk_score")),
    }


_ROW_TO_HISTORY = {
    "revenue": "revenue", "net_income": "net_income", "operating_income": "operating_income",
    "gross_profit": "gross_profit", "ocf": "ocf", "capex": "capex",
    "dividends_paid": "dividends_paid", "eps_diluted": "eps_diluted",
    "total_assets": "total_assets", "equity": "equity", "total_debt": "total_debt",
    "cash": "cash", "current_assets": "current_assets",
    "current_liabilities": "current_liabilities", "receivables": "receivables",
    "inventory": "inventory", "shares_outstanding": "shares_outstanding",
    "depreciation_amortization": "depreciation_amortization",
    "interest_expense": "interest_expense",
}


def _detect_split_factor(ratio):
    """Detect a share split from one year's share-count ratio.

    Returns the share-count multiplier (e.g. 10.0 for a 10:1 split, 0.1
    for a 1:10 reverse split) when the ratio is within 3% of an integer (or
    its reciprocal); otherwise 1.0. This stops splits from showing up as
    hyper-dilution or as fake per-share dividend cuts.
    """
    r = _num(ratio)
    if r is None or r <= 0:
        return 1.0
    if r >= 1.5:
        k = round(r)
        if k >= 2 and abs(r - k) / k <= 0.03:
            return float(k)
    if r <= 0.67:
        inv = 1.0 / r
        k = round(inv)
        if k >= 2 and abs(inv - k) / k <= 0.03:
            return 1.0 / k
    return 1.0


def _split_events(history):
    """List ``(date, share_count_factor)`` split events from share history."""
    pairs = _hist_pairs(history, "shares_diluted") or _hist_pairs(history, "shares_outstanding")
    events = []
    for (_, prev_v), (end_d, cur_v) in zip(pairs, pairs[1:]):
        if prev_v and prev_v > 0 and cur_v and cur_v > 0:
            factor = _detect_split_factor(cur_v / prev_v)
            if factor != 1.0:
                events.append((end_d, factor))
    return events


def _adjust_for_splits(pairs, events, invert=False):
    """Restate a series into latest-share units.

    Share counts are multiplied by future split factors; per-share values
    (DPS) are divided by the same factors (``invert=True``).
    """
    if not pairs:
        return []
    if not events:
        return list(pairs)
    out = []
    for d, v in pairs:
        if v is None:
            out.append((d, v))
            continue
        factor = 1.0
        for split_date, f in events:
            if str(split_date) > str(d):
                factor *= f
        val = v / factor if invert else v * factor
        out.append((d, val))
    return out


def _pairs_cagr(pairs, max_years=6):
    pairs = [(d, v) for d, v in (pairs or []) if v is not None][-max_years:]
    if len(pairs) < 2:
        return None
    first_d, first_v = pairs[0]
    last_d, last_v = pairs[-1]
    if first_v <= 0 or last_v <= 0:
        return None
    try:
        span = (date.fromisoformat(str(last_d)[:10]) - date.fromisoformat(str(first_d)[:10])).days / 365.25
    except ValueError:
        return None
    if span < 1:
        return None
    return (last_v / first_v) ** (1.0 / span) - 1.0


def build_company_metrics(ticker, annual_rows=None, history=None, sector=None):
    """Assemble annual fundamentals + multi-year trends into one dict.

    Primary source is the latest 10-K row (consistent with distress_analytics);
    missing fields are filled from the same-fiscal-year companyfacts series
    (within 400 days) and marked in ``history_filled``. Annual flows are
    annual -- never YTD 10-Q figures.
    """
    annual_rows = annual_rows or []
    row = annual_rows[0] if annual_rows else None
    prior_row = annual_rows[1] if len(annual_rows) > 1 else None
    history = history or {}
    base = _row_field_map(row)
    prior = _row_field_map(prior_row)
    period_end = (row or {}).get("period_end_date")
    filing_date = (row or {}).get("filing_date")
    history_filled = []
    if not row:
        # No sec_financials row: fall back to companyfacts history entirely.
        for key, field in _ROW_TO_HISTORY.items():
            val, end = _hist_latest(history, field)
            if val is not None:
                base[key] = val
                history_filled.append(field)
        if base.get("revenue") is None and base.get("total_assets") is None:
            return None
        ends = [max(pairs)[0] for f in ("revenue", "total_assets", "ocf")
                if (pairs := _hist_pairs(history, f))]
        period_end = max(ends) if ends else None
    else:
        row_end = _parse_iso_date(period_end)
        for key in base:
            if base[key] is not None:
                continue
            hist_key = _ROW_TO_HISTORY.get(key)
            if not hist_key:
                continue
            val, end = _hist_latest(history, hist_key)
            if val is None:
                continue
            end_date = _parse_iso_date(end)
            if row_end and end_date and abs((row_end - end_date).days) > 400:
                continue  # stale history year -- don't splice it in
            base[key] = val
            history_filled.append(hist_key)
    if base.get("total_liabilities") is None and base.get("total_assets") is not None and base.get("equity") is not None:
        base["total_liabilities"] = base["total_assets"] - base["equity"]
    if base.get("equity") is None and base.get("total_assets") is not None and base.get("total_liabilities") is not None:
        base["equity"] = base["total_assets"] - base["total_liabilities"]

    m = dict(base)
    m["ticker"] = ticker
    m["sector"] = sector
    m["period_end"] = period_end
    m["filing_date"] = filing_date
    m["history_filled"] = history_filled
    m["risk_summary"] = (row or {}).get("risk_summary")
    m["md_a_summary"] = (row or {}).get("md_a_summary")
    m["concentration_risk_score"] = base.get("concentration_risk_score")
    m["concentration_risk_summary"] = (row or {}).get("concentration_risk_summary")
    m["concentration_risk_type"] = (row or {}).get("concentration_risk_type")

    revenue = m.get("revenue")
    ni = m.get("net_income")
    op = m.get("operating_income")
    gp = m.get("gross_profit")
    ocf = m.get("ocf")
    capex = m.get("capex")
    fcf = (ocf - capex) if ocf is not None and capex is not None else None

    # ---- margins ---------------------------------------------------------
    m["net_margin"] = _safe_div(ni, revenue)
    m["op_margin"] = _safe_div(op, revenue)
    m["gross_margin"] = _safe_div(gp, revenue)
    m["cogs_to_revenue"] = (
        1.0 - m["gross_margin"] if m.get("gross_margin") is not None else None
    )
    m["ocf_margin"] = _safe_div(ocf, revenue)
    m["fcf_margin"] = _safe_div(fcf, revenue)

    # ---- returns ---------------------------------------------------------
    m["roe"] = _safe_div(ni, m["equity"]) if (m.get("equity") or 0) > 0 else None
    m["roa"] = _safe_div(ni, m.get("total_assets"))
    invested = None
    if m.get("equity") is not None and m.get("total_debt") is not None and m.get("cash") is not None:
        invested = m["equity"] + m["total_debt"] - m["cash"]
    m["roic"] = (
        _safe_div(op * 0.79, invested)
        if op is not None and invested is not None and invested > 0 else None
    )

    # ---- balance sheet ---------------------------------------------------
    m["fcf"] = fcf
    m["net_debt"] = (
        m["total_debt"] - m["cash"]
        if m.get("total_debt") is not None and m.get("cash") is not None else None
    )
    m["current_ratio"] = _safe_div(m.get("current_assets"), m.get("current_liabilities"))
    m["cash_to_debt"] = _safe_div(m.get("cash"), m.get("total_debt"))
    m["debt_to_assets"] = _safe_div(m.get("total_debt"), m.get("total_assets"))
    m["debt_to_equity"] = _safe_div(m.get("total_debt"), m.get("equity")) if (m.get("equity") or 0) > 0 else None
    m["net_debt_to_ocf"] = _safe_div(m.get("net_debt"), ocf) if ocf and ocf > 0 else None
    ie = m.get("interest_expense")
    if ie is not None and ie < 0:
        ie = abs(ie)
    m["interest_expense_abs"] = ie
    m["interest_coverage_calc"] = _safe_div(op, ie) if op is not None and ie and ie > 0 else None

    # ---- earnings quality ------------------------------------------------
    m["ocf_to_ni"] = _safe_div(ocf, ni) if ni not in (None, 0) else None
    m["accruals"] = _safe_div((ni - ocf) if (ni is not None and ocf is not None) else None, m.get("total_assets"))
    m["dso_days"] = _safe_div(m.get("receivables") * 365.0 if m.get("receivables") is not None else None, revenue)
    m["inventory_days"] = _safe_div(m.get("inventory") * 365.0 if m.get("inventory") is not None else None, revenue)

    # ---- dividends / shares ----------------------------------------------
    divs = m.get("dividends_paid")
    m["payout_ni"] = _safe_div(divs, ni) if divs is not None and ni and ni > 0 else None
    m["payout_fcf"] = _safe_div(divs, fcf) if divs is not None and fcf and fcf > 0 else None

    # ---- trends from history (fallback to prior 10-K row) ----------------
    m["rev_yoy"] = _hist_yoy(history, "revenue")
    if m["rev_yoy"] is None and prior_row:
        m["rev_yoy"] = _pct_change(m.get("revenue"), prior.get("revenue"))
    m["rev_cagr_3y"] = _hist_cagr(history, "revenue", max_years=4)
    m["rev_cagr_5y"] = _hist_cagr(history, "revenue", max_years=6)
    m["rev_growth_vol"] = _hist_growth_vol(history, "revenue")
    m["net_income_yoy"] = _hist_yoy(history, "net_income")
    if m["net_income_yoy"] is None and prior_row:
        m["net_income_yoy"] = _pct_change(m.get("net_income"), prior.get("net_income"))
    m["op_income_yoy"] = _hist_yoy(history, "operating_income")
    m["ocf_yoy"] = _hist_yoy(history, "ocf")
    m["dividends_paid_yoy"] = _hist_yoy(history, "dividends_paid")
    if m["dividends_paid_yoy"] is None and prior_row:
        m["dividends_paid_yoy"] = _pct_change(m.get("dividends_paid"), prior.get("dividends_paid"))

    # prior-year margins
    rev_hist = _hist_pairs(history, "revenue")
    if len(rev_hist) >= 2 and rev_hist[-2][1] > 0:
        prev_rev = rev_hist[-2][1]
        ni_h = dict(_hist_pairs(history, "net_income"))
        op_h = dict(_hist_pairs(history, "operating_income"))
        ocf_h = dict(_hist_pairs(history, "ocf"))
        prev_end = rev_hist[-2][0]
        prev_ni = ni_h.get(prev_end)
        prev_op = op_h.get(prev_end)
        prev_ocf = ocf_h.get(prev_end)
        m["net_margin_change_pp"] = (
            round((_safe_div(ni, revenue) or 0) * 100 - (_safe_div(prev_ni, prev_rev) or 0) * 100, 2)
            if m["net_margin"] is not None and prev_ni is not None else None
        )
        m["op_margin_change_pp"] = (
            round((_safe_div(op, revenue) or 0) * 100 - (_safe_div(prev_op, prev_rev) or 0) * 100, 2)
            if m["op_margin"] is not None and prev_op is not None else None
        )
        m["ocf_margin_change_pp"] = (
            round((_safe_div(ocf, revenue) or 0) * 100 - (_safe_div(prev_ocf, prev_rev) or 0) * 100, 2)
            if m["ocf_margin"] is not None and prev_ocf is not None else None
        )
    else:
        m["net_margin_change_pp"] = m["op_margin_change_pp"] = m["ocf_margin_change_pp"] = None
    if prior_row and prior.get("revenue") and m.get("net_margin_change_pp") is None:
        prev_nm = _safe_div(prior.get("net_income"), prior.get("revenue"))
        if prev_nm is not None and m["net_margin"] is not None:
            m["net_margin_change_pp"] = round((m["net_margin"] - prev_nm) * 100, 2)

    # gross margin volatility across available years
    gp_hist = dict(_hist_pairs(history, "gross_profit"))
    gm_hist = []
    for end, rev in rev_hist:
        g = gp_hist.get(end)
        if g is not None and rev and rev > 0:
            gm_hist.append(g / rev)
    m["gross_margin_vol_pp"] = (
        round(statistics.pstdev(gm_hist) * 100, 2) if len(gm_hist) >= 3 else None
    )

    # DSO change (days) year over year
    recv_hist = dict(_hist_pairs(history, "receivables"))
    dso_change = None
    if len(rev_hist) >= 2:
        cur_end, prev_end = rev_hist[-1][0], rev_hist[-2][0]
        cur_recv, prev_recv = recv_hist.get(cur_end), recv_hist.get(prev_end)
        if cur_recv is not None and prev_recv is not None and rev_hist[-1][1] > 0 and rev_hist[-2][1] > 0:
            dso_change = cur_recv / rev_hist[-1][1] * 365.0 - prev_recv / rev_hist[-2][1] * 365.0
    if dso_change is None and prior_row and m.get("dso_days") is not None and prior.get("receivables") and prior.get("revenue"):
        dso_change = m["dso_days"] - prior["receivables"] / prior["revenue"] * 365.0
    m["dso_change_days"] = round(dso_change, 1) if dso_change is not None else None

    # share count change (dilution / buyback), split-adjusted so a 10:1
    # split is not reported as 900% dilution.
    split_events = _split_events(history)
    raw_share_pairs = _hist_pairs(history, "shares_diluted") or _hist_pairs(history, "shares_outstanding")
    share_pairs = _adjust_for_splits(raw_share_pairs, split_events)
    share_change = None
    if len(share_pairs) >= 2 and share_pairs[-2][1] and share_pairs[-2][1] > 0:
        share_change = _pct_change(share_pairs[-1][1], share_pairs[-2][1])
    if share_change is None and prior_row:
        share_change = _pct_change(m.get("shares_outstanding"), prior.get("shares_outstanding"))
    m["share_change_yoy"] = share_change
    m["detected_split_dates"] = [d for d, _ in split_events]
    if len(share_pairs) >= 3:
        m["share_change_3y"] = _pct_change(share_pairs[-1][1], share_pairs[0][1])
    else:
        m["share_change_3y"] = None

    # balance-sheet direction (year over year)
    m["total_debt_yoy"] = _hist_yoy(history, "total_debt")
    m["cash_yoy"] = _hist_yoy(history, "cash")
    m["equity_yoy"] = _hist_yoy(history, "equity")

    # dividend history quality
    div_pairs = _hist_pairs(history, "dividends_paid")
    paid_years = 0
    for _, v in reversed(div_pairs):
        if v and v > 0:
            paid_years += 1
        else:
            break
    growth_years = 0
    for (_, prev_v), (_, cur_v) in zip(reversed(div_pairs[:-1]), reversed(div_pairs[1:])):
        if prev_v and cur_v is not None and cur_v >= prev_v * 0.995:
            growth_years += 1
        else:
            break
    m["dividend_paid_years"] = paid_years
    m["dividend_growth_years"] = growth_years

    # operating leverage (DOL) from last two years
    op_hist = _hist_pairs(history, "operating_income")
    dol = None
    if len(rev_hist) >= 2 and len(op_hist) >= 2:
        rev_chg = _pct_change(rev_hist[-1][1], rev_hist[-2][1])
        op_chg = _pct_change(op_hist[-1][1], op_hist[-2][1])
        if rev_chg is not None and op_chg is not None and abs(rev_chg) >= 0.005:
            dol = op_chg / rev_chg
            if not (-5 <= dol <= 10):
                dol = None
    m["dol"] = round(dol, 2) if dol is not None else None

    # debt maturity ladder from XBRL tags (when the filer tags them)
    ladder = {}
    for field in ("debt_due_1y", "debt_due_2y", "debt_due_3y", "debt_due_4y", "debt_due_5y", "debt_after_5y"):
        val, _ = _hist_latest(history, field)
        ladder[field] = val
    if any(v is not None for v in ladder.values()):
        due_1y = ladder.get("debt_due_1y")
        due_2y = ladder.get("debt_due_2y")
        due_2_5 = sum(v for v in [ladder.get("debt_due_2y"), ladder.get("debt_due_3y"),
                                 ladder.get("debt_due_4y"), ladder.get("debt_due_5y")] if v is not None)
        after_5 = ladder.get("debt_after_5y")
        m["debt_due_1y"] = due_1y
        m["debt_due_2y"] = due_2y
        m["debt_due_24m"] = (
            due_1y + due_2y
            if due_1y is not None and due_2y is not None else None
        )
        m["debt_due_2_5y"] = due_2_5 if any(ladder.get(f) is not None for f in
                                            ("debt_due_2y", "debt_due_3y", "debt_due_4y", "debt_due_5y")) else None
        m["debt_after_5y"] = after_5
    else:
        m["debt_due_1y"] = m.get("long_term_debt_current")
        m["debt_due_2y"] = None
        m["debt_due_24m"] = None
        m["debt_due_2_5y"] = None
        m["debt_after_5y"] = None

    # ---- capital allocation: SBC, buybacks, issuance, dividends -----------
    def _aligned_to_row(end):
        if not row:
            return True
        e, r = _parse_iso_date(end), _parse_iso_date(period_end)
        return not (e and r and abs((r - e).days) > 400)

    sbc_val, sbc_end = _hist_latest(history, "sbc")
    buyback_val, buyback_end = _hist_latest(history, "buybacks")
    issuance_val, issuance_end = _hist_latest(history, "share_issuance_proceeds")
    dps_val, dps_end = _hist_latest(history, "dps")
    m["sbc"] = sbc_val if _aligned_to_row(sbc_end) else None
    m["sbc_to_revenue"] = (
        _safe_div(m["sbc"], revenue) if m["sbc"] is not None and revenue and revenue > 0 else None
    )
    m["buybacks"] = buyback_val if _aligned_to_row(buyback_end) else None
    m["buyback_to_fcf"] = (
        _safe_div(m["buybacks"], fcf) if m["buybacks"] is not None and fcf and fcf > 0 else None
    )
    m["buybacks_vs_sbc"] = (
        _safe_div(m["buybacks"], m["sbc"])
        if m.get("buybacks") is not None and m.get("sbc") and m["sbc"] > 0 else None
    )
    m["buyback_exceeds_fcf"] = bool(
        m.get("buybacks") is not None and m.get("buybacks") > 0
        and fcf is not None and m["buybacks"] > fcf
    )
    m["share_issuance_proceeds"] = issuance_val if _aligned_to_row(issuance_end) else None
    m["dividends_per_share"] = dps_val if _aligned_to_row(dps_end) else None

    m["shares_cagr_3y"] = _pairs_cagr(share_pairs, max_years=4)
    m["shares_cagr_5y"] = _pairs_cagr(share_pairs, max_years=6)

    # dividend cuts: prefer per-share DPS (not distorted by buybacks); fall
    # back to cash dividends paid and label the source explicitly. DPS is
    # split-adjusted using the share-history split events above.
    dps_pairs = _adjust_for_splits(_hist_pairs(history, "dps"), split_events, invert=True)
    cut_pairs = dps_pairs if len(dps_pairs) >= 2 else div_pairs
    cut_source = "per_share_dps" if len(dps_pairs) >= 2 else ("dividends_paid" if len(div_pairs) >= 2 else None)
    cuts = []
    for (_, prev_v), (end_d, cur_v) in zip(cut_pairs, cut_pairs[1:]):
        if prev_v and cur_v is not None and cur_v < prev_v * 0.98:
            cuts.append((end_d, cur_v / prev_v - 1.0))
    m["dividend_cut_source"] = cut_source
    m["dividend_cut_years_5y"] = len(cuts)
    m["dividend_last_cut_pct"] = round(cuts[-1][1] * 100.0, 2) if cuts else None

    # DIO trend (inventory days) -- mirrors the DSO calc above
    m["dio_days"] = m.get("inventory_days")
    inv_hist = dict(_hist_pairs(history, "inventory"))
    dio_change = None
    if len(rev_hist) >= 2:
        cur_end, prev_end = rev_hist[-1][0], rev_hist[-2][0]
        cur_inv, prev_inv = inv_hist.get(cur_end), inv_hist.get(prev_end)
        if cur_inv is not None and prev_inv is not None and rev_hist[-1][1] > 0 and rev_hist[-2][1] > 0:
            dio_change = (cur_inv / rev_hist[-1][1] * 365.0
                          - prev_inv / rev_hist[-2][1] * 365.0)
    if dio_change is None and prior_row and m.get("dio_days") is not None and prior.get("inventory") and prior.get("revenue"):
        dio_change = m["dio_days"] - prior["inventory"] / prior["revenue"] * 365.0
    m["dio_change_days"] = round(dio_change, 1) if dio_change is not None else None

    # ---- EBITDA, reinvestment, credit-trend inputs ------------------------
    da = m.get("depreciation_amortization")
    ebitda = (op + da) if op is not None and da is not None else None
    m["ebitda"] = ebitda
    m["capex_to_revenue"] = _safe_div(capex, revenue) if revenue and revenue > 0 else None
    m["capex_to_da"] = _safe_div(capex, da) if da and da > 0 else None
    m["capex_yoy"] = _hist_yoy(history, "capex")
    m["net_debt_to_ebitda_calc"] = (
        _safe_div(m.get("net_debt"), ebitda) if ebitda and ebitda > 0 else None
    )

    op_h = dict(_hist_pairs(history, "operating_income"))
    da_h = dict(_hist_pairs(history, "depreciation_amortization"))
    debt_h = dict(_hist_pairs(history, "total_debt"))
    cash_h = dict(_hist_pairs(history, "cash"))
    int_h = dict(_hist_pairs(history, "interest_expense"))
    nd_ebitda_hist = []
    for end in sorted(set(op_h) & set(da_h) & set(debt_h) & set(cash_h)):
        e_y = (op_h[end] or 0.0) + (da_h[end] or 0.0)
        if e_y > 0:
            nd_ebitda_hist.append((end, (debt_h[end] - cash_h[end]) / e_y))
    if len(nd_ebitda_hist) >= 2:
        m["net_debt_to_ebitda_prior"] = round(nd_ebitda_hist[-2][1], 2)
        m["net_debt_to_ebitda_change"] = round(
            nd_ebitda_hist[-1][1] - nd_ebitda_hist[-2][1], 2
        )
    else:
        m["net_debt_to_ebitda_prior"] = None
        m["net_debt_to_ebitda_change"] = None

    ic_hist = []
    for end in sorted(set(op_h) & set(int_h)):
        ie_y = abs(int_h[end]) if int_h[end] is not None else None
        if op_h[end] is not None and ie_y and ie_y > 0:
            ic_hist.append((end, op_h[end] / ie_y))
    if len(ic_hist) >= 2:
        m["interest_coverage_prior"] = round(ic_hist[-2][1], 2)
        m["interest_coverage_change"] = round(ic_hist[-1][1] - ic_hist[-2][1], 2)
    else:
        m["interest_coverage_prior"] = None
        m["interest_coverage_change"] = None
    return m


# ---------------------------------------------------------------------------
# Scoring helpers / component scores (0-100, higher = stronger unless noted)
# ---------------------------------------------------------------------------
def _desc(value, tiers):
    v = _num(value)
    if v is None:
        return None
    for threshold, score in tiers:
        if v >= threshold:
            return float(score)
    return float(tiers[-1][1])


def _asc(value, tiers):
    v = _num(value)
    if v is None:
        return None
    for threshold, score in tiers:
        if v <= threshold:
            return float(score)
    return float(tiers[-1][1])


def _weighted(parts):
    present = [(v, w) for v, w in parts if v is not None]
    if not present:
        return None, 0.0
    total_w = sum(w for _, w in present)
    return round(sum(v * w for v, w in present) / total_w, 1), round(total_w, 3)


def score_balance_sheet(m, distress):
    distress = distress or {}
    parts = [
        (_asc(distress.get("net_debt_ebitda"),
              [(0, 95), (1.5, 85), (2.5, 70), (4, 50), (5.5, 30), (1e9, 10)]), 0.25),
        (_desc(distress.get("interest_coverage"),
               [(8, 95), (5, 85), (3, 65), (1.5, 40), (-1e9, 15)]), 0.25),
        (_desc(m.get("current_ratio"),
               [(2, 90), (1.5, 80), (1.2, 65), (1.0, 50), (-1e9, 25)]), 0.20),
        (_asc(m.get("debt_to_assets"),
              [(0.2, 90), (0.35, 75), (0.5, 55), (0.65, 35), (1e9, 15)]), 0.15),
        (_desc(m.get("cash_to_debt"),
               [(0.5, 90), (0.25, 70), (0.1, 50), (-1e9, 25)]), 0.15),
    ]
    return _weighted(parts)


def score_profitability(m):
    margin_tiers = [(0.20, 95), (0.12, 85), (0.08, 70), (0.04, 55), (0.0, 35), (-1e9, 10)]
    parts = [
        (_desc(m.get("net_margin"), margin_tiers), 0.25),
        (_desc(m.get("op_margin"), margin_tiers), 0.20),
        (_desc(m.get("roic"),
               [(0.20, 95), (0.12, 80), (0.08, 65), (0.04, 45), (0.0, 25), (-1e9, 10)]), 0.20),
        (_desc(m.get("roe"),
               [(0.25, 90), (0.15, 75), (0.10, 60), (0.05, 40), (0.0, 25), (-1e9, 10)]), 0.15),
        (_desc(m.get("ocf_margin"),
               [(0.20, 90), (0.12, 80), (0.08, 65), (0.04, 45), (0.0, 30), (-1e9, 10)]), 0.10),
        (_desc(m.get("fcf_margin"),
               [(0.15, 90), (0.10, 80), (0.06, 65), (0.03, 45), (0.0, 30), (-1e9, 10)]), 0.10),
    ]
    return _weighted(parts)


def _score_ocf_ni(m):
    ni = _num(m.get("net_income"))
    ocf = _num(m.get("ocf"))
    if ni is None or ocf is None:
        return None
    if ni > 0:
        ratio = _num(m.get("ocf_to_ni"))
        if ratio is None:
            return None
        return _desc(ratio, [(1.1, 95), (0.9, 80), (0.7, 60), (0.4, 40), (0.0, 20), (-1e9, 10)])
    return 65.0 if ocf > 0 else 20.0


def _score_beneish(m, distress):
    flag = (distress or {}).get("beneish_flag")
    value = _num((distress or {}).get("beneish_m"))
    if value is None:
        value = _num(m.get("beneish_m"))
    if flag == 1:
        return 25.0
    if flag == 0:
        return 85.0
    if value is None:
        return None
    if value <= -2.22:
        return 85.0
    if value > -1.78:
        return 25.0
    return 55.0


def score_earnings_quality(m, distress):
    piotroski = (distress or {}).get("piotroski_f")
    f_score = None
    if piotroski is not None:
        f_score = _clamp(float(piotroski) / 9.0 * 100.0)
    gm_vol = m.get("gross_margin_vol_pp")
    parts = [
        (_score_ocf_ni(m), 0.20),
        (_asc(m.get("accruals"), [(0.0, 90), (0.05, 70), (0.10, 45), (1e9, 20)]), 0.15),
        (_score_beneish(m, distress), 0.15),
        (f_score, 0.25),
        (_asc(gm_vol, [(1.5, 90), (3.0, 75), (5.0, 55), (1e9, 35)]), 0.15),
        (_asc(m.get("dso_change_days"), [(0.0, 80), (5.0, 65), (15.0, 45), (1e9, 25)]), 0.10),
    ]
    return _weighted(parts)


def score_solvency(m, distress):
    distress = distress or {}
    health = _num(distress.get("fundamental_health_score"))
    fcf = _num(m.get("fcf"))
    debt = _num(m.get("total_debt"))
    if fcf is None:
        fcf_score = None
    elif debt is None or debt <= 0:
        fcf_score = 95.0 if fcf > 0 else 30.0
    elif fcf <= 0:
        fcf_score = 15.0
    else:
        fcf_score = _asc(debt / fcf, [(1, 95), (2, 85), (4, 70), (6, 50), (10, 30), (1e9, 15)])
    parts = [
        (health, 0.45),
        (fcf_score, 0.20),
        (_desc(m.get("cash_to_debt"),
               [(0.5, 95), (0.25, 80), (0.1, 60), (0.05, 40), (-1e9, 20)]), 0.15),
        (_desc(m.get("current_ratio"),
               [(2, 90), (1.5, 80), (1.2, 65), (1.0, 50), (-1e9, 25)]), 0.10),
        (_desc((distress or {}).get("interest_coverage"),
               [(8, 95), (5, 85), (3, 65), (1.5, 40), (-1e9, 15)]), 0.10),
    ]
    score, coverage = _weighted(parts)
    return score, coverage


def score_payout(m):
    """Dividend / FCF payout safety; 70 neutral when there is no dividend."""
    divs = _num(m.get("dividends_paid"))
    if divs is None or divs <= 0:
        return 70.0, "no dividend paid"
    ratio = _num(m.get("payout_fcf"))
    basis = "FCF"
    if ratio is None:
        ratio = _num(m.get("payout_ni"))
        basis = "net income"
    if ratio is None:
        return None, "payout not computable"
    score = _asc(ratio, [(0.4, 90), (0.6, 75), (0.8, 55), (1.0, 35), (1e9, 15)])
    return score, basis


def score_durability(m, profitability_score, earnings_quality_score, balance_sheet_score):
    # Without any fundamental anchor, the neutral "no dividend" payout default
    # must not manufacture a durability score for an empty record.
    if (profitability_score is None and earnings_quality_score is None
            and balance_sheet_score is None
            and _num(m.get("rev_cagr_3y")) is None and _num(m.get("rev_yoy")) is None):
        return None, 0.0
    growth = _num(m.get("rev_cagr_3y"))
    if growth is None:
        growth = _num(m.get("rev_yoy"))
    growth_score = _desc(growth, [(0.08, 95), (0.05, 85), (0.02, 70), (0.0, 55), (-0.03, 35), (-1e9, 15)])
    payout_score, _ = score_payout(m)
    parts = [
        (growth_score, 0.25),
        (profitability_score, 0.20),
        (earnings_quality_score, 0.15),
        (balance_sheet_score, 0.20),
        (payout_score, 0.20),
    ]
    return _weighted(parts)


def exposure_burden(exposures):
    """Text-only exposure burden score + flagged categories."""
    exposures = exposures or {}
    keys = ["housing", "oil_energy", "war_geopolitical", "supply_chain",
            "tariffs_trade", "china_asia", "patent_cliff"]
    counts = {k: int((exposures.get(k) or {}).get("mention_count") or 0) for k in keys}
    high = [k for k, c in counts.items() if c >= 6]
    moderate = [k for k, c in counts.items() if 2 <= c < 6]
    burden = sum(min(c, 8) for c in counts.values() if c >= 2)
    score = _clamp(100.0 - 4.0 * burden - 6.0 * len(high), 10.0, 100.0)
    return round(score, 1), high, moderate, counts


def score_structural_flags(m):
    equity = _num(m.get("equity"))
    ocf = _num(m.get("ocf"))
    ic = _num(m.get("interest_coverage_calc") or m.get("interest_coverage"))
    growth = _num(m.get("rev_cagr_3y"))
    if growth is None:
        growth = _num(m.get("rev_yoy"))
    net_debt = _num(m.get("net_debt"))
    if equity is None and ocf is None and growth is None:
        return None
    score = 85.0
    if equity is not None and equity < 0:
        score -= 20.0
    if ocf is not None and ocf < 0:
        score -= 15.0
    if ic is not None and ic < 2.5:
        score -= 10.0
    if growth is not None and growth < 0:
        score -= 10.0
    if net_debt is not None and net_debt < 0:
        score += 5.0
    return _clamp(score, 5.0, 100.0)


def score_concentration_risk(stored_score, exposures):
    """Higher = more concentrated / riskier. Combines stored tag + keyword scan."""
    exposures = exposures or {}
    def _hits(key):
        return int((exposures.get(key) or {}).get("mention_count") or 0)
    cust, supp, geo = _hits("customer_concentration"), _hits("supplier_concentration"), _hits("geographic_concentration")
    narrative = min(85.0, 8.0 * min(cust, 5) + 14.0 * min(supp, 4) + 3.0 * min(geo, 5))
    stored = _num(stored_score)
    if stored is not None and stored > 0:
        return round(_clamp(max(stored, narrative)), 1), "stored filing score" if stored >= narrative else "narrative keyword index"
    if cust + supp + geo == 0:
        # No mention is not evidence of diversification. Keep this NULL so the
        # scorecard says "not disclosed" rather than manufacturing a low-risk
        # score from missing structured customer/supplier/geographic data.
        return None, "not disclosed"
    return round(_clamp(max(10.0, narrative)), 1), "narrative keyword index"


def score_valuation(valuation):
    if not valuation:
        return None, 0.0
    parts = []
    fcf_yield = _num(valuation.get("fcf_yield_pct"))
    if fcf_yield is not None:
        parts.append((_desc(fcf_yield, [(6, 90), (4, 75), (2.5, 60), (1, 45), (0, 30), (-1e9, 15)]), 0.35))
    pe = _num(valuation.get("current_pe"))
    med = _num(valuation.get("pe_history_median"))
    if pe and pe > 0 and med and med > 0:
        parts.append((_asc(pe / med, [(0.8, 85), (0.95, 70), (1.1, 55), (1.3, 40), (1e9, 25)]), 0.35))
    sector_pe = _num(valuation.get("sector_pe_median"))
    if pe and pe > 0 and sector_pe and sector_pe > 0:
        parts.append((_asc(pe / sector_pe, [(0.8, 85), (0.95, 70), (1.1, 55), (1.3, 40), (1e9, 25)]), 0.15))
    ev = _num(valuation.get("ev_ebitda"))
    if ev and ev > 0:
        parts.append((_asc(ev, [(8, 85), (12, 65), (16, 50), (22, 35), (1e9, 20)]), 0.15))
    return _weighted(parts)


def score_terminal(durability_score, m, distress, concentration_risk, exposure_score, structural_score):
    # Terminal resilience builds on the 2-5y durability lens; without it no
    # 5-10y score should be inferred from narrative/concentration defaults.
    if durability_score is None:
        return None, 0.0
    risk_score = _num(m.get("risk_score"))
    narrative_score = _clamp(100.0 - risk_score) if risk_score is not None else None
    diversification_score = _clamp(100.0 - concentration_risk) if concentration_risk is not None else None
    parts = [
        (durability_score, 0.45),
        (narrative_score, 0.15),
        (diversification_score, 0.15),
        (exposure_score, 0.15),
        (structural_score, 0.10),
    ]
    return _weighted(parts)


def overall_label_from_scores(solvency, durability, terminal, distress=None):
    if solvency is None and durability is None:
        return "insufficient"
    distress = distress or {}
    if (solvency is not None and solvency < 40) or (durability is not None and durability < 35) \
            or (terminal is not None and terminal < 35):
        return "fragile"
    if (solvency is not None and solvency >= 65) and (durability is not None and durability >= 60) \
            and (terminal is None or terminal >= 55):
        return "resilient"
    # A stored "Material solvency concerns" flag only forces fragile when the
    # lens scores are themselves weak/unavailable; a company can carry a low
    # Altman Z (e.g. telecom working-capital structure) with a moderate
    # solvency lens and strong cash flow.
    if distress.get("risk_level") == "Material solvency concerns" and (
            solvency is None or solvency < 45):
        return "fragile"
    return "watch"


# ---------------------------------------------------------------------------
# Data access helpers
# ---------------------------------------------------------------------------
def _universe_row(cursor, ticker):
    try:
        row = cursor.execute(
            "SELECT ticker, name, asset_type, sector, industry, market_cap, status FROM universe WHERE ticker = ?",
            (ticker,),
        ).fetchone()
    except sqlite3.OperationalError:
        row = None
    if not row:
        return None
    return {
        "ticker": row[0], "name": row[1], "asset_type": row[2], "sector": row[3],
        "industry": row[4], "market_cap": _num(row[5]), "status": row[6],
    }


def _snapshot_row(cursor, ticker):
    try:
        row = cursor.execute(
            """SELECT price, pe_ratio, forward_pe, ev_ebitda, fcf_yield_pct,
                      dividend_yield_pct, updated_at
               FROM daily_snapshot WHERE ticker = ?""",
            (ticker,),
        ).fetchone()
    except sqlite3.OperationalError:
        row = None
    if not row:
        return {}
    keys = ["price", "pe_ratio", "forward_pe", "ev_ebitda", "fcf_yield_pct",
            "dividend_yield_pct", "updated_at"]
    return dict(zip(keys, row))


def _get_cik(cursor, ticker):
    try:
        row = cursor.execute(
            "SELECT cik FROM sec_financials WHERE ticker = ? ORDER BY filing_date DESC LIMIT 1",
            (ticker,),
        ).fetchone()
    except sqlite3.OperationalError:
        row = None
    return row[0] if row else None


def _get_distress(cursor, ticker, market_cap_usd=None, sector=None):
    keys = [
        "altman_z", "altman_z2", "piotroski_f", "distress_risk_score", "risk_level",
        "confidence", "primary_drivers", "warning_signals", "data_completeness",
        "beneish_m", "beneish_flag", "interest_coverage", "net_debt_ebitda",
        "cash_runway_months", "late_filing_count", "red_flag_8k_count",
        "dividend_cut_flag", "insider_sell_cluster", "fundamental_health_score",
        "health_level", "coverage_pct", "components_json",
    ]
    try:
        row = cursor.execute(
            f"SELECT {', '.join(keys)} FROM distress_scores WHERE ticker = ?", (ticker,)
        ).fetchone()
    except sqlite3.OperationalError:
        row = None
    if row:
        result = dict(zip(keys, row))
        for k in ("primary_drivers", "warning_signals"):
            try:
                result[k] = json.loads(result[k] or "[]")
            except Exception:
                result[k] = []
        return result
    try:
        from .distress_analytics import compute_distress
        return compute_distress(cursor, ticker, market_cap_usd=market_cap_usd, sector=sector)
    except Exception:
        return {}


def dividend_history_profile(cursor, ticker, as_of=None):
    as_of_date = _parse_iso_date(as_of) or date.today()
    try:
        rows = cursor.execute(
            "SELECT ex_date, amount_per_share FROM dividend_history WHERE ticker = ? ORDER BY ex_date",
            (ticker,),
        ).fetchall()
    except sqlite3.OperationalError:
        rows = []
    parsed = []
    for ex_date, amount in rows:
        d = _parse_iso_date(ex_date)
        val = _num(amount)
        if d is None or val is None or d > as_of_date:
            continue
        parsed.append((d, val))
    if not parsed:
        return {"available": False}
    one_year_ago = as_of_date - timedelta(days=365)
    two_years_ago = as_of_date - timedelta(days=730)
    ttm = sum(v for d, v in parsed if d > one_year_ago)
    prior_ttm = sum(v for d, v in parsed if two_years_ago < d <= one_year_ago)
    trailing_4 = sum(v for _, v in parsed[-4:])
    prior_4 = sum(v for _, v in parsed[-8:-4]) if len(parsed) >= 8 else None
    trailing_4_change = (
        round((trailing_4 / prior_4 - 1.0) * 100.0, 2)
        if prior_4 and prior_4 > 0 else None
    )
    by_year = {}
    for d, v in parsed:
        # The current calendar year is usually still in progress (e.g. a
        # quarterly payer has 3 of 4 payments), so including it would make the
        # growth streak look like a cut every day except year-end.
        if d.year == as_of_date.year and as_of_date < date(d.year, 12, 31):
            continue
        by_year[d.year] = by_year.get(d.year, 0.0) + v
    years = sorted(by_year)
    growth_years = 0
    for y_prev, y_cur in zip(reversed(years[:-1]), reversed(years[1:])):
        if y_cur == y_prev + 1 and by_year[y_cur] >= by_year[y_prev] * 0.995:
            growth_years += 1
        else:
            break
    return {
        "available": True,
        "payments": len(parsed),
        "first_ex_date": parsed[0][0].isoformat(),
        "last_ex_date": parsed[-1][0].isoformat(),
        "ttm_distributions": round(ttm, 4),
        "prior_ttm_distributions": round(prior_ttm, 4),
        "ttm_change_pct": round((ttm / prior_ttm - 1.0) * 100.0, 2) if prior_ttm > 0 else None,
        "trailing_4_distributions": round(trailing_4, 4),
        "prior_4_distributions": round(prior_4, 4) if prior_4 is not None else None,
        "trailing_4_change_pct": trailing_4_change,
        "annual_growth_years": growth_years,
        "latest_amount": round(parsed[-1][1], 4),
    }


def _score_word(score):
    if score is None:
        return "insufficient data"
    if score >= 65:
        return "strong"
    if score >= 45:
        return "moderate"
    return "weak"


def _answer(qid, question, verdict, label, confidence, evidence, caveats=None):
    return {
        "id": qid,
        "question": question,
        "verdict": verdict,
        "label": label,
        "confidence": confidence,
        "evidence": [e for e in evidence if e],
        "caveats": caveats or [],
    }


def _quote_evidence(exposure, limit=2):
    out = []
    for q in (exposure or {}).get("quotes", [])[:limit]:
        out.append(f'Narrative mention ({q.get("source", "filing")}): "{q.get("quote", "")}"')
    return out


def _beta_evidence(market, key, label):
    beta = (market or {}).get(f"beta_{key}")
    if beta is None:
        return None
    corr = (market or {}).get(f"corr_{key}")
    bench = (market or {}).get(f"benchmark_{key}")
    return f"Trailing ~2y beta to {label} ({bench}): {beta} (corr {corr if corr is not None else 'n/a'})"


def _confidence_from_count(n, thresholds=(3, 1)):
    if n >= thresholds[0]:
        return "high"
    if n >= thresholds[1]:
        return "medium"
    return "low"


def compute_revenue_shock_stress(metrics, shock_pct=0.30, horizon_years=2.0):
    """Translate a revenue shock into cash-flow and near-term debt stress.

    The model deliberately remains a transparent screening model. Degree of
    operating leverage is estimated from the latest two annual observations;
    when it is unavailable, the caller receives ``assumed_dol=True`` and the
    result is low confidence. OCF changes by the same dollar change as
    operating income, then capex is subtracted to estimate stressed FCF.
    """
    metrics = metrics or {}
    revenue = _num(metrics.get("revenue"))
    operating_income = _num(metrics.get("operating_income"))
    ocf = _num(metrics.get("ocf"))
    capex = _num(metrics.get("capex"))
    cash = _num(metrics.get("cash"))
    dol = _num(metrics.get("dol"))
    assumed_dol = dol is None or dol < 0
    if assumed_dol:
        dol = 2.0

    base = operating_income if operating_income is not None else ocf
    if revenue is None or base is None:
        return {
            "available": False,
            "missing": [name for name, value in (
                ("revenue", revenue), ("operating_income_or_ocf", base),
            ) if value is None],
            "assumed_dol": assumed_dol,
        }

    stressed_revenue = revenue * (1.0 - shock_pct)
    stressed_operating_income = base * (1.0 - shock_pct * dol)
    if operating_income is not None and ocf is not None:
        stressed_ocf = ocf + (stressed_operating_income - operating_income)
    else:
        stressed_ocf = stressed_operating_income
    stressed_fcf = stressed_ocf - capex if capex is not None else None
    runway_months = None
    if cash is not None and stressed_fcf is not None and stressed_fcf < 0:
        runway_months = cash / -stressed_fcf * 12.0

    due_24m = _num(metrics.get("debt_due_24m"))
    available_liquidity_24m = None
    residual_cash_24m = None
    if cash is not None and stressed_fcf is not None:
        available_liquidity_24m = cash + stressed_fcf * horizon_years
        if due_24m is not None:
            residual_cash_24m = available_liquidity_24m - due_24m

    stress_interest_coverage = None
    interest = _num(metrics.get("interest_expense_abs"))
    if interest and interest > 0:
        stress_interest_coverage = stressed_operating_income / interest

    return {
        "available": True,
        "shock_pct": shock_pct,
        "horizon_years": horizon_years,
        "assumed_dol": assumed_dol,
        "dol": dol,
        "stressed_revenue": stressed_revenue,
        "stressed_operating_income": stressed_operating_income,
        "stressed_ocf": stressed_ocf,
        "stressed_fcf": stressed_fcf,
        "stress_interest_coverage": stress_interest_coverage,
        "cash_runway_months": runway_months,
        "debt_due_24m": due_24m,
        "available_liquidity_24m": available_liquidity_24m,
        "residual_cash_24m": residual_cash_24m,
    }


# ---------------------------------------------------------------------------
# Company answers
# ---------------------------------------------------------------------------
def build_company_answers(ticker, m, scores, distress, exposures, market, insider,
                          dividend_profile, valuation, sector_ctx, disclosed=None):
    answers = []
    disclosed = disclosed or {}
    distress = distress or {}
    exposures = exposures or {}
    market = market or {}
    valuation = valuation or {}
    sector_ctx = sector_ctx or {}

    # ---- Q1: bankruptcy / closure over 5-10y (three lenses) ---------------
    sol = scores.get("solvency_score")
    dur = scores.get("durability_score")
    term = scores.get("terminal_resilience_score")
    label_q1 = overall_label_from_scores(sol, dur, term, distress)
    verdict_q1 = (
        f"Three-lens view (no honest single 5-10y bankruptcy probability): "
        f"0-24m solvency {_score_word(sol)}, 2-5y durability {_score_word(dur)}, "
        f"5-10y terminal resilience {_score_word(term)}."
    )
    ev1 = [
        f"0-24m balance sheet: cash {_fmt_money(m.get('cash'))} vs total debt {_fmt_money(m.get('total_debt'))}; "
        f"net debt {_fmt_money(m.get('net_debt'))}; current ratio {_fmt_ratio(m.get('current_ratio'))}; "
        f"debt/assets {_fmt_pct(m.get('debt_to_assets'))}",
        f"Debt service: interest coverage {_fmt_ratio(distress.get('interest_coverage') or m.get('interest_coverage_calc'))}; "
        f"net debt/EBITDA {_fmt_ratio(distress.get('net_debt_ebitda'))}; "
        f"FCF {_fmt_money(m.get('fcf'))}; OCF {_fmt_money(m.get('ocf'))}",
        f"Scores: Altman Z {_fmt_opt(distress.get('altman_z'))}; Z'' {_fmt_opt(distress.get('altman_z2'))}; "
        f"Piotroski F {_fmt_opt(distress.get('piotroski_f'))}/9; "
        f"fundamental health {_fmt_opt(distress.get('fundamental_health_score'))}/100 "
        f"({_fmt_opt(distress.get('health_level'))})",
        f"2-5y durability inputs: revenue CAGR {_fmt_pct(m.get('rev_cagr_3y'))}, "
        f"revenue YoY {_fmt_pct(m.get('rev_yoy'))}, net margin {_fmt_pct(m.get('net_margin'))}, "
        f"payout of FCF {_fmt_pct(m.get('payout_fcf'))}; Piotroski F {_fmt_opt(distress.get('piotroski_f'))}/9",
        f"5-10y resilience inputs: filing risk score {_fmt_opt(m.get('risk_score'))}/100; "
        f"concentration risk {_fmt_opt(scores.get('concentration_risk_score'))}/100; "
        f"narrative exposure burden {_fmt_opt(scores.get('exposure_score'))}/100",
    ]
    if distress.get("warning_signals"):
        ev1.append("Distress warnings: " + "; ".join(str(w) for w in distress["warning_signals"][:4]))
    if m.get("equity") is not None and m["equity"] < 0:
        ev1.append(f"Stockholders' equity is negative ({_fmt_money(m.get('equity'))}) -- book leverage is high; "
                   f"this is common after buybacks (e.g. MCD/ABBV) and not by itself an insolvency signal.")
    answers.append(_answer(
        "q1_bankruptcy",
        "Could it go bankrupt / face severe solvency trouble in 5-10 years?",
        verdict_q1, label_q1, _confidence_from_count(int(round((scores.get("solvency_coverage") or 0) * 5))),
        ev1,
        ["Altman Z, Z'', Piotroski F and Beneish M are screening heuristics, not probabilities.",
         "Debt maturity ladder is only scored where XBRL tags exist; leases/pensions/off-balance-sheet items are not fully modelled."],
    ))
    answers.append(_answer(
        "q1a_solvency_0_24m",
        "Can it meet obligations over 0-24 months?",
        f"Balance-sheet solvency scored {sol if sol is not None else 'n/a'}/100 (fundamental health "
        f"{_fmt_opt(distress.get('fundamental_health_score'))}/100, {_fmt_opt(distress.get('health_level'))}).",
        _score_word(sol), "medium", ev1[:3],
        ["Liquidity score uses annual 10-K figures; intra-year revolver availability is not stored."],
    ))
    answers.append(_answer(
        "q1b_durability_2_5y",
        "Is the business durable through a 2-5 year downturn?",
        f"Durability scored {dur if dur is not None else 'n/a'}/100 from 5y revenue history, margins, "
        f"earnings quality, balance sheet and payout.",
        _score_word(dur), "medium",
        [f"Revenue: YoY {_fmt_pct(m.get('rev_yoy'))}, 3y CAGR {_fmt_pct(m.get('rev_cagr_3y'))}, "
         f"5y CAGR {_fmt_pct(m.get('rev_cagr_5y'))}, growth volatility {_fmt_pct(m.get('rev_growth_vol'))}",
         f"Profitability score {_fmt_opt(scores.get('profitability_score'))}/100; "
         f"earnings-quality score {_fmt_opt(scores.get('earnings_quality_score'))}/100; "
         f"balance-sheet score {_fmt_opt(scores.get('balance_sheet_score'))}/100"],
        ["Only two annual 10-K rows are in sec_financials; multi-year trends come from cached SEC companyfacts."],
    ))
    answers.append(_answer(
        "q1c_terminal_5_10y",
        "What is the 5-10 year terminal / secular risk?",
        f"Terminal resilience scored {term if term is not None else 'n/a'}/100 "
        f"({_score_word(term)}); driven by durability, filing risk language, concentration and exposure mentions.",
        _score_word(term), "low",
        [f"Filing risk score: {_fmt_opt(m.get('risk_score'))}/100; risk summary: {m.get('risk_summary') or 'n/a'}",
         f"Exposure burden score {_fmt_opt(scores.get('exposure_score'))}/100; "
         f"flagged high-mention exposures: {', '.join(scores.get('high_exposures', [])) or 'none'}"],
        ["This is the weakest-confidence lens: stored filing text is truncated (~5k chars/section) and "
         "segment/geographic revenue is not in the database."],
    ))

    # ---- Q2: housing crash exposure --------------------------------------
    housing = exposures.get("housing", {})
    hits = housing.get("mention_count", 0)
    beta_h = market.get("beta_housing")
    ev2 = [
        _beta_evidence(market, "housing", "homebuilders"),
        f"Housing narrative mentions: {hits} ({_mention_label(hits)})",
    ] + _quote_evidence(housing)
    if beta_h is None:
        ev2.append("Housing benchmark beta unavailable (ITB/XHB not cached; run --refresh-benchmarks).")
    if beta_h is not None and beta_h >= 0.6:
        h_label, h_conf = "high", "medium"
    elif (beta_h is not None and beta_h >= 0.3) or hits >= 3:
        h_label, h_conf = "moderate", "medium" if beta_h is not None else "low"
    elif beta_h is None:
        h_label, h_conf = "insufficient", "low"
    else:
        h_label, h_conf = "low", "medium"
    h_verdict = {
        "high": "Material housing-cycle sensitivity (high beta and/or repeated housing mentions).",
        "moderate": "Moderate housing sensitivity.",
        "low": "Low measured housing sensitivity.",
        "insufficient": "Insufficient evidence: no housing benchmark beta cached and no narrative mentions.",
    }[h_label]
    answers.append(_answer(
        "q2_housing_exposure",
        "How exposed is it to a housing crash?",
        h_verdict, h_label, h_conf, ev2,
        ["No segment revenue is stored; keyword mentions are counts, not revenue weights. "
         "Beta is trailing 2y price beta, not a fundamental pass-through."],
    ))

    # ---- Q3: supply-chain exposure ---------------------------------------
    sc = exposures.get("supply_chain", {})
    sup = exposures.get("supplier_concentration", {})
    sc_hits, sup_hits = sc.get("mention_count", 0), sup.get("mention_count", 0)
    risk_points = 0
    if sc_hits >= 6:
        risk_points += 2
    elif sc_hits >= 3:
        risk_points += 1
    if sup_hits >= 3:
        risk_points += 2
    elif sup_hits >= 1:
        risk_points += 1
    gm_vol = m.get("gross_margin_vol_pp")
    if gm_vol is not None and gm_vol > 3.0:
        risk_points += 1
    dso_chg = m.get("dso_change_days")
    if dso_chg is not None and dso_chg > 10.0:
        risk_points += 1
    sc_label = "high" if risk_points >= 4 else ("moderate" if risk_points >= 2 else ("low" if (sc_hits or sup_hits or gm_vol is not None) else "insufficient"))
    ev3 = [
        f"Supply-chain narrative mentions: {sc_hits}; supplier-concentration mentions: {sup_hits}",
        f"Inventory days {_fmt_opt(m.get('inventory_days'), 1)}; "
        f"DSO {_fmt_opt(m.get('dso_days'), 1)} days "
        f"(YoY change {_fmt_opt(m.get('dso_change_days'), 1)} days); "
        f"gross-margin volatility {_fmt_opt(m.get('gross_margin_vol_pp'), 2)}pp",
    ] + _quote_evidence(sc, 1) + _quote_evidence(sup, 1)
    answers.append(_answer(
        "q3_supply_chain_exposure",
        "How exposed is it to supply-chain disruption?",
        f"Supply-chain sensitivity is {sc_label} (risk points {risk_points}/7 from narrative mentions, "
        f"supplier concentration, margin volatility and DSO trend).",
        sc_label, "low" if sc_label != "insufficient" else "low", ev3,
        ["Instructional-data fields are missing for many filers (only 3 supplier-concentration tags in the DB); "
         "the narrative scan is the main qualitative input."],
    ))

    # ---- Q4: war / oil exposure ------------------------------------------
    oil = exposures.get("oil_energy", {})
    war = exposures.get("war_geopolitical", {})
    oil_hits, war_hits = oil.get("mention_count", 0), war.get("mention_count", 0)
    beta_oil = market.get("beta_oil")
    beta_def = market.get("beta_defense")
    max_beta = max([b for b in (beta_oil, beta_def) if b is not None], default=None)
    if (max_beta is not None and max_beta >= 0.8) or oil_hits >= 6 or war_hits >= 6:
        w_label = "high"
    elif (max_beta is not None and max_beta >= 0.35) or oil_hits >= 3 or war_hits >= 3:
        w_label = "moderate"
    elif max_beta is not None or oil_hits or war_hits:
        w_label = "low"
    else:
        w_label = "insufficient"
    ev4 = [
        _beta_evidence(market, "oil", "energy"),
        _beta_evidence(market, "defense", "defence"),
        f"Oil/energy narrative mentions: {oil_hits}; war/geopolitical mentions: {war_hits}",
    ] + _quote_evidence(oil, 1) + _quote_evidence(war, 1)
    answers.append(_answer(
        "q4_war_oil_exposure",
        "How exposed is it to war and oil-price shocks?",
        f"War/oil sensitivity is {w_label}: energy beta {beta_oil if beta_oil is not None else 'n/a'}, "
        f"defence beta {beta_def if beta_def is not None else 'n/a'}, "
        f"narrative mentions {oil_hits} oil / {war_hits} war.",
        w_label, "low" if w_label in ("low", "insufficient") else "medium", ev4,
        ["Foreign revenue split is not stored; narrative mention counts are not revenue-weighted. "
         "Benchmarks XLE/USO/ITA need --refresh-benchmarks if not yet cached."],
    ))

    # ---- Q5: insider selling ---------------------------------------------
    w = (insider or {}).get("windows", {})
    w90, w180, w365 = w.get("90", {}), w.get("180", {}), w.get("365", {})
    total180 = (w180.get("sales_usd") or 0.0) + (w180.get("purchases_usd") or 0.0)
    net_sell_ratio = ((w180.get("sales_usd") or 0.0) - (w180.get("purchases_usd") or 0.0)) / total180 if total180 > 0 else None
    cluster = distress.get("insider_sell_cluster")
    if total180 <= 0:
        ins_label, ins_verdict = "insufficient", "No open-market insider purchases or sales recorded in the last 180 days."
    elif net_sell_ratio >= 0.5 or ((w180.get("distinct_sellers") or 0) >= 3 and not w180.get("distinct_buyers")):
        ins_label, ins_verdict = "elevated", "Elevated open-market insider selling over the last 180 days."
    elif net_sell_ratio > 0.1:
        ins_label, ins_verdict = "moderate", "Net open-market insider selling over the last 180 days."
    elif net_sell_ratio < -0.1:
        ins_label, ins_verdict = "net_buying", "Insiders were net open-market buyers over the last 180 days."
    else:
        ins_label, ins_verdict = "low", "Open-market insider activity was broadly balanced over the last 180 days."
    ev5 = []
    for days, bucket in ((90, w90), (180, w180), (365, w365)):
        ev5.append(
            f"{days}d open-market: sales {_fmt_money(bucket.get('sales_usd'))} across "
            f"{bucket.get('distinct_sellers', 0)} insiders ({bucket.get('n_sales', 0)} trades); "
            f"purchases {_fmt_money(bucket.get('purchases_usd'))} across "
            f"{bucket.get('distinct_buyers', 0)} insiders ({bucket.get('n_purchases', 0)} trades); "
            f"other filings (grants/exercises/withholding) {bucket.get('other_tx', 0)}"
        )
    if cluster is not None:
        ev5.append(f"Distress-analytics insider sell cluster flag: {cluster}")
    if insider is not None:
        ev5.append(f"Insider data through trade date {insider.get('latest_trade_date') or 'n/a'} "
                   f"(windows as of {insider.get('as_of')}).")
    ev5.append("Only SEC code S (open-market sale) and P (purchase) count toward the net signal; "
               "A/M/F filings are excluded.")
    answers.append(_answer(
        "q5_insider_selling",
        "Are insiders selling heavily?",
        ins_verdict, ins_label, scores.get("insider_confidence", "low"), ev5,
        ["Form 4 10b5-1 plan flags are not stored; sales under pre-set plans cannot be separated.",
         "Insider ownership percentage and historical sale pace are not in the database."],
    ))

    # ---- Q6: profitability ------------------------------------------------
    ni = m.get("net_income")
    if ni is None:
        p_label = "insufficient"
    elif ni <= 0:
        p_label = "loss_making"
    elif (m.get("net_margin") or 0) >= 0.15 or (m.get("roic") or 0) >= 0.15:
        p_label = "high"
    elif (m.get("net_margin") or 0) >= 0.06 or (m.get("roic") or 0) >= 0.08:
        p_label = "moderate"
    else:
        p_label = "low"
    p_verdict = {
        "high": "Highly profitable on margins and returns.",
        "moderate": "Moderately profitable.",
        "low": "Thin profitability.",
        "loss_making": "Currently loss-making on a net-income basis.",
        "insufficient": "Insufficient annual financial data to assess profitability.",
    }[p_label]
    ev6 = [
        f"Margins: net {_fmt_pct(m.get('net_margin'))}, operating {_fmt_pct(m.get('op_margin'))}, "
        f"gross {_fmt_pct(m.get('gross_margin'))}, OCF {_fmt_pct(m.get('ocf_margin'))}, FCF {_fmt_pct(m.get('fcf_margin'))}",
        f"Returns: ROE {_fmt_pct(m.get('roe'))}, ROA {_fmt_pct(m.get('roa'))}, ROIC {_fmt_pct(m.get('roic'))} "
        f"(ROE n/a when book equity is negative)",
        f"Trend: net margin YoY {_fmt_opt(m.get('net_margin_change_pp'))}pp; "
        f"operating margin YoY {_fmt_opt(m.get('op_margin_change_pp'))}pp; "
        f"net income YoY {_fmt_pct(m.get('net_income_yoy'))}; Piotroski F {_fmt_opt(distress.get('piotroski_f'))}/9",
        f"Profitability score {_fmt_opt(scores.get('profitability_score'))}/100",
    ]
    answers.append(_answer(
        "q6_profitability",
        "Is it consistently profitable?",
        p_verdict, p_label, _confidence_from_count(int(round((scores.get("profitability_coverage") or 0) * 5))),
        ev6,
        ["Annual 10-K figures; quarterly seasonality and one-off items are not adjusted."],
    ))

    # ---- A1: 30% revenue shock survival ----------------------------------
    stress = compute_revenue_shock_stress(m)
    if not stress.get("available"):
        a1_label, a1_verdict = "insufficient", "Cannot stress-test without revenue and an earnings/cash-flow base."
        ev_a1 = [
            f"Stress test needs revenue and an earnings/cash-flow base; missing: {', '.join(stress.get('missing', []))}.",
            f"Available inputs: revenue {_fmt_money(m.get('revenue'))}, operating income {_fmt_money(m.get('operating_income'))}, "
            f"OCF {_fmt_money(m.get('ocf'))}, cash {_fmt_money(m.get('cash'))}, interest expense "
            f"{_fmt_money(m.get('interest_expense_abs'))}",
        ]
    else:
        stressed_op = stress.get("stressed_operating_income")
        stressed_fcf = stress.get("stressed_fcf")
        stress_ic = stress.get("stress_interest_coverage")
        residual_24m = stress.get("residual_cash_24m")
        runway = stress.get("cash_runway_months")
        basis = "operating income" if m.get("operating_income") is not None else "OCF proxy"
        if ((residual_24m is not None and residual_24m < 0)
                or (runway is not None and runway < 24)
                or stressed_op <= 0):
            a1_label, a1_verdict = "vulnerable", (
                f"A 30% revenue drop leaves the business unable to cover the modeled cash burn or 24-month debt burden "
                f"(stressed {basis} {_fmt_money(stressed_op)}, stressed FCF {_fmt_money(stressed_fcf)})."
            )
        elif stress_ic is not None and stress_ic < 3:
            a1_label, a1_verdict = "strained", (
                f"Survives a 30% revenue drop but interest coverage thins to {stress_ic:.1f}x."
            )
        elif stressed_fcf is not None and stressed_fcf < 0:
            a1_label, a1_verdict = "strained", (
                f"Stressed operating income remains positive, but FCF turns negative at {_fmt_money(stressed_fcf)}."
            )
        else:
            a1_label, a1_verdict = "resilient", (
                f"A 30% revenue drop still leaves positive {basis} ({_fmt_money(stressed_op)}); "
                f"stress interest coverage {_fmt_ratio(stress_ic)}."
            )
        ev_a1 = [
            f"Stress assumption: revenue -30%, degree of operating leverage {stress.get('dol'):.2f}x"
            + (" (default assumption -- 2-year history unavailable/unstable)" if stress.get('assumed_dol') else " (from last 2 years' revenue vs operating-income change)"),
            f"Revenue {_fmt_money(m.get('revenue'))} -> {_fmt_money(stress.get('stressed_revenue'))}; "
            f"stress {basis} {_fmt_money(stressed_op)}; stress OCF {_fmt_money(stress.get('stressed_ocf'))}; "
            f"stress FCF {_fmt_money(stressed_fcf)}",
            f"Cash {_fmt_money(m.get('cash'))}; modeled cash runway under stress "
            f"{_fmt_opt(runway, 1)} months; stress interest coverage {_fmt_ratio(stress_ic)}",
            f"24-month debt due {_fmt_money(stress.get('debt_due_24m'))}; "
            f"residual cash after two years of stressed FCF and debt maturities {_fmt_money(residual_24m)}",
        ]
    answers.append(_answer(
        "a1_revenue_shock_30",
        "Could it survive a 30% revenue shock?",
        a1_verdict, a1_label, "low" if stress.get("assumed_dol", True) else "medium", ev_a1,
        ["Illustrative single-factor stress, not a forecast; cost cuts, pricing and working-capital release are not modelled.",
         "Stressed OCF changes dollar-for-dollar with stressed operating income and capex is held constant; this is a transparent screening approximation.",
         "DOL is estimated from two annual observations and can be distorted by one-offs.",
         "24-month debt coverage is shown only when both one-year and two-year XBRL maturity tags are available."],
    ))

    # ---- A2: dividend / buyback safety -----------------------------------
    divs = _num(m.get("dividends_paid"))
    payout_fcf, payout_ni = m.get("payout_fcf"), m.get("payout_ni")
    share_chg = m.get("share_change_yoy")
    if divs is None or divs <= 0:
        div_label = "no_dividend"
        div_verdict = "No dividend paid in the latest fiscal year."
        if share_chg is not None:
            div_verdict += (" Share count down " + f"{abs(share_chg) * 100:.1f}% YoY (buyback)."
                            if share_chg < -0.005 else
                            (f" Share count up {share_chg * 100:.1f}% YoY." if share_chg > 0.005 else " Share count flat YoY."))
    else:
        ratio = payout_fcf if payout_fcf is not None else payout_ni
        if ratio is None:
            div_label, div_verdict = "insufficient", "Dividend paid but payout ratio could not be computed."
        elif ratio <= 0.6:
            div_label, div_verdict = "safe", f"Dividend well covered (payout {_fmt_pct(ratio)} of {'FCF' if payout_fcf is not None else 'net income'})."
        elif ratio <= 0.85:
            div_label, div_verdict = "covered", f"Dividend covered with a modest buffer (payout {_fmt_pct(ratio)})."
        elif ratio <= 1.05:
            div_label, div_verdict = "tight", f"Dividend payout is tight ({_fmt_pct(ratio)})."
        else:
            div_label, div_verdict = "at_risk", f"Dividend exceeds cash/earnings coverage ({_fmt_pct(ratio)})."
    ev_a2 = [
        f"Dividends paid {_fmt_money(divs)}: {_fmt_pct(payout_ni)} of net income, {_fmt_pct(payout_fcf)} of FCF; "
        f"YoY change {_fmt_pct(m.get('dividends_paid_yoy'))}",
        f"Cash-flow dividend history: {m.get('dividend_paid_years', 0)} paid years, "
        f"{m.get('dividend_growth_years', 0)} consecutive non-decreasing years in companyfacts",
    ]
    if dividend_profile.get("available"):
        ev_a2.append(
            f"Dividend history table: {dividend_profile['payments']} payments, TTM {dividend_profile['ttm_distributions']}/share "
            f"({_fmt_pct((dividend_profile.get('ttm_change_pct') or 0) / 100.0)} YoY), "
            f"{dividend_profile['annual_growth_years']} consecutive annual growth years"
        )
    if share_chg is not None:
        ev_a2.append(
            f"Diluted share count YoY {share_chg * 100:.2f}% "
            + ("(net buyback)" if share_chg < -0.005 else "(net dilution)" if share_chg > 0.005 else "(flat)")
            + (f"; 3y change {m['share_change_3y'] * 100:.2f}%" if m.get("share_change_3y") is not None else "")
        )
    cut_n = m.get("dividend_cut_years_5y")
    cut_src = {"per_share_dps": "per-share DPS", "dividends_paid": "cash dividends paid"}.get(
        m.get("dividend_cut_source"), "dividend history")
    if cut_n is not None:
        if cut_n > 0:
            ev_a2.append(f"Annual dividend cuts in extracted history: {cut_n} ({cut_src}); last cut "
                         f"{_fmt_pct((m.get('dividend_last_cut_pct') or 0) / 100.0)}")
        else:
            ev_a2.append(f"Annual dividend cuts in extracted history: none ({cut_src})")
    ev_a2.append(
        f"Capital returns: buybacks {_fmt_money(m.get('buybacks'))} vs FCF {_fmt_money(m.get('fcf'))} "
        f"and SBC {_fmt_money(m.get('sbc'))}; buyback/FCF {_fmt_ratio(m.get('buyback_to_fcf'))}, "
        f"buybacks/SBC {_fmt_ratio(m.get('buybacks_vs_sbc'))}; share issuance proceeds "
        f"{_fmt_money(m.get('share_issuance_proceeds'))}"
    )
    if m.get("buyback_exceeds_fcf"):
        div_verdict += " Buybacks exceeded FCF in the latest fiscal year (funded from cash/debt)."
    answers.append(_answer(
        "a2_dividend_buyback_safety",
        "Are the dividend and buyback safe?",
        div_verdict, div_label, "medium", ev_a2,
        ["Share-based compensation and buyback dollars come from XBRL companyfacts when tagged; "
         "issuance proceeds are cash raised, not share counts, so gross buybacks vs issuance is a proxy.",
         "Payout uses annual 10-K dividends paid, not declared dividends."],
    ))

    # ---- A3: profit quality ----------------------------------------------
    eq_parts = 0
    if m.get("ocf_to_ni") is not None:
        eq_parts += 1
    if m.get("accruals") is not None:
        eq_parts += 1
    if distress.get("beneish_m") is not None:
        eq_parts += 1
    if distress.get("piotroski_f") is not None:
        eq_parts += 1
    eq_score = scores.get("earnings_quality_score")
    eq_label = "high" if (eq_score or 0) >= 70 else ("medium" if (eq_score or 0) >= 45 else ("low" if eq_score is not None else "insufficient"))
    ev_a3 = [
        f"OCF/NI {_fmt_ratio(m.get('ocf_to_ni'))} (OCF {_fmt_money(m.get('ocf'))} vs net income {_fmt_money(m.get('net_income'))})",
        f"Accruals (NI-OCF)/assets {_fmt_pct(m.get('accruals'))}; Beneish M {_fmt_opt(distress.get('beneish_m'))} "
        f"(flag {_fmt_opt(distress.get('beneish_flag'))}); Piotroski F {_fmt_opt(distress.get('piotroski_f'))}/9",
        f"Gross-margin volatility {_fmt_opt(m.get('gross_margin_vol_pp'), 2)}pp; "
        f"DSO change {_fmt_opt(m.get('dso_change_days'), 1)} days; "
        f"DIO {_fmt_opt(m.get('dio_days'), 1)} days (YoY change {_fmt_opt(m.get('dio_change_days'), 1)} days)",
        f"Earnings-quality score {eq_score if eq_score is not None else 'n/a'}/100",
    ]
    answers.append(_answer(
        "a3_profit_quality",
        "Is the accounting profit backed by cash?",
        f"Earnings quality is {eq_label} (score {eq_score if eq_score is not None else 'n/a'}/100).",
        eq_label, "medium", ev_a3,
        ["Beneish/Piotroski require two annual 10-Ks and are scored on available components only."],
    ))

    # ---- A4: competitive position ----------------------------------------
    rev_growth = m.get("rev_cagr_3y") if m.get("rev_cagr_3y") is not None else m.get("rev_yoy")
    sector_growth = (sector_ctx.get(m.get("sector") or "Unknown") or {}).get("revenue_growth_median")
    if rev_growth is not None and sector_growth is not None:
        spread = rev_growth - sector_growth
        comp_label = "gaining" if spread >= 0.02 else ("losing" if spread <= -0.02 else "stable")
    elif rev_growth is not None:
        comp_label = "gaining" if rev_growth >= 0.05 else ("losing" if rev_growth < 0 else "stable")
    else:
        comp_label = "insufficient"
    ev_a4 = [
        f"Revenue growth: YoY {_fmt_pct(m.get('rev_yoy'))}, 3y CAGR {_fmt_pct(m.get('rev_cagr_3y'))}, "
        f"5y CAGR {_fmt_pct(m.get('rev_cagr_5y'))}",
        f"Sector ({m.get('sector') or 'n/a'}) median revenue growth {_fmt_pct(sector_growth)}",
        f"Net margin {_fmt_pct(m.get('net_margin'))} (YoY {_fmt_opt(m.get('net_margin_change_pp'))}pp); "
        f"operating margin {_fmt_pct(m.get('op_margin'))}",
        f"Reinvestment: capex {_fmt_money(m.get('capex'))} = {_fmt_pct(m.get('capex_to_revenue'))} of revenue, "
        f"{_fmt_ratio(m.get('capex_to_da'))}x D&A; capex YoY {_fmt_pct(m.get('capex_yoy'))}",
    ]
    answers.append(_answer(
        "a4_competitive_position",
        "Is it gaining or losing share versus peers?",
        f"Competitive growth trend is {comp_label} (company {_fmt_pct(rev_growth)} vs sector median {_fmt_pct(sector_growth)}).",
        comp_label, "low" if sector_growth is None else "medium", ev_a4,
        ["Sector median uses the same universe's latest two 10-K rows; it is a coarse peer proxy, not a "
         "product-level market-share measure."],
    ))

    # ---- A5: customer / supplier / geography concentration --------------
    cust = exposures.get("customer_concentration", {})
    geo = exposures.get("geographic_concentration", {})
    conc = scores.get("concentration_risk_score")
    conc_basis = scores.get("concentration_basis")
    if conc is None:
        conc_label = "insufficient"
    elif conc >= 60:
        conc_label = "high"
    elif conc >= 35:
        conc_label = "moderate"
    else:
        conc_label = "low"
    ev_a5 = [
        f"Concentration risk {conc if conc is not None else 'n/a'}/100 ({conc_basis or 'n/a'})",
        f"Stored filing flag: score {_fmt_opt(m.get('concentration_risk_score'))}, "
        f"type {m.get('concentration_risk_type') or 'none'}, "
        f"summary: {m.get('concentration_risk_summary') or 'n/a'}",
        f"Narrative mentions: customer {cust.get('mention_count', 0)}, "
        f"supplier {sup.get('mention_count', 0)}, geographic {geo.get('mention_count', 0)}",
        f"Stored concentration flag is non-zero for only a few filers; a blank flag means 'not extracted', not 'no concentration'.",
    ] + _quote_evidence(cust, 1) + _quote_evidence(sup, 1) + _quote_evidence(geo, 1) + _disclosed_evidence(
        disclosed, "top_customer_pct", "Top-customer % disclosure") + _disclosed_evidence(
        disclosed, "non_us_revenue_pct", "Non-US revenue % disclosure")
    answers.append(_answer(
        "a5_concentration",
        "Is it dangerously dependent on a few customers, suppliers or countries?",
        f"Concentration risk is {conc_label} (score {conc if conc is not None else 'n/a'}/100, {conc_basis or 'no basis'}).",
        conc_label, "low", ev_a5,
        ["The stored filing-level concentration tag is the LLM-extracted 0-100 flag and is non-zero for only a "
         "handful of names; otherwise this is a narrative keyword index. Top-customer percentages appear only "
         "where the truncated stored 10-K excerpt states them explicitly."],
    ))

    # ---- A6: AI capex exposure -------------------------------------------
    ai = exposures.get("ai_capex", {})
    ai_hits = ai.get("mention_count", 0)
    beta_smh = market.get("beta_smh")
    beta_nvda = market.get("beta_nvda")
    if ((beta_smh is not None and beta_smh >= 0.9)
            or (beta_nvda is not None and beta_nvda >= 0.9) or ai_hits >= 8):
        ai_label = "high"
    elif ((beta_smh is not None and beta_smh >= 0.4)
          or (beta_nvda is not None and beta_nvda >= 0.4) or ai_hits >= 3):
        ai_label = "moderate"
    elif beta_smh is not None or beta_nvda is not None or ai_hits:
        ai_label = "low"
    else:
        ai_label = "insufficient"
    ev_a6 = [
        _beta_evidence(market, "smh", "semiconductors"),
        _beta_evidence(market, "nvda", "NVDA"),
        f"AI / data-centre / semiconductor narrative mentions: {ai_hits}",
    ] + _quote_evidence(ai, 1) + _disclosed_evidence(
        disclosed, "data_center_revenue_pct", "Data-centre revenue % disclosure")
    answers.append(_answer(
        "a6_ai_capex_exposure",
        "How exposed is it to the AI / data-centre capex cycle?",
        f"AI-capex sensitivity is {ai_label} (SMH beta {beta_smh if beta_smh is not None else 'n/a'}, "
        f"NVDA beta {beta_nvda if beta_nvda is not None else 'n/a'}, {ai_hits} narrative mentions).",
        ai_label, "low" if ai_label in ("low", "insufficient") else "medium", ev_a6,
        ["SMH/NVDA betas are market proxies, not direct AI revenue exposure; data-centre revenue share is only "
         "shown when explicitly stated in the truncated stored 10-K excerpts."],
    ))

    # ---- A7: tariffs / China ---------------------------------------------
    tariffs = exposures.get("tariffs_trade", {})
    china = exposures.get("china_asia", {})
    t_hits, c_hits = tariffs.get("mention_count", 0), china.get("mention_count", 0)
    if t_hits >= 5 or c_hits >= 8:
        tc_label = "high"
    elif t_hits >= 2 or c_hits >= 3:
        tc_label = "moderate"
    elif t_hits or c_hits:
        tc_label = "low"
    else:
        tc_label = "insufficient"
    ev_a7 = [
        f"Narrative mentions: tariffs/trade {t_hits}, China/Asia {c_hits}",
        f"Import-cost intensity proxy (cost of goods / revenue): {_fmt_pct(m.get('cogs_to_revenue'))} "
        f"(no direct import-cost share is stored)",
    ] + _quote_evidence(tariffs, 1) + _quote_evidence(china, 1) + _disclosed_evidence(
        disclosed, "china_revenue_pct", "China revenue % disclosure") + _disclosed_evidence(
        disclosed, "taiwan_revenue_pct", "Taiwan revenue % disclosure") + _disclosed_evidence(
        disclosed, "mexico_revenue_pct", "Mexico revenue % disclosure") + _disclosed_evidence(
        disclosed, "import_cost_pct", "Tariff/import cost % disclosure")
    answers.append(_answer(
        "a7_tariff_china_exposure",
        "How exposed is it to tariffs and China / Asia?",
        f"Tariff/China sensitivity is {tc_label} ({t_hits} tariff/trade and {c_hits} China/Asia narrative mentions; "
        f"country revenue shares shown only where explicitly disclosed in stored excerpts).",
        tc_label, "low", ev_a7,
        ["Revenue by country is not stored as a structured field; percentage quotes are auto-extracted from the "
         "truncated stored 10-K excerpts and can be absent for many filers. Import-cost share is not stored at all; "
         "cost of goods / revenue is only a broad cost-base proxy."],
    ))

    # ---- A8: valuation vs own history ------------------------------------
    pe = valuation.get("current_pe")
    pe_med = valuation.get("pe_history_median")
    pe_pct = valuation.get("pe_percentile")
    sector_pe = valuation.get("sector_pe_median")
    pfcf = valuation.get("current_pfcf")
    pfcf_med = valuation.get("pfcf_history_median")
    pfcf_pct = valuation.get("pfcf_percentile")
    if pe is None and pfcf is None and valuation.get("ev_ebitda") is None:
        val_label = "insufficient"
    elif (pe_pct is not None and pe_pct <= 25) or (pfcf_pct is not None and pfcf_pct <= 25) or (
            pe and pe_med and pe / pe_med <= 0.85):
        val_label = "cheap"
    elif (pe_pct is not None and pe_pct >= 75) or (pfcf_pct is not None and pfcf_pct >= 75) or (
            pe and pe_med and pe / pe_med >= 1.2):
        val_label = "expensive"
    else:
        val_label = "fair"
    fcf_yield_txt = f"{valuation.get('fcf_yield_pct')}%" if valuation.get("fcf_yield_pct") is not None else "n/a"
    ev_a8 = [
        f"Price snapshot {valuation.get('price_as_of') or 'n/a'}: P/E {_fmt_ratio(pe)} "
        f"vs own 5y median {_fmt_ratio(pe_med)} (percentile {pe_pct if pe_pct is not None else 'n/a'}) "
        f"and sector median {_fmt_ratio(sector_pe)}",
        f"P/FCF {_fmt_ratio(pfcf)} vs own history median {_fmt_ratio(pfcf_med)} "
        f"(percentile {pfcf_pct if pfcf_pct is not None else 'n/a'}); "
        f"forward P/E {_fmt_ratio(valuation.get('fwd_pe'))}; EV/EBITDA {_fmt_ratio(valuation.get('ev_ebitda'))}; "
        f"FCF yield {fcf_yield_txt}",
    ]
    answers.append(_answer(
        "a8_valuation",
        "Is the valuation cheap or expensive versus its own history?",
        f"Valuation looks {val_label} (P/E {_fmt_ratio(pe)} vs own median {_fmt_ratio(pe_med)}, "
        f"percentile {pe_pct if pe_pct is not None else 'n/a'}; vs sector {_fmt_ratio(sector_pe)}).",
        val_label, "medium" if (pe_med is not None or sector_pe is not None) else "low", ev_a8,
        [f"Price data is from the daily_snapshot dated {valuation.get('price_as_of') or 'n/a'} and stored "
         "price_history (last 2026-11-23); cheap/expensive is relative to own 5 fiscal-year multiples and sector median, "
         "not a price target."],
    ))

    # ---- A9: balance-sheet direction -------------------------------------
    debt_yoy, cash_yoy, equity_yoy = m.get("total_debt_yoy"), m.get("cash_yoy"), m.get("equity_yoy")
    points, seen = 0, 0
    if debt_yoy is not None:
        seen += 1
        points += 1 if debt_yoy <= -0.02 else (-1 if debt_yoy >= 0.10 else 0)
    if cash_yoy is not None:
        seen += 1
        points += 1 if cash_yoy >= 0.05 else (-1 if cash_yoy <= -0.15 else 0)
    if equity_yoy is not None:
        seen += 1
        points += 1 if equity_yoy >= 0.03 else (-1 if equity_yoy <= -0.05 else 0)
    if m.get("fcf") is not None:
        seen += 1
        points += 1 if m["fcf"] > 0 else -1
    if m.get("payout_fcf") is not None and m["payout_fcf"] > 1.05:
        points -= 1
    if seen == 0:
        bs_dir = "insufficient"
    elif points >= 2:
        bs_dir = "strengthening"
    elif points <= -2:
        bs_dir = "weakening"
    else:
        bs_dir = "stable"
    ev_a9 = [
        f"YoY: debt {_fmt_pct(debt_yoy)}, cash {_fmt_pct(cash_yoy)}, equity {_fmt_pct(equity_yoy)}",
        f"Levels: net debt {_fmt_money(m.get('net_debt'))}, current ratio {_fmt_ratio(m.get('current_ratio'))}, "
        f"debt/assets {_fmt_pct(m.get('debt_to_assets'))}",
        f"Credit trend: net debt/EBITDA {_fmt_ratio(m.get('net_debt_to_ebitda_calc'))} "
        f"(prior {_fmt_ratio(m.get('net_debt_to_ebitda_prior'))}, change {_fmt_opt(m.get('net_debt_to_ebitda_change'), 2)}); "
        f"interest coverage {_fmt_ratio(m.get('interest_coverage_calc'))} "
        f"(prior {_fmt_ratio(m.get('interest_coverage_prior'))}, change {_fmt_opt(m.get('interest_coverage_change'), 2)})",
        f"Direction points {points} from {seen} available year-over-year inputs",
    ]
    answers.append(_answer(
        "a9_balance_sheet_direction",
        "Is the balance sheet getting stronger or weaker?",
        f"Balance-sheet direction is {bs_dir} ({points:+d} points across {seen} YoY inputs).",
        bs_dir, "medium" if seen >= 2 else "low", ev_a9,
        ["Direction uses annual 10-K comparisons from cached companyfacts; share buybacks can depress equity "
         "without changing operating risk."],
    ))

    # ---- A10: dilution / buybacks ----------------------------------------
    share_chg = m.get("share_change_yoy")
    if share_chg is None:
        dil_label, dil_verdict = "insufficient", "Share-count change is not available."
    elif share_chg <= -0.01:
        dil_label, dil_verdict = "returning_capital", f"Share count shrank {abs(share_chg) * 100:.1f}% YoY -- net buyback."
    elif share_chg >= 0.015:
        dil_label, dil_verdict = "diluting", f"Share count grew {share_chg * 100:.1f}% YoY -- diluting shareholders."
    else:
        dil_label, dil_verdict = "neutral", f"Share count changed {share_chg * 100:.2f}% YoY -- broadly stable."
    ev_a10 = [
        f"Diluted share count YoY {_fmt_pct(share_chg, 2)}"
        + (f"; 3y change {_fmt_pct(m.get('share_change_3y'), 2)}" if m.get("share_change_3y") is not None else "")
        + f"; share CAGR 3y {_fmt_pct(m.get('shares_cagr_3y'), 2)}, 5y {_fmt_pct(m.get('shares_cagr_5y'), 2)}"
        + (f" (split-neutralized for {', '.join(m['detected_split_dates'])})" if m.get("detected_split_dates") else ""),
        f"Dividends paid {_fmt_money(m.get('dividends_paid'))} (YoY {_fmt_pct(m.get('dividends_paid_yoy'))})",
        f"Stock-based compensation {_fmt_money(m.get('sbc'))} = {_fmt_pct(m.get('sbc_to_revenue'))} of revenue; "
        f"buybacks {_fmt_money(m.get('buybacks'))} vs FCF {_fmt_money(m.get('fcf'))} "
        f"(buyback/FCF {_fmt_ratio(m.get('buyback_to_fcf'))}, buybacks/SBC {_fmt_ratio(m.get('buybacks_vs_sbc'))}); "
        f"share issuance proceeds {_fmt_money(m.get('share_issuance_proceeds'))}",
    ]
    if share_chg is not None and share_chg > 0 and (m.get("sbc_to_revenue") or 0) > 0.02:
        dil_verdict += f" SBC is also meaningful at {_fmt_pct(m.get('sbc_to_revenue'))} of revenue."
    answers.append(_answer(
        "a10_dilution_sbc",
        "Is shareholder dilution / stock-based compensation a problem?",
        dil_verdict, dil_label, "medium" if share_chg is not None else "low", ev_a10,
        ["SBC and buyback dollars are extracted from XBRL companyfacts when tagged; issuance is measured by cash "
         "proceeds, not share count, and net share-count change remains the primary dilution proxy."],
    ))

    # ---- A11: refinancing wall -------------------------------------------
    due_1y, due_2y = m.get("debt_due_1y"), m.get("debt_due_2y")
    due_24m = m.get("debt_due_24m")
    due_2_5, after_5 = m.get("debt_due_2_5y"), m.get("debt_after_5y")
    cash = _num(m.get("cash"))
    fcf = _num(m.get("fcf"))
    ocf = _num(m.get("ocf"))
    debt = _num(m.get("total_debt"))
    coverage_1y = None
    if due_1y is not None and due_1y > 0 and cash is not None:
        coverage_1y = (cash + max(fcf or 0.0, 0.0)) / due_1y
    debt_to_ocf = _safe_div(debt, ocf) if ocf and ocf > 0 else None
    if coverage_1y is not None:
        if coverage_1y >= 1.5:
            refi_label, refi_verdict = "low", f"Next-12m maturities {_fmt_money(due_1y)} covered {coverage_1y:.2f}x by cash + FCF."
        elif coverage_1y >= 0.75:
            refi_label, refi_verdict = "moderate", f"Next-12m maturities {_fmt_money(due_1y)} only {coverage_1y:.2f}x covered by cash + FCF."
        else:
            refi_label, refi_verdict = "high", f"Next-12m maturities {_fmt_money(due_1y)} are {coverage_1y:.2f}x covered by cash + FCF."
    elif debt_to_ocf is not None:
        if debt_to_ocf <= 2:
            refi_label, refi_verdict = "low", f"Total debt equals {debt_to_ocf:.1f} years of OCF."
        elif debt_to_ocf <= 4:
            refi_label, refi_verdict = "moderate", f"Total debt equals {debt_to_ocf:.1f} years of OCF."
        else:
            refi_label, refi_verdict = "high", f"Total debt equals {debt_to_ocf:.1f} years of OCF."
    else:
        refi_label, refi_verdict = "insufficient", "Debt or cash-flow data unavailable for a refinancing check."
    ev_a11 = [
        f"Debt maturity ladder (XBRL tags): next 12m {_fmt_money(due_1y)}, year 2 {_fmt_money(due_2y)}, "
        f"next 24m {_fmt_money(due_24m)}, years 2-5 {_fmt_money(due_2_5)}, "
        f"after year 5 {_fmt_money(after_5)}",
        f"Liquidity: cash {_fmt_money(cash)} + FCF {_fmt_money(fcf)} vs 12m maturities {_fmt_money(due_1y)}; "
        f"total debt/OCF {_fmt_ratio(debt_to_ocf)}; interest coverage "
        f"{_fmt_ratio(distress.get('interest_coverage') or m.get('interest_coverage_calc'))} "
        f"(prior {_fmt_ratio(m.get('interest_coverage_prior'))}, change {_fmt_opt(m.get('interest_coverage_change'), 2)}); "
        f"net debt/EBITDA {_fmt_ratio(m.get('net_debt_to_ebitda_calc'))} "
        f"(change {_fmt_opt(m.get('net_debt_to_ebitda_change'), 2)})",
        "Fixed/floating debt mix is not a structured XBRL field; only explicit narrative percentage statements are shown below "
        "(often absent from truncated excerpts).",
    ] + _disclosed_evidence(
        disclosed, "fixed_rate_debt_pct", "Fixed-rate debt % disclosure") + _disclosed_evidence(
        disclosed, "variable_rate_debt_pct", "Variable-rate debt % disclosure")
    answers.append(_answer(
        "a11_refinancing_wall",
        "Is there a refinancing wall?",
        refi_verdict, refi_label, "medium" if coverage_1y is not None else "low", ev_a11,
        ["Maturity ladders are only available where the filer tagged them (~226/276 filers). Commercial paper, "
         "revolver capacity, covenant details and a structured fixed/floating debt split are not stored."],
    ))

    return answers


# ---------------------------------------------------------------------------
# Company scorecard orchestration
# ---------------------------------------------------------------------------
def _build_top_flags(m, scores, distress, insider, valuation):
    flags = []
    for w in (distress.get("warning_signals") or [])[:3]:
        flags.append(str(w))
    if m.get("equity") is not None and m["equity"] < 0:
        flags.append("Negative book equity")
    if m.get("fcf") is not None and m["fcf"] < 0:
        flags.append("Negative free cash flow")
    if m.get("payout_fcf") is not None and m["payout_fcf"] > 1.0:
        flags.append(f"Dividend exceeds FCF ({m['payout_fcf'] * 100:.0f}%)")
    if m.get("net_debt_to_ocf") is not None and m["net_debt_to_ocf"] > 5:
        flags.append(f"Net debt {m['net_debt_to_ocf']:.1f}x OCF")
    w180 = ((insider or {}).get("windows") or {}).get("180", {})
    if (w180.get("sales_usd") or 0) > 0 and (w180.get("purchases_usd") or 0) == 0 and (w180.get("distinct_sellers") or 0) >= 2:
        flags.append(f"Insider selling {_fmt_money(w180['sales_usd'])} over 180d with no purchases")
    if m.get("rev_cagr_3y") is not None and m["rev_cagr_3y"] < 0:
        flags.append(f"Revenue declining (3y CAGR {m['rev_cagr_3y'] * 100:.1f}%)")
    if scores.get("concentration_risk_score") is not None and scores["concentration_risk_score"] >= 60:
        flags.append(f"High concentration risk ({scores['concentration_risk_score']:.0f}/100)")
    if scores.get("valuation_score") is not None and scores["valuation_score"] <= 35:
        flags.append("Valuation stretched vs history/sector")
    if scores.get("high_exposures"):
        flags.append("High narrative exposure: " + ", ".join(scores["high_exposures"]))
    deduped = []
    for f in flags:
        if f and f not in deduped:
            deduped.append(f)
    return deduped[:8]


def compute_company_scorecard(cursor, ticker, as_of=None, sector_context=None,
                              benchmarks=None, history=None, market_override=None,
                              insider_override=None, exposures_override=None,
                              snapshot_override=None, annual_rows_override=None,
                              distress_override=None):
    as_of_date = _parse_iso_date(as_of) or date.today()
    universe_row = _universe_row(cursor, ticker) or {}
    annual_rows = (annual_rows_override if annual_rows_override is not None
                   else _annual_rows(cursor, ticker, limit=2))
    cik = _get_cik(cursor, ticker)
    if history is None:
        history = load_annual_history(ticker, cik)
    sector = universe_row.get("sector")
    metrics = build_company_metrics(ticker, annual_rows, history, sector=sector)
    if metrics is None and not universe_row:
        return None
    if metrics is None:
        metrics = {"ticker": ticker, "sector": sector}
    snapshot = snapshot_override if snapshot_override is not None else _snapshot_row(cursor, ticker)
    price = _num(snapshot.get("price"))
    shares = _num(metrics.get("shares_outstanding"))
    market_cap_usd = None
    if price is not None and shares is not None and price > 0 and shares > 0:
        market_cap_usd = price * shares
    elif universe_row.get("market_cap"):
        market_cap_usd = float(universe_row["market_cap"]) * 1e9
    distress = (distress_override if distress_override is not None
                else _get_distress(cursor, ticker, market_cap_usd=market_cap_usd, sector=sector))
    if sector_context is None:
        sector_context = build_sector_context(cursor)
    benchmarks = benchmarks if benchmarks is not None else load_benchmark_series(cursor)
    market = market_override if market_override is not None else compute_market_profile(
        cursor, ticker, benchmarks=benchmarks, as_of=as_of_date)
    insider = insider_override if insider_override is not None else compute_insider_profile(
        cursor, ticker, as_of=as_of_date)

    narrative_filing_date, narrative_form, narrative_texts = read_narrative_texts(cursor, ticker)
    if exposures_override is not None:
        exposures = exposures_override
    else:
        exposures = scan_exposures(narrative_texts) if narrative_texts else {}
    disclosed = extract_disclosed_pct_quotes(narrative_texts) if narrative_texts else {}
    narrative_meta = {
        "filing_date": narrative_filing_date,
        "form_type": narrative_form,
        "sections": [s for s, _ in narrative_texts],
        "section_count": len(narrative_texts),
        "char_count": sum(len(t) for _, t in narrative_texts),
        "truncated_note": "Stored narrative sections are truncated to ~5,001 chars each.",
    }

    closes = _load_close_series(cursor, ticker)
    valuation = compute_valuation(ticker, metrics, history, closes, snapshot, sector_context)
    dividend_profile = dividend_history_profile(cursor, ticker, as_of=as_of_date)

    bs, bs_cov = score_balance_sheet(metrics, distress)
    prof, prof_cov = score_profitability(metrics)
    eq, eq_cov = score_earnings_quality(metrics, distress)
    sol, sol_cov = score_solvency(metrics, distress)
    ins_score, ins_conf = score_insider(insider)
    conc, conc_basis = score_concentration_risk(metrics.get("concentration_risk_score"), exposures)
    exp_score_raw, high_exp, mod_exp, exp_counts = exposure_burden(exposures) if exposures else (None, [], [], {})
    structural = score_structural_flags(metrics)
    dur, dur_cov = score_durability(metrics, prof, eq, bs)
    term, term_cov = score_terminal(dur, metrics, distress, conc, exp_score_raw, structural)
    val_score, val_cov = score_valuation(valuation)

    scores = {
        "solvency_score": sol,
        "durability_score": dur,
        "terminal_resilience_score": term,
        "profitability_score": prof,
        "earnings_quality_score": eq,
        "balance_sheet_score": bs,
        "insider_score": ins_score,
        "insider_confidence": ins_conf,
        "concentration_risk_score": conc,
        "concentration_basis": conc_basis,
        "valuation_score": val_score,
        "exposure_score": exp_score_raw,
        "structural_score": structural,
        "high_exposures": high_exp,
        "moderate_exposures": mod_exp,
        "exposure_counts": exp_counts,
        "solvency_coverage": sol_cov,
        "durability_coverage": dur_cov,
        "terminal_coverage": term_cov,
        "profitability_coverage": prof_cov,
        "earnings_quality_coverage": eq_cov,
        "balance_sheet_coverage": bs_cov,
        "valuation_coverage": val_cov,
    }
    coverages = [c for c in (sol_cov, dur_cov, term_cov, prof_cov, eq_cov, bs_cov, val_cov)
                 if c is not None]
    coverage_pct = round(100.0 * sum(coverages) / len(coverages), 1) if coverages else 0.0
    # Confidence tracks input coverage, then applies transparent reliability
    # discounts for proxies/missing inputs so a fully-covered card does not
    # advertise 100% when exposure answers rest on keywords and price betas.
    adjustments = [
        ("exposure answers rely on narrative keyword counts + trailing price betas "
         "(no segment/geographic revenue stored)", 0.85),
    ]
    if narrative_meta["section_count"]:
        adjustments.append(("stored 10-K narrative truncated to ~5,001 chars/section", 0.95))
    else:
        adjustments.append(("no filing narrative text stored (exposure scan unavailable)", 0.80))
    missing_betas = [k for k in ("beta_spy", "beta_housing", "beta_oil", "beta_defense", "beta_smh", "beta_nvda")
                     if (market or {}).get(k) is None]
    if missing_betas:
        adjustments.append((f"market betas unavailable: {', '.join(missing_betas)}", 0.85))
    confidence_pct, confidence_notes = _apply_confidence_adjustments(coverage_pct, adjustments)

    answers = build_company_answers(
        ticker, metrics, scores, distress, exposures, market, insider,
        dividend_profile, valuation, sector_context, disclosed=disclosed,
    )
    overall_label = overall_label_from_scores(sol, dur, term, distress)
    top_flags = _build_top_flags(metrics, scores, distress, insider, valuation)

    evidence = {
        "metrics": metrics,
        "distress": distress,
        "valuation": valuation,
        "insider": insider,
        "market": market,
        "dividend_history": dividend_profile,
        "sector_context": sector_context.get(sector or "Unknown", {}),
        "narrative": narrative_meta,
        "disclosed_percentages": disclosed,
        "confidence_notes": confidence_notes,
    }
    exposure_bundle = {
        "narrative": narrative_meta,
        "exposures": exposures,
        "market": market,
    }
    return {
        "ticker": ticker,
        "asset_type": universe_row.get("asset_type") or "Stock",
        "as_of_date": as_of_date.isoformat(),
        "overall_label": overall_label,
        "scores": scores,
        "confidence_pct": confidence_pct,
        "answers": answers,
        "exposure": exposure_bundle,
        "evidence": evidence,
        "top_flags": top_flags,
        "model_version": MODEL_VERSION,
    }


# ===========================================================================
# ETFs -- fund metadata, look-through, scoring, answers
# ===========================================================================
_CASH_CATEGORIES = {"STIV", "DE", "DFE", "DBT", "LON", "SIMA"}
_EQUITY_CATEGORIES = {"EC", "EP", "Equity"}
_ASIA_COUNTRIES = {"TW", "HK", "CN", "KR", "IN", "JP", "SG", "MY", "TH", "ID", "PH", "VN", "AU", "NZ"}
_GREATER_CHINA = {"CN", "HK", "TW"}
_HOLDING_SUFFIXES = {
    "inc", "incorporated", "corp", "corporation", "plc", "ltd", "limited",
    "holdings", "holding", "group", "co", "company", "the", "trust", "fund",
    "lp", "llc", "sa", "nv", "ag", "and", "se", "reit", "the",
}
ETF_HOLDING_KEYWORDS = {
    "housing": re.compile(
        r"home|homebuild|construction(?!\s+bank)|lumber|building|mortgage|realty|property|"
        r"reit|timber|cement|roofing|flooring|hvac|lennar|horton|pulte|nvr|"
        r"toll brothers|meritage|kb home|beazer|masco|whirlpool|sherwin|"
        r"owens corning|vulcan|martin marietta|eagle materials|builders firstsource|"
        r"topbuild|mohawk|trane|carrier|johnson controls|weyerhaeuser|potlatch|"
        r"rayonier|armstrong|fortune brands|stanley black", re.I),
    "oil_energy": re.compile(
        r"energy|oil|gas|petroleum|refin|drilling|exploration|chevron|"
        r"conocophillips|exxon|valero|marathon|occidental|phillips 66|"
        r"halliburton|schlumberger|slb|devon|eog|kinder|williams|oneok|"
        r"diamondback|apa |hess|baker hughes", re.I),
    "defense": re.compile(
        r"defense|defence|aerospace|lockheed|raytheon|northrop|general dynamics|"
        r"l3harris|huntington ingalls|boeing|transdigm|howmet|textron|leidos", re.I),
    "ai_semis": re.compile(
        r"semiconductor|nvidia|advanced micro|broadcom|micron|intel|tsmc|"
        r"taiwan semiconductor|apple|microsoft|alphabet|meta platforms|amazon|"
        r"oracle|asml|applied materials|lam research|qualcomm|texas instruments|"
        r"arm holdings|kla|marvell|analog devices|microchip|onsemi|skyworks|"
        r"qorvo|western digital|seagate|dell|hewlett|super micro|vertiv|arista|"
        r"corning|jabil|flex", re.I),
}


def _fmt_pct_num(value, digits=1):
    """Format a number that is already in percentage points (12.3 -> 12.3%)."""
    v = _num(value)
    if v is None:
        return "n/a"
    return f"{v:.{digits}f}%"


def _normalize_company_name(name):
    text = str(name or "").lower().replace("&", " and ")
    text = re.sub(r"[^a-z0-9 ]+", " ", text)
    tokens = [t for t in text.split() if t]
    changed = True
    while changed and tokens:
        changed = False
        if tokens[0] == "the":
            tokens.pop(0)
            changed = True
        if tokens and tokens[-1] in _HOLDING_SUFFIXES:
            tokens.pop()
            changed = True
    # strip trailing "Class A/B/C"
    if len(tokens) >= 2 and tokens[-2] == "class" and tokens[-1] in ("a", "b", "c"):
        tokens = tokens[:-2]
    return " ".join(tokens)


def _universe_company_index(cursor):
    try:
        rows = cursor.execute(
            "SELECT ticker, name, sector, industry FROM universe WHERE asset_type = 'Stock'"
        ).fetchall()
    except sqlite3.OperationalError:
        rows = []
    index = {}
    candidates = []
    meta = {}
    for ticker, name, sector, industry in rows:
        norm = _normalize_company_name(name)
        if not norm:
            continue
        if norm not in index:
            index[norm] = ticker
        candidates.append((ticker, norm))
        meta[ticker] = {"name": name, "sector": sector or "", "industry": industry or ""}
    return index, candidates, meta


def _match_holding(name, index, candidates, allow_fuzzy=True):
    norm = _normalize_company_name(name)
    if not norm:
        return None, None, None
    if norm in index:
        return index[norm], "exact", norm
    if not allow_fuzzy:
        return None, None, norm
    if len(norm) >= 6:
        for ticker, uname in candidates:
            if len(uname) >= 6 and (norm in uname or uname in norm):
                if difflib.SequenceMatcher(None, norm, uname).ratio() >= 0.78:
                    return ticker, "containment", norm
    best_ticker, best_ratio = None, 0.0
    for ticker, uname in candidates:
        ratio = difflib.SequenceMatcher(None, norm, uname).ratio()
        if ratio > best_ratio:
            best_ticker, best_ratio = ticker, ratio
    if best_ratio >= 0.90:
        return best_ticker, "fuzzy", norm
    return None, None, norm


def _fetch_yf_info(ticker):
    import yfinance as yf
    try:
        return yf.Ticker(ticker).info or {}
    except Exception:
        return {}


def _fetch_yf_history(symbol, period="5y"):
    import yfinance as yf
    out = {}
    try:
        hist = yf.Ticker(symbol).history(period=period, auto_adjust=True)
    except Exception:
        return out
    if hist is None or getattr(hist, "empty", True):
        return out
    for idx, row in hist.iterrows():
        try:
            d = idx.strftime("%Y-%m-%d") if hasattr(idx, "strftime") else str(idx)[:10]
            close = row.get("Close")
            c = float(close)
            if c > 0 and math.isfinite(c):
                out[d] = c
        except Exception:
            continue
    return out


def refresh_benchmark_prices(cursor, symbols=BENCHMARK_SYMBOLS, period="5y", fetcher=None):
    """Fetch benchmark closes into ``scorecard_benchmarks`` (idempotent).

    ``fetcher(symbol, period) -> {date: close}`` may be supplied by tests.
    """
    fetcher = fetcher or _fetch_yf_history
    counts = {}
    for symbol in symbols:
        try:
            series = fetcher(symbol, period)
        except Exception as exc:
            warning(f"scorecard: benchmark refresh failed for {symbol}: {exc}")
            counts[symbol] = 0
            continue
        if not series:
            counts[symbol] = 0
            continue
        rows = []
        for d, c in sorted(series.items()):
            val = _num(c)
            if val is not None and val > 0:
                rows.append((symbol, str(d)[:10], val, "yfinance"))
        if rows:
            cursor.executemany(
                """
                INSERT INTO scorecard_benchmarks (benchmark, trade_date, close_price, source)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(benchmark, trade_date) DO UPDATE SET
                    close_price = excluded.close_price,
                    source = excluded.source
                """,
                rows,
            )
        counts[symbol] = len(rows)
    return counts


def load_etf_fund_meta(cursor, ticker):
    try:
        row = cursor.execute(
            """SELECT ticker, fund_name, fund_family, category, expense_ratio_pct,
                      total_assets_usd, dividend_yield_pct, inception_date,
                      beta_3y, nav_price, source, updated_at
               FROM etf_fund_meta WHERE ticker = ?""",
            (ticker,),
        ).fetchone()
    except sqlite3.OperationalError:
        row = None
    if not row:
        return {}
    keys = ["ticker", "fund_name", "fund_family", "category", "expense_ratio_pct",
            "total_assets_usd", "dividend_yield_pct", "inception_date", "beta_3y",
            "nav_price", "source", "updated_at"]
    return dict(zip(keys, row))


def _parse_yf_fund_info(ticker, info):
    info = info or {}

    def _first(*keys):
        for k in keys:
            val = info.get(k)
            if val is not None and val != "":
                return val
        return None

    expense = _num(_first("netExpenseRatio", "annualReportExpenseRatio"))
    dividend_yield = _num(_first("dividendYield", "trailingAnnualDividendYield"))
    if dividend_yield is None:
        y = _num(info.get("yield"))
        if y is not None:
            dividend_yield = y * 100.0 if abs(y) < 0.5 else y
    inception_epoch = _num(info.get("fundInceptionDate"))
    inception_date = None
    if inception_epoch and inception_epoch > 0:
        try:
            inception_date = datetime.fromtimestamp(
                inception_epoch, tz=timezone.utc
            ).date().isoformat()
        except (OverflowError, OSError, ValueError):
            inception_date = None
    return {
        "ticker": ticker,
        "fund_name": _first("longName", "shortName"),
        "fund_family": _first("fundFamily"),
        "category": _first("category"),
        "expense_ratio_pct": expense,
        "total_assets_usd": _num(_first("totalAssets", "netAssets")),
        "dividend_yield_pct": dividend_yield,
        "inception_date": inception_date,
        "beta_3y": _num(_first("beta3Year", "beta")),
        "nav_price": _num(info.get("navPrice")),
    }


def refresh_etf_fund_meta(cursor, tickers=None, fetcher=None):
    """Fetch ETF fund metadata via yfinance into ``etf_fund_meta``."""
    tickers = tickers or list(WATCHLIST_TICKERS)
    fetcher = fetcher or _fetch_yf_info
    stored = 0
    for ticker in tickers:
        try:
            info = fetcher(ticker)
        except Exception as exc:
            warning(f"scorecard: fund-meta refresh failed for {ticker}: {exc}")
            continue
        parsed = _parse_yf_fund_info(ticker, info)
        if not parsed.get("fund_name") and not parsed.get("total_assets_usd"):
            continue
        cursor.execute(
            """INSERT INTO etf_fund_meta (
                   ticker, fund_name, fund_family, category, expense_ratio_pct,
                   total_assets_usd, dividend_yield_pct, inception_date,
                   beta_3y, nav_price, source, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'yfinance', datetime('now'))
               ON CONFLICT(ticker) DO UPDATE SET
                   fund_name = excluded.fund_name,
                   fund_family = excluded.fund_family,
                   category = excluded.category,
                   expense_ratio_pct = excluded.expense_ratio_pct,
                   total_assets_usd = excluded.total_assets_usd,
                   dividend_yield_pct = excluded.dividend_yield_pct,
                   inception_date = excluded.inception_date,
                   beta_3y = excluded.beta_3y,
                   nav_price = excluded.nav_price,
                   source = excluded.source,
                   updated_at = datetime('now')""",
            (
                ticker, parsed["fund_name"], parsed["fund_family"], parsed["category"],
                parsed["expense_ratio_pct"], parsed["total_assets_usd"],
                parsed["dividend_yield_pct"], parsed["inception_date"],
                parsed["beta_3y"], parsed["nav_price"],
            ),
        )
        stored += 1
    return stored


def _etf_reference_equity_weights(cursor, ref_ticker):
    try:
        row = cursor.execute(
            "SELECT MAX(filing_date) FROM etf_holdings WHERE ticker = ?", (ref_ticker,)
        ).fetchone()
    except sqlite3.OperationalError:
        row = None
    filing_date = row[0] if row else None
    if not filing_date:
        return None, {}
    try:
        rows = cursor.execute(
            """SELECT holding_name, weight_pct, asset_category FROM etf_holdings
               WHERE ticker = ? AND filing_date = ?""",
            (ref_ticker, filing_date),
        ).fetchall()
    except sqlite3.OperationalError:
        rows = []
    weights = {}
    total = 0.0
    for name, weight, category in rows:
        if str(category or "").strip() not in _EQUITY_CATEGORIES:
            continue
        w = _num(weight) or 0.0
        if w <= 0:
            continue
        norm = _normalize_company_name(name)
        if not norm:
            continue
        weights[norm] = weights.get(norm, 0.0) + w
        total += w
    if total <= 0:
        return filing_date, {}
    return filing_date, {k: v / total * 100.0 for k, v in weights.items()}


def compute_etf_lookthrough(cursor, ticker):
    """Latest N-PORT holdings look-through with name matching + exposures."""
    try:
        row = cursor.execute(
            "SELECT MAX(filing_date) FROM etf_holdings WHERE ticker = ?", (ticker,)
        ).fetchone()
    except sqlite3.OperationalError:
        row = None
    filing_date = row[0] if row else None
    if not filing_date:
        return {"available": False, "reason": "no etf_holdings rows"}
    try:
        rows = cursor.execute(
            """SELECT holding_name, weight_pct, asset_category, country
               FROM etf_holdings WHERE ticker = ? AND filing_date = ?""",
            (ticker, filing_date),
        ).fetchall()
    except sqlite3.OperationalError:
        rows = []
    if not rows:
        return {"available": False, "filing_date": filing_date}

    index, candidates, company_meta = _universe_company_index(cursor)
    total_weight = 0.0
    equity_total = 0.0
    cash_weight = 0.0
    derivative_weight = 0.0
    issuers = {}
    for name, weight, category, country in rows:
        w = _num(weight) or 0.0
        if w <= 0:
            continue
        cat = str(category or "").strip()
        total_weight += w
        if cat in _CASH_CATEGORIES:
            cash_weight += w
            if cat not in ("STIV",):
                derivative_weight += w
        if cat not in _EQUITY_CATEGORIES:
            continue
        equity_total += w
        norm = _normalize_company_name(name)
        if not norm:
            continue
        issuer = issuers.get(norm)
        if issuer is None:
            issuer = {"name": str(name).strip(), "norm": norm, "weight": 0.0,
                      "country": (country or "").strip() or "Unknown",
                      "category": cat}
            issuers[norm] = issuer
        issuer["weight"] += w
        if issuer["country"] == "Unknown" and country:
            issuer["country"] = str(country).strip()

    ranked = sorted(issuers.values(), key=lambda x: x["weight"], reverse=True)
    for i, issuer in enumerate(ranked):
        match_ticker, method, _ = _match_holding(
            issuer["name"], index, candidates, allow_fuzzy=(i < 60)
        )
        issuer["matched_ticker"] = match_ticker
        issuer["match_method"] = method
        issuer["sector"] = (company_meta.get(match_ticker) or {}).get("sector", "")
        issuer["industry"] = (company_meta.get(match_ticker) or {}).get("industry", "")
        issuer["matched_name"] = (company_meta.get(match_ticker) or {}).get("name")
        issuer["share_pct"] = round(issuer["weight"] / equity_total * 100.0, 3) if equity_total else None

    top_holdings = []
    for issuer in ranked[:25]:
        top_holdings.append({
            "holding_name": issuer["name"],
            "weight_pct": round(issuer["weight"], 3),
            "share_of_equity_pct": issuer["share_pct"],
            "country": issuer["country"],
            "matched_ticker": issuer["matched_ticker"],
            "matched_name": issuer["matched_name"],
            "match_method": issuer["match_method"],
            "sector": issuer["sector"],
        })

    def _shares(key_fn):
        agg = {}
        for issuer in ranked:
            key = key_fn(issuer) or "Unknown"
            agg[key] = agg.get(key, 0.0) + issuer["weight"]
        return {
            k: round(v / equity_total * 100.0, 2)
            for k, v in sorted(agg.items(), key=lambda kv: kv[1], reverse=True)
        } if equity_total else {}

    country_weights = _shares(lambda x: x["country"])
    sector_weights = _shares(lambda x: x["sector"] or "Unmatched")

    keyword_weights = {}
    for key, pattern in ETF_HOLDING_KEYWORDS.items():
        w = sum(x["weight"] for x in ranked if pattern.search(x["norm"]))
        keyword_weights[key] = round(w / equity_total * 100.0, 2) if equity_total else None

    matched_issuers = [x for x in ranked if x["matched_ticker"]]
    matched_weight = sum(x["weight"] for x in matched_issuers)
    top10_share = round(sum(x["weight"] for x in ranked[:10]) / equity_total * 100.0, 2) if equity_total else None
    top25_share = round(sum(x["weight"] for x in ranked[:25]) / equity_total * 100.0, 2) if equity_total else None
    max_share = ranked[0]["share_pct"] if ranked else None

    # Holdings overlap vs broad reference funds (SPY / QQQ). Overlap is the
    # share of this fund's equity weight also held by the reference fund:
    # sum(min(weight_this, weight_ref)) over common normalized issuer names.
    overlap = {}
    ref_dates = {}
    if equity_total > 0:
        for ref in ("SPY", "QQQ"):
            if ref == ticker:
                continue
            ref_date, ref_weights = _etf_reference_equity_weights(cursor, ref)
            if not ref_weights:
                continue
            common = sum(
                min(issuer["share_pct"] or 0.0, ref_weights.get(issuer["norm"], 0.0))
                for issuer in ranked if issuer["norm"] in ref_weights
            )
            overlap[ref] = round(common, 2)
            ref_dates[ref] = ref_date

    return {
        "available": True,
        "filing_date": filing_date,
        "n_rows": len(rows),
        "n_equity_issuers": len(ranked),
        "total_reported_weight_pct": round(total_weight, 2),
        "equity_weight_pct": round(equity_total / total_weight * 100.0, 2) if total_weight else None,
        "cash_weight_pct": round(cash_weight / total_weight * 100.0, 2) if total_weight else None,
        "derivative_weight_pct": round(derivative_weight / total_weight * 100.0, 2) if total_weight else None,
        "max_holding_share_pct": max_share,
        "top10_weight_pct": top10_share,
        "top25_weight_pct": top25_share,
        "matched_issuer_count": len(matched_issuers),
        "matched_weight_pct": round(matched_weight / equity_total * 100.0, 2) if equity_total else None,
        "top_holdings": top_holdings,
        "country_weights_pct": dict(list(country_weights.items())[:15]),
        "top_country": next(iter(country_weights), None),
        "top_country_weight_pct": next(iter(country_weights.values()), None),
        "sector_weights_pct": dict(list(sector_weights.items())[:15]),
        "keyword_weights_pct": keyword_weights,
        "greater_china_weight_pct": round(sum(v for k, v in country_weights.items() if k in _GREATER_CHINA), 2) if country_weights else None,
        "asia_weight_pct": round(sum(v for k, v in country_weights.items() if k in _ASIA_COUNTRIES), 2) if country_weights else None,
        "matched_holdings": [
            {"holding_name": x["name"], "matched_ticker": x["matched_ticker"],
             "matched_name": x["matched_name"], "match_method": x["match_method"],
             "share_of_equity_pct": x["share_pct"]}
            for x in matched_issuers[:20]
        ],
        "holdings_overlap_pct": overlap,
        "holdings_overlap_reference_dates": ref_dates,
    }


def _etf_reports(cursor, ticker):
    try:
        rows = cursor.execute(
            """SELECT filing_date, period_end_date, net_assets, nav_per_share, cash_percentage
               FROM sec_etf_reports
               WHERE ticker = ? AND net_assets IS NOT NULL AND net_assets > 0
               ORDER BY filing_date DESC LIMIT 2""",
            (ticker,),
        ).fetchall()
    except sqlite3.OperationalError:
        rows = []
    keys = ["filing_date", "period_end_date", "net_assets", "nav_per_share", "cash_percentage"]
    latest = dict(zip(keys, rows[0])) if rows else {}
    prior = dict(zip(keys, rows[1])) if len(rows) > 1 else {}
    return latest, prior


def _etf_aum_usd(meta, report):
    v = _num((meta or {}).get("total_assets_usd"))
    if v and v > 0:
        return v
    v = _num((report or {}).get("net_assets"))
    if v and v > 0:
        return v
    return None


def _etf_age_years(meta, as_of_date):
    inc = (meta or {}).get("inception_date")
    d = _parse_iso_date(inc)
    if d is None:
        return None
    return round((as_of_date - d).days / 365.25, 1)


def _etf_leveraged(meta):
    meta = meta or {}
    cat = str(meta.get("category") or "").lower()
    name = str(meta.get("fund_name") or "").lower()
    if any(w in cat for w in ("leveraged", "inverse", "trading--")):
        return True
    if re.search(r"\b[23]x\b|daily\s+\w*\s*bull|daily\s+\w*\s*bear|ultra(short|pro)?", name):
        return True
    beta3 = _num(meta.get("beta_3y"))
    return bool(beta3 is not None and beta3 >= 2.0)


def _series_return_pct(closes, end_date, days):
    if not closes or end_date is None:
        return None
    end_iso = end_date.isoformat() if isinstance(end_date, date) else str(end_date)[:10]
    dates = sorted(d for d in closes if d <= end_iso)
    if not dates:
        return None
    end_d = dates[-1]
    cutoff = (date.fromisoformat(end_d) - timedelta(days=days)).isoformat()
    prior = [d for d in dates if d <= cutoff]
    if not prior:
        return None
    start = prior[-1]
    if closes[start] <= 0:
        return None
    return round((closes[end_d] / closes[start] - 1.0) * 100.0, 2)


def _etf_relative_return_score(fund_ret_pct, bench_ret_pct, band):
    f, b = _num(fund_ret_pct), _num(bench_ret_pct)
    if f is None or b is None:
        return None
    diff = f - b
    if diff >= band:
        return 90.0
    if diff >= 0:
        return 75.0
    if diff >= -band:
        return 55.0
    if diff >= -2 * band:
        return 40.0
    return 25.0


def score_etf_solvency(meta, lookthrough, report, age_years):
    meta = meta or {}
    aum = _etf_aum_usd(meta, report)
    parts = [
        (_desc(aum / 1e9 if aum else None, [(50, 95), (10, 85), (2, 70), (0.5, 50), (0, 25)]), 0.35),
        (_desc(age_years, [(20, 95), (10, 85), (5, 70), (3, 55), (0, 35)]), 0.25),
        (_asc(meta.get("expense_ratio_pct"),
              [(0.10, 95), (0.20, 85), (0.35, 70), (0.60, 50), (1.0, 35), (1e9, 15)]), 0.25),
        (_desc(lookthrough.get("n_equity_issuers"),
               [(500, 90), (100, 80), (30, 65), (10, 45), (0, 25)]), 0.15),
    ]
    return _weighted(parts)


def score_etf_durability(meta, lookthrough, market, dividend_profile, spy_returns, age_years, report=None):
    meta = meta or {}
    report = report or {}
    aum = _etf_aum_usd(meta, report)
    parts = [
        (_asc(meta.get("expense_ratio_pct"),
              [(0.10, 95), (0.20, 85), (0.35, 70), (0.60, 50), (1.0, 35), (1e9, 15)]), 0.28),
        (_desc(age_years, [(20, 95), (10, 85), (5, 70), (3, 55), (0, 35)]), 0.16),
        (_desc(aum / 1e9 if aum else None,
               [(50, 95), (10, 85), (2, 70), (0.5, 50), (0, 25)]), 0.14),
        (_etf_relative_return_score((market or {}).get("return_1y_pct"),
                                    (spy_returns or {}).get("1y"), 0.05), 0.14),
        (_etf_relative_return_score((market or {}).get("return_3y_pct"),
                                    (spy_returns or {}).get("3y"), 0.15), 0.14),
        ((_desc((dividend_profile or {}).get("trailing_4_change_pct"),
                [(5, 90), (0, 75), (-5, 60), (-15, 45), (-1e9, 30)])
          if ((dividend_profile or {}).get("available")
                and (dividend_profile or {}).get("trailing_4_change_pct") is not None) else None), 0.14),
    ]
    return _weighted(parts)


def score_etf_profitability(meta, market, spy_returns, ttm_yield_pct):
    meta = meta or {}
    parts = [
        (_etf_relative_return_score((market or {}).get("return_1y_pct"),
                                    (spy_returns or {}).get("1y"), 0.05), 0.25),
        (_etf_relative_return_score((market or {}).get("return_3y_pct"),
                                    (spy_returns or {}).get("3y"), 0.15), 0.25),
        (_desc(ttm_yield_pct, [(4.0, 90), (2.5, 80), (1.5, 70), (0.5, 55), (0.0, 40)]), 0.20),
        (_asc(meta.get("expense_ratio_pct"),
              [(0.10, 95), (0.20, 85), (0.35, 70), (0.60, 50), (1.0, 35), (1e9, 15)]), 0.30),
    ]
    return _weighted(parts)


def score_etf_concentration(lookthrough):
    if not (lookthrough or {}).get("available"):
        return None, "holdings look-through unavailable"
    parts = [
        (_desc(lookthrough.get("max_holding_share_pct"),
               [(10, 90), (5, 70), (3, 55), (1.5, 40), (0, 20)]), 0.35),
        (_desc(lookthrough.get("top10_weight_pct"),
               [(70, 90), (50, 75), (35, 60), (20, 45), (10, 30), (0, 15)]), 0.35),
        (_desc(lookthrough.get("top_country_weight_pct"),
               [(80, 85), (60, 70), (45, 55), (30, 40), (0, 25)]), 0.30),
    ]
    return _weighted(parts)[0], "holdings look-through (latest N-PORT)"


def score_etf_terminal(lookthrough, market, meta, age_years, concentration_score):
    diversification = (100.0 - concentration_score) if concentration_score is not None else None
    leveraged = _etf_leveraged(meta)
    vol = (market or {}).get("realized_vol_1y_pct")
    dd5 = (market or {}).get("max_drawdown_5y_pct")
    structural = 10.0 if leveraged else _asc(vol, [(15, 90), (20, 75), (28, 55), (40, 30), (1e9, 15)])
    dd_score = _asc(abs(dd5) if dd5 is not None else None,
                    [(12, 90), (20, 75), (30, 55), (45, 35), (1e9, 15)])
    age_score = _desc(age_years, [(20, 95), (10, 85), (5, 70), (0, 40)])
    cost_score = _asc(((meta or {}).get("expense_ratio_pct")),
                      [(0.10, 95), (0.20, 85), (0.35, 70), (0.60, 50), (1.0, 35), (1e9, 15)])
    score, coverage = _weighted([
        (diversification, 0.28),
        (structural, 0.22),
        (dd_score, 0.20),
        (cost_score, 0.15),
        (age_score, 0.15),
    ])
    if score is not None and leveraged:
        score = round(_clamp(min(score - 25.0, 35.0), 5.0, 100.0), 1)
    return score, coverage


def score_etf_valuation(closes, as_of_date):
    if not closes:
        return None, 0.0, {}
    dates = sorted(d for d in closes if d <= as_of_date.isoformat())
    if len(dates) < 60:
        return None, 0.0, {}
    cutoff = (as_of_date - timedelta(days=365 * 5 + 30)).isoformat()
    window_dates = [d for d in dates if d >= cutoff]
    if len(window_dates) < 60:
        return None, 0.0, {}
    window = [closes[d] for d in window_dates]
    current = closes[dates[-1]]
    below = sum(1 for v in window if v <= current)
    percentile = round(below / len(window) * 100.0, 1)
    sma200 = None
    if len(dates) >= 200:
        sma200 = sum(closes[d] for d in dates[-200:]) / 200.0
    premium = round((current / sma200 - 1.0) * 100.0, 2) if sma200 and sma200 > 0 else None
    score = round(_clamp(100.0 - percentile), 1)
    ctx = {
        "price_percentile_5y": percentile,
        "sma200_premium_pct": premium,
        "window_observations": len(window),
        "price": round(current, 2),
        "price_as_of": dates[-1],
    }
    return score, 1.0, ctx


def _etf_overall_label(solvency, durability, terminal):
    return overall_label_from_scores(solvency, durability, terminal)


def _etf_top_flags(meta, lookthrough, market, scores, ttm_yield_pct, val_ctx, spy_returns):
    flags = []
    if _etf_leveraged(meta):
        flags.append("Leveraged/inverse daily-reset product -- structural decay risk")
    conc = scores.get("concentration_risk_score")
    if conc is not None and conc >= 60:
        flags.append(f"Concentrated holdings (concentration risk {conc:.0f}/100)")
    exp = _num((meta or {}).get("expense_ratio_pct"))
    if exp is not None and exp > 0.50:
        flags.append(f"High expense ratio ({exp:.2f}%)")
    dd5 = _num((market or {}).get("max_drawdown_5y_pct"))
    if dd5 is not None and dd5 <= -30:
        flags.append(f"Deep 5y drawdown ({dd5:.1f}%)")
    top_country_w = _num((lookthrough or {}).get("top_country_weight_pct"))
    if top_country_w is not None and top_country_w >= 70:
        flags.append(f"Country concentration: {(lookthrough or {}).get('top_country')} {top_country_w:.0f}%")
    pct = _num((val_ctx or {}).get("price_percentile_5y"))
    if pct is not None and pct >= 75:
        flags.append(f"Price near top of own 5y range ({pct:.0f}th percentile)")
    rel1 = None
    if (market or {}).get("return_1y_pct") is not None and (spy_returns or {}).get("1y") is not None:
        rel1 = market["return_1y_pct"] - spy_returns["1y"]
        if rel1 <= -5:
            flags.append(f"Underperformed SPY over 1y by {abs(rel1):.1f}pp")
    aum = _num((meta or {}).get("total_assets_usd"))
    if aum is not None and aum < 1e9:
        flags.append("Small fund (<$1B AUM)")
    return flags[:8]


def build_etf_answers(ticker, meta, lookthrough, market, scores, dividend_profile,
                      reports, spy_returns, ttm_yield_pct, valuation_ctx):
    answers = []
    meta = meta or {}
    lookthrough = lookthrough or {}
    market = market or {}
    spy_returns = spy_returns or {}
    reports = reports or {}
    latest_report = reports.get("latest") or {}
    prior_report = reports.get("prior") or {}

    sol = scores.get("solvency_score")
    dur = scores.get("durability_score")
    term = scores.get("terminal_resilience_score")
    prof = scores.get("profitability_score")
    conc = scores.get("concentration_risk_score")
    leveraged = _etf_leveraged(meta)
    aum = _etf_aum_usd(meta, latest_report)
    age_years = _etf_age_years(meta, _parse_iso_date(scores.get("as_of_date")) or date.today())
    expense = _num(meta.get("expense_ratio_pct"))
    kw = lookthrough.get("keyword_weights_pct") or {}
    sectors = lookthrough.get("sector_weights_pct") or {}
    equity_holdings = lookthrough.get("n_equity_issuers")
    ret1, ret3 = market.get("return_1y_pct"), market.get("return_3y_pct")
    spy1, spy3 = spy_returns.get("1y"), spy_returns.get("3y")
    dd5, dd1 = market.get("max_drawdown_5y_pct"), market.get("max_drawdown_1y_pct")
    vol1 = market.get("realized_vol_1y_pct")
    beta_spy = market.get("beta_spy")
    beta_smh = market.get("beta_smh")
    beta_nvda = market.get("beta_nvda")
    beta_oil = market.get("beta_oil")
    beta_housing = market.get("beta_housing")
    beta_defense = market.get("beta_defense")
    adv20 = _num(market.get("avg_dollar_volume_20d"))
    adv60 = _num(market.get("avg_dollar_volume_60d"))
    te_spy = _num(market.get("tracking_error_vs_spy_pct"))
    nav_prem = _num(market.get("latest_nav_premium_pct"))
    avg_abs_prem = _num(market.get("avg_abs_premium_60d_pct"))
    overlap = lookthrough.get("holdings_overlap_pct") or {}
    matched_wt = _num(lookthrough.get("matched_weight_pct"))
    look_conf = ("low" if (not lookthrough.get("available")
                           or (matched_wt is not None and matched_wt < 25.0)) else "medium")
    look_caveat = (
        "Look-through sector weights only cover holdings matched to the database universe"
        + (f" ({matched_wt:.1f}% of equity weight)" if matched_wt is not None else "")
        + "; unmatched holdings are keyword-scanned only for housing/energy/defence/AI themes, "
          "not sector-classified."
    )

    # ---- Q1: closure / decay / terminal risk ------------------------------
    overall = _etf_overall_label(sol, dur, term)
    q1_verdict = (
        f"Fund resilience (no single probability): 0-24m closure/liquidity {_score_word(sol)}, "
        f"2-5y decay/cost durability {_score_word(dur)}, 5-10y terminal/holdings resilience "
        f"{_score_word(term)}. ETFs do not go bankrupt like operating companies; the risks "
        f"are sponsor closure, fee/tracking decay, leverage decay and the underlying index's "
        f"drawdowns."
    )
    ev1 = [
        f"Fund: {meta.get('fund_name') or ticker} ({meta.get('fund_family') or 'sponsor n/a'}), "
        f"category {meta.get('category') or 'n/a'}; AUM {_fmt_money(aum)}; age "
        f"{age_years if age_years is not None else 'n/a'}y; expense ratio "
        f"{_fmt_pct_num(expense, 2) if expense is not None else 'n/a'}",
        f"Portfolio: {equity_holdings if equity_holdings is not None else 'n/a'} equity issuers, "
        f"top-10 {_fmt_pct_num(lookthrough.get('top10_weight_pct'))} of equity, "
        f"top country {lookthrough.get('top_country') or 'n/a'} "
        f"{_fmt_pct_num(lookthrough.get('top_country_weight_pct'))}",
        f"Market: beta to SPY {beta_spy if beta_spy is not None else 'n/a'}; 1y return "
        f"{_fmt_pct_num(ret1)} vs SPY {_fmt_pct_num(spy1)}; max drawdown 5y "
        f"{_fmt_pct_num(dd5)}; 1y realized vol {_fmt_pct_num(vol1)}",
        f"Leverage check: {'LEVERAGED/INVERSE daily-reset product -- decay risk is structural' if leveraged else 'not flagged as leveraged/inverse'}",
        f"Liquidity: 20d average dollar volume {_fmt_money(adv20)} (60d {_fmt_money(adv60)}); "
        f"tracking error vs SPY {_fmt_pct_num(te_spy, 2) if te_spy is not None else 'n/a'}; "
        f"NAV premium/discount latest {_fmt_pct_num(nav_prem, 2) if nav_prem is not None else 'n/a'} "
        f"(60d avg abs {_fmt_pct_num(avg_abs_prem, 2) if avg_abs_prem is not None else 'n/a'})",
    ]
    answers.append(_answer(
        "q1_bankruptcy",
        "Could the ETF close, decay badly or fail to survive 5-10 years?",
        q1_verdict, overall, "medium", ev1,
        ["ETF closure is a sponsor decision (small/niche funds), not a bankruptcy process; "
         "fund flows and bid-ask spreads are not stored.",
         "Leveraged/inverse products are flagged from fund metadata (category/name/beta), not from "
         "daily-reset tracking data."],
    ))
    answers.append(_answer(
        "q1a_solvency_0_24m",
        "Could the fund close or become illiquid over 0-24 months?",
        f"Closure/liquidity resilience scored {sol if sol is not None else 'n/a'}/100 "
        f"(AUM {_fmt_money(aum)}, age {age_years if age_years is not None else 'n/a'}y, "
        f"expense {_fmt_pct_num(expense, 2)}).",
        _score_word(sol), "medium",
        [f"AUM {_fmt_money(aum)} (latest N-PORT net assets {_fmt_money(latest_report.get('net_assets'))}); "
         f"fund family {meta.get('fund_family') or 'n/a'}",
         f"Age {age_years if age_years is not None else 'n/a'} years; inception "
         f"{meta.get('inception_date') or 'n/a'}",
         f"Holdings look-through: {equity_holdings if equity_holdings is not None else 'n/a'} equity issuers; "
         f"cash/investment-vehicle weight {_fmt_pct_num(lookthrough.get('cash_weight_pct'))}",
         f"Secondary-market liquidity proxy: 20d average dollar volume {_fmt_money(adv20)} "
         f"(60d {_fmt_money(adv60)}), latest volume {market.get('latest_volume', 'n/a')}",
         f"NAV/price: {market.get('nav_observations', 0)} matched daily observations; latest premium/discount "
         f"{_fmt_pct_num(nav_prem, 2) if nav_prem is not None else 'n/a'} (60d avg abs "
         f"{_fmt_pct_num(avg_abs_prem, 2) if avg_abs_prem is not None else 'n/a'})"],
        ["Secondary-market bid-ask spreads and creation/redemption capacity are not stored; "
         "average dollar volume is the liquidity proxy. AUM and holdings breadth proxy closure resilience."],
    ))
    answers.append(_answer(
        "q1b_durability_2_5y",
        "Will the fund's costs/returns hold up over 2-5 years?",
        f"Durability scored {dur if dur is not None else 'n/a'}/100 from expense ratio, age, AUM, "
        f"1y/3y returns vs SPY and distribution record.",
        _score_word(dur), "medium",
        [f"Expense ratio {_fmt_pct_num(expense, 2) if expense is not None else 'n/a'}; "
         f"1y return {_fmt_pct_num(ret1)} vs SPY {_fmt_pct_num(spy1)}; "
         f"3y return {_fmt_pct_num(ret3)} vs SPY {_fmt_pct_num(spy3)}",
         f"AUM {_fmt_money(aum)}; trailing-4-payment distributions "
         f"{(dividend_profile or {}).get('trailing_4_distributions', 'n/a')}/share "
         f"(vs prior 4: {_fmt_pct_num((dividend_profile or {}).get('trailing_4_change_pct'))} change), "
         f"TTM yield {_fmt_pct_num(ttm_yield_pct)}",
         f"Category {meta.get('category') or 'n/a'}; holdings {equity_holdings if equity_holdings is not None else 'n/a'} issuers",
         f"Tracking vs SPY: annualized daily tracking error {_fmt_pct_num(te_spy, 2) if te_spy is not None else 'n/a'} "
         f"({market.get('tracking_observations', 'n/a')} overlapping days); NAV premium/discount latest "
         f"{_fmt_pct_num(nav_prem, 2) if nav_prem is not None else 'n/a'}; expense ratio {_fmt_pct_num(expense, 2)}"],
        ["Price returns exclude dividends and are trailing, not forecasts; tracking error is versus SPY "
         "(a broad-market proxy, the fund's own index series is not stored), and NAV premium/discount is "
         "available only for funds with official NAV history. ETF distributions vary with ex-dates, so the "
         "last-4-payments comparison is more comparable than calendar-year totals."],
    ))
    answers.append(_answer(
        "q1c_terminal_5_10y",
        "What is the 5-10 year structural / secular risk of the fund?",
        f"Terminal resilience scored {term if term is not None else 'n/a'}/100 "
        f"(concentration risk {conc if conc is not None else 'n/a'}/100; "
        f"{'leveraged product' if leveraged else 'unleveraged'}).",
        _score_word(term), "low",
        [f"Holdings concentration: top holding {_fmt_pct_num(lookthrough.get('max_holding_share_pct'))}, "
         f"top-10 {_fmt_pct_num(lookthrough.get('top10_weight_pct'))}, top country "
         f"{lookthrough.get('top_country') or 'n/a'} {_fmt_pct_num(lookthrough.get('top_country_weight_pct'))}",
         f"Risk profile: 1y vol {_fmt_pct_num(vol1)}; max drawdown 5y {_fmt_pct_num(dd5)}; "
         f"beta SMH {beta_smh if beta_smh is not None else 'n/a'}, SPY {beta_spy if beta_spy is not None else 'n/a'}",
         f"Leverage flag: {leveraged}; derivative/investment-vehicle weight "
         f"{_fmt_pct_num(lookthrough.get('derivative_weight_pct'))}"],
        ["Terminal lens combines look-through concentration, volatility/drawdown and structure; "
         "it cannot anticipate index methodology changes or regulatory shifts."],
    ))

    # ---- Q2: housing exposure --------------------------------------------
    housing_share = kw.get("housing")
    if (beta_housing is not None and beta_housing >= 0.6) or (housing_share is not None and housing_share >= 15):
        h_label = "high"
    elif (beta_housing is not None and beta_housing >= 0.3) or (housing_share is not None and housing_share >= 5):
        h_label = "moderate"
    elif beta_housing is not None or housing_share is not None:
        h_label = "low"
    else:
        h_label = "insufficient"
    housing_names = [h["holding_name"] for h in lookthrough.get("top_holdings", [])
                     if ETF_HOLDING_KEYWORDS["housing"].search(_normalize_company_name(h["holding_name"]))][:4]
    ev_q2 = [
        _beta_evidence(market, "housing", "homebuilders"),
        f"Look-through housing/construction-linked holdings weight: {_fmt_pct_num(housing_share)} of equity"
        + (f" ({', '.join(housing_names)})" if housing_names else ""),
    ]
    if beta_housing is None:
        ev_q2.append("Housing benchmark beta unavailable (ITB/XHB not cached; run --refresh-benchmarks).")
    answers.append(_answer(
        "q2_housing_exposure",
        "How exposed is the ETF to a housing crash?",
        f"Housing sensitivity is {h_label}: beta to homebuilders "
        f"{beta_housing if beta_housing is not None else 'n/a'}, look-through housing weight "
        f"{_fmt_pct_num(housing_share)}.",
        h_label, ("low" if (h_label == "insufficient" or not lookthrough.get("available"))
                  else "medium"), ev_q2,
        ["Look-through housing weight is keyword-based on holding names (home/building/lumber/mortgage/"
         "REIT etc.), not a GICS sub-industry classification; beta is trailing 2y."],
    ))

    # ---- Q3: supply-chain exposure ---------------------------------------
    tech_share = (sectors.get("Technology", 0.0) or 0.0)
    semis_share = kw.get("ai_semis")
    asia_share = lookthrough.get("asia_weight_pct")
    if (semis_share is not None and semis_share >= 15) or (asia_share is not None and asia_share >= 30):
        sc_label = "high"
    elif (semis_share is not None and semis_share >= 5) or (asia_share is not None and asia_share >= 15) or tech_share >= 20:
        sc_label = "moderate"
    elif lookthrough.get("available"):
        sc_label = "low"
    else:
        sc_label = "insufficient"
    ev_q3 = [
        f"Look-through: matched Technology sector weight {_fmt_pct_num(tech_share)}; "
        f"semiconductor/tech supply-chain keyword weight {_fmt_pct_num(semis_share)}; "
        f"Asia weight {_fmt_pct_num(asia_share)}",
        f"Top country {lookthrough.get('top_country') or 'n/a'} {_fmt_pct_num(lookthrough.get('top_country_weight_pct'))}; "
        f"Greater China {_fmt_pct_num(lookthrough.get('greater_china_weight_pct'))}; "
        f"matched to universe {lookthrough.get('matched_issuer_count', 'n/a')} issuers "
        f"({_fmt_pct_num(lookthrough.get('matched_weight_pct'))} of equity)",
    ]
    top_tech = [h["holding_name"] for h in lookthrough.get("top_holdings", [])
                if (h.get("sector") == "Technology" or ETF_HOLDING_KEYWORDS["ai_semis"].search(_normalize_company_name(h["holding_name"])))][:4]
    if top_tech:
        ev_q3.append("Top technology/supply-chain holdings: " + ", ".join(top_tech))
    answers.append(_answer(
        "q3_supply_chain_exposure",
        "How exposed is the ETF to supply-chain disruption?",
        f"Supply-chain sensitivity is {sc_label}: technology look-through {_fmt_pct_num(tech_share)}, "
        f"semiconductor/tech chain {_fmt_pct_num(semis_share)}, Asia holdings {_fmt_pct_num(asia_share)}.",
        sc_label, look_conf if sc_label != "insufficient" else "low", ev_q3,
        [look_caveat],
    ))

    # ---- Q4: war / oil exposure ------------------------------------------
    oil_share = kw.get("oil_energy")
    defense_share = kw.get("defense")
    greater_china = lookthrough.get("greater_china_weight_pct")
    max_beta_wo = max([b for b in (beta_oil, beta_defense) if b is not None], default=None)
    if (max_beta_wo is not None and max_beta_wo >= 0.8) or (
            oil_share is not None and oil_share >= 10) or (
            greater_china is not None and greater_china >= 25):
        w_label = "high"
    elif (max_beta_wo is not None and max_beta_wo >= 0.35) or (
            oil_share is not None and oil_share >= 4) or (
            defense_share is not None and defense_share >= 3) or (
            greater_china is not None and greater_china >= 12):
        w_label = "moderate"
    elif (max_beta_wo is not None or lookthrough.get("available")):
        w_label = "low"
    else:
        w_label = "insufficient"
    oil_names = [h["holding_name"] for h in lookthrough.get("top_holdings", [])
                 if ETF_HOLDING_KEYWORDS["oil_energy"].search(_normalize_company_name(h["holding_name"]))][:4]
    ev_q4 = [
        _beta_evidence(market, "oil", "energy"),
        _beta_evidence(market, "defense", "defence"),
        f"Look-through energy/oil weight {_fmt_pct_num(oil_share)}"
        + (f" ({', '.join(oil_names)})" if oil_names else "")
        + f"; defence weight {_fmt_pct_num(defense_share)}; Greater China (CN/HK/TW) "
        f"{_fmt_pct_num(greater_china)}; Asia {_fmt_pct_num(asia_share)}",
    ]
    answers.append(_answer(
        "q4_war_oil_exposure",
        "How exposed is the ETF to war and oil-price shocks?",
        f"War/oil sensitivity is {w_label}: energy beta {beta_oil if beta_oil is not None else 'n/a'}, "
        f"defence beta {beta_defense if beta_defense is not None else 'n/a'}, oil/energy holdings "
        f"{_fmt_pct_num(oil_share)}, Greater China holdings {_fmt_pct_num(greater_china)}.",
        w_label, "medium" if w_label != "insufficient" else "low", ev_q4,
        ["Energy/defence holdings are keyword-matched names; geopolitical exposure of foreign "
         "holdings is proxied by country weight."],
    ))

    # ---- Q5: insider selling -> N/A, fund distribution/turnover signals --
    div_avail = bool((dividend_profile or {}).get("available"))
    dp = dividend_profile or {}
    ev_q5 = [
        "Not applicable: ETFs have no insider Form 4 buying/selling signal (no insiders trading the fund).",
        f"Substitute fund signals: trailing-4-payment distributions "
        f"{dp.get('trailing_4_distributions', dp.get('ttm_distributions', 'n/a'))}/share "
        f"(vs prior 4: {_fmt_pct_num(dp.get('trailing_4_change_pct', dp.get('ttm_change_pct')))}); "
        f"TTM yield {_fmt_pct_num(ttm_yield_pct)}; expense ratio {_fmt_pct_num(expense, 2)}",
        f"Fund attention/scale signals: AUM {_fmt_money(aum)}, {equity_holdings if equity_holdings is not None else 'n/a'} "
        f"equity issuers, matched universe holdings {lookthrough.get('matched_issuer_count', 'n/a')}",
    ]
    answers.append(_answer(
        "q5_insider_selling",
        "Are insiders selling heavily? (ETF substitute)",
        "Not applicable for an ETF; no insider-selling signal exists. Substituted fund signals: "
        f"distributions {'available' if div_avail else 'unavailable'}, expense ratio "
        f"{_fmt_pct_num(expense, 2)}, AUM {_fmt_money(aum)}.",
        "not_applicable", "medium", ev_q5,
        ["Fund flows and turnover rate are not available (expense_ratio and turnover_rate in "
         "sec_etf_reports are stored as 0); distributions and fund size are the proxies."],
    ))

    # ---- Q6: profitability -> fund economics ------------------------------
    if prof is None:
        p_label = "insufficient"
    elif prof >= 65:
        p_label = "high"
    elif prof >= 45:
        p_label = "moderate"
    else:
        p_label = "low"
    p_verdict = {
        "high": "Strong fund economics: competitive returns vs SPY, low cost and/or meaningful yield.",
        "moderate": "Moderate fund economics relative to SPY and its fee level.",
        "low": "Weak fund economics: trailing returns lag SPY and/or costs are high.",
        "insufficient": "Insufficient return/cost data to assess fund economics.",
    }[p_label]
    ev_q6 = [
        f"Returns (price, ex-distributions): 1y {_fmt_pct_num(ret1)} vs SPY {_fmt_pct_num(spy1)}; "
        f"3y {_fmt_pct_num(ret3)} vs SPY {_fmt_pct_num(spy3)}",
        f"Holder yield: TTM distribution yield {_fmt_pct_num(ttm_yield_pct)}; "
        f"yfinance dividend yield {_fmt_pct_num(meta.get('dividend_yield_pct'))}",
        f"Cost: expense ratio {_fmt_pct_num(expense, 2)}; profitability score "
        f"{prof if prof is not None else 'n/a'}/100",
    ]
    answers.append(_answer(
        "q6_profitability",
        "Is the ETF economically attractive / profitable for holders?",
        p_verdict, p_label, "medium" if p_label != "insufficient" else "low", ev_q6,
        ["ETFs have no earnings or margins; this is fund economics (total price return vs SPY, "
         "distribution yield, expense ratio), with price returns excluding dividends."],
    ))

    # ---- A1: stress test --------------------------------------------------
    dd_mag = abs(dd5) if dd5 is not None else None
    if leveraged or (dd_mag is not None and dd_mag >= 35):
        s_label = "vulnerable"
    elif dd_mag is not None and dd_mag >= 20:
        s_label = "strained"
    elif dd_mag is not None:
        s_label = "resilient"
    else:
        s_label = "insufficient"
    s_verdict = (
        f"A stock revenue shock does not map directly to an ETF; the proxy stress test is a large "
        f"market drawdown: max 5y drawdown {_fmt_pct_num(dd5)}, 1y realized vol {_fmt_pct_num(vol1)}, "
        f"SPY beta {beta_spy if beta_spy is not None else 'n/a'}"
        + ("; this is a leveraged product so path decay compounds losses." if leveraged else ".")
    )
    ev_a1 = [
        f"Max drawdown: 5y {_fmt_pct_num(dd5)}, 1y {_fmt_pct_num(dd1)}; 1y vol {_fmt_pct_num(vol1)}; "
        f"beta SPY {beta_spy if beta_spy is not None else 'n/a'}",
        f"Structure: {'leveraged/inverse' if leveraged else 'unleveraged'}; cash/vehicle weight "
        f"{_fmt_pct_num(lookthrough.get('cash_weight_pct'))}; holdings "
        f"{equity_holdings if equity_holdings is not None else 'n/a'} equity issuers",
    ]
    answers.append(_answer(
        "a1_revenue_shock_30",
        "Could it survive a 30% revenue shock? (ETF drawdown-stress proxy)",
        s_verdict, s_label, "low" if s_label != "insufficient" else "low", ev_a1,
        ["No company revenue statement exists for an ETF; this substitutes a trailing drawdown/"
         "volatility stress lens and does not model underlying earnings."],
    ))

    # ---- A2: distribution safety ------------------------------------------
    div_p = dividend_profile or {}
    d_ref = div_p.get("trailing_4_distributions", div_p.get("ttm_distributions"))
    d_chg = div_p.get("trailing_4_change_pct", div_p.get("ttm_change_pct"))
    if not div_p.get("available"):
        d_label, d_verdict = "insufficient", "No distribution history stored for this fund."
    elif (d_ref or 0.0) <= 0:
        d_label, d_verdict = "no_distribution", "No distributions paid in the trailing period."
    else:
        chg = _num(d_chg)
        growth_years = div_p.get("annual_growth_years") or 0
        if growth_years >= 3 and (chg is None or chg >= 0):
            d_label, d_verdict = "safe", f"Distribution well maintained: prior 4 payments grown {_fmt_pct_num(chg)} vs the 4 before, {growth_years} non-decreasing calendar years."
        elif chg is not None and chg >= -5:
            d_label, d_verdict = "covered", f"Distribution broadly stable (last 4 payments {_fmt_pct_num(chg)} vs prior 4); growth streak {growth_years} years."
        elif chg is not None and chg >= -20:
            d_label, d_verdict = "tight", f"Distribution declining (last 4 payments {_fmt_pct_num(chg)} vs prior 4)."
        else:
            d_label, d_verdict = "at_risk", f"Distribution cut sharply (last 4 payments {_fmt_pct_num(chg)} vs prior 4)."
    ev_a2 = [
        f"Trailing 4 payments {div_p.get('trailing_4_distributions', 'n/a')}/share vs prior 4 "
        f"{div_p.get('prior_4_distributions', 'n/a')} (change {_fmt_pct_num(div_p.get('trailing_4_change_pct'))}); "
        f"TTM distributions {div_p.get('ttm_distributions', 'n/a')} (YoY {_fmt_pct_num(div_p.get('ttm_change_pct'))}); "
        f"yield {_fmt_pct_num(ttm_yield_pct)}",
        f"Distribution history: {div_p.get('payments', 'n/a')} payments, "
        f"{div_p.get('annual_growth_years', 'n/a')} non-decreasing calendar years; "
        f"latest payment {div_p.get('latest_amount', 'n/a')}/share",
    ]
    answers.append(_answer(
        "a2_dividend_buyback_safety",
        "Are the fund's distributions safe? (ETF substitute for dividend/buyback safety)",
        d_verdict, d_label, "medium", ev_a2,
        ["ETF distributions come from underlying dividends/interest/capital gains; there is no "
         "company payout ratio. Buybacks are not applicable to open-ended fund shares."],
    ))

    # ---- A3: profit quality -> return/cost efficiency ---------------------
    eff_label = "high" if (prof or 0) >= 65 else ("medium" if (prof or 0) >= 45 else ("low" if prof is not None else "insufficient"))
    answers.append(_answer(
        "a3_profit_quality",
        "Is the fund's return backed by real net-of-fee outperformance? (profit-quality substitute)",
        f"Return efficiency is {eff_label}: 1y relative {(_fmt_pct_num((ret1 - spy1)) if ret1 is not None and spy1 is not None else 'n/a')}, "
        f"3y relative {(_fmt_pct_num((ret3 - spy3)) if ret3 is not None and spy3 is not None else 'n/a')}, "
        f"expense ratio {_fmt_pct_num(expense, 2)}.",
        eff_label, "medium" if prof is not None else "low",
        [f"Relative return: 1y {_fmt_pct_num(ret1)} vs {_fmt_pct_num(spy1)}; "
         f"3y {_fmt_pct_num(ret3)} vs {_fmt_pct_num(spy3)}",
         f"Cost drag: expense ratio {_fmt_pct_num(expense, 2)}; TTM yield {_fmt_pct_num(ttm_yield_pct)}",
         f"Concentration: top-10 holdings {_fmt_pct_num(lookthrough.get('top10_weight_pct'))} of equity"],
        ["No accounting earnings exist for the fund; net-of-fee relative price return vs SPY is "
         "the quality proxy, and price returns exclude distributions."],
    ))

    # ---- A4: gaining / losing vs peers ------------------------------------
    rel1 = (ret1 - spy1) if (ret1 is not None and spy1 is not None) else None
    rel3 = (ret3 - spy3) if (ret3 is not None and spy3 is not None) else None
    if rel1 is None and rel3 is None:
        comp_label = "insufficient"
    elif (rel3 is not None and rel3 >= 5) and (rel1 is None or rel1 >= -2):
        comp_label = "gaining"
    elif (rel3 is not None and rel3 <= -5) or (rel1 is not None and rel1 <= -8):
        comp_label = "losing"
    else:
        comp_label = "stable"
    answers.append(_answer(
        "a4_competitive_position",
        "Is the fund gaining or losing ground versus peers?",
        f"Relative performance is {comp_label} vs SPY: 1y {_fmt_pct_num(rel1)}pp, 3y {_fmt_pct_num(rel3)}pp "
        f"(fund 1y {_fmt_pct_num(ret1)}, 3y {_fmt_pct_num(ret3)}).",
        comp_label, "medium" if comp_label != "insufficient" else "low",
        [f"1y fund {_fmt_pct_num(ret1)} vs SPY {_fmt_pct_num(spy1)}; 3y fund {_fmt_pct_num(ret3)} vs SPY {_fmt_pct_num(spy3)}",
         f"Expense ratio {_fmt_pct_num(expense, 2)}; category {meta.get('category') or 'n/a'}",
         f"Fund age {age_years if age_years is not None else 'n/a'}y; AUM {_fmt_money(aum)}"],
        ["SPY is a broad-market benchmark; category-specific peers and fund flows are not stored, "
         "so 'gaining/losing' means versus the US market, not versus same-category ETFs."],
    ))

    # ---- A5: concentration ------------------------------------------------
    if conc is None:
        c_label = "insufficient"
    elif conc >= 60:
        c_label = "high"
    elif conc >= 35:
        c_label = "moderate"
    else:
        c_label = "low"
    top_names = [f"{h['holding_name']} ({h['share_of_equity_pct']:.1f}%)" for h in lookthrough.get("top_holdings", [])[:5]]
    answers.append(_answer(
        "a5_concentration",
        "Is the fund dangerously concentrated in a few holdings or countries?",
        f"Concentration risk is {c_label} (score {conc if conc is not None else 'n/a'}/100; "
        f"top holding {_fmt_pct_num(lookthrough.get('max_holding_share_pct'))}, top-10 "
        f"{_fmt_pct_num(lookthrough.get('top10_weight_pct'))}, top country "
        f"{lookthrough.get('top_country') or 'n/a'} {_fmt_pct_num(lookthrough.get('top_country_weight_pct'))}).",
        c_label, "medium" if conc is not None else "low",
        [f"Top holdings: {'; '.join(top_names) if top_names else 'n/a'}",
         f"Equity issuers {equity_holdings if equity_holdings is not None else 'n/a'}; top-10 "
         f"{_fmt_pct_num(lookthrough.get('top10_weight_pct'))} of equity; top-25 "
         f"{_fmt_pct_num(lookthrough.get('top25_weight_pct'))}",
         f"Holdings overlap (share of this fund's equity weight also held by reference fund): "
         + (", ".join(f"{k} {v:.1f}%" for k, v in overlap.items()) if overlap else "n/a (reference holdings unavailable)"),
         f"Countries: {lookthrough.get('country_weights_pct') or 'n/a'}; filing {lookthrough.get('filing_date') or 'n/a'}"],
        ["Concentration is share of reported equity weight from the latest N-PORT; cash-like "
         "positions (e.g. STIV) are excluded from the equity denominator. Overlap uses normalized issuer "
         "names against SPY/QQQ holdings and therefore understates overlap where vendors abbreviate names differently."],
    ))

    # ---- A6: AI capex exposure -------------------------------------------
    ai_share = kw.get("ai_semis")
    if ((ai_share is not None and ai_share >= 20) or (beta_smh is not None and beta_smh >= 1.2)
            or (beta_nvda is not None and beta_nvda >= 1.2)):
        ai_label = "high"
    elif ((ai_share is not None and ai_share >= 8) or (beta_smh is not None and beta_smh >= 0.8)
          or (beta_nvda is not None and beta_nvda >= 0.8)):
        ai_label = "moderate"
    elif ai_share is not None or beta_smh is not None or beta_nvda is not None:
        ai_label = "low"
    else:
        ai_label = "insufficient"
    ai_names = [h["holding_name"] for h in lookthrough.get("top_holdings", [])
                if ETF_HOLDING_KEYWORDS["ai_semis"].search(_normalize_company_name(h["holding_name"]))][:5]
    answers.append(_answer(
        "a6_ai_capex_exposure",
        "How exposed is the ETF to the AI / data-centre capex cycle?",
        f"AI-capex sensitivity is {ai_label}: look-through AI/semiconductor/tech weight {_fmt_pct_num(ai_share)}, "
        f"SMH beta {beta_smh if beta_smh is not None else 'n/a'}, NVDA beta "
        f"{beta_nvda if beta_nvda is not None else 'n/a'}.",
        ai_label, "medium" if ai_label != "insufficient" else "low",
        [_beta_evidence(market, "smh", "semiconductors"),
         _beta_evidence(market, "nvda", "NVDA"),
         f"Look-through AI/semis weight {_fmt_pct_num(ai_share)} of equity"
         + (f": {', '.join(ai_names)}" if ai_names else ""),
         f"Technology sector look-through {_fmt_pct_num(tech_share)}; top-10 holdings "
         f"{_fmt_pct_num(lookthrough.get('top10_weight_pct'))}"],
        ["AI exposure is keyword-based on holding names plus trailing SMH/NVDA betas; it does not measure "
         "actual AI revenue share."],
    ))

    # ---- A7: tariff / China ----------------------------------------------
    if greater_china is not None and greater_china >= 25:
        tc_label = "high"
    elif (greater_china is not None and greater_china >= 10) or (asia_share is not None and asia_share >= 15):
        tc_label = "moderate"
    elif lookthrough.get("available"):
        tc_label = "low"
    else:
        tc_label = "insufficient"
    answers.append(_answer(
        "a7_tariff_china_exposure",
        "How exposed is the ETF to tariffs and China / Asia?",
        f"Tariff/China sensitivity is {tc_label}: Greater China (CN/HK/TW) {_fmt_pct_num(greater_china)} "
        f"of equity, all Asia {_fmt_pct_num(asia_share)}.",
        tc_label, "medium" if tc_label != "insufficient" else "low",
        [f"Country weights: {lookthrough.get('country_weights_pct') or 'n/a'}",
         f"Top holding {lookthrough.get('top_holdings', [{}])[0].get('holding_name', 'n/a') if lookthrough.get('top_holdings') else 'n/a'}; "
         f"Greater China {_fmt_pct_num(greater_china)}; Asia {_fmt_pct_num(asia_share)}",
         f"Look-through filing date {lookthrough.get('filing_date') or 'n/a'}"],
        ["Country is the N-PORT holding domicile, not revenue geography; tariff exposure of "
         "US-domiciled multinationals is not captured."],
    ))

    # ---- A8: valuation ----------------------------------------------------
    pct = _num(valuation_ctx.get("price_percentile_5y"))
    if pct is None:
        v_label = "insufficient"
    elif pct <= 30:
        v_label = "cheap"
    elif pct >= 75:
        v_label = "expensive"
    else:
        v_label = "fair"
    answers.append(_answer(
        "a8_valuation",
        "Is the ETF cheap or expensive versus its own history?",
        f"Price is {v_label} relative to its own 5y range: {pct if pct is not None else 'n/a'}th percentile, "
        f"200-DMA premium {_fmt_pct_num(valuation_ctx.get('sma200_premium_pct'))}.",
        v_label, "medium" if pct is not None else "low",
        [f"Price {valuation_ctx.get('price', 'n/a')} on {valuation_ctx.get('price_as_of', 'n/a')}; "
         f"5y price percentile {pct if pct is not None else 'n/a'}; 200-DMA premium "
         f"{_fmt_pct_num(valuation_ctx.get('sma200_premium_pct'))}",
         "ETFs are ignored for fundamental P/E: the daily_snapshot P/E, EV/EBITDA and FCF-yield "
         "placeholders are not used in ETF scoring.",
         f"Valuation score (higher = cheaper vs own history) {scores.get('valuation_score', 'n/a')}/100"],
        ["This is price position within its own 5-year trading range, not an earnings-based "
         "valuation; index composition changes make long-window price history an imperfect anchor."],
    ))

    # ---- A9: fund asset trend / structure --------------------------------
    assets_now = _num(latest_report.get("net_assets")) or aum
    assets_prev = _num(prior_report.get("net_assets"))
    assets_change = None
    if assets_now and assets_prev and assets_prev > 0:
        assets_change = round((assets_now / assets_prev - 1.0) * 100.0, 2)
    if assets_change is None:
        bs_label = "insufficient"
    elif assets_change >= 5:
        bs_label = "strengthening"
    elif assets_change <= -10:
        bs_label = "weakening"
    else:
        bs_label = "stable"
    answers.append(_answer(
        "a9_balance_sheet_direction",
        "Is the fund getting stronger or weaker structurally? (balance-sheet substitute)",
        f"Fund asset base is {bs_label}: latest N-PORT net assets {_fmt_money(assets_now)} vs prior "
        f"{_fmt_money(assets_prev)} ({_fmt_pct_num(assets_change)}), cash weight "
        f"{_fmt_pct_num(lookthrough.get('cash_weight_pct'))}.",
        bs_label, "medium" if assets_change is not None else "low",
        [f"Net assets: latest {_fmt_money(assets_now)} ({latest_report.get('filing_date') or 'n/a'}) vs prior "
         f"{_fmt_money(assets_prev)} ({prior_report.get('filing_date') or 'n/a'})",
         f"Holdings: {equity_holdings if equity_holdings is not None else 'n/a'} equity issuers; cash/vehicle weight "
         f"{_fmt_pct_num(lookthrough.get('cash_weight_pct'))}; derivative weight "
         f"{_fmt_pct_num(lookthrough.get('derivative_weight_pct'))}"],
        ["AUM changes mix investor flows with market performance; the N-PORT series has gaps "
         "(some filings have NULL net assets), so the YoY comparison is between the two latest usable filings."],
    ))

    # ---- A10: dilution / SBC -> not applicable ----------------------------
    answers.append(_answer(
        "a10_dilution_sbc",
        "Is shareholder dilution / stock-based compensation a problem? (ETF substitute)",
        "Not applicable: open-ended ETF creations/redemptions do not dilute existing holders' "
        "economic interest and ETFs pay no stock-based compensation. Tracked substitute: fund "
        f"asset change {_fmt_pct_num(assets_change)} and TTM distribution yield {_fmt_pct_num(ttm_yield_pct)}.",
        "not_applicable", "medium",
        [f"Fund shares are created/redeemed in kind at NAV; no share-based compensation or operating dilution exists",
         f"AUM {_fmt_money(aum)}; latest vs prior N-PORT net assets change {_fmt_pct_num(assets_change)}",
         f"TTM distributions/share {(dividend_profile or {}).get('ttm_distributions', 'n/a')}"],
        ["ETF shares outstanding/creation data is not stored; AUM change is the only scale trend available."],
    ))

    # ---- A11: refinancing wall -> not applicable --------------------------
    deriv_w = _num(lookthrough.get("derivative_weight_pct")) or 0.0
    if leveraged:
        r_label = "high"
    elif deriv_w >= 2.0:
        r_label = "moderate"
    elif lookthrough.get("available") or meta:
        r_label = "low"
    else:
        r_label = "insufficient"
    answers.append(_answer(
        "a11_refinancing_wall",
        "Is there a refinancing wall? (ETF substitute: structural leverage/derivatives)",
        f"Not applicable: ETFs have no corporate debt-refinancing wall. Structural leverage/derivative "
        f"risk is {r_label} (leveraged={leveraged}; derivative/vehicle weight {_fmt_pct_num(deriv_w)}; "
        f"expense ratio {_fmt_pct_num(expense, 2)}).",
        r_label, "medium",
        [f"Leverage/inverse flag: {leveraged}; category {meta.get('category') or 'n/a'}; "
         f"name {meta.get('fund_name') or 'n/a'}",
         f"Holdings asset categories: derivative/vehicle weight {_fmt_pct_num(deriv_w)}, "
         f"cash/vehicle weight {_fmt_pct_num(lookthrough.get('cash_weight_pct'))}",
         f"Cost and risk: expense {_fmt_pct_num(expense, 2)}, 1y vol {_fmt_pct_num(vol1)}, "
         f"max drawdown 5y {_fmt_pct_num(dd5)}"],
        ["ETFs do not borrow at the fund level to refinance; leveraged/inverse funds use derivatives "
         "and daily rebalancing, whose path decay is flagged but not simulated here."],
    ))

    return answers


def compute_etf_scorecard(cursor, ticker, as_of=None, sector_context=None, benchmarks=None,
                          fund_meta=None, lookthrough=None, market_override=None,
                          closes_override=None):
    as_of_date = _parse_iso_date(as_of) or date.today()
    universe_row = _universe_row(cursor, ticker) or {}
    meta = fund_meta if fund_meta is not None else load_etf_fund_meta(cursor, ticker)
    lookthrough = lookthrough if lookthrough is not None else compute_etf_lookthrough(cursor, ticker)
    report, prior_report = _etf_reports(cursor, ticker)
    benchmarks = benchmarks if benchmarks is not None else load_benchmark_series(cursor)
    market = market_override if market_override is not None else compute_market_profile(
        cursor, ticker, benchmarks=benchmarks, as_of=as_of_date)
    if market_override is None and market.get("available"):
        market = {**market, **etf_tracking_profile(cursor, ticker, benchmarks, market, as_of_date)}
    closes = closes_override if closes_override is not None else _load_close_series(cursor, ticker)
    snapshot = _snapshot_row(cursor, ticker)
    price = _num(snapshot.get("price"))
    if (price is None or price <= 0) and closes:
        price = closes[max(closes)]
    price_date = _parse_iso_date(market.get("as_of_price_date"))
    if price_date is None:
        price_date = _parse_iso_date(max(closes)) if closes else None
    if price_date is None:
        price_date = as_of_date

    dividend_profile = dividend_history_profile(cursor, ticker, as_of=as_of_date)
    spy_closes = benchmarks.get("SPY") or {}
    spy_returns = {
        "1y": _series_return_pct(spy_closes, price_date, 365),
        "3y": _series_return_pct(spy_closes, price_date, 1095),
    }
    age_years = _etf_age_years(meta, as_of_date)
    ttm_dist = (dividend_profile or {}).get("ttm_distributions") if (dividend_profile or {}).get("available") else None
    ttm_yield_pct = round(ttm_dist / price * 100.0, 2) if (ttm_dist is not None and price and price > 0) else None
    leveraged = _etf_leveraged(meta)

    sol, sol_cov = score_etf_solvency(meta, lookthrough, report, age_years)
    dur, dur_cov = score_etf_durability(meta, lookthrough, market, dividend_profile, spy_returns, age_years, report)
    prof, prof_cov = score_etf_profitability(meta, market, spy_returns, ttm_yield_pct)
    conc, conc_basis = score_etf_concentration(lookthrough)
    term, term_cov = score_etf_terminal(lookthrough, market, meta, age_years, conc)
    val_score, val_cov, val_ctx = score_etf_valuation(closes, price_date)

    scores = {
        "solvency_score": sol,
        "durability_score": dur,
        "terminal_resilience_score": term,
        "profitability_score": prof,
        "earnings_quality_score": None,
        "balance_sheet_score": None,
        "insider_score": None,
        "concentration_risk_score": conc,
        "concentration_basis": conc_basis,
        "valuation_score": val_score,
        "exposure_score": None,
        "structural_score": None,
        "leveraged": leveraged,
        "high_exposures": [],
        "moderate_exposures": [],
        "exposure_counts": {},
        "solvency_coverage": sol_cov,
        "durability_coverage": dur_cov,
        "terminal_coverage": term_cov,
        "profitability_coverage": prof_cov,
        "balance_sheet_coverage": 0.0,
        "valuation_coverage": val_cov,
        "price_as_of": price_date.isoformat(),
        "as_of_date": as_of_date.isoformat(),
        "age_years": age_years,
        "spy_returns_pct": spy_returns,
        "ttm_yield_pct": ttm_yield_pct,
    }
    coverages = [c for c in (sol_cov, dur_cov, prof_cov, term_cov, val_cov) if c is not None]
    coverage_pct = round(100.0 * sum(coverages) / len(coverages), 1) if coverages else 0.0
    # Look-through is the core ETF input; discount confidence when missing,
    # when sector classification only matches a small slice of equity weight,
    # or when housing/oil/defence/AI weights rely on keyword proxies.
    adjustments = []
    if not lookthrough.get("available"):
        adjustments.append(("no N-PORT holdings look-through", 0.75))
    else:
        adjustments.append(("housing/oil/defence/AI look-through weights are keyword-based on "
                            "holding names; country is domicile, not revenue geography", 0.90))
        matched_pct = _num(lookthrough.get("matched_weight_pct"))
        if matched_pct is not None and matched_pct < 25.0:
            adjustments.append((f"holdings matched to universe sector data only "
                                f"{matched_pct:.1f}% of equity weight", 0.85))
    if (market or {}).get("return_1y_pct") is None:
        adjustments.append(("market return history unavailable", 0.85))
    if spy_returns.get("1y") is None:
        adjustments.append(("SPY benchmark returns unavailable", 0.85))
    confidence_pct, confidence_notes = _apply_confidence_adjustments(coverage_pct, adjustments)

    answers = build_etf_answers(
        ticker, meta, lookthrough, market, scores, dividend_profile,
        {"latest": report, "prior": prior_report}, spy_returns, ttm_yield_pct, val_ctx,
    )
    overall_label = _etf_overall_label(sol, dur, term)
    top_flags = _etf_top_flags(meta, lookthrough, market, scores, ttm_yield_pct, val_ctx, spy_returns)

    evidence = {
        "fund_meta": meta,
        "lookthrough": lookthrough,
        "market": market,
        "spy_returns_pct": spy_returns,
        "dividend_history": dividend_profile,
        "reports": {"latest": report, "prior": prior_report},
        "valuation_context": val_ctx,
        "ttm_yield_pct": ttm_yield_pct,
        "leveraged": leveraged,
        "scores": scores,
        "confidence_notes": confidence_notes,
    }
    exposure_bundle = {
        "fund_meta": meta,
        "lookthrough": lookthrough,
        "market": market,
    }
    return {
        "ticker": ticker,
        "asset_type": universe_row.get("asset_type") or "ETF",
        "as_of_date": as_of_date.isoformat(),
        "overall_label": overall_label,
        "scores": scores,
        "confidence_pct": confidence_pct,
        "answers": answers,
        "exposure": exposure_bundle,
        "evidence": evidence,
        "top_flags": top_flags,
        "model_version": MODEL_VERSION,
    }


# ===========================================================================
# Storage + batch refresh
# ===========================================================================
QUESTION_IDS = [
    "q1_bankruptcy", "q1a_solvency_0_24m", "q1b_durability_2_5y", "q1c_terminal_5_10y",
    "q2_housing_exposure", "q3_supply_chain_exposure", "q4_war_oil_exposure",
    "q5_insider_selling", "q6_profitability",
    "a1_revenue_shock_30", "a2_dividend_buyback_safety", "a3_profit_quality",
    "a4_competitive_position", "a5_concentration", "a6_ai_capex_exposure",
    "a7_tariff_china_exposure", "a8_valuation", "a9_balance_sheet_direction",
    "a10_dilution_sbc", "a11_refinancing_wall",
]

_SCORECARD_COLUMNS = [
    "ticker", "asset_type", "overall_label",
    "solvency_score", "durability_score", "terminal_resilience_score",
    "profitability_score", "earnings_quality_score", "balance_sheet_score",
    "insider_score", "concentration_risk_score", "exposure_score", "valuation_score",
    "confidence_pct", "answers_json", "exposure_json", "evidence_json",
    "top_flags_json", "model_version", "as_of_date", "computed_at", "updated_at",
]


def _json_default(value):
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return str(value)


def store_company_scorecard(cursor, card):
    scores = card.get("scores") or {}
    cursor.execute(
        """INSERT INTO company_scorecard (
               ticker, asset_type, overall_label,
               solvency_score, durability_score, terminal_resilience_score,
               profitability_score, earnings_quality_score, balance_sheet_score,
               insider_score, concentration_risk_score, exposure_score, valuation_score,
               confidence_pct, answers_json, exposure_json, evidence_json,
               top_flags_json, model_version, as_of_date, computed_at, updated_at
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                     datetime('now'), datetime('now'))
           ON CONFLICT(ticker) DO UPDATE SET
               asset_type = excluded.asset_type,
               overall_label = excluded.overall_label,
               solvency_score = excluded.solvency_score,
               durability_score = excluded.durability_score,
               terminal_resilience_score = excluded.terminal_resilience_score,
               profitability_score = excluded.profitability_score,
               earnings_quality_score = excluded.earnings_quality_score,
               balance_sheet_score = excluded.balance_sheet_score,
               insider_score = excluded.insider_score,
               concentration_risk_score = excluded.concentration_risk_score,
               exposure_score = excluded.exposure_score,
               valuation_score = excluded.valuation_score,
               confidence_pct = excluded.confidence_pct,
               answers_json = excluded.answers_json,
               exposure_json = excluded.exposure_json,
               evidence_json = excluded.evidence_json,
               top_flags_json = excluded.top_flags_json,
               model_version = excluded.model_version,
               as_of_date = excluded.as_of_date,
               computed_at = datetime('now'),
               updated_at = datetime('now')""",
        (
            card["ticker"], card.get("asset_type") or "Stock", card.get("overall_label"),
            scores.get("solvency_score"), scores.get("durability_score"),
            scores.get("terminal_resilience_score"), scores.get("profitability_score"),
            scores.get("earnings_quality_score"), scores.get("balance_sheet_score"),
            scores.get("insider_score"), scores.get("concentration_risk_score"),
            scores.get("exposure_score"), scores.get("valuation_score"),
            card.get("confidence_pct"),
            json.dumps(card.get("answers") or [], default=_json_default),
            json.dumps(card.get("exposure") or {}, default=_json_default),
            json.dumps(card.get("evidence") or {}, default=_json_default),
            json.dumps(card.get("top_flags") or [], default=_json_default),
            card.get("model_version") or MODEL_VERSION, card.get("as_of_date"),
        ),
    )


def load_scorecards(cursor, tickers=None):
    try:
        if tickers:
            placeholders = ",".join("?" for _ in tickers)
            rows = cursor.execute(
                f"SELECT {', '.join(_SCORECARD_COLUMNS)} FROM company_scorecard "
                f"WHERE ticker IN ({placeholders})",
                list(tickers),
            ).fetchall()
        else:
            rows = cursor.execute(
                f"SELECT {', '.join(_SCORECARD_COLUMNS)} FROM company_scorecard "
                f"ORDER BY ticker"
            ).fetchall()
    except sqlite3.OperationalError:
        return []
    by_ticker = {}
    for row in rows:
        rec = dict(zip(_SCORECARD_COLUMNS, row))
        try:
            answers = json.loads(rec.pop("answers_json") or "[]")
        except Exception:
            answers = []
        try:
            exposure = json.loads(rec.pop("exposure_json") or "{}")
        except Exception:
            exposure = {}
        try:
            evidence = json.loads(rec.pop("evidence_json") or "{}")
        except Exception:
            evidence = {}
        try:
            top_flags = json.loads(rec.pop("top_flags_json") or "[]")
        except Exception:
            top_flags = []
        rec["scores"] = {
            "solvency_score": rec.get("solvency_score"),
            "durability_score": rec.get("durability_score"),
            "terminal_resilience_score": rec.get("terminal_resilience_score"),
            "profitability_score": rec.get("profitability_score"),
            "earnings_quality_score": rec.get("earnings_quality_score"),
            "balance_sheet_score": rec.get("balance_sheet_score"),
            "insider_score": rec.get("insider_score"),
            "concentration_risk_score": rec.get("concentration_risk_score"),
            "exposure_score": rec.get("exposure_score"),
            "valuation_score": rec.get("valuation_score"),
            "confidence_pct": rec.get("confidence_pct"),
        }
        rec["answers"] = answers
        rec["exposure"] = exposure
        rec["evidence"] = evidence
        rec["top_flags"] = top_flags
        by_ticker[rec["ticker"]] = rec
    order = list(tickers) if tickers else sorted(by_ticker)
    return [by_ticker[t] for t in order if t in by_ticker]


def _select_tickers(cursor, tickers=None, all_tickers=False, watchlist=False):
    """Resolve which tickers to score.

    Default is every active ticker in ``universe`` (stocks + ETFs). Pass
    ``watchlist=True`` for the built-in watchlist or ``tickers=[...]`` for an
    explicit list. ``all_tickers`` is kept as an explicit alias for clarity.
    """
    try:
        rows = cursor.execute("SELECT ticker, asset_type FROM universe").fetchall()
    except sqlite3.OperationalError:
        rows = []
    existing = {r[0]: (r[1] or "Stock") for r in rows}
    if tickers:
        selected = list(tickers)
        if existing:
            selected = [t for t in selected if t in existing]
        return selected
    if watchlist:
        if existing:
            return [t for t in WATCHLIST_TICKERS if t in existing]
        return list(WATCHLIST_TICKERS)
    if existing:
        try:
            active = cursor.execute(
                "SELECT ticker FROM universe WHERE status = 'active' ORDER BY ticker"
            ).fetchall()
            if active:
                return [r[0] for r in active]
        except sqlite3.OperationalError:
            pass
        return sorted(existing)
    return list(WATCHLIST_TICKERS)


def refresh_company_scorecards(cursor=None, db_path=DB_NAME, tickers=None, all_tickers=False,
                               watchlist=False, refresh_benchmarks=False, refresh_fund_meta=False,
                               as_of=None, benchmark_fetcher=None, fund_fetcher=None,
                               benchmarks=None, sector_context=None):
    """Compute and persist scorecards for the selected tickers.

    Returns the number of scorecards written. When ``cursor`` is supplied the
    caller owns the transaction/commit (pipeline step 4h); otherwise a
    connection is opened, committed and closed here.
    """
    own_conn = cursor is None
    conn = None
    if own_conn:
        conn = sqlite3.connect(db_path, timeout=30)
        cursor = conn.cursor()
    try:
        selected = _select_tickers(cursor, tickers=tickers, all_tickers=all_tickers,
                                   watchlist=watchlist)
        if not selected:
            return 0
        if refresh_benchmarks:
            counts = refresh_benchmark_prices(cursor, fetcher=benchmark_fetcher)
            info(f"scorecard: refreshed benchmarks {counts}")
        if refresh_fund_meta:
            etf_tickers = []
            for t in selected:
                row = _universe_row(cursor, t) or {}
                if (row.get("asset_type") or "").upper() == "ETF":
                    etf_tickers.append(t)
            if etf_tickers:
                n_meta = refresh_etf_fund_meta(cursor, tickers=etf_tickers, fetcher=fund_fetcher)
                info(f"scorecard: refreshed fund metadata for {n_meta} ETF(s)")

        if sector_context is None:
            sector_context = build_sector_context(cursor)
        if benchmarks is None:
            benchmarks = load_benchmark_series(cursor)

        written = 0
        for ticker in selected:
            row = _universe_row(cursor, ticker) or {}
            asset_type = (row.get("asset_type") or "Stock").upper()
            try:
                if asset_type == "ETF":
                    card = compute_etf_scorecard(
                        cursor, ticker, as_of=as_of, sector_context=sector_context,
                        benchmarks=benchmarks,
                    )
                else:
                    card = compute_company_scorecard(
                        cursor, ticker, as_of=as_of, sector_context=sector_context,
                        benchmarks=benchmarks,
                    )
            except Exception as exc:
                warning(f"scorecard: {ticker} failed: {exc}")
                continue
            if card is None:
                continue
            store_company_scorecard(cursor, card)
            written += 1
        if own_conn:
            conn.commit()
        info(f"scorecard: wrote {written} of {len(selected)} selected ticker(s)")
        return written
    finally:
        if own_conn and conn is not None:
            conn.close()


# ===========================================================================
# Phase 4 -- validation / diagnostic
# ===========================================================================
def _rank_values(values):
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        avg = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            ranks[order[k]] = avg
        i = j + 1
    return ranks


def _spearman(xs, ys):
    pairs = [(_num(x), _num(y)) for x, y in zip(xs, ys)]
    pairs = [(x, y) for x, y in pairs if x is not None and y is not None]
    if len(pairs) < 4:
        return None
    xr = _rank_values([p[0] for p in pairs])
    yr = _rank_values([p[1] for p in pairs])
    mx = sum(xr) / len(xr)
    my = sum(yr) / len(yr)
    cov = sum((a - mx) * (b - my) for a, b in zip(xr, yr))
    vx = sum((a - mx) ** 2 for a in xr)
    vy = sum((b - my) ** 2 for b in yr)
    if vx <= 0 or vy <= 0:
        return None
    return round(cov / math.sqrt(vx * vy), 3)


def validate_scorecard(cursor, tickers=None):
    """Coverage/consistency checks + a small forward-drawdown diagnostic.

    The forward diagnostic re-scores each watchlist stock using only its
    *prior-year* 10-K (history truncated to that fiscal year, current distress
    scores deliberately withheld) and correlates the resulting durability and
    solvency scores with the next 12 months' price return and max drawdown.
    With roughly a dozen names and one macro cycle this is a sanity check, not
    out-of-sample proof; it is labelled as such in the output.
    """
    cards = load_scorecards(cursor, tickers)
    expected = set(QUESTION_IDS)
    answer_issues = []
    bounds_issues = []
    label_counts = {}
    score_fields = [
        "solvency_score", "durability_score", "terminal_resilience_score",
        "profitability_score", "earnings_quality_score", "balance_sheet_score",
        "insider_score", "concentration_risk_score", "exposure_score", "valuation_score",
    ]
    for card in cards:
        t = card["ticker"]
        label_counts[card.get("overall_label") or "missing"] = label_counts.get(card.get("overall_label") or "missing", 0) + 1
        ids = [a.get("id") for a in card.get("answers", [])]
        missing = sorted(expected - set(ids))
        extra = sorted(set(ids) - expected)
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        if missing or extra or dupes:
            answer_issues.append({"ticker": t, "missing": missing, "extra": extra, "duplicates": dupes})
        for a in card.get("answers", []):
            if not a.get("verdict") or not isinstance(a.get("evidence"), list) or not a["evidence"]:
                answer_issues.append({"ticker": t, "question": a.get("id"), "issue": "empty verdict/evidence"})
        for f in score_fields:
            val = _num(card.get(f))
            if val is not None and not (0.0 <= val <= 100.0):
                bounds_issues.append({"ticker": t, "field": f, "value": val})

    forward_rows = []
    scored_tickers = [c["ticker"] for c in cards if (c.get("asset_type") or "Stock") != "ETF"]
    for ticker in scored_tickers:
        annual = _annual_rows(cursor, ticker, limit=2)
        if len(annual) < 2:
            continue
        prior_row = annual[1]
        filing = str(prior_row.get("filing_date") or prior_row.get("period_end_date") or "")[:10]
        period_end = str(prior_row.get("period_end_date") or "")[:10]
        if not filing or not period_end:
            continue
        closes = _load_close_series(cursor, ticker)
        if not closes:
            continue
        dates = sorted(closes)
        starts = [d for d in dates if d >= filing]
        if not starts:
            continue
        start_d = starts[0]
        start_dt = _parse_iso_date(start_d)
        if start_dt is None:
            continue
        end_iso = (start_dt + timedelta(days=365)).isoformat()
        window = [d for d in dates if start_d <= d <= end_iso]
        if len(window) < 30:
            continue
        forward_return = (closes[window[-1]] / closes[start_d] - 1.0) * 100.0
        peak = None
        worst = 0.0
        for d in window:
            c = closes[d]
            peak = c if peak is None or c > peak else peak
            if peak and peak > 0:
                dd = c / peak - 1.0
                if dd < worst:
                    worst = dd
        cik = _get_cik(cursor, ticker)
        history = load_annual_history(ticker, cik)
        hist_prior = {}
        for field, series in (history or {}).items():
            filtered = {e: v for e, v in series.items() if str(e)[:10] <= period_end}
            if filtered:
                hist_prior[field] = filtered
        try:
            prior_card = compute_company_scorecard(
                cursor, ticker, as_of=filing, history=hist_prior, market_override={},
                insider_override={}, exposures_override={}, snapshot_override={},
                annual_rows_override=[prior_row], distress_override={},
            )
        except Exception:
            prior_card = None
        if prior_card is None:
            continue
        ps = prior_card["scores"]
        forward_rows.append({
            "ticker": ticker,
            "prior_filing_date": filing,
            "prior_period_end": period_end,
            "window_start": start_d,
            "window_end": window[-1],
            "durability_score_prior": ps.get("durability_score"),
            "solvency_score_prior": ps.get("solvency_score"),
            "profitability_score_prior": ps.get("profitability_score"),
            "balance_sheet_score_prior": ps.get("balance_sheet_score"),
            "forward_return_pct": round(forward_return, 2),
            "max_drawdown_pct": round(worst * 100.0, 2),
        })

    return {
        "n_scorecards": len(cards),
        "tickers": [c["ticker"] for c in cards],
        "label_counts": label_counts,
        "answers_complete": len(cards) - len({i["ticker"] for i in answer_issues}),
        "answer_issues": answer_issues,
        "score_bounds_issues": bounds_issues,
        "forward_diagnostic": {
            "n": len(forward_rows),
            "rows": forward_rows,
            "spearman_durability_vs_forward_return": _spearman(
                [r["durability_score_prior"] for r in forward_rows],
                [r["forward_return_pct"] for r in forward_rows],
            ),
            "spearman_durability_vs_max_drawdown": _spearman(
                [r["durability_score_prior"] for r in forward_rows],
                [r["max_drawdown_pct"] for r in forward_rows],
            ),
            "spearman_solvency_vs_max_drawdown": _spearman(
                [r["solvency_score_prior"] for r in forward_rows],
                [r["max_drawdown_pct"] for r in forward_rows],
            ),
            "caveats": [
                "Diagnostic only: n is about a dozen watchlist stocks and one overlapping macro window.",
                "Prior-year scoring excludes current distress_scores, insider and narrative inputs; "
                "durability/solvency use prior 10-K figures + companyfacts history truncated to that fiscal year.",
                "Forward windows are 12 months after the prior 10-K filing; price returns exclude dividends "
                "and corporate actions are not split-adjusted in price_history.",
                "A single correlation cannot validate a scoring model; use as a directional sanity check only.",
            ],
        },
    }


def format_validation_report(result):
    lines = []
    lines.append("Scorecard validation")
    lines.append(f"  scorecards: {result['n_scorecards']} ({', '.join(result['tickers'])})")
    lines.append(f"  labels: {result['label_counts']}")
    lines.append(f"  answer completeness: {result['answers_complete']}/{result['n_scorecards']} complete")
    if result["answer_issues"]:
        for issue in result["answer_issues"][:20]:
            lines.append(f"  ISSUE: {issue}")
    if result["score_bounds_issues"]:
        for issue in result["score_bounds_issues"][:20]:
            lines.append(f"  BOUNDS ISSUE: {issue}")
    if not result["answer_issues"] and not result["score_bounds_issues"]:
        lines.append("  all scorecards have all 20 questions with evidence and 0-100 score bounds")
    fwd = result["forward_diagnostic"]
    lines.append(f"  forward diagnostic (prior-year 10-K -> next 12m): n={fwd['n']}")
    for row in fwd["rows"]:
        lines.append(
            f"    {row['ticker']:5s} prior 10-K {row['prior_filing_date']} -> "
            f"{row['window_start']}..{row['window_end']}: durability "
            f"{row['durability_score_prior']} solvency {row['solvency_score_prior']}, "
            f"fwd return {row['forward_return_pct']}%, max DD {row['max_drawdown_pct']}%"
        )
    lines.append(
        f"    Spearman durability vs fwd return: {fwd['spearman_durability_vs_forward_return']}; "
        f"durability vs max DD: {fwd['spearman_durability_vs_max_drawdown']}; "
        f"solvency vs max DD: {fwd['spearman_solvency_vs_max_drawdown']}"
    )
    for caveat in fwd["caveats"]:
        lines.append(f"  caveat: {caveat}")
    return "\n".join(lines)


# ===========================================================================
# Renderers
# ===========================================================================
def _score_txt(value, digits=1):
    v = _num(value)
    return "--" if v is None else f"{v:.{digits}f}"


def render_table(cards):
    headers = ["ticker", "type", "label", "conf", "solv", "dur", "term", "prof",
               "eq", "bs", "ins", "conc", "val", "flags"]
    lines = ["\t".join(headers)]
    for c in cards:
        s = c.get("scores") or {}
        lines.append("\t".join([
            c["ticker"], c.get("asset_type") or "", c.get("overall_label") or "",
            _score_txt(c.get("confidence_pct"), 0),
            _score_txt(s.get("solvency_score")), _score_txt(s.get("durability_score")),
            _score_txt(s.get("terminal_resilience_score")), _score_txt(s.get("profitability_score")),
            _score_txt(s.get("earnings_quality_score")), _score_txt(s.get("balance_sheet_score")),
            _score_txt(s.get("insider_score")), _score_txt(s.get("concentration_risk_score")),
            _score_txt(s.get("valuation_score")),
            str(len(c.get("top_flags") or [])),
        ]))
    return "\n".join(lines)


def render_markdown(cards, title="Company & ETF Resilience Scorecard"):
    out = [f"# {title}", "",
           f"_Generated {datetime.now().isoformat(timespec='seconds')} · model {MODEL_VERSION} · "
           "deterministic metrics + narrative/ETF look-through; not personalised investment advice._",
           "",
           "Scores are 0-100, higher = stronger EXCEPT `concentration_risk_score` where higher = "
           "riskier. Missing inputs stay blank and lower `confidence`; no black-box composite is "
           "used to answer a question. Evidence is printed for every answer.", ""]
    out.append("| Ticker | Type | Overall | Conf | Solvency | Durability | Terminal | Profitability | "
               "EarnQual | BalanceSheet | Insider | ConcRisk | Valuation |")
    out.append("|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    for c in cards:
        s = c.get("scores") or {}
        out.append(
            f"| {c['ticker']} | {c.get('asset_type') or ''} | {c.get('overall_label') or ''} | "
            f"{_score_txt(c.get('confidence_pct'), 0)} | {_score_txt(s.get('solvency_score'))} | "
            f"{_score_txt(s.get('durability_score'))} | {_score_txt(s.get('terminal_resilience_score'))} | "
            f"{_score_txt(s.get('profitability_score'))} | {_score_txt(s.get('earnings_quality_score'))} | "
            f"{_score_txt(s.get('balance_sheet_score'))} | {_score_txt(s.get('insider_score'))} | "
            f"{_score_txt(s.get('concentration_risk_score'))} | {_score_txt(s.get('valuation_score'))} |"
        )
    out.append("")
    for c in cards:
        out.append("---")
        out.append("")
        out.append(f"## {c['ticker']} — {c.get('overall_label')} ({c.get('asset_type') or ''})")
        out.append("")
        out.append(f"Confidence: **{_score_txt(c.get('confidence_pct'), 0)}%** · as of {c.get('as_of_date') or 'n/a'} "
                   f"· updated {c.get('updated_at') or 'n/a'}")
        conf_notes = (c.get("evidence") or {}).get("confidence_notes") or []
        if conf_notes:
            out.append("")
            out.append("_Confidence discounts (input coverage then reliability factors): "
                       + "; ".join(str(n) for n in conf_notes) + "_")
        flags = c.get("top_flags") or []
        if flags:
            out.append("")
            out.append("**Top flags:** " + "; ".join(str(f) for f in flags))
        for a in c.get("answers") or []:
            out.append("")
            out.append(f"### {a.get('id')} — {a.get('question')}")
            out.append("")
            out.append(f"- **Verdict:** {a.get('verdict')}")
            out.append(f"- **Label:** `{a.get('label')}` · **Confidence:** {a.get('confidence')}")
            out.append("- **Evidence:**")
            for ev in a.get("evidence") or []:
                out.append(f"  - {ev}")
            caveats = a.get("caveats") or []
            if caveats:
                out.append("- **Caveats:** " + " ".join(str(x) for x in caveats))
        out.append("")
    return "\n".join(out)


def render_json(cards):
    return json.dumps(_decode_round(cards, 4), indent=2, default=_json_default, sort_keys=True)


# ===========================================================================
# CLI
# ===========================================================================
def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Company & ETF resilience scorecard: evidence-backed answers to six core "
                    "questions and follow-ups for each stock/ETF."
    )
    parser.add_argument("--db", default=DB_NAME, help=f"SQLite database path (default: {DB_NAME})")
    parser.add_argument("--watchlist", action="store_true",
                        help="Score only the built-in watchlist (default: every active ticker in universe)")
    parser.add_argument("--tickers", help="Comma-separated tickers (e.g. KO,PEP,QQQ)")
    parser.add_argument("--all", action="store_true",
                        help="Score every active ticker in universe (this is already the default)")
    parser.add_argument("--refresh-benchmarks", action="store_true",
                        help="Fetch benchmark ETF closes (ITB/XHB/XLE/USO/ITA/etc.) via yfinance")
    parser.add_argument("--refresh-fund-meta", action="store_true",
                        help="Fetch ETF fund metadata (expense ratio/AUM/inception) via yfinance")
    parser.add_argument("--validate", action="store_true",
                        help="Run coverage/consistency checks and the forward-drawdown diagnostic")
    parser.add_argument("--format", choices=["table", "markdown", "json"], default="table")
    parser.add_argument("--output", help="Write rendered output to this file")
    parser.add_argument("--as-of", help="Scorecard as-of date (YYYY-MM-DD, default today)")
    args = parser.parse_args(argv)
    json_mode = args.format == "json"

    conn = sqlite3.connect(args.db, timeout=30)
    cursor = conn.cursor()
    tickers = None
    if args.tickers:
        tickers = [t.strip().upper() for t in args.tickers.split(",") if t.strip()]

    benchmark_fetcher = None
    fund_fetcher = None
    try:
        # In JSON mode all logger chatter goes to stderr so stdout stays pure JSON.
        with contextlib.redirect_stdout(sys.stderr if json_mode else sys.stdout):
            migrate_db(args.db)
            written = refresh_company_scorecards(
                cursor=cursor, tickers=tickers, all_tickers=args.all,
                watchlist=args.watchlist,
                refresh_benchmarks=args.refresh_benchmarks,
                refresh_fund_meta=args.refresh_fund_meta,
                as_of=args.as_of,
                benchmark_fetcher=benchmark_fetcher, fund_fetcher=fund_fetcher,
            )
            conn.commit()
            success(f"Scorecards written: {written}")
            selected = _select_tickers(cursor, tickers=tickers, all_tickers=args.all,
                                       watchlist=args.watchlist)
            cards = load_scorecards(cursor, tickers=selected)
            if args.format == "markdown":
                rendered = render_markdown(cards)
            elif json_mode:
                rendered = render_json(cards)
            else:
                rendered = render_table(cards)
            validation_report = None
            if args.validate:
                validation_report = format_validation_report(
                    validate_scorecard(cursor, tickers=selected)
                )
        if args.output:
            with open(args.output, "w", encoding="utf-8") as fh:
                fh.write(rendered + "\n")
                if validation_report and not json_mode:
                    fh.write("\n---\n\n## Validation\n\n```\n"
                             + validation_report + "\n```\n")
            with contextlib.redirect_stdout(sys.stderr if json_mode else sys.stdout):
                success(f"Wrote {args.format} report to {args.output}")
            if validation_report:
                print(validation_report, file=sys.stderr if json_mode else sys.stdout)
        else:
            print(rendered)
            if validation_report:
                if json_mode:
                    print(validation_report, file=sys.stderr)
                else:
                    print()
                    print(validation_report)
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

