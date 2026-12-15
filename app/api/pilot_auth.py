"""The pilot's OIDC flow and shared request authorization."""

import asyncio
import hashlib
import math
import secrets
import time
from dataclasses import dataclass
from hmac import compare_digest
from urllib.parse import urlsplit

import httpx
import yaml
from authlib.integrations.base_client.errors import OAuthError
from authlib.integrations.starlette_client import OAuth
from authlib.oidc.core import UserInfo
from fastapi import APIRouter, FastAPI, HTTPException, Request
from joserfc.errors import JoseError
from starlette.middleware.sessions import SessionMiddleware
from starlette.responses import JSONResponse, RedirectResponse, Response

from app.api.admin_access import require_local_admin
from app.conf.pilot_auth import (
    AccessPolicy,
    PilotAuthSettings,
    parse_access_policy,
    read_policy_file,
    trusted_url,
)
from app.core.query_access import QueryAccess

SESSION_SECONDS = 8 * 60 * 60
LOGIN_SECONDS = 5 * 60
SESSION_LIMIT = 2000
AUTH_ERRORS = (
    OAuthError,
    JoseError,
    httpx.HTTPError,
    KeyError,
    TypeError,
    ValueError,
    RuntimeError,
)
SIGNING_ALGORITHMS = {
    "RS256",
    "RS384",
    "RS512",
    "ES256",
    "ES384",
    "ES512",
    "PS256",
    "PS384",
    "PS512",
}


@dataclass(frozen=True)
class PilotSession:
    subject: str
    access: QueryAccess
    csrf: str
    expires_at: float


class PilotAuth:
    def __init__(self, settings: PilotAuthSettings):
        self.settings = settings
        self.sessions: dict[str, PilotSession] = {}
        self._policy_cache: tuple[bytes, AccessPolicy] | None = None
        oauth = OAuth()
        self.client = oauth.register(
            name="sdqa",
            client_id=settings.client_id,
            client_secret=settings.client_secret.get_secret_value(),
            server_metadata_url=f"{settings.issuer.rstrip('/')}/.well-known/openid-configuration",
            client_kwargs={
                "scope": "openid",
                "code_challenge_method": "S256",
                "timeout": 10.0,
                "trust_env": False,
            },
        )

    async def check_provider(self) -> None:
        metadata = await self.client.load_server_metadata()
        if metadata.get("issuer") != self.settings.issuer:
            raise ValueError("身份提供方 issuer 与配置不一致")
        for endpoint in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
            trusted_url(
                metadata[endpoint],
                allow_loopback_http=urlsplit(self.settings.issuer).scheme == "http",
            )
        advertised = metadata.get("id_token_signing_alg_values_supported", ["RS256"])
        allowed = [
            algorithm for algorithm in advertised if algorithm in SIGNING_ALGORITHMS
        ]
        if not allowed:
            raise ValueError("身份提供方没有可用的 ID Token 签名算法")
        metadata["id_token_signing_alg_values_supported"] = allowed

    def current_policy(self) -> AccessPolicy | None:
        path = self.settings.policy_path
        if path is None:
            return self.settings.policy
        try:
            raw = read_policy_file(path)
            if self._policy_cache and self._policy_cache[0] == raw:
                return self._policy_cache[1]
            policy = parse_access_policy(raw)
        except OSError, ValueError, yaml.YAMLError:
            # Never keep serving the last authorized scope after a bad update.
            self._policy_cache = None
            return None
        self._policy_cache = raw, policy
        return policy

    def resolve_access(self, subject: str) -> QueryAccess | None:
        policy = self.current_policy()
        member = policy.members.get(subject) if policy else None
        if member is None:
            return None
        department = policy.departments[member.department]
        owner_id = hashlib.sha256(
            f"{self.settings.issuer}\0{subject}".encode()
        ).hexdigest()
        return QueryAccess(
            owner_id=owner_id,
            department_id=member.department,
            department_name=department.name,
            region_ids=tuple(sorted(department.regions)),
            display_name=member.name,
            role=member.role,
        )

    def get_session(self, request: Request) -> PilotSession | None:
        key = request.session.get("sid")
        session = self.sessions.get(key) if isinstance(key, str) else None
        if session and (
            session.expires_at <= time.monotonic()
            or self.resolve_access(session.subject) != session.access
        ):
            self.end_session(request)
            return None
        return session

    def end_session(self, request: Request) -> None:
        key = request.session.get("sid")
        if isinstance(key, str):
            self.sessions.pop(key, None)
        request.session.clear()

    def start_session(self, request: Request, claims) -> None:
        subject = claims.get("sub")
        if not isinstance(subject, str) or claims.get("iss") != self.settings.issuer:
            raise HTTPException(401, "企业登录身份校验失败。")
        access = self.resolve_access(subject)
        if access is None:
            raise HTTPException(403, "当前企业账号没有有效的查询授权。")
        now = time.monotonic()
        self.sessions = {
            key: session
            for key, session in self.sessions.items()
            if session.expires_at > now
        }
        if len(self.sessions) >= SESSION_LIMIT:
            raise HTTPException(503, "登录会话已达上限，请稍后重试。")
        self.end_session(request)
        sid = secrets.token_urlsafe(32)
        self.sessions[sid] = PilotSession(
            subject, access, secrets.token_urlsafe(32), now + SESSION_SECONDS
        )
        request.session["sid"] = sid

    def require(self, request: Request) -> QueryAccess:
        session = self.get_session(request)
        if session is None:
            raise HTTPException(401, "请先使用企业账号登录。")
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            token = request.headers.get("x-csrf-token", "").encode()
            if request.headers.get("origin") not in {
                None,
                self.settings.public_origin,
            } or not compare_digest(token, session.csrf.encode()):
                raise HTTPException(403, "会话校验失败，请刷新页面后重试。")
        return session.access


