"""
问数查询服务

负责把 API 层传入的自然语言问题转换成一次 LangGraph 工作流执行：
创建初始 State、组装 Runtime Context、消费 graph.astream 的流式输出，
并统一包装成 SSE 文本返回给路由层。
"""

import asyncio
import json
import uuid
from contextlib import aclosing

import anyio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.context import DataAgentContext
from app.agent.graph import graph
from app.agent.llm import RequestsChatModel, query_model
from app.agent.state import DataAgentState
from app.clients.embedding_client import EmbeddingClient
from app.clients.model_http import MODEL_MESSAGES
from app.conf.system_settings import SystemSettings, system_config
from app.core.log import logger
from app.core.operations import operations
from app.core.query_access import QueryAccess
from app.core.query_metrics import QueryMetrics
from app.repositories.es.value_es_repository import ValueESRepository
from app.repositories.mysql.dw.dw_mysql_repository import DWMySQLRepository
from app.repositories.mysql.meta.meta_mysql_repository import MetaMySQLRepository
from app.repositories.mysql.meta.query_history_repository import QueryHistoryRepository
from app.repositories.qdrant.column_qdrant_repository import ColumnQdrantRepository
from app.repositories.qdrant.metric_qdrant_repository import MetricQdrantRepository
from app.services.demo_query_service import run_demo_query
from app.services.query_clarification import (
    ClarificationError,
    continue_clarification,
    historical_question,
)
from app.services.regional_query import regional_events
from app.services.result_summary import summarize_result

# 客户端断开后写回中断状态的最长等待时间
INTERRUPT_WRITE_TIMEOUT_SECONDS = 5


