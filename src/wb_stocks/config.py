from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    wb_token: SecretStr | None = Field(default=None, validation_alias="WB_TOKEN")
    wb_content_api_url: str = Field(
        "https://content-api.essentq.ru", validation_alias="WB_CONTENT_API_URL"
    )
    wb_marketplace_api_url: str = Field(
        "https://marketplace-api.essentq.ru", validation_alias="WB_MARKETPLACE_API_URL"
    )
    wb_common_api_url: str = Field(
        "https://common-api.essentq.ru", validation_alias="WB_COMMON_API_URL"
    )
    wb_warehouse_id: int | None = Field(default=None, validation_alias="WB_WAREHOUSE_ID")

    stocks_file: Path = Field(Path("exchange/stocks.csv"), validation_alias="STOCKS_FILE")
    csv_encoding: str = Field("utf-8-sig", validation_alias="CSV_ENCODING")
    csv_delimiter: str = Field(";", validation_alias="CSV_DELIMITER")
    csv_barcode_column: str = Field("баркод", validation_alias="CSV_BARCODE_COLUMN")
    csv_stock_column: str = Field("остаток", validation_alias="CSV_STOCK_COLUMN")

    database_path: Path = Field(Path("var/state.db"), validation_alias="DATABASE_PATH")
    run_history_limit: int = Field(100, ge=2, validation_alias="RUN_HISTORY_LIMIT")
    log_file: Path = Field(Path("var/wb-stocks.log"), validation_alias="LOG_FILE")
    log_level: str = Field("INFO", validation_alias="LOG_LEVEL")
    log_max_bytes: int = Field(10_485_760, ge=1, validation_alias="LOG_MAX_BYTES")
    log_backup_count: int = Field(5, ge=1, validation_alias="LOG_BACKUP_COUNT")

    app_host: str = Field("0.0.0.0", validation_alias="APP_HOST")
    app_port: int = Field(8080, ge=1, le=65535, validation_alias="APP_PORT")
    scheduler_enabled: bool = Field(True, validation_alias="SCHEDULER_ENABLED")
    schedule_interval_seconds: float = Field(
        60, gt=0, validation_alias="SCHEDULE_INTERVAL_SECONDS"
    )

    wb_connect_timeout_seconds: float = Field(
        5, gt=0, validation_alias="WB_CONNECT_TIMEOUT_SECONDS"
    )
    wb_read_timeout_seconds: float = Field(
        20, gt=0, validation_alias="WB_READ_TIMEOUT_SECONDS"
    )
    wb_request_interval_seconds: float = Field(
        1, ge=0, validation_alias="WB_REQUEST_INTERVAL_SECONDS"
    )
    wb_catalog_page_size: int = Field(
        100, ge=1, le=100, validation_alias="WB_CATALOG_PAGE_SIZE"
    )
    wb_retry_base_delay_seconds: float = Field(
        1, ge=0, validation_alias="WB_RETRY_BASE_DELAY_SECONDS"
    )
    wb_retry_max_delay_seconds: float = Field(
        60, ge=0, validation_alias="WB_RETRY_MAX_DELAY_SECONDS"
    )
    wb_retry_jitter_seconds: float = Field(
        1, ge=0, validation_alias="WB_RETRY_JITTER_SECONDS"
    )
    wb_max_attempts: int = Field(0, ge=0, validation_alias="WB_MAX_ATTEMPTS")

    def __init__(self, **values: Any) -> None:
        if "WB_TOKEN" in os.environ:
            values.setdefault("_env_file", None)
        super().__init__(**values)

    @field_validator(
        "wb_content_api_url",
        "wb_marketplace_api_url",
        "wb_common_api_url",
    )
    @classmethod
    def normalize_url(cls, value: str) -> str:
        return value.strip().rstrip("/")

    @field_validator("csv_delimiter")
    @classmethod
    def validate_delimiter(cls, value: str) -> str:
        if len(value) != 1:
            raise ValueError("CSV_DELIMITER must contain exactly one character")
        return value

    @property
    def token(self) -> str | None:
        if self.wb_token is None:
            return None
        token = self.wb_token.get_secret_value().strip()
        return token or None
