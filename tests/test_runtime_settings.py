"""Exercise the API on a single live event loop, with isolated application state."""

import asyncio
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_enterprise_pilot import ISSUER, PUBLIC, TestIssuer

from app.api.pilot_auth import PilotAuth, configure_pilot_auth
from app.api.routers import admin_router as routes
from app.conf.app_config import app_config
from app.conf.pilot_auth import load_pilot_auth_settings
from app.conf.runtime_settings import RuntimeRecord
from app.core.knowledge_lock import hold_knowledge_lock
from app.core.maintenance import maintenance
from app.services import admin_runtime as admin
from app.services import runtime_switch as runtime
from app.services.admin_audit import AdminAudit
from app.services.admin_knowledge import AdminKnowledgeService

URL = "/api/admin/runtime-settings"


def editable(response):
    body = response.json()
    for key in ("local_mode", "storage_root", "auth_changed"):
        body.pop(key, None)
    for key in ("session_secret_set", "client_secret_set"):
        body["auth"].pop(key)
    return body


@pytest.fixture
def live(tmp_path, monkeypatch):
    folder = tmp_path / "initial" / "admin"
    folder.mkdir(parents=True)
    monkeypatch.setenv("SDQA_STORAGE_ROOT", str(tmp_path / "stores"))
    monkeypatch.setattr(app_config, "runtime_path", folder / "runtime.json")
    monkeypatch.setattr(app_config, "local_data_dir", str(folder.parent))
    monkeypatch.setattr(app_config, "demo_mode", False)
    monkeypatch.setattr(app_config, "local_mode", True)
    monkeypatch.setattr(app_config.llm, "api_key", "fixture")
    monkeypatch.setattr(app_config.llm, "base_url", "https://model.example")
    monkeypatch.setattr(app_config.llm, "model_name", "fixture")
    for section in (app_config.qdrant, app_config.embedding, app_config.es):
        for name, value in vars(section).items():
            monkeypatch.setattr(section, name, value)
    monkeypatch.setattr(maintenance, "_blocked", False)
    monkeypatch.setattr(admin, "state_dir", folder)
    monkeypatch.setattr(
        admin,
        "knowledge_service",
        AdminKnowledgeService(tmp_path / "meta.yaml", folder),
    )
    monkeypatch.setattr(admin.settings_service, "path", folder / "settings.json")
    monkeypatch.setattr(admin.settings_service.system, "path", folder / "system.json")
    audit = AdminAudit(folder / "audit.json")
    monkeypatch.setattr(admin, "audit", audit)
    monkeypatch.setattr(routes, "audit", audit)
    for manager in (runtime.meta, runtime.warehouse):
        engine = MagicMock()
        engine.connect.return_value.__aenter__.return_value = AsyncMock()
        monkeypatch.setattr(manager.pool, "engine", engine)
    for manager in (runtime.vectors, runtime.embedding, runtime.search):
        monkeypatch.setattr(manager, "client", AsyncMock())
    runtime.embedding.client.aembed_query.return_value = [
        0.1
    ] * app_config.qdrant.embedding_size
    monkeypatch.setattr(
        runtime.vectors, "init", lambda: setattr(runtime.vectors, "client", AsyncMock())
    )
    monkeypatch.setattr(admin.knowledge_service, "verify_active", AsyncMock())

    @asynccontextmanager
    async def life(app):
        app.state.storage_lock = ExitStack()
        app.state.storage_lock.enter_context(hold_knowledge_lock(folder))
        app.state.model_stack = AsyncExitStack()
        try:
            yield
        finally:
            app.state.storage_lock.close()
            await app.state.model_stack.aclose()

    app = FastAPI(lifespan=life)
    configure_pilot_auth(app, None)
    app.include_router(routes.admin_router)
    with TestClient(
        app, base_url="https://127.0.0.1", client=("127.0.0.1", 12345)
    ) as client:
        yield client


