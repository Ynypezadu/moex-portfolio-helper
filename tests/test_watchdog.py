"""Сторож: проверка диска и сообщение только при смене состояния (без сети и Telegram)."""
from collections import namedtuple

import pytest

import data_guard
import db
import watchdog

Usage = namedtuple("Usage", "total used free")
GB = 1024 ** 3


def usage(pct):
    return Usage(10 * GB, int(10 * GB * pct / 100), int(10 * GB * (100 - pct) / 100))


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    db.init_db()
    store = {}
    monkeypatch.setattr(db, "get_state", lambda k, d=None: store.get(k, d))
    monkeypatch.setattr(db, "set_state", lambda k, v: store.__setitem__(k, v))
    sent = []
    monkeypatch.setattr(watchdog, "send_telegram_text", lambda t, **kw: sent.append(t) or True)
    monkeypatch.setattr(watchdog.httpx, "get", lambda *a, **k: type("R", (), {"status_code": 200})())
    monkeypatch.setattr(watchdog.health, "status", lambda *a, **k: {"text": None})
    monkeypatch.setattr(data_guard, "check_market_halt", lambda *a, **k: None)
    monkeypatch.setattr(db, "get_last_portfolio_update", lambda: None)
    return monkeypatch, sent, store


def set_disk(mp, pct):
    mp.setattr(watchdog.shutil, "disk_usage", lambda p: usage(pct))


def test_below_threshold(env):
    mp, _, _ = env
    set_disk(mp, 60)
    assert watchdog.problem() is None


def test_above_threshold(env):
    mp, _, _ = env
    set_disk(mp, 91)
    text = watchdog.problem()
    assert text.startswith("диск сервера заполнен на 91%")
    assert "свободно 0,9 ГБ" in text


def test_site_problem_goes_first(env):
    mp, _, _ = env
    set_disk(mp, 95)
    mp.setattr(watchdog.health, "status", lambda *a, **k: {"text": "Сбой: x"})
    assert watchdog.problem() == "Сбой: x"


def test_one_message_while_percent_changes(env):
    mp, sent, store = env
    for pct in (88, 89, 91, 91, 92):
        set_disk(mp, pct)
        watchdog.main()
    assert len(sent) == 1 and "🚨" in sent[0]


def test_recovery_sends_one_ok(env):
    mp, sent, store = env
    set_disk(mp, 90)
    watchdog.main()
    set_disk(mp, 50)
    watchdog.main()
    watchdog.main()
    assert len(sent) == 2 and sent[1].startswith("✅")
    assert store["watchdog_alert"] is None


def test_hysteresis_between_80_and_85_after_alert(env):
    """Около 85% не должно быть ежедневных «🚨/✅» (аудит 18.11): «норма» только ниже 80%."""
    mp, sent, store = env
    for pct in (84, 80, 85):                       # ещё не тревожили: до 85% включительно молчим
        set_disk(mp, pct)
        watchdog.main()
    assert sent == []
    for pct in (86, 84, 81, 85, 86, 83):           # тревога один раз и держится, пока не ниже 80
        set_disk(mp, pct)
        watchdog.main()
    assert len(sent) == 1 and "🚨" in sent[0] and store["watchdog_alert"].startswith("диск сервера заполнен")
    set_disk(mp, 79)                               # ниже 80 — «норма»
    watchdog.main()
    assert len(sent) == 2 and sent[1].startswith("✅") and store["watchdog_alert"] is None
    set_disk(mp, 84)                               # после «нормы» снова молчим до 85%
    watchdog.main()
    assert len(sent) == 2
    set_disk(mp, 86)
    watchdog.main()
    assert len(sent) == 3 and "🚨" in sent[2]


def test_disk_problem_threshold_without_alert_unchanged(env):
    mp, _, _ = env
    set_disk(mp, 85)
    assert watchdog.disk_problem() is None
    set_disk(mp, 85.5)
    assert watchdog.disk_problem()
    set_disk(mp, 82)
    assert watchdog.disk_problem() is None and watchdog.disk_problem(alerted=True)
    set_disk(mp, 79.9)
    assert watchdog.disk_problem(alerted=True) is None


def test_problem_detects_401_with_failing_internal_health(env):
    mp, _, _ = env
    set_disk(mp, 40)
    mp.setattr(watchdog, "SITE_CHECK_PAUSE", 0)

    def fake_get(url, timeout=20):
        if url == watchdog.DASHBOARD_URL:
            return type("R", (), {"status_code": 401})()
        return type("R", (), {"status_code": 503, "json": staticmethod(lambda: {"ok": False})})()

    mp.setattr(watchdog.httpx, "get", fake_get)
    assert watchdog.problem() == "сайт отвечает, но главная страница падает"
