"""
`query_history` ORM 模型

保存每次自然语言问数的运行记录，供前端展示最近分析和排查失败原因。
"""

from datetime import datetime

from sqlalchemy import DateTime, Index, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import JSON

from app.models.base import Base


class QueryHistoryMySQL(Base):
    """问数历史表对应的 ORM 模型"""

    __tablename__ = "query_history"
    __table_args__ = (
        Index(
            "ix_query_history_owner_scope_updated",
            "owner_id",
            "department_id",
            "scope_key",
            "updated_at",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, comment="记录编号")
    query: Mapped[str] = mapped_column(Text, nullable=False, comment="用户问题")
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        comment="运行状态(running/done/error/stopped/clarify/unsupported)",
    )
    summary: Mapped[str | None] = mapped_column(Text, comment="结果摘要")
    result: Mapped[dict | list | None] = mapped_column(JSON, comment="结构化查询结果")
    row_count: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False, comment="结果行数"
    )
    error: Mapped[str | None] = mapped_column(Text, comment="错误信息")
    # 新增列：已有表由 lifespan 启动时的 ensure_query_history_columns 自动补齐
    sql: Mapped[str | None] = mapped_column(Text, comment="最终执行或最后校验的 SQL")
    response: Mapped[dict | None] = mapped_column(
        JSON, nullable=True, comment="信息缺失说明、追问及可信补充上下文"
    )
    result_context: Mapped[dict | None] = mapped_column(
        JSON, comment="本次执行采用的指标口径与日期筛选"
    )
    owner_id: Mapped[str | None] = mapped_column(String(64), comment="查询拥有者")
    department_id: Mapped[str | None] = mapped_column(
        String(64), comment="查询所属部门"
    )
    scope_key: Mapped[str | None] = mapped_column(
        String(64), comment="提交查询时的数据范围"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, comment="创建时间"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        server_default=func.now(),
        onupdate=func.now(),
        index=True,
        nullable=False,
        comment="更新时间",
    )
