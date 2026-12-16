"""Run clarification scenarios on teaching metadata only, without SQL or history writes."""

import argparse
import asyncio
import re
from contextlib import closing
from types import SimpleNamespace

import httpx
from langchain_core.runnables import RunnableLambda

from app.agent.nodes.assess_query import assess_query
from app.clients.model_http import classify
from app.scripts.metric_benchmark import TeachingWarehouse, teaching_database
from app.services.query_clarification import continue_clarification

# Each step supplies user text, expected decision reason and required/forbidden
# patterns in the resolved question or the questions actually shown to the user.
TIME = "时间|期间|日期|哪年|多久|几天|几个月|时段|周期"
METRIC = "指标|销售额|订单数|销量|成交额|GMV|金额|件数"
GMV = "销售额|成交额|销售总额|GMV|成交金额|订单金额"
ORDERS = "订单总数|订单数|订单量|多少单|单量|订单笔数"
Q1 = "2025年?(?:第?[一1]季度|Q1|1[至到-]3月)"
EXTRA = "!同比|环比|是否.{0,6}(?:分组|对比|排序|筛选|按地区)"


def ask(text, *patterns):
    return (text, "ambiguous_query", EXTRA, *patterns)


def ok(text, *patterns):
    return (text, "clear", *patterns)


def formula(text):
    return (text, "undefined_metric", "口径|公式|计算")


def missing(text):
    return (text, "missing_data")


CASES = {
    "口语": [
        [ok("华东那边上个月出了多少单？", "华东", ORDERS)],
        [ok("帮我瞅瞅2025年一共卖了多少钱", GMV)],
        [ok("去年一共卖出多少件商品呀", "销量|件数|数量|多少件")],
        [ok("2025年第一季度每单平均花多少钱？", "客单价|AOV|每单|平均订单")],
        [ok("给我看看华北2025年3月有多少笔订单", "华北", ORDERS)],
        [ok("把所有年份的订单一共多少笔算一下", ORDERS)],
        [ok("2025年哪些品牌销售额排前三？", "品牌", GMV)],
        [ok("最近30天一共卖了多少钱？", GMV)],
        [ok("2025年第一季度按会员等级看订单量呗", "会员等级", ORDERS)],
        [ok("帮忙查下2025年各省份的成交额吧", "省", GMV)],
    ],
    "时间": [
        [ask(text, TIME)]
        for text in (
            "最近的销售额是多少",
            "这阵子订单数有多少",
            "近段时间华东销量怎么样",
            "前些天的成交额帮我看下",
            "这段时间客单价是多少",
        )
    ],
    "指标": [
        [ask(text, METRIC)]
        for text in (
            "2025年各大区表现如何",
            "上个月华北卖得咋样",
            "今年销售情况怎么样",
            "2025年3月哪个品牌卖得最好",
            "去年各品类的销售表现如何",
        )
    ],
    "口径": [
        [formula(f"统计2025年的{name}")]
        for name in ("复购率", "利润", "ROI", "毛利率", "LTV")
    ],
    "缺数据": [
        [missing(text)]
        for text in (
            "2025年每个商品的平均评价星级是多少",
            "列出每笔订单的实际退款金额",
            "列出每笔订单的发货时间和签收时间",
            "列出各商品当前的库存数量",
            "显示每个商品的评价原文",
        )
    ],
    "多轮": [
        [
            ask("咱们最近卖得咋样？", TIME, METRIC),
            ask("2025年第一季度", METRIC, "!时间范围|哪段时间"),
            ok("销售额", Q1, GMV),
        ],
        [
            ask("最近华东销售情况如何", TIME, METRIC),
            ok("2025年第一季度销售额，地区改成华北", Q1, GMV, "华北", "!华东"),
        ],
        [
            ask("最近销售怎么样", TIME, METRIC),
            ok("2025年第一季度的订单数，按品类分组", Q1, ORDERS, "品类|类别"),
        ],
        [formula("帮我算一下2025年的复购率"), formula("就是复购率啊")],
        [formula("看一下今年利润"), missing("利润等于销售额减去采购成本")],
        [
            ask("最近的订单数是多少", TIME),
            ok("2025年第一季度，按品牌看", Q1, "品牌", ORDERS),
        ],
        [
            ask("最近销售怎么样", TIME, METRIC),
            ask("我看销量", TIME, "!哪个指标|哪项指标"),
            ok("2025年第一季度", Q1, "销量|件数"),
        ],
        [
            ask("最近的销售额", TIME),
            ok("2025年3月，不对改成2025年4月", "2025年0?4月", "!3月", GMV),
        ],
        [
            ask("2025年华东销售情况如何", METRIC),
            ok("只看订单数", "2025", "华东", ORDERS),
        ],
        [
            ask("最近的GMV是多少", TIME),
            ok("2025年第一季度，指标改成订单数", Q1, ORDERS, "!" + GMV),
        ],
    ],
}


