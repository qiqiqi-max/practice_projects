import asyncio
import json

import anyio

from app.api.routers.query_router import ClosingStreamingResponse
from app.conf.system_settings import system_config
from app.services import query_service as query_service_module
from app.services.query_service import QueryService


class _FakeHistoryRepository:
    def __init__(self):
        self.errors = []
        self.summaries = []

    async def create(self, history_id, query):
        self.history_id = history_id

    async def mark_done(
        self, history_id, result, summary, sql=None, *, result_context=None
    ):
        self.summaries.append(summary)

    async def mark_error(self, history_id, message, sql=None):
        self.errors.append(message)


class _FakeSession:
    def __init__(self, calls):
        self.calls = calls

    async def execute(self, statement):
        # 写入过程中会让出事件循环，未屏蔽取消时这里会直接抛出 CancelledError
        await anyio.sleep(0.01)
        self.calls.append(statement)

        class _Result:
            rowcount = 1

        return _Result()

    async def commit(self):
        await anyio.sleep(0)


class _FakeSessionFactory:
    def __init__(self):
        self.calls = []

    def __call__(self):
        return self

    async def __aenter__(self):
        return _FakeSession(self.calls)

    async def __aexit__(self, *exc):
        return False


class _SlowGraph:
    async def astream(self, **kwargs):
        yield {"type": "progress", "step": "抽取关键词", "status": "running"}
        await anyio.sleep(10)
        yield {"type": "result", "data": []}


class _TruncatedGraph:
    async def astream(self, **kwargs):
        yield {"type": "result", "data": [{"n": 1}, {"n": 2}], "truncated": True}


def _build_service(history_repository, session_factory):
    return QueryService(
        meta_mysql_repository=None,
        embedding_client=None,
        dw_mysql_repository=None,
        column_qdrant_repository=None,
        metric_qdrant_repository=None,
        value_es_repository=None,
        query_history_repository=history_repository,
        meta_session_factory=session_factory,
    )


def test_client_disconnect_marks_history_interrupted(monkeypatch):
    monkeypatch.setattr(query_service_module, "graph", _SlowGraph())
    history_repository = _FakeHistoryRepository()
    session_factory = _FakeSessionFactory()
    service = _build_service(history_repository, session_factory)
    chunks = []

    async def exercise():
        first_chunk = anyio.Event()

        async def consume():
            async for chunk in service.query("q"):
                chunks.append(chunk)
                first_chunk.set()

        # 与 Starlette 检测到 http.disconnect 后的处理一致：取消正在推送响应的任务
        async with anyio.create_task_group() as task_group:
            task_group.start_soon(consume)
            await first_chunk.wait()
            task_group.cancel_scope.cancel()

    asyncio.run(exercise())

    assert len(chunks) == 1
    assert len(session_factory.calls) == 1
    assert history_repository.errors == []


def test_client_disconnect_after_terminal_error_preserves_error_outcome(monkeypatch):
    class ErrorGraph:
        async def astream(self, **kwargs):
            yield {"type": "error", "message": "校验失败"}

    reports = []

    class Logger:
        def info(self, template, report):
            reports.append(json.loads(report))

    monkeypatch.setattr(query_service_module, "graph", ErrorGraph())
    monkeypatch.setattr(query_service_module, "logger", Logger())
    history = _FakeHistoryRepository()
    session_factory = _FakeSessionFactory()
    service = _build_service(history, session_factory)

    async def exercise():
        stream = service.query("q")
        assert (
            json.loads((await anext(stream)).removeprefix("data: "))["type"] == "error"
        )
        await stream.aclose()

    asyncio.run(exercise())

    assert history.errors == ["校验失败"]
    assert reports[0]["outcome"] == "error"
    assert session_factory.calls == []


def test_streaming_response_closes_generator_on_disconnect():
    events = []

    async def body():
        try:
            yield "data: 1\n\n"
            await anyio.sleep(10)
        except GeneratorExit:
            events.append("closed")
            raise

    async def receive():
        # 等首段数据进入发送流程后再报告断开，与真实连接中断的时序一致
        await anyio.sleep(0.05)
        return {"type": "http.disconnect"}

    async def send(message):
        if message.get("more_body"):
            # 断开时发送方阻塞在 send 上，取消落在这里而不是生成器内部
            await anyio.sleep(10)

    async def exercise():
        response = ClosingStreamingResponse(body(), media_type="text/event-stream")
        await response({"type": "http"}, receive, send)

    asyncio.run(exercise())

    assert events == ["closed"]


def test_query_timeout_reports_readable_message(monkeypatch):
    monkeypatch.setattr(query_service_module, "graph", _SlowGraph())
    monkeypatch.setattr(
        system_config,
        "current",
        system_config.current.model_copy(update={"query_timeout": 0.05}),
    )
    history_repository = _FakeHistoryRepository()
    session_factory = _FakeSessionFactory()
    service = _build_service(history_repository, session_factory)

    async def exercise():
        return [chunk async for chunk in service.query("q")]

    chunks = asyncio.run(exercise())
    error = json.loads(chunks[-1].removeprefix("data: "))

    assert error["type"] == "error"
    assert error["code"] == "query_timeout"
    assert "查询超时" in error["message"]
    assert history_repository.errors == [error["message"]]
    assert session_factory.calls == []


def test_truncated_result_is_forwarded_and_summarized(monkeypatch):
    monkeypatch.setattr(query_service_module, "graph", _TruncatedGraph())
    history_repository = _FakeHistoryRepository()
    service = _build_service(history_repository, _FakeSessionFactory())

    async def exercise():
        return [chunk async for chunk in service.query("q")]

    chunks = asyncio.run(exercise())
    result = json.loads(chunks[0].removeprefix("data: "))

    # data 仍是结果行列表，截断标记作为附加字段透传给前端
    assert result["data"] == [{"n": 1}, {"n": 2}]
    assert result["truncated"] is True
    assert history_repository.summaries == ["查询完成，仅返回前 2 行结果。"]
    assert history_repository.errors == []


