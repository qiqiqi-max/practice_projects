import asyncio
from copy import deepcopy
from dataclasses import asdict

import pytest
from fastapi import HTTPException

from app.conf.app_config import app_config


def make_service(tmp_path):
    from app.services.admin_settings import AdminSettingsService

    config = deepcopy(app_config)
    config.db_meta.password = "meta-canary-password"
    config.db_dw.password = "dw-canary-password"
    config.llm.api_key = "model-canary-secret"
    config.llm.base_url = "https://model.example/v1"
    return AdminSettingsService(tmp_path / "settings.json", config)


def update_body(service):
    current = service.read()
    result = {"revision": current["revision"]}
    for key, values in current["saved"].items():
        result[key] = {
            name: value for name, value in values.items() if not name.endswith("_set")
        }
    return result


def test_settings_read_never_returns_credentials(tmp_path):
    service = make_service(tmp_path)
    payload = service.read()
    assert "canary" not in str(payload)
    assert payload["effective"]["llm"]["api_key_set"] is True
    assert payload["saved"]["db_meta"]["password_set"] is True
    assert payload["restart_required"] is False


def test_save_preserves_blank_secrets_and_tracks_effective_config(
    tmp_path, monkeypatch
):
    from unittest.mock import AsyncMock

    from app.api.schemas.admin_settings_schema import SettingsUpdate

    service = make_service(tmp_path)
    payload = update_body(service)
    payload["llm"].update(model_name="changed-model", api_key="")
    checked = AsyncMock()
    monkeypatch.setattr(service, "_check_pool", checked)
    payload["db_dw"].update(password="", database="dw_next")
    response = asyncio.run(service.save(SettingsUpdate.model_validate(payload)))
    assert response["restart_required"] is False
    checked.assert_awaited_once_with("db_dw", service.managers["db_dw"].pool)
    asyncio.run(service.managers["db_dw"].close())
    assert response["saved"]["llm"]["model_name"] == "changed-model"
    assert response["effective"]["llm"] == response["saved"]["llm"]
    assert response["effective"]["db_dw"]["database"] == "dw_next"
    assert "canary" not in str(response)
    persisted = service._load_saved()
    assert persisted["llm"]["api_key"] == "model-canary-secret"
    assert persisted["db_dw"]["password"] == "dw-canary-password"


def test_stale_settings_revision_rejected_without_overwriting(tmp_path):
    from app.api.schemas.admin_settings_schema import SettingsUpdate

    service = make_service(tmp_path)
    payload = update_body(service)
    payload["llm"]["model_name"] = "first"
    asyncio.run(service.save(SettingsUpdate.model_validate(payload)))
    payload["llm"]["model_name"] = "second"
    with pytest.raises(HTTPException) as exc:
        asyncio.run(service.save(SettingsUpdate.model_validate(payload)))
    assert exc.value.status_code == 409
    assert service.read()["saved"]["llm"]["model_name"] == "first"


@pytest.mark.parametrize(
    "url",
    [
        "file:///secret",
        "https://model.example:bad/v1",
        "https://model.example:99999/v1",
        "https://user:pass@example.org/v1",
        "https://example.org/v1?key=secret",
    ],
)
def test_model_endpoint_rejects_non_http_and_embedded_secrets(url):
    from pydantic import ValidationError

    from app.api.schemas.admin_settings_schema import ModelSettingsInput

    with pytest.raises(ValidationError):
        ModelSettingsInput(model_name="model", base_url=url)


def test_runtime_override_loading_applies_only_supported_sections(tmp_path):
    import json

    from app.conf.admin_overrides import load_admin_overrides

    path = tmp_path / "admin" / "settings.json"
    path.parent.mkdir()
    path.write_text(
        json.dumps(
            {"llm": {"model_name": "new", "api_key": "private"}, "demo_mode": True}
        ),
        encoding="utf-8",
    )
    overrides = load_admin_overrides(tmp_path)
    assert overrides == {"llm": {"model_name": "new", "api_key": "private"}}


