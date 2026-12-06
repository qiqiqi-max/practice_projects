"""Read and write versioned catalog snapshots without changing legacy tables."""

from copy import deepcopy
from dataclasses import asdict

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.entities.column_info import ColumnInfo
from app.entities.metric_info import MetricInfo
from app.entities.table_info import TableInfo
from app.models.knowledge_catalog import KnowledgeCatalogMySQL
from app.repositories.mysql.meta.meta_mysql_repository import MetaMySQLRepository


class VersionedMetaRepository(MetaMySQLRepository):
    def __init__(self, session: AsyncSession, version: str):
        super().__init__(session)
        self.version = version
        self._document: dict | None = None

    async def save_catalog(
        self,
        tables: list[TableInfo],
        columns: list[ColumnInfo],
        metrics: list[MetricInfo],
    ) -> None:
        document = {
            "tables": {table.id: asdict(table) for table in tables},
            "columns": {column.id: asdict(column) for column in columns},
            "metrics": [asdict(metric) for metric in metrics],
        }
        async with self.session.begin():
            self.session.add_all(
                [KnowledgeCatalogMySQL(version=self.version, document=document)]
            )

    async def _load_catalog(self) -> dict:
        if self._document is None:
            result = await self.session.execute(
                select(KnowledgeCatalogMySQL.document).where(
                    KnowledgeCatalogMySQL.version == self.version
                )
            )
            document = result.scalar_one_or_none()
            if document is None:
                raise RuntimeError("知识库版本缺少元数据目录")
            self._document = document
        return self._document

    async def get_published_metrics(self, *, optional: bool = False) -> list[dict]:
        catalog = await self._load_catalog()
        return deepcopy(catalog["metrics"])

    async def get_query_catalog(self) -> dict:
        catalog = await self._load_catalog()
        tables = {
            key: {**value, "columns": []} for key, value in catalog["tables"].items()
        }
        for column in catalog["columns"].values():
            tables[column["table_id"]]["columns"].append(column)
        return deepcopy(
            {"tables": list(tables.values()), "metrics": catalog["metrics"]}
        )

    async def get_column_info_by_id(self, id: str) -> ColumnInfo | None:
        row = (await self._load_catalog())["columns"].get(id)
        return ColumnInfo(**deepcopy(row)) if row is not None else None

    async def get_table_info_by_id(self, id: str) -> TableInfo | None:
        row = (await self._load_catalog())["tables"].get(id)
        return TableInfo(**row) if row is not None else None

    async def get_key_columns_by_table_id(self, table_id: str) -> list[ColumnInfo]:
        catalog = await self._load_catalog()
        return [
            ColumnInfo(**deepcopy(column))
            for column in catalog["columns"].values()
            if column["table_id"] == table_id
            and column["role"] in {"primary_key", "foreign_key"}
        ]
