from functools import lru_cache
from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    ENVIRONMENT: str = "development"
    LOG_LEVEL: str = "INFO"
    DATABASE_URL: str = "postgresql+psycopg://chatgst:chatgst@localhost:5432/chatgst"
    SECRET_KEY: str = "dev-secret-change-in-prod"
    ACCESS_TOKEN_MINUTES: int = 60 * 12
    CORS_ORIGINS: str = "http://localhost:5173"
    RATE_LIMIT_PER_MINUTE: int = 120
    S3_ENDPOINT_URL: str = ""
    # Browser-reachable base URL used for presigned links (defaults to S3_ENDPOINT_URL)
    S3_PUBLIC_ENDPOINT_URL: str = ""
    S3_ACCESS_KEY: str = ""
    S3_SECRET_KEY: str = ""
    S3_BUCKET: str = "chatgst-pdfs"
    S3_REGION: str = "us-east-1"
    PRESIGN_SECONDS: int = 900

    # Shared secret between Supabase pg_cron (net.http_post) and this API.
    # Must match the x-internal-secret header value configured in the Supabase cron job.
    SUPABASE_CRON_INTERNAL_SECRET: str = "64d2be805a880ebc745fbbc009a6f2bf0454f512f0dd2c24a6e809b8c2983948"

    # App-wide AI provider (single Gemini key, never exposed to users)
    AI_API_KEY: str = ""
    AI_MODEL: str = "gemini-3.8-flash"
    OCR_GEMINI_MODEL: str = "gemini-2.5-flash"

    # Notification & OTP Providers (OTP Flow for SMS, Resend for Email)
    SMS_PROVIDER: str = "otpflow"
    OTPFLOW_API_KEY: str = ""
    RESEND_API_KEY: str = ""
    EMAIL_FROM: str = "ChatGST <onboarding@resend.dev>"

    # Meta WhatsApp Cloud API
    WHATSAPP_TOKEN: str = ""
    WHATSAPP_PHONE_NUMBER_ID: str = ""
    WHATSAPP_VERIFY_TOKEN: str = ""
    WHATSAPP_APP_SECRET: str = ""
    WHATSAPP_GRAPH_VERSION: str = "v21.0"
    WHATSAPP_FREE_QUOTA: int = 5
    PUBLIC_APP_URL: str = "https://chatgst.in"

    @field_validator("DATABASE_URL", mode="before")
    @classmethod
    def normalize_database_url(cls, v: str) -> str:
        if isinstance(v, str):
            if v.startswith("postgres://"):
                return v.replace("postgres://", "postgresql+psycopg://", 1)
            elif v.startswith("postgresql://") and not v.startswith("postgresql+"):
                return v.replace("postgresql://", "postgresql+psycopg://", 1)
        return v

    @property
    def is_prod(self) -> bool:
        return self.ENVIRONMENT == "production"

    @property
    def cors_list(self) -> list[str]:
        return [o.strip().rstrip("/") for o in self.CORS_ORIGINS.split(",") if o.strip().rstrip("/")]


@lru_cache
def get_settings() -> Settings:
    s = Settings()
    if s.is_prod:
        if not s.AI_API_KEY:
            raise RuntimeError("AI_API_KEY must be set in production")
        if "*" in s.cors_list:
            raise RuntimeError("CORS_ORIGINS must list explicit origins in production")
    return s
