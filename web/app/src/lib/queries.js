// SQL query strings. Ticker-scoped queries (tickerOverview, drawdownEvents,
// distressScore, tickerFilings, insiderTradesForTicker, eightKEvents,
// etfHoldings, priceHistory, pipelineRuns) are ported directly from the
// project's Streamlit dashboard (ui/db.py) -- same data, computed the same
// way, not reinvented. The aggregate/cross-ticker queries (marked below)
// are new, built for the Market Overview / Sector & Regulatory pages that
// didn't exist in the Streamlit app.

export const QUERIES = {
  // ---- Market Overview (new aggregate queries) -----------------------------
  universeCounts: `
    SELECT
      (SELECT COUNT(*) FROM universe) AS total,
      (SELECT COUNT(*) FROM universe WHERE status = 'active') AS active,
      (SELECT COUNT(*) FROM universe WHERE status = 'inactive') AS inactive
  `,
  totalMarketCapB: `
    SELECT SUM(market_cap) AS total_b
    FROM universe
    WHERE status = 'active'
  `,
  avgQualityScore: `
    SELECT AVG(quality_score) AS avg_score, COUNT(*) AS n
    FROM daily_snapshot ds
    JOIN universe u ON u.ticker = ds.ticker
    WHERE u.status = 'active' AND ds.quality_score IS NOT NULL
  `,
  avgMarketDrawdown: `
    SELECT AVG(current_drawdown_pct) AS avg_dd, COUNT(*) AS n
    FROM daily_snapshot ds
    JOIN universe u ON u.ticker = ds.ticker
    WHERE u.status = 'active' AND ds.current_drawdown_pct IS NOT NULL
  `,
  riskDistribution: `
    SELECT
      CASE
        WHEN ds.distress_risk_level LIKE '%solvency%' THEN 'distress'
        WHEN ds.distress_risk_level LIKE '%elevated%' THEN 'high'
        WHEN ds.distress_risk_level LIKE '%low%' THEN 'low'
        ELSE 'unscored'
      END AS bucket,
      COUNT(*) AS n
    FROM daily_snapshot ds
    JOIN universe u ON u.ticker = ds.ticker
    WHERE u.status = 'active'
    GROUP BY bucket
  `,
  universeTable: `
    WITH price_bounds AS (
      SELECT
        ph.ticker,
        (SELECT close_price FROM price_history first_price
         WHERE first_price.ticker = ph.ticker
         ORDER BY trade_date ASC, id ASC LIMIT 1) AS inception_close,
        (SELECT close_price FROM price_history last_price
         WHERE last_price.ticker = ph.ticker
         ORDER BY trade_date DESC, id DESC LIMIT 1) AS latest_close
      FROM price_history ph
      GROUP BY ph.ticker
    )
    SELECT
      u.ticker, u.name, u.asset_type, u.sector, u.market_cap,
      ds.price, ds.price_change_1d, ds.high_52w, ds.low_52w,
      ds.current_drawdown_pct, ds.max_drawdown_1y_pct, ds.pe_ratio, ds.dividend_yield_pct,
      CASE
        WHEN pb.inception_close IS NULL OR pb.latest_close IS NULL THEN NULL
        WHEN pb.latest_close < pb.inception_close THEN 1
        ELSE 0
      END AS price_decay,
      ds.quality_score, ds.investment_score, ds.risk_score, ds.insider_sentiment_score,
      ds.drawdown_opportunity_score, ds.distress_risk_level, ds.valuation_tier, ds.investment_verdict,
      dsc.altman_z, dsc.altman_z2,
      ds.updated_at
    FROM universe u
    LEFT JOIN daily_snapshot ds ON ds.ticker = u.ticker
    LEFT JOIN distress_scores dsc ON dsc.ticker = u.ticker
    LEFT JOIN price_bounds pb ON pb.ticker = u.ticker
    WHERE u.status = 'active'
    ORDER BY u.ticker
  `,
  // Materialized by pipeline Step 4g (see movement_stats.py). Two horizons,
  // because a 5-year average is not what you size an option position against:
  // 60d reflects the current regime, 5y is the long-run baseline. The
  // avg_abs_move_* columns exclude >=20% single-session corporate-action
  // returns; realized_vol_60d_pct is annualized and is the number to compare
  // against an option chain's implied vol.
  averageDailyMoveTable: `
    SELECT
      u.ticker,
      u.name,
      u.sector,
      ms.observations_5y,
      ms.avg_abs_move_5y_pct,
      ms.observations_60d,
      ms.avg_abs_move_60d_pct,
      ms.realized_vol_60d_pct,
      ms.corporate_action_rows,
      ms.last_price_date
    FROM universe u
    LEFT JOIN movement_stats ms ON ms.ticker = u.ticker
    WHERE u.status = 'active' AND u.asset_type = 'Stock'
    ORDER BY ms.avg_abs_move_60d_pct IS NULL ASC, ms.avg_abs_move_60d_pct ASC, u.ticker ASC
  `,
  resilienceScorecardTable: `
    SELECT
      u.ticker,
      u.name,
      u.asset_type,
      u.sector,
      cs.overall_label,
      cs.confidence_pct,
      cs.solvency_score,
      cs.durability_score,
      cs.profitability_score,
      cs.earnings_quality_score,
      cs.balance_sheet_score,
      cs.concentration_risk_score,
      cs.valuation_score,
      cs.as_of_date
    FROM universe u
    LEFT JOIN company_scorecard cs ON cs.ticker = u.ticker
    WHERE u.status = 'active'
    ORDER BY cs.overall_label IS NULL ASC, cs.overall_label ASC, cs.confidence_pct DESC, u.ticker ASC
  `,

  // Fallback for a database artifact that predates the movement_stats table
  // (the dashboard ships a static .db copy, so an older one can still be
  // installed). Same shape as above so the component renders either way, but
  // this is the original ~0.9s client-side window function -- no 60d split, so
  // the "current" column falls back to the all-history value.
  averageDailyMoveTableLegacy: `
    WITH daily_returns AS (
      SELECT
        ph.ticker,
        ph.trade_date,
        ph.close_price,
        LAG(ph.close_price) OVER (
          PARTITION BY ph.ticker
          ORDER BY ph.trade_date, ph.id
        ) AS previous_close
      FROM price_history ph
      JOIN universe u ON u.ticker = ph.ticker
      WHERE u.status = 'active' AND u.asset_type = 'Stock'
    )
    , move_stats AS (
      SELECT
        ticker,
        COUNT(trade_date) AS observation_days,
        AVG(ABS((close_price - previous_close) / previous_close) * 100.0) AS avg_daily_move_pct
      FROM daily_returns
      WHERE previous_close IS NOT NULL AND previous_close > 0 AND close_price > 0
      GROUP BY ticker
    )
    SELECT
      u.ticker,
      u.name,
      u.sector,
      ms.observation_days AS observations_5y,
      ms.avg_daily_move_pct AS avg_abs_move_5y_pct,
      ms.observation_days AS observations_60d,
      ms.avg_daily_move_pct AS avg_abs_move_60d_pct,
      NULL AS realized_vol_60d_pct,
      0 AS corporate_action_rows,
      NULL AS last_price_date
    FROM universe u
    LEFT JOIN move_stats ms ON ms.ticker = u.ticker
    WHERE u.status = 'active' AND u.asset_type = 'Stock'
    ORDER BY ms.avg_daily_move_pct IS NULL ASC, ms.avg_daily_move_pct ASC, u.ticker ASC
  `,

  // ---- Sector & Regulatory (new aggregate queries) -------------------------
  sectorBreakdown: `
    SELECT
      u.sector,
      COUNT(*) AS ticker_count,
      AVG(ds.dcf_margin_of_safety_pct) AS avg_margin_of_safety_pct,
      AVG(ds.price_change_1d) AS avg_1d_change_pct
    FROM universe u
    LEFT JOIN daily_snapshot ds ON ds.ticker = u.ticker
    WHERE u.status = 'active' AND u.sector IS NOT NULL AND u.sector != ''
    GROUP BY u.sector
    ORDER BY ticker_count DESC
  `,
  sectorValuationTierCounts: `
    SELECT u.sector, ds.valuation_tier, COUNT(*) AS n
    FROM universe u
    JOIN daily_snapshot ds ON ds.ticker = u.ticker
    WHERE u.status = 'active' AND u.sector IS NOT NULL AND ds.valuation_tier IS NOT NULL
    GROUP BY u.sector, ds.valuation_tier
  `,
  recentInsiderTrades: `
    SELECT ticker, filing_date, trade_date, insider_name, title, code,
           transaction_type, shares, price_per_share, total_value, sentiment
    FROM insider_trades
    ORDER BY filing_date DESC, trade_date DESC, id DESC
    LIMIT ?
  `,
  recentCongressTrades: `
    SELECT ticker, politician, chamber, party, transaction_type, amount_range,
           disclosure_date, trade_date
    FROM congress_trades
    ORDER BY disclosure_date DESC, trade_date DESC
    LIMIT ?
  `,

  // ---- Ticker Analysis (ported from ui/db.py, see comment above) ----------
  activeTickers: `
    SELECT ticker, name, asset_type, sector, industry, market_cap
    FROM universe
    WHERE status = 'active'
    ORDER BY asset_type, market_cap DESC, ticker
  `,
  tickerOverview: `
    SELECT
      u.ticker, u.name, u.asset_type, u.sector, u.industry, u.market_cap,
      ds.price, ds.price_change_1d, ds.high_52w, ds.low_52w,
      ds.current_drawdown_pct, ds.max_drawdown_1y_pct, ds.pe_ratio, ds.forward_pe,
      ds.ev_ebitda, ds.fcf_yield_pct, ds.dividend_yield_pct,
      ds.quality_score, ds.investment_score, ds.risk_score, ds.distress_risk_level,
      ds.insider_sentiment_score, ds.drawdown_opportunity_score,
      ds.valuation_tier, ds.investment_verdict, ds.updated_at,
      ds.dcf_fair_value_low, ds.dcf_fair_value_base, ds.dcf_fair_value_high, ds.dcf_margin_of_safety_pct,
      ds.short_percent_of_float
    FROM universe u
    LEFT JOIN daily_snapshot ds ON ds.ticker = u.ticker
    WHERE u.ticker = ?
  `,
  drawdownEvents: `
    SELECT peak_date, peak_price, bottom_date, bottom_price, drawdown_pct,
           recovery_date, recovery_price, days_to_bottom, days_underwater,
           recovery_duration_days, is_ongoing
    FROM drawdown_events
    WHERE ticker = ?
    ORDER BY ABS(drawdown_pct) DESC
    LIMIT ?
  `,
  distressScore: `SELECT * FROM distress_scores WHERE ticker = ?`,
  // Evidence-backed 20-answer resilience scorecard per active stock/ETF
  // (JSON columns: answers_json, exposure_json, evidence_json, top_flags_json).
  scorecard: `SELECT * FROM company_scorecard WHERE ticker = ?`,
  // Section C -- per-stock downside triggers (new table; guarded by a
  // table-existence check in TickerAnalysis so older DB artifacts still load).
  downsideSignals: `SELECT * FROM downside_signals WHERE ticker = ?`,
  // Section B -- market-wide regime, one row per pipeline run. Always show
  // the latest snapshot; history is available for the trend strip.
  marketRegime: `
    SELECT * FROM market_regime
    ORDER BY as_of_date DESC
    LIMIT 1
  `,
  marketRegimeHistory: `
    SELECT as_of_date, regime, exposure_multiplier, vix, hy_oas_bp,
           breadth_pct_above_200dma, spx_vs_200dma_pct
    FROM market_regime
    ORDER BY as_of_date DESC
    LIMIT ?
  `,
  eightKEvents: `
    SELECT filing_date, item_codes, is_debt_related, is_bankruptcy_related, description, filing_url
    FROM eight_k_events
    WHERE ticker = ?
    ORDER BY filing_date DESC
    LIMIT ?
  `,
  tickerFilings: `
    SELECT
      filing_date, period_end_date, form_type, accession_number, primary_doc_description,
      revenue_usd, net_income_usd, operating_income_usd, total_assets_usd, total_liabilities_usd,
      stockholders_equity_usd, total_debt_usd, debt_to_equity_ratio, eps_diluted,
      risk_score, risk_sentiment, full_sentiment, md_a_summary, risk_summary, comprehensive_summary,
      report_url
    FROM sec_financials
    WHERE ticker = ?
    ORDER BY filing_date DESC, accession_number DESC
  `,
  insiderTradesForTicker: `
    SELECT filing_date, trade_date, insider_name, title, shares, code,
           transaction_type, price_per_share, total_value, sentiment
    FROM insider_trades
    WHERE ticker = ?
    ORDER BY filing_date DESC, trade_date DESC, id DESC
    LIMIT ?
  `,
  etfLatestFilingDate: `SELECT MAX(filing_date) AS filing_date FROM etf_holdings WHERE ticker = ?`,
  etfHoldings: `
    SELECT filing_date, holding_name, holding_ticker, cusip, isin, shares,
           market_value, weight_pct, asset_category, country, currency
    FROM etf_holdings
    WHERE ticker = ? AND filing_date = ?
    ORDER BY weight_pct DESC, market_value DESC, holding_name ASC
    LIMIT ?
  `,
  priceHistory: `
    SELECT trade_date, close_price, volume
    FROM price_history
    WHERE ticker = ?
    ORDER BY trade_date ASC
    LIMIT ?
  `,

  // ---- ETF Backtest Screener (new) ------------------------------------------
  etfBacktestList: `
    WITH price_bounds AS (
      SELECT
        ph.ticker,
        MIN(ph.trade_date) AS inception_date,
        MAX(ph.trade_date) AS latest_date,
        (SELECT close_price FROM price_history first_price
         WHERE first_price.ticker = ph.ticker
         ORDER BY trade_date ASC, id ASC LIMIT 1) AS inception_close,
        (SELECT close_price FROM price_history last_price
         WHERE last_price.ticker = ph.ticker
         ORDER BY trade_date DESC, id DESC LIMIT 1) AS latest_close
      FROM price_history ph
      GROUP BY ph.ticker
    ), dividend_stats AS (
      SELECT
        pb.ticker,
        SUM(CASE WHEN dh.ex_date >= pb.inception_date AND dh.ex_date <= pb.latest_date
                 THEN dh.amount_per_share ELSE 0 END) AS distributions_since_inception,
        SUM(CASE WHEN dh.ex_date >= date(pb.latest_date, '-365 days') AND dh.ex_date <= pb.latest_date
                 THEN dh.amount_per_share ELSE 0 END) AS latest_annual_dividend
      FROM price_bounds pb
      LEFT JOIN dividend_history dh ON dh.ticker = pb.ticker
      GROUP BY pb.ticker
    )
    SELECT
      u.ticker, u.name, u.market_cap,
      ds.price, ds.high_52w, ds.low_52w, ds.current_drawdown_pct, ds.updated_at,
      pb.inception_date, pb.inception_close, pb.latest_date, pb.latest_close,
      COALESCE(divs.distributions_since_inception, 0) AS distributions_since_inception,
      divs.latest_annual_dividend,
      ehc.holdings_count,
      nav.status AS nav_erosion_status,
      nav.raw_nav_return_pct,
      nav.distribution_adjusted_return_pct,
      nav.nav_start_date,
      nav.nav_end_date,
      nav.observation_count AS nav_observation_count,
      nav.source AS nav_source,
      dsum.completed_drawdowns, dsum.drawdowns_over_10pct, dsum.drawdowns_over_20pct,
      dsum.drawdowns_over_30pct, dsum.worst_drawdown_pct, dsum.avg_recovery_days
    FROM universe u
    JOIN daily_snapshot ds ON ds.ticker = u.ticker
    LEFT JOIN drawdown_summary dsum ON dsum.ticker = u.ticker
    LEFT JOIN (
      SELECT eh.ticker, COUNT(*) AS holdings_count
      FROM etf_holdings eh
      INNER JOIN (
        SELECT ticker, MAX(filing_date) AS latest_filing_date
        FROM etf_holdings
        GROUP BY ticker
      ) latest ON latest.ticker = eh.ticker AND latest.latest_filing_date = eh.filing_date
      GROUP BY eh.ticker
    ) ehc ON ehc.ticker = u.ticker
    LEFT JOIN etf_nav_metrics nav ON nav.ticker = u.ticker
    LEFT JOIN price_bounds pb ON pb.ticker = u.ticker
    LEFT JOIN dividend_stats divs ON divs.ticker = u.ticker
    WHERE u.asset_type = 'ETF' AND u.status = 'active' AND ds.price IS NOT NULL
    ORDER BY ds.current_drawdown_pct ASC
  `,
  // Active universe dividend/price overview. "Yearly Dividend" is the
  // trailing 365-day per-share total. Decrease detection compares completed
  // calendar-year totals so the partial current year cannot create a false
  // decrease.
  universeDividendTable: `
    WITH annual_dividends AS (
      SELECT ticker, strftime('%Y', ex_date) AS dividend_year,
             SUM(amount_per_share) AS annual_total
      FROM dividend_history
      GROUP BY ticker, strftime('%Y', ex_date)
    ), annual_changes AS (
      SELECT ticker, dividend_year, annual_total,
             LAG(annual_total) OVER (PARTITION BY ticker ORDER BY dividend_year) AS prior_total
      FROM annual_dividends
      WHERE dividend_year < strftime('%Y', 'now')
    ), decrease_flags AS (
      SELECT ticker,
             MAX(CASE WHEN prior_total IS NOT NULL AND annual_total < prior_total THEN 1 ELSE 0 END) AS dividend_ever_decreased
      FROM annual_changes
      GROUP BY ticker
    ), dividend_stats AS (
      SELECT ticker,
             MIN(ex_date) AS dividend_since,
             SUM(CASE WHEN ex_date >= date('now', '-365 days') AND ex_date <= date('now')
                      THEN amount_per_share ELSE 0 END) AS yearly_dividend
      FROM dividend_history
      GROUP BY ticker
    )
    SELECT
      u.ticker, u.name, u.asset_type, u.sector, u.market_cap,
      ds.price, ds.high_52w, ds.low_52w, ds.current_drawdown_pct, ds.investment_score, ds.updated_at,
      divs.yearly_dividend, divs.dividend_since,
      CASE WHEN divs.ticker IS NULL THEN NULL
           WHEN COALESCE(flags.dividend_ever_decreased, 0) = 1 THEN 1 ELSE 0 END AS dividend_ever_decreased
    FROM universe u
    LEFT JOIN daily_snapshot ds ON ds.ticker = u.ticker
    LEFT JOIN dividend_stats divs ON divs.ticker = u.ticker
    LEFT JOIN decrease_flags flags ON flags.ticker = u.ticker
    WHERE u.status = 'active'
    ORDER BY u.ticker
  `,
  // Exact date/price of the trailing-252-trading-day low -- daily_snapshot.low_52w
  // only stores the price, not when it happened, and "recent 52-week low" needs
  // the date to compute a $10k-invested-then return.
  etf52wLowDate: `
    SELECT trade_date, close_price FROM (
      SELECT trade_date, close_price
      FROM price_history
      WHERE ticker = ?
      ORDER BY trade_date DESC
      LIMIT 252
    )
    ORDER BY close_price ASC, trade_date ASC
    LIMIT 1
  `,
  // Total per-share dividends/distributions paid between the 52w-low date and
  // now -- multiplied by shares held (10000/lowPrice) in JS to get $ earned.
  dividendsBetween: `
    SELECT SUM(amount_per_share) AS total_per_share
    FROM dividend_history
    WHERE ticker = ? AND ex_date >= ? AND ex_date <= ?
  `,

  // ---- System (pipeline run history) ---------------------------------------
  pipelineRuns: `
    SELECT run_id, run_timestamp, duration_seconds, tickers_processed, status, summary_json
    FROM pipeline_runs
    ORDER BY run_timestamp DESC
    LIMIT ?
  `,
};
