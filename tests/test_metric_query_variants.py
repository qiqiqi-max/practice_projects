import asyncio
import copy
import sqlite3
from contextlib import closing
from datetime import date

import pytest
from langchain_core.callbacks import AsyncCallbackHandler

from app.agent.graph import graph
from app.agent.metric_query import compile_metric_query
from app.agent.nodes import assess_query as assess_query_node
from app.core.query_metrics import QueryMetrics
from app.scripts.metric_benchmark import (
    TeachingWarehouse,
    run_benchmark,
    teaching_database,
)

GMV_SQL = "ROUND(SUM(f.order_amount),2)"
ORDER_SQL = "COUNT(DISTINCT f.order_id)"
AOV_SQL = "ROUND(SUM(f.order_amount)*1.0/NULLIF(COUNT(DISTINCT f.order_id),0),2)"
QTY_SQL = "SUM(f.order_quantity)"


class OfflineGuard(AsyncCallbackHandler):
    raise_error = True
    run_inline = True

    async def on_chat_model_start(self, *args, **kwargs):
        raise RuntimeError("离线回归不允许调用模型")


@pytest.fixture
def warehouse():
    with closing(teaching_database()) as db:
        yield TeachingWarehouse(db)


def _build_variant_cases(db: sqlite3.Connection) -> list[dict]:
    specs = [
        (
            "variant-q1-brand-gmv-desc",
            "按品牌统计2025年第一季度销售额，按销售额降序",
            ["品牌", "GMV"],
            f"SELECT p.brand, {GMV_SQL} AS gmv FROM fact_order f "
            "JOIN dim_product p ON f.product_id=p.product_id "
            "WHERE f.date_id BETWEEN 20250101 AND 20250331 "
            "GROUP BY p.brand ORDER BY gmv DESC, p.brand ASC",
        ),
        (
            "variant-jan-region-orders-asc",
            "2025年1月各地区订单量，按订单量从低到高排序",
            ["大区", "订单数"],
            f"SELECT r.region_name, {ORDER_SQL} AS orders FROM fact_order f "
            "JOIN dim_region r ON f.region_id=r.region_id "
            "WHERE f.date_id BETWEEN 20250101 AND 20250131 "
            "GROUP BY r.region_name ORDER BY orders ASC, r.region_name ASC",
        ),
        (
            "variant-jan-category-gmv-aov-asc",
            "2025年1月各品类销售额和客单价，按客单价升序",
            ["品类", "GMV", "AOV"],
            f"SELECT p.category, {GMV_SQL} AS gmv, {AOV_SQL} AS aov FROM fact_order f "
            "JOIN dim_product p ON f.product_id=p.product_id "
            "WHERE f.date_id BETWEEN 20250101 AND 20250131 "
            "GROUP BY p.category ORDER BY aov ASC, p.category ASC",
        ),
        (
            "variant-jan-gmv-group-brand",
            "统计2025年1月的销售额，按品牌分组",
            ["品牌", "GMV"],
            f"SELECT p.brand, {GMV_SQL} AS gmv FROM fact_order f "
            "JOIN dim_product p ON f.product_id=p.product_id "
            "WHERE f.date_id BETWEEN 20250101 AND 20250131 "
            "GROUP BY p.brand ORDER BY p.brand ASC",
        ),
        (
            "variant-jan-gmv-orders-region-desc",
            "2025年1月销售额和订单量，按地区汇总，按订单量降序",
            ["大区", "GMV", "订单数"],
            f"SELECT r.region_name, {GMV_SQL} AS gmv, {ORDER_SQL} AS orders "
            "FROM fact_order f JOIN dim_region r ON f.region_id=r.region_id "
            "WHERE f.date_id BETWEEN 20250101 AND 20250131 "
            "GROUP BY r.region_name ORDER BY orders DESC, r.region_name ASC",
        ),
        (
            "variant-jan-brand-gmv-asc-tie",
            "2025年1月各品牌销售额，按销售额升序",
            ["品牌", "GMV"],
            f"SELECT p.brand, {GMV_SQL} AS gmv FROM fact_order f "
            "JOIN dim_product p ON f.product_id=p.product_id "
            "WHERE f.date_id BETWEEN 20250101 AND 20250131 "
            "GROUP BY p.brand ORDER BY gmv ASC, p.brand ASC",
        ),
        (
            "variant-q1-category-qty-amount-desc",
            "按商品类别统计2025年第一季度销量和成交额，按成交额从高到低",
            ["品类", "销量", "GMV"],
            f"SELECT p.category, {QTY_SQL} AS qty, {GMV_SQL} AS gmv FROM fact_order f "
            "JOIN dim_product p ON f.product_id=p.product_id "
            "WHERE f.date_id BETWEEN 20250101 AND 20250331 "
            "GROUP BY p.category ORDER BY gmv DESC, p.category ASC",
        ),
    ]
    return [
        {
            "id": case_id,
            "question": question,
            "type": "result",
            "ordered": True,
            "columns": columns,
            "reference_sql": sql,
            "rows": [list(row) for row in db.execute(sql)],
        }
        for case_id, question, columns, sql in specs
    ]


