import asyncio
import json
import time

import httpx
import pytest
import requests
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from app.agent.llm import RequestsChatModel
from app.clients import model_http
from app.core.query_metrics import QueryMetrics


def _make_llm(handler=None, base_url="https://relay.example/v1/"):
    transport = httpx.MockTransport(handler) if handler is not None else None
    return RequestsChatModel(
        model_name="test-model",
        base_url=base_url,
        api_key="sk-test",
        temperature=0,
        async_transport=transport,
    )


def _ok(content):
    return httpx.Response(
        200, json={"choices": [{"message": {"role": "assistant", "content": content}}]}
    )


def test_async_request_shape_matches_openai_compatible_api():
    captured = {}

    def handler(request: httpx.Request):
        captured["request"] = request
        return _ok("回答")

    llm = _make_llm(handler)
    messages = [
        SystemMessage(content="系统提示"),
        HumanMessage(content="问题"),
        AIMessage(content="上一轮回答"),
    ]

    result = asyncio.run(llm.ainvoke(messages))

    request = captured["request"]
    assert result.content == "回答"
    assert request.method == "POST"
    assert str(request.url) == "https://relay.example/v1/chat/completions"
    assert request.headers["Authorization"] == "Bearer sk-test"
    assert request.headers["Content-Type"] == "application/json"
    assert json.loads(request.content) == {
        "model": "test-model",
        "messages": [
            {"role": "system", "content": "系统提示"},
            {"role": "user", "content": "问题"},
            {"role": "assistant", "content": "上一轮回答"},
        ],
        "temperature": 0,
    }


def test_sync_path_sends_same_payload(monkeypatch):
    captured = {}

    class _FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {"choices": [{"message": {"content": "同步回答"}}]}

    def fake_post(url, headers, json, timeout):
        captured.update(url=url, headers=headers, json=json, timeout=timeout)
        return _FakeResponse()

    monkeypatch.setattr(requests, "post", fake_post)
    llm = _make_llm()

    result = llm.invoke("问题")

    assert result.content == "同步回答"
    assert captured["url"] == "https://relay.example/v1/chat/completions"
    assert captured["headers"]["Authorization"] == "Bearer sk-test"
    assert captured["json"] == llm._build_body([HumanMessage(content="问题")])
    assert captured["timeout"] == 120


def test_async_stop_token_truncates_content():
    llm = _make_llm(lambda request: _ok("SELECT 1;\nEND 多余内容"))

    result = asyncio.run(llm.ainvoke("问题", stop=["END"]))

    assert result.content == "SELECT 1;\n"


def test_model_preserves_provider_reported_token_usage():
    model = _make_llm(
        lambda request: httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "回答"}}],
                "usage": {
                    "prompt_tokens": 19,
                    "completion_tokens": 3,
                    "total_tokens": 22,
                },
            },
        )
    )
    assert asyncio.run(model.ainvoke("问题")).usage_metadata == {
        "input_tokens": 19,
        "output_tokens": 3,
        "total_tokens": 22,
    }


def test_async_http_error_raises():
    llm = _make_llm(lambda request: httpx.Response(502, headers={"Retry-After": "0"}))

    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(llm.ainvoke("问题"))


def test_cancelling_ainvoke_aborts_in_flight_request():
    state = {"started": None, "finished": False}

    async def handler(request: httpx.Request):
        state["started"].set()
        # 模拟上游迟迟不返回；取消生效时这里会被直接打断
        await asyncio.sleep(30)
        state["finished"] = True
        return _ok("不应返回")

    llm = _make_llm(handler)

    async def scenario():
        state["started"] = asyncio.Event()
        task = asyncio.create_task(llm.ainvoke("问题"))
        await asyncio.wait_for(state["started"].wait(), timeout=5)

        begin = time.perf_counter()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return time.perf_counter() - begin

    elapsed = asyncio.run(scenario())

    assert elapsed < 1
    assert state["finished"] is False


def test_resolve_proxy_follows_requests_env_rules(monkeypatch):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7897")
    # httpx 自己解析这里的 "::1" 会报 InvalidURL，requests 规则可以正常处理
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1,::1,[::1]")

    assert _make_llm()._resolve_proxy() == "http://127.0.0.1:7897"
    assert _make_llm(base_url="http://localhost:8000/v1")._resolve_proxy() is None


