"""Draft editing, staged builds and atomic knowledge release selection."""

import asyncio
import hashlib
import json
import os
from contextlib import suppress
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from uuid import uuid4

import yaml
from fastapi import HTTPException
from pydantic import ValidationError

from app.api.schemas.admin_knowledge_schema import MetadataUpdate
from app.conf.app_config import app_config
from app.core.knowledge_version import LEGACY_VERSION
from app.core.log import logger
from app.core.maintenance import maintenance
from app.services.pilot_metric_contract import reconcile_pilot_catalog


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _atomic_write(path: Path, contents: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        with temporary.open("w", encoding="utf-8") as file:
            file.write(contents)
            file.flush()
            os.fsync(file.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


class AdminKnowledgeService:
    def __init__(self, config_path: Path, state_dir: Path):
        self.config_path = config_path
        self.state_dir = state_dir
        self._lock = RLock()
        self.source_lock = asyncio.Lock()
        self._tasks: set[asyncio.Task] = set()
        self.on_complete = None
        self.enforce_pilot_contract = False

    @property
    def _state_path(self):
        return self.state_dir / "knowledge.json"

    def _state(self) -> dict:
        try:
            data = (
                json.loads(self._state_path.read_text(encoding="utf-8"))
                if self._state_path.exists()
                else {"builds": []}
            )
            if not isinstance(data, dict) or not isinstance(data["builds"], list):
                raise ValueError("invalid state")
            if "active_version" not in data:
                data.update(
                    active_version=LEGACY_VERSION,
                    previous_version=None,
                    legacy_revision=data.get("built_revision"),
                    legacy_available=not data["builds"]
                    or data["builds"][0]["status"] == "done",
                    versions={},
                )
            if not isinstance(data["versions"], dict):
                raise ValueError("invalid versions")
            data.setdefault("epoch", 0)
            data.setdefault("legacy_counts", None)
            for version in (data["active_version"], data["previous_version"]):
                if (
                    version != LEGACY_VERSION
                    and version is not None
                    and version not in data["versions"]
                ):
                    raise ValueError("unknown recorded version")
            return data
        except ValueError, KeyError, TypeError:
            raise HTTPException(500, "知识库任务状态文件损坏，请恢复备份") from None

    def _save_state(self, state: dict) -> None:
        state["builds"] = state["builds"][:50]
        _atomic_write(self._state_path, json.dumps(state, ensure_ascii=False, indent=2))

    def active_version(self) -> str:
        with self._lock:
            return self._state()["active_version"]

    def published_versions(self) -> list[str]:
        """Only published knowledge may be sent to a replacement provider."""
        with self._lock:
            state = self._state()
            return [
                version
                for version in (state["active_version"], state["previous_version"])
                if version and (version != LEGACY_VERSION or state["legacy_available"])
            ]

    async def verify_previous(self) -> None:
        with self._lock:
            state = self._state()
            version = state["previous_version"]
            if not version or (
                version == LEGACY_VERSION and not state["legacy_available"]
            ):
                return
            counts = self._target_counts(state, version)
        await self._verify_version(version, counts)

    def pin_active_version(self) -> str:
        with self._lock:
            maintenance.check_query()
            return self.active_version()

    def legacy_is_sealed(self) -> bool:
        with self._lock:
            state = self._state()
            return bool(state.get("legacy_sealed") or state["versions"])

    def release_status(self) -> dict:
        with self._lock:
            state = self._state()
            return {
                "active_version": state["active_version"],
                "previous_version": state["previous_version"],
                "epoch": state["epoch"],
                "available": not maintenance.snapshot()["blocked"],
                "legacy_available": state["legacy_available"],
                "versions": sorted(
                    state["versions"].values(),
                    key=lambda release: release["ready_at"],
                    reverse=True,
                ),
            }

    @staticmethod
    def _target_counts(state: dict, version: str) -> dict | None:
        if version == LEGACY_VERSION:
            if not state["legacy_available"]:
                raise HTTPException(409, "旧版本不可用，请选择已校验的候选版本")
            return state["legacy_counts"]
        release = state["versions"].get(version)
        if release is None:
            raise HTTPException(404, "找不到已校验的知识库版本")
        return release["counts"]

    async def activate(
        self, version: str, *, expected_active: str, expected_epoch: int | None = None
    ) -> dict:
        with self._lock:
            state = self._state()
            epoch = state["epoch"]
            if state["active_version"] != expected_active or (
                expected_epoch is not None and epoch != expected_epoch
            ):
                raise HTTPException(409, "生效版本已变化，请刷新后确认")
            counts = self._target_counts(state, version)
            capture_legacy = (
                version != LEGACY_VERSION
                and expected_active == LEGACY_VERSION
                and state["legacy_available"]
                and state["legacy_counts"] is None
            )
        try:
            async with asyncio.timeout(25):
                await self._verify_version(version, counts)
        except Exception:
            raise HTTPException(
                409, "目标版本的目录或索引校验失败，当前版本继续提供服务"
            ) from None
        legacy_available = True
        legacy_counts = None
        if capture_legacy:
            try:
                async with asyncio.timeout(4):
                    legacy_counts = await self._verify_version(LEGACY_VERSION)
            except Exception:
                legacy_available = False
        with self._lock:
            state = self._state()
            if state["active_version"] != expected_active or state["epoch"] != epoch:
                raise HTTPException(409, "生效版本已变化，请刷新后确认")
            if version != expected_active:
                if capture_legacy:
                    state["legacy_counts"] = legacy_counts
                    state["legacy_available"] = legacy_available
                state["previous_version"] = expected_active
                state["active_version"] = version
                state["epoch"] = epoch + 1
                self._save_state(state)
            maintenance.set_available(True)
            return self.release_status()

    async def rollback(
        self, *, expected_active: str, expected_epoch: int | None = None
    ) -> dict:
        with self._lock:
            state = self._state()
            epoch = state["epoch"]
            if state["active_version"] != expected_active or (
                expected_epoch is not None and epoch != expected_epoch
            ):
                raise HTTPException(409, "生效版本已变化，请刷新后确认")
            previous = state["previous_version"]
            if previous is None:
                raise HTTPException(409, "当前没有可回滚的版本")
        return await self.activate(
            previous, expected_active=expected_active, expected_epoch=epoch
        )

    async def verify_active(self, *, meta_factory=None) -> None:
        with self._lock:
            state = self._state()
            version = state["active_version"]
            counts = self._target_counts(state, version)
        if meta_factory is None:
            await self._verify_version(version, counts)
        else:
            await self._verify_version(version, counts, meta_factory=meta_factory)

    def read_metadata(self) -> dict:
        with self._lock:
            try:
                raw = self.config_path.read_bytes()
                data = yaml.safe_load(raw) or {}
                data = {
                    "tables": data.get("tables") or [],
                    "metrics": data.get("metrics") or [],
                }
                revision = hashlib.sha256(raw).hexdigest()
                payload = MetadataUpdate.model_validate({"revision": revision, **data})
            except OSError, yaml.YAMLError, ValidationError, AttributeError:
                raise HTTPException(
                    500, "元数据配置无法读取或校验失败，请检查配置文件"
                ) from None
            state = self._state()
            version = state["active_version"]
            release = state["versions"].get(version)
            built_revision = (
                release["revision"] if release else state["legacy_revision"]
            )
            return {
                **payload.model_dump(),
                "built_revision": built_revision,
                "active_version": version,
                "dirty": built_revision != revision,
            }

    def save_metadata(self, payload: MetadataUpdate) -> dict:
        with self._lock:
            if maintenance.snapshot()["building"]:
                raise HTTPException(409, "候选版本构建期间不能修改元数据")
            current = self.read_metadata()
            if payload.revision != current["revision"]:
                raise HTTPException(409, "元数据已被更新，请刷新后重试")
            data = payload.model_dump(exclude={"revision"}, exclude_none=True)
            _atomic_write(
                self.config_path,
                yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
            )
            return self.read_metadata()

    def list_builds(self) -> dict:
        with self._lock:
            return {"items": deepcopy(self._state()["builds"])}

    def recover(self) -> None:
        with self._lock:
            state = self._state()
            for build in state["builds"]:
                if build["status"] in {"queued", "running"}:
                    build.update(
                        status="interrupted",
                        stage="构建已中断",
                        error="服务重启中断了构建，请重新构建",
                        updated_at=_now(),
                    )
            maintenance.finish_build()
            maintenance.set_available(
                state["active_version"] != LEGACY_VERSION or state["legacy_available"]
            )
            if self._state_path.exists():
                self._save_state(state)
            for snapshot in self.state_dir.glob("build-*.yaml"):
                snapshot.unlink(missing_ok=True)

    async def start_build(self) -> dict:
        with self._lock:
            metadata = self.read_metadata()
            maintenance.start_build()
            build_id = uuid4().hex
            snapshot = self.state_dir / f"build-{build_id}.yaml"
            build = {
                "id": build_id,
                "status": "queued",
                "stage": "等待构建",
                "completed_stages": 0,
                "total_stages": 7,
                "created_at": _now(),
                "updated_at": _now(),
                "error": None,
                "revision": metadata["revision"],
            }
            try:
                _atomic_write(
                    snapshot,
                    yaml.safe_dump(
                        {"tables": metadata["tables"], "metrics": metadata["metrics"]},
                        allow_unicode=True,
                        sort_keys=False,
                    ),
                )
                state = self._state()
                state["legacy_sealed"] = True
                state["builds"].insert(0, build)
                self._save_state(state)
                task = asyncio.create_task(self._run(build_id, snapshot))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
            except Exception:
                maintenance.finish_build()
                snapshot.unlink(missing_ok=True)
                raise
            return deepcopy(build)

    def _update_build(
        self, build_id: str, *, counts: dict | None = None, **updates
    ) -> None:
        with self._lock:
            state = self._state()
            build = next(item for item in state["builds"] if item["id"] == build_id)
            build.update(**updates, updated_at=_now())
            if counts is not None:
                state["versions"][build_id] = {
                    "id": build_id,
                    "revision": build["revision"],
                    "ready_at": build["updated_at"],
                    "counts": counts,
                }
            self._save_state(state)

    async def _run(self, build_id: str, snapshot: Path) -> None:
        try:
            self._update_build(build_id, status="running", stage="校验真实表结构")

            def progress(stage: str, completed: int, total: int):
                self._update_build(
                    build_id,
                    stage=stage,
                    completed_stages=completed,
                    total_stages=total,
                )

            async with asyncio.timeout(1800):
                counts = await self._execute_build(snapshot, progress)
            self._update_build(
                build_id,
                status="done",
                stage="候选版本已通过校验",
                completed_stages=7,
                counts=counts,
            )
        except asyncio.CancelledError:
            self._record_failure(
                build_id,
                status="interrupted",
                stage="构建已中断",
                error="服务关闭中断了构建，请重新构建",
            )
        except Exception as exc:
            # 驱动异常可能含连接串、凭据和 SQL；仅公开异常类型，不持久化异常原文。
            self._record_failure(
                build_id,
                status="error",
                stage="构建失败",
                error=f"构建失败（{type(exc).__name__}），请检查数据源、字段及索引服务后重试",
            )
        finally:
            maintenance.finish_build()
            if self.on_complete is not None:
                try:
                    build = next(
                        item
                        for item in self.list_builds()["items"]
                        if item["id"] == build_id
                    )
                    self.on_complete(build)
                except Exception:
                    logger.error("知识库任务审计写入失败")
            with suppress(OSError):
                snapshot.unlink(missing_ok=True)

    def _record_failure(self, build_id: str, **updates) -> None:
        try:
            self._update_build(build_id, **updates)
        except Exception:
            # 连状态文件都不可写时保留旧的 running 记录供重启恢复，并观察任务异常。
            logger.error("候选版本构建状态写入失败")

    async def _execute_build(self, config_path: Path, progress) -> dict:
        # 复用 lifespan 创建的客户端；不启动子进程，避免嵌入式 Qdrant 文件锁冲突。
        from app.clients.embedding_client_manager import embedding_client_manager
        from app.clients.es_client_manager import es_client_manager
        from app.clients.mysql_client_manager import (
            dw_mysql_client_manager,
            meta_mysql_client_manager,
        )
        from app.clients.qdrant_client_manager import qdrant_client_manager
        from app.repositories.es.value_es_repository import ValueESRepository
        from app.repositories.mysql.dw.dw_mysql_repository import DWMySQLRepository
        from app.repositories.mysql.meta.versioned_meta_repository import (
            VersionedMetaRepository,
        )
        from app.repositories.qdrant.column_qdrant_repository import (
            ColumnQdrantRepository,
        )
        from app.repositories.qdrant.metric_qdrant_repository import (
            MetricQdrantRepository,
        )
        from app.services.meta_knowledge_service import MetaKnowledgeService

        if (
            qdrant_client_manager.client is None
            or embedding_client_manager.client is None
        ):
            raise RuntimeError("知识库客户端未初始化")
        version = config_path.stem.removeprefix("build-")
        async with (
            meta_mysql_client_manager.session_factory() as meta_session,
            dw_mysql_client_manager.session_factory() as dw_session,
        ):
            service = MetaKnowledgeService(
                VersionedMetaRepository(meta_session, version),
                DWMySQLRepository(dw_session),
                ColumnQdrantRepository(qdrant_client_manager.client, version),
                embedding_client_manager.client,
                ValueESRepository(es_client_manager.client, version=version),
                MetricQdrantRepository(qdrant_client_manager.client, version),
            )
            counts = await service.build(
                config_path, full_replace=True, progress=progress
            )
        await self._verify_version(version, counts)
        return counts

    async def _verify_version(
        self, version: str, counts: dict | None = None, *, meta_factory=None
    ) -> dict:
        from app.clients.es_client_manager import es_client_manager
        from app.clients.mysql_client_manager import meta_mysql_client_manager
        from app.clients.qdrant_client_manager import qdrant_client_manager
        from app.repositories.es.value_es_repository import ValueESRepository
        from app.repositories.mysql.meta.meta_mysql_repository import (
            MetaMySQLRepository,
        )
        from app.repositories.mysql.meta.versioned_meta_repository import (
            VersionedMetaRepository,
        )
        from app.repositories.qdrant.column_qdrant_repository import (
            ColumnQdrantRepository,
        )
        from app.repositories.qdrant.metric_qdrant_repository import (
            MetricQdrantRepository,
        )

        client = qdrant_client_manager.client
        if client is None:
            raise RuntimeError("Qdrant 客户端未初始化")
        columns = ColumnQdrantRepository(client, version)
        metrics = MetricQdrantRepository(client, version)
        for index in (columns, metrics):
            info = await client.get_collection(index.collection_name)
            vectors = info.config.params.vectors
            if getattr(vectors, "size", None) != app_config.qdrant.embedding_size:
                raise RuntimeError("向量集合维度与当前运行配置不一致")
        factory = meta_factory or meta_mysql_client_manager.session_factory
        async with factory() as session:
            repository = (
                MetaMySQLRepository(session)
                if version == LEGACY_VERSION
                else VersionedMetaRepository(session, version)
            )
            catalog = await repository.get_query_catalog()
            if self.enforce_pilot_contract:
                await reconcile_pilot_catalog(catalog["metrics"])
            actual = {
                "tables": len(catalog["tables"]),
                "columns": sum(len(table["columns"]) for table in catalog["tables"]),
                "metrics": len(catalog["metrics"]),
                "column_vectors": await columns.count(),
                "metric_vectors": await metrics.count(),
                "values": await ValueESRepository(
                    es_client_manager.client, version=version
                ).count(),
            }
        if counts is not None and actual != counts:
            raise RuntimeError("知识库版本资源数量与构建记录不一致")
        if version == LEGACY_VERSION and counts is None:
            expected_columns = sum(
                2 + len(set(column["alias"]))
                for table in catalog["tables"]
                for column in table["columns"]
            )
            expected_metrics = sum(
                2 + len(set(metric["alias"])) for metric in catalog["metrics"]
            )
            if (
                not actual["columns"]
                or actual["column_vectors"] != expected_columns
                or actual["metric_vectors"] != expected_metrics
            ):
                raise RuntimeError("初始知识库目录或向量不完整")
        return actual

    async def close(self) -> None:
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        with self._lock:
            state = self._state()
            interrupted = False
            for build in state["builds"]:
                if build["status"] in {"queued", "running"}:
                    build.update(
                        status="interrupted",
                        stage="构建已中断",
                        error="服务关闭中断了构建，请重新构建",
                        updated_at=_now(),
                    )
                    interrupted = True
            if interrupted:
                self._save_state(state)
            maintenance.finish_build()
