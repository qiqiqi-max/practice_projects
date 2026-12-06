import asyncio
import json

from app.services.demo_query_service import (
    _build_sql,
    _extract_date_clause,
    run_demo_query,
)


def test_build_sql_for_region_sales_total():
    sql, metric_label, keywords = _build_sql("统计华北地区的销售总额")

    assert "FROM fact_order f" in sql
    assert "JOIN dim_region r ON f.region_id = r.region_id" in sql
    assert "r.region_name = '华北'" in sql
    assert "SUM(f.order_amount)" in sql
    assert metric_label == "销售额"
    assert "华北地区的销售总额" in keywords[0]


def test_build_sql_for_grouped_sales():
    sql, _, _ = _build_sql("按地区统计销售额")

    assert "GROUP BY r.region_name" in sql
    assert "ORDER BY `销售额` DESC" in sql
    assert "LIMIT 10" in sql


def test_extract_date_clause():
    clause = _extract_date_clause("最近7天销售额")

    assert clause is not None
    assert "BETWEEN" in clause


def test_demo_uses_exact_day_before_month_and_year():
    assert _extract_date_clause("2025 年 1 月 2 日销售额") == "f.date_id = 20250102"


def test_demo_uses_calendar_quarter_for_dated_example():
    assert (
        _extract_date_clause("统计 2025 年第一季度 GMV")
        == "f.date_id BETWEEN 20250101 AND 20250331"
    )
    assert (
        _extract_date_clause("2025 年 Q1 的销售额")
        == "f.date_id BETWEEN 20250101 AND 20250331"
    )


def test_demo_reads_both_months_in_a_range():
    assert _extract_date_clause("2025 年 1 月到 3 月的订单数") == (
        "f.date_id BETWEEN 20250101 AND 20250331"
    )


def test_demo_returns_both_requested_metrics():
    sql, _, _ = _build_sql("按会员等级统计订单数和销售额")
    assert "COUNT(DISTINCT f.order_id) AS `订单数`" in sql
    assert "ROUND(SUM(f.order_amount), 2) AS `销售额`" in sql


def test_demo_result_explains_calculation_and_applied_date():
    class Warehouse:
        async def validate(self, sql):
            pass

        async def run(self, sql):
            return [{"客单价": 42.0}], False

    class History:
        async def mark_done(self, history_id, result, summary, **kwargs):
            self.saved = kwargs

    async def run():
        history = History()
        chunks = [
            json.loads(chunk.removeprefix("data: "))
            async for chunk in run_demo_query(
                "统计 2025 年 1 月 AOV", "id", history, Warehouse()
            )
        ]
        return next(
            chunk for chunk in chunks if chunk["type"] == "result"
        ), history.saved

    result, saved = asyncio.run(run())
    context = result["result_context"]
    assert context["metrics"][0]["name"] == "AOV"
    assert context["metrics"][0]["grain"] == "订单"
    assert context["date_filters"] == ["f.date_id BETWEEN 20250101 AND 20250131"]
    assert saved["result_context"] == context
