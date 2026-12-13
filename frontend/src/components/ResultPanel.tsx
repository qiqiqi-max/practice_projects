/**
 * 查询结果大屏面板 (B2B BI 风格)
 * 工业级紧凑 Tab 切换、指标卡矩阵、报表与 SQL 视图
 */
import {
  AlertCircle,
  BarChart2,
  Check,
  Code,
  Copy,
  Download,
  FileSpreadsheet,
  Layers,
  Table as TableIcon,
} from "lucide-react";
import { useId, useMemo, useState, type KeyboardEvent } from "react";
import { fetchAuthorizedExport } from "../lib/agentApi";
import { downloadText, useCopy } from "../lib/browser";
import { cn, isTruncatedSummary } from "../lib/format";
import {
  csvFileName,
  describeColumns,
  formatNumber,
  kpiValues,
  normalizeRows,
  planChart,
  toCsv,
  toTsv,
} from "../lib/resultData";
import type { QueryHistoryItem, ResultContext } from "../types/agent";
import { ResultChart } from "./ResultChart";
import { ResultTable } from "./ResultTable";
import { exportExcel } from "../lib/workbook";
import { SqlBlock } from "./SqlBlock";

type Tab = "overview" | "table" | "sql";

type ResultPanelProps = {
  data: unknown;
  protectedExport?: boolean;
  loadAuthorizedExport?: () => Promise<QueryHistoryItem>;
  historyId?: string;
  truncated?: boolean;
  sql?: string;
  query?: string;
  resultContext?: ResultContext;
};

function KpiMetricsGrid({ items }: { items: Array<{ label: string; value: number }> }) {
  return (
    <div className="metric-grid">
      {items.map((item) => (
        <div
          key={item.label}
          className="metric-card"
        >
          <div className="flex items-center justify-between text-sm font-sans text-slate-600">
            <span>{item.label}</span>
          </div>
          <div className="mt-1.5 break-words text-3xl font-semibold tracking-tight text-slate-900 tabular-nums">
            {formatNumber(item.value)}
          </div>
        </div>
      ))}
    </div>
  );
}

