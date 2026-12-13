"""Per-query timing and provider-reported model usage."""

import time
from collections import defaultdict
from contextlib import contextmanager, nullcontext

from langchain_core.callbacks import AsyncCallbackHandler
from langchain_core.outputs import LLMResult

from app.core.context import request_id_ctx_var


def measure_phase(metrics: "QueryMetrics | None", name: str):
    return metrics.phase(name) if metrics is not None else nullcontext()


class QueryMetrics(AsyncCallbackHandler):
    run_inline = True

    def __init__(self):
        self.started = time.perf_counter()
        self.phases: dict[str, list[float]] = defaultdict(list)
        self.outcome: str | None = None
        self.example_count = 0
        self.estimated_rows = None
        self.query_path = "graph"
        self.model_calls = 0
        self.model_errors = 0
        self.model_http_attempts = 0
        self.model_retries = 0
        self.model_retry_wait_ms = 0.0
        self.model_queue_wait_ms = 0.0
        self.model_error_type: str | None = None
        self.usage_calls = 0
        self.tokens = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}

    @contextmanager
    def phase(self, name: str):
        started = time.perf_counter()
        try:
            yield
        finally:
            self.phases[name].append(round((time.perf_counter() - started) * 1000, 2))

    async def on_chat_model_start(self, serialized, messages, **kwargs):
        self.model_calls += 1

    async def on_llm_end(self, response: LLMResult, **kwargs):
        for generations in response.generations:
            for generation in generations:
                usage = getattr(
                    getattr(generation, "message", None), "usage_metadata", None
                )
                if usage:
                    self.usage_calls += 1
                    for key in self.tokens:
                        self.tokens[key] += usage[key]
                    break

    async def on_llm_error(self, error, **kwargs):
        self.model_errors += 1

    def report(
        self,
        history_id: str,
        *,
        demo: bool,
        enterprise: bool = False,
        knowledge_version: str | None = None,
    ) -> dict:
        return {
            "request_id": str(request_id_ctx_var.get()),
            "history_id": history_id,
            "knowledge_version": knowledge_version,
            "mode": "enterprise" if enterprise else "demo" if demo else "full",
            "estimated_rows": self.estimated_rows,
            "example_count": self.example_count,
            "query_path": "regional"
            if enterprise
            else "demo"
            if demo
            else self.query_path,
            "outcome": self.outcome or "error",
            "elapsed_ms": round((time.perf_counter() - self.started) * 1000, 2),
            "phase_ms": dict(self.phases),
            "sql_corrections": len(self.phases.get("correct_sql", [])),
            "model_calls": self.model_calls,
            "model_errors": self.model_errors,
            "model_http_attempts": self.model_http_attempts,
            "model_retries": self.model_retries,
            "model_retry_wait_ms": round(self.model_retry_wait_ms, 2),
            "model_queue_wait_ms": round(self.model_queue_wait_ms, 2),
            "model_error_type": self.model_error_type,
            "usage_reported_calls": self.usage_calls,
            "tokens": self.tokens if self.usage_calls else None,
        }
