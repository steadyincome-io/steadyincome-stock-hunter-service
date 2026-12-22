import { Fragment, useEffect, useMemo, useRef, useState } from "react";
import { useParams, useNavigate } from "react-router-dom";
import Layout from "../components/Layout";
import { useDatabase } from "../lib/useDatabase";
import { QUERIES } from "../lib/queries";
import { fetchOptionsChain } from "../lib/optionsApi";
import { fmtPrice, fmtPct, fmtNum, fmtDate, fmtCompact, changeColorClass, riskLevelChip, verdictChip } from "../lib/format";

const RATE_LIMIT_RETRY_MS = 8000;

const OPTIONS_COLUMN_COUNT = 6;

// Where among the (strike-sorted) rows the current price falls -- the red
// line renders just before the first row whose strike is >= price, or after
// the last row if price is above every strike in this table.
function priceLineIndex(rows, price) {
  if (price == null) return null;
  const idx = rows.findIndex((r) => r.strike >= price);
  return idx === -1 ? rows.length : idx;
}

function PriceLineRow({ price }) {
  return (
    <tr aria-label={`Current price ${price}`}>
      <td colSpan={OPTIONS_COLUMN_COUNT} className="p-0">
        <div className="relative border-t-2 border-danger my-1">
          <span className="absolute -top-2.5 right-1 bg-surface-container-lowest px-1 text-[10px] leading-none text-danger font-medium">
            Current: {fmtPrice(price)}
          </span>
        </div>
      </td>
    </tr>
  );
}