export function ResultPanel({ data, truncated = false, sql, query = "", resultContext, protectedExport = false, historyId, loadAuthorizedExport }: ResultPanelProps) {
  const { rows, columns, plan, kpis } = useMemo(() => {
    const rows = normalizeRows(data);
    return { rows, columns: describeColumns(rows), plan: planChart(rows), kpis: kpiValues(rows) };
  }, [data]);

  const overviewLabel = kpis ? "核心指标" : plan ? "趋势图表" : null;
  const [tab, setTab] = useState<Tab>(overviewLabel ? "overview" : "table");
  const { copied, copy } = useCopy();
  const tabGroupId = useId();

  const tabs: Array<{ id: Tab; label: string; icon: typeof TableIcon }> = [
    ...(overviewLabel
      ? [{ id: "overview" as const, label: overviewLabel, icon: kpis ? Layers : BarChart2 }]
      : []),
    { id: "table", label: "数据报表", icon: FileSpreadsheet },
    { id: "sql", label: "执行 SQL", icon: Code },
  ];

  const onTabKeyDown = (event: KeyboardEvent<HTMLButtonElement>, index: number) => {
    const next = event.key === "Home" ? 0
      : event.key === "End" ? tabs.length - 1
      : event.key === "ArrowRight" ? (index + 1) % tabs.length
      : event.key === "ArrowLeft" ? (index + tabs.length - 1) % tabs.length
      : null;
    if (next === null) return;
    event.preventDefault();
    setTab(tabs[next].id);
    document.getElementById(`${tabGroupId}-${tabs[next].id}`)?.focus();
  };

  const [showAll,setShowAll] = useState(false);
  const changes = resultContext?.comparisons ?? [];
  const [actionError, setActionError] = useState(false);
  const [actionBusy, setActionBusy] = useState(false);
  const runAction = async (action: "copy" | "csv" | "excel") => {
    setActionError(false);
    setActionBusy(true);
    try {
      if (protectedExport && !historyId) throw new Error("Missing authorized history");
      const verified = loadAuthorizedExport
        ? await loadAuthorizedExport()
        : protectedExport ? await fetchAuthorizedExport(historyId!) : null;
      const exportRows = verified ? normalizeRows(verified.result) : rows;
      const names = describeColumns(exportRows).map((column) => column.name);
      const exportQuery = verified ? verified.query : query;
      if (action === "copy") {
        await copy(tab === "sql" ? (verified ? verified.sql ?? "" : sql ?? "") : toTsv(exportRows, names));
      } else if (action === "csv") {
        downloadText(csvFileName(exportQuery, new Date()), toCsv(exportRows, names), "text/csv;charset=utf-8");
      } else {
        await exportExcel(exportRows, exportQuery,
          verified ? verified.result_context ?? undefined : resultContext,
          verified ? isTruncatedSummary(verified.summary) : truncated);
      }
    } catch {
      setActionError(true);
    } finally {
      setActionBusy(false);
    }
  };

  return (
    <div className="query-result mt-2">
      {/* 报表工具条 (Toolbar) */}
      <div className="result-toolbar">
        {/* Tab 选项卡 */}
        <div className="result-tabs" role="tablist" aria-label="结果视图">
          {tabs.map((item, index) => {
            const isSelected = tab === item.id;
            const Icon = item.icon;
            return (
              <button
                key={item.id}
                type="button"
                role="tab"
                aria-selected={isSelected}
                id={`${tabGroupId}-${item.id}`}
                aria-controls={`${tabGroupId}-panel-${item.id}`}
                tabIndex={isSelected ? 0 : -1}
                onKeyDown={(event) => onTabKeyDown(event, index)}
                onClick={() => setTab(item.id)}
                className={cn(
                  "result-tab",
                  isSelected
                    ? "is-selected"
                    : "text-slate-600 hover:text-slate-900",
                )}
              >
                <Icon className={cn("hidden h-4 w-4 sm:block", isSelected ? "text-brand-600" : "text-slate-600")} />
                <span>{item.label}</span>
              </button>
            );
          })}
        </div>

        {actionError && <span className="text-sm text-rose-700" role="alert">无法复制或导出。请刷新查询或确认账户权限。</span>}
        {/* 右侧动作工具 */}
        <div className="flex flex-wrap items-center gap-1.5 text-sm sm:gap-2">
          <button type="button" className="result-export" disabled={actionBusy || !rows.length} onClick={() => void runAction("excel")}><Download className="h-4 w-4" aria-hidden="true" /> 导出 Excel</button>
          <div className="flex items-center">
            <button
              type="button"
              onClick={() => void runAction("copy")}
              disabled={actionBusy || (tab === "sql" ? !sql : rows.length === 0)}
              className="inline-flex min-h-11 items-center gap-1.5 px-2 py-2 text-sm text-slate-700 sm:gap-2 sm:px-3 hover:bg-slate-50 hover:text-slate-900 disabled:opacity-50"
              title="复制数据"
            >
              {copied ? <Check className="h-3 w-3 text-emerald-600" /> : <Copy className="h-3 w-3" />}
              <span>{copied ? "已复制" : tab === "sql" ? "复制 SQL" : "复制数据"}</span>
            </button>

            <span className="h-3 w-[1px] bg-slate-200" />

            <button
              type="button"
              onClick={() => void runAction("csv")}
              disabled={actionBusy || rows.length === 0}
              className="inline-flex min-h-11 items-center gap-1.5 px-2 py-2 text-sm text-slate-700 sm:gap-2 sm:px-3 hover:bg-slate-50 hover:text-slate-900 disabled:opacity-50"
              title="导出 CSV"
            >
              <Download className="h-3 w-3" />
              <span>导出 CSV</span>
            </button>
          </div>
        </div>
      </div>

      {changes.length>0 && !truncated && <section aria-label="期间对比" className="border-b py-3">
        <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-3">
          {changes.slice(0,showAll?changes.length:6).map((change,index)=>
            <article key={index} className="border-l border-slate-200 px-3 py-2 text-sm">
              <p className="font-medium text-slate-600">{change.group} {change.metric} · {resultContext?.analysis?.comparison}</p>
              <strong className={cn("my-1 block text-xl tabular-nums",change.rate == null?"text-slate-600":change.rate<0?"text-rose-700":"text-teal-700")}>
                {change.rate==null?"不可比":(change.rate>0?"+":"")+change.rate.toFixed(2)+"%"}
              </strong>
              <p>本期 {change.current??"—"} · 基期 {change.previous??"—"}</p>
            </article>
          )}
        </div>
        {changes.length>6 && <button className="mt-2 text-sm text-brand-700" onClick={()=>setShowAll(!showAll)}>{showAll?"收起对比":"展开全部 "+changes.length+" 项"}</button>}
      </section>}
      {!!resultContext?.insights?.length && !truncated && <div className="result-insights space-y-1">
        <strong>数据洞察</strong>
        {resultContext.insights.map((note,index)=><p key={index}>{note}</p>)}
      </div>}
      {resultContext && (resultContext.metrics.length > 0 || resultContext.date_filters.length > 0 || resultContext.knowledge_version) && (
        <details className="border-b border-slate-200 px-1 py-1 text-sm text-slate-700">
          <summary className="min-h-11 cursor-pointer font-medium py-2.5">指标口径与日期筛选</summary>
          <div className="mt-2 space-y-2">
            {resultContext.source && <p>数据源 · {resultContext.source === "default" ? "默认数仓" : resultContext.source}</p>}
            {resultContext.estimated_rows != null && <p>EXPLAIN 各步骤预估行数合计 · {resultContext.estimated_rows.toLocaleString()}</p>}
            {resultContext.department && <p>数据范围 · {resultContext.department}</p>}
            {resultContext.knowledge_version && <p>知识库版本 · <code title={resultContext.knowledge_version}>{resultContext.knowledge_version === "legacy" ? "初始知识库" : resultContext.knowledge_version.slice(0, 12)}</code></p>}
            {resultContext.metrics.map((metric) => (
              <div key={metric.name}>
                <p><strong>{metric.name}</strong> {metric.definition}</p>
                {metric.contract_version && <p>试点口径版本 · {metric.contract_version}</p>}
                {metric.governance && <p className="text-slate-600">{metric.governance.unit}；{metric.governance.calendar}；{metric.governance.timezone}；{metric.governance.population}；{metric.governance.refunds}。</p>}
                {metric.grain && <p>统计粒度 · {metric.grain}</p>}
                {metric.formula && <code className="break-all text-xs text-slate-600">{metric.formula}</code>}
              </div>
            ))}
            <div>
              <p className="font-medium">SQL 日期筛选</p>
              {resultContext.date_filters.length
                ? resultContext.date_filters.map((filter) => <code className="block break-all text-xs text-slate-600" key={filter}>{filter}</code>)
                : <p>未识别到日期筛选。</p>}
            </div>
          </div>
        </details>
      )}

      {/* 截断警告提示 */}
      {truncated && tab !== "sql" && (
        <div className="flex items-center gap-2 border-b border-amber-200 bg-amber-50 px-3 py-1.5 font-sans text-sm text-amber-800">
          <AlertCircle className="h-3.5 w-3.5 shrink-0 text-amber-600" />
          <span>当前仅显示前 {rows.length} 行，请缩小查询范围以查看完整结果。</span>
        </div>
      )}

      {/* 视图内容容器 */}
      {tabs.map((item) => (
        <div
          key={item.id}
          id={`${tabGroupId}-panel-${item.id}`}
          role="tabpanel"
          aria-labelledby={`${tabGroupId}-${item.id}`}
          tabIndex={0}
          hidden={tab !== item.id}
        >
        {tab === item.id && <>
        {tab === "overview" && kpis && <KpiMetricsGrid items={kpis} />}
        {tab === "overview" && !kpis && plan && <ResultChart rows={rows} plan={plan} />}
        {tab === "table" &&
          (rows.length === 0 ? (
            <div className="p-8 text-center font-sans text-sm text-slate-600">
              查询已完成，没有符合条件的数据。
            </div>
          ) : (
            <ResultTable rows={rows} columns={columns} />
          ))}
        {tab === "sql" && <SqlBlock sql={sql} />}
        </>}
        </div>
      ))}
    </div>
  );
}
