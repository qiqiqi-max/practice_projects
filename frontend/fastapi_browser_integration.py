"""Isolated browser + FastAPI regression without mocked HTTP responses.

The script builds a temporary local server from the project's real query router
and QueryService. Only storage is redirected to throwaway SQLite files filled
from ``sql/dw.sql``; query execution, SSE streaming and query history still go
through the production service/repository code over real HTTP.
"""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import sys
import tempfile
import threading
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import uvicorn
from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "frontend"
DIST = FRONTEND / "dist"
TMP = tempfile.TemporaryDirectory(prefix="sdqa-browser-integration-")
BASE = Path(TMP.name)

# The configuration modules read these values at import time. Override before
# importing anything from app so no real local data or auth policy is consulted.
os.environ["SMART_DATA_QUERYING_AGENT_LOCAL_DATA_DIR"] = str(BASE / "local-data")
os.environ["SMART_DATA_QUERYING_AGENT_DEMO_MODE"] = "true"
os.environ["SMART_DATA_QUERYING_AGENT_LOCAL_MODE"] = "true"
os.environ["SDQA_STORAGE_ROOT"] = str(BASE / "storage")
os.environ["SDQA_AUTH_MODE"] = "local"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

QUESTION = "统计2025年第一季度各大区的GMV"
EXPECTED_REGION_GMV = [
    {"地区": "华东", "销售额": 107373.0},
    {"地区": "华南", "销售额": 70202.0},
    {"地区": "华北", "销售额": 41099.5},
    {"地区": "西南", "销售额": 31528.0},
    {"地区": "华中", "销售额": 28957.0},
]


class AsyncSessionAdapter:
    """Bridge sync SQLite sessions to the async repository interfaces."""

    def __init__(self, session):
        self._session = session

    async def execute(self, *args, **kwargs):
        return self._session.execute(*args, **kwargs)

    def add(self, value):
        self._session.add(value)

    async def commit(self):
        self._session.commit()

    async def refresh(self, value):
        self._session.refresh(value)


def prepare_stores() -> tuple[object, object]:
    """Create throwaway metadata and teaching warehouse SQLite databases."""
    from app.conf.system_settings import SystemSettings, system_config
    from app.models.query_history import QueryHistoryMySQL

    (BASE / "local-data" / "admin").mkdir(parents=True)
    system_config.path = BASE / "local-data" / "admin" / "system.json"
    settings = SystemSettings()
    logs = settings.logs.model_copy(
        update={"console_enabled": False, "file_enabled": False}
    )
    system_config.current = settings.model_copy(update={"logs": logs})

    meta = create_engine(f"sqlite:///{(BASE / 'meta.sqlite').as_posix()}")
    QueryHistoryMySQL.__table__.create(meta)

    warehouse = create_engine(f"sqlite:///{(BASE / 'dw.sqlite').as_posix()}")
    with closing(sqlite3.connect(BASE / "dw.sqlite")) as db:
        script = (ROOT / "sql" / "dw.sql").read_text(encoding="utf-8")
        for statement in map(str.strip, script.split(";")):
            if statement.startswith(("CREATE TABLE", "INSERT INTO")):
                db.execute(statement)
        db.commit()
    return meta, warehouse


def build_app(meta, warehouse):
    from app.api.dependencies import get_meta_session, get_query_service
    from app.api.pilot_auth import configure_pilot_auth
    from app.api.routers.query_router import query_router
    from app.conf.system_settings import system_config
    from app.repositories.mysql.dw.dw_mysql_repository import DWMySQLRepository
    from app.repositories.mysql.meta.query_history_repository import (
        QueryHistoryRepository,
    )
    from app.services.query_service import QueryService

    app = FastAPI()
    # Reuse the production auth router and local-mode gate; no OIDC or real policy.
    configure_pilot_auth(app, None)
    app.include_router(query_router)

    async def meta_session():
        with Session(meta) as session:
            yield AsyncSessionAdapter(session)

    app.dependency_overrides[get_meta_session] = meta_session

    def query_service():
        settings = system_config.current
        with Session(meta) as meta_session, Session(warehouse) as dw_session:
            yield QueryService(
                meta_mysql_repository=None,
                embedding_client=None,
                dw_mysql_repository=DWMySQLRepository(
                    AsyncSessionAdapter(dw_session), settings=settings
                ),
                column_qdrant_repository=None,
                metric_qdrant_repository=None,
                value_es_repository=None,
                query_history_repository=QueryHistoryRepository(
                    AsyncSessionAdapter(meta_session)
                ),
                meta_session_factory=None,
                demo_mode=True,
                knowledge_version="legacy",
                source_generation="teaching-dw",
                settings=settings,
            )

    app.dependency_overrides[get_query_service] = query_service

    if not DIST.is_dir() or not (DIST / "index.html").is_file():
        raise RuntimeError(
            "frontend/dist not found; run `pnpm build` in frontend first"
        )
    app.mount("/assets", StaticFiles(directory=DIST / "assets"), name="assets")

    @app.get("/")
    def index():
        return FileResponse(DIST / "index.html")

    return app


