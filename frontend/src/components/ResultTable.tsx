/**
 * 查询结果表格组件 (B2B BI 风格)
 * 工业级致密排版、等宽网格线、类型徽章与清晰对齐
 */
import { useMemo, useState } from "react";
import { cn } from "../lib/format";
import { formatNumber, parseNumber, type ColumnInfo, type Row } from "../lib/resultData";

function formatCell(value: unknown, column: ColumnInfo) {
    if (value === null || value === undefined || value === "")
        return <span className="text-slate-600">—</span>;
    if (column.kind === "number") {
        const number = parseNumber(value);
        if (number !== null) return formatNumber(number);
    }
    if (typeof value === "object") return JSON.stringify(value);
    return String(value);
}

export function ResultTable({ rows, columns }: { rows: Row[]; columns: ColumnInfo[] }) {
    const [search, setSearch] = useState("");
    const [sort, setSort] = useState({ name: "", direction: 1 });
    const [page, setPage] = useState(0);
    const filtered = useMemo(() => {
        const term = search.trim().toLowerCase();
        const result = rows.filter(
            (row) =>
                !term ||
                Object.values(row).some((value) =>
                    String(value ?? "")
                        .toLowerCase()
                        .includes(term),
                ),
        );
        const column = columns.find((item) => item.name === sort.name);
        if (column)
            result.sort((a, b) => {
                const x = a[column.name],
                    y = b[column.name];
                if (x == null || y == null) return x == null ? (y == null ? 0 : 1) : -1;
                return (
                    sort.direction *
                    (column.kind === "number"
                        ? (parseNumber(x) ?? 0) - (parseNumber(y) ?? 0)
                        : String(x).localeCompare(String(y), "zh-CN", { numeric: true }))
                );
            });
        return result;
    }, [rows, columns, search, sort]);
    const pages = Math.max(1, Math.ceil(filtered.length / 25));
    const current = Math.min(page, pages - 1);
    return (
        <>
            <div className="result-table-controls flex flex-wrap items-center gap-2 px-1 py-2 text-sm text-slate-600">
                <input
                    className="min-h-11 min-w-0 basis-full rounded-md border border-slate-300 px-3 py-2 sm:basis-auto sm:flex-1"
                    type="search"
                    aria-label="筛选结果"
                    placeholder="筛选结果（不影响导出）"
                    value={search}
                    onChange={(event) => {
                        setSearch(event.target.value);
                        setPage(0);
                    }}
                />
                <div className="table-pagination" role="group" aria-label="报表分页">
                    <span>
                        {filtered.length} 行 · {current + 1}/{pages}
                    </span>
                    <button
                        disabled={!current}
                        type="button"
                        className="toolbar-control px-2.5 disabled:opacity-40"
                        onClick={() => setPage(current - 1)}
                    >
                        上一页
                    </button>
                    <button
                        disabled={current + 1 >= pages}
                        type="button"
                        className="toolbar-control px-2.5 disabled:opacity-40"
                        onClick={() => setPage(current + 1)}
                    >
                        下一页
                    </button>
                </div>
            </div>
            <div tabIndex={0} role="region" aria-label="可滚动的查询结果" className="max-h-[max(240px,calc(100dvh-270px))] overflow-auto border-t border-slate-200 focus-visible:outline-offset-[-3px]">
                <table className="min-w-full border-collapse text-left text-sm">
                    <thead className="sticky top-0 z-10 border-b border-slate-200 bg-slate-50">
                        <tr>
                            <th
                                scope="col"
                                className="w-10 px-2 py-2 text-center font-mono text-sm font-bold text-slate-600 uppercase"
                            >
                                #
                            </th>
                            {columns.map((column) => (
                                <th
                                    key={column.name}
                                    scope="col"
                                    aria-sort={sort.name === column.name ? (sort.direction === 1 ? "ascending" : "descending") : undefined}
                                    className={cn(
                                        "px-3 py-2 font-mono text-sm font-bold text-slate-700",
                                        column.kind === "number" && "text-right",
                                    )}
                                >
                                    <div
                                        className={cn(
                                            "inline-flex items-center gap-1",
                                            column.kind === "number" && "flex-row-reverse",
                                        )}
                                    >
                                        <button
                                            type="button"
                                            className="min-h-11 whitespace-nowrap"
                                            onClick={() => {
                                                setSort({
                                                    name: column.name,
                                                    direction:
                                                        sort.name === column.name ? -sort.direction : 1,
                                                });
                                                setPage(0);
                                            }}
                                        >
                                            {column.name}{" "}
                                            {sort.name === column.name
                                                ? sort.direction === 1
                                                    ? "↑"
                                                    : "↓"
                                                : "↕"}
                                        </button>
                                    </div>
                                </th>
                            ))}
                        </tr>
                    </thead>
                    <tbody className="divide-y divide-slate-200 font-sans text-sm">
                        {filtered.slice(current * 25, current * 25 + 25).map((row, rowIndex) => (
                            <tr
                                key={rowIndex}
                                className={cn(
                                    "transition hover:bg-brand-50/40",
                                    rowIndex % 2 === 0 ? "bg-white" : "bg-slate-50/50",
                                )}
                            >
                                <td className="px-2 py-1.5 text-center text-sm text-slate-600 select-none">
                                    {current * 25 + rowIndex + 1}
                                </td>
                                {columns.map((column) => (
                                    <td
                                        key={column.name}
                                        className={cn(
                                            "px-3 py-1.5 text-slate-800 whitespace-nowrap",
                                            column.kind === "number"
                                                ? "text-right tabular-nums font-semibold text-slate-900"
                                                : "font-sans text-sm",
                                        )}
                                    >
                                        {formatCell(row[column.name], column)}
                                    </td>
                                ))}
                            </tr>
                        ))}
                    </tbody>
                </table>
            </div>
        </>
    );
}
