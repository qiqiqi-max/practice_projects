"""One exclusive application-level switch, including the rollback path."""

import asyncio
import math
from contextlib import AsyncExitStack, ExitStack
from uuid import uuid4

import anyio
from fastapi import HTTPException

from app.api.lifespan import start_model_pool
from app.api.pilot_auth import PilotAuth
from app.clients.embedding_client_manager import embedding_client_manager as embedding
from app.clients.es_client_manager import es_client_manager as search
from app.clients.mysql_client_manager import dw_mysql_client_manager as warehouse
from app.clients.mysql_client_manager import meta_mysql_client_manager as meta
from app.clients.qdrant_client_manager import qdrant_client_manager as vectors
from app.conf.app_config import app_config, resolve_project_path
from app.conf.pilot_auth import build_pilot_settings
from app.conf.runtime_settings import AuthInput, Retrieval, RuntimeRecord, RuntimeUpdate
from app.core.knowledge_lock import hold_knowledge_lock
from app.core.knowledge_version import LEGACY_VERSION
from app.core.log import logger
from app.core.maintenance import maintenance
from app.repositories.es.value_es_repository import ValueESRepository
from app.repositories.mysql.dw.dw_mysql_repository import DWMySQLRepository
from app.repositories.mysql.meta.meta_mysql_repository import MetaMySQLRepository
from app.repositories.mysql.meta.migrations import check_metadata_schema
from app.repositories.mysql.meta.versioned_meta_repository import (
    VersionedMetaRepository,
)
from app.repositories.qdrant.column_qdrant_repository import ColumnQdrantRepository
from app.repositories.qdrant.metric_qdrant_repository import MetricQdrantRepository
from app.services import admin_runtime as admin
from app.services.meta_knowledge_service import MetaKnowledgeService
from app.services.runtime_storage import (
    copy_store,
    destination,
    discard_copy,
    storage_root,
)


def active_auth(state):
    if state.pilot_auth:
        settings = state.pilot_auth.settings
        return AuthInput(
            enabled=True,
            issuer=settings.issuer,
            public_origin=settings.public_origin,
            client_id=settings.client_id,
            policy_path=str(settings.policy_path or ""),
            client_secret=settings.client_secret,
            session_secret=settings.session_secret,
        )
    return AuthInput(
        enabled=False, issuer="", public_origin="", client_id="", policy_path=""
    )


def current_record(state):
    if not hasattr(state, "runtime_record"):
        cfg = app_config
        state.runtime_record = RuntimeRecord.load(cfg.runtime_path) or RuntimeRecord(
            revision=uuid4().hex,
            mode="demo"
            if cfg.demo_mode
            else ("local" if cfg.local_mode else "external"),
            local_mode=cfg.local_mode,
            local_data_dir=cfg.local_data_dir,
            retrieval=Retrieval.from_config(cfg),
        )
    return state.runtime_record


def read_runtime(state):
    record = current_record(state)
    return {
        **record.model_dump(exclude={"auth", "value_namespace", "vector_namespace"}),
        "auth": (record.auth or active_auth(state)).public(),
        "storage_root": str(storage_root()),
    }


def merge_auth(old, new):
    if not new.enabled:
        return AuthInput(
            enabled=False, issuer="", public_origin="", client_id="", policy_path=""
        )
    if not new.client_secret and (new.issuer, new.client_id) != (
        old.issuer,
        old.client_id,
    ):
        raise HTTPException(422, "更换身份提供方或客户端 ID 时请重新填写客户端密钥。")
    return new.model_copy(
        update={
            "client_secret": new.client_secret or old.client_secret,
            "session_secret": new.session_secret or old.session_secret,
        }
    )


async def prepare_auth(options):
    if not options.enabled:
        return None
    try:
        settings = await asyncio.to_thread(build_pilot_settings, options)
        if not any(
            member.role == "admin" for member in settings.policy.members.values()
        ):
            raise HTTPException(422, "访问策略需要至少一位管理员。")
        candidate = PilotAuth(settings)
        async with asyncio.timeout(18):
            await candidate.check_provider()
            async with meta.engine.connect() as connection:
                await connection.run_sync(check_metadata_schema)
        return candidate
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(
            422,
            "企业认证校验失败，请检查 OIDC 发现地址、公开地址、密钥、访问策略和元数据库结构。",
        ) from None


def use_store(folder):
    admin.state_dir = folder / "admin"
    admin.knowledge_service.state_dir = admin.state_dir
    admin.settings_service.path = admin.state_dir / "settings.json"
    admin.settings_service.system.path = admin.state_dir / "system.json"
    admin.audit.path = admin.state_dir / "audit.json"


def vector_identity(record):
    r = record.retrieval
    return (
        record.local_mode,
        r.dimension,
        r.model_path if record.local_mode else (r.embedding_host, r.embedding_port),
    )


def endpoint(record, kind):
    if record.local_mode:
        return None
    return (
        getattr(record.retrieval, kind + "_host"),
        getattr(record.retrieval, kind + "_port"),
    )


