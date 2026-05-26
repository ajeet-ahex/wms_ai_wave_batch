from __future__ import annotations

from functools import lru_cache
from typing import List

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # Environment-driven configuration keeps the bridge deployable without
    # hard-coding secrets or host-specific values.
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    api_key: str = Field(default="", alias="API_KEY")
    app_name: str = Field(default="WMS AI Wave & Batch Bridge", alias="APP_NAME")
    app_version: str = Field(default="1.0.0", alias="APP_VERSION")
    host: str = Field(default="0.0.0.0", alias="HOST")
    port: int = Field(default=8000, alias="PORT")
    cors_origins: str = Field(default="*", alias="CORS_ORIGINS")
    openrouter_api_key: str = Field(default="", alias="OPENROUTER_API_KEY")
    openrouter_model: str = Field(default="openai/gpt-4o-mini", alias="OPENROUTER_MODEL")
    openrouter_base_url: str = Field(default="https://openrouter.ai/api/v1", alias="OPENROUTER_BASE_URL")
    openrouter_site_url: str = Field(default="http://localhost:8000", alias="OPENROUTER_SITE_URL")
    openrouter_app_name: str = Field(default="WMS AI Wave & Batch Bridge", alias="OPENROUTER_APP_NAME")

    def cors_origin_list(self) -> List[str]:
        # Support either "*" or a comma-separated origin list in the env file.
        value = (self.cors_origins or "*").strip()
        if value == "*":
            return ["*"]
        return [item.strip() for item in value.split(",") if item.strip()]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    # Cache settings so the app reuses one parsed configuration object.
    return Settings()
