import json
import sqlite3
from contextlib import closing

import httpx


def test_load_phase_metrics_matches_requests_and_ignores_unrelated_logs(tmp_path):
    from app.scripts.evaluate_queries import load_phase_metrics, percentiles

    target = tmp_path / "app.log"
    target.write_text(
        "\n".join(
            [
                "prefix - query_metrics "
                + json.dumps(
                    {"request_id": "a", "phase_ms": {"recall.column.embed": [12, 18]}}
                ),
                "prefix - query_metrics "
                + json.dumps(
                    {"request_id": "other", "phase_ms": {"recall.column.embed": [9999]}}
                ),
                "prefix - query_metrics malformed",
                "prefix - query_metrics "
                + json.dumps(
                    {"request_id": "b", "phase_ms": {"recall.column.embed": [9]}}
                ),
            ]
        ),
        encoding="utf-8",
    )
    matched = load_phase_metrics(target, {"a", "b"})
    assert set(matched) == {"a", "b"}
    samples = [
        value
        for report in matched.values()
        for value in report["phase_ms"]["recall.column.embed"]
    ]
    assert percentiles(samples) == {"p50": 12, "p95": 18, "samples": 3}


def test_stream_keeps_request_id_for_log_correlation():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from starlette.responses import StreamingResponse

    from app.core.context import request_id_ctx_var
    from main import add_request_id

    app = FastAPI()
    app.middleware("http")(add_request_id)

    @app.get("/")
    async def stream():
        async def body():
            yield str(request_id_ctx_var.get())

        return StreamingResponse(body())

    with TestClient(app) as client:
        response = client.get("/")
    assert response.text == response.headers["X-Request-ID"]


def test_serial_pressure_keeps_full_schedule_after_timeout(monkeypatch):
    import sys

    from app.scripts import evaluate_queries

    seen = []
    monkeypatch.setenv("NO_PROXY", "::1")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "evaluate_queries",
            "--base-url",
            "http://127.0.0.1:8001",
            "--case",
            "gmv-quarter",
            "--repeat",
            "2",
        ],
    )

    def run_case(client, base_url, case):
        seen.append(case["id"])
        return {
            "id": case["id"],
            "expected": "result",
            "actual": None,
            "elapsed_ms": 100,
            "issue": "timeout",
            "request_id": None,
        }

    monkeypatch.setattr(evaluate_queries, "evaluate_case", run_case)
    assert evaluate_queries.main() == 1
    assert seen == ["gmv-quarter", "gmv-quarter"]


def test_reference_answers_match_the_teaching_warehouse_seed():
    from app.scripts.evaluate_queries import PROJECT_ROOT, load_cases

    source = (PROJECT_ROOT / "sql" / "dw.sql").read_text(encoding="utf-8")
    cases = load_cases()
    assert 20 <= len(cases) <= 30
    assert {case["type"] for case in cases} == {"result", "clarify", "unsupported"}
    assert len({case["id"] for case in cases}) == len(cases)
    with closing(sqlite3.connect(":memory:")) as database:
        for statement in map(str.strip, source.split(";")):
            if statement.startswith(("CREATE TABLE", "INSERT INTO")):
                database.execute(statement)
        for case in cases:
            if case["type"] == "result":
                rows = database.execute(case["reference_sql"]).fetchall()
                assert [list(row) for row in rows] == case["rows"], case["id"]


def test_evaluation_checks_values_and_keeps_empty_results_distinct_from_missing_data():
    from app.scripts.evaluate_queries import compare_event

    assert (
        compare_event(
            {"type": "result", "rows": [["华北", 19.38]]},
            {"type": "result", "data": [{"region": "华北", "total": "19.38"}]},
        )
        is None
    )
    assert (
        compare_event(
            {"type": "result", "rows": []},
            {"type": "result", "data": [], "truncated": False},
        )
        is None
    )
    assert compare_event(
        {"type": "result", "rows": []},
        {"type": "assessment", "status": "unsupported", "reason": "missing_data"},
    )
    assert compare_event(
        {"type": "result", "rows": [[19.38]]},
        {"type": "result", "data": [{"total": 18.38}]},
    )


def test_evaluation_requires_numbers_and_structured_business_replies():
    from app.scripts.evaluate_queries import compare_event

    assert compare_event(
        {"type": "result", "rows": [[1]]},
        {"type": "result", "data": [{"total": True}]},
    )
    assert compare_event(
        {"type": "clarify", "reason": "ambiguous_query"},
        {
            "type": "assessment",
            "status": "clarify",
            "reason": "ambiguous_query",
            "questions": "查看什么？",
        },
    )


def test_evaluation_reads_stream_terminal_event_and_classifies_clarification():
    from app.scripts.evaluate_queries import evaluate_case

    case = {
        "id": "ambiguous",
        "question": "最近销量怎么样",
        "type": "clarify",
        "reason": "ambiguous_query",
    }
    events = [
        {"type": "progress", "step": "检查问题与数据", "status": "running"},
        {
            "type": "assessment",
            "status": "clarify",
            "reason": "ambiguous_query",
            "questions": ["最近是指哪个时间范围？"],
        },
    ]

    def handle(request):
        assert request.url.path == "/api/query"
        assert json.loads(request.content) == {"query": case["question"]}
        return httpx.Response(
            200, text="".join(f"data: {json.dumps(event)}\n\n" for event in events)
        )

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        run = evaluate_case(client, "http://fixture", case)
    assert run["actual"] == "clarify"
    assert run["issue"] is None
