"""Embedding provider abstractions with strict embedding_space isolation."""

import asyncio
import hashlib
import math
from abc import ABC, abstractmethod
from decimal import Decimal

import httpx

from app.core.errors import ApiError
from app.models import UsageRecord
from app.services.embedding import Embedder, space


class EmbeddingProvider(ABC):
    @abstractmethod
    def embedding_space(self) -> str:
        raise NotImplementedError

    @abstractmethod
    async def embed(
        self,
        texts: list[str],
        *,
        actor_id=None,
        operation: str = "document_embedding",
        run_id=None,
    ) -> list[list[float]]:
        raise NotImplementedError


class DashScopeEmbeddingProvider(EmbeddingProvider):
    def __init__(self, settings, sessions):
        self.settings = settings
        self.sessions = sessions
        self._embedder = Embedder(settings, sessions)

    def embedding_space(self) -> str:
        return space(self.settings)

    async def embed(
        self,
        texts: list[str],
        *,
        actor_id=None,
        operation: str = "document_embedding",
        run_id=None,
    ) -> list[list[float]]:
        return await self._embedder.embed(
            texts, actor_id=actor_id, operation=operation, run_id=run_id
        )


class LocalOpenAIEmbeddingProvider(EmbeddingProvider):
    def __init__(self, settings, sessions):
        self.settings = settings
        self.sessions = sessions

    def embedding_space(self) -> str:
        cfg = self.settings
        return hashlib.sha256(
            f"local_openai|{cfg.local_llm_base_url.rstrip('/')}|{cfg.embedding_model}|{cfg.embedding_dimensions}|{cfg.embedding_revision}".encode()
        ).hexdigest()

    async def embed(
        self,
        texts: list[str],
        *,
        actor_id=None,
        operation: str = "document_embedding",
        run_id=None,
    ) -> list[list[float]]:
        cfg = self.settings
        if not cfg.local_llm_base_url:
            raise ApiError(503, "MODEL_NOT_CONFIGURED", "请先配置本地向量服务地址")
        api_key = cfg.local_llm_api_key.get_secret_value() or "local-dev"
        result: list[list[float]] = []
        for start in range(0, len(texts), 10):
            batch = texts[start : start + 10]
            async with self.sessions() as db:
                record = UsageRecord(
                    run_id=run_id,
                    actor_id=actor_id,
                    operation=operation,
                    model=cfg.embedding_model,
                    status="reserved",
                    estimated_cost=Decimal("0"),
                    price_snapshot={
                        "provider": "local_openai",
                        "input_cny_per_million": "0",
                        "region": "local",
                    },
                )
                db.add(record)
                await db.commit()
                record_id = record.id
            try:
                async with httpx.AsyncClient(timeout=25, trust_env=False) as client:
                    response = await client.post(
                        cfg.local_llm_base_url.rstrip("/") + "/embeddings",
                        headers={"Authorization": f"Bearer {api_key}"},
                        json={
                            "model": cfg.embedding_model,
                            "input": batch,
                            "dimensions": cfg.embedding_dimensions,
                            "encoding_format": "float",
                        },
                    )
                if response.status_code != 200:
                    raise ApiError(
                        502,
                        "EMBEDDING_UNAVAILABLE",
                        f"本地向量服务请求失败（HTTP {response.status_code}）",
                    )
                body = response.json()
                rows = sorted(body["data"], key=lambda x: x["index"])
                vectors = [r["embedding"] for r in rows]
                if [r["index"] for r in rows] != list(range(len(batch))) or any(
                    len(v) != cfg.embedding_dimensions
                    or not all(isinstance(n, (int, float)) and math.isfinite(n) for n in v)
                    or sum(n * n for n in v) == 0
                    for v in vectors
                ):
                    raise ValueError("invalid vectors")
                tokens = body.get("usage", {}).get("total_tokens")
                if not isinstance(tokens, int) or tokens < 0:
                    tokens = None
                async with self.sessions() as db:
                    record = await db.get(UsageRecord, record_id)
                    record.status = "estimated" if tokens is not None else "usage_unknown"
                    record.input_tokens = tokens
                    record.estimated_cost = Decimal("0")
                    record.provider_request_id = str(body.get("id", ""))[:128] or None
                    await db.commit()
                result.extend(vectors)
            except (Exception, asyncio.CancelledError) as exc:
                async with self.sessions() as db:
                    record = await db.get(UsageRecord, record_id)
                    record.status = "failed_unknown"
                    await db.commit()
                if isinstance(exc, (ApiError, asyncio.CancelledError)):
                    raise
                raise ApiError(
                    502, "EMBEDDING_UNAVAILABLE", "本地向量服务超时或返回格式不正确，请稍后重试"
                ) from None
        return result


def create_embedding_provider(
    settings, sessions, *, provider: str | None = None
) -> EmbeddingProvider:
    key = (provider or "dashscope").strip()
    if key == "dashscope":
        return DashScopeEmbeddingProvider(settings, sessions)
    if key == "local_openai":
        return LocalOpenAIEmbeddingProvider(settings, sessions)
    raise ApiError(503, "MODEL_NOT_CONFIGURED", f"不支持的向量服务提供方：{key}")