async def _run_graph(warehouse: TeachingWarehouse, question: str):
    metrics = QueryMetrics()
    events = [
        event
        async for event in graph.astream(
            input={"query": question},
            context={
                "meta_mysql_repository": warehouse,
                "dw_mysql_repository": warehouse,
                "query_metrics": metrics,
            },
            stream_mode="custom",
            config={"callbacks": [OfflineGuard(), metrics]},
        )
    ]
    return events[-1], metrics


def test_query_variants_match_reference_sql_with_zero_model_calls():
    with closing(teaching_database()) as db:
        cases = _build_variant_cases(db)
        warehouse = TeachingWarehouse(db)

        report = asyncio.run(run_benchmark(cases))
        assert not report["failures"]
        assert report["passed"] == len(cases)
        assert report["model_calls"] == 0

        for case in cases:
            event, metrics = asyncio.run(_run_graph(warehouse, case["question"]))
            assert event["type"] == "result"
            assert metrics.query_path == "template"
            assert metrics.model_calls == 0
            assert event["data"]
            assert list(event["data"][0].keys()) == case["columns"]
            assert [list(row.values()) for row in event["data"]] == case["rows"]


def test_tie_breaking_orders_by_dimension_ascending():
    with closing(teaching_database()) as db:
        db.execute(
            "INSERT INTO fact_order "
            "(order_id, customer_id, product_id, date_id, region_id, order_quantity, order_amount) "
            "VALUES "
            "('ORD_TIE_1', 'C001', 'P001', 20250401, 'R001', 1, 500.00), "
            "('ORD_TIE_2', 'C002', 'P002', 20250402, 'R002', 1, 500.00)"
        )
        db.commit()
        warehouse = TeachingWarehouse(db)

        event, metrics = asyncio.run(
            _run_graph(warehouse, "2025年4月各地区销售额，按销售额降序")
        )
        assert event["type"] == "result"
        assert metrics.query_path == "template"
        assert metrics.model_calls == 0
        assert event["data"] == [
            {"大区": "华东", "GMV": 500.0},
            {"大区": "华南", "GMV": 500.0},
        ]


@pytest.mark.parametrize(
    ("today", "question", "expected_spec", "expected_bounds"),
    [
        (
            date(2025, 1, 15),
            "上月各品牌销量",
            {"start": 20241201, "end": 20250101, "width": 1, "comparison": None},
            ("20241201", "20250101"),
        ),
        (
            date(2025, 1, 15),
            "上个月各品牌销量",
            {"start": 20241201, "end": 20250101, "width": 1, "comparison": None},
            ("20241201", "20250101"),
        ),
        (
            date(2025, 1, 15),
            "上月各品牌销量环比",
            {"start": 20241201, "end": 20250101, "width": 1, "comparison": "环比"},
            ("20241201", "20250101", "20241101"),
        ),
        (
            date(2025, 1, 15),
            "上个月各品牌销量同比",
            {"start": 20241201, "end": 20250101, "width": 1, "comparison": "同比"},
            ("20241201", "20250101", "20231201", "20240101"),
        ),
        (
            date(2025, 1, 15),
            "上季度华东销售总额",
            {"start": 20241001, "end": 20250101, "width": 3, "comparison": None},
            ("20241001", "20250101"),
        ),
        (
            date(2025, 1, 15),
            "上个季度华东销售总额",
            {"start": 20241001, "end": 20250101, "width": 3, "comparison": None},
            ("20241001", "20250101"),
        ),
        (
            date(2025, 1, 15),
            "上季度华东销售总额环比",
            {"start": 20241001, "end": 20250101, "width": 3, "comparison": "环比"},
            ("20241001", "20250101", "20240701"),
        ),
        (
            date(2025, 1, 15),
            "上个季度各省份成交额同比",
            {"start": 20241001, "end": 20250101, "width": 3, "comparison": "同比"},
            ("20241001", "20250101", "20231001", "20240101"),
        ),
        (
            date(2025, 4, 10),
            "上月各地区订单量",
            {"start": 20250301, "end": 20250401, "width": 1, "comparison": None},
            ("20250301", "20250401"),
        ),
        (
            date(2025, 4, 10),
            "上个月各地区订单量环比",
            {"start": 20250301, "end": 20250401, "width": 1, "comparison": "环比"},
            ("20250301", "20250401", "20250201"),
        ),
        (
            date(2025, 4, 10),
            "上季度各大区客单价环比",
            {"start": 20250101, "end": 20250401, "width": 3, "comparison": "环比"},
            ("20250101", "20250401", "20241001"),
        ),
        (
            date(2025, 4, 10),
            "上个季度各大区客单价同比",
            {"start": 20250101, "end": 20250401, "width": 3, "comparison": "同比"},
            ("20250101", "20250401", "20240101", "20240401"),
        ),
    ],
)
def test_relative_period_and_cross_year_comparison_bounds(
    warehouse, today, question, expected_spec, expected_bounds
):
    compiled = compile_metric_query(question, today, warehouse.catalog)
    assert compiled is not None
    spec = compiled["analysis_spec"]
    assert spec["start"] == expected_spec["start"]
    assert spec["end"] == expected_spec["end"]
    assert spec["width"] == expected_spec["width"]
    assert spec.get("comparison") == expected_spec["comparison"]
    for bound in expected_bounds:
        assert bound in compiled["sql"]


