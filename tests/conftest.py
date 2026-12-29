"""Shared pytest fixtures preventing tests from loading .env or touching live credentials."""

from __future__ import annotations

import pytest

from src.config import Settings
from src.market_session import clear_session_cache
from src.news_fetcher import clear_news_cache


@pytest.fixture(autouse=True)
def _disable_live_external_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    """Force dry-run mode, clear cloud/auth env vars, and skip .env loading for all tests."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "")
    monkeypatch.setenv("RUN_BOT_IN_APP", "false")
    monkeypatch.setenv("CLOUD_MODE", "false")
    monkeypatch.delenv("RAILWAY_VOLUME_MOUNT_PATH", raising=False)
    monkeypatch.delenv("DB_PATH", raising=False)
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    clear_session_cache()
    clear_news_cache()
