import { useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import Layout from "../components/Layout";
import { useDatabase } from "../lib/useDatabase";
import { QUERIES } from "../lib/queries";
import { fmtMarketCapB, fmtNum, fmtPct, changeColorClass, riskLevelChip, verdictChip } from "../lib/format";

const RISK_COLORS = { low: "#10b981", high: "#ef4444", distress: "#7f1d1d", unscored: "#c6c6cd" };
const RISK_LABELS = { low: "Low Risk", high: "Elevated Risk", distress: "Distress Zone", unscored: "Unscored" };

// Section B regime labels (from market_regime.regime).
function regimeChip(regime) {
  if (!regime) return { label: "No snapshot", cls: "text-on-surface-variant bg-outline-variant/20" };
  const r = String(regime).toLowerCase();
  if (r === "risk_on") return { label: "Risk-on", cls: "text-[#16a34a] bg-[#16a34a]/10" };
  if (r === "neutral") return { label: "Neutral", cls: "text-[#2563eb] bg-[#2563eb]/10" };
  if (r === "fragile") return { label: "Fragile", cls: "text-[#d97706] bg-[#d97706]/10" };
  return { label: "Stress", cls: "text-danger bg-danger/10" };
}

export default function MarketOverview() {
  const { db, loading, error, queryOne, query, hasTable } = useDatabase();
  const navigate = useNavigate();
  const [tableTab, setTableTab] = useState("snapshot");

  const stats = useMemo(() => {
    if (!db) return null;
    const counts = queryOne(QUERIES.universeCounts) || {};
    const cap = queryOne(QUERIES.totalMarketCapB) || {};
    const quality = queryOne(QUERIES.avgQualityScore) || {};
    const drawdown = queryOne(QUERIES.avgMarketDrawdown) || {};
    const risk = query(QUERIES.riskDistribution) || [];
    const universe = query(QUERIES.universeTable) || [];
    // Prefer the materialized movement_stats table (pipeline Step 4g). Fall
    // back to the original client-side window function only for a .db artifact
    // that predates it, so an older shipped database still renders.
    const hasMovementStats = hasTable("movement_stats");
    const averageDailyMove =
      query(hasMovementStats ? QUERIES.averageDailyMoveTable : QUERIES.averageDailyMoveTableLegacy) || [];
    const scorecard = hasTable("company_scorecard") ? query(QUERIES.resilienceScorecardTable) || [] : [];
    const hasRegime = hasTable("market_regime");
    const regime = hasRegime ? queryOne(QUERIES.marketRegime) : null;
    const regimeHistory = hasRegime ? query(QUERIES.marketRegimeHistory, [12]) || [] : [];
    return { counts, cap, quality, drawdown, risk, universe, averageDailyMove, scorecard, regime, regimeHistory };
  }, [db]);

  if (loading) return <Layout title="Market Overview"><p className="text-on-surface-variant">Loading database...</p></Layout>;
  if (error) return <Layout title="Market Overview"><p className="text-danger">Failed to load database: {error.message}</p></Layout>;

  const { counts, cap, quality, drawdown, risk, universe, averageDailyMove, scorecard, regime, regimeHistory } = stats;
  const riskTotal = risk.reduce((s, r) => s + r.n, 0) || 1;
  const rcRegime = regimeChip(regime?.regime);

  return (
    <Layout title="Market Overview">
      <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-5 gap-4">
        <StatCard
          label="Total Tickers"
          icon="list_alt"
          value={counts.total ?? 0}
          sub={
            <>
              <span className="text-secondary font-medium">{counts.active ?? 0} Active</span>
              <span className="text-outline">/ {counts.inactive ?? 0} Inactive</span>
            </>
          }
        />
        <StatCard
          label="Total Market Cap"
          icon="account_balance"
          value={fmtMarketCapB(cap.total_b)}
          sub={<span className="text-outline">Scan: $50B+</span>}
        />
        <StatCard
          label="Avg Quality Score"
          icon="speed"
          value={quality.avg_score != null ? fmtNum(quality.avg_score, 0) : "--"}
          suffix="/100"
          sub={<span className="text-outline">{quality.n ?? 0} scored</span>}
        />
        <StatCard
          label="Market Drawdown"
          icon="trending_down"
          value={drawdown.avg_dd != null ? fmtPct(drawdown.avg_dd, 1) : "--"}
          sub={<span className="text-outline">{drawdown.n ?? 0} scored</span>}
        />
        <StatCard
          label="Market Regime"
          icon="shield"
          value={rcRegime.label}
          sub={
            <span className="text-outline">
              Exposure x{regime?.exposure_multiplier != null ? fmtNum(regime.exposure_multiplier, 2) : "--"}
              {regime?.as_of_date ? ` · ${regime.as_of_date}` : ""}
            </span>
          }
        />
      </div>

      <div className="bg-surface border border-outline-variant rounded-xl overflow-hidden">
        <div className="p-4 border-b border-outline-variant bg-surface-bright flex flex-wrap justify-between items-center gap-3">
          <div>
            <h3 className="text-headline-sm text-on-surface m-0">B — Market Regime</h3>
            <p className="text-body-sm text-on-surface-variant mt-1">
              One snapshot per pipeline run. State variables for fragility, not a crash forecast.
            </p>
          </div>
          <div className="flex items-center gap-3">
            <span className={`inline-flex items-center px-2 py-0.5 rounded text-[11px] font-medium ${rcRegime.cls}`}>
              {rcRegime.label}
            </span>
            <span className="text-label-mono text-outline">
              exposure multiplier{" "}
              <span className="text-on-surface">
                x{regime?.exposure_multiplier != null ? fmtNum(regime.exposure_multiplier, 2) : "--"}
              </span>
            </span>
          </div>
        </div>
        {regime ? (
          <div className="grid grid-cols-1 lg:grid-cols-3 divide-y lg:divide-y-0 lg:divide-x divide-outline-variant/50">
            <div className="p-4 grid grid-cols-2 gap-3">
              {[
                ["VIX", regime.vix != null ? fmtNum(regime.vix, 2) : "--"],
                ["VIX3M", regime.vix3m != null ? fmtNum(regime.vix3m, 2) : "--"],
                ["VIX9D", regime.vix9d != null ? fmtNum(regime.vix9d, 2) : "--"],
                ["VIX term slope", regime.vix_term_slope != null ? fmtNum(regime.vix_term_slope, 3) : "--"],
              ].map(([label, value]) => (
                <Metric key={label} label={label} value={value} />
              ))}
            </div>
            <div className="p-4 grid grid-cols-2 gap-3">
              {[
                ["HY OAS", regime.hy_oas_bp != null ? `${fmtNum(regime.hy_oas_bp, 0)} bp` : "--"],
                ["IG OAS", regime.ig_oas_bp != null ? `${fmtNum(regime.ig_oas_bp, 0)} bp` : "--"],
                ["10y-2y curve", regime.yield_curve_10y2y_bp != null ? `${fmtNum(regime.yield_curve_10y2y_bp, 0)} bp` : "--"],
                ["SPX vs 200-DMA", fmtPct(regime.spx_vs_200dma_pct)],
              ].map(([label, value]) => (
                <Metric key={label} label={label} value={value} />
              ))}
            </div>
            <div className="p-4 grid grid-cols-2 gap-3">
              {[
                ["Breadth > 200-DMA", regime.breadth_pct_above_200dma != null ? `${fmtNum(regime.breadth_pct_above_200dma, 1)}%` : "--"],
                ["As of", regime.as_of_date ?? "--"],
                ["Run", regime.run_id ?? "--"],
                ["Updated", regime.updated_at ?? "--"],
              ].map(([label, value]) => (
                <Metric key={label} label={label} value={value} />
              ))}
            </div>
          </div>
        ) : (
          <p className="p-4 text-body-sm text-on-surface-variant">
            No regime snapshot yet. It is written by the pipeline once the database has been migrated.
          </p>
        )}
        {regimeHistory.length > 1 && (
          <div className="border-t border-outline-variant/50 max-h-[240px] overflow-auto">
            <table className="w-full text-left border-collapse">
              <thead className="sticky top-0 bg-surface-bright">
                <tr>
                  {["Date", "Regime", "Exposure", "VIX", "HY OAS", "Breadth", "SPX vs 200-DMA"].map((label, i) => (
                    <th key={label} className={`py-cell-padding-y px-cell-padding-x text-label-mono text-on-surface-variant font-medium whitespace-nowrap ${i >= 2 ? "text-right" : ""}`}>
                      {label}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody className="divide-y divide-outline-variant/50 text-data-tabular">
                {regimeHistory.map((row) => {
                  const chip = regimeChip(row.regime);
                  return (
                    <tr key={row.as_of_date}>
                      <td className="py-cell-padding-y px-cell-padding-x text-on-surface">{row.as_of_date}</td>
                      <td className="py-cell-padding-y px-cell-padding-x">
                        <span className={`inline-flex items-center px-2 py-0.5 rounded text-[11px] font-medium ${chip.cls}`}>{chip.label}</span>
                      </td>
                      <td className="py-cell-padding-y px-cell-padding-x text-right tabular-nums">{row.exposure_multiplier != null ? `x${fmtNum(row.exposure_multiplier, 2)}` : "--"}</td>
                      <td className="py-cell-padding-y px-cell-padding-x text-right tabular-nums">{row.vix != null ? fmtNum(row.vix, 2) : "--"}</td>
                      <td className="py-cell-padding-y px-cell-padding-x text-right tabular-nums">{row.hy_oas_bp != null ? `${fmtNum(row.hy_oas_bp, 0)} bp` : "--"}</td>
                      <td className="py-cell-padding-y px-cell-padding-x text-right tabular-nums">{row.breadth_pct_above_200dma != null ? `${fmtNum(row.breadth_pct_above_200dma, 1)}%` : "--"}</td>
                      <td className="py-cell-padding-y px-cell-padding-x text-right tabular-nums">{fmtPct(row.spx_vs_200dma_pct)}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </div>

      <div className="grid grid-cols-1 xl:grid-cols-12 gap-6">
        <div className="xl:col-span-9 bg-surface border border-outline-variant rounded-xl overflow-hidden flex flex-col h-[600px]">
          <div className="p-4 border-b border-outline-variant bg-surface-bright shrink-0">
            <div className="flex justify-between items-center">
              <h3 className="text-headline-sm text-on-surface m-0">
                {tableTab === "snapshot" ? "Universe & Daily Snapshot" : tableTab === "movement" ? "Average Daily Move" : "Resilience Scorecard"}
              </h3>
              <span className="text-label-mono text-outline">
                {tableTab === "snapshot" ? `${universe.length} active tickers` : tableTab === "movement" ? `${averageDailyMove.length} active stocks` : `${scorecard.length} active tickers`}
              </span>
            </div>
            <div className="flex gap-1 mt-3" role="tablist" aria-label="Universe table views">
              <TableTab active={tableTab === "snapshot"} onClick={() => setTableTab("snapshot")}>Daily Snapshot</TableTab>
              <TableTab active={tableTab === "movement"} onClick={() => setTableTab("movement")}>Average Daily Move</TableTab>
              <TableTab active={tableTab === "scorecard"} onClick={() => setTableTab("scorecard")}>Resilience Scorecard</TableTab>
            </div>
          </div>
          <div className="flex-1 overflow-auto">
            {tableTab === "snapshot" ? (
              <SnapshotTable rows={universe} navigate={navigate} />
            ) : tableTab === "movement" ? (
              <MovementTable rows={averageDailyMove} navigate={navigate} />
            ) : (
              <ScorecardTable rows={scorecard} navigate={navigate} />
            )}
          </div>
        </div>

        <div className="xl:col-span-3 space-y-6 flex flex-col h-[600px]">
          <div className="bg-surface border border-outline-variant rounded-xl p-5 flex-1 flex flex-col">
            <h3 className="text-headline-sm text-on-surface mb-4 pb-2 border-b border-outline-variant shrink-0">Risk Distribution</h3>
            <div className="flex-1 flex flex-col justify-center">
              <div className="text-center mb-6">
                <span className="text-display-lg text-on-surface leading-none block">{counts.active ?? 0}</span>
                <span className="text-label-mono text-outline mt-1">TOTAL SCORED</span>
              </div>
              <div className="space-y-3">
                {["low", "high", "distress", "unscored"].map((bucket) => {
                  const n = risk.find((r) => r.bucket === bucket)?.n ?? 0;
                  const pct = ((n / riskTotal) * 100).toFixed(0);
                  return (
                    <div key={bucket} className="flex justify-between items-center text-body-sm">
                      <div className="flex items-center gap-2">
                        <div className="w-3 h-3 rounded-sm" style={{ background: RISK_COLORS[bucket] }} />
                        <span className="text-on-surface-variant">{RISK_LABELS[bucket]}</span>
                      </div>
                      <span className="font-data-tabular font-medium text-on-surface">{pct}%</span>
                    </div>
                  );
                })}
              </div>
            </div>
          </div>
        </div>
      </div>

      <footer className="pt-4 border-t border-outline-variant flex justify-between items-center text-label-mono text-outline">
        <div className="flex items-center gap-1">
          <span className="w-2 h-2 rounded-full bg-success" />
          <span>System Operational</span>
        </div>
        <div>{universe.length} active tickers loaded</div>
      </footer>
    </Layout>
  );
}

function TableTab({ active, onClick, children }) {
  return (
    <button
      type="button"
      role="tab"
      aria-selected={active}
      onClick={onClick}
      className={`px-3 py-1.5 rounded-md text-label-mono transition-colors ${active ? "bg-primary text-on-primary" : "text-on-surface-variant hover:bg-surface-container"}`}
    >
      {children}
    </button>
  );
}

function altmanCellClass(value, safe, grey) {
  if (value == null) return "text-on-surface-variant";
  if (value > safe) return "text-[#16a34a]";
  if (value > grey) return "text-[#eab308]";
  return "text-danger";
}

function SnapshotTable({ rows, navigate }) {
  return (
    <table className="w-full text-left border-collapse min-w-[1000px]">
      <thead className="sticky top-0 bg-surface-bright shadow-[0_1px_0_#c6c6cd] z-10">
        <tr>
          {['Ticker', 'Name', 'Sector', 'Price', '1D Change', 'Dividend Yield', 'Price Decay', 'Quality', 'Altman Z', 'Altman Z″', 'Risk Level', 'Verdict'].map((label, index) => (
            <th key={label} className={`py-cell-padding-y px-cell-padding-x text-label-mono text-on-surface-variant font-medium whitespace-nowrap ${index >= 3 && index <= 5 ? "text-right" : index >= 6 && index <= 10 ? "text-center" : ""}`} title={label === 'Altman Z″' ? "Non-manufacturer Altman Z'' (book equity, no asset-turnover term). >2.6 safe, 1.1-2.6 grey, <1.1 distress." : undefined}>{label}</th>
          ))}
        </tr>
      </thead>
      <tbody className="divide-y divide-outline-variant/50 text-data-tabular bg-surface">
        {rows.map((row) => {
          const rc = riskLevelChip(row.distress_risk_level);
          const vc = verdictChip(row.investment_verdict);
          return (
            <tr key={row.ticker} className="hover:bg-surface-container-low transition-colors cursor-pointer" onClick={() => navigate(`/analysis/${row.ticker}`)}>
              <td className="py-cell-padding-y px-cell-padding-x font-bold text-on-surface">{row.ticker}</td>
              <td className="py-cell-padding-y px-cell-padding-x text-body-md text-on-surface truncate max-w-[150px]">{row.name}</td>
              <td className="py-cell-padding-y px-cell-padding-x text-body-sm text-on-surface-variant">{row.sector || "--"}</td>
              <td className="py-cell-padding-y px-cell-padding-x text-right text-on-surface tabular-nums">{row.price != null ? `$${Number(row.price).toFixed(2)}` : "--"}</td>
              <td className={`py-cell-padding-y px-cell-padding-x text-right tabular-nums ${changeColorClass(row.price_change_1d)}`}>{fmtPct(row.price_change_1d)}</td>
              <td className="py-cell-padding-y px-cell-padding-x text-right text-on-surface tabular-nums">{fmtPct(row.dividend_yield_pct, 2)}</td>
              <td className="py-cell-padding-y px-cell-padding-x text-center">{row.price_decay == null ? <span className="text-on-surface-variant">--</span> : <span className={`inline-flex items-center px-2 py-0.5 rounded text-[11px] font-medium ${row.price_decay ? "bg-danger/10 text-danger" : "bg-success/10 text-success"}`}>{row.price_decay ? "Yes" : "No"}</span>}</td>
              <td className="py-cell-padding-y px-cell-padding-x text-center text-on-surface tabular-nums">{row.quality_score != null ? fmtNum(row.quality_score, 1) : "--"}</td>
              <td className={`py-cell-padding-y px-cell-padding-x text-center tabular-nums ${altmanCellClass(row.altman_z, 2.99, 1.81)}`}>{row.altman_z != null ? fmtNum(row.altman_z, 2) : "--"}</td>
              <td className={`py-cell-padding-y px-cell-padding-x text-center tabular-nums ${altmanCellClass(row.altman_z2, 2.6, 1.1)}`} title="Non-manufacturer Altman Z″ (book equity, no asset-turnover term)">{row.altman_z2 != null ? fmtNum(row.altman_z2, 2) : "--"}</td>
              <td className="py-cell-padding-y px-cell-padding-x text-center"><span className={`inline-flex items-center px-2 py-0.5 rounded text-[11px] font-medium ${rc.cls}`}>{rc.label}</span></td>
              <td className={`py-cell-padding-y px-cell-padding-x text-body-sm font-medium ${vc.cls}`}>{vc.label}</td>
            </tr>
          );
        })}
      </tbody>
    </table>
  );
}

function MovementTable({ rows, navigate }) {
  // Both horizons are stored; 60D is the one to size a trade against, 5Y is
  // the baseline it should be compared to. A row is NULL (rendered "--") when
  // its window has fewer than 20 clean observations.
  const fmtMove = (v) => (v != null ? `${Number(v).toFixed(2)}%` : "--");

  const dates = rows.map((r) => r.last_price_date).filter(Boolean).sort();
  const latest = dates.length ? dates[dates.length - 1] : null;
  const staleDays = latest
    ? Math.floor((Date.now() - new Date(`${latest}T00:00:00`).getTime()) / 86400000)
    : null;
  const excluded = rows.reduce((sum, r) => sum + (r.corporate_action_rows || 0), 0);

  return (
    <>
      {(staleDays > 7 || excluded > 0) && (
        <p className="px-cell-padding-x py-2 text-label-mono text-on-surface-variant border-b border-outline-variant/50">
          {staleDays > 7 && (
            <span className="text-[#d97706]">Prices last updated {latest} ({staleDays}d ago). </span>
          )}
          {excluded > 0 && (
            <span>{excluded} corporate-action return{excluded === 1 ? "" : "s"} (≥20%) excluded from the averages. </span>
          )}
        </p>
      )}
      <table className="w-full text-left border-collapse min-w-[1000px]">
        <thead className="sticky top-0 bg-surface-bright shadow-[0_1px_0_#c6c6cd] z-10">
          <tr>
            <th className="py-cell-padding-y px-cell-padding-x text-label-mono text-on-surface-variant font-medium whitespace-nowrap">Ticker</th>
            <th className="py-cell-padding-y px-cell-padding-x text-label-mono text-on-surface-variant font-medium whitespace-nowrap">Name</th>
            <th className="py-cell-padding-y px-cell-padding-x text-label-mono text-on-surface-variant font-medium whitespace-nowrap">Sector</th>
            <th className="py-cell-padding-y px-cell-padding-x text-label-mono text-on-surface-variant font-medium whitespace-nowrap text-right" title="Mean absolute daily return over the last 60 sessions. Use this for position sizing and strike distance.">Avg Move (60D)</th>
            <th className="py-cell-padding-y px-cell-padding-x text-label-mono text-on-surface-variant font-medium whitespace-nowrap text-right" title="Mean absolute daily return over the full stored history (~5 years). The long-run baseline.">Avg Move (5Y)</th>
            <th className="py-cell-padding-y px-cell-padding-x text-label-mono text-on-surface-variant font-medium whitespace-nowrap text-right" title="Annualized standard deviation of 60 daily log returns. Compare against the option chain's implied volatility: IV well above this means premium is rich.">Realized Vol (60D)</th>
            <th className="py-cell-padding-y px-cell-padding-x text-label-mono text-on-surface-variant font-medium whitespace-nowrap text-right">Obs 60D / 5Y</th>
            <th className="py-cell-padding-y px-cell-padding-x text-label-mono text-on-surface-variant font-medium whitespace-nowrap text-right">Data Through</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-outline-variant/50 text-data-tabular bg-surface">
          {rows.map((row) => (
            <tr key={row.ticker} className="hover:bg-surface-container-low transition-colors cursor-pointer" onClick={() => navigate(`/analysis/${row.ticker}`)}>
              <td className="py-cell-padding-y px-cell-padding-x font-bold text-on-surface">{row.ticker}</td>
              <td className="py-cell-padding-y px-cell-padding-x text-body-md text-on-surface truncate max-w-[240px]">{row.name}</td>
              <td className="py-cell-padding-y px-cell-padding-x text-body-sm text-on-surface-variant">{row.sector || "--"}</td>
              <td className="py-cell-padding-y px-cell-padding-x text-right text-on-surface tabular-nums font-medium">{fmtMove(row.avg_abs_move_60d_pct)}</td>
              <td className="py-cell-padding-y px-cell-padding-x text-right text-on-surface-variant tabular-nums">{fmtMove(row.avg_abs_move_5y_pct)}</td>
              <td className="py-cell-padding-y px-cell-padding-x text-right text-on-surface-variant tabular-nums">{fmtMove(row.realized_vol_60d_pct)}</td>
              <td className="py-cell-padding-y px-cell-padding-x text-right text-on-surface-variant tabular-nums">
                {row.observations_60d ?? "--"} / {row.observations_5y ?? "--"}
              </td>
              <td className="py-cell-padding-y px-cell-padding-x text-right text-on-surface-variant tabular-nums">{row.last_price_date || "--"}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </>
  );
}

function scorecardLabel(label) {
  if (!label) return { text: "not scored", cls: "text-on-surface-variant bg-surface-container" };
  const text = String(label).replaceAll("_", " ");
  if (label === "resilient") return { text, cls: "text-[#16a34a] bg-[#16a34a]/10" };
  if (label === "fragile") return { text, cls: "text-danger bg-danger/10" };
  if (label === "watch") return { text, cls: "text-[#d97706] bg-[#d97706]/10" };
  return { text, cls: "text-on-surface-variant bg-surface-container" };
}

function ScorecardTable({ rows, navigate }) {
  const score = (value) => (value == null ? "--" : fmtNum(value, 0));
  return (
    <table className="w-full text-left border-collapse min-w-[1200px]">
      <thead className="sticky top-0 bg-surface-bright shadow-[0_1px_0_#c6c6cd] z-10">
        <tr>
          {['Ticker', 'Name', 'Type', 'Sector', 'Overall', 'Confidence', 'Solvency', 'Durability', 'Profitability', 'Earnings Quality', 'Balance Sheet', 'Concentration Risk', 'Valuation'].map((label, index) => (
            <th key={label} className={`py-cell-padding-y px-cell-padding-x text-label-mono text-on-surface-variant font-medium whitespace-nowrap ${index >= 5 ? "text-right" : ""}`}>{label}</th>
          ))}
        </tr>
      </thead>
      <tbody className="divide-y divide-outline-variant/50 text-data-tabular bg-surface">
        {rows.map((row) => {
          const chip = scorecardLabel(row.overall_label);
          return (
            <tr key={row.ticker} className="hover:bg-surface-container-low transition-colors cursor-pointer" onClick={() => navigate(`/analysis/${row.ticker}`)}>
              <td className="py-cell-padding-y px-cell-padding-x font-bold text-on-surface">{row.ticker}</td>
              <td className="py-cell-padding-y px-cell-padding-x text-body-md text-on-surface truncate max-w-[180px]">{row.name}</td>
              <td className="py-cell-padding-y px-cell-padding-x text-body-sm text-on-surface-variant">{row.asset_type}</td>
              <td className="py-cell-padding-y px-cell-padding-x text-body-sm text-on-surface-variant">{row.sector || "--"}</td>
              <td className="py-cell-padding-y px-cell-padding-x"><span className={`inline-flex items-center px-2 py-0.5 rounded text-[11px] font-medium ${chip.cls}`}>{chip.text}</span></td>
              <td className="py-cell-padding-y px-cell-padding-x text-right tabular-nums">{row.confidence_pct != null ? `${fmtNum(row.confidence_pct, 0)}%` : "--"}</td>
              <td className="py-cell-padding-y px-cell-padding-x text-right tabular-nums">{score(row.solvency_score)}</td>
              <td className="py-cell-padding-y px-cell-padding-x text-right tabular-nums">{score(row.durability_score)}</td>
              <td className="py-cell-padding-y px-cell-padding-x text-right tabular-nums">{score(row.profitability_score)}</td>
              <td className="py-cell-padding-y px-cell-padding-x text-right tabular-nums">{score(row.earnings_quality_score)}</td>
              <td className="py-cell-padding-y px-cell-padding-x text-right tabular-nums">{score(row.balance_sheet_score)}</td>
              <td className="py-cell-padding-y px-cell-padding-x text-right tabular-nums text-danger">{score(row.concentration_risk_score)}</td>
              <td className="py-cell-padding-y px-cell-padding-x text-right tabular-nums">{score(row.valuation_score)}</td>
            </tr>
          );
        })}
      </tbody>
    </table>
  );
}

function Metric({ label, value }) {
  return (
    <div>
      <div className="text-label-mono text-on-surface-variant uppercase">{label}</div>
      <div className="text-body-lg text-on-surface tabular-nums">{value}</div>
    </div>
  );
}

function StatCard({ label, icon, value, suffix, sub }) {
  return (
    <div className="bg-surface border border-outline-variant rounded-xl p-4 hover:shadow-[0_4px_16px_rgba(0,0,0,0.04)] transition-shadow">
      <div className="flex justify-between items-start mb-2">
        <span className="text-label-mono text-on-surface-variant uppercase">{label}</span>
        <span className="material-symbols-outlined text-outline text-sm">{icon}</span>
      </div>
      <div className="text-display-lg text-on-surface">
        {value}
        {suffix && <span className="text-headline-sm text-outline">{suffix}</span>}
      </div>
      {sub && <div className="mt-2 flex items-center gap-2 text-body-sm">{sub}</div>}
    </div>
  );
}
