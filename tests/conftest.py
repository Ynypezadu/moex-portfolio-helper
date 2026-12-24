import sys
from pathlib import Path

_SRC = str(Path(__file__).resolve().parent.parent / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

"""Тесты не шлют сообщений: без ключей Telegram считается «режимом проверки» (AUTEMN_TG_DRY), а не успехом."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

collect_ignore = ["Autemn-research", "Autemn-backups", "scripts/research"]

os.environ["AUTEMN_TG_DRY"] = "1"
os.environ["AUTEMN_OFFLINE"] = "1"  # кривая индекса в шапке не скачивается в фоне (index_curve.py)
os.environ["BYBIT_BALANCE_ENABLED"] = "0"

# load_dotenv сохраняет явно заданные значения; сетевые тесты используют отдельные заглушки ключей.
for key in (
    "DEEPSEEK_API_KEY", "PERPLEXITY_API_KEY", "ROUTERAI_API_KEY", "KIMI_API_KEY",
    "GLM_API_KEY", "GLM_BALANCE_API_KEY", "ROUTERAI_MCP_TOKEN",
    "TG_BOT_TOKEN", "TG_CHAT_ID",
    "YADISK_USER", "YADISK_APP_PASSWORD", "BACKUP_ENC_KEY",
    "BYBIT_API_KEY", "BYBIT_SECRET",
    "LLM_BALANCES_ENABLED", "LLM_MONTHLY_ALERT_RUB",
):
    os.environ[key] = ""

# Проверки маршрута используют профиль по умолчанию, независимо от локальной конфигурации.
os.environ["PERPLEXITY_SEARCH_EFFORT"] = ""


_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


@pytest.fixture(scope="session", autouse=True)
def isolated_test_database():
    """Страховочная временная БД на сессию: даже модульные фикстуры не касаются рабочей базы."""
    import db

    with TemporaryDirectory(prefix=".pytest-db-", dir=Path(__file__).parent) as directory:
        with pytest.MonkeyPatch.context() as patch:
            path = Path(directory) / "agent.db"
            patch.setattr(db, "DB_PATH", path)
            patch.setenv("AUTEMN_MUSIC_DIR", str(Path(directory) / "music"))
            db.init_db(path)
            yield


@pytest.fixture(autouse=True)
def isolated_per_test_database(monkeypatch):
    """Каждый тест получает отдельную SQLite-базу и папку музыки, без протечки состояния между тестами."""
    import db

    temp = TemporaryDirectory(dir=Path(db.DB_PATH).parent)
    directory = Path(temp.name)
    path = directory / "agent.db"
    monkeypatch.setattr(db, "DB_PATH", path)
    monkeypatch.setenv("AUTEMN_MUSIC_DIR", str(directory / "music"))
    db._invalidate_caches()
    db.init_db(path)
    try:
        yield path
    finally:
        db._INITIALIZED_PATHS.discard(path)
        temp.cleanup()
        db._invalidate_caches()


@pytest.fixture(autouse=True)
def block_external_network(monkeypatch):
    """Запрещает реальные внешние HTTP-запросы в тестах; loopback, TestClient и MockTransport работают."""
    import urllib.request
    from urllib.parse import urlparse

    import httpx

    real_sync = httpx.HTTPTransport.handle_request
    real_async = httpx.AsyncHTTPTransport.handle_async_request
    real_urlopen = urllib.request.OpenerDirector.open

    def _guard_sync(self, request):
        if (request.url.host or "").lower() not in _LOOPBACK_HOSTS:
            raise RuntimeError(f"Внешний сетевой запрос в тестах запрещён: {request.url.host}")
        return real_sync(self, request)

    async def _guard_async(self, request):
        if (request.url.host or "").lower() not in _LOOPBACK_HOSTS:
            raise RuntimeError(f"Внешний сетевой запрос в тестах запрещён: {request.url.host}")
        return await real_async(self, request)

    def _guard_urlopen(self, fullurl, *args, **kwargs):
        url = fullurl.full_url if isinstance(fullurl, urllib.request.Request) else str(fullurl)
        parsed = urlparse(url)
        if parsed.scheme in ("http", "https", "ftp") and (parsed.hostname or "").lower() not in _LOOPBACK_HOSTS:
            raise RuntimeError(f"Внешний сетевой запрос в тестах запрещён: {parsed.hostname}")
        return real_urlopen(self, fullurl, *args, **kwargs)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _guard_sync)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _guard_async)
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", _guard_urlopen)