class LocalServer:
    def __init__(self, app):
        self.socket = socket.socket()
        self.socket.bind(("127.0.0.1", 0))
        self.port = self.socket.getsockname()[1]
        self.socket.listen(128)
        self.server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="warning")
        )
        self.thread = threading.Thread(
            target=self._run, name="sdqa-integration-server", daemon=True
        )
        self.client = httpx.Client(base_url=self.origin, trust_env=False, timeout=10)

    @property
    def origin(self):
        return f"http://127.0.0.1:{self.port}"

    def _run(self):
        try:
            self.server.run(sockets=[self.socket])
        except BaseException:
            import traceback

            traceback.print_exc()

    def __enter__(self):
        try:
            self.thread.start()
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                try:
                    response = self.client.get("/api/auth/session")
                    if response.status_code == 200:
                        assert response.json() == {"mode": "local", "user": None}
                        return self
                except httpx.HTTPError:
                    time.sleep(0.05)
            raise RuntimeError("local FastAPI server did not become ready")
        except BaseException:
            self.__exit__()
            raise

    def __exit__(self, *_exc):
        self.client.close()
        self.server.should_exit = True
        if self.thread.is_alive():
            self.thread.join(timeout=10)
        self.socket.close()


def is_history_list_response(response) -> bool:
    parsed = urlparse(response.url)
    return (
        response.request.method == "GET"
        and parsed.path == "/api/query/history"
        and parse_qs(parsed.query).get("limit") == ["6"]
    )


def parse_sse_result(response) -> dict:
    text = response.text()
    assert response.status == 200, text
    assert "text/event-stream" in response.headers.get("content-type", ""), (
        response.headers.get("content-type")
    )
    events = [
        json.loads(line.removeprefix("data: "))
        for line in text.splitlines()
        if line.startswith("data: ")
    ]
    assert events, text
    assert any(event.get("type") == "progress" for event in events), events
    result = events[-1]
    assert result["type"] == "result", result
    return result


def show_table_tab(page) -> None:
    tab = page.get_by_role("tab", name="数据报表")
    if tab.get_attribute("aria-selected") != "true":
        tab.click()
    expect(page.get_by_role("tabpanel", name="数据报表")).to_be_visible()


def browser_check(server):
    """Drive the built frontend through a real browser against the local API."""
    page_errors: list[str] = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            page = browser.new_page(
                viewport={"width": 1440, "height": 900}, reduced_motion="reduce"
            )
            page.set_default_timeout(15000)
            page.on("pageerror", lambda error: page_errors.append(str(error)))

            # Wait for the initial home history request before interacting.
            with page.expect_response(is_history_list_response) as initial_info:
                page.goto(server.origin)
            initial_history = initial_info.value
            assert initial_history.status == 200, initial_history.text()
            assert initial_history.json() == []

            expect(page.get_by_role("heading", name="数据查询")).to_be_visible()
            expect(page.get_by_role("heading", name="示例查询")).to_be_visible()
            textbox = page.locator("#query-input")
            textbox.fill(QUESTION)

            with page.expect_response(
                lambda response: (
                    response.request.method == "POST"
                    and urlparse(response.url).path == "/api/query"
                )
            ) as query_info:
                textbox.press("Enter")

            result = parse_sse_result(query_info.value)
            data = result["data"]
            assert data == EXPECTED_REGION_GMV, data
            result_context = result["result_context"]
            assert result_context["source_generation"] == "teaching-dw", result_context
            assert not result_context.get("source"), result_context
            assert result["history_id"], result

            show_table_tab(page)
            expect(page.locator("tbody tr").first).to_contain_text(data[0]["地区"])

            # Reload to verify the persisted history list endpoint.
            with page.expect_response(is_history_list_response) as reload_info:
                page.reload()
            history_response = reload_info.value
            assert history_response.status == 200, history_response.text()
            items = history_response.json()
            assert isinstance(items, list)
            assert len(items) == 1
            summary = next(
                (item for item in items if item["id"] == result["history_id"]),
                None,
            )
            assert summary is not None, items
            assert summary["query"] == QUESTION
            assert summary["status"] == "done"
            assert summary["row_count"] == len(data)

            history_item = page.locator("aside").get_by_text(QUESTION, exact=True)
            expect(history_item).to_be_visible()
            with page.expect_response(
                lambda response: (
                    response.request.method == "GET"
                    and urlparse(response.url).path
                    == f"/api/query/history/{result['history_id']}"
                )
            ) as detail_info:
                history_item.click()
            detail_response = detail_info.value
            assert detail_response.status == 200, detail_response.text()
            payload = detail_response.json()
            assert payload["result"] == data
            assert payload["sql"] == result["sql"]
            assert payload["result_context"] == result["result_context"]
            assert payload["row_count"] == len(data)

            show_table_tab(page)
            expect(page.locator("tbody tr").first).to_contain_text(data[0]["地区"])

            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            assert not page_errors, page_errors
        finally:
            browser.close()


def main():
    meta = warehouse = None
    try:
        meta, warehouse = prepare_stores()
        app = build_app(meta, warehouse)
        with LocalServer(app) as server:
            browser_check(server)
        print("Passed isolated browser + FastAPI integration")
    finally:
        if meta is not None:
            meta.dispose()
        if warehouse is not None:
            warehouse.dispose()
        TMP.cleanup()


if __name__ == "__main__":
    main()
