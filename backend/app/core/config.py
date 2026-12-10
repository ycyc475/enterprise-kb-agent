from decimal import Decimal
from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL

ROOT = Path(__file__).resolve().parents[3]
BACKEND = ROOT / "backend"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=ROOT / ".env", env_file_encoding="utf-8", extra="ignore"
    )

    postgres_host: str = "127.0.0.1"
    postgres_port: int = 55432
    postgres_db: str = "enterprise_kb"
    postgres_user: str = "kb_bootstrap"
    postgres_password: SecretStr
    postgres_app_user: str = "kb_app"
    postgres_app_password: SecretStr
    jwt_secret_key: SecretStr
    jwt_algorithm: str = "HS256"
    access_token_minutes: int = 15
    refresh_token_days: int = 7
    app_origins: str = (
        "http://127.0.0.1:5173,http://localhost:5173,http://127.0.0.1:8000,http://localhost:8000"
    )
    cookie_secure: bool = False
    refresh_cookie: str = "kb_refresh"
    jwt_issuer: str = "enterprise-kb-agent"
    jwt_audience: str = "enterprise-kb-web"
    dashscope_api_key: SecretStr = SecretStr("")
    dashscope_base_url: str = ""
    chat_provider: str = "dashscope"
    chat_model: str = "qwen3.7-flash"
    router_provider: str = "dashscope"
    router_model: str = "qwen3.7-flash"
    review_provider: str = "dashscope"
    review_model: str = "qwen3.7-flash"
    summary_provider: str = "dashscope"
    summary_model: str = "qwen3.7-flash"
    local_llm_base_url: str = "http://host.docker.internal:11434/v1"
    local_llm_api_key: SecretStr = SecretStr("local-dev")
    rerank_enabled: bool = True
    rerank_provider: str = "dashscope"
    rerank_model: str = "gte-rerank-v2"
    local_rerank_url: str = "http://host.docker.internal:8081/rerank"
    embedding_provider: str = "dashscope"
    embedding_model: str = "text-embedding-v4"
    embedding_dimensions: int = 1024
    embedding_revision: str = "v1"
    storage_dir: Path = ROOT / "data/runtime/files"
    worker_enabled: bool = True
    max_concurrent_runs: int = Field(default=4, ge=1, le=32)
    run_heartbeat_seconds: float = Field(default=1.0, ge=0.1, le=10.0)
    memory_summary_enabled: bool = True
    memory_summary_trigger_turns: int = Field(default=6, ge=2, le=50)
    rate_limit_enabled: bool = True
    login_rate_limit_per_minute: int = Field(default=60, ge=1, le=10000)
    chat_rate_limit_per_minute: int = Field(default=60, ge=1, le=10000)
    max_file_bytes: int = 10_000_000
    max_pdf_pages: int = 100
    max_extracted_chars: int = 100_000
    max_current_documents: int = 30
    budget_warning_cny: Decimal = Decimal("80")
    budget_limit_cny: Decimal = Decimal("100")
    max_search_attempts: int = Field(default=5, ge=1, le=20)
    max_model_attempts: int = Field(default=10, ge=3, le=30)
    max_run_seconds: int = Field(default=180, ge=30, le=600)
    chat_max_output_tokens: int = 1800

    @model_validator(mode="after")
    def validate_security(self):
        if len(self.jwt_secret_key.get_secret_value()) < 32:
            raise ValueError("JWT密钥至少需要32个字符，请先运行初始化脚本")
        if self.jwt_algorithm != "HS256":
            raise ValueError("当前签名算法只允许HS256")
        if not 1 <= self.access_token_minutes <= 60 or not 1 <= self.refresh_token_days <= 30:
            raise ValueError("令牌有效期超出允许范围")
        if self.embedding_dimensions != 1024:
            raise ValueError(
                "数据库向量列固定为1024维，更换维度需要显式迁移和重建索引"
            )
        if self.embedding_provider == "dashscope" and self.embedding_model != "text-embedding-v4":
            raise ValueError(
                "DashScope索引固定为text-embedding-v4/1024，更换模型需要显式迁移和重建索引"
            )
        if not 0 < self.budget_warning_cny <= self.budget_limit_cny:
            raise ValueError("预算阈值不合法")
        if not 256 <= self.chat_max_output_tokens <= 3000:
            raise ValueError("对话输出上限应在256至3000 Token之间")
        return self

    @property
    def origins(self) -> list[str]:
        return [item.strip().rstrip("/") for item in self.app_origins.split(",") if item.strip()]

    @property
    def database_url(self) -> URL:
        return URL.create(
            "postgresql+psycopg",
            username=self.postgres_app_user,
            password=self.postgres_app_password.get_secret_value(),
            host=self.postgres_host,
            port=self.postgres_port,
            database=self.postgres_db,
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()
