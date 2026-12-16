/**
 * 前端应用主组件
 * 负责会话状态、SSE 消费和两栏工作台布局（左侧记录栏 + 右侧对话区，窄屏下记录栏为抽屉）
 */
import { Database, LayoutDashboard, Menu, SquarePen } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { Composer } from "./components/Composer";
import { EmptyState } from "./components/EmptyState";
import { MessageBubble } from "./components/MessageBubble";
import { Sidebar } from "./components/Sidebar";
import { Dashboard } from "./components/Dashboard";
import { fetchSources, deleteQueryHistory, fetchQueryHistory, fetchQueryHistoryDetail, streamQuery } from "./lib/agentApi";
import { cn, countResultRows, isTruncatedSummary, summarizeResult } from "./lib/format";
import type {
  AgentEvent,
  ChatMessage,
  QueryHistorySummary,
  QueryResponse,
  RunSummary,
  StepState,
} from "./types/agent";

const pilotExamples = [
  "统计 2025 年第一季度各大区的 GMV 和订单数",
  "按大区统计 2025 年 3 月的 GMV",
  "查询 2025 年各大区的订单数",
];

const API_BASE_URL = import.meta.env.VITE_API_BASE_URL || "Vite /api proxy";
const RUNS_STORAGE_KEY = "smart-data-querying-agent.recent-runs";
const MAX_RECENT_RUNS = 6;

