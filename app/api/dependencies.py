"""
FastAPI 依赖组装

集中声明 API 层需要的依赖函数，把 Session、Repository、Client 和 Service
按职责组装起来。路由层只通过 Depends 声明自己需要什么对象，具体创建细节
都收敛在这里，避免 HTTP 处理函数直接感知底层基础设施。
"""

import asyncio
from typing import Annotated

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.pilot_auth import require_query_access
from app.clients.embedding_client import EmbeddingClient
from app.clients.embedding_client_manager import embedding_client_manager
from app.clients.es_client_manager import es_client_manager
from app.clients.mysql_client_manager import (
    DatabaseSnapshot,
    pin_databases,
)
from app.clients.qdrant_client_manager import qdrant_client_manager
from app.conf.app_config import app_config
from app.core.knowledge_version import LEGACY_VERSION
from app.core.query_access import QueryAccess
from app.repositories.es.value_es_repository import ValueESRepository
from app.repositories.mysql.dw.dw_mysql_repository import DWMySQLRepository
from app.repositories.mysql.meta.meta_mysql_repository import MetaMySQLRepository
from app.repositories.mysql.meta.query_history_repository import QueryHistoryRepository
from app.repositories.mysql.meta.versioned_meta_repository import (
    VersionedMetaRepository,
)
from app.repositories.qdrant.column_qdrant_repository import ColumnQdrantRepository
from app.repositories.qdrant.metric_qdrant_repository import MetricQdrantRepository
from app.services.admin_runtime import knowledge_service
from app.services.query_service import QueryService


async def get_databases():
    async with pin_databases() as databases:
        yield databases


Databases = Annotated[DatabaseSnapshot, Depends(get_databases)]


async def get_meta_session(databases: Databases):
    """创建一次请求内使用的元数据库 Session"""

    # yield 之后的清理逻辑由 async with 负责，FastAPI 会在请求结束后继续执行退出流程
    async with databases.meta.session_factory() as meta_session:
        yield meta_session


async def get_knowledge_version() -> str:
    """FastAPI caches this dependency once per request across all repositories."""
    return await asyncio.to_thread(knowledge_service.pin_active_version)


async def get_meta_mysql_repository(
    session: Annotated[AsyncSession, Depends(get_meta_session)],
    version: Annotated[str, Depends(get_knowledge_version)],
) -> MetaMySQLRepository:
    """基于请求级 Session 创建元数据仓储"""

    if version == LEGACY_VERSION:
        return MetaMySQLRepository(session)
    return VersionedMetaRepository(session, version)


async def get_query_history_repository(
    session: Annotated[AsyncSession, Depends(get_meta_session)],
    access: Annotated[QueryAccess | None, Depends(require_query_access)],
) -> QueryHistoryRepository:
    """基于请求级 Session 创建问数历史仓储"""

    return QueryHistoryRepository(session, access=access)


async def get_legacy_history_repository(
    session: Annotated[AsyncSession, Depends(get_meta_session)],
) -> QueryHistoryRepository:
    """后台集中处理未归属的旧历史。"""
    return QueryHistoryRepository(session)


async def get_embedding_client() -> EmbeddingClient:
    """获取应用启动阶段初始化好的 Embedding 客户端"""

    return embedding_client_manager.client


async def get_dw_session(databases: Databases):
    """创建一次请求内使用的数仓 Session"""

    async with databases.dw.session_factory() as dw_session:
        yield dw_session


async def get_dw_mysql_repository(
    databases: Databases,
    session: Annotated[AsyncSession, Depends(get_dw_session)],
) -> DWMySQLRepository:
    """基于请求级 Session 创建数仓仓储"""

    return DWMySQLRepository(
        session, database=databases.dw.config.database, settings=databases.settings
    )


async def get_column_qdrant_repository(
    version: Annotated[str, Depends(get_knowledge_version)],
) -> ColumnQdrantRepository:
    """创建字段向量检索仓储"""

    return ColumnQdrantRepository(qdrant_client_manager.client, version)


async def get_metric_qdrant_repository(
    version: Annotated[str, Depends(get_knowledge_version)],
) -> MetricQdrantRepository:
    """创建指标向量检索仓储"""

    return MetricQdrantRepository(qdrant_client_manager.client, version)


async def get_value_es_repository(
    version: Annotated[str, Depends(get_knowledge_version)],
) -> ValueESRepository:
    """创建字段取值全文检索仓储"""

    return ValueESRepository(es_client_manager.client, version=version)


async def get_query_service(
    databases: Databases,
    meta_mysql_repository: Annotated[
        MetaMySQLRepository, Depends(get_meta_mysql_repository)
    ],
    embedding_client: Annotated[EmbeddingClient, Depends(get_embedding_client)],
    dw_mysql_repository: Annotated[DWMySQLRepository, Depends(get_dw_mysql_repository)],
    column_qdrant_repository: Annotated[
        ColumnQdrantRepository, Depends(get_column_qdrant_repository)
    ],
    metric_qdrant_repository: Annotated[
        MetricQdrantRepository, Depends(get_metric_qdrant_repository)
    ],
    value_es_repository: Annotated[ValueESRepository, Depends(get_value_es_repository)],
    query_history_repository: Annotated[
        QueryHistoryRepository, Depends(get_query_history_repository)
    ],
    access: Annotated[QueryAccess | None, Depends(require_query_access)],
    version: Annotated[str, Depends(get_knowledge_version)],
) -> QueryService:
    """组装一次查询所需的业务服务"""

    # 只有显式开启演示模式时才使用 Demo；真实模式下依赖缺失应直接暴露错误。
    use_demo_mode = app_config.demo_mode

    # QueryService 只接收已经创建好的依赖对象，本身不关心这些对象来自 MySQL、Qdrant 还是 ES
    return QueryService(
        meta_mysql_repository=meta_mysql_repository,
        embedding_client=embedding_client,
        dw_mysql_repository=dw_mysql_repository,
        column_qdrant_repository=column_qdrant_repository,
        metric_qdrant_repository=metric_qdrant_repository,
        value_es_repository=value_es_repository,
        query_history_repository=query_history_repository,
        meta_session_factory=databases.meta.session_factory,
        demo_mode=use_demo_mode,
        access=access,
        knowledge_version=version,
        settings=databases.settings,
        source_generation=databases.source_generation,
    )
