"""Настройки SQLite отдельной базы сырых новостей и раскрытий."""
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone

import httpx
import pytest

import db
import disclosure_feed as df
import tg_notifier


def test_save_raw_news_enables_wal(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "agent.db")

    assert db.save_raw_news([{
        "source": "Тест",
        "title": "Новость",
        "link": "https://example.com/1",
        "description": "Текст",
    }]) == 1

    with closing(sqlite3.connect(db.raw_news_path())) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_disclosure_retries_pending_alert_during_source_pause(tmp_path, monkeypatch):
    path = tmp_path / "raw.db"
    now = datetime.now(timezone.utc)
    with closing(df._conn(path)) as conn, conn:
        conn.execute(
            "INSERT INTO disclosures (msg_id, published, title, url, secid, tg_kind, first_seen_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (1, now.isoformat(), "Невыплата купона", "https://example.com/1",
             "TEST", "неисполнение обязательств", now.isoformat()),
        )
    monkeypatch.setattr(df, "_paused_until", now + timedelta(hours=1))
    monkeypatch.setattr(df.db, "get_portfolio", lambda: [])
    monkeypatch.setattr(df.db, "get_held_bonds", lambda: set())
    monkeypatch.setattr(df, "_plain", lambda *args: "Подтверждена невыплата купона.")
    attempts = []

    def send(text):
        attempts.append(text)
        return len(attempts) > 1

    monkeypatch.setattr(tg_notifier, "send_telegram_text", send)
    with httpx.Client(transport=httpx.MockTransport(lambda req: pytest.fail("Запрос к АЗИПИ во время паузы"))) as client:
        for expected in (0, 1, 1):
            assert df.poll(client=client, path=path) == 0
            with closing(df._conn(path)) as conn:
                assert conn.execute("SELECT tg_sent FROM disclosures WHERE msg_id=1").fetchone()[0] == expected
    assert len(attempts) == 2


@pytest.mark.parametrize("status", [404, 429])
def test_disclosure_body_failure_respects_source_pause(tmp_path, monkeypatch, status):
    path = tmp_path / "raw.db"
    now = datetime.now(timezone.utc)
    with closing(df._conn(path)) as conn, conn:
        for msg_id in (1, 2):
            published = now - timedelta(minutes=msg_id)
            conn.execute(
                "INSERT INTO disclosures (msg_id, published, title, url, interest, first_seen_at) "
                "VALUES (?, ?, ?, ?, 1, ?)",
                (msg_id, published.isoformat(), "Тест", f"https://example.com/{msg_id}", now.isoformat()),
            )
    monkeypatch.setattr(df.time, "sleep", lambda delay: None)
    seen = []

    def handle(request):
        seen.append(request.url.path)
        return httpx.Response(status if request.url.path == "/1" else 200, text="Тело сообщения")

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        if status == 429:
            with pytest.raises(df.Blocked):
                df.fill_bodies(client, path, set())
            assert seen == ["/1"]
        else:
            assert df.fill_bodies(client, path, set()) == 1
            assert seen == ["/1", "/2"]
            with closing(df._conn(path)) as conn:
                assert [tuple(row) for row in conn.execute(
                    "SELECT msg_id, body_gz IS NOT NULL FROM disclosures ORDER BY msg_id"
                )] == [(1, 0), (2, 1)]


