import { Database, FileText, Gauge, HardDrive, Layers, RefreshCw, Save, ScanSearch, ShieldCheck, Sparkles } from "lucide-react";
import { useRef, useState } from "react";
import { adminApi } from "../lib/adminApi";
import type { SystemSettings } from "../types/admin";
import { RuntimeSettingsForm, type RuntimeGroup } from "./RuntimeSettingsForm";
import { Field, LoadError, Loading, Notice, Section, errorMessage, useDirty, useResource } from "./shared";

const groups = [
  { key: "query", label: "查询与 SQL", icon: Gauge },
  { key: "model", label: "模型与费用", icon: Sparkles },
  { key: "pools", label: "连接池", icon: Database },
  { key: "logs", label: "日志", icon: FileText },
] as const;
const runtimeGroups = [
  { key: "mode", label: "运行模式", icon: Layers },
  { key: "storage", label: "存储管理", icon: HardDrive },
  { key: "auth", label: "企业认证", icon: ShieldCheck },
  { key: "retrieval", label: "检索服务", icon: ScanSearch },
] as const;
type Group = typeof groups[number]["key"];
type NumericKey = Exclude<keyof SystemSettings, "logs" | "pools">;
type PoolKey = keyof SystemSettings["pools"];
type Setting = [NumericKey | PoolKey, string, string, number, number, string];
const queryFields: Setting[] = [
  ["query_timeout", "问数总超时", "秒", 1, 1800, "覆盖检索、模型调用、SQL 校验和执行。"],
  ["sql_timeout", "SQL 执行超时", "秒", 1, 600, "限制单条查询的执行时间，仍受总超时约束。"],
  ["max_rows", "最大返回行数", "行", 1, 100000, "超过上限时截断结果，并在工作台提示。"],
  ["sql_corrections", "SQL 自动纠错次数", "次", 0, 5, "模型生成的 SQL 校验失败时尝试修正，填 0 关闭。"],
];
const modelFields: Setting[] = [
  ["model_concurrency", "最大并发数", "个", 1, 20, "调低上限后，已发出的请求会继续执行。"],
  ["model_timeout", "单次调用超时", "秒", 1, 1800, "控制模型请求的网络超时，仍受问数总超时约束。"],
  ["model_retries", "最大重试次数", "次", 0, 5, "遇到限流或暂时性故障时重试，填 0 关闭。"],
  ["retry_wait", "重试等待上限", "秒", 0, 120, "若下次重试需要等待更久，将直接返回错误。"],
];
const priceFields: Setting[] = [
  ["input_price", "输入单价", "元 / 百万 Token", 0, 1000000, "发送给模型的提示词及上下文。"],
  ["output_price", "输出单价", "元 / 百万 Token", 0, 1000000, "模型生成的回复。"],
];
const poolFields: Setting[] = [
  ["meta_size", "元数据库连接池大小", "个", 1, 100, "供元数据、查询历史等操作复用。"],
  ["dw_size", "业务数仓连接池大小", "个", 1, 100, "供结构检查和业务查询复用。"],
  ["max_overflow", "额外连接上限", "个 / 池", 0, 100, "连接池满时可临时增加的连接数，填 0 关闭。"],
  ["wait_seconds", "获取连接超时", "秒", 1, 300, "全部连接都在使用时，等待可用连接的最长时间。"],
];
const levels = ["TRACE", "DEBUG", "INFO", "SUCCESS", "WARNING", "ERROR", "CRITICAL"];

export function SystemSettingsPage({ onDirty }: { onDirty: (dirty: boolean) => void }) {
  const [group, setGroup] = useState<Group | RuntimeGroup>("query");
  const [saving, setSaving] = useState(false);
  const [dirty, setDirty] = useState(false);
  const area = useRef<HTMLDivElement>(null);
  const runtime = runtimeGroups.some(item => item.key === group);
  useDirty(dirty, onDirty);
  function select(next: Group | RuntimeGroup) {
    if (saving || group === next) return;
    if (runtime !== runtimeGroups.some(item => item.key === next)) {
      if (dirty && !window.confirm("常规参数与运行环境分别保存。切换后将放弃当前未保存的更改，确定切换吗？")) return;
      setDirty(false);
    } else if (area.current?.querySelector("form")?.reportValidity() === false) return;
    setGroup(next);
  }
  return <div ref={area} className="adm-stack sys-settings">
    <div className="sys-navigation">
      {[groups, runtimeGroups].map((items, index) => {
        const label = index ? "运行环境" : "常规参数";
        return <div key={label} className="sys-nav-row">
          <span>{label}</span>
          <div className="sys-groups" role="group" aria-label={label}>
            {items.map(({ key, label, icon: Icon }) => <button key={key} type="button" disabled={saving}
              aria-pressed={group === key} onClick={() => select(key)}>
              <Icon size={17} aria-hidden="true" />{label}
            </button>)}
          </div>
        </div>;
      })}
    </div>
    {runtime
      ? <RuntimeSettingsForm group={group as RuntimeGroup} onDirty={setDirty} saving={saving} setSaving={setSaving} />
      : <OperationalSettings group={group as Group} onDirty={setDirty} saving={saving} setSaving={setSaving} />}
  </div>;
}

