import asyncio
import os
import sqlite3
from contextlib import closing
from datetime import date
from types import SimpleNamespace

import pytest

from app.agent.examples import rank_examples
from app.agent.metric_query import compile_metric_query
from app.agent.query_assessment import confirmed_plan
from app.clients.embedding_client import LocalEmbeddingClient
from app.core.operations import Operations
from app.core.query_metrics import QueryMetrics
from app.repositories.sqlite_warehouse import SnapshotWarehouse
from app.scripts.metric_benchmark import (
    TeachingWarehouse,
    extended_cases,
    run_benchmark,
    teaching_database,
)
from app.services.analysis import continue_analysis, insights
from app.services.query_clarification import ClarificationError


@pytest.fixture
def warehouse():
    with closing(teaching_database()) as db:
        yield TeachingWarehouse(db)


def test_order_matrix():
    cases = list(extended_cases())
    assert len(cases) == len({case["id"] for case in cases}) == 196
    report = asyncio.run(run_benchmark(cases))
    assert not report["failures"]
    assert report["passed"] == 196 and report["model_calls"] == 0


def test_cached_embedding_order_and_isolation(tmp_path, monkeypatch):
    model = LocalEmbeddingClient(tmp_path, 1)
    model._capacity = 2
    calls = []

    def infer(texts):
        calls.append(texts)
        return [[ord(word)] for word in texts]

    monkeypatch.setattr(model, "_infer", infer)
    rows = model._embed_sync(["a", "a", "b"])
    rows[0][0] = 0
    assert model._embed_sync(["b", "a", "c"]) == [[98], [97], [99]]
    assert model._embed_sync(["b"]) == [[98]]
    assert calls == [["a", "b"], ["c"], ["b"]]
    assert not LocalEmbeddingClient(tmp_path, 1)._vectors


@pytest.mark.parametrize(
    "question",
    [
        "统计2025年1月利润",
        "2025年13月GMV",
        "2025年GMV和毛利",
        "最近订单数",
        "统计2025年1月前五品牌GMV",
        "2025年1月和2025年2月销售额",
        "2025年3月GMV除以订单数",
        "2025年1月GMV;其他",
    ],
)
def test_uncertain_question_falls_back(warehouse, question):
    assert compile_metric_query(question, date.today(), warehouse.catalog) is None


def test_no_stale_plan_after_catalog_changes(warehouse):
    catalog = warehouse.catalog
    question = "统计2025年1月GMV"
    assert compile_metric_query(question, date.today(), catalog)
    catalog["metrics"][0]["calculation"] = None
    assert compile_metric_query(question, date.today(), catalog) is None


def test_approved_pattern_requires_matching_formula_and_columns(warehouse):
    catalog = warehouse.catalog
    fast = compile_metric_query("统计2025年1月GMV", date.today(), catalog)
    plan = confirmed_plan(fast["assessment"], catalog)
    context = {"metrics": plan["metrics"]}
    patterns = rank_examples(
        [
            (fast["sql"], context),
            (fast["sql"], {"metrics": []}),
            ("SELECT * FROM other", context),
        ],
        plan,
        fast["table_infos"],
    )
    assert len(patterns) == 1 and "20250101" not in patterns[0] and "?" in patterns[0]
    assert not rank_examples([(fast["sql"], context)], plan, [])


def test_follow_up_period_and_region(warehouse):
    catalog = warehouse.catalog
    history = SimpleNamespace(
        status="done",
        query="统计2025年1月各大区的GMV",
        result_context={"knowledge_version": "v1"},
    )
    for text in [
        "只看华东地区",
        "和去年同期比较一下",
        "按品类分组",
        "环比",
        "2025年2月",
        "加上订单数",
    ]:
        plan = compile_metric_query(history.query, date.today(), catalog)
        history.result_context["analysis"] = plan["analysis_spec"]
        history.query = continue_analysis(history, text, "v1", "default")
    final = compile_metric_query(history.query, date.today(), catalog)
    assert final["analysis_spec"] == dict(
        start=20250201,
        end=20250301,
        width=1,
        metrics=["GMV", "订单数"],
        region="华东",
        dimension="品类",
        comparison="环比",
    )
    assert "20250101" in final["sql"]
    for version, source in [("v2", "default"), ("v1", "other")]:
        with pytest.raises(ClarificationError):
            continue_analysis(history, "同比", version, source)
    with pytest.raises(ClarificationError):
        continue_analysis(None, "同比", "v1", "default")


def test_insights_and_empty_comparison():
    spec = dict(dimension=None, metrics=["GMV"], comparison="环比")
    rows = [{"期间": "本期", "GMV": "112.50"}, {"期间": "上期", "GMV": 100}]
    assert "+12.50%" in insights(spec, rows, False)[0]
    assert not insights(spec, rows, True)
    for value in (None, 0):
        rows[1]["GMV"] = value
        assert "无法计算" in insights(spec, rows, False)[0]


