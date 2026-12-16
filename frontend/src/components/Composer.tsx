import { ArrowUp, Sparkles, Square } from "lucide-react";
import { useLayoutEffect, type FormEvent, type KeyboardEvent, type ReactNode, type RefObject } from "react";
import { cn } from "../lib/format";

type ComposerProps = {
  sourceControl: ReactNode;
  value: string;
  disabled: boolean;
  isStreaming: boolean;
  inputRef: RefObject<HTMLTextAreaElement | null>;
  onChange: (value: string) => void;
  onSubmit: () => void;
  onStop: () => void;
  isClarifying?: boolean;
  choices?: Record<string, string[]>;
};

export function Composer({
  sourceControl,
  value,
  disabled,
  isStreaming,
  inputRef,
  onChange,
  onSubmit,
  onStop,
  isClarifying = false,
  choices,
}: ComposerProps) {
  useLayoutEffect(() => {
    const textarea = inputRef.current;
    if (!textarea) return;
    textarea.style.height = "auto";
    if (!value) return;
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
      <label htmlFor="query-input" className={isClarifying ? "composer-label" : "sr-only"}>{isClarifying ? "补充查询条件" : "查询问题"}</label>
      {isClarifying && <p className="mb-2 text-sm text-slate-600">这条补充会接着上一条问题分析。要提新问题，请新建分析。</p>}
      {isClarifying && choices && (
        <div className="mb-3 flex flex-col gap-1.5">
          {Object.entries(choices).map(([label, options]) => (
            <div key={label} role="group" aria-label={label} className="flex flex-wrap items-center gap-1.5">
              <span className="mr-1 text-xs font-medium text-slate-600">{label}</span>
              {options.map(option => {
                const parts = value.split("，").filter(Boolean);
                const selected = parts.includes(option);
                const next = parts.filter(part => !options.includes(part));
                if (!selected) next.push(option);
                const draft = next.join("，");
                return (
                  <button key={option} type="button" aria-pressed={selected} disabled={draft.length > 500}
                    className={cn("min-h-8 rounded-full border px-3 text-sm transition-colors focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-brand-600 disabled:opacity-50",
                      selected ? "border-brand-600 bg-brand-600 text-white" : "border-slate-200 bg-white text-slate-700 hover:bg-slate-50")}
                    onClick={() => { onChange(draft); inputRef.current?.focus(); }}>
                    {option}
                  </button>
                );
              })}
            </div>
          ))}
        </div>
      )}
      <div className="composer-row">
        <Sparkles className="composer-icon" size={21} aria-hidden="true" />
        <textarea
          id="query-input"
          ref={inputRef}
          value={value}
          onChange={(event) => onChange(event.target.value)}
          onKeyDown={onKeyDown}
          rows={1}
          maxLength={500}
          aria-describedby="query-input-hint"
          placeholder={isClarifying ? "补充上方问题，例如：本月销售额，按地区汇总" : "例如，3 月各品牌销量是多少？"}
          className="composer-input"
        />

        <div className="composer-controls">
          {sourceControl}
          <div id="query-input-hint" className="composer-hint">
            <kbd className="shortcut-key">Enter</kbd>
            <span className="hidden sm:inline">发送 </span>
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
                <ArrowUp size={18} strokeWidth={2.5} aria-hidden="true" />
                <span>{isClarifying ? "提交补充" : "查询"}</span>
              </>
            )}
          </button>
        </div>
      </div>
    </form>
  );
}
