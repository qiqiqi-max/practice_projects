/**
 * 智能体接口客户端
 * 封装后端 /api/query SSE 流式接口请求与事件解析逻辑
 */
import type { AgentEvent, QueryHistoryItem, QueryHistorySummary } from "../types/agent";
import { requestWithSession, SESSION_EXPIRED } from "./authApi";

const API_BASE_URL = import.meta.env.VITE_API_BASE_URL?.replace(/\/$/, "") ?? "";

type QueryOptions = {
    signal?: AbortSignal;
    onEvent: (event: AgentEvent) => void;
    timeoutMs?: number;
    parentHistoryId?: string;
    analysisHistoryId?: string;
    source?: string;
};

export async function streamQuery(query: string, options: QueryOptions) {
    const timeoutController = new AbortController();
    const signal = options.signal
        ? AbortSignal.any([options.signal, timeoutController.signal])
        : timeoutController.signal;
    const expire = () => timeoutController.abort(new DOMException("查询等待超时，请稍后重试。", "TimeoutError"));
    let timeoutId = setTimeout(expire, options.timeoutMs ?? 135_000);

    try {
        const response = await requestWithSession(`${API_BASE_URL}/api/query`, {
            method: "POST",
            headers: { "Content-Type": "application/json", Accept: "text/event-stream" },
            body: JSON.stringify({
                query,
                source: options.source,
                analysis_history_id: options.analysisHistoryId,
                ...(options.parentHistoryId ? { parent_history_id: options.parentHistoryId } : {}),
            }),
            signal,
        });
        if (!response.ok) {
            const error = await response.json().catch(() => null);
            throw new Error(
                typeof error?.detail === "string" ? error.detail : `接口请求失败：HTTP ${response.status}`,
            );
        }
        if (!response.body) throw new Error("浏览器未返回可读取的流式响应。");
        const seconds = Number(response.headers.get("X-Query-Timeout-Seconds"));
        if (options.timeoutMs == null && Number.isInteger(seconds) && seconds > 0 && seconds <= 1800) {
            clearTimeout(timeoutId);
            timeoutId = setTimeout(expire, (seconds + 15) * 1000);
        }
        await readEvents(response.body, options.onEvent);
    } catch (error) {
        signal.throwIfAborted();
        if (error instanceof TypeError) throw new Error("网络连接异常，请检查网络并刷新历史记录。");
        throw error;
    } finally {
        clearTimeout(timeoutId);
    }
}

async function readEvents(body: ReadableStream<Uint8Array>, onEvent: QueryOptions["onEvent"]) {
    const reader = body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    try {
        while (true) {
            const { value, done } = await reader.read();
            buffer += decoder.decode(value, { stream: !done });
            const chunks = buffer.split(/\r?\n\r?\n/);
            buffer = done ? "" : (chunks.pop() ?? "");
            for (const chunk of chunks) {
                const event = parseSseChunk(chunk);
                if (!event) continue;
                if (event.type === "error" && event.code === "authorization_changed") {
                    window.dispatchEvent(new Event(SESSION_EXPIRED));
                }
                onEvent(event);
                if (event.type !== "progress") return;
            }
            if (done) throw new Error("查询连接中断，未收到最终结果，请刷新历史记录。");
        }
    } finally {
        // A late transport failure must not overwrite a delivered response.
        void reader.cancel().catch(() => {});
        reader.releaseLock();
    }
}

export async function fetchSources(): Promise<string[]> {
    const response = await requestWithSession(`${API_BASE_URL}/api/query/sources`, {
        signal: AbortSignal.timeout(5000),
    });
    if (!response.ok) throw new Error("读取数据源失败");
    return response.json();
}

export async function sendFeedback(id: string, helpful: boolean) {
    const response = await requestWithSession(
        `${API_BASE_URL}/api/query/history/${encodeURIComponent(id)}/feedback?helpful=${helpful}`,
        {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: "{}",
            signal: AbortSignal.timeout(10_000),
        },
    );
    if (!response.ok) throw new Error("无法保存反馈，请刷新记录。");
}

export async function fetchQueryHistory(limit = 20, signal?: AbortSignal): Promise<QueryHistorySummary[]> {
    const timeout = AbortSignal.timeout(10_000);
    const response = await requestWithSession(`${API_BASE_URL}/api/query/history?limit=${limit}`, {
        headers: {
            Accept: "application/json",
        },
        signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
    });

    if (!response.ok) {
        throw new Error(`历史记录请求失败：HTTP ${response.status}`);
    }

    return (await response.json()) as QueryHistorySummary[];
}

export async function fetchQueryHistoryDetail(
    historyId: string,
    signal?: AbortSignal,
): Promise<QueryHistoryItem> {
    const timeout = AbortSignal.timeout(10_000);
    const response = await requestWithSession(
        `${API_BASE_URL}/api/query/history/${encodeURIComponent(historyId)}`,
        {
            headers: { Accept: "application/json" },
            signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
        },
    );
    if (!response.ok) {
        throw new Error(
            response.status === 404
                ? "这条历史记录已不存在，请刷新历史或重新查询。"
                : `历史详情加载失败：HTTP ${response.status}`,
        );
    }
    return (await response.json()) as QueryHistoryItem;
}

export async function fetchAuthorizedExport(historyId: string): Promise<QueryHistoryItem> {
    const response = await requestWithSession(
        `${API_BASE_URL}/api/query/history/${encodeURIComponent(historyId)}/export`,
        { method: "POST", headers: { Accept: "application/json" }, signal: AbortSignal.timeout(10_000) },
    );
    if (!response.ok) throw new Error("查询记录已不可导出，请刷新历史或重新登录。");
    return response.json() as Promise<QueryHistoryItem>;
}

export async function deleteQueryHistory(historyId: string): Promise<void> {
    const response = await requestWithSession(
        `${API_BASE_URL}/api/query/history/${encodeURIComponent(historyId)}`,
        {
            method: "DELETE",
        },
    );
    if (!response.ok) {
        throw new Error(`删除查询记录失败：HTTP ${response.status}`);
    }
}

function parseSseChunk(chunk: string): AgentEvent | null {
    const payload = chunk
        .split("\n")
        .filter((line) => line.startsWith("data:"))
        .map((line) => line.replace(/^data:\s?/, ""))
        .join("\n")
        .trim();

    if (!payload) return null;

    let event: AgentEvent;
    try {
        event = JSON.parse(payload);
    } catch {
        throw new Error("查询响应格式错误，请刷新历史记录。");
    }
    if (
        (event?.type === "progress" &&
            typeof event.step === "string" &&
            ["running", "success", "error"].includes(event.status)) ||
        (event?.type === "result" && Array.isArray(event.data)) ||
        (event?.type === "error" && typeof event.message === "string") ||
        (event?.type === "assessment" &&
            ["clarify", "unsupported"].includes(event.status) &&
            typeof event.message === "string" &&
            typeof event.history_id === "string" &&
            Array.isArray(event.questions) &&
            Array.isArray(event.missing_information))
    )
        return event;
    throw new Error("查询响应无效，请刷新历史记录。");
}
