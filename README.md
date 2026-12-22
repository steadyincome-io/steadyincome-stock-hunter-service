# Drawdown Analyzer - Standalone Python Data Pipeline

This project now uses a `src/` layout. The core package lives under `src/stock_hunter/` and the debug scripts live under `tools/debug/`.

---

## 📁 Directory Structure

```
stock_hunter/
├── README.md
├── requirements.txt
├── run.sh
├── activate_and_run.sh
├── web/
│   └── app/           # React + Vite dashboard (queries drawdown_analyzer.db client-side)
├── src/stock_hunter/
│   ├── ai_narrative.py
│   ├── pipeline.py
│   ├── query_db.py
│   ├── schema.py
│   ├── sec_edgar_worker.py
│   ├── sec_etf_worker.py
│   ├── sec_financials_worker.py
│   ├── sec_narrative_worker.py
│   └── service.py
├── tests/
└── tools/debug/
```

---

## 🚀 Quick Start Instructions

### Option A: Standard `requirements.txt` with venv

```bash
source venv/bin/activate
python -m pip install -r requirements.txt
export PYTHONPATH=src
```

### Option B: Pipenv (`Pipfile`)

```bash
pipenv install
pipenv shell
```

---

## 📊 Local Web Dashboard (React + Vite)

The project includes a read-only React dashboard (`web/app/`) built with Vite. For most
data it has no backend -- it loads `drawdown_analyzer.db` as a static file and queries it
client-side in the browser via `sql.js` (SQLite compiled to WebAssembly). The one
exception is the per-ticker Options Chain view, which calls a small local Flask API
(`src/stock_hunter/options_api.py`) that holds the Alpaca credentials server-side --
see that module's docstring for why this can't just be a browser-side fetch.

Install dependencies first (one-time, or after `package.json`/`requirements.txt` changes):

```bash
cd web/app && npm install
cd .. && pip install -r requirements.txt
```

Refresh the snapshot the dashboard reads (copies the current root `drawdown_analyzer.db`
into `web/app/public/data/`):

```bash
cp drawdown_analyzer.db web/app/public/data/drawdown_analyzer.db
```

Start both the options API and the UI dev server:

```bash
./scripts/dev_start.sh
```

This backgrounds both processes -- options API PID/logs at `.api.pid`/`.api.log`, Vite's
at `.ui.pid`/`.ui.log` (all at repo root) -- and is safe to re-run; a service that's
already up is left alone. URLs:

- UI: `http://localhost:5173`
- Options API: `http://localhost:8787` (only called internally by the UI, no need to open it directly)

Stop both (kills each dev server and any leftover process on its port, so nothing is left dangling):

```bash
./scripts/dev_stop.sh
```

Check whether they're already running:

```bash
lsof -i :5173   # UI
lsof -i :8787   # options API
```

The dashboard is read-only. It does not write back to the database.

---

## ⚙️ Running the Pipeline & Daemon Service

### 1. Initialize the SQLite Database

Run the schema module to create `drawdown_analyzer.db` with normalized tables (`universe`, `daily_snapshot`, `price_history`, `insider_trades`, `sec_financials`, `sec_etf_reports`, `etf_holdings`, `etf_nav_history`, `etf_nav_metrics`, `eight_k_events`, `drawdown_events`, `drawdown_summary`, `distress_scores`, `market_regime`, `downside_signals`, `movement_stats`, `company_scorecard`, `scorecard_benchmarks`, `etf_fund_meta`, `congress_trades`, `pipeline_runs`):

```bash
PYTHONPATH=src python -m stock_hunter.schema
```

### Analytics added on top of SEC filing data

Each pipeline run now also computes, per active ticker:

- **Price history backfill** – a one-time 5-year backfill per ticker (then incremental daily updates), stored in `price_history`, so drawdown analysis has real multi-year series to work with.
- **Drawdown/recovery analytics** (`drawdown_analytics.py`) – every peak-to-trough-to-recovery episode at or beyond a 5% threshold, plus summary stats (count by severity, average/median/worst drawdown, average/longest recovery, current drawdown, and historical recovery-probability buckets) in `drawdown_events` / `drawdown_summary`.
- **Financial-distress estimate** (`distress_analytics.py`) – Altman Z-score and a best-effort Piotroski F-score (using year-over-year 10-K comparisons where two years of data exist) blended into a 0-100 `distress_risk_score` with probabilistic wording ("Low financial-distress risk" / "Elevated financial-distress risk" / "Material solvency concerns" / "Insufficient data"), stored in `distress_scores`. Note: Altman Z is designed for non-financial firms and reads unreliably low for banks/insurers by construction — treat it as one signal among several, not a verdict.
- **8-K debt/bankruptcy event tracking** (`sec_eightk_worker.py`) – ingests 8-K filings whose item codes indicate new debt, covenant triggers, refinancing, delisting, auditor changes, or bankruptcy (items 1.01, 1.02, 1.03, 2.03-2.06, 3.01, 4.01), stored in `eight_k_events`. A bankruptcy-item 8-K forces the composite risk score to "high" regardless of other inputs.
- **Insider sentiment scoring** (`scoring.py`) – aggregates `insider_trades` over a trailing 180-day window into a 0-100 score, weighting open-market purchases/sales (codes `P`/`S`) far more heavily than grants, option exercises, tax withholding, or gifts (`A`/`M`/`F`/`G`), so routine equity-comp activity doesn't drown out genuine buying/selling signal.
- **Composite risk / quality / investment scores** (`scoring.py`) – combine the above with live valuation (PE, FCF yield, dividend yield, EV/EBITDA), the LLM-derived filing risk score, and legal/regulatory sentiment into `daily_snapshot.risk_score`, `quality_score`, and `investment_score`.
- **ETF NAV history and erosion metrics** (`issuer_nav_worker.py`, `etf_nav_worker.py`) – fetches official daily NAV history from supported issuer feeds (currently Vanguard and State Street/SPDR), stores it in `etf_nav_history`, and calculates the latest approximately one-year raw NAV return and distribution-adjusted return. SEC N-PORT remains a fallback, and unsupported issuers remain `Unknown` rather than using market price as NAV.

These run automatically as part of `run_pipeline()` / `stock_hunter.service` — no separate command is needed.

### Score formulas

All scores below are 0–100 unless noted. `daily_snapshot` stores the final values; the source
modules are `scoring.py`, `distress_analytics.py`, and `drawdown_analytics.py`.

#### Insider sentiment score (`scoring.py: compute_insider_sentiment_score`)

Aggregates `insider_trades` over a trailing 180-day window. Each transaction is weighted by its
Form 4 code so open-market buys/sells dominate over routine equity-comp activity:

| Code | Meaning | Weight |
|---|---|---:|
| P | Open-market purchase | 3.0 |
| S | Open-market sale | 3.0 |
| A | Grant/award | 0.3 |
| M | Option exercise | 0.3 |
| F | Tax withholding | 0.1 |
| G | Gift | 0.1 |
| other | — | 0.5 |

```
signed_total      = Σ (trade_value × code_weight × direction)     # direction: +1 buy, -1 sell
weighted_abs_total = Σ (trade_value × code_weight)
ratio             = signed_total / weighted_abs_total              # -1..+1
insider_sentiment_score = clamp(round(50 + 50 × ratio), 0, 100)
```

**How to read it:** 50 = no trades in the window, or exactly balanced buying/selling. **Above 50 = net
open-market buying (bullish signal)** — the closer to 100, the more insider buying dominated. **Below
50 = net open-market selling (bearish signal)** — the closer to 0, the more insider selling dominated.
Because P/S are weighted 6–30x higher than A/M/F/G, a handful of open-market trades can move this
score much more than a large batch of routine option exercises or tax-withholding sales.

#### Drawdown opportunity score (`drawdown_analytics.py: drawdown_opportunity_score`)

Answers "how unusual is the *current* drawdown compared to this ticker's own drawdown history?"

```
if |current_drawdown_pct| < 5:
    score = 20                                       # not really in a drawdown
else:
    score = 40 + (|current_drawdown_pct| / max(avg_drawdown_pct, 1)) × 15
    if worst_drawdown_pct > 0:
        score += (|current_drawdown_pct| / worst_drawdown_pct) × 20
score = clamp(round(score), 0, 100)
```

**How to read it:** higher = the stock is deeper into a drawdown than it typically goes, relative to
its own history — i.e. a more historically-unusual dip. It does not by itself mean "buy"; it's one
input alongside quality/risk into the investment score below.

#### Financial-distress score (`distress_analytics.py: compute_distress`)

Built from the two most recent 10-K filings only (never 10-Q data). Two independent models feed into it:

**Altman Z-score** (classic 5-factor formula, using book values from SEC filings + live market cap for X4):
```
X1 = (current_assets - current_liabilities) / total_assets
X2 = retained_earnings / total_assets
X3 = operating_income / total_assets
X4 = market_cap / total_liabilities
X5 = revenue / total_assets
Altman Z = 1.2×X1 + 1.4×X2 + 3.3×X3 + 0.6×X4 + 1.0×X5
```
Requires at least 3 of the 5 components to be computable, else `null` ("Insufficient data").
Note: designed for non-financial firms — reads structurally low for banks/insurers.

**Altman Z″-score** (non-manufacturer variant, stored as `distress_scores.altman_z2`):
```
X1 = (current_assets - current_liabilities) / total_assets
X2 = retained_earnings / total_assets
X3 = operating_income / total_assets
X4 = book_equity / total_liabilities        # book equity, not market cap
Altman Z″ = 6.56×X1 + 3.26×X2 + 6.72×X3 + 1.05×X4
```
Drops the asset-turnover term and swaps market cap for book equity — the right calibration for
non-manufacturers (tech, utilities, telecoms, services, REITs) whose sales/assets are structurally
low. When `total_liabilities_usd` is missing from XBRL, liabilities are derived as
`total_assets - book_equity`. Zones: **>2.6 safe**, **1.1–2.6 grey**, **<1.1 distress**; requires at
least 3 of the 4 components. This variant is reported for reference (ticker page + Market Overview
snapshot table) and does **not** change `distress_risk_score` or `fundamental_health_score` — the
original Z remains the scored input for backwards compatibility.

**Piotroski F-score** (0–9; each of the 9 pass/fail criteria below only counts if both years of data
exist; the final score is scaled to a 0–9 range by the fraction actually evaluable):
1. Positive ROA (net income / total assets)
2. Positive operating cash flow
3. ROA improved year-over-year
4. Operating cash flow exceeds net income (earnings quality)
5. Total-debt-to-assets ratio decreased year-over-year
6. Current ratio improved year-over-year
7. No material new share issuance (shares outstanding grew ≤1%)
8. Operating margin improved year-over-year
9. Asset turnover (revenue / total assets) improved year-over-year

