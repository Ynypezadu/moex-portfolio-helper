"""Тесты признака №13 в советнике по пут-офертам (offers.py + learning.py + tainted + scout)."""
from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest

import calendar_utils as cu
import db
import default_risk
import learning
import llm_usage
import offers
import scout
import tg_notifier


@pytest.fixture(autouse=True)
def _tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "offers.db")
    db.init_db()
    monkeypatch.setattr(cu, "today_msk", lambda now=None: date(2026, 11, 25))
    yield


def _item(price: float, days: int = 15, isin: str = "RU000OFF13") -> dict:
    return {
        "isin": isin,
        "secid": isin,
        "name": "Тест Оферта 1Р",
        "sec_type": "bond",
        "faceunit": "SUR",
        "offer_date": (date(2026, 11, 25) + timedelta(days=days)).isoformat(),
        "live_price": price,
    }


def test_risk13_forbids_keep_and_forces_sell_with_reason():
    info_high_coupon = {"window_start": "2026-11-28", "window_end": "2026-12-04", "new_rate": 25.0}
    card = offers.advise(_item(94.5, days=15), info_high_coupon, ofz_yield=15.0)
    assert card["action"] == offers.STAGE_SELL
    assert "Цена ниже 98% (сейчас 94.5%) за ≤30 дн. до пут-оферты" in card["reason"]
    assert "риск дефолта в 8–11× выше нормы" in card["reason"]
    assert "Что делать:" in card["reason"]

    # Даже если новый купон ещё не объявлен, при цене < 98% совет сразу STAGE_SELL
    card_wait = offers.advise(_item(96.0, days=10), {"window_start": None, "window_end": None, "new_rate": None}, 15.0)
    assert card_wait["action"] == offers.STAGE_SELL


def test_risk13_boundaries_price_and_days():
    info_high = {"window_start": None, "window_end": None, "new_rate": 22.0}
    assert offers.advise(_item(98.0, days=15), info_high, 15.0)["action"] == offers.STAGE_KEEP
    assert offers.advise(_item(74.9, days=15), info_high, 15.0)["action"] == offers.STAGE_KEEP


def test_run_offer_advisor_logs_quiet_signal_taints_and_scouts_once_per_day(monkeypatch):
    monkeypatch.setattr(offers, "offer_info", lambda isin, day: {"kind": "put", "window_start": None, "window_end": None, "new_rate": 24.0})
    monkeypatch.setattr(offers, "_ofz_curve", lambda: [])
    monkeypatch.setattr(offers, "_ofz_yield", lambda *a: 15.0)
    scout_calls: list[str] = []
    monkeypatch.setattr(scout, "check_issuer", lambda issuer, today=None, force=False: scout_calls.append(issuer) or {"red": False, "flags": [], "summary": ""})
    monkeypatch.setattr(llm_usage, "budget_exceeded", lambda: False)

    bond = _item(93.0, days=12)
    created = offers.run_offer_advisor([bond])
    assert created == 1
    assert len(scout_calls) == 1

    # Видимая карточка — продать до оферты
    vis = [c for c in db.get_visible_cards() if c["isin"] == bond["isin"]]
    assert len(vis) == 1 and vis[0]["action"] == offers.STAGE_SELL

    # Тихая запись в журнал offer_below_98 (не видна пользователю)
    with db.get_conn() as conn:
        quiet_rows = conn.execute(
            "SELECT signal_type, source_type FROM sent_ideas WHERE signal_type = 'offer_below_98'"
        ).fetchall()
    assert len(quiet_rows) == 1
    assert quiet_rows[0]["source_type"] == "shadow_hypothesis"
    assert [c for c in db.get_visible_cards() if c.get("signal_type") == "offer_below_98"] == []
    assert not learning.should_show({"signal_type": "offer_below_98"})

    # Эмитент попал в единый тихий карандаш tainted
    t = default_risk.tainted_issuers(date(2026, 11, 25))
    assert bond["isin"] in t["isins"]

    # Повторный запуск в тот же день не дублирует карточку, тихую запись и не зовёт scout повторно
    assert offers.run_offer_advisor([bond]) == 0
    assert len(scout_calls) == 1


def test_run_offer_advisor_skips_scout_when_budget_exceeded(monkeypatch):
    monkeypatch.setattr(offers, "offer_info", lambda isin, day: {"kind": "put", "window_start": None, "window_end": None, "new_rate": 24.0})
    monkeypatch.setattr(offers, "_ofz_curve", lambda: [])
    monkeypatch.setattr(offers, "_ofz_yield", lambda *a: 15.0)
    scout_calls: list[str] = []
    monkeypatch.setattr(scout, "check_issuer", lambda *a, **k: scout_calls.append("x"))
    monkeypatch.setattr(llm_usage, "budget_exceeded", lambda: True)

    offers.run_offer_advisor([_item(91.0, days=5, isin="RU000OFF99")])
    assert scout_calls == []


def test_risk13_ignores_stale_report_price_when_live_price_missing(monkeypatch):
    bond = {
        "isin": "RU000STALE13",
        "secid": "RU000STALE13",
        "name": "Старая Цена 1Р",
        "sec_type": "bond",
        "faceunit": "SUR",
        "offer_date": (date(2026, 11, 25) + timedelta(days=10)).isoformat(),
        "live_price": None,
        "report_price": 90.0,
    }
    assert offers._offer_below_98(bond, date(2026, 11, 25)) == (False, None, 10)
    card_wait = offers.advise(bond, {"window_start": None, "window_end": None, "new_rate": None}, 15.0)
    assert card_wait["action"] == offers.STAGE_SELL
    assert "90.00%" not in card_wait["reason"]
    card_keep = offers.advise(bond, {"kind": "put", "window_start": None, "window_end": None, "new_rate": 24.0}, 15.0)
    assert card_keep["action"] == offers.STAGE_KEEP

    monkeypatch.setattr(offers, "offer_info", lambda isin, day: {"kind": "put", "window_start": None, "window_end": None, "new_rate": None})
    monkeypatch.setattr(offers, "_ofz_curve", lambda: [])
    monkeypatch.setattr(offers, "_ofz_yield", lambda *a: 15.0)
    assert offers.run_offer_advisor([bond]) == 1
    t = default_risk.tainted_issuers(date(2026, 11, 25))
    assert "RU000STALE13" not in t["isins"]



