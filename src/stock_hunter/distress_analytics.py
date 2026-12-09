"""Financial-distress estimation (architecture doc section 13).

Computes an Altman Z-score and a best-effort Piotroski F-score from the
XBRL-derived fields already captured in `sec_financials`, then blends them
into a 0-100 distress risk score with probabilistic, non-absolute wording.
Never claims certainty about bankruptcy -- degrades to "Insufficient data"
when the required inputs are not available for a given ticker.
"""
import json

from .logger import info


def _safe_div(numerator, denominator):
    try:
        if numerator is None or denominator in (None, 0):
            return None
        return float(numerator) / float(denominator)
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def _latest_two_annual_filings(cursor, ticker):
    cursor.execute("""
        SELECT filing_date, revenue_usd, net_income_usd, operating_income_usd,
               total_assets_usd, total_liabilities_usd, stockholders_equity_usd,
               total_debt_usd, current_assets_usd, current_liabilities_usd,
               retained_earnings_usd, operating_cash_flow_usd, shares_outstanding,
               cash_usd, depreciation_amortization_usd, receivables_usd,
               inventory_usd, ppe_usd, gross_profit_usd, sga_usd,
               interest_expense_usd, long_term_debt_current_usd
        FROM sec_financials
        WHERE ticker = ? AND form_type = '10-K'
        ORDER BY filing_date DESC
        LIMIT 2
    """, (ticker,))
    rows = cursor.fetchall()
    cols = [
        "filing_date", "revenue_usd", "net_income_usd", "operating_income_usd",
        "total_assets_usd", "total_liabilities_usd", "stockholders_equity_usd",
        "total_debt_usd", "current_assets_usd", "current_liabilities_usd",
        "retained_earnings_usd", "operating_cash_flow_usd", "shares_outstanding",
        "cash_usd", "depreciation_amortization_usd", "receivables_usd",
        "inventory_usd", "ppe_usd", "gross_profit_usd", "sga_usd",
        "interest_expense_usd", "long_term_debt_current_usd",
    ]
    return [dict(zip(cols, row)) for row in rows]


def compute_altman_z(current, market_cap_usd):
    total_assets = current.get("total_assets_usd")
    total_liabilities = current.get("total_liabilities_usd")
    if not total_assets or not total_liabilities:
        return None

    working_capital = None
    if current.get("current_assets_usd") is not None and current.get("current_liabilities_usd") is not None:
        working_capital = current["current_assets_usd"] - current["current_liabilities_usd"]

    x1 = _safe_div(working_capital, total_assets)
    x2 = _safe_div(current.get("retained_earnings_usd"), total_assets)
    x3 = _safe_div(current.get("operating_income_usd"), total_assets)
    x4 = _safe_div(market_cap_usd, total_liabilities)
    x5 = _safe_div(current.get("revenue_usd"), total_assets)

    components = [c for c in (x1, x2, x3, x4, x5) if c is not None]
    if len(components) < 3:
        return None

    z = (
        1.2 * (x1 or 0) + 1.4 * (x2 or 0) + 3.3 * (x3 or 0)
        + 0.6 * (x4 or 0) + 1.0 * (x5 or 0)
    )
    return round(z, 2)


def _altman_z2_terms(current):
    """Shared inputs for the Z'' (non-manufacturer) variant. Returns None when
    the two balance-sheet anchors (assets, liabilities) are missing.

    Many XBRL filers leave total_liabilities_usd unpopulated (observed across
    several large tech names), which would silently exclude them. When only
    equity is available, derive liabilities from the accounting identity
    assets - equity. That is a best-effort fallback for this variant only; the
    original Altman Z keeps its stricter NULL behaviour.
    """
    total_assets = current.get("total_assets_usd")
    total_liabilities = current.get("total_liabilities_usd")
    equity = current.get("stockholders_equity_usd")
    if total_liabilities is None and total_assets and equity is not None:
        total_liabilities = total_assets - equity
    if not total_assets or not total_liabilities:
        return None

    working_capital = None
    if current.get("current_assets_usd") is not None and current.get("current_liabilities_usd") is not None:
        working_capital = current["current_assets_usd"] - current["current_liabilities_usd"]

    return {
        "x1_wc_ta": _safe_div(working_capital, total_assets),
        "x2_re_ta": _safe_div(current.get("retained_earnings_usd"), total_assets),
        "x3_ebit_ta": _safe_div(current.get("operating_income_usd"), total_assets),
        "x4_equity_tl": _safe_div(equity, total_liabilities),
    }


