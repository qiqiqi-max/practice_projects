import { useEffect, useRef, useState } from "react";
import { fetchQueryHistoryDetail } from "../lib/agentApi";
import { isTruncatedSummary } from "../lib/format";
import type { QueryHistoryItem } from "../types/agent";
import { ResultPanel } from "./ResultPanel";

function Snapshot({ id, remove, enterprise }: { id: string; enterprise: boolean; remove: (id: string) => void }) {
    const [item, setItem] = useState<QueryHistoryItem>();
    const [failed, setFailed] = useState(false);
    useEffect(() => {
        const controller = new AbortController();
        void fetchQueryHistoryDetail(id, controller.signal)
            .then(setItem)
            .catch(() => {
                if (!controller.signal.aborted) setFailed(true);
            });
        return () => controller.abort();
    }, [id]);
    return (
        <article className="min-w-0 rounded-xl border bg-white p-4">
            <div className="flex items-start justify-between gap-3">
                <h3 className="break-words font-semibold">
                    {item?.query ?? (failed ? "记录已删除、权限已变化或加载失败" : "正在读取…")}
                </h3>
                <button
                    type="button"
                    className="toolbar-control shrink-0 px-3"
                    onClick={() => remove(id)}
                >
                    移除
                </button>
            </div>
            {item && (
                <>
                    <time className="text-xs text-slate-500">
                        {new Date(item.created_at).toLocaleString("zh-CN")}
                    </time>
                    <ResultPanel
                        data={item.result}
                        protectedExport={enterprise}
                        historyId={id}
                        query={item.query}
                        sql={item.sql ?? undefined}
                        truncated={isTruncatedSummary(item.summary || "")}
                        resultContext={item.result_context ?? undefined}
                    />
                </>
            )}
        </article>
    );
}

export function Dashboard({
    ids,
    enterprise = false,
    remove,
    close,
}: {
    ids: string[];
    enterprise?: boolean;
    remove: (id: string) => void;
    close: () => void;
}) {
    const dialog = useRef<HTMLDialogElement>(null);
    useEffect(() => {
        if (dialog.current && !dialog.current.open) dialog.current.showModal();
    }, []);
    return (
        <dialog
            ref={dialog}
            aria-label="收藏看板"
            onCancel={close}
            className="m-auto max-h-[90dvh] w-[96vw] max-w-7xl rounded-2xl bg-slate-50 p-0 text-slate-900 backdrop:bg-slate-950/40"
        >
            <header className="sticky top-0 z-20 flex items-center justify-between gap-3 border-b bg-white p-4">
                <div>
                    <h2 className="text-lg font-semibold">收藏看板</h2>
                    <p className="text-sm text-slate-600">
                        展示最近收藏的 12 份历史快照，按查询时的数据口径读取。
                    </p>
                </div>
                <button className="toolbar-control shrink-0 px-4" onClick={close}>
                    关闭
                </button>
            </header>
            {ids.length ? (
                <div className="grid gap-4 p-4 xl:grid-cols-2">
                    {ids.map((id) => (
                        <Snapshot key={id} id={id} enterprise={enterprise} remove={remove} />
                    ))}
                </div>
            ) : (
                <p className="p-8 text-center text-slate-600">
                    在查询结果下方选择「收藏到看板」，即可并排查看历史结果。
                </p>
            )}
        </dialog>
    );
}
