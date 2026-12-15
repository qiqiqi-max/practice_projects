"""
问数查询接口路由

负责定义前端访问的 `/api/query` 接口，把 HTTP 请求交给 QueryService，
并把问数智能体执行过程以 SSE 形式持续返回给客户端。
路由层只处理请求体、依赖声明和响应类型，不直接创建 Repository 或执行图节点。
"""

import json
from typing import Annotated

import anyio
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from starlette.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from app.api.dependencies import get_query_history_repository, get_query_service
from app.api.pilot_auth import pilot_auth, require_query_access
from app.api.schemas.query_history_schema import (
    QueryHistoryItem,
    QueryHistorySummaryItem,
)
from app.api.schemas.query_schema import QuerySchema
from app.conf.app_config import app_config
from app.conf.system_settings import system_config
from app.core.maintenance import maintenance
from app.core.query_access import QueryAccess
from app.repositories.mysql.meta.query_history_repository import (
    QueryHistoryRepository,
    QueryHistoryRunningError,
)
from app.repositories.sqlite_warehouse import SnapshotWarehouse, local_sources
from app.services.analysis import continue_analysis
from app.services.query_clarification import ClarificationError
from app.services.query_service import QueryService
from app.services.regional_query import continue_regional_period

# 当前模块只维护查询相关接口，避免后续所有 API 都挤在 main.py 中
query_router = APIRouter(dependencies=[Depends(require_query_access)])

# 关闭生成器时等待收尾逻辑的最长时间
STREAM_CLOSE_TIMEOUT_SECONDS = 10


