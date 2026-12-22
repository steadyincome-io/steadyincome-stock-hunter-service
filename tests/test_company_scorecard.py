"""Tests for company_scorecard.py -- evidence-backed company/ETF resilience cards.

No network access: benchmark/fund-meta fetchers are injected fakes. The suite
covers annual XBRL extraction, missing-data degradation, scoring direction,
insider S/P filtering, narrative quote evidence, ETF look-through and
cash-like handling, storage round-trips, rendering and validation.
"""
import json
import os
import sqlite3
import sys
from datetime import date, timedelta

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), "src"))

from stock_hunter.schema import init_db, migrate_db
from stock_hunter import company_scorecard as cs


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _db(tmp_path):
    db = str(tmp_path / "test.db")
    init_db(db)
    migrate_db(db)
    conn = sqlite3.connect(db)
    return db, conn, conn.cursor()


def _add_universe(cur, ticker, name=None, asset_type="Stock", status="active",
                  sector=None):
    cur.execute(
        "INSERT OR REPLACE INTO universe (ticker, name, asset_type, status, sector) "
        "VALUES (?, ?, ?, ?, ?)",
        (ticker, name or ticker, asset_type, status, sector),
    )


def _fake_answer(qid):
    return {
        "id": qid,
        "question": f"Question {qid}?",
        "verdict": f"Verdict for {qid}",
        "label": "moderate",
        "confidence": "medium",
        "evidence": [f"Evidence for {qid}"],
        "caveats": ["caveat"],
    }


def _fake_card(ticker, asset_type="Stock", as_of="2026-06-30"):
    answers = [_fake_answer(qid) for qid in cs.QUESTION_IDS]
    return {
        "ticker": ticker,
        "asset_type": asset_type,
        "as_of_date": as_of,
        "overall_label": "watch",
        "scores": {
            "solvency_score": 70.0,
            "durability_score": 60.0,
            "terminal_resilience_score": 55.0,
            "profitability_score": 75.0,
            "earnings_quality_score": 65.0,
            "balance_sheet_score": 70.0,
            "insider_score": 50.0,
            "concentration_risk_score": 20.0,
            "exposure_score": 80.0,
            "valuation_score": 45.0,
        },
        "confidence_pct": 80.0,
        "answers": answers,
        "exposure": {"exposures": {}},
        "evidence": {"metrics": {}},
        "top_flags": ["Flag one"],
        "model_version": cs.MODEL_VERSION,
    }


def _annual_row(**overrides):
    row = {
        "filing_date": "2025-02-15",
        "period_end_date": "2024-12-31",
        "fiscal_year": 2024,
        "revenue_usd": 100.0,
        "net_income_usd": 10.0,
        "operating_income_usd": 15.0,
        "gross_profit_usd": 45.0,
        "operating_cash_flow_usd": None,
        "capex_usd": 2.0,
        "dividends_paid_usd": 2.0,
        "eps_diluted": 2.0,
        "total_assets_usd": 200.0,
        "total_liabilities_usd": 120.0,
        "stockholders_equity_usd": 80.0,
        "total_debt_usd": 50.0,
        "cash_usd": 10.0,
        "current_assets_usd": 60.0,
        "current_liabilities_usd": 40.0,
        "retained_earnings_usd": 30.0,
        "interest_expense_usd": 3.0,
        "shares_outstanding": 5.0,
        "shares_diluted": 5.0,
        "receivables_usd": 12.0,
        "inventory_usd": 10.0,
        "ppe_usd": 40.0,
        "sga_usd": 15.0,
        "depreciation_amortization_usd": 5.0,
        "long_term_debt_current_usd": 4.0,
        "risk_score": 50,
        "concentration_risk_score": 0,
    }
    row.update(overrides)
    return row


# ---------------------------------------------------------------------------
# annual XBRL history extraction
# ---------------------------------------------------------------------------
def _entry(end, val, form="10-K", start=None, filed="2025-02-01"):
    e = {"end": end, "val": val, "form": form, "filed": filed}
    if start:
        e["start"] = start
    return e


def test_extract_annual_history_filters_flows_forms_and_uses_latest_filing():
    facts = {"facts": {"us-gaap": {
        "Revenues": {"units": {"USD": [
            _entry("2023-12-31", 100.0, start="2023-01-01"),
            _entry("2024-12-31", 125.0, form="10-Q", start="2024-01-01"),
        ]}},
        # Renamed revenue tag reaches the latest fiscal year, so it must win
        # over the older Revenues tag rather than splicing them together.
        "RevenueFromContractWithCustomerExcludingAssessedTax": {"units": {"USD": [
            _entry("2023-12-31", 100.0, start="2023-01-01"),
            _entry("2024-12-31", 120.0, start="2024-01-01", filed="2025-02-01"),
            _entry("2024-12-31", 121.0, form="10-K/A", start="2024-01-01",
                   filed="2025-04-01"),
            # Quarterly duration must be ignored for annual flows.
            _entry("2024-09-30", 30.0, start="2024-07-01"),
        ]}},
        "NetIncomeLoss": {"units": {"USD": [
            _entry("2024-12-31", 10.0, start="2024-01-01"),
            # A 370-day period is allowed (340-386), 400 days is not.
            _entry("2025-01-05", 99.0, start="2024-01-01"),
            _entry("2025-02-04", 98.0, start="2024-01-01"),
        ]}},
        "CommonStockSharesOutstanding": {"units": {"shares": [
            # "50" means 50 million shares; larger values are left as shares.
            _entry("2024-12-31", 50.0),
            _entry("2023-12-31", 250_000.0),
        ]}},
        "Assets": {"units": {"USD": [
            _entry("2023-12-31", 190.0),
            _entry("2024-12-31", 200.0),
        ]}},
    }}}
    h = cs.extract_annual_history(facts)
    assert h["revenue"] == {"2023-12-31": 100.0, "2024-12-31": 121.0}
    # The 370-day period is kept; the 400-day period is not a fiscal year.
    assert h["net_income"]["2024-12-31"] == 10.0
    assert h["net_income"]["2025-01-05"] == 99.0
    assert "2025-02-04" not in h["net_income"]
    assert "2024-09-30" not in h["revenue"]
    assert h["shares_outstanding"]["2024-12-31"] == 50_000_000.0
    assert h["shares_outstanding"]["2023-12-31"] == 250_000.0
    assert h["total_assets"] == {"2023-12-31": 190.0, "2024-12-31": 200.0}


def test_extract_annual_history_caps_years_and_handles_empty_payload():
    entries = [
        _entry(f"{y}-12-31", float(100 + y - 2015), start=f"{y}-01-01",
               filed=f"{y + 1}-02-01")
        for y in range(2015, 2022)
    ]
    facts = {"facts": {"us-gaap": {"Revenues": {"units": {"USD": entries}}}}}
    h = cs.extract_annual_history(facts, max_years=3)
    assert sorted(h["revenue"]) == ["2019-12-31", "2020-12-31", "2021-12-31"]
    assert cs.extract_annual_history({}) == {}
    assert cs.extract_annual_history({"facts": {}}) == {}


