"""Условия выпуска и досвязка раскрытий. Сеть не используется."""
from __future__ import annotations

import gzip
from contextlib import closing
from datetime import date, datetime, timedelta, timezone

import pytest

import db
import disclosure_feed as feed
import bond_terms as bt

A, B, C = "RU000TEST001", "RU000TEST002", "RU000TEST009"
DAY = date(2026, 6, 1)
INN, OTHER, SHORT = "1000000001", "1000000002", "100000000"
_COLS = ("msg_id,published,org,inn,title,event_date,url,secid,interest,"
         "holding,body_gz,tg_kind,tg_sent,first_seen_at")


@pytest.fixture
def path(tmp_path, monkeypatch):
    p = tmp_path / "agent.db"
    monkeypatch.setattr(db, "DB_PATH", p)
    monkeypatch.setattr(db, "raw_news_path", lambda: p.with_name("no-user-news.db"))
    db.init_db(p)
    return p


def _pos(isin, qty, price, account="broker"):
    return {"isin": isin, "sec_type": "bond", "quantity": qty, "live_price": price,
            "faceunit": "SUR", "account_id": account, "secid": isin}


def _card(isin=A, **kw):
    row = {"ISIN": isin, "MATDATE": "2030-05-15", "PUTOPTIONDATE": "2027-06-01",
           "COUPONDATE": "2026-09-01", "COUPONVALUE": "40,50", "FACEUNIT": "sur"}
    row.update(kw)
    return row


def _raw(path):
    return path.with_name("absent.db")


def _notes(item, day, path):
    return " ".join(bt.notes(item, day, db_path=path, raw_path=_raw(path)))


def _open(news):
    conn = feed._conn(news)
    conn.execute("PRAGMA journal_mode=DELETE").fetchall()
    return conn


def _msg(i, inn, ts, sec=None, interest=0, holding=0, sent=0, body=None, title="Заголовок"):
    return (i, ts, "Орг", inn, title, None, "u", sec, interest, holding, body, None, sent, ts)


def test_string_card_date_coupon_and_two_accounts(path):
    broker, iis = _pos(A, "10", "98,5", "bs"), _pos(A, "3", "97.25", "iis")
    assert bt.observe([broker, iis], {A: (_card(), {})}, DAY, db_path=path)["changed"] == []
    same = {A: (_card(COUPONVALUE="40.50", FACEUNIT="SUR"), {})}
    assert bt.observe([broker, iis], same, DAY, db_path=path)["changed"] == []
    day2 = date(2026, 6, 2)
    nxt = _card(MATDATE="2031-05-15", PUTOPTIONDATE="2027-12-01", COUPONVALUE="35,25")
    out = bt.observe([broker, iis], {A: (nxt, {})}, day2, db_path=path)
    assert out == {"checked": 1, "changed": [A], "failed": []}
    bits = ("15.05.2030 → 15.05.2031", "01.06.2027 → 01.12.2027", "40,5 → 35,25 ₽")
    for item, qty, money in ((broker, "10", "52,5"), (iis, "3", "15,75")):
        text = _notes(item, day2, path)
        assert all(bit in text for bit in bits)
        assert f"−{money} ₽ на {qty} шт. до налога" in text
    assert bt.observe([broker], {A: (nxt, {})}, day2, db_path=path)["changed"] == []
    rolled = _card(MATDATE="2031-05-15", PUTOPTIONDATE="2027-12-01",
                   COUPONDATE="2026-12-01", COUPONVALUE="10,00")
    assert bt.observe([broker], {A: (rolled, {})}, date(2026, 6, 3), db_path=path)["changed"] == []