function OperationalSettings({ group, onDirty, saving, setSaving }: {
  group: Group; onDirty: (value: boolean) => void; saving: boolean; setSaving: (value: boolean) => void;
}) {
  const resource = useResource(adminApi.system);
  const [changes, setChanges] = useState<SystemSettings>();
  const [notice, setNotice] = useState<{ kind: "success" | "error"; message: string }>();
  const data = resource.data;
  const draft = changes ?? data?.settings;
  const dirty = !!data && JSON.stringify(draft) !== JSON.stringify(data.settings);
  useDirty(dirty, onDirty);

  if (resource.error) return <LoadError message={resource.error} retry={resource.refresh} />;
  if (!data || !draft) return <Loading />;
  const { pools, logs } = draft;
  function edit(patch: Partial<SystemSettings>) {
    setChanges({ ...draft!, ...patch });
    setNotice(undefined);
  }
  function log(patch: Partial<SystemSettings["logs"]>) {
    edit({ logs: { ...logs, ...patch } });
  }
  function reset() {
    if (dirty && !window.confirm("放弃所有分组中尚未保存的更改？")) return false;
    setChanges(undefined);
    setNotice(undefined);
    return true;
  }
  async function save() {
    if (!data || !draft || saving || !dirty) return;
    setSaving(true);
    setNotice(undefined);
    try {
      const response = await adminApi.saveSystem({ revision: data.revision, settings: draft });
      resource.setData(response);
      setChanges(undefined);
      setNotice({ kind: "success", message: "系统配置已保存并生效。" });
    } catch (error) {
      setNotice({ kind: "error", message: errorMessage(error) });
    } finally {
      setSaving(false);
    }
  }
  function fields(items: Setting[]) {
    return <div className="adm-section-body adm-form-grid">{items.map(([key, label, unit, min, max, hint]) => {
      const optional = key === "input_price" || key === "output_price";
      const isPool = key in pools;
      const value = isPool ? pools[key as PoolKey] : draft![key as NumericKey];
      return <Field key={key} label={label} hint={hint}>
        <div className="sys-number">
          <input type="number" min={min} max={max} step={optional ? "any" : 1} required={!optional}
            placeholder={optional ? "未设置" : undefined} value={value == null || Number.isNaN(value) ? "" : value}
            onChange={event => {
              const next = event.target.value === "" && optional ? null : event.target.valueAsNumber;
              if (isPool) edit({ pools: { ...pools, [key]: next } });
              else edit({ [key]: next });
            }} />
          <span aria-hidden="true">{unit}</span>
        </div>
      </Field>;
    })}</div>;
  }
  function output(kind: "console" | "file", label: string) {
    const enabled = logs[`${kind}_enabled`];
    return <div className="sys-output">
      <label className="sys-toggle">{label}
        <input type="checkbox" role="switch" checked={enabled}
          onChange={event => log({ [`${kind}_enabled`]: event.target.checked })} />
      </label>
      <Field label={label + "级别"}>
        <select disabled={!enabled} value={logs[`${kind}_level`]} onChange={event => log({ [`${kind}_level`]: event.target.value })}>
          {levels.map(level => <option key={level}>{level}</option>)}
        </select>
      </Field>
    </div>;
  }
  return <form className="adm-stack" onSubmit={event => { event.preventDefault(); void save(); }}>
    <div className="adm-toolbar">
      <span className="adm-muted">一次保存全部常规参数</span>
      <button className="adm-btn" type="button" disabled={saving || resource.loading} onClick={() => { if (reset()) resource.refresh(); }}>
        <RefreshCw size={16} />重新读取配置
      </button>
    </div>
    <fieldset className="adm-fieldset adm-stack" disabled={saving || resource.loading}>
      {group === "query" && <Section title="查询限制" description="新查询使用保存后的限制，进行中的查询沿用原设置。">
        {fields(queryFields)}
      </Section>}
      {group === "model" && <>
        <Section title="模型调用" description="所有问数请求共享并发上限。重试可能产生额外调用费用。">{fields(modelFields)}</Section>
        <Section title="模型计费" description="系统概览按当前单价重新估算近期用量。任一单价留空时不显示费用，免费模型可填 0。">{fields(priceFields)}</Section>
      </>}
      {group === "pools" && <Section title="数据库连接池" description="保存时验证新连接。原连接会在使用它的请求结束后释放。">
        {fields(poolFields)}
        <p className="sys-pool-note">包含额外连接时，元数据库最多 {pools.meta_size + pools.max_overflow || "—"} 个连接，业务数仓最多 {pools.dw_size + pools.max_overflow || "—"} 个连接。</p>
      </Section>}
      {group === "logs" && <Section title="应用日志" description="调整后续日志的输出位置和最低级别。管理操作审计独立保存。">
        <div className="adm-section-body adm-form-grid">
          {output("console", "控制台日志")}{output("file", "文件日志")}
          {logs.file_enabled && <>
            <div className="sys-directory"><Field label="日志目录" hint="使用 logs 或其子目录，例如 logs/query。文件名为 app.log。">
              <input required maxLength={180} value={logs.directory} onChange={event => log({ directory: event.target.value })} />
            </Field></div>
            <Field label="单个文件大小" hint="达到指定大小后创建新文件，例如 10 MB。">
              <input required maxLength={60} value={logs.rotation} onChange={event => log({ rotation: event.target.value })} />
            </Field>
            <Field label="文件保留时长" hint="轮转时清理到期的日志，例如 7 days。">
              <input required maxLength={60} value={logs.retention} onChange={event => log({ retention: event.target.value })} />
            </Field>
          </>}
        </div>
      </Section>}
    </fieldset>
    <div className="adm-savebar">
      {notice ? <Notice kind={notice.kind}>{notice.message}</Notice> :
        <span className={dirty ? "adm-unsaved" : "adm-muted"}>{dirty ? "有尚未保存的更改" : "配置已与服务器同步"}</span>}
      <div className="adm-inline">
        <button type="button" className="adm-btn" disabled={!dirty || saving} onClick={reset}>放弃更改</button>
        <button type="submit" className="adm-btn adm-btn-primary" disabled={!dirty || saving || resource.loading}>
          <Save size={16} />{saving ? "保存中…" : "保存配置"}
        </button>
      </div>
    </div>
  </form>;
}