**Combining into `distress_risk_score` (0–100, higher = riskier):**
```
base_risk = 15   if Altman Z > 2.99   (safe zone)
          | 45   if 1.81 ≤ Altman Z ≤ 2.99   (grey zone)
          | 80   if Altman Z < 1.81   (distress zone)
          | 50   if Altman Z unavailable
base_risk += (4.5 - piotroski_f) × 4    # shifts risk up/down based on fundamental strength
distress_risk_score = clamp(round(base_risk), 0, 100)
```
Mapped to wording: **0–30 "Low financial-distress risk"**, **31–60 "Elevated financial-distress
risk"**, **61–100 "Material solvency concerns"**. Falls back to `"Insufficient data"` (not a numeric
score) when there isn't enough 10-K history to compute either model — the platform never guesses at
a number it can't support, per the "no absolute bankruptcy prediction" design principle.

#### Risk score (`scoring.py: compute_risk_score`)

Weighted composite, 0–100, **higher = riskier**:

| Component | Weight | Derived from |
|---|---:|---|
| Balance-sheet risk | 20% | `distress_risk_score` above (50 if unavailable) |
| Liquidity risk | 15% | Current ratio: 20 if ≥1.5, 50 if ≥1.0, else 80 |
| Earnings stability risk | 10% | Revenue volatility % × 3 (50 if unavailable) |
| Cash-flow risk | 15% | 20 if operating cash flow positive, else 80 |
| Filing risk factors | 15% | LLM-derived `risk_score` from the latest 10-K narrative |
| Legal/regulatory risk | 10% | 70 if legal-section sentiment negative, 30 if positive, else 50 |
| Drawdown severity | 10% | `min(100, |current_drawdown_pct| × 2)` |
| Insider selling | 5% | `100 - insider_sentiment_score` |

```
risk_score = 0.20×balance_sheet + 0.15×liquidity + 0.10×earnings_stability + 0.15×cash_flow
           + 0.15×filing_risk + 0.10×legal_risk + 0.10×drawdown_severity + 0.05×insider_selling
```
**Hard overrides** (applied after the weighted sum): any bankruptcy-related 8-K (item 1.03) in the
trailing 180 days forces `risk_score = max(risk_score, 85)`; any debt-related 8-K (items 1.01, 1.02,
2.03–2.06, 3.01, 4.01) adds a flat `+8`.

#### Quality score (`scoring.py: compute_quality_score`, stocks only)

Weighted composite, 0–100, **higher = higher fundamental quality**. Each input is linearly scaled
between a low/high band (e.g. revenue growth: -5% → score 20, +20% → score 90; values outside the
band clamp to the endpoint; missing data defaults to a neutral 50):

| Component | Weight | Scaling band |
|---|---:|---|
| Revenue growth & stability | 15% | -5% to +20% YoY revenue growth |
| EPS/net-income quality | 15% | 0% to 25% net margin |
| Free cash flow quality | 20% | 0% to 25% operating-cash-flow margin |
| Profitability | 15% | 0% to 30% operating margin |
| Balance-sheet strength | 15% | 90 if debt/equity < 0.5, 20 if > 2.5, else 55 |
| ROIC/capital efficiency | 10% | 0% to 20% return on assets |
| Dividend/buyback quality | 10% | 0% to 4% dividend yield |

ETFs (and stocks with no SEC fundamentals yet) fall back to a simpler legacy score based on PE
ratio and current drawdown (`calculate_quality_score` in `pipeline.py`).

#### Investment score (`scoring.py: compute_investment_score`)

Weighted composite, 0–100, **higher = more attractive**. Note risk and filing-risk are inverted
(subtracted from 100) since lower risk should raise the investment score:

| Component | Weight |
|---|---:|
| Quality score | 30% |
| Valuation score (legacy PE/drawdown-based score) | 20% |
| Inverted risk score | 15% |
| Inverted filing risk score | 10% |
| Drawdown opportunity score | 10% |
| Dividend score (`20 + dividend_yield% × 15`, clamped) | 10% |
| Insider sentiment score | 5% |

```
investment_score = 0.30×quality + 0.20×valuation + 0.15×(100-risk) + 0.10×(100-filing_risk)
                  + 0.10×drawdown_opportunity + 0.10×dividend + 0.05×insider_sentiment
```

All formulas above are transparent by design (doc section 27, "Reproducibility") — every score can
be recomputed by hand from the columns already stored in `sec_financials`, `daily_snapshot`,
`drawdown_summary`, and `distress_scores`.

#### DCF fair value (`dcf_valuation.py: compute_dcf_fair_value`)

A growth-adjusted discounted cash flow fair-value estimate, built to answer the same question equity
research reports do ("what's this actually worth?") without reproducing the specific failure mode
Wall Street analysts are prone to: quietly lowering the discount rate or baking in optimistic,
uninterrupted growth to justify whatever target they already wanted. Two design choices exist
specifically to guard against that:

1. **Outputs a low/base/high sensitivity range, never a single number.** `low` = higher WACC + lower
   terminal growth (most conservative), `high` = the opposite, `base` = the documented central
   assumptions with no nudging in either direction. A fixed, small sensitivity grid
   (`WACC_SENSITIVITY_DELTA` = 1%, `GROWTH_SENSITIVITY_DELTA` = 0.5%) makes the model's own
   assumption-sensitivity visible instead of hidden inside one confident-looking figure.
2. **Every input is either real SEC-sourced data or an explicitly documented macro constant** — no
   per-company multiple gets silently "argued up." Built from:
   - **Free cash flow** = `annual_operating_cash_flow_usd - annual_capex_usd`, the clean full-fiscal-year
     figures `_load_latest_financials_map()` already prefers over a 10-Q's partial-year numbers (see
     "SEC pull strategy" above).
   - **Growth rate** = a multi-year revenue CAGR (`compute_base_growth_rate`), sourced via
     `sec_financials_worker.get_annual_revenue_history()` directly from the cached SEC `companyfacts`
     payload, **not** by counting rows in `sec_financials`. This matters: `sec_financials` only ever
     holds whatever `fetch_10k_10q_filings`'s `days_back` window covered on ingestion — a pipeline
     configured to always pull just the latest 10-K would only ever have 1 filing row per ticker, which
     would make a row-count-based multi-year lookup permanently stuck at 1 year no matter how many times
     the pipeline runs. `companyfacts` instead already contains the full historical XBRL time series SEC
     has ever recorded for a concept, across every filing that's reported it (including prior-year
     comparatives disclosed alongside a later filing), so multi-year revenue is available immediately,
     independent of `days_back` or filing-row retention. Falls back to the pipeline's simple 1-year
     `revenue_growth_pct` (needs 2 stored 10-K rows) only if `companyfacts` doesn't have a usable annual
     figure for that ticker.
   - **WACC** = CAPM cost of equity (`risk_free_rate + beta × equity_risk_premium`, beta from live
     `yfinance` — the one input with no SEC substitute) blended with an assumed after-tax cost of debt,
     weighted by *market* value of equity and `total_debt_usd`. `sec_financials` has no interest-expense
     field to derive a genuine per-company cost of debt from, so `PRETAX_COST_OF_DEBT` (5.5%) and
     `ASSUMED_TAX_RATE` (21%, the US statutory rate) are documented judgment calls, not derived figures.
   - **2-stage projection**: growth fades linearly from the computed rate toward `TERMINAL_GROWTH_RATE`
     (2.5%, the conservative retail-investor convention, used as the base case *on purpose*) over
     `PROJECTION_YEARS` (5), then a standard Gordon Growth terminal value.
   - **Equity value** = enterprise value − `total_debt_usd` + `cash_usd`, ÷ `shares_outstanding` for
     fair value per share.

Returns `None` (no fabricated estimate) rather than a number built on missing data, whenever FCF isn't
positive, no growth rate is available, or WACC can't be computed (missing beta/market cap) — same
fail-open-with-a-reason philosophy as `compute_distress`.

Stored in `daily_snapshot` as `dcf_fair_value_low`/`_base`/`_high` and `dcf_margin_of_safety_pct`
(`(fair_value_base - price) / price × 100`), and surfaced in the premium screener's report as a
separate detail section (not main-table columns — a 3-point range doesn't fit a fixed-width column)
for whichever candidates have a computed value.

**Expect large negative margins of safety on popular mega-cap names, and don't read that as broken.**
Tested live against AAPL/MSFT/KO: base-case fair value came out 60-75% below current market price for
all three. That's the expected, correct behavior of a *sober, non-inflated* DCF (2.5% terminal growth,
no multiple justification, a plain textbook WACC) applied to names trading at rich multiples for reasons
a 5-year cash-flow model doesn't capture — brand moat, buyback-driven share-count reduction, growth
optionality beyond the explicit projection window, market enthusiasm. This is a well-documented, real
phenomenon (plain DCFs routinely show popular growth/quality names as "overvalued" by wide margins) —
and notably, it's part of why real analysts are tempted to nudge WACC down or extend growth periods to
close that gap, which is the exact behavior this feature exists to avoid imitating. Read a large negative
margin of safety as "the current price is riding on more than a basic FCF projection can justify," one
data point among many already on the report, not a standalone sell signal.
**Purely informational — not factored into Edge Score or any filtering decision.**

### 2. Run as a One-Shot Execution or Background Service Daemon

Run one-shot sync:
```bash
PYTHONPATH=src python -m stock_hunter.service
```

Run one-shot sync while skipping Form 4 ingestion:
```bash
PYTHONPATH=src python -m stock_hunter.service --skip-form4
```

Run one-shot sync while skipping SEC 8-K debt/bankruptcy event ingestion:
```bash
PYTHONPATH=src python -m stock_hunter.service --skip-8k
```

Reset only the filing/narrative table and start fresh:
```bash
PYTHONPATH=src python -m stock_hunter.service --skip-form4 --reset-financials
```

Resume just the LLM narrative scoring pass from the existing `sec_financials` rows:
```bash
PYTHONPATH=src python -m stock_hunter.service --resume-llm
```

Use this when the filing rows and narrative JSON are already in SQLite, but the run stopped during the LLM step.
Do not combine `--resume-llm` with `--reset-financials`.

Run as a continuous background service (e.g. sync every 60 minutes):
```bash
PYTHONPATH=src python -m stock_hunter.service --daemon --interval 60
```

Run the daemon and skip Form 4 ingestion:
```bash
PYTHONPATH=src python -m stock_hunter.service --daemon --interval 60 --skip-form4
```

Or run the 10-K/10-Q financial filings worker individually:
```bash
PYTHONPATH=src python -m stock_hunter.sec_financials_worker
```

### Fresh Start

If you want to rebuild everything from scratch, run these three commands in order:

