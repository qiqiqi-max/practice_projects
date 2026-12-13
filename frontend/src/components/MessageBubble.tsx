/**
 * 聊天消息组件 (B2B BI 风格)
 * 工业结构化卡片、指令摘要、节点追踪与多维报表面板
 */
import { Check, Copy } from "lucide-react";
import { useCopy } from "../lib/browser";
import { cn, formatTime } from "../lib/format";
import { ResultActions, type ResultActionsProps } from "./ResultActions";
import { ResultPanel } from "./ResultPanel";
import { SqlBlock } from "./SqlBlock";
import { StepRail } from "./StepRail";
import { AssessmentReply } from "./AssessmentReply";

export function MessageBubble(props: ResultActionsProps) {
  const {message} = props;
  const { copied, copy } = useCopy();
  const copyPrompt = () => void copy(message.content);

  if (message.role === "user") {
    return (
      <article className="query-prompt">
        <span className="query-prompt-label">问题</span>
        <p className="min-w-0 whitespace-pre-wrap break-words">{message.content}</p>
        <button type="button" onClick={copyPrompt} className="query-copy" aria-label={copied ? "已复制问题" : "复制问题"}>
          {copied ? <Check aria-hidden="true" className="h-4 w-4 text-emerald-700" /> : <Copy aria-hidden="true" className="h-4 w-4" />}
        </button>
      </article>
    );
  }

  const failedWithSql =
    message.status === "error" && message.sql && message.result === undefined;

  return (
    <article className="query-answer">
      <header className="answer-heading">
        <h2>{message.response ? "查询回复" : "查询结果"}</h2>
        <time>{formatTime(message.createdAt)}</time>
      </header>

      {/* 结果摘要 */}
      {message.response ? <AssessmentReply response={message.response} /> : <div
        className={cn(
          "mt-2.5 text-sm leading-relaxed",
          message.status === "stopped" ? "text-slate-600 italic" : "text-slate-800",
        )}
      >
        <p className="whitespace-pre-wrap break-words">{message.content}</p>
      </div>}

      {/* 错误提示 */}
      {message.error && (
        <div className="mt-2.5 rounded border border-rose-200 bg-rose-50 p-2.5 font-sans text-sm text-rose-700">
          <span className="font-bold">查询失败：</span>
          <span>{message.error}</span>
        </div>
      )}

      {/* 执行轨迹时间线 */}
      <StepRail
        steps={message.steps}
        status={message.status}
        startedAt={message.createdAt}
        finishedAt={message.finishedAt}
      />

      {/* 查询结果报表面板 */}
      {message.result !== undefined && (
        <ResultPanel
          data={message.result}
          protectedExport={props.enterprise}
          historyId={message.historyId}
          resultContext={message.resultContext}
          truncated={message.truncated}
          sql={message.sql}
          query={message.query}
        />
      )}

      {message.status==="done" && <ResultActions {...props}/>}
      {/* 失败时查看生成的 SQL */}
      {failedWithSql && (
        <details className="mt-2.5 rounded border border-slate-200 bg-slate-50">
          <summary className="cursor-pointer px-3 py-1.5 font-sans text-sm text-slate-600 hover:bg-slate-100">
            查看异常时生成的 SQL
          </summary>
          <SqlBlock sql={message.sql} />
        </details>
      )}
    </article>
  );
}
