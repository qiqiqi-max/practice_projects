"""Describe the metric definitions and recognizable WHERE clauses in a result."""

from sqlglot import exp, parse_one
from sqlglot.optimizer.scope import Scope, build_scope

DATE_PARTS = {"year", "quarter", "month", "day"}


def _date_conditions(clause: exp.Expr, sources: dict) -> list[str]:
    clause = clause.unnest()
    if isinstance(clause, exp.And):
        return _date_conditions(clause.left, sources) + _date_conditions(
            clause.right, sources
        )
    columns = list(clause.find_all(exp.Column))
    if (
        columns
        and not clause.find(exp.Select)
        and clause.find(exp.Literal, exp.CurrentDate, exp.CurrentTimestamp)
        and all(
            column.name.casefold() == "date_id"
            or (
                column.name.casefold() in DATE_PARTS
                and (
                    (
                        isinstance(source := sources.get(column.table), exp.Table)
                        and source.name.casefold() == "dim_date"
                    )
                    or (
                        not column.table
                        and sum(
                            isinstance(source, exp.Table)
                            and source.name.casefold() == "dim_date"
                            for source in sources.values()
                        )
                        == 1
                    )
                )
            )
            for column in columns
        )
    ):
        return [clause.sql(dialect="mysql")]
    return []


def _date_filters(scope: Scope, seen: set[int]) -> list[str]:
    if id(scope) in seen:
        return []
    seen.add(id(scope))
    sources = {name: source for name, (_, source) in scope.selected_sources.items()}
    where = scope.expression.args.get("where")
    filters = _date_conditions(where.this, sources) if where else []
    for join in scope.expression.args.get("joins") or []:
        if not join.side and (condition := join.args.get("on")):
            filters.extend(_date_conditions(condition, sources))
    for child in (*sources.values(), *scope.union_scopes):
        if isinstance(child, Scope):
            filters.extend(_date_filters(child, seen))
    return filters


def result_context(sql: str, metrics: list[dict]) -> dict:
    scope = build_scope(parse_one(sql, read="mysql"))
    dates = _date_filters(scope, set()) if scope else []
    return {
        "metrics": [
            {
                key: metric[key]
                for key in ("name", "definition", "formula", "grain")
                if key in metric
            }
            for metric in metrics
        ],
        "date_filters": list(dict.fromkeys(dates)),
    }