class RuntimeGate:
    """Track complete ASGI requests, including streaming and dependency cleanup."""

    def __init__(self):
        self.active = 0
        self.stage = ""
        self.drained = asyncio.Event()

    async def drain(self):
        if self.stage:
            raise HTTPException(409, "正在切换运行配置，请稍后重试。")
        self.stage = "等待当前请求结束"
        self.drained.clear()
        # The administrator's PUT is itself the last active request.
        if self.active > 1:
            try:
                await self.drained.wait()
            except BaseException:
                self.stage = ""
                raise


class RuntimeMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        state = scope["app"].state
        gate = state.runtime_gate
        tracked = not (
            scope["method"] == "GET"
            and scope["path"]
            in {
                "/healthz",
                "/api/auth/session",
                "/api/admin/runtime-settings/progress",
            }
        )
        if tracked and gate.stage:
            return await JSONResponse(
                {"detail": "系统正在切换配置，请稍后重试。"},
                status_code=503,
                headers={"Retry-After": "3", "Cache-Control": "no-store"},
            )(scope, receive, send)
        if tracked:
            gate.active += 1
        try:
            auth = state.pilot_auth
            handler = self.app
            if auth:
                settings = auth.settings
                secure = urlsplit(settings.public_origin).scheme == "https"
                handler = SessionMiddleware(
                    handler,
                    secret_key=settings.session_secret.get_secret_value(),
                    session_cookie="__Host-sdqa_session"
                    if secure
                    else "sdqa_local_session",
                    max_age=SESSION_SECONDS,
                    same_site="lax",
                    https_only=secure,
                )
            await handler(scope, receive, send)
        finally:
            if tracked:
                gate.active -= 1
                if gate.active <= 1:
                    gate.drained.set()


def configure_pilot_auth(app: FastAPI, settings: PilotAuthSettings | None) -> None:
    app.include_router(auth_router)
    app.state.pilot_auth_configured = True
    app.state.pilot_auth = PilotAuth(settings) if settings else None
    app.state.runtime_gate = RuntimeGate()
    app.add_middleware(RuntimeMiddleware)


def pilot_auth(request: Request) -> PilotAuth | None:
    return getattr(request.app.state, "pilot_auth", None)


async def require_query_access(request: Request) -> QueryAccess | None:
    auth = pilot_auth(request)
    if auth:
        return auth.require(request)
    if getattr(request.app.state, "pilot_auth_configured", False):
        await require_local_admin(request)
    return None


async def require_admin_access(request: Request):
    auth = pilot_auth(request)
    if auth is None:
        await require_local_admin(request)
        return
    if auth.require(request).role != "admin":
        raise HTTPException(403, "当前账号没有管理台权限。")
    if (
        request.method in {"POST", "PUT", "PATCH"}
        and request.headers.get("content-type", "").split(";")[0] != "application/json"
    ):
        raise HTTPException(415, "管理操作需要 JSON 请求。")


auth_router = APIRouter(prefix="/api/auth", tags=["auth"])


@auth_router.get("/session")
async def session_status(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    auth = pilot_auth(request)
    if auth is None:
        return {"mode": "local", "user": None}
    session = auth.get_session(request)
    if session is None:
        return {"mode": "oidc", "user": None}
    access = session.access
    return {
        "mode": "oidc",
        "user": {
            "id": access.owner_id,
            "name": access.display_name,
            "department": access.department_name,
            "role": access.role,
        },
        "csrf_token": session.csrf,
        "session_marker": hashlib.sha256(session.csrf.encode()).hexdigest(),
        "expires_in": max(0, math.ceil(session.expires_at - time.monotonic())),
    }


@auth_router.get("/login")
async def login(request: Request):
    auth = pilot_auth(request)
    if auth is None or auth.get_session(request):
        return RedirectResponse("/", status_code=303)
    try:
        await auth.check_provider()
        request.session.clear()
        request.session["oidc_until"] = time.time() + LOGIN_SECONDS
        response = await auth.client.authorize_redirect(
            request, f"{auth.settings.public_origin}/api/auth/callback"
        )
        response.headers["Cache-Control"] = "no-store"
        return response
    except AUTH_ERRORS:
        raise HTTPException(502, "暂时无法连接企业身份提供方。") from None


@auth_router.get("/callback")
async def callback(request: Request):
    auth = pilot_auth(request)
    if auth is None:
        raise HTTPException(404)
    if auth.get_session(request):
        return RedirectResponse("/", status_code=303)
    expires = request.session.pop("oidc_until", None)
    if not isinstance(expires, (int, float)) or expires <= time.time():
        raise HTTPException(400, "企业登录已过期，请重新发起。")
    try:
        await auth.check_provider()
        token = await auth.client.authorize_access_token(
            request,
            claims_options={
                "iss": {"essential": True, "values": [auth.settings.issuer]}
            },
        )
        claims = token.get("userinfo")
        if not token.get("id_token") or not isinstance(claims, UserInfo):
            raise ValueError("缺少已校验的 ID Token")
        auth.start_session(request, claims)
    except AUTH_ERRORS:
        request.session.clear()
        raise HTTPException(400, "企业登录校验失败，请重新发起。") from None
    return RedirectResponse("/", status_code=303, headers={"Cache-Control": "no-store"})


@auth_router.post("/logout", status_code=204)
async def logout(request: Request):
    auth = pilot_auth(request)
    if auth:
        auth.require(request)
        auth.end_session(request)
    return Response(status_code=204, headers={"Cache-Control": "no-store"})
