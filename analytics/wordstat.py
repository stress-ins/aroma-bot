from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import dotenv_values
import httpx

from analytics.base import BaseCollector, SourceResult, TrendItem
from config import settings

logger = logging.getLogger(__name__)

_executor = ThreadPoolExecutor(max_workers=1)

# Yandex Cloud Search API v2 (replaces decommissioned api.wordstat.yandex.net)
_CLOUD_BASE = "https://searchapi.api.cloud.yandex.net/v2/wordstat"
_LEGACY_BASE = "https://api.wordstat.yandex.net"
_TOKEN_URL = "https://oauth.yandex.ru/token"

_token_cache: dict = {"token": "", "expires_at": 0.0}

KEYWORDS = [
    "ароматерапия",
    "мастер класс по созданию духов",
    "гонг медитация",
    "поющие чаши медитация",
    "саундхилинг",
    "аромадиагностика",
    "парфюмерный бар",
]


_DOTENV_PATH = Path(__file__).resolve().parents[1] / ".env"
_dotenv_cache: dict[str, str | None] = {}


def _env(key: str) -> str:
    val = os.environ.get(key)
    if val:
        return val.strip()
    if not _dotenv_cache:
        _dotenv_cache.update(dotenv_values(_DOTENV_PATH) if _DOTENV_PATH.exists() else {})
        _dotenv_cache.setdefault("__loaded__", "1")
    return (_dotenv_cache.get(key) or "").strip()


