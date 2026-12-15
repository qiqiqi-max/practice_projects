import base64
import hashlib
import json
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient
from joserfc import jwt
from joserfc.jwk import RSAKey
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import Session

from app.api.dependencies import get_dw_session, get_knowledge_version, get_meta_session
from app.api.pilot_auth import configure_pilot_auth
from app.api.routers.admin_router import admin_router
from app.api.routers.query_router import query_router
from app.conf.pilot_auth import PilotAuthSettings
from app.models.metric_info import MetricInfoMySQL
from app.models.query_history import QueryHistoryMySQL
from app.repositories.mysql.meta.query_history_repository import (
    ensure_query_history_columns,
)


def test_ownership_migration_keeps_legacy_history_and_indexes_scope():
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(
            text("""
            CREATE TABLE query_history (
                id VARCHAR(36) PRIMARY KEY, query TEXT NOT NULL,
                status VARCHAR(16) NOT NULL, summary TEXT, result JSON,
                row_count INTEGER NOT NULL, error TEXT, sql TEXT, response JSON,
                result_context JSON, created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL
            )
        """)
        )
        connection.execute(
            text("""
            INSERT INTO query_history (id, query, status, row_count, created_at, updated_at)
            VALUES ('old', '旧问题', 'done', 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
        """)
        )
        assert set(ensure_query_history_columns(connection)) == {
            "owner_id",
            "department_id",
            "scope_key",
        }
        assert ensure_query_history_columns(connection) == []
        assert connection.execute(
            text("SELECT query, owner_id, department_id, scope_key FROM query_history")
        ).one() == ("旧问题", None, None, None)
        assert any(
            index["column_names"]
            == ["owner_id", "department_id", "scope_key", "updated_at"]
            for index in inspect(connection).get_indexes("query_history")
        )


def test_pilot_query_has_explicit_period_and_accepts_both_metrics():
    from app.services.regional_query import parse_regional_question

    plan = parse_regional_question(["统计 2025 年第一季度各大区的 GMV 和订单数"])
    assert plan.metrics == ("GMV", "订单数")
    assert plan.start_date_id == 20250101
    assert plan.end_date_id == 20250401


@pytest.mark.parametrize(
    "original",
    [
        "统计 2025 年 13 月各大区的 GMV",
        "统计 2025 年 1 月和 2025 年 2 月各大区的 GMV",
    ],
)
def test_regional_query_uses_corrected_period_from_followup(original):
    from app.services.regional_query import parse_regional_question

    plan = parse_regional_question([original, "2025 年 3 月"])
    assert (plan.start_date_id, plan.end_date_id) == (20250301, 20250401)


PUBLIC = "https://pilot.test"
ISSUER = "https://identity.test"
QUESTION = "统计 2025 年第一季度各大区的 GMV 和订单数"
LEGACY_ID = "d5c9a11f-d7c7-43b1-8b93-b4968f7d889b"
ROOT = Path(__file__).resolve().parents[1]


class DatabaseSession:
    def __init__(self, session):
        self.session = session

    async def execute(self, *a, **kw):
        return self.session.execute(*a, **kw)

    async def get(self, *a):
        return self.session.get(*a)

    def add(self, model):
        self.session.add(model)

    async def delete(self, model):
        self.session.delete(model)

    async def refresh(self, model):
        self.session.refresh(model)

    async def commit(self):
        self.session.commit()

    async def rollback(self):
        self.session.rollback()