# ---------------------------------------------------------------------------
# metrics assembly + missing data
# ---------------------------------------------------------------------------
def test_build_company_metrics_fills_missing_fields_only_from_same_fiscal_year():
    row = _annual_row()
    history = {
        "revenue": {"2024-12-31": 100.0, "2023-12-31": 90.0},
        "net_income": {"2024-12-31": 10.0, "2023-12-31": 9.0},
        "operating_income": {"2024-12-31": 15.0, "2023-12-31": 12.0},
        "ocf": {"2024-12-31": 12.0, "2019-12-31": 999.0},
        "gross_profit": {"2024-12-31": 45.0, "2023-12-31": 38.0},
        "receivables": {"2024-12-31": 12.0, "2023-12-31": 10.0},
    }
    m = cs.build_company_metrics("TEST", [row], history, sector="Technology")
    assert "ocf" in m["history_filled"]
    assert m["ocf"] == 12.0
    assert m["fcf"] == 10.0
    assert m["net_margin"] == pytest.approx(0.10)
    assert m["fcf_margin"] == pytest.approx(0.10)
    assert m["rev_yoy"] == pytest.approx(100.0 / 90.0 - 1.0)
    assert m["net_debt"] == 40.0
    assert m["debt_to_assets"] == pytest.approx(0.25)

    # A history observation more than ~400 days away from the row end must
    # not be spliced in as the current fiscal year (here only 2019 exists).
    stale = cs.build_company_metrics("TEST", [row], {"ocf": {"2019-12-31": 999.0}})
    assert stale["ocf"] is None
    assert stale["fcf"] is None
    assert "ocf" not in stale["history_filled"]


def test_build_company_metrics_degrades_missing_data_to_none():
    sparse = _annual_row(
        revenue_usd=50.0, net_income_usd=None, operating_cash_flow_usd=None,
        capex_usd=None, total_debt_usd=None, cash_usd=None,
        current_assets_usd=None, current_liabilities_usd=None,
        dividends_paid_usd=None, gross_profit_usd=None,
    )
    m = cs.build_company_metrics("TEST", [sparse], {})
    assert m["revenue"] == 50.0
    assert m["net_margin"] is None
    assert m["fcf"] is None
    assert m["current_ratio"] is None
    assert m["payout_fcf"] is None
    assert m["roe"] is None
    assert m["history_filled"] == []


def test_build_company_metrics_history_only_and_empty():
    assert cs.build_company_metrics("TEST", [], {}) is None
    hist = {
        "revenue": {"2024-12-31": 100.0},
        "total_assets": {"2024-12-31": 200.0},
        "ocf": {"2024-12-31": 12.0},
        "capex": {"2024-12-31": 2.0},
    }
    m = cs.build_company_metrics("TEST", [], hist)
    assert m["revenue"] == 100.0
    assert m["fcf"] == 10.0
    assert m["period_end"] == "2024-12-31"


# ---------------------------------------------------------------------------
# scoring direction
# ---------------------------------------------------------------------------
def test_profitability_score_rises_with_margins_and_returns():
    strong = {
        "net_margin": 0.25, "op_margin": 0.22, "roic": 0.20, "roe": 0.30,
        "ocf_margin": 0.25, "fcf_margin": 0.18,
    }
    weak = {
        "net_margin": -0.05, "op_margin": 0.01, "roic": -0.02, "roe": -0.10,
        "ocf_margin": 0.01, "fcf_margin": -0.02,
    }
    hi, hi_cov = cs.score_profitability(strong)
    lo, lo_cov = cs.score_profitability(weak)
    assert hi > lo
    assert hi_cov == pytest.approx(1.0)
    assert lo_cov == pytest.approx(1.0)
    assert cs.score_profitability({}) == (None, 0.0)


def test_balance_sheet_score_rises_with_lower_leverage():
    strong = cs.score_balance_sheet(
        {"debt_to_assets": 0.15, "current_ratio": 2.2, "cash_to_debt": 0.6},
        {"net_debt_ebitda": 0.5, "interest_coverage": 10.0},
    )
    weak = cs.score_balance_sheet(
        {"debt_to_assets": 0.75, "current_ratio": 0.9, "cash_to_debt": 0.02},
        {"net_debt_ebitda": 5.5, "interest_coverage": 1.2},
    )
    assert strong[0] > weak[0]


def test_payout_score_penalises_high_payout_and_neutral_without_dividend():
    covered, _ = cs.score_payout({"dividends_paid": 100.0, "fcf": 200.0, "payout_fcf": 0.5})
    stretched, _ = cs.score_payout({"dividends_paid": 100.0, "fcf": 80.0, "payout_fcf": 1.25})
    assert covered > stretched
    neutral, basis = cs.score_payout({"dividends_paid": None})
    assert neutral == 70.0
    assert "no dividend" in basis
    assert cs.score_payout({"dividends_paid": 10.0})[0] is None


def test_structural_flags_and_exposure_burden():
    healthy = cs.score_structural_flags({"equity": 100.0, "ocf": 20.0,
                                         "interest_coverage_calc": 8.0,
                                         "rev_cagr_3y": 0.05, "net_debt": -10.0})
    weak = cs.score_structural_flags({"equity": -5.0, "ocf": -3.0,
                                      "interest_coverage_calc": 1.0,
                                      "rev_cagr_3y": -0.1, "net_debt": 100.0})
    assert healthy > weak
    assert cs.score_structural_flags({}) is None

    calm = {k: {"mention_count": 0} for k in cs.EXPOSURE_DEFINITIONS}
    noisy = {k: {"mention_count": 7} for k in cs.EXPOSURE_DEFINITIONS}
    calm_score, calm_high, _, _ = cs.exposure_burden(calm)
    noisy_score, noisy_high, _, _ = cs.exposure_burden(noisy)
    assert calm_score > noisy_score
    assert not calm_high and len(noisy_high) >= 1


def test_overall_label_rules():
    assert cs.overall_label_from_scores(80, 70, 65) == "resilient"
    assert cs.overall_label_from_scores(30, 70, 70) == "fragile"
    assert cs.overall_label_from_scores(70, 30, 70) == "fragile"
    assert cs.overall_label_from_scores(60, 70, 70) == "watch"
    assert cs.overall_label_from_scores(None, None, None) == "insufficient"
    # Stored "Material solvency concerns" does not override healthy lens scores.
    assert cs.overall_label_from_scores(
        70, 65, 60, {"risk_level": "Material solvency concerns"}) == "resilient"
    # ...but does force fragile when solvency is unavailable or weak.
    assert cs.overall_label_from_scores(
        None, 70, 70, {"risk_level": "Material solvency concerns"}) == "fragile"


def test_scoring_insider_direction_and_neutral():
    buy_heavy = {"windows": {"180": {"sales_usd": 0.0, "purchases_usd": 100.0,
                                    "distinct_sellers": 0, "distinct_buyers": 2,
                                    "n_sales": 0, "n_purchases": 2}}}
    sell_heavy = {"windows": {"180": {"sales_usd": 100.0, "purchases_usd": 0.0,
                                     "distinct_sellers": 4, "distinct_buyers": 0,
                                     "n_sales": 4, "n_purchases": 0}}}
    quiet = {"windows": {"180": {"sales_usd": 0.0, "purchases_usd": 0.0},
                         "365": {"sales_usd": 0.0, "purchases_usd": 0.0}}}
    buy_score, _ = cs.score_insider(buy_heavy)
    sell_score, _ = cs.score_insider(sell_heavy)
    quiet_score, quiet_conf = cs.score_insider(quiet)
    assert buy_score > quiet_score > sell_score
    assert quiet_conf == "low"
    assert cs.score_insider(None) == (None, "low")