def test_default_string_price_and_held_stay_silent(path):
    db.set_state(db.HELD_BONDS_KEY, ["ru000test001"], db_path=path)
    held, edge, dead = _pos(A, "5", "99,0"), _pos(B, "1", "25,00"), _pos(C, "1", "24,99")
    stock = {**_pos("RU000TEST004", "1", "10"), "sec_type": "stock"}
    out = bt.observe([held, edge, dead, stock], {x: (_card(x), {}) for x in (A, B, C)}, DAY, db_path=path)
    assert out == {"checked": 1, "changed": [], "failed": []}
    state = db.get_state(bt.STATE_KEY, {}, db_path=path)
    assert set(state) == {B} and state[B]["terms"]["coupon_value"] == 40.5
    assert bt.notes(dead, DAY, db_path=path, raw_path=_raw(path)) == []
    assert bt.notes(held, DAY, db_path=path, raw_path=_raw(path)) == []


def test_gaps_keep_terms_and_sibling(path):
    main, other = _pos(A, "2", "80"), _pos(B, "1", "90")
    cards = {A: (_card(), {}), B: (_card(B, COUPONVALUE="10"), {})}
    bt.observe([main, other], cards, DAY, db_path=path)
    day2, day3, day4 = (date(2026, 6, d) for d in (2, 3, 4))
    missed = bt.observe([main, other], {B: cards[B]}, day2, db_path=path)
    assert missed["failed"] == [A] and missed["changed"] == []
    terms = db.get_state(bt.STATE_KEY, {}, db_path=path)[A]["terms"]
    assert terms["matdate"] == "2030-05-15" and terms["coupon_value"] == 40.5
    blank = _card(MATDATE=None, PUTOPTIONDATE=None, COUPONVALUE="")
    assert bt.observe([main, other], {A: (blank, {}), B: cards[B]}, day3, db_path=path)["changed"] == []
    state = db.get_state(bt.STATE_KEY, {}, db_path=path)
    assert state[A]["fail_streak"] == 2 and state[A]["terms"]["coupon_value"] == 40.5
    assert state[A]["terms"]["matdate"] == "2030-05-15" and state[A]["terms"]["offer_date"] == "2027-06-01"
    assert bt.observe([main], {A: (_card(COUPONVALUE="30,00"), {})}, day4, db_path=path)["changed"] == [A]
    assert db.get_state(bt.STATE_KEY, {}, db_path=path)[B]["terms"]["coupon_value"] == 10
    assert "40,5 → 30 ₽" in _notes(main, day4, path)
    assert "−21 ₽ на 2 шт. до налога" in _notes(main, day4, path)


def test_relink_recent_exact_inn(path):
    assert feed.relink_recent({}, set(), path.with_name("empty.db")) == 0
    now = datetime(2026, 6, 1, 12, tzinfo=timezone.utc)
    fresh = (now - timedelta(hours=2)).isoformat(timespec="seconds")
    stale = (now - timedelta(hours=50)).isoformat(timespec="seconds")
    blob = gzip.compress("тело".encode())
    news = path.with_name("news.db")
    rows = [
        _msg(1, INN, fresh, body=blob), _msg(2, OTHER, fresh), _msg(3, INN, stale),
        _msg(4, INN, fresh, sec="KEEP", sent=1, body=blob), _msg(5, OTHER, fresh, sec="X", interest=1),
        _msg(6, SHORT, fresh), _msg(7, "77AB", fresh),
    ]
    with closing(_open(news)) as conn, conn:
        conn.executemany(f"INSERT INTO disclosures ({_COLS}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    linked = feed.relink_recent(
        {INN: "SEC1", OTHER: "SEC2", SHORT: "SHORT", "77AB": "BAD"}, {OTHER}, news, now=now)
    assert linked == 4
    assert feed.relink_recent({INN: "SEC1", OTHER: "SEC2"}, {OTHER}, news, now=now) == 0
    with closing(feed._conn(news)) as conn:
        got = {r["msg_id"]: dict(r) for r in conn.execute("SELECT * FROM disclosures")}
    assert (got[1]["secid"], got[1]["interest"], got[1]["holding"], got[1]["tg_sent"]) == ("SEC1", 1, 0, 0)
    assert gzip.decompress(got[1]["body_gz"]) == "тело".encode()
    assert (got[2]["secid"], got[2]["holding"], got[2]["tg_sent"]) == ("SEC2", 1, 0)
    assert (got[3]["interest"], got[3]["secid"], got[3]["tg_sent"]) == (0, None, 0)
    assert (got[4]["secid"], got[4]["tg_sent"], got[4]["holding"]) == ("KEEP", 1, 0)
    assert (got[5]["secid"], got[5]["holding"], got[5]["tg_sent"]) == ("SEC2", 1, 0)
    assert got[6]["secid"] is None and got[7]["interest"] == 0 and got[7]["secid"] is None


