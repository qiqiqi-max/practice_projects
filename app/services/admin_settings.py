"""Persisted configuration drafts and bounded connectivity checks."""

import asyncio
import hashlib
import json
import os
import time
from contextlib import asynccontextmanager, nullcontext
from copy import deepcopy
from dataclasses import asdict
from pathlib import Path
from threading import RLock
from uuid import uuid4

import anyio
from fastapi import HTTPException
from langchain_core.messages import HumanMessage
from pydantic import ValidationError
from sqlalchemy import URL, text
from sqlalchemy.ext.asyncio import create_async_engine

from app.api.schemas.admin_settings_schema import (
    DatabaseSettingsInput,
    ModelSettingsInput,
    SettingsUpdate,
)
from app.clients.model_http import current_pool
from app.clients.mysql_client_manager import MySQLClientManager, MySQLPool
from app.conf.app_config import AppConfig, DBConfig, LLMConfig
from app.conf.system_settings import (
    PoolOptions,
    SystemConfig,
    SystemUpdate,
    system_config,
)
from app.core.knowledge_version import LEGACY_VERSION
from app.core.log import LogSinks
from app.core.maintenance import maintenance
from app.repositories.mysql.meta.migrations import check_metadata_schema
from app.services.admin_knowledge import AdminKnowledgeService


def atomic_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        with open(temporary, "x", encoding="utf-8") as handle:
            os.chmod(temporary, 0o600)
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


