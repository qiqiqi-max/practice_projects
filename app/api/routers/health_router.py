"""Minimal process and service readiness probes, without querying business data."""

import asyncio

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.api.pilot_auth import pilot_auth
from app.clients.mysql_client_manager import (
    dw_mysql_client_manager,
    meta_mysql_client_manager,
)
from app.core.maintenance import maintenance

health_router = APIRouter(include_in_schema=False)


async def check_stores() -> None:
    async with asyncio.timeout(2):
        for manager in (meta_mysql_client_manager, dw_mysql_client_manager):
            async with manager.session_factory() as session:
                await session.execute(text("SELECT 1"))


@health_router.get("/healthz")
async def healthz():
    return JSONResponse({"status": "alive"}, headers={"Cache-Control": "no-store"})


@health_router.get("/readyz")
async def readyz(request: Request):
    auth = pilot_auth(request)
    ready = not maintenance.snapshot()["blocked"] and (
        auth is None or auth.current_policy() is not None
    )
    if ready:
        try:
            await check_stores()
        except Exception:
            ready = False
    return JSONResponse(
        {"status": "ready" if ready else "unavailable"},
        status_code=200 if ready else 503,
        headers={"Cache-Control": "no-store"},
    )
