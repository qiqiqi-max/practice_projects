import { Activity, ArrowRight, BookOpen, Database, GitBranch, ListChecks, RefreshCw, Settings2 } from "lucide-react";
import { adminApi } from "../lib/adminApi";
import { Badge, LoadError, Loading, Notice, Section, shortRevision, useResource } from "./shared";

export type AdminPage = "overview" | "sources" | "model" | "system" | "metadata" | "knowledge" | "queries";

export function OverviewPage({ navigate, enterprise }: { navigate: (page: AdminPage) => void; enterprise: boolean }) {
  const resource = useResource(adminApi.overview);
  if (resource.loading && !resource.data) return <Loading label="正在读取系统状态…" />;
  if (resource.error) return <LoadError message={resource.error} retry={resource.refresh} />;
  if (!resource.data) return null;
  const data = resource.data;
  const op = data.operations;
  const counts = [{ label: "数据表", value: data.counts.tables, icon: Database, page: "metadata" as const }, { label: "字段定义", value: data.counts.columns, icon: GitBranch, page: "metadata" as const }, { label: "业务指标", value: data.counts.metrics, icon: BookOpen, page: "metadata" as const }, { label: "查询记录", value: data.counts.queries, icon: ListChecks, page: "queries" as const }];
  return <div className="adm-stack">
    <div className="adm-toolbar"><div className="adm-inline"><Badge value="info">{enterprise ? "企业管理" : "本机管理"}</Badge><Badge value={data.demo_mode ? "warning" : "ready"}>{data.demo_mode ? "演示模式" : data.mode === "external" ? "外部服务模式" : "本地模式"}</Badge></div><button className="adm-btn" disabled={resource.loading} onClick={resource.refresh}><RefreshCw size={16} />刷新状态</button></div>
    {data.demo_mode && <Notice kind="warning">当前后端处于演示模式。查询不会访问真实数仓；配置与元数据管理仍会保存实际变更。</Notice>}
    {data.maintenance.blocked && <Notice kind="warning">{data.maintenance.building ? "已无可用版本。当前正在构建候选。" : "当前知识库不可用。请发布可用版本或回滚。"}<button className="adm-btn adm-btn-small" onClick={() => navigate("knowledge")}>查看构建任务</button></Notice>}
    <div className="adm-stat-grid">{counts.map(item => <button className="adm-stat" key={item.label} onClick={() => navigate(item.page)}><div><span>{item.label}</span><item.icon size={19} /></div><strong>{item.value.toLocaleString("zh-CN")}</strong><span className="adm-stat-link">查看详情 <ArrowRight size={14} /></span></button>)}</div>
    <div className="adm-two-columns"><Section title="服务状态" description="来自当前后端进程的实际运行状态。"><div className="adm-service-list">{data.services.map(service => <div className="adm-service" key={service.name}><div className="adm-service-icon"><Settings2 size={19} /></div><div className="adm-service-copy"><strong>{service.name}</strong><p>{service.message || "暂无补充信息"}</p></div><Badge value={service.status}>{service.status === "ready" && service.name === "大模型" ? "已配置" : service.status === "ready" && service.name === "Embedding" ? "已初始化" : undefined}</Badge></div>)}{!data.services.length && <p className="adm-muted">服务尚未返回状态。</p>}</div></Section>
    <Section title="知识库版本" description="元数据通过候选构建和发布生效。" action={<BookOpen size={20} className="adm-muted" />}><div className="adm-section-body adm-stack"><div className="adm-inline"><Badge value={data.knowledge.dirty ? "warning" : "ready"}>{data.knowledge.dirty ? "有待发布的更改" : "与配置一致"}</Badge></div><dl className="adm-definition"><dt>当前配置版本</dt><dd className="adm-code">{shortRevision(data.knowledge.revision)}</dd><dt>生效的配置版本</dt><dd className="adm-code">{shortRevision(data.knowledge.built_revision)}</dd><dt>活动查询</dt><dd>{data.maintenance.active_queries} 个</dd></dl><button className="adm-btn" onClick={() => navigate("knowledge")}>管理知识库 <ArrowRight size={16} /></button></div></Section></div>
    <Section title="查询运行概况" description="按历史记录的当前状态统计。" action={<Activity size={20} className="adm-muted" />}><div className="adm-query-counts">{["done", "running", "error", "stopped"].map(status => <div key={status}><Badge value={status} /><strong>{(data.query_status[status] ?? 0).toLocaleString("zh-CN")}</strong></div>)}</div></Section>
    {op && <Section title="性能与模型成本" description={`本进程最近 ${op.samples} 次问数，最多保留 500 次，重启清空。按当前单价和上游已报告的用量估算费用。`}>
      <div className="adm-section-body adm-stack">
        <dl className="adm-definition">
          <dt>问数耗时</dt><dd>P50 {op.p50??"—"} ms · P95 {op.p95??"—"} ms</dd>
          <dt>路由分布</dt><dd>模板 {op.paths.template??0} · 模型流程 {op.paths.graph??0} · 试点 {op.paths.regional??0} · 演示 {op.paths.demo??0}</dd>
          <dt>异常与中断</dt><dd>错误 {op.outcomes.error??0} · 超时 {op.outcomes.timeout??0} · 停止 {op.outcomes.stopped??0}</dd>
          <dt>SQL 质量</dt><dd>首次成功 {op.first_pass}/{op.validated} · 纠错成功 {op.recovered}/{op.corrected} · 引用示例 {op.examples} 条</dd>
          <dt>模型调用</dt><dd>{op.model_calls} 次 · 失败 {op.model_errors} · HTTP 尝试 {op.attempts} · 重试 {op.retries}</dd>
          <dt>Token 用量</dt><dd>输入 {op.tokens.input_tokens} · 输出 {op.tokens.output_tokens} · 报告覆盖 {op.usage_calls}/{op.model_calls}</dd>
          <dt>估算费用</dt><dd>{op.cost_cny==null?"缺少单价或用量数据":"¥ "+op.cost_cny.toFixed(6)}</dd>
        </dl>
      </div>
    </Section>}
    <div className="adm-workflow"><div><h2>配置到问数，按这个顺序准备</h2><p>连接数据源与模型 → 定义元数据 → 构建并发布知识库 → 返回工作台查询</p></div><button className="adm-btn" onClick={() => navigate("sources")}>管理数据源 <ArrowRight size={16} /></button></div>
  </div>;
}