class AdminSettingsService:
    def __init__(
        self,
        path: Path,
        config: AppConfig,
        *,
        managers: dict[str, MySQLClientManager] | None = None,
        knowledge: AdminKnowledgeService | None = None,
        system: SystemConfig = system_config,
    ):
        self.managers = managers or {
            name: MySQLClientManager(getattr(config, name), is_meta=name == "db_meta")
            for name in ("db_meta", "db_dw")
        }
        self.knowledge = knowledge
        self.system = system
        self._save_lock = asyncio.Lock()
        self.path = path
        self._config = config
        self.effective = {
            name: asdict(getattr(config, name)) for name in ("db_meta", "db_dw", "llm")
        }
        self._lock = RLock()

    def _load_saved(self) -> dict:
        result = deepcopy(self.effective)
        if not self.path.exists():
            return result
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict) or set(payload) - set(result):
                raise ValueError()
            for name in result:
                result[name].update(payload.get(name, {}))
            self._validate(result)
        except ValueError, OSError, TypeError, ValidationError:
            raise HTTPException(
                503, "后台保存的配置无法读取，请检查本地配置文件。"
            ) from None
        return result

    @staticmethod
    def _validate(values):
        for name in ("db_meta", "db_dw"):
            DatabaseSettingsInput.model_validate(values[name])
        ModelSettingsInput.model_validate(values["llm"])

    @staticmethod
    def _revision(values) -> str:
        return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()

    @staticmethod
    def _public(values):
        result = deepcopy(values)
        for name in ("db_meta", "db_dw"):
            result[name]["password_set"] = bool(result[name].pop("password", ""))
        result["llm"]["api_key_set"] = bool(result["llm"].pop("api_key", ""))
        return result

    def _response(self, saved: dict) -> dict:
        return {
            "revision": self._revision(saved),
            "restart_required": False,  # retained for older admin clients
            "effective": self._public(self.effective),
            "saved": self._public(saved),
        }

    def read(self) -> dict:
        with self._lock:
            return self._response(self._load_saved())

    def _prepare(self, payload: SettingsUpdate) -> dict:
        with self._lock:
            current = self._load_saved()
            if payload.revision != self._revision(current):
                raise HTTPException(409, "配置已被其他窗口修改，请刷新后重试。")
            saved = {
                name: self._connection_values(
                    name, getattr(payload, name), current[name]
                )
                for name in ("db_meta", "db_dw", "llm")
            }
            self._validate(saved)
            model = saved["llm"]
            if model != self.effective["llm"] and not self._config.demo_mode:
                if not model["base_url"] or not model["api_key"].strip():
                    raise HTTPException(422, "请填写模型地址与 API 密钥。")
            return saved

    async def _check_pool(self, name: str, pool: MySQLPool) -> None:
        async with asyncio.timeout(8), pool.engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
            if name == "db_meta":
                await connection.run_sync(check_metadata_schema)
        if name == "db_meta" and (knowledge := self.knowledge):
            if (
                maintenance.snapshot()["blocked"]
                or knowledge.enforce_pilot_contract
                or knowledge.active_version() != LEGACY_VERSION
                or knowledge.legacy_is_sealed()
                or (not self._config.demo_mode and not self._config.local_mode)
            ):
                async with asyncio.timeout(15):
                    await knowledge.verify_active(meta_factory=pool.session_factory)

    async def save(self, payload: SettingsUpdate) -> dict:
        async with self._save_lock:
            saved = await asyncio.to_thread(self._prepare, payload)
            changed = [
                name for name in self.managers if saved[name] != self.effective[name]
            ]
            async with self._stage_pools(saved, changed) as publish:
                model = LLMConfig(**saved["llm"])
                async with self._stage_file(self.path, saved) as staged:
                    with self._lock:
                        if payload.revision != self._revision(self._load_saved()):
                            raise HTTPException(
                                409, "配置已被其他窗口修改，请刷新后重试。"
                            )
                        staged.replace(self.path)
                        publish()
                        self._config.llm = model
                        self.effective = saved
                        return self._response(saved)

    @staticmethod
    @asynccontextmanager
    async def _stage_file(path: Path, data: dict):
        staged = path.with_name(f".{path.name}.{uuid4().hex}.pending")
        try:
            await anyio.to_thread.run_sync(atomic_json, staged, data)
            yield staged
        finally:
            staged.unlink(missing_ok=True)

    @asynccontextmanager
    async def _stage_pools(
        self, saved: dict, changed: list[str], options: PoolOptions | None = None
    ):
        """Prepare replacements, then publish all handles on the same loop turn."""
        pending: dict[str, MySQLPool] = {}
        guard = (
            self.knowledge.source_lock if changed and self.knowledge else nullcontext()
        )
        async with guard:
            if changed and maintenance.snapshot()["building"]:
                raise HTTPException(
                    409, "知识库正在构建，请在构建完成后再切换数据源或调整连接池。"
                )
            try:
                for name in changed:
                    try:
                        manager = MySQLClientManager(
                            DBConfig(**saved[name]), is_meta=name == "db_meta"
                        )
                        if options is None:
                            manager.init()
                        else:
                            manager.init(options)
                        pending[name] = manager.pool
                        await self._check_pool(name, manager.pool)
                    except Exception:
                        detail = (
                            "元数据库校验失败，请检查连接、表结构及当前知识库版本。"
                            if name == "db_meta"
                            else "业务数仓连接失败，请检查地址、账号权限、密码和数据库名称。"
                        )
                        raise HTTPException(422, detail + "原配置已保留。") from None

                def publish():
                    for name in changed:
                        manager = self.managers[name]
                        manager.pool, pending[name] = pending[name], manager.pool
                        setattr(self._config, name, manager.config)
                    if "db_meta" in changed and self.knowledge:
                        maintenance.set_available(True)

                yield publish
            finally:
                for pool in pending.values():
                    await pool.retire()

    async def save_system(self, payload: SystemUpdate) -> dict:
        async with self._save_lock:
            previous, new = self.system.current, payload.settings
            if payload.revision != previous.revision:
                raise HTTPException(
                    409, "系统配置已被其他窗口修改，请重新读取后再保存。"
                )
            before, after = previous.pools, new.pools
            common = (before.max_overflow, before.wait_seconds) != (
                after.max_overflow,
                after.wait_seconds,
            )
            changed = [
                name
                for name, size in (("db_meta", "meta_size"), ("db_dw", "dw_size"))
                if common or getattr(before, size) != getattr(after, size)
            ]
            async with self._stage_pools(self.effective, changed, after) as publish:
                async with self._stage_file(
                    self.system.path, new.model_dump()
                ) as staged:
                    sinks = None
                    if previous.logs != new.logs:
                        try:
                            sinks = LogSinks(new.logs)
                        except Exception:
                            raise HTTPException(
                                422,
                                "无法启用日志配置，请检查目录权限、轮转大小和保留时长。",
                            ) from None
                    try:
                        staged.replace(self.system.path)
                    except OSError:
                        if sinks:
                            sinks.close()
                        raise
                    publish()
                    self.system.current = new
                    if sinks:
                        sinks.activate()
                    if pool := current_pool():
                        pool.current.slots.total_tokens = new.model_concurrency
                    return self.system.read()

    def _connection_values(self, name: str, payload, saved=None) -> dict:
        if saved is None:
            with self._lock:
                saved = self._load_saved()[name]
        values = payload.model_dump()
        secret = "api_key" if name == "llm" else "password"
        entry = values.get(secret)
        if not entry or not entry.get_secret_value():
            # A blank key can only be reused against the endpoint the administrator saved.
            target_keys = ("base_url",) if name == "llm" else ("host", "port", "user")
            if any(values[k] != saved[k] for k in target_keys):
                raise HTTPException(
                    422,
                    "更换服务地址或账号时请填写凭据，避免将已保存的密钥发送到其他服务。",
                )
            values[secret] = saved.get(secret, "")
        else:
            values[secret] = entry.get_secret_value()
        return values

    async def test_database(self, name: str, payload: DatabaseSettingsInput):
        values = self._connection_values("db_" + name, payload)
        started = time.monotonic()
        engine = create_async_engine(
            URL.create(
                "mysql+aiomysql",
                username=values["user"],
                password=values["password"],
                host=values["host"],
                port=values["port"],
                database=values["database"],
                query={"charset": "utf8mb4"},
            ),
            connect_args={"connect_timeout": 5},
            pool_pre_ping=True,
        )
        try:
            async with asyncio.timeout(8):
                async with engine.connect() as connection:
                    await connection.execute(text("SELECT 1"))
            ok, message = True, "连接成功，数据库可访问。"
        except Exception:
            ok, message = False, "连接失败，请检查地址、账号权限、密码和数据库名称。"
        finally:
            await engine.dispose()
        return {
            "ok": ok,
            "message": message,
            "latency_ms": round((time.monotonic() - started) * 1000),
        }

    async def test_model(self, payload: ModelSettingsInput):
        from app.agent.llm import RequestsChatModel

        values = self._connection_values("llm", payload)
        if not values["base_url"] or not values["api_key"]:
            raise HTTPException(422, "请填写模型地址与 API 密钥。")
        started = time.monotonic()
        try:
            model = RequestsChatModel(**values, timeout=10, max_retries=0)
            async with asyncio.timeout(12):
                response = await model.ainvoke(
                    [HumanMessage(content="Reply with OK only.")]
                )
            ok = bool(response.content)
            message = "模型调用成功。" if ok else "服务返回了空响应。"
        except Exception:
            ok, message = (
                False,
                "模型调用失败，请检查地址、模型名称、API 密钥和服务可用性。",
            )
        return {
            "ok": ok,
            "message": message,
            "latency_ms": round((time.monotonic() - started) * 1000),
        }
