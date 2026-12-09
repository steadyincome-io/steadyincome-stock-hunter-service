"""Tests for the Section A/B/C risk tables (distress_analytics additions,
market_regime, downside_signals). All DB-backed tests use a temp SQLite file;
no network access is exercised (yf_stock=None, include_revisions=False)."""
import os
import sqlite3
import sys
from datetime import datetime, timedelta

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), "src"))

from stock_hunter.schema import init_db, migrate_db
from stock_hunter.distress_analytics import (
    compute_altman_z_double_prime,
    compute_beneish_m,
    compute_cash_runway_months,
    compute_distress,
    compute_interest_coverage,
    compute_net_debt_ebitda,
    store_distress_score,
)
from stock_hunter.downside_signals import (
    compute_downside_signals,
    risk_tier,
    store_downside_signals,
)
from stock_hunter.market_regime import classify_regime


@pytest.fixture()
def db_path(tmp_path):
    path = str(tmp_path / "risk_test.db")
    init_db(path)
    migrate_db(path)
    return path


@pytest.fixture()
def cursor(db_path):
    conn = sqlite3.connect(db_path)
    yield conn.cursor()
    conn.commit()
    conn.close()


def _insert_filing(cursor, ticker, filing_date, **values):
    columns = {
        "ticker": ticker,
        "cik": "0000000001",
        "form_type": "10-K",
        "filing_date": filing_date,
        "accession_number": f"{ticker}-{filing_date}",
    }
    columns.update(values)
    names = ", ".join(columns)
    placeholders = ", ".join("?" for _ in columns)
    cursor.execute(f"INSERT INTO sec_financials ({names}) VALUES ({placeholders})", tuple(columns.values()))


def test_migration_creates_section_tables_and_columns(db_path):
    conn = sqlite3.connect(db_path)
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"market_regime", "downside_signals", "late_filings"} <= tables

    distress_cols = {r[1] for r in conn.execute("PRAGMA table_info(distress_scores)")}
    assert {
        "beneish_m", "beneish_flag", "interest_coverage", "net_debt_ebitda",
        "cash_runway_months", "late_filing_count", "red_flag_8k_count",
        "dividend_cut_flag", "insider_sell_cluster", "fundamental_health_score",
        "health_level", "coverage_pct", "components_json",
    } <= distress_cols

    fin_cols = {r[1] for r in conn.execute("PRAGMA table_info(sec_financials)")}
    assert {"receivables_usd", "inventory_usd", "ppe_usd", "gross_profit_usd",
            "sga_usd", "interest_expense_usd"} <= fin_cols

    eightk_cols = {r[1] for r in conn.execute("PRAGMA table_info(eight_k_events)")}
    assert "is_red_flag" in eightk_cols
    conn.close()


def test_accrual_style_helpers():
    current = {
        "operating_income_usd": 40,
        "interest_expense_usd": 80,
        "total_debt_usd": 600,
        "cash_usd": 100,
        "depreciation_amortization_usd": 50,
        "operating_cash_flow_usd": -120,
    }
    assert compute_interest_coverage(current) == 0.5
    assert compute_net_debt_ebitda(current) == round(500 / 90, 2)
    assert compute_cash_runway_months(current) == round(100 / 10, 1)

    # Cash-generative companies have no meaningful "runway".
    assert compute_cash_runway_months({**current, "operating_cash_flow_usd": 200}) is None


def test_beneish_flags_high_accrual_profile():
    current = {
        "revenue_usd": 1000, "receivables_usd": 200, "gross_profit_usd": 300,
        "current_assets_usd": 400, "ppe_usd": 300, "total_assets_usd": 1000,
        "sga_usd": 100, "depreciation_amortization_usd": 50,
        "total_debt_usd": 600, "net_income_usd": 50, "operating_cash_flow_usd": 20,
    }
    prior = {
        "revenue_usd": 900, "receivables_usd": 100, "gross_profit_usd": 350,
        "current_assets_usd": 380, "ppe_usd": 280, "total_assets_usd": 950,
        "sga_usd": 90, "depreciation_amortization_usd": 45,
        "total_debt_usd": 500, "net_income_usd": 80, "operating_cash_flow_usd": 90,
    }
    result = compute_beneish_m(current, prior)
    assert result["value"] is not None
    assert result["components"] >= 5
    assert result["flag"] == 1
    assert result["value"] > -1.78

    # A single filing cannot produce an M-score.
    assert compute_beneish_m(current, None)["value"] is None