def compute_altman_z_double_prime(current):
    """Altman Z''-score: the non-manufacturer variant of the Z-score.

    The original 1968 Z-score was calibrated on public manufacturers and uses
    market cap plus an asset-turnover term (revenue / assets). That penalises
    companies whose business model has low sales relative to assets or that
    carry structurally heavy liabilities -- tech, utilities, telecoms,
    services, REITs. Altman's Z'' drops the turnover term and swaps market cap
    for BOOK equity:

        Z'' = 6.56*X1 + 3.26*X2 + 6.72*X3 + 1.05*X4
        X1 = working capital / total assets
        X2 = retained earnings / total assets
        X3 = operating income (EBIT) / total assets
        X4 = book equity (stockholders' equity) / total liabilities

    Zones (non-manufacturer, developed markets): >2.6 safe, 1.1-2.6 grey,
    <1.1 distress. (The emerging-market Z''EM adds a +3.25 constant; these are
    US filers, so that is deliberately not applied.)
    """
    terms = _altman_z2_terms(current)
    if terms is None:
        return None

    components = [v for v in terms.values() if v is not None]
    if len(components) < 3:
        return None

    z = (
        6.56 * (terms["x1_wc_ta"] or 0)
        + 3.26 * (terms["x2_re_ta"] or 0)
        + 6.72 * (terms["x3_ebit_ta"] or 0)
        + 1.05 * (terms["x4_equity_tl"] or 0)
    )
    return round(z, 2)


def compute_piotroski_f(current, prior):
    """Best-effort 9-point Piotroski F-score. Criteria with missing inputs are
    skipped (neither awarded nor penalized); data_completeness reports how
    many of the 9 criteria could actually be evaluated."""
    points = 0
    evaluated = 0

    roa_cur = _safe_div(current.get("net_income_usd"), current.get("total_assets_usd"))
    roa_prior = _safe_div(prior.get("net_income_usd"), prior.get("total_assets_usd")) if prior else None

    checks = []

    # 1. Positive ROA
    if roa_cur is not None:
        checks.append(roa_cur > 0)

    # 2. Positive operating cash flow
    cfo_cur = current.get("operating_cash_flow_usd")
    if cfo_cur is not None:
        checks.append(cfo_cur > 0)

    # 3. Improving ROA
    if roa_cur is not None and roa_prior is not None:
        checks.append(roa_cur > roa_prior)

    # 4. Earnings quality: operating cash flow exceeds net income
    if cfo_cur is not None and current.get("net_income_usd") is not None:
        checks.append(cfo_cur > current["net_income_usd"])

    if prior:
        # 5. Decreasing leverage (total debt / total assets)
        lev_cur = _safe_div(current.get("total_debt_usd"), current.get("total_assets_usd"))
        lev_prior = _safe_div(prior.get("total_debt_usd"), prior.get("total_assets_usd"))
        if lev_cur is not None and lev_prior is not None:
            checks.append(lev_cur <= lev_prior)

        # 6. Improving current ratio
        cr_cur = _safe_div(current.get("current_assets_usd"), current.get("current_liabilities_usd"))
        cr_prior = _safe_div(prior.get("current_assets_usd"), prior.get("current_liabilities_usd"))
        if cr_cur is not None and cr_prior is not None:
            checks.append(cr_cur > cr_prior)

        # 7. No new share issuance
        shares_cur = current.get("shares_outstanding")
        shares_prior = prior.get("shares_outstanding")
        if shares_cur is not None and shares_prior is not None:
            checks.append(shares_cur <= shares_prior * 1.01)

        # 8. Improving operating margin (proxy for gross margin -- gross profit not captured)
        margin_cur = _safe_div(current.get("operating_income_usd"), current.get("revenue_usd"))
        margin_prior = _safe_div(prior.get("operating_income_usd"), prior.get("revenue_usd"))
        if margin_cur is not None and margin_prior is not None:
            checks.append(margin_cur > margin_prior)

        # 9. Improving asset turnover
        turn_cur = _safe_div(current.get("revenue_usd"), current.get("total_assets_usd"))
        turn_prior = _safe_div(prior.get("revenue_usd"), prior.get("total_assets_usd"))
        if turn_cur is not None and turn_prior is not None:
            checks.append(turn_cur > turn_prior)

    evaluated = len(checks)
    points = sum(1 for c in checks if c)
    if evaluated == 0:
        return None, 0.0
    # Scale to a 0-9 score even when fewer than 9 criteria were evaluable.
    scaled = round((points / evaluated) * 9)
    return scaled, round(evaluated / 9, 2)