class QueryService:
    """封装一次问数查询所需的业务编排逻辑"""

    def __init__(
        self,
        meta_mysql_repository: MetaMySQLRepository,
        embedding_client: EmbeddingClient,
        dw_mysql_repository: DWMySQLRepository,
        column_qdrant_repository: ColumnQdrantRepository,
        metric_qdrant_repository: MetricQdrantRepository,
        value_es_repository: ValueESRepository,
        query_history_repository: QueryHistoryRepository,
        meta_session_factory: async_sessionmaker[AsyncSession],
        demo_mode: bool = False,
        access: QueryAccess | None = None,
        knowledge_version: str | None = None,
        settings: SystemSettings | None = None,
        source_generation: str | None = None,
    ):
        # MySQL 仓储分别负责元数据补全和真实数仓环境信息读取
        self.meta_mysql_repository = meta_mysql_repository
        self.dw_mysql_repository = dw_mysql_repository

        # 召回链路依赖的向量检索、Embedding 和全文检索能力由依赖层注入
        self.embedding_client = embedding_client
        self.column_qdrant_repository = column_qdrant_repository
        self.metric_qdrant_repository = metric_qdrant_repository
        self.value_es_repository = value_es_repository
        self.query_history_repository = query_history_repository
        # 客户端断开时请求级 Session 可能停在半途，收尾写入改用独立 Session
        self.meta_session_factory = meta_session_factory
        self.demo_mode = demo_mode
        self.access = access
        self.knowledge_version = knowledge_version
        self.source = "default"
        self.settings = settings or system_config.current
        self.source_generation = source_generation

    def require_current_source(self, context) -> None:
        """续问前校验历史结果的来源与当前数据源完全一致。"""
        if (
            not self.source
            or not self.source_generation
            or not isinstance(context, dict)
            or not context.get("source_generation")
            or context.get("source") != self.source
            or context.get("source_generation") != self.source_generation
            or context.get("knowledge_version") != self.knowledge_version
        ):
            raise ClarificationError("数据源或知识库已更新，请重新查询", 409)

    async def prepare_clarification(self, parent_history_id: str, answer: str) -> dict:
        history = await self.query_history_repository.get_by_id(parent_history_id)
        if history is not None:
            self.require_current_source(history.response)
        return continue_clarification(history, answer)

    async def query(self, query: str, clarification_context: dict | None = None):
        """执行一次问数工作流，并逐段产出 SSE 消息"""

        history_id = str(uuid.uuid4())
        metrics = QueryMetrics()
        recorded_query = (
            historical_question(clarification_context)
            if clarification_context
            else query
        )
        try:
            async with (
                query_model(self.settings) as model,
                aclosing(
                    self._run(query, history_id, metrics, clarification_context, model)
                ) as chunks,
            ):
                await self.query_history_repository.create(history_id, recorded_query)
                try:
                    async for chunk in chunks:
                        yield chunk
                except asyncio.CancelledError, GeneratorExit:
                    # 先关闭图流，再写入停止状态，并打印完整的阶段耗时。
                    await chunks.aclose()
                    if metrics.outcome is None:
                        metrics.outcome = "stopped"
                        await self._mark_interrupted(history_id)
                    raise
        finally:
            report = metrics.report(
                history_id,
                demo=self.demo_mode,
                enterprise=self.access is not None,
                knowledge_version=self.knowledge_version,
            )
            operations.record(report)
            logger.info("query_metrics {}", json.dumps(report, ensure_ascii=False))

    async def _mark_interrupted(self, history_id: str):
        """在取消状态下把运行记录标记为已停止，失败时交给启动清理兜底"""

        # 当前任务已被取消，必须屏蔽取消才能完成这次写入，同时限制最长等待时间
        with anyio.move_on_after(INTERRUPT_WRITE_TIMEOUT_SECONDS, shield=True) as scope:
            try:
                async with self.meta_session_factory() as session:
                    await QueryHistoryRepository(session, self.access).mark_interrupted(
                        history_id
                    )
            except Exception:
                logger.exception("标记查询中断失败：{}", history_id)
        if scope.cancelled_caught:
            logger.warning("标记查询中断超时：{}", history_id)

    async def _run(
        self,
        query: str,
        history_id: str,
        metrics: QueryMetrics,
        clarification_context: dict | None = None,
        model: RequestsChatModel | None = None,
    ):
        """按运行模式执行问数链路，并逐段产出 SSE 消息"""

        # State 只放会被图节点读写和合并的业务数据，外部工具对象不塞进 State
        input_context = clarification_context or {"original_query": query, "turns": []}
        state = DataAgentState(
            query=query,
            clarification_context=input_context,
            sql_corrections=self.settings.sql_corrections,
        )
        # Context 保存本次图执行需要复用的外部依赖，节点通过 runtime.context 读取
        context = DataAgentContext(
            column_qdrant_repository=self.column_qdrant_repository,
            embedding_client=self.embedding_client,
            metric_qdrant_repository=self.metric_qdrant_repository,
            value_es_repository=self.value_es_repository,
            meta_mysql_repository=self.meta_mysql_repository,
            dw_mysql_repository=self.dw_mysql_repository,
            query_metrics=metrics,
        )
        if model is not None:
            context["llm"] = model
        if (
            self.access is None
            and self.source == "default"
            and self.knowledge_version
            and hasattr(self.query_history_repository, "approved_examples")
        ):
            context["approved_examples"] = lambda: (
                self.query_history_repository.approved_examples(
                    self.knowledge_version, self.source_generation
                )
            )
        try:
            if self.demo_mode and self.access is None:
                demo_events = run_demo_query(
                    query=query,
                    history_id=history_id,
                    query_history_repository=self.query_history_repository,
                    dw_mysql_repository=self.dw_mysql_repository,
                    metrics=metrics,
                    meta_mysql_repository=self.meta_mysql_repository,
                    knowledge_version=self.knowledge_version,
                    source_generation=self.source_generation,
                )
                async with (
                    asyncio.timeout(self.settings.query_timeout),
                    aclosing(demo_events),
                ):
                    async for chunk in demo_events:
                        yield chunk
                return

            if self.access is not None:
                statements = [
                    input_context["original_query"],
                    *(turn["answer"] for turn in input_context["turns"]),
                ]
                events = regional_events(
                    statements,
                    self.access,
                    self.meta_mysql_repository,
                    self.dw_mysql_repository,
                    metrics,
                )
            else:
                events = graph.astream(
                    input=state,
                    context=context,
                    stream_mode="custom",
                    config={
                        "callbacks": [metrics],
                        "recursion_limit": 25 + 2 * self.settings.sql_corrections,
                    },
                )
            async with (
                asyncio.timeout(self.settings.query_timeout),
                aclosing(events) as stream,
            ):
                async for chunk in stream:
                    if chunk.get("type") == "assessment":
                        if chunk.get("status") not in {"clarify", "unsupported"}:
                            raise ValueError("问数检查返回了无效的业务回复")
                        chunk = {**chunk, "history_id": history_id}
                        response = {**chunk, "clarification_context": input_context}
                        if self.knowledge_version is not None:
                            response["source"] = self.source
                            response["knowledge_version"] = self.knowledge_version
                        if self.source_generation:
                            response["source"] = self.source
                            response["source_generation"] = self.source_generation
                        await self.query_history_repository.mark_response(
                            history_id,
                            response,
                        )
                        metrics.outcome = chunk["status"]
                    elif chunk.get("type") == "result":
                        if self.knowledge_version is not None:
                            result_context = {
                                "metrics": [],
                                "date_filters": [],
                                **(chunk.get("result_context") or {}),
                                "knowledge_version": self.knowledge_version,
                                "source": self.source,
                            }
                            if self.source_generation:
                                result_context["source_generation"] = (
                                    self.source_generation
                                )
                            result_context["estimated_rows"] = metrics.estimated_rows
                            chunk = {**chunk, "result_context": result_context}
                        data = chunk.get("data")
                        # 截断标记不单独落库，体现在持久化的摘要文案里
                        summary = summarize_result(
                            data, truncated=bool(chunk.get("truncated"))
                        )
                        await self.query_history_repository.mark_done(
                            history_id,
                            data,
                            summary,
                            sql=chunk.get("sql"),
                            result_context=chunk.get("result_context"),
                        )
                        metrics.outcome = "result"
                        if (
                            self.access is not None
                            or self.knowledge_version is not None
                        ):
                            chunk = {**chunk, "history_id": history_id}
                    elif chunk.get("type") == "error":
                        await self.query_history_repository.mark_error(
                            history_id,
                            str(chunk.get("message", "查询失败")),
                            sql=chunk.get("sql"),
                        )
                        metrics.outcome = "error"

                    # SSE 要求每条消息以 data: 开头，并以两个换行符结束
                    yield f"data: {json.dumps(chunk, ensure_ascii=False, default=str)}\n\n"
                    if chunk.get("type") in {"assessment", "result", "error"}:
                        return

            message = "流程结束但未返回查询结果"
            await self.query_history_repository.mark_error(history_id, message)
            metrics.outcome = "error"
            error = {"type": "error", "message": message}
            yield f"data: {json.dumps(error, ensure_ascii=False)}\n\n"
        except Exception as e:
            # 终止事件已持久化并发出，流清理失败不能覆盖它。
            if metrics.outcome is not None:
                logger.warning("问数流收尾失败 ({})", type(e).__name__)
                return
            # asyncio 超时异常没有文本，需要单独给出可读的提示
            code = None
            if isinstance(e, TimeoutError):
                code = "query_timeout"
                metrics.outcome = "timeout"
                message = f"查询超时（超过 {self.settings.query_timeout} 秒），请缩小查询范围后重试"
            else:
                metrics.outcome = "error"
                if self.access is not None:
                    logger.warning("企业问数处理失败 ({})", type(e).__name__)
                    message = "试点查询暂时不可用，请联系管理员。"
                elif metrics.model_error_type:
                    code = metrics.model_error_type
                    message = MODEL_MESSAGES[code]
                else:
                    message = str(e) or type(e).__name__
            await self.query_history_repository.mark_error(history_id, message)
            error = {"type": "error", "message": message}
            if code:
                error["code"] = code
            yield f"data: {json.dumps(error, ensure_ascii=False, default=str)}\n\n"