def test_snapshot_comparison_graph(tmp_path, warehouse):
    from app.agent.graph import graph

    path = tmp_path / "test.sqlite"
    with closing(sqlite3.connect(path)) as target:
        warehouse.db.backup(target)
    store = SnapshotWarehouse(path)

    async def run(question):
        return [
            event
            async for event in graph.astream(
                input={"query": question},
                context={
                    "meta_mysql_repository": warehouse,
                    "dw_mysql_repository": store,
                },
                stream_mode="custom",
            )
        ]

    for question in [
        "统计2025年2月各大区的GMV环比",
        "统计2025年1月各品牌的订单数同比",
        "统计2025年1月AOV",
    ]:
        event = asyncio.run(run(question))[-1]
        assert event["type"] == "result", event
        assert event["result_context"]["insights"]
        if "AOV" in question:
            expected = warehouse.db.execute(
                "select round(sum(order_amount)*1.0/count(distinct order_id),2) from fact_order where date_id between 20250101 and 20250131"
            ).fetchone()[0]
            assert event["data"][0]["AOV"] == expected
    assert asyncio.run(run("最近利润如何"))[-1]["status"] == "unsupported"


def test_operations_rolling_cost(monkeypatch):
    from app.conf.system_settings import SystemSettings, system_config

    monkeypatch.setenv("SDQA_INPUT_CNY_PER_MILLION", "2")
    monkeypatch.setenv("SDQA_OUTPUT_CNY_PER_MILLION", "4")
    monkeypatch.setattr(system_config, "current", SystemSettings())
    ops = Operations(capacity=2)
    for elapsed in [999, 1, 100]:
        metrics = QueryMetrics()
        metrics.model_calls = metrics.usage_calls = 1
        metrics.tokens = {"input_tokens": 100, "output_tokens": 50}
        metrics.outcome = "result"
        metrics.phases["validate_sql"].append(1)
        report = metrics.report("id", demo=False)
        ops.record({**report, "elapsed_ms": elapsed})
    result = ops.snapshot()
    assert result["samples"] == result["first_pass"] == 2
    assert result["p50"] == 1 and result["p95"] == 100
    assert result["cost_cny"] == 0.0008
    monkeypatch.delenv("SDQA_INPUT_CNY_PER_MILLION")
    monkeypatch.setattr(system_config, "current", SystemSettings())
    assert ops.snapshot()["cost_cny"] is None


