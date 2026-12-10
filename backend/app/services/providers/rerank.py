"""Rerank provider abstractions for DashScope, local HTTP rerankers, and noop passthrough."""

import asyncio
from abc import ABC, abstractmethod
from decimal import Decimal

import httpx
from sqlalchemy import func, select, text

from app.core.errors import ApiError
from app.models import UsageRecord

DASHSCOPE_RERANK_URL = (
    "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank"
)
RERANK_PRICE_PER_REQUEST = Decimal("0.0005")


class RerankProvider(ABC):
    @abstractmethod
    async def rerank(
        self,
        query: str,
        documents: list[str],
        *,
        top_n: int,
        actor_id=None,
        run_id=None,
    ) -> list[tuple[int, float]]:
        raise NotImplementedError


class NoopRerankProvider(RerankProvider):
    async def rerank(
        self,
        query: str,
        documents: list[str],
        *,
        top_n: int,
        actor_id=None,
        run_id=None,
    ) -> list[tuple[int, float]]:
        if not documents or top_n <= 0:
            return []
        limit = min(top_n, len(documents))
        return [(index, 1.0 / (index + 1)) for index in range(limit)]


class DashScopeRerankProvider(RerankProvider):
    def __init__(self, settings, sessions=None):
        self.settings = settings
        self.sessions = sessions

    async def rerank(
        self,
        query: str,
        documents: list[str],
        *,
        top_n: int,
        actor_id=None,
        run_id=None,
    ) -> list[tuple[int, float]]:
        if not documents or top_n <= 0:
            return []
        cfg = self.settings
        api_key = cfg.dashscope_api_key.get_secret_value()
        if not api_key:
            raise ApiError(503, "RERANK_NOT_CONFIGURED", "请先配置百炼 API Key 以启用精排服务")
        limit = min(top_n, len(documents))
        record_id = None
        if self.sessions is not None:
            async with self.sessions() as db:
                await db.execute(text("SELECT pg_advisory_xact_lock(8174204)"))
                total = await db.scalar(
                    select(func.coalesce(func.sum(UsageRecord.estimated_cost), 0))
                )
                if total + RERANK_PRICE_PER_REQUEST > cfg.budget_limit_cny:
                    raise ApiError(429, "BUDGET_PAUSED", "已达到应用预算上限，暂停新增精排调用")
                record = UsageRecord(
                    actor_id=actor_id,
                    run_id=run_id,
                    operation="rerank",
                    model=cfg.rerank_model,
                    status="reserved",
                    estimated_cost=RERANK_PRICE_PER_REQUEST,
                    price_snapshot={
                        "provider": "dashscope",
                        "price_per_request_cny": str(RERANK_PRICE_PER_REQUEST),
                        "region": "cn-beijing",
                    },
                )
                db.add(record)
                await db.commit()
                record_id = record.id
        try:
            async with httpx.AsyncClient(timeout=20, trust_env=False) as client:
                response = await client.post(
                    DASHSCOPE_RERANK_URL,
                    headers={"Authorization": f"Bearer {api_key}"},
                    json={
                        "model": cfg.rerank_model,
                        "input": {"query": query, "documents": documents},
                        "parameters": {"top_n": limit, "return_documents": False},
                    },
                )
            if response.status_code != 200:
                raise ApiError(
                    502,
                    "RERANK_UNAVAILABLE",
                    f"精排服务请求失败（HTTP {response.status_code}）",
                )
            body = response.json()
            raw_results = body.get("output", {}).get("results") or body.get("results") or []
            ranked: list[tuple[int, float]] = []
            for item in raw_results:
                idx = item.get("index")
                score = item.get("relevance_score", item.get("score"))
                if isinstance(idx, int) and 0 <= idx < len(documents) and isinstance(
                    score, (int, float)
                ):
                    ranked.append((idx, float(score)))
            ranked.sort(key=lambda pair: pair[1], reverse=True)
            if record_id is not None and self.sessions is not None:
                tokens = body.get("usage", {}).get("total_tokens")
                async with self.sessions() as db:
                    record = await db.get(UsageRecord, record_id)
                    record.status = "estimated"
                    if isinstance(tokens, int) and tokens >= 0:
                        record.input_tokens = tokens
                    record.provider_request_id = str(body.get("request_id", ""))[:128] or None
                    await db.commit()
            return ranked[:limit]
        except (Exception, asyncio.CancelledError) as exc:
            if record_id is not None and self.sessions is not None:
                async with self.sessions() as db:
                    record = await db.get(UsageRecord, record_id)
                    record.status = "failed_unknown"
                    await db.commit()
            if isinstance(exc, (ApiError, asyncio.CancelledError)):
                raise
            raise ApiError(502, "RERANK_UNAVAILABLE", "精排服务超时或返回格式不正确") from None