def test_non_put_report_offer_does_not_create_work_or_hide_other_alerts(monkeypatch):
    bond = _item(93)
    unrelated = learning.save_idea({**bond, "action": "Проверить", "reason": "Проверка оферты",
                                    "signal_type": "issuer_news"}, "portfolio_alert")
    old = learning.save_idea(offers.advise(bond, {"new_rate": 24}, 15), "portfolio_alert")

    monkeypatch.setattr(offers, "offer_info", lambda *a: {"kind": None})
    assert offers.run_offer_advisor([bond]) == 0
    assert {c["id"] for c in db.get_visible_cards()} == {old, unrelated}

    monkeypatch.setattr(offers, "offer_info", lambda *a: {"kind": "call"})
    assert offers.run_offer_advisor([bond]) == 0
    assert [c["id"] for c in db.get_visible_cards()] == [unrelated]
    assert not default_risk.load_radar_tainted()


def test_offer_type_exact_date_and_coupon_currency(monkeypatch):
    def block(columns, data):
        return {"columns": columns.split(), "data": data}

    monkeypatch.setattr(offers, "_get_json", lambda *a, **kw: {
        "offers": block("offerdate offertype faceunit", [
            ["2026-12-01", "Досрочное погашение", "SUR"],
            ["2026-12-02", "Оферта", "CNY"], ["2027-12-02", "Оферта", "CNY"]]),
        "coupons": block("coupondate startdate valueprc", [["2027-01-01", "2026-12-02", "6.5"]]),
    })
    assert offers.offer_info("ISIN", "2026-12-01")["kind"] == "call"
    info = offers.offer_info("ISIN", "2026-12-02")
    assert info["kind"] == "put" and info["next_put_date"] == "2027-12-02"
    assert info["new_rate"] == 6.5
    card = offers.advise(_item(99), info, 15)
    assert card["action"] == offers.STAGE_WAIT and "ориентир доходности недоступен" in card["reason"]


def test_unavailable_ofz_uses_rub_trap_and_preserves_existing_advice(monkeypatch):
    bond = _item(99)
    assert offers.advise(bond, {"new_rate": .01}, None)["action"] == offers.STAGE_SELL
    vtb = {**bond, "faceunit": None, "currency": "RUR"}
    assert offers.advise(vtb, {"new_rate": .01}, None)["action"] == offers.STAGE_SELL
    assert offers.advise(bond, {"new_rate": 12}, None)["action"] == offers.STAGE_WAIT
    old = learning.save_idea(offers.advise(bond, {"new_rate": 12}, 15), "portfolio_alert")
    monkeypatch.setattr(offers, "offer_info", lambda *a: {"kind": "put", "new_rate": 12})
    monkeypatch.setattr(offers, "_ofz_curve", lambda: (_ for _ in ()).throw(OSError("TQOB")))
    assert offers.run_offer_advisor([bond]) == 0
    assert [c["id"] for c in db.get_visible_cards()] == [old]



def test_advisor_preserves_confirmed_advice_during_curve_outage_and_reacts_to_coupon_change(monkeypatch):
    bond = _item(99)
    old = learning.save_idea(offers.advise(bond, {"new_rate": 4.9}, 2), "portfolio_alert")
    monkeypatch.setattr(offers, "offer_info", lambda *a: {"kind": "put", "new_rate": 4.9})
    monkeypatch.setattr(offers, "_ofz_curve", lambda: [])
    assert offers.run_offer_advisor([bond]) == 0
    assert [c["id"] for c in db.get_visible_cards()] == [old]
    monkeypatch.setattr(offers, "offer_info", lambda *a: {"kind": "put", "new_rate": 4.8})
    assert offers.run_offer_advisor([bond]) == 1
    assert [c["action"] for c in db.get_visible_cards()] == [offers.STAGE_SELL]


def test_unknown_window_uses_early_buffer_and_known_window_shifts_off_weekend(monkeypatch):
    bond = _item(99.0, days=15)
    info = {"kind": "put"}
    assert offers.advise(bond, info, None)["action"] == offers.STAGE_WAIT
    monkeypatch.setattr(cu, "today_msk", lambda: date(2026, 11, 27))
    # До вторника 01.12 считаем торговые дни, включая пятницу и минуя выходные.
    info.update(window_start="2026-11-26", window_end="2026-12-01", new_rate=8)
    assert offers.advise(bond, info, None)["action"] == offers.STAGE_SELL
    monkeypatch.setattr(cu, "today_msk", lambda: date(2026, 11, 30))
    assert offers.advise(bond, {"kind": "put"}, None)["action"] == offers.STAGE_SELL