def test_concentration_risk_scores_higher_when_more_concentrated():
    exposures = {
        "customer_concentration": {"mention_count": 6},
        "supplier_concentration": {"mention_count": 4},
        "geographic_concentration": {"mention_count": 5},
    }
    noisy, basis = cs.score_concentration_risk(0, exposures)
    calm, _ = cs.score_concentration_risk(0, {})
    assert calm is None  # no disclosure is not evidence of diversification
    assert noisy is not None
    stored, stored_basis = cs.score_concentration_risk(90, exposures)
    assert stored == 90.0
    assert "stored" in stored_basis
    assert stored_basis != basis  # stored tag wins over narrative index


def test_revenue_shock_stress_includes_fcf_runway_and_24m_debt():
    metrics = {
        "revenue": 100.0,
        "operating_income": 20.0,
        "ocf": 18.0,
        "capex": 5.0,
        "cash": 20.0,
        "dol": 1.5,
        "interest_expense_abs": 4.0,
        "debt_due_24m": 25.0,
    }
    stress = cs.compute_revenue_shock_stress(metrics)
    assert stress["available"] is True
    assert stress["stressed_revenue"] == pytest.approx(70.0)
    assert stress["stressed_operating_income"] == pytest.approx(11.0)
    assert stress["stressed_ocf"] == pytest.approx(9.0)
    assert stress["stressed_fcf"] == pytest.approx(4.0)
    assert stress["stress_interest_coverage"] == pytest.approx(2.75)
    assert stress["residual_cash_24m"] == pytest.approx(3.0)

    concentrated_lt = {
        "available": True, "max_holding_share_pct": 25.0,
        "top10_weight_pct": 80.0, "top_country_weight_pct": 95.0,
    }
    diversified_lt = {
        "available": True, "max_holding_share_pct": 2.0,
        "top10_weight_pct": 15.0, "top_country_weight_pct": 20.0,
    }
    hi, _ = cs.score_etf_concentration(concentrated_lt)
    lo, _ = cs.score_etf_concentration(diversified_lt)
    assert hi > lo
    assert cs.score_etf_concentration({"available": False})[0] is None