class TestIssuer:
    __test__ = False

    def __init__(self):
        self.key = RSAKey.generate_key(parameters={"kid": "pilot-test"})
        self.codes = {}

    def handler(self, request):
        if request.url.path == "/.well-known/openid-configuration":
            return httpx.Response(
                200,
                json={
                    "issuer": ISSUER,
                    "authorization_endpoint": ISSUER + "/authorize",
                    "token_endpoint": ISSUER + "/token",
                    "jwks_uri": ISSUER + "/jwks",
                    "id_token_signing_alg_values_supported": ["RS256"],
                },
            )
        if request.url.path == "/jwks":
            return httpx.Response(200, json={"keys": [self.key.as_dict(private=False)]})
        if request.url.path == "/token":
            form = parse_qs(request.content.decode())
            assert form["redirect_uri"] == [PUBLIC + "/api/auth/callback"]
            subject, authorize, overrides, signed = self.codes.pop(form["code"][0])
            challenge = hashlib.sha256(form["code_verifier"][0].encode()).digest()
            assert (
                base64.urlsafe_b64encode(challenge).decode().rstrip("=")
                == authorize["code_challenge"][0]
            )
            now = int(time.time())
            claims = {
                "iss": ISSUER,
                "aud": "pilot",
                "sub": subject,
                "nonce": authorize["nonce"][0],
                "iat": now,
                "exp": now + 300,
                **overrides,
            }
            if not signed:
                return httpx.Response(
                    200,
                    json={
                        "access_token": "fixture-access-token",
                        "token_type": "Bearer",
                        "userinfo": claims,
                    },
                )
            token = jwt.encode({"alg": "RS256", "kid": "pilot-test"}, claims, self.key)
            return httpx.Response(
                200,
                json={
                    "access_token": "fixture-access-token",
                    "token_type": "Bearer",
                    "id_token": token,
                },
            )
        raise AssertionError(f"unexpected fixture request {request.url.path}")

    def login(self, browser, subject, *, overrides=None, signed=True):
        begin = browser.get("/api/auth/login", follow_redirects=False)
        assert begin.status_code == 302
        cookie_flags = {
            part.strip().casefold()
            for part in begin.headers["set-cookie"].split(";")[1:]
        }
        assert {"httponly", "secure", "samesite=lax"} <= cookie_flags
        authorize = parse_qs(urlsplit(begin.headers["location"]).query)
        assert authorize["code_challenge_method"] == ["S256"]
        code = f"code-{subject}"
        self.codes[code] = (subject, authorize, overrides or {}, signed)
        return browser.get(
            "/api/auth/callback",
            params={"code": code, "state": authorize["state"][0]},
            follow_redirects=False,
        )


@pytest.fixture
def pilot(tmp_path):
    settings = PilotAuthSettings.model_validate(
        {
            "public_origin": PUBLIC,
            "issuer": ISSUER,
            "client_id": "pilot",
            "client_secret": "only-for-oidc-fixture",
            "session_secret": "only-for-signed-fixture-cookie-0b043304852b75",
            "policy": {
                "departments": {
                    "north": {"name": "华北运营", "regions": ["R004"]},
                    "east": {"name": "华东运营", "regions": ["R002", "R005"]},
                },
                "members": {
                    "north-user": {
                        "department": "north",
                        "name": "北区员工",
                        "role": "analyst",
                    },
                    "east-user": {
                        "department": "east",
                        "name": "东区员工",
                        "role": "analyst",
                    },
                    "admin-user": {
                        "department": "north",
                        "name": "管理员",
                        "role": "admin",
                    },
                },
            },
        }
    )
    app = FastAPI()
    configure_pilot_auth(app, settings)
    app.include_router(query_router)
    app.include_router(admin_router)
    issuer = TestIssuer()
    app.state.pilot_auth.client.client_kwargs["transport"] = httpx.MockTransport(
        issuer.handler
    )
    meta = create_engine(f"sqlite:///{(tmp_path / 'meta.sqlite').as_posix()}")
    warehouse = create_engine(f"sqlite:///{(tmp_path / 'dw.sqlite').as_posix()}")
    QueryHistoryMySQL.__table__.create(meta)
    MetricInfoMySQL.__table__.create(meta)
    with Session(meta) as session:
        raw = yaml.safe_load(
            (ROOT / "conf" / "meta_config.yaml").read_text(encoding="utf-8")
        )
        session.add_all(
            MetricInfoMySQL(id=metric["name"], **metric) for metric in raw["metrics"]
        )
        session.add(QueryHistoryMySQL(id=LEGACY_ID, query="原单机分析", status="done"))
        session.commit()
    with warehouse.begin() as connection:
        raw = (ROOT / "sql" / "dw.sql").read_text(encoding="utf-8")
        for statement in map(str.strip, raw.split(";")):
            if statement.startswith(("CREATE TABLE", "INSERT INTO")):
                connection.execute(text(statement))

    def session_dependency(engine):
        async def provide():
            with Session(engine) as session:
                yield DatabaseSession(session)

        return provide

    app.dependency_overrides[get_meta_session] = session_dependency(meta)
    app.dependency_overrides[get_dw_session] = session_dependency(warehouse)
    app.dependency_overrides[get_knowledge_version] = lambda: "legacy"
    try:
        yield app, issuer, meta
    finally:
        meta.dispose()
        warehouse.dispose()


def csrf(browser):
    status = browser.get("/api/auth/session")
    assert status.headers["cache-control"] == "no-store"
    return {"X-CSRF-Token": status.json()["csrf_token"], "Origin": PUBLIC}


def terminal(response):
    assert response.status_code == 200, response.text
    events = [
        json.loads(line[5:])
        for line in response.text.splitlines()
        if line.startswith("data:")
    ]
    return events[-1]