def test_advisor_updates_route_and_window_without_repeating_the_same_card(monkeypatch):
    bond = _item(99, days=7)
    state = {"day": date(2026, 11, 25), "bid": 101}
    monkeypatch.setattr(cu, "today_msk", lambda: state["day"])
    info = {"kind": "put", "window_start": "2026-11-24", "window_end": "2026-11-27",
            "put_price": 100, "board": "TQCB"}
    monkeypatch.setattr(offers, "offer_info", lambda *a: info)
    monkeypatch.setattr(offers, "_market_bid", lambda *a: state["bid"])
    # Заменяет и карточку старого формата, у которой совпадал купон.
    learning.save_idea({**bond, "ticker_or_isin": bond["isin"], "action": "🔴 Оферта: продать до оферты",
                        "horizon": "до 02.12", "target": "ждём новый купон",
                        "reason": "Продать до 27.11 или сдать по оферте за 100%.", "signal_type": "bond_offer"},
                       "portfolio_alert")
    assert offers.run_offer_advisor([bond]) == 1
    assert db.get_visible_cards()[0]["action"] == offers.STAGE_SELL
    state["bid"] = 99
    assert offers.run_offer_advisor([bond]) == 1
    card, = db.get_visible_cards()
    assert card["action"] == offers.STAGE_PUT
    message = tg_notifier.format_idea_message(card)
    assert "Подать брокеру поручение на выкуп сейчас" in message and "27.11.2026" in message
    assert tg_notifier.tg_allowed(card)
    state["bid"] = 99.4
    assert offers.run_offer_advisor([bond]) == 0
    state["day"] = date(2026, 11, 27)
    assert not tg_notifier.tg_allowed(card)
    state["day"] = date(2026, 11, 28)
    assert offers.run_offer_advisor([bond]) == 1
    card, = db.get_visible_cards()
    assert card["action"] == offers.STAGE_SELL and "закрыто" in card["reason"]
    assert offers.run_offer_advisor([bond]) == 0


def test_deep_default_skips_new_offer_alert(monkeypatch):
    bond = _item(24.5, days=5)
    queried = []
    monkeypatch.setattr(offers, "offer_info", lambda *args: queried.append(args))
    assert offers.run_offer_advisor([bond]) == 0
    assert db.get_visible_cards() == []
    assert queried == []


def test_psb_notice_validates_the_exact_event_and_fetches_once(monkeypatch):
    from contextlib import contextmanager

    import agent_brain
    import llm_providers as providers

    isin = "RU0000000001"
    event = date(2026, 12, 4)
    page = """
      <table class="depnews">
      <tr><td><strong>Реквизиты корпоративного действия</strong></td></tr>
      <tr><td>Код типа корпоративного действия</td><td>BPUT</td></tr>
      <tr><td>Дата КД (план.)</td><td>4 декабря 2026 г.</td></tr></table>
      <table class="depnews">
      <tr><td>Информация о ценных бумагах</td></tr>
      <tr><td>ISIN</td></tr><tr><td>RU0000000001</td></tr></table>
      <table class="depnews">
      <tr><td>Детали корпоративного действия</td></tr>
      <tr><td>Период действия предложения</td><td>с 28 ноября 2026 г. по 3 декабря 2026 г.</td></tr>
      </table>
    """
    assert offers._psb_window(page, isin, event) == (date(2026, 11, 28), date(2026, 12, 3))
    assert offers._psb_window(page, "RU0000000002", event) is None
    assert offers._psb_window(page, isin, date(2026, 12, 5)) is None
    assert offers._psb_window(page.replace("BPUT", "MCAL"), isin, event) is None

    calls = []
    url = "https://www.psbank.ru/bank/press/depositary/2026/11/26-01"
    search = {"isin": isin, "event_date": event.isoformat(),
              "urls": ["https://www.psbank.ru.evil.example/bank/press/depositary/2026/11/26-01", url],
              "new_rate": 99, "put_price": 100, "window_end": "2026-12-04"}
    monkeypatch.setattr(providers, "available", lambda _: True)
    monkeypatch.setattr(llm_usage, "budget_exceeded", lambda: False)
    monkeypatch.setattr(agent_brain, "_call_llm_json_ex", lambda system, user, *args, **kwargs:
                        calls.append(user) or {"status": "ok", "data": search})

    @contextmanager
    def stream(method, link, **kwargs):
        assert method == "GET" and link == url and kwargs["follow_redirects"] is False
        yield offers.httpx.Response(200, headers={"content-type": "text/html"}, content=page.encode())

    monkeypatch.setattr(offers.httpx, "stream", stream)
    notice = offers._find_offer_notice(isin, event, date(2026, 11, 25))
    assert notice["kind"] == "put" and notice["window_end"] == "2026-12-03"
    assert "new_rate" not in notice and "put_price" not in notice
    assert offers._find_offer_notice(isin, event, date(2026, 11, 25)) == notice
    assert calls == ["site:psbank.ru/bank/press/depositary RU0000000001 2026-12-04 (4 декабря 2026)"]


def test_moex_outage_does_not_keep_waiting_for_a_confirmed_put(monkeypatch):
    bond = _item(99, days=15)
    state = {"day": date(2026, 11, 25)}
    monkeypatch.setattr(cu, "today_msk", lambda: state["day"])
    monkeypatch.setattr(offers, "offer_info", lambda *args: {"kind": "put"})
    assert offers.run_offer_advisor([bond]) == 1
    assert db.get_visible_cards()[0]["action"] == offers.STAGE_WAIT
    monkeypatch.setattr(offers, "offer_info", lambda *args: (_ for _ in ()).throw(OSError("ISS")))
    state["day"] = date(2026, 11, 30)
    assert offers.run_offer_advisor([bond]) == 1
    card, = db.get_visible_cards()
    assert card["action"] == offers.STAGE_SELL and "срок" not in card["reason"].lower()
    assert offers.run_offer_advisor([bond]) == 0


