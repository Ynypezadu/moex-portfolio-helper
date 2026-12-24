"""Сторож данных: пороги, «подозрительный» ответ, строка сайта, Telegram раз в сутки, запасной курс."""
from datetime import datetime, timedelta, timezone
import sqlite3

import pytest

import data_guard as dg
import db
import moex_client as mc


@pytest.fixture
def env(monkeypatch):
    store = {}
    def update_state(key, fn, default=None, db_path=None):
        value, changed = fn(store.get(key, default))
        if changed:
            store[key] = value
        return value
    monkeypatch.setattr(db, "get_state", lambda k, d=None: store.get(k, d))
    monkeypatch.setattr(db, "set_state", lambda k, v: store.__setitem__(k, v))
    monkeypatch.setattr(db, "update_state", update_state)
    dg.reset_memory()
    sent = []
    send = lambda t, **kw: sent.append((t, kw)) or True  # noqa: E731
    return store, sent, send


def test_fail_window_and_fail_since_survive_process_restart(env):
    store, _, _ = env
    dg.fail("iss", "сбой")
    dg.fail("iss", "сбой")
    dg.fail("iss", "сбой")
    started = store[dg.STATE_KEY]["iss"]["fail_since"]
    assert started

    dg.reset_memory()  # новый процесс: окно восстановится из agent_state
    dg.fail("iss", "сбой после рестарта")
    rec = store[dg.STATE_KEY]["iss"]
    assert rec["fail_since"] == started
    assert rec["win"] == [1, 1, 1, 1]


def test_legacy_failure_survives_suspect_without_saved_window(env):
    store, _, _ = env
    store[dg.STATE_KEY] = {"iss": {"fail_since": NOW.isoformat(), "suspects": {}}}
    dg.suspect("iss", "ответ выглядит подозрительно", key="board:TQCB")
    rec = store[dg.STATE_KEY]["iss"]
    assert rec["fail_since"] == NOW.isoformat()
    assert "board:TQCB" in rec["suspects"]


def test_update_state_updates_only_one_key_atomically(tmp_path):
    path = tmp_path / "state.db"
    db.set_state("data_guard", {"iss": {"fail_since": "start"}}, path)
    db.set_state("other", {"kept": True}, path)
    result = db.update_state(
        "data_guard",
        lambda state: ({**state, "iss": {**state["iss"], "why": "updated"}}, True),
        default={}, db_path=path,
    )
    assert result["iss"]["why"] == "updated"
    assert db.get_state("other", db_path=path) == {"kept": True}


@pytest.mark.parametrize("action", ["🔴 Продать", "🔴 Снизить риск"])
def test_sale_applied_migration_backfills_preexisting_accepted_sells(tmp_path, action):
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE sent_ideas (id INTEGER PRIMARY KEY, ticker_or_isin TEXT NOT NULL, action TEXT, "
                     "source_type TEXT NOT NULL, user_decision TEXT DEFAULT 'pending', created_at TEXT NOT NULL)")
        conn.execute("INSERT INTO sent_ideas VALUES (1, 'LEGACY', ?, 'portfolio_alert', 'accepted', '2026-11-01')", (action,))
    db.init_db(path)
    with db.get_conn(path) as conn:
        row = conn.execute("SELECT sale_applied FROM sent_ideas WHERE id=1").fetchone()
    assert row[0] == 1


NOW = datetime(2026, 11, 18, 12, tzinfo=timezone.utc)


def bad_for(store, src, hours, now=NOW):
    store[dg.STATE_KEY] = {src: {"ok": (now - timedelta(hours=hours + 1)).isoformat(),
                                 "fail_since": (now - timedelta(hours=hours)).isoformat(), "why": "нет ответа"}}


def test_ok_clears_bad(env):
    store, _, _ = env
    for _ in range(3):
        dg.fail("iss", "x")
    assert store[dg.STATE_KEY]["iss"]["fail_since"]
    for _ in range(8):
        dg.ok("iss")
    assert store[dg.STATE_KEY]["iss"]["fail_since"] is None


def test_unknown_source_ignored(env):
    store, _, _ = env
    dg.fail("nope")
    assert dg.STATE_KEY not in store


def test_site_line_only_after_threshold(env):
    store, _, _ = env
    bad_for(store, "corpbonds", 71)
    assert dg.site_line(NOW) is None
    bad_for(store, "corpbonds", 73)
    assert "Рейтинги" in dg.site_line(NOW) and "3 дн." in dg.site_line(NOW)
    store[dg.STATE_KEY] = {}
    assert dg.site_line(NOW) is None