def test_oidc_and_department_isolation_through_normal_routes(pilot, monkeypatch):
    app, issuer, meta = pilot
    with (
        TestClient(app, base_url=PUBLIC) as north,
        TestClient(app, base_url=PUBLIC) as east,
        TestClient(app, base_url=PUBLIC) as admin,
    ):
        assert north.get("/api/query/history").status_code == 401
        assert north.post("/api/query", json={"query": QUESTION}).status_code == 401
        assert issuer.login(north, "north-user").status_code == 303
        assert issuer.login(east, "east-user").status_code == 303
        assert issuer.login(admin, "admin-user").status_code == 303
        north_headers, east_headers = csrf(north), csrf(east)
        assert north.post("/api/query", json={"query": QUESTION}).status_code == 403
        assert north.get("/api/admin/queries").status_code == 403

        north_run = terminal(
            north.post("/api/query", json={"query": QUESTION}, headers=north_headers)
        )
        east_run = terminal(
            east.post("/api/query", json={"query": QUESTION}, headers=east_headers)
        )
        assert north_run["type"] == east_run["type"] == "result", (north_run, east_run)
        assert north_run["data"] == [{"大区": "华北", "GMV": 41099.5, "订单数": 19}]
        assert east_run["data"] == [{"大区": "华东", "GMV": 107373.0, "订单数": 44}]
        north_id, east_id = north_run["history_id"], east_run["history_id"]
        assert north.get("/api/query/sources").json() == ["default"]
        assert (
            north.post(
                "/api/query",
                json={"query": QUESTION, "source": "test"},
                headers=north_headers,
            ).status_code
            == 403
        )
        assert (
            east.put(
                f"/api/query/history/{north_id}/feedback?helpful=false",
                headers=east_headers,
                json={},
            ).status_code
            == 404
        )
        assert (
            north.put(
                f"/api/query/history/{north_id}/feedback?helpful=true",
                headers=north_headers,
                json={},
            ).status_code
            == 200
        )
        assert (
            north.get(f"/api/query/history/{north_id}").json()["result_context"][
                "helpful"
            ]
            is True
        )
        assert (
            north.get(f"/api/query/history/{north_id}").json()["result"]
            == north_run["data"]
        )
        assert (
            east.get(f"/api/query/history/{east_id}").json()["result"]
            == east_run["data"]
        )
        assert [item["id"] for item in north.get("/api/query/history").json()] == [
            north_id
        ]
        assert [item["id"] for item in east.get("/api/query/history").json()] == [
            east_id
        ]
        assert east.get(f"/api/query/history/{north_id}").status_code == 404
        assert (
            east.delete(
                f"/api/query/history/{north_id}", headers=east_headers
            ).status_code
            == 404
        )
        assert north.get(f"/api/query/history/{LEGACY_ID}").status_code == 404
        assert admin.get(f"/api/query/history/{north_id}").status_code == 404
        assert admin.delete(f"/api/admin/queries/{north_id}").status_code == 403
        assert [
            item["id"] for item in admin.get("/api/admin/queries").json()["items"]
        ] == [LEGACY_ID]
        assert admin.get(f"/api/admin/queries/{north_id}").status_code == 404

        followup = terminal(
            north.post(
                "/api/query",
                json={"query": "统计各大区的 GMV 和订单数"},
                headers=north_headers,
            )
        )
        assert followup["status"] == "clarify"
        answer = {
            "query": "2025 年第一季度",
            "parent_history_id": followup["history_id"],
        }
        assert (
            east.post("/api/query", json=answer, headers=east_headers).status_code
            == 404
        )
        with monkeypatch.context() as patch:
            patch.setattr(
                "app.clients.mysql_client_manager.DatabaseSnapshot.source_generation",
                property(lambda self: "different-source"),
            )
            assert (
                north.post(
                    "/api/query",
                    json={"query": "改为2025年1月", "analysis_history_id": north_id},
                    headers=north_headers,
                ).status_code
                == 409
            )
            assert (
                north.post("/api/query", json=answer, headers=north_headers).status_code
                == 409
            )
        continued = terminal(
            north.post("/api/query", json=answer, headers=north_headers)
        )
        assert continued["data"] == north_run["data"]

        assert north.post("/api/auth/logout", headers=north_headers).status_code == 204
        assert north.get("/api/query/history").status_code == 401
        app.state.pilot_auth.settings.policy.departments["north"].regions = {"R006"}
        assert issuer.login(north, "north-user").status_code == 303
        assert north.get(f"/api/query/history/{north_id}").status_code == 404

    with Session(meta) as db:
        assert db.get(QueryHistoryMySQL, north_id).department_id == "north"
        assert db.get(QueryHistoryMySQL, east_id).department_id == "east"
        assert (
            db.get(QueryHistoryMySQL, north_id).owner_id
            != db.get(QueryHistoryMySQL, east_id).owner_id
        )
        assert db.get(QueryHistoryMySQL, LEGACY_ID).owner_id is None


