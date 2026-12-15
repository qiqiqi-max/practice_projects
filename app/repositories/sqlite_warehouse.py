"""Read-only local order snapshots. Only server-compiled metric queries may run."""

import asyncio
import hashlib
import json
import re
import sqlite3
import time
from contextlib import closing

from app.conf.app_config import app_config, resolve_project_path
from app.conf.system_settings import SystemSettings, system_config
from app.repositories.mysql.dw.dw_mysql_repository import DWMySQLRepository


def local_sources():
    folder = resolve_project_path(app_config.local_data_dir) / "sources"
    return {
        path.stem: path
        for path in sorted(folder.glob("*.sqlite"))
        if path.is_file()
        and not path.is_symlink()
        and path.stem != "default"
        and re.fullmatch(r"[\w-]{1,48}", path.stem)
    }


class SnapshotWarehouse:
    template_only = True

    def __init__(self, path, *, settings: SystemSettings | None = None):
        self.settings = settings or system_config.current
        self.path = path.resolve()
        self.source_generation: str = self._compute_source_generation()
        self.schema = {}
        self.keys = {}

    def _compute_source_generation(self) -> str:
        try:
            stat = self.path.stat()
        except OSError as exc:
            raise ValueError("数据快照不可用，请重试") from exc
        identity = json.dumps(
            [
                str(self.path),
                stat.st_dev,
                stat.st_ino,
                stat.st_size,
                stat.st_mtime_ns,
                stat.st_ctime_ns,
            ],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return hashlib.sha256(f"sqlite:{identity}".encode("utf-8")).hexdigest()

    def _assert_source_generation(self):
        if self._compute_source_generation() != self.source_generation:
            raise ValueError("数据快照已变化，请重试")

    def _read(self, operation):
        with closing(
            sqlite3.connect(
                self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3
            )
        ) as db:
            self._assert_source_generation()
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA trusted_schema=OFF")
            deadline = time.monotonic() + self.settings.sql_timeout
            db.set_progress_handler(lambda: int(time.monotonic() > deadline), 10000)
            result = operation(db)
            self._assert_source_generation()
            return result

    async def get_schema_columns(self):
        def inspect(db):
            for table in ("fact_order", "dim_region", "dim_product"):
                cols = db.execute(f"PRAGMA table_info({table})").fetchall()
                self.schema[table] = {row["name"]: row["type"] for row in cols}
                primary = tuple(row["name"] for row in cols if row["pk"])
                self.keys[table] = [primary] if primary else []
            return self.schema

        return await asyncio.to_thread(self._read, inspect)

    async def get_join_schema(self):
        return self.keys, {
            (table, col): (kind.lower(), None)
            for table, cols in self.schema.items()
            for col, kind in cols.items()
        }

    @staticmethod
    def _sql(sql):
        statement = DWMySQLRepository._parse_read_only(sql)
        return statement.sql(dialect="sqlite")

    async def validate(self, sql):
        await asyncio.to_thread(
            self._read, lambda db: db.execute("EXPLAIN " + self._sql(sql)).fetchone()
        )

    async def run(self, sql):
        limit = self.settings.max_rows
        rows = await asyncio.to_thread(
            self._read, lambda db: db.execute(self._sql(sql)).fetchmany(limit + 1)
        )
        return [dict(row) for row in rows[:limit]], len(rows) > limit
