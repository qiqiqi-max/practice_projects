import asyncio
from copy import deepcopy
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.agent.graph import route_after_validation
from app.agent.llm import build_model, query_model
from app.clients import mysql_client_manager as mysql
from app.clients.model_http import current_runtime, model_lifespan
from app.conf.app_config import app_config
from app.conf.system_settings import SystemConfig, SystemUpdate
from app.core import log
from app.core.operations import Operations
from app.services.admin_settings import AdminSettingsService


@pytest.fixture
def service(tmp_path, monkeypatch):
    service = AdminSettingsService(tmp_path / "settings.json", deepcopy(app_config))
    monkeypatch.setattr(mysql, "meta_mysql_client_manager", service.managers["db_meta"])
    monkeypatch.setattr(mysql, "dw_mysql_client_manager", service.managers["db_dw"])
    monkeypatch.setattr(service, "_check_pool", AsyncMock())
    return service


def test_hot_update_preserves_active_query_and_shares_model_limit(service):
    payload = service.system.read()
    payload["settings"].update(
        query_timeout=230,
        max_rows=7,
        sql_corrections=0,
        model_timeout=17,
        model_concurrency=1,
        model_retries=0,
        retry_wait=3,
        input_price=1.5,
        output_price=0,
    )
    payload["settings"]["pools"]["dw_size"] = 4
    usage = Operations()
    usage.record(
        dict(elapsed_ms=10, usage_reported_calls=1, tokens={"input_tokens": 2000})
    )

    async def run():
        initial = service.system.current
        model = build_model(app_config.llm)
        client = model.create_client()
        async with model_lifespan(model, client):
            async with mysql.pin_databases() as old, query_model() as original:
                await service.save_system(SystemUpdate.model_validate(payload))
                assert old.settings is initial
                assert old.dw.retired and old.dw.users == 1
                assert original.timeout == initial.model_timeout
                async with mysql.pin_databases() as new, query_model() as updated:
                    assert new.meta is old.meta and new.dw is not old.dw
                    assert new.dw.engine.pool.size() == 4
                    service._check_pool.assert_awaited_once_with("db_dw", new.dw)
                    assert (new.settings.query_timeout, new.settings.max_rows) == (
                        230,
                        7,
                    )
                    assert (
                        route_after_validation(
                            {
                                "error": "invalid",
                                "sql_corrections": new.settings.sql_corrections,
                            }
                        )
                        == "fail_sql"
                    )
                    assert (
                        route_after_validation(
                            {
                                "error": "invalid",
                                "sql_corrections": old.settings.sql_corrections,
                            }
                        )
                        == "correct_sql"
                    )
                    assert (
                        updated.timeout,
                        updated.max_retries,
                        updated.retry_wait,
                    ) == (17, 0, 3)
                    slots = current_runtime(original).slots
                    assert (
                        slots is current_runtime(updated).slots
                        and slots.total_tokens == 1
                    )
                    assert usage.snapshot()["cost_cny"] == 0.003
                assert not client.is_closed
            assert client.is_closed
        await service.managers["db_dw"].close()

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["connection", "log", "disk"])
def test_rejected_update_keeps_pools_logs_and_saved_settings(
    service, monkeypatch, tmp_path, failure
):
    async def run():
        first = service.system.read()
        first["settings"]["max_rows"] = 51
        saved = await service.save_system(SystemUpdate.model_validate(first))
        old_pool = service.managers["db_dw"].pool
        old_sinks = log._sinks
        monkeypatch.setattr(log, "resolve_project_path", lambda _: tmp_path)
        payload = service.system.read()
        payload["settings"]["pools"]["dw_size"] = 5
        payload["settings"]["max_rows"] = 12
        payload["settings"]["logs"].update(file_enabled=True, directory="logs/test")
        if failure == "connection":
            service._check_pool.side_effect = RuntimeError("unavailable")
        elif failure == "log":
            payload["settings"]["logs"]["rotation"] = "invalid"
        else:
            from pathlib import Path

            replace = Path.replace

            def fail_publish(path, target):
                if target == service.system.path:
                    raise OSError("disk full")
                return replace(path, target)

            monkeypatch.setattr(Path, "replace", fail_publish)
        with pytest.raises(OSError if failure == "disk" else HTTPException):
            await service.save_system(SystemUpdate.model_validate(payload))
        assert (
            service.system.read() == saved == SystemConfig(service.system.path).read()
        )
        assert service.managers["db_dw"].pool is old_pool and not old_pool.retired
        assert service._check_pool.await_args.args[1].retired
        assert log._sinks is old_sinks and old_sinks.active
        assert not list(service.system.path.parent.glob("*.pending"))

    asyncio.run(run())