```bash
rm -f drawdown_analyzer.db
PYTHONPATH=src python -m stock_hunter.schema
PYTHONPATH=src python -m stock_hunter.service --skip-form4 --reset-financials
```

The first command removes the local SQLite database file.
The second recreates the schema.
The third seeds the pipeline from the beginning with a clean financials table.

---

## 🔁 Pipeline Flow

The main service executes in this order:

```mermaid
flowchart TD
    A[Start service / run_pipeline] --> B[Initialize DB schema]
    B --> C[Load active universe]
    C --> D[Sync SEC Form 4 insider trades]
    D --> E[Sync 10-K / 10-Q filings]
    E --> F[Fetch narrative sections from filings]
    F --> G[Send risk + MD&A + other sections to LLM]
    G --> H[Store narrative summaries and scores]
    H --> I[Sync ETF N-PORT / N-CEN reports]
    I --> J[Store ETF fund metrics and holdings]
    J --> K[Fetch live market data from Yahoo Finance]
    K --> L[Compute drawdown, quality score, investment score]
    L --> M[Write daily snapshot rows]
    M --> N[Log pipeline run summary]
```

### What happens at each step

| Step | What the code does | What gets saved to SQLite |
| --- | --- | --- |
| 1 | Initializes schema and seeds the default universe if needed | `universe`, `daily_snapshot`, `price_history`, `insider_trades`, `sec_financials`, `sec_etf_reports`, `etf_holdings`, `pipeline_runs` |
| 2 | Loads all active tickers from `universe` | No new writes |
| 3 | Fetches SEC Form 4 filings and parses insider transactions | `insider_trades` |
| 4 | Fetches 10-K and 10-Q filing metadata and narrative sections | `sec_financials` rows and narrative columns |
| 5 | Fetches narrative sections from filing HTML when missing | `narrative_mda`, `narrative_risk_factors`, `narrative_legal`, `narrative_commitments`, `narrative_buybacks`, `narrative_liquidity`, `narrative_subsequent` |
| 6 | Sends risk factors and MD&A plus other sections to the LLM briefing layer | `risk_score`, `risk_summary`, `risk_sentiment`, `md_a_summary`, `full_sentiment`, `comprehensive_summary` |
| 7 | Fetches ETF N-PORT / N-CEN filings | `sec_etf_reports` |
| 8 | Parses ETF holdings from N-PORT documents | `etf_holdings` |
| 9 | Pulls latest Yahoo Finance prices and fundamentals | `price_history`, `daily_snapshot`, and `universe.market_cap` / `last_updated` |
| 10 | Computes drawdown and investment scores using valuation + narrative risk | `daily_snapshot.quality_score`, `daily_snapshot.investment_score`, `daily_snapshot.valuation_tier`, `daily_snapshot.investment_verdict` |
| 11 | Rolls the per-ticker movement statistics (average daily move, 60-day realized vol) into one row each and computes the company/ETF resilience scorecards (20 evidence-backed answers each) for every active ticker in `universe` | `movement_stats`, `company_scorecard` |
| 12 | Writes an execution record | `pipeline_runs` |

### Narrative scoring path

The narrative part is the key value-add:

```mermaid
flowchart LR
    A[sec_financials report_url] --> B[Fetch filing HTML]
    B --> C[Extract narrative sections]
    C --> D[Save raw narrative JSON blobs]
    D --> E[LLM briefing / summarization]
    E --> F[Save risk score, MD&A summary, sentiment]
    F --> G[Feed narrative signals into investment scoring]
```

This means the score is not just based on price and valuation. It also includes:

- risk-factor severity
- MD&A tone and summary
- overall filing sentiment
- ETF-specific SEC metrics when applicable
- SEC companyfacts numeric fields when available

### SEC pull strategy

- `Form 4` insider filings are pulled per stock/CIK from the SEC submissions API.
- `N-PORT` / `N-CEN` filings are pulled per ETF/CIK from the SEC submissions API.
- The code does not do one global SEC pull and then try to map everything afterward. It iterates ticker by ticker.
- For stock filings, the worker keeps all `10-K` and `10-Q` rows from the last 365 days.
- The numeric filing fields in `sec_financials` are populated from SEC `companyfacts` data.
- The LLM step runs only on the latest `10-K` per ticker.
- You can skip the Form 4 step entirely with `--skip-form4` when rerunning after the insider data is already loaded.
- Even when Form 4 is enabled, duplicate database writes are prevented by the `insider_trades` unique constraint plus `INSERT OR IGNORE`.

### LLM call budget

- `Form 4` parsing uses no LLM calls.
- `N-PORT` / `N-CEN` parsing uses no LLM calls.
- The LLM is used only for the latest 10-K narrative briefing in `sec_financials_worker.py`.
- Per filing, the current flow can make up to 8 LLM calls:
  - 1 for risk factors
  - 1 for MD&A
  - 1 each for legal, commitments, buybacks, liquidity, and subsequent events
  - 1 for the combined narrative briefing
- With the latest-10-K-only stock pull, the upper bound is `8` LLM calls per stock.
- If a filing is missing some narrative sections, the actual call count can be lower.
- In the current seeded universe, the SEC work is driven by 165 stocks and 21 ETFs, but only the narrative-bearing 10-K / 10-Q rows trigger LLM usage.

If you want to reduce LLM cost later, the next optimization is to add a “summarized already” flag so the worker skips rows that were processed in a previous run.

### Narrative provider switch

The narrative layer is driven by environment variables:

- `NARRATIVE_PROVIDER=openai|cohere|nim`
- `NARRATIVE_MODEL=<provider model name>`
- `NARRATIVE_MAX_RPS=<requests per second>`
- `NARRATIVE_FALLBACK_PROVIDER=nim` to fail over on HTTP 429 from the primary provider
- `NARRATIVE_FALLBACK_MODEL=<fallback provider model name>` if the failover provider needs a different model

If you change `NARRATIVE_PROVIDER`, you also need to set the matching API key:

- `openai` uses `OPENAI_API_KEY`
- `cohere` uses `COHERE_API_KEY`
- `nim` uses `NVIDIA_NIM_API_KEY` and `NVIDIA_NIM_API_BASE`

So yes, the goal is that provider switching becomes an env change, not a code change.
The current implementation already routes OpenAI, Cohere, and NVIDIA NIM through the same narrative interface.
If the primary provider returns HTTP 429 and `NARRATIVE_FALLBACK_PROVIDER` is set, the worker will retry that same request once against the fallback provider instead of stopping the pipeline.

### Database tables at a glance

- `universe`: the active ticker list and classification metadata
- `price_history`: daily close/volume per ticker -- a 5-year backfill on first sight, then the trailing 30 sessions rewritten each run
- `daily_snapshot`: latest price, drawdown, valuation, and score snapshot
- `movement_stats`: materialized per-ticker average daily move (5Y and 60D) and 60-day realized volatility, recomputed each run
- `company_scorecard`: evidence-backed 20-answer resilience card per active stock/ETF, with score columns, confidence and JSON answers/evidence
- `scorecard_benchmarks`: fetched benchmark closes (SPY/SMH/NVDA/ITB/XHB/XLE/USO/ITA/QQQ/GLD/TLT/HYG) for scorecard betas and diagnostics
- `etf_fund_meta`: yfinance-sourced ETF metadata (expense ratio, AUM, inception, beta, category)
- `insider_trades`: Form 4 insider transaction records
- `sec_financials`: 10-K / 10-Q filing metadata, narrative text, and LLM outputs
- `sec_etf_reports`: ETF filing metadata and fund-level metrics
- `etf_holdings`: holdings extracted from ETF filings
- `pipeline_runs`: run history and execution summary

### Movement statistics (`movement_stats.py`)

The dashboard's **Average Daily Move** table used to compute itself in the browser: a
`LAG()` window function over the whole `price_history` table (~544k rows) through
sql.js, on the main thread. Measured at ~0.9s of blocking work on every Market page
visit, to re-derive a number that only changes when the pipeline runs.

Step 4g now materializes it once per run:

| Column | Meaning |
| --- | --- |
| `avg_abs_move_5y_pct` | mean absolute daily return over the full stored history |
| `avg_abs_move_60d_pct` | same, last 60 sessions -- the horizon to size a trade against |
| `realized_vol_60d_pct` | annualized stdev of 60 daily log returns, to compare against IV |
| `corporate_action_rows` | returns excluded as corporate actions |
| `observations_5y` / `_60d` | return count behind each average |
| `last_price_date` | newest price in the series, so the UI can flag staleness |

Two deliberate exclusions:

- **Corporate actions.** `price_history.close_price` is an unadjusted close, so a
  2:1 split reads as a -50% "move". Any single-session return ≥ 20% is dropped from
  the averages and counted in `corporate_action_rows` instead.
- **Thin history.** Below 20 clean returns the averages are stored as `NULL` rather
  than reported as a statistic; the UI renders `--`.

Backfill an existing database without a full pipeline run:

```bash
PYTHONPATH=src python -m stock_hunter.movement_stats --db drawdown_analyzer.db
```


### Rerun behavior

- `insider_trades`, `price_history`, `sec_etf_reports`, and `etf_holdings` are deduped at the database layer.
- `daily_snapshot` is refreshed per ticker, so the latest run replaces the prior snapshot row.
- `sec_financials` is keyed by filing identity, then enriched in place with narrative text and LLM outputs.
- `pipeline_runs` always gets a new row for each execution.
- If you already loaded Form 4 data and want to avoid the extra SEC requests, use `--skip-form4`.
- If you want to rebuild only the filing/narrative side without touching Form 4 or ETF tables, use `--reset-financials`.
- `--reset-financials` will now rebuild the last 365 days of `10-K` and `10-Q` filings instead of a 5-year filing history.
- If the SEC filing rows already exist and the pipeline failed during the LLM pass, use `--resume-llm` to continue from Step 1b without refetching filings or reprocessing complete LLM rows.

### Weekly $50B universe scan

`.github/workflows/universe-scan.yml` runs weekly (Sunday, plus `workflow_dispatch` for a manual run) and
is the **sole source of the active universe** -- there is no hardcoded fallback seed list, since
`data/universe_50b.csv` is a real, git-tracked artifact a fresh clone already has before the pipeline
ever runs, so nothing needs to be pre-seeded:

1. **Phase 1 (~60 min, deliberately conservative pace)** -- downloads the free, keyless NASDAQ Trader
   listed-company files (`nasdaqlisted.txt` + `otherlisted.txt`, ~13,000 symbols across NYSE/NASDAQ/etc.,
   stocks + ETFs, each file already flags which are ETFs) and checks every single one: market cap for
   stocks (`Ticker.fast_info['marketCap']`), AUM for ETFs (`Ticker.info['totalAssets']` -- ETFs don't have
   a market cap in the traditional sense, and `fast_info` doesn't expose AUM, confirmed by testing both
   against real tickers). An earlier plan to batch this via Yahoo's `v7/finance/quote` endpoint turned out
   to be dead on arrival -- that endpoint now requires session/crumb auth and returned a flat `401` when
   tested live, so this is genuinely one request per symbol, paced deliberately slowly (a small sleep
   between calls) specifically to avoid Yahoo throttling/blocking a scan this size, not for speed.