def test_directory_move_changes_all_writers_and_preserves_backup(live, tmp_path):
    payload = editable(live.get(URL))
    src = tmp_path / "initial"
    (src / "sources").mkdir()
    (src / "sources/orders.sqlite").write_bytes(b"snapshot")
    admin.audit.record("old")
    payload["local_data_dir"] = "copy"
    result = live.put(URL, json=payload)
    assert result.status_code == 200, result.text
    target = tmp_path / "stores/copy"
    assert (target / "sources/orders.sqlite").read_bytes() == b"snapshot"
    assert (
        admin.settings_service.path.parent
        == admin.knowledge_service.state_dir
        == target / "admin"
    )
    assert admin.settings_service.system.path == target / "admin/system.json"
    assert [row["action"] for row in admin.audit.read()["items"]] == [
        "runtime.settings.save",
        "old",
    ]
    assert len(AdminAudit(src / "admin/audit.json").read()["items"]) == 1
    assert RuntimeRecord.load(src / "admin/runtime.json").local_data_dir == str(target)
    with hold_knowledge_lock(src / "admin"), pytest.raises(RuntimeError):
        with hold_knowledge_lock(target / "admin"):
            pytest.fail("lost active directory lock")
    assert live.put(URL, json=payload).status_code == 409
    updated = editable(result)
    updated["local_data_dir"] = "../initial"
    assert live.put(URL, json=updated).status_code == 422
    assert editable(live.get(URL)) == editable(result)


def test_failed_migration_reopens_original_store(live, tmp_path):
    payload = editable(live.get(URL))
    old = runtime.vectors.client
    admin.knowledge_service.verify_active.side_effect = RuntimeError("private details")
    result = live.put(URL, json={**payload, "local_data_dir": "next"})
    assert result.status_code == 422 and "private details" not in result.text
    assert editable(live.get(URL)) == payload
    old.close.assert_awaited_once()
    assert runtime.vectors.client is not old and runtime.vectors.client is not None
    assert admin.state_dir == tmp_path / "initial/admin"
    assert not app_config.runtime_path.exists()
    assert not live.get(URL + "/progress").json()["stage"]
    assert not (tmp_path / "stores/next").exists()
    admin.knowledge_service.verify_active.side_effect = None
    assert live.put(URL, json={**payload, "local_data_dir": "next"}).status_code == 200