@pytest.mark.parametrize("overnight", [False, True])
def test_disclosure_recovers_after_later_page_failure(tmp_path, monkeypatch, overnight):
    path = tmp_path / "raw.db"
    published = datetime(2026, 12, 2, 20, tzinfo=timezone.utc)
    now = published
    requested = []
    fail = True

    class FrozenTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    def handle(request):
        day = request.url.path.removesuffix("/").rsplit("day-", 1)[1]
        page = int(request.url.params.get("PAGEN_2", "1"))
        requested.append((day, page))
        if day != "02.12.2026":
            return httpx.Response(200, text="")
        if page == 1:
            return httpx.Response(200, text=",".join(map(str, range(1, 11))))
        if fail:
            return httpx.Response(503)
        return httpx.Response(200, text="11")

    def parse(text):
        return [{"msg_id": int(value), "published": published.isoformat(), "org": "Тест", "inn": None,
                 "title": "Сообщение", "event_date": None, "url": f"https://example.com/{value}"}
                for value in text.split(",") if value]

    monkeypatch.setattr(df, "datetime", FrozenTime)
    monkeypatch.setattr(df, "_paused_until", None)
    monkeypatch.setattr(df, "parse_day", parse)
    monkeypatch.setattr(df, "_guard", lambda *args: None)
    monkeypatch.setattr(df, "send_telegram", lambda path: 0)
    monkeypatch.setattr(df.time, "sleep", lambda delay: None)
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        assert df.poll(client, path, ({}, set(), set())) == 10
    assert requested == [("02.12.2026", 1), ("02.12.2026", 2)]

    fail = False
    if overnight:
        now += timedelta(hours=4)
    requested.clear()
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        assert df.poll(client, path, ({}, set(), set())) == 1
        assert requested[-2:] == [("02.12.2026", 1), ("02.12.2026", 2)]
        requested.clear()
        assert df.poll(client, path, ({}, set(), set())) == 0
    assert requested == [("03.12.2026" if overnight else "02.12.2026", 1)]
    with closing(df._conn(path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM disclosures").fetchone()[0] == 11
        assert conn.execute("SELECT COUNT(*) FROM disclosure_scan_pending").fetchone()[0] == 0


def test_disclosure_conn_enables_wal_and_runs_schema_once(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "agent.db")

    with closing(df._conn()) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 30000

    # Повторный executescript с такой схемой упал бы; чтение обязано обойтись без DDL.
    monkeypatch.setattr(df, "_SCHEMA", "INVALID SQL")
    with closing(df._conn()) as conn:
        tables = {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name IN ('disclosures', 'issuer_inn', 'disclosure_scan_pending')"
            )
        }
        assert tables == {"disclosures", "issuer_inn", "disclosure_scan_pending"}
        assert conn.execute("SELECT COUNT(*) FROM disclosures").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM issuer_inn").fetchone()[0] == 0


def test_save_raw_news_clears_expired_bodies_and_keeps_metadata(tmp_path):
    path = tmp_path / "raw.db"
    old = {
        "source": "Тест",
        "title": "Старая новость",
        "link": "https://example.com/old",
        "description": "Старый текст",
    }
    assert db.save_raw_news([old], path) == 1
    expired = (datetime.now(timezone.utc) - timedelta(days=100)).isoformat(timespec="seconds")
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("UPDATE news_raw SET first_seen_at = ? WHERE link = ?", (expired, old["link"]))

    fresh = {
        "source": "Тест",
        "title": "Свежая новость",
        "link": "https://example.com/fresh",
        "description": "Свежий текст",
    }
    assert db.save_raw_news([fresh], path) == 1

    with closing(sqlite3.connect(path)) as conn:
        rows = conn.execute(
            "SELECT title, description_gz IS NULL FROM news_raw ORDER BY id"
        ).fetchall()
    assert rows == [(old["title"], 1), (fresh["title"], 0)]


def test_disclosure_save_keeps_old_bodies_and_metadata(tmp_path):
    import gzip

    path = tmp_path / "raw.db"

    def item(msg_id, title):
        return {
            "msg_id": msg_id,
            "published": datetime.now(timezone.utc).isoformat(),
            "org": "Компания",
            "inn": None,
            "title": title,
            "event_date": None,
            "url": f"https://example.com/{msg_id}",
        }

    assert len(df.save([item(1, "Старое раскрытие"), item(2, "Свежее раскрытие")], {}, set(), path)) == 2
    expired = (datetime.now(timezone.utc) - timedelta(days=100)).isoformat(timespec="seconds")
    blob = gzip.compress("Текст раскрытия".encode("utf-8"))
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("UPDATE disclosures SET body_gz = ?", (blob,))
        conn.execute("UPDATE disclosures SET first_seen_at = ? WHERE msg_id = 1", (expired,))

    assert len(df.save([item(3, "Новое раскрытие")], {}, set(), path)) == 1

    with closing(sqlite3.connect(path)) as conn:
        rows = conn.execute(
            "SELECT msg_id, body_gz IS NULL FROM disclosures ORDER BY msg_id"
        ).fetchall()
    assert rows == [(1, 0), (2, 0), (3, 1)]


def test_disclosure_save_skips_old_published(tmp_path):
    # Старше retention-окна — не вставляем: после TTL такое раскрытие не перевставится как свежее.
    path = tmp_path / "raw.db"
    old = (datetime.now(timezone.utc) - timedelta(days=100)).isoformat(timespec="seconds")
    item = {"msg_id": 1, "published": old, "org": "Компания", "inn": None,
            "title": "Старое раскрытие", "event_date": None, "url": "https://example.com/1"}
    assert df.save([item], {}, set(), path) == []
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM disclosures").fetchone()[0] == 0


def test_disclosure_conn_reruns_schema_after_file_replacement(tmp_path, monkeypatch):
    # Замена raw-файла по тому же пути (пустой файл) → схема пересоздаётся (смена inode), а не «no such table».
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "agent.db")
    with closing(df._conn()) as c:
        assert c.execute("SELECT COUNT(*) FROM disclosures").fetchone()[0] == 0
    raw = df._path()
    raw.unlink()
    with closing(sqlite3.connect(raw)) as c:
        c.execute("PRAGMA journal_mode=WAL")  # просто создаём новый пустой файл без таблиц
    with closing(df._conn()) as c:
        tables = {row[0] for row in c.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert {"disclosures", "issuer_inn"} <= tables


def test_failed_disclosure_batch_yields_to_next_body(tmp_path, monkeypatch):
    path = tmp_path / "raw.db"
    now = datetime.now(timezone.utc)
    with closing(df._conn(path)) as conn, conn:
        for i in range(df.MAX_BODIES + 1):
            conn.execute(
                "INSERT INTO disclosures (msg_id, published, title, url, interest, first_seen_at) VALUES (?, ?, ?, ?, 1, ?)",
                (i, (now - timedelta(minutes=i)).isoformat(), "Тест", f"https://example.com/{i}", now.isoformat()),
            )
    monkeypatch.setattr(df.time, "sleep", lambda _: None)
    with httpx.Client(transport=httpx.MockTransport(
        lambda request: httpx.Response(200 if request.url.path == f"/{df.MAX_BODIES}" else 404, text="Текст")
    )) as client:
        assert df.fill_bodies(client, path, set()) == 0
        assert df.fill_bodies(client, path, set()) == 1


def test_backoff_over_one_am_rereads_completed_day(tmp_path, monkeypatch):
    path = tmp_path / "raw.db"
    now = datetime(2026, 12, 2, 19, 30, tzinfo=timezone.utc)  # 22:30 МСК

    class FrozenTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    requested = []
    bodies = {"n": 0}

    def handle(request):
        requested.append(request.url.path)
        if "/list/" not in request.url.path:
            bodies["n"] += 1
            if bodies["n"] == 1:
                return httpx.Response(429)
            return httpx.Response(200, text="Тело")
        return httpx.Response(200, text="")

    monkeypatch.setattr(df, "datetime", FrozenTime)
    monkeypatch.setattr(df, "_paused_until", None)
    monkeypatch.setattr(df, "_guard", lambda *a: None)
    monkeypatch.setattr(df, "send_telegram", lambda path=None: 0)
    monkeypatch.setattr(df.time, "sleep", lambda delay: None)
    with closing(df._conn(path)) as conn, conn:
        conn.execute(
            "INSERT INTO disclosures (msg_id, published, title, url, interest, first_seen_at) "
            "VALUES (1, ?, 'Текст', 'https://e-disclosure.azipi.ru/messages/1', 1, ?)",
            (now.isoformat(), now.isoformat()),
        )
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        assert df.poll(client, path, ({}, set(), set())) == 0
    now += timedelta(hours=6)  # 04:30 МСК следующих суток
    requested.clear()
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        df.poll(client, path, ({}, set(), set()))
    assert any("02.12.2026" in req_path for req_path in requested)


def test_urgent_disclosure_uses_fresh_hours_not_one_day(tmp_path, monkeypatch):
    import tg_notifier
    path = tmp_path / "raw.db"
    fresh = datetime.now(timezone.utc) - timedelta(hours=30)
    stale = datetime.now(timezone.utc) - timedelta(hours=49)
    with closing(df._conn(path)) as conn, conn:
        for msg_id, moment in ((1, fresh), (2, stale)):
            conn.execute(
                "INSERT INTO disclosures (msg_id, published, title, url, secid, interest, holding, "
                "tg_kind, tg_sent, first_seen_at) VALUES (?, ?, 'Невыплата', ?, 'TEST', 1, 1, "
                "'неисполнение обязательств', 0, ?)",
                (msg_id, moment.isoformat(), f"https://example.com/{msg_id}", moment.isoformat()),
            )
    sent = []
    monkeypatch.setattr(df.db, "get_portfolio", lambda: [])
    monkeypatch.setattr(df.db, "get_held_bonds", lambda: set())
    monkeypatch.setattr(df, "_plain", lambda *a: "Не заплатили.\n👉 Не докупать.")
    monkeypatch.setattr(tg_notifier, "send_telegram_text", lambda text, **kw: sent.append(text) or True)
    assert df.send_telegram(path) == 1 and len(sent) == 1
    with closing(df._conn(path)) as conn:
        assert conn.execute("SELECT tg_sent FROM disclosures WHERE msg_id=1").fetchone()[0] == 1
        assert conn.execute("SELECT tg_sent FROM disclosures WHERE msg_id=2").fetchone()[0] == 0