def test_risk13_avoids_waiting_for_the_issuer_even_if_put_price_is_higher():
    info = {"kind": "put", "window_start": "2026-11-24", "window_end": "2026-11-27",
            "put_price": 100, "market_bid": 94, "new_rate": 25}
    assert offers.advise(_item(94), info, 15)["action"] == offers.STAGE_SELL
    no_bid = offers.advise(_item(94), {**info, "market_bid": None}, 15)
    assert no_bid["action"] == offers.STAGE_SELL
    reason = no_bid["reason"].lower()
    assert "выставить заявку на продажу на бирже" in reason
    assert "актуальная заявка покупателя на весь объём не подтверждена" in reason
    assert "поручение на выкуп" not in reason


def test_market_bid_requires_active_fresh_depth_for_the_whole_position(monkeypatch):
    isin, board = "RU0000000001", "TQCB"
    now = offers.datetime.now(cu.MSK)
    timestamp = now.isoformat(timespec="seconds").split("+")[0]
    data = {
        "securities": {"columns": ["SECID", "BOARDID", "LOTSIZE"], "data": [[isin, board, 2]]},
        "marketdata": {"columns": ["SECID", "BOARDID", "BID", "BIDDEPTH", "TRADINGSTATUS", "SYSTIME"],
                       "data": [[isin, board, 99.5, 5, "T", timestamp]]},
    }
    monkeypatch.setattr(offers, "_get_json", lambda *a, **kw: data)
    assert offers._market_bid(isin, board, 10) == 99.5
    assert offers._market_bid(isin, board, 11) is None
    data["marketdata"]["data"][0][4] = "N"
    assert offers._market_bid(isin, board, 10) is None


def test_first_payment_after_offer_cannot_be_used_when_its_period_started_earlier(monkeypatch):
    monkeypatch.setattr(offers, "_get_json", lambda *a, **kw: {
        "offers": {"columns": ["offerdate", "offertype", "offerdatestart", "offerdateend"],
                   "data": [["2026-12-03", "Оферта", "2026-11-27", "2026-12-01"]]},
        "coupons": {"columns": ["coupondate", "startdate", "valueprc"],
                    "data": [["2026-12-04", "2026-12-02", 18.0], ["2027-03-04", "2026-12-04", 9.5]]},
    })
    info = offers.offer_info("RU0000000001", "2026-12-03")
    assert info["kind"] == "put" and info["new_rate"] is None


def test_moex_success_without_event_does_not_reuse_cancelled_put(monkeypatch):
    bond = _item(99, days=5)
    issue = {"kind": "put"}
    monkeypatch.setattr(offers, "offer_info", lambda *args: issue.copy())
    assert offers.run_offer_advisor([bond]) == 1
    issue.update(kind=None, authoritative_absence=True)
    assert offers.run_offer_advisor([bond]) == 0
    assert db.get_visible_cards() == []
    issue.clear()
    assert offers.run_offer_advisor([bond]) == 0
    assert db.get_state(offers.MOEX_STATE_KEY) == {}


def test_legacy_offer_card_expires_without_creating_an_alert(monkeypatch):
    bond = _item(99)
    card = offers.advise(bond, {"new_rate": 24}, 15)
    card_id = learning.save_idea(card, "portfolio_alert")
    with db.get_conn() as conn:
        conn.execute("UPDATE sent_ideas SET created_at = ? WHERE id = ?", ("2026-11-25", card_id))
        conn.commit()
    monkeypatch.setattr(cu, "today_msk", lambda: date(2026, 12, 11))
    assert offers.run_offer_advisor([bond]) == 0
    assert db.get_visible_cards() == []


def test_official_fallback_requires_matching_put_date_and_price_date(monkeypatch):
    isin, event = "RU0000000001", date(2026, 12, 4)
    data = {"securities": {"columns": ["SECID", "ISIN", "BOARDID", "PUTOPTIONDATE", "BUYBACKPRICE", "BUYBACKDATE"],
                           "data": [[isin, isin, "TQCB", "2026-12-04", 100, "2026-11-30"]]}}
    monkeypatch.setattr(offers, "_get_json", lambda *a, **kw: data)
    assert offers._moex_put_date(isin, event) == {"kind": "put", "board": "TQCB", "put_price": None}
    data["securities"]["data"][0][-1] = "2026-12-04"
    assert offers._moex_put_date(isin, event)["put_price"] == 100
    assert not offers._moex_put_date(isin, date(2026, 12, 5))


def test_legacy_indecision_does_not_push_to_telegram():
    assert not tg_notifier.tg_allowed({"signal_type": "bond_offer", "action": offers.LEGACY_CHOOSE})


def test_advisor_hides_removed_and_moved_offers_only_from_authoritative_holdings(monkeypatch):
    first = _item(99, days=5, isin="RU0000000001")
    second = _item(99, days=6, isin="RU0000000002")
    third = _item(99, days=7, isin="RU0000000003")
    monkeypatch.setattr(offers, "offer_info", lambda *a: {"kind": "put"})
    assert offers.run_offer_advisor([first, second, third]) == 3
    assert offers.run_offer_advisor([first]) == 0
    assert len(db.get_visible_cards()) == 3

    moved = {**second, "offer_date": "2027-01-15"}
    unknown = {**third, "offer_date": None}
    monkeypatch.setattr(db, "get_portfolio", lambda: [moved, unknown])
    assert offers.run_offer_advisor() == 0
    assert db.get_visible_cards() == []


def test_empty_bondization_uses_official_put_date_fallback(monkeypatch):
    bond = _item(99, days=5, isin="RU0000000001")
    monkeypatch.setattr(offers, "offer_info", lambda *a: {"kind": None})
    monkeypatch.setattr(offers, "_moex_put_date", lambda *a: {"kind": "put", "put_price": 100})
    assert offers.run_offer_advisor([bond]) == 1
    card, = db.get_visible_cards()
    assert card["action"] == offers.STAGE_SELL and "Окно заявок не подтверждено" in card["reason"]



