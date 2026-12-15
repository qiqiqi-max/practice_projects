import { Check, Cloud, HardDrive, LoaderCircle, MonitorPlay, RefreshCw, Save } from "lucide-react";
import { useEffect, useState } from "react";
import { adminApi } from "../lib/adminApi";
import { SESSION_EXPIRED } from "../lib/authApi";
import type { RuntimeSettings, RuntimeResponse } from "../types/admin";
import { Field, LoadError, Loading, Notice, Section, errorMessage, useDirty, useResource } from "./shared";

export type RuntimeGroup = "mode" | "storage" | "auth" | "retrieval";
type Props = {
  group: RuntimeGroup;
  onDirty: (dirty: boolean) => void;
  saving: boolean;
  setSaving: (saving: boolean) => void;
};
const modes = [
  { id: "demo", label: "演示模式", icon: MonitorPlay, hint: "使用演示查询，保留原检索环境和查询历史。" },
  { id: "local", label: "本地模式", icon: HardDrive, hint: "使用本地向量模型、嵌入式 Qdrant 和本地全文索引。" },
  { id: "external", label: "外部服务模式", icon: Cloud, hint: "使用外部 Embedding、Qdrant 和 Elasticsearch 服务。" },
] as const;

function editable(data: RuntimeResponse): RuntimeSettings {
  const { revision, mode, local_data_dir, retrieval } = data;
  const { enabled, issuer, public_origin, client_id, policy_path } = data.auth;
  return { revision, mode, local_data_dir, retrieval, auth: { enabled, issuer, public_origin, client_id, policy_path } };
}