# ---------------------------------------------------------------------------
# insider profile + narrative exposure scanning
# ---------------------------------------------------------------------------
def test_insider_profile_only_counts_open_market_sales_and_purchases(tmp_path):
    db, conn, cur = _db(tmp_path)
    _add_universe(cur, "TEST")
    as_of = date(2026, 6, 30)

    def d(days_ago):
        return (as_of - timedelta(days=days_ago)).isoformat()

    rows = [
        ("TEST", d(10), d(12), "Seller A", "CEO", "S", "Sale", 100, 10.0, 1000.0),
        ("TEST", d(200), d(205), "Seller B", "CFO", "S", "Sale", 50, 10.0, 500.0),
        ("TEST", d(30), d(31), "Buyer A", "Director", "P", "Purchase", 30, 10.0, 300.0),
        ("TEST", d(5), d(6), "Grant A", "CEO", "A", "Grant", 999, 0.0, 9999.0),
        ("TEST", d(5), d(6), "Exercise A", "CFO", "M", "Option Exercise", 888, 0.0, 8888.0),
        ("TEST", d(5), d(6), "Tax A", "CFO", "F", "Tax Withholding", 777, 0.0, 7777.0),
        # Missing code falls back to transaction_type text.
        ("TEST", d(20), d(21), "Seller C", None, None, "Sale", 10, 10.0, 100.0),
    ]
    cur.executemany(
        """INSERT INTO insider_trades
           (ticker, trade_date, filing_date, insider_name, title, code,
            transaction_type, shares, price_per_share, total_value)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        rows,
    )
    conn.commit()

    p = cs.compute_insider_profile(cur, "TEST", as_of=as_of)
    w90 = p["windows"]["90"]
    assert w90["sales_usd"] == pytest.approx(1100.0)  # S 1000 + no-code Sale 100
    assert w90["purchases_usd"] == pytest.approx(300.0)
    assert w90["n_sales"] == 2
    assert w90["n_purchases"] == 1
    assert w90["distinct_sellers"] == 2
    assert w90["distinct_buyers"] == 1
    assert w90["other_tx"] == 3  # A, M, F excluded from signal
    assert p["windows"]["180"]["sales_usd"] == pytest.approx(1100.0)
    assert p["windows"]["365"]["sales_usd"] == pytest.approx(1600.0)
    assert p["latest_trade_date"] == d(5)

    score, conf = cs.score_insider(p)
    assert score < 50.0
    assert conf == "high"  # 6 signal trades
    conn.close()


def test_scan_exposures_returns_counts_and_quoted_sentences():
    texts = [
        ("10-K business (2026-02-01)",
         "Our Europe, Middle East and Africa segment sells beverages."),
        ("10-K risk factors (2026-02-01)",
         "A housing downturn and higher mortgage rates could reduce demand. "
         "We depend on a limited number of suppliers for raw materials. "
         "China tariffs and export controls may disrupt our supply chain."),
        ("10-K MD&A (2026-02-01)",
         "Sales in China declined. Logistics costs and input costs rose."),
    ]
    res = cs.scan_exposures(texts, max_quotes=2)
    # A plain geographic segment mention must not count as war exposure.
    assert res["war_geopolitical"]["mention_count"] == 0
    for key in cs.EXPOSURE_DEFINITIONS:
        assert key in res
        assert isinstance(res[key]["mention_count"], int)
        assert len(res[key]["quotes"]) <= 2
    assert res["housing"]["mention_count"] >= 1
    assert any("housing" in q["quote"].lower() or "mortgage" in q["quote"].lower()
               for q in res["housing"]["quotes"])
    assert res["supply_chain"]["mention_count"] >= 2
    assert res["china_asia"]["mention_count"] >= 2
    assert res["tariffs_trade"]["mention_count"] >= 1
    assert res["supplier_concentration"]["mention_count"] >= 1
    for q in res["housing"]["quotes"]:
        assert q["source"].startswith("10-K")
        assert q["quote"]
    # Empty input still returns the full key shape with zero counts.
    empty = cs.scan_exposures([])
    assert all(v["mention_count"] == 0 and v["quotes"] == [] for v in empty.values())


# ---------------------------------------------------------------------------
# dividend history
# ---------------------------------------------------------------------------
def test_dividend_history_trailing_four_comparison_and_as_of_cutoff(tmp_path):
    db, conn, cur = _db(tmp_path)
    _add_universe(cur, "ETF")
    payments = [
        ("2024-03-20", 0.20), ("2024-06-20", 0.20), ("2024-09-20", 0.20),
        ("2024-12-20", 0.20),
        ("2025-03-20", 0.25), ("2025-06-20", 0.25), ("2025-09-20", 0.25),
        ("2025-12-20", 0.25),
        ("2026-03-20", 0.30),  # after as_of 2026-01-15 -> ignored
    ]
    cur.executemany(
        "INSERT INTO dividend_history (ticker, ex_date, amount_per_share) VALUES (?, ?, ?)",
        [("ETF", d, a) for d, a in payments],
    )
    conn.commit()
    prof = cs.dividend_history_profile(cur, "ETF", as_of="2026-01-15")
    assert prof["available"] is True
    assert prof["payments"] == 8
    assert prof["trailing_4_distributions"] == pytest.approx(1.00)
    assert prof["prior_4_distributions"] == pytest.approx(0.80)
    assert prof["trailing_4_change_pct"] == pytest.approx(25.0)
    assert prof["annual_growth_years"] >= 1
    assert prof["latest_amount"] == pytest.approx(0.25)
    assert cs.dividend_history_profile(cur, "NONE") == {"available": False}
    conn.close()


# ---------------------------------------------------------------------------
# ETF look-through + scores + answers
# ---------------------------------------------------------------------------
def _etf_fixture(tmp_path):
    db, conn, cur = _db(tmp_path)
    _add_universe(cur, "NVDA", "NVIDIA Corporation", sector="Technology")
    _add_universe(cur, "AAPL", "Apple Inc.", sector="Technology")
    _add_universe(cur, "TESTETF", "Test ETF", "ETF")
    cur.executemany(
        """INSERT INTO etf_holdings
           (ticker, filing_date, holding_name, weight_pct, asset_category, country)
           VALUES (?, ?, ?, ?, ?, ?)""",
        [
            # Older filing must be ignored in favour of the latest date.
            ("TESTETF", "2026-03-31", "Old Holding", 100.0, "EC", "US"),
            ("TESTETF", "2026-06-30", "NVIDIA CORP", 30.0, "EC", "US"),
            ("TESTETF", "2026-06-30", "Apple Inc.", 20.0, "EC", "US"),
            ("TESTETF", "2026-06-30", "Unmatched Foreign Co", 10.0, "EC", "TW"),
            ("TESTETF", "2026-06-30", "BlackRock Funds III", 40.0, "STIV", "US"),
            ("TESTETF", "2026-06-30", "Cash collateral", 0.0, "STIV", "US"),
        ],
    )
    conn.commit()
    return db, conn, cur


def test_etf_lookthrough_excludes_cash_like_and_normalises_equity(tmp_path):
    db, conn, cur = _etf_fixture(tmp_path)
    lt = cs.compute_etf_lookthrough(cur, "TESTETF")
    assert lt["available"] is True
    assert lt["filing_date"] == "2026-06-30"
    assert lt["n_equity_issuers"] == 3
    assert lt["cash_weight_pct"] == pytest.approx(40.0)
    assert lt["equity_weight_pct"] == pytest.approx(60.0)
    assert lt["max_holding_share_pct"] == pytest.approx(50.0)  # 30 / 60 equity
    assert lt["top10_weight_pct"] == pytest.approx(100.0)
    assert lt["matched_issuer_count"] == 2
    assert lt["matched_weight_pct"] == pytest.approx(50.0 / 60.0 * 100.0, abs=0.01)
    top = {h["holding_name"]: h for h in lt["top_holdings"]}
    assert top["NVIDIA CORP"]["matched_ticker"] == "NVDA"
    assert top["Apple Inc."]["matched_ticker"] == "AAPL"
    assert top["NVIDIA CORP"]["share_of_equity_pct"] == pytest.approx(50.0)
    assert top["NVIDIA CORP"]["sector"] == "Technology"
    assert top["Unmatched Foreign Co"]["matched_ticker"] is None
    assert lt["country_weights_pct"]["US"] == pytest.approx(50.0 / 60.0 * 100.0, abs=0.01)
    assert lt["country_weights_pct"]["TW"] == pytest.approx(10.0 / 60.0 * 100.0, abs=0.01)
    assert lt["greater_china_weight_pct"] == pytest.approx(10.0 / 60.0 * 100.0, abs=0.01)
    assert lt["asia_weight_pct"] == pytest.approx(10.0 / 60.0 * 100.0, abs=0.01)
    assert lt["keyword_weights_pct"]["ai_semis"] == pytest.approx(50.0 / 60.0 * 100.0, abs=0.01)
    assert lt["sector_weights_pct"]["Technology"] == pytest.approx(50.0 / 60.0 * 100.0, abs=0.01)
    assert cs.compute_etf_lookthrough(cur, "MISSING") == {
        "available": False, "reason": "no etf_holdings rows"}
    conn.close()


def test_etf_scoring_semantics():
    meta_big_old = {
        "fund_name": "Big Old Fund", "fund_family": "BigCo", "category": "Large Blend",
        "expense_ratio_pct": 0.05, "total_assets_usd": 50e9, "inception_date": "1995-01-01",
        "beta_3y": 1.0,
    }
    meta_small_young = {
        "fund_name": "Small New Fund", "fund_family": "SmallCo", "category": "Niche",
        "expense_ratio_pct": 1.10, "total_assets_usd": 0.1e9, "inception_date": "2024-01-01",
        "beta_3y": 1.0,
    }
    look = {"available": True, "n_equity_issuers": 500, "max_holding_share_pct": 4.0,
            "top10_weight_pct": 20.0, "top_country_weight_pct": 40.0}
    age_big, age_small = 30.0, 2.0
    assert cs.score_etf_solvency(meta_big_old, look, {}, age_big)[0] > \
        cs.score_etf_solvency(meta_small_young, {"n_equity_issuers": 5}, {}, age_small)[0]

    market_good = {"return_1y_pct": 18.0, "return_3y_pct": 60.0}
    market_bad = {"return_1y_pct": -5.0, "return_3y_pct": 5.0}
    spy = {"1y": 12.0, "3y": 35.0}
    assert cs.score_etf_profitability(meta_big_old, market_good, spy, 1.8)[0] > \
        cs.score_etf_profitability(meta_small_young, market_bad, spy, 0.2)[0]

    div_good = {"available": True, "trailing_4_change_pct": 8.0}
    div_bad = {"available": True, "trailing_4_change_pct": -25.0}
    assert cs.score_etf_durability(meta_big_old, look, market_good, div_good, spy,
                                   age_big, {})[0] > \
        cs.score_etf_durability(meta_small_young, look, market_bad, div_bad, spy,
                                age_small, {})[0]

    # Leveraged products carry structural decay risk and are flagged/penalised.
    lev = dict(meta_big_old, fund_name="UltraPro Leveraged 3X Fund",
               category="Trading--Leveraged Equity")
    assert cs._etf_leveraged(lev) is True
    assert cs._etf_leveraged(meta_big_old) is False
    calmer = dict(market_good, realized_vol_1y_pct=18.0, max_drawdown_5y_pct=-25.0)
    base_term, _ = cs.score_etf_terminal(look, calmer, meta_big_old, age_big, 20.0)
    lev_term, _ = cs.score_etf_terminal(look, calmer, lev, age_big, 20.0)
    assert lev_term < base_term


def test_etf_valuation_percentile_and_own_history():
    start = date(2025, 1, 1)
    # Flat around 100 then rising to 150: current price is near the top of
    # its range, so the "cheapness" score should be low.
    closes = {}
    for i in range(300):
        d = (start + timedelta(days=i)).isoformat()
        closes[d] = 100.0 + (50.0 * i / 299.0)
    score, cov, ctx = cs.score_etf_valuation(closes, start + timedelta(days=299))
    assert cov == 1.0
    assert ctx["price_percentile_5y"] >= 99.0
    assert score < 5.0
    assert cs.score_etf_valuation({}, start)[0] is None


def test_build_etf_answers_covers_all_questions_with_substitute_semantics():
    meta = {
        "fund_name": "Big Tech ETF", "fund_family": "BigCo", "category": "Technology",
        "expense_ratio_pct": 0.18, "total_assets_usd": 50e9, "inception_date": "1999-03-10",
        "beta_3y": 1.2, "dividend_yield_pct": 0.6,
    }
    lt = {
        "available": True, "filing_date": "2026-06-30", "n_equity_issuers": 100,
        "cash_weight_pct": 0.2, "derivative_weight_pct": 0.0,
        "max_holding_share_pct": 15.0, "top10_weight_pct": 60.0, "top25_weight_pct": 80.0,
        "matched_issuer_count": 70, "matched_weight_pct": 90.0,
        "top_country": "US", "top_country_weight_pct": 97.0,
        "greater_china_weight_pct": 1.0, "asia_weight_pct": 2.0,
        "top_holdings": [
            {"holding_name": "NVIDIA CORP", "weight_pct": 15.0,
             "share_of_equity_pct": 15.0, "country": "US", "matched_ticker": "NVDA",
             "matched_name": "NVIDIA Corporation", "match_method": "exact",
             "sector": "Technology"},
            {"holding_name": "Apple Inc.", "weight_pct": 12.0,
             "share_of_equity_pct": 12.0, "country": "US", "matched_ticker": "AAPL",
             "matched_name": "Apple Inc.", "match_method": "exact",
             "sector": "Technology"},
        ],
        "country_weights_pct": {"US": 97.0, "TW": 1.0},
        "sector_weights_pct": {"Technology": 95.0},
        "keyword_weights_pct": {"housing": 0.0, "oil_energy": 0.0, "defense": 0.0,
                                "ai_semis": 30.0},
    }
    market = {
        "beta_spy": 1.1, "beta_qqq": 1.0, "beta_smh": 1.3, "beta_housing": 0.1,
        "beta_oil": 0.15, "beta_defense": 0.05, "realized_vol_1y_pct": 22.0,
        "max_drawdown_1y_pct": -15.0, "max_drawdown_5y_pct": -35.0,
        "return_1y_pct": 20.0, "return_3y_pct": 70.0,
    }
    scores = {
        "solvency_score": 90.0, "durability_score": 70.0,
        "terminal_resilience_score": 60.0, "profitability_score": 70.0,
        "earnings_quality_score": None, "balance_sheet_score": None,
        "insider_score": None, "concentration_risk_score": 50.0,
        "valuation_score": 20.0, "as_of_date": "2026-06-30",
    }
    div = {
        "available": True, "payments": 40, "ttm_distributions": 0.75,
        "prior_ttm_distributions": 0.70, "ttm_change_pct": 7.1,
        "trailing_4_distributions": 0.76, "prior_4_distributions": 0.70,
        "trailing_4_change_pct": 8.6, "annual_growth_years": 3,
        "latest_amount": 0.20,
    }
    reports = {
        "latest": {"filing_date": "2026-06-30", "net_assets": 50e9},
        "prior": {"filing_date": "2025-06-30", "net_assets": 40e9},
    }
    answers = cs.build_etf_answers(
        "TESTETF", meta, lt, market, scores, div, reports,
        {"1y": 12.0, "3y": 35.0}, 0.80,
        {"price_percentile_5y": 90.0, "sma200_premium_pct": 8.0,
         "price": 500.0, "price_as_of": "2026-06-30"},
    )
    ids = [a["id"] for a in answers]
    assert ids == cs.QUESTION_IDS
    assert len(set(ids)) == 20
    by_id = {a["id"]: a for a in answers}
    for a in answers:
        assert a["verdict"] and a["evidence"], a["id"]
    assert by_id["q1_bankruptcy"]["label"] in ("resilient", "watch", "fragile")
    assert "do not go bankrupt" in by_id["q1_bankruptcy"]["verdict"]
    assert by_id["q5_insider_selling"]["label"] == "not_applicable"
    assert "Not applicable" in by_id["q5_insider_selling"]["evidence"][0]
    assert by_id["a10_dilution_sbc"]["label"] == "not_applicable"
    assert by_id["a11_refinancing_wall"]["label"] in ("low", "moderate", "high")
    assert by_id["q6_profitability"]["label"] in ("high", "moderate", "low")
    assert by_id["a2_dividend_buyback_safety"]["label"] in (
        "safe", "covered", "tight", "at_risk", "no_distribution", "insufficient")
    assert by_id["a8_valuation"]["label"] == "expensive"
    assert by_id["a9_balance_sheet_direction"]["label"] == "strengthening"
    assert by_id["q2_housing_exposure"]["label"] == "low"
    assert by_id["q4_war_oil_exposure"]["label"] == "low"
    assert by_id["a6_ai_capex_exposure"]["label"] == "high"
    assert by_id["a5_concentration"]["label"] == "moderate"

    lev_meta = dict(meta, fund_name="UltraPro Leveraged 3X Fund",
                    category="Trading--Leveraged Equity")
    lev_answers = {a["id"]: a for a in cs.build_etf_answers(
        "LEV", lev_meta, lt, market, scores, div, reports,
        {"1y": 12.0, "3y": 35.0}, 0.80, {"price_percentile_5y": 50.0})}
    assert lev_answers["a11_refinancing_wall"]["label"] == "high"
    assert lev_answers["q1c_terminal_5_10y"]["verdict"].endswith("(concentration risk 50.0/100; leveraged product).")

    # When look-through matches only a sliver of equity weight, sector-based
    # answers must drop to low confidence and state the coverage caveat.
    thin = dict(lt, matched_weight_pct=8.0)
    thin_answers = {a["id"]: a for a in cs.build_etf_answers(
        "THIN", meta, thin, market, scores, div, reports,
        {"1y": 12.0, "3y": 35.0}, 0.80, {"price_percentile_5y": 50.0})}
    assert thin_answers["q3_supply_chain_exposure"]["confidence"] == "low"
    assert "8.0% of equity weight" in thin_answers["q3_supply_chain_exposure"]["caveats"][0]


def test_build_ef_answers_handles_missing_data_without_crashing():
    answers = cs.build_etf_answers(
        "EMPTY", {}, {"available": False}, {}, {}, {"available": False},
        {"latest": {}, "prior": {}}, {}, None, {},
    )
    assert [a["id"] for a in answers] == cs.QUESTION_IDS
    for a in answers:
        assert a["verdict"]
        assert a["evidence"]
    by_id = {a["id"]: a for a in answers}
    assert by_id["q2_housing_exposure"]["label"] == "insufficient"
    assert by_id["q6_profitability"]["label"] == "insufficient"
    assert by_id["a9_balance_sheet_direction"]["label"] == "insufficient"


def test_confidence_adjustments_multiply_and_record_notes():
    pct, notes = cs._apply_confidence_adjustments(
        100.0, [("narrative proxy", 0.85), ("truncated", 0.95)])
    assert pct == pytest.approx(80.8)
    assert notes == ["x0.85 narrative proxy", "x0.95 truncated"]
    assert cs._apply_confidence_adjustments(0.0, [("narrative proxy", 0.85)]) == (0.0, [])


def test_fmt_opt_never_renders_none():
    assert cs._fmt_opt(None) == "n/a"
    assert cs._fmt_opt(7.0) == "7"
    assert cs._fmt_opt(1.2345, 2) == "1.23"
    assert cs._fmt_opt("Healthy") == "Healthy"


def test_compute_etf_scorecard_sparse_db_returns_complete_card(tmp_path):
    db, conn, cur = _etf_fixture(tmp_path)
    card = cs.compute_etf_scorecard(cur, "TESTETF", as_of="2026-06-30")
    assert card["ticker"] == "TESTETF"
    assert card["asset_type"] == "ETF"
    assert len(card["answers"]) == 20
    assert card["answers"][0]["evidence"]
    assert card["scores"]["earnings_quality_score"] is None
    assert card["scores"]["balance_sheet_score"] is None
    assert card["scores"]["insider_score"] is None
    assert card["overall_label"] in ("resilient", "watch", "fragile", "insufficient")
    # Confidence never reaches 100% for a proxy-based card, and the discount
    # reasons are stored on the card.
    assert card["confidence_pct"] <= 90.0
    if card["confidence_pct"] > 0:
        assert any("keyword-based" in n for n in card["evidence"]["confidence_notes"])
    else:
        assert card["evidence"]["confidence_notes"] == []
    conn.close()


# ---------------------------------------------------------------------------
# company scorecard sparse DB end-to-end
# ---------------------------------------------------------------------------
def test_compute_company_scorecard_sparse_db_returns_complete_card(tmp_path):
    db, conn, cur = _db(tmp_path)
    _add_universe(cur, "TEST", "Test Corp", "Stock", sector="Industrials")
    card = cs.compute_company_scorecard(cur, "TEST", as_of="2026-06-30")
    assert card is not None
    assert card["asset_type"] == "Stock"
    assert len(card["answers"]) == 20
    assert card["answers"][0]["evidence"]
    assert card["overall_label"] == "insufficient"
    assert card["scores"]["solvency_score"] is None
    # Missing history must never be filled with fabricated numbers.
    assert card["evidence"]["metrics"].get("revenue") is None
    assert card["confidence_pct"] == 0.0
    conn.close()


# ---------------------------------------------------------------------------
# market analytics + benchmark loading
# ---------------------------------------------------------------------------
def test_returns_exclude_corporate_action_artefacts():
    closes = {f"2026-01-{i:02d}": 100.0 + i for i in range(1, 11)}
    # A 50% drop followed by a 112% rebound creates two non-trading artefacts.
    closes["2026-01-05"] = closes["2026-01-04"] * 0.5
    rets = cs._returns_from_closes(closes)
    assert "2026-01-05" not in rets
    assert "2026-01-06" not in rets
    assert len(rets) == 7
    assert all(abs(r) < cs.CORP_ACTION_MOVE_PCT for r in rets.values())


def test_benchmark_loader_prefers_fetched_table_exclusively(tmp_path):
    db, conn, cur = _db(tmp_path)
    cur.executemany(
        "INSERT INTO price_history (ticker, trade_date, close_price) VALUES (?, ?, ?)",
        [("SPY", "2026-01-02", 400.0), ("SPY", "2026-01-05", 401.0)],
    )
    cur.executemany(
        "INSERT INTO scorecard_benchmarks (benchmark, trade_date, close_price, source) "
        "VALUES (?, ?, ?, 'test')",
        [("SPY", "2026-01-02", 500.0), ("SPY", "2026-01-05", 505.0)],
    )
    conn.commit()
    loaded = cs.load_benchmark_series(cur, symbols=("SPY",))
    assert loaded["SPY"] == {"2026-01-02": 500.0, "2026-01-05": 505.0}
    # Without the fetched table row, price_history is the fallback.
    cur.execute("DELETE FROM scorecard_benchmarks WHERE benchmark = 'SPY'")
    conn.commit()
    fallback = cs.load_benchmark_series(cur, symbols=("SPY",))
    assert fallback["SPY"] == {"2026-01-02": 400.0, "2026-01-05": 401.0}
    conn.close()


def test_refresh_benchmark_and_fund_meta_with_injected_fetchers(tmp_path):
    db, conn, cur = _db(tmp_path)
    _add_universe(cur, "QQQ", "Invesco QQQ", "ETF")
    _add_universe(cur, "KO", "Coca-Cola", "Stock")

    def bench_fetcher(symbol, period="5y"):
        return {"2026-01-02": 100.0, "2026-01-05": 101.0}

    counts = cs.refresh_benchmark_prices(cur, symbols=("SPY", "XLE"), fetcher=bench_fetcher)
    assert counts == {"SPY": 2, "XLE": 2}

    info = {
        "longName": "Invesco QQQ Trust", "fundFamily": "Invesco",
        "category": "Large Growth", "netExpenseRatio": 0.18, "totalAssets": 500e9,
        "dividendYield": 0.6, "fundInceptionDate": 921024000, "beta3Year": 1.2,
        "navPrice": 550.0,
    }
    called = []

    def fund_fetcher(ticker):
        called.append(ticker)
        return info

    written = cs.refresh_etf_fund_meta(cur, tickers=["QQQ"], fetcher=fund_fetcher)
    assert written == 1
    assert called == ["QQQ"]
    meta = cs.load_etf_fund_meta(cur, "QQQ")
    assert meta["fund_name"] == "Invesco QQQ Trust"
    assert meta["expense_ratio_pct"] == 0.18
    assert meta["total_assets_usd"] == 500e9
    assert meta["inception_date"] == "1999-03-10"
    assert meta["beta_3y"] == 1.2
    assert meta["nav_price"] == 550.0
    assert meta["source"] == "yfinance"
    # Idempotent upsert replaces the row rather than duplicating.
    cs.refresh_etf_fund_meta(cur, tickers=["QQQ"],
                             fetcher=lambda t: dict(info, totalAssets=600e9))
    assert cur.execute("SELECT COUNT(*) FROM etf_fund_meta").fetchone()[0] == 1
    assert cs.load_etf_fund_meta(cur, "QQQ")["total_assets_usd"] == 600e9
    conn.close()


# ---------------------------------------------------------------------------
# storage + refresh orchestration
# ---------------------------------------------------------------------------
def test_store_and_load_scorecard_roundtrip_and_upsert(tmp_path):
    db, conn, cur = _db(tmp_path)
    card = _fake_card("TEST", "Stock", "2026-06-30")
    cs.store_company_scorecard(cur, card)
    cs.store_company_scorecard(cur, card)  # idempotent upsert
    loaded = cs.load_scorecards(cur)
    assert len(loaded) == 1
    rec = loaded[0]
    assert rec["ticker"] == "TEST"
    assert rec["overall_label"] == "watch"
    assert rec["solvency_score"] == 70.0
    assert rec["scores"]["valuation_score"] == 45.0
    assert rec["confidence_pct"] == 80.0
    assert [a["id"] for a in rec["answers"]] == cs.QUESTION_IDS
    assert rec["top_flags"] == ["Flag one"]
    assert rec["exposure"] == {"exposures": {}}
    assert rec["evidence"] == {"metrics": {}}

    updated = _fake_card("TEST", "Stock", "2026-07-31")
    updated["overall_label"] = "resilient"
    updated["scores"]["solvency_score"] = 88.0
    cs.store_company_scorecard(cur, updated)
    loaded = cs.load_scorecards(cur, ["TEST"])
    assert len(loaded) == 1
    assert loaded[0]["overall_label"] == "resilient"
    assert loaded[0]["solvency_score"] == 88.0
    assert loaded[0]["as_of_date"] == "2026-07-31"
    conn.close()


def test_refresh_company_scorecards_selection_and_injected_fetchers(tmp_path, monkeypatch):
    db, conn, cur = _db(tmp_path)
    _add_universe(cur, "KO", "Coca-Cola", "Stock")
    _add_universe(cur, "QQQ", "Invesco QQQ", "ETF")
    _add_universe(cur, "ZZZ", "Not On Watchlist", "Stock")
    _add_universe(cur, "OLD", "Inactive Name", "Stock", status="inactive")
    conn.commit()

    def fake_compute_company(cursor, ticker, **kwargs):
        return _fake_card(ticker, "Stock")

    def fake_compute_etf(cursor, ticker, **kwargs):
        return _fake_card(ticker, "ETF")

    monkeypatch.setattr(cs, "compute_company_scorecard", fake_compute_company)
    monkeypatch.setattr(cs, "compute_etf_scorecard", fake_compute_etf)

    called_bench = []

    def bench_fetcher(symbol, period="5y"):
        called_bench.append(symbol)
        return {"2026-01-02": 10.0}

    called_funds = []

    def fund_fetcher(ticker):
        called_funds.append(ticker)
        return {"longName": "Invesco QQQ Trust", "totalAssets": 500e9,
                "netExpenseRatio": 0.18}

    written = cs.refresh_company_scorecards(
        cursor=cur, tickers=None, refresh_benchmarks=True, refresh_fund_meta=True,
        benchmark_fetcher=bench_fetcher, fund_fetcher=fund_fetcher,
        as_of="2026-06-30", sector_context={}, benchmarks={},
    )
    conn.commit()
    # Default selection = every active universe ticker (KO, QQQ, ZZZ); inactive
    # OLD is skipped.
    assert written == 3
    assert sorted(r["ticker"] for r in cs.load_scorecards(cur)) == ["KO", "QQQ", "ZZZ"]
    assert cs.load_scorecards(cur, ["KO"])[0]["asset_type"] == "Stock"
    assert cs.load_scorecards(cur, ["QQQ"])[0]["asset_type"] == "ETF"
    assert set(called_bench) == set(cs.BENCHMARK_SYMBOLS)
    assert called_funds == ["QQQ"]  # only ETFs get fund metadata refreshed

    # Explicit watchlist selector narrows to the built-in watchlist.
    cur.execute("DELETE FROM company_scorecard")
    conn.commit()
    assert cs.refresh_company_scorecards(
        cursor=cur, watchlist=True, as_of="2026-06-30",
        sector_context={}, benchmarks={}) == 2
    assert sorted(r["ticker"] for r in cs.load_scorecards(cur)) == ["KO", "QQQ"]

    # Explicit tickers override the default selection.
    assert cs.refresh_company_scorecards(
        cursor=cur, tickers=["ZZZ"], as_of="2026-06-30",
        sector_context={}, benchmarks={}) == 1
    assert sorted(r["ticker"] for r in cs.load_scorecards(cur)) == ["KO", "QQQ", "ZZZ"]

    # --all selects active universe rows only (inactive OLD is skipped).
    cur.execute("DELETE FROM company_scorecard")
    conn.commit()
    assert cs.refresh_company_scorecards(
        cursor=cur, all_tickers=True, as_of="2026-06-30",
        sector_context={}, benchmarks={}) == 3
    assert sorted(r["ticker"] for r in cs.load_scorecards(cur)) == ["KO", "QQQ", "ZZZ"]
    conn.close()


# ---------------------------------------------------------------------------
# renderers + validation
# ---------------------------------------------------------------------------
def test_renderers_cover_all_questions_and_evidence(tmp_path):
    cards = [_fake_card("TEST", "Stock", "2026-06-30")]
    md = cs.render_markdown(cards)
    for qid in cs.QUESTION_IDS:
        assert qid in md
        assert f"Verdict for {qid}" in md
        assert f"Evidence for {qid}" in md
    assert "Flag one" in md
    assert "not personalised investment advice" in md

    table = cs.render_table(cards)
    assert "TEST" in table
    assert "ticker\ttype\tlabel" in table
    parsed = json.loads(cs.render_json(cards))
    assert parsed[0]["ticker"] == "TEST"
    assert len(parsed[0]["answers"]) == 20


def test_validation_flags_missing_answers_and_out_of_bounds(tmp_path):
    db, conn, cur = _db(tmp_path)
    card = _fake_card("GOOD", "Stock")
    cs.store_company_scorecard(cur, card)

    bad = _fake_card("BAD", "Stock")
    bad["answers"] = bad["answers"][:-1]  # missing a11
    bad["scores"]["solvency_score"] = 150.0  # out of 0-100
    cs.store_company_scorecard(cur, bad)
    conn.commit()

    result = cs.validate_scorecard(cur, ["GOOD"])
    assert result["n_scorecards"] == 1
    assert result["answers_complete"] == 1
    assert result["answer_issues"] == []
    assert result["score_bounds_issues"] == []
    assert result["forward_diagnostic"]["n"] == 0

    all_result = cs.validate_scorecard(cur)
    assert all_result["n_scorecards"] == 2
    assert all_result["answers_complete"] == 1
    issues = [i for i in all_result["answer_issues"] if i["ticker"] == "BAD"]
    assert len(issues) == 1
    assert "a11_refinancing_wall" in issues[0]["missing"]
    bounds = [b for b in all_result["score_bounds_issues"] if b["ticker"] == "BAD"]
    assert any(b["field"] == "solvency_score" for b in bounds)

    report = cs.format_validation_report(all_result)
    assert "answer completeness: 1/2" in report
    assert "ISSUE" in report and "BOUNDS ISSUE" in report
    assert "caveat:" in report
    conn.close()


def test_validation_handles_insufficient_non_stock_scorecards(tmp_path):
    db, conn, cur = _db(tmp_path)
    _add_universe(cur, "EMPTY", "Empty ETF", "ETF")
    card = cs.compute_etf_scorecard(cur, "EMPTY", as_of="2026-06-30")
    cs.store_company_scorecard(cur, card)
    conn.commit()
    result = cs.validate_scorecard(cur, ["EMPTY"])
    assert result["n_scorecards"] == 1
    assert result["answers_complete"] == 1
    assert result["forward_diagnostic"]["n"] == 0  # ETFs have no 10-K diagnostic
    conn.close()


# ---------------------------------------------------------------------------
# metric-table additions: split normalization, SBC/buybacks/credit trends,
# disclosed percentages, ETF overlap
# ---------------------------------------------------------------------------
def test_split_adjustment_prevents_fake_dilution_and_dividend_cuts():
    history = {
        "revenue": {"2022-01-31": 800.0, "2023-01-31": 900.0,
                    "2024-01-31": 1000.0, "2025-01-31": 1100.0},
        "total_assets": {"2025-01-31": 2000.0},
        "ocf": {"2025-01-31": 300.0},
        "capex": {"2025-01-31": 50.0},
        "shares_diluted": {
            "2022-01-31": 2.5e9, "2023-01-31": 25.0e9,
            "2024-01-31": 24.8e9, "2025-01-31": 24.5e9,
        },
        "shares_outstanding": {
            "2022-01-31": 2.45e9, "2023-01-31": 24.6e9,
            "2024-01-31": 24.4e9, "2025-01-31": 24.1e9,
        },
        "dps": {"2022-01-31": 0.16, "2023-01-31": 0.016,
                "2024-01-31": 0.016, "2025-01-31": 0.020},
    }
    m = cs.build_company_metrics("SPLIT", [], history, sector=None)
    assert m["detected_split_dates"] == ["2023-01-31"]
    # 24.5 / 24.8 - 1 on a split-normalized basis (not +880% dilution).
    assert m["share_change_yoy"] == pytest.approx(-0.0121, abs=0.001)
    assert m["shares_cagr_3y"] < 0
    # The 90% DPS drop was the split, not a dividend cut.
    assert m["dividend_cut_years_5y"] == 0
    assert m["dividend_last_cut_pct"] is None


def test_build_company_metrics_extracts_capital_allocation_and_credit_trends():
    history = {
        "revenue": {"2024-12-31": 1000.0, "2025-12-31": 1100.0},
        "operating_income": {"2024-12-31": 100.0, "2025-12-31": 120.0},
        "depreciation_amortization": {"2024-12-31": 40.0, "2025-12-31": 44.0},
        "interest_expense": {"2024-12-31": 20.0, "2025-12-31": 18.0},
        "total_debt": {"2024-12-31": 500.0, "2025-12-31": 450.0},
        "cash": {"2024-12-31": 100.0, "2025-12-31": 120.0},
        "ocf": {"2024-12-31": 80.0, "2025-12-31": 100.0},
        "capex": {"2024-12-31": 25.0, "2025-12-31": 30.0},
        "inventory": {"2024-12-31": 50.0, "2025-12-31": 60.0},
        "receivables": {"2024-12-31": 80.0, "2025-12-31": 85.0},
        "gross_profit": {"2024-12-31": 400.0, "2025-12-31": 440.0},
        "sbc": {"2025-12-31": 33.0},
        "buybacks": {"2025-12-31": 80.0},
        "share_issuance_proceeds": {"2025-12-31": 5.0},
        "dps": {"2024-12-31": 1.0, "2025-12-31": 1.1},
        "total_assets": {"2025-12-31": 2000.0},
    }
    m = cs.build_company_metrics("TEST", [], history, sector=None)
    assert m["sbc"] == 33.0
    assert m["sbc_to_revenue"] == pytest.approx(0.03)
    assert m["buybacks"] == 80.0
    assert m["buyback_to_fcf"] == pytest.approx(80.0 / 70.0)
    assert m["buyback_exceeds_fcf"] is True
    assert m["buybacks_vs_sbc"] == pytest.approx(80.0 / 33.0)
    assert m["share_issuance_proceeds"] == 5.0
    assert m["dividend_cut_years_5y"] == 0
    assert m["ebitda"] == pytest.approx(164.0)
    assert m["net_debt_to_ebitda_calc"] == pytest.approx((450.0 - 120.0) / 164.0)
    assert m["net_debt_to_ebitda_prior"] == pytest.approx((500.0 - 100.0) / 140.0, abs=0.01)
    assert m["net_debt_to_ebitda_change"] < 0
    assert m["interest_coverage_calc"] == pytest.approx(120.0 / 18.0)
    assert m["interest_coverage_prior"] == pytest.approx(5.0)
    assert m["interest_coverage_change"] > 0
    assert m["capex_to_revenue"] == pytest.approx(30.0 / 1100.0)
    assert m["capex_to_da"] == pytest.approx(30.0 / 44.0)
    assert m["dio_days"] == pytest.approx(60.0 / 1100.0 * 365.0)
    assert m["dio_change_days"] > 0
    assert m["cogs_to_revenue"] == pytest.approx(0.6)


def test_extract_disclosed_pct_quotes_reads_explicit_percentages_only():
    texts = [(
        "10-K business (2026-08-14)",
        "In fiscal 2026, the Cloud end market accounted for 89% of our net revenue and our "
        "top 10 customers accounted for 73% of our net revenue. Data center revenue was 42% "
        "of total revenue. China represented about 20% of our revenue. Approximately 60% of "
        "our sales were derived from customers outside the United States. Tariffs increased "
        "import costs by 5% of cost of goods sold.",
    )]
    disc = cs.extract_disclosed_pct_quotes(texts)
    assert any(73.0 in item["pcts"] for item in disc["top_customer_pct"])
    assert any(42.0 in item["pcts"] for item in disc["data_center_revenue_pct"])
    assert any(20.0 in item["pcts"] for item in disc["china_revenue_pct"])
    assert any(60.0 in item["pcts"] for item in disc["non_us_revenue_pct"])
    assert any(5.0 in item["pcts"] for item in disc["import_cost_pct"])
    # Nothing is invented when the excerpt has no such disclosure.
    empty = cs.extract_disclosed_pct_quotes([("10-K business", "We sell products globally.")])
    assert all(v == [] for v in empty.values())


def test_etf_holdings_overlap_against_reference_fund(tmp_path):
    db, conn, cur = _etf_fixture(tmp_path)
    cur.executemany(
        """INSERT INTO etf_holdings
           (ticker, filing_date, holding_name, weight_pct, asset_category, country)
           VALUES (?, ?, ?, ?, ?, ?)""",
        [
            ("SPY", "2026-06-30", "NVIDIA Corp", 10.0, "EC", "US"),
            ("SPY", "2026-06-30", "APPLE INC", 5.0, "EC", "US"),
            ("SPY", "2026-06-30", "Other Co", 85.0, "EC", "US"),
        ],
    )
    conn.commit()
    lt = cs.compute_etf_lookthrough(cur, "TESTETF")
    # TESTETF equity: NVDA 50%, AAPL 33.3%, Unmatched 16.7%; SPY: NVDA 10%, AAPL 5%.
    # Overlap = min(50,10) + min(33.3,5) = 15% of TESTETF's equity weight.
    assert lt["holdings_overlap_pct"]["SPY"] == pytest.approx(15.0)
    assert lt["holdings_overlap_reference_dates"]["SPY"] == "2026-06-30"
    conn.close()


def test_load_annual_history_falls_back_to_other_cached_cik(tmp_path, monkeypatch):
    from stock_hunter import sec_financials_worker as sfw
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "ACME_0000000001.json").write_text("{}")
    (cache / "ACME_0000000002.json").write_text("{}")
    monkeypatch.setattr(sfw, "COMPANYFACTS_CACHE_DIR", cache)
    calls = []

    def fake_fetch(ticker, cik, max_age_days=30):
        calls.append((ticker, cik))
        if cik == "0000000001":
            return {"facts": {"us-gaap": {}}}
        return {"facts": {"us-gaap": {
            "Revenues": {"units": {"USD": [{
                "form": "10-K", "start": "2024-01-01", "end": "2024-12-31",
                "val": 1000, "filed": "2025-02-01"}]}},
            "NetIncomeLoss": {"units": {"USD": [{
                "form": "10-K", "start": "2024-01-01", "end": "2024-12-31",
                "val": 100, "filed": "2025-02-01"}]}},
        }}}

    monkeypatch.setattr(cs, "get_companyfacts_cached", fake_fetch)
    hist = cs.load_annual_history("ACME", "0000000001")
    assert hist["revenue"]["2024-12-31"] == 1000
    assert calls == [("ACME", "0000000001"), ("ACME", "0000000002")]