def test_relative_period_graph_execution_with_fixed_date(monkeypatch):
    class FixedDate(date):
        @classmethod
        def today(cls):
            return date(2025, 4, 10)

    monkeypatch.setattr(assess_query_node, "date", FixedDate)

    with closing(teaching_database()) as db:
        cases = [
            {
                "id": "rel-last-month-brand-qty",
                "question": "上月各品牌销量",
                "type": "result",
                "ordered": True,
                "reference_sql": f"SELECT p.brand, {QTY_SQL} FROM fact_order f "
                "JOIN dim_product p ON f.product_id=p.product_id "
                "WHERE f.date_id BETWEEN 20250301 AND 20250331 "
                "GROUP BY p.brand ORDER BY p.brand ASC",
                "rows": [
                    list(row)
                    for row in db.execute(
                        f"SELECT p.brand, {QTY_SQL} FROM fact_order f "
                        "JOIN dim_product p ON f.product_id=p.product_id "
                        "WHERE f.date_id BETWEEN 20250301 AND 20250331 "
                        "GROUP BY p.brand ORDER BY p.brand ASC"
                    )
                ],
            },
            {
                "id": "rel-last-quarter-region-gmv",
                "question": "上个季度各地区销售额，按销售额降序",
                "type": "result",
                "ordered": True,
                "reference_sql": f"SELECT r.region_name, {GMV_SQL} AS gmv "
                "FROM fact_order f JOIN dim_region r ON f.region_id=r.region_id "
                "WHERE f.date_id BETWEEN 20250101 AND 20250331 "
                "GROUP BY r.region_name ORDER BY gmv DESC, r.region_name ASC",
                "rows": [
                    list(row)
                    for row in db.execute(
                        f"SELECT r.region_name, {GMV_SQL} AS gmv "
                        "FROM fact_order f JOIN dim_region r ON f.region_id=r.region_id "
                        "WHERE f.date_id BETWEEN 20250101 AND 20250331 "
                        "GROUP BY r.region_name ORDER BY gmv DESC, r.region_name ASC"
                    )
                ],
            },
        ]
        report = asyncio.run(run_benchmark(cases))
        assert not report["failures"]
        assert report["passed"] == 2
        assert report["model_calls"] == 0


def test_ambiguous_alias_falls_back_without_false_hit(warehouse):
    ambiguous_catalog = copy.deepcopy(warehouse.catalog)
    for metric in ambiguous_catalog["metrics"]:
        if metric["name"] == "订单数":
            metric["alias"] = [*metric.get("alias", []), "销售额"]

    assert (
        compile_metric_query(
            "按品牌统计2025年第一季度销售额，按销售额降序",
            date(2025, 4, 10),
            ambiguous_catalog,
        )
        is None
    )
    assert (
        compile_metric_query(
            "统计2025年1月销售额",
            date(2025, 4, 10),
            ambiguous_catalog,
        )
        is None
    )
    assert (
        compile_metric_query(
            "统计2025年1月GMV",
            date(2025, 4, 10),
            ambiguous_catalog,
        )
        is not None
    )


@pytest.mark.parametrize(
    "question",
    [
        "2025年1月各品牌销售额，按订单量降序",
        "按品类统计2025年第一季度GMV，按客单价升序",
        "2025年1月各地区销量，按销售额从高到低排序",
        "2025年1月销售额，按销售额降序",
        "2025年1月和2025年2月销售额",
        "2025年第一季度和2025年第二季度订单量",
        "上月和本月销售额",
        "统计2025年1月",
        "2025年1月各品牌",
        "2025年第一季度华东地区",
        "按品牌统计2025年1月，按销售额降序",
        "统计2025年1月利润",
        "2025年1月销售额和",
        "统计2025年1月前五品牌销售额",
        "2025年1月广东省销售额",
        "2025年1月苹果品牌销售额",
        "2025年1月黄金会员订单量",
        "2025年1月按会员等级统计销售额",
        "2025年1月销售额大于1000的订单数",
        "2025年1月各品牌销售额环比，按销售额降序",
    ],
)
def test_invalid_or_unsupported_queries_fall_back(warehouse, question):
    assert compile_metric_query(question, date(2025, 4, 10), warehouse.catalog) is None

    warehouse.template_only = True
    event, metrics = asyncio.run(_run_graph(warehouse, question))
    assert metrics.query_path != "template"
    assert metrics.model_calls == 0
    assert event["status"] == "unsupported"
