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


def test_oidc_and_department_isolation_through_normal_routes(pilot):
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
