"""The supported calculations for governed warehouse metrics."""

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

FIELD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z_][A-Za-z0-9_]*")


class MetricCalculation(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    operation: Literal["sum", "count_distinct", "sum_per_distinct"]
    grain: str = Field(min_length=1, max_length=128)
    decimal_places: int | None = Field(default=None, ge=0, le=8, strict=True)

    def formula(self, columns: list[str], table_alias: str | None = None) -> str:
        expected = 2 if self.operation == "sum_per_distinct" else 1
        if (
            len(columns) != expected
            or not all(FIELD.fullmatch(column) for column in columns)
            or len({column.split(".")[0] for column in columns}) != 1
        ):
            raise ValueError(f"{self.operation} 需要同一张表的 {expected} 个有序字段")
        if table_alias is not None:
            columns = [f"{table_alias}.{column.split('.')[1]}" for column in columns]
        if self.operation == "count_distinct":
            return f"COUNT(DISTINCT {columns[0]})"
        sql = f"SUM({columns[0]})"
        if self.operation == "sum_per_distinct":
            sql += f" / NULLIF(COUNT(DISTINCT {columns[1]}), 0)"
        if self.decimal_places is not None:
            sql = f"ROUND({sql}, {self.decimal_places})"
        return sql
