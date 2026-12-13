import { afterEach, expect, it, vi } from "vitest";
import { streamQuery } from "./agentApi";
import { requestWithSession } from "./authApi";

vi.mock("./authApi", () => ({ requestWithSession: vi.fn() }));
const request = vi.mocked(requestWithSession);
afterEach(() => {
    vi.useRealTimers();
    vi.resetAllMocks();
});

function respond(text: string) {
    request.mockResolvedValue(
        new Response(
            new ReadableStream({
                start(controller) {
                    for (const byte of new TextEncoder().encode(text))
                        controller.enqueue(Uint8Array.of(byte));
                    controller.close();
                },
            }),
        ),
    );
}

const progress = { type: "progress", step: "查询", status: "running" };
const assessment = {
    type: "assessment",
    history_id: "1",
    message: "日期",
    questions: [],
    missing_information: [],
};

it.each([
    { type: "result", data: [] },
    { type: "result", data: [{ n: 1 }] },
    { ...assessment, status: "clarify" },
    { ...assessment, status: "unsupported" },
    { type: "error", code: "query_timeout", message: "查询超时" },
])("preserves the first terminal event $type", async (event) => {
    const onEvent = vi.fn();
    const controller = new AbortController();
    onEvent.mockImplementationOnce(() => {}).mockImplementationOnce(() => controller.abort());
    respond(
        "data: " +
            JSON.stringify(progress) +
            "\r\n\r\ndata: " +
            JSON.stringify(event) +
            "\n\ndata: invalid\n\n",
    );
    await streamQuery("问", { onEvent, signal: controller.signal });
    expect(onEvent.mock.calls).toEqual([[progress], [event]]);
});

it("accepts an unterminated final frame", async () => {
    respond('data: {"type":"result","data":[]}');
    const onEvent = vi.fn();
    await streamQuery("问", { onEvent });
    expect(onEvent).toHaveBeenCalledWith({ type: "result", data: [] });
});

it.each(["", "data: " + JSON.stringify(progress) + "\n\n", "data: {", 'data: {"type":"result"}'])(
    "rejects missing or malformed terminal frames %s",
    async (text) => {
        respond(text);
        await expect(streamQuery("问", { onEvent: vi.fn() })).rejects.toThrow(/中断|响应/);
    },
);

it("reports a lost connection", async () => {
    request.mockRejectedValue(new TypeError("Failed to fetch"));
    await expect(streamQuery("问", { onEvent: vi.fn() })).rejects.toThrow("网络连接异常");
});

it.each([true, false])("distinguishes manual stop from timeout (manual=%s)", async (manual) => {
    vi.useFakeTimers();
    request.mockImplementation(
        (_url, options) =>
            new Promise((_resolve, reject) => {
                options?.signal?.addEventListener("abort", () => reject(new DOMException("", "AbortError")));
            }),
    );
    const controller = new AbortController();
    const pending = streamQuery("问", { signal: controller.signal, onEvent: vi.fn() });
    if (manual) controller.abort();
    else vi.advanceTimersByTime(135_000);
    await expect(pending).rejects.toMatchObject({ name: manual ? "AbortError" : "TimeoutError" });
    expect(vi.getTimerCount()).toBe(0);
});