BENEISH_CUTOFF = -1.78


def compute_beneish_m(current, prior):
    """Beneish M-score (8-variable, classic -1.78 cutoff). Higher = more likely
    a manipulator. Requires two consecutive annual filings; returns
    {"value": None, ...} when fewer than 5 of the 8 components are computable.

    This is an accounting-quality flag, not a price forecast -- it is most
    useful as a "dig into the numbers" trigger, not an automatic sell.
    """
    if not prior:
        return {"value": None, "flag": None, "components": 0}

    def r(num, den):
        return _safe_div(num, den)

    dsri = r(r(current.get("receivables_usd"), current.get("revenue_usd")),
             r(prior.get("receivables_usd"), prior.get("revenue_usd")))

    gp_c, gp_p = current.get("gross_profit_usd"), prior.get("gross_profit_usd")
    rev_c, rev_p = current.get("revenue_usd"), prior.get("revenue_usd")
    gm_c = r(gp_c, rev_c)
    gm_p = r(gp_p, rev_p)
    gmi = r(gm_p, gm_c)

    def _aqi(filing):
        ppe = filing.get("ppe_usd")
        assets = filing.get("total_assets_usd")
        if ppe is None or not assets:
            return None
        return 1 - (((filing.get("current_assets_usd") or 0) + ppe) / assets)

    aqi = r(_aqi(current), _aqi(prior))

    sgi = r(rev_c, rev_p)

    def _dep_rate(filing):
        da = filing.get("depreciation_amortization_usd")
        ppe = filing.get("ppe_usd")
        if da is None or ppe is None:
            return None
        return _safe_div(da, da + ppe)

    depi = r(_dep_rate(prior), _dep_rate(current))

    sgai = r(r(current.get("sga_usd"), rev_c), r(prior.get("sga_usd"), rev_p))

    lvgi = r(r(current.get("total_debt_usd"), current.get("total_assets_usd")),
             r(prior.get("total_debt_usd"), prior.get("total_assets_usd")))

    tata = r((current.get("net_income_usd") or 0) - (current.get("operating_cash_flow_usd") or 0),
             current.get("total_assets_usd"))

    components = {
        "DSRI": dsri, "GMI": gmi, "AQI": aqi, "SGI": sgi,
        "DEPI": depi, "SGAI": sgai, "LVGI": lvgi, "TATA": tata,
    }
    available = {k: v for k, v in components.items() if v is not None}
    if len(available) < 5:
        return {"value": None, "flag": None, "components": len(available), "ratios": components}

    m = (
        -4.84
        + 0.920 * (dsri or 0)
        + 0.528 * (gmi or 0)
        + 0.404 * (aqi or 0)
        + 0.892 * (sgi or 0)
        + 0.115 * (depi or 0)
        - 0.172 * (sgai or 0)
        + 4.679 * (tata or 0)
        - 0.327 * (lvgi or 0)
    )
    return {
        "value": round(m, 2),
        "flag": 1 if m > BENEISH_CUTOFF else 0,
        "components": len(available),
        "ratios": {k: (round(v, 3) if v is not None else None) for k, v in components.items()},
    }