2. **Phase 2 (cheap)** -- for just the small survivor list from Phase 1, one more pass fetches
   name/sector/industry, producing `(ticker, name, asset_type, sector, industry, market_cap)`. Also
   **excludes non-US-headquartered stocks here** (via `info['country']`) -- ADRs like BHP, ASML, TSM, SAP,
   SONY, NVO, BABA clear the market-cap bar easily but are foreign private issuers under SEC rules, filing
   20-F/6-K instead of 10-K/10-Q, which this pipeline's SEC-fundamentals workers don't parse. Keeping them
   would mean screening names this pipeline structurally can't get good fundamentals data for. ETFs are
   never excluded by this check (a US-domiciled fund's holdings being international doesn't change that
   the fund itself files normally).
3. Writes `data/universe_50b.csv` and commits it back to the repo.

`pipeline.py` calls `schema.sync_universe_from_csv()` on every run (right after `init_db()`/`migrate_db()`)
to reconcile the `universe` table against whatever this CSV currently says: every ticker in the CSV is
upserted as `active`, and any ticker that's currently `active` but *not* in the CSV gets marked `inactive`
(not deleted -- its `price_history`/`sec_financials`/etc. stay intact, it just stops being actively
screened). This makes membership genuinely two-way: a ticker that drops below $50B falls out of the
active universe on the next pipeline run after that happens, rather than lingering forever.

### Weekly dependency audit

`.github/workflows/dependency-audit.yml` runs every Monday (plus
`workflow_dispatch`) and checks the Python services' declared dependencies for:

1. **Known vulnerabilities** — the exact set pip would install is pinned to a
   temporary file and audited with `pip-audit` (PyPI/OSV advisories). This
   includes transitive dependencies.
2. **Outdated direct dependencies** — the resolved version is compared to the
   latest release on PyPI.
3. **Upgrade conflicts** — for every flagged package, the workflow rewrites its
   requirements line to the recommended version in a temp copy and re-runs
   `pip install --dry-run --report`. The report shows any other packages the
   resolver would change, or that resolution becomes impossible.

If there is something actionable, the workflow opens a single
**`dependency-audit`** issue and refreshes its body each week. When a later run
is clean, it comments on and closes that issue. If nothing is found, no issue
is opened.

Run it locally the same way (this needs `pip install pip-audit`; everything else
is already in `requirements.txt`):

```bash
PYTHONPATH=src python -m stock_hunter.dependency_audit \
  --requirements requirements.txt \
  --requirements infra/functions/position_monitor/requirements.txt \
  --output-dir dependency-audit
```

This writes `dependency-audit/dependency-audit.md` (the GitHub issue body) and
`dependency-audit/dependency-audit.json` (machine-readable), and prints the
Markdown to stdout. `--no-conflict-check` skips the slower resolver checks;
`--fail-on-findings` exits `2` instead of `0` when there is something to fix.

**Caveat:** because requirements use open ranges (`pkg>=x`) rather than exact
pins, a clean install already picks the newest compatible release, so
"outdated" findings for direct dependencies are rare by design. The audit is
most useful for vulnerabilities (including transitive ones) and for showing how
far each declared floor lags latest. Committing a lock file would make weekly
comparisons fully reproducible.

### 4. Query 10-K and 10-Q Financials from the SQLite Database

Run the query helper to inspect top drawdowns, SEC Form 4 insider trades, and 10-K / 10-Q financial reports from terminal:

```bash
PYTHONPATH=src python -m stock_hunter.query_db
```

Or query `sec_financials` directly in SQLite:
```bash
sqlite3 drawdown_analyzer.db
```
```sql
SELECT ticker, form_type, filing_date, fiscal_year, revenue_usd, net_income_usd, operating_income_usd, total_assets_usd, total_liabilities_usd, stockholders_equity_usd, eps_diluted, report_url
FROM sec_financials
WHERE form_type IN ('10-K', '10-Q')
ORDER BY filing_date DESC
LIMIT 20;
```

The numeric columns above are filled from SEC `companyfacts` when available.

To verify that narrative summaries are being written, run:
```sql
SELECT
  ticker,
  form_type,
  filing_date,
  accession_number,
  risk_score,
  risk_summary,
  md_a_summary,
  full_sentiment,
  comprehensive_summary,
  (CASE WHEN narrative_mda IS NOT NULL THEN 1 ELSE 0 END +
   CASE WHEN narrative_risk_factors IS NOT NULL THEN 1 ELSE 0 END +
   CASE WHEN narrative_legal IS NOT NULL THEN 1 ELSE 0 END +
   CASE WHEN narrative_commitments IS NOT NULL THEN 1 ELSE 0 END +
   CASE WHEN narrative_buybacks IS NOT NULL THEN 1 ELSE 0 END +
   CASE WHEN narrative_liquidity IS NOT NULL THEN 1 ELSE 0 END +
   CASE WHEN narrative_subsequent IS NOT NULL THEN 1 ELSE 0 END) AS narrative_sections_present
FROM sec_financials
WHERE ticker = 'AAPL'
ORDER BY filing_date DESC;
```

### Real LLM integration test

Run this only when you want to hit the real provider API:

```bash
RUN_REAL_LLM_TESTS=1 PYTHONPATH=src python -m unittest tests.test_financials_integration
```

It requires:
- `NARRATIVE_PROVIDER=openai|cohere|nim`
- the matching API key in `.env` or your shell environment

## Weekly options premium screener

`premium_screener.py` uses the pipeline's stored analytics plus a live `yfinance` lookup to shortlist
stocks **and ETFs** for short-dated premium-selling strategies (cash-secured puts, put credit spreads,
covered calls). It is a screening aid for narrowing the universe, **not** a trade recommendation or
profit guarantee -- it has no view on broad-market direction, true options-market liquidity beyond
open interest, or position sizing.

```bash
# Cash-secured put candidates (default strategy)
PYTHONPATH=src python -m stock_hunter.premium_screener

# Covered call candidates, limit to 8 final picks
PYTHONPATH=src python -m stock_hunter.premium_screener --strategy covered_call --max-picks 8

# Put credit spread candidates against a specific database file
PYTHONPATH=src python -m stock_hunter.premium_screener --strategy put_credit_spread --db-path pipeline_runs/drawdown_analyzer.db

# Sell strikes further/closer to the money, and a wider/narrower credit spread
PYTHONPATH=src python -m stock_hunter.premium_screener --strategy put_credit_spread --short-otm-pct 0.08 --spread-width-strikes 3

# Volatility-normalized short strike: a 15-delta put instead of a flat 5% OTM
PYTHONPATH=src python -m stock_hunter.premium_screener --strategy put_credit_spread --short-strike-method delta --short-delta 0.15

# One-sigma short strike, and $10-wide ETF spreads whose long leg is picked by open interest
PYTHONPATH=src python -m stock_hunter.premium_screener --strategy put_credit_spread --short-strike-method sigma --short-sigma 1.0 --spread-width-mode etf --fixed-spread-width 10
```