def test_oidc_rejects_wrong_audience_and_unassigned_user(pilot):
    app, issuer, _ = pilot
    with TestClient(app, base_url=PUBLIC) as browser:
        assert (
            issuer.login(
                browser, "north-user", overrides={"aud": "another-app"}
            ).status_code
            == 400
        )
        assert browser.get("/api/query/history").status_code == 401
        assert issuer.login(browser, "unassigned").status_code == 403
        assert browser.get("/api/query/history").status_code == 401


@pytest.mark.parametrize(
    ("metric", "north_value", "east_value"),
    [
        ("GMV", 41099.50, 107373.00),
        ("订单数", 19, 44),
    ],
)
def test_department_reports_preserve_metric_and_granularity(
    pilot, metric, north_value, east_value
):
    app, issuer, _ = pilot
    with (
        TestClient(app, base_url=PUBLIC) as north,
        TestClient(app, base_url=PUBLIC) as east,
    ):
        for browser, subject, region, expected in (
            (north, "north-user", "华北", north_value),
            (east, "east-user", "华东", east_value),
        ):
            assert issuer.login(browser, subject).status_code == 303
            headers = csrf(browser)
            event = terminal(
                browser.post(
                    "/api/query",
                    headers=headers,
                    json={"query": f"按大区统计 2025 年第一季度的{metric}"},
                )
            )
            assert event["data"] == [{"大区": region, metric: expected}]
            assert [item["name"] for item in event["result_context"]["metrics"]] == [
                metric
            ]
            requested_other_region = "华东" if region == "华北" else "华北"
            denied = terminal(
                browser.post(
                    "/api/query",
                    headers=headers,
                    json={
                        "query": f"统计 {requested_other_region} 2025 年第一季度的{metric}"
                    },
                )
            )
            assert denied["status"] == "unsupported"
            assert "data" not in denied


def test_oidc_rejects_unsigned_profile_as_identity(pilot):
    app, issuer, _ = pilot
    with TestClient(app, base_url=PUBLIC) as browser:
        assert issuer.login(browser, "north-user", signed=False).status_code == 400
        assert browser.get("/api/query/history").status_code == 401


def test_public_origin_is_normalized_for_browser_requests(pilot):
    app, _, _ = pilot
    payload = app.state.pilot_auth.settings.model_dump()
    payload["public_origin"] = "https://PILOT.TEST:443/"
    assert PilotAuthSettings.model_validate(payload).public_origin == PUBLIC


def test_duplicate_region_dimension_does_not_amplify_scoped_orders():
    import asyncio

    from app.repositories.mysql.dw.dw_mysql_repository import DWMySQLRepository

    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(
            text("CREATE TABLE dim_region(region_id TEXT, region_name TEXT)")
        )
        connection.execute(
            text(
                "CREATE TABLE fact_order(order_id INT, region_id TEXT, order_amount INT, date_id INT)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO dim_region VALUES ('R004','华北'),('R004','华北'),('R002','华东')"
            )
        )
        connection.execute(
            text(
                "INSERT INTO fact_order VALUES (1,'R004',100,20250101),(2,'R002',900,20250101)"
            )
        )

    with Session(engine) as session:
        repo = DWMySQLRepository(DatabaseSession(session))

        async def query():
            rows, _, _ = await repo.run_regional_metrics(
                {"GMV": "SUM(f.order_amount)", "订单数": "COUNT(DISTINCT f.order_id)"},
                region_ids=("R004",),
                start_date_id=20250101,
                end_date_id=20250201,
            )
            return rows

        assert asyncio.run(query()) == [{"大区": "华北", "GMV": 100, "订单数": 1}]
        session.execute(text("INSERT INTO dim_region VALUES ('R004','华中')"))
        with pytest.raises(ValueError, match="名称映射"):
            asyncio.run(query())
    engine.dispose()