def test_auth_switch_uses_new_session_signer_and_revokes_old_login(
    live, tmp_path, monkeypatch
):
    issuer = TestIssuer()
    original_init = PilotAuth.__init__

    def init(self, settings):
        original_init(self, settings)
        self.client.client_kwargs["transport"] = httpx.MockTransport(issuer.handler)

    monkeypatch.setattr(PilotAuth, "__init__", init)
    policy = tmp_path / "access.yaml"
    policy.write_text(
        yaml.safe_dump(
            {
                "departments": {"ops": {"name": "Ops", "regions": ["R004"]}},
                "members": {
                    "admin-user": {
                        "role": "admin",
                        "name": "Admin",
                        "department": "ops",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    payload = editable(live.get(URL))
    payload["auth"] = dict(
        enabled=True,
        issuer=ISSUER,
        client_id="pilot",
        public_origin=PUBLIC,
        client_secret="private-fixture",
        session_secret="test-signing-key-" * 3,
        policy_path=str(policy),
    )
    result = live.put(URL, json=payload)
    assert result.status_code == 200, result.text
    assert (
        "private-fixture" not in result.text and "test-signing-key" not in result.text
    )
    assert load_pilot_auth_settings().client_id == "pilot"
    assert live.get(URL).status_code == 401
    assert issuer.login(live, "admin-user").status_code == 303
    csrf = live.get("/api/auth/session").json()["csrf_token"]
    updated = editable(live.get(URL))
    updated["auth"]["session_secret"] = "replacement-key-" * 4
    assert live.put(URL, json=updated).status_code == 403
    result = live.put(URL, json=updated, headers={"x-csrf-token": csrf})
    assert result.status_code == 200, result.text
    assert live.get(URL).status_code == 401
    assert issuer.login(live, "admin-user").status_code == 303
    csrf = live.get("/api/auth/session").json()["csrf_token"]
    updated = editable(live.get(URL))
    updated["auth"]["enabled"] = False
    assert (
        live.put(URL, json=updated, headers={"x-csrf-token": csrf}).status_code == 200
    )
    assert live.get("/api/auth/session").json()["mode"] == "local"
    assert load_pilot_auth_settings() is None
    assert "private-fixture" not in app_config.runtime_path.read_text(encoding="utf-8")


def test_switch_waits_for_inflight_requests_and_reports_progress(live):
    async def exercise():
        entered, finish = asyncio.Event(), asyncio.Event()

        @live.app.get("/slow")
        async def slow():
            entered.set()
            await finish.wait()
            return app_config.demo_mode

        transport = httpx.ASGITransport(app=live.app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1"
        ) as client:
            pending = asyncio.create_task(client.get("/slow"))
            await entered.wait()
            body = editable(await client.get(URL))
            switching = asyncio.create_task(
                client.put(URL, json={**body, "mode": "demo"})
            )
            try:
                async with asyncio.timeout(3):
                    while not (await client.get(URL + "/progress")).json()["stage"]:
                        await asyncio.sleep(0.01)
                assert (await client.get(URL)).status_code == 503
                assert not switching.done()
            finally:
                finish.set()
            assert (await pending).json() is False
            assert (await switching).json()["mode"] == "demo"
            assert (await client.get("/slow")).json() is True
            response = await client.put(
                URL, json={**editable(await client.get(URL)), "mode": "local"}
            )
            assert response.status_code == 200
            assert (await client.get("/slow")).json() is False

    live.portal.call(exercise)


def test_failed_external_switch_keeps_local_clients_and_revision(live, monkeypatch):
    payload = editable(live.get(URL))
    previous = runtime.vectors.client, runtime.search.client, runtime.embedding.client
    candidate = AsyncMock()
    candidate.ping.return_value = False
    monkeypatch.setattr(
        runtime.search, "init", lambda: setattr(runtime.search, "client", candidate)
    )
    result = live.put(URL, json={**payload, "mode": "external"})
    assert result.status_code == 422
    assert editable(live.get(URL)) == payload
    assert (
        runtime.vectors.client,
        runtime.search.client,
        runtime.embedding.client,
    ) == previous
    candidate.close.assert_awaited_once()
    assert app_config.local_mode
    assert not app_config.runtime_path.exists()


def test_external_switch_rebuilds_and_verifies_before_publishing(
    live, monkeypatch, tmp_path
):
    payload = editable(live.get(URL))
    (tmp_path / "initial/value_index.json").write_text(
        '[{"id":"a","value":"east","column_id":"region"}]'
    )
    candidate = AsyncMock()
    candidate.indices.exists.return_value = False
    candidate.bulk.return_value = {"errors": False}
    candidate.count.return_value = {"count": 1}
    monkeypatch.setattr(
        runtime.search, "init", lambda: setattr(runtime.search, "client", candidate)
    )
    remote = AsyncMock()
    remote.aembed_query.return_value = [0.1, 0.2]
    remote.aembed_documents.side_effect = lambda texts: [[0.1, 0.2] for _ in texts]
    monkeypatch.setattr(
        runtime.embedding, "init", lambda: setattr(runtime.embedding, "client", remote)
    )
    for manager in (runtime.meta, runtime.warehouse):
        monkeypatch.setattr(manager.pool, "session_factory", MagicMock())
    catalog = {
        "tables": [
            {
                "name": "orders",
                "columns": [
                    dict(
                        id="orders.n",
                        name="n",
                        alias=[],
                        type="INT",
                        role="",
                        examples=[],
                        description="quantity",
                    )
                ],
            }
        ],
        "metrics": [],
    }
    monkeypatch.setattr(
        runtime.MetaMySQLRepository,
        "get_query_catalog",
        AsyncMock(return_value=catalog),
    )
    payload["retrieval"]["dimension"] = 2
    result = live.put(URL, json={**payload, "mode": "external"})
    assert result.status_code == 200, result.text
    assert not app_config.local_mode
    record = RuntimeRecord.load(app_config.runtime_path)
    assert record.vector_namespace and record.value_namespace
    assert runtime.vectors.client.upsert.await_args.kwargs["collection_name"].endswith(
        record.vector_namespace
    )
    assert candidate.bulk.await_args.kwargs["operations"][1]["value"] == "east"
    admin.knowledge_service.verify_active.assert_awaited_once()