def test_market_bid_uses_biddeptht_fallback(monkeypatch):
    from datetime import datetime
    import calendar_utils as cu
    now_str = datetime.now(cu.MSK).replace(microsecond=0).isoformat()
    monkeypatch.setattr(offers, "_get_json", lambda *a, **k: {
        "securities": {"columns": ["SECID", "BOARDID", "LOTSIZE"], "data": [["RU000A10AS28", "TQCB", 1]]},
        "marketdata": {"columns": ["SECID", "BOARDID", "BID", "BIDDEPTH", "BIDDEPTHT", "TRADINGSTATUS", "SYSTIME"],
                       "data": [["RU000A10AS28", "TQCB", 99.58, None, 500, "T", now_str]]},
    })
    assert offers._market_bid("RU000A10AS28", "TQCB", 10) == 99.58


def test_stale_moex_cache_keeps_open_put_window(monkeypatch):
    bond = _item(99, days=20)
    event = bond["offer_date"]
    monkeypatch.setattr(offers, "offer_info", lambda *a: (_ for _ in ()).throw(OSError("ISS")))
    db.set_state(offers.MOEX_STATE_KEY, {
        f"{bond['isin']}:{event}": {
            "seen": "2026-11-21",
            "info": {"kind": "put", "window_start": "2026-11-25", "window_end": "2026-11-27",
                     "put_price": 100, "new_rate": 20.0},
        },
    })
    assert offers.run_offer_advisor([bond]) == 1
    card, = db.get_visible_cards()
    assert card["action"] != offers.STAGE_WAIT
    assert "25.11–27.11" in card["reason"]
    stored = db.get_state(offers.MOEX_STATE_KEY)[f"{bond['isin']}:{event}"]
    assert stored["seen"] == "2026-11-21"
    assert stored["info"]["window_end"] == "2026-11-27"


def test_one_day_window_sells_on_exchange_and_says_last_day():
    info = {"kind": "put", "window_start": "2026-11-25", "window_end": "2026-11-25",
            "put_price": 100, "market_bid": 99}
    card = offers.advise(_item(99, days=10), info, None)
    assert card["action"] == offers.STAGE_SELL
    assert "последний день" in card["reason"]
    assert "поручение на выкуп" not in card["reason"]


def _bondization(rows: list[list[str]]) -> dict:
    return {
        "offers": {"columns": ["offerdate", "offertype"], "data": rows},
        "coupons": {"columns": ["coupondate", "startdate", "valueprc"], "data": []},
    }


def test_non_put_types_any_case_and_call_mix(monkeypatch):
    payload: dict = {}
    monkeypatch.setattr(offers, "_get_json", lambda *a, **kw: payload["data"])
    spaced = (
        "  Оферта (отменено) ",
        "ОФЕРТА/ПОГАШЕНИЕ",
        "Оферта/Погашение(отменено)",
        " оферта/погашение (отменено) ",
    )
    assert {row.strip().lower() for row in spaced} == offers.NON_PUT_TYPES
    for raw in spaced:
        payload["data"] = _bondization([["2026-12-10", raw]])
        assert offers.offer_info("RU000A104Y98", "2026-12-10")["kind"] == "non_put"
    payload["data"] = _bondization([
        ["2026-12-10", f" {name.upper()} "] for name in sorted(offers.CALL_TYPES | offers.NON_PUT_TYPES)
    ])
    assert offers.offer_info("RU000A104Y98", "2026-12-10")["kind"] == "non_put"


def test_put_and_cancelled_on_the_same_date_has_no_kind(monkeypatch):
    monkeypatch.setattr(offers, "_get_json", lambda *a, **kw: _bondization([
        ["2026-12-10", "Оферта"],
        ["2026-12-10", "Оферта (отменено)"],
    ]))
    info = offers.offer_info("RU000A104Y98", "2026-12-10")
    assert info["kind"] is None and info["conflict"] is True


def test_put_with_unknown_offertype_triggers_dispute_and_blocks_fallback(monkeypatch):
    bond = _item(98, days=5)
    isin, day = bond["isin"], bond["offer_date"]
    previous = offers.advise(bond, {"kind": "put"}, None)
    prior_id = learning.save_idea(previous, "portfolio_alert")
    monkeypatch.setattr(offers, "_get_json", lambda *a, **kw: _bondization([
        [day, "Оферта"],
        [day, "Оферта (новое написание)"],
    ]))
    fallback = []
    monkeypatch.setattr(offers, "_moex_put_date", lambda *a: fallback.append("put") or {"kind": "put"})
    info = offers.offer_info(isin, day)
    assert info["kind"] is None and info["conflict"] is True
    assert offers.run_offer_advisor([bond]) == 1
    assert not fallback
    assert f"{isin}:{day}" in (db.get_state(offers.DISPUTED_KEY) or {})
    warning, = db.get_visible_cards()
    assert warning["id"] != prior_id and warning["action"] == offers.STAGE_DISPUTED


def test_offer_evidence_local_body_enforces_size_limit_and_handles_bad_gzip():
    import gzip
    import offer_evidence

    huge_raw = b"A" * (offer_evidence._MAX_TEXT + 100)
    assert offer_evidence.local_body(gzip.compress(huge_raw)) == ""
    assert offer_evidence.local_body(b"X" * (offer_evidence._MAX_TEXT + 1)) == ""
    assert offer_evidence.local_body(gzip.compress(b"ok")[:10]) == ""
    assert offer_evidence.local_body(gzip.compress("норма".encode())) == "норма"


