"""Prove that joined relations cannot multiply a metric's input rows."""

from collections import defaultdict

from sqlglot import exp
from sqlglot.optimizer.scope import Scope

type UniqueKeys = dict[str, list[tuple[str, ...]]]
type ColumnTypes = dict[tuple[str, str], tuple[str, str | None]]


def _keys(source, physical: UniqueKeys) -> list[tuple[str, ...]]:
    if isinstance(source, exp.Table):
        return physical.get(source.name.casefold(), [])
    if not isinstance(source, Scope) or not isinstance(source.expression, exp.Select):
        return []
    query = source.expression
    projections = query.selects
    names = source.outer_columns or query.named_selects
    if len(names) != len(projections) or len(set(names)) != len(names):
        return []
    if (distinct := query.args.get("distinct")) and not distinct.args.get("on"):
        return [tuple(names)] if names else []
    group = query.args.get("group")
    if group and not any(
        group.args.get(key) for key in ("rollup", "cube", "grouping_sets")
    ):
        outputs = {
            projection.unalias(): name for projection, name in zip(projections, names)
        }
        if group.expressions and all(item in outputs for item in group.expressions):
            return [tuple(outputs[item] for item in group.expressions)]
    if group is None and len(source.selected_sources) == 1:
        alias, (_, base) = next(iter(source.selected_sources.items()))
        if isinstance(base, exp.Table):
            forwarded = {
                column.name.casefold(): name
                for projection, name in zip(projections, names)
                if isinstance(column := projection.unalias(), exp.Column)
                and column.table == alias
            }
            return [
                tuple(forwarded[column] for column in key)
                for key in physical.get(base.name.casefold(), [])
                if all(column in forwarded for column in key)
            ]
    return []


def _equalities(condition: exp.Expr | None):
    if condition is None:
        return
    condition = condition.unnest()
    if isinstance(condition, exp.And):
        yield from _equalities(condition.left)
        yield from _equalities(condition.right)
    elif isinstance(condition, exp.EQ):
        yield condition.left.unnest(), condition.right.unnest()


def _column_type(
    scope: Scope, column: exp.Column, types: ColumnTypes
) -> tuple[str, str | None] | None:
    source = scope.sources.get(column.table)
    if isinstance(source, exp.Table):
        return types.get((source.name.casefold(), column.name.casefold()))
    if isinstance(source, Scope) and isinstance(source.expression, exp.Select):
        names = source.outer_columns or source.expression.named_selects
        if names.count(column.name) == 1:
            inner = source.expression.selects[names.index(column.name)].unalias()
            if isinstance(inner, exp.Column):
                base = source.sources.get(inner.table)
                if isinstance(base, exp.Table):
                    return types.get((base.name.casefold(), inner.name.casefold()))
    return None


def _literal_matches(source: exp.Literal, target: tuple[str, str | None]) -> bool:
    data_type, collation = target
    if source.is_string:
        return collation is not None and data_type.startswith(("char", "varchar"))
    return source.is_int and data_type.partition("(")[0].split()[0] in {
        "int",
        "integer",
        "tinyint",
        "smallint",
        "mediumint",
        "bigint",
    }


def preserves_grain(
    scope: Scope, measure_alias: str, physical: UniqueKeys, types: ColumnTypes
) -> bool:
    sources = {alias: source for alias, (_, source) in scope.selected_sources.items()}
    if measure_alias not in sources:
        return False
    if len(sources) == 1:
        return True

    bindings: dict[tuple[str, str], set[str | None]] = defaultdict(set)
    for join in scope.expression.args.get("joins") or []:
        if join.side not in {"", "LEFT"} or not join.args.get("on"):
            return False
        for left, right in _equalities(join.args["on"]):
            for target, source in ((left, right), (right, left)):
                if not isinstance(target, exp.Column) or target.table not in sources:
                    continue
                if join.side == "LEFT" and target.table != join.this.alias_or_name:
                    continue
                key = (target.table, target.name.casefold())
                target_type = _column_type(scope, target, types)
                if target_type is None:
                    continue
                if isinstance(source, exp.Literal) and _literal_matches(
                    source, target_type
                ):
                    bindings[key].add(None)
                elif (
                    isinstance(source, exp.Column)
                    and source.table in sources
                    and source.table != target.table
                    and _column_type(scope, source, types) == target_type
                ):
                    bindings[key].add(source.table)

    determined = {measure_alias, None}
    pending = set(sources) - {measure_alias}
    while pending:
        resolved = {
            alias
            for alias in pending
            if any(
                all(bindings[(alias, column.casefold())] & determined for column in key)
                for key in _keys(sources[alias], physical)
            )
        }
        if not resolved:
            return False
        determined.update(resolved)
        pending.difference_update(resolved)
    return True