class LocalHttpRerankProvider(RerankProvider):
    def __init__(self, settings, sessions=None):
        self.settings = settings
        self.sessions = sessions

    async def rerank(
        self,
        query: str,
        documents: list[str],
        *,
        top_n: int,
        actor_id=None,
        run_id=None,
    ) -> list[tuple[int, float]]:
        if not documents or top_n <= 0:
            return []
        cfg = self.settings
        if not cfg.local_rerank_url:
            raise ApiError(503, "RERANK_NOT_CONFIGURED", "本地精排服务地址未配置")
        limit = min(top_n, len(documents))
        record_id = None
        if self.sessions is not None:
            async with self.sessions() as db:
                record = UsageRecord(
                    actor_id=actor_id,
                    run_id=run_id,
                    operation="rerank",
                    model=cfg.rerank_model,
                    status="reserved",
                    estimated_cost=Decimal("0"),
                    price_snapshot={
                        "provider": "local_http",
                        "price_per_request_cny": "0",
                        "region": "local",
                    },
                )
                db.add(record)
                await db.commit()
                record_id = record.id
        try:
            async with httpx.AsyncClient(timeout=20, trust_env=False) as client:
                response = await client.post(
                    cfg.local_rerank_url,
                    json={"query": query, "documents": documents, "top_n": limit},
                )
            if response.status_code != 200:
                raise ApiError(
                    502,
                    "RERANK_UNAVAILABLE",
                    f"本地精排服务请求失败（HTTP {response.status_code}）",
                )
            body = response.json()
            raw_results = body.get("results") or body.get("data") or []
            ranked: list[tuple[int, float]] = []
            for item in raw_results:
                idx = item.get("index")
                score = item.get("relevance_score", item.get("score"))
                if isinstance(idx, int) and 0 <= idx < len(documents) and isinstance(
                    score, (int, float)
                ):
                    ranked.append((idx, float(score)))
            ranked.sort(key=lambda pair: pair[1], reverse=True)
            if record_id is not None and self.sessions is not None:
                async with self.sessions() as db:
                    record = await db.get(UsageRecord, record_id)
                    record.status = "estimated"
                    record.estimated_cost = Decimal("0")
                    await db.commit()
            return ranked[:limit]
        except (Exception, asyncio.CancelledError) as exc:
            if record_id is not None and self.sessions is not None:
                async with self.sessions() as db:
                    record = await db.get(UsageRecord, record_id)
                    record.status = "failed_unknown"
                    await db.commit()
            if isinstance(exc, (ApiError, asyncio.CancelledError)):
                raise
            raise ApiError(502, "RERANK_UNAVAILABLE", "本地精排服务超时或返回格式不正确") from None


def create_rerank_provider(settings, sessions=None) -> RerankProvider:
    if not getattr(settings, "rerank_enabled", False):
        return NoopRerankProvider()
    provider = (getattr(settings, "rerank_provider", "dashscope") or "dashscope").strip()
    if provider == "noop":
        return NoopRerankProvider()
    if provider == "local_http":
        return LocalHttpRerankProvider(settings, sessions)
    if provider == "dashscope":
        return DashScopeRerankProvider(settings, sessions)
    raise ApiError(503, "RERANK_NOT_CONFIGURED", f"不支持的精排提供方：{provider}")
