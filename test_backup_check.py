"""Проверка восстановления копии: целая, битая, неполная, без копий; временная папка удаляется."""
import sqlite3
from datetime import date, timedelta

import pytest

import backup_check as bc
import db


def stamp(days_ago=0):
    return f"agent-{date.today() - timedelta(days=days_ago):%Y%m%d}.db"


def make_db(path, portfolio=5, ideas=5, ratings=5, state=1):
    c = sqlite3.connect(path)
    for t in bc.KEY_TABLES:
        c.execute(f"CREATE TABLE {t} (id INTEGER PRIMARY KEY, v TEXT)")
    for t, n in (("portfolio", portfolio), ("sent_ideas", ideas), ("bond_ratings", ratings), ("agent_state", state),
                 ("user_trades", 1), ("daily_bars", 1), ("task_log", 1)):
        c.executemany(f"INSERT INTO {t} (v) VALUES (?)", [("x",)] * n)
    c.commit()
    c.close()


@pytest.fixture
def env(monkeypatch, tmp_path):
    for key in ("YADISK_USER", "YADISK_APP_PASSWORD", "BACKUP_ENC_KEY"):
        monkeypatch.delenv(key, raising=False)
    store = {}
    monkeypatch.setattr(db, "get_state", lambda k, d=None: store.get(k, d))
    monkeypatch.setattr(db, "set_state", lambda k, v: store.__setitem__(k, v))
    logged = []
    monkeypatch.setattr(db, "log_task", lambda *a, **k: logged.append(a))
    sent = []
    send = lambda t, **kw: sent.append((t, kw)) or True  # noqa: E731
    bdir = tmp_path / "backups"
    bdir.mkdir()
    return tmp_path, bdir, store, logged, sent, send


def test_good_copy_is_silent(env):
    tmp, bdir, store, logged, sent, send = env
    make_db(bdir / stamp(1))
    make_db(tmp / "live.db", ideas=6)
    res = bc.run(bdir, tmp / "live.db", send)
    assert res["ok"] and sent == [] and store["restore_check"]["ok"] and logged == []
    assert not list(tmp.glob("restore-check-*")) and not list(bdir.glob("restore-check-*"))


def test_empty_trades_and_task_log_are_valid_if_live_tables_are_empty(env):
    tmp, bdir, *_ = env
    copy = bdir / stamp()
    live = tmp / "live.db"
    for path in (copy, live):
        make_db(path)
        with sqlite3.connect(path) as conn:
            conn.execute("DELETE FROM task_log")
            conn.execute("DELETE FROM user_trades")
    assert bc.verify(copy, live)["ok"]
    with sqlite3.connect(live) as conn:
        conn.execute("INSERT INTO user_trades (v) VALUES ('row')")
    assert bc.verify(copy, live)["problems"] == ["user_trades пуста"]


def test_latest_copy_is_used(env):
    tmp, bdir, store, logged, sent, send = env
    make_db(bdir / stamp(2))
    make_db(bdir / stamp(1))
    assert bc.run(bdir, tmp / "none.db", send)["file"] == stamp(1)


def test_incomplete_copy_alerts(env):
    tmp, bdir, store, logged, sent, send = env
    make_db(bdir / "agent-1.db", portfolio=50)
    make_db(tmp / "live.db", portfolio=100)
    res = bc.run(bdir, tmp / "live.db", send)
    assert not res["ok"] and "portfolio" in res["problems"][0]
    assert len(sent) == 1 and sent[0][1] == {} and logged == []


def test_small_table_slack(env):
    tmp, bdir, *_ = env
    make_db(bdir / "agent-1.db", portfolio=4)
    make_db(tmp / "live.db", portfolio=5)
    assert bc.verify(bdir / "agent-1.db", tmp / "live.db")["ok"]


def test_missing_table_alerts(env):
    tmp, bdir, store, logged, sent, send = env
    c = sqlite3.connect(bdir / "agent-1.db")
    c.execute("CREATE TABLE portfolio (id INTEGER)")
    c.commit()
    c.close()
    res = bc.run(bdir, tmp / "none.db", send)
    assert not res["ok"] and any("нет таблицы sent_ideas" in p for p in res["problems"]) and len(sent) == 1


def test_corrupt_copy_alerts(env):
    tmp, bdir, store, logged, sent, send = env
    (bdir / "agent-1.db").write_bytes(b"not a database at all" * 500)
    res = bc.run(bdir, tmp / "none.db", send)
    assert not res["ok"] and len(sent) == 1


def test_no_copies_alerts(env):
    tmp, bdir, store, logged, sent, send = env
    assert not bc.run(bdir, tmp / "none.db", send)["ok"] and len(sent) == 1


def test_old_copy_is_a_problem_even_if_intact(env):
    """Сломанная ночная копия не прячется за старой целой: возраст последней копии > 2 суток — проблема."""
    tmp, bdir, store, logged, sent, send = env
    make_db(bdir / stamp(5))
    res = bc.run(bdir, tmp / "none.db", send)
    assert not res["ok"] and "последняя копия от" in res["problems"][0] and len(sent) == 1