def test_altman_z_double_prime_formula():
    current = {
        "total_assets_usd": 1000,
        "total_liabilities_usd": 500,
        "current_assets_usd": 300,
        "current_liabilities_usd": 200,
        "retained_earnings_usd": 100,
        "operating_income_usd": 80,
        "stockholders_equity_usd": 500,
    }
    # X1=0.10, X2=0.10, X3=0.08, X4=1.00
    # 6.56*0.10 + 3.26*0.10 + 6.72*0.08 + 1.05*1.00 = 2.5696 -> 2.57
    assert compute_altman_z_double_prime(current) == 2.57

    # Missing total_liabilities -> derive from assets - equity.
    derived = {
        "total_assets_usd": 1000,
        "stockholders_equity_usd": 400,
        "current_assets_usd": 300,
        "current_liabilities_usd": 200,
        "retained_earnings_usd": 100,
        "operating_income_usd": 80,
    }
    # X1=0.10, X2=0.10, X3=0.08, X4=400/600=0.6667
    # 0.656 + 0.326 + 0.5376 + 0.70 = 2.2196 -> 2.22
    assert compute_altman_z_double_prime(derived) == 2.22

    # Missing the two balance-sheet anchors -> no score.
    assert compute_altman_z_double_prime({"total_assets_usd": 1000}) is None

    # Fewer than 3 usable components -> no score (assets+liabilities present,
    # but no working-capital/RE/EBIT/equity detail).
    assert compute_altman_z_double_prime(
        {"total_assets_usd": 1000, "total_liabilities_usd": 500}
    ) is None


def test_compute_and_store_section_a(cursor):
    ticker = "TESTA"
    cursor.execute(
        "INSERT INTO universe (ticker, name, asset_type, status) VALUES (?, ?, 'Stock', 'active')",
        (ticker, "Test A"),
    )
    today = datetime.now().strftime("%Y-%m-%d")
    prior = (datetime.now() - timedelta(days=365)).strftime("%Y-%m-%d")

    _insert_filing(
        cursor, ticker, today,
        revenue_usd=1000, net_income_usd=50, operating_income_usd=40,
        total_assets_usd=1000, total_liabilities_usd=900, stockholders_equity_usd=100,
        total_debt_usd=600, current_assets_usd=400, current_liabilities_usd=500,
        retained_earnings_usd=50, operating_cash_flow_usd=-120, shares_outstanding=100,
        cash_usd=100, depreciation_amortization_usd=50, receivables_usd=200,
        inventory_usd=50, ppe_usd=300, gross_profit_usd=300, sga_usd=100,
        interest_expense_usd=80,
    )
    _insert_filing(
        cursor, ticker, prior,
        revenue_usd=900, net_income_usd=80, operating_income_usd=60,
        total_assets_usd=950, total_liabilities_usd=800, stockholders_equity_usd=150,
        total_debt_usd=500, current_assets_usd=380, current_liabilities_usd=420,
        retained_earnings_usd=90, operating_cash_flow_usd=90, shares_outstanding=100,
        cash_usd=150, depreciation_amortization_usd=45, receivables_usd=100,
        inventory_usd=40, ppe_usd=280, gross_profit_usd=350, sga_usd=90,
        interest_expense_usd=60,
    )

    cursor.execute(
        "INSERT INTO late_filings (ticker, cik, form_type, filing_date, accession_number) "
        "VALUES (?, '1', 'NT 10-Q', ?, 'acc-late')",
        (ticker, today),
    )
    cursor.execute(
        "INSERT INTO eight_k_events (ticker, cik, accession_number, filing_date, item_codes, "
        "is_debt_related, is_bankruptcy_related, is_red_flag) "
        "VALUES (?, '1', 'acc-8k', ?, '4.02', 0, 0, 1)",
        (ticker, today),
    )
    # Eight payments: the most recent four are materially lower than the prior four.
    for i, amount in enumerate([0.5, 0.5, 0.5, 0.5, 1.0, 1.0, 1.0, 1.0]):
        ex_date = (datetime.now() - timedelta(days=90 * i)).strftime("%Y-%m-%d")
        cursor.execute(
            "INSERT INTO dividend_history (ticker, ex_date, amount_per_share) VALUES (?, ?, ?)",
            (ticker, ex_date, amount),
        )
    for i in range(3):
        cursor.execute(
            "INSERT INTO insider_trades (ticker, filing_date, insider_name, code, transaction_type) "
            "VALUES (?, ?, ?, 'S', 'Sale')",
            (ticker, today, f"Insider {i}"),
        )

    result = compute_distress(cursor, ticker, market_cap_usd=500)

    assert result["altman_z"] is not None
    assert result["altman_z2"] is not None
    assert result["beneish_m"] is not None
    assert result["beneish_flag"] == 1
    assert result["interest_coverage"] == 0.5
    assert result["cash_runway_months"] == 10.0
    assert result["late_filing_count"] == 1
    assert result["red_flag_8k_count"] == 1
    assert result["dividend_cut_flag"] == 1
    assert result["insider_sell_cluster"] == 1
    assert result["fundamental_health_score"] is not None
    assert result["fundamental_health_score"] < 60
    assert result["coverage_pct"] > 0

    store_distress_score(cursor, result)
    row = cursor.execute(
        "SELECT altman_z2, beneish_m, fundamental_health_score, health_level, components_json "
        "FROM distress_scores WHERE ticker = ?", (ticker,)
    ).fetchone()
    assert row[0] == result["altman_z2"]
    assert row[1] == result["beneish_m"]
    assert row[2] == result["fundamental_health_score"]
    assert row[3] == result["health_level"]
    assert "health_notes" in row[4]


