"""M7a unit tests: agent package compatibility exports, provider abstractions, and local zero-cost accounting."""

from decimal import Decimal

import httpx
import pytest
from langchain_core.messages import AIMessage
from pydantic import SecretStr
from sqlalchemy import select

from app.core.errors import ApiError
from app.models import UsageRecord
from app.services import agent as agent_pkg
from app.services import chat_agent
from app.services.chat_models import reserve, settle
from app.services.providers import (
    DashScopeChatProvider,
    DashScopeEmbeddingProvider,
    DashScopeRerankProvider,
    LocalHttpRerankProvider,
    LocalOpenAIChatProvider,
    LocalOpenAIEmbeddingProvider,
    NoopRerankProvider,
    create_chat_provider,
    create_embedding_provider,
    create_rerank_provider,
)


def test_chat_agent_preserves_compatible_exports():
    expected = [
        "chat_worker",
        "execute_run",
        "generate",
        "finish",
        "Execution",
        "StopRun",
        "MeteredMiddleware",
        "explicit_quantities",
        "display_answer",
        "SYSTEM",
    ]
    for name in expected:
        assert getattr(chat_agent, name) is getattr(agent_pkg, name)
    assert chat_agent.explicit_quantities("出差三天住两晚", "天") == {3}
    assert chat_agent.explicit_quantities("出差三天住两晚", "晚") == {2}


