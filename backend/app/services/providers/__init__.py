"""Unified model provider abstractions (LLM, Rerank, Embedding)."""

from app.services.providers.embedding import (
    DashScopeEmbeddingProvider,
    EmbeddingProvider,
    LocalOpenAIEmbeddingProvider,
    create_embedding_provider,
)
from app.services.providers.llm import (
    DEFAULT_CHAT_MODEL,
    ChatProvider,
    DashScopeChatProvider,
    LocalOpenAIChatProvider,
    RoutedChatProvider,
    create_chat_provider,
)
from app.services.providers.rerank import (
    DashScopeRerankProvider,
    LocalHttpRerankProvider,
    NoopRerankProvider,
    RerankProvider,
    create_rerank_provider,
)

__all__ = [
    "ChatProvider",
    "DEFAULT_CHAT_MODEL",
    "DashScopeChatProvider",
    "DashScopeEmbeddingProvider",
    "DashScopeRerankProvider",
    "EmbeddingProvider",
    "LocalHttpRerankProvider",
    "LocalOpenAIChatProvider",
    "LocalOpenAIEmbeddingProvider",
    "NoopRerankProvider",
    "RerankProvider",
    "RoutedChatProvider",
    "create_chat_provider",
    "create_embedding_provider",
    "create_rerank_provider",
]