def test_section_c_downside_signals(cursor):
    ticker = "TESTC"
    cursor.execute(
        "INSERT INTO universe (ticker, name, asset_type, status) VALUES (?, ?, 'Stock', 'active')",
        (ticker, "Test C"),
    )
    # 220 sessions declining from 200 to ~60, with heavier volume on down days.
    start = datetime.now() - timedelta(days=300)
    for i in range(220):
        close = 200 - i * 0.65
        volume = 2_000_000 if i % 3 else 1_000_000
        cursor.execute(
            "INSERT INTO price_history (ticker, trade_date, close_price, volume) VALUES (?, ?, ?, ?)",
            (ticker, (start + timedelta(days=i)).strftime("%Y-%m-%d"), close, volume),
        )

    result = compute_downside_signals(
        cursor, ticker,
        stock_info={"shortPercentOfFloat": 0.18, "shortRatio": 7.5},
        yf_stock=None,
        benchmark_3m_return=0.0,
        include_revisions=False,
    )

    assert result["below_200dma"] == 1
    assert result["near_52w_low"] == 1
    assert result["rel_strength_3m_pct"] is not None
    assert result["short_pct_float"] == 18.0
    assert result["downside_risk_score"] is not None
    assert result["downside_risk_score"] >= 60
    assert result["risk_tier"] in ("High", "Severe")
    assert result["coverage_pct"] > 0

    store_downside_signals(cursor, result)
    row = cursor.execute(
        "SELECT downside_risk_score, risk_tier, below_200dma FROM downside_signals WHERE ticker = ?",
        (ticker,),
    ).fetchone()
    assert row == (result["downside_risk_score"], result["risk_tier"], 1)


def test_risk_tier_boundaries():
    assert risk_tier(None) is None
    assert risk_tier(10) == "Low"
    assert risk_tier(30) == "Moderate"
    assert risk_tier(50) == "High"
    assert risk_tier(80) == "Severe"


