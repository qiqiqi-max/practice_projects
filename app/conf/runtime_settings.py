"""Runtime overrides are anchored at the original deployment data directory."""

import json
import re
from pathlib import Path
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StringConstraints,
    field_validator,
)

Text = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)
]
Port = Annotated[int, Field(ge=1, le=65535)]


class Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class Retrieval(Frozen):
    model_path: Text
    embedding_host: Text
    embedding_port: Port
    dimension: int = Field(ge=1, le=65536)
    qdrant_host: Text
    qdrant_port: Port
    es_host: Text
    es_port: Port

    @field_validator("embedding_host", "qdrant_host", "es_host")
    @classmethod
    def hostname(cls, value):
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,252}", value):
            raise ValueError("请填写主机名或 IPv4 地址")
        return value

    @classmethod
    def from_config(cls, config):
        return cls(
            model_path=config.embedding.model_path,
            embedding_host=config.embedding.host,
            embedding_port=config.embedding.port,
            dimension=config.qdrant.embedding_size,
            qdrant_host=config.qdrant.host,
            qdrant_port=config.qdrant.port,
            es_host=config.es.host,
            es_port=config.es.port,
        )


class AuthInput(Frozen):
    enabled: bool
    issuer: str = Field(max_length=1024)
    public_origin: str = Field(max_length=512)
    client_id: str = Field(max_length=128)
    policy_path: str = Field(max_length=512)
    client_secret: SecretStr | None = Field(default=None, max_length=4096)
    session_secret: SecretStr | None = Field(default=None, max_length=4096)

    def public(self):
        return {
            **self.model_dump(exclude={"client_secret", "session_secret"}),
            "client_secret_set": bool(self.client_secret),
            "session_secret_set": bool(self.session_secret),
        }


class RuntimeOptions(Frozen):
    mode: Literal["demo", "local", "external"]
    local_data_dir: Text
    retrieval: Retrieval


class RuntimeUpdate(RuntimeOptions):
    revision: str
    auth: AuthInput


class RuntimeRecord(RuntimeOptions):
    revision: str
    # Demo keeps the previous retrieval backend so knowledge management still works.
    local_mode: bool
    vector_namespace: str = Field(default="", pattern=r"^([0-9a-f]{32})?$")
    value_namespace: str = Field(default="", pattern=r"^([0-9a-f]{32})?$")
    auth: AuthInput | None = None

    def persistent(self):
        result = self.model_dump()
        if self.auth:
            for name in ("client_secret", "session_secret"):
                secret = getattr(self.auth, name)
                result["auth"][name] = secret.get_secret_value() if secret else None
        return result

    def apply(self, config):
        config.demo_mode = self.mode == "demo"
        config.local_mode = self.local_mode
        config.local_data_dir = self.local_data_dir
        opts = self.retrieval
        config.embedding.model_path = opts.model_path
        config.embedding.host, config.embedding.port = (
            opts.embedding_host,
            opts.embedding_port,
        )
        config.qdrant.embedding_size = opts.dimension
        config.qdrant.host, config.qdrant.port = opts.qdrant_host, opts.qdrant_port
        config.es.host, config.es.port = opts.es_host, opts.es_port
        config.qdrant.namespace = self.vector_namespace
        config.es.namespace = self.value_namespace

    @classmethod
    def load(cls, path: Path):
        try:
            if path.exists():
                return cls.model_validate(json.loads(path.read_bytes()))
        except OSError, ValueError:
            raise RuntimeError(
                "运行配置无法读取，请检查原数据目录的 admin/runtime.json"
            ) from None
        return None