@pytest.mark.parametrize(
    ("query", "kind", "end_status"),
    [
        ("统计2025年第一季度各大区的GMV和订单数", "result", None),
        ("统计2025年1月各大区订单数", "result", None),
        ("查询2025年2月各大区销售额", "result", None),
        ("查看2025年3月大区成交额", "result", None),
        ("2025年Q1 GMV", "result", None),
        ("2025 年第 1 季度 订单量", "result", None),
        ("统计2025年各大区销售总额和订单量", "result", None),
        ("统计2024年各大区GMV", "empty", None),
        ("统计2030年1月各大区订单量", "empty", None),
        ("2024年第四季度订单数", "empty", None),
        ("GMV", "assessment", "clarify"),
        ("各大区订单量", "assessment", "clarify"),
        ("统计2025年13月各大区订单数", "assessment", "clarify"),
        ("统计2025年0月各大区GMV", "assessment", "clarify"),
        ("统计2025年1月和2025年2月GMV", "assessment", "clarify"),
        ("统计9999年各大区GMV", "assessment", "clarify"),
        ("统计2025年2月各品牌GMV", "assessment", "unsupported"),
        ("统计2025年2月各地区退货率", "assessment", "unsupported"),
        ("统计2025年2月的客单价", "assessment", "unsupported"),
        ("统计2025年2月的销量", "assessment", "unsupported"),
        ("按2025年1月商品排行", "assessment", "unsupported"),
        ("统计2025年1月的GMV同比", "assessment", "unsupported"),
        ("查看2025年1月客户数量", "assessment", "unsupported"),
        ("统计2025年1月华东GMV", "assessment", "unsupported"),
    ],
)
def test_offline_question_matrix(pilot, query, kind, end_status):
    app, issuer, _ = pilot
    with TestClient(app, base_url=PUBLIC) as analyst:
        assert issuer.login(analyst, "north-user").status_code == 303
        event = terminal(
            analyst.post("/api/query", json={"query": query}, headers=csrf(analyst))
        )
        if kind == "empty":
            assert event["type"] == "result" and event["data"] == []
        elif kind == "result":
            assert event["type"] == "result" and event["data"]
            assert {row["大区"] for row in event["data"]} == {"华北"}
            assert all(
                metric["contract_version"] == "regional-orders-v1"
                for metric in event["result_context"]["metrics"]
            )
        else:
            assert event["type"] == kind
            assert event["status"] == end_status
            assert "data" not in event


@pytest.mark.parametrize(
    ("subject", "operation", "expected"),
    [
        ("north-user", "export", 200),
        ("east-user", "export", 404),
        ("admin-user", "export", 404),
        (None, "export", 401),
        ("north-user", "export_without_csrf", 403),
        ("north-user", "continue", 200),
        ("east-user", "continue", 404),
        ("admin-user", "continue", 404),
        (None, "continue", 401),
        ("north-user", "continue_unsupported", 422),
        ("north-user", "history", 200),
        ("east-user", "history", 404),
        ("admin-user", "history", 404),
        (None, "history", 401),
    ],
)
def test_completed_query_authorization_matrix(pilot, subject, operation, expected):
    app, issuer, _ = pilot
    with (
        TestClient(app, base_url=PUBLIC) as owner,
        TestClient(app, base_url=PUBLIC) as actor,
    ):
        assert issuer.login(owner, "north-user").status_code == 303
        result = terminal(
            owner.post("/api/query", json={"query": QUESTION}, headers=csrf(owner))
        )
        history_id = result["history_id"]
        if subject:
            assert issuer.login(actor, subject).status_code == 303
        headers = csrf(actor) if subject else {}
        if operation == "history":
            response = actor.get(f"/api/query/history/{history_id}")
        elif operation.startswith("export"):
            response = actor.post(
                f"/api/query/history/{history_id}/export",
                headers=headers if operation == "export" else {},
            )
            if expected == 200:
                assert response.headers["cache-control"] == "no-store"
                assert response.json()["result"] == result["data"]
        else:
            response = actor.post(
                "/api/query",
                headers=headers,
                json={
                    "query": "改为2025年1月"
                    if operation == "continue"
                    else "按商品分类",
                    "analysis_history_id": history_id,
                },
            )
            if expected == 200:
                event = terminal(response)
                assert event["type"] == "result"
                assert event["result_context"]["date_filters"] == [
                    "20250101 ≤ 日期 < 20250201"
                ]
                assert {row["大区"] for row in event["data"]} == {"华北"}
        assert response.status_code == expected


