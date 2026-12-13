import type { SheetData, Cell } from "write-excel-file";
import type { ResultContext } from "../types/agent";
import { csvFileName, getColumns, type Row } from "./resultData";

function cell(value: unknown): Cell {
    if (value == null) return null;
    if (typeof value === "number" && Number.isFinite(value)) return { type: Number, value };
    return { type: String, value: typeof value === "object" ? JSON.stringify(value) : String(value) };
}

export function workbook(
    rows: Row[],
    query: string,
    context?: ResultContext,
    truncated = false,
): SheetData[] {
    const names = getColumns(rows);
    const header = (labels: string[]) =>
        labels.map((value) => ({
            value,
            fontWeight: "bold" as const,
            color: "#FFFFFF",
            backgroundColor: "#0F766E",
        }));
    const sheets: SheetData[] = [
        [header(names), ...rows.map((row) => names.map((key) => cell(row[key])))],
        [
            header(["项目", "说明"]),
            ...[
                ["问题", query],
                ["范围", truncated ? "结果已截断" : "已返回的全部数据"],
                ["数据源", context?.source || "默认数仓"],
                ["版本", context?.knowledge_version],
                ...(context?.department ? [["授权范围", context.department]] : []),
                ...(context?.metrics || []).flatMap((metric) => [
                    [metric.name, [metric.definition, metric.formula].filter(Boolean).join(" · ")],
                    ...(metric.contract_version ? [[`${metric.name} · 试点口径版本`, metric.contract_version]] : []),
                    ...(metric.governance ? [[
                        `${metric.name} · 口径范围`,
                        [metric.governance.unit, metric.governance.calendar, metric.governance.timezone,
                            metric.governance.population, metric.governance.refunds].filter(Boolean).join("；")
                    ]] : []),
                ]),
                ...(context?.date_filters || []).map((value) => ["日期筛选", value]),
                ...(context?.insights || []).map((value) => ["分析", value]),
            ].map((row) => row.map(cell)),
        ],
    ];
    if (context?.comparisons?.length && !truncated) {
        sheets.push([
            header(["分组", "指标", "本期", "基期", "变化率（%）"]),
            ...context.comparisons.map(({ group, metric, current, previous, rate }) =>
                [group, metric, current, previous, rate].map(cell),
            ),
        ]);
    }
    return sheets;
}

export async function exportExcel(rows: Row[], query: string, context?: ResultContext, truncated = false) {
    const { default: write } = await import("write-excel-file");
    const sheets = workbook(rows, query, context, truncated);
    await write(sheets, {
        sheets: ["查询结果", "分析口径", "期间对比"].slice(0, sheets.length),
        columns: [
            getColumns(rows).map(() => ({ width: 22 })),
            [{ width: 18 }, { width: 85 }],
            Array.from({ length: 5 }, () => ({ width: 20 })),
        ].slice(0, sheets.length),
        fileName: csvFileName(query, new Date()).replace(/\.csv$/i, ".xlsx"),
    });
}
