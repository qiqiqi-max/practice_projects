"""Approved natural-language entry points for department-scoped regional metrics."""

import re
import unicodedata
from dataclasses import dataclass
from datetime import date

from app.core.query_access import QueryAccess
from app.services.pilot_metric_contract import (
    EXPECTED_CALCULATIONS,
    regional_projections,
)
from app.services.query_clarification import ClarificationError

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


def period_bounds(match: re.Match) -> tuple[int, int]:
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
        periods = {period_bounds(match) for match in PERIOD.finditer(most_recent)}
    except ValueError:
        periods = set()
    if len(periods) != 1:
        raise RegionalQuestionError(needs_period=True)
    start, end = periods.pop()
    return RegionalPlan(metrics=metrics, start_date_id=start, end_date_id=end)


def continue_regional_period(history, answer: str, version: str | None) -> str:
    if history is None:
        raise ClarificationError("找不到关联的查询记录。", 404)
    context = history.result_context or {}
    if history.status != "done" or context.get("knowledge_version") != version:
        raise ClarificationError("原结果已不可用于继续分析，请重新查询。", 409)
    metrics = [metric.get("name") for metric in context.get("metrics", [])]
    period = re.sub(r"\s+", "", unicodedata.normalize("NFKC", answer).casefold())
    period = re.sub(r"^[，,。 ]*(?:改为|改成|调整为)", "", period).strip("。，,")
    if not metrics or any(metric not in EXPECTED_CALCULATIONS for metric in metrics):
        raise ClarificationError("原记录不是可续问的企业试点指标。", 409)
    try:
        match = PERIOD.fullmatch(period)
        if match is None:
            raise ValueError("expected one reporting period")
        period_bounds(match)
    except ValueError as exc:
        raise ClarificationError(
            "企业续问仅支持修改为明确的年份、季度或月份。", 422
        ) from exc
    return f"统计{period}各大区的" + "和".join(metrics)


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
        catalog = await meta_repository.get_published_metrics()
        projections, definitions = regional_projections(catalog, plan.metrics)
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