def test_llm_providers_dashscope_and_local_openai(test_settings):
    dashscope_cfg = test_settings.model_copy(
        update={
            "chat_provider": "dashscope",
            "chat_model": "qwen3.7-flash",
            "dashscope_api_key": SecretStr("sk-test-key"),
            "dashscope_base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        }
    )
    provider = create_chat_provider(dashscope_cfg)
    assert provider.ready is True
    llm = provider.create("qwen3.7-flash", timeout=12, max_tokens=512)
    assert llm.model_name == "qwen3.7-flash"
    assert llm.request_timeout == 12
    assert llm.max_tokens == 512

    local_cfg = test_settings.model_copy(
        update={
            "chat_provider": "local_openai",
            "chat_model": "qwen2.5:14b",
            "local_llm_base_url": "http://127.0.0.1:11434/v1",
            "local_llm_api_key": SecretStr("ollama-key"),
        }
    )
    local_provider = create_chat_provider(local_cfg)
    assert local_provider.ready is True
    local_llm = local_provider.create("qwen2.5:14b")
    assert local_llm.model_name == "qwen2.5:14b"
    assert local_llm.openai_api_base == "http://127.0.0.1:11434/v1"

    # Explicit provider override works independently of default settings.chat_provider.
    override_llm = provider.create("llama3:8b", provider="local_openai")
    assert override_llm.model_name == "llama3:8b"
    assert isinstance(DashScopeChatProvider(dashscope_cfg), DashScopeChatProvider)
    assert isinstance(LocalOpenAIChatProvider(local_cfg), LocalOpenAIChatProvider)


def test_local_openai_zero_cost_reserve_and_settle(client):
    settings = client.app.state.settings.model_copy(
        update={"chat_provider": "local_openai", "chat_model": "qwen2.5:14b"}
    )

    async def exercise():
        record_id = await reserve(
            client.app.state.sessions,
            settings,
            "qwen2.5:14b",
            {"messages": [{"role": "user", "content": "你好"}]},
            provider="local_openai",
            operation="chat",
        )
        msg = AIMessage(
            content="你好",
            usage_metadata={"input_tokens": 120, "output_tokens": 45, "total_tokens": 165},
            response_metadata={"request_id": "local-req-1"},
        )
        await settle(client.app.state.sessions, record_id, msg, provider="local_openai")
        async with client.app.state.sessions() as db:
            row = await db.get(UsageRecord, record_id)
            assert row is not None
            assert row.status == "estimated"
            assert row.input_tokens == 120
            assert row.output_tokens == 45
            assert row.estimated_cost == Decimal("0")
            assert row.price_snapshot["provider"] == "local_openai"
            assert row.price_snapshot["input_cny_per_million"] == "0"
            assert row.price_snapshot["output_cny_per_million"] == "0"

        with pytest.raises(ApiError) as err:
            await reserve(
                client.app.state.sessions,
                settings,
                "unpriced-cloud-model",
                {"messages": []},
                provider="dashscope",
            )
        assert err.value.code == "UNPRICED_MODEL"

    client.portal.call(exercise)


def test_rerank_providers_noop_local_and_dashscope(client, monkeypatch):
    noop_cfg = client.app.state.settings.model_copy(update={"rerank_enabled": False})
    noop = create_rerank_provider(noop_cfg, client.app.state.sessions)
    assert isinstance(noop, NoopRerankProvider)

    async def run_noop():
        return await noop.rerank("差旅标准", ["doc0", "doc1", "doc2"], top_n=2)

    noop_scores = client.portal.call(run_noop)
    assert [idx for idx, _ in noop_scores] == [0, 1]

    original_client = httpx.AsyncClient

    async def local_handler(request):
        assert str(request.url) == "http://127.0.0.1:8081/rerank"
        return httpx.Response(
            200,
            json={
                "results": [
                    {"index": 1, "relevance_score": 0.92},
                    {"index": 0, "relevance_score": 0.45},
                ]
            },
        )

    monkeypatch.setattr(
        "app.services.providers.rerank.httpx.AsyncClient",
        lambda **kwargs: original_client(transport=httpx.MockTransport(local_handler), **kwargs),
    )
    local_cfg = client.app.state.settings.model_copy(
        update={
            "rerank_enabled": True,
            "rerank_provider": "local_http",
            "rerank_model": "bge-reranker-v2-m3",
            "local_rerank_url": "http://127.0.0.1:8081/rerank",
        }
    )
    local_rerank = create_rerank_provider(local_cfg, client.app.state.sessions)
    assert isinstance(local_rerank, LocalHttpRerankProvider)

    async def run_local():
        return await local_rerank.rerank("住宿标准", ["a", "b"], top_n=2)

    ranked = client.portal.call(run_local)
    assert ranked == [(1, 0.92), (0, 0.45)]

    async def check_local_usage():
        async with client.app.state.sessions() as db:
            row = await db.scalar(
                select(UsageRecord).where(
                    UsageRecord.operation == "rerank",
                    UsageRecord.model == "bge-reranker-v2-m3",
                )
            )
            assert row is not None
            assert row.status == "estimated"
            assert row.estimated_cost == Decimal("0")

    client.portal.call(check_local_usage)

    dashscope_cfg = client.app.state.settings.model_copy(
        update={
            "rerank_enabled": True,
            "rerank_provider": "dashscope",
            "rerank_model": "gte-rerank-v2",
            "dashscope_api_key": SecretStr("sk-rerank-test"),
        }
    )
    ds_rerank = create_rerank_provider(dashscope_cfg, client.app.state.sessions)
    assert isinstance(ds_rerank, DashScopeRerankProvider)


def test_embedding_providers_enforce_isolated_spaces(client):
    ds_embed = create_embedding_provider(
        client.app.state.settings, client.app.state.sessions, provider="dashscope"
    )
    local_embed = create_embedding_provider(
        client.app.state.settings, client.app.state.sessions, provider="local_openai"
    )
    assert isinstance(ds_embed, DashScopeEmbeddingProvider)
    assert isinstance(local_embed, LocalOpenAIEmbeddingProvider)
    assert ds_embed.embedding_space() != local_embed.embedding_space()


def test_create_app_wires_local_openai_embedding_provider(test_settings):
    from app.main import create_app

    local_cfg = test_settings.model_copy(
        update={
            "embedding_provider": "local_openai",
            "embedding_model": "bge-m3-1024",
            "embedding_dimensions": 1024,
            "local_llm_base_url": "http://127.0.0.1:11434/v1",
        }
    )
    app = create_app(local_cfg)
    assert isinstance(app.state.embedder, LocalOpenAIEmbeddingProvider)

