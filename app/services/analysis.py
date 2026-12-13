"""Server-owned continuation and evidence-based summaries for governed metrics."""

import re
from decimal import Decimal

from app.agent.metric_query import DIMENSIONS, NAMES, REGIONS
from app.services.query_clarification import ClarificationError
from app.services.regional_query import PERIOD


def render_question(spec):
    year, month = spec["start"] // 10000, spec["start"] // 100 % 100
    period = f"{year}年"
    if spec["width"] == 1:
        period += f"{month}月"
    elif spec["width"] == 3:
        period += f"第{(month - 1) // 3 + 1}季度"
    order = spec.get("order")
    suffix = ""
    if (
        order
        and spec.get("dimension")
        and not spec.get("comparison")
        and order["metric"] in spec["metrics"]
    ):
        suffix = (
            "，按"
            + order["metric"]
            + ("降序" if order["direction"] == "DESC" else "升序")
        )
    return (
        "统计"
        + period
        + (spec.get("region") or "")
        + ("各" + spec["dimension"] if spec.get("dimension") else "")
        + "的"
        + "和".join(spec["metrics"])
        + (spec.get("comparison") or "")
        + suffix
    )


def continue_analysis(history, answer, version, source):
    if not history:
        raise ClarificationError("找不到分析记录，请重新查询。", 404)
    context = history.result_context or {}
    if (
        history.status != "done"
        or context.get("knowledge_version") != version
        or context.get("source", "default") != source
    ):
        raise ClarificationError(
            "分析记录、数据源或知识库版本已变化，请重新查询。", 409
        )
    text = re.sub(r"\s+", "", answer).strip("。？！")
    spec = dict(context.get("analysis") or {})
    if spec:
        change = re.sub(r"^(?:请|只看|改为|换成|看看|查看|按|再看|加上)+", "", text)
        if change in {
            "同比",
            "同比分析",
            "和去年同期比较",
            "和去年同期比较一下",
            "与去年同期对比",
        }:
            spec["comparison"] = "同比"
        elif change in {"环比", "环比分析", "和上期比较", "和上期比较一下"}:
            spec["comparison"] = "环比"
        elif change in {"取消对比", "不对比"}:
            spec["comparison"] = None
        elif change.removesuffix("地区") in REGIONS:
            spec.update(region=change.removesuffix("地区"))
            if spec["dimension"] == "大区":
                spec["dimension"] = None
        elif change in {"全部地区", "全国"}:
            spec["region"] = None
        elif (
            dim := change.removesuffix("分组")
            .removesuffix("统计")
            .removeprefix("各")
            .replace("商品类别", "品类")
            .replace("地区", "大区")
        ) in DIMENSIONS:
            spec["dimension"] = dim
        elif change in {"汇总", "合计", "取消分组"}:
            spec["dimension"] = None
        elif PERIOD.fullmatch(change.lower()):
            question = render_question(spec)
            return PERIOD.sub(change, question, count=1)
        elif change.upper() in NAMES:
            name = change.upper()
            spec["metrics"] = (
                list(dict.fromkeys([*spec["metrics"], name]))
                if "加上" in text
                else [name]
            )
        else:
            spec = None
        if spec:
            return render_question(spec)
    previous = history.query
    query = f"原分析（{previous}），在此基础上{answer.strip()}"
    if len(query) > 500:
        raise ClarificationError("上下文超过 500 字，请新建分析或缩短问题。")
    return query


def comparisons(spec, rows, truncated):
    if truncated or not spec["comparison"]:
        return []
    groups = {}
    for row in rows:
        groups.setdefault(row.get(spec["dimension"]), {})[row["期间"]] = row
    results = []
    for group, periods in groups.items():
        for metric in spec["metrics"]:
            current = periods.get("本期", {}).get(metric)
            previous = periods.get("同期", periods.get("上期", {})).get(metric)
            rate = None
            if (
                current is not None
                and previous is not None
                and Decimal(str(previous)) > 0
            ):
                rate = float(
                    round((Decimal(str(current)) / Decimal(str(previous)) - 1) * 100, 2)
                )
            results.append(
                {
                    "group": group,
                    "metric": metric,
                    "current": None if current is None else str(current),
                    "previous": None if previous is None else str(previous),
                    "rate": rate,
                }
            )
    return results


def insights(spec, rows, truncated, changes=None):
    if truncated or not rows:
        return []
    dimension = spec["dimension"]
    comparison = spec["comparison"]
    notes = []
    if changes is None:
        changes = comparisons(spec, rows, truncated)
    for metric in spec["metrics"]:
        current = {
            row.get(dimension): row.get(metric)
            for row in rows
            if row.get("期间", "本期") == "本期"
        }
        if comparison:
            valid_rates = [
                entry
                for entry in changes
                if entry["metric"] == metric and entry["rate"] is not None
            ]
            if not valid_rates:
                notes.append(
                    f"{metric} 缺少有效的正数基期或本期值，无法计算{comparison}。"
                )
                continue
            for entry in sorted(
                valid_rates, key=lambda entry: abs(entry["rate"]), reverse=True
            )[:3]:
                notes.append(
                    f"{entry['group'] or ''} {metric} {comparison} {entry['rate']:+.2f}%（本期 {entry['current']}，基期 {entry['previous']}）。"
                )
        elif dimension:
            valid = [
                (key, Decimal(str(value)))
                for key, value in current.items()
                if value is not None
            ]
            if valid:
                key, value = max(valid, key=lambda item: item[1])
                notes.append(
                    f"{metric} 最高的{dimension}为 {key or '未标注'}，数值 {value}。"
                )
        elif current.get(None) is not None:
            notes.append(
                f"{spec['start']} 至 {spec['end']}（不含结束日），{metric} 为 {current[None]}。"
            )
    return notes
