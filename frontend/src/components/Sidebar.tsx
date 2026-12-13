import {
  Activity,
  CheckCircle2,
  Database,
  LoaderCircle,
  Plus,
  Settings,
  ChartNoAxesColumnIncreasing,
  History,
  Trash2,
  X,
  XCircle,
} from "lucide-react";
import { cn, formatTime } from "../lib/format";
import type { RunStatus, RunSummary } from "../types/agent";

type SidebarProps = {
  apiBaseUrl: string;
  allowAdmin: boolean;
  historyStatus: "loading" | "ready" | "error";
  loadingHistoryId: string | null;
  isStreaming: boolean;
  recentRuns: RunSummary[];
  activeRunId: string | null;
  onNewChat: () => void;
  onOpenRun: (run: RunSummary) => void;
  onDeleteRun: (run: RunSummary) => void;
  onClose?: () => void;
};

const STATUS_MAP: Record<
  RunStatus,
  { label: string; icon: typeof CheckCircle2 }
> = {
  running: {
    label: "查询中",
    icon: LoaderCircle,
  },
  done: {
    label: "已完成",
    icon: CheckCircle2,
  },
  error: {
    label: "失败",
    icon: XCircle,
  },
  stopped: {
    label: "已停止",
    icon: Activity,
  },
  clarify: {
    label: "待补充",
    icon: Activity,
  },
  unsupported: {
    label: "数据不足",
    icon: Database,
  },
};

export function Sidebar({
  apiBaseUrl,
  allowAdmin,
  historyStatus,
  loadingHistoryId,
  isStreaming,
  recentRuns,
  activeRunId,
  onNewChat,
  onOpenRun,
  onDeleteRun,
  onClose,
}: SidebarProps) {

  return (
    <div className="workbench-sidebar flex h-full min-h-0 flex-col">
      <div className="sidebar-title">
        <ChartNoAxesColumnIncreasing className="app-symbol" strokeWidth={3} aria-hidden="true" />
        <span>电商问数</span>
        {onClose && (
          <button
            type="button"
            onClick={onClose}
            className="grid h-11 w-11 place-items-center rounded-lg text-slate-600 hover:bg-slate-200/60 hover:text-slate-700"
            aria-label="关闭侧边栏"
          >
            <X className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
        )}
      </div>

      {/* 新建问数会话按钮 */}
      <div className="px-4 pb-6 pt-2">
        <button
          type="button"
          onClick={onNewChat}
          disabled={isStreaming}
          className="sidebar-new"
        >
          <Plus className="h-5 w-5" aria-hidden="true" />
          <span>新建查询</span>
        </button>
      </div>

      <div className="sidebar-section-title">查询历史</div>
      <div className="min-h-0 flex-1 overflow-y-auto px-2 pb-2">
        {recentRuns.length === 0 ? (
          <p className="sidebar-empty"><History size={24} aria-hidden="true" />暂无查询记录</p>
        ) : (
          <div className="space-y-1">
            {recentRuns.map((run) => {
              const statusCfg = STATUS_MAP[run.status];
              const isActive = run.id === activeRunId;

              return (
                <div key={run.id} className="group relative">
                  <button
                    type="button"
                    onClick={() => onOpenRun(run)}
                    disabled={isStreaming}
                    aria-busy={loadingHistoryId === run.id}
                    aria-current={isActive ? "true" : undefined}
                    className={cn("history-row", isActive && "is-active")}
                  >
                    <span className="block truncate font-medium" title={run.query}>{run.query}</span>
                    <span className="mt-0.5 flex items-center gap-1.5 text-xs text-slate-600">
                      <statusCfg.icon className="h-3 w-3 shrink-0" aria-hidden="true" />
                      <span>{loadingHistoryId === run.id ? "加载中" : statusCfg.label}</span>
                      <span aria-hidden="true">·</span>
                      <time>{formatTime(run.createdAt)}</time>
                    </span>
                  </button>

                  <button
                    type="button"
                    disabled={run.status === "running"}
                    onClick={() => onDeleteRun(run)}
                    className="history-delete"
                    title="移除记录"
                    aria-label={`删除 ${run.query}`}
                  >
                    <Trash2 className="h-4 w-4" aria-hidden="true" />
                  </button>
                </div>
              );
            })}
          </div>
        )}
      </div>

      <footer className="sidebar-footer">
        {allowAdmin && <a href="#/admin" aria-disabled={isStreaming} onClick={event => { if (isStreaming) event.preventDefault(); }} className="sidebar-new">
          <Settings size={18} aria-hidden="true" /> 后台管理
        </a>}
        <p role="status" title={apiBaseUrl} className={cn("sidebar-sync", historyStatus === "error" && "text-amber-800")}>
          {historyStatus === "ready" && <CheckCircle2 size={16} aria-hidden="true" />}
          {historyStatus === "loading" ? "正在同步历史" : historyStatus === "ready" ? "历史已同步" : "历史未同步，正在显示本地记录"}
        </p>
      </footer>
    </div>
  );
}