def test_invalid_stored_settings_fail_clearly_without_secret_echo(tmp_path):
    service = make_service(tmp_path)
    service.path.write_text('{"secret":"do-not-echo",', encoding="utf-8")
    with pytest.raises(HTTPException) as exc:
        service.read()
    assert exc.value.status_code == 503
    assert "do-not-echo" not in str(exc.value.detail)


def test_persisted_settings_apply_on_next_configuration_load(tmp_path):
    from app.api.schemas.admin_settings_schema import SettingsUpdate
    from app.conf.admin_overrides import load_admin_overrides

    config = deepcopy(app_config)
    from app.services.admin_settings import AdminSettingsService

    service = AdminSettingsService(tmp_path / "admin" / "settings.json", config)
    payload = update_body(service)
    payload["llm"].update(
        model_name="next-startup",
        api_key="replacement-key",
        base_url="https://test.example/v1",
    )
    asyncio.run(service.save(SettingsUpdate.model_validate(payload)))
    overrides = load_admin_overrides(tmp_path)
    for section, values in overrides.items():
        for key, value in values.items():
            setattr(getattr(config, section), key, value)
    after = AdminSettingsService(service.path, config).read()
    assert after["restart_required"] is False
    assert after["effective"]["llm"]["model_name"] == "next-startup"
    assert asdict(config.llm)["api_key"] == "replacement-key"


def test_changed_endpoint_requires_explicit_secret_before_save(tmp_path):
    from app.api.schemas.admin_settings_schema import SettingsUpdate

    service = make_service(tmp_path)
    payload = update_body(service)
    payload["llm"]["base_url"] = "https://different.example/v1"
    with pytest.raises(HTTPException) as exc:
        asyncio.run(service.save(SettingsUpdate.model_validate(payload)))
    assert exc.value.status_code == 422
    assert service.read()["restart_required"] is False


def test_mysql_url_preserves_reserved_characters_in_password():
    from sqlalchemy.engine import make_url

    from app.clients.mysql_client_manager import MySQLClientManager
    from app.conf.app_config import DBConfig

    manager = MySQLClientManager(
        DBConfig(
            host="localhost", port=3306, user="name", password="x@:/?#%", database="db"
        )
    )
    assert make_url(manager._get_url()).password == "x@:/?#%"


def test_override_strings_remain_literal_during_actual_config_load(tmp_path):
    import json

    from app.conf.app_config import load_app_config

    template = tmp_path / "app.yaml"
    # A complete base config is needed; use the project's structure with inert fake secrets.
    import yaml

    values = asdict(deepcopy(app_config))
    values["local_data_dir"] = str(tmp_path)
    values["db_meta"]["password"] = "secret-canary"
    values["db_dw"]["password"] = "fake-dw"
    values["llm"]["api_key"] = "fake-key"
    template.write_text(yaml.safe_dump(values), encoding="utf-8")
    path = tmp_path / "admin" / "settings.json"
    path.parent.mkdir()
    path.write_text(
        json.dumps(
            {
                "llm": {
                    "model_name": "${db_meta.password}",
                    "api_key": "literal-${dollars}",
                }
            }
        ),
        encoding="utf-8",
    )
    config = load_app_config(template)
    assert config.llm.model_name == "${db_meta.password}"
    assert config.llm.api_key == "literal-${dollars}"


def test_save_failure_keeps_running_model_and_saved_revision(tmp_path, monkeypatch):
    from app.api.schemas.admin_settings_schema import SettingsUpdate
    from app.services import admin_settings

    service = make_service(tmp_path)
    initial = service.read()
    original = service._config.llm
    body = update_body(service)
    body["llm"].update(model_name="new", api_key="new-key")

    def fail_write(*args):
        raise OSError("disk full")

    monkeypatch.setattr(admin_settings, "atomic_json", fail_write)
    with pytest.raises(OSError):
        asyncio.run(service.save(SettingsUpdate.model_validate(body)))
    assert service._config.llm is original
    assert service.read() == initial


