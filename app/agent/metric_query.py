"""Compile unambiguous order aggregates against the current verified catalog."""

import re
import unicodedata
from datetime import date

from app.agent.query_assessment import (
    MetricUse,
    QueryAssessment,
    confirmed_plan,
    validate_assessment,
)
from app.services.regional_query import PERIOD, period_bounds

REGIONS = ("华东", "华北", "华南", "西南", "华中", "东北", "西北")
DIMENSIONS = {
    "大区": ("dim_region", "region_id", "region_name"),
    "省份": ("dim_region", "region_id", "province"),
    "品类": ("dim_product", "product_id", "category"),
    "品牌": ("dim_product", "product_id", "brand"),
}
NAMES = {"GMV", "AOV", "销量", "订单数"}
GROUP_PATTERN = re.compile(
    r"(?:按|各)(大区|地区|省份|商品类别|品类|品牌)(?:维度)?(?:(?:进行|来)?(?:分组|统计|汇总))?"
)
AREA_PATTERN = re.compile("(" + "|".join(REGIONS) + ")(?:地区|大区)?")


def _shift(bound: int, months: int) -> int:
    year, month = divmod(bound // 10000 * 12 + bound // 100 % 100 - 1 - months, 12)
    return year * 10000 + (month + 1) * 100 + 1


def _normalize_text(value: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", value).casefold())


def _remove_span(text: str, start: int, end: int) -> str:
    if start > 0 and text[start - 1] == ",":
        return text[: start - 1] + text[end:]
    if end < len(text) and text[end] == ",":
        return text[:start] + text[end + 1 :]
    return text[:start] + text[end:]


def _build_aliases(catalog: dict) -> dict[str, set[str]]:
    aliases: dict[str, set[str]] = {}
    for metric in catalog["metrics"]:
        for label in (metric["name"], *metric.get("alias", [])):
            if normalized := _normalize_text(label):
                aliases.setdefault(normalized, set()).add(metric["name"])
    return aliases


def _resolve_metric(token: str, aliases: dict[str, set[str]]) -> str | None:
    if not token:
        return None
    normalized = token.replace("平均订单金额(aov)", "aov")
    matches = aliases.get(normalized, set())
    if len(matches) != 1 or not matches <= NAMES:
        return None
    return next(iter(matches))


def parse_request(query: str, today: date, catalog: dict) -> dict | None:
    text = _normalize_text(query).rstrip("。?!")
    text = re.sub(r"^(?:请|帮我|查询|查看|统计|计算|汇总|展示)+", "", text)
    if not text or text.startswith(",") or text.endswith(","):
        return None
    prev_month_year, prev_month_zero = divmod(today.year * 12 + today.month - 2, 12)
    prev_quarter_year, prev_quarter_zero = divmod(
        today.year * 4 + (today.month - 1) // 3 - 1, 4
    )
    text = text.replace("今年", f"{today.year}年").replace(
        "去年", f"{today.year - 1}年"
    )
    text = text.replace("本月", f"{today.year}年{today.month}月").replace(
        "本季度", f"{today.year}年第{(today.month - 1) // 3 + 1}季度"
    )
    text = re.sub(r"上个?月", f"{prev_month_year}年{prev_month_zero + 1}月", text)
    text = re.sub(
        r"上个?季度",
        f"{prev_quarter_year}年第{prev_quarter_zero + 1}季度",
        text,
    )
    period = PERIOD.search(text)
    if not period:
        return None
    try:
        start, end = period_bounds(period)
    except ValueError:
        return None
    if start < 10000101:
        return None
    text = _remove_span(text, period.start(), period.end())
    if PERIOD.search(text):
        return None
    text = re.sub(r"^的?(?:统计|查询|查看|汇总)?", "", text)
    dimension = None
    region = None
    text = text.replace("商品品类", "品类")
    group = GROUP_PATTERN.search(text)
    if group:
        dimension = {"地区": "大区", "商品类别": "品类"}.get(group[1], group[1])
        text = _remove_span(text, group.start(), group.end())
        if GROUP_PATTERN.search(text):
            return None
    area = AREA_PATTERN.search(text)
    if area:
        region = area[1]
        text = _remove_span(text, area.start(), area.end())
        if AREA_PATTERN.search(text):
            return None
    text = re.sub(r"^的?(?:统计|查询|查看|汇总)?", "", text)
    aliases = _build_aliases(catalog)
    order = None
    if sort := re.search(
        r",?(?:并)?按(?:照)?([^,]+?)(从高到低|由高到低|从低到高|由低到高|降序|升序)(?:排序|排列)?$",
        text,
    ):
        if not dimension:
            return None
        metric_name = _resolve_metric(sort[1], aliases)
        if not metric_name:
            return None
        order = {
            "metric": metric_name,
            "direction": "DESC"
            if sort[2] in ("从高到低", "由高到低", "降序")
            else "ASC",
        }
        text = text[: sort.start()]
    comparison = None
    if match := re.search(r",?(同比|环比)(?:对比|比较|变化)?$", text):
        comparison = match[1]
        text = text[: match.start()]
    text = re.sub(r"(?:是多少|多少|是多少呢)$", "", text).strip("的")
    names = []
    for token in re.split("以及|和|与|及|、|,", text):
        metric_name = _resolve_metric(token, aliases)
        if not metric_name:
            return None
        names.append(metric_name)
    if order and (order["metric"] not in names or comparison):
        return None
    if len(names) != len(set(names)):
        return None
    width = 1 if period[4] else 3 if period[2] or period[3] else 12
    return dict(
        metrics=names,
        start=start,
        end=end,
        width=width,
        dimension=dimension,
        region=region,
        comparison=comparison,
        **({"order": order} if order else {}),
    )


def compile_metric_query(query: str, today: date, catalog: dict) -> dict | None:
    spec = parse_request(query, today, catalog)
    if not spec:
        return None
    uses = []
    for name in spec["metrics"]:
        matches = [item for item in catalog["metrics"] if item["name"] == name]
        if len(matches) != 1 or not matches[0].get("calculation"):
            return None
        metric = matches[0]
        columns = metric["relevant_columns"]
        if not columns or any(not col.startswith("fact_order.") for col in columns):
            return None
        uses.append(
            MetricUse(
                name=name,
                metric_id=metric["id"],
                source="configured",
                definition=metric["description"],
                required_columns=columns,
            )
        )
    required = ["fact_order.date_id"]
    joins = {}
    dimension = spec["dimension"]
    label = None
    for dim in filter(None, [dimension, "大区" if spec["region"] else None]):
        table, key, field = DIMENSIONS[dim]
        required.extend([f"fact_order.{key}", f"{table}.{key}", f"{table}.{field}"])
        joins[table] = f" JOIN {table} ON {table}.{key} = fact_order.{key}"
        if dim == dimension:
            label = f"{table}.{field}"
    assessment = validate_assessment(
        QueryAssessment(
            status="ready",
            reason="clear",
            resolved_query=query,
            required_tables=["fact_order", *joins],
            required_columns=required,
            metrics=uses,
        ),
        catalog,
        [query],
    )
    if assessment.status != "ready":
        return None
    plan = confirmed_plan(assessment.model_dump(), catalog)
    projection = [f"{item['formula']} AS `{item['name']}`" for item in plan["metrics"]]
    if label:
        projection.insert(0, f"{label} AS `{dimension}`")

    def select(start, end, period=""):
        fields = ([f"'{period}' AS `期间`"] if period else []) + projection
        sql = f"SELECT {', '.join(fields)} FROM fact_order" + "".join(joins.values())
        sql += f" WHERE fact_order.date_id >= {start} AND fact_order.date_id < {end}"
        if region := spec["region"]:
            sql += f" AND dim_region.region_name = '{region}'"
        if label:
            sql += f" GROUP BY {label}"
        return sql

    start, end = spec["start"], spec["end"]
    if comparison := spec["comparison"]:
        shift = 12 if comparison == "同比" else spec["width"]
        sql = (
            select(start, end, "本期")
            + " UNION ALL "
            + select(
                _shift(start, shift),
                _shift(end, shift),
                "同期" if comparison == "同比" else "上期",
            )
        )
    else:
        sql = select(start, end)
        if label:
            order = spec.get("order")
            prefix = f"`{order['metric']}` {order['direction']}, " if order else ""
            sql += f" ORDER BY {prefix}{label}"
    return dict(
        assessment=assessment.model_dump(),
        sql=sql,
        analysis_spec=spec,
        table_infos=[
            table
            for table in catalog["tables"]
            if table["name"] in plan["required_tables"]
        ],
    )
