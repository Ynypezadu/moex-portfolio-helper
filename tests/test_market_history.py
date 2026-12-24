"""Тесты market_history: индекс полной доходности облигаций (в т.ч. валютных) и fetch_bond_history. Сеть подменена."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

import moex_client as mc
from market_history import _chain_bond_tr

COLS = ["BOARDID", "TRADEDATE", "CLOSE", "LEGALCLOSEPRICE", "WAPRICE", "ACCINT", "FACEVALUE", "COUPONVALUE",
        "YIELDCLOSE", "VALUE", "FACEUNIT", "CURRENCYID"]


def _hist(*rows, index=0, total=None, pagesize=100):
    data = [list(r) for r in rows]
    if total is None:
        total = index + len(data)
    return {
        "history": {"columns": COLS, "data": data},
        "history.cursor": {"columns": ["INDEX", "PAGESIZE", "TOTAL"], "data": [[index, pagesize, total]]},
    }


def _row(board, date, close, accint, face=100.0, coupon=1.56, value=1_000_000.0, faceunit="USD", cur="SUR"):
    return [board, date, close, None, close, accint, face, coupon, None, value, faceunit, cur]


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(mc.time, "sleep", lambda s: None)


def _fetch(monkeypatch, *rows):
    monkeypatch.setattr(mc, "_get_json", lambda url, params=None, **k: _hist(*rows))
    return mc.fetch_bond_history("RU000A108G70", "2026-11-01")


def test_fx_bond_takes_accint_from_currency_board_not_ruble(monkeypatch):
    # НОВАТЭК1Р2: TQCB в рублях (НКД 127.07 ₽), TQOD в USD (НКД 1.54 USD, цены нет)
    bars = _fetch(
        monkeypatch,
        _row("TQCB", "2026-11-17", 94.1, 127.07),
        _row("TQOD", "2026-11-17", None, 1.54, value=None, cur="USD"),
        _row("TQCB", "2026-11-18", 95.0, 0.0),
        _row("TQOD", "2026-11-18", None, 0.0, value=None, cur="USD"),
    )
    assert [b["accint"] for b in bars] == [1.54, 0.0]
    assert bars[0]["close"] == 94.1 and bars[0]["facevalue"] == 100.0
    out = _chain_bond_tr(bars, None)
    # цена 94.1 → 95.0 (+0.96%), купон 1.56 USD выплачен: (95.0 + 1.56) / (94.1 + 1.54) = +0.97%; главное — не −55%
    assert out[1]["tr"] == pytest.approx(100.0 * (95.0 + 1.56) / (94.1 + 1.54))
    assert -1.0 < out[1]["tr"] - 100.0 < 1.5


def test_fx_bond_without_currency_row_gets_no_accint_and_no_fake_jump(monkeypatch):
    bars = _fetch(
        monkeypatch,
        _row("TQCB", "2026-11-17", 94.1, 127.07),
        _row("TQCB", "2026-11-18", 95.0, 0.0),            # строки TQOD за день нет
    )
    assert [b["accint"] for b in bars] == [None, None]    # рублёвый НКД не используем
    out = _chain_bond_tr(bars, None)
    assert out[1]["tr"] == pytest.approx(100.0 * 95.0 / 94.1)   # только цена, без «купона»


def test_missing_accint_on_one_date_goes_price_only():
    bars = [
        {"trade_date": "2026-11-17", "close": 94.1, "facevalue": 100.0, "accint": 1.54, "couponvalue": 1.56},
        {"trade_date": "2026-11-18", "close": 94.1, "facevalue": 100.0, "accint": None, "couponvalue": 1.56},
        {"trade_date": "2026-11-19", "close": 94.1, "facevalue": 100.0, "accint": 0.0, "couponvalue": 1.56},
    ]
    out = _chain_bond_tr(bars, None)
    assert [round(b["tr"], 6) for b in out] == [100.0, 100.0, 100.0]


def test_ruble_bond_unchanged(monkeypatch):
    bars = _fetch(
        monkeypatch,
        _row("TQCB", "2026-11-17", 100.0, 40.0, face=1000.0, coupon=45.0, faceunit="SUR"),
        _row("TQCB", "2026-11-18", 100.0, 0.0, face=1000.0, coupon=45.0, faceunit="SUR"),
    )
    assert [b["accint"] for b in bars] == [40.0, 0.0]     # ACCINT рублёвой доски сохраняется как есть
    out = _chain_bond_tr(bars, None)
    assert out[1]["tr"] == pytest.approx(100.0 * (1000 + 45) / 1040)


def test_fetch_rows_with_currency_board_do_not_override_ruble_bond_close(monkeypatch):
    # у рублёвой бумаги строк в валюте нет; самая ликвидная строка выбирается как раньше
    bars = _fetch(
        monkeypatch,
        _row("TQCB", "2026-11-17", 99.0, 10.0, face=1000.0, faceunit="SUR", value=500.0),
        _row("TQIR", "2026-11-17", 98.0, 10.0, face=1000.0, faceunit="SUR", value=900.0),
    )
    assert len(bars) == 1 and bars[0]["close"] == 98.0


def test_ensure_bars_keeps_tr_chain_after_60d_gap(tmp_path, monkeypatch):
    import db
    import market_history as mh

    db_file = tmp_path / "m.db"
    monkeypatch.setattr(db, "DB_PATH", db_file)
    db.init_db()
    db.upsert_bars("BONDGAP", [
        {"trade_date": "2026-01-10", "close": 100.0, "tr": 150.0, "facevalue": 1000.0, "accint": 10.0, "couponvalue": 40.0},
        {"trade_date": "2026-04-01", "close": 100.0, "tr": 160.0, "facevalue": 1000.0, "accint": 12.0, "couponvalue": 40.0},
    ], db_path=db_file)
    monkeypatch.setattr(mh, "fetch_bond_history", lambda secid, start: [
        {"trade_date": "2026-04-01", "close": 100.0, "facevalue": 1000.0, "accint": 12.0, "couponvalue": 40.0},
        {"trade_date": "2026-04-02", "close": 101.0, "facevalue": 1000.0, "accint": 13.0, "couponvalue": 40.0},
    ])
    mh.ensure_bars("BONDGAP", "bond", "2026-01-01")
    bars = {b["trade_date"]: b["tr"] for b in db.get_bars("BONDGAP", "2026-01-01", db_path=db_file)}
    # Предыдущий бар — 2026-01-10 (tr=150), значит 2026-04-01 не сбрасывается в 100.
    assert bars["2026-04-01"] > 140.0
    assert bars["2026-04-02"] > bars["2026-04-01"]


def test_chain_bond_tr_includes_full_redemption_bar():
    bars = [
        {"trade_date": "2026-04-01", "close": 99.0, "facevalue": 1000.0, "accint": 39.0, "couponvalue": 40.0},
        {"trade_date": "2026-04-02", "close": 100.0, "facevalue": 0.0, "accint": 0.0, "couponvalue": 0.0},
    ]
    out = _chain_bond_tr(bars, None)
    assert len(out) == 2
    assert out[1]["tr"] == pytest.approx(100.0 * (1000.0 + 40.0) / 1029.0)


def test_chain_bond_tr_ignores_none_facevalue_without_poisoning_prev():
    bars = [
        {"trade_date": "2026-04-01", "close": 100.0, "facevalue": 1000.0, "accint": 10.0, "couponvalue": 40.0},
        {"trade_date": "2026-04-02", "close": 100.0, "facevalue": None, "accint": 11.0, "couponvalue": 40.0},
        {"trade_date": "2026-04-03", "close": 101.0, "facevalue": 1000.0, "accint": 12.0, "couponvalue": 40.0},
    ]
    out = _chain_bond_tr(bars, None)
    assert [b["trade_date"] for b in out] == ["2026-04-01", "2026-04-03"]
    assert out[1]["tr"] == pytest.approx(100.0 * 1022.0 / 1010.0)


def test_bad_trade_date_is_dropped_and_does_not_break_series(tmp_path, monkeypatch):
    import db
    import market_history as mh
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "bars.db")
    monkeypatch.setattr(mh, "ensure_bars", lambda *a, **k: None)
    written = db.upsert_bars("IMOEX", [
        {"trade_date": "2026-12-01", "close": 100.0, "tr": 100.0},
        {"trade_date": "not-a-date", "close": 1.0},
        {"trade_date": "2026-02-31", "close": 1.0},
    ])
    assert written == 1
    assert db.get_last_bar("IMOEX")["trade_date"] == "2026-12-01"
    assert [b["trade_date"] for b in mh.get_series("IMOEX", "index", "2026-01-01", refresh=False)] == ["2026-12-01"]
    with db.get_conn() as conn:
        conn.execute(
            "INSERT INTO daily_bars (secid, trade_date, close, tr) VALUES (?, ?, ?, ?)",
            ("IMOEX", "not-a-date", 1.0, 1.0),
        )
        conn.commit()
    assert db.get_last_bar("IMOEX")["trade_date"] == "2026-12-01"
    assert [b["trade_date"] for b in mh.get_series("IMOEX", "index", "2026-01-01", refresh=False)] == ["2026-12-01"]


def _page_row(i: int):
    day = (date(2020, 1, 1) + timedelta(days=i)).isoformat()
    return _row("TQOB", day, 99.0, 1.0, face=1000.0, faceunit="SUR", cur="SUR")


def test_valid_trade_date_rejects_far_future_and_keeps_today_and_tomorrow():
    import db

    today = datetime.now(timezone.utc).astimezone(ZoneInfo("Europe/Moscow")).date()
    assert db.valid_trade_date("2099-12-31") is False
    assert db.valid_trade_date(today.isoformat()) is True
    assert db.valid_trade_date((today + timedelta(days=1)).isoformat()) is True
    assert db.valid_trade_date((today + timedelta(days=2)).isoformat()) is False
    assert db.valid_trade_date("2026-02-31") is False
    assert db.valid_trade_date("2026-12-1") is False
    assert db.valid_trade_date(None) is False


def test_fetch_bond_history_two_pages_and_tail(monkeypatch):
    calls = []

    def fake(url, params=None, **k):
        calls.append(params)
        start = params["start"]
        if start == 0:
            return _hist(*(_page_row(i) for i in range(100)), index=0, total=140)
        assert start == 100
        return _hist(*(_page_row(100 + i) for i in range(40)), index=100, total=140)

    monkeypatch.setattr(mc, "_get_json", fake)
    bars = mc.fetch_bond_history("RU000A108G70", "2020-01-01")
    assert len(bars) == 140
    assert bars[0]["trade_date"] == "2020-01-01"
    assert bars[-1]["trade_date"] == (date(2020, 1, 1) + timedelta(days=139)).isoformat()
    assert calls[0]["limit"] == 100 and calls[1]["limit"] == 100
    assert calls[0]["iss.only"] == "history,history.cursor"
    assert "history.columns" in calls[0]


def test_fetch_bond_history_without_cursor_raises(monkeypatch):
    def fake(url, params=None, **k):
        if params["start"] == 0:
            return _hist(*(_page_row(i) for i in range(100)), index=0, total=140)
        return {"history": {"columns": COLS, "data": [list(_page_row(100))]}}

    monkeypatch.setattr(mc, "_get_json", fake)
    with pytest.raises(mc.MoexError):
        mc.fetch_bond_history("RU000A108G70", "2020-01-01")


def test_fetch_bond_history_jumping_total_raises(monkeypatch):
    def fake(url, params=None, **k):
        start = params["start"]
        if start == 0:
            return _hist(*(_page_row(i) for i in range(100)), index=0, total=140)
        return _hist(*(_page_row(100 + i) for i in range(40)), index=100, total=141)

    monkeypatch.setattr(mc, "_get_json", fake)
    with pytest.raises(mc.MoexError):
        mc.fetch_bond_history("RU000A108G70", "2020-01-01")


def test_fetch_bond_history_short_page_and_index_mismatch_raise(monkeypatch):
    monkeypatch.setattr(mc, "_get_json", lambda url, params=None, **k: _hist(
        *(_page_row(i) for i in range(90)), index=0, total=140,
    ))
    with pytest.raises(mc.MoexError):
        mc.fetch_bond_history("RU000A108G70", "2020-01-01")
    monkeypatch.setattr(mc, "_get_json", lambda url, params=None, **k: _hist(
        _page_row(0), index=5, total=1,
    ))
    with pytest.raises(mc.MoexError):
        mc.fetch_bond_history("RU000A108G70", "2020-01-01")


def test_fetch_bond_history_page_cap_raises(monkeypatch):
    assert mc.MAX_HISTORY_PAGES == 200
    monkeypatch.setattr(mc, "MAX_HISTORY_PAGES", 2)

    def fake(url, params=None, **k):
        start = params["start"]
        return _hist(*(_page_row(start + i) for i in range(100)), index=start, total=1000)

    monkeypatch.setattr(mc, "_get_json", fake)
    with pytest.raises(mc.MoexError):
        mc.fetch_bond_history("RU000A108G70", "2020-01-01")


def test_fetch_bond_history_empty_total_is_empty_list(monkeypatch):
    monkeypatch.setattr(mc, "_get_json", lambda url, params=None, **k: _hist(index=0, total=0, pagesize=100))
    assert mc.fetch_bond_history("RU000A108G70", "2020-01-01") == []


def _candle_block(n: int, begin: str = "2020-01-02 00:00:00"):
    return {"candles": {"columns": ["begin", "close", "value"], "data": [[begin, 10.0, 1.0] for _ in range(n)]}}


def test_fetch_candles_explicit_limit_and_stops_without_cursor(monkeypatch):
    calls = []

    def fake(url, params=None, **k):
        calls.append(dict(params))
        if params["start"] == 0:
            return _candle_block(500)
        return _candle_block(3, "2020-06-01 00:00:00")

    monkeypatch.setattr(mc, "_get_json", fake)
    bars = mc._fetch_candles("engines/stock/markets/index/securities/IMOEX", "2020-01-01")
    assert calls[0]["limit"] == 500 and calls[1]["limit"] == 500
    assert calls[1]["start"] == 500
    assert len(bars) == 503
    assert "history.cursor" not in calls[0]


def test_fetch_candles_page_cap_raises(monkeypatch):
    assert mc.MAX_CANDLE_PAGES == 100
    monkeypatch.setattr(mc, "MAX_CANDLE_PAGES", 2)
    monkeypatch.setattr(mc, "_get_json", lambda url, params=None, **k: _candle_block(500))
    with pytest.raises(mc.MoexError):
        mc._fetch_candles("engines/stock/markets/index/securities/IMOEX", "2020-01-01")


def test_fetch_index_intraday_limit_and_page_cap(monkeypatch):
    assert mc.MAX_INTRADAY_PAGES == 20
    calls = []

    def fake(url, params=None, **k):
        calls.append(dict(params))
        return {"candles": {"columns": ["begin", "close"], "data": [["2026-12-01 10:00:00", 100.0]]}}

    monkeypatch.setattr(mc, "_get_json", fake)
    bars = mc.fetch_index_intraday("IMOEX", "2026-12-01")
    assert len(calls) == 1 and calls[0]["limit"] == 500
    assert bars == [{"begin": "2026-12-01 10:00", "close": 100.0}]
    monkeypatch.setattr(mc, "MAX_INTRADAY_PAGES", 1)
    monkeypatch.setattr(mc, "_get_json", lambda url, params=None, **k: {
        "candles": {"columns": ["begin", "close"], "data": [["2026-12-01 10:00:00", 100.0] for _ in range(500)]},
    })
    with pytest.raises(mc.MoexError):
        mc.fetch_index_intraday("IMOEX", "2026-12-01")


def test_fetch_dailytable_parses_columns_and_none_on_empty_or_error(monkeypatch):
    seen = {}

    def fake(url, params=None, timeout=None, retries=None, **k):
        seen["url"] = url
        seen["params"] = params
        seen["timeout"] = timeout
        seen["retries"] = retries
        return {"dailytable": {"columns": ["date", "is_work_day", "start_time"], "data": [
            ["2026-12-26", 0, "06:00"],
            ["2026-12-28", 1, "09:50:00"],
            ["2026-02-31", 1, None],
            ["nope", 1, None],
            ["2026-12-29", "0", None],
        ]}}

    monkeypatch.setattr(mc, "_get_json", fake)
    assert mc.fetch_dailytable() == {
        "2026-12-26": False, "2026-12-28": True, "2026-12-29": False,
    }
    assert seen["url"] == f"{mc.BASE_URL}/engines/stock.json"
    assert seen["params"] == {"iss.meta": "off", "iss.only": "dailytable"}
    assert seen["timeout"] == 60.0 and seen["retries"] == 3
    monkeypatch.setattr(mc, "_get_json", lambda *a, **k: {"dailytable": {"columns": ["date", "is_work_day"], "data": []}})
    assert mc.fetch_dailytable() is None
    monkeypatch.setattr(mc, "_get_json", lambda *a, **k: {"other": {}})
    assert mc.fetch_dailytable() is None
    monkeypatch.setattr(mc, "_get_json", lambda *a, **k: (_ for _ in ()).throw(mc.MoexError("down")))
    assert mc.fetch_dailytable() is None


def _sat_and_monday_after_cutoff():
    import market_history as mh

    cursor = date.fromisoformat(mh._DAILYTABLE_AFTER) + timedelta(days=1)
    while cursor.weekday() != 5:
        cursor += timedelta(days=1)
    holiday = cursor + timedelta(days=2)
    assert holiday.weekday() == 0
    assert holiday.strftime("%m-%d") not in mh._NO_SETTLEMENT
    assert holiday.isoformat() not in mh._CLOSED_WEEKDAYS
    return cursor, holiday


def test_dailytable_overlays_manual_lists_without_network(monkeypatch):
    import calendar_utils as cu
    import db
    import market_history as mh

    mh._reset_dailytable_cache()
    work_sat, holiday = _sat_and_monday_after_cutoff()
    old = date.fromisoformat(mh._DAILYTABLE_AFTER) - timedelta(days=1)
    while old.weekday() != 0:
        old -= timedelta(days=1)
    assert old.isoformat() <= mh._DAILYTABLE_AFTER
    assert old.strftime("%m-%d") not in mh._NO_SETTLEMENT
    calls = []
    monkeypatch.setattr(mh, "fetch_dailytable", lambda: calls.append("net") or {"2099-01-01": True})
    db.set_state(mh.DAILYTABLE_KEY, {
        "fetched_at": "2026-12-01T00:00:00+00:00",
        "days": {
            work_sat.isoformat(): True,
            holiday.isoformat(): False,
            "2026-11-07": False,
            "2026-05-01": True,
            "2025-11-01": False,
            old.isoformat(): False,
        },
    })
    assert cu.is_settlement_day(work_sat) is True
    assert cu.is_trading_day(work_sat) is False
    assert cu.is_settlement_day(holiday) is False
    assert cu.is_trading_day(holiday) is False
    assert cu.is_settlement_day(date(2026, 11, 7)) is False
    assert cu.is_settlement_day(date(2026, 5, 1)) is False
    assert cu.is_trading_day(date(2026, 5, 1)) is False
    assert cu.is_settlement_day(date(2025, 11, 1)) is True
    assert cu.is_trading_day(date(2025, 11, 1)) is False
    assert cu.is_settlement_day(old) is True
    assert cu.is_trading_day(old) is True
    assert calls == []


def test_dailytable_failure_keeps_manual_lists_and_saved_cache(monkeypatch):
    import calendar_utils as cu
    import db
    import market_history as mh

    mh._reset_dailytable_cache()
    work_sat, holiday = _sat_and_monday_after_cutoff()
    monkeypatch.setattr(mh, "fetch_dailytable", lambda: None)
    assert mh.refresh_dailytable() is None
    assert cu.is_settlement_day(date(2025, 11, 1)) is True
    assert cu.is_trading_day(date(2025, 11, 1)) is False
    assert cu.is_settlement_day(date(2026, 11, 7)) is False
    assert cu.is_trading_day(date(2026, 3, 9)) is True

    mh._reset_dailytable_cache()
    db.set_state(mh.DAILYTABLE_KEY, {
        "fetched_at": "2020-01-01T00:00:00+00:00",
        "days": {holiday.isoformat(): False, work_sat.isoformat(): True},
    })
    assert mh.refresh_dailytable()[holiday.isoformat()] is False
    assert cu.is_trading_day(holiday) is False
    assert cu.is_settlement_day(work_sat) is True
    assert cu.is_trading_day(work_sat) is False

    def boom(*_a, **_k):
        raise RuntimeError("нет базы")

    mh._reset_dailytable_cache()
    monkeypatch.setattr(db, "get_state", boom)
    monkeypatch.setattr(db, "set_state", boom)
    monkeypatch.setattr(mh, "fetch_dailytable", boom)
    assert mh.refresh_dailytable() is None
    assert cu.is_settlement_day(date(2026, 11, 7)) is False
    assert cu.is_trading_day(date(2026, 3, 9)) is True


def test_dailytable_refresh_stores_and_skips_network_within_a_week(monkeypatch):
    import calendar_utils as cu
    import db
    import market_history as mh

    mh._reset_dailytable_cache()
    work_sat, holiday = _sat_and_monday_after_cutoff()
    db.set_state(mh.DAILYTABLE_KEY, {
        "fetched_at": "2020-01-01T00:00:00+00:00",
        "days": {holiday.isoformat(): False},
    })
    monkeypatch.setattr(mh, "fetch_dailytable", lambda: {work_sat.isoformat(): True, holiday.isoformat(): True})
    fresh = mh.refresh_dailytable()
    assert fresh[work_sat.isoformat()] is True and fresh[holiday.isoformat()] is True
    assert cu.is_trading_day(holiday) is True
    assert cu.is_settlement_day(work_sat) is True
    assert cu.is_trading_day(work_sat) is False
    saved = db.get_state(mh.DAILYTABLE_KEY)
    assert saved["days"][work_sat.isoformat()] is True
    calls = []
    monkeypatch.setattr(mh, "fetch_dailytable", lambda: calls.append(1) or None)
    again = mh.refresh_dailytable()
    assert calls == []
    assert again[work_sat.isoformat()] is True
