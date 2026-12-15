"""Embedding 客户端协议和本地模型实现。"""

import asyncio
import math
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any, Protocol

import httpx


class EmbeddingClient(Protocol):
    """问数链路需要的最小 Embedding 接口。"""

    async def aembed_documents(self, texts: list[str]) -> list[list[float]]: ...

    async def aembed_query(self, text: str) -> list[float]: ...


class RemoteEmbeddingClient:
    """Use the configured inference server directly, without Hub credentials."""

    def __init__(self, url: str, expected_dimension: int):
        self.url = url
        self.expected_dimension = expected_dimension

    async def aembed_documents(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        body = {"inputs": [text.replace("\n", " ") for text in texts]}
        async with httpx.AsyncClient(trust_env=False, timeout=60) as client:
            response = await client.post(self.url, json=body)
            if response.status_code in {404, 405}:
                response = await client.post(self.url + "/embed", json=body)
            response.raise_for_status()
            rows = response.json()
        if (
            not isinstance(rows, list)
            or len(rows) != len(texts)
            or any(
                not isinstance(row, list)
                or len(row) != self.expected_dimension
                or any(type(x) not in (int, float) or not math.isfinite(x) for x in row)
                for row in rows
            )
        ):
            raise ValueError("Embedding 返回的向量数量或维度不匹配")
        return rows

    async def aembed_query(self, text: str) -> list[float]:
        return (await self.aembed_documents([text]))[0]


class LocalEmbeddingClient:
    """直接在本机加载 BGE 模型，避免依赖独立的 Embedding HTTP 服务。"""

    def __init__(self, model_path: Path, expected_dimension: int):
        self.model_path = model_path
        self.expected_dimension = expected_dimension
        self._tokenizer: Any = None
        self._model: Any = None
        self._torch: Any = None
        self._load_lock = threading.RLock()
        self._vectors: OrderedDict[str, list[float]] = OrderedDict()
        self._capacity = 512

    def _load_model(self) -> None:
        """首次调用时加载模型，避免模块导入阶段占用大量内存。"""

        if self._model is not None:
            return

        with self._load_lock:
            if self._model is not None:
                return
            if not self.model_path.is_dir():
                raise FileNotFoundError(
                    f"本地 Embedding 模型目录不存在：{self.model_path}"
                )
            try:
                import torch
                from transformers import AutoModel, AutoTokenizer
            except ImportError as exc:
                raise RuntimeError(
                    "本地 Embedding 需要 torch 和 transformers，请先执行 uv sync"
                ) from exc

            self._torch = torch
            self._tokenizer = AutoTokenizer.from_pretrained(
                str(self.model_path), local_files_only=True, use_fast=True
            )
            self._model = AutoModel.from_pretrained(
                str(self.model_path), local_files_only=True
            )
            self._model.eval()

            hidden_size = int(self._model.config.hidden_size)
            if hidden_size != self.expected_dimension:
                raise ValueError(
                    "Embedding 维度不匹配："
                    f"模型输出 {hidden_size}，配置要求 {self.expected_dimension}"
                )

    def _embed_sync(self, texts: list[str]) -> list[list[float]]:
        # Scope vectors to this model instance. Never cache warehouse data.
        with self._load_lock:
            keys = list(dict.fromkeys(texts))
            found = {key: self._vectors[key] for key in keys if key in self._vectors}
            missing = [key for key in keys if key not in found]
            if missing:
                found.update(zip(missing, self._infer(missing), strict=True))
            for key in keys:
                self._vectors[key] = found[key]
                self._vectors.move_to_end(key)
            while len(self._vectors) > self._capacity:
                self._vectors.popitem(last=False)
            return [found[key].copy() for key in texts]

    def _infer(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []

        # 锁有意覆盖整个推理：fast tokenizer 并发调用不安全，且 CPU 上多个前向计算
        # 会争抢同一组 torch 线程，实测并发反而更慢；调用方应合并成一次批量请求
        with self._load_lock:
            self._load_model()
            torch = self._torch
            encoded = self._tokenizer(
                [text.replace("\n", " ") for text in texts],
                padding=True,
                truncation=True,
                max_length=512,
                return_tensors="pt",
            )
            with torch.inference_mode():
                outputs = self._model(**encoded)
                hidden = outputs.last_hidden_state
                mask = encoded["attention_mask"].unsqueeze(-1).to(hidden.dtype)
                pooled = (hidden * mask).sum(dim=1) / mask.sum(dim=1).clamp(min=1e-9)
                normalized = torch.nn.functional.normalize(pooled, p=2, dim=1)
            return normalized.cpu().tolist()

    async def aembed_documents(self, texts: list[str]) -> list[list[float]]:
        return await asyncio.to_thread(self._embed_sync, texts)

    async def aembed_query(self, text: str) -> list[float]:
        vectors = await self.aembed_documents([text])
        return vectors[0]
