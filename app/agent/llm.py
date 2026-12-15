"""
电商问数 Agent 使用的大模型实例

当前中转站会拦截 OpenAI Python SDK 的请求，所以这里不用 SDK，而是实现一个
轻量 ChatModel，仍然保持 LangChain 的 LCEL 调用方式不变：
- 同步 invoke 走 requests
- 异步 ainvoke 走 httpx.AsyncClient，取消等待中的任务会直接中断 HTTP 请求，
  不会像线程池里的 requests 那样一直跑到超时
"""

import asyncio
from contextlib import asynccontextmanager
from typing import Any

import httpx
import requests
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import RunnableLambda
from pydantic import ConfigDict, Field, SecretStr
from requests.utils import default_user_agent, get_environ_proxies, select_proxy

from app.clients.model_http import (
    POOL_LIMITS,
    ModelRuntime,
    current_pool,
    current_runtime,
    post_chat,
)
from app.conf.app_config import LLMConfig, app_config
from app.conf.system_settings import SystemSettings, system_config
from app.core.query_metrics import QueryMetrics


class RequestsChatModel(BaseChatModel):
    """Use an OpenAI-compatible chat endpoint without the OpenAI SDK."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    model_name: str
    base_url: str
    # SecretStr 让 repr、日志和 model_dump 只显示掩码，真正发请求时再取明文
    api_key: SecretStr
    temperature: float = 0
    timeout: int = 120
    max_retries: int = Field(default=2, ge=0, le=5)
    retry_wait: int = Field(default=10, ge=0, le=120)
    # 测试注入用（如 httpx.MockTransport）；为空时按真实网络和代理配置发请求
    async_transport: httpx.AsyncBaseTransport | None = Field(
        default=None, exclude=True, repr=False
    )

    @property
    def _llm_type(self) -> str:
        return "requests-openai-compatible-chat"

    @property
    def _endpoint(self) -> str:
        return f"{self.base_url.rstrip('/')}/chat/completions"

    def _message_to_payload(self, message: BaseMessage) -> dict[str, str]:
        role_map = {
            "human": "user",
            "ai": "assistant",
            "system": "system",
        }
        return {
            "role": role_map.get(message.type, "user"),
            "content": str(message.content),
        }

    def _build_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key.get_secret_value()}",
            "Content-Type": "application/json",
        }

    def _build_body(self, messages: list[BaseMessage]) -> dict[str, Any]:
        return {
            "model": self.model_name,
            "messages": [self._message_to_payload(message) for message in messages],
            "temperature": self.temperature,
        }

    @staticmethod
    def _build_result(data: dict[str, Any], stop: list[str] | None) -> ChatResult:
        content = data["choices"][0]["message"]["content"]
        if stop:
            for token in stop:
                if token in content:
                    content = content.split(token, 1)[0]
                    break
        message = AIMessage(content=content)
        usage = data.get("usage")
        if isinstance(usage, dict):
            input_tokens = usage.get("prompt_tokens")
            output_tokens = usage.get("completion_tokens")
            if (
                type(input_tokens) is int
                and input_tokens >= 0
                and type(output_tokens) is int
                and output_tokens >= 0
            ):
                total = usage.get("total_tokens")
                message.usage_metadata = {
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "total_tokens": total
                    if type(total) is int and total >= 0
                    else input_tokens + output_tokens,
                }
        return ChatResult(generations=[ChatGeneration(message=message)])

    def _resolve_proxy(self) -> str | None:
        """按 requests 的规则（环境变量 + NO_PROXY）选出目标地址要走的代理。

        httpx 的 trust_env 解析 NO_PROXY 里的 "::1" 这类条目会直接报
        InvalidURL，所以异步客户端关闭 trust_env，代理由这里显式指定，
        保证和同步 requests 路径走同一条网络链路。
        """
        proxy = select_proxy(self._endpoint, get_environ_proxies(self._endpoint))
        if proxy and "://" not in proxy:
            # requests 允许省略协议，默认按 http 代理处理
            proxy = f"http://{proxy}"
        return proxy

    def _call_api(self, messages: list[BaseMessage]) -> dict[str, Any]:
        response = requests.post(
            self._endpoint,
            headers=self._build_headers(),
            json=self._build_body(messages),
            timeout=self.timeout,
        )
        response.raise_for_status()
        return response.json()

    def create_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=self.timeout,
            trust_env=False,
            follow_redirects=True,
            headers={"User-Agent": default_user_agent()},
            limits=POOL_LIMITS,
            transport=self.async_transport,
            proxy=None if self.async_transport is not None else self._resolve_proxy(),
        )

    async def _acall_api(
        self, messages: list[BaseMessage], metrics: QueryMetrics | None
    ) -> dict[str, Any]:
        args = (
            self._endpoint,
            self._build_headers(),
            self._build_body(messages),
            self.max_retries,
            self.retry_wait,
            metrics,
        )
        runtime = current_runtime(self)
        if runtime is not None:
            return await post_chat(runtime, *args)
        # Standalone scripts and admin probes never borrow the application client.
        async with self.create_client() as client:
            return await post_chat(
                ModelRuntime(self, client, asyncio.Semaphore(1)), *args
            )

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        return self._build_result(self._call_api(messages), stop)

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        metrics = next(
            (
                handler
                for handler in getattr(run_manager, "handlers", ())
                if isinstance(handler, QueryMetrics)
            ),
            None,
        )
        return self._build_result(await self._acall_api(messages, metrics), stop)


def build_model(
    config: LLMConfig, options: SystemSettings | None = None
) -> RequestsChatModel:
    options = options or system_config.current
    return RequestsChatModel(
        timeout=options.model_timeout,
        max_retries=options.model_retries,
        retry_wait=options.retry_wait,
        model_name=config.model_name,
        base_url=config.base_url,
        api_key=config.api_key,
    )


@asynccontextmanager
async def query_model(options: SystemSettings | None = None):
    """Pin one model for all graph nodes, including parallel recall and retries."""
    pool = current_pool()
    if pool is None:
        # Standalone workflows use their own node-level models.
        yield None
        return
    options = options or system_config.current
    config = app_config.llm
    model = pool.current.owner
    if (
        model.model_name != config.model_name
        or model.base_url != config.base_url
        or model.api_key.get_secret_value() != config.api_key
        or model.timeout != options.model_timeout
        or model.max_retries != options.model_retries
        or model.retry_wait != options.retry_wait
    ):
        model = build_model(config, options)
    async with pool.acquire(model) as active:
        yield active


# Direct graph runs outside the FastAPI lifespan also resolve the latest config.
llm = RunnableLambda(lambda _: build_model(app_config.llm))


if __name__ == "__main__":
    print(llm.invoke("你好").content)
