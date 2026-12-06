"""Approved natural-language entry points for department-scoped regional metrics."""

import re
import unicodedata
from dataclasses import dataclass
from datetime import date

from app.conf.metric_calculation import MetricCalculation
from app.core.query_access import QueryAccess

REGIONAL_EXAMPLE = "统计 2025 年第一季度各大区的 GMV 和订单数"
PERIOD = re.compile(r"([0-9]{4})年(?:第?([一二三四1-4])季度|q([1-4])|([0-9]{1,2})月)?")
METRIC_NAMES = {
    "gmv": "GMV",
    "销售额": "GMV",
    "销售总额": "GMV",
    "成交额": "GMV",
    "成交总额": "GMV",
    "订单数": "订单数",
    "订单量": "订单数",
}
METRIC = re.compile("|".join(sorted(METRIC_NAMES, key=len, reverse=True)))
QUERY_WORDS = re.compile(
    r"请帮我|帮我|统计|查询|查看|计算|汇总|展示|分别|各大区|按大区|大区|以及|请|的|和|与|及|、|[。,.!?？！，]"
)
PUBLISHED_DEFINITIONS = {
    "GMV": ("sum", ["fact_order.order_amount"]),
    "订单数": ("count_distinct", ["fact_order.order_id"]),
}


class RegionalQuestionError(ValueError):
    def __init__(self, *, needs_period: bool = False):
        self.needs_period = needs_period
        super().__init__(
            "请补充一个明确的统计年份、季度或月份。"
            if needs_period
            else f"试点支持按授权大区汇总 GMV 和订单数，例如「{REGIONAL_EXAMPLE}」。"
        )


@dataclass(frozen=True)
class RegionalPlan:
    metrics: tuple[str, ...]
    start_date_id: int
    end_date_id: int


def _date_id(day: date) -> int:
    return day.year * 10000 + day.month * 100 + day.day


def _period_bounds(match: re.Match) -> tuple[int, int]:
    year, quarter_cn, quarter_en, month = match.groups()
    year = int(year)
    quarter = quarter_cn or quarter_en
    if quarter:
        start_month = ("一二三四1234".index(quarter) % 4) * 3 + 1
        width = 3
    elif month:
        start_month = int(month)
        width = 1
    else:
        start_month = 1
        width = 12
    start = date(year, start_month, 1)
    end_year, zero_based_month = divmod(start_month + width - 1, 12)
    end = date(year + end_year, zero_based_month + 1, 1)
    return _date_id(start), _date_id(end)


def parse_regional_question(statements: list[str]) -> RegionalPlan:
    normalized = [
        re.sub(r"\s+", "", unicodedata.normalize("NFKC", text).casefold())
        for text in statements
    ]
    question = "。".join(normalized)
    metrics = tuple(
        dict.fromkeys(METRIC_NAMES[name] for name in METRIC.findall(question))
    )
    remaining = QUERY_WORDS.sub("", METRIC.sub("", PERIOD.sub("", question)))
    if not metrics or remaining:
        raise RegionalQuestionError()
    most_recent = next(
        (statement for statement in reversed(normalized) if PERIOD.search(statement)),
        "",
    )
    try:
        periods = {_period_bounds(match) for match in PERIOD.finditer(most_recent)}
    except ValueError:
        periods = set()
    if len(periods) != 1:
        raise RegionalQuestionError(needs_period=True)
    start, end = periods.pop()
    return RegionalPlan(metrics=metrics, start_date_id=start, end_date_id=end)


async def regional_events(
    statements: list[str], access: QueryAccess, meta_repository, warehouse, telemetry
):
    try:
        plan = parse_regional_question(statements)
    except RegionalQuestionError as exc:
        message = str(exc)
        yield {
            "type": "assessment",
            "status": "clarify" if exc.needs_period else "unsupported",
            "reason": "ambiguous_query" if exc.needs_period else "missing_data",
            "message": message,
            "questions": [message] if exc.needs_period else [],
            "missing_information": []
            if exc.needs_period
            else ["超出试点指标或统计范围"],
        }
        return

    step = "执行SQL"
    yield {"type": "progress", "step": step, "status": "running"}
    with telemetry.phase("run_regional_query"):
        catalog = {
            metric["name"]: metric
            for metric in await meta_repository.get_published_metrics()
        }
        projections = {}
        definitions = []
        for name in plan.metrics:
            metric = catalog.get(name, {})
            calculation = MetricCalculation.model_validate(
                metric.get("calculation") or {}
            )
            columns = metric.get("relevant_columns")
            if (calculation.operation, columns) != PUBLISHED_DEFINITIONS[name]:
                raise ValueError("已发布的试点指标口径需要管理员核对")
            projections[name] = calculation.formula(columns, table_alias="f")
            definitions.append(
                {
                    "name": name,
                    "definition": metric["description"],
                    "formula": calculation.formula(columns),
                    "grain": calculation.grain,
                }
            )

        rows, truncated, sql = await warehouse.run_regional_metrics(
            projections,
            region_ids=access.region_ids,
            start_date_id=plan.start_date_id,
            end_date_id=plan.end_date_id,
        )
    yield {"type": "progress", "step": step, "status": "success"}
    yield {
        "type": "result",
        "data": rows,
        "truncated": truncated,
        "sql": sql,
        "result_context": {
            "metrics": definitions,
            "date_filters": [f"{plan.start_date_id} ≤ 日期 < {plan.end_date_id}"],
            "department": access.department_name,
        },
    }