def check(step, decision):
    _, reason, *patterns = step
    if decision["reason"] != reason:
        return f"预期 {reason}，实际 {decision['reason']}"
    questions = decision["questions"]
    if len(questions) > 2:
        return "超过两个追问"
    text = "".join(questions)
    if reason == "clear":
        text = (
            decision["resolved_query"]
            + " "
            + " ".join(m["name"] for m in decision["metrics"])
        )
    text = "".join(text.split())
    for pattern in patterns:
        if bool(re.search(pattern.removeprefix("!"), text, re.I)) == pattern.startswith(
            "!"
        ):
            return f"不符合 {pattern}"
    return ""


async def scenario(steps, runtime):
    context = None
    for index, step in enumerate(steps, 1):
        query = step[0]
        result = await assess_query(
            {"query": query, "clarification_context": context}, runtime
        )
        decision = result["assessment"]
        issue = check(step, decision)
        if issue:
            return f"第{index}轮 {issue} {decision['questions'] or decision['resolved_query'] or decision['message']}"
        if index < len(steps):
            saved = SimpleNamespace(
                status=decision["status"],
                response={
                    **decision,
                    "clarification_context": context
                    or {"original_query": query, "turns": []},
                },
            )
            context = continue_clarification(saved, steps[index][0])
    return ""


class NeedsModel(Exception):
    pass


def offline_model(_):
    raise NeedsModel


async def run(group, offline=False):
    gate = asyncio.Semaphore(3)
    stop = asyncio.Event()
    with closing(teaching_database()) as db:
        warehouse = TeachingWarehouse(db)
        runtime = SimpleNamespace(
            context={
                "meta_mysql_repository": warehouse,
                "dw_mysql_repository": warehouse,
            },
            stream_writer=lambda event: None,
        )

        if offline:
            runtime.context["llm"] = RunnableLambda(offline_model)

        async def evaluate(label, steps):
            async with gate:
                if stop.is_set():
                    return None
                try:
                    issue = await scenario(steps, runtime)
                except NeedsModel:
                    print(label, "跳过（需要模型）")
                    return None
                except httpx.HTTPError as exc:
                    issue = classify(exc)[0]
                    if issue in {"model_quota", "model_config"}:
                        stop.set()
                except RuntimeError as exc:
                    issue = type(exc.__cause__ or exc).__name__
                print(label, issue or "通过", flush=True)
                return not issue

        jobs = [
            evaluate(f"{name}-{i}", steps)
            for name, cases in CASES.items()
            if not group or name == group
            for i, steps in enumerate(cases, 1)
        ]
        results = await asyncio.gather(*jobs)
        print(
            f"通过 {results.count(True)}，未通过 {results.count(False)}，跳过 {results.count(None)}",
            "因模型配置或额度问题提前停止" if stop.is_set() else "",
        )
        return not stop.is_set() and any(results) and False not in results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--group", choices=CASES)
    parser.add_argument("--offline", action="store_true", help="跳过需要访问模型的场景")
    options = parser.parse_args()
    raise SystemExit(0 if asyncio.run(run(options.group, options.offline)) else 1)
