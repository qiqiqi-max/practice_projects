"""
问数历史 MySQL 仓储

负责新增、更新和读取 `query_history` 记录。
"""

from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import Connection, desc, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.conf.system_settings import MAX_QUERY_TIMEOUT_SECONDS
from app.core.query_access import QueryAccess, history_owner
from app.entities.query_history import QueryHistory, QueryHistorySummary
from app.models.query_history import QueryHistoryMySQL
from app.repositories.mysql.meta.schema import ensure_nullable_columns
from app.services.result_summary import count_result_rows

# 删除保护必须覆盖配置允许的最长查询，否则合法长执行会被误判为中断并删除。
RUNNING_DELETE_GRACE_SECONDS = MAX_QUERY_TIMEOUT_SECONDS + 60


def ensure_query_history_columns(connection: Connection) -> list[str]:
    """给已存在的 query_history 表补齐后来新增的可空列，返回本次补上的列名。

    create(checkfirst=True) 只会建新表，不会给旧表加列，所以启动时在这里做一次轻量迁移。
    """
    table = QueryHistoryMySQL.__table__
    added = ensure_nullable_columns(connection, table)
    for index in table.indexes:
        if index.name == "ix_query_history_owner_scope_updated":
            index.create(connection, checkfirst=True)
    return added


def history_scope_filters(access: QueryAccess | None = None):
    return tuple(
        getattr(QueryHistoryMySQL, key) == value
        for key, value in history_owner(access).items()
    )


class QueryHistoryRunningError(Exception):
    """查询记录仍在运行，不能删除"""