def test_quiet_without_failures_is_not_stale(env):
    store, _, _ = env
    store[dg.STATE_KEY] = {"iss": {"ok": (NOW - timedelta(days=5)).isoformat(), "fail_since": None}}
    assert dg.site_line(NOW) is None


def test_check_size(env):
    store, _, _ = env
    assert dg.check_size("board:TQCB", 0) is False          # пусто с первого раза
    assert dg.check_size("board:TQCB", 600) is True
    dg.reset_memory()
    assert dg.check_size("board:TQCB", 100) is False        # резко меньше обычного
    assert store[dg.STATE_SIZES]["board:TQCB"] == 600       # обычный размер не испорчен
    assert "подозрительный" in store[dg.STATE_KEY]["iss"]["why"] and "board:TQCB" in store[dg.STATE_KEY]["iss"]["suspects"]
    assert dg.check_size("board:TQCB", 580) is True


def test_telegram_after_day_once_then_repeat_and_recovery(env):
    store, sent, send = env
    bad_for(store, "iss", 23)
    dg.notify(send, NOW)
    assert sent == []                                        # меньше суток — тишина
    bad_for(store, "iss", 25)
    dg.notify(send, NOW)
    dg.notify(send, NOW + timedelta(hours=1))
    assert len(sent) == 1 and sent[0][1] == {} and "Биржа" in sent[0][0]
    bad_for(store, "iss", 50)
    dg.notify(send, NOW + timedelta(hours=25))
    assert len(sent) == 2                                    # повтор — через сутки
    store[dg.STATE_KEY]["iss"]["fail_since"] = None
    dg.notify(send, NOW + timedelta(hours=26))
    assert len(sent) == 3 and sent[2][0].startswith("✅")
    dg.notify(send, NOW + timedelta(hours=27))
    assert len(sent) == 3


def test_failed_send_is_retried(env):
    store, sent, _ = env
    bad_for(store, "iss", 30)
    dg.notify(lambda t, **kw: False, NOW)
    assert dg.STATE_ALERT not in store
    dg.notify(lambda t, **kw: sent.append(t) or True, NOW)
    assert len(sent) == 1


def test_fx_stale_fallback(monkeypatch):
    monkeypatch.setattr(mc, "get_currency_rate", lambda c: None)
    mc._FX_CACHE.clear()
    mc._FX_FAIL.clear()
    mc._FX_CACHE["USD"] = (90.0, mc.time.time() - 2 * 24 * 3600)   # старше TTL, но моложе трёх суток
    assert mc.fx_rate("USD") == 90.0
    mc._FX_CACHE["USD"] = (90.0, mc.time.time() - 4 * 24 * 3600)
    mc._FX_FAIL.clear()
    assert mc.fx_rate("USD") is None
    mc._FX_CACHE.clear()
    mc._FX_FAIL.clear()


def test_fetch_board_suspicious_raises(env, monkeypatch):
    def data(n):
        return {"securities": {"columns": ["SECID"], "data": [[f"X{i}"] for i in range(n)]}}
    monkeypatch.setattr(mc, "_get_json", lambda *a, **k: data(400))
    assert len(mc.fetch_board("TQCB")) == 400
    dg.reset_memory()
    monkeypatch.setattr(mc, "_get_json", lambda *a, **k: data(0))
    with pytest.raises(mc.MoexError):
        mc.fetch_board("TQCB")


# ---------- правки после независимого аудита ----------

def test_ok_right_after_fail_clears_immediately(env):
    """Переход «сбой → ок» пишется сразу, без троттлинга (раньше ок через 10 с терялся, и сбой «залипал»)."""
    store, _, _ = env
    for _ in range(3):
        dg.fail("iss", "x")
    assert store[dg.STATE_KEY]["iss"]["fail_since"]
    for _ in range(7):
        dg.ok("iss")   # доля плохих упала ниже половины — сбой снят сразу
    assert store[dg.STATE_KEY]["iss"]["fail_since"] is None


def test_single_failure_is_not_a_source_failure(env):
    store, _, _ = env
    dg.fail("iss", "обрыв")
    dg.fail("corpbonds", "обрыв")
    assert not store[dg.STATE_KEY].get("iss", {}).get("fail_since") and not store[dg.STATE_KEY]["corpbonds"].get("fail_since")
    dg.fail("iss", "обрыв")
    assert not store[dg.STATE_KEY]["iss"].get("fail_since")          # 2 из 2, но меньше min_calls=3
    dg.fail("iss", "обрыв")
    assert store[dg.STATE_KEY]["iss"]["fail_since"]


