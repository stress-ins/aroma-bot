"""Tests for analytics.wordstat Yandex Cloud Search API v2 auth and dotenv fallback."""
from __future__ import annotations

from pathlib import Path

from analytics import wordstat as ws


def test_cloud_auth_reads_from_dotenv_fallback(tmp_path: Path, monkeypatch):
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        "YANDEX_CLOUD_FOLDER_ID=folder123\nYANDEX_CLOUD_API_KEY=secret456\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("YANDEX_CLOUD_FOLDER_ID", raising=False)
    monkeypatch.delenv("YANDEX_CLOUD_API_KEY", raising=False)
    monkeypatch.delenv("YANDEX_CLOUD_IAM_TOKEN", raising=False)
    monkeypatch.setattr(ws, "_DOTENV_PATH", dotenv)
    monkeypatch.setattr(ws, "_dotenv_cache", {})

    auth = ws._cloud_auth()
    assert auth is not None
    headers, folder_id = auth
    assert folder_id == "folder123"
    assert headers["Authorization"] == "Api-Key secret456"