def compute_interest_coverage(current):
    interest = current.get("interest_expense_usd")
    operating_income = current.get("operating_income_usd")
    if interest is None or operating_income is None:
        return None
    interest = abs(float(interest))
    if interest == 0:
        return None
    # Negative EBIT means coverage is effectively nil; report 0 rather than a
    # misleading negative multiple (e.g. -42x) that still has to be explained.
    return round(max(0.0, float(operating_income) / interest), 2)


def compute_net_debt_ebitda(current):
    debt = current.get("total_debt_usd")
    cash = current.get("cash_usd")
    operating_income = current.get("operating_income_usd")
    da = current.get("depreciation_amortization_usd")
    if debt is None or operating_income is None:
        return None
    ebitda = float(operating_income) + float(da or 0)
    if ebitda <= 0:
        return None
    return round((float(debt) - float(cash or 0)) / ebitda, 2)


def compute_cash_runway_months(current):
    """Months of cash left at the current annual operating burn. Only
    meaningful when operating cash flow is negative (a cash burner);
    returns None for cash-generative companies."""
    ocf = current.get("operating_cash_flow_usd")
    cash = current.get("cash_usd")
    if ocf is None or cash is None or float(ocf) >= 0:
        return None
    monthly_burn = abs(float(ocf)) / 12.0
    if monthly_burn <= 0:
        return None
    return round(float(cash) / monthly_burn, 1)


def _late_filing_stats(cursor, ticker):
    try:
        cursor.execute("""
            SELECT COUNT(*), MAX(filing_date)
            FROM late_filings
            WHERE ticker = ?
        """, (ticker,))
        row = cursor.fetchone()
        return (row[0] or 0, row[1]) if row else (0, None)
    except Exception:
        return (0, None)


def _red_flag_8k_stats(cursor, ticker, days_back=365):
    """Count tracked 8-K red-flag events in the window. Prefers the dedicated
    is_red_flag column but falls back to matching item codes directly, so it
    still works against a database migrated from an older artifact."""
    try:
        cursor.execute("""
            SELECT COUNT(*), GROUP_CONCAT(DISTINCT item_codes)
            FROM eight_k_events
            WHERE ticker = ? AND filing_date >= date('now', ?) AND is_red_flag = 1
        """, (ticker, f"-{days_back} days"))
        row = cursor.fetchone()
        if row:
            return (row[0] or 0, row[1] or "")
    except Exception:
        pass
    try:
        cursor.execute("""
            SELECT COUNT(*), GROUP_CONCAT(DISTINCT item_codes)
            FROM eight_k_events
            WHERE ticker = ? AND filing_date >= date('now', ?)
              AND (item_codes LIKE '%4.02%' OR item_codes LIKE '%5.02%'
                   OR item_codes LIKE '%4.01%' OR item_codes LIKE '%3.01%'
                   OR item_codes LIKE '%1.03%' OR item_codes LIKE '%2.04%')
        """, (ticker, f"-{days_back} days"))
        row = cursor.fetchone()
        return (row[0] or 0, row[1] or "") if row else (0, "")
    except Exception:
        return (0, "")


def _dividend_cut_flag(cursor, ticker):
    try:
        cursor.execute("""
            SELECT amount_per_share
            FROM dividend_history
            WHERE ticker = ?
            ORDER BY ex_date DESC
            LIMIT 8
        """, (ticker,))
        amounts = [float(r[0]) for r in cursor.fetchall() if r[0] is not None]
    except Exception:
        return None
    if len(amounts) < 8:
        return None
    recent = sum(amounts[:4])
    prior = sum(amounts[4:8])
    if prior <= 0:
        return None
    return 1 if recent < prior * 0.95 else 0