@pytest.mark.parametrize("change", ["regions", "member_removed", "role", "invalid"])
def test_policy_file_changes_invalidate_active_sessions(pilot, tmp_path, change):
    app, issuer, _ = pilot
    settings = app.state.pilot_auth.settings
    path = tmp_path / "active-policy.yaml"
    snapshot = settings.policy.model_dump(mode="json")
    path.write_text(yaml.safe_dump(snapshot), encoding="utf-8")
    settings.policy_path = path
    with TestClient(app, base_url=PUBLIC) as north:
        assert issuer.login(north, "north-user").status_code == 303
        headers = csrf(north)
        event = terminal(
            north.post("/api/query", json={"query": QUESTION}, headers=headers)
        )
        history = f"/api/query/history/{event['history_id']}"
        assert north.get(history).status_code == 200
        if change == "regions":
            snapshot["departments"]["north"]["regions"] = ["R006"]
        elif change == "member_removed":
            del snapshot["members"]["north-user"]
        elif change == "role":
            snapshot["members"]["north-user"]["role"] = "admin"
        path.write_text(
            "departments: [" if change == "invalid" else yaml.safe_dump(snapshot),
            encoding="utf-8",
        )
        assert north.post(history + "/export", headers=headers).status_code == 401
        assert north.get(history).status_code == 401
        assert north.get("/api/auth/session").json() == {"mode": "oidc", "user": None}
        if change == "regions":
            assert issuer.login(north, "north-user").status_code == 303
            assert north.get(history).status_code == 404
            assert (
                north.post(history + "/export", headers=csrf(north)).status_code == 404
            )


def test_warehouse_failure_is_an_explicit_safe_terminal_event(pilot, monkeypatch):
    from app.repositories.mysql.dw.dw_mysql_repository import DWMySQLRepository

    async def unavailable(*_args, **_kwargs):
        raise RuntimeError("fixture store detail")

    monkeypatch.setattr(DWMySQLRepository, "run_regional_metrics", unavailable)
    app, issuer, _ = pilot
    with TestClient(app, base_url=PUBLIC) as analyst:
        assert issuer.login(analyst, "north-user").status_code == 303
        event = terminal(
            analyst.post("/api/query", json={"query": QUESTION}, headers=csrf(analyst))
        )
        assert event["type"] == "error"
        assert "fixture store detail" not in event["message"]


def test_live_stream_rechecks_permissions_before_returning_data(pilot, monkeypatch):
    from app.repositories.mysql.dw.dw_mysql_repository import DWMySQLRepository

    app, issuer, _ = pilot
    original = DWMySQLRepository.run_regional_metrics

    async def revoked_in_flight(*args, **kwargs):
        result = await original(*args, **kwargs)
        app.state.pilot_auth.settings.policy.members.pop("north-user")
        return result

    monkeypatch.setattr(DWMySQLRepository, "run_regional_metrics", revoked_in_flight)
    with TestClient(app, base_url=PUBLIC) as analyst:
        assert issuer.login(analyst, "north-user").status_code == 303
        event = terminal(
            analyst.post("/api/query", json={"query": QUESTION}, headers=csrf(analyst))
        )
        assert event["code"] == "authorization_changed"
        assert "data" not in event


