"""Additive upgrades for existing metadata tables."""

from sqlalchemy import Connection, Table, inspect, text

from app.models.metric_info import MetricInfoMySQL


def ensure_nullable_columns(connection: Connection, table: Table) -> list[str]:
    existing = {
        column["name"] for column in inspect(connection).get_columns(table.name)
    }
    preparer = connection.dialect.identifier_preparer
    added = []
    for column in table.columns:
        if column.name in existing:
            continue
        if not column.nullable:
            raise RuntimeError(f"{table.name} 缺少非空列 {column.name}，请手动迁移")
        column_type = column.type.compile(dialect=connection.dialect)
        connection.execute(
            text(
                f"ALTER TABLE {preparer.quote(table.name)} "
                f"ADD COLUMN {preparer.quote(column.name)} {column_type}"
            )
        )
        added.append(column.name)
    return added


def ensure_metric_columns(connection: Connection) -> list[str]:
    table = MetricInfoMySQL.__table__
    if not inspect(connection).has_table(table.name):
        return []
    return ensure_nullable_columns(connection, table)