function OptionsTable({ title, rows, price }) {
  const lineIdx = priceLineIndex(rows, price);
  return (
    <div>
      <h4 className="text-label-mono text-on-surface-variant uppercase mb-2">{title}</h4>
      {rows.length === 0 ? (
        <p className="text-on-surface-variant text-body-sm">No contracts at this expiration.</p>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full text-left border-collapse">
            <thead>
              <tr className="border-b border-surface-container text-label-mono text-on-surface-variant uppercase">
                <th className="py-cell-padding-y px-cell-padding-x font-normal">Strike</th>
                <th className="py-cell-padding-y px-cell-padding-x font-normal text-right">Bid</th>
                <th className="py-cell-padding-y px-cell-padding-x font-normal text-right">Ask</th>
                <th className="py-cell-padding-y px-cell-padding-x font-normal text-right">Last</th>
                <th className="py-cell-padding-y px-cell-padding-x font-normal text-right">IV</th>
                <th className="py-cell-padding-y px-cell-padding-x font-normal text-right">Delta</th>
              </tr>
            </thead>
            <tbody className="text-data-tabular">
              {rows.map((r, i) => (
                <Fragment key={r.symbol}>
                  {lineIdx === i && <PriceLineRow price={price} />}
                  <tr className="border-b border-surface-container">
                    <td className="py-cell-padding-y px-cell-padding-x">{fmtPrice(r.strike)}</td>
                    <td className="py-cell-padding-y px-cell-padding-x text-right">{r.bid != null ? fmtPrice(r.bid) : "--"}</td>
                    <td className="py-cell-padding-y px-cell-padding-x text-right">{r.ask != null ? fmtPrice(r.ask) : "--"}</td>
                    <td className="py-cell-padding-y px-cell-padding-x text-right">{r.last != null ? fmtPrice(r.last) : "--"}</td>
                    <td className="py-cell-padding-y px-cell-padding-x text-right">{r.implied_volatility != null ? fmtPct(r.implied_volatility * 100) : "--"}</td>
                    <td className="py-cell-padding-y px-cell-padding-x text-right">{r.delta != null ? fmtNum(r.delta, 3) : "--"}</td>
                  </tr>
                </Fragment>
              ))}
              {lineIdx === rows.length && <PriceLineRow price={price} />}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

function OptionsChain({ ticker, price }) {
  const [state, setState] = useState({ status: "loading", data: null, error: null });
  const retryTimer = useRef(null);

  useEffect(() => {
    const controller = new AbortController();
    let cancelled = false;

    async function load() {
      setState({ status: "loading", data: null, error: null });
      try {
        const data = await fetchOptionsChain(ticker, price, { signal: controller.signal });
        if (!cancelled) setState({ status: "ready", data, error: null });
      } catch (err) {
        if (cancelled || err.name === "AbortError") return;
        if (err.rateLimited) {
          setState({ status: "rate_limited", data: null, error: err });
          retryTimer.current = setTimeout(load, RATE_LIMIT_RETRY_MS);
        } else {
          setState({ status: "error", data: null, error: err });
        }
      }
    }

    load();
    return () => {
      cancelled = true;
      controller.abort();
      if (retryTimer.current) clearTimeout(retryTimer.current);
    };
  }, [ticker, price]);

  if (state.status === "loading") {
    return (
      <div className="p-6 flex flex-col items-center text-center gap-2">
        <span className="material-symbols-outlined text-outline text-3xl animate-spin">progress_activity</span>
        <p className="text-on-surface-variant text-body-sm">Fetching {ticker}'s options chain (next 21 days, strikes within $20 of price) from Alpaca...</p>
      </div>
    );
  }

  if (state.status === "rate_limited") {
    return (
      <div className="p-6 flex flex-col items-center text-center gap-2">
        <span className="material-symbols-outlined text-[#d97706] text-3xl animate-spin">progress_activity</span>
        <p className="text-on-surface-variant text-body-sm max-w-md">
          Alpaca's free-tier rate limit ({state.error.limitPerMin || 200}/min) was reached. Retrying automatically
          every {RATE_LIMIT_RETRY_MS / 1000}s...
        </p>
      </div>
    );
  }

  if (state.status === "error") {
    return (
      <div className="p-6 flex flex-col items-center text-center gap-2">
        <span className="material-symbols-outlined text-danger text-3xl">error</span>
        <p className="text-on-surface-variant text-body-sm max-w-md">
          Couldn't reach the options API ({state.error.message}). Is it running? Start it with{" "}
          <code className="font-mono text-on-surface">./scripts/dev_start.sh</code>.
        </p>
      </div>
    );
  }

  const { data } = state;
  if (!data.expirations || data.expirations.length === 0) {
    return (
      <div className="p-6 flex flex-col items-center text-center gap-2">
        <span className="material-symbols-outlined text-outline text-3xl">info</span>
        <p className="text-on-surface-variant text-body-sm">No option contracts found for {ticker} within the next 21 days / $20 of price.</p>
      </div>
    );
  }

  return (
    <div className="p-4 flex flex-col gap-8">
      <p className="text-body-sm text-on-surface-variant">
        All expirations through 21 days out, strikes within $20 of the current price ({fmtPrice(price)}) --
        via Alpaca's indicative feed, delayed quotes.
      </p>
      {data.expirations.map((exp) => (
        <div key={exp.expiration_date} className="border-t border-surface-container pt-6 first:border-t-0 first:pt-0">
          <h4 className="text-body-md font-medium text-primary mb-3">
            {exp.expiration_date} <span className="text-on-surface-variant font-normal">({exp.days_to_expiration}d out)</span>
          </h4>
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
            <OptionsTable title="Calls" rows={exp.calls} price={price} />
            <OptionsTable title="Puts" rows={exp.puts} price={price} />
          </div>
        </div>
      ))}
    </div>
  );
}

// Definitions kept in sync with the actual calculation code (scoring.py,
// distress_analytics.py, pipeline.py) rather than generic textbook wording,
// so the tooltip always matches what this pipeline actually computes.
//
// Quality/Investment/Risk Score all branch by asset_type in pipeline.py:
// - Quality Score for a Stock uses scoring.compute_quality_score (fundamentals-
//   based). For an ETF it instead uses the separate, simpler rule-based
//   calculate_quality_score() (expense ratio / turnover / drawdown), since
//   ETFs don't file 10-Ks and have none of compute_quality_score's inputs.
// - Risk Score always runs through scoring.compute_risk_score, but for ETFs
//   almost every input (distress model, insider sentiment, 8-K flags, LLM
//   filing risk) is unavailable and falls back to a neutral 50 -- only the
//   real drawdown-severity term reflects actual ETF data. Confirmed live
//   against SPY: risk_score=45 is 0.90x50 (six neutral defaults) + 0.10x3
//   (real drawdown term).
// - Investment Score's formula is the same either way, but an ETF's "quality"
//   and "valuation" inputs are literally the same legacy ETF score reused
//   for both slots.
const STAT_INFO = {
  lastPrice: "Most recent close from the pipeline's daily yfinance snapshot. The percentage is the 1-day change vs. the prior close.",
  range52w: "Lowest and highest daily close over the trailing 252 trading days (~1 year) from price_history, recomputed on every pipeline run. The marker shows where the current price sits in that range.",
  peRatio: "Price divided by trailing twelve-month earnings per share.",
  divYield: "Annualized dividend per share divided by the current price.",
  qualityScore: (isETF) =>
    isETF
      ? "0-100 rule-based ETF score (pipeline.calculate_quality_score): starts at 70, +10/-10 for a low/high expense ratio, +5/-5 for low/high turnover, +10/+5 if the current drawdown is worse than -20%/-10%. Clamped to [10, 99]. Does NOT use the fundamentals-based formula stocks get -- ETFs have no 10-K data to feed it."
      : "0-100 composite (scoring.compute_quality_score): 15% revenue-growth stability, 15% net margin, 20% free-cash-flow margin, 15% operating margin, 15% balance-sheet strength (debt/equity), 10% return on assets, 10% dividend/buyback yield. Higher = higher quality.",
  investmentScore: (isETF) =>
    isETF
      ? "0-100 blend (scoring.compute_investment_score): 30% Quality Score, 20% valuation score (for ETFs, the SAME legacy ETF score as Quality Score, reused), 15% inverse of Risk Score, 10% inverse of filing-derived risk (defaults to Risk Score itself, since ETFs have no filing-risk score), 10% drawdown opportunity, 10% dividend score, 5% insider sentiment (fixed at 50 -- ETFs have no insider trades). Higher = stronger overall case."
      : "0-100 blend (scoring.compute_investment_score): 30% Quality Score, 20% valuation, 15% inverse of Risk Score, 10% inverse of filing-derived risk, 10% drawdown opportunity, 10% dividend score, 5% insider sentiment. Higher = stronger overall case.",
  riskScore: (isETF) =>
    isETF
      ? "0-100 composite (scoring.compute_risk_score), but for ETFs most inputs are unavailable and default to a neutral 50: balance-sheet/distress risk (no 10-K), liquidity, earnings stability, cash-flow risk, LLM filing risk (no filings to score), legal sentiment, and insider-selling risk (no insider trades) are all 50. Drawdown severity (10% weight) reflects real ETF data, and the score is further nudged down by up to 10 points based on the fund's real N-PORT cash position (pipeline.py: -min(cash_pct x 2, 10)) -- more cash cushion means less forced-selling/liquidity risk. Still mostly a neutral baseline, not a full distress assessment."
      : "0-100 composite (scoring.compute_risk_score): 20% balance-sheet/distress risk, 15% liquidity, 10% earnings stability, 15% cash-flow risk, 15% LLM-derived filing risk, 10% legal sentiment, 10% drawdown severity, 5% insider-selling signal. A bankruptcy-related 8-K forces the score to at least 85; a debt-covenant 8-K adds +8. Higher = riskier.",
  revenue: "Total revenue reported in the ticker's most recent 10-K, from SEC XBRL data.",
  netIncome: "Net income reported in the same 10-K filing.",
  fcfYield: "Free cash flow divided by market cap, from yfinance fundamentals.",
  debtToEquity: "Total debt divided by stockholders' equity, both from the latest 10-K's XBRL data.",
  altmanZ2: (isETF) =>
    "Altman Z''-score, the non-manufacturer variant (distress_analytics.compute_altman_z_double_prime): 6.56x(working capital/assets) + 3.26x(retained earnings/assets) + 6.72x(operating income/assets) + 1.05x(book equity/total liabilities). Drops the asset-turnover term and uses book equity instead of market cap, which suits non-manufacturers like tech, utilities and services. Needs at least 3 of the 4 inputs. Zones: >2.6 safe, 1.1-2.6 grey, <1.1 distress." +
    (isETF ? " ETFs have no 10-K balance sheet, so this is unavailable." : ""),
  altmanZ: (isETF) =>
    "Classic 5-factor Altman Z-Score (distress_analytics.compute_altman_z): 1.2x(working capital/assets) + 1.4x(retained earnings/assets) + 3.3x(operating income/assets) + 0.6x(market cap/total liabilities) + 1.0x(revenue/assets). Needs at least 3 of the 5 inputs. Zones: >2.99 safe, 1.81-2.99 grey, <1.81 distress." +
    (isETF ? " Stocks only -- ETFs don't file 10-Ks, so this is never computed for them." : ""),
  piotroski: (isETF) =>
    "9-point checklist (distress_analytics.compute_piotroski_f) comparing the latest 10-K to the prior year: positive ROA, positive operating cash flow, improving ROA, cash flow exceeding net income, falling leverage, improving current ratio, no meaningful new share issuance, improving operating margin, improving asset turnover. Each met criterion scores 1 point; criteria that can't be evaluated from available data are skipped and the score is scaled to /9." +
    (isETF ? " Stocks only -- ETFs don't file 10-Ks, so this is never computed for them." : ""),
};

function statText(key, isETF) {
  const entry = STAT_INFO[key];
  return typeof entry === "function" ? entry(isETF) : entry;
}

function InfoTip({ text }) {
  if (!text) return null;
  return (
    <span className="relative inline-flex group ml-1 align-middle">
      <span className="material-symbols-outlined text-outline text-sm cursor-help">info</span>
      <span
        role="tooltip"
        className="pointer-events-none absolute bottom-full left-1/2 z-30 mb-2 w-64 -translate-x-1/2 rounded-lg border border-outline-variant bg-surface-container-lowest p-3 text-body-sm normal-case leading-snug text-on-surface opacity-0 shadow-lg transition-opacity duration-150 group-hover:opacity-100"
      >
        {text}
      </span>
    </span>
  );
}

function ScoreGauge({ title, value, max, label, labelCls, barCls, unit, tooltip }) {
  const pct = value != null ? Math.max(0, Math.min(100, (value / max) * 100)) : 0;
  return (
    <div className="bg-surface-container-lowest border border-outline-variant rounded-lg p-6 flex flex-col items-center">
      <h3 className="text-headline-sm text-primary mb-6 w-full text-left border-b border-surface-container pb-2 flex items-center">
        {title}
        <InfoTip text={tooltip} />
      </h3>
      <div className="w-full mb-6">
        <div className="flex justify-between items-center mb-2">
          <span className="text-label-mono text-outline uppercase">{unit}</span>
          <span className="text-label-mono text-primary">{value != null ? `${pct.toFixed(0)}%` : "--"}</span>
        </div>
        <div className="relative h-3 bg-surface-container rounded-full overflow-hidden">
          <div className={`absolute top-0 left-0 h-full rounded-full ${barCls}`} style={{ width: `${pct}%` }} />
        </div>
      </div>
      <div className="text-center">
        <span className="text-display-lg text-primary leading-none block">{value != null ? fmtNum(value, 0) : "--"}</span>
        {label && <span className={`text-label-mono px-2 py-1 rounded mt-2 inline-block ${labelCls}`}>{label}</span>}
      </div>
    </div>
  );
}

function scoreLabel(score) {
  if (score == null) return { label: "Unscored", cls: "text-on-surface-variant bg-outline-variant/20" };
  if (score >= 80) return { label: "Exceptional", cls: "text-[#16a34a] bg-[#16a34a]/10" };
  if (score >= 60) return { label: "Strong", cls: "text-[#16a34a] bg-[#16a34a]/10" };
  if (score >= 40) return { label: "Moderate", cls: "text-[#d97706] bg-[#d97706]/10" };
  return { label: "Weak", cls: "text-danger bg-danger/10" };
}

function riskScoreLabel(score) {
  if (score == null) return { label: "Unscored", cls: "text-on-surface-variant bg-outline-variant/20" };
  if (score < 40) return { label: "Low Risk", cls: "text-[#16a34a] bg-[#16a34a]/10" };
  if (score < 65) return { label: "Moderate Risk", cls: "text-[#d97706] bg-[#d97706]/10" };
  return { label: "High Risk", cls: "text-danger bg-danger/10" };
}

// Section A health level strings come from distress_analytics._compute_health.
function healthLevelChip(level) {
  if (!level) return { label: "Unscored", cls: "text-on-surface-variant bg-outline-variant/20" };
  const l = String(level).toLowerCase();
  if (l.includes("healthy")) return { label: "Healthy", cls: "text-[#16a34a] bg-[#16a34a]/10" };
  if (l.includes("watch")) return { label: "Watch", cls: "text-[#d97706] bg-[#d97706]/10" };
  if (l.includes("risk")) return { label: "At risk", cls: "text-danger bg-danger/10" };
  return { label: "Severe", cls: "text-[#7f1d1d] bg-[#7f1d1d]/10" };
}

// Section C tier strings come from downside_signals.risk_tier.
function downsideTierChip(tier) {
  if (!tier) return { label: "Unscored", cls: "text-on-surface-variant bg-outline-variant/20" };
  const t = String(tier).toLowerCase();
  if (t === "low") return { label: "Low fragility", cls: "text-[#16a34a] bg-[#16a34a]/10" };
  if (t === "moderate") return { label: "Moderate", cls: "text-[#d97706] bg-[#d97706]/10" };
  if (t === "high") return { label: "High", cls: "text-danger bg-danger/10" };
  return { label: "Severe", cls: "text-[#7f1d1d] bg-[#7f1d1d]/10" };
}

function parseJsonField(value, fallback) {
  try {
    const parsed = JSON.parse(value);
    return parsed ?? fallback;
  } catch {
    return fallback;
  }
}

function scorecardLabelChip(label) {
  if (label === "resilient") return { label: "Resilient", cls: "text-[#16a34a] bg-[#16a34a]/10" };
  if (label === "watch") return { label: "Watch", cls: "text-[#d97706] bg-[#d97706]/10" };
  if (label === "fragile") return { label: "Fragile", cls: "text-danger bg-danger/10" };
  return { label: "Insufficient evidence", cls: "text-on-surface-variant bg-surface-container" };
}

function answerLabelChip(label) {
  const text = String(label || "n/a").replaceAll("_", " ");
  if (["resilient", "safe", "high", "gaining", "strengthening", "cheap", "covered", "returning_capital"].includes(label)) {
    return { text, cls: "text-[#16a34a] bg-[#16a34a]/10" };
  }
  if (["fragile", "at_risk", "elevated", "vulnerable", "losing", "weakening", "expensive", "diluting", "loss_making", "high"].includes(label)) {
    return { text, cls: "text-danger bg-danger/10" };
  }
  if (["watch", "moderate", "strained", "tight", "watch"].includes(label)) {
    return { text, cls: "text-[#d97706] bg-[#d97706]/10" };
  }
  if (label === "not_applicable") return { text: "not applicable", cls: "text-on-surface-variant bg-surface-container" };
  return { text, cls: "text-on-surface-variant bg-surface-container" };
}

function ScorecardPanel({ card }) {
  const [openId, setOpenId] = useState(null);
  if (!card) {
    return (
      <div className="bg-surface-container-lowest border border-outline-variant rounded-lg p-4">
        <h3 className="text-headline-sm text-primary">Resilience Scorecard</h3>
        <p className="text-on-surface-variant text-body-sm mt-2">
          No scorecard row stored for this ticker yet. Refresh the database snapshot after running the pipeline
          (Step 4h) or <code>python -m stock_hunter.company_scorecard</code>.
        </p>
      </div>
    );
  }
  const answers = parseJsonField(card.answers_json, []);
  const evidence = parseJsonField(card.evidence_json, {});
  const flags = parseJsonField(card.top_flags_json, []);
  const notes = evidence.confidence_notes || [];
  const lc = scorecardLabelChip(card.overall_label);
  const scoreRows = [
    ["Solvency (0-24m)", card.solvency_score, "Higher = stronger"],
    ["Durability (2-5y)", card.durability_score, "Higher = stronger"],
    ["Terminal resilience (5-10y)", card.terminal_resilience_score, "Higher = stronger"],
    ["Profitability", card.profitability_score, "Higher = stronger"],
    ["Earnings quality", card.earnings_quality_score, "Higher = stronger"],
    ["Balance sheet", card.balance_sheet_score, "Higher = stronger"],
    ["Insider signal", card.insider_score, "Higher = healthier; null / n/a for ETFs"],
    ["Concentration risk", card.concentration_risk_score, "Higher = riskier"],
    ["Valuation vs own history", card.valuation_score, "Higher = cheaper vs history"],
  ];
  return (
    <div className="bg-surface-container-lowest border border-outline-variant rounded-lg flex flex-col">
      <div className="p-4 border-b border-surface-container flex flex-wrap items-center justify-between gap-3">
        <div>
          <h3 className="text-headline-sm text-primary">Resilience Scorecard</h3>
          <p className="text-body-sm text-on-surface-variant mt-1">
            Three lenses (solvency / durability / terminal resilience) + 20 evidence-backed answers. Model context and
            reasoning aid; not personalised investment advice. As of {fmtDate(card.as_of_date)} (model {card.model_version}).
          </p>
        </div>
        <div className="flex items-center gap-2">
          <span className={`inline-flex items-center px-3 py-1 rounded-full text-body-sm font-medium ${lc.cls}`}>{lc.label}</span>
          <span className="inline-flex items-center px-2 py-0.5 rounded bg-surface-container text-label-mono text-on-surface-variant">
            confidence {card.confidence_pct != null ? `${fmtNum(card.confidence_pct, 0)}%` : "--"}
          </span>
        </div>
      </div>

      <div className="p-4 grid grid-cols-1 lg:grid-cols-3 gap-6">
        <div className="lg:col-span-1">
          <h4 className="text-label-mono text-on-surface-variant uppercase mb-2">Component scores (0-100)</h4>
          <div className="space-y-2">
            {scoreRows.map(([label, value, hint]) => (
              <div key={label}>
                <div className="flex justify-between text-body-sm">
                  <span className="text-on-surface-variant" title={hint}>{label}</span>
                  <span className="text-data-tabular text-on-surface">{value != null ? fmtNum(value, 1) : "--"}</span>
                </div>
                <div className="w-full h-1.5 bg-surface-container rounded-full overflow-hidden mt-1">
                  {value != null && (
                    <div
                      className={`h-full rounded-full ${label === "Concentration risk" ? "bg-danger" : "bg-primary"}`}
                      style={{ width: `${Math.max(0, Math.min(100, Number(value)))}%` }}
                    />
                  )}
                </div>
              </div>
            ))}
          </div>
          {notes.length > 0 && (
            <div className="mt-3 pt-3 border-t border-surface-container">
              <h4 className="text-label-mono text-on-surface-variant uppercase mb-1">Confidence discounts</h4>
              <ul className="text-body-sm text-on-surface-variant space-y-0.5">
                {notes.map((n) => <li key={n}>• {n}</li>)}
              </ul>
            </div>
          )}
        </div>

        <div className="lg:col-span-2">
          {flags.length > 0 && (
            <div className="mb-3">
              <h4 className="text-label-mono text-on-surface-variant uppercase mb-1">Top flags</h4>
              <div className="flex flex-wrap gap-1.5">
                {flags.map((f) => (
                  <span key={f} className="inline-flex items-center px-2 py-0.5 rounded text-[11px] font-medium text-danger bg-danger/10">{f}</span>
                ))}
              </div>
            </div>
          )}
          <h4 className="text-label-mono text-on-surface-variant uppercase mb-2">
            Answers ({answers.length}) — click a row to see evidence and caveats
          </h4>
          <div className="divide-y divide-surface-container border border-outline-variant rounded">
            {answers.map((a) => {
              const ac = answerLabelChip(a.label);
              const open = openId === a.id;
              return (
                <div key={a.id} className="p-3">
                  <button
                    type="button"
                    onClick={() => setOpenId(open ? null : a.id)}
                    className="w-full text-left flex items-start justify-between gap-3"
                  >
                    <div className="min-w-0">
                      <div className="text-label-mono text-outline">{a.id}</div>
                      <div className="text-body-md font-medium text-on-surface">{a.question}</div>
                      <div className="text-body-sm text-on-surface-variant mt-0.5">{a.verdict}</div>
                    </div>
                    <div className="flex flex-col items-end gap-1 shrink-0">
                      <span className={`inline-flex items-center px-2 py-0.5 rounded text-[11px] font-medium ${ac.cls}`}>{ac.text}</span>
                      <span className="text-label-mono text-outline">conf: {a.confidence || "n/a"}</span>
                      <span className="text-label-mono text-primary">{open ? "hide evidence" : "show evidence"}</span>
                    </div>
                  </button>
                  {open && (
                    <div className="mt-2 pl-3 border-l-2 border-primary/40 space-y-2">
                      <div>
                        <div className="text-label-mono text-on-surface-variant uppercase mb-0.5">Evidence</div>
                        <ul className="text-body-sm text-on-surface space-y-0.5">
                          {(a.evidence || []).map((ev, i) => <li key={i}>• {ev}</li>)}
                        </ul>
                      </div>
                      {(a.caveats || []).length > 0 && (
                        <div>
                          <div className="text-label-mono text-on-surface-variant uppercase mb-0.5">Caveats</div>
                          <ul className="text-body-sm text-on-surface-variant space-y-0.5">
                            {a.caveats.map((c, i) => <li key={i}>• {c}</li>)}
                          </ul>
                        </div>
                      )}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        </div>
      </div>
    </div>
  );
}

function FlagChip({ value, trueLabel = "Yes", falseLabel = "No", dangerWhenTrue = true }) {
  if (value == null) return <span className="text-on-surface-variant">--</span>;
  const isTrue = Number(value) === 1;
  const cls = isTrue
    ? (dangerWhenTrue ? "bg-danger/10 text-danger" : "bg-success/10 text-success")
    : (dangerWhenTrue ? "bg-success/10 text-success" : "bg-danger/10 text-danger");
  return (
    <span className={`inline-flex items-center px-2 py-0.5 rounded text-[11px] font-medium ${cls}`}>
      {isTrue ? trueLabel : falseLabel}
    </span>
  );
}

export default function TickerAnalysis() {
  const params = useParams();
  const navigate = useNavigate();
  const { db, loading, error, query, queryOne, hasTable } = useDatabase();
  const [pickerValue, setPickerValue] = useState("");

  const tickers = useMemo(() => (db ? query(QUERIES.activeTickers) : []), [db]);
  const ticker = params.ticker;

  const detail = useMemo(() => {
    if (!db || !ticker) return null;
    return {
      overview: queryOne(QUERIES.tickerOverview, [ticker]),
      distress: queryOne(QUERIES.distressScore, [ticker]),
      downside: hasTable("downside_signals")
        ? queryOne(QUERIES.downsideSignals, [ticker])
        : null,
      filings: query(QUERIES.tickerFilings, [ticker]),
      insiders: query(QUERIES.insiderTradesForTicker, [ticker, 10]),
      drawdowns: query(QUERIES.drawdownEvents, [ticker, 5]),
      scorecard: hasTable("company_scorecard") ? queryOne(QUERIES.scorecard, [ticker]) : null,
    };
  }, [db, ticker]);

  if (loading) return <Layout title="Ticker Analysis"><p className="text-on-surface-variant">Loading database...</p></Layout>;
  if (error) return <Layout title="Ticker Analysis"><p className="text-danger">Failed to load database: {error.message}</p></Layout>;

  if (!ticker) {
    return (
      <Layout title="Ticker Analysis">
        <div className="bg-surface border border-outline-variant rounded-xl p-6 max-w-md">
          <h3 className="text-headline-sm text-on-surface mb-4">Select a ticker</h3>
          <select
            className="w-full h-9 px-3 border border-outline-variant rounded-lg bg-surface-container-lowest text-on-surface"
            value={pickerValue}
            onChange={(e) => {
              setPickerValue(e.target.value);
              if (e.target.value) navigate(`/analysis/${e.target.value}`);
            }}
          >
            <option value="">Choose a ticker...</option>
            {tickers.map((t) => (
              <option key={t.ticker} value={t.ticker}>
                {t.ticker} -- {t.name}
              </option>
            ))}
          </select>
        </div>
      </Layout>
    );
  }

  const { overview, distress, downside, filings, insiders, drawdowns, scorecard } = detail;
  if (!overview) {
    return (
      <Layout title="Ticker Analysis">
        <p className="text-danger">No data found for ticker "{ticker}".</p>
      </Layout>
    );
  }

  const latestFiling = filings?.[0];
  const rc = riskLevelChip(overview.distress_risk_level);
  const vc = verdictChip(overview.investment_verdict);
  const qLabel = scoreLabel(overview.quality_score);
  const iLabel = scoreLabel(overview.investment_score);
  const rLabel = riskScoreLabel(overview.risk_score);
  const isETF = overview.asset_type === "ETF";

  const range52wPct =
    overview.high_52w && overview.low_52w && overview.price
      ? ((overview.price - overview.low_52w) / (overview.high_52w - overview.low_52w)) * 100
      : null;

  const altmanZ = distress?.altman_z;
  const altmanZone = altmanZ == null ? null : altmanZ > 2.99 ? "Safe Zone (>2.99)" : altmanZ > 1.81 ? "Grey Zone (1.81-2.99)" : "Distress Zone (<1.81)";
  const altmanCls = altmanZ == null ? "text-on-surface-variant" : altmanZ > 2.99 ? "text-[#16a34a]" : altmanZ > 1.81 ? "text-[#eab308]" : "text-danger";
  const altmanZ2 = distress?.altman_z2;
  const altmanZone2 = altmanZ2 == null ? null : altmanZ2 > 2.6 ? "Safe Zone (>2.6)" : altmanZ2 > 1.1 ? "Grey Zone (1.1-2.6)" : "Distress Zone (<1.1)";
  const altmanCls2 = altmanZ2 == null ? "text-on-surface-variant" : altmanZ2 > 2.6 ? "text-[#16a34a]" : altmanZ2 > 1.1 ? "text-[#eab308]" : "text-danger";
  const piotroski = distress?.piotroski_f;
  const healthScore = distress?.fundamental_health_score;
  const healthChip = healthLevelChip(distress?.health_level);
  const coveragePct = distress?.coverage_pct;
  let distressWarnings = [];
  try {
    distressWarnings = JSON.parse(distress?.warning_signals || "[]");
  } catch {
    distressWarnings = [];
  }
  const downsideTier = downsideTierChip(downside?.risk_tier);

  return (
    <Layout title={`${ticker} -- ${overview.name || ""}`}>
      <div className="flex items-center justify-between">
        <span className={`text-body-sm font-medium ${vc.cls} px-3 py-1 rounded-full`}>{vc.label}</span>
        <span className={`text-body-sm font-medium px-3 py-1 rounded-full ${rc.cls}`}>{rc.label}</span>
      </div>

      <div className="grid grid-cols-2 md:grid-cols-4 gap-4">
        <div className="bg-surface-container-lowest border border-outline-variant rounded-lg p-4 flex flex-col justify-between">
          <span className="text-label-mono text-on-surface-variant uppercase flex items-center">Last Price<InfoTip text={STAT_INFO.lastPrice} /></span>
          <div className="flex items-end justify-between mt-2">
            <span className="text-display-lg text-primary">{fmtPrice(overview.price)}</span>
            <div className={`flex items-center text-data-tabular ${changeColorClass(overview.price_change_1d)}`}>
              {fmtPct(overview.price_change_1d)}
            </div>
          </div>
        </div>
        <div className="bg-surface-container-lowest border border-outline-variant rounded-lg p-4 flex flex-col justify-between">
          <span className="text-label-mono text-on-surface-variant uppercase flex items-center">52W Range<InfoTip text={STAT_INFO.range52w} /></span>
          <div className="mt-2">
            <div className="flex justify-between text-body-sm text-on-surface-variant mb-1">
              <span>{fmtPrice(overview.low_52w)}</span>
              <span>{fmtPrice(overview.high_52w)}</span>
            </div>
            <div className="w-full h-1.5 bg-surface-container rounded-full overflow-hidden relative">
              {range52wPct != null && (
                <div className="absolute top-0 bottom-0 w-1.5 bg-primary rounded-full" style={{ left: `${range52wPct}%` }} />
              )}
            </div>
          </div>
        </div>
        <div className="bg-surface-container-lowest border border-outline-variant rounded-lg p-4 flex flex-col justify-between">
          <span className="text-label-mono text-on-surface-variant uppercase flex items-center">P/E Ratio<InfoTip text={STAT_INFO.peRatio} /></span>
          <div className="flex items-end justify-between mt-2">
            <span className="text-headline-md text-primary">{overview.pe_ratio != null ? `${fmtNum(overview.pe_ratio, 1)}x` : "--"}</span>
          </div>
        </div>
        <div className="bg-surface-container-lowest border border-outline-variant rounded-lg p-4 flex flex-col justify-between">
          <span className="text-label-mono text-on-surface-variant uppercase flex items-center">Div Yield<InfoTip text={STAT_INFO.divYield} /></span>
          <div className="flex items-end justify-between mt-2">
            <span className="text-headline-md text-primary">{fmtPct(overview.dividend_yield_pct, 2)}</span>
          </div>
        </div>
      </div>

      <div className="grid grid-cols-1 md:grid-cols-3 gap-6">
        <ScoreGauge title="Quality Score" value={overview.quality_score} max={100} unit="Score Intensity" {...qLabel} barCls="bg-primary" tooltip={statText("qualityScore", isETF)} />
        <ScoreGauge title="Investment Score" value={overview.investment_score} max={100} unit="Conviction Level" {...iLabel} barCls="bg-secondary-container" tooltip={statText("investmentScore", isETF)} />
        <ScoreGauge title="Risk Score" value={overview.risk_score} max={100} unit="Risk Exposure" {...rLabel} barCls="bg-danger" tooltip={statText("riskScore", isETF)} />
      </div>

      <ScorecardPanel card={scorecard} />

      <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
        <div className="bg-surface-container-lowest border border-outline-variant rounded-lg flex flex-col">
          <div className="p-4 border-b border-surface-container">
            <h3 className="text-headline-sm text-primary">Fundamental Summary</h3>
          </div>
          <div className="p-4 flex-1">
            {latestFiling ? (
              <table className="w-full text-left border-collapse">
                <thead>
                  <tr className="border-b border-surface-container text-label-mono text-on-surface-variant uppercase">
                    <th className="py-cell-padding-y px-cell-padding-x font-normal">Metric</th>
                    <th className="py-cell-padding-y px-cell-padding-x font-normal text-right">{latestFiling.form_type} ({fmtDate(latestFiling.period_end_date)})</th>
                  </tr>
                </thead>
                <tbody className="text-data-tabular">
                  <tr className="border-b border-surface-container">
                    <td className="py-cell-padding-y px-cell-padding-x flex items-center">Revenue<InfoTip text={STAT_INFO.revenue} /></td>
                    <td className="py-cell-padding-y px-cell-padding-x text-right">{fmtCompact(latestFiling.revenue_usd)}</td>
                  </tr>
                  <tr className="border-b border-surface-container">
                    <td className="py-cell-padding-y px-cell-padding-x flex items-center">Net Income<InfoTip text={STAT_INFO.netIncome} /></td>
                    <td className="py-cell-padding-y px-cell-padding-x text-right">{fmtCompact(latestFiling.net_income_usd)}</td>
                  </tr>
                  <tr className="border-b border-surface-container">
                    <td className="py-cell-padding-y px-cell-padding-x flex items-center">FCF Yield<InfoTip text={STAT_INFO.fcfYield} /></td>
                    <td className="py-cell-padding-y px-cell-padding-x text-right">{fmtPct(overview.fcf_yield_pct)}</td>
                  </tr>
                  <tr>
                    <td className="py-cell-padding-y px-cell-padding-x flex items-center">Debt-to-Equity<InfoTip text={STAT_INFO.debtToEquity} /></td>
                    <td className="py-cell-padding-y px-cell-padding-x text-right">{fmtNum(latestFiling.debt_to_equity_ratio, 2)}</td>
                  </tr>
                </tbody>
              </table>
            ) : (
              <p className="text-on-surface-variant text-body-sm">No SEC filings ingested for this ticker yet.</p>
            )}
          </div>
        </div>

        <div className="bg-surface-container-lowest border border-outline-variant rounded-lg flex flex-col">
          <div className="p-4 border-b border-surface-container flex items-center justify-between gap-3">
            <h3 className="text-headline-sm text-primary">A — Fundamental Health</h3>
            <div className="flex items-center gap-2">
              <span className="text-headline-sm text-primary">
                {healthScore != null ? `${fmtNum(healthScore, 0)}/100` : "--"}
              </span>
              <span className={`inline-flex items-center px-2 py-0.5 rounded text-[11px] font-medium ${healthChip.cls}`}>
                {healthChip.label}
              </span>
            </div>
          </div>
          <div className="p-4 flex-1 flex flex-col gap-4">
            <div className="bg-surface border border-surface-container rounded p-4">
              <div className="flex justify-between items-center mb-2">
                <span className="text-label-mono text-on-surface-variant uppercase flex items-center">Altman Z-Score<InfoTip text={statText("altmanZ", isETF)} /></span>
                <span className="text-headline-sm text-primary">{altmanZ != null ? fmtNum(altmanZ, 2) : "--"}</span>
              </div>
              <div className="flex items-center gap-4">
                <div className="flex-1 h-2 bg-surface-container rounded-full overflow-hidden flex">
                  <div className="h-full bg-danger w-[20%]" />
                  <div className="h-full bg-[#eab308] w-[20%]" />
                  <div className="h-full bg-[#16a34a] w-[60%]" />
                </div>
                <span className={`text-label-mono ${altmanCls}`}>{altmanZone || "No data"}</span>
              </div>
            </div>
            <div className="bg-surface border border-surface-container rounded p-4">
              <div className="flex justify-between items-center mb-2">
                <span className="text-label-mono text-on-surface-variant uppercase flex items-center">Altman Z&Prime; (non-manufacturer)<InfoTip text={statText("altmanZ2", isETF)} /></span>
                <span className="text-headline-sm text-primary">{altmanZ2 != null ? fmtNum(altmanZ2, 2) : "--"}</span>
              </div>
              <div className="flex items-center gap-4">
                <div className="flex-1 h-2 bg-surface-container rounded-full overflow-hidden flex">
                  <div className="h-full bg-danger w-[18%]" />
                  <div className="h-full bg-[#eab308] w-[25%]" />
                  <div className="h-full bg-[#16a34a] w-[57%]" />
                </div>
                <span className={`text-label-mono ${altmanCls2}`}>{altmanZone2 || "No data"}</span>
              </div>
            </div>
            <div className="bg-surface border border-surface-container rounded p-4">
              <div className="flex justify-between items-center mb-2">
                <span className="text-label-mono text-on-surface-variant uppercase flex items-center">Piotroski F-Score<InfoTip text={statText("piotroski", isETF)} /></span>
                <span className="text-headline-sm text-primary">{piotroski != null ? `${piotroski} / 9` : "--"}</span>
              </div>
              <div className="grid grid-cols-9 gap-1 h-2">
                {Array.from({ length: 9 }).map((_, i) => (
                  <div key={i} className={`rounded-sm h-full ${piotroski != null && i < piotroski ? "bg-[#16a34a]" : "bg-surface-container-high"}`} />
                ))}
              </div>
            </div>

            <div className="border-t border-surface-container pt-3">
              <div className="flex items-center justify-between mb-2">
                <span className="text-label-mono text-on-surface-variant uppercase">Section A metrics</span>
                <span className="text-label-mono text-outline">
                  coverage {coveragePct != null ? `${fmtNum(coveragePct * 100, 0)}%` : "--"}
                </span>
              </div>
              <table className="w-full text-left border-collapse">
                <tbody className="text-data-tabular">
                  {[
                    ["Beneish M-score", distress?.beneish_m != null ? fmtNum(distress.beneish_m, 2) : "--",
                      distress?.beneish_flag == null ? null : (
                        <FlagChip key="beneish" value={distress.beneish_flag} trueLabel="Above cutoff" falseLabel="Below cutoff" dangerWhenTrue />
                      )],
                    ["Interest coverage", distress?.interest_coverage != null ? `${fmtNum(distress.interest_coverage, 2)}x` : "--", null],
                    ["Net debt / EBITDA", distress?.net_debt_ebitda != null ? `${fmtNum(distress.net_debt_ebitda, 2)}x` : "--", null],
                    ["Cash runway (burn only)", distress?.cash_runway_months != null ? `${fmtNum(distress.cash_runway_months, 1)} mo` : "--", null],
                    ["Late-filing notices", distress?.late_filing_count ?? "--", null],
                    ["Red-flag 8-Ks (1y)", distress?.red_flag_8k_count ?? "--", null],
                    ["Dividend cut", distress?.dividend_cut_flag == null ? "--" : (
                      <FlagChip key="dividend-cut" value={distress.dividend_cut_flag} trueLabel="Cut" falseLabel="Stable" dangerWhenTrue />
                    ), null],
                    ["Insider sell cluster", distress?.insider_sell_cluster == null ? "--" : (
                      <FlagChip key="insider-cluster" value={distress.insider_sell_cluster} trueLabel="Cluster" falseLabel="None" dangerWhenTrue />
                    ), null],
                  ].map(([label, value, chip]) => (
                    <tr key={label} className="border-b border-surface-container last:border-b-0">
                      <td className="py-1.5 pr-2 text-body-sm text-on-surface-variant">{label}</td>
                      <td className="py-1.5 text-right text-body-sm text-on-surface tabular-nums">
                        {chip || value}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
              {distressWarnings.length > 0 && (
                <ul className="mt-3 space-y-1">
                  {distressWarnings.slice(0, 4).map((warning) => (
                    <li key={warning} className="text-body-sm text-danger/90 flex gap-1.5">
                      <span aria-hidden="true">•</span>
                      <span>{warning}</span>
                    </li>
                  ))}
                </ul>
              )}
            </div>
          </div>
        </div>
      </div>

      <div className="bg-surface-container-lowest border border-outline-variant rounded-lg flex flex-col">
        <div className="p-4 border-b border-surface-container">
          <h3 className="text-headline-sm text-primary">Options Chain</h3>
        </div>
        <OptionsChain ticker={ticker} price={overview.price} />
      </div>

      <div className="bg-surface-container-lowest border border-outline-variant rounded-lg flex flex-col">
        <div className="p-4 border-b border-surface-container flex items-center justify-between gap-3">
          <h3 className="text-headline-sm text-primary">C — Downside Triggers</h3>
          <div className="flex items-center gap-2">
            <span className="text-headline-sm text-primary">
              {downside?.downside_risk_score != null ? `${fmtNum(downside.downside_risk_score, 0)}/100` : "--"}
            </span>
            <span className={`inline-flex items-center px-2 py-0.5 rounded text-[11px] font-medium ${downsideTier.cls}`}>
              {downsideTier.label}
            </span>
          </div>
        </div>
        <div className="p-4">
          {downside ? (
            <>
              <table className="w-full text-left border-collapse">
                <thead>
                  <tr className="border-b border-surface-container text-label-mono text-on-surface-variant uppercase">
                    <th className="py-cell-padding-y px-cell-padding-x font-normal">Signal</th>
                    <th className="py-cell-padding-y px-cell-padding-x font-normal text-right">Current</th>
                  </tr>
                </thead>
                <tbody className="text-data-tabular">
                  {[
                    ["Below 200-DMA", downside.below_200dma == null ? "--" : (
                      <FlagChip key="below-200dma" value={downside.below_200dma} trueLabel="Below" falseLabel="Above" dangerWhenTrue />
                    )],
                    ["Distance from 200-DMA", fmtPct(downside.pct_from_200dma)],
                    ["3M relative strength vs S&P", fmtPct(downside.rel_strength_3m_pct)],
                    ["Near 52-week low (≤10%)", downside.near_52w_low == null ? "--" : (
                      <FlagChip key="near-52w-low" value={downside.near_52w_low} trueLabel="Near low" falseLabel="No" dangerWhenTrue />
                    )],
                    ["Realized vol (20d / 60d)", downside.realized_vol_ratio != null ? `${fmtNum(downside.realized_vol_ratio, 2)}x` : "--"],
                    ["Down-day volume ratio", downside.down_volume_ratio != null ? `${fmtNum(downside.down_volume_ratio, 2)}x` : "--"],
                    ["Short % of float", downside.short_pct_float != null ? `${fmtNum(downside.short_pct_float, 1)}%` : "--"],
                    ["Days to cover", downside.short_ratio_days != null ? fmtNum(downside.short_ratio_days, 1) : "--"],
                    ["EPS revision, 30d", fmtPct(downside.eps_revision_30d_pct, 2)],
                    ["EPS revision, 90d", fmtPct(downside.eps_revision_90d_pct, 2)],
                    ["Analyst cuts / raises (30d)", downside.analyst_cut_count != null || downside.analyst_up_count != null
                      ? `${downside.analyst_cut_count ?? "--"} / ${downside.analyst_up_count ?? "--"}`
                      : "--"],
                    ["Pre-earnings run-up", fmtPct(downside.pre_earnings_runup_pct)],
                    ["Insider sell cluster", downside.insider_sell_cluster == null ? "--" : (
                      <FlagChip key="downside-insider" value={downside.insider_sell_cluster} trueLabel="Cluster" falseLabel="None" dangerWhenTrue />
                    )],
                  ].map(([label, value]) => (
                    <tr key={label} className="border-b border-surface-container last:border-b-0">
                      <td className="py-1.5 pr-2 text-body-sm text-on-surface-variant">{label}</td>
                      <td className="py-1.5 text-right text-body-sm text-on-surface tabular-nums">{value}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
              <p className="mt-3 text-body-sm text-on-surface-variant">
                Structural fragility, not a forecast. Coverage{" "}
                {downside.coverage_pct != null ? `${fmtNum(downside.coverage_pct, 0)}%` : "--"} of the model.
                Implied move / IV skew are filled by the earnings workflow.
              </p>
            </>
          ) : (
            <p className="text-on-surface-variant text-body-sm">
              No Section C snapshot for {ticker} yet. It is written by the weekly pipeline
              (stocks only) once the database has been migrated.
            </p>
          )}
        </div>
      </div>

      {insiders && insiders.length > 0 && (
        <div className="bg-surface-container-lowest border border-outline-variant rounded-lg flex flex-col">
          <div className="p-4 border-b border-surface-container">
            <h3 className="text-headline-sm text-primary">Recent Insider Trades</h3>
          </div>
          <div className="p-4 space-y-3">
            {insiders.map((t, i) => (
              <div key={i} className="flex items-center justify-between p-3 rounded-lg border border-outline-variant/30">
                <div>
                  <div className="text-body-md font-semibold text-on-surface">{t.insider_name} {t.title ? `(${t.title})` : ""}</div>
                  <div className="text-body-sm text-on-surface-variant">{t.transaction_type || t.code}</div>
                </div>
                <div className="text-right">
                  <div className="font-data-tabular text-body-md font-medium">{t.total_value != null ? `$${(Number(t.total_value) / 1e6).toFixed(1)}M` : "--"}</div>
                  <div className="text-body-sm text-on-surface-variant">{fmtDate(t.filing_date)}</div>
                </div>
              </div>
            ))}
          </div>
        </div>
      )}
    </Layout>
  );
}
