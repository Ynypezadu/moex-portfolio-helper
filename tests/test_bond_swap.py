"""Тесты раздела 9 (bond_swap): «Облигации недели» и «первые на вылет». Без сети, без нейросетей, без Telegram."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any

import pytest

import bond_picker as bp
import bond_swap as bs
import db
import fees
from test_bond_picker import GOOD_CARD, TODAY, ofz_row, row

TOTAL = 1_000_000.0


@pytest.fixture(autouse=True)
def _tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "bs.db")
    import agent_brain
    monkeypatch.setattr(bp, "fund_rate", lambda: 8.0)

    def _no_llm():
        raise RuntimeError("в тестах настоящая нейросеть запрещена")

    monkeypatch.setattr(agent_brain, "_client", _no_llm)
    import tg_notifier
    monkeypatch.setattr(tg_notifier, "TG_BOT_TOKEN", "")
    monkeypatch.delenv("BOND_SWAP_ENABLED", raising=False)
    # Тесты разделов 9.2 проверяют признаки и запреты на позициях по 10 тыс. ₽; правила 9.2а (порог пользы 500 ₽,
    # «откуда взять деньги») — отдельными тестами ниже (они возвращают настоящие значения)
    monkeypatch.setattr(fees, "MIN_NET_RUB", -1e9)
    monkeypatch.setattr(fees, "MIN_NET_RATIO", -1e9)
    monkeypatch.setattr(bs, "SOURCE_MAX", 0)
    yield


@pytest.fixture
def rules_92a(monkeypatch):
    monkeypatch.setattr(fees, "MIN_NET_RUB", 200.0)
    monkeypatch.setattr(fees, "MIN_NET_RATIO", 1.5)
    monkeypatch.setattr(bs, "MAX_INCOME_HORIZON_DAYS", 0)  # в сценариях Д расчёт Г отключён
    monkeypatch.setattr(bs, "SOURCE_MAX", 2)


@pytest.fixture
def min_sense(monkeypatch):
    """Настоящее правило «минимальный смысл» (fees.py): чистая выгода ≥ 1,5 × издержки и ≥ 200 ₽."""
    monkeypatch.setattr(fees, "MIN_NET_RUB", 200.0)
    monkeypatch.setattr(fees, "MIN_NET_RATIO", 1.5)


def prow(secid: str, **kw: Any) -> dict[str, Any]:
    """Бумага портфеля на доске: 15% к погашению через 2 года, дюрация 1 год, премия 0,5 п.п., цены 99,0/99,3."""
    base = dict(BID=99.0, OFFER=99.3, Y_EFFECTIVEYIELD=15.0, Y_DURATION=365.0, Y_GSPREADBP=50)
    base.update(kw)
    return row(secid, **base)


def hold(secid: str, qty: int = 10, value: float = 10_000.0, emitter: str | None = None, **kw: Any) -> dict[str, Any]:
    e = emitter or secid
    h = {"isin": secid, "secid": secid, "name": f"Бумага {secid}", "sec_type": "bond", "quantity": qty,
         "emitter_id": e, "group": f"e:{e}", "value": value}
    h.update(kw)
    return h


def pick(secid: str = "BEST", y: float = 19.0, rating: str = "A", kind: str = "corp", room: float = 50_000.0,
         cost: float = 10_000.0) -> dict[str, Any]:
    return {"secid": secid, "isin": secid, "name": f"Лучшая {secid}", "kind": kind, "rating": rating,
            "shown_yield": y, "yield_pct": y + 0.2, "accrued": 5.0, "group": f"e:{secid}" if kind == "corp" else f"ofz:{secid}", "room_rub": room,
            "cost_rub": cost, "quantity": 10, "price_limit": 99.5, "horizon_date": "2028-06-01", "has_put": False}


def facts(**kw: Any) -> dict[str, Any]:
    base = {"held": set(), "defaulted": set(), "alerts": set(), "recent": set(), "keeps": set(), "cards": {}, "ratings": {}}
    base.update(kw)
    return base


def run_eval(holdings, rows, picks, ratings=None, steps=None, liq=1_000_000.0, **fkw):
    cards = {h["isin"].upper(): dict(GOOD_CARD, EMITTER_ID=h["emitter_id"]) for h in holdings}
    cards.update(fkw.pop("cards", {}))
    by_group: dict[str, float] = {}
    for h in holdings:
        by_group[h["group"]] = by_group.get(h["group"], 0.0) + h["value"]
    ev = bs.evaluate(TODAY, holdings, rows, steps if steps is not None else {"A-": (4.5, 10)}, picks, TOTAL,
                     lambda g, c: by_group.get(g, 0.0),
                     facts(cards=cards, ratings={k.upper(): v for k, v in (ratings or {}).items()}, **fkw),
                     (lambda s, b: liq(s) if callable(liq) else liq))
    return ev


def verdict(ev, isin):
    return next(v for v in ev["rows"] if v["isin"] == isin)


def swapped(ev):
    return {v["isin"]: v["sign"] for v in ev["swaps"]}


# ---------------------------------------------------------------------------
# Признаки А–Г
# ---------------------------------------------------------------------------

def test_sign_A_issuer_over_limit_sells_only_excess():
    # Эмитент AA (базовый потолок 3% = 30 000 ₽, два потолка = 6%): 68 000 ₽ из 1 млн → излишек 38 000 ₽ → 39 шт.
    h = hold("P1", qty=68, value=68_000.0)
    ev = run_eval([h], [prow("P1", Y_GSPREADBP=400)], [pick()], ratings={"P1": "AA"})
    v = verdict(ev, "P1")
    assert v["sign"] == "А"
    assert v["sell_limit"] == pytest.approx(98.7)
    assert v["sell_qty"] == 39  # 38 000 / 997 = 38,11 → вверх, чтобы стало не больше 3%
    assert (68_000 - 39 * 997) / TOTAL <= 0.03
    assert v["pair"]["secid"] == "BEST"


def test_sign_A_picks_lowest_yield_issue_of_group():
    a = hold("P1", qty=40, value=40_000.0, emitter="E")
    b = hold("P2", qty=30, value=30_000.0, emitter="E")
    ev = run_eval([a, b], [prow("P1", Y_EFFECTIVEYIELD=17.0), prow("P2", Y_EFFECTIVEYIELD=15.0)], [pick()],
                  ratings={"P1": "AA", "P2": "AA"})
    assert swapped(ev) == {"P2": "А", "P1": "А"}
    assert verdict(ev, "P2")["sell_qty"] == 30
    assert verdict(ev, "P1")["sell_qty"] == 11


def test_sign_A_not_for_ofz_and_without_pair_still_listed():
    o = hold("SU26000", qty=100, value=100_000.0, name="ОФЗ 26000")
    h = hold("P1", qty=65, value=65_000.0)
    ev = run_eval([o, h], [ofz_row("SU26000", BID=99.0, OFFER=99.2), prow("P1")], [], ratings={"P1": "AA"})
    assert swapped(ev) == {"P1": "А"}
    assert verdict(ev, "P1")["pair"] is None
    assert "ОФЗ" in verdict(ev, "SU26000")["why"]
    assert "купить" not in bs.swap_line(verdict(ev, "P1"))


def test_sign_B_risk_not_paid():
    # A+, премия 0,5 < 1; продаваемая 15 + 0,3 = 15,3; лучшая 19,0 (A+ не хуже A? нет — нужна не хуже A+)
    ev = run_eval([hold("P1")], [prow("P1")], [pick(rating="AA", y=17.0)], ratings={"P1": "A+"})
    v = verdict(ev, "P1")
    assert v["sign"] == "Б" and v["gain"] == pytest.approx(17.0 - 15.3)
    assert v["sell_yield"] == pytest.approx(15.3)


def test_sign_B_not_for_AA_minus_or_premium_one(min_sense):
    ev = run_eval([hold("P1"), hold("P2")], [prow("P1"), prow("P2", Y_GSPREADBP=100)], [pick(rating="AAA", y=16.5)],
                  ratings={"P1": "AA-", "P2": "A"})
    assert "Б" not in verdict(ev, "P1")["signs"]   # AA− — не ниже AA−
    assert "Б" not in verdict(ev, "P2")["signs"]   # премия ровно 1 — не меньше 1
    assert swapped(ev) == {}


def test_sign_V_low_rating_without_premium():
    # BBB, премия 3 < медианы A− 4,5 → В; выигрыш 19 − 15,3 = 3,7 ≥ 1; пара с рейтингом не хуже BBB
    ev = run_eval([hold("P1")], [prow("P1", Y_GSPREADBP=300)], [pick(rating="A-")], ratings={"P1": "BBB"})
    assert swapped(ev) == {"P1": "В"}


def test_sign_V_no_rating_counts_and_needs_median():
    ev = run_eval([hold("P1")], [prow("P1", Y_GSPREADBP=300)], [pick(rating="A-")], ratings={"P1": ""})
    assert verdict(ev, "P1")["sign"] == "В"          # строка рейтинга есть, рейтинга нет
    ev = run_eval([hold("P1")], [prow("P1", Y_GSPREADBP=300)], [pick(rating="A-", y=16.0)], ratings={"P1": ""}, steps={})
    assert "В" not in verdict(ev, "P1")["signs"]   # медианы ступени A− нет — признак не проверить


def test_sign_V_premium_above_median_not_listed():
    ev = run_eval([hold("P1")], [prow("P1", Y_GSPREADBP=500)], [pick(rating="A-", y=16.5)], ratings={"P1": "BBB"})
    assert "В" not in verdict(ev, "P1")["signs"]


def test_sign_G_net_gain_without_separate_annual_threshold(min_sense):
    # Прибавка после налога < 2 п.п. оправдывает замену на большой позиции.
    picks = [pick(rating="AA", y=17.5, cost=30_000)]
    ev = run_eval([hold("P1", qty=30, value=30_000)], [prow("P1", Y_GSPREADBP=200)], picks, ratings={"P1": "AA"})
    assert swapped(ev) == {"P1": "Г"}
    assert ev["swaps"][0]["pair"]["net_benefit_rub"] > 200

    # Малая позиция с чистой выгодой < 100 ₽ (ниже пропорционального порога) не проходит.
    ev = run_eval([hold("P1")], [prow("P1", Y_GSPREADBP=200)], [pick(rating="AA", y=16.8, cost=30_000)], ratings={"P1": "AA"})
    assert swapped(ev) == {} and "пользы мало" in verdict(ev, "P1")["why"]



def test_income_swap_prefers_net_rubles_to_annual_yield(min_sense):
    # Первая покупка выше по доходности, вторая выигрывает за счёт узкого спреда.
    wide = {**pick("WIDE", y=21.0, rating="AA"), "bid": 98.0, "offer": 100.0}
    tight = {**pick("TIGHT", y=20.8, rating="AA"), "bid": 99.95, "offer": 100.0}
    ev = run_eval([hold("P1")], [prow("P1", Y_GSPREADBP=200)], [wide, tight], ratings={"P1": "AA"})
    assert ev["swaps"][0]["pair"]["isin"] == "TIGHT"
    assert ev["swaps"][0]["pair"]["net_benefit_rub"] > 400


def test_income_swaps_reserve_buy_lots_and_use_next_candidate(min_sense):
    holdings = [hold("P1", qty=35, value=35_000), hold("P2", qty=30, value=30_000)]
    rows = [prow("P1", BIDDEPTH=10, LOTSIZE=2, Y_GSPREADBP=200, Y_EFFECTIVEYIELD=13.0),
            prow("P2", BIDDEPTH=12, LOTSIZE=1, Y_GSPREADBP=200, Y_EFFECTIVEYIELD=14.0)]
    buy = {"bid": 99.8, "offer": 100.0, "duration_days": 365, "buy_lot_size": 2}
    first = {**pick("FIRST", y=23, rating="AA"), **buy, "best_offer_qty": 12}
    second = {**pick("SECOND", y=21, rating="AA"), **buy, "best_offer_qty": 8}
    ev = bs.evaluate(
        TODAY, holdings, rows, {}, [], TOTAL, lambda *_: 0,
        facts(ratings={"P1": "AA", "P2": "AA"}, cards={"P1": GOOD_CARD, "P2": GOOD_CARD}),
        lambda *_: 1_000_000, rotation_ctx={"rotation_fund_rate": lambda: 10.0}, income_picks=[first, second],
    )
    assert [(v["isin"], v["pair"]["isin"]) for v in ev["swaps"]] == [("P1", "FIRST"), ("P2", "SECOND")]
    assert [v["pair"]["quantity"] for v in ev["swaps"]] == [12, 8]
    assert ev["swaps"][0]["sell_qty"] == 14
    assert all(v["pair"]["cost_rub"] <= v["proceeds"] for v in ev["swaps"])


def test_sign_G_pair_rating_must_not_be_worse():
    ev = run_eval([hold("P1")], [prow("P1", Y_GSPREADBP=200)], [pick(rating="A", y=19.0)], ratings={"P1": "AA"})
    assert swapped(ev) == {} and "рейтингом не хуже" in verdict(ev, "P1")["why"]
    # ОФЗ — не хуже никого
    ev = run_eval([hold("P1")], [prow("P1", Y_GSPREADBP=200)], [pick("OFZ", kind="ofz", y=17.8, room=float("inf"))],
                  ratings={"P1": "AAA"})
    assert swapped(ev) == {"P1": "Г"}


def test_B_and_V_may_lose_up_to_point_three_after_tax_if_rating_strictly_higher():
    ev = run_eval([hold("P1")], [prow("P1")], [pick(rating="AA", y=15.0)], ratings={"P1": "A"})   # −0,3 до налога, −0,26 после
    assert swapped(ev) == {"P1": "Б"}
    ev = run_eval([hold("P1")], [prow("P1")], [pick(rating="AA", y=14.9)], ratings={"P1": "A"})   # −0,4 → −0,35 после налога
    assert swapped(ev) == {} and "потеря доходности" in verdict(ev, "P1")["why"]
    ev = run_eval([hold("P1")], [prow("P1")], [pick(rating="A", y=19.0)], ratings={"P1": "A"})    # рейтинг тот же — ради риска не меняем
    assert swapped(ev) == {"P1": "Г"}  # Рейтинг тот же, финансовая замена проверяется отдельно.
    ev = run_eval([hold("P1")], [prow("P1")], [pick("OFZ", kind="ofz", y=16.0, room=float("inf"))], ratings={"P1": "A"})
    assert swapped(ev) == {"P1": "Б"}   # ОФЗ выше любой корпоративной


def test_horizon_six_months_counted_in_days():
    # ровно 183 дня до погашения — запрет; на день больше — можно
    for days, banned in ((183, True), (184, False)):
        horizon = TODAY + timedelta(days=days)
        row = prow("P1", MATDATE=horizon.isoformat())
        out = bs.bans({"isin": "P1", "name": "x"}, row, dict(GOOD_CARD), TODAY, facts())
        assert any("не больше 6 мес" in b for b in out) == banned


def test_sell_yield_in_favour_of_not_selling():
    r = prow("P1", Y_EFFECTIVEYIELD=15.0, Y_DURATION=182.5)
    assert bs.sell_yield(r) == pytest.approx(15.6)   # +0,3 / 0,5 года
    assert bs.sell_yield(prow("P1", Y_DURATION=None)) is None


# ---------------------------------------------------------------------------
# Запреты
# ---------------------------------------------------------------------------

BAD_B = dict(ratings={"P1": "A"})


def _banned(ev, word):
    v = verdict(ev, "P1")
    return v["sign"] is None and v not in ev["swaps"] and word in v["why"]


@pytest.mark.parametrize("fkw, word", [
    ({"held": {"P1"}}, "держу после дефолта"),
    ({"defaulted": {"P1"}}, "дефолт"),
    ({"alerts": {"P1"}}, "тревога"),
    ({"recent": {"P1"}}, "по подбору"),
    ({"keeps": {"P1"}}, "Оставляю"),
    ({"cards": {"P1": dict(GOOD_CARD, HASDEFAULT="1")}}, "дефолт"),
])
def test_bans_from_facts(fkw, word):
    ev = run_eval([hold("P1")], [prow("P1")], [pick(rating="AA")], **BAD_B, **fkw)
    assert _banned(ev, word)


@pytest.mark.parametrize("changes, word", [
    ({"BID": 79.0, "OFFER": 79.5}, "цена"),
    ({"MATDATE": (TODAY + timedelta(days=150)).isoformat()}, "6 мес"),
    ({"BID": None}, "нет заявки на покупку"),
    ({"BID": 98.0, "OFFER": 99.3}, "разница цен"),
    ({"OFFER": None}, "разница цен неизвестна"),
])
def test_bans_from_board(changes, word):
    ev = run_eval([hold("P1")], [prow("P1", **changes)], [pick(rating="AA")], **BAD_B)
    assert _banned(ev, word)


def test_ban_turnover_and_unknown_turnover():
    ev = run_eval([hold("P1")], [prow("P1")], [pick(rating="AA")], liq=299_000.0, **BAD_B)
    assert _banned(ev, "оборот")
    ev = run_eval([hold("P1")], [prow("P1")], [pick(rating="AA")], liq=lambda s: None, **BAD_B)
    assert _banned(ev, "оборот неизвестен")


def test_turnover_asked_only_for_listed_candidates(min_sense):
    asked = []
    run_eval([hold("P1"), hold("P2")], [prow("P1"), prow("P2", Y_GSPREADBP=300)], [pick(rating="AA", y=16.5)],
             ratings={"P1": "A", "P2": "AA"}, liq=lambda s: asked.append(s) or 1e6)
    assert asked == ["P1"]   # Пара Г не окупается — к бирже не ходим


def test_ban_not_on_board_and_ofz():
    ev = run_eval([hold("P1")], [], [pick(rating="AA")], **BAD_B)
    assert _banned(ev, "основной доске")
    ev = run_eval([hold("SU1", name="ОФЗ 1")], [ofz_row("SU1", BID=90.0, OFFER=90.2)], [pick(rating="AA")])
    assert "ОФЗ" in verdict(ev, "SU1")["why"]


@pytest.mark.parametrize("changes", [
    {"BONDTYPE": "Облигация с плавающим купоном", "COUPON_DETAILS": "Ключевая ставка"},
    {"FACEVALUE_TYPE": "Индексированный"},
    {"FACEUNIT": "USD"},
])
def test_floaters_linkers_currency_not_for_B_V_G_but_A(changes):
    ev = run_eval([hold("P1")], [prow("P1", **changes)], [pick(rating="AA")], **BAD_B)
    assert verdict(ev, "P1")["sign"] is None and "не применимы" in verdict(ev, "P1")["why"]
    ev = run_eval([hold("P1", qty=70, value=70_000.0)], [prow("P1", **changes)], [pick(rating="AA")], **BAD_B)
    assert swapped(ev) == {"P1": "А"}


def test_amortized_not_for_B_V_G():
    ev = run_eval([hold("P1")], [prow("P1")], [pick(rating="AA")], cards={"P1": dict(GOOD_CARD, AMORTBOND="1")}, **BAD_B)
    assert verdict(ev, "P1")["sign"] is None and "амортизируемая" in verdict(ev, "P1")["why"]


def test_eurobond_not_for_B_V_G():
    ev = run_eval([hold("P1", sec_type="eurobond")], [prow("P1")], [pick(rating="AA")], **BAD_B)
    assert verdict(ev, "P1")["sign"] is None


# ---------------------------------------------------------------------------
# Пары, лимит 5%, сортировка, цена «не дешевле»
# ---------------------------------------------------------------------------

def test_pair_respects_issuer_limit_after_swap():
    # Продаём ≈9 870 ₽; у лучшей до потолка 5 000 (продажа и оплачивает её покупку, её саму не вычитаем, 13.11)
    # → не помещается, берём вторую
    p1, p2 = pick("B1", y=19.0, rating="AA", room=5_000.0), pick("B2", y=18.0, rating="AA", room=50_000.0)
    ev = run_eval([hold("P1")], [prow("P1")], [p1, p2], ratings={"P1": "A"})
    assert verdict(ev, "P1")["pair"]["secid"] == "B2" and verdict(ev, "P1")["pair"]["no"] == 2
    ev = run_eval([hold("P1")], [prow("P1")], [pick("B1", rating="AA", room=5_000.0)], ratings={"P1": "A"})
    assert swapped(ev) == {} and "потолка эмитента" in verdict(ev, "P1")["why"]


def test_pair_room_shared_between_swaps():
    # Две продажи по ≈9 870 ₽, у единственной пары места на 15 000 → вторая без пары и выпадает
    ev = run_eval([hold("P1"), hold("P2")], [prow("P1"), prow("P2", Y_EFFECTIVEYIELD=14.0)],
                  [pick("B1", rating="AA", room=15_000.0)], ratings={"P1": "A", "P2": "A"})
    assert len(ev["swaps"]) == 1 and ev["swaps"][0]["isin"] == "P2"   # у P2 выигрыш больше
    assert "потолка эмитента" in verdict(ev, "P1")["why"]


def test_sorting_risk_limit_does_not_hide_income_swaps():
    holds = [hold("G1"), hold("B1"), hold("B2"), hold("V1"), hold("A1", qty=70, value=70_000.0)]
    rows = [prow("G1", Y_GSPREADBP=200, Y_EFFECTIVEYIELD=13.0), prow("B1"), prow("B2", Y_EFFECTIVEYIELD=14.0),
            prow("V1", Y_GSPREADBP=300, Y_EFFECTIVEYIELD=12.0), prow("A1", Y_GSPREADBP=200)]
    ev = run_eval(holds, rows, [pick(rating="AA", y=19.0, room=500_000.0)],
                  ratings={"G1": "AA", "B1": "A", "B2": "A", "V1": "BBB", "A1": "AA"})
    assert [(v["isin"], v["sign"]) for v in ev["swaps"]] == [
        ("A1", "А"), ("B2", "Б"), ("B1", "Б"), ("V1", "Г"), ("G1", "Г"),
    ]


def test_price_not_cheaper_is_bid_minus_03():
    ev = run_eval([hold("P1")], [prow("P1", BID=98.555, OFFER=98.9)], [pick(rating="AA")], ratings={"P1": "A"})
    assert verdict(ev, "P1")["sell_limit"] == pytest.approx(98.26)   # 98,255 → вверх до 98,26


# ---------------------------------------------------------------------------
# Текст и правило «не слать повтор»
# ---------------------------------------------------------------------------

def _week_picks():
    return [dict(pick("ECO", y=19.8), name="ЭкоНив1Р01", quantity=10, price_limit=97.2, horizon_date="2029-02-28"),
            dict(pick("IFB", y=20.0, rating="A-"), name="iФабрик1Р1", quantity=10, price_limit=98.3, horizon_date="2028-08-10")]


def test_weekly_text_format_and_no_vague_words():
    picks = _week_picks()
    picks[1]["rating"] = "A+"
    ev = run_eval([hold("P1", qty=24, value=23_800.0), hold("A1", qty=70, value=70_000.0)],
                  [prow("P1"), prow("A1", Y_GSPREADBP=200)], picks, ratings={"P1": "A", "A1": "AA"})
    text = bs.weekly_text(picks, ev["swaps"])
    lines = text.splitlines()
    assert lines[0] == "💼 Облигации"
    assert lines[1] == "Купить:"
    assert lines[2] == "1. «ЭкоНив1Р01» — 10 шт. не дороже 97,2%. Около 19,8% после налога 13% до 28.02.2029, рейтинг A."
    assert lines[3] == "2. «iФабрик1Р1» — 10 шт. не дороже 98,3%. Около 20% после налога 13% до 10.08.2028, рейтинг A+." or \
        lines[3] == "2. «iФабрик1Р1» — 10 шт. не дороже 98,3%. Около 20,0% после налога 13% до 10.08.2028, рейтинг A+."
    assert lines[4] == "Что продать:"
    assert "эмитента 7,0% портфеля (выше двух пределов по 3%) — сократить до предела 3%: продать 41 шт. не дешевле 98,7% и купить №1" in text
    assert "«Бумага P1» (24 шт., ≈23 900 ₽): даёт около 13,3%, почти как ОФЗ. Продать не дешевле 98,7% и купить №2 — плюс около 4,0% годовых после налога 13%." in text
    assert "п.п." not in text and "Налог с продажи" not in text and "потолк" not in text
    for word in ("рассмотр", "подума", "присмотр", "изучите"):
        assert word not in text.lower()


def test_weekly_text_without_swaps():
    text = bs.weekly_text(_week_picks(), [])
    assert "вылет" not in text and "Налог" not in text


def test_should_send_repeat_rule():
    sig = {"picks": ["A", "B"], "swaps": [["P1", "Б"]]}
    assert bs.should_send(TODAY, sig, None)
    last = {"date": (TODAY - timedelta(days=7)).isoformat(), "sig": sig}
    assert not bs.should_send(TODAY, sig, last)                                    # то же, что неделю назад
    assert bs.should_send(TODAY, {**sig, "swaps": [["P1", "В"]]}, last)            # признак сменился
    assert bs.should_send(TODAY, {**sig, "picks": ["A", "C"]}, last)               # тройка сменилась
    assert not bs.should_send(TODAY, sig, {**last, "date": (TODAY - timedelta(days=21)).isoformat()})
    assert bs.should_send(TODAY, sig, {**last, "date": (TODAY - timedelta(days=28)).isoformat()})  # раз в месяц
    assert not bs.should_send(TODAY, {"picks": [], "swaps": []}, None)             # действия нет — не шлём


def test_week_day_is_buy_day(monkeypatch):
    holidays = {date(2026, 11, 26)}
    monkeypatch.setattr(bp, "is_trading_day", lambda d: d.weekday() < 5 and d not in holidays)
    assert bs.is_week_day(date(2026, 11, 11))          # 11-е
    assert not bs.is_week_day(date(2026, 11, 9))       # понедельник — больше не «день недели»
    assert not bs.is_week_day(date(2026, 11, 26))      # праздник
    assert bs.is_week_day(date(2026, 11, 27))          # 26-е праздник → следующий торговый день
    assert not bs.is_week_day(date(2026, 11, 28))      # суббота


def test_decide_marks_low_money():
    money = {"report_date": "2026-11-10", "free_rub": 4_000.0, "purchases_rub": 0, "shorts_reserve_rub": 0}
    assert bp.decide(TODAY, money, [], None)["low"]
    assert not bp.decide(TODAY, {**money, "free_rub": 50_000.0}, [], None).get("low")
    assert bp.decide(TODAY, {**money, "report_date": "2026-10-01"}, [], None)["low"]


def test_switch_off_by_default():
    assert not bs.enabled()
    assert bs.run() == {"status": "off"}


def test_assemble_per_bond_ten_thousand():
    rows = [row(f"C{i}", Y_GSPREADBP=300 + i * 10, Y_EFFECTIVEYIELD=17.0 + i) for i in range(6)]
    from test_bond_picker import ctx, uni
    sel = bp.select(rows, [uni(r) for r in rows], ctx(), log=lambda *_: None)
    fin = bp.assemble(sel, 0.0, ctx(), None, log=lambda *_: None, per_bond_rub=bs.WEEK_PER_BOND_RUB)
    assert len(fin["picks"]) == 3
    assert all(p["quantity"] == 9 for p in fin["picks"])   # 10 000 / (993 + 10) / 1,002 = 9,96


# ---------------------------------------------------------------------------
# Запуск: сохранение выдачи и отправка
# ---------------------------------------------------------------------------

def _fake_run(monkeypatch, picks, swaps, low=True, week_day=True):
    """Подменяем сеть: prepare/assemble/evaluate — готовые ответы."""
    monkeypatch.setenv("BOND_SWAP_ENABLED", "1")
    monkeypatch.setattr(bp, "is_trading_day", lambda d: True)
    monkeypatch.setattr(bs, "is_week_day", lambda d: week_day)
    monkeypatch.setattr(bp, "money_inputs", lambda *a, **k: {"flows": [], "purchases_rub": 0.0, "shorts_value_rub": 0.0,
                                                              "excluded": set()})
    monkeypatch.setattr(bp, "decide", lambda *a, **k: {"run": not low, "low": low})
    monkeypatch.setattr(bp, "prepare", lambda *a, **k: {"status": "ok", "ctx": {"port": [], "portfolio_total": TOTAL,
                                                                                 "group_value": lambda g, c: 0.0},
                                                       "sel": {"steps": {}}, "board_rows": [prow("LIVE", TRADINGSTATUS="T")]})
    monkeypatch.setattr(bp, "assemble", lambda *a, **k: {"picks": picks, "scouted": []})

    def evaluate(*args, pick_for_sales, **kwargs):
        pick_for_sales(bs.fixed_swaps(swaps))
        return {"rows": [], "swaps": swaps}

    monkeypatch.setattr(bs, "evaluate", evaluate)
    queued = []
    import tg_notifier
    monkeypatch.setattr(tg_notifier, "send_telegram_text", lambda t, **kw: queued.append(t) or True)
    return queued


def _swap_item():
    v = {"isin": "P1", "secid": "P1", "name": "Бумага P1", "sign": "Б", "qty": 24.0, "sell_qty": 24, "sell_limit": 98.7,
         "proceeds": 23_600.0, "sell_yield": 15.3, "premium": 0.5, "rating": "A", "accrued": 10.0, "group_share": 0.024,
         "gain": 3.7, "pair": dict(_week_picks()[0], no=1)}
    return v


def test_run_saves_once_and_sends_on_week_day_only_when_changed(monkeypatch):
    db.init_db()
    # Письмо bond_swap уходит только по выгодной замене «Г» и без отдельного списка покупок:
    # покупки даёт единый подбор, а бумага замены названа прямо в строке продажи.
    swap = _swap_item()
    swap["sign"] = "Г"
    swap["pair"] = {**swap["pair"], "net_benefit_rub": 300.0}
    queued = _fake_run(monkeypatch, _week_picks(), [swap])
    now = datetime(2026, 11, 16, 12, 0, tzinfo=timezone.utc)
    r = bs.run(value_fn=lambda p: 0.0, now=now, scout=False, liquidity_fn=lambda s, b: 1e6)
    assert r["status"] == "ok" and r.get("sent") and len(queued) == 1 and "Купить:" not in queued[0]
    rows = db.get_bond_picks()
    assert [x["kind"] for x in rows] == ["week", "week", "swap"]
    assert rows[2]["details"]["pair"]["no"] == 1 and rows[2]["details"]["gain_pp"] == pytest.approx(3.7)
    # Через неделю то же самое: не шлём и строк не дублируем
    r = bs.run(value_fn=lambda p: 0.0, now=now + timedelta(days=7), scout=False, liquidity_fn=lambda s, b: 1e6)
    assert not r.get("sent") and len(queued) == 1 and len(db.get_bond_picks()) == 3
    view = bs.site_view(now + timedelta(days=7))
    assert len(view["picks"]) == 2 and len(view["swaps"]) == 1


def test_run_after_upload_refreshes_view_without_sending_or_resetting_sells(monkeypatch):
    """Уведомления и отметки об их отправке принадлежат плановому прогону."""
    db.init_db()
    sell = {**_swap_item(), "sign": "Е", "pair": None, "fixed": ("Е", "тест")}
    queued = _fake_run(monkeypatch, _week_picks(), [sell], low=True, week_day=True)
    r = bs.run(value_fn=lambda p: 0.0, scout=False, liquidity_fn=lambda s, b: 1e6, ignore_trading_hours=True, queue_week=False)
    assert not r.get("sent") and not r.get("sells_sent")
    assert not queued and db.get_state(bs.STATE_SELLS_SENT) is None
    assert len(bs.site_view()["picks"]) == 2                      # сайт обновлён
    assert db.get_state(bs.STATE_SENT) is None                    # «неделя» не помечена отправленной
    # вечерний прогон: срочная «Е» идёт короткой «на вылет», без отдельного списка покупок (его даёт единый подбор)
    r = bs.run(value_fn=lambda p: 0.0, scout=False, liquidity_fn=lambda s, b: 1e6)
    assert not r.get("sent") and r.get("sells_sent") and len(queued) == 1
    assert queued[0].startswith("💼 Облигации: новые на продажу") and "Купить:" not in queued[0]


def test_after_upload_job_calls_swap_without_week_queue(monkeypatch):
    import app
    seen = {}
    monkeypatch.setattr(app.bond_swap, "run", lambda **kw: seen.update(kw) or {"status": "ok"})
    app._bond_swap_after_upload()
    assert seen == {"ignore_trading_hours": True, "queue_week": False}


def test_run_does_not_send_when_money_mode_or_not_week_day(monkeypatch):
    db.init_db()
    queued = _fake_run(monkeypatch, _week_picks(), [], low=False)
    bs.run(value_fn=lambda p: 0.0, scout=False, liquidity_fn=lambda s, b: 1e6)
    assert queued == [] and bs.site_view() and len(bs.site_view()["picks"]) == 2   # сайт всё равно обновлён
    queued = _fake_run(monkeypatch, _week_picks(), [], low=True, week_day=False)
    bs.run(value_fn=lambda p: 0.0, scout=False, liquidity_fn=lambda s, b: 1e6)
    assert queued == []


def test_dry_run_writes_nothing(monkeypatch):
    db.init_db()
    queued = _fake_run(monkeypatch, _week_picks(), [_swap_item()])
    r = bs.run(dry=True, value_fn=lambda p: 0.0, scout=False, liquidity_fn=lambda s, b: 1e6)
    assert r["status"] == "ok" and queued == [] and db.get_bond_picks() == [] and db.get_state(bs.STATE_VIEW) is None


# ---------------------------------------------------------------------------
# Сайт: «Продал» (с отменой) и «Оставляю»
# ---------------------------------------------------------------------------

def test_site_sold_cancel_keep(monkeypatch):
    from fastapi.testclient import TestClient
    import app as app_module
    # Дата заморожена: выдача сохранена на TODAY, а сайт скрывает карточки старше 3 дней от «сегодня» (SITE_STALE_DAYS) —
    # без этого тест проходил только в первые дни после 12.11.2026
    monkeypatch.setattr(bp, "today_msk", lambda now=None: TODAY)
    monkeypatch.setattr(app_module, "auth_dependency", lambda request: None)
    client = TestClient(app_module.app)
    db.save_portfolio([{"isin": "P1", "name": "Бумага P1", "sec_type": "bond", "quantity": 24, "currency": "RUB",
                        "report_price": 99.0, "nominal": 1000, "value_rub": 23_760.0, "secid": "P1"}])
    db.set_state("account", {"cash_rub": 1_000, "report_date": "2026-11-10"})
    bs.save_view(TODAY, _week_picks(), [_swap_item()], "текст", {"free_rub": 1_000})
    sid = next(r["id"] for r in db.get_bond_picks() if r["kind"] == "swap")
    wid = next(r["id"] for r in db.get_bond_picks() if r["kind"] == "week")

    assert client.post(f"/api/bond-picks/{sid}/bought", headers={"X-Requested-With": "XMLHttpRequest"}, json={"quantity": 1}).status_code == 404  # не та кнопка
    assert client.post(f"/api/bond-picks/{wid}/sold", headers={"X-Requested-With": "XMLHttpRequest"}, json={"quantity": 1}).status_code == 404
    r = client.post(f"/api/bond-picks/{sid}/sold", headers={"X-Requested-With": "XMLHttpRequest"}, json={"quantity": "10", "price": "98,8"})
    assert r.status_code == 200, r.text
    assert {p["isin"]: p["quantity"] for p in db.get_portfolio()}["P1"] == 14
    assert client.post(f"/api/bond-picks/{sid}/sold", headers={"X-Requested-With": "XMLHttpRequest"}, json={"quantity": 1}).status_code == 409
    assert client.post(f"/api/bond-picks/{sid}/cancel", headers={"X-Requested-With": "XMLHttpRequest"}).status_code == 200
    assert {p["isin"]: p["quantity"] for p in db.get_portfolio()}["P1"] == 24

    # Продал всё → строки нет; отмена возвращает строку
    assert client.post(f"/api/bond-picks/{sid}/sold", headers={"X-Requested-With": "XMLHttpRequest"}, json={"quantity": "24"}).status_code == 200
    assert "P1" not in {p["isin"] for p in db.get_portfolio()}
    assert client.post(f"/api/bond-picks/{sid}/cancel", headers={"X-Requested-With": "XMLHttpRequest"}).status_code == 200
    assert {p["isin"]: p["quantity"] for p in db.get_portfolio()}["P1"] == 24

    # Продал, потом загрузили отчёт — отмена портфель не трогает
    assert client.post(f"/api/bond-picks/{sid}/sold", headers={"X-Requested-With": "XMLHttpRequest"}, json={"quantity": "4"}).status_code == 200
    db.save_portfolio([{"isin": "P1", "name": "Бумага P1", "sec_type": "bond", "quantity": 20, "currency": "RUB",
                        "value_rub": 19_800.0, "secid": "P1"}])
    assert client.post(f"/api/bond-picks/{sid}/cancel", headers={"X-Requested-With": "XMLHttpRequest"}).status_code == 200
    assert {p["isin"]: p["quantity"] for p in db.get_portfolio()}["P1"] == 20

    # «Оставляю»: 90 дней (Б); отмена снимает
    # Добавляем справочную строку единого подбора (kind='showcase'), чтобы проверить кнопку «✕ Не предлагать» в HTML
    db.save_bond_picks([{
        "run_id": "sh_ui", "kind": "showcase", "isin": "RU000SH1", "secid": "SH1", "name": "Лучшая SH1",
        "emitter_id": "E1", "quantity": 10, "price_limit": 99.5, "cost_rub": 10_000.0, "yield_pct": 18.0,
        "premium_pp": 2.0, "rating": "AA", "mmf_rate": 14.0, "free_rub": 1_000.0, "text": "",
        "details": {"showcase": True, "ceiling_rub": 10_000.0, "kind": "corp"},
    }])
    r = client.post(f"/api/bond-picks/{sid}/keep", headers={"X-Requested-With": "XMLHttpRequest"})
    assert r.status_code == 200 and r.json()["until"] == (bp.today_msk() + timedelta(days=90)).isoformat()
    assert "P1" in db.get_swap_keeps(bp.today_msk().isoformat())
    html = client.get("/").text
    # После «Оставляю» блок продаж скрывается, а справочные строки единого подбора остаются
    assert 'id="bond-swap"' not in html and 'id="bond-sell"' not in html
    assert "✕ Не предлагать" in html and "✕ Отказался" not in html and "✅ Купил" not in html and 'class="size-input bond-qty' not in html
    assert client.post(f"/api/bond-picks/{sid}/cancel", headers={"X-Requested-With": "XMLHttpRequest"}).status_code == 200
    assert "P1" not in db.get_swap_keeps(bp.today_msk().isoformat())


def test_keep_for_sign_A_is_30_days(monkeypatch):
    from fastapi.testclient import TestClient
    import app as app_module
    monkeypatch.setattr(app_module, "auth_dependency", lambda request: None)
    client = TestClient(app_module.app)
    db.init_db()
    bs.save_view(TODAY, [], [dict(_swap_item(), sign="А", pair=None, gain=None)], "текст", {})
    sid = db.get_bond_picks()[0]["id"]
    r = client.post(f"/api/bond-picks/{sid}/keep", headers={"X-Requested-With": "XMLHttpRequest"})
    assert r.json()["until"] == (bp.today_msk() + timedelta(days=30)).isoformat()


def test_recent_pick_purchase_fact():
    db.init_db()
    ids = db.save_bond_picks([{"run_id": "r", "kind": "week", "isin": "P1", "secid": "P1", "name": "x", "quantity": 1,
                               "price_limit": 99.0, "details": {}}])
    db.set_bond_pick_status(ids[0], "bought", 1, 99.0)
    assert "P1" in bs.gather_facts(bp.today_msk())["recent"]


# ---------------------------------------------------------------------------
# По аудиту помощника 13.11
# ---------------------------------------------------------------------------

def test_rating_not_collected_is_not_no_rating():
    ev = run_eval([hold("P1")], [prow("P1", Y_GSPREADBP=300)], [pick(rating="A-")], ratings={})
    v = verdict(ev, "P1")
    assert v["sign"] is None and "рейтинг не собран" in v["why"]
    # При неизвестном рейтинге берём консервативный потолок 1%: 1,5% <= 2×1% не трогаем, 3% > 2% — «А»
    ev15 = run_eval([hold("P1", qty=15, value=15_000.0)], [prow("P1")], [pick()], ratings={})
    assert swapped(ev15) == {}
    ev3 = run_eval([hold("P1", qty=30, value=30_000.0)], [prow("P1")], [pick()], ratings={})
    assert swapped(ev3) == {"P1": "А"}
    assert verdict(ev3, "P1")["base_cap"] == pytest.approx(0.01)


def test_sell_yield_pad_covers_gap_to_exchange_price():
    # Биржа считала доходность по 100,5, продаём не дешевле 99,6 − 0,3 = 99,3 → запас 1,2 п.п. на 0,5 года
    r = prow("P1", Y_PRICE=100.5, BID=99.6, OFFER=99.9, Y_DURATION=182.5)
    assert bs.sell_yield(r) == pytest.approx(15.0 + 1.2 / 0.5)
    assert bs.sell_yield(prow("P1", Y_PRICE=None)) is None


def test_sign_A_counts_only_bonds_of_issuer():
    stock = {"isin": "STK", "secid": "STK", "name": "Акция", "sec_type": "stock", "quantity": 100,
             "emitter_id": "P1", "group": "e:P1", "value": 65_000.0}
    ev = run_eval([stock, hold("P1", qty=5, value=5_000.0)], [prow("P1")], [pick()], ratings={"P1": "AA"})
    assert "А" not in verdict(ev, "P1")["signs"] and verdict(ev, "P1")["group_share"] == pytest.approx(0.005)


def test_missing_card_is_ban_and_empty_default_flag_is_ban():
    h = hold("P1", qty=70, value=70_000.0)
    by_group = {h["group"]: h["value"]}
    ev = bs.evaluate(TODAY, [h], [prow("P1")], {"A-": (4.5, 10)}, [pick()], TOTAL, lambda g, c: by_group.get(g, 0.0),
                     facts(cards={}, ratings={"P1": "AA"}), lambda s, b: 1e6)
    assert verdict(ev, "P1")["sign"] is None and "нет карточки" in verdict(ev, "P1")["why"]
    ev = run_eval([h], [prow("P1")], [pick()], ratings={"P1": "AA"}, cards={"P1": dict(GOOD_CARD, HASDEFAULT=None)})
    assert "дефолт" in verdict(ev, "P1")["why"]


def test_signature_ignores_order():
    a = bs.signature([{"secid": "A"}, {"secid": "B"}], [{"isin": "P2", "sign": "Г"}, {"isin": "P1", "sign": "Б"}])
    b = bs.signature([{"secid": "B"}, {"secid": "A"}], [{"isin": "P1", "sign": "Б"}, {"isin": "P2", "sign": "Г"}])
    assert a == b


def test_money_card_not_replaced_by_week_rows():
    db.init_db()
    db.save_bond_picks([{"run_id": "money", "kind": "pick", "isin": "M1", "secid": "M1", "name": "Деньги", "quantity": 5,
                         "price_limit": 99.0, "cost_rub": 5_000, "yield_pct": 18.0, "free_rub": 40_000, "text": "💰",
                         "details": {}}])
    bs.save_view(TODAY, _week_picks(), [_swap_item()], "💼", {"free_rub": 40_000})
    view = bp.site_view()
    assert view["text"] == "💰" and [i["name"] for i in view["items"]] == ["Деньги"]


def test_cancel_old_sale_after_later_full_sale_returns_only_its_pieces():
    db.save_portfolio([{"isin": "P1", "name": "Бумага P1", "sec_type": "bond", "quantity": 10, "currency": "RUB",
                        "value_rub": 10_000.0, "secid": "P1"}])
    u1 = db.sell_portfolio_bond("P1", 4)
    db.sell_portfolio_bond("P1", 6)
    assert "P1" not in {p["isin"] for p in db.get_portfolio()}
    assert db.unsell_portfolio_bond(u1)
    row = {p["isin"]: p for p in db.get_portfolio()}["P1"]
    assert row["quantity"] == 4 and row["value_rub"] == pytest.approx(4_000.0)


def test_site_view_hidden_when_stale():
    db.init_db()
    bs.save_view(TODAY, _week_picks(), [], "💼", {})
    now = datetime.combine(TODAY, datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=12)
    assert bs.site_view(now)
    assert bs.site_view(now + timedelta(days=4)) is None


def test_swap_run_does_not_touch_picker_site_note(monkeypatch):
    db.init_db()
    monkeypatch.setenv("BOND_SWAP_ENABLED", "1")
    monkeypatch.delenv("BOND_PICKER_ENABLED", raising=False)
    monkeypatch.setattr(bp, "is_trading_day", lambda d: True)
    monkeypatch.setattr(bp, "money_inputs", lambda *a, **k: {"flows": [], "purchases_rub": 0.0, "shorts_value_rub": 0.0,
                                                              "excluded": set()})
    seen = {}

    def fake_prepare(*a, **k):
        seen.update(k)
        return {"status": "portfolio_incomplete"}
    monkeypatch.setattr(bp, "prepare", fake_prepare)
    assert bs.run(value_fn=lambda p: 0.0)["status"] == "portfolio_incomplete"
    assert seen["site_note"] is False


# ---------------------------------------------------------------------------
# 9.2а: порог пользы 500 ₽ в год и «откуда взять деньги»
# ---------------------------------------------------------------------------

def test_92a_min_sense_rule_after_fees_spread_and_tax(min_sense):
    # Г: 10 шт. ≈ 9 970 ₽, слабый выигрыш даёт чистыми < 100 ₽ (ниже пропорционального порога) — не показываем
    ev = run_eval([hold("P1")], [prow("P1", Y_GSPREADBP=200)], [pick(rating="AA", y=16.8)], ratings={"P1": "AA"})
    assert swapped(ev) == {} and "пользы мало" in verdict(ev, "P1")["why"]
    # выигрыш 2,1 п.п.: ≈ 182 − 55 = 127 ₽ ≥ 100 (пропорциональный порог для ~10 тыс. ₽) и ≥ 1,5 × 55 — показываем
    ev = run_eval([hold("P1")], [prow("P1", Y_GSPREADBP=200)], [pick(rating="AA", y=17.7)], ratings={"P1": "AA"})
    assert swapped(ev) == {"P1": "Г"}
    # выигрыш 3,7 п.п.: ≈ 321 − 55 = 266 ₽ ≥ 200 — тоже показываем
    ev = run_eval([hold("P1")], [prow("P1", Y_GSPREADBP=200)], [pick(rating="AA", y=19.0)], ratings={"P1": "AA"})
    assert swapped(ev) == {"P1": "Г"}


def test_92a_B_V_are_risk_swaps_not_blocked_by_min_sense_but_by_short_horizon(min_sense):
    # Б при выигрыше 1,7 п.п. (чистая выгода ≈ 92 ₽ < 200) — всё равно показываем: замена ради снижения риска
    ev = run_eval([hold("P1")], [prow("P1")], [pick(rating="AA", y=17.0)], ratings={"P1": "A"})
    assert swapped(ev) == {"P1": "Б"}
    # …но если до погашения/оферты не больше 6 месяцев — проще дождаться погашения
    for days in (150, (bp._add_months(TODAY, 6) - TODAY).days):
        ev = run_eval([hold("P1")], [prow("P1", MATDATE=(TODAY + timedelta(days=days)).isoformat())],
                      [pick(rating="AA", y=17.0)], ratings={"P1": "A"})
        assert swapped(ev) == {} and "6 мес" in "; ".join(verdict(ev, "P1")["bans"]), days


def test_92a_risk_signs_not_blocked_by_min_sense(min_sense, monkeypatch):
    # Е — решение пользователя: продаётся даже когда замена денег не приносит (замена хуже по доходности)
    _user(monkeypatch, "U1")
    ev = run_eval([hold("U1", qty=5, value=5_000.0)], [prow("U1", Y_EFFECTIVEYIELD=19.0)], [pick(y=10.0)],
                  ratings={"U1": "A"})
    assert verdict(ev, "U1")["sign"] == "Е"


def test_92a_no_threshold_for_A(rules_92a):
    ev = run_eval([hold("P1", qty=65, value=65_000.0)], [prow("P1")], [pick(y=15.4)], ratings={"P1": "AA"})
    assert swapped(ev) == {"P1": "А"}       # пользы от доходности нет — для А порог пользы (worth_it) не мешает


def _src_market():
    holds = [hold("S1", rating="AAA"), hold("S2"), hold("S3"),
             hold("SU26001", name="ОФЗ 26001"), hold("SU26002", name="ОФЗ 26002")]
    rows = [prow("S1", Y_EFFECTIVEYIELD=14.0, Y_GSPREADBP=0), prow("S2", Y_EFFECTIVEYIELD=14.5, Y_GSPREADBP=200),
            prow("S3", Y_EFFECTIVEYIELD=16.0, Y_GSPREADBP=300),
            {**ofz_row("SU26001", BID=95.0, OFFER=95.2, Y_DURATION=500.0, Y_PRICE=95.0,
                       MATDATE=(TODAY + timedelta(days=800)).isoformat()), "Y_EFFECTIVEYIELD": 13.0},
            {**ofz_row("SU26002", BID=90.0, OFFER=90.2, Y_DURATION=2000.0, Y_PRICE=90.0,
                       MATDATE=(TODAY + timedelta(days=9 * 365)).isoformat()), "Y_EFFECTIVEYIELD": 12.0}]
    return holds, rows


def test_92a_sources_lowest_yield_with_ofz_and_honest_reliability(rules_92a):
    holds, rows = _src_market()
    ev = run_eval(holds, rows, [pick(rating="A", y=19.0, room=500_000.0, cost=30_000.0)],
                  ratings={"S1": "AAA", "S2": "AA", "S3": "A"})
    src = [v["isin"] for v in ev["sources"]]
    assert src == ["SU26001", "S1"]            # 13,2 и 14,3; длинная ОФЗ (9 лет) не предлагается
    assert ev["swaps"] == []
    text = bs.weekly_text([dict(pick(rating="A", y=19.0), name="Лучшая", quantity=10, price_limit=99.5)], [], ev["sources"])
    assert "Если нужны деньги на покупку: меньше всего теряете, продав «ОФЗ 26001»" in text
    assert "государство → компания с рейтингом A." in text
    assert "Следом" not in text and text.endswith("Ещё 1 — на сайте.")        # в Telegram — одна строка «откуда взять»
    second = bs.source_line(1, ev["sources"][1])                              # вторая остаётся на сайте
    assert "Следом — «Бумага S1»" in second and "но надёжность ниже: AAA → A." in second
    assert "Что продать" not in text and "Первые на вылет" not in text


def test_92a_sources_same_reliability_and_bans_apply(rules_92a):
    holds, rows = _src_market()
    ev = run_eval(holds, rows, [pick(rating="AAA", y=19.0, room=500_000.0, cost=30_000.0)],
                  ratings={"S1": "AAA", "S2": "AA", "S3": "A"}, alerts={"SU26001"})
    assert [v["isin"] for v in ev["sources"]] == ["S1", "S2"]   # ОФЗ под тревогой — нельзя
    assert bs.reliability(ev["sources"][0], ev["sources"][0]["pair"]) == "надёжность та же"


def test_92a_no_sources_when_swaps_cover_ten_thousand(rules_92a):
    holds, rows = _src_market()
    holds.append(hold("B1", qty=30, value=30_000.0))
    rows.append(prow("B1", Y_EFFECTIVEYIELD=15.0))
    ev = run_eval(holds, rows, [pick(rating="AA", y=19.0, room=500_000.0, cost=30_000.0)],
                  ratings={"S1": "AAA", "S2": "AA", "S3": "A", "B1": "A"})
    assert swapped(ev) == {"B1": "Б"} and ev["sources"] == []


def test_92a_empty_block_not_shown():
    text = bs.weekly_text(_week_picks(), [], [])
    assert "вылет" not in text and "Налог" not in text and "нечего" not in text



def test_92a_source_sells_only_what_purchase_needs(rules_92a):
    holds, rows = _src_market()
    holds[0] = hold("S1", qty=40, value=40_000.0)
    ev = run_eval(holds, rows, [pick(rating="A", y=19.0, room=5_000_000.0, cost=20_000.0)], ratings={"S1": "AAA", "S2": "AA", "S3": "A"})
    s1 = next(v for v in ev["sources"] if v["isin"] == "S1")
    first = ev["sources"][0]
    assert first["isin"] == "SU26001" and first["sell_qty"] == first["qty"]   # самую слабую — всю, её не хватает
    # S1 — только недостающее до 20 000 ₽, а не все 40 шт.
    assert 0 < s1["sell_qty"] < 40 and 20_000 <= first["proceeds"] + s1["proceeds"] < 20_000 + 1_100
    assert first["proceeds"] + (s1["sell_qty"] - 1) / s1["sell_qty"] * s1["proceeds"] < 20_000


def test_92a_sources_fund_all_best_picks_up_to_five(rules_92a, monkeypatch):
    """Решение 13.11: «на вылет» в связке с лучшими — слабейшие бумаги, пока не хватит на все лучшие."""
    monkeypatch.setattr(bs, "SOURCE_MAX", 5)
    holds, rows = _src_market()
    picks = [pick("P1", rating="A", y=19.0, room=500_000.0, cost=15_000.0), pick("P2", rating="A", y=18.5, room=500_000.0, cost=10_000.0)]
    ev = run_eval(holds, rows, picks, ratings={"S1": "AAA", "S2": "AA", "S3": "A"})
    by_pick: dict[str, float] = {}
    for v in ev["sources"]:
        by_pick[v["pair"]["isin"]] = by_pick.get(v["pair"]["isin"], 0.0) + v["proceeds"]
    assert len(ev["sources"]) <= bs.SOURCE_MAX and set(by_pick) == {"P1", "P2"}
    assert by_pick["P1"] >= 15_000 and by_pick["P2"] >= 9_900   # комиссия продажи съедает пару рублей
    ys = [v["sell_yield"] for v in ev["sources"]]
    assert ys == sorted(ys)                     # от самой слабой


def test_92a_source_needs_visible_gain_and_skips_ofz_pk(rules_92a):
    holds, rows = _src_market()
    rows[3] = {**rows[3], "BONDTYPE": "Облигация с плавающим купоном", "COUPON_DETAILS": "Ключевая ставка"}  # ОФЗ-ПК
    ev = run_eval(holds, rows, [pick(rating="A", y=14.35, room=500_000.0)], ratings={"S1": "AAA", "S2": "AA", "S3": "A"})
    assert [v["isin"] for v in ev["sources"]] == []   # S1: выигрыш 0,05 — не показываем; ОФЗ-ПК — нет


def test_92a_reliability_edges():
    v_corp, v_ofz = {"rating": "AAA"}, {"is_ofz": True, "rating": None}
    assert bs.reliability(v_corp, {"kind": "corp", "rating": None}).startswith("но надёжность может быть ниже")
    assert bs.reliability(v_corp, {"kind": "ofz"}) == "надёжность выше"
    assert bs.reliability(v_ofz, {"kind": "ofz"}) == "надёжность та же"
    assert bs.reliability(v_ofz, {"kind": "corp", "rating": "AA-"}) == "но надёжность ниже: государство → компания с рейтингом AA−"


def test_92a_site_lines_for_two_sources(rules_92a):
    db.init_db()
    holds, rows = _src_market()
    ev = run_eval(holds, rows, [pick(rating="A", y=19.0, room=500_000.0, cost=30_000.0)], ratings={"S1": "AAA", "S2": "AA", "S3": "A"})
    bs.save_view(TODAY, [pick(rating="A", y=19.0)], ev["sources"], "т", {})
    lines = [r["details"]["line"] for r in db.get_bond_picks() if r["kind"] == "swap"]
    assert lines[0].startswith("Если нужны деньги") and lines[1].startswith("Следом —")


# ---------------------------------------------------------------------------
# 9.2б: метки в «Составе портфеля»
# ---------------------------------------------------------------------------

def test_mark_reason_per_sign():
    r = lambda sign, rating="A", **d: {"rating": rating, "details": {"sign": sign, **d}}
    assert bs.mark_reason(r("А", group_share=0.068)) == "эмитента 6,8% при пределе 5%"
    assert bs.mark_reason(r("Б")) == "почти как ОФЗ"
    assert bs.mark_reason(r("В", rating="BBB")) == "низкий рейтинг без доплаты"
    assert bs.mark_reason(r("В", rating=None)) == "без рейтинга и без доплаты"
    assert bs.mark_reason(r("Г", gain_pp=2.36)) == "есть замена +2,0 п.п."
    assert bs.mark_reason({**r("Д", gain_pp=5.0, line="Если нужны деньги на покупку: …"), "yield_pct": 14.31}) == \
        "даёт около 14,3% — меньше всех"
    assert bs.mark_reason({**r("Д", line="Следом — …"), "yield_pct": 15.0}) == "даёт около 15,0% — одна из самых слабых"


def test_portfolio_marks_only_unmarked_rows_of_current_run():
    view = {"swaps": [{"id": 4, "isin": "P4", "status": "shown", "details": {"sign": "Д"}},
                      {"id": 5, "isin": "P1", "status": "shown", "details": {"sign": "Д"}},
                      {"id": 1, "isin": "p1", "status": "shown", "quantity": 5, "price_limit": 98.0, "rating": "A",
                       "details": {"sign": "А", "group_share": 0.06}},
                      {"id": 2, "isin": "P2", "status": "sold", "quantity": 5, "price_limit": 98.0, "details": {"sign": "Б"}}],
            "marked": [{"id": 3, "isin": "P3", "status": "shown", "kind": "swap", "details": {"sign": "Б"}}]}
    marks = bs.portfolio_marks(view)
    assert set(marks) == {"P1"} and marks["P1"]["id"] == 1 and marks["P1"]["keep_days"] == bs.KEEP_DAYS_A
    assert bs.portfolio_marks(None) == {}


def test_index_table_marks_filters_and_buttons(monkeypatch):
    from fastapi.testclient import TestClient
    import app as app_module
    monkeypatch.setattr(app_module, "auth_dependency", lambda request: None)
    client = TestClient(app_module.app)
    db.init_db()
    db.save_portfolio([
        {"isin": "P1", "name": "Бумага P1", "sec_type": "bond", "quantity": 24, "currency": "RUB",
         "report_price": 99.0, "value_rub": 23_760.0, "secid": "P1"},
        {"isin": "P9", "name": "Бумага P9", "sec_type": "bond", "quantity": 5, "currency": "RUB",
         "report_price": 99.0, "value_rub": 4_950.0, "secid": "P9"}])
    db.set_state("account", {"cash_rub": 1_000, "report_date": "2026-11-10"})
    today = bp.today_msk()
    fresh = datetime.now(timezone.utc).isoformat()
    monkeypatch.setattr(app_module.db, "get_ratings", lambda: {
        "P1": {"rating": "A", "updated_at": fresh}, "P9": {"rating": "", "updated_at": fresh}})

    html = client.get("/").text
    # «Риск» и «На вылет» в фильтрах портфеля не показываются; отдельного блока продаж без данных нет; метка «без рейтинга» остаётся
    assert 'data-filter="swap"' not in html and 'data-filter="risk"' not in html
    assert 'data-filter="low"' not in html and 'data-filter="risky"' not in html
    assert 'id="bond-sell"' not in html
    assert '<span class="mark mark-low"' in html and ">без рейтинга</span>" in html

    bs.save_view(today, [], [_swap_item()], "текст", {})
    sid = next(r["id"] for r in db.get_bond_picks() if r["kind"] == "swap")
    html = client.get("/").text
    # В «Составе портфеля» нет вкладок «Риск» и «На вылет»; вместо этого всё к продаже вынесено в отдельный блок #bond-sell
    assert 'data-filter="swap"' not in html and 'data-filter="risk"' not in html and 'data-swap="1"' not in html
    assert 'account-group-title">Продать' in html
    sell_block = html.split('account-group-title">Продать', 1)[1].split("</section>", 1)[0]
    assert "почти как ОФЗ" in sell_block
    # «Продал» не нужен (продажу покажет отчёт ВТБ): в блоке продаж одна кнопка «Оставляю»
    assert html.count(f"bondSold({sid}, ") == 0 and html.count(f"bondPick({sid}, 'keep', this)") == 1

    # «Продал» — повтор отклоняется, строка уходит из блока продаж
    assert client.post(f"/api/bond-picks/{sid}/sold", headers={"X-Requested-With": "XMLHttpRequest"}, json={"quantity": "4"}).status_code == 200
    assert client.post(f"/api/bond-picks/{sid}/sold", headers={"X-Requested-With": "XMLHttpRequest"}, json={"quantity": "4"}).status_code == 409
    assert client.post(f"/api/bond-picks/{sid}/keep", headers={"X-Requested-With": "XMLHttpRequest"}).status_code == 409
    assert {p["isin"]: p["quantity"] for p in db.get_portfolio()}["P1"] == 20
    html = client.get("/").text
    assert 'id="bond-sell"' not in html and "почти как ОФЗ" not in html
    assert html.count(f"bondSold({sid}, ") == 0


def test_telegram_shows_two_sources_rest_on_site(rules_92a, monkeypatch):
    """Telegram коротко: две строки «на вылет», про остальные — одна строка со ссылкой на сайт."""
    monkeypatch.setattr(bs, "SOURCE_MAX", 5)
    holds, rows = _src_market()
    picks = [pick("P1", rating="A", y=19.0, room=500_000.0, cost=15_000.0), pick("P2", rating="A", y=18.5, room=500_000.0, cost=10_000.0)]
    ev = run_eval(holds, rows, picks, ratings={"S1": "AAA", "S2": "AA", "S3": "A"})
    assert len(ev["sources"]) > bs.TG_SOURCES
    text = bs.weekly_text(_week_picks(), [], ev["sources"])
    assert text.count("Следом —") == bs.TG_SOURCES - 1
    assert f"Ещё {len(ev['sources']) - bs.TG_SOURCES} — на сайте" in text


def test_weekly_sizes_to_cap_and_says_top_up():
    """13.11: «Лучшие» — суммы до потолка эмитента; эта же бумага уже есть — «докупить»."""
    p = dict(pick("IFB", y=20.0, rating="A-"), name="iФабрик1Р1", quantity=6, price_limit=98.3,
             horizon_date="2028-08-10", held_same=True)
    assert "«iФабрик1Р1» — докупить 6 шт." in bs.pick_line(1, p)
    assert "докупить" not in bs.pick_line(1, {**p, "held_same": False})


# ---------------------------------------------------------------------------
# Знак «Е»: решение пользователя 15.11.2026 («избавляемся» от списка бумаг)
# ---------------------------------------------------------------------------

def _user(monkeypatch, *isins: str) -> None:
    db.set_state(bs.USER_SELL_KEY, [{"isin": i, "name": f"Бумага {i}", "reason": "причина простыми словами"} for i in isins])


def test_user_sell_default_list_is_twelve_distinct_and_not_third_queue():
    d = bs.USER_SELL_DEFAULT
    assert len(d) == 12 and len({x["isin"] for x in d}) == 12
    names = " ".join(x["name"] for x in d)
    for third in ("ЭкоНива", "Гельтек", "ОТЭКО", "Борец", "Селигдар", "Система"):
        assert third not in names
    assert all(x["reason"] for x in d)
    assert set(bs.user_sell_list()) == {x["isin"] for x in d}      # в базе пусто — берётся список из кода


def test_user_list_in_db_replaces_default(monkeypatch):
    _user(monkeypatch, "X1")
    assert set(bs.user_sell_list()) == {"X1"}


def test_E_ignores_price_spread_turnover_horizon_and_recent_pick(monkeypatch):
    _user(monkeypatch, "U1")
    bad = prow("U1", BID=70.0, OFFER=75.0, MATDATE=(TODAY + timedelta(days=60)).isoformat())
    ev = run_eval([hold("U1", qty=10, value=7_000.0)], [bad], [pick()], liq=1_000.0, recent={"U1"})
    v = verdict(ev, "U1")
    assert v["sign"] == "Е" and v["sell_qty"] == 10 and v["bans"] == []
    assert v["sell_limit"] == pytest.approx(69.7)
    assert v in ev["swaps"] and v["pair"]["secid"] == "BEST"
    # те же условия для обычной бумаги — запреты работают
    ev2 = run_eval([hold("N1", qty=10, value=7_000.0)], [dict(bad, SECID="N1", ISIN="N1")], [pick()], liq=1_000.0)
    assert verdict(ev2, "N1")["sign"] is None


@pytest.mark.parametrize("fkw, card, word", [
    ({"held": {"U1"}}, None, "после дефолта"),
    ({"defaulted": {"U1"}}, None, "дефолта"),
    ({"keeps": {"U1"}}, None, "Оставляю"),
    ({}, {"U1": dict(GOOD_CARD, HASDEFAULT="1")}, "дефолта"),
])
def test_E_still_banned_after_default_or_keep(monkeypatch, fkw, card, word):
    _user(monkeypatch, "U1")
    ev = run_eval([hold("U1")], [prow("U1")], [pick()], cards=card or {}, **fkw)
    v = verdict(ev, "U1")
    assert v["sign"] is None and v not in ev["swaps"] and word in " ".join(v["bans"])


def test_E_needs_a_bid_to_name_a_price(monkeypatch):
    _user(monkeypatch, "U1")
    ev = run_eval([hold("U1")], [prow("U1", BID=None)], [pick()])
    assert verdict(ev, "U1")["sign"] is None


def test_E_first_and_not_limited_by_three(monkeypatch):
    ids = [f"U{i}" for i in range(5)]
    _user(monkeypatch, *ids)
    hs = [hold(i, value=5_000.0, qty=5) for i in ids] + [hold("B1", qty=24, value=23_800.0)]
    rows = [prow(i) for i in ids] + [prow("B1")]
    ev = run_eval(hs, rows, [pick(room=500_000.0, rating="A+")], ratings={"B1": "A"})
    signs = [v["sign"] for v in ev["swaps"]]
    assert signs[:5] == ["Е"] * 5 and signs.count("Е") == 5
    assert "Б" in signs      # обычные признаки работают как раньше, лимит «до 3» — только для них


def test_E_loss_line_only_below_par_and_never_a_sell_advice_change(monkeypatch):
    _user(monkeypatch, "U1", "U2")
    ev = run_eval([hold("U1"), hold("U2")], [prow("U1", BID=76.0, OFFER=76.4), prow("U2", BID=100.5, OFFER=100.7)],
                  [pick()])
    low, par = verdict(ev, "U1"), verdict(ev, "U2")
    assert bs.loss_pct(low) == pytest.approx(24.3)
    assert "не дешевле 75,7%" in bs.swap_line(low) and "ниже номинала на 24,3%" in bs.swap_line(low)
    assert "убыток" not in bs.swap_line(par) and bs.loss_pct(par) is None
    assert "по вашему решению 15.11" in bs.swap_line(low)


def test_E_weekly_text_is_one_short_line(monkeypatch):
    ids = [f"U{i}" for i in range(4)]
    _user(monkeypatch, *ids)
    ev = run_eval([hold(i) for i in ids], [prow(i) for i in ids], [pick(room=500_000.0)])
    text = bs.weekly_text([pick()], ev["swaps"])
    assert text.count("по вашему решению 15.11") == 1 and "4 бумаги" in text and "список на сайте" in text
    assert "Ещё" not in text and "убыток" not in text
    assert len(text.splitlines()) <= 5


def test_E_mark_on_site_has_reason_price_and_loss(monkeypatch):
    _user(monkeypatch, "U1")
    ev = run_eval([hold("U1")], [prow("U1", BID=80.0, OFFER=80.3)], [pick()])
    bs.save_view(TODAY, [], ev["swaps"], "текст", {"free_rub": 1_000})
    marks = bs.portfolio_marks(bs.site_view(datetime(2026, 11, 12, 12, tzinfo=timezone.utc)))
    r = marks["U1"]["reason"]
    assert "по вашему решению 15.11" in r and "причина простыми словами" in r
    assert "не дешевле 79,7%" in r and "ниже номинала на 20,3%" in r


def test_E_issuer_not_sold_twice_with_sign_A(monkeypatch):
    _user(monkeypatch, "U1")
    hs = [hold("U1", qty=50, value=50_000.0, emitter="X"), hold("S2", qty=50, value=50_000.0, emitter="X")]
    ev = run_eval(hs, [prow("U1"), prow("S2")], [pick(room=500_000.0)], ratings={"S2": "AA"})
    assert swapped(ev) == {"U1": "Е"}          # перевес эмитента уже убирает продажа по решению пользователя


def test_E_uses_current_face_value_for_amortizing_bond(monkeypatch):
    _user(monkeypatch, "U1")
    ev = run_eval([hold("U1", qty=10, value=6_000.0)], [prow("U1", FACEVALUE=600, BID=99.0, OFFER=99.3, ACCRUEDINT=0.0)],
                  [pick()])
    v = verdict(ev, "U1")
    assert v["sign"] == "Е" and v["proceeds"] == pytest.approx(10 * 98.7 * 6 * 0.999)


def test_E_no_loss_line_near_par_and_zero_qty_banned(monkeypatch):
    _user(monkeypatch, "U1", "U2")
    ev = run_eval([hold("U1"), hold("U2", qty=0, value=0.0)], [prow("U1", BID=100.0, OFFER=100.2), prow("U2")], [pick()])
    assert "убыток" not in bs.swap_line(verdict(ev, "U1"))
    assert verdict(ev, "U2")["sign"] is None and "нет штук" in verdict(ev, "U2")["bans"]


# ---------------------------------------------------------------------------
# Знаки «Ж» и «З»: автоправила риска (15.11.2026)
# ---------------------------------------------------------------------------

def auto_facts(isin="R1", p6=True, p10=False, debt=0.5, rating="BBB", fresh=True, down=False):
    return dict(auto={isin: {"p6": p6, "p10": p10, "debt_bn": debt, "premium": 7.0}},
                rating_state={isin: (fresh, rating)}, downgrades={isin: "2026-09-01"} if down else {})


def test_auto_sign_Zh_double_risk_first_after_E(monkeypatch):
    _user(monkeypatch, "U1")
    hs = [hold("R1", qty=5, value=5_000.0), hold("U1", qty=5, value=5_000.0), hold("B1", qty=24, value=23_800.0)]
    ev = run_eval(hs, [prow("R1"), prow("U1"), prow("B1")], [pick(room=500_000.0)], ratings={"B1": "BBB+"},
                  **auto_facts("R1", debt=0.5, rating="AA"))
    signs = [v["sign"] for v in ev["swaps"]]
    assert signs[:2] == ["Е", "Ж"] and verdict(ev, "R1")["sign"] == "Ж"
    assert "12 из 100" in bs.user_reason(verdict(ev, "R1")) and "риск дефолта" in bs.user_reason(verdict(ev, "R1"))


def test_auto_sign_Z_low_or_no_rating_needs_fresh_rating():
    for rating in ("BBB", None, "BB-"):
        ev = run_eval([hold("R1")], [prow("R1")], [pick()], **auto_facts(debt=5.0, rating=rating))
        assert verdict(ev, "R1")["sign"] == "З", rating
    ev = run_eval([hold("R1")], [prow("R1")], [pick()], **auto_facts(debt=5.0, rating="A"))
    assert verdict(ev, "R1")["sign"] is None            # рейтинг A− и выше — по премии 6 не трогаем
    ev = run_eval([hold("R1")], [prow("R1")], [pick()], **auto_facts(debt=5.0, rating="BBB", fresh=False))
    assert verdict(ev, "R1")["sign"] is None            # рейтинг старше 30 дней — нет данных, нет знака


def test_auto_sign_Z10_needs_downgrade_history_and_p10():
    ev = run_eval([hold("R1")], [prow("R1")], [pick()], **auto_facts(debt=5.0, rating="A", p6=True, p10=True, down=True))
    assert verdict(ev, "R1")["sign"] == "З" and "недавно понижали" in bs.user_reason(verdict(ev, "R1"))
    ev = run_eval([hold("R1")], [prow("R1")], [pick()], **auto_facts(debt=5.0, rating="A", p6=True, p10=True, down=False))
    assert verdict(ev, "R1")["sign"] is None            # истории понижений нет — условие не срабатывает
    ev = run_eval([hold("R1")], [prow("R1")], [pick()], **auto_facts(debt=5.0, rating="A", p6=True, p10=False, down=True))
    assert verdict(ev, "R1")["sign"] is None


def test_auto_sign_no_data_no_sign_and_no_duplicate_with_E(monkeypatch):
    ev = run_eval([hold("R1")], [prow("R1")], [pick()])                       # дневного расчёта нет
    assert verdict(ev, "R1")["sign"] is None
    ev = run_eval([hold("R1")], [prow("R1")], [pick()], **auto_facts(debt=None, rating="A"))
    assert verdict(ev, "R1")["sign"] is None                                    # долг неизвестен, рейтинг высокий
    _user(monkeypatch, "R1")
    ev = run_eval([hold("R1")], [prow("R1")], [pick()], **auto_facts(debt=0.5, rating="BBB"))
    assert [v["sign"] for v in ev["swaps"]] == ["Е"]                            # у бумаги из списка остаётся «Е», без дубля


def test_auto_sign_keeps_default_and_keep_bans_and_ignores_price_rules():
    ev = run_eval([hold("R1")], [prow("R1", BID=60.0, OFFER=70.0)], [pick()], liq=1.0, recent={"R1"}, **auto_facts())
    assert verdict(ev, "R1")["sign"] == "Ж"                                     # цена, спред, оборот, «куплена по подбору» не мешают
    for fkw in ({"held": {"R1"}}, {"defaulted": {"R1"}}, {"keeps": {"R1"}}):
        ev = run_eval([hold("R1")], [prow("R1")], [pick()], **auto_facts(), **fkw)
        assert verdict(ev, "R1")["sign"] is None


def test_auto_sign_not_limited_by_three_and_not_for_ofz():
    ids = [f"R{i}" for i in range(5)]
    fk = dict(auto={i: {"p6": True, "p10": False, "debt_bn": 0.4, "premium": 7.0} for i in ids}, rating_state={}, downgrades={})
    ev = run_eval([hold(i, qty=5, value=5_000.0) for i in ids], [prow(i) for i in ids], [pick(room=500_000.0)], **fk)
    assert [v["sign"] for v in ev["swaps"]] == ["Ж"] * 5
    o = hold("SU26001", qty=5, value=5_000.0, name="ОФЗ 26001")
    ev = run_eval([o], [ofz_row("SU26001", BID=99.0, OFFER=99.3)], [pick()], auto={"SU26001": {"p6": True, "debt_bn": 0.1}})
    assert ev["swaps"] == []


def test_weekly_text_mentions_auto_in_the_same_single_line():
    fk = dict(auto={"R1": {"p6": True, "p10": False, "debt_bn": 0.4, "premium": 7.0}}, rating_state={}, downgrades={})
    ev = run_eval([hold("R1")], [prow("R1")], [pick()], **fk)
    text = bs.weekly_text([pick()], ev["swaps"])
    assert text.count("Ждут продажи 1 бумага") == 1 and "риску дефолта" in text and len(text.splitlines()) <= 5


def test_auto_sign_does_not_hide_issuer_over_limit_sign_A():
    # Группа 8% (80 000 ₽): мелкий выпуск R1 (10 000, «Ж») и крупный S2 (70 000, AA → 3% = 30 000).
    # После продажи R1 остаётся 7% > 6% (2×3%), излишек 40 000 ₽
    hs = [hold("R1", qty=10, value=10_000.0, emitter="X"), hold("S2", qty=70, value=70_000.0, emitter="X")]
    ev = run_eval(hs, [prow("R1"), prow("S2")], [pick(room=500_000.0)], ratings={"S2": "AA"}, **auto_facts("R1", debt=0.4, rating="AA"))
    assert swapped(ev)["R1"] == "Ж" and swapped(ev)["S2"] == "А"
    assert verdict(ev, "S2")["sell_qty"] == pytest.approx(41, abs=1)   # (70 000 − 30 000) / ~997


def test_new_efzh_sells_go_once_in_first_run(monkeypatch):
    db.init_db()
    sell = {**_swap_item(), "sign": "Е", "pair": None, "fixed": ("Е", "тест")}
    queued = _fake_run(monkeypatch, [], [sell], low=True, week_day=False)   # не день покупок
    r = bs.run(value_fn=lambda p: 0.0, scout=False, liquidity_fn=lambda s, b: 1e6)
    assert r.get("sells_sent") and len(queued) == 1 and queued[0].startswith("💼 Облигации: новые на продажу")
    assert "Бумага P1" in queued[0] and "Купить" not in queued[0]
    bs.run(value_fn=lambda p: 0.0, scout=False, liquidity_fn=lambda s, b: 1e6)   # о ней уже писали — молчим
    assert len(queued) == 1
    # ушла из списка и вернулась — можно снова; вторая новая — пишем только про неё
    _fake_run(monkeypatch, [], [], low=True, week_day=False)
    bs.run(value_fn=lambda p: 0.0, scout=False, liquidity_fn=lambda s, b: 1e6)
    assert db.get_state(bs.STATE_SELLS_SENT)["isins"] == []
    sell2 = {**sell, "isin": "P2", "secid": "P2", "name": "Бумага P2"}
    q2 = _fake_run(monkeypatch, [], [sell, sell2], low=True, week_day=False)
    bs.run(value_fn=lambda p: 0.0, scout=False, liquidity_fn=lambda s, b: 1e6)
    assert len(q2) == 1 and "P1" in q2[0] and "P2" in q2[0]
    q3 = _fake_run(monkeypatch, [], [sell, sell2, {**sell, "isin": "P3", "secid": "P3", "name": "Бумага P3"}], low=True, week_day=False)
    bs.run(value_fn=lambda p: 0.0, scout=False, liquidity_fn=lambda s, b: 1e6)
    assert len(q3) == 1 and "P3" in q3[0] and "P1" not in q3[0] and "P2" not in q3[0]


def test_buy_day_message_marks_efzh_as_told(monkeypatch):
    db.init_db()
    sell = {**_swap_item(), "sign": "Е", "pair": None, "fixed": ("Е", "тест")}
    queued = _fake_run(monkeypatch, _week_picks(), [sell], low=True, week_day=True)
    r = bs.run(value_fn=lambda p: 0.0, scout=False, liquidity_fn=lambda s, b: 1e6)
    # Срочная «Е» идёт отдельным коротким сообщением и сразу отмечается рассказанной
    assert not r.get("sent") and r.get("sells_sent") and len(queued) == 1
    assert db.get_state(bs.STATE_SELLS_SENT)["isins"] == ["P1"]


# ---------------------------------------------------------------------------
# Знак «И» (17.11.2026): ниже A− или без рейтинга, кроме «≤12 мес. и долг >1 млрд и нет других знаков»
# ---------------------------------------------------------------------------

def i_facts(isin="R1", rating="BBB", debt=5.0, fresh=True):
    return dict(debts={isin: debt}, rating_state={isin: (fresh, rating)})


def _near(days):
    return (TODAY + timedelta(days=days)).isoformat()


def test_sign_I_long_low_rated_goes_out_with_reason():
    ev = run_eval([hold("R1")], [prow("R1")], [pick()], **i_facts())
    v = verdict(ev, "R1")
    assert v["sign"] == "И" and "рейтинг ниже A−: риск не окупается (исследование 17.11)" in bs.user_reason(v)
    ev = run_eval([hold("R1")], [prow("R1")], [pick()], **i_facts(rating=None))
    assert verdict(ev, "R1")["sign"] == "И"
    assert verdict(run_eval([hold("R1")], [prow("R1")], [pick()], **i_facts(debt=None)), "R1")["sign"] == "И"


def test_sign_I_kept_when_short_and_big_debt_and_no_other_signs():
    short = prow("R1", MATDATE=_near(200))
    assert verdict(run_eval([hold("R1")], [short], [pick()], **i_facts()), "R1")["sign"] is None
    assert verdict(run_eval([hold("R1")], [short], [pick()], **i_facts(debt=0.5)), "R1")["sign"] == "И"
    assert verdict(run_eval([hold("R1")], [short], [pick()], **i_facts(debt=None)), "R1")["sign"] is None
    # другой знак (Б: рейтинг ниже AA− и премия <1 п.п.) — послабления нет. Проверяем и причину: знак Б действительно есть,
    # а без него (строка выше, тот же «короткий» эмитент с большим долгом) знака «И» нет.
    v = verdict(run_eval([hold("R1")], [short], [pick()], **i_facts(rating="BBB"), ratings={"R1": "BBB"}), "R1")
    assert "Б" in v["signs"] and v["sign"] == "И"
    # рейтинга нет вовсе, но срок короткий, долг большой и других знаков нет — держим, знака нет
    assert verdict(run_eval([hold("R1")], [short], [pick()], **i_facts(rating=None)), "R1")["sign"] is None


def test_sign_I_not_for_good_rating_ofz_no_data_or_bans(monkeypatch):
    assert verdict(run_eval([hold("R1")], [prow("R1")], [pick()], **i_facts(rating="A")), "R1")["sign"] is None
    assert verdict(run_eval([hold("R1")], [prow("R1")], [pick()], **i_facts(fresh=False)), "R1")["sign"] is None
    assert verdict(run_eval([hold("R1")], [prow("R1")], [pick()]), "R1")["sign"] is None      # дневного расчёта долгов нет
    for fkw in ({"held": {"R1"}}, {"defaulted": {"R1"}}, {"keeps": {"R1"}}):
        assert verdict(run_eval([hold("R1")], [prow("R1")], [pick()], **i_facts(), **fkw), "R1")["sign"] is None
    o = hold("SU26001", qty=5, value=5_000.0, name="ОФЗ 26001")
    ev = run_eval([o], [ofz_row("SU26001", BID=99.0, OFFER=99.3)], [pick()], **i_facts("SU26001", rating=None))
    assert ev["swaps"] == []


def test_sign_I_ignores_price_rules_like_Z():
    ev = run_eval([hold("R1")], [prow("R1", BID=60.0, OFFER=70.0)], [pick()], liq=1.0, recent={"R1"}, **i_facts())
    assert verdict(ev, "R1")["sign"] == "И"


def test_source_D_not_blocked_by_min_sense_rule(rules_92a):
    # консилиум 18.11: строка «откуда взять деньги» нужна, чтобы купить бумагу подбора, — правило пользы её не блокирует
    holds, rows = _src_market()
    ev = run_eval(holds, rows, [pick(rating="AA", y=19.0, room=500_000.0, cost=30_000.0)],
                  ratings={"S1": "AAA", "S2": "AA", "S3": "A"})
    assert ev["sources"], "источник денег должен остаться"
    assert not any("пользы мало" in (v.get("why") or "") for v in ev["rows"])


def test_swap_line_negative_gain_for_B_says_lower_yield_but_higher_rating():
    v = {"sign": "Б", "name": "X", "sell_qty": 10, "proceeds": 9_900.0, "sell_yield": 15.3, "sell_limit": 99.0,
         "pair": {"no": 1}, "gain": -0.3}
    line = bs.swap_line(v)
    assert "ниже, зато рейтинг выше" in line and "плюс около" not in line


def test_sign_A_two_base_caps_and_small_debt_and_min_excess():
    # AA (потолок 3% = 30 000, 2× = 60 000): 50 000 (5%) и ровно 60 000 (6%) не продаём
    assert swapped(run_eval([hold("P1", qty=50, value=50_000.0)], [prow("P1")], [pick()], ratings={"P1": "AA"})) == {}
    assert swapped(run_eval([hold("P1", qty=60, value=60_000.0)], [prow("P1")], [pick()], ratings={"P1": "AA"})) == {}
    # Мелкий долг (< 1 млрд) НЕ делит базовый потолок в bond_swap: AA на 50 000 (5%) не продаётся
    ev_small = run_eval([hold("P1", qty=50, value=50_000.0)], [prow("P1")], [pick()],
                        ratings={"P1": "AA"}, debts={"P1": 0.4}, **auto_facts("P1", debt=0.4, rating="AA", p6=False))
    assert swapped(ev_small) == {}

    # A+ (базовый потолок 1,5% = 15 000, 2× = 30 000): 28 000 не продаём; 35 000 продаём до 1,5% (20 000)
    assert swapped(run_eval([hold("P1", qty=28, value=28_000.0)], [prow("P1")], [pick()], ratings={"P1": "A+"})) == {}
    ev_a = run_eval([hold("P1", qty=35, value=35_000.0)], [prow("P1")], [pick()], ratings={"P1": "A+"})
    assert swapped(ev_a) == {"P1": "А"}
    assert verdict(ev_a, "P1")["base_cap"] == pytest.approx(0.015)
    assert verdict(ev_a, "P1")["excess_rub"] == pytest.approx(20_000.0)

    # Превышение над одним потолком < 10 000 ₽: портфель 400 000, A− (потолок 1% = 4 000, 2× = 8 000),
    # позиция 12 000 (3% > 2%), но 12 000 − 4 000 = 8 000 < 10 000 → не продаём
    ev_tiny = bs.evaluate(TODAY, [hold("P1", qty=12, value=12_000.0)], [prow("P1", Y_GSPREADBP=200)], {"A-": (1.5, 5)},
                          [pick(y=15.0)], 400_000.0, lambda g, c: 0.0,
                          facts(cards={"P1": dict(GOOD_CARD, EMITTER_ID="P1")}, ratings={"P1": "A-"}, debts={"P1": 5.0}),
                          lambda s, b: 1e6)
    assert swapped(ev_tiny) == {}


def test_mark_reason_for_sign_A_shows_two_caps_and_excess():
    r = {"rating": "AA", "details": {"sign": "А", "group_share": 0.068, "base_cap": 0.03, "excess_rub": 38_000.0}}
    assert bs.mark_reason(r) == "доля эмитента 6,8% выше двух потолков (потолок 3%) — сократить на ≈38 000 ₽ до потолка"
    r_half = {"rating": "A+", "details": {"sign": "А", "group_share": 0.035, "base_cap": 0.015, "excess_rub": 20_000.0}}
    assert "потолок 1,5%" in bs.mark_reason(r_half)


def test_index_html_shows_updated_issuer_caps():
    from pathlib import Path
    html = (Path(__file__).resolve().parent.parent / "src" / "templates" / "index.html").read_text(encoding="utf-8")
    assert "AAA 5%, AA+…AA− 3%, A+…A 1,5%, A− 1%" not in html


def test_sign_A_checks_actual_selected_sale_amount_and_D_worth_it_in_sig():
    # Группа 7% (70 000 при A+ потолке 1,5% = 15 000): выпуск P2 всего на 5 шт. (< 10 000 ₽), излишек продаём из P1
    a = hold("P1", qty=65, value=65_000.0, emitter="E")
    b = hold("P2", qty=5, value=5_000.0, emitter="E")
    ev = run_eval([a, b], [prow("P1", Y_EFFECTIVEYIELD=18.0), prow("P2", Y_EFFECTIVEYIELD=14.0)], [pick()],
                  ratings={"P1": "A+", "P2": "A+"})
    assert swapped(ev) == {"P1": "А"}

    # В signature и _content для знака «Д» учитывается worth_it
    s_true = [{"isin": "S1", "sign": "Д", "sell_qty": 10, "sell_limit": 99.0, "pair": {"secid": "W1"}, "worth_it": True}]
    s_false = [{"isin": "S1", "sign": "Д", "sell_qty": 10, "sell_limit": 99.0, "pair": {"secid": "W1"}, "worth_it": False}]
    assert bs.signature([], s_true) != bs.signature([], s_false)
    assert bs._content([], s_true) != bs._content([], s_false)



def test_sign_a_at_zero_cap_for_known_low_or_revoked_rating():
    h = hold("P1", qty=40, value=40_000.0)
    for rating in ("BBB+", None):
        ev = run_eval([h], [prow("P1")], [], ratings={"P1": rating})
        assert verdict(ev, "P1")["sign"] == "А"
        assert verdict(ev, "P1")["sell_qty"] == 40


def test_run_after_upload_without_quotes_preserves_view_and_delivery_state(monkeypatch):
    db.init_db()
    queued = _fake_run(monkeypatch, [], [], week_day=False)
    prepare = bp.prepare
    monkeypatch.setattr(bp, "prepare", lambda *a, **k: {
        **prepare(*a, **k), "board_rows": [prow("CLOSED", BID=None, OFFER=None, TRADINGSTATUS="N")],
    })
    view = {"date": "2026-11-27", "picks": [{"isin": "OLD"}]}
    sent = {"date": "2026-11-27", "isins": ["OLD"]}
    db.set_state(bs.STATE_VIEW, view)
    db.set_state(bs.STATE_SELLS_SENT, sent)

    res = bs.run(value_fn=lambda p: 0.0, scout=False, ignore_trading_hours=True, queue_week=False)
    assert res["status"] == "not_trading_now"
    assert db.get_state(bs.STATE_VIEW) == view
    assert db.get_state(bs.STATE_SELLS_SENT) == sent
    assert not queued



def test_zero_cap_does_not_apply_to_higher_rated_issue_in_group():
    low = hold("LOW", qty=70, value=70_000, emitter="MIXED")
    high = hold("HIGH", qty=50, value=50_000, emitter="MIXED")
    ev = run_eval([low, high], [prow("LOW", Y_EFFECTIVEYIELD=17), prow("HIGH", Y_EFFECTIVEYIELD=10)],
                  [], ratings={"LOW": "BBB+", "HIGH": "AAA"})
    assert swapped(ev) == {"LOW": "А"}
    assert verdict(ev, "LOW")["sell_qty"] == 70


def test_halted_issue_has_no_actionable_sell_or_lost_delivery_marker(monkeypatch):
    from datetime import datetime, timezone

    h = hold("HALTED", qty=70, value=70_000)
    halted = prow("HALTED", TRADINGSTATUS="N")
    _user(monkeypatch, "HALTED")
    ev = run_eval([h], [halted], [], ratings={"HALTED": "BBB+"})
    assert not swapped(ev)
    assert "торги по бумаге не подтверждены" in verdict(ev, "HALTED")["bans"]
    db.init_db()
    queued = _fake_run(monkeypatch, [], [], week_day=False)

    def evaluate(*args, pick_for_sales, **kwargs):
        pick_for_sales([verdict(ev, "HALTED")])
        return ev

    monkeypatch.setattr(bs, "evaluate", evaluate)
    delivered = {"date": "2026-11-26", "isins": ["HALTED"]}
    db.set_state(bs.STATE_SELLS_SENT, delivered)
    now = datetime(2026, 11, 27, 12, 40, tzinfo=timezone.utc)
    assert bs.run(now=now, value_fn=lambda p: 0.0, scout=False)["status"] == "ok"
    assert db.get_state(bs.STATE_SELLS_SENT) == delivered and not queued



@pytest.mark.parametrize("picker_fails", [False, True])
def test_scheduled_purchases_use_one_protection_snapshot(monkeypatch, picker_fails):
    import app

    db.init_db()
    day = date(2026, 11, 26)
    held = hold("SELL", emitter="E1")
    db.set_issuer_group("E1", "shared")
    db.set_issuer_group("E2", "shared")
    _user(monkeypatch, "SELL")
    prepare_calls = []
    shortlist = [
        dict(pick("SIBLING"), emitter_id="E2"),
        dict(pick("DROP-SIBLING"), emitter_id="E3"),
        pick("CLEAN"),
    ]
    new_drop = {"isin": "DROP", "secid": "DROP", "emitter_id": "E3"}
    original_evaluate = bs.evaluate
    messages = _fake_run(monkeypatch, [], [], low=False)
    if not picker_fails:
        # Независимые режимы могут быть готовы в один день, решает факт отправки денежного подбора.
        decisions = iter([{"run": False, "low": True}, {"run": True, "low": False, "amount_rub": 20_000.0}])
        monkeypatch.setattr(bp, "decide", lambda *a, **k: next(decisions))
    monkeypatch.setattr(bs, "evaluate", original_evaluate)
    monkeypatch.setenv("BOND_PICKER_ENABLED", "1")
    monkeypatch.setattr(bp, "today_msk", lambda now=None: day)
    monkeypatch.setattr(bp, "is_buy_day", lambda d: True)
    monkeypatch.setattr(bs, "gather_facts", lambda d: facts(cards={"SELL": GOOD_CARD}, ratings={"SELL": "AA"}))
    monkeypatch.setattr(app, "_send_unsent_to_telegram", lambda: True)

    def prepare(*args, **kwargs):
        prepare_calls.append("prepare")
        return {"status": "ok", "ctx": {"port": [held], "portfolio_total": TOTAL, "group_value": lambda g, c: 0},
                "sel": {"steps": {}, "ranked": shortlist, "ofz": [], "fx": [], "new_drops": [new_drop]},
                "board_rows": [prow("SELL", TRADINGSTATUS="T")]}

    monkeypatch.setattr(bp, "prepare", prepare)
    buy_shortlists = []

    def assemble(sel, *args, **kwargs):
        buy_shortlists.append([r["isin"] for r in sel["ranked"]])
        if picker_fails and "per_bond_rub" not in kwargs:
            raise RuntimeError("picker failure")
        return {"picks": sel["ranked"], "scouted": [], "fund_rate": 8}

    monkeypatch.setattr(bp, "assemble", assemble)
    monkeypatch.setattr(bp, "format_text", lambda *a: "cash picker")
    if picker_fails:
        with pytest.raises(RuntimeError, match="picker failure"):
            app._bond_pick_job()
        assert not [r for r in db.get_bond_picks() if r["kind"] == "pick"]
        # С 12.12 плановое письмо bond_swap шлётся только при реальных заменах (ev["swaps"]);
        # срочные «на вылет» Е/Ж/З идут отдельным коротким сообщением new_sells_text.
        assert len(messages) == 1 and messages[0].startswith("💼 Облигации")
    else:
        app._bond_pick_job()
        assert [r["isin"] for r in db.get_bond_picks() if r["kind"] == "pick"] == ["CLEAN"]
        assert messages[0] == "cash picker" and messages[1].startswith("💼 Облигации")
        assert db.get_state(bs.STATE_SENT)["by_picker"] == day.isoformat()
    assert prepare_calls == ["prepare"]
    assert buy_shortlists == [["CLEAN"], ["CLEAN"]]
    swap = next(r for r in db.get_bond_picks() if r["kind"] == "swap")
    assert swap["details"]["pair"]["isin"] == "CLEAN"



def test_financial_swaps_take_priority_over_spending_cash(monkeypatch):
    import app

    db.init_db()
    swap = _swap_item()
    swap["sign"] = "Г"
    swap["pair"] = {**swap["pair"], "no": None, "net_benefit_rub": 325.0}
    messages = _fake_run(monkeypatch, _week_picks(), [swap], low=False)
    evaluate = bs.evaluate

    def covered(*args, **kwargs):
        return {**evaluate(*args, **kwargs), "rotation": {"buys": 2, "missing_positions": 0}}

    monkeypatch.setattr(bs, "evaluate", covered)
    monkeypatch.setattr(app, "_send_unsent_to_telegram", lambda: True)

    def unexpected_cash_pick(**kwargs):
        pytest.fail("Подбор свободных денег должен подождать")

    monkeypatch.setattr(bp, "run", unexpected_cash_pick)
    app._bond_pick_job()
    assert len(messages) == 1 and "325 ₽" in messages[0] and "Купить:\n" not in messages[0]
    view = bs.merged_view()
    assert not view["rows"] and "Сначала проверьте" in view["note"]
    assert bs.portfolio_marks(bs.site_view())["P1"]["replacement"]

def test_source_does_not_exclude_issuer_from_weekly_buys(monkeypatch, rules_92a):
    db.init_db()
    held = hold("FUNDING", emitter="SHARED")
    target = dict(pick("BUY"), emitter_id="SHARED", group="e:SHARED")
    ev = run_eval([held], [prow("FUNDING")], [target], ratings={"FUNDING": "AAA"})
    assert not ev["swaps"]
    assert [(v["sign"], v["pair"]["isin"]) for v in ev["sources"]] == [("Д", "BUY")]


def test_failed_weekly_assembly_keeps_view_and_sends_protection(monkeypatch):
    db.init_db()
    sell = {**_swap_item(), "sign": "Е", "fixed": ("Е", "тест"), "pair": None, "emitter_id": "E1"}
    messages = _fake_run(monkeypatch, [], [sell])
    db.set_state(bs.STATE_VIEW, {"run_id": "old"})
    monkeypatch.setattr(bp, "assemble", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("weekly failure")))
    with pytest.raises(RuntimeError, match="weekly failure"):
        bs.run()
    assert db.get_state(bs.STATE_VIEW) == {"run_id": "old"}
    assert db.get_state(bs.STATE_PROTECTION)["sales"][0]["emitter_id"] == "E1"
    assert messages == [bs.new_sells_text([sell])]


def test_site_masks_legacy_conflicting_pair_and_fx_keep_history(monkeypatch):
    db.init_db()
    now = datetime.now(timezone.utc)
    today = bp.today_msk(now)
    db.set_issuer_group("E1", "shared")
    db.set_issuer_group("E2", "shared")
    target = {**pick("TARGET"), "emitter_id": "E2"}
    safe = pick("SAFE")
    sell = {**_swap_item(), "sign": "Е", "fixed": ("Е", "тест"), "pair": dict(target, no=1), "emitter_id": "E1"}
    bs.save_view(today, [target, safe], [sell], "старое", {})
    history = {"run_id": "cash", "kind": "pick", "secid": "HISTORY", "isin": "HISTORY",
               "emitter_id": "E2", "status": "bought"}
    purchase = {**history, "isin": "CASH", "secid": "CASH", "status": "shown"}
    bought_id, _ = db.save_bond_picks([history, purchase])
    db.set_bond_pick_status(bought_id, "bought")
    db.set_state("account", {"report_date": today.isoformat()})
    db.set_state(bp.STATE_FX_CASH, {"date": today.isoformat(), "report_date": today.isoformat(), "items": [
        {"currency": "CNY", "quote_board": bp.FX_CASH_BOARD, "emitter_id": "E2", "isin": "FX"},
    ]})
    monkeypatch.setattr(bp, "fx_cash_site_line", lambda item: "incompatible FX")
    assert bp.fx_cash_lines() == []
    assert [r["isin"] for r in bp.site_view()["items"]] == ["HISTORY"]
    view = bs.site_view()
    assert [r["isin"] for r in view["picks"]] == ["SAFE"]
    sale = view["swaps"][0]
    assert sale["details"]["pair"] is None
    assert "купить" not in sale["details"]["line"]
    assert sale["details"]["sign"] == "Е"



def test_missing_fund_rate_preserves_weekly_view_and_sends_protection(monkeypatch):
    old_view = {"run_id": "old"}
    db.set_state(bs.STATE_VIEW, old_view)
    sell = {**_swap_item(), "sign": "Е", "fixed": ("Е", "тест"), "pair": None}
    messages = _fake_run(monkeypatch, [], [sell])
    monkeypatch.setattr(bp, "assemble", lambda *a, **k: {"picks": [], "scouted": [], "fund_rate_unavailable": True})
    assert bs.run()["status"] == "no_fund_rate"
    assert db.get_state(bs.STATE_VIEW) == old_view
    assert messages == [bs.new_sells_text([sell])]


def test_split_quotes_do_not_replace_last_good_view(monkeypatch):
    day = date(2026, 11, 26)
    monkeypatch.setattr(bp, "today_msk", lambda now=None: day)
    db.set_state(bs.STATE_VIEW, {"run_id": "old"})
    db.set_state(bs.STATE_PROTECTION, {"date": "2026-11-25", "sales": [{"isin": "OLD-SELL"}]})
    sell = {**_swap_item(), "sign": "Е", "fixed": ("Е", "тест"), "pair": None}
    messages = _fake_run(monkeypatch, [], [sell])
    board = [prow("P1", OFFER=None, TRADINGSTATUS="T"), prow("ONLY-OFFER", BID=None, TRADINGSTATUS="T")]
    prepare = bp.prepare
    monkeypatch.setattr(bp, "prepare", lambda *a, **k: {**prepare(*a, **k), "board_rows": board})
    assert bs.run()["status"] == "not_trading_now"
    assert db.get_state(bs.STATE_VIEW) == {"run_id": "old"}
    assert bs.site_purchase_blocker(day)({"isin": "OLD-SELL"})
    assert messages == [bs.new_sells_text([sell])]


def test_report_change_discards_prepared_week_and_cash_snapshot(monkeypatch):
    db.set_state("portfolio_generation", 1)
    messages = _fake_run(monkeypatch, _week_picks(), [])
    assemble = bp.assemble

    def refresh_report(*args, **kwargs):
        db.set_state("portfolio_generation", 2)
        return assemble(*args, **kwargs)

    monkeypatch.setattr(bp, "assemble", refresh_report)
    result = bs.run(defer_publish=True)
    bs.publish(result)
    assert result["status"] == result["prepared"]["status"] == "portfolio_changed"
    assert not messages and db.get_state(bs.STATE_PROTECTION) is None and db.get_state(bs.STATE_VIEW) is None


@pytest.mark.parametrize("sector_matches,rating_matches,expected", [
    (True, True, True),
    (False, True, False),
    (True, False, False),
])
def test_rotation_only_credits_the_categories_of_the_sold_bond(monkeypatch, sector_matches, rating_matches, expected):
    sale = hold("SELL")
    target = dict(pick("BUY", rating="A+", y=17), emitter_id="BUY", offer=99.0, offer_qty=100)
    _user(monkeypatch, "SELL")
    monkeypatch.setattr(bp, "fund_rate", lambda: 10.0)
    ctx = {
        "sector_of": lambda item: "bank" if item["emitter_id"] == "BUY" or sector_matches else "energy",
        "sector_state": lambda _: (150_000, 1_000_000, 500_000),
        "low_state": (300_000, 1_000_000, 500_000),
    }
    ev = bs.evaluate(TODAY, [sale], [prow("SELL")], {}, [], 1_000_000, lambda *_: 0,
                     facts(ratings={"SELL": "A"}, rating_state={"SELL": (True, "A" if rating_matches else "AA")},
                           cards={"SELL": GOOD_CARD}), lambda *_: 1_000_000,
                     rotation_ctx=ctx, rotation_picks=[target])
    pair = ev["swaps"][0]["pair"]
    assert bool(pair) == expected
    if pair:
        assert pair["no"] is None
        assert 5_000 <= pair["cost_rub"] <= ev["swaps"][0]["proceeds"]
        assert "Лучшая BUY" in bs.swap_line(ev["swaps"][0])


def test_fresh_b_blocks_sibling_from_prepared_cash_selection(monkeypatch):
    db.init_db()
    db.set_issuer_group("E1", "same")
    db.set_issuer_group("E2", "same")
    sibling = dict(pick("SAME", rating="A"), emitter_id="E2")
    clean = dict(pick("CLEAN", rating="AA"), emitter_id="E3")
    sale = hold("SELL", emitter="E1")
    evaluate = bs.evaluate
    _fake_run(monkeypatch, [], [])
    monkeypatch.setattr(bs, "evaluate", evaluate)
    monkeypatch.setattr(bp, "prepare", lambda *a, **k: {
        "status": "ok", "ctx": {"port": [sale], "portfolio_total": TOTAL, "group_value": lambda *_: 0},
        "sel": {"steps": {}, "ranked": [sibling, clean], "ofz": [], "fx": []},
        "board_rows": [prow("SELL", TRADINGSTATUS="T")],
    })
    monkeypatch.setattr(bs, "gather_facts", lambda _: facts(ratings={"SELL": "A"}, cards={"SELL": GOOD_CARD}))
    monkeypatch.setattr(bp, "assemble", lambda sel, *a, **k: {"picks": sel["ranked"], "scouted": []})
    result = bs.run(now=datetime.combine(TODAY, datetime.min.time(), timezone.utc), scout=False,
                    liquidity_fn=lambda *_: 1_000_000, defer_publish=True)
    assert [(v["sign"], v["pair"]["isin"]) for v in result["evaluation"]["swaps"]] == [("Б", "CLEAN")]
    assert [p["isin"] for p in result["prepared"]["sel"]["ranked"]] == ["CLEAN"]
    assert bs.site_purchase_blocker(TODAY)(sibling)


def test_conditional_replacement_ticket_changes_update_site_and_signature():
    sale = _swap_item()
    sale["pair"]["no"] = None
    size = sale["pair"]["quantity"]
    db.init_db()
    first_text = bs.weekly_text([], [sale])
    assert "Подходящих облигаций" not in first_text
    first_run = bs.save_view(TODAY, [], [sale], first_text, {})
    first_sig = bs.signature([], [sale])

    sale["pair"]["quantity"] -= 1
    second_text = bs.weekly_text([], [sale])
    second_run = bs.save_view(TODAY, [], [sale], second_text, {})
    assert first_run != second_run and first_sig != bs.signature([], [sale])
    row = db.get_bond_picks()[-1]
    assert f"{size - 1} шт." in row["details"]["line"]
    assert f"{size - 1} шт." in bs.portfolio_marks({"swaps": [row]})[row["isin"]]["replacement"]



def test_prepared_cash_selection_preserves_previous_b_on_weekly_assembly_failure(monkeypatch):
    prior_sale = {"isin": "PRIOR", "emitter_id": "E1"}
    sibling = dict(pick("SAME"), emitter_id="E1")
    clean = pick("CLEAN")
    _fake_run(monkeypatch, [], [])
    now = datetime.now(timezone.utc)
    today = bp.today_msk(now)
    db.set_state(bs.STATE_PROTECTION, {"date": today.isoformat(), "sales": [prior_sale]})
    monkeypatch.setattr(bp, "prepare", lambda *a, **k: {
        "status": "ok", "ctx": {"port": [], "portfolio_total": TOTAL, "group_value": lambda *_: 0},
        "sel": {"steps": {}, "ranked": [sibling, clean], "ofz": [], "fx": []},
        "board_rows": [prow("LIVE", TRADINGSTATUS="T")],
    })

    def broken(*args, **kwargs):
        raise RuntimeError("weekly assembly unavailable")

    monkeypatch.setattr(bp, "assemble", broken)
    result = bs.run(now=now, scout=False, defer_publish=True)
    assert result["status"] == "assembly_failed"
    assert [p["isin"] for p in result["prepared"]["sel"]["ranked"]] == ["CLEAN"]
    assert bs.site_purchase_blocker(today)(sibling)



def test_proportional_min_net_rub_for_small_positions(monkeypatch):
    import fees
    monkeypatch.setattr(fees, "MIN_NET_RUB", 200.0)
    monkeypatch.setattr(fees, "MIN_SMALL_NET_RUB", 100.0)
    monkeypatch.setattr(fees, "MIN_NET_RATIO", 1.5)
    # Backward compatibility without proceeds_rub
    assert fees.worth_it(110.0, 12.0) is False
    # Small lot (~5k RUB): floor = max(100, 0.8% * 5000 = 40) = 100 RUB -> allowed
    assert fees.worth_it(110.0, 12.0, proceeds_rub=5000.0) is True
    # Large lot (~30k RUB): floor = 200 RUB -> 190 RUB still rejected
    assert fees.worth_it(190.0, 12.0, proceeds_rub=30000.0) is False


def test_swap_verdict_uses_proportional_floor_for_small_position(monkeypatch):
    import fees
    monkeypatch.setattr(fees, "MIN_NET_RUB", 200.0)
    monkeypatch.setattr(fees, "MIN_SMALL_NET_RUB", 100.0)
    monkeypatch.setattr(fees, "MIN_NET_RATIO", 1.5)
    v = {"proceeds": 10_000.0, "row": {"BID": 99.0, "OFFER": 99.1}, "sovereign": False}
    pk = {"duration_days": 365, "bid": 99.5, "offer": 99.6}
    ok, net, costs = bs.swap_verdict(v, pk, gain=2.2)
    assert ok is True and 100.0 <= net < 200.0 and net >= fees.MIN_NET_RATIO * costs


def test_fx_first_in_merged_view_at_zero_cash_and_excluded_from_ruble_swaps(monkeypatch):
    import app as app_module
    from fastapi.testclient import TestClient
    from test_currency_picker import RATE, fx_ctx, fx_row, fx_uni
    from test_bond_picker import uni

    db.init_db()
    monkeypatch.setattr(app_module, "auth_dependency", lambda request: None)
    monkeypatch.setattr(bs, "SOURCE_MAX", 2)
    monkeypatch.setenv("BOND_SWAP_ENABLED", "1")
    monkeypatch.setattr(bp, "is_trading_day", lambda d: True)
    monkeypatch.setattr(bs, "is_week_day", lambda d: False)
    monkeypatch.setattr(bp, "today_msk", lambda now=None: TODAY)

    # 1. evaluate() никогда не подставляет kind=="fx" в пары А/Б/Г/Д — даже если fx стоит №1 с высокой доходностью
    fx_pick = {**pick("FX1", y=25.0, rating="AAA", kind="fx", room=50_000.0, cost=20_000.0),
               "fx_unit": "CNY", "fx_rate": RATE["CNY"], "face_rub": 1000 * RATE["CNY"] * 1.01,
               "face_value": 1000.0, "fx_rate_source": "ЦБ", "fx_rate_date": "2026-11-11"}
    rub_pick = pick("RUB1", y=19.0, rating="AA", kind="corp", room=50_000.0, cost=20_000.0)

    h_a = hold("PA", qty=70, value=70_000.0)   # А (> 2 * 3%)
    h_b = hold("PB", qty=10, value=10_000.0)   # Б (A, премия 0.5 < 1)
    h_d = hold("PD", qty=10, value=10_000.0)   # Д (слабая AA)
    rows_b = [prow("PA", Y_GSPREADBP=400, Y_EFFECTIVEYIELD=15.0),
              prow("PB", Y_GSPREADBP=50, Y_EFFECTIVEYIELD=15.0),
              prow("PD", Y_GSPREADBP=100, Y_EFFECTIVEYIELD=14.0)]

    ev_only_fx = run_eval([h_a, h_b, h_d], rows_b, [fx_pick], ratings={"PA": "AA", "PB": "A", "PD": "AA"})
    assert all((v.get("pair") or {}).get("kind") != "fx" for v in ev_only_fx["swaps"])
    assert ev_only_fx["sources"] == []

    ev_both = run_eval([h_a, h_b, h_d], rows_b, [fx_pick, rub_pick], ratings={"PA": "AA", "PB": "A", "PD": "AA"})
    assert all((v.get("pair") or {}).get("isin") == "RUB1" and v["pair"]["no"] == 2 for v in ev_both["swaps"])
    assert all(v["pair"]["isin"] == "RUB1" and v["pair"]["no"] == 2 for v in ev_both["sources"])

    # 2. Реальный прогон bond_swap.run при 0 ₽ и доле валюты < 9%:
    #    with_fx=True выводит FX первой строкой в picks/merged_view и в HTML, но не пускает её в income_picks и пары.
    db.set_state("account", {"cash_rub": 0.0, "cash_rub_only": 0.0, "report_date": TODAY.isoformat()})
    db.set_state(bp.STATE_LOW, {"date": TODAY.isoformat(), "free_rub": 0.0, "report_date": TODAY.isoformat(), "why": "мало"})

    fx_r = fx_row("FX1", unit="CNY", OFFER=90.0, BID=89.8, Y_EFFECTIVEYIELD=9.0, Y_PRICE=90.0)
    rub_rows = [row(f"RUB{i}", OFFER=99.0, BID=98.7, Y_EFFECTIVEYIELD=19.0 - i * 0.1, Y_GSPREADBP=500 - i * 10, Y_DURATION=700)
                for i in range(6)]
    port_r = prow("PB", Y_GSPREADBP=50, Y_EFFECTIVEYIELD=15.0, Y_DURATION=700)
    board = [fx_r, *rub_rows, port_r]

    c = fx_ctx(0.0, 400_000.0, fx_rate_info={"CNY": {"rate": RATE["CNY"], "source": "ЦБ", "date": "2026-11-11"}},
               port=[h_b], in_portfolio=lambda item: item.get("secid") == "PB",
               low_state=(0.0, 400_000.0, 400_000.0))
    sel = bp.select([fx_r, *rub_rows],
                    [fx_uni(fx_r, "AAA", emitter_id="EFX")] + [uni(r, "AA", emitter_id=f"E{r['SECID']}") for r in rub_rows],
                    c, log=lambda *_: None)
    assert sel["fx"] and sel["ranked"]

    monkeypatch.setattr(bp, "money_inputs", lambda *a, **k: {"flows": [], "purchases_rub": 0.0, "shorts_value_rub": 0.0, "excluded": set()})
    monkeypatch.setattr(bp, "decide", lambda *a, **k: {"run": False, "low": True})
    monkeypatch.setattr(bp, "prepare", lambda *a, **k: {"status": "ok", "ctx": c, "sel": sel, "board_rows": board})
    monkeypatch.setattr(bs, "gather_facts", lambda d: facts(
        cards={"PB": dict(GOOD_CARD, EMITTER_ID="PB", BOND_TYPE=port_r["BONDTYPE"])},
        ratings={"PB": "A"},
        rating_state={"PB": (True, "A")},
    ))

    captured_income: list[list[str]] = []
    orig_evaluate = bs.evaluate

    def spy_evaluate(*args, **kwargs):
        captured_income.append([p.get("kind") for p in (kwargs.get("income_picks") or [])])
        return orig_evaluate(*args, **kwargs)

    monkeypatch.setattr(bs, "evaluate", spy_evaluate)

    res = bs.run(now=datetime(2026, 11, 12, 13, 0, tzinfo=timezone.utc), value_fn=lambda p: 0.0,
                 scout_fn=lambda item: {"red": False, "flags": []}, liquidity_fn=lambda s, b: 1_000_000.0)
    assert res["status"] == "ok"
    assert [p["kind"] for p in res["final"]["picks"]] == ["fx", "corp", "corp"]
    assert res["final"]["picks"][0]["secid"] == "FX1"
    assert captured_income and "fx" not in captured_income[0]
    assert all((v.get("pair") or {}).get("kind") != "fx" for v in res["evaluation"]["swaps"] + res["evaluation"]["sources"])
    assert "в юанях до налога" in res["text"] and "Страховка от падения рубля" in res["text"]

    # Единый подбор bond_picker при 0 ₽: справочные showcase-строки (до 2 лучших, FX первой);
    # merged_view читает именно bond_picker (игнорируя kind='week' из bond_swap).
    monkeypatch.setenv("BOND_PICKER_ENABLED", "1")
    monkeypatch.setattr(bp, "prepare", lambda *a, **k: {"status": "ok", "ctx": c, "sel": sel, "board_rows": board,
                                                       "universe": {"date": TODAY.isoformat(), "ratings_coverage": 1.0}})
    sh_fin = bp._assemble_showcase(sel, c, lambda item: {"red": False}, log=lambda *_: None, account_type="broker")
    sh_picks = sh_fin.get("picks") or []
    assert 1 <= len(sh_picks) <= 2
    sh_rows = []
    for p in sh_picks:
        sh_rows.append({"run_id": "sh_fx", "kind": "showcase", "isin": p.get("isin"), "secid": p["secid"],
                        "name": p.get("name"), "quantity": p["quantity"], "price_limit": p["price_limit"],
                        "cost_rub": p["cost_rub"], "yield_pct": p.get("net_yield", p["shown_yield"]),
                        "free_rub": 0.0, "text": "",
                        "details": {"showcase": True, "ceiling_rub": p["cost_rub"], "kind": p["kind"],
                                    "insurance": p["kind"] == "fx", "fx_unit": p.get("fx_unit")}})
    db.save_bond_picks(sh_rows)

    mv = bs.merged_view(datetime(2026, 11, 12, 13, 0, tzinfo=timezone.utc))
    assert mv is not None and [r["isin"] for r in mv["rows"]] == [p["isin"] for p in sh_picks]
    assert all(r["only_ceiling"] is True and r["is_showcase"] is True for r in mv["rows"])

    html = TestClient(app_module.app).get("/").text
    assert "справочно" in html


def test_income_pair_uses_proportional_small_lot_worth_it_and_depth_fallback(min_sense):
    # Малый лот на ~10 000 ₽: чистая выгода ~127 ₽ проходит пропорциональный порог 100 ₽,
    # а в rotation_ctx при BIDDEPTH=None используется fallback на BIDDEPTHT=50.
    sell_r = prow("P1", Y_GSPREADBP=200, BIDDEPTH=None, OFFERDEPTH=None, BIDDEPTHT=50, OFFERDEPTHT=50)
    buy_pk = {**pick("NEW1", rating="AA", y=17.7), "bid": 99.8, "offer": 100.0, "duration_days": 365, "best_offer_qty": 50, "buy_lot_size": 1}
    ev = bs.evaluate(
        TODAY, [hold("P1")], [sell_r], {}, [], TOTAL, lambda *_: 0,
        facts(ratings={"P1": "AA"}, cards={"P1": GOOD_CARD}),
        lambda *_: 1_000_000, rotation_ctx={"rotation_fund_rate": lambda: 10.0}, income_picks=[buy_pk],
    )
    assert swapped(ev) == {"P1": "Г"}
    assert ev["swaps"][0]["pair"]["isin"] == "NEW1"
    assert 100.0 < ev["swaps"][0]["pair"]["net_benefit_rub"] < 200.0
    # Без BIDDEPTH и BIDDEPTHT продажа в rotation_ctx блокируется («в стакане нет заявок на покупку»)
    empty_r = prow("P1", Y_GSPREADBP=200, BIDDEPTH=None, OFFERDEPTH=None, BIDDEPTHT=None, OFFERDEPTHT=None)
    ev_empty = bs.evaluate(
        TODAY, [hold("P1")], [empty_r], {}, [], TOTAL, lambda *_: 0,
        facts(ratings={"P1": "AA"}, cards={"P1": GOOD_CARD}),
        lambda *_: 1_000_000, rotation_ctx={"rotation_fund_rate": lambda: 10.0}, income_picks=[buy_pk],
    )
    assert swapped(ev_empty) == {}


def test_duration_jump_penalty_blocks_tiny_gain_for_huge_extension(min_sense, monkeypatch):
    # Знак Г: продаём короткую (~1.2 г. ModD, sell_yield ~15.22%) ради сверхдлинной (~5.1 г. ModD, +3.9 г. ΔModD) с доходностью 17.0%:
    # без учёта дюрации gain +1.78 п.п. даёт ~340 ₽ и проходит, но штраф 3.4 * 0.30 = 1.02 п.п. снижает выгоду ниже порога -> блокируется
    sell_r = prow("P1", BID=99.8, OFFER=100.0, Y_PRICE=99.8, BIDDEPTH=50, OFFERDEPTH=50, Y_GSPREADBP=200, Y_EFFECTIVEYIELD=15.0, Y_DURATION=500)
    long_pk = {**pick("LONG1", rating="AA", y=17.0), "bid": 99.8, "offer": 100.0, "duration_days": 2200, "best_offer_qty": 50, "buy_lot_size": 1}
    ev_blocked = bs.evaluate(
        TODAY, [hold("P1", qty=30, value=30_000.0)], [sell_r], {}, [], TOTAL, lambda *_: 0,
        facts(ratings={"P1": "AA"}, cards={"P1": GOOD_CARD}),
        lambda *_: 1_000_000, rotation_ctx={"rotation_fund_rate": lambda: 10.0}, income_picks=[long_pk],
    )
    assert swapped(ev_blocked) == {}
    assert "пользы мало" in ev_blocked["rows"][0]["pair_why"]

    # Сверхмалый выигрыш (+0.8 п.п.) при скачке дюрации -> сразу режется по eff_gain <= 0 ("удлинение дюрации")
    tiny_pk = {**long_pk, "isin": "TINY1", "secid": "TINY1", "shown_yield": 16.0}
    ev_eff_neg = bs.evaluate(
        TODAY, [hold("P1", qty=30, value=30_000.0)], [sell_r], {}, [], TOTAL, lambda *_: 0,
        facts(ratings={"P1": "AA"}, cards={"P1": GOOD_CARD}),
        lambda *_: 1_000_000, rotation_ctx={"rotation_fund_rate": lambda: 10.0}, income_picks=[tiny_pk],
    )
    assert swapped(ev_eff_neg) == {}
    assert "удлинение дюрации" in ev_eff_neg["rows"][0]["pair_why"]

    # Та же доходность 17.0%, но в близкую дюрацию (~550 дней, ΔModD < 0.5) — спокойно проходит как Г
    same_dur_pk = {**long_pk, "isin": "SAME1", "secid": "SAME1", "duration_days": 550}
    ev_ok = bs.evaluate(
        TODAY, [hold("P1", qty=30, value=30_000.0)], [sell_r], {}, [], TOTAL, lambda *_: 0,
        facts(ratings={"P1": "AA"}, cards={"P1": GOOD_CARD}),
        lambda *_: 1_000_000, rotation_ctx={"rotation_fund_rate": lambda: 10.0}, income_picks=[same_dur_pk],
    )
    assert swapped(ev_ok) == {"P1": "Г"}

    # Рисковый знак (Е: выбор человека) НЕ блокируется штрафом дюрации
    _user(monkeypatch, "P1")
    ev_risk = run_eval([hold("P1")], [prow("P1", Y_DURATION=400)], [long_pk], ratings={"P1": "AA"})
    assert swapped(ev_risk) == {"P1": "Е"}


def test_bond_swap_isolates_accounts_and_skips_ldv_on_iis3(rules_92a, monkeypatch):
    # Баг 2 и 3: два счёта (БС + ИИС-3) — знаки, источники и налоговая ставка строго внутри счёта, без cross-account пар и без ЛДВ на ИИС-3
    monkeypatch.setattr(bs, "MAX_INCOME_HORIZON_DAYS", 9999)
    db.init_db()
    db.upsert_account({"account_id": "DEMOBS", "account_type": "broker", "cash_rub": 0.0})
    db.upsert_account({"account_id": "DEMOIS", "account_type": "iis3", "cash_rub": 50_000.0})

    # На БС позиция P_BS (условно куплена с ЛДВ или без денег на БС), на ИИС-3 позиция P_SAME (такой же ISIN P_SAME, но без ЛДВ)
    # И на БС кэша НЕТ, а на ИИС-3 есть кэш 50_000 и позиция в фонде LQDT только на ИИС-3 — БС НЕ должен забирать деньги/LQDT с ИИС-3!
    h_bs = {**hold("P_SAME", qty=5, value=5_000.0), "account_id": "DEMOBS", "account_type": "broker", "account_label": "БС"}
    h_iis = {**hold("P_SAME", qty=10, value=10_000.0), "account_id": "DEMOIS", "account_type": "iis3", "account_label": "ИИС-3"}
    lqdt_iis = {**hold("LQDT", qty=100, value=200_000.0), "sec_type": "stock", "secid": "LQDT", "account_id": "DEMOIS", "account_type": "iis3"}
    buy_pk = {**pick("NEW1", rating="AA", y=18.5), "bid": 99.8, "offer": 100.0, "duration_days": 500, "best_offer_qty": 50, "buy_lot_size": 8}

    # Проверка: продажа P_SAME на БС (выручка ~4500, минимальный лот замены ~8000): на БС денег 0 и нет LQDT на БС!
    sell_r = prow("P_SAME", BID=90.0, OFFER=90.3, Y_PRICE=90.0, BIDDEPTH=50, OFFERDEPTH=50, Y_GSPREADBP=200, Y_EFFECTIVEYIELD=14.0, Y_DURATION=500)
    ev_bs = bs.evaluate(
        TODAY, [h_bs], [sell_r], {}, [], TOTAL, lambda *_: 0,
        facts(ratings={"P_SAME": "AA"}, cards={"P_SAME": GOOD_CARD}),
        lambda *_: 1_000_000.0, rotation_ctx={"rotation_fund_rate": lambda: 8.0}, income_picks=[buy_pk],
        account_id="DEMOBS", account_type="broker", all_holdings=[h_bs, h_iis, lqdt_iis],
    )
    # Хотя на ИИС-3 лежат 200_000 в LQDT и 50_000 кэша, БС не имеет права финансировать обмен за счёт ИИС-3
    assert swapped(ev_bs) == {}

    # На ИИС-3 с тем же ISIN P_SAME ЛДВ-метка в портфеле НЕ должна защищать ИИС-3 от продажи
    import ldv
    ldv.set_manual_date("P_SAME", "2024-01-10", qty=10.0)
    ev_iis = bs.evaluate(
        TODAY, [h_iis, lqdt_iis], [sell_r], {}, [], TOTAL, lambda *_: 0,
        facts(ratings={"P_SAME": "AA"}, cards={"P_SAME": GOOD_CARD}),
        lambda *_: 1_000_000.0, rotation_ctx={"rotation_fund_rate": lambda: 8.0}, income_picks=[buy_pk],
        account_id="DEMOIS", account_type="iis3", all_holdings=[h_bs, h_iis, lqdt_iis],
    )
    assert swapped(ev_iis) == {"P_SAME": "Г"}
    assert ev_iis["swaps"][0]["account_id"] == "DEMOIS"
    assert ev_iis["swaps"][0]["account_type"] == "iis3"

    # portfolio_marks_by_account разделяет метки по (account_id, ISIN)
    view = {"swaps": [
        {"id": 101, "account_id": "DEMOIS", "isin": "P_SAME", "status": "shown", "quantity": 10,
         "price_limit": 99.0, "details": {"account_id": "DEMOIS", "account_type": "iis3", "sign": "Г"}},
    ]}
    marks = bs.portfolio_marks_by_account(view)
    assert ("DEMOIS", "P_SAME") in marks
    assert ("DEMOBS", "P_SAME") not in marks


def test_bond_swap_run_isolates_iis3_and_blocks_long_ofz_on_iis3(rules_92a, monkeypatch):
    """В run() при наличии БС и ИИС-3 пулы ротации разделены, а длинные ОФЗ на ИИС-3 не предлагаются."""
    db.init_db()
    db.upsert_account({"account_id": "bs1", "account_type": "broker", "cash_rub": 50_000.0})
    db.upsert_account({"account_id": "iis1", "account_type": "iis3", "cash_rub": 50_000.0})
    h_bs = {**hold("OLD_BS", qty=20, value=20_000.0), "account_id": "bs1", "account_type": "broker"}
    h_iis = {**hold("OLD_IIS", qty=20, value=20_000.0), "account_id": "iis1", "account_type": "iis3"}
    all_h = [h_bs, h_iis]
    board = [
        prow("OLD_BS", BID=99.8, OFFER=100.0, Y_PRICE=99.8, BIDDEPTH=50, OFFERDEPTH=50, Y_GSPREADBP=150, Y_EFFECTIVEYIELD=13.5, Y_DURATION=500),
        prow("OLD_IIS", BID=99.8, OFFER=100.0, Y_PRICE=99.8, BIDDEPTH=50, OFFERDEPTH=50, Y_GSPREADBP=150, Y_EFFECTIVEYIELD=13.5, Y_DURATION=500),
        prow("SU26243RMFS4", BOARDID="TQOB", BID=99.8, OFFER=100.0, Y_PRICE=99.8, BIDDEPTH=50, OFFERDEPTH=50, Y_EFFECTIVEYIELD=18.0, Y_DURATION=2000),
        prow("CORP_GOOD", BID=99.8, OFFER=100.0, Y_PRICE=99.8, BIDDEPTH=50, OFFERDEPTH=50, Y_EFFECTIVEYIELD=17.5, Y_DURATION=500),
    ]
    long_ofz_cand = {
        **pick("SU26243RMFS4", y=18.0, rating="AAA", kind="ofz"),
        "bid": 99.8, "offer": 100.0, "offer_qty": 100, "duration_days": 2000,
        "shown_yield_exact": 18.0, "price_pct": 99.8, "coupon_pct": 12.0,
    }
    corp_cand = {
        **pick("CORP_GOOD", y=17.5, rating="AA", kind="corp"),
        "bid": 99.8, "offer": 100.0, "offer_qty": 100, "duration_days": 500,
        "shown_yield_exact": 17.5, "price_pct": 99.8, "coupon_pct": 16.0, "emitter_id": "999",
    }
    sel = {
        "ranked": [corp_cand],
        "ofz": [long_ofz_cand],
        "fx": [],
        "steps": {},
        "rejected": [],
        "new_drops": [],
    }
    ctx = {
        "port": all_h,
        "portfolio_total": 1_000_000.0,
        "low_state": (0.0, 1_000_000.0, 1_000_000.0),
        "tainted": {},
        "mutes": set(),
        "group_value": lambda *_: 0.0,
        "in_portfolio": lambda c: False,
        "group_of": lambda c: c.get("group") or f"e:{c.get('emitter_id') or c.get('secid')}",
        "share_after": lambda c: 0.02,
        "per_bond_cap": 100_000.0,
    }
    monkeypatch.setattr(bp, "enabled", lambda: True)
    monkeypatch.setattr(bs, "enabled", lambda: True)
    monkeypatch.setattr(bp, "report_snapshot", lambda: (1, all_h, {"cash_rub": 50_000.0, "account_id": "bs1"}))
    monkeypatch.setattr(bp, "money_inputs", lambda *a, **kw: {"flows": [], "purchases_rub": 0.0, "shorts_value_rub": 0.0, "excluded": set()})
    monkeypatch.setattr(bp, "free_money", lambda *a, **kw: {"free_rub": 50_000.0})
    monkeypatch.setattr(bp, "decide", lambda *a, **kw: {"low": False})
    monkeypatch.setattr(bp, "prepare", lambda *a, **kw: {"status": "ok", "board_rows": board, "ctx": ctx, "sel": sel})
    monkeypatch.setattr(bp, "fund_rate", lambda: 10.0)
    monkeypatch.setattr(bs, "gather_facts", lambda today: facts(
        ratings={"OLD_BS": "AA", "OLD_IIS": "AA"},
        cards={"OLD_BS": GOOD_CARD, "OLD_IIS": GOOD_CARD},
    ))
    monkeypatch.setattr(bs, "MAX_INCOME_HORIZON_DAYS", 9999)

    seen_income_by_acc: dict[str, list[str]] = {}
    orig_eval = bs.evaluate
    def spy_eval(*args, **kwargs):
        aid = kwargs.get("account_id")
        inc = kwargs.get("income_picks")
        res_ev = orig_eval(*args, **kwargs)
        seen_income_by_acc[str(aid)] = [p["isin"] for p in (inc or [])]
        return res_ev
    monkeypatch.setattr(bs, "evaluate", spy_eval)

    res = bs.run(
        dry=True,
        now=datetime(2026, 12, 13, 12, 40, tzinfo=timezone.utc),
        scout_fn=lambda c: {"red": False, "flags": []},
        liquidity_fn=lambda *_: 5_000_000.0,
        ignore_trading_hours=True,
    )
    assert res["status"] == "ok"
    assert "SU26243RMFS4" not in seen_income_by_acc.get("iis1", [])
    assert "CORP_GOOD" in seen_income_by_acc.get("iis1", [])
    # Итоговая замена на ИИС-3 не может быть длинной ОФЗ
    for sw in res["evaluation"]["swaps"]:
        if sw.get("account_type") == "iis3" and sw.get("pair"):
            assert sw["pair"]["isin"] != "SU26243RMFS4"


def test_bond_swap_run_single_iis3_and_multi_iis_mute_isolation(rules_92a, monkeypatch):
    """F5/F6: единственный ИИС-3 передаёт account_type='iis3' в pick_for_sales, а два ИИС-3 изолируют mute по account_id."""
    db.init_db()
    db.upsert_account({"account_id": "iis1", "account_type": "iis3", "cash_rub": 50_000.0})
    h_only = {**hold("OLD_IIS1", qty=20, value=20_000.0), "account_id": "iis1", "account_type": "iis3"}
    board = [
        prow("OLD_IIS1", BID=99.8, OFFER=100.0, Y_PRICE=99.8, BIDDEPTH=50, OFFERDEPTH=50, Y_GSPREADBP=150, Y_EFFECTIVEYIELD=13.5, Y_DURATION=500),
        prow("OLD_IIS2", BID=99.8, OFFER=100.0, Y_PRICE=99.8, BIDDEPTH=50, OFFERDEPTH=50, Y_GSPREADBP=150, Y_EFFECTIVEYIELD=13.5, Y_DURATION=500),
        prow("CORP_A", BID=99.8, OFFER=100.0, Y_PRICE=99.8, BIDDEPTH=50, OFFERDEPTH=50, Y_EFFECTIVEYIELD=17.8, Y_DURATION=500),
        prow("CORP_B", BID=99.8, OFFER=100.0, Y_PRICE=99.8, BIDDEPTH=50, OFFERDEPTH=50, Y_EFFECTIVEYIELD=17.4, Y_DURATION=500),
    ]
    cands = [
        {**pick("CORP_A", y=17.8, rating="AA", kind="corp"), "bid": 99.8, "offer": 100.0, "offer_qty": 100, "duration_days": 500, "shown_yield_exact": 17.8, "price_pct": 99.8, "coupon_pct": 16.0, "emitter_id": "901"},
        {**pick("CORP_B", y=17.4, rating="AA", kind="corp"), "bid": 99.8, "offer": 100.0, "offer_qty": 100, "duration_days": 500, "shown_yield_exact": 17.4, "price_pct": 99.8, "coupon_pct": 16.0, "emitter_id": "902"},
    ]
    sel = {"ranked": cands, "ofz": [], "fx": [], "steps": {}, "rejected": [], "new_drops": []}

    def _run_case(holdings):
        ctx = {
            "port": holdings, "portfolio_total": 1_000_000.0, "low_state": (0.0, 1_000_000.0, 1_000_000.0),
            "tainted": {}, "mutes": set(), "group_value": lambda *_: 0.0,
            "in_portfolio": lambda c: False, "group_of": lambda c: c.get("group") or f"e:{c.get('emitter_id') or c.get('secid')}",
            "share_after": lambda c: 0.02, "per_bond_cap": 100_000.0,
        }
        monkeypatch.setattr(bp, "enabled", lambda: True)
        monkeypatch.setattr(bs, "enabled", lambda: True)
        monkeypatch.setattr(bp, "report_snapshot", lambda: (1, holdings, {"cash_rub": 50_000.0, "account_id": "iis1", "account_type": "iis3"}))
        monkeypatch.setattr(bp, "money_inputs", lambda *a, **kw: {"flows": [], "purchases_rub": 0.0, "shorts_value_rub": 0.0, "excluded": set()})
        monkeypatch.setattr(bp, "free_money", lambda *a, **kw: {"free_rub": 50_000.0})
        monkeypatch.setattr(bp, "decide", lambda *a, **kw: {"low": False})
        monkeypatch.setattr(bp, "prepare", lambda *a, **kw: {"status": "ok", "board_rows": board, "ctx": ctx, "sel": sel})
        monkeypatch.setattr(bp, "fund_rate", lambda: 10.0)
        monkeypatch.setattr(bs, "gather_facts", lambda today: facts(
            ratings={"OLD_IIS1": "AA", "OLD_IIS2": "AA"}, cards={"OLD_IIS1": GOOD_CARD, "OLD_IIS2": GOOD_CARD},
        ))
        monkeypatch.setattr(bs, "MAX_INCOME_HORIZON_DAYS", 9999)
        return bs.run(
            dry=True, now=datetime(2026, 12, 13, 12, 40, tzinfo=timezone.utc),
            scout_fn=lambda c: {"red": False, "flags": []}, liquidity_fn=lambda *_: 5_000_000.0, ignore_trading_hours=True,
        )

    # F5: одиночный ИИС-3 считает net_yield без 13% НДФЛ (account_type='iis3')
    res_single = _run_case([h_only])
    assert res_single["status"] == "ok"
    assert res_single["final"]["picks"] and res_single["final"]["picks"][0]["net_yield"] > 17.0

    # F6: два ИИС-3, mute CORP_A только на iis1 не прячет CORP_A на iis2
    db.upsert_account({"account_id": "iis2", "account_type": "iis3", "cash_rub": 50_000.0})
    db.mute_bond("CORP_A", "2027-02-01", account_id="iis1")
    h2 = {**hold("OLD_IIS2", qty=20, value=20_000.0), "account_id": "iis2", "account_type": "iis3"}
    res_multi = _run_case([h_only, h2])
    by_acc = {sw["account_id"]: sw.get("pair", {}).get("isin") for sw in res_multi["evaluation"]["swaps"] if sw.get("pair")}
    assert by_acc.get("iis1") == "CORP_B"
    assert by_acc.get("iis2") == "CORP_A"


def test_bond_swap_blocks_short_fixed_ofz_on_iis3_when_broker_exists(rules_92a, monkeypatch):
    """P1: на ИИС-3 (при наличии БС) короткие фикс-ОФЗ (< 3 лет) не попадают в income_picks и замены."""
    db.init_db()
    db.upsert_account({"account_id": "bs1", "account_type": "broker", "cash_rub": 50_000.0})
    db.upsert_account({"account_id": "iis1", "account_type": "iis3", "cash_rub": 50_000.0})
    h_bs = {**hold("OLD_BS", qty=20, value=20_000.0), "account_id": "bs1", "account_type": "broker"}
    h_iis = {**hold("OLD_IIS", qty=20, value=20_000.0), "account_id": "iis1", "account_type": "iis3"}
    board = [
        prow("OLD_BS", BID=99.8, OFFER=100.0, Y_PRICE=99.8, BIDDEPTH=50, OFFERDEPTH=50, Y_GSPREADBP=150, Y_EFFECTIVEYIELD=13.5, Y_DURATION=500),
        prow("OLD_IIS", BID=99.8, OFFER=100.0, Y_PRICE=99.8, BIDDEPTH=50, OFFERDEPTH=50, Y_GSPREADBP=150, Y_EFFECTIVEYIELD=13.5, Y_DURATION=500),
        prow("SU26228RMFS5", BOARDID="TQOB", BID=99.8, OFFER=100.0, Y_PRICE=99.8, BIDDEPTH=50, OFFERDEPTH=50, Y_EFFECTIVEYIELD=17.9, Y_DURATION=900),
    ]
    short_fixed_ofz = {
        **pick("SU26228RMFS5", y=17.9, rating="AAA", kind="ofz"),
        "bid": 99.8, "offer": 100.0, "offer_qty": 100, "duration_days": 900,
        "shown_yield_exact": 17.9, "price_pct": 99.8, "coupon_pct": 7.65,
    }
    sel = {"ranked": [], "ofz": [short_fixed_ofz], "fx": [], "steps": {}, "rejected": [], "new_drops": []}
    ctx = {
        "port": [h_bs, h_iis], "portfolio_total": 1_000_000.0, "low_state": (0.0, 1_000_000.0, 1_000_000.0),
        "tainted": {}, "mutes": set(), "group_value": lambda *_: 0.0,
        "in_portfolio": lambda c: False, "group_of": lambda c: c.get("group") or f"e:{c.get('emitter_id') or c.get('secid')}",
        "share_after": lambda c: 0.02, "per_bond_cap": 100_000.0,
    }
    monkeypatch.setattr(bp, "enabled", lambda: True)
    monkeypatch.setattr(bs, "enabled", lambda: True)
    monkeypatch.setattr(bp, "report_snapshot", lambda: (1, [h_bs, h_iis], {"cash_rub": 50_000.0, "account_id": "bs1"}))
    monkeypatch.setattr(bp, "money_inputs", lambda *a, **kw: {"flows": [], "purchases_rub": 0.0, "shorts_value_rub": 0.0, "excluded": set()})
    monkeypatch.setattr(bp, "free_money", lambda *a, **kw: {"free_rub": 50_000.0})
    monkeypatch.setattr(bp, "decide", lambda *a, **kw: {"low": False})
    monkeypatch.setattr(bp, "prepare", lambda *a, **kw: {"status": "ok", "board_rows": board, "ctx": ctx, "sel": sel})
    monkeypatch.setattr(bp, "fund_rate", lambda: 10.0)
    monkeypatch.setattr(bs, "gather_facts", lambda today: facts(
        ratings={"OLD_BS": "AA", "OLD_IIS": "AA"}, cards={"OLD_BS": GOOD_CARD, "OLD_IIS": GOOD_CARD},
    ))
    monkeypatch.setattr(bs, "MAX_INCOME_HORIZON_DAYS", 9999)
    seen_income_by_acc: dict[str, list[str]] = {}
    orig_eval = bs.evaluate
    def spy_eval(*args, **kwargs):
        res_ev = orig_eval(*args, **kwargs)
        seen_income_by_acc[str(kwargs.get("account_id"))] = [p["isin"] for p in (kwargs.get("income_picks") or [])]
        return res_ev
    monkeypatch.setattr(bs, "evaluate", spy_eval)
    res = bs.run(
        dry=True, now=datetime(2026, 12, 13, 12, 40, tzinfo=timezone.utc),
        scout_fn=lambda c: {"red": False, "flags": []}, liquidity_fn=lambda *_: 5_000_000.0, ignore_trading_hours=True,
    )
    assert res["status"] == "ok"
    assert "SU26228RMFS5" in seen_income_by_acc.get("bs1", [])
    assert "SU26228RMFS5" not in seen_income_by_acc.get("iis1", [])





def test_new_income_pair_between_buy_days_and_guarded_repeat(monkeypatch):
    db.init_db()
    swap = _swap_item()
    swap.update(sign="Г", pair={**swap["pair"], "net_benefit_rub": 300.0})
    assert swap in bs._telegram_swaps([_swap_item(), _swap_item(), swap])[:bs.TG_SWAPS]
    queued = _fake_run(monkeypatch, _week_picks(), [swap], week_day=False)
    for day in (16, 17):
        bs.run(value_fn=lambda p: 0.0, now=datetime(2026, 11, day, 12, 0, tzinfo=timezone.utc),
               scout=False, liquidity_fn=lambda s, b: 1e6)
    assert len(queued) == 1 and swap["name"] in queued[0]


def test_bond_swap_is_ofz_matches_fees():
    assert bs.is_ofz({"isin": "SU99999TEST1", "secid": "SU99999TEST1", "name": "Не-ОФЗ с SU"}, {}) is False
    assert bs.is_ofz({"isin": "RU000A1038V6", "secid": "SU26238RMFS4", "name": "ОФЗ 26238"}, {"BOARDID": "TQOB"}) is True