def compute_insider_sell_cluster(cursor, ticker, days_back=90):
    """1 when three or more distinct insiders made open-market sales in the
    window with zero open-market purchases -- a cluster, not the routine
    diversification selling every large-cap has."""
    try:
        cursor.execute("""
            SELECT
                COUNT(DISTINCT CASE WHEN code = 'S' OR transaction_type = 'Sale'
                                    THEN insider_name END),
                COUNT(CASE WHEN code = 'P' OR transaction_type = 'Purchase'
                           THEN 1 END)
            FROM insider_trades
            WHERE ticker = ? AND filing_date >= date('now', ?)
        """, (ticker, f"-{days_back} days"))
        row = cursor.fetchone()
    except Exception:
        return None
    if not row:
        return None
    sellers, buyers = row[0] or 0, row[1] or 0
    return 1 if sellers >= 3 and buyers == 0 else 0


def _compute_health(altman_z, piotroski_f, beneish, interest_coverage,
                    net_debt_ebitda, runway_months, is_cash_burner,
                    late_filing_count, red_flag_count, dividend_cut_flag,
                    insider_sell_cluster):
    """NULL-aware Section A health score (100 = healthy). Only signals that
    are actually available contribute, so a missing field neither helps nor
    hurts -- coverage_pct reports how much of the model was evaluable."""
    penalty = 0
    checks = 0
    notes = []

    if altman_z is not None:
        checks += 1
        if altman_z > 2.99:
            pass
        elif altman_z >= 1.81:
            penalty += 12
            notes.append(f"Altman Z in grey zone ({altman_z})")
        else:
            penalty += 30
            notes.append(f"Altman Z in distress zone ({altman_z})")

    if piotroski_f is not None:
        checks += 1
        if piotroski_f >= 7:
            pass
        elif piotroski_f >= 5:
            penalty += 5
            notes.append(f"Piotroski F moderate ({piotroski_f}/9)")
        elif piotroski_f >= 3:
            penalty += 12
            notes.append(f"Piotroski F weak ({piotroski_f}/9)")
        else:
            penalty += 20
            notes.append(f"Piotroski F very weak ({piotroski_f}/9)")

    if beneish and beneish.get("value") is not None:
        checks += 1
        if beneish.get("flag") == 1:
            penalty += 15
            notes.append(f"Beneish M above manipulation cutoff ({beneish['value']})")

    if interest_coverage is not None:
        checks += 1
        if interest_coverage >= 8:
            pass
        elif interest_coverage >= 3:
            penalty += 5
        elif interest_coverage >= 1.5:
            penalty += 12
            notes.append(f"Interest coverage thin ({interest_coverage}x)")
        else:
            penalty += 20
            notes.append(f"Interest coverage < 1.5x ({interest_coverage}x)")

    if net_debt_ebitda is not None:
        checks += 1
        if net_debt_ebitda <= 1:
            pass
        elif net_debt_ebitda <= 2.5:
            penalty += 5
        elif net_debt_ebitda <= 4:
            penalty += 12
            notes.append(f"Net debt/EBITDA elevated ({net_debt_ebitda}x)")
        else:
            penalty += 20
            notes.append(f"Net debt/EBITDA above 4x ({net_debt_ebitda}x)")

    if is_cash_burner:
        checks += 1
        if runway_months is None:
            penalty += 15
            notes.append("Negative operating cash flow with no cash balance on file")
        elif runway_months >= 24:
            pass
        elif runway_months >= 12:
            penalty += 10
            notes.append(f"Cash runway {runway_months} months")
        elif runway_months >= 6:
            penalty += 20
            notes.append(f"Cash runway only {runway_months} months")
        else:
            penalty += 30
            notes.append(f"Cash runway critical ({runway_months} months)")

    checks += 1
    if late_filing_count:
        penalty += 15
        notes.append(f"{late_filing_count} late-filing notice(s) on record")

    checks += 1
    if red_flag_count:
        penalty += min(20, 8 * red_flag_count)
        notes.append(f"{red_flag_count} red-flag 8-K event(s) in the last year")

    if dividend_cut_flag is not None:
        checks += 1
        if dividend_cut_flag == 1:
            penalty += 8
            notes.append("Dividend cut/distribution reduced vs prior four payments")

    if insider_sell_cluster is not None:
        checks += 1
        if insider_sell_cluster == 1:
            penalty += 5
            notes.append("Cluster of insider open-market sales, no purchases")

    score = max(0, min(100, 100 - penalty))
    if score >= 80:
        level = "Healthy"
    elif score >= 60:
        level = "Watch"
    elif score >= 40:
        level = "At risk"
    else:
        level = "Severe"
    coverage = round(checks / 10.0, 2)
    return score, level, notes, coverage