def test_growing_tables_only_need_rows(env):
    """Бэктест 1-го числа дописывает daily_bars, чистка task_log убавляет: «в копии меньше» не тревога."""
    tmp, bdir, *_ = env
    c = sqlite3.connect(bdir / stamp(0))
    for t in bc.KEY_TABLES:
        c.execute(f"CREATE TABLE {t} (id INTEGER PRIMARY KEY, v TEXT)")
        c.executemany(f"INSERT INTO {t} (v) VALUES (?)", [("x",)] * 3)
    c.commit()
    c.close()
    make_db(tmp / "live.db", ideas=500)
    live = sqlite3.connect(tmp / "live.db")
    live.execute("DELETE FROM daily_bars")
    live.executemany("INSERT INTO daily_bars (v) VALUES (?)", [("x",)] * 1000)
    live.commit()
    live.close()
    assert bc.verify(bdir / stamp(0), tmp / "live.db")["ok"]
    c = sqlite3.connect(bdir / stamp(0))
    c.execute("DELETE FROM daily_bars")
    c.commit()
    c.close()
    res = bc.verify(bdir / stamp(0), tmp / "live.db")
    assert not res["ok"] and "daily_bars пуста" in res["problems"]


def test_not_enough_space_skips_without_telegram(env, monkeypatch):
    tmp, bdir, store, logged, sent, send = env
    make_db(bdir / stamp(0))
    Usage = type("U", (), {"free": 10})
    monkeypatch.setattr(bc.shutil, "disk_usage", lambda p: Usage())
    res = bc.run(bdir, tmp / "none.db", send)
    assert not res["ok"] and res["skipped"] and sent == []


def test_temp_copy_is_next_to_backups_and_removed(env, monkeypatch):
    tmp, bdir, *_ = env
    make_db(bdir / stamp(0))
    seen = []
    real = bc.tempfile.mkdtemp
    monkeypatch.setattr(bc.tempfile, "mkdtemp", lambda **kw: seen.append(kw["dir"]) or real(**kw))
    assert bc.verify(bdir / stamp(0), None)["ok"] and seen == [bdir]
    assert not list(bdir.glob("restore-check-*"))


def test_path_with_special_chars(env):
    """Путь с пробелом и «?» не ломает открытие на чтение (URI собирается через as_uri)."""
    tmp, *_ = env
    d = tmp / "my back ups?"
    d.mkdir()
    make_db(d / stamp(0))
    assert bc.verify(d / stamp(0), None)["ok"]


def test_job_failure_raises_so_wrapper_does_not_mark_success(env, monkeypatch):
    """app._restore_check_job при плохой копии бросает исключение: _logged запишет сбой, а не task_ok."""
    import app
    tmp, bdir, *_ = env
    monkeypatch.setattr(app, "BACKUP_DIR", bdir)
    monkeypatch.setattr(bc, "send_telegram_text", lambda *a, **k: True, raising=False)
    import tg_notifier
    monkeypatch.setattr(tg_notifier, "send_telegram_text", lambda *a, **k: True)
    with pytest.raises(RuntimeError):
        app._restore_check_job()                     # копий нет
    make_db(bdir / stamp(0))
    monkeypatch.setattr(db, "DB_PATH", tmp / "none.db", raising=False)
    app._restore_check_job()                         # хорошая копия — без исключения


def test_job_scheduled_before_pit_maintenance():
    import app
    jobs = {j.id: j for j in app.scheduler.get_jobs()}
    assert "monthly_backtest" not in jobs
    assert "news_forms" not in jobs
    fields = lambda j: {f.name: str(f) for f in j.trigger.fields}  # noqa: E731
    r, p = fields(jobs["restore_check"]), fields(jobs["pit_maintenance"])
    assert r["day"] == "1" and int(r["hour"]) * 60 + int(r["minute"]) < int(p["hour"]) * 60 + int(p["minute"])
    assert int(r["hour"]) * 60 + int(r["minute"]) > 3 * 60 + 30   # после ночной копии


def test_critical_tables_have_no_three_row_slack(env):
    tmp, bdir, *_ = env
    copy, live = bdir / stamp(0), tmp / "live.db"
    make_db(copy)
    make_db(live)
    with sqlite3.connect(copy) as conn:
        conn.executemany("INSERT INTO user_trades (v) VALUES (?)", [("x",)] * 7)
        conn.executemany("INSERT INTO iis_contributions (v) VALUES (?)", [("x",)] * 2)
        conn.executemany("INSERT INTO report_imports (v) VALUES (?)", [("x",)] * 4)
    with sqlite3.connect(live) as conn:
        conn.executemany("INSERT INTO user_trades (v) VALUES (?)", [("x",)] * 10)
        conn.executemany("INSERT INTO iis_contributions (v) VALUES (?)", [("x",)] * 5)
        conn.executemany("INSERT INTO report_imports (v) VALUES (?)", [("x",)] * 5)
    problems = bc.verify(copy, live)["problems"]
    assert any(p.startswith("user_trades:") for p in problems)
    assert any(p.startswith("iis_contributions:") for p in problems)
    assert any(p.startswith("report_imports:") for p in problems)