def test_cbr_single_confirmed_failure_counts(env):
    store, _, _ = env
    dg.fail("cbr", "ставка: нет ответа")        # вызывающий код уже повторил попытку
    assert store[dg.STATE_KEY]["cbr"]["fail_since"]


def test_one_suspect_key_not_erased_by_other_success(env):
    """Удача другого типа (ok без ключа) не стирает подозрение по доске."""
    store, _, _ = env
    dg.check_size("board:TQCB", 600)
    dg.check_size("board:TQCB", 50)
    for _ in range(5):
        dg.ok("iss")
    assert "board:TQCB" in store[dg.STATE_KEY]["iss"]["suspects"]
    assert dg._bad_since(store[dg.STATE_KEY]["iss"], dg.SOURCES["iss"], dg._now())
    dg.check_size("board:TQCB", 590)             # снимает именно своё подозрение
    assert store[dg.STATE_KEY]["iss"]["suspects"] == {}


def test_dohod_one_bad_page_does_not_hold_source(env):
    store, _, _ = env
    dg.suspect("dohod", "ABCD: нет таблицы", key="page:ABCD")
    dg.suspect("dohod", "EFGH: нет таблицы", key="page:EFGH")
    assert dg._bad_since(store[dg.STATE_KEY]["dohod"], dg.SOURCES["dohod"], dg._now()) is None
    dg.suspect("dohod", "IJKL: нет таблицы", key="page:IJKL")    # сайт сменил вёрстку — таблицы нет у многих
    assert dg._bad_since(store[dg.STATE_KEY]["dohod"], dg.SOURCES["dohod"], dg._now())
    dg.ok("dohod", key="page:ABCD")
    assert dg._bad_since(store[dg.STATE_KEY]["dohod"], dg.SOURCES["dohod"], dg._now()) is None


def test_old_suspect_expires(env):
    store, _, _ = env
    old = (dg._now() - timedelta(hours=dg.SUSPECT_TTL_H + 1)).isoformat()
    rec = {"suspects": {"board:TQCB": {"at": old, "why": "x"}}}
    assert dg._bad_since(rec, dg.SOURCES["iss"], dg._now()) is None


def test_low_size_accepted_after_three_days(env):
    store, _, _ = env
    assert dg.check_size("board:TQOB", 100)
    assert not dg.check_size("board:TQOB", 30)
    store[dg.STATE_LOW]["board:TQOB"] = (dg._now() - timedelta(days=dg.LOW_ACCEPT_DAYS, hours=1)).isoformat()
    assert dg.check_size("board:TQOB", 30)       # держится 3 дня подряд — новая норма
    assert store[dg.STATE_SIZES]["board:TQOB"] == 30 and "board:TQOB" not in store[dg.STATE_LOW]
    assert not dg.check_size("board:TQOB", 0)    # пусто — по-прежнему подозрительно


class _Resp:
    def __init__(self, code, body=None):
        self.status_code, self._b, self.text = code, body, ""

    def raise_for_status(self):
        if self.status_code >= 400:
            import httpx
            raise httpx.HTTPStatusError("x", request=httpx.Request("GET", "http://x"), response=httpx.Response(self.status_code))

    def json(self):
        return self._b


def test_iss_4xx_is_not_failure_but_5xx_is(env, monkeypatch):
    store, _, _ = env
    import httpx
    monkeypatch.setattr(mc.time, "sleep", lambda s: None)
    for _ in range(6):
        monkeypatch.setattr(mc._HTTP_CLIENT, "get", lambda *a, **k: _Resp(404))
        with pytest.raises(httpx.HTTPStatusError):
            mc._get_json("http://x/y.json")
    assert not store[dg.STATE_KEY]["iss"].get("fail_since")
    monkeypatch.setattr(mc._HTTP_CLIENT, "get", lambda *a, **k: _Resp(503))
    for _ in range(6):
        with pytest.raises(Exception):
            mc._get_json("http://x/y.json", retries=1)
    assert store[dg.STATE_KEY]["iss"]["fail_since"]


def test_cbr_retry_confirms_failure(env, monkeypatch):
    store, _, _ = env
    monkeypatch.setattr(mc.time, "sleep", lambda s: None)
    n = []

    def flaky(*a, **k):
        n.append(1)
        if len(n) == 1:
            import httpx
            raise httpx.ConnectError("x")
        return _Resp(200)
    monkeypatch.setattr(mc._HTTP_CLIENT, "post", flaky)
    r = mc.get_key_rate()
    assert len(n) == 2 and r is None   # повтор прошёл, но в пустом ответе нет ставки
    assert not store[dg.STATE_KEY]["cbr"].get("fail_since")
    monkeypatch.setattr(mc._HTTP_CLIENT, "post", lambda *a, **k: (_ for _ in ()).throw(__import__("httpx").ConnectError("x")))
    mc.get_key_rate()
    assert store[dg.STATE_KEY]["cbr"]["fail_since"]


