"""Filtered pagination over history summaries, never result blobs."""

from sqlalchemy import func, select

from app.models.query_history import QueryHistoryMySQL as History
from app.repositories.mysql.meta.query_history_repository import history_scope_filters


async def list_queries(session, page=1, page_size=20, q="", status="", review=""):
    conditions = list(history_scope_filters())
    if q:
        conditions.append(History.query.contains(q, autoescape=True))
    if status:
        conditions.append(History.status == status)
    if review == "approved":
        conditions.append(History.result_context["approved"].as_boolean().is_(True))
    elif review in {"positive", "negative"}:
        conditions.append(
            History.result_context["helpful"].as_boolean().is_(review == "positive")
        )
    total = (
        await session.execute(
            select(func.count()).select_from(History).where(*conditions)
        )
    ).scalar_one()
    result = await session.execute(
        select(
            History.id,
            History.query,
            History.status,
            History.summary,
            History.row_count,
            History.error,
            History.created_at,
            History.updated_at,
        )
        .where(*conditions)
        .order_by(History.updated_at.desc(), History.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return {
        "items": [dict(row) for row in result.mappings().all()],
        "total": total,
        "page": page,
        "page_size": page_size,
    }
