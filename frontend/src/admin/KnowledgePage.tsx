import { BookOpenCheck, CirclePlay, RefreshCw, RotateCcw } from "lucide-react";
import { useEffect, useState } from "react";
import { adminApi } from "../lib/adminApi";
import { Badge, Empty, LoadError, Loading, Modal, Notice, Section, dateTime, errorMessage, shortRevision, useResource } from "./shared";

type Action = { kind: "build" } | { kind: "publish" | "rollback"; version: string; expected: string; epoch: number };
const versionLabel = (version: string | null) => version === "legacy" ? "初始知识库" : shortRevision(version);

export function KnowledgePage() {
  const resource = useResource(async signal => {
    const [builds, overview, releases] = await Promise.all([
      adminApi.builds(signal), adminApi.overview(signal).catch(() => null), adminApi.releases(signal),
    ]);
    return { builds: builds.items, overview, releases };
  });
  const [confirmation, setConfirmation] = useState<Action | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [feedback, setFeedback] = useState<{ kind: "success" | "error"; message: string }>();
  const running = resource.data?.builds.find(build => build.status === "running" || build.status === "queued");

  useEffect(() => {
    if (!running || resource.loading) return;
    const timer = window.setTimeout(resource.refresh, 2500);
    return () => window.clearTimeout(timer);
  }, [running, resource.loading, resource.refresh]);

  async function submit(action: Action) {
    setSubmitting(true);
    setFeedback(undefined);
    try {
      let message: string;
      if (action.kind === "build") {
        await adminApi.startBuild();
        message = "候选构建已提交。";
      } else if (action.kind === "rollback") {
        await adminApi.rollbackRelease(action.expected, action.epoch);
        message = "知识库已回滚。";
      } else {
        await adminApi.activateRelease(action.version, action.expected, action.epoch);
        message = "知识库版本已发布。";
      }
      setFeedback({ kind: "success", message });
    } catch (error) {
      setFeedback({ kind: "error", message: errorMessage(error) });
    } finally {
      setSubmitting(false);
      setConfirmation(null);
      resource.refresh();
    }
  }

  if (resource.loading && !resource.data) return <Loading />;
  if (resource.error && !resource.data) return <LoadError message={resource.error} retry={resource.refresh} />;
  if (!resource.data) return null;
  const { overview, builds, releases } = resource.data;
  const { active_version: active, previous_version: previous, epoch, available } = releases;
  const canRollback = previous && (previous !== "legacy" || releases.legacy_available);
  const modalTitle = confirmation?.kind === "build" ? "构建候选版本" : confirmation?.kind === "publish" ? "发布知识库" : "回滚知识库";
  const allowPublish = (version: string) => setConfirmation({ kind: "publish", version, expected: active, epoch });

  return (
    <div className="adm-stack">
      {resource.error && <LoadError message={resource.error} retry={resource.refresh} />}
      {feedback && <Notice kind={feedback.kind}>{feedback.message}</Notice>}
      {!available && <Notice kind="warning">当前知识库不可用。请发布已校验的版本或回滚到可用版本。</Notice>}
      {!overview && <Notice kind="warning">请检查保存的元数据配置和系统状态。当前页面仍可切换已校验版本。</Notice>}
      {overview?.restart_required && <Notice kind="warning">连接或模型配置等待重启。候选构建会使用运行中的配置。</Notice>}
      <Section title="知识库发布" action={<button className="adm-btn" disabled={resource.loading || submitting} onClick={resource.refresh}><RefreshCw size={16} />刷新</button>}>
        <div className="adm-section-body adm-stack">
          <div className="adm-build-summary">
            <div className="adm-build-icon"><BookOpenCheck size={30} /></div>
            <div>
              <h3>{versionLabel(active)}</h3>
              {overview && <p className="adm-muted">生效配置 {shortRevision(overview.knowledge.built_revision)} · 保存配置 {shortRevision(overview.knowledge.revision)}</p>}
            </div>
            <Badge value={available ? "ready" : "warning"}>
              {available ? "生效中" : "当前不可用"}
            </Badge>
          </div>
          <div className="adm-inline">
            <button className="adm-btn adm-btn-primary" disabled={submitting || !!running || !overview || overview.maintenance.building} onClick={() => setConfirmation({ kind: "build" })}>
              <CirclePlay size={17} />构建候选版本
            </button>
            {canRollback && <button className="adm-btn" disabled={submitting} onClick={() => setConfirmation({ kind: "rollback", version: previous, expected: active, epoch })}>
              <RotateCcw size={16} />回滚到 {versionLabel(previous)}
            </button>}
          </div>
          {running && (
            <div className="adm-build-progress" aria-live="polite">
              <div className="adm-toolbar"><strong>{running.stage}</strong><span>已完成 {running.completed_stages} / {running.total_stages} 个阶段</span></div>
              <progress value={running.completed_stages} max={Math.max(1, running.total_stages)} aria-label="已完成的构建阶段" />
              <p className="adm-muted">进行中的查询继续使用提交时的知识库版本。</p>
            </div>
          )}
        </div>
      </Section>

      <Section title="可发布版本">
        {releases.versions.length ? (
          <div className="adm-table-scroll"><table className="adm-table">
            <thead><tr><th>版本 / 校验时间</th><th>配置</th><th>内容</th><th>状态</th><th>操作</th></tr></thead>
            <tbody>{releases.versions.map(version => (
              <tr key={version.id}>
                <td><code title={version.id}>{versionLabel(version.id)}</code><div className="adm-muted">{dateTime(version.ready_at)}</div></td>
                <td className="adm-code">{shortRevision(version.revision)}</td>
                <td>{version.counts.tables} 张表 · {version.counts.columns} 个字段 · {version.counts.metrics} 项指标</td>
                <td><Badge value={version.id === active ? "ready" : "done"}>{version.id === active ? "生效中" : version.id === previous ? "上一个版本" : "可发布"}</Badge></td>
                <td>{(version.id !== active || !available) && <button className="adm-btn" disabled={submitting} onClick={() => allowPublish(version.id)}>发布</button>}</td>
              </tr>
            ))}</tbody>
          </table></div>
        ) : <Empty>构建完成并通过校验后，候选版本会出现在这里。</Empty>}
      </Section>

      <Section title="构建记录">
        {builds.length ? (
          <div className="adm-table-scroll"><table className="adm-table">
            <thead><tr><th>创建时间 / 任务</th><th>状态</th><th>阶段</th><th>配置版本</th><th>最后更新</th></tr></thead>
            <tbody>{builds.map(build => (
              <tr key={build.id}>
                <td>{dateTime(build.created_at)}<div className="adm-code adm-muted">{shortRevision(build.id)}</div></td>
                <td><Badge value={build.status} /></td>
                <td><strong>{build.stage}</strong><div className="adm-muted">{build.completed_stages} / {build.total_stages} 个阶段</div>{build.error && <p className="adm-build-error">{build.error}</p>}</td>
                <td className="adm-code">{shortRevision(build.revision)}</td>
                <td>{dateTime(build.updated_at)}</td>
              </tr>
            ))}</tbody>
          </table></div>
        ) : <Empty>暂无构建记录。</Empty>}
      </Section>

      {confirmation && <Modal title={modalTitle} onClose={() => { if (!submitting) setConfirmation(null); }}>
        <div className="adm-stack">
          {confirmation.kind === "build" ? (
            <p>按提交时已保存的配置构建，校验通过后可单独发布。</p>
          ) : (
            <p>确认后将校验目标版本 {versionLabel(confirmation.version)}。切换成功后，新查询使用该版本。</p>
          )}
          <div className="adm-modal-actions">
            <button className="adm-btn" disabled={submitting} onClick={() => setConfirmation(null)}>取消</button>
            <button className="adm-btn adm-btn-primary" disabled={submitting} onClick={() => void submit(confirmation)}>{submitting ? "处理中…" : "确认"}</button>
          </div>
        </div>
      </Modal>}
    </div>
  );
}