def test_full_offline_api_with_two_sources_and_history(
    tmp_path, warehouse, monkeypatch
):
    import json

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.dependencies import get_query_service
    from app.api.routers import query_router
    from app.services.query_service import QueryService

    path = tmp_path / "daily.sqlite"
    with closing(sqlite3.connect(path)) as db:
        warehouse.db.backup(db)
        db.execute(
            "UPDATE fact_order SET order_amount=10 WHERE date_id BETWEEN 20250101 AND 20250131"
        )
        db.commit()
    monkeypatch.setattr(query_router, "local_sources", lambda: {"daily": path})
    monkeypatch.setattr(query_router.app_config, "demo_mode", False)
    records = {}
    generation = "g1"

    class History:
        async def create(self, key, query):
            records[key] = SimpleNamespace(query=query, status="running")

        async def mark_done(self, key, data, summary, sql, result_context):
            records[key].status = "done"
            records[key].result_context = result_context

        async def get_by_id(self, key):
            return records.get(key)

        async def mark_error(self, key, message, **kwargs):
            raise AssertionError(message)

        async def mark_response(self, key, response):
            records[key].status = response["status"]

    warehouse.db.commit()
    # TestClient uses a worker thread. Give it its own database connection.
    original_path = tmp_path / "original.sqlite"
    with closing(sqlite3.connect(original_path)) as db:
        warehouse.db.backup(db)

    def service():
        return QueryService(
            warehouse,
            None,
            SnapshotWarehouse(original_path),
            None,
            None,
            None,
            History(),
            None,
            knowledge_version="v1",
            source_generation=generation,
        )

    app = FastAPI()
    app.include_router(query_router.query_router)
    app.dependency_overrides[get_query_service] = service
    with TestClient(app) as client:
        assert client.get("/api/query/sources").json() == ["default", "daily"]

        def ask(question, **options):
            response = client.post("/api/query", json={"query": question, **options})
            assert response.status_code == 200, response.text
            events = [
                json.loads(line[5:])
                for line in response.text.splitlines()
                if line.startswith("data:")
            ]
            assert len([e for e in events if e["type"] != "progress"]) == 1
            return events[-1]

        first = ask("统计 2025 年第一季度各大区的 GMV，并按 GMV 从高到低排序")
        assert first["data"][0] == {"大区": "华东", "GMV": 107373}
        assert first["result_context"]["source"] == "default"
        second = ask("只看华北地区", analysis_history_id=first["history_id"])
        assert second["data"] == [{"GMV": 41099.5}]
        third = ask("同比", analysis_history_id=second["history_id"])
        assert (
            len(third["data"]) == 2
            and "无法计算" in third["result_context"]["insights"][0]
        )
        snapshot = ask("统计2025年1月GMV和订单数", source="daily")
        assert snapshot["data"][0]["GMV"] == 10 * snapshot["data"][0]["订单数"]
        assert snapshot["result_context"]["source"] == "daily"
        assert (
            ask("统计2025年3月各商品品类的销量和销售额", source="daily")["type"]
            == "result"
        )
        assert ask("缺失指标", source="daily")["status"] == "unsupported"
        assert (
            client.post(
                "/api/query",
                json={"query": "同比", "analysis_history_id": snapshot["history_id"]},
            ).status_code
            == 409
        )
        assert (
            client.post(
                "/api/query", json={"query": "测试", "source": "absent"}
            ).status_code
            == 404
        )
        assert (
            client.post(
                "/api/query", json={"query": "测试", "source": "../daily"}
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/api/query",
                json={
                    "query": "测试",
                    "analysis_history_id": first["history_id"],
                    "parent_history_id": first["history_id"],
                },
            ).status_code
            == 422
        )

        generation = "g2"
        assert (
            client.post(
                "/api/query",
                json={"query": "同比", "analysis_history_id": first["history_id"]},
            ).status_code
            == 409
        )

        old_snapshot = SnapshotWarehouse(path)
        replacement = tmp_path / "daily-replacement.sqlite"
        with closing(sqlite3.connect(replacement)) as db:
            warehouse.db.backup(db)
        os.replace(replacement, path)
        with pytest.raises(ValueError):
            asyncio.run(old_snapshot.run("SELECT 1"))
        assert (
            client.post(
                "/api/query",
                json={
                    "query": "统计2025年1月GMV和订单数",
                    "source": "daily",
                    "analysis_history_id": snapshot["history_id"],
                },
            ).status_code
            == 409
        )
        fresh = ask("统计2025年1月GMV和订单数", source="daily")
        assert fresh["type"] == "result"
        assert (
            fresh["result_context"]["source_generation"]
            != snapshot["result_context"]["source_generation"]
        )


def test_comparisons_cover_missing_groups_and_negative_rates():
    from app.services.analysis import comparisons

    spec = dict(dimension="大区", comparison="同比", metrics=["GMV"])
    rows = [
        {"大区": "华北", "期间": "本期", "GMV": 80},
        {"大区": "华北", "期间": "同期", "GMV": 100},
        {"大区": "华南", "期间": "同期", "GMV": 30},
        {"大区": "华东", "期间": "本期", "GMV": 30},
    ]
    assert [row["rate"] for row in comparisons(spec, rows, False)] == [-20, None, None]
    assert comparisons(spec, rows, True) == []


def test_explain_estimate():
    from app.repositories.mysql.dw.dw_mysql_repository import DWMySQLRepository

    class Session:
        async def execute(self, sql):
            assert str(sql).lower().startswith("explain select")
            return SimpleNamespace(
                mappings=lambda: [{"rows": 20}, {"rows": None}, {"rows": 34}]
            )

    assert asyncio.run(DWMySQLRepository(Session()).validate("SELECT 1")) == 54


def test_sql_generation_uses_reviewed_structure_only(monkeypatch, warehouse):
    from importlib import import_module

    from langchain_core.runnables import RunnableLambda

    generate = import_module("app.agent.nodes.generate_sql")
    catalog = warehouse.catalog
    state = compile_metric_query("统计2025年1月GMV", date.today(), catalog)
    state.update(
        query="计算年度 GMV",
        query_catalog=catalog,
        metric_infos=[],
        date_info={},
        db_info={},
    )
    plan = confirmed_plan(state["assessment"], catalog)
    metrics = QueryMetrics()
    prompts = []

    async def examples():
        return [(state["sql"], {"metrics": plan["metrics"]})]

    def model(prompt):
        prompts.append(prompt.to_string())
        return "SELECT 1"

    monkeypatch.setattr(generate, "llm", RunnableLambda(model))
    runtime = SimpleNamespace(
        stream_writer=lambda event: None,
        context={"approved_examples": examples, "query_metrics": metrics},
    )
    asyncio.run(generate.generate_sql(state, runtime))
    assert metrics.example_count == 1
    assert "approved_sql_patterns:" in prompts[0]
    assert "20250101" not in prompts[0]
