import { useState } from "react";
import { sendFeedback } from "../lib/agentApi";
import type { ChatMessage } from "../types/agent";

export type ResultActionsProps = {
    message: ChatMessage;
    enterprise?: boolean;
    pinned: boolean;
    togglePin: (id: string) => void;
    onFollow?: (suggestion: string) => void;
};

export function ResultActions({ message, pinned, togglePin, onFollow, enterprise }: ResultActionsProps) {
    const [vote, setVote] = useState(message.resultContext?.helpful);
    const [failed, setFailed] = useState(false);
    const [pending, setPending] = useState(false);
    const id = message.historyId;
    if (!id) return null;
    const submit = async (helpful: boolean) => {
        setPending(true);
        setFailed(false);
        try {
            await sendFeedback(id, helpful);
            setVote(helpful);
        } catch {
            setFailed(true);
        } finally {
            setPending(false);
        }
    };
    const style =
        "toolbar-control px-2.5 aria-pressed:bg-brand-50 aria-pressed:text-brand-700";
    return (
        <div className="mt-3 flex flex-wrap gap-2">
            {onFollow && (
                <button type="button" className={style} onClick={() => onFollow("")}>
                    {enterprise ? "调整统计期间" : "继续分析"}
                </button>
            )}
            {!enterprise && onFollow &&
                message.resultContext?.analysis &&
                ["同比", "环比", "按品类分组", "按大区分组"].map((text) => (
                    <button key={text} type="button" className={style} onClick={() => onFollow(text)}>
                        {text}
                    </button>
                ))}
            <button type="button" className={style} aria-pressed={pinned} onClick={() => togglePin(id)}>
                {pinned ? "取消收藏" : "收藏到看板"}
            </button>
            {[true, false].map((value) => (
                <button
                    key={String(value)}
                    type="button"
                    className={style}
                    aria-pressed={vote === value}
                    disabled={pending}
                    onClick={() => void submit(value)}
                >
                    {value ? "有帮助" : "结果有误"}
                </button>
            ))}
            {failed && (
                <span role="alert" className="text-sm text-rose-700">
                    反馈保存失败，请重试。
                </span>
            )}
        </div>
    );
}
