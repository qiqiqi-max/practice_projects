import asyncio
import copy
from pathlib import Path

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routers import health_router
from app.core.maintenance import maintenance
from app.services.pilot_metric_contract import reconcile_pilot_catalog


def current_metrics():
    path = Path(__file__).resolve().parents[1] / "conf" / "meta_config.yaml"
    return yaml.safe_load(path.read_text(encoding="utf-8"))["metrics"]


def test_metrics_reconcile_and_unreviewed_candidate_drift_fails_closed():
    metrics = current_metrics()
    asyncio.run(reconcile_pilot_catalog(metrics))
    modified = copy.deepcopy(metrics)
    gmv = next(item for item in modified if item["name"] == "GMV")
    gmv["calculation"]["decimal_places"] = 0
    with pytest.raises(ValueError, match="试点合同"):
        asyncio.run(reconcile_pilot_catalog(modified))


@pytest.mark.parametrize(
    ("stores_ok", "blocked", "status"),
    [(True, False, 200), (False, False, 503), (True, True, 503)],
)
def test_health_probe_exposes_only_generic_status(
    monkeypatch, stores_ok, blocked, status
):
    async def fixture_stores():
        if not stores_ok:
            raise RuntimeError("internal connection address")

    monkeypatch.setattr(health_router, "check_stores", fixture_stores)
    app = FastAPI()
    app.include_router(health_router.health_router)
    maintenance.set_available(not blocked)
    try:
        with TestClient(app) as client:
            assert client.get("/healthz").json() == {"status": "alive"}
            response = client.get("/readyz")
            assert response.status_code == status
            assert response.json() == {
                "status": "ready" if status == 200 else "unavailable"
            }
            assert response.headers["cache-control"] == "no-store"
    finally:
        maintenance.set_available(True)


def test_enterprise_release_rejects_drift_at_activation(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from fastapi import HTTPException

    from app.clients.mysql_client_manager import meta_mysql_client_manager
    from app.clients.qdrant_client_manager import qdrant_client_manager
    from app.conf.app_config import app_config
    from app.repositories.es import value_es_repository
    from app.repositories.mysql.meta import (
        meta_mysql_repository,
        versioned_meta_repository,
    )
    from app.repositories.qdrant import (
        column_qdrant_repository,
        metric_qdrant_repository,
    )
    from app.services.admin_knowledge import AdminKnowledgeService

    metrics = current_metrics()
    good = {"tables": [{"columns": []}], "metrics": metrics}
    bad = copy.deepcopy(good)
    next(metric for metric in bad["metrics"] if metric["name"] == "GMV")["calculation"][
        "decimal_places"
    ] = 0

    class Catalog:
        def __init__(self, _session, version="legacy"):
            self.version = version

        async def get_query_catalog(self):
            return bad if self.version == "bad" else good

    class Index:
        collection_name = "fixture"

        def __init__(self, *_args, **_kw):
            pass

        async def count(self):
            return 0

    class VectorClient:
        async def get_collection(self, _):
            vectors = SimpleNamespace(size=app_config.qdrant.embedding_size)
            return SimpleNamespace(
                config=SimpleNamespace(params=SimpleNamespace(vectors=vectors))
            )

    @asynccontextmanager
    async def database():
        yield None

    monkeypatch.setattr(meta_mysql_client_manager, "session_factory", database)
    monkeypatch.setattr(qdrant_client_manager, "client", VectorClient())
    monkeypatch.setattr(meta_mysql_repository, "MetaMySQLRepository", Catalog)
    monkeypatch.setattr(versioned_meta_repository, "VersionedMetaRepository", Catalog)
    monkeypatch.setattr(column_qdrant_repository, "ColumnQdrantRepository", Index)
    monkeypatch.setattr(metric_qdrant_repository, "MetricQdrantRepository", Index)
    monkeypatch.setattr(value_es_repository, "ValueESRepository", Index)
    service = AdminKnowledgeService(tmp_path / "config.yaml", tmp_path)
    service.enforce_pilot_contract = True
    state = service._state()
    counts = {
        "tables": 1,
        "columns": 0,
        "metrics": len(metrics),
        "column_vectors": 0,
        "metric_vectors": 0,
        "values": 0,
    }
    state["legacy_counts"] = counts
    state["versions"] = {
        name: {"id": name, "ready_at": "fixture", "counts": counts}
        for name in ("good", "bad")
    }
    service._save_state(state)

    async def exercise():
        await service.activate("good", expected_active="legacy")
        with pytest.raises(HTTPException) as failure:
            await service.activate("bad", expected_active="good")
        assert failure.value.status_code == 409
        assert service.active_version() == "good"

    asyncio.run(exercise())
