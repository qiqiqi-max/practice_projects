/**
 * 聊天输入区组件 (B2B BI 数据控制台风格)
 * 工业质感输入框、SQL 提示条与执行按键
 */
import { Square } from "lucide-react";
import { useLayoutEffect, type FormEvent, type KeyboardEvent, type RefObject } from "react";
import { cn } from "../lib/format";

type ComposerProps = {
  value: string;
  disabled: boolean;
  isStreaming: boolean;
  inputRef: RefObject<HTMLTextAreaElement | null>;
  onChange: (value: string) => void;
  onSubmit: () => void;
  onStop: () => void;
  isClarifying?: boolean;
};

export function Composer({
  value,
  disabled,
  isStreaming,
  inputRef,
  onChange,
  onSubmit,
  onStop,
  isClarifying = false,
}: ComposerProps) {
  useLayoutEffect(() => {
    const textarea = inputRef.current;
    if (!textarea) return;
    textarea.style.height = "auto";
    textarea.style.height = `${Math.min(textarea.scrollHeight + 2, 128)}px`;
  }, [value, inputRef]);

  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (!disabled) onSubmit();
  };

  const onKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
      event.preventDefault();
      if (!disabled) onSubmit();
    }
  };

  return (
    <form onSubmit={submit} className="query-composer relative">
      <label htmlFor="query-input" className="composer-label">{isClarifying ? "补充查询条件" : "查询问题"}</label>
      {isClarifying && <p className="mb-2 text-sm text-slate-600">这条补充会接着上一条问题分析。要提新问题，请新建分析。</p>}
      <div className="composer-row">
        <textarea
          id="query-input"
          ref={inputRef}
          value={value}
          onChange={(event) => onChange(event.target.value)}
          onKeyDown={onKeyDown}
          rows={1}
          maxLength={500}
          aria-describedby="query-input-hint"
          placeholder={isClarifying ? "补充上方问题，例如：本月销售额，按地区汇总" : "例如：2025 年 3 月各品牌销量"}
          className="composer-input"
        />

        <div className="composer-controls">
          <div id="query-input-hint" className="sr-only">
            <kbd className="shortcut-key">Enter</kbd>
            <span className="hidden sm:inline">发送</span>
            <span className="hidden md:inline">· Shift + Enter 换行</span>
          </div>

          <button
            type={isStreaming ? "button" : "submit"}
            onClick={isStreaming ? onStop : undefined}
            disabled={!isStreaming && disabled}
            className={cn(
              "query-submit",
              isStreaming
                ? "bg-rose-600 hover:bg-rose-700"
                : "bg-brand-600 hover:bg-brand-700",
            )}
          >
            {isStreaming ? (
              <>
                <Square className="h-3.5 w-3.5 fill-current" aria-hidden="true" />
                <span>停止查询</span>
              </>
            ) : (
              <>
                <span>{isClarifying ? "提交补充" : "查询"}</span>
              </>
            )}
          </button>
        </div>
      </div>
    </form>
  );
}