def _cloud_auth() -> tuple[dict[str, str], str] | None:
    """Return (headers, folder_id) for Yandex Cloud Search API v2 if configured."""
    folder_id = _env("YANDEX_CLOUD_FOLDER_ID")
    api_key = _env("YANDEX_CLOUD_API_KEY")
    iam_token = _env("YANDEX_CLOUD_IAM_TOKEN")

    if folder_id and api_key:
        return ({"Authorization": f"Api-Key {api_key}", "Content-Type": "application/json"}, folder_id)
    if folder_id and iam_token:
        return ({"Authorization": f"Bearer {iam_token}", "Content-Type": "application/json"}, folder_id)

    # Optional local yc CLI fallback (dev machines with yc configured)
    yc_bin = os.environ.get("YC_BIN") or os.path.expanduser("~/yandex-cloud/bin/yc")
    if os.path.isfile(yc_bin) and os.access(yc_bin, os.X_OK):
        try:
            fid = folder_id or subprocess.check_output([yc_bin, "config", "get", "folder-id"], text=True, timeout=5).strip()
            tok = subprocess.check_output([yc_bin, "iam", "create-token"], text=True, timeout=8).strip()
            if fid and tok:
                return ({"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}, fid)
        except Exception as exc:
            logger.debug("Wordstat yc CLI auth unavailable: %s", exc)
    return None


def _get_token() -> str:
    if time.time() < _token_cache["expires_at"] - 60:
        return _token_cache["token"]
    r = httpx.post(_TOKEN_URL, data={
        "grant_type": "client_credentials",
        "client_id": settings.yandex_client_id,
        "client_secret": settings.yandex_client_secret,
    }, timeout=10)
    r.raise_for_status()
    data = r.json()
    _token_cache["token"] = data["access_token"]
    _token_cache["expires_at"] = time.time() + data["expires_in"]
    return _token_cache["token"]


def _fmt_count(n: int) -> str:
    return f"{n:,}".replace(",", "\u202f")  # narrow no-break space


def fetch_top_requests(phrase: str, *, num_phrases: int = 15, region: str = "225") -> dict:
    """Query topRequests via Yandex Cloud Search API v2 (returns totalCount + results)."""
    cloud = _cloud_auth()
    if not cloud:
        raise RuntimeError("YANDEX_CLOUD_FOLDER_ID и YANDEX_CLOUD_API_KEY/IAM_TOKEN не заданы")
    headers, folder_id = cloud
    resp = httpx.post(
        f"{_CLOUD_BASE}/topRequests",
        headers=headers,
        json={"phrase": phrase, "folderId": folder_id, "numPhrases": num_phrases, "regions": [str(region)]},
        timeout=15,
    )
    resp.raise_for_status()
    return resp.json()


def _fetch_wordstat_cloud(headers: dict[str, str], folder_id: str) -> list[TrendItem]:
    raw: list[tuple[int, TrendItem]] = []
    with httpx.Client(timeout=15) as client:
        for keyword in KEYWORDS:
            try:
                resp_top = client.post(
                    f"{_CLOUD_BASE}/topRequests",
                    headers=headers,
                    json={"phrase": keyword, "folderId": folder_id, "numPhrases": 1, "regions": ["225"]},
                )
                resp_top.raise_for_status()
                total = int(resp_top.json().get("totalCount", 0) or 0)
                time.sleep(0.15)
                raw.append((total, TrendItem(
                    title=keyword,
                    score=f"{_fmt_count(total)} показов/мес",
                    extra="РФ (Wordstat v2)",
                )))
            except Exception as exc:
                logger.warning("Wordstat Cloud v2 error for '%s': %s", keyword, exc)
    raw.sort(key=lambda x: x[0], reverse=True)
    return [item for _, item in raw]


def _fetch_wordstat() -> list[TrendItem]:
    cloud = _cloud_auth()
    if cloud:
        return _fetch_wordstat_cloud(*cloud)

    token = _get_token()
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    today = datetime.now(timezone.utc)
    to_date = (today.replace(day=1) - timedelta(days=1))
    from_date = (to_date.replace(day=1) - timedelta(days=62)).replace(day=1)

    raw: list[tuple[int, TrendItem]] = []

    with httpx.Client(timeout=15) as client:
        for keyword in KEYWORDS:
            try:
                resp_top = client.post(
                    f"{_LEGACY_BASE}/v1/topRequests",
                    headers=headers,
                    json={"phrase": keyword, "numPhrases": 1, "regions": [225]},
                )
                resp_top.raise_for_status()
                total: int = int(resp_top.json().get("totalCount", 0) or 0)
                time.sleep(0.15)

                resp_dyn = client.post(
                    f"{_LEGACY_BASE}/v1/dynamics",
                    headers=headers,
                    json={
                        "phrase": keyword,
                        "regions": [225],
                        "period": "monthly",
                        "fromDate": from_date.strftime("%Y-%m-%d"),
                        "toDate": to_date.strftime("%Y-%m-%d"),
                    },
                )
                resp_dyn.raise_for_status()
                dynamics = resp_dyn.json().get("dynamics", [])
                time.sleep(0.15)

                trend_str = ""
                if len(dynamics) >= 2:
                    prev = dynamics[-2]["count"]
                    last = dynamics[-1]["count"]
                    if prev > 0:
                        pct = round((last - prev) / prev * 100)
                        arrow = "▲" if pct >= 0 else "▼"
                        trend_str = f"{arrow}{abs(pct)}% vs прошлый мес."

                raw.append((total, TrendItem(
                    title=keyword,
                    score=f"{_fmt_count(total)} показов/мес",
                    extra=trend_str,
                )))
            except Exception as exc:
                logger.warning("Wordstat error for '%s': %s", keyword, exc)

    raw.sort(key=lambda x: x[0], reverse=True)
    return [item for _, item in raw]


class WordstatCollector(BaseCollector):
    source_name = "Яндекс Wordstat"
    source_key = "wordstat"
    icon = "📊"

    async def collect(self) -> SourceResult:
        if not _cloud_auth() and not settings.is_source_enabled("wordstat"):
            return SourceResult(
                source_name=self.source_name, source_key=self.source_key,
                icon=self.icon, error="YANDEX_CLOUD_FOLDER_ID/API_KEY или YANDEX_CLIENT_ID/SECRET не заданы",
            )
        try:
            loop = asyncio.get_running_loop()
            items = await loop.run_in_executor(_executor, _fetch_wordstat)
            return SourceResult(
                source_name=self.source_name, source_key=self.source_key,
                icon=self.icon, items=items,
                error="" if items else "Нет данных",
            )
        except Exception as exc:
            logger.warning("Wordstat collect error: %s", exc)
            return SourceResult(
                source_name=self.source_name, source_key=self.source_key,
                icon=self.icon, error=str(exc),
            )