async def build_vectors(version, progress):
    async with meta.session_factory() as session:
        repo = (
            MetaMySQLRepository(session)
            if version == LEGACY_VERSION
            else VersionedMetaRepository(session, version)
        )
        catalog = await repo.get_query_catalog()
    if not catalog["tables"]:
        raise HTTPException(422, "当前没有已发布的字段，请先构建并发布知识库。")
    async with warehouse.session_factory() as session:
        service = MetaKnowledgeService(
            repo,
            DWMySQLRepository(session),
            ColumnQdrantRepository(vectors.client, version),
            embedding.client,
            ValueESRepository(search.client, version=version),
            MetricQdrantRepository(vectors.client, version),
        )
        await service.reindex_catalog(catalog, progress)


async def close_client(client):
    if client:
        try:
            await client.close()
        except Exception:
            logger.warning("切换后旧检索客户端释放失败")


class RuntimeSwitch:
    def __init__(self, state, payload: RuntimeUpdate):
        self.state = state
        self.payload = payload
        self.gate = state.runtime_gate
        self.old = current_record(state)
        self.knowledge = admin.knowledge_service
        self.source = resolve_project_path(self.old.local_data_dir).resolve()
        self.target = self.source
        self.old_auth = self.old.auth or active_auth(state)
        self.new_auth = merge_auth(self.old_auth, payload.auth)
        self.auth_changed = self.new_auth != self.old_auth

    def progress(self, stage):
        self.gate.stage = stage

    def candidate(self):
        old, p = self.old, self.payload
        if p.local_data_dir != old.local_data_dir:
            self.target = destination(p.local_data_dir, self.source)
            if self.new_auth.policy_path:
                policy = resolve_project_path(self.new_auth.policy_path).resolve()
                if policy.is_relative_to(self.source):
                    self.new_auth = self.new_auth.model_copy(
                        update={
                            "policy_path": str(
                                self.target / policy.relative_to(self.source)
                            )
                        }
                    )
                    self.auth_changed = True
        local = old.local_mode if p.mode == "demo" else p.mode == "local"
        candidate = RuntimeRecord(
            revision=uuid4().hex,
            mode=p.mode,
            local_mode=local,
            local_data_dir=str(self.target)
            if self.target != self.source
            else old.local_data_dir,
            retrieval=p.retrieval,
            auth=self.new_auth if self.auth_changed else old.auth,
            vector_namespace=old.vector_namespace,
            value_namespace=old.value_namespace,
        )
        self.reembed = vector_identity(old) != vector_identity(candidate)
        self.change_qdrant = endpoint(old, "qdrant") != endpoint(candidate, "qdrant")
        self.change_es = endpoint(old, "es") != endpoint(candidate, "es")
        self.reindex = self.reembed or self.change_qdrant
        if self.reindex:
            candidate = candidate.model_copy(update={"vector_namespace": uuid4().hex})
        if self.change_es:
            candidate = candidate.model_copy(update={"value_namespace": uuid4().hex})
        return candidate

    async def run(self):
        if self.payload.revision != self.old.revision:
            raise HTTPException(409, "运行配置已被其他窗口修改，请重新读取。")
        try:
            async with asyncio.timeout(1850):
                await self.gate.drain()
        except TimeoutError:
            raise HTTPException(
                409, "正在处理的请求尚未结束，请稍后重新保存。"
            ) from None
        try:
            if (
                current_record(self.state) is not self.old
                or maintenance.snapshot()["building"]
            ):
                raise HTTPException(409, "知识库正在构建或配置已变化，请稍后重新读取。")
            async with admin.knowledge_service.source_lock:
                async with asyncio.timeout(1800):
                    return await self.apply()
        except HTTPException:
            raise
        except Exception as exc:
            logger.warning("运行配置更新未完成 ({})", type(exc).__name__)
            raise HTTPException(
                422,
                f"{self.gate.stage}失败，未切换配置。请检查目标目录、服务连接及已发布的知识库。",
            ) from None
        finally:
            self.gate.stage = ""

    async def apply(self):
        old = self.old
        self.progress("校验运行参数")
        new = self.candidate()
        moving = self.target != self.source
        if new.mode != "demo" and not all(
            (app_config.llm.base_url, app_config.llm.api_key, app_config.llm.model_name)
        ):
            raise HTTPException(422, "请先在模型配置中填写模型、服务地址和密钥。")
        if new.mode == "demo" and self.new_auth.enabled:
            raise HTTPException(
                422, "企业认证使用真实的授权数据，请选择本地或外部服务模式。"
            )
        versions = self.knowledge.published_versions()
        old_vectors, old_search, old_embedding = (
            vectors.client,
            search.client,
            embedding.client,
        )
        previous_contract = self.knowledge.enforce_pilot_contract
        old_values = {
            version: ValueESRepository(old_search, version=version)
            for version in versions
            if self.change_es
        }
        next_auth = self.state.pilot_auth
        old_closed = False
        copied = None
        committed = False
        new_lock = ExitStack()
        new_models = AsyncExitStack()
        try:
            if moving:
                self.progress("准备迁移存储目录")
                if old.local_mode and old_vectors is not None:
                    await old_vectors.close()
                    old_closed = True
                    vectors.client = None
                copied = await anyio.to_thread.run_sync(
                    copy_store, self.source, self.target, self.progress
                )
                new_lock.enter_context(hold_knowledge_lock(self.target / "admin"))
            if self.auth_changed:
                self.progress("校验企业认证和访问策略")
                next_auth = await prepare_auth(self.new_auth)
            self.progress("初始化目标服务")
            # No request or build can observe staged handles until the gate reopens.
            new.apply(app_config)
            if moving:
                use_store(self.target)
            self.knowledge.enforce_pilot_contract = next_auth is not None
            if old.mode == "demo" and new.mode != "demo":
                await start_model_pool(new_models)
            if (
                self.change_qdrant
                or (moving and new.local_mode)
                or vectors.client is None
            ):
                vectors.init()
            if self.change_es or (not new.local_mode and search.client is None):
                search.init()
            if self.reembed or embedding.client is None:
                embedding.init()
            if new.mode != "demo" or self.reindex or self.change_es:
                await self.verify(new, versions, old_values)
            self.progress("保存运行配置")
            # The anchored file is the only commit point, also used on next startup.
            async with admin.settings_service._stage_file(
                app_config.runtime_path, new.persistent()
            ) as staged:
                staged.replace(app_config.runtime_path)
                committed = True
                self.state.runtime_record = new
                self.state.pilot_auth = next_auth
                if moving:
                    old_lock = self.state.storage_lock
                    self.state.storage_lock = new_lock.pop_all()
                    old_lock.close()
                if old.mode == "demo" and new.mode != "demo":
                    self.state.model_stack = new_models.pop_all()
                maintenance.set_available(True)
        finally:
            with anyio.CancelScope(shield=True):
                if not committed:
                    old.apply(app_config)
                    self.knowledge.enforce_pilot_contract = previous_contract
                    if moving:
                        use_store(self.source)
                    if vectors.client is not old_vectors:
                        await close_client(vectors.client)
                    if search.client is not old_search:
                        await close_client(search.client)
                    vectors.client, search.client, embedding.client = (
                        old_vectors,
                        old_search,
                        old_embedding,
                    )
                    if old_closed:
                        vectors.init()
                        if vectors.client is None:
                            maintenance.set_available(False)
                            logger.error("原本地向量库无法重新打开")
                    new_lock.close()
                    if copied is not None:
                        try:
                            await anyio.to_thread.run_sync(
                                discard_copy, self.target, copied
                            )
                        except OSError:
                            logger.warning("未能清理尚未启用的迁移副本")
                    await new_models.aclose()
                else:
                    if old_vectors is not vectors.client and not old_closed:
                        await close_client(old_vectors)
                    if old_search is not search.client:
                        await close_client(old_search)
                    if new.mode == "demo" and old.mode != "demo":
                        try:
                            await self.state.model_stack.aclose()
                        except Exception:
                            logger.warning("关闭旧模型客户端失败")
        return {**read_runtime(self.state), "auth_changed": self.auth_changed}

    async def verify(self, new, versions, old_values):
        self.progress("校验数据库与检索连接")
        async with asyncio.timeout(25):
            for manager in (meta, warehouse):
                async with manager.engine.connect() as connection:
                    await connection.exec_driver_sql("SELECT 1")
            if vectors.client is None or embedding.client is None:
                raise HTTPException(422, "向量库或 Embedding 客户端初始化失败。")
            await vectors.client.get_collections()
            if not new.local_mode and (
                search.client is None or not await search.client.ping()
            ):
                raise HTTPException(
                    422, "无法连接 Elasticsearch，请检查服务地址和端口。"
                )
        self.progress("校验 Embedding 输出维度")
        async with asyncio.timeout(180):
            vector = await embedding.client.aembed_query("问数服务配置校验")
        if len(vector) != new.retrieval.dimension or not all(
            math.isfinite(x) for x in vector
        ):
            raise HTTPException(422, "Embedding 输出与配置维度不匹配或包含无效值。")
        for index, version in enumerate(versions, 1):

            def progress(stage, index=index):
                self.progress(f"{stage}（版本 {index}/{len(versions)}）")

            if self.reindex:
                await build_vectors(version, progress)
            if self.change_es:
                progress("迁移已发布的字段取值索引")
                values = await old_values[version].read_values()
                target = ValueESRepository(search.client, version=version)
                await target.ensure_index()
                await target.index(values, batch_size=500)
                if await target.count() != len(values):
                    raise HTTPException(422, "新旧字段取值索引数量不一致。")
        self.progress("核对已发布的知识库和指标口径")
        await self.knowledge.verify_active()
        if self.reindex or self.change_es:
            await self.knowledge.verify_previous()