def test_classify_regime():
    regime, mult, _ = classify_regime(35, 30, 3.0, 55, 2.0)
    assert regime == "stress" and mult == 0.4

    regime, mult, _ = classify_regime(26, 27, 4.2, 55, 1.0)
    assert regime == "fragile" and mult == 0.6

    regime, mult, _ = classify_regime(15, 17, 3.1, 65, 3.0)
    assert regime == "risk_on" and mult == 1.0

    regime, mult, _ = classify_regime(20, 21, 3.3, 55, 1.0)
    assert regime == "neutral" and mult == 0.8


def test_downside_trend_scoring_direction():
    """Just above the 200-DMA is more fragile than far above it; the old
    inverted mapping did the opposite (95 risk for a stock 0.75% above)."""
    from stock_hunter.downside_signals import _score

    base = {
        "_benchmark_3m_return": 0.0,
        "return_3m_pct": 0.0,
        "below_200dma": 0,
        "pct_from_200dma": 1.0,
        "near_52w_low": 0,
        "distance_from_52w_low_pct": 50.0,
        "down_volume_ratio": 1.0,
    }
    near, _, _, near_components = _score(base, {}, None, None, None, 0)
    far, _, _, far_components = _score(
        {**base, "pct_from_200dma": 20.0}, {}, None, None, None, 0
    )

    assert near_components["trend"] > far_components["trend"]
    assert far_components["trend"] == 0
    assert near > far


def test_filing_selection_keeps_two_latest_10ks():
    """Prior 10-Ks are always kept for Beneish/Piotroski, but prior 10-Qs are
    not pulled just because the window was widened."""
    from stock_hunter.sec_financials_worker import _select_filing_indices

    forms = ["10-Q", "10-K", "10-Q", "10-Q", "10-K", "10-Q", "10-K", "8-K"]
    dates = [
        "2026-10-20", "2026-11-01", "2025-07-20", "2025-04-20",
        "2025-11-01", "2025-10-20", "2024-11-01", "2026-09-01",
    ]
    selected = _select_filing_indices(forms, dates, cutoff_date="2026-01-01")

    selected_forms = [forms[i] for i in selected]
    selected_dates = [dates[i] for i in selected]

    # Newest two 10-Ks (2026, 2025) yes; third (2024) no.
    assert selected_dates.count("2026-11-01") == 1
    assert selected_dates.count("2025-11-01") == 1
    assert "2024-11-01" not in selected_dates
    # Only 10-Qs after the cutoff; the 2025 10-Qs are outside it.
    assert selected_dates.count("2025-10-20") == 0
    assert selected_dates.count("2025-04-20") == 0
    assert selected_dates.count("2026-10-20") == 1
    assert selected_forms.count("8-K") == 0

    # Opting out restores the old one-10-K behavior.
    only_latest = _select_filing_indices(
        forms, dates, cutoff_date="2026-01-01", prior_10k_count=1
    )
    assert [dates[i] for i in only_latest].count("2025-11-01") == 0


def test_annual_fact_preferred_over_quarter_for_10k():
    """The annual total and Q4 flow share a fiscal-period end date. A 10-K
    extraction must pick the 12-month figure, not whichever entry happens to
    be last in the companyfacts payload."""
    from stock_hunter.sec_financials_worker import _pick_fact_value

    facts = {
        "facts": {
            "us-gaap": {
                "Revenues": {
                    "units": {
                        "USD": [
                            # Annual figure, same period end as the Q4 flow.
                            {"start": "2025-10-01", "end": "2026-09-30", "val": 400_000_000, "form": "10-K", "filed": "2026-11-01"},
                            # Q4 flow, listed last so a naive "latest row" wins.
                            {"start": "2026-07-01", "end": "2026-09-30", "val": 100_000_000, "form": "10-K", "filed": "2026-11-01"},
                        ]
                    }
                }
            }
        }
    }

    annual = _pick_fact_value(
        facts, ["Revenues"], as_of_date="2026-11-01", units=["USD"], annual=True
    )
    latest = _pick_fact_value(
        facts, ["Revenues"], as_of_date="2026-11-01", units=["USD"], annual=False
    )
    assert annual == 400_000_000
    assert latest == 100_000_000