def test_api_key_is_masked_outside_request_headers():
    llm = _make_llm()

    for text in (repr(llm), str(llm), str(llm.model_dump())):
        assert "sk-test" not in text
    assert llm._build_headers()["Authorization"] == "Bearer sk-test"


def test_config_repr_hides_secrets():
    from app.conf.app_config import DBConfig, LLMConfig

    db = DBConfig(host="h", port=1, user="u", password="pw-secret", database="d")
    llm_config = LLMConfig(model_name="m", api_key="sk-secret", base_url="b")

    assert "pw-secret" not in repr(db)
    assert "sk-secret" not in repr(llm_config)


@pytest.mark.parametrize(
    ("status", "body", "retry_after", "attempts", "code"),
    [
        (429, "SetLimitExceeded", "0", 1, "model_quota"),
        (429, "insufficient_quota", "0", 1, "model_quota"),
        (429, "busy", "11", 1, "model_rate_limit"),
        (429, "busy", "0", 3, "model_rate_limit"),
        (400, "", "0", 1, "model_config"),
        (401, "", "0", 1, "model_config"),
        (403, "", "0", 1, "model_config"),
        (502, "", "0", 3, "model_unavailable"),
        (503, "", "0", 3, "model_unavailable"),
        (504, "", "0", 3, "model_unavailable"),
    ],
)
def test_request_budget_and_metrics(status, body, retry_after, attempts, code):
    metrics = QueryMetrics()
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(status, text=body, headers={"Retry-After": retry_after})

    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(_make_llm(handler).ainvoke("test", config={"callbacks": [metrics]}))
    report = metrics.report("1", demo=False)
    assert report["model_calls"] == report["model_errors"] == 1
    assert report["model_http_attempts"] == len(calls) == attempts
    assert report["model_retries"] == attempts - 1
    assert report["model_error_type"] == code


@pytest.mark.parametrize(
    "failure", [429, httpx.ConnectTimeout, httpx.ConnectError, httpx.ReadTimeout]
)
def test_network_retry_policy(failure, monkeypatch):
    metrics = QueryMetrics()
    delays = []

    async def sleep(delay):
        delays.append(delay)

    monkeypatch.setattr(model_http, "sleep_before_retry", sleep)

    def handler(request):
        if metrics.model_http_attempts < 3:
            if failure == 429:
                return httpx.Response(429, headers={"Retry-After": "3"})
            raise failure("timeout")
        return _ok("ok")

    call = _make_llm(handler).ainvoke("test", config={"callbacks": [metrics]})
    if failure == httpx.ReadTimeout:
        with pytest.raises(httpx.ReadTimeout):
            asyncio.run(call)
        assert not delays
        assert metrics.model_error_type == "model_timeout"
        assert metrics.model_http_attempts == 1
        return
    assert asyncio.run(call).content == "ok"
    assert metrics.model_error_type is None
    assert metrics.model_calls == 1 and metrics.model_errors == 0
    assert metrics.model_retries == 2
    if failure == 429:
        assert delays == [3, 3]
    else:
        assert 1 <= delays[0] <= 1.25 and 2 <= delays[1] <= 2.25


def test_cancel_backoff_without_retry():
    async def scenario():
        started = asyncio.Event()
        metrics = QueryMetrics()

        def handler(request):
            started.set()
            return httpx.Response(429, headers={"Retry-After": "10"})

        task = asyncio.create_task(
            _make_llm(handler).ainvoke("test", config={"callbacks": [metrics]})
        )
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
        assert metrics.model_http_attempts == 1 and metrics.model_retries == 0
        assert metrics.model_retry_wait_ms > 0

    asyncio.run(scenario())


def test_loop_local_pool_limits_and_cleanup():
    active = peak = 0

    async def handler(request):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.02)
        active -= 1
        return _ok("ok")

    model = _make_llm(handler)

    async def scenario():
        client = model.create_client()
        async with model_http.model_lifespan(model, client):
            assert model_http.current_runtime(model).client is client
            assert model_http.current_runtime(_make_llm(handler)) is None
            metrics = QueryMetrics()
            await asyncio.gather(
                *(
                    model.ainvoke("test", config={"callbacks": [metrics]})
                    for _ in range(12)
                )
            )
            assert peak == 5
            assert metrics.model_http_attempts == 12
            assert metrics.model_queue_wait_ms >= 10
            assert not client.is_closed
        assert client.is_closed and model_http.current_runtime(model) is None

    asyncio.run(scenario())
    asyncio.run(scenario())
