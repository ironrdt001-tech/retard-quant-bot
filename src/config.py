"""Application configuration loaded from environment / .env file."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Strict runtime configuration for the paper-trading bot."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Gemini API (Google AI Studio)
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_fallback_models: str = "gemini-2.5-flash-lite,gemini-2.5-flash"
    max_gemini_calls_per_day: int = Field(default=0, ge=0)  # 0 = disabled / unlimited

    # Cloud / Dashboard Deployment
    cloud_mode: bool = Field(default=False)
    run_bot_in_app: bool = Field(default=False)
    dashboard_password: str = ""

    # Telegram Alerts (blank = console-only dry-run mode)
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""

    # Provider & Storage
    price_provider: Literal["bse", "fyers", "angel"] = "bse"
    db_path: Path = Path("data/trades.db")
    fundamentals_csv: Path = Path("data/fundamentals.csv")
    download_dir: Path = Path("data/downloads")

    # Polling & Strategy Thresholds
    poll_interval_seconds: int = Field(default=5, ge=1)
    min_order_to_rev_ratio: float = Field(default=0.10, ge=0.0)
    min_avg_turnover_cr: float = Field(default=2.0, ge=0.0)
    max_pre_move_pct: float = Field(default=3.5, ge=0.0)
    min_uc_headroom_pct: float = Field(default=1.0, ge=0.0)
    min_nifty_change_pct: float = Field(default=-1.0)

    # Paper-Trading Realism
    execution_delay_seconds: int = Field(default=10, ge=0)
    friction_roundtrip_pct: float = Field(default=0.30, ge=0.0)
    synthetic_half_spread_pct: float = Field(default=0.10, ge=0.0)
    initial_stop_loss_pct: float = Field(default=2.0, gt=0.0)
    breakeven_trigger_pct: float = Field(default=1.0, ge=0.0)
    trailing_stop_pct: float = Field(default=0.6, gt=0.0)
    paper_capital_inr: float = Field(default=25000.0, gt=0.0)
    max_allocation_pct: float = Field(default=0.50, gt=0.0, le=1.0)

    @model_validator(mode="after")
    def _resolve_db_path(self) -> "Settings":
        if (
            "db_path" not in self.model_fields_set
            and not os.environ.get("DB_PATH", "").strip()
        ):
            mount = os.environ.get("RAILWAY_VOLUME_MOUNT_PATH", "").strip()
            if mount:
                self.db_path = Path(mount) / "trades.db"
        try:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        return self

    @property
    def gemini_model_chain(self) -> list[str]:
        chain: list[str] = []
        raw_items = [self.gemini_model, *self.gemini_fallback_models.split(",")]
        for item in raw_items:
            name = item.strip()
            if name and name not in chain:
                chain.append(name)
        return chain or [self.gemini_model]

    @property
    def paper_capital_per_trade_inr(self) -> float:
        return self.paper_capital_inr * self.max_allocation_pct

    @property
    def telegram_enabled(self) -> bool:
        return bool(self.telegram_bot_token.strip() and self.telegram_chat_id.strip())


def get_settings() -> Settings:
    """Create and return a Settings instance loaded from env/.env."""
    return Settings()