def test_incomplete_model_does_not_replace_running_config(tmp_path):
    from app.api.schemas.admin_settings_schema import SettingsUpdate

    service = make_service(tmp_path)
    service._config.demo_mode = False
    initial = service.read()
    body = update_body(service)
    body["llm"].update(base_url="", api_key="key")
    with pytest.raises(HTTPException) as exc:
        asyncio.run(service.save(SettingsUpdate.model_validate(body)))
    assert exc.value.status_code == 422
    assert service.read() == initial


def test_database_switch_leases_both_pools_until_request_finishes(
    tmp_path, monkeypatch
):
    from unittest.mock import AsyncMock

    from app.api.schemas.admin_settings_schema import SettingsUpdate
    from app.clients import mysql_client_manager as mysql

    service = make_service(tmp_path)
    meta, dw = service.managers["db_meta"], service.managers["db_dw"]
    monkeypatch.setattr(mysql, "meta_mysql_client_manager", meta)
    monkeypatch.setattr(mysql, "dw_mysql_client_manager", dw)
    monkeypatch.setattr(service, "_check_pool", AsyncMock())
    original_meta, original_dw = meta.pool, dw.pool
    for pool in (original_meta, original_dw):
        pool.engine = AsyncMock()
        pool.session_factory = object()
    original_factory = original_meta.session_factory
    body = update_body(service)
    body["db_meta"]["password"] = "replaced-password"
    body["db_dw"]["database"] = "second_dw"

    async def run():
        async with mysql.pin_databases() as first, mysql.pin_databases() as second:
            original_source_generation = first.source_generation
            changed = await service.save(SettingsUpdate.model_validate(body))
            assert changed == service.read()
            assert not changed["restart_required"]
            assert changed["saved"] == changed["effective"]
            assert "replaced-password" not in str(changed)
            assert meta.config.password == "replaced-password"
            assert service._config.db_dw.database == "second_dw"
            assert first.meta is second.meta is original_meta
            assert (
                first.source_generation
                == second.source_generation
                == original_source_generation
            )
            assert first.meta.session_factory is original_factory
            assert first.dw is second.dw is original_dw
            async with mysql.pin_databases() as current:
                assert current.meta is meta.pool and current.meta is not original_meta
                assert current.dw is dw.pool and current.dw is not original_dw
                assert current.source_generation != original_source_generation
                assert current.dw.session_factory.kw["bind"] is dw.engine
                assert current.meta.session_factory.kw["bind"] is meta.engine
            for pool in (original_meta, original_dw):
                assert pool.retired
                pool.engine.dispose.assert_not_awaited()
        for pool in (original_meta, original_dw):
            pool.engine.dispose.assert_awaited_once()
        await meta.close()
        await dw.close()

    asyncio.run(run())


def test_database_source_generation_depends_on_routing_coordinates():
    from dataclasses import replace

    from app.clients.mysql_client_manager import DatabaseSnapshot, MySQLPool
    from app.conf.app_config import DBConfig
    from app.conf.system_settings import SystemSettings

    cfg = DBConfig("localhost", 3306, "reader", "fake", "dw")
    meta = MySQLPool(cfg)

    def generation(**changes):
        return DatabaseSnapshot(
            meta, MySQLPool(replace(cfg, **changes)), SystemSettings()
        ).source_generation

    initial = generation()
    assert generation(user="other", password="changed") == initial
    assert generation(host="elsewhere") != initial
    assert generation(port=3307) != initial
    assert generation(database="other_dw") != initial


@pytest.mark.parametrize("failure", ["db_meta", "db_dw", "write"])
def test_database_switch_is_all_or_nothing(tmp_path, monkeypatch, failure):
    from app.api.schemas.admin_settings_schema import SettingsUpdate
    from app.services import admin_settings

    service = make_service(tmp_path)
    initial = service.read()
    original = {name: manager.pool for name, manager in service.managers.items()}
    candidates = {}

    async def check(name, pool):
        candidates[name] = pool
        if failure == name:
            raise RuntimeError("hidden-database-password")

    def fail_write(*args):
        raise OSError("disk full")

    monkeypatch.setattr(service, "_check_pool", check)
    if failure == "write":
        monkeypatch.setattr(admin_settings, "atomic_json", fail_write)
    payload = update_body(service)
    payload["db_meta"]["database"] = "replacement_meta"
    payload["db_dw"]["database"] = "replacement_dw"
    payload["llm"]["model_name"] = "replacement_model"
    with pytest.raises(OSError if failure == "write" else HTTPException) as exc:
        asyncio.run(service.save(SettingsUpdate.model_validate(payload)))
    assert "hidden-database-password" not in str(exc.value)
    assert len(candidates) == (1 if failure == "db_meta" else 2)
    assert all(pool.retired for pool in candidates.values())
    assert not service.path.exists()
    assert service.read() == initial
    for name, manager in service.managers.items():
        assert manager.pool is original[name] and not manager.pool.retired


