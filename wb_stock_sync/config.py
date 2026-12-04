import re
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import AwareDatetime, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ALLOWED_WAREHOUSE_ID = 564411
KHIMKI_WAREHOUSE_ID = 853138
ALLOWED_WAREHOUSE_IDS = frozenset({ALLOWED_WAREHOUSE_ID, KHIMKI_WAREHOUSE_ID})
_DNS_NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    # WB API
    wb_api_token: str = Field(default="", description="Wildberries API token")
    wb_marketplace_url: str = Field(
        default="https://marketplace-api-sandbox.wildberries.ru",
        description="Marketplace API base URL",
    )
    wb_content_url: str = Field(
        default="https://content-api-sandbox.wildberries.ru",
        description="Content API base URL",
    )
    wb_common_url: str = Field(
        default="https://common-api.wildberries.ru",
        description="Common API base URL",
    )
    wb_warehouse_id: int = Field(default=0, description="Seller warehouse ID")

    # File & Sync
    stocks_csv_path: Path = Field(default=Path("./stocks.csv"), description="Path to stocks CSV")
    stocks_snapshot_at: AwareDatetime | None = None
    marking_codes_path: Path = Path("./коды_маркировки.txt")
    db_path: Path = Path("./wb_sync.db")
    sync_interval_seconds: int = Field(default=60, ge=10, le=3600)

    # Status page
    status_port: int = Field(default=8080, ge=1024, le=65535)
    status_host: str = Field(default="127.0.0.1")

    # Logging
    log_path: Path = Field(default=Path("./sync.log"))
    log_level: str = Field(default="INFO")

    # Cache
    mapping_cache_refresh_hours: int = Field(default=1, ge=1, le=24)

    # Diagnostics
    max_diagnostic_requests_per_cycle: int = Field(default=10, ge=0, le=100)

    # Optional Telegram alerts (CSV export problems only)
    telegram_enabled: bool = Field(default=False)
    telegram_bot_token: str = Field(default="")
    telegram_chat_id: str = Field(default="")
    telegram_trust_env: bool = Field(
        default=True,
        description="Honor HTTP(S)_PROXY and related env vars for Telegram only",
    )

    @field_validator("stocks_csv_path", "marking_codes_path", "db_path", "log_path", mode="before")
    @classmethod
    def expand_path(cls, v: str | Path) -> Path:
        return Path(v).expanduser().resolve()

    def validate_dashboard(self) -> None:
        """Validate settings needed only for read-only dashboard viewing."""
        if self.log_level.upper() not in {"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"}:
            raise ValueError("LOG_LEVEL must be CRITICAL, ERROR, WARNING, INFO or DEBUG")
        if self.wb_warehouse_id not in {0, *ALLOWED_WAREHOUSE_IDS}:
            raise ValueError("WB_WAREHOUSE_ID must be 564411 or 853138 for this project")

    def validate_required(self) -> None:
        """Validate required fields are set (for production use)."""
        if not self.wb_api_token.strip() or self.wb_api_token.strip() == "your_token_here":
            raise ValueError("WB_API_TOKEN is required")
        if any(not 33 <= ord(c) <= 126 for c in self.wb_api_token):
            raise ValueError("WB_API_TOKEN must contain the raw token without whitespace or Bearer")
        if self.wb_warehouse_id not in ALLOWED_WAREHOUSE_IDS:
            raise ValueError("WB_WAREHOUSE_ID must be 564411 or 853138 for this project")
        if self.log_level.upper() not in {"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"}:
            raise ValueError("LOG_LEVEL must be CRITICAL, ERROR, WARNING, INFO or DEBUG")
        for field in ("wb_marketplace_url", "wb_content_url", "wb_common_url"):
            value = getattr(self, field)
            try:
                url = urlsplit(value)
                host = url.hostname or ""
                valid = (
                    value.isascii()
                    and not any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value)
                    and url.scheme == "https"
                    and _DNS_NAME.fullmatch(host) is not None
                    and host.endswith((".wildberries.ru", ".test"))
                    and url.netloc.lower() in {host, f"{host}:443"}
                    and url.path in {"", "/"}
                    and "?" not in value
                    and "#" not in value
                )
            except ValueError:
                valid = False
            if not valid:
                raise ValueError(
                    f"{field.upper()} must be an HTTPS origin under wildberries.ru or .test"
                )

    def account_scope(self, warehouse_id: int | None = None) -> str:
        selected = self.wb_warehouse_id if warehouse_id is None else warehouse_id
        identity = "\0".join(
            (
                self.wb_content_url.rstrip("/").lower(),
                self.wb_marketplace_url.rstrip("/").lower(),
                str(selected),
                self.wb_api_token,
            )
        )
        return sha256(identity.encode()).hexdigest()


# Lazy settings instance for testing
_settings: Settings | None = None


def get_settings() -> Settings:
    global _settings
    if _settings is None:
        _settings = Settings()
    return _settings


class _LazySettings:
    def __getattr__(self, name):
        return getattr(get_settings(), name)

    def __setattr__(self, name, value):
        setattr(get_settings(), name, value)


settings = _LazySettings()