def test_pilot_backup_restore_and_rollback_rehearsal(pilot, tmp_path, monkeypatch):
    """Real query, release and probe routes using copied synthetic SQLite stores."""
    import asyncio
    import shutil
    import sqlite3
    from contextlib import asynccontextmanager, closing
    from types import SimpleNamespace

    from app.api.lifespan import refresh_knowledge_readiness
    from app.api.routers import admin_router as admin_module
    from app.api.routers.health_router import health_router
    from app.clients.mysql_client_manager import (
        dw_mysql_client_manager,
        meta_mysql_client_manager,
    )
    from app.clients.qdrant_client_manager import qdrant_client_manager
    from app.conf.app_config import app_config
    from app.core.knowledge_lock import hold_knowledge_lock
    from app.core.maintenance import maintenance
    from app.models.knowledge_catalog import KnowledgeCatalogMySQL
    from app.repositories.es import value_es_repository
    from app.repositories.qdrant.column_qdrant_repository import ColumnQdrantRepository
    from app.repositories.qdrant.metric_qdrant_repository import MetricQdrantRepository
    from app.services.admin_knowledge import AdminKnowledgeService

    app, issuer, meta = pilot
    app.include_router(health_router)
    settings = app.state.pilot_auth.settings
    current_policy = tmp_path / "current-policy.yaml"
    policy = settings.policy.model_dump(mode="json")
    current_policy.write_text(yaml.safe_dump(policy), encoding="utf-8")
    settings.policy_path = current_policy
    live_store = tmp_path / "knowledge"
    live_store.mkdir()
    service = AdminKnowledgeService(tmp_path / "unused.yaml", live_store)
    service.enforce_pilot_contract = True
    versions = ("a" * 32, "b" * 32)
    metrics = yaml.safe_load(
        (ROOT / "conf" / "meta_config.yaml").read_text(encoding="utf-8")
    )["metrics"]
    KnowledgeCatalogMySQL.__table__.create(meta)
    with Session(meta) as db:
        db.add_all(
            KnowledgeCatalogMySQL(
                version=version,
                document={"tables": {}, "columns": {}, "metrics": metrics},
            )
            for version in versions
        )
        db.commit()
    counts = {
        "tables": 0,
        "columns": 0,
        "metrics": len(metrics),
        "column_vectors": 0,
        "metric_vectors": 0,
        "values": 0,
    }
    state = service._state()
    state["active_version"] = versions[0]
    state["versions"] = {
        name: {"id": name, "ready_at": "fixture", "counts": counts} for name in versions
    }
    service._save_state(state)

    class Vectors:
        def __init__(self, manifests):
            self.manifests = manifests

        async def get_collection(self, collection):
            if not (self.manifests / f"{collection}.idx").is_file():
                raise ValueError("fixture collection missing")
            settings = SimpleNamespace(
                vectors=SimpleNamespace(size=app_config.qdrant.embedding_size)
            )
            return SimpleNamespace(config=SimpleNamespace(params=settings))

        async def count(self, collection_name, exact=True):
            await self.get_collection(collection_name)
            return SimpleNamespace(count=0)

    class Values:
        def __init__(self, _client, *, version):
            self.version = version

        async def count(self):
            if not (vectors.manifests / f"{self.version}.values").is_file():
                raise ValueError("fixture values missing")
            return 0

    vectors = Vectors(live_store)
    for version in versions:
        for repository in (ColumnQdrantRepository, MetricQdrantRepository):
            name = repository(vectors, version).collection_name
            (live_store / f"{name}.idx").write_text("fixture", encoding="utf-8")
        (live_store / f"{version}.values").write_text("fixture", encoding="utf-8")
    monkeypatch.setattr(qdrant_client_manager, "client", vectors)
    monkeypatch.setattr(value_es_repository, "ValueESRepository", Values)
    audit_events = []
    monkeypatch.setattr(
        admin_module,
        "audit",
        SimpleNamespace(record=lambda *event: audit_events.append(event)),
    )

    def bind(app, service, meta_engine, dw_engine):
        def factory(engine):
            @asynccontextmanager
            async def session_scope():
                with Session(engine) as session:
                    yield DatabaseSession(session)

            return session_scope

        def dependency(engine):
            async def session_dependency():
                async with factory(engine)() as session:
                    yield session

            return session_dependency

        app.dependency_overrides[get_meta_session] = dependency(meta_engine)
        app.dependency_overrides[get_dw_session] = dependency(dw_engine)
        app.dependency_overrides[get_knowledge_version] = service.pin_active_version
        monkeypatch.setattr(
            meta_mysql_client_manager, "session_factory", factory(meta_engine)
        )
        monkeypatch.setattr(
            dw_mysql_client_manager, "session_factory", factory(dw_engine)
        )
        monkeypatch.setattr(admin_module, "knowledge_service", service)

    def verify_start(service):
        service.recover()
        asyncio.run(refresh_knowledge_readiness(service))

    def backup_database(source, target):
        with (
            closing(sqlite3.connect(source)) as src,
            closing(sqlite3.connect(target)) as dst,
        ):
            src.backup(dst)
            assert dst.execute("PRAGMA integrity_check").fetchone() == ("ok",)

    def run(client):
        return terminal(
            client.post("/api/query", json={"query": QUESTION}, headers=csrf(client))
        )

    def assert_healthy(client, *, ready=True):
        assert client.get("/healthz").json() == {"status": "alive"}
        response = client.get("/readyz")
        assert response.status_code == (200 if ready else 503)
        assert response.json() == {"status": "ready" if ready else "unavailable"}

    dw_path = tmp_path / "dw.sqlite"
    dw = create_engine(f"sqlite:///{dw_path.as_posix()}")
    saved = tmp_path / "backup"
    saved.mkdir()
    try:
        bind(app, service, meta, dw)
        verify_start(service)
        with (
            TestClient(app, base_url=PUBLIC) as north,
            TestClient(app, base_url=PUBLIC) as east,
            TestClient(app, base_url=PUBLIC) as admin,
        ):
            assert_healthy(north)
            for client, subject in (
                (north, "north-user"),
                (east, "east-user"),
                (admin, "admin-user"),
            ):
                assert issuer.login(client, subject).status_code == 303
            first = run(north)
            second = run(east)
            assert first["result_context"]["knowledge_version"] == versions[0]
            assert first["data"] != second["data"]
            headers = csrf(admin)
            selection = {"expected_active": versions[0], "expected_epoch": 0}
            assert (
                north.post(
                    f"/api/admin/releases/{versions[1]}/activate",
                    json=selection,
                    headers=csrf(north),
                ).status_code
                == 403
            )
            assert (
                admin.post(
                    f"/api/admin/releases/{versions[1]}/activate",
                    json=selection,
                    headers=headers,
                ).json()["active_version"]
                == versions[1]
            )
            assert run(north)["result_context"]["knowledge_version"] == versions[1]

            with hold_knowledge_lock(live_store):
                backup_database(tmp_path / "meta.sqlite", saved / "meta.sqlite")
                backup_database(dw_path, saved / "dw.sqlite")
                shutil.copytree(
                    live_store,
                    saved / "knowledge",
                    ignore=shutil.ignore_patterns("knowledge.lock"),
                )
                shutil.copy2(current_policy, saved / "policy-evidence.yaml")

            (live_store / f"{versions[1]}.values").unlink()
            verify_start(service)
            assert_healthy(north, ready=False)
            assert (
                north.post(
                    "/api/query", json={"query": QUESTION}, headers=csrf(north)
                ).status_code
                == 409
            )
            rollback = admin.post(
                "/api/admin/releases/rollback",
                json={"expected_active": versions[1], "expected_epoch": 1},
                headers=headers,
            )
            assert rollback.status_code == 200
            assert rollback.json()["active_version"] == versions[0]
            assert_healthy(north)
            recovered = run(north)
            assert recovered["data"] == first["data"]
            assert recovered["result_context"]["knowledge_version"] == versions[0]

        # Restore into new stores, not over the active files. Archived access
        # policy is evidence only; a later revocation must survive a restore.
        del policy["members"]["east-user"]
        current_policy.write_text(yaml.safe_dump(policy), encoding="utf-8")
        restored = tmp_path / "restored"
        restored.mkdir()
        backup_database(saved / "meta.sqlite", restored / "meta.sqlite")
        backup_database(saved / "dw.sqlite", restored / "dw.sqlite")
        shutil.copytree(saved / "knowledge", restored / "knowledge")
        restored_meta = create_engine(
            f"sqlite:///{(restored / 'meta.sqlite').as_posix()}"
        )
        restored_dw = create_engine(f"sqlite:///{(restored / 'dw.sqlite').as_posix()}")
        try:
            restored_service = AdminKnowledgeService(
                tmp_path / "unused.yaml", restored / "knowledge"
            )
            restored_service.enforce_pilot_contract = True
            vectors.manifests = restored_service.state_dir
            fresh_app = FastAPI()
            configure_pilot_auth(fresh_app, settings)
            fresh_app.state.pilot_auth.client.client_kwargs["transport"] = (
                httpx.MockTransport(issuer.handler)
            )
            for router in (query_router, admin_router, health_router):
                fresh_app.include_router(router)
            bind(fresh_app, restored_service, restored_meta, restored_dw)
            verify_start(restored_service)
            with (
                TestClient(fresh_app, base_url=PUBLIC) as north,
                TestClient(fresh_app, base_url=PUBLIC) as revoked,
                TestClient(fresh_app, base_url=PUBLIC) as admin,
            ):
                assert_healthy(north)
                assert issuer.login(revoked, "east-user").status_code == 403
                assert revoked.get("/api/query/history").status_code == 401
                assert issuer.login(north, "north-user").status_code == 303
                assert issuer.login(admin, "admin-user").status_code == 303
                assert (
                    admin.get("/api/admin/releases").json()["active_version"]
                    == versions[1]
                )
                north_record = f"/api/query/history/{first['history_id']}"
                east_record = f"/api/query/history/{second['history_id']}"
                assert north.get(north_record).json()["result"] == first["data"]
                assert north.get(east_record).status_code == 404
                assert admin.get(east_record).status_code == 404
                assert (
                    north.post(north_record + "/export", headers=csrf(north)).json()[
                        "result"
                    ]
                    == first["data"]
                )
                assert run(north)["data"] == first["data"]
                assert run(north)["result_context"]["knowledge_version"] == versions[1]
            assert len(audit_events) == 2
        finally:
            restored_meta.dispose()
            restored_dw.dispose()
    finally:
        dw.dispose()
        maintenance.set_available(True)
