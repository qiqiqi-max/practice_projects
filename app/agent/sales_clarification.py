"""Resolve only fully understood sales clarifications. Ambiguous edits stay with the model."""

import re
from datetime import date

from app.agent.metric_query import (
    AREA_PATTERN,
    GROUP_PATTERN,
    _build_aliases,
    _normalize_text,
    _resolve_metric,
    compile_metric_query,
)
from app.agent.query_assessment import QueryAssessment
from app.services.regional_query import PERIOD, period_bounds

VAGUE = re.compile("最近|这阵子|近段时间|前些天|这段时间")
RELATIVE = re.compile("今年|去年|本月|本季度|上个?月|上个?季度")
SALES = re.compile(
    "销售(?:情况|表现)?(?:怎么样|如何|咋样)?|卖得(?:咋样|怎么样)|表现如何"
)
METRIC = re.compile("销售总额|销售额|成交额|订单数|订单量|客单价|销量|gmv|aov")
CHANGE = re.compile("(?:不对,?)?(时间|地区|指标)?(?:改成|改为|换成)")
METRIC_CHOICES = ["销售额", "订单数", "销量", "客单价"]
TIME_QUESTION = "想看哪个时间段？"
METRIC_QUESTION = "想看哪个指标？销售额、订单数、销量还是客单价？"


def _slots(statements: list[str], catalog: dict) -> dict | None:
    """Consume every token; never discard an unknown filter, negation or comparison."""
    aliases = _build_aliases(catalog)
    slots = {}
    for i, statement in enumerate(statements):
        text = _normalize_text(statement).rstrip("。?!")
        text = re.sub(r"^(?:咱们|帮我|请|查询|统计|看看|只看|我看)+", "", text)
        while text:
            change = CHANGE.match(text)
            if change:
                text = text[change.end() :]
            if match := PERIOD.match(text):
                try:
                    period_bounds(match)
                except ValueError:
                    return None
                key = "时间"
            elif match := RELATIVE.match(text):
                key = "时间"
            elif match := AREA_PATTERN.match(text):
                key = "地区"
            elif match := GROUP_PATTERN.match(text):
                key = "分组"
            elif match := METRIC.match(text):
                if not _resolve_metric(match[0], aliases):
                    return None
                key = "指标"
            elif not i and (match := VAGUE.match(text)):
                key = "模糊时间"
            elif not i and (match := SALES.match(text)):
                key = "销售"
            else:
                return None
            if change and change[1] and change[1] != key:
                return None
            if key in slots and not change:
                return None
            slots[key] = match[0]
            text = text[match.end() :]
            if key == "分组":
                text = text.removeprefix("看")
            text = re.sub(
                r"^(?:的|,|是多少|有多少|多少|怎么样|如何|咋样|那边|顺便|帮我看下)+",
                "",
                text,
            )
        if not i and (
            len(slots.keys() & {"时间", "模糊时间"}) != 1
            or len(slots.keys() & {"指标", "销售"}) != 1
        ):
            return None
    return slots


def resolve_sales(
    statements: list[str], today: date, catalog: dict
) -> QueryAssessment | dict | None:
    """Only the trusted order template may execute the completed request."""
    if not any(pattern.search(statements[0]) for pattern in (VAGUE, SALES)):
        return None
    slots = _slots(statements, catalog)
    if not slots:
        return None
    # Only offer options backed by the verified physical columns and published metrics.
    columns = {col["id"] for table in catalog["tables"] for col in table["columns"]}
    supported = {
        metric["name"]
        for metric in catalog["metrics"]
        if metric.get("calculation")
        and metric.get("relevant_columns")
        and set(metric["relevant_columns"]) <= columns
    }
    aliases = _build_aliases(catalog)
    labels = [slots["指标"]] if "指标" in slots else METRIC_CHOICES
    if "fact_order.date_id" not in columns or any(
        _resolve_metric(label, aliases) not in supported for label in labels
    ):
        return None
    questions = []
    if "时间" not in slots:
        questions.append(TIME_QUESTION)
    if "指标" not in slots:
        questions.append(METRIC_QUESTION)
    if questions:
        known = "、".join(
            slots[key] for key in ("时间", "地区", "分组", "指标") if key in slots
        )
        return QueryAssessment(
            status="clarify",
            reason="ambiguous_query",
            message=f"已确认{known}，请补充其余条件。"
            if known
            else "请确认统计时间和销售指标。",
            questions=questions,
        )
    query = "".join(slots.get(key, "") for key in ("时间", "地区", "分组", "指标"))
    return compile_metric_query(query, today, catalog)


def sales_choices(assessment: QueryAssessment) -> dict[str, list[str]]:
    options = {}
    if TIME_QUESTION in assessment.questions:
        options["时间"] = ["本月", "上个月", "本季度", "上季度", "今年", "去年"]
    if METRIC_QUESTION in assessment.questions:
        options["指标"] = METRIC_CHOICES.copy()
    return options