def test_decision_log_is_exact_and_other_pit_tables_keep_slack(tmp_path):
    day = date.today()
    copy = tmp_path / f"agent_pit-{day:%Y%m%d}.db"
    live = tmp_path / "agent_pit.db"

    def build(path, decisions, quotes):
        conn = sqlite3.connect(path)
        for table in bc.PIT_KEY_TABLES:
            conn.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, v TEXT)")
        conn.executemany("INSERT INTO decision_log (v) VALUES (?)", [("x",)] * decisions)
        conn.executemany("INSERT INTO snap_quotes (v) VALUES (?)", [("x",)] * quotes)
        for table in bc.PIT_KEY_TABLES:
            if table not in ("decision_log", "snap_quotes"):
                conn.execute(f"INSERT INTO {table} (v) VALUES ('x')")
        conn.commit()
        conn.close()

    build(copy, 5, 97)
    build(live, 8, 100)
    res = bc.verify_pit_file(copy, today=day, expected_day=day, live_pit=live)
    assert any("decision_log" in p for p in res["problems"])
    assert not any("snap_quotes" in p for p in res["problems"])


def test_cloud_sqlite_garbage_is_corruption_and_network_stays_quiet(env, monkeypatch, tmp_path):
    import httpx
    import cloud_backup

    _, bdir, _, _, sent, send = env
    garbage = tmp_path / "agent-20261222.db"
    garbage.write_bytes(b"not a database at all" * 100)
    direct = bc.verify(garbage, None)
    assert direct["ok"] is False and direct["problems"]

    monkeypatch.setattr(cloud_backup, "enabled", lambda: True)

    def fake_download(dest, **kw):
        target = dest / garbage.name
        target.write_bytes(garbage.read_bytes())
        return target

    monkeypatch.setattr(cloud_backup, "download_latest", fake_download)
    cloud = bc.verify_cloud(bdir, None)
    assert cloud["ok"] is False and cloud["problems"]
    assert "note" not in cloud

    def boom(*args, **kwargs):
        raise httpx.ConnectError("temporary")

    monkeypatch.setattr(cloud_backup, "download_latest", boom)
    missed = bc.verify_cloud(bdir, None)
    assert missed["ok"] is None and "недоступно" in missed["note"]

    monkeypatch.setattr(bc, "verify_cloud", lambda *a, **k: (_ for _ in ()).throw(OSError("disk blip")))
    make_db(bdir / stamp(0))
    month = bc.run(bdir, tmp_path / "none.db", send)
    assert month["ok"] is True
    assert month["cloud"]["ok"] is None
    assert sent == []


def _make_news_raw(path):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE news_raw (id INTEGER PRIMARY KEY, source TEXT, title TEXT, link TEXT)")
    conn.execute("INSERT INTO news_raw (source, title, link) VALUES ('rss', 'заголовок', 'http://example.test')")
    conn.commit()
    conn.close()


def test_corrupt_news_raw_backup_is_reported(env):
    tmp, bdir, store, logged, sent, send = env
    make_db(bdir / stamp(0))
    day = date.today()
    (bdir / f"agent_news_raw-{day:%Y%m%d}.db").write_bytes(b"not a database at all" * 100)
    res = bc.run(bdir, tmp / "live.db", send)
    assert res["ok"] is False
    assert any("сырых новостей" in problem for problem in res["problems"])
    assert res["news_raw"]["ok"] is False
    assert sent


def test_valid_news_raw_backup_is_quiet(env):
    tmp, bdir, store, logged, sent, send = env
    make_db(bdir / stamp(0))
    make_db(tmp / "live.db")
    day = date.today()
    _make_news_raw(bdir / f"agent_news_raw-{day:%Y%m%d}.db")
    res = bc.run(bdir, tmp / "live.db", send)
    assert res["ok"] is True and sent == []
    assert res["news_raw"]["ok"] is True
    assert res["news_raw"]["file"] == f"agent_news_raw-{day:%Y%m%d}.db"
    assert not any("сырых новостей" in problem for problem in res["problems"])


def test_recorded_absent_news_raw_stays_failed(env):
    tmp, bdir, store, _, _, send = env
    make_db(bdir / stamp(0))
    make_db(tmp / "live.db")
    store["restore_check"] = {"news_raw": {"ok": False, "file": None}}
    assert list(bdir.glob("agent_news_raw-*.db")) == []
    res = bc.run(bdir, tmp / "live.db", send)
    assert res["ok"] is False
    assert res["news_raw"] == {"ok": False, "file": None}
    assert any("исчезли копии сырых новостей" in problem for problem in res["problems"])
