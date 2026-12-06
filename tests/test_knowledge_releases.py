import asyncio

import pytest
from fastapi import HTTPException

from app.core import maintenance as gate_module
from app.services import admin_knowledge
from app.services.admin_knowledge import AdminKnowledgeService


@pytest.fixture
def release_service(tmp_path, monkeypatch):
    gate = gate_module.MaintenanceState()
    monkeypatch.setattr(admin_knowledge, "maintenance", gate)
    config = tmp_path / "meta.yaml"
    config.write_text("tables: []\nmetrics: []\n", encoding="utf-8")
    service = AdminKnowledgeService(config, tmp_path / "releases")
    return service, gate


def test_candidate_build_allows_queries_and_keeps_old_release(
    release_service, monkeypatch
):
    service, gate = release_service

    async def exercise():
        begin = asyncio.Event()
        finish = asyncio.Event()

        async def build(snapshot, progress):
            begin.set()
            await finish.wait()
            return {
                "tables": 0,
                "columns": 0,
                "metrics": 0,
                "column_vectors": 0,
                "metric_vectors": 0,
                "values": 0,
            }

        monkeypatch.setattr(service, "_execute_build", build)
        release_query = gate.reserve_query()
        candidate = await service.start_build()
        await asyncio.wait_for(begin.wait(), 1)
        second_query = gate.reserve_query()
        second_query()
        assert service.active_version() == "legacy"
        finish.set()
        await asyncio.wait_for(asyncio.gather(*service._tasks), 1)
        release_query()
        assert service.active_version() == "legacy"
        assert service.release_status()["versions"][0]["id"] == candidate["id"]
        assert gate.snapshot() == {
            "building": False,
            "blocked": False,
            "active_queries": 0,
        }

    asyncio.run(exercise())


def test_switch_epoch_rejects_stale_rollback_after_returning_to_same_version(
    release_service, monkeypatch
):
    service, _ = release_service

    async def build(snapshot, progress):
        return {"tables": 1}

    async def verify(version, counts=None):
        return {"tables": 1}

    monkeypatch.setattr(service, "_execute_build", build)
    monkeypatch.setattr(service, "_verify_version", verify)

    async def exercise():
        a = await service.start_build()
        await asyncio.gather(*service._tasks)
        b = await service.start_build()
        await asyncio.gather(*service._tasks)
        original = await service.activate(a["id"], expected_active="legacy")
        await service.activate(b["id"], expected_active=a["id"])
        await service.activate(a["id"], expected_active=b["id"])
        with pytest.raises(HTTPException) as caught:
            await service.rollback(
                expected_active=a["id"], expected_epoch=original["epoch"]
            )
        assert caught.value.status_code == 409
        assert service.active_version() == a["id"]

    asyncio.run(exercise())


def test_backend_and_bootstrap_share_exclusive_state_lock(tmp_path):
    from app.core.knowledge_lock import hold_knowledge_lock

    with hold_knowledge_lock(tmp_path), pytest.raises(RuntimeError, match="正由后端"):
        with hold_knowledge_lock(tmp_path):
            pytest.fail("a second process could enter the knowledge state directory")
    with hold_knowledge_lock(tmp_path):
        pass


def test_publish_and_rollback_survive_restart_and_reject_stale_selection(
    release_service, monkeypatch
):
    service, gate = release_service

    async def build(snapshot, progress):
        return {
            "tables": 0,
            "columns": 0,
            "metrics": 0,
            "column_vectors": 0,
            "metric_vectors": 0,
            "values": 0,
        }

    async def verify(version, counts=None):
        pass

    monkeypatch.setattr(service, "_execute_build", build)
    monkeypatch.setattr(service, "_verify_version", verify)

    async def exercise():
        first = await service.start_build()
        await asyncio.gather(*service._tasks)
        await service.activate(first["id"], expected_active="legacy")
        second = await service.start_build()
        await asyncio.gather(*service._tasks)
        with pytest.raises(HTTPException) as caught:
            await service.activate(second["id"], expected_active="legacy")
        assert caught.value.status_code == 409
        await service.activate(second["id"], expected_active=first["id"])

        restarted = AdminKnowledgeService(service.config_path, service.state_dir)
        monkeypatch.setattr(restarted, "_verify_version", verify)
        restarted.recover()
        assert restarted.active_version() == second["id"]
        await restarted.rollback(expected_active=second["id"])
        assert restarted.active_version() == first["id"]
        assert not gate.snapshot()["blocked"]

    asyncio.run(exercise())


def test_failed_activation_leaves_existing_version_available(
    release_service, monkeypatch
):
    service, gate = release_service

    async def build(snapshot, progress):
        return {"tables": 1}

    async def verify(version, counts=None):
        raise RuntimeError("candidate index unavailable")

    monkeypatch.setattr(service, "_execute_build", build)
    monkeypatch.setattr(service, "_verify_version", verify)

    async def exercise():
        candidate = await service.start_build()
        await asyncio.gather(*service._tasks)
        with pytest.raises(HTTPException) as caught:
            await service.activate(candidate["id"], expected_active="legacy")
        assert caught.value.status_code == 409
        assert service.active_version() == "legacy"
        gate.reserve_query()()

    asyncio.run(exercise())


def test_query_dependencies_pin_one_version_per_request(monkeypatch):
    from fastapi import Depends, FastAPI
    from fastapi.testclient import TestClient

    from app.api import dependencies

    versions = iter(("a" * 32, "b" * 32))
    monkeypatch.setattr(
        dependencies.knowledge_service, "active_version", lambda: next(versions)
    )
    app = FastAPI()
    app.dependency_overrides[dependencies.get_meta_session] = lambda: object()

    @app.get("/")
    async def resources(
        catalog=Depends(dependencies.get_meta_mysql_repository),
        columns=Depends(dependencies.get_column_qdrant_repository),
        metrics=Depends(dependencies.get_metric_qdrant_repository),
        values=Depends(dependencies.get_value_es_repository),
    ):
        return [
            catalog.version,
            columns.collection_name,
            metrics.collection_name,
            values.index_name,
        ]

    with TestClient(app) as client:
        for version in ("a" * 32, "b" * 32):
            response = client.get("/")
            assert response.json() == [
                version,
                f"column_info_collection_{version}",
                f"metric_info_collection_{version}",
                f"value_index_{version}",
            ]


def test_metadata_migration_prepares_enterprise_runtime_without_modifying_history():
    from sqlalchemy import create_engine, text

    from app.models.metric_info import MetricInfoMySQL
    from app.repositories.mysql.meta.migrations import (
        check_metadata_schema,
        upgrade_metadata_schema,
    )

    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        MetricInfoMySQL.__table__.create(connection)
        with pytest.raises(RuntimeError, match="migrate_meta"):
            check_metadata_schema(connection)
        upgrade_metadata_schema(connection)
        connection.execute(
            text(
                "INSERT INTO query_history(id,query,status,row_count) VALUES ('x','original','done',0)"
            )
        )
        assert upgrade_metadata_schema(connection) == {
            "query_history": [],
            "metric_info": [],
        }
        check_metadata_schema(connection)
        assert (
            connection.execute(text("SELECT query FROM query_history")).scalar_one()
            == "original"
        )
