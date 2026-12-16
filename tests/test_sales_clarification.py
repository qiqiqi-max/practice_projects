"""Exercise the real preflight and server-owned conversation without a provider."""

import asyncio
from contextlib import closing
from datetime import date
from types import SimpleNamespace

import pytest
from langchain_core.runnables import RunnableLambda

from app.agent.graph import graph
from app.agent.nodes.assess_query import assess_query
from app.agent.sales_clarification import resolve_sales
from app.scripts.clarification_benchmark import CASES, scenario
from app.scripts.metric_benchmark import TeachingWarehouse, teaching_database


@pytest.fixture
def runtime():
    with closing(teaching_database()) as db:
        warehouse = TeachingWarehouse(db)

        def unexpected(_):
            pytest.fail("Unexpected model call")

        yield SimpleNamespace(
            context={
                "meta_mysql_repository": warehouse,
                "dw_mysql_repository": warehouse,
                "llm": RunnableLambda(unexpected),
            },
            stream_writer=lambda _: None,
        )


@pytest.mark.parametrize(
    "steps",
    [
        *CASES["时间"],
        *[CASES["指标"][i] for i in (0, 1, 2, 4)],
        *[steps for i, steps in enumerate(CASES["多轮"]) if i not in (3, 4)],
    ],
)
def test_sales_dialogue(runtime, steps):
    assert asyncio.run(scenario(steps, runtime)) == ""


def test_partial_answer_keeps_only_pending_choices(runtime):
    events = []
    runtime.stream_writer = events.append
    ctx = {
        "original_query": "最近华东销售怎么样",
        "turns": [
            {
                "answer": "2025年第一季度",
                "questions": ["本月还是上个月？", "哪项指标？"],
            }
        ],
    }
    result = asyncio.run(
        assess_query({"query": "2025年第一季度", "clarification_context": ctx}, runtime)
    )
    assert "sql" not in result
    assert list(events[-1]["choices"]) == ["指标"]
    assert "华东" in events[-1]["message"] and "2025年第一季度" in events[-1]["message"]


def test_final_answer_runs_template_with_revised_region(runtime):
    ctx = {
        "original_query": "最近华东销售怎么样",
        "turns": [
            {"questions": ["时间和指标？"], "answer": "2025年第一季度"},
            {"questions": ["哪个指标？"], "answer": "销售额，地区改为华北"},
        ],
    }

    async def run():
        return [
            e
            async for e in graph.astream(
                input={
                    "query": ctx["turns"][-1]["answer"],
                    "clarification_context": ctx,
                },
                context=runtime.context,
                stream_mode="custom",
            )
        ]

    events = asyncio.run(run())
    assert events[-1]["type"] == "result"
    assert events[-1]["data"] == [{"GMV": 41099.5}]
    assert "华东" not in events[-1]["sql"]


@pytest.mark.parametrize(
    "turns",
    [
        ["最近30天的销售额"],
        ["最近销售怎么样", "2025年第一季度销售额，不含退款"],
        ["最近华东销售怎么样", "去年销售额和订单数"],
        ["最近销售怎么样", "2025年3月和4月的销量"],
        ["最近的利润"],
        ["最近的销量", "2025年13月"],
        ["最近销售怎么样", "今年销量同比"],
        ["最近销售怎么样", "按品牌取前十"],
        ["最近的订单数", "上月华东华北"],
        ["最近华东销量", "今年，不要华东"],
        ["最近销量", "今年，地区改为订单数"],
    ],
)
def test_uncertain_or_unsupported_text_falls_back_intact(runtime, turns):
    catalog = runtime.context["meta_mysql_repository"].catalog
    assert resolve_sales(turns, date(2026, 1, 2), catalog) is None


def test_no_template_on_ambiguous_metric_alias(runtime):
    catalog = runtime.context["meta_mysql_repository"].catalog
    catalog["metrics"][-1]["alias"].append("销售额")
    assert resolve_sales(["最近销售额", "上个月"], date.today(), catalog) is None


@pytest.mark.parametrize(
    "missing", ["date_id", "order_amount", "order_id", "order_quantity"]
)
def test_missing_physical_column_does_not_offer_unavailable_choices(runtime, missing):
    catalog = runtime.context["meta_mysql_repository"].catalog
    order = next(t for t in catalog["tables"] if t["name"] == "fact_order")
    order["columns"] = [col for col in order["columns"] if col["name"] != missing]
    assert resolve_sales(["最近销售怎么样"], date.today(), catalog) is None


def test_all_quick_choices_round_trip(runtime):
    events = []
    runtime.stream_writer = events.append
    question = "咱们最近卖得咋样？"
    asyncio.run(assess_query({"query": question}, runtime))
    choices = events[-1]["choices"]
    assert len(events[-1]["questions"]) == 2
    for period in choices["时间"]:
        for metric in choices["指标"]:
            ctx = {
                "original_query": question,
                "turns": [
                    {
                        "questions": events[-1].get("questions", []),
                        "answer": f"{period}，{metric}",
                    }
                ],
            }
            result = asyncio.run(
                assess_query(
                    {"query": ctx["turns"][0]["answer"], "clarification_context": ctx},
                    runtime,
                )
            )
            assert result["assessment"]["status"] == "ready"
            assert len(result["analysis_spec"]["metrics"]) == 1
