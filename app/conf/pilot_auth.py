"""Trusted OIDC settings and department membership for the pilot."""

import ipaddress
import os
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StringConstraints,
    model_validator,
)

from app.conf.app_config import app_config, resolve_project_path
from app.conf.runtime_settings import AuthInput, RuntimeRecord

Identifier = Annotated[
    str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
]
Label = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)
]
Subject = Annotated[str, StringConstraints(min_length=1, max_length=255)]


class Department(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Label
    regions: set[Identifier] = Field(min_length=1, max_length=100)


class Member(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Label
    department: Identifier
    role: Literal["analyst", "admin"]


class AccessPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    departments: dict[Identifier, Department] = Field(min_length=1)
    members: dict[Subject, Member]

    @model_validator(mode="after")
    def known_departments(self):
        if any(
            member.department not in self.departments
            for member in self.members.values()
        ):
            raise ValueError("账号引用了未定义的部门")
        return self


def is_loopback_host(host: str | None) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host or "").is_loopback
    except ValueError:
        return False


def trusted_url(value: str, *, allow_loopback_http: bool):
    parsed = urlsplit(value)
    if (
        not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or not (
            parsed.scheme == "https"
            or (
                allow_loopback_http
                and parsed.scheme == "http"
                and is_loopback_host(parsed.hostname)
            )
        )
    ):
        raise ValueError("企业认证 URL 必须使用 HTTPS，回环测试地址可以使用 HTTP")
    return parsed


class PilotAuthSettings(BaseModel):
    public_origin: str
    issuer: str
    client_id: Label
    client_secret: SecretStr
    session_secret: SecretStr
    policy: AccessPolicy
    policy_path: Path | None = None

    @model_validator(mode="after")
    def safe_urls_and_secrets(self):
        origin = trusted_url(self.public_origin, allow_loopback_http=True)
        trusted_url(self.issuer, allow_loopback_http=origin.scheme == "http")
        if origin.path not in {"", "/"}:
            raise ValueError("公开地址只填写 origin")
        host = origin.hostname or ""
        host = f"[{host}]" if ":" in host else host.encode("idna").decode("ascii")
        default_port = 443 if origin.scheme == "https" else 80
        port = f":{origin.port}" if origin.port not in {None, default_port} else ""
        self.public_origin = f"{origin.scheme}://{host}{port}"
        if (
            not self.client_secret.get_secret_value()
            or len(self.session_secret.get_secret_value()) < 32
        ):
            raise ValueError("企业认证密钥缺失或签名密钥长度不足")
        return self


MAX_POLICY_BYTES = 256 * 1024


def read_policy_file(path: Path) -> bytes:
    with path.open("rb") as file:
        raw = file.read(MAX_POLICY_BYTES + 1)
    if len(raw) > MAX_POLICY_BYTES:
        raise ValueError("Pilot policy exceeds size limit.")
    return raw


def parse_access_policy(raw: bytes) -> AccessPolicy:
    return AccessPolicy.model_validate(yaml.safe_load(raw.decode("utf-8")))


def build_pilot_settings(auth: AuthInput) -> PilotAuthSettings | None:
    if not auth.enabled:
        return None
    if (
        not auth.policy_path.strip()
        or not auth.client_secret
        or not auth.session_secret
    ):
        raise ValueError("缺少策略路径或密钥")
    path = resolve_project_path(auth.policy_path)
    return PilotAuthSettings(
        issuer=auth.issuer,
        public_origin=auth.public_origin,
        client_id=auth.client_id,
        client_secret=auth.client_secret,
        session_secret=auth.session_secret,
        policy_path=path,
        policy=parse_access_policy(read_policy_file(path)),
    )


def load_pilot_auth_settings() -> PilotAuthSettings | None:
    saved = RuntimeRecord.load(app_config.runtime_path)
    if saved and saved.auth is not None:
        try:
            return build_pilot_settings(saved.auth)
        except OSError, ValueError, yaml.YAMLError:
            raise RuntimeError(
                "后台企业登录配置无效，请检查策略文件和运行配置"
            ) from None
    mode = os.getenv("SDQA_AUTH_MODE", "local").strip().casefold()
    if mode == "local":
        return None
    if mode != "oidc":
        raise RuntimeError("SDQA_AUTH_MODE 应为 local 或 oidc")
    try:
        policy_path: Path = resolve_project_path(os.environ["SDQA_AUTH_POLICY"])
        policy = parse_access_policy(read_policy_file(policy_path))
        return PilotAuthSettings(
            public_origin=os.environ["SDQA_AUTH_PUBLIC_ORIGIN"],
            issuer=os.environ["SDQA_AUTH_ISSUER"],
            client_id=os.environ["SDQA_AUTH_CLIENT_ID"],
            client_secret=os.environ["SDQA_AUTH_CLIENT_SECRET"],
            session_secret=os.environ["SDQA_AUTH_SESSION_SECRET"],
            policy=policy,
            policy_path=policy_path,
        )
    except KeyError, OSError, ValueError, yaml.YAMLError:
        raise RuntimeError("企业登录配置无效，请核对 SDQA_AUTH_* 和策略文件") from None