def test_cancelled_and_redemption_skip_fallback_and_hide_prior(monkeypatch):
    bond = _item(99, days=15)
    event_key = f"{bond['isin']}:{bond['offer_date']}"
    other_key = f"RU000OTHER:{bond['offer_date']}"
    calls: list[str] = []
    monkeypatch.setattr(offers, "_moex_put_date", lambda *a, **k: calls.append("put") or {})
    monkeypatch.setattr(offers, "_find_offer_notice", lambda *a, **k: calls.append("notice") or {})
    for offertype in ("Оферта (отменено)", "Оферта/Погашение"):
        calls.clear()
        prior_id = learning.save_idea(offers.advise(bond, {"new_rate": 24}, 15), "portfolio_alert")
        db.set_state(offers.MOEX_STATE_KEY, {
            event_key: {"seen": "2026-11-24", "info": {"kind": "put", "window_end": "2026-12-01"}},
            other_key: {"seen": "2026-11-24", "info": {"kind": "put"}},
        })
        monkeypatch.setattr(offers, "_get_json", lambda *a, offertype=offertype, **kw: _bondization([
            [bond["offer_date"], offertype],
        ]))
        assert prior_id in {card["id"] for card in db.get_visible_cards()}
        assert offers.run_offer_advisor([bond]) == 0
        assert calls == []
        assert db.get_visible_cards() == []
        stored = db.get_state(offers.MOEX_STATE_KEY)
        assert event_key not in stored
        assert other_key in stored


@pytest.mark.parametrize("opposite", ["Оферта (отменено)", "CALL", "Досрочное погашение"])
def test_disputed_offer_retracts_advice_and_blocks_fallback_until_resolved(monkeypatch, opposite):
    bond = _item(99, days=5)
    isin, day = bond["isin"], bond["offer_date"]
    event_key = f"{isin}:{day}"
    previous = offers.advise(bond, {"kind": "put"}, None)
    assert previous["action"] == offers.STAGE_SELL
    prior_id = learning.save_idea(previous, "portfolio_alert")
    db.set_state(offers.MOEX_STATE_KEY, {event_key: {"seen": "2026-11-24", "info": {"kind": "put"}}})
    rows = [[day, "Оферта"], [day, opposite]]
    monkeypatch.setattr(offers, "_get_json", lambda *a, **k: _bondization(rows))
    fallback = []
    monkeypatch.setattr(offers, "_moex_put_date", lambda *a: fallback.append("put") or {"kind": "put"})
    monkeypatch.setattr(offers, "_find_offer_notice", lambda *a: fallback.append("notice") or {})
    original = offers.offer_info
    info = offers.offer_info(isin, day)
    assert info["kind"] is None and info["conflict"]
    assert offers.run_offer_advisor([bond]) == 1
    assert event_key not in db.get_state(offers.MOEX_STATE_KEY)
    warning, = db.get_visible_cards()
    assert warning["id"] != prior_id and warning["action"] == offers.STAGE_DISPUTED
    assert "Прежняя рекомендация снята" in warning["reason"]
    assert not tg_notifier.tg_allowed(warning)
    assert not any(tg_notifier.tg_allowed(c) for c in db.get_unsent_telegram_ideas())
    assert offers.run_offer_advisor([bond]) == 0
    rows.clear()
    assert offers.run_offer_advisor([bond]) == 0 and not fallback
    assert [c["id"] for c in db.get_visible_cards()] == [warning["id"]]
    # Подтверждена только другая дата. Запрет на старый совет остаётся и при следующем сбое.
    monkeypatch.setattr(offers, "offer_info", lambda *a: {"authoritative_absence": True, "kind": None})
    assert offers.run_offer_advisor([bond]) == 0 and not fallback
    monkeypatch.setattr(offers, "offer_info", lambda *a: None)
    assert offers.run_offer_advisor([bond]) == 0 and not fallback
    monkeypatch.setattr(offers, "offer_info", original)
    rows.append([day, "Оферта (отменено)"])
    assert offers.run_offer_advisor([bond]) == 0 and not fallback
    assert not db.get_visible_cards() and not db.get_state(offers.DISPUTED_KEY)


_EVIDENCE_ISIN = "RU000A101234"
_EVENT = date(2026, 11, 30)
_OFFER = f"Выкуп {_EVIDENCE_ISIN} по требованию владельцев. Дата выкупа 30.11.2026. "
_VTB = "Окончание приёма поручений брокером ВТБ — 27 ноября 2026 г. до 16:00 МСК."


def test_disputed_broker_requires_exact_source_and_time():
    import offer_evidence as oe

    parse = lambda t: oe.parse_vtb(t, _EVIDENCE_ISIN, _EVENT)
    assert parse(_OFFER + _VTB) == {"deadline": "2026-11-27", "time": "16:00"}
    for body in [
        _OFFER.replace("30.11", "29.11") + _VTB,
        _OFFER.replace("Дата выкупа", "Дата публикации") + _VTB,
        _OFFER + _VTB + " RU000A101235",
        _OFFER + _VTB.replace("брокером ВТБ", "депозитарием ВТБ"),
        _OFFER + _VTB.replace("16:00 МСК", "16:00"),
        _OFFER + _VTB.replace("27 ноября", "1 декабря"),
        _OFFER + "ВТБ принимает поручения 20.11.2026 до 14:00 МСК, расчёты не позднее 25.11.2026.",
        _OFFER + "Оферта отменена. " + _VTB,
        _OFFER + _VTB + " ВТБ принимает поручения до 25.11.2026.",
    ]:
        assert not parse(body), body


