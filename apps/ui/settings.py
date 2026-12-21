"""UI settings (env prefix `UI_`)."""

from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class UiSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="UI_", env_file=".env", extra="ignore")

    env: Literal["dev", "test", "prod"] = "dev"
    api_base_url: str = "http://localhost:8000"
    api_timeout_seconds: float = 60.0
    # Secure cookies need HTTPS. Off for local http://localhost; refused off in prod.
    cookie_secure: bool = False
    session_ttl_minutes: int = Field(default=480, ge=5, le=7 * 24 * 60)
    # Matches the API's MAX_UPLOAD_BYTES; a larger file is refused before it is read into memory.
    max_upload_bytes: int = 25 * 1024 * 1024

    def model_post_init(self, __context: object) -> None:
        if self.env == "prod" and not self.cookie_secure:
            raise ValueError("UI_COOKIE_SECURE must be true when UI_ENV=prod")