def test_database_switch_rejects_reusing_password_on_other_host(tmp_path):
    from app.api.schemas.admin_settings_schema import SettingsUpdate

    service = make_service(tmp_path)
    initial = service.read()
    payload = update_body(service)
    payload["db_dw"]["host"] = "other.example"
    with pytest.raises(HTTPException) as exc:
        asyncio.run(service.save(SettingsUpdate.model_validate(payload)))
    assert exc.value.status_code == 422
    assert service.read() == initial


def test_meta_switch_checks_published_catalog_before_unblocking(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock, MagicMock

    from app.api.schemas.admin_settings_schema import SettingsUpdate
    from app.clients.mysql_client_manager import MySQLClientManager
    from app.core.maintenance import MaintenanceState
    from app.repositories.mysql.meta.migrations import check_metadata_schema
    from app.services import admin_settings
    from app.services.admin_knowledge import AdminKnowledgeService

    maintenance = MaintenanceState()
    maintenance.set_available(False)
    monkeypatch.setattr(admin_settings, "maintenance", maintenance)
    service = make_service(tmp_path)
    knowledge = AdminKnowledgeService(tmp_path / "meta.yaml", tmp_path)
    service.knowledge = knowledge
    verify = AsyncMock(side_effect=RuntimeError("catalog missing"))
    monkeypatch.setattr(knowledge, "verify_active", verify)
    connection = AsyncMock()
    candidate_factory = object()

    def init(manager):
        manager.pool.engine = MagicMock()
        manager.pool.engine.connect.return_value.__aenter__.return_value = connection
        manager.pool.engine.dispose = AsyncMock()
        manager.pool.session_factory = candidate_factory

    monkeypatch.setattr(MySQLClientManager, "init", init)
    body = update_body(service)
    body["db_meta"]["database"] = "new_meta"
    payload = SettingsUpdate.model_validate(body)
    original = service.managers["db_meta"].pool

    async def run():
        with pytest.raises(HTTPException) as exc:
            await service.save(payload)
        assert exc.value.status_code == 422
        connection.run_sync.assert_awaited_once_with(check_metadata_schema)
        verify.assert_awaited_once_with(meta_factory=candidate_factory)
        assert service.managers["db_meta"].pool is original
        assert not service.path.exists() and maintenance.snapshot()["blocked"]
        verify.side_effect = None
        await service.save(payload)
        assert not maintenance.snapshot()["blocked"]
        assert service.managers["db_meta"].session_factory is candidate_factory

    asyncio.run(run())


def test_build_protects_database_pair_but_allows_model_save(tmp_path, monkeypatch):
    from app.api.schemas.admin_settings_schema import SettingsUpdate
    from app.core.maintenance import MaintenanceState
    from app.services import admin_settings

    maintenance = MaintenanceState()
    maintenance.start_build()
    monkeypatch.setattr(admin_settings, "maintenance", maintenance)
    service = make_service(tmp_path)
    body = update_body(service)
    body["db_dw"]["database"] = "next_dw"
    with pytest.raises(HTTPException) as exc:
        asyncio.run(service.save(SettingsUpdate.model_validate(body)))
    assert exc.value.status_code == 409
    assert not service.path.exists()
    body = update_body(service)
    body["llm"]["model_name"] = "new-model"
    result = asyncio.run(service.save(SettingsUpdate.model_validate(body)))
    assert result["effective"]["llm"]["model_name"] == "new-model"