def compute_distress(cursor, ticker, market_cap_usd=None, sector=None):
    """Section A: fundamental health.

    sector, when passed, is used only to decide whether Altman Z counts toward
    the risk score (see the is_financial_sector block below) -- it does not
    change which filings/fields are read.

    Adds a second, deliberately separate output alongside the original
    distress_risk_score: fundamental_health_score (100 = healthy), built
    NULL-aware from Altman/Piotroski/Beneish, leverage, liquidity, late
    filings, red-flag 8-Ks, dividend cuts and insider selling clusters. The
    existing risk score is left unchanged for backwards compatibility.
    """
    filings = _latest_two_annual_filings(cursor, ticker)
    current = filings[0] if filings else {}
    prior = filings[1] if len(filings) > 1 else None

    altman_z = compute_altman_z(current, market_cap_usd) if filings else None
    altman_z2 = compute_altman_z_double_prime(current) if filings else None
    piotroski_f, f_completeness = compute_piotroski_f(current, prior) if filings else (None, 0.0)
    beneish = compute_beneish_m(current, prior) if filings else {"value": None, "flag": None, "components": 0}
    interest_coverage = compute_interest_coverage(current) if filings else None
    net_debt_ebitda = compute_net_debt_ebitda(current) if filings else None
    runway_months = compute_cash_runway_months(current) if filings else None
    ocf = current.get("operating_cash_flow_usd")
    is_cash_burner = ocf is not None and float(ocf) < 0

    late_filing_count, late_filing_last = _late_filing_stats(cursor, ticker)
    red_flag_count, red_flag_items = _red_flag_8k_stats(cursor, ticker)
    dividend_cut = _dividend_cut_flag(cursor, ticker)
    insider_cluster = compute_insider_sell_cluster(cursor, ticker)

    is_financial_sector = "financ" in (sector or "").strip().lower()
    # Altman Z (market cap / liabilities), net debt/EBITDA and interest
    # coverage are not meaningful for banks/insurers (deposits and policy
    # obligations are operating capital, not distress leverage), so they are
    # reported for reference but excluded from the health score too.
    altman_for_health = None if is_financial_sector else altman_z
    net_debt_for_health = None if is_financial_sector else net_debt_ebitda
    interest_for_health = None if is_financial_sector else interest_coverage

    health_score, health_level, health_notes, coverage = _compute_health(
        altman_for_health, piotroski_f, beneish, interest_for_health,
        net_debt_for_health, runway_months, is_cash_burner,
        late_filing_count, red_flag_count, dividend_cut, insider_cluster,
    )

    has_core_fundamentals = bool(filings) and not (altman_z is None and piotroski_f is None)

    if not has_core_fundamentals:
        reason = "No 10-K financial data available" if not filings else (
            "Insufficient balance-sheet detail to estimate distress risk"
        )
        return {
            "ticker": ticker,
            "altman_z": altman_z,
            "altman_z2": altman_z2,
            "piotroski_f": piotroski_f,
            "distress_risk_score": None,
            "risk_level": "Insufficient data",
            "confidence": 0.0,
            "primary_drivers": [],
            "warning_signals": [reason],
            "data_completeness": "0/9",
            "beneish_m": beneish.get("value"),
            "beneish_flag": beneish.get("flag"),
            "interest_coverage": interest_coverage,
            "net_debt_ebitda": net_debt_ebitda,
            "cash_runway_months": runway_months,
            "late_filing_count": late_filing_count,
            "red_flag_8k_count": red_flag_count,
            "dividend_cut_flag": dividend_cut,
            "insider_sell_cluster": insider_cluster,
            # No core balance-sheet detail means the 100-point health score is
            # not meaningful; report "no score" instead of an inflated 100.
            "fundamental_health_score": None,
            "health_level": "Insufficient data",
            "coverage_pct": 0.0,
            "components_json": json.dumps({
                "health_notes": health_notes,
                "beneish_ratios": beneish.get("ratios"),
                "red_flag_item_codes": red_flag_items,
                "late_filing_last_date": late_filing_last,
            }),
        }

    # ---- original distress risk score (unchanged semantics) ---------------
    z_for_scoring = None if is_financial_sector else altman_z
    if z_for_scoring is not None:
        if z_for_scoring > 2.99:
            base_risk = 15
        elif z_for_scoring >= 1.81:
            base_risk = 45
        else:
            base_risk = 80
    else:
        base_risk = 50

    if piotroski_f is not None:
        base_risk += (4.5 - piotroski_f) * 4

    risk_score = max(0, min(100, int(round(base_risk))))

    if risk_score <= 30:
        risk_level = "Low financial-distress risk"
    elif risk_score <= 60:
        risk_level = "Elevated financial-distress risk"
    else:
        risk_level = "Material solvency concerns"

    drivers = []
    warnings = []
    debt_to_assets = _safe_div(current.get("total_debt_usd"), current.get("total_assets_usd"))
    if debt_to_assets is not None:
        (drivers if debt_to_assets < 0.4 else warnings).append(
            f"Debt-to-assets ratio of {debt_to_assets:.2f}"
        )
    if ocf is not None:
        (drivers if ocf > 0 else warnings).append(
            "Positive operating cash flow" if ocf > 0 else "Negative operating cash flow"
        )
    if altman_z is not None:
        if is_financial_sector:
            warnings.append(
                f"Altman Z-score of {altman_z} (excluded from score -- unreliable for Financial-sector companies)"
            )
        else:
            (drivers if altman_z > 2.99 else warnings).append(f"Altman Z-score of {altman_z}")
    if piotroski_f is not None:
        (drivers if piotroski_f >= 6 else warnings).append(f"Piotroski F-score of {piotroski_f}/9")

    # ---- new Section A signals, mirrored into drivers/warnings ------------
    if beneish.get("value") is not None:
        if beneish.get("flag") == 1:
            warnings.append(
                f"Beneish M-score of {beneish['value']} (above the -1.78 manipulation cutoff)"
            )
        else:
            drivers.append(f"Beneish M-score of {beneish['value']} (below manipulation cutoff)")
    if interest_coverage is not None and not is_financial_sector:
        if interest_coverage < 1.5:
            warnings.append(f"Interest coverage only {interest_coverage}x")
        elif interest_coverage < 3:
            warnings.append(f"Interest coverage thin at {interest_coverage}x")
        else:
            drivers.append(f"Interest coverage {interest_coverage}x")
    if net_debt_ebitda is not None and not is_financial_sector:
        (warnings if net_debt_ebitda > 4 else drivers).append(
            f"Net debt/EBITDA of {net_debt_ebitda}x"
        )
    if runway_months is not None and is_cash_burner:
        (warnings if runway_months < 24 else drivers).append(
            f"Cash runway of {runway_months} months at current burn"
        )
    if late_filing_count:
        warnings.append(f"{late_filing_count} late-filing notice(s) on record")
    if red_flag_count:
        warnings.append(f"{red_flag_count} red-flag 8-K event(s) in the last year")
    if dividend_cut == 1:
        warnings.append("Dividend/distribution cut vs prior four payments")
    if insider_cluster == 1:
        warnings.append("Cluster of insider open-market sales with no purchases")

    confidence = round(
        (0.5 if z_for_scoring is not None else 0.0) + (0.5 * f_completeness), 2
    )

    return {
        "ticker": ticker,
        "altman_z": altman_z,
        "altman_z2": altman_z2,
        "piotroski_f": piotroski_f,
        "distress_risk_score": risk_score,
        "risk_level": risk_level,
        "confidence": confidence,
        "primary_drivers": drivers,
        "warning_signals": warnings,
        "data_completeness": f"{int(round(f_completeness * 9))}/9",
        "beneish_m": beneish.get("value"),
        "beneish_flag": beneish.get("flag"),
        "interest_coverage": interest_coverage,
        "net_debt_ebitda": net_debt_ebitda,
        "cash_runway_months": runway_months,
        "late_filing_count": late_filing_count,
        "red_flag_8k_count": red_flag_count,
        "dividend_cut_flag": dividend_cut,
        "insider_sell_cluster": insider_cluster,
        "fundamental_health_score": health_score,
        "health_level": health_level,
        "coverage_pct": coverage,
        "components_json": json.dumps({
            "health_notes": health_notes,
            "beneish_components": beneish.get("components"),
            "beneish_ratios": beneish.get("ratios"),
            "red_flag_item_codes": red_flag_items,
            "late_filing_last_date": late_filing_last,
            "altman_z2_terms": _altman_z2_terms(current) if filings else None,
        }),
    }