class QueryHistoryRepository:
    """封装查询历史的持久化操作"""

    def __init__(self, session: AsyncSession, access: QueryAccess | None = None):
        self.session = session
        self.access = access

    async def _get_owned(self, history_id: str) -> QueryHistoryMySQL | None:
        result = await self.session.execute(
            select(QueryHistoryMySQL).where(
                QueryHistoryMySQL.id == history_id,
                *history_scope_filters(self.access),
            )
        )
        return result.scalar_one_or_none()

    @staticmethod
    def _json_safe(value: Any) -> Any:
        """把数据库结果转换为 JSON 列可保存的基础类型。"""
        if isinstance(value, Decimal):
            return float(value)
        if isinstance(value, datetime):
            return value.isoformat()
        if isinstance(value, list):
            return [QueryHistoryRepository._json_safe(item) for item in value]
        if isinstance(value, tuple):
            return [QueryHistoryRepository._json_safe(item) for item in value]
        if isinstance(value, dict):
            return {
                str(key): QueryHistoryRepository._json_safe(item)
                for key, item in value.items()
            }
        return value

    async def create(self, history_id: str, query: str) -> QueryHistory:
        """创建一条运行中的问数记录"""

        model = QueryHistoryMySQL(
            id=history_id,
            query=query,
            status="running",
            summary="连接中...",
            row_count=0,
            updated_at=datetime.now(),
            **history_owner(self.access),
        )
        self.session.add(model)
        await self.session.commit()
        await self.session.refresh(model)
        return self.to_entity(model)

    async def mark_done(
        self,
        history_id: str,
        result: object,
        summary: str,
        sql: str | None = None,
        *,
        result_context: dict | None = None,
    ):
        """把问数记录标记为成功，并保存结构化结果和执行的 SQL"""

        model = await self._get_owned(history_id)
        if not model:
            return

        model.status = "done"
        model.summary = summary
        model.result = self._json_safe(result)
        model.row_count = count_result_rows(result)
        model.error = None
        model.response = None
        model.result_context = result_context
        model.sql = sql
        model.updated_at = datetime.now()
        try:
            await self.session.commit()
        except Exception:
            await self.session.rollback()
            raise

    async def mark_error(self, history_id: str, message: str, sql: str | None = None):
        """把问数记录标记为失败，sql 为空时保留已有值"""

        model = await self._get_owned(history_id)
        if not model:
            return

        model.status = "error"
        model.summary = message
        model.error = message
        model.response = None
        model.result_context = None
        if sql is not None:
            model.sql = sql
        model.updated_at = datetime.now()
        try:
            await self.session.commit()
        except Exception:
            await self.session.rollback()
            raise

    async def mark_response(self, history_id: str, response: dict):
        """Persist a useful business reply without inventing a table or an error."""
        if response.get("status") not in {"clarify", "unsupported"}:
            raise ValueError("仅允许保存待补充或数据不足的业务回复")
        model = await self._get_owned(history_id)
        if not model:
            return
        model.status = response["status"]
        model.summary = response["message"]
        model.response = self._json_safe(response)
        model.result_context = None
        model.result = None
        model.sql = None
        model.error = None
        model.row_count = 0
        model.updated_at = datetime.now()
        try:
            await self.session.commit()
        except Exception:
            await self.session.rollback()
            raise

    async def review(
        self,
        history_id: str,
        *,
        helpful: bool | None = None,
        approved: bool | None = None,
    ):
        row = (
            await self.session.execute(
                select(QueryHistoryMySQL)
                .where(
                    QueryHistoryMySQL.id == history_id,
                    *history_scope_filters(self.access),
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if not row or row.status != "done":
            return False
        context = {"metrics": [], "date_filters": [], **(row.result_context or {})}
        if helpful is not None:
            context["helpful"] = helpful
            if not helpful:
                context["approved"] = False
        if approved is not None:
            if self.access or (
                approved
                and (
                    not row.sql
                    or not context.get("knowledge_version")
                    or context.get("source", "default") != "default"
                    or context.get("helpful") is False
                )
            ):
                return False
            context["approved"] = approved
        row.result_context = context
        await self.session.commit()
        return True

    async def approved_examples(self, version: str, source_generation: str | None):
        if self.access or not version or not source_generation:
            return []
        history = QueryHistoryMySQL
        rows = await self.session.execute(
            select(history.sql, history.result_context)
            .where(
                *history_scope_filters(),
                history.status == "done",
                history.result_context["approved"].as_boolean().is_(True),
                history.result_context["knowledge_version"].as_string() == version,
                history.result_context["source_generation"].as_string()
                == source_generation,
                history.result_context["source"].as_string() == "default",
            )
            .order_by(desc(history.updated_at))
            .limit(24)
        )
        return [
            (sql, ctx)
            for sql, ctx in rows.all()
            if ctx.get("source", "default") == "default" and ctx.get("approved") is True
        ]

    async def delete(self, history_id: str, *, now: datetime | None = None) -> bool:
        """删除指定的查询历史记录，仍在运行的记录不允许删除。"""
        model = await self._get_owned(history_id)
        if not model:
            return False
        # 合法查询最长可运行 1800 秒；保护窗口覆盖完整时长和收尾时间。
        # updated_at 缺失时按新记录处理，宁可暂时拒绝删除也不能误删有效运行。
        current = now or datetime.now()
        updated_at = model.updated_at or current
        stale_before = current - timedelta(seconds=RUNNING_DELETE_GRACE_SECONDS)
        if model.status == "running" and updated_at >= stale_before:
            raise QueryHistoryRunningError(history_id)
        await self.session.delete(model)
        await self.session.commit()
        return True

    async def mark_stale_running(self, *, startup_time: datetime | None = None) -> int:
        """将服务启动前遗留的运行记录标记为失败。"""
        boundary = startup_time or datetime.now()
        result = await self.session.execute(
            update(QueryHistoryMySQL)
            .where(
                QueryHistoryMySQL.status == "running",
                QueryHistoryMySQL.updated_at < boundary,
            )
            .values(
                status="error",
                summary="查询已中断，请重新发起。",
                error="服务重启或连接中断",
            )
        )
        await self.session.commit()
        return result.rowcount or 0

    async def mark_interrupted(self, history_id: str) -> bool:
        """把客户端中途断开的运行记录标记为已停止，已结束的记录保持不变。"""
        result = await self.session.execute(
            update(QueryHistoryMySQL)
            .where(
                QueryHistoryMySQL.id == history_id,
                QueryHistoryMySQL.status == "running",
                *history_scope_filters(self.access),
            )
            .values(
                # 停止与执行失败区分开，不属于错误，error 字段保持为空
                status="stopped",
                summary="已停止本次查询。",
                error=None,
                updated_at=datetime.now(),
            )
        )
        await self.session.commit()
        return bool(result.rowcount)

    async def list_recent(self, limit: int = 20) -> list[QueryHistorySummary]:
        """只查询列表展示所需列，避免加载历史结果 JSON 和 SQL。"""

        result = await self.session.execute(
            select(
                QueryHistoryMySQL.id,
                QueryHistoryMySQL.query,
                QueryHistoryMySQL.status,
                QueryHistoryMySQL.summary,
                QueryHistoryMySQL.row_count,
                QueryHistoryMySQL.error,
                QueryHistoryMySQL.created_at,
                QueryHistoryMySQL.updated_at,
            )
            .where(*history_scope_filters(self.access))
            .order_by(desc(QueryHistoryMySQL.updated_at), desc(QueryHistoryMySQL.id))
            .limit(limit)
        )
        return [QueryHistorySummary(**row) for row in result.mappings().all()]

    async def get_by_id(self, history_id: str) -> QueryHistory | None:
        """按需读取单条记录的结果与 SQL。"""
        model = await self._get_owned(history_id)
        return self.to_entity(model) if model is not None else None

    @staticmethod
    def to_entity(model: QueryHistoryMySQL) -> QueryHistory:
        """ORM 模型转应用实体"""

        return QueryHistory(
            id=model.id,
            query=model.query,
            status=model.status,
            summary=model.summary,
            result=model.result,
            row_count=model.row_count,
            error=model.error,
            sql=model.sql,
            response=model.response,
            result_context=model.result_context,
            created_at=model.created_at,
            updated_at=model.updated_at,
        )
