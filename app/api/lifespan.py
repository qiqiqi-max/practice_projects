"""
FastAPI 应用生命周期管理

负责在服务启动时初始化外部客户端，在服务关闭时释放连接资源。
这些客户端是应用级资源，适合在 lifespan 中创建一次并复用，而不是每个请求
重复初始化。
"""

import asyncio
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager
from datetime import datetime

from fastapi import FastAPI

from app.agent.llm import build_model
from app.clients.embedding_client_manager import embedding_client_manager
from app.clients.es_client_manager import es_client_manager
from app.clients.model_http import model_lifespan
from app.clients.mysql_client_manager import (
    dw_mysql_client_manager,
    meta_mysql_client_manager,
)
from app.clients.qdrant_client_manager import qdrant_client_manager
from app.conf.app_config import app_config
from app.core.knowledge_lock import hold_knowledge_lock
from app.core.knowledge_version import LEGACY_VERSION
from app.core.log import logger
from app.core.maintenance import maintenance
from app.repositories.es.value_es_repository import ValueESRepository
from app.repositories.mysql.meta.migrations import (
    check_metadata_schema,
    upgrade_metadata_schema,
)
from app.repositories.mysql.meta.query_history_repository import QueryHistoryRepository
from app.repositories.qdrant.column_qdrant_repository import ColumnQdrantRepository
from app.repositories.qdrant.metric_qdrant_repository import MetricQdrantRepository
from app.services.admin_runtime import knowledge_service


async def refresh_knowledge_readiness(service) -> None:
    """Validate the selected version and update the shared readiness gate."""
    try:
        async with asyncio.timeout(15):
            await service.verify_active()
    except Exception as exc:
        maintenance.set_available(False)
        logger.error(
            "当前知识库版本校验失败（{}）；请从后台切换版本", type(exc).__name__
        )
    else:
        maintenance.set_available(True)


async def recover_stale_queries(startup_time: datetime) -> None:
    """Recover interrupted queries from before this process started."""
    async with meta_mysql_client_manager.session_factory() as session:
        recovered = await QueryHistoryRepository(session).mark_stale_running(
            startup_time=startup_time
        )
    if recovered:
        logger.info("启动恢复：已将 {} 条中断查询标记为失败", recovered)


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.storage_lock = ExitStack()
    app.state.storage_lock.enter_context(
        hold_knowledge_lock(knowledge_service.state_dir)
    )
    try:
        async with _run_lifespan(app):
            yield
    finally:
        app.state.storage_lock.close()


async def start_model_pool(stack: AsyncExitStack):
    llm = build_model(app_config.llm)
    await stack.enter_async_context(model_lifespan(llm, llm.create_client()))


@asynccontextmanager
async def _run_lifespan(app: FastAPI):
    """管理应用启动和关闭两个阶段的外部资源"""

    startup_time = datetime.now()
    knowledge_service.recover()
    version = knowledge_service.active_version()
    initialize_legacy = (
        version == LEGACY_VERSION and not knowledge_service.legacy_is_sealed()
    )
    # 启动阶段：先建立各类外部服务客户端，后续依赖函数会从 manager 中取已初始化对象
    qdrant_client_manager.init()
    if qdrant_client_manager.client is None:
        logger.warning("Qdrant 客户端初始化失败")

    embedding_client_manager.init()
    if embedding_client_manager.client is None:
        logger.warning("Embedding 客户端初始化失败")

    es_client_manager.init()
    if es_client_manager.client is None and not app_config.local_mode:
        logger.warning("Elasticsearch 客户端初始化失败")

    meta_mysql_client_manager.init()
    dw_mysql_client_manager.init()

    # 演示模式和完整模式都依赖 Meta MySQL 保存查询历史，连接失败时直接给出明确错误
    try:
        async with meta_mysql_client_manager.engine.begin() as connection:
            if getattr(app.state, "pilot_auth", None):
                await connection.run_sync(check_metadata_schema)
            else:
                added = await connection.run_sync(upgrade_metadata_schema)
                for table, columns in added.items():
                    if columns:
                        logger.info("{} 已补齐新列：{}", table, ", ".join(columns))

        await recover_stale_queries(startup_time)
    except Exception as exc:
        logger.exception("Meta MySQL 初始化失败")
        raise RuntimeError(f"Meta MySQL 初始化失败：{exc}") from exc

    if not app_config.demo_mode:
        missing: list[str] = []
        if app_config.local_mode:
            # 本地模式使用 Qdrant 的嵌入式存储和本地字段值索引，不依赖外部端口。
            try:
                if qdrant_client_manager.client is None:
                    missing.append("本地 Qdrant")
                elif initialize_legacy:
                    await ColumnQdrantRepository(
                        qdrant_client_manager.client
                    ).ensure_collection()
                    await MetricQdrantRepository(
                        qdrant_client_manager.client
                    ).ensure_collection()
            except Exception as exc:
                logger.exception("本地 Qdrant 初始化失败")
                missing.append(f"本地 Qdrant ({exc})")

            if initialize_legacy:
                try:
                    await ValueESRepository(es_client_manager.client).ensure_index()
                except Exception as exc:
                    logger.exception("本地字段值索引初始化失败")
                    missing.append(f"本地字段值索引 ({exc})")

            try:
                await embedding_client_manager.health_check()
            except Exception as exc:
                logger.exception("本地 Embedding 健康检查失败")
                missing.append(f"本地 Embedding ({exc})")
        else:
            if qdrant_client_manager.client is None:
                missing.append("Qdrant")
            else:
                try:
                    await qdrant_client_manager.client.get_collections()
                except Exception:
                    missing.append("Qdrant")
            if es_client_manager.client is None:
                missing.append("Elasticsearch")
            else:
                try:
                    if not await es_client_manager.client.ping():
                        missing.append("Elasticsearch")
                except Exception:
                    missing.append("Elasticsearch")
            if embedding_client_manager.client is None:
                missing.append("Embedding")
        if not app_config.llm.api_key:
            missing.append("LLM_API_KEY")
        if not app_config.llm.base_url:
            missing.append("LLM_BASE_URL")
        if not app_config.llm.model_name:
            missing.append("LLM_MODEL_NAME")
        if missing:
            raise RuntimeError("完整模式依赖检查失败：" + "、".join(missing))

    if (
        knowledge_service.enforce_pilot_contract
        or not initialize_legacy
        or (not app_config.demo_mode and not app_config.local_mode)
    ):
        await refresh_knowledge_readiness(knowledge_service)

    # yield 之前是启动逻辑，yield 之后是关闭逻辑；中间阶段由 FastAPI 正常处理请求
    try:
        app.state.model_stack = AsyncExitStack()
        if not app_config.demo_mode:
            await start_model_pool(app.state.model_stack)
        yield
    finally:
        await app.state.model_stack.aclose()
        await knowledge_service.close()
        # 即使服务取消也释放应用资源。
        await qdrant_client_manager.close()
        await es_client_manager.close()
        await meta_mysql_client_manager.close()
        await dw_mysql_client_manager.close()
