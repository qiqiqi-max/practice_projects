"""Loop-local transport for the application's chat model."""

import asyncio
import math
import random
import time
from asyncio import sleep as sleep_before_retry
from contextlib import asynccontextmanager
from dataclasses import dataclass
from email.utils import parsedate_to_datetime

import anyio
import httpx

from app.conf.system_settings import system_config
from app.core.query_metrics import QueryMetrics

POOL_LIMITS = httpx.Limits(
    max_connections=20, max_keepalive_connections=10, keepalive_expiry=30
)

MODEL_MESSAGES = {
    "model_quota": "模型额度已用尽，请联系管理员检查额度。",
    "model_rate_limit": "模型请求过于频繁，请稍后重试。",
    "model_config": "模型请求被拒绝，请检查模型配置和访问权限。",
    "model_timeout": "模型响应超时，请稍后重试。",
    "model_unavailable": "模型服务暂时不可用，请稍后重试。",
}


@dataclass
class ModelRuntime:
    owner: object
    client: httpx.AsyncClient
    slots: anyio.CapacityLimiter | asyncio.Semaphore
    users: int = 0


class ModelPool:
    """Share one concurrency limit across active and retiring clients."""

    def __init__(self, owner, client):
        self.current = ModelRuntime(
            owner,
            client,
            anyio.CapacityLimiter(system_config.current.model_concurrency),
        )
        self.live = {id(owner): self.current}

    @asynccontextmanager
    async def acquire(self, owner):
        old = self.current
        if old.owner is not owner:
            self.current = ModelRuntime(owner, owner.create_client(), old.slots)
            self.live[id(owner)] = self.current
        runtime = self.current
        runtime.users += 1
        try:
            if old is not runtime and not old.users:
                await self._close(old)
            yield runtime.owner
        finally:
            runtime.users -= 1
            if runtime is not self.current and not runtime.users:
                await self._close(runtime)

    async def _close(self, runtime):
        self.live.pop(id(runtime.owner))
        with anyio.CancelScope(shield=True):
            await runtime.client.aclose()


_pools: dict[asyncio.AbstractEventLoop, ModelPool] = {}


@asynccontextmanager
async def model_lifespan(owner: object, client: httpx.AsyncClient):
    loop = asyncio.get_running_loop()
    if loop in _pools:
        await client.aclose()
        raise RuntimeError("Model runtime already active on this event loop")
    pool = _pools[loop] = ModelPool(owner, client)
    try:
        yield
    finally:
        del _pools[loop]
        for runtime in list(pool.live.values()):
            await pool._close(runtime)


def current_pool() -> ModelPool | None:
    return _pools.get(asyncio.get_running_loop())


def current_runtime(owner: object) -> ModelRuntime | None:
    pool = current_pool()
    return pool.live.get(id(owner)) if pool else None


def classify(error: httpx.HTTPError) -> tuple[str, bool]:
    if isinstance(error, httpx.HTTPStatusError):
        response = error.response
        status = response.status_code
        if status in (400, 402, 403, 429):
            body = response.text.lower()
            if status == 402 or any(
                marker in body
                for marker in (
                    "setlimitexceeded",
                    "insufficient_quota",
                    "quota_exceeded",
                    "exceeded your current quota",
                    "insufficient_balance",
                    "额度已用尽",
                )
            ):
                return "model_quota", False
        if status == 429:
            return "model_rate_limit", True
        if status in (400, 401, 403):
            return "model_config", False
        return "model_unavailable", status in (502, 503, 504)
    if isinstance(error, httpx.TimeoutException):
        return "model_timeout", isinstance(error, httpx.ConnectTimeout)
    return "model_unavailable", isinstance(error, httpx.ConnectError)


def retry_delay(error: httpx.HTTPError, attempt: int) -> float:
    if isinstance(error, httpx.HTTPStatusError):
        value = error.response.headers.get("retry-after")
        if value:
            try:
                delay = float(value)
            except ValueError:
                try:
                    delay = parsedate_to_datetime(value).timestamp() - time.time()
                except ValueError, TypeError, OverflowError, OSError:
                    delay = math.nan
            if not math.isnan(delay):
                return max(0, delay)
    return 2**attempt + random.uniform(0, 0.25)


async def post_chat(
    runtime: ModelRuntime,
    endpoint: str,
    headers: dict,
    body: dict,
    retries: int,
    max_wait: int,
    metrics: QueryMetrics | None,
) -> dict:
    for attempt in range(retries + 1):
        try:
            started = time.perf_counter()
            try:
                await runtime.slots.acquire()
            finally:
                if metrics:
                    metrics.model_queue_wait_ms += (
                        time.perf_counter() - started
                    ) * 1000
            try:
                if metrics:
                    metrics.model_http_attempts += 1
                    metrics.model_retries += int(attempt > 0)
                response = await runtime.client.post(
                    endpoint, headers=headers, json=body
                )
            finally:
                runtime.slots.release()
            response.raise_for_status()
            return response.json()
        except httpx.HTTPError as error:
            code, retryable = classify(error)
            delay = (
                retry_delay(error, attempt) if retryable and attempt < retries else None
            )
            if delay is None or delay > max_wait:
                if metrics:
                    metrics.model_error_type = code
                raise
            # Backoff never occupies a slot. Cancellation propagates to the graph.
            started = time.perf_counter()
            try:
                await sleep_before_retry(delay)
            finally:
                if metrics:
                    metrics.model_retry_wait_ms += (
                        time.perf_counter() - started
                    ) * 1000
    raise AssertionError("invalid retry budget")