class ClosingStreamingResponse(StreamingResponse):
    """响应结束后显式关闭生成器，客户端断开时也能执行生成器的收尾逻辑"""

    def __init__(self, *args, on_close=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.on_close = on_close

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            # Starlette 检测到断开时只取消发送任务，不关闭 body_iterator，
            # 生成器会停在 yield 处，直到被垃圾回收才执行收尾
            try:
                aclose = getattr(self.body_iterator, "aclose", None)
                if aclose is not None:
                    with anyio.move_on_after(STREAM_CLOSE_TIMEOUT_SECONDS, shield=True):
                        await aclose()
            finally:
                if self.on_close is not None:
                    self.on_close()


@query_router.get("/api/query/sources")
async def sources(access: Annotated[QueryAccess | None, Depends(require_query_access)]):
    return (
        ["default"] if access or app_config.demo_mode else ["default", *local_sources()]
    )


@query_router.post("/api/query")
async def query_handler(
    # 请求体参数：FastAPI 会把前端 JSON 自动解析成 QuerySchema
    query: QuerySchema,
    request: Request,
    # 服务依赖：FastAPI 会调用 get_query_service，递归组装它所需的仓储和客户端
    query_service: Annotated[QueryService, Depends(get_query_service)],
):
    """接收用户自然语言问题，并流式返回 LangGraph 工作流输出"""

    if query.analysis_history_id and query.parent_history_id:
        raise HTTPException(422, "不能同时指定两种续问方式")
    settings = getattr(query_service, "settings", system_config.current)
    if query.source != "default":
        if query_service.access or query_service.demo_mode or query.parent_history_id:
            raise HTTPException(403, "当前模式不允许切换数据源")
        path = local_sources().get(query.source)
        if not path:
            raise HTTPException(404, "找不到指定数据源")
        try:
            snapshot = SnapshotWarehouse(path, settings=settings)
        except (OSError, ValueError) as exc:
            raise HTTPException(404, "找不到指定数据源") from exc
        query_service.dw_mysql_repository = snapshot
        query_service.source = query.source
        query_service.source_generation = snapshot.source_generation
    if query.analysis_history_id:
        if query_service.demo_mode and query_service.access is None:
            raise HTTPException(409, "该模式仅支持补充待澄清的问题")
        parent = await query_service.query_history_repository.get_by_id(
            query.analysis_history_id
        )
        try:
            if parent is not None:
                query_service.require_current_source(parent.result_context)
            if query_service.access:
                query.query = continue_regional_period(
                    parent, query.query, query_service.knowledge_version
                )
            else:
                query.query = continue_analysis(
                    parent, query.query, query_service.knowledge_version, query.source
                )
        except ClarificationError as exc:
            raise HTTPException(exc.status_code, str(exc)) from exc
    clarification_context = None
    if query.parent_history_id:
        try:
            clarification_context = await query_service.prepare_clarification(
                query.parent_history_id, query.query
            )
        except ClarificationError as exc:
            raise HTTPException(exc.status_code, str(exc)) from exc

    release = maintenance.reserve_query()

    async def guarded_query():
        from contextlib import aclosing

        query_stream = (
            query_service.query(
                query.query, clarification_context=clarification_context
            )
            if clarification_context
            else query_service.query(query.query)
        )
        async with aclosing(query_stream) as stream:
            async for chunk in stream:
                auth = pilot_auth(request)
                if auth is not None:
                    session = auth.get_session(request)
                    if session is None or session.access != query_service.access:
                        error = {
                            "type": "error",
                            "code": "authorization_changed",
                            "message": "企业查询授权已变更，请重新登录。",
                        }
                        yield f"data: {json.dumps(error, ensure_ascii=False)}\n\n"
                        return
                yield chunk

    return ClosingStreamingResponse(
        # query.query 是用户问题字符串；QueryService.query 返回异步生成器供响应逐段消费
        guarded_query(),
        media_type="text/event-stream",
        headers={"X-Query-Timeout-Seconds": str(settings.query_timeout)},
        on_close=release,
    )


@query_router.put("/api/query/history/{history_id}/feedback")
async def feedback(
    history_id: str,
    helpful: bool,
    repository: Annotated[
        QueryHistoryRepository, Depends(get_query_history_repository)
    ],
):
    if not await repository.review(history_id, helpful=helpful):
        raise HTTPException(404, "找不到可评价的查询结果")
    return {"helpful": helpful}


@query_router.get("/api/query/history", response_model=list[QueryHistorySummaryItem])
async def query_history_handler(
    query_history_repository: Annotated[
        QueryHistoryRepository, Depends(get_query_history_repository)
    ],
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
):
    """读取最近问数记录"""

    histories = await query_history_repository.list_recent(limit)
    return [
        QueryHistorySummaryItem.model_validate(history, from_attributes=True)
        for history in histories
    ]


@query_router.get("/api/query/history/{history_id}", response_model=QueryHistoryItem)
async def query_history_detail_handler(
    history_id: str,
    query_history_repository: Annotated[
        QueryHistoryRepository, Depends(get_query_history_repository)
    ],
):
    """打开历史记录时读取完整结果。"""
    history = await query_history_repository.get_by_id(history_id)
    if history is None:
        raise HTTPException(status_code=404, detail="查询记录不存在")
    return QueryHistoryItem.model_validate(history, from_attributes=True)


@query_router.post(
    "/api/query/history/{history_id}/export", response_model=QueryHistoryItem
)
async def export_query_result(
    history_id: str,
    response: Response,
    repository: Annotated[
        QueryHistoryRepository, Depends(get_query_history_repository)
    ],
):
    response.headers["Cache-Control"] = "no-store"
    history = await repository.get_by_id(history_id)
    if history is None or history.status != "done" or history.result is None:
        raise HTTPException(status_code=404, detail="没有可导出的查询结果。")
    return QueryHistoryItem.model_validate(history, from_attributes=True)


@query_router.delete("/api/query/history/{history_id}", status_code=204)
async def delete_query_history_handler(
    history_id: str,
    query_history_repository: Annotated[
        QueryHistoryRepository, Depends(get_query_history_repository)
    ],
):
    """删除一条查询历史记录。"""
    try:
        deleted = await query_history_repository.delete(history_id)
    except QueryHistoryRunningError:
        raise HTTPException(status_code=409, detail="查询仍在运行，不能删除")
    if not deleted:
        raise HTTPException(status_code=404, detail="查询记录不存在")