def test_ratings_iss_failure_not_blamed_on_corpbonds(env, monkeypatch):
    store, _, _ = env
    import ratings
    monkeypatch.setattr(ratings.time, "sleep", lambda s: None)
    monkeypatch.setattr(ratings.db, "get_ratings", lambda: {})
    monkeypatch.setattr(ratings.db, "get_portfolio", lambda: [{"isin": f"RU000A{i}", "sec_type": "bond", "name": "Эмитент"} for i in range(5)])
    monkeypatch.setattr(ratings, "get_bond_turnover", lambda isin: (_ for _ in ()).throw(mc.MoexError("ISS лежит")))
    monkeypatch.setattr(ratings, "alert_pending", lambda *a, **k: 0)
    ratings.refresh()
    assert "corpbonds" not in store.get(dg.STATE_KEY, {}) or not store[dg.STATE_KEY]["corpbonds"].get("fail_since")


def test_stale_fx_note(monkeypatch):
    mc._FX_CACHE.clear()
    assert mc.stale_fx_note("USD") is None
    mc._FX_CACHE["USD"] = (90.0, mc.time.time() - 3600)
    assert mc.stale_fx_note("USD") is None                       # свежий — без пометки
    mc._FX_CACHE["USD"] = (90.0, mc.time.time() - 2 * 86400)
    assert mc.stale_fx_note("USD").startswith("курс от ")
    mc._FX_CACHE.clear()


# --- остановка торгов ---
from zoneinfo import ZoneInfo  # noqa: E402

import calendar_utils as cu  # noqa: E402

MSK = ZoneInfo("Europe/Moscow")
TUE = datetime(2026, 11, 17, 12, 0, tzinfo=MSK)    # вторник, торговый день
SAT = datetime(2026, 11, 14, 12, 0, tzinfo=MSK)


def _rows(n, trades, status="T"):
    return [{"NUMTRADES": trades, "TRADINGSTATUS": status} for _ in range(n)]


def _fetch(shares, bonds):
    def f(market, board):
        v = shares if board == "TQBR" else bonds
        if isinstance(v, Exception):
            raise v
        return v
    return f


def _run(env, now, fetch, times=1):
    store, sent, send = env
    for i in range(times):
        dg.check_market_halt(send, now + timedelta(hours=i) if i else now, fetch)
    return sent


def test_halt_trading_is_on_silent(env):
    assert _run(env, TUE, _fetch(_rows(100, 500), _rows(30, 20)), 3) == []


def test_halt_iss_down_silent(env):
    assert _run(env, TUE, _fetch(RuntimeError("x"), RuntimeError("x")), 3) == []
    assert _run(env, TUE, _fetch([], []), 3) == []                       # пустой ответ
    assert _run(env, TUE, _fetch(_rows(100, 0, "N"), _rows(3, 0, "N")), 3) == []   # доска неполная
    assert _run(env, TUE, _fetch(_rows(100, None, "N"), _rows(30, None, "N")), 3) == []   # сделок не знаем


def test_halt_two_checks_one_message(env):
    store, sent, send = env
    f = _fetch(_rows(100, 0, "N"), _rows(30, 0, "N"))
    dg.check_market_halt(send, TUE, f)
    assert sent == []                                        # одной проверки мало
    dg.check_market_halt(send, TUE + timedelta(hours=1), f)
    dg.check_market_halt(send, TUE + timedelta(hours=2), f)
    assert len(sent) == 1 and "Торги на бирже остановлены" in sent[0][0]


def test_halt_flap_resets_counter(env):
    store, sent, send = env
    halt = _fetch(_rows(100, 0, "N"), _rows(30, 0, "N"))
    dg.check_market_halt(send, TUE, halt)
    dg.check_market_halt(send, TUE + timedelta(hours=1), _fetch(RuntimeError("x"), RuntimeError("x")))
    dg.check_market_halt(send, TUE + timedelta(hours=2), halt)
    assert sent == []


def test_halt_weekend_and_early_morning_silent(env):
    f = _fetch(_rows(100, 0, "N"), _rows(30, 0, "N"))
    assert _run(env, SAT, f, 3) == []
    assert _run(env, TUE.replace(hour=9, minute=0), f, 2) == []
    assert cu.is_trading_day(TUE.date()) and not cu.is_trading_day(SAT.date())
