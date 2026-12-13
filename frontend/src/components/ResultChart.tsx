/**
 * 查询结果图表
 * 根据列类型自动选择柱状图或折线图，支持切换图表类型和选择指标
 */
import { BarChart3, LineChart as LineChartIcon } from "lucide-react";
import { useState } from "react";
import { cn } from "../lib/format";
import {
    barPoints,
    formatNumber,
    lineSeries,
    MAX_BARS,
    type ChartPlan,
    type ChartPoint,
    type ChartType,
    type Row,
} from "../lib/resultData";
import { LineChart, SERIES_COLORS } from "./LineChart";

function BarChart({ points }: { points: ChartPoint[] }) {
    const max = Math.max(...points.map((point) => Math.abs(point.value)), 1);

    return (
        <div className="space-y-2">
            {points.map((point, index) => (
                <div
                    key={`${point.label}-${index}`}
                    className="grid grid-cols-[minmax(0,1fr)_minmax(0,2fr)_auto] items-center gap-2 text-sm sm:grid-cols-[minmax(80px,160px)_minmax(0,1fr)_minmax(80px,auto)] sm:gap-3"
                    title={`${point.label}：${formatNumber(point.value)}`}
                >
                    <div className="truncate text-slate-600">{point.label}</div>
                    <div className="h-6 rounded bg-slate-100">
                        <div
                            className={cn(
                                "h-full rounded",
                                point.value < 0 ? "bg-metric-rose" : "bg-brand-600",
                            )}
                            style={{ width: `${(Math.abs(point.value) / max) * 100}%` }}
                        />
                    </div>
                    <div className="text-right font-mono text-sm tabular-nums text-slate-700">
                        {formatNumber(point.value)}
                    </div>
                </div>
            ))}
        </div>
    );
}

function TypeToggle({ value, onChange }: { value: ChartType; onChange: (value: ChartType) => void }) {
    const options = [
        { type: "line" as const, label: "折线", Icon: LineChartIcon },
        { type: "bar" as const, label: "柱状", Icon: BarChart3 },
    ];
    return (
        <div className="inline-flex rounded-lg border border-slate-200 bg-slate-50 p-0.5">
            {options.map(({ type, label, Icon }) => (
                <button
                    key={type}
                    type="button"
                    onClick={() => onChange(type)}
                    className={cn(
                        "inline-flex min-h-11 items-center gap-2 rounded-md px-3 py-2 text-sm transition",
                        value === type
                            ? "bg-white text-slate-900 shadow-sm"
                            : "text-slate-600 hover:text-slate-800",
                    )}
                    aria-pressed={value === type}
                >
                    <Icon className="h-3.5 w-3.5" aria-hidden="true" />
                    {label}
                </button>
            ))}
        </div>
    );
}

export function ResultChart({ rows, plan }: { rows: Row[]; plan: ChartPlan }) {
    const [type, setType] = useState<ChartType>(plan.defaultType);
    const [rank, setRank] = useState(false);
    const [metric, setMetric] = useState(plan.metrics[0]);
    // 类别维度没有先后顺序，折线没有意义，只提供柱状图
    const canSwitch = plan.defaultType === "line";
    const multi = metric === "";
    const stacked = multi && type === "bar";
    const bars =
        type === "bar" && !multi
            ? barPoints(
                  rank ? [...rows].sort((a, b) => Number(b[metric]) - Number(a[metric])) : rows,
                  plan,
                  metric,
              )
            : null;
    const series = type !== "line" ? [] : multi
        ? plan.metrics.slice(0, 6).flatMap((name) => lineSeries(rows, plan, name))
        : lineSeries(rows, plan, metric);
    const stacks = stacked
        ? rows.slice(0, MAX_BARS).map((row) => plan.metrics.map((name) => Number(row[name]) || 0))
        : [];
    const scale = Math.max(1, ...stacks.map((values) => values.reduce((sum, value) => sum + value, 0)));

    return (
        <div className="px-4 py-4">
            <div className="mb-4 flex flex-wrap items-center justify-between gap-2">
                {plan.metrics.length > 1 ? (
                    <select
                        value={metric}
                        onChange={(event) => setMetric(event.target.value)}
                        className="min-h-11 max-w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-800 outline-none focus:ring-2 focus:ring-brand-500/25"
                        aria-label="选择指标"
                    >
                        {!plan.series &&
                            plan.metrics.length <= 6 &&
                            rows.every((row) =>
                                plan.metrics.every((key) => row[key] != null && Number(row[key]) >= 0),
                            ) && <option value="">多指标 · 同单位</option>}
                        {plan.metrics.map((name) => (
                            <option key={name} value={name}>
                                {name}
                            </option>
                        ))}
                    </select>
                ) : (
                    <span className="text-sm font-medium text-slate-600">{metric}</span>
                )}
                {bars && (
                    <button
                        type="button"
                        className="rounded border px-3 py-2 text-sm"
                        aria-pressed={rank}
                        onClick={() => setRank(!rank)}
                    >
                        {rank ? "恢复原顺序" : "按数值排名"}
                    </button>
                )}
                {canSwitch && <TypeToggle value={type} onChange={setType} />}
            </div>

            {multi && (
                <p className="mb-2 text-xs text-slate-600">
                    仅适合单位相同的指标{stacked ? "，堆叠总长表示各列之和" : ""}。
                </p>
            )}
            {stacked ? (
                <div className="space-y-3 text-sm">
                    <div className="flex flex-wrap gap-4">
                        {plan.metrics.map((key, i) => (
                            <span key={key} style={{ color: SERIES_COLORS[i] }}>
                                {key}
                            </span>
                        ))}
                    </div>
                    {stacks.map((values, i) => (
                        <div key={i} className="flex items-center gap-3">
                            <span className="w-24 truncate">{String(rows[i][plan.dimension])}</span>
                            <div className="flex h-6 flex-1 overflow-hidden rounded bg-slate-100">
                                {values.map((value, k) => (
                                    <span
                                        key={k}
                                        title={plan.metrics[k] + " " + formatNumber(value)}
                                        style={{
                                            backgroundColor: SERIES_COLORS[k],
                                            width: (value / scale) * 100 + "%",
                                        }}
                                    />
                                ))}
                            </div>
                        </div>
                    ))}
                    {rows.length > MAX_BARS && <p>仅显示前 {MAX_BARS} 项</p>}
                </div>
            ) : bars ? (
                <>
                    <BarChart points={bars.points} />
                    {bars.omitted > 0 && (
                        <div className="mt-3 text-sm text-slate-600">
                            仅显示前 {MAX_BARS} 项，其余 {bars.omitted} 项可在表格中查看。
                        </div>
                    )}
                </>
            ) : (
                <LineChart series={series} />
            )}
        </div>
    );
}