function makeId() {
  return crypto.randomUUID?.() ?? `${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

function loadRecentRuns(): RunSummary[] {
  if (typeof window === "undefined") return [];

  try {
    const raw = window.localStorage.getItem(RUNS_STORAGE_KEY);
    if (!raw) return [];

    const parsed = JSON.parse(raw) as RunSummary[];
    if (!Array.isArray(parsed)) return [];

    return parsed.slice(0, MAX_RECENT_RUNS).map(({ result, sql, ...summary }) => summary);
  } catch {
    return [];
  }
}

function historyToRun(history: QueryHistorySummary): RunSummary {
  return {
    id: history.id,
    query: history.query,
    status: history.status,
    summary: history.summary ?? "",
    createdAt: new Date(history.created_at).getTime(),
    updatedAt: new Date(history.updated_at).getTime(),
    rows: history.row_count,
    error: history.error ?? undefined,
  };
}

function upsertRun(
  runs: RunSummary[],
  runId: string,
  patch: Partial<Omit<RunSummary, "id" | "createdAt">>,
) {
  const now = Date.now();
  const current = runs.find((run) => run.id === runId);

  const nextRun: RunSummary = current
    ? { ...current, ...patch, updatedAt: now }
    : {
        id: runId,
        query: patch.query ?? "",
        status: patch.status ?? "running",
        summary: patch.summary ?? "",
        createdAt: patch.updatedAt ?? now,
        updatedAt: now,
        rows: patch.rows,
        error: patch.error,
        result: patch.result,
        resultContext: patch.resultContext,
        sql: patch.sql,
      };

  return [nextRun, ...runs.filter((run) => run.id !== runId)].slice(0, MAX_RECENT_RUNS);
}

// 同一步骤的 running 和 success 事件合并成一条，保留第一次出现的时间用于计算耗时
function upsertStep(steps: StepState[] = [], event: Extract<AgentEvent, { type: "progress" }>) {
  const now = Date.now();
  const previous = steps.find((item) => item.step === event.step);
  return [
    ...steps.filter((item) => item.step !== event.step),
    { step: event.step, status: event.status, startedAt: previous?.startedAt ?? now, updatedAt: now },
  ];
}

export default function App({ enterprise = false, allowAdmin = true }: { enterprise?: boolean; allowAdmin?: boolean }) {
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [draft, setDraft] = useState("");
  const [activeController, setActiveController] = useState<AbortController | null>(null);
  const [pendingParentHistoryId, setPendingParentHistoryId] = useState<string | null>(null);
  const [recentRuns, setRecentRuns] = useState<RunSummary[]>(() => enterprise ? [] : loadRecentRuns());
  // 当前打开的历史记录，用于在侧边栏高亮
  const [activeRunId, setActiveRunId] = useState<string | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [historyStatus, setHistoryStatus] = useState<"loading" | "ready" | "error">("loading");
  const [loadingHistoryId, setLoadingHistoryId] = useState<string | null>(null);
  const [historyError, setHistoryError] = useState<{ run: RunSummary; message: string } | null>(null);
  const historyListController = useRef<AbortController | null>(null);
  const historyController = useRef<AbortController | null>(null);
  const historyLoadId = useRef<string | null>(null);
  const historyRefreshId = useRef(0);
  const drawerButtonRef = useRef<HTMLButtonElement>(null);
  const drawerRef = useRef<HTMLDivElement | null>(null);
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const revealedAnswerRef = useRef<string | null>(null);
  const inputRef = useRef<HTMLTextAreaElement | null>(null);

  const [source, setSource] = useState("default");
  const [sources, setSources] = useState(["default"]);
  const [analysis, setAnalysis] = useState<{id:string; question:string} | null>(null);
  const [dashboard, setDashboard] = useState(false);
  const [pins, setPins] = useState<string[]>(() => {
    if (enterprise) return [];
    try {
      const saved = JSON.parse(localStorage.getItem("sdqa.pins") || "[]");
      return Array.isArray(saved) ? saved.filter(id => typeof id === "string").slice(0, 12) : [];
    } catch { return []; }
  });
  useEffect(() => {
    if (enterprise) return;
    void fetchSources().then(setSources).catch(() => setSources(["default"]));
  }, [enterprise]);
  useEffect(() => {
    if (!enterprise) {
      try { localStorage.setItem("sdqa.pins",JSON.stringify(pins)); } catch { /* session only */ }
    }
  }, [pins, enterprise]);
  const togglePin = (id: string) => setPins(current => current.includes(id) ? current.filter(key => key !== id) : [...current, id].slice(-12));
  const isStreaming = Boolean(activeController);

  useEffect(() => () => activeController?.abort(), [activeController]);
  const canSubmit = draft.trim().length > 0 && !isStreaming;

  useEffect(() => {
    if (enterprise) return;
    try {
      const summaries = recentRuns.map(({ result, resultContext, sql, ...summary }) => summary);
      window.localStorage.setItem(RUNS_STORAGE_KEY, JSON.stringify(summaries));
    } catch {
      // 本地历史只是增强体验，写入失败不影响主流程
    }
  }, [enterprise, recentRuns]);

  const cancelHistoryList = () => {
    historyListController.current?.abort();
    historyListController.current = null;
    setHistoryStatus("ready");
  };

  const refreshHistory = async () => {
    const refreshId = ++historyRefreshId.current;
    historyListController.current?.abort();
    const controller = new AbortController();
    historyListController.current = controller;
    setHistoryStatus("loading");
    try {
      const histories = await fetchQueryHistory(MAX_RECENT_RUNS, controller.signal);
      if (controller.signal.aborted || refreshId !== historyRefreshId.current) return;
      setRecentRuns(histories.map(historyToRun));
      setHistoryStatus("ready");
    } catch {
      if (controller.signal.aborted || refreshId !== historyRefreshId.current) return;
      setHistoryStatus("error");
      // 后端历史不可用时保留本地记录，不打断当前问数流程
    } finally {
      if (historyListController.current === controller) historyListController.current = null;
    }
  };

  useEffect(() => {
    void refreshHistory();
    return () => {
      historyListController.current?.abort();
      historyController.current?.abort();
      historyRefreshId.current++;
    };
  }, []);

  const cancelHistoryLoad = () => {
    historyController.current?.abort();
    historyController.current = null;
    historyLoadId.current = null;
    setLoadingHistoryId(null);
    setHistoryError(null);
  };

  useEffect(() => {
    const scroller = scrollRef.current;
    if (!scroller) return;
    const latest = messages.at(-1);
    if (!latest) {
      revealedAnswerRef.current = null;
      scroller.scrollTop = 0;
      return;
    }
    const behavior = window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth";
    if (latest.result === undefined) {
      scroller.scrollTo({ top: scroller.scrollHeight, behavior });
      return;
    }
    if (revealedAnswerRef.current === latest.id) return;
    revealedAnswerRef.current = latest.id;
    const answer = scroller.querySelector<HTMLElement>(".query-answer:last-of-type");
    if (answer) {
      const start = answer.previousElementSibling?.matches(".query-prompt") ? answer.previousElementSibling : answer;
      scroller.scrollTo({
        top: scroller.scrollTop + start.getBoundingClientRect().top - scroller.getBoundingClientRect().top - 12,
        behavior,
      });
    }
  }, [messages]);

  useEffect(() => {
    if (!drawerOpen) return;
    const trigger = drawerButtonRef.current;
    drawerRef.current?.querySelector<HTMLButtonElement>("button")?.focus();
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") setDrawerOpen(false);
      if (event.key === "Tab") {
        const buttons = drawerRef.current?.querySelectorAll<HTMLElement>("button:not(:disabled), a[href]");
        if (!buttons?.length) return;
        const first = buttons[0];
        const last = buttons[buttons.length - 1];
        if (event.shiftKey && document.activeElement === first) {
          event.preventDefault();
          last.focus();
        } else if (!event.shiftKey && document.activeElement === last) {
          event.preventDefault();
          first.focus();
        }
      }
    };
    const desktop = window.matchMedia("(min-width: 1024px)");
    const closeOnDesktop = () => { if (desktop.matches) setDrawerOpen(false); };
    desktop.addEventListener("change", closeOnDesktop);
    window.addEventListener("keydown", onKeyDown);
    return () => {
      desktop.removeEventListener("change", closeOnDesktop);
      window.removeEventListener("keydown", onKeyDown);
      requestAnimationFrame(() => trigger?.focus());
    };
  }, [drawerOpen]);

  const startQuery = async (rawQuery = draft) => {
    const query = rawQuery.trim();
    if (!query || isStreaming) return;
    cancelHistoryLoad();
    cancelHistoryList();

    const startedAt = Date.now();
    const parentHistoryId = pendingParentHistoryId ?? undefined;
    const analysisHistoryId = parentHistoryId ? undefined : analysis?.id;
    setAnalysis(null);
    setPendingParentHistoryId(null);
    const runId = makeId();
    const assistantId = makeId();

    const controller = new AbortController();
    setActiveController(controller);
    setActiveRunId(null);
    setDraft("");
    setMessages((current) => [
      ...current,
      { id: makeId(), role: "user", content: query, createdAt: startedAt },
      {
        id: assistantId,
        role: "assistant",
        content: "正在理解问题…",
        createdAt: startedAt,
        status: "streaming",
        steps: [],
        query,
      },
    ]);
    setRecentRuns((current) =>
      upsertRun(current, runId, { query, status: "running", summary: "连接中...", updatedAt: startedAt }),
    );
    // 本地乐观记录必须先于任何尚未返回的刷新响应落地。
    historyRefreshId.current++;

    const patchRun = (patch: Partial<Omit<RunSummary, "id" | "createdAt">>) => {
      setRecentRuns((current) => upsertRun(current, runId, patch));
    };
    const patchAssistant = (patch: (message: ChatMessage) => Partial<ChatMessage>) => {
      setMessages((current) =>
        current.map((message) => (message.id === assistantId ? { ...message, ...patch(message) } : message)),
      );
    };

    const onEvent = (event: AgentEvent) => {
      if (event.type === "assessment") {
        setPendingParentHistoryId(event.status === "clarify" ? event.history_id : null);
        setActiveRunId(event.history_id);
        patchAssistant(() => ({ status: event.status, content: event.message, response: event, error: undefined, result: undefined, sql: undefined, finishedAt: Date.now() }));
        patchRun({ status: event.status, summary: event.message, rows: 0, error: undefined, result: undefined, sql: undefined });
        return;
      }
      if (event.type === "progress") {
        patchAssistant((message) => ({ steps: upsertStep(message.steps, event) }));
        patchRun({ status: event.status === "error" ? "error" : "running", summary: `执行：${event.step}` });
        return;
      }

      if (event.type === "result") {
        setPendingParentHistoryId(null);
        if (event.history_id) setActiveRunId(event.history_id);
        const summary = summarizeResult(event.data, event.truncated);
        patchAssistant(() => ({
          status: "done",
          content: summary,
          historyId: event.history_id,
          result: event.data,
          resultContext: event.result_context,
          truncated: event.truncated,
          sql: event.sql,
          finishedAt: Date.now(),
        }));
        patchRun({ status: "done", summary, rows: countResultRows(event.data), result: event.data, sql: event.sql, resultContext: event.result_context });
        return;
      }

      setPendingParentHistoryId(null);
      patchAssistant(() => ({
        status: "error",
        response: undefined,
        content: "这次查询没有成功。",
        error: event.message,
        sql: event.sql ?? undefined,
        finishedAt: Date.now(),
      }));
      patchRun({ status: "error", summary: event.message, error: event.message });
    };

    try {
      await streamQuery(query, { signal: controller.signal, onEvent, parentHistoryId, analysisHistoryId, source });
      await refreshHistory();
    } catch (error) {
      setPendingParentHistoryId(null);
      const isAbort = controller.signal.aborted && error === controller.signal.reason;
      const message = error instanceof Error ? error.message : String(error);

      patchAssistant(() => ({
        status: isAbort ? "stopped" : "error",
        response: undefined,
        content: isAbort ? "已停止本次查询。" : "本次查询未能完成。",
        error: isAbort ? undefined : message,
        finishedAt: Date.now(),
      }));
      // 与后端 mark_interrupted 写入的 stopped 状态保持一致，刷新历史后不会跳变
      patchRun(
        isAbort
          ? { status: "stopped", summary: "已停止本次查询。" }
          : { status: "error", summary: message, error: message },
      );
      await refreshHistory();
    } finally {
      setActiveController(null);
    }
  };

  const stopQuery = () => {
    activeController?.abort();
  };

  const newChat = () => {
    if (isStreaming) return;
    cancelHistoryLoad();
    setAnalysis(null);
    setMessages([]);
    setPendingParentHistoryId(null);
    setDraft("");
    setActiveRunId(null);
    setDrawerOpen(false);
  };

  // 示例只填入输入框，用户可以先修改再发送
  const fillExample = (example: string) => {
    setDraft(example);
    inputRef.current?.focus();
  };

  const showHistory = (run: RunSummary, response?: QueryResponse | null) => {

    setAnalysis(null);
    setSource(run.resultContext?.source || "default");
    setPendingParentHistoryId(run.status === "clarify" && response?.status === "clarify" ? run.id : null);
    setDraft("");
    setActiveRunId(run.id);
    setDrawerOpen(false);
    setMessages([
      { id: makeId(), role: "user", content: run.query, createdAt: run.createdAt },
      {
        id: makeId(),
        role: "assistant",
        content: run.summary || (run.status === "error" ? "这次查询没有成功。" : "历史记录已打开。"),
        createdAt: run.updatedAt,
        status: run.status === "running" ? "streaming" : run.status,
        historyId: run.id,
        result: run.result ?? undefined,
        resultContext: run.resultContext,
        truncated: isTruncatedSummary(run.summary),
        sql: run.sql,
        query: run.query,
        error: run.error,
        response: response ?? undefined,
      },
    ]);
  };

  const openHistory = async (run: RunSummary) => {
    if (isStreaming) return;
    cancelHistoryLoad();
    setPendingParentHistoryId(null);
    setDrawerOpen(false);
    // 当前会话的结果可直接打开；服务器历史每次打开都请求最新详情。
    if (run.result !== undefined) {
      showHistory(run);
      return;
    }
    const controller = new AbortController();
    historyController.current = controller;
    historyLoadId.current = run.id;
    setLoadingHistoryId(run.id);
    try {
      const history = await fetchQueryHistoryDetail(run.id, controller.signal);
      if (controller.signal.aborted || historyController.current !== controller) return;
      showHistory({
        ...historyToRun(history),
        result: history.result,
        resultContext: history.result_context ?? undefined,
        sql: history.sql ?? undefined,
      }, history.response);
    } catch (error) {
      if (controller.signal.aborted || historyController.current !== controller) return;
      setHistoryError({ run, message: error instanceof Error ? error.message : "历史详情加载失败，请重试。" });
    } finally {
      if (historyController.current === controller) {
        historyController.current = null;
        historyLoadId.current = null;
        setLoadingHistoryId(null);
      }
    }
  };

  const deleteRun = async (run: RunSummary) => {
    if (run.status === "running") return;
    if (!window.confirm("删除这条查询记录？")) return;
    try {
      await deleteQueryHistory(run.id);
      setPins(current => current.filter(id => id !== run.id));
      if (analysis?.id === run.id) setAnalysis(null);
      setPendingParentHistoryId(current => current === run.id ? null : current);
      if (historyLoadId.current === run.id) cancelHistoryLoad();
      setHistoryError((current) => current?.run.id === run.id ? null : current);
      setRecentRuns((current) => current.filter((item) => item.id !== run.id));
      setActiveRunId((current) => current === run.id ? null : current);
      cancelHistoryList();
    } catch (error) {
      window.alert(error instanceof Error ? error.message : "删除失败，请稍后重试。");
    }
  };

  const sidebarProps = {
    apiBaseUrl: API_BASE_URL,
    allowAdmin,
    historyStatus,
    loadingHistoryId,
    isStreaming,
    recentRuns,
    activeRunId,
    onNewChat: newChat,
    onOpenRun: openHistory,
    onDeleteRun: deleteRun,
  };

  return (
    <div className={cn("workbench flex overflow-hidden", enterprise ? "h-full" : "h-dvh")}>
      {/* 桌面端侧边栏 */}
      <aside className="hidden w-[248px] shrink-0 flex-col lg:flex">
        <Sidebar {...sidebarProps} />
      </aside>

      {/* 移动端侧边栏抽屉 */}
      {drawerOpen && (
        <div
          className="fixed inset-0 z-40 bg-black/20 lg:hidden"
          onClick={() => setDrawerOpen(false)}
          role="presentation"
        />
      )}
      {drawerOpen && (
        <div ref={drawerRef} role="dialog" aria-modal="true" aria-label="查询历史"
          className="fixed left-0 top-0 z-50 h-dvh w-80 max-w-[90vw] bg-white lg:hidden">
          <Sidebar {...sidebarProps} onClose={() => setDrawerOpen(false)} />
        </div>
      )}

      {/* 主工作区 */}
      <main inert={drawerOpen} className="workbench-main flex min-w-0 flex-1 flex-col">
        {/* 顶部专业 BI 控制台 Bar */}
        <header className="workbench-toolbar flex shrink-0 items-center justify-between gap-2 px-4 sm:gap-4 sm:px-8">
          <div className="flex min-w-0 items-center gap-2">
            <button
              type="button"
              ref={drawerButtonRef}
              aria-haspopup="dialog"
              aria-expanded={drawerOpen}
              onClick={() => setDrawerOpen(true)}
              disabled={isStreaming}
              className="toolbar-control grid h-11 w-11 shrink-0 place-items-center lg:hidden disabled:cursor-not-allowed disabled:opacity-50"
              aria-label="打开侧边栏"
            >
              <Menu className="h-5 w-5" aria-hidden="true" />
            </button>

            <div className="flex min-w-0 items-center gap-2">
              <h1 className="whitespace-nowrap text-xl font-bold sm:text-2xl">数据查询</h1>
            </div>

          </div>

          <div className="flex shrink-0 items-center gap-2">
            <div className="hidden items-center gap-2 px-2 text-sm font-medium text-slate-700 md:flex" role="status">
              <span className={cn(
                "inline-block h-2 w-2 rounded-full",
                isStreaming ? "bg-amber-500" : "bg-emerald-500"
              )} />
              <span>{isStreaming ? "执行中" : "就绪"}</span>
            </div>

            <button type="button" className="toolbar-control dashboard-button" onClick={() => setDashboard(true)} aria-haspopup="dialog">
              <LayoutDashboard size={17} aria-hidden="true" />
              看板 <span>{pins.length}</span>
            </button>
            {messages.length > 0 && (
              <>
                <span className="hidden h-4 w-px bg-slate-200 sm:block" />
                <button
                  type="button"
                  onClick={newChat}
                  disabled={isStreaming}
                  aria-label="重置画布"
                  className="toolbar-control inline-flex min-w-11 items-center justify-center gap-2 px-2.5 font-medium disabled:cursor-not-allowed disabled:opacity-50"
                >
                  <SquarePen className="h-4 w-4" aria-hidden="true" />
                  <span className="hidden sm:inline">新建查询</span>
                </button>
              </>
            )}
          </div>
        </header>

        {dashboard && <Dashboard enterprise={enterprise} ids={pins} remove={togglePin} close={()=>setDashboard(false)} />}
        {loadingHistoryId && <div role="status" className="border-b border-slate-200 bg-white px-4 py-3 text-sm text-slate-700">正在加载历史结果…</div>}
        {historyError && (
          <div role="alert" className="flex items-center justify-between gap-3 border-b border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-800">
            <span>{historyError.message}</span>
            <button type="button" className="min-h-11 shrink-0 rounded-lg border border-amber-300 px-3 py-2" onClick={() => void openHistory(historyError.run)}>重试加载</button>
          </div>
        )}

        {/* 查询结果与历史上下文 */}
        <div className="workbench-scroll min-h-0 flex-1 overflow-y-auto" ref={scrollRef}>
          {messages.length === 0 ? (
            <EmptyState examples={enterprise ? pilotExamples : undefined} onUseExample={fillExample} />
          ) : (
            <div className="workbench-frame mx-auto w-full px-3 py-2 sm:px-6 sm:py-3">
              <div className="query-thread">
                {messages.map((message) => (
                  <MessageBubble key={message.id} enterprise={enterprise} message={message} pinned={pins.includes(message.historyId || "")} togglePin={togglePin}
                    onFollow={!isStreaming && !pendingParentHistoryId && message.historyId && message.resultContext?.source ? suggestion => {
                      setSource(message.resultContext!.source!);
                      setAnalysis({id:message.historyId!,question:message.query || message.content});
                      setDraft(suggestion);
                      inputRef.current?.focus();
                    } : undefined} />
                ))}
              </div>
            </div>
          )}
        </div>

        <div className={cn("query-command shrink-0", !messages.length && "is-start")}>
          <div className="workbench-frame mx-auto px-4 sm:px-8">
            {analysis && <div className="mb-2 flex items-center gap-2 text-sm text-brand-700"><span className="truncate">继续分析 · {enterprise ? "输入新的年份、季度或月份" : analysis.question}</span><button className="shrink-0 underline" onClick={()=>setAnalysis(null)}>取消关联</button></div>}
            <Composer
              sourceControl={
                <div className="source-picker">
                  <Database size={16} aria-hidden="true" />
                  {sources.length > 1 ? (
                    <select aria-label="数据源" disabled={isStreaming} value={source}
                      onChange={event => { newChat(); setSource(event.target.value); }}>
                      {sources.map(name => <option key={name} value={name}>{name === "default" ? "默认数仓" : name}</option>)}
                    </select>
                  ) : <span>{source === "default" ? "默认数仓" : source}</span>}
                </div>
              }
              value={draft}
              onChange={setDraft}
              onSubmit={startQuery}
              disabled={!canSubmit}
              isStreaming={isStreaming}
              inputRef={inputRef}
              onStop={stopQuery}
              isClarifying={Boolean(pendingParentHistoryId)}
              choices={pendingParentHistoryId ? messages.at(-1)?.response?.choices : undefined}
            />
          </div>
        </div>
      </main>
    </div>
  );
}
