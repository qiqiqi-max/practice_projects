"""
数仓 MySQL 仓储

这一层对应文档里的 DW Repository，职责是到真实数仓中补齐配置文件里
没有显式维护的信息，例如字段类型和字段示例值。Service 层只关心
“需要哪些信息”，具体怎样查数仓由仓储层统一封装
SQL 生成闭环中的数据库环境读取 SQL 校验和最终查询执行也集中放在这里
"""

import re

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlglot import exp, parse
from sqlglot.errors import ParseError

from app.conf.system_settings import SystemSettings, system_config


class DWMySQLRepository:
    """负责查询数仓真实表结构和字段样例值"""

    async def get_schema_columns(self) -> dict[str, dict[str, str]]:
        """Inspect only the currently connected business database."""
        result = await self.session.execute(
            text(
                "SELECT TABLE_NAME AS table_name, COLUMN_NAME AS column_name, DATA_TYPE AS data_type "
                "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
                "ORDER BY TABLE_NAME, ORDINAL_POSITION"
            )
        )
        schema: dict[str, dict[str, str]] = {}
        for row in result.mappings().all():
            schema.setdefault(row["table_name"], {})[row["column_name"]] = row[
                "data_type"
            ]
        return schema

    async def get_join_schema(
        self,
    ) -> tuple[
        dict[str, list[tuple[str, ...]]], dict[tuple[str, str], tuple[str, str | None]]
    ]:
        """Read physical unique keys and comparison types from the current schema."""
        result = await self.session.execute(
            text(
                "SELECT TABLE_NAME AS table_name, INDEX_NAME AS index_name, COLUMN_NAME AS column_name, "
                "SEQ_IN_INDEX AS key_position, NULL AS column_type, NULL AS collation_name "
                "FROM information_schema.STATISTICS WHERE TABLE_SCHEMA = DATABASE() AND NON_UNIQUE = 0 "
                "UNION ALL SELECT TABLE_NAME, NULL, COLUMN_NAME, NULL, COLUMN_TYPE, COLLATION_NAME "
                "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
                "ORDER BY table_name, index_name, key_position"
            )
        )
        indexes: dict[tuple[str, str], list[str | None]] = {}
        types = {}
        for row in result.mappings():
            if row["index_name"] is None:
                types[(row["table_name"].casefold(), row["column_name"].casefold())] = (
                    row["column_type"].casefold(),
                    row["collation_name"],
                )
                continue
            indexes.setdefault(
                (row["table_name"].casefold(), row["index_name"]), []
            ).append(row["column_name"])
        keys: dict[str, list[tuple[str, ...]]] = {}
        for (table, _), columns in indexes.items():
            if columns and None not in columns:
                keys.setdefault(table, []).append(
                    tuple(column.casefold() for column in columns)
                )
        return keys, types

    def __init__(
        self,
        session: AsyncSession,
        *,
        database: str | None = None,
        settings: SystemSettings | None = None,
    ):
        self.settings = settings or system_config.current
        self.session = session
        self.database = database

    @staticmethod
    def _quote_identifier(identifier: str) -> str:
        """校验并引用 MySQL 标识符，避免动态表名和字段名注入。"""
        if not isinstance(identifier, str) or not re.fullmatch(
            r"[A-Za-z_][A-Za-z0-9_]*", identifier
        ):
            raise ValueError(f"非法数据库标识符：{identifier}")
        return f"`{identifier}`"

    @staticmethod
    def _validate_limit(limit: int) -> int:
        """限制元数据抽样规模，避免异常参数造成无界查询。"""
        if not isinstance(limit, int) or not 1 <= limit <= 100_000:
            raise ValueError("limit 必须是 1 到 100000 之间的整数")
        return limit

    @staticmethod
    def _parse_read_only(sql: str) -> exp.Query:
        """解析 SQL，只允许单条只读查询，包括 UNION 等集合查询。"""
        normalized = sql.strip()
        if not normalized:
            raise ValueError("只允许执行单条只读 SELECT 查询")
        try:
            statements = parse(normalized, read="mysql")
        except ParseError as exc:
            raise ValueError("SQL 解析失败") from exc
        statement = statements[0] if len(statements) == 1 else None
        # exp.Query 覆盖 SELECT、UNION/INTERSECT/EXCEPT 和带括号的查询
        if not isinstance(statement, exp.Query):
            raise ValueError("只允许执行单条只读 SELECT 查询")
        # 子查询里的锁定子句同样会加锁，需要在整棵语法树中查找
        if statement.find(exp.Lock) or statement.find(exp.Into):
            raise ValueError("不允许使用锁定或导出数据的 SELECT 语法")
        return statement

    @staticmethod
    def _ensure_read_only(sql: str) -> str:
        """只允许单条只读查询，避免模型输出修改数据的语句。"""
        return DWMySQLRepository._parse_read_only(sql).sql(dialect="mysql")

    @staticmethod
    def _apply_row_limit(statement: exp.Query, max_rows: int) -> exp.Query:
        """把最外层 LIMIT 收紧到 max_rows，已有更小的 LIMIT 保持不变。"""
        limit = statement.args.get("limit")
        current = limit.expression if limit is not None else None
        if (
            isinstance(current, exp.Literal)
            and current.is_int
            and int(current.this) <= max_rows
        ):
            return statement
        # MySQL 的 LIMIT offset, count 中 offset 是独立参数，这里不受影响
        statement.set("limit", exp.Limit(expression=exp.Literal.number(max_rows)))
        return statement

    @staticmethod
    def _apply_execution_timeout(statement: exp.Query, timeout_ms: int) -> exp.Query:
        """在首个 SELECT 上加 MAX_EXECUTION_TIME 提示，只作用于本条语句。"""
        select = statement
        # UNION 的提示写在最左侧 SELECT 上，带括号的查询需要先拆开
        while not isinstance(select, exp.Select):
            select = select.this
        select.set(
            "hint",
            exp.Hint(
                expressions=[
                    exp.Anonymous(
                        this="MAX_EXECUTION_TIME",
                        expressions=[exp.Literal.number(timeout_ms)],
                    )
                ]
            ),
        )
        return statement

    async def get_column_types(self, table_name: str) -> dict[str, str]:
        """查询整张表的字段类型，作为 ColumnInfo.type 的真实来源"""
        sql = f"show columns from {self._quote_identifier(table_name)}"
        result = await self.session.execute(text(sql))
        result_dict = result.mappings().fetchall()
        return {row["Field"]: row["Type"] for row in result_dict}

    async def get_column_values(
        self, table_name: str, column_name: str, limit: int = 10
    ) -> list:
        """抽样查询字段示例值，供元数据入库和后续检索链路复用"""
        table = self._quote_identifier(table_name)
        column = self._quote_identifier(column_name)
        safe_limit = self._validate_limit(limit)
        sql = f"select distinct {column} from {table} limit {safe_limit}"
        result = await self.session.execute(text(sql))
        return [row[0] for row in result.fetchall()]

    async def get_db_info(self):
        """读取当前数仓数据库的方言和版本，供 SQL 生成提示词使用"""

        sql = "select version()"
        result = await self.session.execute(text(sql))
        version = result.scalar()

        # dialect 来自 SQLAlchemy 当前绑定的数据库方言，例如 mysql
        dialect = self.session.bind.dialect.name
        return {"dialect": dialect, "version": version}

    async def validate(self, sql: str):
        """用 EXPLAIN 让数据库提前解析 SQL，发现语法 表名 字段名等错误"""
        sql = f"explain {self._ensure_read_only(sql)}"
        result = await self.session.execute(text(sql))
        if result is not None:
            estimates = [
                int(row["rows"])
                for row in result.mappings()
                if row.get("rows") is not None
            ]
            return sum(estimates) if estimates else None

    async def run(self, sql: str) -> tuple[list[dict], bool]:
        """执行最终 SQL，返回字典列表形式的结果行，以及结果是否被行数上限截断"""
        max_rows = self.settings.max_rows
        statement = self._parse_read_only(sql)
        # 上限多放一行用于判断截断：只有确实取到第 max_rows + 1 行才算被截断，
        # 用户自己的 LIMIT 不超过 max_rows 时保持原样，结果本身不会超过上限
        statement = self._apply_row_limit(statement, max_rows + 1)
        statement = self._apply_execution_timeout(
            statement, self.settings.sql_timeout * 1000
        )
        result = await self.session.execute(text(statement.sql(dialect="mysql")))
        rows = [dict(row) for row in result.mappings().fetchall()]
        return rows[:max_rows], len(rows) > max_rows

    async def run_regional_metrics(
        self,
        projections: dict[str, str],
        *,
        region_ids: tuple[str, ...],
        start_date_id: int,
        end_date_id: int,
    ) -> tuple[list[dict], bool, str]:
        """Execute only the pilot's approved regional aggregation with bound scope."""
        if not region_ids:
            raise ValueError("当前账号没有授权大区")
        names = {"GMV", "订单数"}
        if not projections or not projections.keys() <= names:
            raise ValueError("当前试点指标不受支持")
        metric_columns = ", ".join(
            f"{formula} AS `{name}`" for name, formula in projections.items()
        )
        sql = (
            f"SELECT /*+ MAX_EXECUTION_TIME({self.settings.sql_timeout * 1000}) */ "
            f"r.region_name AS `大区`, {metric_columns}, "
            "MAX(r.name_count) AS __region_name_count\n"
            "FROM fact_order f JOIN (\n"
            "  SELECT region_id, MIN(region_name) AS region_name, COUNT(DISTINCT region_name) AS name_count\n"
            "  FROM dim_region WHERE region_id IN :authorized_region_ids GROUP BY region_id\n"
            ") r ON f.region_id = r.region_id\n"
            "WHERE f.region_id IN :authorized_region_ids\n"
            "  AND f.date_id >= :start_date_id AND f.date_id < :end_date_id\n"
            "GROUP BY r.region_name ORDER BY r.region_name\n"
            f"LIMIT {self.settings.max_rows + 1}"
        )
        statement = text(sql).bindparams(
            bindparam("authorized_region_ids", expanding=True)
        )
        result = await self.session.execute(
            statement,
            {
                "authorized_region_ids": region_ids,
                "start_date_id": start_date_id,
                "end_date_id": end_date_id,
            },
        )
        rows = [dict(row) for row in result.mappings().fetchall()]
        for row in rows:
            if row.pop("__region_name_count") != 1:
                raise ValueError("授权地区的名称映射不一致")
        return rows[: self.settings.max_rows], len(rows) > self.settings.max_rows, sql