def store_distress_score(cursor, result):
    cursor.execute("""
        INSERT INTO distress_scores (
            ticker, altman_z, altman_z2, piotroski_f, distress_risk_score, risk_level,
            confidence, primary_drivers, warning_signals, data_completeness,
            beneish_m, beneish_flag, interest_coverage, net_debt_ebitda,
            cash_runway_months, late_filing_count, red_flag_8k_count,
            dividend_cut_flag, insider_sell_cluster, fundamental_health_score,
            health_level, coverage_pct, components_json, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
        ON CONFLICT(ticker) DO UPDATE SET
            altman_z=excluded.altman_z,
            altman_z2=excluded.altman_z2,
            piotroski_f=excluded.piotroski_f,
            distress_risk_score=excluded.distress_risk_score,
            risk_level=excluded.risk_level,
            confidence=excluded.confidence,
            primary_drivers=excluded.primary_drivers,
            warning_signals=excluded.warning_signals,
            data_completeness=excluded.data_completeness,
            beneish_m=excluded.beneish_m,
            beneish_flag=excluded.beneish_flag,
            interest_coverage=excluded.interest_coverage,
            net_debt_ebitda=excluded.net_debt_ebitda,
            cash_runway_months=excluded.cash_runway_months,
            late_filing_count=excluded.late_filing_count,
            red_flag_8k_count=excluded.red_flag_8k_count,
            dividend_cut_flag=excluded.dividend_cut_flag,
            insider_sell_cluster=excluded.insider_sell_cluster,
            fundamental_health_score=excluded.fundamental_health_score,
            health_level=excluded.health_level,
            coverage_pct=excluded.coverage_pct,
            components_json=excluded.components_json,
            updated_at=datetime('now')
    """, (
        result["ticker"], result.get("altman_z"), result.get("altman_z2"),
        result.get("piotroski_f"),
        result.get("distress_risk_score"), result.get("risk_level"), result.get("confidence"),
        json.dumps(result.get("primary_drivers", [])),
        json.dumps(result.get("warning_signals", [])),
        result.get("data_completeness"),
        result.get("beneish_m"), result.get("beneish_flag"),
        result.get("interest_coverage"), result.get("net_debt_ebitda"),
        result.get("cash_runway_months"), result.get("late_filing_count"),
        result.get("red_flag_8k_count"), result.get("dividend_cut_flag"),
        result.get("insider_sell_cluster"), result.get("fundamental_health_score"),
        result.get("health_level"), result.get("coverage_pct"),
        result.get("components_json"),
    ))