def test_disputed_issuer_reads_original_body_and_rejects_mixed_releases():
    from contextlib import closing
    import disclosure_feed
    import gzip
    import offer_evidence as oe

    today = cu.today_msk()
    doc = (f"Приобретение {_EVIDENCE_ISIN} по требованию владельцев. "
           "Дата приобретения по требованию владельцев (30.11.2026). "
           "Период предъявления Биржевых облигаций к приобретению: с 24 ноября 2026 года по 27 ноября 2026 года. "
           "Код участника торгов MC1234567890.")
    def add(i, body):
        with closing(disclosure_feed._conn()) as conn, conn:
            conn.execute("INSERT INTO disclosures (msg_id,published,first_seen_at,title,url,body_gz) VALUES(?,?,?,?,?,?)",
                         (i, today.isoformat(), today.isoformat(), "Приобретение",
                          f"{disclosure_feed.HOST}/messages/{i}/buyback", gzip.compress(body.encode())))
    add(1, doc + " RU000A101235")
    add(2, doc.replace("30.11", "29.11"))
    assert not oe.issuer_evidence(_EVIDENCE_ISIN, _EVENT, today)
    add(3, doc)
    found = oe.issuer_evidence(_EVIDENCE_ISIN, _EVENT, today)
    assert (found["status"], found["window_start"], found["window_end"]) == ("put", "2026-11-24", "2026-11-27")
    add(4, _OFFER + "Оферта отменена.")
    assert oe.issuer_evidence(_EVIDENCE_ISIN, _EVENT, today)["status"] == "conflict"
    assert oe._issuer(_OFFER.replace("30.11.2026", "30.11.2026 перенесена на 05.12.2026"),
                      _EVIDENCE_ISIN, _EVENT, "u")["status"] == "conflict"


def test_disputed_verifies_links_not_model_claims_and_shares_budget(monkeypatch):
    import agent_brain
    import llm_providers
    import offer_evidence as oe

    url = "https://www.vtb.ru/personal/investicii/news/buyback/"
    downloads, searches = [], []
    def lookup(*args, **kw):
        searches.append(args[1])
        return {"status": "ok", "data": {"urls": [url, url, "https://www.vtb.ru.example.org/news/x",
                                                  "https://example.org/"], "deadline": "2026-11-26"}}
    monkeypatch.setattr(oe, "_document", lambda addr: downloads.append(addr) or _OFFER + _VTB)
    monkeypatch.setattr(agent_brain, "_call_llm_json_ex", lookup)
    monkeypatch.setattr(llm_providers, "available", lambda *a: True)
    monkeypatch.setattr(llm_usage, "budget_exceeded", lambda: False)
    for _ in range(2):
        data = offers._disputed_sources(_EVIDENCE_ISIN, _EVENT, cu.today_msk())
        assert data["broker"] == dict(deadline="2026-11-27", time="16:00", source=url)
    assert len(searches) == 1 and downloads == [url]
    monkeypatch.setattr(offers, "SEARCH_DAILY_LIMIT", 1)
    assert offers._find_offer_notice(_EVIDENCE_ISIN, _EVENT, cu.today_msk()) == {}
    assert len(searches) == 1
    monkeypatch.setattr(llm_providers, "available", lambda *a: False)
    assert not offers._disputed_sources(_EVIDENCE_ISIN, _EVENT, _EVENT)["broker"]


def test_disputed_deadline_one_alert_across_refresh_and_resolution(monkeypatch):
    bond = dict(_item(99, days=5, isin=_EVIDENCE_ISIN), quantity=10, currency="RUB", sec_type="bond")
    issuer = {"status": "put", "window_start": "2026-11-23", "window_end": "2026-11-29"}
    broker = {"deadline": "2026-11-27", "time": "16:00"}
    monkeypatch.setattr(offers, "_disputed_sources", lambda *a: {"issuer": issuer, "broker": broker})
    monkeypatch.setattr(offers, "offer_info", lambda *a: {"conflict": True})
    assert offers.run_offer_advisor([bond]) == 1
    card, = db.get_visible_cards()
    assert card["action"] == offers.STAGE_DEADLINE and tg_notifier.tg_allowed(card)
    assert "27.11.2026 до 16:00 МСК" in card["reason"]
    assert offers.run_offer_advisor([bond]) == 0
    assert tg_notifier.tg_allowed(card)  # после недоставки допускается повтор
    db.mark_ideas_tg_sent([card["id"]])
    broker["time"] = "15:00"
    assert offers.run_offer_advisor([bond]) == 1
    updated, = db.get_visible_cards()
    assert "15:00 МСК" in updated["reason"] and not tg_notifier.tg_allowed(updated)
    monkeypatch.setattr(offers, "offer_info", lambda *a: {"kind": "non_put"})
    offers.run_offer_advisor([bond])
    assert not db.get_visible_cards() and not db.get_state(offers.DISPUTED_KEY)


def test_disputed_never_substitutes_issuer_for_broker_or_posts_late(monkeypatch):
    bond = dict(_item(99, days=5, isin=_EVIDENCE_ISIN), quantity=1)
    ev = {"issuer": {"status": "put", "window_start": "2026-11-22", "window_end": "2026-11-27"}}
    card = offers._disputed_card(bond, _EVENT, cu.today_msk(), ev)
    assert "Срок эмитента" in card["reason"] and "ВТБ не подтверждён" in card["reason"]
    assert tg_notifier.tg_allowed(card)
    unknown = offers._disputed_card(bond, _EVENT, cu.today_msk(), {})
    assert unknown["action"] == offers.STAGE_DEADLINE and "Сроки не подтверждены" in unknown["reason"]
    assert offers._disputed_card(bond, _EVENT, date(2026, 11, 12), {})["action"] == offers.STAGE_DISPUTED
    monkeypatch.setattr(cu, "today_msk", lambda now=None: date(2026, 11, 27))
    assert not tg_notifier.tg_allowed(card)