def test_notes_azipi_exact_code(path):
    bt.observe([_pos(A, "1", "90")], {A: (_card(), {})}, DAY, db_path=path)
    pub = "2026-05-20T10:00:00+00:00"
    news = path.with_name("news.db")

    def put(conn, msg_id, code, inn, text):
        conn.execute("INSERT OR REPLACE INTO issuer_inn (code, inn, checked_at) VALUES (?,?,?)", (code, inn, pub))
        conn.execute(
            f"INSERT INTO disclosures ({_COLS}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            _msg(msg_id, inn, pub, body=gzip.compress(text.encode()), title="Служебное"))

    with closing(_open(news)) as conn, conn:
        put(conn, 1, C, "1999999999", f"Изменение условий выпуска {C}")
    text = " ".join(bt.notes(_pos(A, "1", "90"), DAY, db_path=path, raw_path=news))
    assert "неизвестен ИНН эмитента" in text and "Раскрытие АЗИПИ" not in text
    with closing(_open(news)) as conn, conn:
        put(conn, 2, A, INN, f"Досрочное погашение {A} и {B}.")
        put(conn, 3, C, OTHER, f"Изменение условий выпуска {A}.")
    assert "Раскрытие АЗИПИ" not in " ".join(bt.notes(_pos(A, "1", "90"), DAY, db_path=path, raw_path=news))
    with closing(_open(news)) as conn, conn:
        put(conn, 4, A, INN, f"Сообщаем об изменении условий выпуска {A}.")
    text = " ".join(bt.notes(_pos(A, "1", "90"), DAY, db_path=path, raw_path=news))
    assert "связаны по ИНН" in text and "20.05.2026" in text
    assert "ОСВО / изменение условий" in text and "несколько выпусков" not in text

@pytest.mark.parametrize("spec", [{"COUPON_DETAILS": "Плавающий купон"}, {"FACEVALUE_TYPE": "Индексируемый"}])
def test_variable_payment_and_missing_date(path, spec):
    pos = _pos(A, 2, 99)
    bt.observe([pos], {A: (_card(**spec), {})}, DAY, db_path=path)
    updated = _card(**spec, PUTOPTIONDATE=None, COUPONVALUE="50.0")
    for day in (2, 2, 3):
        today = DAY.replace(day=day)
        check = bt.observe([pos], {A: (updated, {})}, today, db_path=path)
        assert not check["changed"]
        assert ("больше нет даты" in _notes(pos, today, path)) == (day == 3)
    bt.observe([pos], {A: (_card(**spec), {})}, DAY.replace(day=4), db_path=path)
    assert "больше нет даты" not in _notes(pos, DAY.replace(day=4), path)


def test_late_inn_keeps_urgent_alert_eligible(path, monkeypatch):
    stamp = "2026-06-01T10:00:00+00:00"
    now = datetime.fromisoformat(stamp)
    news = path.with_name("news.db")
    monkeypatch.setattr(feed, "tg_kind", lambda title, body, bond: "просрочка" if bond and body == "текст" else None)
    with closing(_open(news)) as conn, conn:
        row = _msg(1, INN, stamp, body=gzip.compress("текст".encode()))
        conn.execute(f"INSERT INTO disclosures ({_COLS}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", row)
    assert feed.relink_recent({INN: A}, {INN}, news, now=now, bonds={INN}) == 1
    with closing(feed._conn(news)) as conn:
        assert tuple(conn.execute("SELECT tg_kind, tg_sent FROM disclosures").fetchone()) == ("просрочка", 0)