export function RuntimeSettingsForm({ group, saving, setSaving, onDirty }: Props) {
  const resource = useResource(adminApi.runtime);
  const [changes, setChanges] = useState<RuntimeSettings>();
  const [notice, setNotice] = useState<{ kind: "success" | "error"; message: string }>();
  const [stage, setStage] = useState("");
  const data = resource.data;
  const original = data && editable(data);
  const draft = changes ?? original;
  const dirty = JSON.stringify(draft) !== JSON.stringify(original);
  useDirty(dirty, onDirty);

  useEffect(() => {
    if (!saving) return;
    const controller = new AbortController();
    let timer: number;
    const poll = async () => {
      try {
        const response = await adminApi.runtimeProgress(controller.signal);
        if (!controller.signal.aborted && response.stage) setStage(response.stage);
      } catch {
        // The PUT response determines whether the switch committed.
      }
      if (!controller.signal.aborted) timer = window.setTimeout(poll, 1200);
    };
    timer = window.setTimeout(poll, 400);
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, [saving]);

  if (resource.error) return <LoadError message={resource.error} retry={resource.refresh} />;
  if (!data || !draft || !original) return <Loading />;
  const { auth, retrieval } = draft;
  const local = draft.mode === "demo" ? data.local_mode : draft.mode === "local";
  const moving = draft.local_data_dir !== data.local_data_dir;
  const authChanged = auth.enabled !== data.auth.enabled ||
    (auth.enabled && JSON.stringify(auth) !== JSON.stringify(original.auth));
  const retrievalChanged = local !== data.local_mode || JSON.stringify(retrieval) !== JSON.stringify(data.retrieval);
  function edit(patch: Partial<RuntimeSettings>) {
    setChanges({ ...draft!, ...patch });
    setNotice(undefined);
  }
  function changeAuth(patch: Partial<RuntimeSettings["auth"]>) {
    edit({ auth: { ...auth, ...patch } });
  }
  function changeRetrieval(patch: Partial<RuntimeSettings["retrieval"]>) {
    edit({ retrieval: { ...retrieval, ...patch } });
  }
  function reset() {
    if (dirty && !window.confirm("放弃运行环境中尚未保存的更改？")) return false;
    setChanges(undefined);
    setNotice(undefined);
    return true;
  }
  async function save() {
    if (!draft || saving || !dirty) return;
    setStage("正在准备切换");
    setSaving(true);
    setNotice(undefined);
    try {
      const result = await adminApi.saveRuntime(draft);
      resource.setData(result);
      setChanges(undefined);
      setNotice({ kind: "success", message: "运行环境已更新并生效。" });
      if (result.auth_changed) window.dispatchEvent(new Event(SESSION_EXPIRED));
    } catch (error) {
      setNotice({ kind: "error", message: errorMessage(error) });
    } finally {
      setSaving(false);
      setStage("");
    }
  }
  function endpoint(key: "embedding" | "qdrant" | "es", label: string) {
    const host = `${key}_host` as const;
    const port = `${key}_port` as const;
    return <div key={key} className="sys-endpoint">
      <Field label={label + " 主机"}>
        <input required maxLength={253} value={retrieval[host]} placeholder="127.0.0.1" spellCheck={false}
          onChange={event => changeRetrieval({ [host]: event.target.value })} />
      </Field>
      <Field label={label + " 端口"}>
        <input type="number" required min={1} max={65535} value={retrieval[port] || ""}
          onChange={event => changeRetrieval({ [port]: event.target.valueAsNumber })} />
      </Field>
    </div>;
  }
  return <form className="adm-stack" onSubmit={event => { event.preventDefault(); void save(); }}>
    <div className="adm-toolbar">
      <span className="adm-muted">当前使用{modes.find(item => item.id === data.mode)?.label} · {data.auth.enabled ? "企业登录" : "本机访问"}</span>
      <button className="adm-btn" type="button" disabled={saving || resource.loading} onClick={() => { if (reset()) resource.refresh(); }}>
        <RefreshCw size={16} />重新读取配置
      </button>
    </div>
    <fieldset className="adm-fieldset adm-stack" disabled={saving || resource.loading}>
      {group === "mode" && <Section title="运行模式" description="选择查询和知识检索的运行方式。所有模式均保留 MySQL 数据源。">
        <div className="adm-section-body sys-modes" role="group" aria-label="选择运行模式">
          {modes.map(({ id, label, icon: Icon, hint }) => <button key={id} type="button"
            aria-label={label} aria-pressed={draft.mode === id} onClick={() => edit({ mode: id })}>
            <Icon size={22} /><strong>{label}</strong>
            {draft.mode === id && <Check size={18} aria-hidden="true" />}<small>{hint}</small>
          </button>)}
        </div>
        <p className="sys-pool-note">切换本地与外部服务时，请先在「检索服务」确认目标地址。系统会迁移已发布的字段取值并重新生成向量。</p>
      </Section>}
      {group === "storage" && <Section title="存储管理" description="复制后台配置、审计记录、知识库、本地索引和 SQLite 快照。迁移后保留原目录。">
        <div className="adm-section-body adm-stack sys-paths">
          <div><span>当前数据目录</span><code>{data.local_data_dir}</code></div>
          <div><span>迁移目标根目录</span><code>{data.storage_root}</code></div>
          <Field label="数据目录" hint="迁移时填写目标根目录下的新文件夹名称，例如 workspace-02。已有目录不会被覆盖。">
            <input required maxLength={512} value={draft.local_data_dir} spellCheck={false}
              onChange={event => edit({ local_data_dir: event.target.value })} />
          </Field>
        </div>
      </Section>}

      {group === "auth" && <Section title="企业认证" description="使用 OpenID Connect 登录。修改认证后需重新登录，关闭认证后仅允许本机访问。">
        <div className="adm-section-body adm-form-grid">
          <label className="sys-toggle sys-directory">启用企业登录
            <input type="checkbox" role="switch" checked={auth.enabled} onChange={event => changeAuth({ enabled: event.target.checked })} />
          </label>
          {auth.enabled && <>
            <Field label="身份提供方 Issuer" hint="填写 OIDC 发行方地址，系统会自动读取发现文档。">
              <input required type="url" maxLength={1024} value={auth.issuer} onChange={event => changeAuth({ issuer: event.target.value })} />
            </Field>
            <Field label="应用公开地址" hint={"登录回调地址为 " + (auth.public_origin.replace(/\/$/, "") || "https://你的域名") + "/api/auth/callback"}>
              <input required type="url" maxLength={512} value={auth.public_origin} onChange={event => changeAuth({ public_origin: event.target.value })} />
            </Field>
            <Field label="客户端 ID"><input required maxLength={128} value={auth.client_id} onChange={event => changeAuth({ client_id: event.target.value })} /></Field>
            <Field label="客户端密钥" hint="更换身份提供方或客户端 ID 时需重新填写。">
              <input type="password" autoComplete="new-password" maxLength={4096}
                required={!data.auth.client_secret_set || auth.issuer !== data.auth.issuer || auth.client_id !== data.auth.client_id}
                placeholder={data.auth.client_secret_set ? "已配置 · 留空保留" : "请输入密钥"}
                value={auth.client_secret ?? ""} onChange={event => changeAuth({ client_secret: event.target.value || undefined })} />
            </Field>
            <Field label="会话签名密钥" hint="至少 32 个字符，更新后旧会话失效。">
              <input type="password" autoComplete="new-password" minLength={32} maxLength={4096} required={!data.auth.session_secret_set}
                placeholder={data.auth.session_secret_set ? "已配置 · 留空保留" : "请输入签名密钥"}
                value={auth.session_secret ?? ""} onChange={event => changeAuth({ session_secret: event.target.value || undefined })} />
            </Field>
            <Field label="访问策略文件" hint="填写后端可读的 YAML 文件路径，策略中需包含管理员。">
              <input required maxLength={512} value={auth.policy_path} placeholder=".local-data/pilot-access.yaml"
                onChange={event => changeAuth({ policy_path: event.target.value })} />
            </Field>
          </>}
        </div>
      </Section>}
      {group === "retrieval" && <Section title="检索服务" description={local
        ? "本地检索使用嵌入式 Qdrant 和本地字段索引。外部服务地址将保留到切换模式时使用。"
        : "使用外部服务进行向量化、语义召回和字段全文检索。主机只填写域名或 IPv4 地址。"}>
        <div className="adm-section-body adm-stack">
          <div className="adm-form-grid">
            <Field label="本地 Embedding 模型目录" hint="可使用项目相对路径或服务器上的绝对路径。">
              <input required maxLength={512} value={retrieval.model_path} onChange={event => changeRetrieval({ model_path: event.target.value })} />
            </Field>
            <Field label="向量维度" hint="需与模型实际输出维度一致。">
              <input type="number" required min={1} max={65536} value={retrieval.dimension || ""}
                onChange={event => changeRetrieval({ dimension: event.target.valueAsNumber })} />
            </Field>
          </div>
          {endpoint("embedding", "Embedding")}
          {endpoint("qdrant", "Qdrant")}
          {endpoint("es", "Elasticsearch")}
        </div>
      </Section>}
    </fieldset>
    {auth.enabled && draft.mode === "demo" && <Notice kind="error">企业登录需要真实数据，请切换至本地或外部服务模式，或关闭企业登录。</Notice>}
    {dirty && <Notice kind="warning">
      保存时会等待已有请求结束，暂停接受新查询。
      {moving && "迁移期间请保留原目录及其中的启动配置。"}
      {retrievalChanged && "更换生效中的模型或检索端点会重建或迁移已发布索引，外部服务将接收对应的业务数据。"}
      {authChanged && (auth.enabled ? "认证切换后需重新登录。" : "将退出企业登录并仅允许本机访问。")}
    </Notice>}
    <div className="adm-savebar">
      {saving ? <span className="adm-inline" role="status"><LoaderCircle className="adm-spin" size={17} />{stage}</span>
        : notice ? <Notice kind={notice.kind}>{notice.message}</Notice>
          : <span className={dirty ? "adm-unsaved" : "adm-muted"}>{dirty ? "有尚未保存的运行环境更改" : "配置已与服务器同步"}</span>}
      <div className="adm-inline">
        <button type="button" className="adm-btn" disabled={!dirty || saving} onClick={reset}>放弃更改</button>
        <button type="submit" className="adm-btn adm-btn-primary" disabled={!dirty || saving || resource.loading || (auth.enabled && draft.mode === "demo")}>
          <Save size={16} />{saving ? "切换中…" : "保存运行环境"}
        </button>
      </div>
    </div>
  </form>;
}
