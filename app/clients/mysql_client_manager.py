"""
MySQL 客户端管理器

统一创建和管理项目中的异步 MySQL 客户端，当前项目会同时连接两套 MySQL
一套是保存结构化元数据的 meta 数据库，一套是模拟教学数仓的 dw 数据库
模块对外提供可复用的客户端管理器和 session 工厂
方便脚本入口 服务层和仓储层按统一方式访问数据库
"""

import asyncio
import hashlib
import json
from contextlib import asynccontextmanager
from dataclasses import dataclass

import anyio
from sqlalchemy import URL, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    async_sessionmaker,
    create_async_engine,
)

from app.conf.app_config import DBConfig, app_config
from app.conf.system_settings import PoolOptions, SystemSettings, system_config
from app.core.log import logger


@dataclass
class MySQLPool:
    config: DBConfig
    engine: AsyncEngine | None = None
    session_factory: async_sessionmaker | None = None
    users: int = 0
    retired: bool = False

    async def retire(self):
        self.retired = True
        if self.users or self.engine is None:
            return
        with anyio.CancelScope(shield=True):
            try:
                await self.engine.dispose()
            except Exception as exc:
                # Never surface a driver error (or credentials) after a successful swap.
                logger.warning("关闭旧数据库连接池失败 ({})", type(exc).__name__)


class MySQLClientManager:
    """Keep a stable handle while replacing the whole pool on the API loop."""

    def __init__(self, config: DBConfig, *, is_meta: bool = False):
        self.is_meta = is_meta
        self.pool = MySQLPool(config)

    @property
    def config(self):
        return self.pool.config

    @property
    def engine(self):
        return self.pool.engine

    @property
    def session_factory(self):
        return self.pool.session_factory

    @session_factory.setter
    def session_factory(self, value):
        self.pool.session_factory = value

    def _get_url(self) -> URL:
        """
        拼接 MySQL 异步连接地址
        mysql+aiomysql 表示：连接 MySQL，并使用 aiomysql 作为异步驱动
        """
        return URL.create(
            "mysql+aiomysql",
            username=self.config.user,
            password=self.config.password,
            host=self.config.host,
            port=self.config.port,
            database=self.config.database,
            query={"charset": "utf8mb4"},
        )

    def init(self, options: PoolOptions | None = None):
        options = options or system_config.current.pools
        engine = create_async_engine(
            self._get_url(),
            pool_size=options.meta_size if self.is_meta else options.dw_size,
            max_overflow=options.max_overflow,
            pool_timeout=options.wait_seconds,
            connect_args={"connect_timeout": 5},
        )
        self.pool = MySQLPool(
            self.config,
            engine,
            async_sessionmaker(engine, autoflush=True, expire_on_commit=False),
        )

    async def close(self):
        await self.pool.retire()


@dataclass(frozen=True)
class DatabaseSnapshot:
    meta: MySQLPool
    dw: MySQLPool
    settings: SystemSettings

    @property
    def source_generation(self) -> str:
        config = self.dw.config
        identity = json.dumps(
            [config.host.strip().casefold(), config.port, config.database],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return hashlib.sha256(f"mysql:{identity}".encode("utf-8")).hexdigest()


@asynccontextmanager
async def pin_databases():
    """Lease both pools together until all sessions and SSE cleanup have finished."""
    snapshot = DatabaseSnapshot(
        meta_mysql_client_manager.pool,
        dw_mysql_client_manager.pool,
        system_config.current,
    )
    pools = (snapshot.meta, snapshot.dw)
    for pool in pools:
        pool.users += 1
    try:
        yield snapshot
    finally:
        for pool in pools:
            pool.users -= 1
            if pool.retired and not pool.users:
                await pool.retire()


# 一套连元数据库，一套连数仓模拟库
# 后续由不同 repository 按职责分别使用
meta_mysql_client_manager = MySQLClientManager(app_config.db_meta, is_meta=True)
dw_mysql_client_manager = MySQLClientManager(app_config.db_dw)

if __name__ == "__main__":
    dw_mysql_client_manager.init()

    async def test():
        """执行一次简单查询，验证 MySQL 连接与结果结构"""
        async with dw_mysql_client_manager.session_factory() as session:
            sql = "select * from fact_order limit 10"
            result = await session.execute(text(sql))
            # mappings().fetchall() 会把结果转成“按列名访问”的行对象列表
            rows = result.mappings().fetchall()
            print(type(rows))
            print(type(rows[0]))
            print(rows[0]["order_id"])

    asyncio.run(test())