def test_quota_error_is_safe_and_persisted(monkeypatch):
    import httpx

    from app.agent.llm import RequestsChatModel

    model = RequestsChatModel(
        model_name="test",
        base_url="https://provider.invalid",
        api_key="test",
        async_transport=httpx.MockTransport(
            lambda request: httpx.Response(
                429, json={"error": {"code": "SetLimitExceeded"}}
            )
        ),
    )

    class QuotaGraph:
        async def astream(self, **kwargs):
            await model.ainvoke("test", config=kwargs["config"])
            yield {"type": "result", "data": []}

    monkeypatch.setattr(query_service_module, "graph", QuotaGraph())
    history = _FakeHistoryRepository()
    service = _build_service(history, _FakeSessionFactory())

    async def run():
        return [
            json.loads(chunk.removeprefix("data: "))
            async for chunk in service.query("q")
        ]

    events = asyncio.run(run())
    assert len(events) == 1
    assert events[0]["type"] == "error" and events[0]["code"] == "model_quota"
    assert history.errors == [events[0]["message"]]
    assert "额度" in history.errors[0] and "provider.invalid" not in history.errors[0]


def test_terminal_result_survives_stream_cleanup_failure(monkeypatch):
    class BrokenCleanupGraph:
        async def astream(self, **kwargs):
            try:
                yield {"type": "result", "data": []}
            finally:
                raise RuntimeError("late disconnect")

    monkeypatch.setattr(query_service_module, "graph", BrokenCleanupGraph())
    history = _FakeHistoryRepository()
    service = _build_service(history, _FakeSessionFactory())

    async def run():
        return [
            json.loads(chunk.removeprefix("data: "))
            async for chunk in service.query("q")
        ]

    assert asyncio.run(run()) == [{"type": "result", "data": []}]
    assert len(history.summaries) == 1 and not history.errors


def test_demo_timeout_is_persisted(monkeypatch):
    async def stalled(**kwargs):
        await asyncio.sleep(5)
        yield "unexpected"

    monkeypatch.setattr(query_service_module, "run_demo_query", stalled)
    monkeypatch.setattr(
        system_config,
        "current",
        system_config.current.model_copy(update={"query_timeout": 0.02}),
    )
    history = _FakeHistoryRepository()
    service = _build_service(history, _FakeSessionFactory())
    service.demo_mode = True

    async def run():
        return [
            json.loads(chunk.removeprefix("data: "))
            async for chunk in service.query("q")
        ]

    events = asyncio.run(run())
    assert events[0]["code"] == "query_timeout"
    assert history.errors == [events[0]["message"]]


def test_hot_reload_pins_model_across_stream_and_retires_clients(tmp_path, monkeypatch):
    from copy import deepcopy

    import httpx

    from app.agent.llm import RequestsChatModel, build_model
    from app.api.schemas.admin_settings_schema import SettingsUpdate
    from app.clients.model_http import current_runtime, model_lifespan
    from app.conf.app_config import LLMConfig, app_config
    from app.services.admin_settings import AdminSettingsService

    monkeypatch.setattr(
        app_config, "llm", LLMConfig("old", "old-key", "https://old.example/v1")
    )
    settings = AdminSettingsService(tmp_path / "settings.json", app_config)
    calls = []

    def handle(request):
        calls.append(
            (
                str(request.url),
                json.loads(request.content)["model"],
                request.headers["Authorization"],
            )
        )
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    def make_client(self):
        return httpx.AsyncClient(transport=httpx.MockTransport(handle))

    monkeypatch.setattr(RequestsChatModel, "create_client", make_client)

    class Graph:
        async def astream(self, *, context, **kwargs):
            await context["llm"].ainvoke("first")
            yield {"type": "progress", "step": "first", "status": "success"}
            await context["llm"].ainvoke("second")
            yield {"type": "result", "data": []}

    monkeypatch.setattr(query_service_module, "graph", Graph())

    async def save(**changes):
        initial = settings.read()
        body = deepcopy(initial["saved"])
        for values in body.values():
            for key in list(values):
                if key.endswith("_set"):
                    del values[key]
        body["llm"].update(changes)
        result = await settings.save(
            SettingsUpdate(revision=initial["revision"], **body)
        )
        assert result["effective"] == result["saved"]
        assert not result["restart_required"]
        assert "Bearer" not in str(result) and "new-key" not in str(result)

    async def run():
        initial = build_model(app_config.llm)
        client = initial.create_client()
        service = _build_service(_FakeHistoryRepository(), _FakeSessionFactory())
        async with model_lifespan(initial, client):
            stream = service.query("old query")
            await anext(stream)
            await save(
                base_url="https://new.example/v1",
                model_name="new",
                api_key="new-key",
            )
            assert len([item async for item in service.query("new query")]) == 2
            assert not client.is_closed
            assert len([item async for item in stream]) == 1
            assert client.is_closed and current_runtime(initial) is None
            await save(api_key="rotated-key")
            assert len([item async for item in service.query("key rotation")]) == 2

    asyncio.run(run())
    old = ("https://old.example/v1/chat/completions", "old", "Bearer old-key")
    new = ("https://new.example/v1/chat/completions", "new", "Bearer new-key")
    rotated = (*new[:2], "Bearer rotated-key")
    assert calls == [old, new, new, old, rotated, rotated]
