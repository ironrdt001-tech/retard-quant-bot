"""Unit tests for dashboard HTTP Basic Auth middleware and /health bypass."""

from __future__ import annotations

import base64
from pathlib import Path

import httpx
import pytest

from dashboard.app import app


def _basic_header(user: str, password: str) -> dict[str, str]:
    token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
    return {"Authorization": f"Basic {token}"}


async def test_health_bypasses_basic_auth_and_protects_other_routes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("DASHBOARD_PASSWORD", "s3cr3t-desk-pass")
    monkeypatch.setenv("DASHBOARD_DB_PATH", str(tmp_path / "missing.db"))

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # /health must ALWAYS return 200 OK without credentials
        r_health = await client.get("/health")
        assert r_health.status_code == 200
        body = r_health.json()
        assert body["status"] == "ok"
        assert "market_open" in body

        # / and /api/state must return 401 without auth
        r_root = await client.get("/")
        assert r_root.status_code == 401
        assert "Basic" in r_root.headers.get("www-authenticate", "")

        r_state = await client.get("/api/state")
        assert r_state.status_code == 401

        # Wrong password -> 401
        r_bad = await client.get("/api/state", headers=_basic_header("admin", "wrong"))
        assert r_bad.status_code == 401

        # Valid password -> 200
        r_ok = await client.get(
            "/api/state", headers=_basic_header("trader", "s3cr3t-desk-pass")
        )
        assert r_ok.status_code == 200
        data = r_ok.json()
        assert "news" in data
        assert "gemini_daily_cap" in data["bot_status"]


async def test_blank_dashboard_password_disables_auth(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("DASHBOARD_PASSWORD", "")
    monkeypatch.setenv("DASHBOARD_DB_PATH", str(tmp_path / "missing.db"))

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r_root = await client.get("/")
        assert r_root.status_code == 200
        r_state = await client.get("/api/state")
        assert r_state.status_code == 200