What it does, in order (this is the actual execution order -- the code's own step numbering matches):

0. **Macro/regime gates** (see "Macro/regime gates" below for the full detail) -- before touching any
   individual ticker, two whole-run checks: an **FOMC proximity check** (every strategy, including
   `covered_call`) refuses new trades if a Fed rate decision falls within the option's life, and a
   **market regime + VIX check** (`cash_secured_put` / `put_credit_spread` only) refuses new trades if
   the broad market itself and VIX aren't healthy enough to sell bullish/neutral premium into. If any
   check fails, the run stops immediately with `result["blocked_reason"]` set and nothing else below
   happens this cycle.
1. **Avoid list** -- hard-excludes any ticker with `distress_scores.risk_level = 'Material solvency
   concerns'`, a bankruptcy-related 8-K in the trailing 180 days, or `daily_snapshot.risk_score >= 65`.
   Insider selling is intentionally **not** a hard exclude: this universe is mega-cap-only, where
   executives are paid largely in equity, so routine (often pre-scheduled 10b5-1) diversification
   sales are normal regardless of outlook, and testing showed little correlation between heavy insider
   selling and near-term price direction for these names. Instead, insider activity (distinct
   open-market sellers and total dollar value sold, trailing 180 days) is surfaced as informational
   `#Sellers` / `InsSel$M` columns on every candidate so you can weigh it yourself -- it still
   contributes a small weight inside `daily_snapshot.risk_score` itself, so it isn't entirely ignored,
   just not treated as disqualifying on its own.
2. **Strategy fit ranking + trend filter** -- from what's left, `cash_secured_put` and
   `put_credit_spread` additionally require the live price to be above its trailing `--sma-period`
   (default 50) day simple moving average (both legs from the same live daily-close series, falling back to
    stored `price_history` per ticker) -- both are
   bullish/neutral strategies, so a name in a confirmed downtrend is rejected with the specific
   price/SMA values shown, same as any other rejection reason. `covered_call` is exempt, since it's
   often written specifically to generate income on a name that's lagging. Survivors are then ranked by
   `drawdown_opportunity_score` (cash-secured puts / put credit spreads -- you want a name pulled back
   further than usual) or `investment_score` (covered calls), after a minimum `quality_score` bar, and
   the top `--pool-size` proceed to the more expensive per-ticker checks below (default 0 = no cap,
   evaluates the entire eligible universe -- raising the universe size or a busy CI schedule are the
   only reasons to set this to something smaller).
3. **Earnings exclusion** -- drops any candidate with an earnings date (via `yfinance`'s calendar)
   inside the next 7 days, since an earnings print is the most common way a short-dated premium trade
   blows up.
4. **Options chain check** -- pulls an expiration near a 10-day soft target (4-20 days out) via
   `yfinance`, then:
   - **cash_secured_put / covered_call** (single leg): picks a strike out-of-the-money -- below current
     price for puts, above for calls -- rather than at-the-money, using `--short-strike-method`
     (`otm_pct`, `sigma`, or `delta`; see "Short-strike selection" below). If no strike there clears
     `--min-premium-pct-of-strike` (the ROI%% floor, default 0.5%) even after walking toward the money,
     retries a later expiration (up to 20 days out) before giving up on the ticker entirely.
   - **put_credit_spread** (two legs): sells that same short strike, then buys a further-out-of-the-money
     protective put -- how far is sized **dynamically off the short leg's own IV**, not a fixed strike
     count (see "Dynamic spread width" below for the exact formula), or as a **fixed dollar width**
     under `--spread-width-mode fixed/etf` (see "Fixed-width / ETF spread mode"). Fixed-width mode also
     chooses the long leg by open interest. Full spread
     economics priced off a **conservative bid/ask fill** (sell the short leg at its bid, buy the long
     leg at its ask) as the primary `Credit`/`MaxLoss`/`RoR%`/`BrkEven` figures -- not the more
     optimistic mid-price, which assumes a fill you might not actually get. The mid-price value is
     still shown as a secondary `MidCr` reference column (upside if you get filled better than the
     conservative assumption), but a spread that isn't a genuine credit even at the conservative fill
     is not viable and is skipped outright.
   All contract types compare implied volatility to trailing realized volatility (computed from the
   live daily-close series, falling back to stored `price_history`) as a rough "is the premium rich
   enough to bother selling" signal, and attach a
   `ProbOTM%` column -- see "Probability of profit" below.
5. **Correlation diversification** -- greedily selects the final candidate list so no two picks exceed
   a 0.70 trailing 90-day return correlation, avoiding a final list that's secretly one concentrated
   sector bet.

**Probability of profit (`ProbOTM%`):** every candidate includes a Black-Scholes estimate of the
probability that strike finishes out-of-the-money at expiration (for a put, price finishes above the
strike; for a call, below it), computed from that contract's own implied volatility, the live spot
price, and days to expiration (`--risk-free-rate`, default 4.5%, is the only external assumption). This
is a **model estimate, not a guarantee or a backtested figure** -- it assumes lognormal returns (the
standard Black-Scholes simplification, which real markets don't perfectly follow) and estimates the
probability of finishing OTM at expiration specifically, not the probability that this strategy's actual
exit rules (profit target / loss stop / early close) end up profitable.

**Price freshness:** `quality_score`, `risk_score`, and `drawdown_opportunity_score` come from
`daily_snapshot`, i.e. whatever the last full pipeline run computed -- these aren't intraday-sensitive.
Everything else is refreshed from a single batched live `yfinance` daily-close pull at screener runtime
(`--live-history`, on by default; `--no-live-history` forces stored `price_history` everywhere):
the market-regime 200-day SMA, each ticker's 20/50-day trend and pullback geometry, the 30-day
realized-volatility estimate, the displayed `Price`, and every OTM strike target. `price_history` is
only refreshed once a week by the pipeline, so without this a Monday run compared today's market
against closes up to a week old and the trend gate couldn't see anything since the last pipeline run.
`yfinance` is asked once for the whole ~280-name universe (a few seconds) rather than ~280 throttled
per-ticker requests; any symbol it can't answer for falls back to stored `price_history` for the
trend/pullback/vol gates and to the stored `daily_snapshot` price (marked with a trailing `*` in the
report), and the market gate fails open with a note if neither source has enough history.

**Drawdown / 52-week-low context:** every candidate row also shows `CurrDD%` (current drawdown from the
52-week high, negative), `AvgDD%` (this ticker's own historical average drawdown magnitude, from
`drawdown_summary`), and `Lo52wGap%` (how far the live price sits above its 52-week low). A low
`Lo52wGap%` combined with a deep `CurrDD%` flags a name trading near its yearly low -- useful context
for cash-secured puts / put credit spreads, where you're implicitly betting the stock holds or bounces
from around current levels, but it's a data point to weigh, not a signal that a bounce is imminent.

**Filtered-out reporting:** every ticker that didn't make the final candidate list is tracked with a
specific reason -- avoid-list hit, missing snapshot data, below the strategy's quality bar, ranked
outside `--pool-size`, upcoming earnings, no usable weekly option chain / non-viable spread economics,
or too correlated with an already-picked name. `print_report` renders this as a full table by default;
pass `--no-show-rejected` to suppress it for a shorter run. Candidates + rejected always sum to the
full active-stock universe -- no ticker silently disappears without a logged reason.

**Macro/regime gates:** two independent whole-run checks before any individual ticker is screened, since
no amount of stock-picking protects a single-name short-premium position from a genuine systemic shock or
a scheduled market-wide volatility event:

- **FOMC proximity** (`--fomc-lookahead-days`, default 10, matching the weekly option window) -- refuses
  new trades **for every strategy, including `covered_call`** -- if a Fed rate decision falls within the
  option's life. Unlike the market regime/VIX checks below, this isn't about bullish-vs-bearish exposure:
  a rate-decision gap risk threatens a short premium position on either side of the market (short put
  *or* short call), so it isn't exempted for `covered_call` the way the trend-based checks are.
  Deliberately does **not** try to model hike-vs-cut direction/sentiment ("hike -> stocks down") -- that
  needs a live data feed (CME FedWatch, fed funds futures) to do reliably, and even then the intuition is
  often wrong in practice, since rate moves are usually priced in well before the meeting and it's the
  *surprise* relative to consensus that actually moves markets, not the raw direction. This only flags
  elevated event-risk during the option's life, the same treatment the earnings-exclusion check above
  already gives an earnings print -- just applied market-wide instead of per-ticker. Meeting dates
  (`FOMC_MEETING_DATES` in `premium_screener.py`) are a static, hand-maintained list off the Fed's
  published calendar (currently populated through end of 2027) -- update it when the Fed publishes a new
  year's calendar (typically the prior autumn), and periodically re-verify, since an occasional meeting
  date does get rescheduled.
- **Market regime** (`cash_secured_put` / `put_credit_spread` only, bullish/neutral strategies) --
  refuses new trades if `--market-index` (default SPY) is below its trailing `--market-sma-period`
  (default 200) day SMA, the standard "don't sell premium into a confirmed bear market" rule.
- **VIX pause** (`cash_secured_put` / `put_credit_spread` only) -- refuses new trades if VIX is at/above
  `--vix-threshold` (default 30), a systemic-stress signal.

The market regime and VIX checks fail open (treat conditions as healthy) if the underlying data can't be
fetched, logged as such rather than silently assumed, and both are exempt for `covered_call`, consistent
with it not requiring an uptrend -- the FOMC check has no such exemption or fail-open case (its calendar
is a static local list, not a live fetch that can fail). When any gate trips, the run stops before any
per-ticker work and reports why via `result["blocked_reason"]` -- this is a whole-run gate, not a
per-ticker rejection, so no individual stock's quality can override it.

**Concentration risk (`ConcRisk`):** every candidate also shows an LLM-derived 0-100 estimate of
structural product/customer/supplier/geographic concentration (e.g., "manufacturing concentrated with
outsourcing partners in China, India, Taiwan"), extracted from the latest 10-K's risk-factor and MD&A
text -- the same text already fetched for other narrative scoring, no new data source. Informational
only, not a filter, for the same reason insider selling isn't a hard exclude: LLM-derived signals here
are noisier than the numeric distress/risk scores. Detail text for any candidate scoring >= 30 prints
below the table.

The LLM is **always called**, for every filing -- there is no keyword-based gate that skips the call and
defaults to 0. An earlier version tried to save LLM calls by only asking when a keyword-anchored excerpt
found concentration-signaling language anywhere in the text, defaulting to a "verified" 0 otherwise; in
practice this meant 143 of 153 filings in one real run scored exactly 0 with the LLM never actually
consulted, since the keyword list isn't exhaustive -- a 0 that looked authoritative but wasn't. The
keyword-anchored excerpt is still used *when it finds a match* (better-targeted text than a blind prefix,
verified against a real AAPL 10-K where the disclosure was present but outside a naive first-N-characters
window), but when no keyword matches, the LLM still gets called on a plain prefix of the available text
rather than being skipped -- every `ConcRisk` value, including 0, now reflects an actual LLM judgment.

**ETF candidates:** ETFs are screened alongside stocks (previously stock-only), using the same avoid-list,
SMA trend filter, macro gates, and liquidity floor. Two ETF-specific adjustments:
- **Leveraged/inverse exclusion** -- any ETF whose name matches a leveraged/inverse pattern (2x/3x/Ultra/
  Inverse/Bear/etc.) is hard-excluded. These products have well-documented structural volatility decay
  from daily rebalancing (NAV erodes over multi-day holds even if the underlying index round-trips to its
  starting price) that makes them generally unsuitable for premium-selling. None are in this project's
  default universe today, but this guards against future additions.
- **`ConcRisk` shows `N/A` for ETFs**, not a numeric 0 -- ETFs don't file 10-Ks, so there's no
  risk-factor text to extract concentration disclosures from. A 0 would misleadingly read as "verified no
  concentration" rather than "not applicable."

In practice, ETFs pass the filters fine but don't always win a `--pool-size` slot for `cash_secured_put`/
`put_credit_spread`, since those strategies rank candidates by `drawdown_opportunity_score` and broad
ETFs rarely look as "beaten down" as individual stocks do on that metric -- they show up more often
under `covered_call`, which ranks by `investment_score` instead. Raise `--pool-size` to see more ETF
candidates ranked further down the list.

**Liquidity floor (`--min-open-interest`, default 20):** every leg of every candidate must individually
clear this open-interest minimum. ~100 OI is the widely-cited practitioner threshold (spreads commonly
blow out past 10-20% of the option's value below it), but the default here is deliberately lower to admit
thinner names -- fills are still possible below 100, just less reliably at a fair price. Treat thin OI as
a liquidity warning to weigh yourself, not a hard fill guarantee either way. Applies to both legs of a
`put_credit_spread`, not just the short leg.

**Strike walk-in (single-leg strategies only, `--min-premium-pct-of-strike`, default 0.1%):**
`--short-otm-pct` is only a *starting point* for `cash_secured_put`/`covered_call` -- broad, liquid names
(e.g. VOO) can have a literal $0.00 bid at a 5%-OTM strike, which isn't conservatively priced, it's not
tradeable at any price. Instead of reporting a dead $0 premium, `_walk_to_viable_strike` steps one strike
at a time toward the money (never crossing into it, since that would change the position's risk character
entirely) until the bid clears this floor as a fraction of the strike price, or the money is reached first
with no viable strike found. Which candidates walked, and how far, is shown in a "Strike walk-in" section
of the report so it's never silent. `put_credit_spread` doesn't need this -- its own non-positive-credit
check already serves a similar purpose.

**Short-strike selection (`--short-strike-method`, default `otm_pct`):** the short leg used to be
chosen only by a flat `--short-otm-pct` distance (5% OTM by default), which quietly means very
different risk on different names: 5% OTM is roughly 1.0+ standard deviations on a 15%-IV utility and
only ~0.4 sigma on a 60%-IV growth stock. Two volatility-aware alternatives are available:

- `sigma` -- target `--short-sigma` (default 1.0) IV-implied standard deviations OTM, using the
  chain's ATM implied volatility as the reference vol:
  ```
  target_price = spot -/+ spot * (ATM IV / 100) * sqrt(days_to_expiration / 365) * --short-sigma
  ```
- `delta` -- target `--short-delta` (default 0.15, i.e. a "15-delta put"), computing each strike's own
  Black-Scholes delta from its own IV and picking the strike closest to the target. This is the
  convention options desks quote and the one that accounts for skew (OTM puts usually carry higher IV
  than ATM).

Both fall back to the flat `--short-otm-pct` method when IV is missing, and the report's `Delta` and
`Sig` columns show the risk the chosen strike actually represents. `otm_pct` remains the default so
existing runs are unchanged.

**Fixed-width / ETF spread mode (`--spread-width-mode`, default `expected_move`):** `expected_move`
keeps the IV-scaled width described below. `fixed` uses `--fixed-spread-width` (dollars) for every
ticker. `etf` applies that fixed width only to `universe.asset_type = 'ETF'` and the expected-move
width to stocks. This exists because broad-index chains have wide strike spacing and deep-OTM strikes
with thin open interest: the IV-scaled width often lands on a long leg with only a handful of
contracts, which then fails the OI floor even though a nearby strike is extremely liquid. In
`fixed`/`etf` mode the long leg is therefore chosen **by open interest** inside a
`+/-LONG_LEG_WIDTH_TOLERANCE` (25%) band around the target width, rather than by exact arithmetic
distance -- e.g. a target $10 width will pick an $11-wide strike with 5,000 OI over a $10-wide strike
with 10 OI. When `--fixed-spread-width` is unset, the width auto-tiers to **$5 for an underlying under
$100 and $10 above**. Which candidates used a fixed width, and the long-leg OI that drove the choice,
is shown in a "Fixed-width spreads" report section.

**Dynamic spread width (`put_credit_spread` only, `--expected-move-width-fraction`, default 0.35):**
the protective long leg's distance from the short leg used to be a fixed strike count
(`--spread-width-strikes`) regardless of how volatile the underlying actually was -- the same width for
a sleepy blue chip and a name that swings 5% a day. Now it's sized off the short leg's own IV via the
standard 1-standard-deviation "expected move" formula:
```
expected_move = short_strike * (IV / 100) * sqrt(days_to_expiration / 365)
width_target  = expected_move * --expected-move-width-fraction
```
then the real option chain is walked outward from the short strike (minimum 1 strike away, always) until
the cumulative strike distance first meets or exceeds `width_target`. 0.35 is a judgment call, not derived
from a backtest -- it was chosen because it roughly reproduces the old fixed-2-strike default for a
"normal" ~30% IV name, while genuinely widening for high-IV names (verified: an 80% IV case produced a
4.5x wider spread than a 15% IV case at the same spot price/DTE) and narrowing for low-IV ones. Falls back
to the fixed `--spread-width-strikes` count only when the short leg's IV is unavailable (rare) -- shown in
a "Width basis" report section when that happens, so the fallback is never silent. If the chain doesn't
have enough strikes to reach the IV-based target, that candidate is rejected with the specific dollar
target and expected move shown, same as the existing "not enough strikes" case.

**Hard max-loss cap (`put_credit_spread` only, `--max-loss-dollars`, default unset):** the width-target
formula above optimizes for premium relative to volatility, not an absolute dollar ceiling -- and because
the long leg gets cheaper as it moves further OTM, a wider spread's extra premium never keeps pace with
its extra max loss (`return_on_risk_pct` actually gets *worse*, not better, the wider you go). So on the
highest-IV names -- the ones with the juiciest-looking premium -- the width-target formula also produces
the largest dollar max loss, compounding risk exactly where it's least visible from the premium number
alone. `--max-loss-dollars` is a hard position-sizing ceiling that overrides the width-target formula
entirely: once the short/long legs are picked, if per-contract max loss (one contract = 100 shares) would
exceed this cap, the spread is narrowed one strike at a time -- regardless of what
`--expected-move-width-fraction` targeted -- until it fits under the cap, or rejected outright if even the
narrowest possible (1-strike) spread still exceeds it. Trimmed candidates are called out in a "Narrowed
below the width target by --max-loss-dollars" report section, same transparency pattern as the IV-fallback
case above. This is deliberately a hard cap rather than folding into the Edge Score's `return_on_risk_pct`
component -- a ranking weight can be outvoted by other signals scoring well; a cap can't be.

**Edge Score (`Edge` column, drives sort order in both report tables):** a composite 0-100 ranking score
blending everything else already computed for a candidate, so you don't have to eyeball a dozen columns
to judge which candidate is actually best. Weights (`EDGE_SCORE_WEIGHTS` in `premium_screener.py`) are a
judgment call, not derived from a backtest of the score itself -- they're listed here so they're
inspectable and adjustable, not a black box:

| Component | Weight | What it captures |
|---|---|---|
| Probability of profit (`ProbOTM%`) | 30% | Most direct "will this trade work out" signal already computed |
| Fundamental quality (`quality_score`) | 20% | Less likely to have a company-specific adverse surprise |
| Inverse risk score (`100 - risk_score`) | 15% | The distress/8-K/insider composite that already excludes avoid-list names |
| IV premium over realized vol | 15% | Richer premium relative to the stock's own recent actual movement |
| Return potential | 10% | Return-on-risk (spreads) or premium-as-%-of-strike (single-leg) |
| Inverse concentration risk | 5% | ETFs/unscored treated as neutral (50), not a bonus -- "not scored" isn't "verified safe" |
| Liquidity (log-scaled OI) | 5% | Diminishing returns above ~500 OI, so this can't dominate the score |

After the Edge Score is computed and used to rank/select candidates (feeding into the correlation
diversification step), two further adjustments can scale it down for final candidates:

1. The day-of-week backtest below, based on their empirical historical breach rate -- a 0% breach rate
   leaves the score unchanged, a 100% breach rate would halve it.
2. `apply_short_squeeze_penalty`, **`covered_call` only** -- a short call is at risk if the underlying
   spikes up, and a stock with a high percentage of its float already sold short is more prone to exactly
   that (a short squeeze forces short sellers to buy back shares, pushing price up further). Once
   `short_percent_of_float` (from `daily_snapshot`, sourced from yfinance's FINRA-derived data -- see the
   "Short interest" section below for staleness caveats) exceeds 10%, the score scales down proportionally,
   capped at a 50% cut once short interest reaches 2x that threshold (20%+). Deliberately **not** applied
   to `cash_secured_put`/`put_credit_spread` -- a squeeze pushes price *away* from a short put's strike,
   so the same signal that's a warning sign for a short call is not a warning sign for a short put.

Both are deliberately screening aids for ranking already-filtered candidates against each other, not a
standalone probability or expected-return estimate.

**Short interest (`ShortFlt%` column):** percentage of a stock's float currently sold short, pulled from
the same `yfinance` `.info` call already made for PE/dividend yield (no extra API call). This is FINRA
settlement data republished twice monthly with a multi-day lag -- it does not get fresher by running the
pipeline more often, and `N/A` (not `0%`) means yfinance simply doesn't have it for that ticker, most
often smaller/newer names or ETFs. High short interest is a genuinely two-sided signal, not simply "more
downside risk": it raises real squeeze risk for a short call (factored into Edge Score above), but the
same squeeze dynamic is actually favorable for a short put (pushes price away from the strike) -- so it's
shown as pure information for `cash_secured_put`/`put_credit_spread`, never factored into their score.

**Day-of-week entry backtest (`--show-day-of-week-backtest`, on by default):** for the final candidates
only (after all other filters and correlation diversification), backtests whether entering on a Tuesday
vs. a Wednesday historically led to more or fewer strike breaches before expiration. Answers a real
question with a real limitation: yfinance only provides intraday bars for the trailing ~60 days, so a
5-year lookback can only use **daily** OHLC -- there is no way to know what a stock was doing at a
specific hour on a Tuesday three years ago. So this is a day-level approximation, not the literal
"Tuesday 12-4pm vs. Wednesday 11am-4pm" comparison: for every historical Tuesday/Wednesday over the
trailing 5 years, it sets a hypothetical short strike at `--short-otm-pct` from that day's close, finds
the next weekly-style expiration (rolling to the following Friday nearest the 10-day soft target, within
4-20 days out, mirroring `_find_weekly_expiration`'s live window), and checks whether the daily low (puts)
or high (calls) breached that strike at any point before expiration. Runs only against final candidates
(not the whole pool), so the added cost is small -- typically 3-10 extra yfinance history fetches per
run, not hundreds. Disable with `--no-show-day-of-week-backtest` if you want to skip it.

**Considered but not built -- IV Rank:** the standard practitioner rule for "is premium rich enough to
sell" (tastytrade-style: sell when IV Rank > 50, i.e. current IV is in the upper half of its own trailing
1-year range) is genuinely different from what `IVprem`/`ProbOTM%` compute today (IV vs. 30-day realized
vol, and a point-in-time Black-Scholes probability). True IV Rank needs a year of historical daily IV
snapshots, which this project has never captured -- there's no way to compute it correctly today, and a
lower-quality substitute wasn't worth shipping. Collecting daily IV snapshots going forward (so real IV
Rank becomes available in a few months) is a reasonable follow-up if wanted.

Known gaps: no true options-market depth/liquidity scoring beyond open interest, no sub-sector/thematic
concentration check (e.g. "AI capex exposure" spanning multiple GICS sectors) beyond the per-company
concentration signal above, no true IV Rank (see above), and `yfinance`'s implied volatility/earnings-
calendar/VIX data can occasionally be stale or missing for a given ticker (the screener logs and skips
or fails open rather than failing the whole run).

## Daily dip scanner (`-4% over 5 sessions -> 15-delta put spread`)

`dip_scanner.py` operationalizes the backtest result that a 7DTE, 15-delta put credit spread entered
after a **4%+ five-session drop** won ~98% of the time with a 50% take-profit on the names below.
It is a screening tool, not investment advice or an order router: every plan is built from the live
option chain at runtime, and the historical win rate is a backtest statistic, not a promise.

```bash
# Full watchlist (the names the rule was validated on)
./scripts/scan_dip_watchlist.sh

# Only print names currently triggering (cron/Discord-friendly)
./scripts/scan_dip_watchlist.sh --alert-only

# Machine-readable output
./scripts/scan_dip_watchlist.sh --json > /tmp/dip_scan.json

# Custom universe / looser trigger / longer expiration
./scripts/scan_dip_watchlist.sh --tickers IWM,QQQ,KO --threshold -3.5 --dte 10

# Build a plan for every name, not just signals (slower: one chain pull per name)
./scripts/scan_dip_watchlist.sh --plan-all
```

Default watchlist: **KO, PEP, MO, KMB, JNJ, MRK, ABBV, MCD, WMT, CL, T, VZ, PFE, IWM, QQQ, XLK,
SCHD, VWO**. Utilities (D, AEP, SO, DUK, XEL), O, VNQ and energy/EM cyclicals are intentionally
excluded: in the same 5-year test a 4% weekly drop in those names tended to persist rather than
mean-revert. Override with `--tickers` if you want to watch them anyway.

What it does each run:

1. Pulls adjusted daily closes (auto-adjusted, so an ex-dividend drop isn't mistaken for a selloff)
   and computes the trailing `--lookback` (default 5) session return.
2. Flags the name when that return is **<= `--threshold`** (default `-4.0`). The report shows
   `SIGNAL (new)` on the first day and `SIGNAL day N` while the same selloff keeps the condition true,
   so a persistent decline doesn't look like a fresh entry every morning.
3. For signals, pulls the live chain and builds a defined-risk put spread:
   - expiration nearest `--dte` (default 7 calendar days, searched within `--min-dte` 3 to
     `--max-dte` 14);
   - short put solved to **`--delta` 0.15** from the chain's own IVs (not a flat % OTM);
   - long put chosen by open interest near the target width: **$5 under $100 / $10 above for ETFs**,
     **~2% of spot for stocks** (`--width-mode auto`); if that width has a non-positive credit at a
     realistic fill, retries half the width and then `$1`;
   - economics use the conservative fill (`short bid - long ask`) as the primary credit, with the
     mid-price shown for reference, plus max loss, breakeven, RoR, delta, sigma distance, open
     interest and the 50% take-profit buy-back price;
   - for stocks, warns when an earnings date falls inside the spread's life. ETFs skip this lookup.
4. Repeats for the whole watchlist, then prints a status table (price, 5-day return, distance to
   trigger, 20-day realized vol) and a plan for each signal.

Run it after the US close so the signal uses a completed daily bar:

```cron
35 16 * * 1-5  /path/to/stock_hunter/scripts/scan_dip_watchlist.sh --alert-only >> /path/to/stock_hunter/logs/dip_scan.log 2>&1
```

Caveats worth repeating: the original test had only ~40 independent selloff episodes (98 signal-days
cluster into them), mostly 2022 and 2025-2026; option prices are live chain quotes but the backtest
priced spreads from a modeled IV surface; single-stock spreads are wider and less liquid than IWM's;
and one max loss erases roughly 10-25 winners. Size the position off the defined max loss, not the
win rate.

### Market regime / crash filters

The scanner now prints a market-regime block by default (one extra bulk yfinance pull for QQQ, SPY,
RSP, HYG, VIX, VIX3M and the 10 sector ETFs). It is **advisory**: it never blocks a signal, it tells
you whether the crash filters are passing so you can decide whether to size down or stand aside.

Run it standalone:

```bash
PYTHONPATH=src python -m stock_hunter.crash_filters
PYTHONPATH=src python -m stock_hunter.crash_filters --json
```

Disable it in the wrapper with `--no-regime` or `SCAN_REGIME=0`:

```bash
./scripts/scan_dip_watchlist.sh --no-regime
SCAN_REGIME=0 ./scripts/scan_dip_watchlist.sh
```

**Risk-off score (0-6)** — slow regime, one point per failing filter:

| Filter | Stress when |
|---|---|
| VIX | > 25 |
| VIX term (VIX / VIX3M) | > 1.00 (inverted) |
| QQQ vs 200-day average | below |
| HYG vs 200-day average | below |
| Breadth (RSP/SPY, 20 sessions) | < -3% |
| QQQ realized vol (20d, annualized) | > 30% |

**Crash override (0-4)** — acute regime, two or more of: VIX > 35, VIX/VIX3M > 1.1, HYG < -2% over
5 sessions, average pairwise sector correlation > 0.75.

Verdict and suggested action:

| Verdict | Score | Action |
|---|---|---|
| `NORMAL` | 0-2 | full size; normal rules |
| `CAUTION` | 3-4 | half size; NEW signals only; cap concurrent positions |
| `RISK-OFF` | 5-6 | no new put spreads; manage existing positions |
| `CRASH` | override | no new risk; defined-risk hedges only |
| `UNKNOWN` | <4 usable filters | treat as `CAUTION` |

Example output:

```text
MARKET REGIME: CAUTION  (3/6 risk-off, crash override: no)  as of 2026-12-10
  [PASS] VIX                22.0   (stress if > 25)
  [PASS] VIX term           1.00   (stress if > 1.00 (inverted))
  [FAIL] QQQ vs 200dma     -4.8%   (stress if below 200dma)
  [FAIL] HYG vs 200dma     -0.9%   (stress if below 200dma)
  [PASS] Breadth 20d       +3.3%   (stress if < -3%)
  [FAIL] QQQ RV20            40%   (stress if > 30%)
  crash override (need 2 of 4):
  [ok  ] VIX > 35               22.1   (crash if > 35)
  [ok  ] VIX/VIX3M > 1.1        1.00   (crash if > 1.10)
  [ok  ] HYG 5d < -2%          +0.0%   (crash if < -2%)
  [ok  ] Sector corr > 0.75     0.46   (crash if > 0.75)
  -> crash override: no (0/4)
  -> half size; NEW signals only; cap concurrent positions
```

This is a confirmation tool, not a prediction: in 2008-2026 the crash override first fired on Lehman
day (2008-09-15) and six sessions into COVID (2020-02-27), and almost never during the 2022 grind —
which is the intended behaviour, because 2022 was a slow bear, not a liquidity crash. Use it to gate
*new* risk, not to liquidate existing positions into a bounce.

## Company & ETF resilience scorecard (`company_scorecard.py`)

Answers the same 20 questions for every active stock and ETF in `universe` (283 tickers at
the time of writing; use `--watchlist` for the built-in watchlist only), with the evidence
and caveats printed for every answer instead of collapsing to one black-box score:

| Question ID | Question |
| --- | --- |
| `q1_bankruptcy` | Could it go bankrupt / face severe solvency trouble in 5-10 years? Split into three lenses: |
| `q1a_solvency_0_24m` | Can it meet obligations over 0-24 months? (solvency lens) |
| `q1b_durability_2_5y` | Is the business durable through a 2-5 year downturn? (durability lens) |
| `q1c_terminal_5_10y` | What is the 5-10 year terminal / secular risk? (terminal lens) |
| `q2_housing_exposure` | How exposed is it to a housing crash? |
| `q3_supply_chain_exposure` | How exposed is it to supply-chain disruption? |
| `q4_war_oil_exposure` | How exposed is it to war and oil-price shocks? |
| `q5_insider_selling` | Are insiders selling heavily? (ETF: N/A -> fund distribution/scale substitute) |
| `q6_profitability` | Is it consistently profitable? (ETF: fund economics vs SPY and fees) |
| `a1_revenue_shock_30` | Could it survive a 30% revenue shock? (ETF: 5y drawdown/vol stress proxy) |
| `a2_dividend_buyback_safety` | Are the dividend and buyback safe? (ETF: distribution safety) |
| `a3_profit_quality` | Is accounting profit backed by cash? (ETF: net-of-fee relative return) |
| `a4_competitive_position` | Is it gaining or losing share versus peers? (ETF: vs SPY) |
| `a5_concentration` | Is it dangerously dependent on a few customers, suppliers or countries? (ETF: holdings/country concentration) |
| `a6_ai_capex_exposure` | How exposed is it to the AI / data-centre capex cycle? |
| `a7_tariff_china_exposure` | How exposed is it to tariffs and China / Asia? |
| `a8_valuation` | Is valuation cheap or expensive versus its own history? (ETF: 5y price range percentile, snapshot P/E placeholders ignored) |
| `a9_balance_sheet_direction` | Is the balance sheet getting stronger or weaker? (ETF: N-PORT net-asset trend) |
| `a10_dilution_sbc` | Is dilution / stock-based compensation a problem? (ETF: N/A, creations are in-kind) |
| `a11_refinancing_wall` | Is there a refinancing wall? (ETF: structural leverage/derivatives) |

The three-lens split for Q1 is deliberate: an honest single 5-10 year bankruptcy probability is
not estimated. `q1_bankruptcy` shows the three lens labels and evidence, and the `overall_label`
is derived from the lenses (`resilient` when solvency >= 65, durability >= 60 and terminal >= 55;
`fragile` when solvency < 40, durability < 35 or terminal < 35; `insufficient` when solvency and
durability are both missing; otherwise `watch`). A stored "Material solvency concerns" flag only
forces `fragile` when the solvency lens is missing or below 45.

### Table, scores and directions

Stored in `company_scorecard` (one row per ticker, upserted by `ticker`): the question/evidence
JSON blobs (`answers_json` has all 20 answers with verdict, label, confidence, evidence and
caveats; `exposure_json` and `evidence_json` retain the raw inputs) plus these columns:

`solvency_score`, `durability_score`, `terminal_resilience_score`, `profitability_score`,
`earnings_quality_score`, `balance_sheet_score`, `insider_score`, `concentration_risk_score`,
`exposure_score`, `valuation_score`, `overall_label`, `confidence_pct`, `model_version`,
`as_of_date`, `computed_at`, `updated_at`.

- All component scores are 0-100 and **higher = stronger/better EXCEPT
  `concentration_risk_score`, where higher = more concentrated / riskier**.
- Missing inputs stay `NULL` and counting `None`; nothing is fabricated to fill a score.
- For ETFs, `insider_score`, `earnings_quality_score` and `balance_sheet_score` are `NULL`
  (substituted by distributions/scale, relative-return efficiency and N-PORT asset trend
  respectively); `profitability_score` means fund economics vs SPY and fees.
- `confidence_pct` starts as the average weighted coverage of the scoring components and then
  applies transparent reliability discounts, stored in `evidence_json.confidence_notes` and
  printed under each ticker heading: stocks x0.85 because exposures rest on narrative keyword
  counts + trailing price betas rather than segment/geographic revenue, x0.95 when filing
  sections are the stored ~5,000-char truncations (or x0.80 with no narrative text), and x0.85
  per missing benchmark beta group (SPY/housing/oil/defence/SMH/NVDA); ETFs x0.90 for
  keyword-based housing/oil/defence/AI weights and domicile-as-country, x0.85 when
  universe-matched sector data covers <25% of equity weight, and x0.75 with no N-PORT
  look-through. It is an input-reliability indicator, not a probability that the outlook is
  right. Per-answer confidence is a coarser high/medium/low label.

### Data sources and computation

- **Fundamentals:** the latest two annual `sec_financials` 10-K rows, backfilled from cached SEC
  `companyfacts` (`cache/sec_companyfacts/`). Annual history uses `10-K`/`10-K/A` observations
  only, requires 340-386 day flow durations, picks the tag that reaches the latest fiscal year,
  normalises shared-unit scaling below 100,000 (millions -> actual), and only fills a missing
  current metric when the history fiscal year is within ~400 days of the row. Scores cover
  balance sheet (leverage, liquidity, coverage), profitability (margins, ROE/ROA/ROIC),
  earnings quality (OCF/NI, accruals, Beneish, Piotroski F, margin volatility, DSO/DIO trend),
  solvency (distress-analytics fundamental health, FCF/debt, cash, current ratio, interest
  coverage), structural flags, payout safety, and capital allocation from tagged XBRL facts
  (SBC, buybacks, share issuance proceeds, split-normalized share-count CAGR and dividend
  cuts, net debt/EBITDA and interest-coverage trends, capex/reinvestment and capex/D&A).
  If the current filer CIK has no annual observations (e.g. a successor holding company),
  the loader falls back to another cached companyfacts snapshot for the same ticker.
- **Filing narrative scan:** stored 10-K narrative sections (truncated ~5,001 chars each) are
  sentence-scanned for housing, oil/energy, war/geopolitical, supply chain, tariffs/trade,
  China/Asia, AI capex, regulation, patent cliff, and customer/supplier/geographic concentration
  keywords, with the matching sentence quoted as evidence. Counts are keyword counts, not
  revenue weights; plain geography names such as "Middle East" are not treated as war exposure.
  Explicit percentage statements (top customer, data-centre, China/Taiwan/Mexico/non-US
  revenue, import cost, fixed/variable-rate debt) are extracted with their quoted source
  sentence where present; absent percentages are labelled as not disclosed in stored excerpts,
  never inferred.
- **Market exposure:** trailing ~2-year betas and correlations to SPY, QQQ, SMH, NVDA, ITB, XHB,
  XLE, USO and ITA from `scorecard_benchmarks`, falling back to `price_history` for symbols
  without benchmark rows. Single-session returns >= 20% are excluded as corporate-action
  artefacts (`price_history.close_price` is unadjusted).
- **Valuation:** current P/E, P/FCF and EV/EBITDA vs the company's own 5-fiscal-year history
  median/percentile plus sector median; daily snapshots carry their own as-of timestamp.
- **Insider selling:** Form 4 open-market sales (code `S`) and purchases (code `P`) only, in
  rolling 90/180/365-day windows; grants/exercises/withholding (`A`/`M`/`F` etc.) are counted
  separately and excluded from the net signal.
- **Dividends:** `dividend_history` profile with trailing TTM and trailing-4-payment totals and
  change (used for ETF distribution safety/durability), plus consecutive non-decreasing calendar
  years from `companyfacts` (current partial year excluded).
- **Revenue-shock stress:** the 30% revenue-shock answer carries stressed operating income, OCF,
  FCF, interest coverage, cash-burn runway, and residual cash after modeled two-year FCF plus
  tagged one-year and two-year debt maturities. Stressed OCF changes dollar-for-dollar with
  stressed operating income and capex is held constant; this is a screening approximation, not
  a forecast.
- **ETFs:** metadata (expense ratio, AUM, inception, beta, category) is refreshed from yfinance
  into `etf_fund_meta` because `sec_etf_reports.expense_ratio` is stored as 0. The latest N-PORT
  `etf_holdings` snapshot is looked through: cash-like categories (`STIV`, `DE`, `DFE`, `DBT`,
  `LON`, `SIMA`) are excluded from the equity denominator, holding names are fuzzy-matched to
  `universe.name`, missing sector data is filled only for matched issuers (limited to top ~60),
  and keyword weights for housing/oil-energy/defence/AI-semis are computed over all equity
  holdings. Country comes from N-PORT holding domicile, not revenue geography. Holdings
  overlap is the share of the fund's equity weight also held by SPY/QQQ (latest snapshots,
  normalized issuer names). Liquidity uses 20d/60d average dollar volume from `price_history`;
  tracking error vs SPY and NAV premium/discount use `etf_nav_history` where available.
  Funds without N-PORT equity holdings (e.g. commodity/crypto trusts GLD/IAU/IBIT) are flagged
  as no look-through and get the lower confidence discount.

### Commands

```bash
# Refresh benchmark closes and ETF fund metadata first (network; only needed when stale)
PYTHONPATH=src python -m stock_hunter.company_scorecard --refresh-benchmarks --refresh-fund-meta

# Default selection = every active stock and ETF in universe; print the table
PYTHONPATH=src python -m stock_hunter.company_scorecard

# Built-in watchlist only, or specific tickers
PYTHONPATH=src python -m stock_hunter.company_scorecard --watchlist
PYTHONPATH=src python -m stock_hunter.company_scorecard --tickers KO,PEP,QQQ

# Full markdown reports + validation diagnostics
mkdir -p reports
PYTHONPATH=src python -m stock_hunter.company_scorecard --all --format markdown \
  --validate --output reports/universe_scorecard.md
PYTHONPATH=src python -m stock_hunter.company_scorecard --watchlist --format markdown \
  --validate --output reports/watchlist_scorecard.md

# JSON for downstream use / other formats
PYTHONPATH=src python -m stock_hunter.company_scorecard --watchlist --format json
```

`--all` is accepted as an explicit alias for the default active-universe selection. The
pipeline also runs Step 4h automatically for every active ticker after movement statistics; it
uses the already-cached benchmarks/fund metadata, so run the `--refresh-*` flags separately when
those inputs need updating.

The dashboard shows the same card on each ticker's detail page (Resilience Scorecard panel:
overall label, confidence with discount notes, component scores, top flags and all 20 answers
with expandable evidence/caveats). The browser reads the static snapshot
`web/app/public/data/drawdown_analyzer.db`; refresh it from the live database after a pipeline
run (SQLite backup, then `cd web/app && npm run build`).

`--validate` checks that every selected card has all 20 questions with evidence, that scores
stay within 0-100 (or NULL), and runs a small **prior-year 10-K forward diagnostic** (score the
prior year's facts, then measure the next 12 months' price return and max drawdown). The
diagnostic is printed with counts and caveats (tiny sample, 10-K publication lag ignored, price
only, not out-of-sample proof) and is not used to tune scores.

### What the scorecard does not know

- No segment revenue, country-of-revenue, customer/supplier revenue concentration or backlog is
  stored: Q2-Q4/A6/A7 exposure relies on narrative keyword counts, trailing price betas, ETF
  country domicile weights and keyword look-through. Treat exposure labels as screening flags.
- Missing concentration evidence is represented as `NULL` / `insufficient`, rather than a low-risk
  numeric score. A narrative mention can still produce a low/moderate keyword index, but silence in
  a truncated filing is not treated as proof of diversification.
- 10-K narrative text is truncated per section; keyword counts are not revenue-weighted and can
  pick up generic risk-factor language as well as real exposure.
- No Form 4 10b5-1 plan flags, insider ownership percentage or historical sale pace are stored.
  SBC and buyback dollars are only available where the filer tagged them in XBRL; issuance uses
  cash proceeds and net share-count change as the dilution proxy.
- Debt maturity ladders exist only where XBRL tags exist (~226/276 filers); commercial paper,
  revolver availability, covenants, leases and pensions are not modelled, and fixed/floating
  debt mix is only shown when an explicit percentage appears in stored narrative text.
- Segment/country revenue, customer/supplier revenue concentration and backlog are not stored
  as structured fields; disclosed percentages are quote-extracted from truncated excerpts when
  present and may be absent for many filers.
- ETF fund flows, turnover, bid-ask spreads, tracking difference versus the fund's own index and
  intraday creation/redemption data are not stored (tracking error is vs SPY as a proxy, NAV
  premium/discount only where `etf_nav_history` exists); leveraged/inverse funds are flagged from
  metadata and penalised but daily path decay is not simulated. ETF sector look-through is sparse
  where holdings are not in the `universe` table (e.g. IWM/VWO), which is reflected in lower
  answer confidence and caveats. Funds without N-PORT equity holdings (e.g. GLD/IAU/IBIT) have
  no look-through and lower confidence.
- Recent listings with only 10-Q filings and a handful of annual facts (e.g. ANT/SPCX) stay
  `insufficient` rather than receiving fabricated metrics.
- Nothing here is personalised investment advice or a probability of bankruptcy/closure; the
  scorecard is a deterministic, evidence-graded screening view.

## Infra: position monitor (GCP)

The options-position monitor (profit-target/stop-loss/expiration Discord alerts) runs as a Cloud Function
gen2 named `position-monitor` in `us-central1`, invoked every 10 minutes by the `position-monitor-every-10-min`
Cloud Scheduler job. Full setup (Workload Identity Federation, Terraform, secrets, the Google Sheet schema)
is documented in `infra/MANUAL_SETUP.md`; this section is just the day-to-day `gcloud` commands for checking
whether it's actually running.

```bash
# Function status/config (URL, runtime, current revision, env vars it sees)
gcloud functions describe position-monitor --region=us-central1 --gen2 --project=stock-hunter-trading

# Tail recent logs (simplest option -- wraps the Cloud Run logs underneath)
gcloud functions logs read position-monitor --region=us-central1 --gen2 --limit=50 --project=stock-hunter-trading

# Same logs, more filtering power (gen2 functions run on Cloud Run under the hood,
# so Cloud Logging's resource.type is cloud_run_revision, not cloud_function) --
# useful for e.g. only errors, or a specific time window
gcloud logging read \
  'resource.type="cloud_run_revision" AND resource.labels.service_name="position-monitor" AND severity>=ERROR' \
  --limit=50 --project=stock-hunter-trading

# Is Cloud Scheduler actually firing it, and did the last attempt succeed?
gcloud scheduler jobs describe position-monitor-every-10-min --location=us-central1 --project=stock-hunter-trading
```

`gcloud functions describe` and `gcloud scheduler jobs describe` are read-only status checks; the two log
commands are also read-only. None of these mutate anything, so they're safe to run anytime without asking
Terraform/CI to do anything first.

## Troubleshooting

### SQLite is locked

If you see `sqlite3.OperationalError: database is locked`, another process is usually still holding `drawdown_analyzer.db` open.

Check for active holders:
```bash
lsof drawdown_analyzer.db
```

You can also search for active `stock_hunter` or `sqlite3` processes:
```bash
pgrep -af 'stock_hunter|sqlite3'
```

If you find an old `python -m stock_hunter.service` run, an open `sqlite3` shell, or a DB viewer, close it or stop that process, then rerun the pipeline.

If needed, you can also inspect and kill the process directly:
```bash
kill <PID>
```

### Stop the pipeline

Press `Ctrl+C` to stop the one-shot pipeline or daemon. The service now exits cleanly on interrupt.
