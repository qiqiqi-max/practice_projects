"""Idempotent metadata upgrades and runtime schema checks."""

from sqlalchemy import Connection, inspect

from app.models.knowledge_catalog import KnowledgeCatalogMySQL
from app.models.metric_info import MetricInfoMySQL
from app.models.query_history import QueryHistoryMySQL
from app.repositories.mysql.meta.query_history_repository import (
    ensure_query_history_columns,
)
from app.repositories.mysql.meta.schema import ensure_metric_columns


def upgrade_metadata_schema(connection: Connection) -> dict[str, list[str]]:
    QueryHistoryMySQL.__table__.create(connection, checkfirst=True)
    KnowledgeCatalogMySQL.__table__.create(connection, checkfirst=True)
    return {
        "query_history": ensure_query_history_columns(connection),
        "metric_info": ensure_metric_columns(connection),
    }


def check_metadata_schema(connection: Connection) -> None:
    inspector = inspect(connection)
    for model in (QueryHistoryMySQL, MetricInfoMySQL, KnowledgeCatalogMySQL):
        name = model.__tablename__
        if not inspector.has_table(name):
            raise RuntimeError(
                f"元数据库缺少 {name}，请运行 python -m app.scripts.migrate_meta"
            )
        existing = {column["name"] for column in inspector.get_columns(name)}
        if not set(model.__table__.columns.keys()) <= existing:
            raise RuntimeError(
                f"{name} 需要升级，请运行 python -m app.scripts.migrate_meta"
            )
    history_indexes = {
        index["name"]
        for index in inspector.get_indexes(QueryHistoryMySQL.__tablename__)
    }
    if "ix_query_history_owner_scope_updated" not in history_indexes:
        raise RuntimeError(
            "查询历史缺少归属索引，请运行 python -m app.scripts.migrate_meta"
        )