def test_disputed_negated_cancellation_not_treated_as_cancelled():
    import offer_evidence as oe

    for phrase in ("Оферта не отменена.", "Выкуп не был отменён.", "Оферта отменена не была."):
        res = oe._issuer(_OFFER + phrase, _EVIDENCE_ISIN, _EVENT, "https://e-disclosure.azipi.ru/messages/1")
        assert res["status"] == "put", phrase
    assert oe._issuer(_OFFER + "Оферта отменена.", _EVIDENCE_ISIN, _EVENT, "u")["status"] == "cancelled"
    assert oe.parse_vtb(_OFFER + "Оферта не отменена. " + _VTB, _EVIDENCE_ISIN, _EVENT) == {
        "deadline": "2026-11-27", "time": "16:00",
    }


def test_disputed_last_day_msk_time_dedup_and_staleness_on_actual_send(monkeypatch):
    import app as app_module

    bond = dict(_item(99, days=5, isin=_EVIDENCE_ISIN), quantity=10, currency="RUB", sec_type="bond")
    db.save_portfolio([bond])
    ev_timed = {"broker": {"deadline": "2026-11-27", "time": "16:00"}}
    ev_notime = {"broker": {"deadline": "2026-11-27", "time": None}}
    monkeypatch.setattr(offers, "offer_info", lambda *a: {"conflict": True})

    # В последний день ДО подтверждённого времени ВТБ МСК — один шанс на отправку.
    monkeypatch.setattr(cu, "today_msk", lambda now=None: date(2026, 11, 27))
    monkeypatch.setattr(offers, "_now_msk", lambda: datetime(2026, 11, 27, 10, 0, tzinfo=cu.MSK))
    monkeypatch.setattr(offers, "_disputed_sources", lambda *a: ev_timed)
    assert offers.run_offer_advisor([bond]) == 1
    card, = db.get_visible_cards()
    assert card["action"] == offers.STAGE_DEADLINE and card["target"] == "контроль до 2026-11-27 16:00 МСК"

    sent_batches: list[list[dict]] = []
    monkeypatch.setattr(app_module, "send_telegram_digest", lambda items: (sent_batches.append(list(items)) or True, list(items)))
    assert app_module._send_unsent_to_telegram() is True
    assert len(sent_batches) == 1 and [c["id"] for c in sent_batches[0]] == [card["id"]]

    # Обновление текста в тот же день после фактической отправки не шлёт повторно.
    ev_timed["broker"]["time"] = "15:00"
    assert offers.run_offer_advisor([bond]) == 1
    assert app_module._send_unsent_to_telegram() is True
    assert len(sent_batches) == 1

    # Неотправленная карточка при фактической отправке ПОСЛЕ времени ВТБ МСК глохнет.
    db.init_db()
    with db.get_conn() as conn:
        conn.execute("DELETE FROM sent_ideas")
    db.save_portfolio([bond])
    ev_timed["broker"]["time"] = "16:00"
    assert offers.run_offer_advisor([bond]) == 1
    monkeypatch.setattr(offers, "_now_msk", lambda: datetime(2026, 11, 27, 16, 0, tzinfo=cu.MSK))
    assert offers._disputed_card(bond, _EVENT, date(2026, 11, 27), ev_timed)["action"] == offers.STAGE_DISPUTED
    assert app_module._send_unsent_to_telegram() is True
    assert len(sent_batches) == 1

    # В последний день при неизвестном времени ВТБ — молчим и при генерации, и при отправке.
    assert offers._disputed_card(bond, _EVENT, date(2026, 11, 27), ev_notime)["action"] == offers.STAGE_DISPUTED
    stale_card = offers._disputed_card(bond, _EVENT, date(2026, 11, 26), ev_notime)
    assert stale_card["action"] == offers.STAGE_DEADLINE and stale_card["target"] == "контроль до 2026-11-27"
    assert not tg_notifier.tg_allowed(stale_card)


def test_disputed_search_failure_keeps_ban_and_local_evidence(monkeypatch):
    from contextlib import closing
    import agent_brain
    import disclosure_feed
    import gzip
    import llm_providers

    today = cu.today_msk()
    doc = (_OFFER + "Период предъявления Биржевых облигаций к приобретению: с 24.11.2026 по 27.11.2026.")
    with closing(disclosure_feed._conn()) as conn, conn:
        conn.execute("INSERT INTO disclosures (msg_id,published,first_seen_at,title,url,body_gz) VALUES(?,?,?,?,?,?)",
                     (77, today.isoformat(), today.isoformat(), "Приобретение",
                      f"{disclosure_feed.HOST}/messages/77/buyback", gzip.compress(doc.encode())))
    monkeypatch.setattr(llm_providers, "available", lambda *a: True)
    monkeypatch.setattr(llm_usage, "budget_exceeded", lambda: False)
    monkeypatch.setattr(agent_brain, "_call_llm_json_ex", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("net")))
    monkeypatch.setattr(offers, "offer_info", lambda *a: {"conflict": True})

    bond = dict(_item(99, days=5, isin=_EVIDENCE_ISIN), quantity=5)
    assert offers.run_offer_advisor([bond]) == 1
    assert f"{_EVIDENCE_ISIN}:{_EVENT.isoformat()}" in (db.get_state(offers.DISPUTED_KEY) or {})
    card, = db.get_visible_cards()
    assert "В раскрытии эмитента указан выкуп" in card["reason"] and "24.11 по 27.11" in card["reason"]
