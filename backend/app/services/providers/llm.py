"""Chat LLM provider abstractions for DashScope and local OpenAI-compatible runtimes."""

from abc import ABC, abstractmethod

from langchain_openai import ChatOpenAI

from app.core.errors import ApiError
from app.services.chat_models import RATES

DEFAULT_CHAT_MODEL = "qwen3.7-flash"


class ChatProvider(ABC):
    def __init__(self, settings):
        self.settings = settings

    @property
    @abstractmethod
    def ready(self) -> bool:
        raise NotImplementedError

    @abstractmethod
    def create(
        self,
        model: str,
        *,
        provider: str | None = None,
        timeout: int = 25,
        max_tokens: int | None = None,
    ) -> ChatOpenAI:
        raise NotImplementedError


class DashScopeChatProvider(ChatProvider):
    @property
    def ready(self) -> bool:
        return bool(
            self.settings.dashscope_api_key.get_secret_value()
            and self.settings.dashscope_base_url
            and self.settings.chat_model in RATES
        )

    def create(
        self,
        model: str = DEFAULT_CHAT_MODEL,
        *,
        provider: str | None = None,
        timeout: int = 25,
        max_tokens: int | None = None,
    ) -> ChatOpenAI:
        cfg = self.settings
        target_model = model or cfg.chat_model or DEFAULT_CHAT_MODEL
        if (
            not cfg.dashscope_api_key.get_secret_value()
            or not cfg.dashscope_base_url
            or target_model not in RATES
        ):
            raise ApiError(503, "CHAT_NOT_CONFIGURED", "对话服务未配置或当前型号不受支持")
        return ChatOpenAI(
            model=target_model,
            api_key=cfg.dashscope_api_key.get_secret_value(),
            base_url=cfg.dashscope_base_url,
            max_retries=0,
            timeout=timeout,
            max_tokens=max_tokens or cfg.chat_max_output_tokens,
            temperature=0,
            extra_body={"enable_thinking": False},
        )


class LocalOpenAIChatProvider(ChatProvider):
    @property
    def ready(self) -> bool:
        return bool(self.settings.local_llm_base_url and self.settings.chat_model)

    def create(
        self,
        model: str,
        *,
        provider: str | None = None,
        timeout: int = 25,
        max_tokens: int | None = None,
    ) -> ChatOpenAI:
        cfg = self.settings
        target_model = model or cfg.chat_model
        if not cfg.local_llm_base_url or not target_model:
            raise ApiError(503, "CHAT_NOT_CONFIGURED", "本地对话服务未配置或模型名为空")
        api_key = cfg.local_llm_api_key.get_secret_value() or "local-dev"
        return ChatOpenAI(
            model=target_model,
            api_key=api_key,
            base_url=cfg.local_llm_base_url,
            max_retries=0,
            timeout=timeout,
            max_tokens=max_tokens or cfg.chat_max_output_tokens,
            temperature=0,
        )


class RoutedChatProvider(ChatProvider):
    def __init__(self, settings):
        super().__init__(settings)
        self._providers: dict[str, ChatProvider] = {
            "dashscope": DashScopeChatProvider(settings),
            "local_openai": LocalOpenAIChatProvider(settings),
        }

    def _resolve(self, provider: str | None = None) -> ChatProvider:
        key = (provider or getattr(self.settings, "chat_provider", "dashscope") or "dashscope").strip()
        impl = self._providers.get(key)
        if impl is None:
            raise ApiError(503, "CHAT_NOT_CONFIGURED", f"不支持的对话模型提供方：{key}")
        return impl

    @property
    def ready(self) -> bool:
        key = (getattr(self.settings, "chat_provider", "dashscope") or "dashscope").strip()
        impl = self._providers.get(key)
        return impl.ready if impl is not None else False

    def create(
        self,
        model: str,
        *,
        provider: str | None = None,
        timeout: int = 25,
        max_tokens: int | None = None,
    ) -> ChatOpenAI:
        return self._resolve(provider).create(
            model, provider=provider, timeout=timeout, max_tokens=max_tokens
        )


def create_chat_provider(settings) -> RoutedChatProvider:
    return RoutedChatProvider(settings)
