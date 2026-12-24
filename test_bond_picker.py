"""Тесты подбора облигаций (bond_picker) на выдуманном рынке: без сети, без нейросетей, без Telegram.
Раздел 7 п.1–2 описания docs/protocols/bond-picker-rules.md."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import functools
from typing import Any

import pytest

import bond_picker as bp
import db
import fees

TODAY = date(2026, 11, 12)  # четверг


@pytest.fixture(autouse=True)
def _tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "bp.db")
    import agent_brain
    import moex_client
    monkeypatch.setattr(moex_client, "get_key_rate", lambda: None)
    monkeypatch.setattr(db, "get_latest_regime", lambda *args, **kwargs: {"key_rate": 8.5})

    def _no_llm():
        raise RuntimeError("в тестах настоящая нейросеть запрещена")

    monkeypatch.setattr(agent_brain, "_client", _no_llm)
    import tg_notifier
    monkeypatch.setattr(tg_notifier, "TG_BOT_TOKEN", "")
    yield


def row(secid: str = "RU000A1", **kw: Any) -> dict[str, Any]:
    """Хорошая корпоративная облигация на TQCB: проходит правила 1–7."""
    base = {
        "SECID": secid, "ISIN": secid, "BOARDID": "TQCB", "SHORTNAME": f"Компания {secid}", "SECNAME": f"Компания БО-01 {secid}",
        "FACEUNIT": "SUR", "CURRENCYID": "SUR", "SECTYPE": "8",
        "BONDTYPE": "Облигация с фиксированным (известным) купоном", "COUPON_DETAILS": "Фиксированный с известными купонами",
        "BONDSUBTYPE": "До погашения", "FACEVALUE_TYPE": "Фиксированный", "LOTSIZE": 1, "FACEVALUE": 1000,
        "MATDATE": (TODAY + timedelta(days=730)).isoformat(), "OFFERDATE": None, "PUTOPTIONDATE": None,
        "BUYBACKDATE": "0000-00-00", "CALLOPTIONDATE": None,
        "OFFER": 99.0, "BID": 98.8, "LAST": 99.0, "PREVPRICE": 99.0, "ACCRUEDINT": 10.0, "OFFERDEPTHT": 1000,
        "TRADINGSTATUS": "T",
        "Y_EFFECTIVEYIELD": 18.0, "Y_YIELDDATETYPE": "MATDATE", "Y_DURATION": 547.5, "Y_GSPREADBP": 300, "Y_PRICE": 99.0,
    }
    base.update(kw)
    return base


def ofz_row(secid: str = "SU26000", **kw: Any) -> dict[str, Any]:
    kw.setdefault("Y_EFFECTIVEYIELD", 14.0)
    kw.setdefault("Y_GSPREADBP", 0)
    return row(secid, BOARDID="TQOB", SECTYPE="3", SECNAME=f"ОФЗ-ПД {secid[2:]} 01/01/28", SHORTNAME=f"ОФЗ {secid[2:]}",
               **kw)


GOOD_CARD = {"TYPE": "exchange_bond", "BOND_TYPE": "Облигация с фиксированным (известным) купоном", "AMORTBOND": "0",
             "ISQUALIFIEDINVESTORS": "0", "HASDEFAULT": "0", "HASTECHNICALDEFAULT": "0", "EMITTER_ID": "100"}


# ---------------------------------------------------------------------------
# Раздел 3: каждое правило отсекает свою бумагу
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("changes, rule", [
    ({"FACEUNIT": "USD"}, "1"),
    ({"BONDTYPE": "Облигация с плавающим купоном", "COUPON_DETAILS": "Ключевая ставка"}, "2"),
    ({"BONDTYPE": "Структурная облигация"}, "2"),
    ({"BONDTYPE": "Амортизируемая облигация"}, "2"),
    ({"BONDTYPE": "Валютная облигация"}, "2"),
    ({"BONDTYPE": "Линкер/облигация с индексируемым номиналом"}, "2"),
    ({"COUPON_DETAILS": "Фиксированный с неизвестными купонами"}, "2"),
    ({"BONDSUBTYPE": "Бессрочные"}, "2"),
    ({"FACEVALUE_TYPE": "Индексированный"}, "2"),
    ({"SECTYPE": "4"}, "2"),                       # регионы — не в списке
    ({"Y_YIELDDATETYPE": "MBS"}, "2"),
    ({"SECNAME": "Банк СУБ-01"}, "3"),
    ({"SHORTNAME": "ИА Дом 01"}, "3"),
    ({"SECNAME": "СФО Нова 1"}, "3"),
    ({"LOTSIZE": 10}, "4"),
    ({"FACEVALUE": 500}, "4"),
    ({"MATDATE": (TODAY + timedelta(days=100)).isoformat()}, "5"),
    ({"MATDATE": (TODAY + timedelta(days=4 * 365)).isoformat()}, "5"),
    ({"BONDSUBTYPE": "До оферты (put)"}, "5"),     # пут-оферта без даты
    ({"CALLOPTIONDATE": "2027-06-01", "BONDSUBTYPE": "До оферты (call)", "OFFER": 101.0, "LAST": 101.0}, "6"),
])
def test_static_rules_each_cut_their_bond(changes, rule):
    assert bp.static_reject(row(), TODAY, live=True) is None
    rej = bp.static_reject(row(**changes), TODAY, live=True)
    assert rej and rej[0] == rule, rej


def test_unknown_or_empty_type_is_excluded():
    assert bp.static_reject(row(BONDTYPE="Новый вид облигации"), TODAY)[0] == "2"
    assert bp.static_reject(row(BONDTYPE=None), TODAY)[0] == "2"
    assert bp.static_reject(row(COUPON_DETAILS=None), TODAY)[0] == "2"
    assert bp.card_reject({**GOOD_CARD, "TYPE": "mortgage_bond"}, 99.0)[0] == "2"


def test_rule_5_put_offer_shortens_horizon_and_rule_6_cheap_call_ok():
    r = row(MATDATE=(TODAY + timedelta(days=6 * 365)).isoformat(), BONDSUBTYPE="До оферты (put)",
            PUTOPTIONDATE=(TODAY + timedelta(days=400)).isoformat())
    assert bp.static_reject(r, TODAY) is None
    assert bp.horizon_date(r) == (TODAY + timedelta(days=400), True)
    cheap_call = row(CALLOPTIONDATE="2027-06-01", BONDSUBTYPE="До оферты (call)", OFFER=100.2, BID=100.0)
    assert bp.static_reject(cheap_call, TODAY, live=True) is None


def test_rule_7_offer_and_spread_only_live():
    assert bp.static_reject(row(OFFER=None), TODAY) is None          # ночью заявки не проверяем
    assert bp.static_reject(row(OFFER=None), TODAY, live=True)[0] == "7"
    assert bp.static_reject(row(OFFER=99.0, BID=98.2), TODAY, live=True)[0] == "7"
    assert bp.static_reject(row(OFFER=99.0, BID=None), TODAY, live=True)[0] == "7"
    assert bp.static_reject(row(OFFER=99.0, BID=98.3), TODAY, live=True) is None


@pytest.mark.parametrize("changes, rule", [
    ({"ISQUALIFIEDINVESTORS": "1"}, "8"),
    ({"ISQUALIFIEDINVESTORS": None}, "8"),
    ({"HASDEFAULT": "1"}, "8"),
    ({"HASTECHNICALDEFAULT": "1"}, "8"),
    ({"HIGHRISK": "1"}, "8"),
    ({"EMITTER_ID": None}, "9"),
    ({"AMORTBOND": "1"}, "2"),
])
def test_card_rules(changes, rule):
    assert bp.card_reject(GOOD_CARD, 99.0) is None
    assert bp.card_reject({**GOOD_CARD, **changes}, 99.0)[0] == rule
    assert bp.card_reject({}, 99.0)[0] == "8"


def test_rule_10_liquidity():
    assert bp.liquidity_reject({"avg_value_rub": 1_200_000, "days_with_trades": 8}) is None
    assert bp.liquidity_reject({"avg_value_rub": 900_000, "days_with_trades": 10})[0] == "10"
    assert bp.liquidity_reject({"avg_value_rub": 5_000_000, "days_with_trades": 7})[0] == "10"
    assert bp.liquidity_reject(None)[0] == "10"


def test_liquidity_counts_calendar_days_not_trade_days(monkeypatch):
    import moex_client
    days = [f"2026-11-{d:02d}" for d in (2, 3, 4, 5, 6, 9, 10, 11, 12, 13)]
    hist = {"history": {"columns": ["TRADEDATE", "VALUE", "NUMTRADES"],
                        "data": [[d, 2_000_000, 3] for d in days[:5]] + [["2026-11-01", 50_000_000, 9]]}}
    monkeypatch.setattr(moex_client, "_get_json", lambda *a, **k: hist)
    liq = moex_client.get_bond_liquidity("X", "TQCB", days)
    assert liq == {"avg_value_rub": 1_000_000.0, "days_with_trades": 5}  # день вне календаря не считается


def test_rule_11_rating():
    assert bp.rating_reject("corp", None)[0] == "11"
    assert bp.rating_reject("corp", {"rating": None})[0] == "11"
    assert bp.rating_reject("corp", {"rating": "BBB+"})[0] == "11"
    assert bp.rating_reject("corp", {"rating": "A-"}) is None
    assert bp.rating_reject("ofz", None) is None


# ---------------------------------------------------------------------------
# Шаг Б: правила 12–16 на выдуманной доске
# ---------------------------------------------------------------------------

def ctx(**kw: Any) -> dict[str, Any]:
    base = {
        "today": TODAY, "portfolio_total": 1_000_000.0, "mutes": set(),
        "issuer_problem": lambda c: None, "group_of": lambda c: f"e:{c.get('emitter_id')}",
        "group_value": lambda g, c: 0.0, "share_after": lambda s: None, "in_portfolio": lambda c: True,
        "per_bond_cap": float("inf"),
    }
    base.update(kw)
    return base


def uni(r: dict[str, Any], rating: str = "AA", **kw: Any) -> dict[str, Any]:
    u = {"secid": r["SECID"], "isin": r["ISIN"], "board": r["BOARDID"], "name": r["SHORTNAME"],
         "kind": "ofz" if r["BOARDID"] == "TQOB" else "corp", "emitter_id": r["SECID"], "rating": rating,
         "avg_value_rub": 5_000_000, "horizon_date": r["MATDATE"], "tr30_pct": 1.0, "bench_tr30_pct": 1.0,
         "reject_rule": None}
    u.update(kw)
    return u


def market(n: int = 6, rating: str = "AA", base_gs: int = 300) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    rows = [row(f"C{i}", Y_GSPREADBP=base_gs + i * 10, Y_EFFECTIVEYIELD=17.0 + i * 0.1) for i in range(n)]
    return rows, [uni(r, rating) for r in rows]


def rejected_rules(sel: dict[str, Any]) -> dict[str, str]:
    return {r["secid"]: r["rule"] for r in sel["rejected"]}


def test_rule_12_suspiciously_high_premium():
    rows, u = market()
    odd = row("ODD", Y_GSPREADBP=300 + 260, Y_EFFECTIVEYIELD=20.0)     # медиана ≈ 3,3 + 2 < 5,6
    huge = row("HUGE", Y_GSPREADBP=850, Y_EFFECTIVEYIELD=25.0)         # > 8 п.п. — ошибка данных
    below = row("LOW", Y_GSPREADBP=-200, Y_EFFECTIVEYIELD=12.0)        # ниже ОФЗ на 2 п.п.
    rows += [odd, huge, below]
    u += [uni(odd), uni(huge), uni(below)]
    sel = bp.select(rows, u, ctx(), log=lambda *_: None)
    rules = rejected_rules(sel)
    assert rules == {"ODD": "12", "HUGE": "12", "LOW": "12"}
    assert len(sel["ranked"]) == 6


def test_rule_12_small_step_uses_lower_step_and_A_minus_uses_A():
    rows, u = market(6, "A")                       # ступень A: 6 бумаг, медиана ≈ 3,25
    lone = row("AM", Y_GSPREADBP=600)              # A−, одна в ступени: сравниваем с A → 6 > 3,25+2
    rows.append(lone)
    u.append(uni(lone, "A-"))
    ap = row("AP1", Y_GSPREADBP=200)               # A+, одна: соседняя ниже — A (6 бумаг)
    aa = row("AA1", Y_GSPREADBP=200)               # AA, одна: соседняя AA− пуста — дальше по шкале не идём
    rows += [ap, aa]
    u += [uni(ap, "A+"), uni(aa, "AA")]
    sel = bp.select(rows, u, ctx(), log=lambda *_: None)
    assert rejected_rules(sel) == {"AM": "12", "AA1": "12"}
    assert next(c for c in sel["ranked"] if c["secid"] == "AP1")["median_step"] == "A"


def test_premium_fallback_from_ofz_curve():
    curve = [(300.0, 13.0), (900.0, 15.0)]
    r = row(Y_GSPREADBP=None, Y_EFFECTIVEYIELD=18.0, Y_DURATION=600.0)
    assert bp.premium_pp(r, curve) == pytest.approx(4.0)


def test_premium_rejects_maturity_spread_for_a_put_bond():
    curve = [(300.0, 13.0), (900.0, 15.0)]
    r = row(PUTOPTIONDATE="2027-01-01", Y_YIELDDATETYPE="MATDATE", Y_GSPREADBP=400)
    assert bp.premium_pp(r, curve) is None
    assert bp.premium_pp({**r, "Y_YIELDDATETYPE": "OFFER"}, curve) == pytest.approx(4.0)


def test_rule_13_falling_bond():
    rows, u = market()
    u[0]["tr30_pct"] = -3.5          # индекс +1,0 → хуже на 4,5 п.п.
    u[1]["tr30_pct"] = None          # истории нет — исключаем
    u[2]["tr30_pct"] = -1.9          # хуже на 2,9 — проходит
    sel = bp.select(rows, u, ctx(), log=lambda *_: None)
    assert rejected_rules(sel) == {"C0": "13", "C1": "13"}


def test_rule_14_15_16():
    rows, u = market(8)
    sel = bp.select(rows, u, ctx(
        issuer_problem=lambda c: "тревога" if c["secid"] == "C0" else None,
        group_value=lambda g, c: 48_000.0 if c["secid"] == "C1" else 0.0,   # до лимита 2 000 ₽ < 5 000
        mutes={"C2"},
    ), log=lambda *_: None)
    assert rejected_rules(sel) == {"C0": "14", "C1": "15", "C2": "16"}


def test_issuer_cap_by_rating_and_new_issuer_first():
    """Потолок на эмитента по надёжности (AAA 5%, AA+…AA− 3%, A+…A 1,5%, A− 1%), новый эмитент впереди похожего, который уже есть."""
    assert (bp.issuer_cap("AAA"), bp.issuer_cap("AA-"), bp.issuer_cap("A+"), bp.issuer_cap("A"),
            bp.issuer_cap("A-"), bp.issuer_cap("BBB+"), bp.issuer_cap(None)) == (0.05, 0.03, 0.015, 0.015, 0.01, 0.0, 0.0)
    rows, u = market(6, rating="A")            # доходности C0…C5: 17,0…17,5
    held = {"C5": 8_000.0, "C4": 12_000.0}     # A: потолок 15 000 ₽ при портфеле 1 млн
    sel = bp.select(rows, u, ctx(group_value=lambda g, c: held.get(c["secid"], 0.0)), log=lambda *_: None)
    assert rejected_rules(sel).get("C4") == "15"              # до потолка 3 000 ₽ < 5 000
    c5 = next(c for c in sel["ranked"] if c["secid"] == "C5")
    assert c5["room_rub"] == pytest.approx(7_000.0)            # докупить можно только до потолка
    # C5 самая доходная, но эмитент уже есть (−1 п.п.) — новые впереди
    assert [c["secid"] for c in sel["ranked"]][-1] == "C5"
    # Сильно лучше (больше чем на 1 п.п.) — уже есть, но всё равно первым
    rows2, _ = market(6, rating="AA")
    rows2[1] = {**rows2[1], "Y_EFFECTIVEYIELD": 19.0}
    sel2 = bp.select(rows2, [uni(r, "AA") for r in rows2],
                     ctx(group_value=lambda g, c: 10_000.0 if c["secid"] == "C1" else 0.0), log=lambda *_: None)
    assert [c["secid"] for c in sel2["ranked"]][0] == "C1"


def test_issuer_limit_counts_group_from_issuer_groups():
    db.init_db()
    db.save_portfolio([{"isin": "P1", "name": "Банк Альфа БО-1", "sec_type": "bond", "quantity": 40, "currency": "RUB",
                        "report_price": 100.0, "nominal": 1000, "value_rub": 40_000, "secid": "P1"}])
    db.save_bond_card("P1", "P1", {"EMITTER_ID": "1"})       # банк
    db.set_issuer_group("1", "Альфа")
    db.set_issuer_group("2", "Альфа")                         # его ипотечный агент — тот же риск
    c = bp.build_context(TODAY, db.get_portfolio(), {"cash_rub": 960_000}, lambda p: p["value_rub"])
    cand = {"secid": "N1", "isin": "N1", "emitter_id": "2", "name": "Альфа Финанс 01"}
    assert c["portfolio_total"] == 1_000_000
    assert c["group_value"](c["group_of"](cand), cand) == 40_000   # 5% = 50 000, до лимита 10 000
    other = {"secid": "N2", "isin": "N2", "emitter_id": "3", "name": "Другая 01"}
    assert c["group_value"](c["group_of"](other), other) == 0


def test_issuer_problem_from_alert_card_and_held_list():
    db.init_db()
    db.save_portfolio([{"isin": "P1", "name": "Ромашка БО-1", "sec_type": "bond", "quantity": 10, "currency": "RUB",
                        "report_price": 90.0, "nominal": 1000, "value_rub": 9_000, "secid": "P1"}])
    db.save_bond_card("P1", "P1", {"EMITTER_ID": "7"})
    c = bp.build_context(TODAY, db.get_portfolio(), {"cash_rub": 0}, lambda p: p["value_rub"])
    cand = {"secid": "N1", "isin": "N1", "emitter_id": "7", "name": "Ромашка БО-2"}
    assert c["issuer_problem"](cand) is None
    db.add_held_bond("P1")
    c = bp.build_context(TODAY, db.get_portfolio(), {"cash_rub": 0}, lambda p: p["value_rub"])
    assert "держу после дефолта" in c["issuer_problem"](cand)


def test_sorting_tie_prefers_rating_then_turnover():
    a = {"shown_yield": 18.0, "rating": "A", "avg_value_rub": 1}
    b = {"shown_yield": 17.8, "rating": "AA", "avg_value_rub": 1}
    c = {"shown_yield": 17.8, "rating": "AA", "avg_value_rub": 9}
    d = {"shown_yield": 19.0, "rating": "A-", "avg_value_rub": 1}
    import functools
    # Сырые словари без rank_yield сортируются строго по убыванию показателя, при равенстве — рейтинг и оборот
    order = sorted([a, b, c, d], key=functools.cmp_to_key(bp._compare))
    assert order == [d, a, c, b]

    # Через priority_score v2 (net_yield + выпуклая шкала рейтинга) AA (17.8) обходит A (18.0)
    for item in (a, b, c, d):
        item["kind"] = "corp"
        item["rank_yield"], item["rank_factors"] = bp.priority_score(item, TODAY)
    scored_order = sorted([a, b, c, d], key=bp._corp_key)
    assert scored_order == [c, b, d, a]


def test_compare_is_transitive_without_cycles():
    import itertools
    a = {"secid": "A", "shown_yield": 18.0, "rating": "A-", "avg_value_rub": 1}
    b = {"secid": "B", "shown_yield": 17.8, "rating": "AA", "avg_value_rub": 1}
    c = {"secid": "C", "shown_yield": 17.6, "rating": "AAA", "avg_value_rub": 1}
    expected = [bp._corp_key(x) for x in (a, b, c)]
    assert expected == sorted(expected)
    for perm in itertools.permutations([a, b, c]):
        res = sorted(perm, key=functools.cmp_to_key(bp._compare))
        assert [x["secid"] for x in res] == ["A", "B", "C"]


# ---------------------------------------------------------------------------
# Шаг В: разные эмитенты, правило ОФЗ, «ничего не прошло», штуки
# ---------------------------------------------------------------------------

def test_three_different_issuers_and_ofz_rule():
    rows, u = market(5, base_gs=100)           # премии 1,0–1,4 п.п. < 1,5 — риск не оплачен
    u[1]["emitter_id"] = u[0]["emitter_id"]    # два выпуска одного эмитента
    o = ofz_row()
    rows.append(o)
    u.append(uni(o, None))
    sel = bp.select(rows, u, ctx(), log=lambda *_: None)
    fin = bp.assemble(sel, 90_000, ctx())
    names = [p["secid"] for p in fin["picks"]]
    assert names[0] == "SU26000" and fin["ofz_first"]
    assert len(names) == 3 and ("C0" not in names or "C1" not in names)
    assert len({p["group"] for p in fin["picks"]}) == 3


def test_ofz_third_when_few_corporates():
    rows, u = market(1)
    u[0]["rating"] = "AA"
    o = ofz_row()
    rows += [o] + [row(f"F{i}", Y_GSPREADBP=330) for i in range(5)]
    u += [uni(o, None)] + [uni(r, "AA", emitter_id="SAME") for r in rows[-5:]]
    sel = bp.select(rows, u, ctx(), log=lambda *_: None)
    fin = bp.assemble(sel, 300_000, ctx())
    assert [p["kind"] for p in fin["picks"]] == ["corp", "corp", "ofz"]


def test_nothing_passed_text():
    sel = {"ranked": [], "ofz": [], "rejected": [], "counts": {}, "steps": {}}
    fin = bp.assemble(sel, 100_000, ctx())
    assert fin["picks"] == []
    assert bp.format_text({"basis": "report"}, [], 90_000) == (
        "Подходящих облигаций сейчас нет — деньги можно держать в фонде денежного рынка.")


def test_newcomer_scout_red_flag_and_no_answer_skip():
    rows, u = market(5)
    sel = bp.select(rows, u, ctx(in_portfolio=lambda c: False), log=lambda *_: None)
    top = [c["secid"] for c in sel["ranked"]]
    answers = {top[0]: {"red": True, "flags": [{"type": "downgrade", "text": "снижение"}]}, top[1]: None}
    fin = bp.assemble(sel, 300_000, ctx(in_portfolio=lambda c: False),
                      scout_fn=lambda c: answers.get(c["secid"], {"red": False, "flags": []}))
    assert [p["secid"] for p in fin["picks"]] == top[2:5]
    assert fin["scout_used"] == 5


def test_scout_limit_six():
    rows, u = market(10)
    sel = bp.select(rows, u, ctx(in_portfolio=lambda c: False), log=lambda *_: None)
    calls = []
    fin = bp.assemble(sel, 300_000, ctx(in_portfolio=lambda c: False),
                      scout_fn=lambda c: calls.append(1) or {"red": True, "flags": [{"type": "nonpayment"}]})
    assert len(calls) == 6 and fin["picks"] == []


def test_size_formula_accrued_commission_and_offer_volume():
    c = {"offer": 98.1, "accrued": 12.5, "room_rub": float("inf"), "offer_qty": 1000}
    s = bp.size(c, 20_000)
    unit = 98.4 * 10 + 12.5
    assert s["price_limit"] == 98.4 and s["unit_rub"] == pytest.approx(unit)
    assert s["quantity"] == int(20_000 // (unit * 1.001))
    assert bp.size({**c, "offer_qty": 7}, 20_000)["quantity"] == 7
    assert bp.size({**c, "offer_qty": 4}, 20_000) is None          # 4 шт. ≈ 4 000 ₽ < 5 000
    assert bp.size({**c, "offer_qty": None}, 20_000) is None       # объём неизвестен
    assert bp.size({**c, "room_rub": 6_000}, 20_000)["quantity"] == int(6_000 // (unit * 1.001))


def test_size_compares_with_money_market_fund(monkeypatch):
    c = {"offer": 98.1, "accrued": 12.5, "room_rub": float("inf"), "offer_qty": 1000, "shown_yield": 18.0,
         "duration_days": 730}
    monkeypatch.setattr(bp, "fund_rate", lambda: None)
    assert bp.size(c, 20_000) is None                             # нет базы для сравнения с фондом
    monkeypatch.setattr(bp, "fund_rate", lambda: 16.0)            # фонд 16% → 13,9% после налога; бумага 18% → ≈15,6 − 0,1
    assert bp.size(c, 20_000) is not None
    monkeypatch.setattr(bp, "fund_rate", lambda: 18.0)            # фонд не хуже бумаги — смысла нет
    assert bp.size(c, 20_000) is None
    monkeypatch.setattr(bp, "fund_rate", lambda: 17.9)            # после комиссии бумага ниже фонда
    assert bp.size(c, 20_000) is None


def test_size_benefit_is_difference_with_fund(monkeypatch):
    # выгода = разница с фондом, а не весь доход: бумага чуть выше фонда на 5 000 ₽ не проходит правило «минимум 200 ₽»
    c = {"offer": 98.1, "accrued": 0.0, "room_rub": float("inf"), "offer_qty": 1000, "shown_yield": 18.0, "duration_days": 365}
    monkeypatch.setattr(bp, "fund_rate", lambda: 17.0)
    assert bp.size(c, 6_000) is None
    monkeypatch.setattr(bp, "fund_rate", lambda: 10.0)
    assert bp.size(c, 6_000) is not None


def test_fewer_bonds_when_money_small_and_first_weeks_cap():
    rows, u = market(5)
    sel = bp.select(rows, u, ctx(), log=lambda *_: None)
    fin = bp.assemble(sel, 12_000, ctx())          # на троих по 4 000 < 5 000 → две бумаги по 6 000
    assert len(fin["picks"]) == 2
    fin = bp.assemble(sel, 600_000, ctx(per_bond_cap=50_000))
    assert all(p["cost_rub"] <= 50_000 for p in fin["picks"]) and len(fin["picks"]) == 5


def test_text_format():
    p = {"kind": "corp", "name": "Название БО-05", "quantity": 20, "price_limit": 98.4, "cost_rub": 20_100,
         "shown_yield": 18.2, "horizon_date": "2028-03-14", "has_put": False, "rating": "AA-"}
    q = {**p, "name": "Название 002Р-03", "quantity": 19, "price_limit": 101.1, "cost_rub": 19_600, "shown_yield": 17.6,
         "horizon_date": "2027-09-20", "has_put": True, "rating": "A+"}
    text = bp.format_text({"basis": "report", "report_date": "2026-11-10"}, [p, q], 42_000 * 0.9)
    assert text.splitlines()[0] == "💰 Свободно около 42 000 ₽ (по отчёту от 10.11). Куда вложить:"
    assert "1. Купить 20 шт. «Название БО-05» не дороже 98,4% (≈20 100 ₽). Около 18,2% годовых после налога 13% до 14.03.2028, рейтинг AA−." in text
    assert "после налога 13% до оферты 20.09.2027, рейтинг A+. Об оферте напомню." in text
    assert text.endswith("За обеими буду следить сам.")
    assert "присмотр" not in text and "изучите" not in text


# ---------------------------------------------------------------------------
# Раздел 7 п.2: сверка доходности
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("y, dur", [(18.37, 547.5), (16.0, 200.0), (21.5, 900.0), (14.2, 365.0), (19.9, 1000.0)])
def test_shown_yield_within_reserve(y, dur):
    r = row(Y_EFFECTIVEYIELD=y, Y_DURATION=dur)
    shown = bp.shown_yield(r)
    reserve = 0.3 / (dur / 365)
    assert shown <= y
    assert y - shown <= reserve + 0.1 + 1e-9
    assert round(shown, 1) == shown


def test_shown_yield_bigger_reserve_when_offer_far_above_trade_price():
    r = row(Y_EFFECTIVEYIELD=18.0, Y_DURATION=365.0, OFFER=100.0, Y_PRICE=99.0)
    assert bp.shown_yield(r) == pytest.approx(16.7)   # запас 1,3 п.п. цены, а не 0,3


def test_yield_to_offer_required_when_put():
    r = row(BONDSUBTYPE="До оферты (put)", PUTOPTIONDATE=(TODAY + timedelta(days=400)).isoformat(), Y_YIELDDATETYPE="MATDATE")
    assert bp.exchange_yield(r)[0] is None
    assert bp.exchange_yield({**r, "Y_YIELDDATETYPE": "OFFER"})[0] == 18.0


# ---------------------------------------------------------------------------
# Раздел 1: «свободно», повтор, старый отчёт, выходной
# ---------------------------------------------------------------------------

def flow(day: str, coupon: float = 0.0, amort: float = 0.0, isin: str = "B1", estimated: bool = False) -> dict[str, Any]:
    return {"isin": isin, "name": isin, "pay_date": day, "coupon_rub": coupon, "amort_rub": amort, "estimated": estimated}


def test_free_money_each_term():
    acc = {"cash_rub": 50_000, "report_date": "2026-11-05"}
    flows = [
        flow("2026-11-05", coupon=1_000),               # в день отчёта — уже в остатке
        flow("2026-11-06", coupon=1_000),               # +870
        flow("2026-11-09", amort=10_000, isin="B2"),    # +10 000
        flow("2026-11-11", coupon=500, isin="B3"),      # бумага под тревогой — не засчитываем
        flow("2026-11-10", coupon=700, estimated=True),  # сумма не объявлена
        flow("2026-11-12", coupon=2_000),               # сегодня — брокер мог не зачислить
    ]
    m = bp.free_money(acc, flows, TODAY, purchases_rub=7_000, shorts_value_rub=20_000, excluded_isins={"B3"})
    assert m["cash_rub"] == 50_000
    assert m["coupons_net_rub"] == pytest.approx(870)
    assert m["redemptions_rub"] == 10_000
    assert m["purchases_rub"] == 7_000
    assert m["shorts_reserve_rub"] == 10_000
    assert m["fee_reserve_rub"] == 3_000
    assert m["free_rub"] == pytest.approx(50_000 + 870 + 10_000 - 7_000 - 10_000 - 3_000)
    assert len(m["counted"]) == 2 and len(m["skipped"]) == 2


def test_decide_threshold_and_spend_share():
    m = bp.free_money({"cash_rub": 7_000, "report_date": "2026-11-10"}, [], TODAY)
    assert m["free_rub"] == 4_000 and not bp.decide(TODAY, m, [], None)["run"]
    # Граница 5 000 ₽: SPEND_SHARE не должен срезать её ниже MIN_POSITION_RUB (5 000 ₽)
    m5 = bp.free_money({"cash_rub": 8_000, "report_date": "2026-11-10"}, [], TODAY)
    d5 = bp.decide(TODAY, m5, [], None)
    assert m5["free_rub"] == 5_000 and d5["run"] and d5["amount_rub"] == pytest.approx(5_000)
    m = bp.free_money({"cash_rub": 23_000, "report_date": "2026-11-10"}, [], TODAY)
    d = bp.decide(TODAY, m, [], None)
    assert d["run"] and d["amount_rub"] == pytest.approx(18_000)


def test_repeat_not_more_than_once_in_7_days():
    m = bp.free_money({"cash_rub": 50_000, "report_date": "2026-11-10"}, [], TODAY)
    last = {"date": "2026-11-09", "report_date": "2026-11-10", "payments": []}
    assert not bp.decide(TODAY, m, [], last)["run"]
    assert bp.decide(TODAY, m, [], {**last, "date": "2026-11-05"})["run"]           # прошло 7 дней
    assert bp.decide(TODAY, m, [], {**last, "report_date": "2026-11-03"})["run"]    # новый отчёт
    new_pay = [flow("2026-11-11", amort=15_000, isin="B9")]
    assert bp.decide(TODAY, m, new_pay, last)["run"]                                 # новая выплата ≥ 10 000


def test_old_report_only_big_redemption():
    acc = {"cash_rub": 500_000, "report_date": "2026-10-20"}         # 23 дня — остатку не верим
    m = bp.free_money(acc, [], TODAY)
    assert not bp.decide(TODAY, m, [], None)["run"]
    flows = [flow("2026-11-09", amort=20_000), flow("2026-11-10", amort=9_000, isin="B2")]
    d = bp.decide(TODAY, m, flows, None)
    assert d["run"] and d["basis"] == "payment" and d["amount_rub"] == pytest.approx(18_000)
    assert not bp.decide(TODAY, m, [flow("2026-11-01", amort=20_000)], None)["run"]  # старше 7 дней


def test_notice_three_trading_days_before_redemption():
    ahead = ["2026-11-13", "2026-11-16", "2026-11-17", "2026-11-18"]
    flows = [flow("2026-11-17", amort=30_000, isin="B1"), flow("2026-11-18", amort=30_000, isin="B2"),
             flow("2026-11-16", amort=5_000, isin="B3")]
    lines = bp.notice_lines(TODAY, flows, ahead, set())
    assert [k for k, _ in lines] == ["B1|2026-11-17"]
    assert lines[0][1].startswith("💰 17.11 придут ~30 000 ₽")
    assert "варианты пришлю на следующий день после выплаты" in lines[0][1]
    assert bp.notice_lines(TODAY, flows, ahead, {"B1|2026-11-17"}) == []


def test_weekend_and_holiday_no_pick(monkeypatch):
    monkeypatch.setattr(bp, "enabled", lambda: True)
    saturday = datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)
    assert bp.run(now=saturday)["status"] == "not_trading_day"
    holiday = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)
    assert bp.run(now=holiday)["status"] == "not_trading_day"


def test_switch_off_by_default(monkeypatch):
    monkeypatch.delenv("BOND_PICKER_ENABLED", raising=False)
    assert bp.run()["status"] == "off"
    assert bp.nightly() is None


def test_trading_now_majority():
    assert bp._trading_now([{"TRADINGSTATUS": "T"}, {"TRADINGSTATUS": "T"}, {"TRADINGSTATUS": "B"}])
    assert not bp._trading_now([{"TRADINGSTATUS": "N"}, {"TRADINGSTATUS": "T"}])


def test_ratings_gate_and_stale_universe(monkeypatch):
    monkeypatch.setattr(bp, "enabled", lambda: True)
    monkeypatch.setattr(bp, "money_inputs", lambda *a: {"flows": [], "purchases_rub": 0, "shorts_value_rub": 0, "excluded": set()})
    db.set_state("account", {"cash_rub": 100_000, "report_date": "2026-11-10"})
    now = datetime(2026, 11, 12, 12, 0, tzinfo=timezone.utc)
    db.set_state(bp.STATE_UNIVERSE, {"date": "2026-11-12", "ratings_coverage": 0.5})
    assert bp.run(now=now, value_fn=lambda p: 0)["status"] == "ratings_incomplete"
    db.set_state(bp.STATE_UNIVERSE, {"date": "2026-11-05", "ratings_coverage": 0.9})
    assert bp.run(now=now, value_fn=lambda p: 0)["status"] == "no_universe"


def test_tr30_uses_calendar_window():
    bars = [{"trade_date": (TODAY - timedelta(days=k)).isoformat(), "tr": 100 + (40 - k) * 0.1} for k in range(40, 0, -1)]
    assert bp.tr30(bars, TODAY) == pytest.approx((bars[-1]["tr"] / bars[10]["tr"] - 1) * 100)
    assert bp.tr30(bars[:20], TODAY) is None   # история оборвалась


# ---------------------------------------------------------------------------
# Сайт: «Купил» с отменой и «Не надо»
# ---------------------------------------------------------------------------

def test_site_buttons_bought_cancel_mute(monkeypatch):
    from fastapi.testclient import TestClient
    import app as app_module
    monkeypatch.setattr(app_module, "auth_dependency", lambda request: None)
    client = TestClient(app_module.app)
    db.set_state("account", {"cash_rub": 100_000, "report_date": "2026-11-10"})
    ids = db.save_bond_picks([{"run_id": "r1", "kind": "pick", "isin": "RU000X", "secid": "RU000X", "name": "Тест БО-1",
                               "quantity": 10, "price_limit": 99.3, "cost_rub": 10_000, "yield_pct": 18.0,
                               "details": {"accrued": 5.0, "kind": "corp"}}])
    pid = ids[0]
    r = client.post(f"/api/bond-picks/{pid}/bought", headers={"X-Requested-With": "XMLHttpRequest"}, json={"quantity": "10", "price": "99,1"})
    assert r.status_code == 200, r.text
    port = {p["isin"]: p for p in db.get_portfolio()}
    assert port["RU000X"]["quantity"] == 10
    assert bp.bought_since_report("2026-11-10") == pytest.approx(10 * (991 + 5) * 1.001)
    assert client.post(f"/api/bond-picks/{pid}/bought", headers={"X-Requested-With": "XMLHttpRequest"}, json={"quantity": 1}).status_code == 409
    assert client.post(f"/api/bond-picks/{pid}/cancel", headers={"X-Requested-With": "XMLHttpRequest"}).status_code == 200
    assert "RU000X" not in {p["isin"] for p in db.get_portfolio()}
    assert client.post(f"/api/bond-picks/{pid}/mute", headers={"X-Requested-With": "XMLHttpRequest"}).status_code == 200
    assert "RU000X" in db.get_bond_mutes(date.today().isoformat())
    assert client.post(f"/api/bond-picks/{pid}/bought", headers={"X-Requested-With": "XMLHttpRequest"}, json={"quantity": "2.5"}).status_code == 400
    view = bp.site_view()
    assert view and view["items"][0]["status"] == "muted"
    html = client.get("/").text
    # После отказа от последней бумаги колонка БС остаётся, предложение исчезает.
    assert 'id="bond-pick"' in html
    broker = html.split('id="bond-pick"', 1)[1].split('</section>', 1)[0]
    assert 'Тест БО-1' not in broker and 'RU000X' not in broker


# ---------------------------------------------------------------------------
# По итогам аудита помощника 12.11
# ---------------------------------------------------------------------------

def test_old_report_second_payment_counts_only_new_money():
    m = bp.free_money({"cash_rub": 0, "report_date": "2026-10-01"}, [], TODAY)
    flows = [flow("2026-11-09", amort=50_000, isin="A"), flow("2026-11-11", amort=12_000, isin="B")]
    last = {"date": "2026-11-10", "report_date": "2026-10-01", "payments": ["A|2026-11-09"]}
    d = bp.decide(TODAY, m, flows, last)
    assert d["run"] and d["amount_rub"] == pytest.approx(12_000 * 0.9) and d["payment_key"] == "B|2026-11-11"
    assert not bp.decide(TODAY, m, flows, {**last, "payments": ["A|2026-11-09", "B|2026-11-11"]})["run"]


def test_purchase_from_pick_made_before_report_is_subtracted():
    ids = db.save_bond_picks([{"run_id": "r0", "kind": "pick", "isin": "X1", "secid": "X1", "name": "X",
                               "created_at": "2026-11-08T10:00:00+00:00", "details": {"accrued": 0}}])
    db.set_bond_pick_status(ids[0], "bought", 10, 100.0)   # нажато сегодня, после отчёта от 10.11
    assert bp.bought_since_report("2026-11-10") == pytest.approx(10_000 * 1.001)


def test_median_ignores_outliers():
    rows, u = market(5)                                   # премии 3,0–3,4
    for i in range(4):                                    # четыре «ошибки данных» по 9 п.п.
        r = row(f"X{i}", Y_GSPREADBP=900)
        rows.append(r)
        u.append(uni(r))
    odd = row("ODD", Y_GSPREADBP=560)                     # медиана без выбросов 3,2 + 2 < 5,6
    rows.append(odd)
    u.append(uni(odd))
    sel = bp.select(rows, u, ctx(), log=lambda *_: None)
    assert rejected_rules(sel)["ODD"] == "12"


def test_live_offer_rechecks_card_early_repayment():
    rows, u = market(1)
    rows[0]["OFFER"], rows[0]["BID"] = 101.0, 100.8
    cards = {"C0": {"card": {**GOOD_CARD, "EARLYREPAYMENT": "1"}}}
    sel = bp.select(rows, u, ctx(cards=cards), log=lambda *_: None)
    assert rejected_rules(sel) == {"C0": "6"}


def test_card_without_bond_type_excluded():
    card = dict(GOOD_CARD)
    del card["BOND_TYPE"]
    assert bp.card_reject(card, 99.0)[0] == "2"


def test_price_limit_rounded_down_same_on_site_and_text():
    s = bp.size({"offer": 98.176, "accrued": 0.0, "room_rub": float("inf"), "offer_qty": 100}, 20_000)
    assert s["price_limit"] == 98.47
    text = bp.format_text({"basis": "report", "report_date": "2026-11-10"},
                          [{**s, "kind": "ofz", "name": "ОФЗ", "shown_yield": 14.0, "horizon_date": "2028-01-01"}], 20_000)
    assert "не дороже 98,47%" in text


def test_unrecognized_rating_excluded(monkeypatch):
    import httpx
    import ratings

    class Resp:
        status_code = 200
        text = "Кредитный рейтинг АКРА AA-(RU) НКР AX+"

    class Client:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def get(self, url): return Resp()

    monkeypatch.setattr(httpx, "Client", Client)
    ratings.refresh_for(["RU1"], pause=0)
    row_ = db.get_ratings()["RU1"]
    assert row_["rating"] is None and "не распознано" in row_["details"]


def test_cancel_after_report_reupload_does_not_touch_portfolio(monkeypatch):
    from fastapi.testclient import TestClient
    import app as app_module
    monkeypatch.setattr(app_module, "auth_dependency", lambda request: None)
    client = TestClient(app_module.app)
    db.set_state("account", {"cash_rub": 100_000, "report_date": "2026-11-10"})
    db.save_portfolio([{"isin": "RU000X", "name": "Тест БО-1", "sec_type": "bond", "quantity": 5, "currency": "RUB"}])
    pid = db.save_bond_picks([{"run_id": "r1", "kind": "pick", "isin": "RU000X", "secid": "RU000X", "name": "Тест БО-1",
                               "quantity": 10, "price_limit": 99.3, "details": {"accrued": 0}}])[0]
    assert client.post(f"/api/bond-picks/{pid}/bought", headers={"X-Requested-With": "XMLHttpRequest"}, json={"quantity": 10}).status_code == 200
    assert {p["isin"]: p["quantity"] for p in db.get_portfolio()}["RU000X"] == 15
    # тот же отчёт загрузили снова: в портфеле опять 5 штук из ВТБ
    db.save_portfolio([{"isin": "RU000X", "name": "Тест БО-1", "sec_type": "bond", "quantity": 5, "currency": "RUB"}])
    assert client.post(f"/api/bond-picks/{pid}/cancel", headers={"X-Requested-With": "XMLHttpRequest"}).status_code == 200
    assert {p["isin"]: p["quantity"] for p in db.get_portfolio()}["RU000X"] == 5
    assert client.post(f"/api/bond-picks/{pid}/cancel", headers={"X-Requested-With": "XMLHttpRequest"}).status_code == 409


# ---------------------------------------------------------------------------
# Правки описания 12.11 после сухого прогона: порог +1,5 п.п. и правило 13а «эмитент целиком»
# ---------------------------------------------------------------------------

def test_rule_12_threshold_one_and_half():
    rows, u = market(6)                                     # премии 3,0–3,5; с двумя новыми медиана 3,35
    near = row("NEAR", Y_GSPREADBP=470)                     # 4,70 ≤ 3,35 + 1,5 — проходит
    over = row("OVER", Y_GSPREADBP=520)                     # 5,20 > 4,85 — отсекается (при +2 прошла бы)
    rows += [near, over]
    u += [uni(near), uni(over)]
    sel = bp.select(rows, u, ctx(), log=lambda *_: None)
    assert rejected_rules(sel) == {"OVER": "12"}
    assert bp.PREMIUM_OVER_MEDIAN_PP == 1.5


def test_rule_13a_whole_issuer_from_liquid_issue():
    rows, u = market(6)
    a1, a2 = row("A1", Y_GSPREADBP=320), row("A2", Y_GSPREADBP=310)
    rows += [a1, a2]
    u += [uni(a1, emitter_id="ISS"), uni(a2, emitter_id="ISS", tr30_pct=-4.0)]   # A2 падает (правило 13)
    sel = bp.select(rows, u, ctx(), log=lambda *_: None)
    assert rejected_rules(sel) == {"A2": "13", "A1": "13а"}
    assert sel["counts"]["13а"] == 1
    assert "A2" in next(r["note"] for r in sel["rejected"] if r["secid"] == "A1") or "Компания A2" in next(
        r["note"] for r in sel["rejected"] if r["secid"] == "A1")


def test_rule_13a_illiquid_issue_counts():
    rows, u = market(6)
    good, thin = row("G1", Y_GSPREADBP=320), row("T1", Y_GSPREADBP=700)   # неликвидный выпуск — «подозрительно доходный»
    rows += [good, thin]
    u += [uni(good, emitter_id="ISS"), uni(thin, emitter_id="ISS", reject_rule="10", avg_value_rub=10_000)]
    sel = bp.select(rows, u, ctx(), log=lambda *_: None)
    assert rejected_rules(sel) == {"G1": "13а"}          # сам неликвидный в счётчик не попадает
    assert sel["tainted"]["e:ISS"]["secid"] == "T1"


def test_rule_13a_ignores_missing_data_and_bad_quote():
    rows, u = market(6)
    good = row("G1", Y_GSPREADBP=320)
    no_hist = row("H1", Y_GSPREADBP=320)
    bad_quote = row("Q1", Y_GSPREADBP=-1400)
    no_rating = row("R1", Y_GSPREADBP=900)
    rows += [good, no_hist, bad_quote, no_rating]
    u += [uni(good, emitter_id="ISS"), uni(no_hist, emitter_id="ISS", reject_rule="10", tr30_pct=None),
          uni(bad_quote, emitter_id="ISS", reject_rule="10"),
          uni(no_rating, emitter_id="ISS", reject_rule="11", rating=None)]   # не прошёл 11 — не учитываем
    sel = bp.select(rows, u, ctx(), log=lambda *_: None)
    assert "G1" in [c["secid"] for c in sel["ranked"]]
    assert sel["tainted"] == {}


def test_rule_13a_uses_issuer_groups():
    rows, u = market(6)
    bank, agent = row("B1", Y_GSPREADBP=320), row("B2", Y_GSPREADBP=800)
    rows += [bank, agent]
    u += [uni(bank, emitter_id="BANK"), uni(agent, emitter_id="AGENT", reject_rule="10")]
    group = {"BANK": "g:Банк", "AGENT": "g:Банк"}
    sel = bp.select(rows, u, ctx(group_of=lambda c: group.get(c.get("emitter_id"), f"e:{c.get('emitter_id')}")),
                    log=lambda *_: None)
    assert rejected_rules(sel) == {"B1": "13а"}


def test_scout_not_repeated_for_red_issuer():
    rows, u = market(5)
    u[1]["emitter_id"] = u[0]["emitter_id"]
    sel = bp.select(rows, u, ctx(in_portfolio=lambda c: False), log=lambda *_: None)
    first_group = sel["ranked"][0]["group"]
    calls = []

    def scout(c):
        calls.append(c["secid"])
        return {"red": c["group"] == first_group, "flags": [{"type": "downgrade"}]}

    bp.assemble(sel, 300_000, ctx(in_portfolio=lambda c: False), scout_fn=scout)
    assert len([x for x in calls if x in ("C0", "C1")]) == 1


# ---------------------------------------------------------------------------
# Консилиум 13.11 (Astra, GLM): исправленные находки
# ---------------------------------------------------------------------------

def test_old_report_payment_minus_purchases_after_report():
    m = bp.free_money({"cash_rub": 0, "report_date": "2026-10-01"}, [], TODAY, purchases_rub=95_000)
    d = bp.decide(TODAY, m, [flow("2026-11-11", amort=100_000)], None)
    assert not d["run"] and "потрачено" in d["why"]
    m = bp.free_money({"cash_rub": 0, "report_date": "2026-10-01"}, [], TODAY, purchases_rub=50_000)
    assert bp.decide(TODAY, m, [flow("2026-11-11", amort=100_000)], None)["amount_rub"] == pytest.approx(45_000)


def test_future_report_date_rejected():
    m = bp.free_money({"cash_rub": 500_000, "report_date": "2027-11-10"}, [], TODAY)
    assert not bp.decide(TODAY, m, [], None)["run"]


def test_currency_payments_not_rubles():
    acc = {"cash_rub": 0, "report_date": "2026-11-05"}
    fl = {**flow("2026-11-09", amort=85_000), "currency": "USD"}
    m = bp.free_money(acc, [fl], TODAY)
    assert m["redemptions_rub"] == 0 and m["skipped"][0]["why"].startswith("валютная")
    assert bp.big_payments([fl], TODAY - timedelta(days=7), TODAY) == []


def test_purchase_on_report_day_msk_is_subtracted():
    ids = db.save_bond_picks([{"run_id": "r", "kind": "pick", "isin": "X1", "secid": "X1", "details": {"accrued": 0}}])
    db.set_bond_pick_status(ids[0], "bought", 10, 100.0)
    with db.get_conn() as conn:   # 21:30 UTC 09.11 = 00:30 МСК 10.11 — день отчёта
        conn.execute("UPDATE bond_picks SET bought_at = '2026-11-09T21:30:00+00:00' WHERE id = ?", (ids[0],))
    assert bp.bought_since_report("2026-11-10") > 0
    assert bp.bought_since_report("2026-11-11") == 0


def test_unknown_accrued_and_missing_card_excluded():
    rows, u = market(8)
    rows[0]["ACCRUEDINT"] = None
    cards = {f"C{i}": {"card": GOOD_CARD} for i in range(8) if i != 2}   # у C2 карточки нет
    sel = bp.select(rows, u, ctx(cards=cards), log=lambda *_: None)
    assert rejected_rules(sel) == {"C0": "2", "C2": "8"}


def test_nan_and_negative_prices():
    assert bp._f(float("nan")) is None and bp._f("inf") is None
    assert bp.static_reject(row(OFFER=-1.0, BID=-2.0), TODAY, live=True)[0] == "7"
    assert bp.static_reject(row(OFFER=99.0, BID=99.5), TODAY, live=True)[0] == "7"   # покупка выше продажи
    assert bp.shown_yield(row(Y_EFFECTIVEYIELD=float("nan"))) is None


def test_call_checked_on_limit_price_and_call_offer_dates():
    r = row(CALLOPTIONDATE="2027-06-01", BONDSUBTYPE="До оферты (call)", OFFER=100.4, BID=100.2)
    assert bp.static_reject(r, TODAY, live=True)[0] == "6"          # 100,4 + 0,3 > 100,5
    r = row(BONDSUBTYPE="До оферты (call)", OFFERDATE="2027-12-01", OFFER=99.0)
    assert bp.static_reject(r, TODAY, live=True)[0] == "6"          # чья это дата выкупа — непонятно
    # дата выкупа без подвида «пут» пут-офертой не считается
    assert bp.horizon_date(row(OFFERDATE="2027-12-01"))[1] is False


def test_yield_to_offer_without_put_rejected_and_unknown_trade_price():
    assert bp.exchange_yield(row(Y_YIELDDATETYPE="OFFER"))[0] is None
    assert bp.shown_yield(row(Y_PRICE=None)) is None


def test_rule_13a_falling_seen_even_without_premium():
    rows, u = market(6)
    good, thin = row("G1", Y_GSPREADBP=320), row("T1", Y_GSPREADBP=None, Y_DURATION=None)
    rows += [good, thin]
    u += [uni(good, emitter_id="ISS"), uni(thin, emitter_id="ISS", reject_rule="10", tr30_pct=-10.0)]
    sel = bp.select(rows, u, ctx(), log=lambda *_: None)
    assert rejected_rules(sel).get("G1") is None   # T1 без дюрации отсекается раньше
    rows[-1]["Y_DURATION"] = 500
    sel = bp.select(rows, u, ctx(), log=lambda *_: None)
    assert rejected_rules(sel)["G1"] == "13а"


def test_alert_on_other_issue_of_issuer_outside_portfolio():
    db.init_db()
    db.save_bond_card("OLD", "OLD", {"EMITTER_ID": "55"})           # выпуск, которого уже нет в портфеле
    db.add_held_bond("OLD")
    c = bp.build_context(TODAY, [], {"cash_rub": 1_000_000}, lambda p: 0)
    assert "держу после дефолта" in c["issuer_problem"]({"secid": "NEW", "isin": "NEW", "emitter_id": "55", "name": "X"})


def test_scout_unknown_flag_type_is_red(monkeypatch):
    import scout
    monkeypatch.setattr(scout, "_llm_available", lambda *args: True)
    monkeypatch.setattr(scout, "_call_llm_json", lambda *a, **k: {"flags": [{"type": "technical_default", "text": "не выплачен купон"}]})
    assert scout.check_issuer("Ромашка", TODAY)["red"]
    monkeypatch.setattr(scout, "_call_llm_json", lambda *a, **k: {"summary": "ничего"})   # нет поля flags
    assert scout.check_issuer("Лютик", TODAY) is None


def test_cancel_one_of_two_purchases_same_bond(monkeypatch):
    from fastapi.testclient import TestClient
    import app as app_module
    monkeypatch.setattr(app_module, "auth_dependency", lambda request: None)
    client = TestClient(app_module.app)
    db.set_state("account", {"cash_rub": 100_000, "report_date": "2026-11-10"})
    ids = db.save_bond_picks([{"run_id": "same-run", "kind": "pick", "isin": "RU0Y", "secid": "RU0Y", "name": "Y",
                               "quantity": 30, "price_limit": 99.0, "details": {"accrued": 0, "has_put": True,
                                                                               "horizon_date": "2027-09-01"}}
                              for i in range(2)])
    assert client.post(f"/api/bond-picks/{ids[0]}/bought", headers={"X-Requested-With": "XMLHttpRequest"}, json={"quantity": 20}).status_code == 200
    assert client.post(f"/api/bond-picks/{ids[1]}/bought", headers={"X-Requested-With": "XMLHttpRequest"}, json={"quantity": 10}).status_code == 200
    port = {p["isin"]: p for p in db.get_portfolio()}
    assert port["RU0Y"]["quantity"] == 30 and port["RU0Y"]["offer_date"] == "2027-09-01"
    assert client.post(f"/api/bond-picks/{ids[0]}/cancel", headers={"X-Requested-With": "XMLHttpRequest"}).status_code == 200
    assert {p["isin"]: p["quantity"] for p in db.get_portfolio()}["RU0Y"] == 10


def test_no_report_no_run_and_broken_state():
    m = bp.free_money({}, [], TODAY)
    assert not bp.decide(TODAY, m, [flow("2026-11-11", amort=50_000)], None)["run"]
    m = bp.free_money({"cash_rub": 50_000, "report_date": "2026-11-10"}, [], TODAY)
    assert bp.decide(TODAY, m, [], {"date": "мусор"})["run"]


def test_stale_card_excluded():
    rows, u = market(6)
    old = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat()
    fresh = datetime.now(timezone.utc).isoformat()
    cards = {f"C{i}": {"card": GOOD_CARD, "fetched_at": old if i == 0 else fresh} for i in range(6)}
    sel = bp.select(rows, u, ctx(cards=cards), log=lambda *_: None)
    assert rejected_rules(sel) == {"C0": "8"}


def test_unknown_emitter_in_portfolio_blocks_pick(monkeypatch):
    import moex_client
    monkeypatch.setattr(bp, "enabled", lambda: True)
    monkeypatch.setattr(bp, "money_inputs", lambda *a: {"flows": [], "purchases_rub": 0, "shorts_value_rub": 0, "excluded": set()})
    sent = []
    import tg_notifier
    monkeypatch.setattr(tg_notifier, "send_telegram_text", lambda t, **kw: sent.append(t) or True)
    monkeypatch.setattr(moex_client, "fetch_board", lambda b: [row(f"{b}{i}", BOARDID=b) for i in range(1000 if b == "TQCB" else 20)])
    asked = []
    monkeypatch.setattr(moex_client, "get_security_card", lambda secid: asked.append(secid) or (
        {"EMITTER_ID": "9"} if secid == "P2" else {"TYPE": "exchange_bond"}))
    db.save_portfolio([{"isin": "P1", "secid": "P1", "name": "Загадка БО-1", "sec_type": "bond", "quantity": 1, "currency": "RUB"},
                       {"isin": "P2", "secid": "P2", "name": "Ясно БО-1", "sec_type": "bond", "quantity": 1, "currency": "RUB"}])
    db.set_state("account", {"cash_rub": 100_000, "report_date": "2026-11-10"})
    db.set_state(bp.STATE_UNIVERSE, {"date": "2026-11-12", "ratings_coverage": 1.0})
    now = datetime(2026, 11, 12, 12, 0, tzinfo=timezone.utc)
    res = bp.run(now=now, value_fn=lambda p: 0)
    assert res["status"] == "portfolio_incomplete" and res["unknown"] == ["Загадка БО-1"]
    assert set(asked) == {"P1", "P2"} and sent == []
    view = bp.site_view(now)
    assert view["none"] and "данные портфеля неполные" in view["text"]
    # карточку дозапросили и эмитент нашёлся — запрет снимается
    monkeypatch.setattr(moex_client, "get_security_card", lambda secid: {"EMITTER_ID": "1"})
    assert bp.portfolio_emitters_unknown(db.get_portfolio()) == []


def test_purchase_tapped_before_report_upload_is_not_subtracted_twice():
    # 15.11: отчёт за 13.11 уже содержит покупки 13.11 — после его загрузки нажатия «Купил» из денег не вычитаем
    ids = db.save_bond_picks([{"run_id": "r", "kind": "week", "isin": "X1", "secid": "X1", "details": {"accrued": 0}},
                              {"run_id": "r", "kind": "week", "isin": "X2", "secid": "X2", "details": {"accrued": 0}}])
    db.set_bond_pick_status(ids[0], "bought", 10, 100.0)
    with db.get_conn() as conn:
        conn.execute("UPDATE bond_picks SET bought_at = '2026-11-13T17:14:00+00:00' WHERE id = ?", (ids[0],))
    assert bp.bought_since_report("2026-11-13") > 0          # отчёт ещё не загружали — деньги вычитаются
    db.save_portfolio([{"isin": "X1", "name": "X", "sec_type": "bond", "quantity": 10, "currency": "RUR"}])
    assert bp.bought_since_report("2026-11-13") == 0         # портфель и деньги теперь из отчёта
    db.set_bond_pick_status(ids[1], "bought", 5, 100.0)      # нажато уже после загрузки — снова вычитаем
    with db.get_conn() as conn:
        conn.execute("UPDATE bond_picks SET bought_at = '2099-01-01T10:00:00+00:00' WHERE id = ?", (ids[1],))
    assert bp.bought_since_report("2026-11-13") == pytest.approx(5_000 * 1.001)


def _picked(secid, sector, sector_room, offer_qty=1000):
    return {"secid": secid, "isin": secid, "kind": "corp", "offer": 100.0, "accrued": 0.0, "offer_qty": offer_qty,
            "sector": sector, "sector_room_rub": sector_room, "group": f"e:{secid}", "room_rub": 1_000_000.0}


def test_sector_room_shared_across_picks():
    # остаток отрасли 12 000 ₽: две бумаги по 10 000 ₽ вместе не должны его превысить
    out = bp.size_all([_picked("A1", "нефть", 12_000.0), _picked("A2", "нефть", 12_000.0), _picked("A3", "банки", 12_000.0)],
                      10_000.0)
    by = {s["secid"]: s["cost_rub"] for s in out}
    assert sum(v for k, v in by.items() if k != "A3") <= 12_000.0
    assert by["A1"] > by.get("A2", 0) and "A3" in by           # другая отрасль — свой остаток


def test_issuers_json_failure_logged_once_a_day(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "x.db")
    monkeypatch.setattr(bp, "ISSUERS_PATH", tmp_path / "missing.json")
    assert bp.load_issuers() == {} and bp.load_issuers() == {}
    assert len([f for f in db.get_task_failures(1) if f["task"] == "issuers_json"]) == 1


def test_small_debt_halves_issuer_cap_unknown_debt_unchanged():
    rows, u = market(6, rating="A")             # потолок A: 15 000 ₽ при портфеле 1 млн
    sel = bp.select(rows, u, ctx(debts={"C0": 0.5, "C1": 5.0}), log=lambda *_: None)
    room = {c["secid"]: c["room_rub"] for c in sel["ranked"]}
    assert room["C0"] == pytest.approx(7_500.0)     # долг 0,5 млрд < 1 — вдвое меньше
    assert room["C1"] == pytest.approx(15_000.0)    # долг 5 млрд — как было
    assert room["C2"] == pytest.approx(15_000.0)    # долг неизвестен — без изменений


def test_long_corporate_horizon_rejected_in_plain_words_ofz_untouched():
    far = (TODAY + timedelta(days=4 * 365)).isoformat()
    rule, why = bp.static_reject(row(MATDATE=far), TODAY)
    assert rule == "5" and "больше 3 лет" in why and "исследование 17.11" in why
    # пут-оферта раньше погашения — считается оферта: до неё меньше 3 лет — проходит
    near_put = row(MATDATE=(TODAY + timedelta(days=6 * 365)).isoformat(), BONDSUBTYPE="До оферты (put)",
                   PUTOPTIONDATE=(TODAY + timedelta(days=500)).isoformat())
    assert bp.static_reject(near_put, TODAY) is None
    # длинная рублёвая ОФЗ-ПД (> 3 лет) теперь проходит правило 5 (раньше ошибочно резалась!)
    assert bp.static_reject(ofz_row(MATDATE=far), TODAY) is None
    # но слишком короткая ОФЗ (< 6 мес.) по-прежнему отсекается правилом 5
    too_short = (TODAY + timedelta(days=60)).isoformat()
    assert bp.static_reject(ofz_row(MATDATE=too_short), TODAY)[0] == "5"


def test_below_aa_minus_total_cap_rejects_and_shares_room():
    # облигаций 1 000 000 ₽, из них ниже AA− уже 290 000 (29%): остаток (0,3·1e6 − 2,9e5)/0,7 ≈ 14 286 ₽
    rows, u = market(6, rating="A")
    state = (290_000.0, 1_000_000.0, 600_000.0)
    sel = bp.select(rows, u, ctx(low_state=state), log=lambda *_: None)
    assert all(c["low_room_rub"] == pytest.approx(10_000.0 / 0.7) for c in sel["ranked"])
    out = bp.size_all([{**sel["ranked"][0], "offer": 100.0, "accrued": 0.0, "offer_qty": 1000},
                       {**sel["ranked"][1], "offer": 100.0, "accrued": 0.0, "offer_qty": 1000}], 10_000.0)
    assert sum(s["cost_rub"] for s in out) <= 10_000.0 / 0.7 + 1e-6          # общий остаток на выдачу
    # предел исчерпан — бумага ниже AA− отсекается с причиной простыми словами
    sel = bp.select(rows, u, ctx(low_state=(310_000.0, 1_000_000.0, 600_000.0)), log=lambda *_: None)
    assert sel["ranked"] == [] and all("ниже AA−" in r["note"] for r in sel["rejected"] if r["rule"] == "15")
    # бумага AA и выше предел не трогает
    rows2, u2 = market(6, rating="AA")
    assert len(bp.select(rows2, u2, ctx(low_state=(310_000.0, 1_000_000.0, 600_000.0)), log=lambda *_: None)["ranked"]) == 6


def _ofz(name: str, y: float, days: int = 730) -> dict[str, Any]:
    return {"secid": name, "isin": name, "name": name, "kind": "ofz", "group": f"ofz:{name}", "offer": 98.0, "accrued": 5.0,
            "offer_qty": 1000, "shown_yield": y, "duration_days": days, "horizon_date": "2028-06-01", "premium": 0.0,
            "sector": None}


def test_best_ofz_takes_highest_after_tax_that_passes_size(monkeypatch):
    monkeypatch.setattr(bp, "fund_rate", lambda: 13.0 - bp.FUND_RATE_DISCOUNT_PP)   # фонд ≈12,5 → после налога ≈10,9
    short, long_ = _ofz("SU_SHORT", 12.0, 200), _ofz("SU_LONG", 14.8, 1000)
    # самая короткая сама не проходит фонд, более доходная — проходит: берём её, а не первую по сроку
    assert bp.best_ofz([short, long_], 10_000)["secid"] == "SU_LONG"
    # ни одна не проходит — None (долю отдаём корпоративным)
    monkeypatch.setattr(bp, "fund_rate", lambda: 30.0)
    assert bp.best_ofz([short, long_], 10_000) is None


def test_assemble_gives_ofz_share_to_corporates_when_no_ofz_passes(monkeypatch):
    rows, u = market(5)
    sel = bp.select(rows, u, ctx(), log=lambda *_: None)
    sel["ofz"] = [_ofz("SU_X", 5.0, 500)]
    monkeypatch.setattr(bp, "fund_rate", lambda: 12.0)
    fin = bp.assemble(sel, 45_000, ctx())
    assert all(p["kind"] != "ofz" for p in fin["picks"]) and fin["ofz_first"] is False
    assert len(fin["picks"]) >= 1


def test_fund_rate_is_key_rate_minus_discount(monkeypatch):
    monkeypatch.setattr(bp.db, "get_latest_regime", lambda *a, **k: {"key_rate": 14.0})
    assert bp.fund_rate() == pytest.approx(14.0 - bp.FUND_RATE_DISCOUNT_PP)


# ---------------------------------------------------------------------------
# Правило 13б: резкое падение (18.11.2026, R-Vision 3)
# ---------------------------------------------------------------------------

def _drop_market(last: float | None = 91.5, prev: float | None = 98.5, **extra: Any):
    rows, u = market()
    # оборот за сегодня по умолчанию выше порога правила 13б (19.11.2026), чтобы «за день» работало
    rows[0].update(LAST=last, PREVPRICE=prev, WAPRICE=last, **{"VALTODAY": 5_000_000, **extra})
    return rows, u


def test_rule_13b_drop_in_a_day_blocks_bond_and_issuer():
    rows, u = _drop_market()
    rows[1]["SHORTNAME"] = "Компания C0 серия 2"
    u[1]["emitter_id"] = u[0]["emitter_id"]          # тот же эмитент: «R-Vision 2» упал вместе с «R-Vision 3»
    sel = bp.select(rows, u, ctx(index_change_pct=0.1), log=lambda *_: None)
    rules = rejected_rules(sel)
    assert rules["C0"] == "13б" and rules["C1"] == "13а"
    assert [d["secid"] for d in sel["new_drops"]] == ["C0"] and sel["new_drops"][0]["kind"] == "day"
    assert sel["new_drops"][0]["until"] == bp.drop_block_until(TODAY).isoformat()


def test_rule_13b_index_fall_offsets_and_small_drop_passes():
    rows, u = _drop_market(last=95.0, prev=98.5)            # −3,55%
    sel = bp.select(rows, u, ctx(index_change_pct=-1.0), log=lambda *_: None)   # хуже индекса на 2,55 — не режем
    assert "C0" not in rejected_rules(sel) and not sel["new_drops"]
    sel = bp.select(rows, u, ctx(index_change_pct=0.0), log=lambda *_: None)
    assert rejected_rules(sel)["C0"] == "13б"


def test_rule_13b_no_index_counts_zero_and_logs():
    rows, u = _drop_market()
    logs: list[str] = []
    sel = bp.select(rows, u, ctx(), log=logs.append)         # живого индекса нет
    assert rejected_rules(sel)["C0"] == "13б" and any("индекс 0" in t for t in logs)


def test_rule_13b_no_live_price_does_not_crash():
    rows, u = _drop_market(last=None, prev=98.5)
    sel = bp.select(rows, u, ctx(index_change_pct=0.0), log=lambda *_: None)
    assert "13б" not in rejected_rules(sel).values() and not sel["new_drops"]
    rows, u = _drop_market(last=91.5, prev=None)
    assert not bp.select(rows, u, ctx(), log=lambda *_: None)["new_drops"]


def test_rule_13b_thin_turnover_skips_day_check():
    # Роснфт2P6, 19.11.2026: оборот ~87 тыс. ₽, один блок дал −3,8% — выпуск и эмитента не блокируем
    rows, u = _drop_market(VALTODAY=87_000)
    u[1]["emitter_id"] = u[0]["emitter_id"]
    sel = bp.select(rows, u, ctx(index_change_pct=0.0), log=lambda *_: None)
    assert not sel["new_drops"] and "13б" not in rejected_rules(sel).values() and "13а" not in rejected_rules(sel).values()
    # ровно на пороге — проверка работает
    rows, u = _drop_market(VALTODAY=bp.SHARP_DROP_MIN_VALTODAY_RUB)
    assert [d["secid"] for d in bp.select(rows, u, ctx(index_change_pct=0.0), log=lambda *_: None)["new_drops"]] == ["C0"]


def test_rule_13b_no_valtoday_skips_day_check_and_logs_once():
    rows, u = _drop_market(VALTODAY=None)
    rows[1].update(LAST=90.0, PREVPRICE=99.0, WAPRICE=90.0)   # второй упавший выпуск без оборота
    rows[1].pop("VALTODAY", None)
    logs: list[str] = []
    sel = bp.select(rows, u, ctx(index_change_pct=0.0), log=logs.append)
    assert not sel["new_drops"]
    assert sum("VALTODAY" in t for t in logs) == 1


def test_rule_13b_coupon_day_no_false_trigger():
    # купон выплачен: НКД обнулился, чистая цена та же — за день ничего не падало
    rows, u = _drop_market(last=98.5, prev=98.5, ACCRUEDINT=0.1)
    assert not bp.select(rows, u, ctx(index_change_pct=0.0), log=lambda *_: None)["new_drops"]
    # по закрытым барам считается полная доходность (tr): выплата купона её не роняет
    bars = [{"trade_date": (TODAY - timedelta(days=k)).isoformat(), "tr": 100.0 + (7 - k) * 0.02} for k in range(7, 0, -1)]
    assert bp.tr_last_n(bars, TODAY) > -bp.SHARP_DROP_PP


def test_rule_13b_5_days_by_closed_bars_and_block_survives_restart():
    bars = [{"trade_date": (TODAY - timedelta(days=k)).isoformat(), "tr": 100.0 - (7 - k) * 0.8} for k in range(7, 0, -1)]
    tr5 = bp.tr_last_n(bars, TODAY)
    assert tr5 == pytest.approx((bars[-1]["tr"] / bars[-6]["tr"] - 1) * 100) and tr5 < -3
    assert bp.tr_last_n(bars[:5], TODAY) is None                      # мало баров
    assert bp.tr_last_n(bars, TODAY + timedelta(days=30)) is None     # история оборвалась
    first = date.fromisoformat(bars[-1]["trade_date"])
    bp.add_drop_blocks([{"secid": "C0", "isin": "C0", "emitter_id": "C0", "name": "Компания C0", "kind": "5d", "pct": -4.0,
                         "from": first.isoformat(), "until": bp.drop_block_until(first).isoformat()}], TODAY)
    blocks = bp.load_drop_blocks(TODAY)     # «перезапуск»: состояние читается заново из базы
    assert "C0" in blocks
    rows, u = market()
    sel = bp.select(rows, u, ctx(drop_blocks=blocks, index_change_pct=0.0), log=lambda *_: None)
    assert rejected_rules(sel)["C0"] == "13б"


def test_rule_13b_block_not_extended_and_expires_after_5_trading_days():
    fell = date(2026, 11, 18)                                   # среда
    until = bp.drop_block_until(fell)
    assert until == date(2026, 11, 25)
    b = {"secid": "C0", "isin": "C0", "name": "X", "kind": "day", "pct": -7.0, "from": fell.isoformat(), "until": until.isoformat()}
    bp.add_drop_blocks([b], fell)
    bp.add_drop_blocks([{**b, "from": "2026-11-20", "until": "2026-11-27"}], date(2026, 11, 20))   # повтор — срок не продлевается
    assert bp.load_drop_blocks(date(2026, 11, 25))["C0"]["until"] == "2026-11-25"
    assert bp.load_drop_blocks(date(2026, 11, 26)) == {}


def test_rule_13b_ofz_not_blocked():
    rows, u = market()
    ofz = ofz_row()
    ofz.update(LAST=80.0, PREVPRICE=99.0)
    sel = bp.select(rows + [ofz], u + [uni(ofz)], ctx(index_change_pct=0.0), log=lambda *_: None)
    assert rejected_rules(sel).get("SU26000") != "13б"
    assert all(d["secid"] != "SU26000" for d in sel["new_drops"])


def test_rule_13b_site_line_and_pick_filtering():
    fell = date(2026, 11, 18)
    bp.add_drop_blocks([{"secid": "RU000A10EKZ6", "isin": "RU000A10EKZ6", "emitter_id": "77", "name": "R-Vision 3", "kind": "day",
                         "pct": -7.1, "from": fell.isoformat(), "until": bp.drop_block_until(fell).isoformat()}], fell)
    now = datetime(2026, 11, 18, 13, 0, tzinfo=timezone.utc)
    assert bp.blocked_line(now) == "Не предлагаю до 25.11: R-Vision 3 — резкое падение −7% за день, причина неизвестна"
    mk = lambda secid, isin, name, em: {"run_id": "r1", "kind": "pick", "isin": isin, "secid": secid, "name": name, "emitter_id": em,  # noqa: E731
                                        "quantity": 10, "price_limit": 92.0, "cost_rub": 9300.0, "yield_pct": 20.0,
                                        "text": "t", "free_rub": 50000.0, "details": {}}
    db.save_bond_picks([mk("RU000A10EKZ6", "RU000A10EKZ6", "R-Vision 3", "77"), mk("X1", "RU000A1X", "Другая", "5")])
    view = bp.site_view(now)
    assert [i["secid"] for i in view["items"]] == ["X1"]       # R-Vision 3 предложением не считается
    assert bp.blocked_line(now + timedelta(days=10)) is None



def test_fund_rate_uses_fresh_cbr_before_idea_regime(monkeypatch):
    import moex_client

    db.init_db()
    calls = []
    monkeypatch.setattr(moex_client, "get_key_rate", lambda: calls.append(True) or 15.0)
    assert bp.fund_rate() == 14.5
    assert bp.fund_rate() == 14.5
    assert len(calls) == 1


def test_build_context_subtracts_short_liability():
    db.init_db()
    db.save_shorts([{"isin": "SHORT", "quantity": -10, "report_price": 200}])
    portfolio = [{"isin": "LONG", "sec_type": "stock", "name": "Длинная позиция"}]
    ctx = bp.build_context(TODAY, portfolio, {"cash_rub": 3_000}, lambda _: 1_000)
    assert ctx["portfolio_total"] == 2_000



def test_fund_rate_outage_prefers_dated_cbr_to_older_idea_regime(monkeypatch):
    import moex_client

    db.init_db()
    calls = []
    monkeypatch.setattr(moex_client, "get_key_rate", lambda: calls.append(True) or None)
    monkeypatch.setattr(db, "get_latest_regime", lambda: {"key_rate": 6.0})
    now = datetime.now(timezone.utc)
    db.set_state("key_rate_cbr", {"rate": 15.0, "at": (now - timedelta(hours=25)).isoformat()})
    assert bp.fund_rate() == 14.5
    assert len(calls) == 1
    db.set_state("key_rate_cbr", {"rate": 15.0, "at": (now - timedelta(days=8)).isoformat()})
    assert bp.fund_rate() is None



def test_new_issue_is_marked_as_info_without_distorting_score(monkeypatch):
    monkeypatch.setenv("BOND_PICKER_ENABLED", "1")
    monkeypatch.setattr(bp, "today_msk", lambda *_: TODAY)
    rows, u = market(6, "A")
    for item in u:
        item["issue_date"] = "2024-01-10"
    base_sel = bp.select(rows, u, ctx(), log=lambda *_: None)
    top_c = max(base_sel["ranked"], key=lambda c: c["shown_yield"])
    new_r = {**top_c["row"], "SECID": "NEW1", "ISIN": "RU000A10NEW1", "Y_EFFECTIVEYIELD": top_c["row"]["Y_EFFECTIVEYIELD"] - 0.15}
    new_u = {**uni(new_r, "A"), "emitter_id": "E_NEW1", "avg_value_rub": top_c["avg_value_rub"], "issue_date": (TODAY - timedelta(days=10)).isoformat()}
    rows.append(new_r)
    u.append(new_u)
    sel = bp.select(rows, u, ctx(), log=lambda *_: None)
    by_id = {c["secid"]: i for i, c in enumerate(sel["ranked"])}
    new_c = sel["ranked"][by_id["NEW1"]]
    old_c = sel["ranked"][by_id[top_c["secid"]]]
    assert new_c["new_issue"] is True and old_c["new_issue"] is False
    assert "new_issue:info" in new_c["rank_factors"]
    assert new_c["rank_yield"] < old_c["rank_yield"]  # без искусственного бонуса не обгоняет более доходный выпуск


def test_bear_regime_raises_rating_floor_to_aa_minus(monkeypatch):
    # По 5 бумаг на каждой проверяемой ступени, чтобы rule_12 имело медиану своей ступени
    rows, u = [], []
    ratings_to_test = ("AAA", "AA", "AA-", "A+", "A", "A-")
    for r in ratings_to_test:
        for i in range(5):
            secid = f"B_{r}_{i}"
            br = row(secid, Y_GSPREADBP=300 + i * 5, Y_EFFECTIVEYIELD=17.0 + i * 0.05)
            rows.append(br)
            u.append(uni(br, r))
    ofz = ofz_row("SU26238")
    rows.append(ofz)
    u.append(uni(ofz, None))

    high_ids = {f"B_{r}_{i}" for r in ("AAA", "AA", "AA-") for i in range(5)}
    low_ids = {f"B_{r}_{i}" for r in ("A+", "A", "A-") for i in range(5)}

    # При bear_regime=True: A+/A/A- отсекаются по правилу "11", а AA-/AA/AAA и ОФЗ проходят
    sel_bear = bp.select(rows, u, ctx(bear_regime=True), log=lambda *_: None)
    passed_ids = {c["secid"] for c in sel_bear["ranked"]}
    assert passed_ids == high_ids
    assert [c["secid"] for c in sel_bear["ofz"]] == ["SU26238"]
    rej_by_id = {r["secid"]: r for r in sel_bear["rejected"]}
    assert set(rej_by_id) == low_ids
    for low_id in low_ids:
        assert rej_by_id[low_id]["rule"] == "11"
        assert "медвежий режим" in rej_by_id[low_id]["note"]

    # При bear_regime=False и без ключа в ctx бумаги A+/A/A- проходят;
    # при bear_regime=True и rotation=True медвежий порог AA− всё равно действует
    sel_bull = bp.select(rows, u, ctx(bear_regime=False), log=lambda *_: None)
    assert {c["secid"] for c in sel_bull["ranked"]} == high_ids | low_ids
    sel_legacy = bp.select(rows, u, ctx(), log=lambda *_: None)
    assert {c["secid"] for c in sel_legacy["ranked"]} == high_ids | low_ids
    sel_rot = bp.select(rows, u, ctx(bear_regime=True), log=lambda *_: None, rotation=True)
    assert {c["secid"] for c in sel_rot["ranked"]} == high_ids

    # build_context безопасно читает market_regime.is_bear()
    import market_regime
    db.init_db()
    monkeypatch.setattr(market_regime, "is_bear", lambda: True)
    assert bp.build_context(TODAY, [], {"cash_rub": 10_000}, lambda _: 0.0)["bear_regime"] is True
    monkeypatch.setattr(market_regime, "is_bear", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    assert bp.build_context(TODAY, [], {"cash_rub": 10_000}, lambda _: 0.0)["bear_regime"] is False


def test_priority_score_combines_held_new_issue_and_girbo_wc(tmp_path):
    import json
    inn = "7707083893"
    (tmp_path / f"{inn}.json").write_text(json.dumps({
        "status": "ok",
        "reports": [{
            "period": 2025,
            "published": True,
            "publishedCorrectionDate": "2026-04-01",
            "typeCorrections": [{"correction": {
                "balance": {"current1210": 1500, "previous1210": 1000, "current1230": 500, "previous1230": 500},
                "financialResult": {"current2110": 1000, "previous2110": 1000},
            }}],
        }],
    }), encoding="utf-8")
    cand = {"kind": "corp", "shown_yield": 18.0, "held_rub": 50_000, "new_issue": True, "inn": inn}
    score, factors = bp.priority_score(cand, TODAY, girbo_dir=tmp_path)
    expected = fees.net_yield(18.0, 1.0, False) - bp.HELD_PENALTY_PP
    assert score == pytest.approx(expected)
    assert factors == ["new_issue:info", "girbo_wc:info", f"held:-{bp.HELD_PENALTY_PP:.2f}"]


def test_priority_score_v2_convex_rating_debt_put_spread_and_agency():
    # Срок 0.5 г. vs 3 г.: на коротком сроке комиссия сильнее снижает net_yield
    short = {"kind": "corp", "shown_yield_exact": 18.0, "shown_yield": 18.0, "duration_days": 183, "rating": "AAA"}
    long_c = {"kind": "corp", "shown_yield_exact": 18.0, "shown_yield": 18.0, "duration_days": 1095, "rating": "AAA"}
    s_short, _ = bp.priority_score(short, TODAY)
    s_long, _ = bp.priority_score(long_c, TODAY)
    assert s_long > s_short

    # Все факторы intrinsic: рейтинг A-, долг <1 млрд, оборот >=50 млн, спред 0.70, 1 агентство, put
    risky = {
        "kind": "corp", "shown_yield_exact": 18.0, "shown_yield": 18.0, "duration_days": 365,
        "rating": "A-", "rating_details": "АКРА A-", "issuer_debt_bn": 0.7,
        "avg_value_rub": 60_000_000.0, "offer": 100.7, "bid": 100.0, "has_put": True,
    }
    intr, port, total, factors = bp.priority_breakdown(risky, TODAY)
    expected_base = fees.net_yield(18.0, 1.0, False)
    expected_intr = (
        expected_base
        + bp.RATING_PENALTY_PP["A-"]
        - bp.DEBT_SMALL_PENALTY_PP
        + bp.LIQ_BONUS_HIGH_PP
        - bp.SPREAD_PENALTY_MAX_PP
        - bp.SINGLE_AGENCY_PENALTY_PP
        - bp.PUT_PENALTY_PP
    )
    assert port == 0.0
    assert intr == pytest.approx(expected_intr)
    assert total == pytest.approx(expected_intr)
    assert factors == [
        "rating(A-):-1.25", "debt:<1bn:-0.45", "liq:+0.15",
        "spread:-0.15", "1_agency:-0.10", "put:-0.15",
    ]

    # Крупный долг >=20 млрд даёт +0.10, долг 1-5 млрд даёт -0.20
    big, _ = bp.priority_score({"kind": "corp", "shown_yield": 18.0, "rating": "AAA", "issuer_debt_bn": 25.0}, TODAY)
    mid, _ = bp.priority_score({"kind": "corp", "shown_yield": 18.0, "rating": "AAA", "issuer_debt_bn": 2.0}, TODAY)
    assert big - mid == pytest.approx(bp.DEBT_LARGE_BONUS_PP + bp.DEBT_MID_PENALTY_PP)


def test_priority_score_v2_smooth_held_and_heavy_sector():
    low_held = {
        "kind": "corp", "shown_yield": 18.0, "rating": "AAA",
        "held_rub": 10_000.0, "issuer_cap_rub": 50_000.0, "sector_share": 0.05,
    }
    high_held = {
        "kind": "corp", "shown_yield": 18.0, "rating": "AAA",
        "held_rub": 45_000.0, "issuer_cap_rub": 50_000.0, "sector_share": 0.12,
    }
    intr1, port1, _, f1 = bp.priority_breakdown(low_held, TODAY)
    intr2, port2, _, f2 = bp.priority_breakdown(high_held, TODAY)
    assert intr1 == pytest.approx(intr2)
    assert port1 == pytest.approx(-(bp.HELD_PENALTY_MIN_PP + bp.HELD_PENALTY_SPAN_PP * 0.2))
    assert port2 == pytest.approx(-(bp.HELD_PENALTY_MIN_PP + bp.HELD_PENALTY_SPAN_PP * 0.9) - bp.SECTOR_HEAVY_PENALTY_PP)
    assert "sector:-0.20" in f2 and not any("sector" in x for x in f1)


def test_ofz_first_uses_intrinsic_score_not_penalized_held():
    # C0 (премия 2.0 п.п., 17.1%) уже в портфеле -> held сдвигает её за C1 (премия 1.1 п.п., 16.8%),
    # но перед C2..C5 (15.5%). Оба (C1 и C0) попадают в chosen; по intrinsic_score C0 первая => ofz_first=False.
    rows = [
        row("C0", Y_GSPREADBP=200, Y_EFFECTIVEYIELD=17.1),
        row("C1", Y_GSPREADBP=110, Y_EFFECTIVEYIELD=16.8),
        *[row(f"C{i}", Y_GSPREADBP=110, Y_EFFECTIVEYIELD=15.5) for i in range(2, 6)],
    ]
    u = [uni(rows[0], "AA", emitter_id="E0")] + [uni(r, "AA", emitter_id=f"E{i}") for i, r in enumerate(rows[1:], 1)]
    o = {**ofz_row("SU26000"), "Y_EFFECTIVEYIELD": 14.5}
    rows.append(o)
    u.append(uni(o, None))
    c = ctx(group_value=lambda g, cand: 15_000.0 if g == "e:E0" else 0.0,
            in_portfolio=lambda cand: cand.get("emitter_id") == "E0")
    sel = bp.select(rows, u, c, log=lambda *_: None)
    assert sel["ranked"][0]["secid"] == "C1"
    assert sel["ranked"][1]["secid"] == "C0"
    assert sel["ranked"][1]["intrinsic_score"] > sel["ranked"][0]["intrinsic_score"]
    fin = bp.assemble(sel, 90_000.0, c, scout_fn=lambda _: {"red": False, "flags": []})
    assert fin["ofz_first"] is False
    assert [p["secid"] for p in fin["picks"][:2]] == ["C1", "C0"]


def test_priority_breakdown_fx_sovereign_ofz_and_edge_cases():
    # Валютная корпоративная штрафуется за рейтинг и 1 агентство, но без рублевого НДФЛ
    fx_corp = {
        "kind": "fx", "sovereign": False, "shown_yield_exact": 8.5, "shown_yield": 8.5,
        "duration_days": 365, "rating": "AA", "rating_details": "АКРА AA",
        "avg_value_rub": 15_000_000.0, "offer": 100.5, "bid": 100.0, "held_same": True,
    }
    intr, port, total, factors = bp.priority_breakdown(fx_corp, TODAY)
    expected_base = 8.5 - fees.SIDE_FEE_PCT / 1.0
    assert intr == pytest.approx(expected_base - 0.15 + 0.10 - 0.15 * 0.5 - 0.10)
    assert port == pytest.approx(-bp.HELD_PENALTY_PP)
    assert total == pytest.approx(intr + port)
    assert "held:-1.00" in factors and "liq:+0.10" in factors and ("spread:-0.07" in factors or "spread:-0.08" in factors)

    # Валютная госбумага не получает корпоративных штрафов и использует комиссию ОФЗ
    fx_sov = {"kind": "fx", "sovereign": True, "shown_yield": 7.0, "duration_days": 365, "rating": None}
    intr_s, port_s, total_s, factors_s = bp.priority_breakdown(fx_sov, TODAY)
    assert intr_s == pytest.approx(7.0 - fees.OFZ_SIDE_FEE_PCT)
    assert port_s == 0.0 and total_s == pytest.approx(intr_s) and factors_s == []

    # best_ofz выбирает более оборотную ОФЗ при одинаковой чистой доходности
    o1 = {"secid": "SU1", "kind": "ofz", "shown_yield_exact": 14.5, "shown_yield": 14.5,
          "duration_days": 730, "offer": 95.0, "accrued": 10.0, "offer_qty": 100, "avg_value_rub": 5_000_000}
    o2 = {**o1, "secid": "SU2", "avg_value_rub": 25_000_000}
    best = bp.best_ofz([o1, o2], 30_000.0, get_fund_rate=lambda: 10.0)
    assert best is not None and best["secid"] == "SU2"


def test_bond_picks_details_persist_rank_factors(monkeypatch):
    db.init_db()
    rows, u = market(6, "AA")
    o = ofz_row("SU26000")
    rows.append(o)
    u.append(uni(o, None))
    monkeypatch.setenv("BOND_PICKER_ENABLED", "1")
    monkeypatch.setattr(bp, "today_msk", lambda *_: TODAY)
    monkeypatch.setattr(bp, "is_trading_day", lambda d: True)
    monkeypatch.setattr(bp, "is_buy_day", lambda d: False)
    monkeypatch.setattr(bp, "fund_rate", lambda: 10.0)
    monkeypatch.setattr(bp, "money_inputs", lambda *a, **kw: {"flows": [], "purchases_rub": 0.0, "shorts_value_rub": 0.0, "excluded": set()})
    monkeypatch.setattr(bp, "free_money", lambda *a, **kw: {"free_rub": 60_000.0, "report_date": TODAY.isoformat(), "counted": []})
    c = ctx(portfolio_total=1_000_000.0)
    sel = bp.select(rows, u, c, log=lambda *_: None)
    prep = {"status": "ok", "ctx": c, "sel": sel, "board_rows": rows, "universe": {"date": TODAY.isoformat()}}
    res = bp.run(dry=False, now=datetime(2026, 11, 12, 13, 0, tzinfo=timezone.utc),
                 scout=False, prepared=prep, log=lambda *_: None)
    assert res["status"] == "ok"
    saved = db.get_bond_picks(kinds=("pick",))
    assert saved
    det = saved[0]["details"]
    assert isinstance(det.get("intrinsic_score"), float)
    assert isinstance(det.get("rank_yield"), float)
    assert isinstance(det.get("rank_factors"), list)
    assert "rating(AA):-0.15" in det["rank_factors"]


def test_fx_pair_lag_and_assemble_buys_the_smaller_currency(monkeypatch):
    """Доллар уже больше юаня — следующая валютная покупка юаневая, даже если доллар чуть доходнее."""
    assert bp.fx_pair_lag("CNY", {"USD": 100.0, "CNY": 10.0}) == 0
    assert bp.fx_pair_lag("USD", {"USD": 100.0, "CNY": 10.0}) == 1
    assert bp.fx_pair_lag("EUR", {"USD": 0.0, "CNY": 0.0}) == 2
    assert bp.fx_pair_lag("USD", {"USD": 50.0, "CNY": 50.0}) == 0
    monkeypatch.setattr(bp, "fund_rate", lambda: 8.0)
    usd = row("FXUSD", FACEUNIT="USD", CURRENCYID="SUR", BONDTYPE="Валютная облигация",
              FACEVALUE=100, OFFER=90.0, BID=89.8, LAST=90.0, PREVPRICE=90.0, ACCRUEDINT=1.0,
              Y_EFFECTIVEYIELD=9.5, Y_PRICE=90.0, Y_GSPREADBP=-500)
    cny = row("FXCNY", FACEUNIT="CNY", CURRENCYID="SUR", BONDTYPE="Валютная облигация",
              FACEVALUE=1000, OFFER=90.0, BID=89.8, LAST=90.0, PREVPRICE=90.0, ACCRUEDINT=1.0,
              Y_EFFECTIVEYIELD=8.5, Y_PRICE=90.0, Y_GSPREADBP=-500)
    c = ctx(
        portfolio_total=1_000_000.0,
        fx_rates={"USD": 90.0, "CNY": 12.0},
        fx_state=(80_000.0, 700_000.0),
        port=[{"faceunit": "USD", "value": 80_000.0, "sec_type": "bond"}],
    )
    sel = bp.select(
        [usd, cny],
        [uni(usd, "AAA", kind="fx", emitter_id="EUSD"), uni(cny, "AAA", kind="fx", emitter_id="ECNY")],
        c, log=lambda *_: None,
    )
    assert {p["fx_unit"] for p in sel["fx"]} == {"USD", "CNY"}
    fin = bp.assemble(sel, 80_000.0, c)
    fx_picks = [p for p in fin["picks"] if p["kind"] == "fx"]
    assert fx_picks and fx_picks[0]["fx_unit"] == "CNY"


def test_assemble_expands_beyond_max_picks_for_large_cash(monkeypatch):
    monkeypatch.setattr(bp, "fund_rate", lambda: 8.0)
    # Портфель 1 350 000 ₽: для рейтинга AA потолок эмитента 3% = 40 500 ₽ (>= 5 выпусков в ступени для правила 12)
    fx1 = row("FX1", FACEUNIT="CNY", CURRENCYID="SUR", BONDTYPE="Валютная облигация",
              OFFER=90.0, BID=89.8, LAST=90.0, PREVPRICE=90.0, ACCRUEDINT=50.0,
              Y_EFFECTIVEYIELD=9.0, Y_PRICE=90.0, Y_GSPREADBP=-500)
    fx2 = row("FX2", FACEUNIT="CNY", CURRENCYID="SUR", BONDTYPE="Валютная облигация",
              OFFER=90.0, BID=89.8, LAST=90.0, PREVPRICE=90.0, ACCRUEDINT=50.0,
              Y_EFFECTIVEYIELD=8.8, Y_PRICE=90.0, Y_GSPREADBP=-500)
    rub_rows = [row(f"C{i}", Y_GSPREADBP=300 + i * 10, Y_EFFECTIVEYIELD=17.0 + i * 0.1) for i in range(5)]
    ofz = ofz_row("SU26238")
    all_rows = [fx1, fx2] + rub_rows + [ofz]
    all_uni = (
        [uni(fx1, "AA", kind="fx", emitter_id="FXE1", avg_value_rub=6_000_000),
         uni(fx2, "AA", kind="fx", emitter_id="FXE2", avg_value_rub=5_000_000)]
        + [uni(r, "AA", emitter_id=f"RE{i}") for i, r in enumerate(rub_rows)]
        + [uni(ofz, None)]
    )
    c = ctx(portfolio_total=1_350_000.0, fx_rates={"CNY": 12.34}, fx_state=(0.0, 720_000.0))
    sel = bp.select(all_rows, all_uni, c, log=lambda *_: None)

    fin = bp.assemble(sel, 250_000.0, c)
    picks = fin["picks"]
    assert len(picks) > bp.MAX_PICKS
    assert len(picks) <= bp.MAX_PICKS_EXPANDED
    assert sum(1 for p in picks if p["kind"] == "fx") == 2
    assert sum(1 for p in picks if p["kind"] == "corp") == 5
    assert 250_000.0 - sum(p["cost_rub"] for p in picks) < bp.MIN_POSITION_RUB

    # Если корпоративных кандидатов не хватает (5 * 40,5 тыс. + 2 валютных < 300 тыс.), остаток добирается ОФЗ
    fin_with_ofz = bp.assemble(sel, 300_000.0, c)
    assert len(fin_with_ofz["picks"]) == bp.MAX_PICKS_EXPANDED == 8
    assert sum(1 for p in fin_with_ofz["picks"] if p["kind"] == "ofz") == 1
    assert 300_000.0 - sum(p["cost_rub"] for p in fin_with_ofz["picks"]) < bp.MIN_POSITION_RUB

    # При ещё большей сумме и большом числе эмитентов срабатывает верхний предел MAX_PICKS_EXPANDED = 8
    many_rub = [row(f"M{i}", Y_GSPREADBP=300 + i * 5, Y_EFFECTIVEYIELD=17.0 + i * 0.05) for i in range(10)]
    many_uni = [uni(fx1, "AA", kind="fx", emitter_id="FXE1", avg_value_rub=6_000_000),
                uni(fx2, "AA", kind="fx", emitter_id="FXE2", avg_value_rub=5_000_000)] + [
        uni(r, "AA", emitter_id=f"ME{i}") for i, r in enumerate(many_rub)
    ]
    sel_many = bp.select([fx1, fx2] + many_rub, many_uni, c, log=lambda *_: None)
    fin_max = bp.assemble(sel_many, 500_000.0, c)
    assert len(fin_max["picks"]) == bp.MAX_PICKS_EXPANDED == 8

    # Режим bond_swap (per_bond_rub=float("inf")) по-прежнему не превышает MAX_PICKS = 3 и берёт 1 валютную
    fin_swap = bp.assemble(sel, 0.0, c, per_bond_rub=float("inf"))
    assert len(fin_swap["picks"]) <= bp.MAX_PICKS
    assert sum(1 for p in fin_swap["picks"] if p["kind"] == "fx") == 1


def test_size_uses_proportional_small_lot_worth_it(monkeypatch):
    monkeypatch.setenv("BOND_PICKER_ENABLED", "1")
    monkeypatch.setattr(bp, "today_msk", lambda *_: TODAY)
    cand = {
        "secid": "SMALL1", "isin": "SMALL1", "kind": "corp", "offer": 100.0, "accrued": 0.0, "offer_qty": 100,
        "shown_yield": 16.5, "duration_days": 365, "horizon_date": (TODAY + timedelta(days=365)).isoformat(),
        "group": "e:SMALL1", "room_rub": 50_000.0,
    }
    # На 10 000 ₽ за 1 год разница ~1.8 п.п. даёт ~150 ₽ чистыми: старый порог 200 ₽ резал, пропорциональный 100 ₽ пропускает
    sized = bp.size(cand, 10_000.0, get_fund_rate=lambda: 14.5)
    assert sized is not None and 5_000.0 <= sized["cost_rub"] <= 10_000.0


def test_assemble_respects_ofz_first_when_fx_takes_all_three_slots(monkeypatch):
    monkeypatch.setattr(bp, "fund_rate", lambda: 8.0)
    fx_rows = [
        row(f"FX{i}", FACEUNIT="CNY", CURRENCYID="SUR", BONDTYPE="Валютная облигация",
            OFFER=90.0, BID=89.8, LAST=90.0, PREVPRICE=90.0, ACCRUEDINT=50.0,
            Y_EFFECTIVEYIELD=9.0 - i * 0.1, Y_PRICE=90.0, Y_GSPREADBP=-500)
        for i in range(3)
    ]
    rub_rows = [row(f"C{i}", Y_GSPREADBP=100, Y_EFFECTIVEYIELD=15.0) for i in range(5)]
    ofz = {**ofz_row("SU26238"), "Y_EFFECTIVEYIELD": 14.5}
    all_rows = fx_rows + rub_rows + [ofz]
    all_uni = (
        [uni(r, "AA", kind="fx", emitter_id=f"FXE{i}", avg_value_rub=6_000_000 - i * 100_000) for i, r in enumerate(fx_rows)]
        + [uni(r, "AA", emitter_id=f"RE{i}") for i, r in enumerate(rub_rows)]
        + [uni(ofz, None)]
    )
    c = ctx(portfolio_total=1_350_000.0, fx_rates={"CNY": 12.34}, fx_state=(0.0, 720_000.0))
    sel = bp.select(all_rows, all_uni, c, log=lambda *_: None)
    fin = bp.assemble(sel, 250_000.0, c)
    assert [p["kind"] for p in fin["picks"][:4]] == ["fx", "fx", "fx", "ofz"]
    assert fin["ofz_first"] is True


def test_fx_need_rub_uses_portfolio_total_with_bonds_fallback():
    # Портфель 1 000 000 ₽, облигаций 500 000 ₽, валютных 45 000 ₽ (9% облигаций, но 4,5% портфеля):
    # с portfolio_total докупаем до 10% всего портфеля, без portfolio_total — fallback к bonds_total
    c_total = ctx(portfolio_total=1_000_000.0, fx_state=(45_000.0, 500_000.0))
    assert bp.fx_need_rub(c_total) == pytest.approx((100_000.0 - 45_000.0) / 0.9)
    c_no_total = ctx(portfolio_total=None, fx_state=(45_000.0, 500_000.0))
    assert bp.fx_need_rub(c_no_total) == 0.0


def test_best_ofz_penalizes_excessive_modified_duration_and_low_key_rate():
    base = {"kind": "ofz", "board": "TQOB", "offer": 80.0, "bid": 79.9, "accrued": 10.0, "offer_qty": 1000, "avg_value_rub": 5_000_000}
    ultra_long = {**base, "isin": "SU26238RMFS4", "secid": "SU26238RMFS4", "duration_days": 2650, "shown_yield": 16.9, "shown_yield_exact": 16.9, "price_pct": 50.2, "coupon_pct": 7.1}
    mid_ofz = {**base, "isin": "SU26243RMFS4", "secid": "SU26243RMFS4", "duration_days": 2050, "shown_yield": 16.9, "shown_yield_exact": 16.9, "price_pct": 66.4, "coupon_pct": 9.8}
    short_ofz = {**base, "isin": "SU26236RMFS8", "secid": "SU26236RMFS8", "duration_days": 1000, "shown_yield": 16.4, "shown_yield_exact": 16.4, "price_pct": 90.0, "coupon_pct": 10.0}

    # При КС=16% выигрывает mid_ofz (ModD <= 5.0 и высокий Net), а сверхдлинная 26238 (ModD > 6.0) штрафуется
    pick_16 = bp.best_ofz([ultra_long, mid_ofz], 50_000.0, get_fund_rate=lambda: 12.0, key_rate=16.0)
    assert pick_16 is not None and pick_16["secid"] == "SU26243RMFS4"

    # При низкой КС=8% порог ModD = 3.0 -> побеждает короткая/средняя ОФЗ вместо длинной
    pick_8 = bp.best_ofz([ultra_long, mid_ofz, short_ofz], 50_000.0, get_fund_rate=lambda: 7.5, key_rate=8.0)
    assert pick_8 is not None and pick_8["secid"] == "SU26236RMFS8"


def test_assemble_prioritizes_underweight_bond_buckets():
    # 1) При недовесе длинных ОФЗ и перевесе корп. — длинная ОФЗ (duration >= 1095) идёт первой даже при широких корп.-спредах
    rows, u = market(3, base_gs=300)
    o = ofz_row(Y_DURATION=1200)
    rows.append(o)
    u.append(uni(o, None))
    c_ofz = ctx(bucket_gaps={"long_ofz": 120_000.0, "corp": -80_000.0, "short": 0.0, "fx": 0.0})
    sel = bp.select(rows, u, c_ofz, log=lambda *_: None)
    fin = bp.assemble(sel, 90_000.0, c_ofz)
    assert fin["ofz_first"] is True and fin["picks"][0]["secid"] == "SU26000"

    # 2) При недовесе коротких (<365 дн.) и перевесе корп. — короткая корпоративная поднимается первой
    rows_s, u_s = market(5, base_gs=300)
    rows_s[0]["Y_DURATION"] = 250
    rows_s[0]["Y_EFFECTIVEYIELD"] = 20.0
    rows_s[0]["MATDATE"] = (TODAY + timedelta(days=270)).isoformat()
    rows_s[1]["Y_DURATION"] = 700
    rows_s[1]["Y_EFFECTIVEYIELD"] = 21.0
    c_short = ctx(bucket_gaps={"long_ofz": 0.0, "corp": -50_000.0, "short": 100_000.0, "fx": 0.0})
    sel_s = bp.select(rows_s, u_s, c_short, log=lambda *_: None)
    fin_s = bp.assemble(sel_s, 60_000.0, c_short)
    assert fin_s["picks"] and fin_s["picks"][0]["secid"] == rows_s[0]["SECID"]


def test_build_context_reserves_cash_for_target_funds_in_bull_regime():
    import calendar_utils as cu
    db.set_state("market_regime", {
        "regime": "bull", "date": cu.today_msk().isoformat(), "close": 2600.0, "sma50": 2500.0, "diff_pct": 4.0,
    })
    port = [
        {"isin": "RU000B1", "secid": "B1", "name": "Корп 1Р1", "sec_type": "bond",
         "quantity": 900, "currency": "RUB", "duration_days": 600, "value_rub": 900_000.0},
        {"isin": "RU000G1", "secid": "GOLD", "name": "ВИМ Золото", "sec_type": "stock",
         "quantity": 1000, "currency": "RUB", "value_rub": 50_000.0},
    ]
    account = {"cash_rub": 50_000.0, "report_date": TODAY.isoformat()}
    c = bp.build_context(TODAY, port, account, lambda p: float(p["value_rub"]))
    # Акций 0% в bull при цели 15% от 1 млн -> резерв под EQMX = 150 000 ₽
    assert c["target_fund_reserve_rub"] == pytest.approx(150_000.0)
    assert c["bear_regime"] is False


def test_assemble_uses_hybrid_ranked_gaps_corp_first():
    rows, u = market(6, base_gs=300)
    rows[0]["Y_DURATION"] = 250
    rows[0]["Y_EFFECTIVEYIELD"] = 17.5
    rows[0]["MATDATE"] = (TODAY + timedelta(days=270)).isoformat()
    o = ofz_row(Y_DURATION=1200)
    rows.append(o)
    u.append(uni(o, None))

    # При недовесе корп. 10% (score 0.12) выше short 3% (score 0.03) — корпоративные идут первыми
    c_corp = ctx(ranked_gaps=[
        {"id": "corp", "gap_rub": 100_000.0, "score": 0.12},
        {"id": "short", "gap_rub": 30_000.0, "score": 0.03},
    ])
    sel = bp.select(rows, u, c_corp, log=lambda *_: None)
    fin = bp.assemble(sel, 60_000.0, c_corp)
    assert fin["picks"] and fin["picks"][0]["kind"] == "corp" and fin["ofz_first"] is False


def test_assemble_respects_bucket_alloc_corp_only(monkeypatch):
    """При bucket_alloc только corp — не ставим ОФЗ первой и не тратим бюджет corp на long_ofz."""
    monkeypatch.setattr(bp, "fund_rate", lambda: 14.0)
    rows, u = market(5, base_gs=320)
    o = ofz_row(Y_DURATION=1200)
    o["Y_EFFECTIVEYIELD"] = 16.5
    rows.append(o)
    u.append(uni(o, None))
    for r in rows:
        r["Y_GSPREADBP"] = 320
    c = ctx()
    sel = bp.select(rows, u, c, log=lambda *_: None)
    assert sel["ranked"] and sel["ofz"]
    fin = bp.assemble(
        sel, 90_000.0, c,
        account_type="iis3",
        bucket_alloc={"corp": 90_000.0, "long_ofz": 0.0, "short": 0.0, "fx": 0.0},
    )
    assert fin["ofz_first"] is False
    assert fin["picks"]
    assert all(p.get("kind") != "ofz" for p in fin["picks"])
    assert sum(p["cost_rub"] for p in fin["picks"]) <= 90_000.0 + 1.0


def test_assemble_defers_isin_already_chosen_on_iis(monkeypatch):
    """Выпуск, уже взятый на ИИС, на БС идёт последним и помечается «ещё к ИИС»."""
    monkeypatch.setattr(bp, "fund_rate", lambda: 14.0)
    rows, u = market(5, base_gs=320)
    for r in rows:
        r["Y_GSPREADBP"] = 320
    c = ctx()
    sel = bp.select(rows, u, c, log=lambda *_: None)
    assert len(sel["ranked"]) >= 2
    first = bp.assemble(
        sel, 40_000.0, c, account_type="iis3",
        bucket_alloc={"corp": 40_000.0, "long_ofz": 0.0, "short": 0.0, "fx": 0.0},
    )
    taken = {str(p.get("isin") or "").upper() for p in first["picks"]}
    assert taken
    second = bp.assemble(
        sel, 40_000.0, c, account_type="broker",
        bucket_alloc={"corp": 40_000.0, "long_ofz": 0.0, "short": 0.0, "fx": 0.0},
        defer_isins=taken,
    )
    assert second["picks"]
    assert not any(str(p.get("isin") or "").upper() in taken for p in second["picks"])
    forced = bp.assemble(
        sel, 40_000.0, c, account_type="broker",
        bucket_alloc={"corp": 40_000.0, "long_ofz": 0.0, "short": 0.0, "fx": 0.0},
        defer_isins={str(r.get("isin") or "").upper() for r in sel["ranked"] if r.get("isin")},
    )
    assert forced["picks"]
    assert all(p.get("cross_account_note") == "ещё к ИИС" for p in forced["picks"])


def test_run_uses_excess_lqdt_when_cash_is_zero(monkeypatch):
    import calendar_utils as cu
    from datetime import timezone as tz
    db.init_db()
    db.set_state("key_rate_cbr", {"rate": 14.0, "at": datetime.now(tz.utc).isoformat()})
    db.set_state("market_regime", {
        "regime": "bear", "date": cu.today_msk().isoformat(), "close": 2400.0, "sma50": 2500.0, "diff_pct": -4.0,
    })
    port = [
        {"isin": "RU000B1", "secid": "B1", "name": "Корп 1Р1", "sec_type": "bond",
         "quantity": 200, "currency": "RUB", "duration_days": 600, "value_rub": 200_000.0},
        {"isin": "SU26243", "secid": "SU26243", "name": "ОФЗ 26243", "sec_type": "bond",
         "quantity": 250, "currency": "RUB", "duration_days": 2000, "value_rub": 250_000.0},
        {"isin": "RU000FX1", "secid": "FX1", "name": "Вал 1Р1", "sec_type": "bond",
         "quantity": 100, "currency": "USD", "faceunit": "USD", "duration_days": 600, "value_rub": 100_000.0},
        {"isin": "RU000G1", "secid": "GOLD", "name": "ВИМ Золото", "sec_type": "stock",
         "quantity": 500, "currency": "RUB", "value_rub": 50_000.0},
        {"isin": "RU000S1", "secid": "SU29014", "name": "ОФЗ 29014", "sec_type": "bond",
         "quantity": 150, "currency": "RUB", "duration_days": 200, "value_rub": 150_000.0},
        {"isin": "RU000LQDT", "secid": "LQDT", "name": "ВИМ Ликвидность", "sec_type": "stock",
         "quantity": 250_000, "currency": "RUB", "value_rub": 250_000.0},  # 25% при цели 15% -> избыток 100_000 ₽!
    ]
    account = {"cash_rub": 0.0, "cash_rub_only": 0.0, "report_date": TODAY.isoformat()}
    for item in port:
        if item["sec_type"] == "bond":
            item["ytm"] = 16.0
    db.save_portfolio(port)
    db.set_state("account", account)

    rows, u = market(6, base_gs=320)
    ofz = ofz_row(Y_DURATION=1200)
    rows.append(ofz)
    u.append(uni(ofz, None))
    for r in rows:
        db.save_bond_card(r["SECID"], r["ISIN"], {**GOOD_CARD, "EMITTER_ID": r["SECID"]})
    db.set_state(bp.STATE_UNIVERSE, {"date": TODAY.isoformat(), "ratings_coverage": 1.0})
    monkeypatch.setattr(bp, "MIN_BOARD_ROWS", {"TQCB": 1, "TQOB": 1})
    monkeypatch.setattr(bp, "enabled", lambda: True)
    monkeypatch.setattr(db, "get_bond_universe", lambda: u)
    monkeypatch.setattr("moex_client.fetch_board", lambda b: [r for r in rows if r["BOARDID"] == b])
    monkeypatch.setattr(bp, "ensure_cards", lambda *a, **k: None)
    monkeypatch.setattr(bp, "portfolio_emitters_unknown", lambda *a, **k: [])
    monkeypatch.setattr(bp, "money_inputs", lambda *a, **k: {"flows": [], "purchases_rub": 0.0, "shorts_value_rub": 0.0, "excluded": set()})
    monkeypatch.setattr(bp, "fresh_fx_rates", lambda *a, **k: ({}, {}))
    monkeypatch.setattr("moex_client.get_index_change", lambda *a, **k: 0.0)
    monkeypatch.setattr("moex_client.calculate_cashflows", lambda *a, **k: {"flows": []})

    from zoneinfo import ZoneInfo
    res = bp.run(
        dry=True,
        now=datetime(TODAY.year, TODAY.month, TODAY.day, 15, 40, tzinfo=ZoneInfo("Europe/Moscow")),
        value_fn=lambda p: float(p["value_rub"]),
        scout=True,
        scout_fn=lambda c: {"red": False},
        ignore_trading_hours=True,
        log=lambda *_: None,
    )
    assert res["status"] == "ok"
    # Гибкий запас LQDT в bear = 10% + 2% = 12% от 1_000_000 = 120_000 → избыток от 250_000 = 130_000
    assert res["lqdt_excess_net_rub"] == pytest.approx(130_000.0)
    assert res["amount_rub"] == pytest.approx(130_000.0)
    assert "130 000 ₽" in res["text"]
    assert res["final"]["picks"]
    assert res["lqdt_used_rub"] > 0
    assert "лишний LQDT" in (res["funding_note"] or "")

    # Валютный кэш в cash_rub при нулевом cash_rub_only не попадает в доступный бюджет облигаций!
    db.set_state("account", {"cash_rub": 50_000.0, "cash_rub_only": 0.0, "report_date": TODAY.isoformat()})
    res_fx_cash = bp.run(
        dry=True,
        now=datetime(TODAY.year, TODAY.month, TODAY.day, 15, 40, tzinfo=ZoneInfo("Europe/Moscow")),
        value_fn=lambda p: float(p["value_rub"]),
        scout=True,
        scout_fn=lambda c: {"red": False},
        ignore_trading_hours=True,
        log=lambda *_: None,
    )
    assert res_fx_cash["amount_rub"] == pytest.approx(130_000.0)

    # На обычном прогоне тень появляется только в PIT, исходный план остаётся тем же.
    import json
    from contextlib import closing
    import pit_store
    import advisor_outcomes
    monkeypatch.setattr(pit_store, "_now", lambda: TODAY.isoformat() + "T12:40:00+00:00")
    pit_store.init_pit_db()
    with closing(pit_store._conn()) as conn:
        assert not conn.execute("SELECT id FROM decision_log WHERE kind='advisor_shadow_pick'").fetchall()
    live = bp.run(dry=False, send_tg=False, today=TODAY, value_fn=lambda p: float(p["value_rub"]),
                  scout_fn=lambda _: {"red": False}, ignore_trading_hours=True, log=lambda *_: None)
    assert live["text"] == res_fx_cash["text"]
    with closing(pit_store._conn()) as conn:
        records = [json.loads(row[0]) for row in conn.execute(
            "SELECT details_json FROM decision_log WHERE kind='advisor_shadow_pick'")]
    assert len(records) == len(live["final"]["picks"])
    assert any(r["reliable"] for r in records)
    assert advisor_outcomes.summary()["decisions"] == len(records)


def test_single_account_lqdt_only_without_spread_falls_back_to_showcase(monkeypatch):
    """Один счёт, деньги только из лишнего LQDT, и ни одна бумага не лучше фонда на 0,5 п.п.:
    вместо пустого ответа показываем 1–2 лучшие справочно, без продажи LQDT и без Telegram."""
    import calendar_utils as cu
    from datetime import timezone as tz
    db.init_db()
    db.set_state("key_rate_cbr", {"rate": 14.0, "at": datetime.now(tz.utc).isoformat()})
    db.set_state("market_regime", {
        "regime": "bear", "date": cu.today_msk().isoformat(), "close": 2400.0, "sma50": 2500.0, "diff_pct": -4.0,
    })
    port = [
        {"isin": "RU000B1", "secid": "B1", "name": "Корп 1Р1", "sec_type": "bond", "quantity": 200, "currency": "RUB", "duration_days": 600, "value_rub": 200_000.0},
        {"isin": "SU26243", "secid": "SU26243", "name": "ОФЗ 26243", "sec_type": "bond", "quantity": 250, "currency": "RUB", "duration_days": 2000, "value_rub": 250_000.0},
        {"isin": "RU000FX1", "secid": "FX1", "name": "Вал 1Р1", "sec_type": "bond", "quantity": 100, "currency": "USD", "faceunit": "USD", "duration_days": 600, "value_rub": 100_000.0},
        {"isin": "RU000G1", "secid": "GOLD", "name": "ВИМ Золото", "sec_type": "stock", "quantity": 500, "currency": "RUB", "value_rub": 50_000.0},
        {"isin": "RU000S1", "secid": "SU29014", "name": "ОФЗ 29014", "sec_type": "bond", "quantity": 150, "currency": "RUB", "duration_days": 200, "value_rub": 150_000.0},
        {"isin": "RU000LQDT", "secid": "LQDT", "name": "ВИМ Ликвидность", "sec_type": "stock", "quantity": 250_000, "currency": "RUB", "value_rub": 250_000.0},
    ]
    db.save_portfolio(port)
    db.set_state("account", {"cash_rub": 0.0, "cash_rub_only": 0.0, "report_date": TODAY.isoformat()})
    rows, u = market(4, base_gs=300)
    ofz = ofz_row()
    rows.append(ofz)
    u.append(uni(ofz, None))
    for r in rows:
        db.save_bond_card(r["SECID"], r["ISIN"], {**GOOD_CARD, "EMITTER_ID": r["SECID"]})
    db.set_state(bp.STATE_UNIVERSE, {"date": TODAY.isoformat(), "ratings_coverage": 1.0})
    monkeypatch.setattr(bp, "MIN_BOARD_ROWS", {"TQCB": 1, "TQOB": 1})
    monkeypatch.setattr(bp, "enabled", lambda: True)
    monkeypatch.setattr(db, "get_bond_universe", lambda: u)
    monkeypatch.setattr("moex_client.fetch_board", lambda b: [r for r in rows if r["BOARDID"] == b])
    monkeypatch.setattr(bp, "ensure_cards", lambda *a, **k: None)
    monkeypatch.setattr(bp, "portfolio_emitters_unknown", lambda *a, **k: [])
    monkeypatch.setattr(bp, "money_inputs", lambda *a, **k: {"flows": [], "purchases_rub": 0.0, "shorts_value_rub": 0.0, "excluded": set()})
    monkeypatch.setattr(bp, "fresh_fx_rates", lambda *a, **k: ({}, {}))
    monkeypatch.setattr("moex_client.get_index_change", lambda *a, **k: 0.0)
    monkeypatch.setattr("moex_client.calculate_cashflows", lambda *a, **k: {"flows": []})

    ref = {"secid": "C0", "isin": "C0", "name": "Лучшая", "kind": "corp", "emitter_id": "E0", "quantity": 9,
           "price_limit": 99.0, "cost_rub": 10_000.0, "shown_yield": 17.0, "yield_pct": 17.2, "net_yield": 16.0,
           "premium": 2.0, "rating": "AA", "group": "g0", "accrued": 5.0, "room_rub": 30_000.0}

    def fake_assemble(sel, amount, ctx, scout, **k):
        # Боевой прогон требует спред над фондом и ничего не находит; справочный ориентир — без этого порога.
        if k.get("min_spread_over_fund_pp", 0) > 0:
            return {"picks": [], "scouted": [], "fund_rate": 14.0}
        return {"picks": [ref], "scouted": [], "fund_rate": 14.0}

    monkeypatch.setattr(bp, "assemble", fake_assemble)
    sent: list[str] = []
    monkeypatch.setattr("tg_notifier.send_telegram_text", lambda text, **kw: sent.append(text) or True)

    from zoneinfo import ZoneInfo
    res = bp.run(
        dry=False,
        now=datetime(TODAY.year, TODAY.month, TODAY.day, 15, 40, tzinfo=ZoneInfo("Europe/Moscow")),
        value_fn=lambda p: float(p["value_rub"]),
        scout=True, scout_fn=lambda c: {"red": False},
        ignore_trading_hours=True, log=lambda *_: None,
    )
    assert res["status"] == "showcase"
    saved = db.get_bond_picks()
    assert saved and all(p["kind"] == "showcase" for p in saved)
    assert saved[0]["isin"] == "C0"
    assert sent == []                                   # справочные бумаги в Telegram не уходят
    assert db.get_state(bp.STATE_LAST) is None          # и не блокируют следующий боевой прогон


def test_size_and_best_ofz_iis3_tax_free():
    cand = {
        "secid": "CORP1", "isin": "RU000C1", "name": "Корп 1", "kind": "corp",
        "rating": "AA+", "offer": 99.5, "offer_qty": 1000, "shown_yield": 18.0,
        "price_pct": 99.5, "coupon_pct": 18.0, "duration_days": 600,
        "matdate": "2028-06-01", "face_value": 1000.0, "lot_size": 1, "accrued": 12.0,
        "avg_value_rub": 5_000_000.0, "group": "corp1", "emitter_id": "E1",
        "held_same": False, "held_rub": 0.0, "intrinsic_score": 0.0,
    }
    sized_bs = bp.size(cand, 50_000.0, get_fund_rate=lambda: 14.0, account_type="broker")
    sized_iis = bp.size(cand, 50_000.0, get_fund_rate=lambda: 14.0, account_type="iis3")
    assert sized_bs is not None and sized_iis is not None
    assert sized_iis["net_yield"] > sized_bs["net_yield"]
    assert sized_iis["net_yield"] == pytest.approx(18.0 - 0.1 / (600 / 365.0), abs=0.25)

    # ОФЗ на ИИС-3 проходит best_ofz и даёт более высокий rank/net_yield при высокой купонной нагрузке
    ofz_cand = {
        "secid": "SU26243", "isin": "SU26243", "name": "ОФЗ 26243", "kind": "ofz",
        "rating": "AAA", "offer": 99.0, "offer_qty": 1000, "shown_yield": 16.5,
        "price_pct": 99.0, "coupon_pct": 16.5, "duration_days": 1200,
        "matdate": "2029-12-01", "face_value": 1000.0, "lot_size": 1, "accrued": 10.0,
        "avg_value_rub": 10_000_000.0, "group": "ofz", "emitter_id": "MINFIN",
    }
    best_iis = bp.best_ofz([ofz_cand], 50_000.0, get_fund_rate=lambda: 14.0, account_type="iis3")
    assert best_iis is not None and best_iis["secid"] == "SU26243"


def test_run_dual_accounts_isolated_budgets_and_dual_summary(monkeypatch):
    import calendar_utils as cu
    from datetime import timezone as tz
    db.init_db()
    db.set_state("key_rate_cbr", {"rate": 14.0, "at": datetime.now(tz.utc).isoformat()})
    db.set_state("market_regime", {
        "regime": "bear", "date": cu.today_msk().isoformat(), "close": 2400.0, "sma50": 2500.0, "diff_pct": -4.0,
    })
    db.upsert_account({"account_id": "bs1", "account_type": "broker", "label": "БС", "cash_rub": 60_000.0, "cash_rub_only": 60_000.0, "report_date": TODAY.isoformat()})
    db.upsert_account({"account_id": "iis1", "account_type": "iis3", "label": "ИИС-3", "cash_rub": 150_000.0, "cash_rub_only": 150_000.0, "report_date": TODAY.isoformat(), "opened_at": "2026-02-01"})
    db.set_state("account", {"cash_rub": 60_000.0, "cash_rub_only": 60_000.0, "report_date": TODAY.isoformat()})
    bs_port = [
        {"isin": "SU26243", "secid": "SU26243", "name": "ОФЗ 26243", "sec_type": "bond",
         "quantity": 100, "currency": "RUB", "duration_days": 2000, "value_rub": 100_000.0},
        {"isin": "RU000S1", "secid": "SU29014", "name": "ОФЗ 29014", "sec_type": "bond",
         "quantity": 150, "currency": "RUB", "duration_days": 200, "value_rub": 150_000.0},
        {"isin": "RU000FX1", "secid": "FX1", "name": "Вал 1Р1", "sec_type": "bond",
         "quantity": 100, "currency": "USD", "faceunit": "USD", "duration_days": 600, "value_rub": 100_000.0},
        {"isin": "RU000G1", "secid": "GOLD", "name": "ВИМ Золото", "sec_type": "stock",
         "quantity": 500, "currency": "RUB", "value_rub": 50_000.0},
        {"isin": "RU000LQDT", "secid": "LQDT", "name": "ВИМ Ликвидность", "sec_type": "stock",
         "quantity": 150_000, "currency": "RUB", "value_rub": 150_000.0},
    ]
    iis_port = [
        {"isin": "RU000YDEX", "secid": "YDEX", "name": "Яндекс", "sec_type": "stock",
         "quantity": 50, "currency": "RUB", "value_rub": 200_000.0},
    ]
    db.save_portfolio(bs_port, account_id="bs1")
    db.save_portfolio(iis_port, account_id="iis1")

    rows, u = market(6, base_gs=320)
    ofz = ofz_row(Y_DURATION=1200)
    rows.append(ofz)
    u.append(uni(ofz, None))
    for r in rows:
        db.save_bond_card(r["SECID"], r["ISIN"], {**GOOD_CARD, "EMITTER_ID": r["SECID"]})
    db.set_state(bp.STATE_UNIVERSE, {"date": TODAY.isoformat(), "ratings_coverage": 1.0})
    monkeypatch.setattr(bp, "MIN_BOARD_ROWS", {"TQCB": 1, "TQOB": 1})
    monkeypatch.setattr(bp, "enabled", lambda: True)
    monkeypatch.setattr(db, "get_bond_universe", lambda: u)
    monkeypatch.setattr("moex_client.fetch_board", lambda b: [r for r in rows if r["BOARDID"] == b])
    monkeypatch.setattr(bp, "ensure_cards", lambda *a, **k: None)
    monkeypatch.setattr(bp, "portfolio_emitters_unknown", lambda *a, **k: [])
    monkeypatch.setattr(bp, "fresh_fx_rates", lambda *a, **k: ({}, {}))
    monkeypatch.setattr("moex_client.get_index_change", lambda *a, **k: 0.0)
    monkeypatch.setattr("moex_client.calculate_cashflows", lambda *a, **k: {"flows": []})

    from zoneinfo import ZoneInfo
    adv_calls = []

    def _log_batch(*args, **kwargs):
        adv_calls.append(args)
        raise RuntimeError("log_batch failed")

    monkeypatch.setattr("portfolio_advisor.log_batch", _log_batch)

    res = bp.run(
        dry=False,
        now=datetime(TODAY.year, TODAY.month, TODAY.day, 15, 40, tzinfo=ZoneInfo("Europe/Moscow")),
        value_fn=lambda p: float(p["value_rub"]),
        scout=True,
        scout_fn=lambda c: {"red": False},
        ignore_trading_hours=True,
        log=lambda *_: None,
    )
    assert res["status"] == "ok"
    assert len(adv_calls) == 1
    picks = adv_calls[0][0]
    reports = adv_calls[0][4]
    assert set(reports) == {"bs1", "iis1"}
    got = {p["account_id"] for p in picks}
    assert "iis1" in got
    assert got <= {"bs1", "iis1"}
    assert res["dual_summary"] and len(res["dual_summary"]) == 2
    saved = [p for p in db.get_bond_picks(kinds=("pick",)) if p["status"] == "shown"]
    assert saved
    iis_picks = [p for p in saved if p.get("account_id") == "iis1"]
    assert iis_picks
    assert all((p.get("details") or {}).get("account_type") == "iis3" for p in iis_picks)
    assert sum(float(p["cost_rub"]) for p in iis_picks) <= res["account_budgets"]["accounts"]["iis1"]["total_avail_rub"] + 1.0
    sv = bp.site_view(now=datetime(TODAY.year, TODAY.month, TODAY.day, 15, 40, tzinfo=ZoneInfo("Europe/Moscow")))
    assert sv and sv["dual_summary"] and len(sv["dual_summary"]) == 2
    assert db.get_state(bp.STATE_LAST) is not None
    assert db.get_state(bp.STATE_PENDING_TG) is not None
    monkeypatch.setattr(bp, "today_msk", lambda now=None: TODAY)
    import bond_swap as bs
    mv = bs.merged_view()
    assert mv["dual_summary"] and len(mv["dual_summary"]) == 2

    # K1: при передаче prepared (как делает app._bond_pick_job через bond_swap.run) двухсчётная ветка не отключается
    prep = bp.prepare(TODAY, bs_port + iis_port, {"cash_rub": 60_000.0, "report_date": TODAY.isoformat()},
                      lambda p: float(p["value_rub"]), dry=True, ignore_trading_hours=True, log=lambda *_: None)
    res_prep = bp.run(
        dry=True, prepared=prep,
        now=datetime(TODAY.year, TODAY.month, TODAY.day, 15, 40, tzinfo=ZoneInfo("Europe/Moscow")),
        value_fn=lambda p: float(p["value_rub"]),
        scout=True, scout_fn=lambda c: {"red": False},
        ignore_trading_hours=True, log=lambda *_: None,
    )
    assert res_prep["status"] == "ok"
    assert res_prep.get("dual_summary") and any(p.get("account_id") == "iis1" for p in res_prep["final"]["picks"])









def test_free_money_coupon_tax_uses_pay_year_before_new_report():
    """Отчёт 15% есть только за 2026. Купон 28.12.2026 — 15%, купон 05.01.2027 — 13%.
    free_money берёт выплату не позже вчера, поэтому купон 05.01 виден с 06.01."""
    db.init_db()
    db.set_state("tax_report", {"2026": {"rate_15_base_rub": 1_000.0}})
    acc = {"cash_rub": 0.0, "report_date": "2026-12-01"}
    dec_coupon = flow("2026-12-28", coupon=1_000.0)
    jan_coupon = flow("2027-01-05", coupon=1_000.0)
    on_jan5 = bp.free_money(acc, [dec_coupon, jan_coupon], date(2027, 1, 5))
    assert on_jan5["coupons_net_rub"] == pytest.approx(850.0)
    assert [row["pay_date"] for row in on_jan5["counted"]] == ["2026-12-28"]
    on_jan6 = bp.free_money(acc, [dec_coupon, jan_coupon], date(2027, 1, 6))
    assert on_jan6["coupons_net_rub"] == pytest.approx(850.0 + 870.0)
    dec_amort = {**flow("2026-12-28", amort=1_000.0), "entry_price_pct": 80.0}
    jan_amort = {**flow("2027-01-05", amort=1_000.0), "entry_price_pct": 80.0}
    assert bp.free_money(acc, [dec_amort], date(2027, 1, 5))["redemptions_rub"] == pytest.approx(970.0)
    assert bp.free_money(acc, [dec_amort, jan_amort], date(2027, 1, 6))["redemptions_rub"] == pytest.approx(970.0 + 974.0)


def test_free_money_iis3_coupons_are_not_taxed():
    acc = {"cash_rub": 10_000, "report_date": "2026-11-05"}
    flows = [flow("2026-11-06", coupon=1_000)]
    broker = bp.free_money(acc, flows, TODAY)
    iis = bp.free_money(acc, flows, TODAY, account_type="iis3")
    assert broker["coupons_net_rub"] == pytest.approx(870)   # брокер: 13% НДФЛ
    assert iis["coupons_net_rub"] == pytest.approx(1_000)    # ИИС-3: купоны без налога


def test_best_ofz_hard_mod_d_ceiling_and_min_spread():
    """Жёсткий потолок ModD (cap+1 = 6.0 / 4.0) отсекает сверхдлинные ОФЗ даже в одиночку;
    min_spread_over_fund_pp требует минимальный спред над фондом при перекладке из LQDT."""
    base = {"kind": "ofz", "board": "TQOB", "offer": 80.0, "bid": 79.9, "accrued": 10.0, "offer_qty": 1000, "avg_value_rub": 5_000_000}
    ultra_long = {**base, "isin": "SU26238", "secid": "SU26238", "duration_days": 2700, "shown_yield": 16.5, "shown_yield_exact": 16.5, "price_pct": 50.0, "coupon_pct": 7.1}
    mid_ofz = {**base, "isin": "SU26243", "secid": "SU26243", "duration_days": 2000, "shown_yield": 15.0, "shown_yield_exact": 15.0, "price_pct": 70.0, "coupon_pct": 9.8}
    # ultra_long имеет ModD ≈ 6.35 > 6.0 → отсечён даже когда других ОФЗ нет
    assert bp.best_ofz([ultra_long], 50_000.0, get_fund_rate=lambda: 12.0, key_rate=14.0) is None
    # mid_ofz имеет ModD ≈ 4.76 <= 6.0 → проходит при нулевом спреде
    assert bp.best_ofz([mid_ofz], 50_000.0, get_fund_rate=lambda: 13.5, key_rate=14.0, account_type="iis3") is not None
    # При высоком min_spread_over_fund_pp = 3.0 п.п. над фондом 13.5% бумага с 15% отсекается
    assert bp.best_ofz([mid_ofz], 50_000.0, get_fund_rate=lambda: 13.5, key_rate=14.0, account_type="iis3", min_spread_over_fund_pp=3.0) is None


def test_assemble_single_account_blocks_long_ofz_when_overweight_and_expands_multiple_ofz():
    """В single-account режиме при перевесе long_ofz длинные ОФЗ не покупаются; при крупном недовесе
    длинных ОФЗ цикл while добирает несколько выпусков на всю сумму."""
    rows, u = market(2, base_gs=80)  # узкий спред корпоратов < 1.5 → правило ОФЗ первой
    o1 = ofz_row("SU26243", Y_DURATION=1900, Y_EFFECTIVEYIELD=16.5, OFFER=70.0, BID=69.9, Y_PRICE=70.0, MATDATE=(TODAY + timedelta(days=2600)).isoformat())
    o2 = ofz_row("SU26244", Y_DURATION=1800, Y_EFFECTIVEYIELD=16.4, OFFER=72.0, BID=71.9, Y_PRICE=72.0, MATDATE=(TODAY + timedelta(days=2500)).isoformat())
    rows.extend([o1, o2])
    u.extend([uni(o1, None), uni(o2, None)])

    # 1) Перевес long_ofz (-50k): длинные ОФЗ исключены, чтобы не конфликтовать с продажей избыточных ОФЗ
    c_over = ctx(bucket_gaps={"long_ofz": -50_000.0, "corp": 80_000.0, "short": 0.0, "fx": 0.0})
    sel_over = bp.select(rows, u, c_over, log=lambda *_: None)
    fin_over = bp.assemble(sel_over, 50_000.0, c_over, scout_fn=lambda _: {"red": False}, log=lambda *_: None)
    assert all((p.get("duration_days") or 0) < 1095 for p in fin_over["picks"] if p.get("kind") == "ofz")

    # 2) Большой недовес long_ofz (120k) и потолок на 1 выпуск 50k: цикл while добирает 2 разные длинные ОФЗ
    c_big = ctx(per_bond_cap=50_000.0, portfolio_total=1_000_000.0, bucket_gaps={"long_ofz": 120_000.0, "corp": 0.0, "short": 0.0, "fx": 0.0})
    sel_big = bp.select(rows, u, c_big, log=lambda *_: None)
    fin_big = bp.assemble(
        sel_big, 100_000.0, c_big, scout_fn=lambda _: {"red": False}, log=lambda *_: None,
        bucket_alloc={"long_ofz": 100_000.0, "corp": 0.0, "short": 0.0, "fx": 0.0},
    )
    ofz_picks = [p for p in fin_big["picks"] if p.get("kind") == "ofz"]
    assert len(ofz_picks) == 2
    assert sum(p["cost_rub"] for p in ofz_picks) > 85_000.0


def test_dual_run_showcase_per_account_mute_and_send_tg_false(monkeypatch):
    """Единый двухсчётный подбор: избыток LQDT на БС покупает длинные ОФЗ на БС, ИИС без избытка
    получает справочные бумаги; mute на БС не скрывает бумагу на ИИС-3; send_tg=False молчит."""
    import calendar_utils as cu
    from datetime import timezone as tz
    db.init_db()
    db.set_state("key_rate_cbr", {"rate": 14.0, "at": datetime.now(tz.utc).isoformat()})
    db.set_state("market_regime", {
        "regime": "bear", "date": cu.today_msk().isoformat(), "close": 2400.0, "sma50": 2500.0, "diff_pct": -4.0,
    })
    # БС: LQDT 160k сверх своей доли резерва (10% от 990k ≈ 99k) → боевые покупки длинных ОФЗ.
    # ИИС-3: 60k в корпоративной облигации (свободных денег нет) → справочные 1–2 бумаги, без продажи.
    db.upsert_account({"account_id": "bs1", "account_type": "broker", "label": "БС", "cash_rub": 0.0, "cash_rub_only": 0.0, "report_date": TODAY.isoformat()})
    db.upsert_account({"account_id": "iis1", "account_type": "iis3", "label": "ИИС-3", "cash_rub": 0.0, "cash_rub_only": 0.0, "report_date": TODAY.isoformat(), "opened_at": "2026-02-01"})
    db.set_state("account", {"cash_rub": 0.0, "cash_rub_only": 0.0, "report_date": TODAY.isoformat()})
    bs_port = [
        {"isin": "SU26243", "secid": "SU26243", "name": "ОФЗ 26243", "sec_type": "bond",
         "quantity": 200, "currency": "RUB", "duration_days": 2000, "value_rub": 200_000.0},
        {"isin": "RU000C1", "secid": "C1", "name": "Корп 1", "sec_type": "bond",
         "quantity": 280, "currency": "RUB", "duration_days": 600, "value_rub": 280_000.0},
        {"isin": "RU000S1", "secid": "SU29014", "name": "ОФЗ 29014", "sec_type": "bond",
         "quantity": 150, "currency": "RUB", "duration_days": 150, "value_rub": 150_000.0},
        {"isin": "RU000FX1", "secid": "FX1", "name": "Вал 1Р1", "sec_type": "bond",
         "quantity": 100, "currency": "USD", "faceunit": "USD", "duration_days": 600, "value_rub": 100_000.0},
        {"isin": "RU000G1", "secid": "GOLD", "name": "ВИМ Золото", "sec_type": "stock",
         "quantity": 500, "currency": "RUB", "value_rub": 50_000.0},
        {"isin": "RU000LQDT", "secid": "LQDT", "name": "ВИМ Ликвидность", "sec_type": "stock",
         "quantity": 160_000, "currency": "RUB", "value_rub": 160_000.0},
    ]
    iis_port = [
        {"isin": "RU000C2", "secid": "C2", "name": "Корп 2", "sec_type": "bond",
         "quantity": 60, "currency": "RUB", "duration_days": 600, "value_rub": 60_000.0},
    ]
    db.save_portfolio(bs_port, account_id="bs1")
    db.save_portfolio(iis_port, account_id="iis1")

    rows, u = market(6, base_gs=340)
    ofz = ofz_row("SU26248", Y_DURATION=1900, Y_EFFECTIVEYIELD=16.5, OFFER=75.0, BID=74.9, Y_PRICE=75.0, MATDATE=(TODAY + timedelta(days=2600)).isoformat())
    rows.append(ofz)
    u.append(uni(ofz, None))
    for r in rows:
        db.save_bond_card(r["SECID"], r["ISIN"], {**GOOD_CARD, "EMITTER_ID": r["SECID"]})
    # Глушим лучшую корп-бумагу B0 строго на БС — на ИИС-3 она остаётся доступной!
    db.mute_bond("B0", (TODAY + timedelta(days=30)).isoformat(), account_id="bs1")
    db.set_state(bp.STATE_UNIVERSE, {"date": TODAY.isoformat(), "ratings_coverage": 1.0})
    monkeypatch.setattr(bp, "MIN_BOARD_ROWS", {"TQCB": 1, "TQOB": 1})
    monkeypatch.setattr(bp, "enabled", lambda: True)
    monkeypatch.setattr(db, "get_bond_universe", lambda: u)
    monkeypatch.setattr("moex_client.fetch_board", lambda b: [r for r in rows if r["BOARDID"] == b])
    monkeypatch.setattr(bp, "ensure_cards", lambda *a, **k: None)
    monkeypatch.setattr(bp, "portfolio_emitters_unknown", lambda *a, **k: [])
    monkeypatch.setattr(bp, "fresh_fx_rates", lambda *a, **k: ({}, {}))
    monkeypatch.setattr("moex_client.get_index_change", lambda *a, **k: 0.0)
    monkeypatch.setattr("moex_client.calculate_cashflows", lambda *a, **k: {"flows": []})
    tg_calls: list[str] = []
    monkeypatch.setattr("tg_notifier.send_telegram_text", lambda text, **kw: tg_calls.append(text) or True)

    from zoneinfo import ZoneInfo
    now_dt = datetime(TODAY.year, TODAY.month, TODAY.day, 15, 40, tzinfo=ZoneInfo("Europe/Moscow"))
    res = bp.run(
        dry=False, now=now_dt, value_fn=lambda p: float(p["value_rub"]),
        scout=True, scout_fn=lambda c: {"red": False},
        ignore_trading_hours=True, log=lambda *_: None, send_tg=False,
    )
    assert res["status"] == "ok"
    assert tg_calls == []
    assert db.get_state(bp.STATE_TG_SENT) is None
    assert db.get_state(bp.STATE_LAST) is None
    all_saved = db.get_bond_picks(kinds=("pick", "showcase"))
    iis_saved = [p for p in all_saved if p["account_id"] == "iis1"]
    bs_saved = [p for p in all_saved if p["account_id"] == "bs1"]
    assert len(iis_saved) == 1 and iis_saved[0]["kind"] == "showcase"
    assert (iis_saved[0].get("details") or {}).get("lot_rub")
    assert bs_saved and all(p["kind"] == "pick" for p in bs_saved)
    assert all(p["isin"] != "B0" for p in bs_saved)  # на БС B0 заглушена
    assert any(p["isin"] == "SU26248" for p in bs_saved)  # длинная ОФЗ-ПД покупается на БС


def test_selection_drops_issue_already_marked_for_sale():
    """Выпуск из списка продаж сайт всё равно скроет. Подбор его не берёт, чтобы сумма ушла в другую бумагу."""
    import bond_swap as bswap
    db.set_state(bswap.STATE_PROTECTION, {
        "date": TODAY.isoformat(),
        "sales": [{"isin": "RU000A10D517", "secid": "SU26253RMFS3", "name": "ОФЗ-ПД253",
                   "observed_on": TODAY.isoformat()}],
    })
    sel = {"ranked": [], "fx": [], "ofz": [
        {"isin": "RU000A10D517", "secid": "SU26253RMFS3", "name": "ОФЗ-ПД253", "kind": "ofz"},
        {"isin": "RU000A10OTHER", "secid": "SU26254RMFS1", "name": "ОФЗ 26254", "kind": "ofz"},
    ]}
    out = bp.restrict_selection(sel, bswap.site_purchase_blocker(TODAY))
    assert [c["secid"] for c in out["ofz"]] == ["SU26254RMFS1"]


def test_clean_floaters_allowed_and_routed_to_short_bucket(monkeypatch):
    """Чистые флоатеры (КС/RUONIA и ОФЗ-ПК) проходят отбор, не портят кривую ОФЗ-ПД и идут строго в корзину short."""
    fl_corp = row(
        "FL_CORP", BONDTYPE=bp.FLOATER_BONDTYPE, COUPON_DETAILS="Ключевая ставка",
        COUPONPERCENT=None, OFFER=100.2, BID=100.0, Y_PRICE=100.2, Y_EFFECTIVEYIELD=17.5, Y_DURATION=450,
    )
    fl_ofz = row(
        "SU29027RMFS8", BOARDID="TQOB", SECTYPE="3", SECNAME="ОФЗ-ПК 29027 11/09/36", SHORTNAME="ОФЗ 29027",
        BONDTYPE=bp.FLOATER_BONDTYPE, COUPON_DETAILS="Ставка RUONIA", COUPONPERCENT=None,
        OFFER=95.5, BID=95.3, Y_PRICE=95.5, Y_EFFECTIVEYIELD=17.2, Y_DURATION=1900,
    )
    ofz_pd = ofz_row("SU26243RMFS4", OFFER=80.0, BID=79.8, Y_PRICE=80.0, Y_EFFECTIVEYIELD=14.5, Y_DURATION=2000)
    fl_cpi = row("FL_CPI", BONDTYPE=bp.FLOATER_BONDTYPE, COUPON_DETAILS="ИПЦ", OFFER=100.0, BID=99.8)
    fl_expensive = row("FL_HIGH", BONDTYPE=bp.FLOATER_BONDTYPE, COUPON_DETAILS="Ключевая ставка", OFFER=106.0, BID=105.8)

    assert bp.static_reject(fl_corp, TODAY, live=True) is not None  # без allow_floaters (для bond_swap) по-прежнему отсекается
    assert bp.static_reject(fl_corp, TODAY, live=True, allow_floaters=True) is None
    assert bp.static_reject(fl_ofz, TODAY, live=True, allow_floaters=True) is None
    assert bp.static_reject(fl_cpi, TODAY, live=True, allow_floaters=True)[0] == "2"
    assert bp.static_reject(fl_expensive, TODAY, live=True, allow_floaters=True)[0] == "6"

    fl_card = {**GOOD_CARD, "BOND_TYPE": bp.FLOATER_BONDTYPE}
    assert bp.card_reject(fl_card, 100.2) is not None
    assert bp.card_reject(fl_card, 100.2, allow_floaters=True) is None

    # Кривая ОФЗ-ПД игнорирует ОФЗ-ПК
    curve = bp.ofz_curve([ofz_pd, fl_ofz])
    assert curve == [(2000.0, 14.5)]

    # В select + assemble корп. флоатер и ОФЗ-ПК попадают строго в short, а не в corp/long_ofz; ОФЗ-ПК без scout_fn
    corp_rows, corp_u = market(6, "AA")
    board = corp_rows + [ofz_pd, fl_ofz, fl_corp]
    universe = corp_u + [
        {"secid": "SU26243RMFS4", "isin": "SU26243RMFS4", "board": "TQOB", "name": "ОФЗ 26243", "kind": "ofz",
         "emitter_id": "1228", "horizon_date": "2032-05-19", "reject_rule": None},
        {"secid": "SU29027RMFS8", "isin": "SU29027RMFS8", "board": "TQOB", "name": "ОФЗ 29027", "kind": "ofz",
         "emitter_id": "1228", "horizon_date": "2036-09-11", "reject_rule": None},
        {"secid": "FL_CORP", "isin": "FL_CORP", "board": "TQCB", "name": "ФлоатерКорп", "kind": "corp",
         "emitter_id": "101", "horizon_date": "2028-06-01", "rating": "AA", "avg_value_rub": 20_000_000.0,
         "tr30_pct": 1.0, "bench_tr30_pct": 1.0, "reject_rule": None},
    ]
    monkeypatch.setattr(bp, "load_issuers", lambda: {})
    pf = [{"isin": "OLD0", "secid": "OLD0", "sec_type": "bond", "name": "Старая", "value_rub": 950_000.0, "duration_days": 500}]
    c_ctx = bp.build_context(TODAY, pf, {"cash_rub": 50_000.0}, lambda p: float(p["value_rub"]))
    now_iso = datetime.now(timezone.utc).isoformat()
    c_ctx["cards"] = {
        **{r["SECID"]: {"card": {**GOOD_CARD, "EMITTER_ID": f"e{i}"}, "fetched_at": now_iso} for i, r in enumerate(corp_rows, 200)},
        "SU26243RMFS4": {"card": {**GOOD_CARD, "TYPE": "ofz_bond", "EMITTER_ID": "1228"}, "fetched_at": now_iso},
        "SU29027RMFS8": {"card": {**fl_card, "TYPE": "ofz_bond", "EMITTER_ID": "1228"}, "fetched_at": now_iso},
        "FL_CORP": {"card": {**fl_card, "EMITTER_ID": "101"}, "fetched_at": now_iso},
    }
    monkeypatch.setattr(bp, "fund_rate", lambda: 10.0)
    sel = bp.select(board, universe, c_ctx, log=lambda *_: None)
    fl_in_ranked = [c for c in sel["ranked"] if c["secid"] == "FL_CORP"]
    assert fl_in_ranked and fl_in_ranked[0]["is_floater"] is True
    ofz_pk_in_sel = [c for c in sel["ofz"] if c["secid"] == "SU29027RMFS8"]
    assert ofz_pk_in_sel and ofz_pk_in_sel[0]["is_floater"] is True

    # При бюджете только в corp -> флоатер не лезет в corp
    scout_calls: list[str] = []
    fin_corp = bp.assemble(
        sel, 30_000.0, c_ctx, lambda c: scout_calls.append(c["secid"]) or {"red": False},
        log=lambda *_: None, bucket_alloc={"corp": 30_000.0},
    )
    assert fin_corp["picks"] and all(not p.get("is_floater") for p in fin_corp["picks"])

    # При бюджете только в short -> берутся флоатеры (включая ОФЗ-ПК без вызова scout_fn!)
    scout_calls.clear()
    fin_short = bp.assemble(
        sel, 30_000.0, c_ctx, lambda c: scout_calls.append(c["secid"]) or {"red": False},
        log=lambda *_: None, bucket_alloc={"short": 30_000.0},
    )
    short_ids = {p["secid"] for p in fin_short["picks"]}
    assert "FL_CORP" in short_ids or "SU29027RMFS8" in short_ids
    assert all(p.get("is_floater") or (p.get("duration_days") or 9999) < 365 for p in fin_short["picks"])
    assert "SU29027RMFS8" not in scout_calls


def test_money_inputs_allow_net_false_uses_db_cashflows_only(tmp_path, monkeypatch):
    import db
    import moex_client as mc

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "money-no-net.db")
    db.init_db()
    today = date(2026, 12, 13)
    db.save_monthly_cashflows([
        {"isin": "RU000RUB1", "name": "РубОбл", "pay_date": "2026-12-10", "coupon_rub": 1_000.0, "amort_rub": 0.0, "account_id": "BS1"},
        {"isin": "RU000USD1", "name": "ВалОбл", "pay_date": "2026-12-10", "coupon_rub": 2_000.0, "amort_rub": 0.0, "account_id": "BS1"},
        {"isin": "RU000IIS1", "name": "ИисОбл", "pay_date": "2026-12-10", "coupon_rub": 500.0, "amort_rub": 0.0, "account_id": "IIS1"},
    ], month="2026-12")

    monkeypatch.setattr(mc, "calculate_cashflows", lambda *a, **k: (_ for _ in ()).throw(AssertionError("network forbidden")))
    portfolio = [
        {"account_id": "BS1", "isin": "RU000RUB1", "sec_type": "bond", "currency": "RUR", "faceunit": "RUB"},
        {"account_id": "BS1", "isin": "RU000USD1", "sec_type": "bond", "currency": "USD", "faceunit": "USD"},
        {"account_id": "IIS1", "isin": "RU000IIS1", "sec_type": "bond", "currency": "RUB"},
    ]
    account = {"cash_rub_only": 10_000.0, "report_date": "2026-12-08"}
    inp = bp.money_inputs(today, portfolio, account, account_id="BS1", account_type="broker", allow_net=False)
    assert {f["isin"] for f in inp["flows"]} == {"RU000RUB1", "RU000USD1"}
    by_isin = {f["isin"]: f for f in inp["flows"]}
    assert by_isin["RU000RUB1"]["currency"] == "RUB"
    assert by_isin["RU000USD1"]["currency"] == "USD"

    mon = bp.free_money(account, inp["flows"], today, account_type="broker")
    # Рублёвый купон учтён с налогом 13% (870 ₽), валютный отброшен как не-рубли
    assert mon["coupons_net_rub"] == pytest.approx(870.0)
    assert len(mon["skipped"]) == 1 and mon["skipped"][0]["isin"] == "RU000USD1"


def test_iis3_never_picks_fixed_ofz_even_short_duration_while_allowing_floater(monkeypatch):
    """На ИИС-3 не покупаем и не показываем в showcase фиксированные ОФЗ-ПД (даже <3 лет, например ОФЗ 26228), но разрешаем ОФЗ-ПК."""
    db.init_db()
    monkeypatch.setattr(bp, "fund_rate", lambda: 12.0)
    fixed_ofz_mid = ofz_row("SU26228RMFS5", Y_DURATION=900, Y_EFFECTIVEYIELD=15.6, OFFER=81.2, BID=81.0, Y_PRICE=81.2, MATDATE="2030-04-10")
    ofz_pk = row(
        "SU29027RMFS8", BOARDID="TQOB", SECTYPE="3", SECNAME="ОФЗ-ПК 29027 11/09/36", SHORTNAME="ОФЗ 29027",
        BONDTYPE=bp.FLOATER_BONDTYPE, COUPON_DETAILS="Ставка RUONIA", COUPONPERCENT=None,
        OFFER=95.5, BID=95.3, Y_PRICE=95.5, Y_EFFECTIVEYIELD=17.2, Y_DURATION=1900, MATDATE="2031-10-01",
    )
    fl_card = {**GOOD_CARD, "TYPE": "ofz_bond", "BOND_TYPE": bp.FLOATER_BONDTYPE, "EMITTER_ID": "1228", "MATDATE": "2031-10-01", "COUPONS": [
        {"COUPONDATE": "2026-10-01", "COUPONPERCENT": 15.5},
        {"COUPONDATE": "2027-01-01", "COUPONPERCENT": None},
    ]}
    board = [fixed_ofz_mid, ofz_pk]
    universe = [uni(fixed_ofz_mid, None), {**uni(ofz_pk, None), "kind": "ofz", "horizon_date": "2031-10-01"}]
    pf = [{"isin": "CORP0", "secid": "CORP0", "sec_type": "bond", "name": "Корп", "value_rub": 500_000.0, "duration_days": 500}]
    c_ctx = bp.build_context(TODAY, pf, {"cash_rub": 50_000.0}, lambda p: float(p["value_rub"]))
    now_iso = datetime.now(timezone.utc).isoformat()
    c_ctx["cards"] = {
        "SU26228RMFS5": {"card": {**GOOD_CARD, "TYPE": "ofz_bond", "EMITTER_ID": "1228"}, "fetched_at": now_iso},
        "SU29027RMFS8": {"card": fl_card, "fetched_at": now_iso},
    }
    sel = bp.select(board, universe, c_ctx, log=lambda *_: None)
    assert any(o["secid"] == "SU26228RMFS5" for o in sel["ofz"])
    assert any(o["secid"] == "SU29027RMFS8" and o.get("is_floater") for o in sel["ofz"])

    # Фиксированная ОФЗ 26228 (<3 лет) не должна попадать ни в обычный assemble, ни в showcase на ИИС-3
    fin_iis = bp.assemble(sel, 50_000.0, c_ctx, lambda *_: {"red": False}, log=lambda *_: None, account_type="iis3", allow_long_ofz=False)
    assert all(p["secid"] != "SU26228RMFS5" for p in fin_iis["picks"])
    sh_iis = bp._assemble_showcase(sel, c_ctx, lambda *_: {"red": False}, log=lambda *_: None, account_type="iis3", allow_long_ofz=False)
    assert all(p["secid"] != "SU26228RMFS5" for p in sh_iis["picks"])

    # А флоатер ОФЗ-ПК в короткой корзине на ИИС-3 разрешён
    fin_short = bp.assemble(sel, 50_000.0, c_ctx, lambda *_: {"red": False}, log=lambda *_: None, account_type="iis3", bucket_alloc={"short": 50_000.0})
    assert [p["secid"] for p in fin_short["picks"]] == ["SU29027RMFS8"]


def test_dual_run_december_piggybank_suppresses_broker_showcase(monkeypatch):
    """Во время декабрьской копилки ИИС-3 на БС (0 ₽, все LQDT в копилке) не показываем справочные облигации showcase на БС."""
    from zoneinfo import ZoneInfo
    dec_today = date(2026, 12, 13)
    monkeypatch.setattr(bp, "today_msk", lambda now=None: dec_today)
    db.init_db()
    db.set_state("key_rate_cbr", {"rate": 14.0, "at": datetime.now(timezone.utc).isoformat()})
    db.set_state("market_regime", {"regime": "bear", "date": dec_today.isoformat(), "close": 2400.0, "sma50": 2500.0, "diff_pct": -4.0})
    db.upsert_account({"account_id": "bs1", "account_type": "broker", "label": "БС", "cash_rub": 0.0, "cash_rub_only": 0.0, "report_date": dec_today.isoformat()})
    db.upsert_account({"account_id": "iis1", "account_type": "iis3", "label": "ИИС-3", "cash_rub": 0.0, "cash_rub_only": 0.0, "report_date": dec_today.isoformat(), "opened_at": "2026-01-15"})
    db.set_state("account", {"cash_rub": 0.0, "cash_rub_only": 0.0, "report_date": dec_today.isoformat()})
    db.add_manual_iis_contribution("iis1", "2026-01-20", 400_000.0)
    db.save_portfolio([
        {"account_id": "bs1", "isin": "RU000LQDT", "secid": "LQDT", "name": "LQDT", "sec_type": "stock",
         "quantity": 100, "currency": "RUB", "value_rub": 150_000.0},
        {"account_id": "bs1", "isin": "SU26243", "secid": "SU26243", "name": "ОФЗ 26243", "sec_type": "bond",
         "quantity": 500, "currency": "RUB", "duration_days": 2000, "value_rub": 500_000.0},
    ], account_id="bs1")
    db.save_portfolio([
        {"account_id": "iis1", "isin": "RU000CORP", "secid": "C_IIS", "name": "Корп ИИС", "sec_type": "bond",
         "quantity": 60, "currency": "RUB", "duration_days": 600, "value_rub": 60_000.0},
    ], account_id="iis1")

    rows, u = market(6, base_gs=340)
    ofz = ofz_row("SU26248", Y_DURATION=900, Y_EFFECTIVEYIELD=16.5, OFFER=75.0, BID=74.9, Y_PRICE=75.0, MATDATE="2030-04-10")
    rows.append(ofz)
    u.append(uni(ofz, None))
    for r in rows:
        db.save_bond_card(r["SECID"], r["ISIN"], {**GOOD_CARD, "EMITTER_ID": r["SECID"]})
    db.set_state(bp.STATE_UNIVERSE, {"date": dec_today.isoformat(), "ratings_coverage": 1.0})
    monkeypatch.setattr(bp, "MIN_BOARD_ROWS", {"TQCB": 1, "TQOB": 1})
    monkeypatch.setattr(bp, "enabled", lambda: True)
    monkeypatch.setattr(db, "get_bond_universe", lambda: u)
    monkeypatch.setattr("moex_client.fetch_board", lambda b: [r for r in rows if r["BOARDID"] == b])
    monkeypatch.setattr(bp, "ensure_cards", lambda *a, **k: None)
    monkeypatch.setattr(bp, "portfolio_emitters_unknown", lambda *a, **k: [])
    monkeypatch.setattr(bp, "fresh_fx_rates", lambda *a, **k: ({}, {}))
    monkeypatch.setattr("moex_client.get_index_change", lambda *a, **k: 0.0)
    monkeypatch.setattr("moex_client.calculate_cashflows", lambda *a, **k: {"flows": []})
    monkeypatch.setattr("tg_notifier.send_telegram_text", lambda *a, **kw: True)

    now_dt = datetime(2026, 12, 13, 15, 40, tzinfo=ZoneInfo("Europe/Moscow"))
    res = bp.run(
        dry=False, now=now_dt, value_fn=lambda p: float(p["value_rub"]),
        scout=True, scout_fn=lambda c: {"red": False},
        ignore_trading_hours=True, log=lambda *_: None, send_tg=False,
    )
    assert res["status"] in ("fund_reserve", "showcase", "skip")
    saved = db.get_bond_picks(kinds=("pick", "showcase"))
    assert [p for p in saved if p["account_id"] == "bs1"] == []
    iis_sh = [p for p in saved if p["account_id"] == "iis1"]
    assert len(iis_sh) == 1 and iis_sh[0]["kind"] == "showcase"


def test_lqdt_deploy_min_spread_is_1_5_pp(monkeypatch):
    """Перекладка LQDT → облигации требует не менее +1,5 п.п. чистыми сверх ставки LQDT."""
    assert bp.LQDT_DEPLOY_MIN_SPREAD_PP == pytest.approx(1.5)
    monkeypatch.setattr(bp, "today_msk", lambda now=None: date(2026, 12, 13))
    base_cand = {
        "secid": "CORP1", "isin": "RU000C1", "name": "Корп 1", "kind": "corp",
        "emitter_id": "E1", "price_pct": 100.0, "offer": 100.0, "coupon_pct": 15.0,
        "duration_days": 730, "offer_qty": 100, "accrued": 0.0, "room_rub": 50_000.0,
        "rating": "AAA", "group": "g1",
    }
    # +1.0 п.п. поверх 14% не хватает при пороге 1,5 п.п.
    too_tight = {**base_cand, "shown_yield": 15.0}
    assert bp.size(
        too_tight, 30_000.0, get_fund_rate=lambda: 14.0,
        account_type="iis3", min_spread_over_fund_pp=bp.LQDT_DEPLOY_MIN_SPREAD_PP,
    ) is None
    # +1.7 п.п. (≥ 1,5 п.п.) на ИИС-3 проходит
    wide_enough = {**base_cand, "shown_yield": 15.7}
    sized = bp.size(
        wide_enough, 30_000.0, get_fund_rate=lambda: 14.0,
        account_type="iis3", min_spread_over_fund_pp=bp.LQDT_DEPLOY_MIN_SPREAD_PP,
    )
    assert sized is not None and sized["quantity"] > 0


@pytest.mark.parametrize("cash", [0.0, 40.0, 980.0, 2500.0])
def test_iis3_coupon_small_buy_without_5000_wait(monkeypatch, cash):
    """На ИИС-3 нет запаса 3 000 ₽ и порога 5 000 ₽: реальная покупка только при достаточном купоне."""
    from zoneinfo import ZoneInfo

    db.upsert_account({
        "account_id": "bs1", "account_type": "broker", "label": "БС",
        "cash_rub": 0.0, "cash_rub_only": 0.0, "report_date": TODAY.isoformat(),
    })
    db.upsert_account({
        "account_id": "iis1", "account_type": "iis3", "label": "ИИС-3",
        "cash_rub": 0.0, "cash_rub_only": 0.0, "report_date": TODAY.isoformat(), "opened_at": "2026-01-15",
    })
    db.save_portfolio([
        {"account_id": "bs1", "isin": "RU000LQDT", "secid": "LQDT", "name": "LQDT",
         "sec_type": "stock", "quantity": 100, "currency": "RUB", "value_rub": 150_000.0},
        {"account_id": "bs1", "isin": "SU26243", "secid": "SU26243", "name": "ОФЗ 26243",
         "sec_type": "bond", "quantity": 350, "currency": "RUB", "duration_days": 2000, "value_rub": 350_000.0},
    ], account_id="bs1")
    db.save_portfolio([
        {"account_id": "iis1", "isin": "RU000HELD", "secid": "HELD1", "name": "Корп ИИС",
         "sec_type": "bond", "quantity": 400, "currency": "RUB", "duration_days": 200, "value_rub": 400_000.0},
    ], account_id="iis1")
    db.set_state("market_regime", {"regime": "bear", "date": TODAY.isoformat(), "close": 2350.0, "sma50": 2450.0})

    mon_iis = bp.free_money(
        {"cash_rub": 0.0, "cash_rub_only": 0.0, "report_date": (TODAY - timedelta(days=1)).isoformat()},
        [{"isin": "RU000HELD", "pay_date": TODAY.isoformat(), "coupon_rub": 2_500.0, "currency": "RUB"}],
        TODAY + timedelta(days=1),
        account_type="iis3",
    )
    assert mon_iis["fee_reserve_rub"] == 0
    assert mon_iis["free_rub"] == pytest.approx(2_500.0)

    rows, u = market(6, base_gs=340)
    ofz = ofz_row("SU26248", Y_DURATION=900, Y_EFFECTIVEYIELD=16.5, OFFER=75.0, BID=74.9, Y_PRICE=75.0, MATDATE="2030-04-10")
    for r in rows:
        r.update(OFFER=95.0, BID=94.8, LAST=95.0, PREVPRICE=95.0, Y_PRICE=95.0)
    rows.append(ofz)
    u.append(uni(ofz, None))
    for r in rows:
        db.save_bond_card(r["SECID"], r["ISIN"], {**GOOD_CARD, "EMITTER_ID": r["SECID"]})
    db.set_state("key_rate_cbr", {"rate": 14.0, "at": datetime.now(timezone.utc).isoformat()})
    db.set_state("account", {"cash_rub": 0.0, "cash_rub_only": 0.0, "report_date": TODAY.isoformat()})
    db.set_state(bp.STATE_UNIVERSE, {"date": TODAY.isoformat(), "ratings_coverage": 1.0})
    monkeypatch.setattr(bp, "MIN_BOARD_ROWS", {"TQCB": 1, "TQOB": 1})
    monkeypatch.setattr(bp, "enabled", lambda: True)
    monkeypatch.setattr(db, "get_bond_universe", lambda: u)
    monkeypatch.setattr("moex_client.fetch_board", lambda b: [r for r in rows if r["BOARDID"] == b])
    monkeypatch.setattr(bp, "ensure_cards", lambda *a, **k: None)
    monkeypatch.setattr(bp, "portfolio_emitters_unknown", lambda *a, **k: [])
    monkeypatch.setattr(bp, "fresh_fx_rates", lambda *a, **k: ({}, {}))
    monkeypatch.setattr("moex_client.get_index_change", lambda *a, **k: 0.0)
    monkeypatch.setattr("moex_client.calculate_cashflows", lambda *a, **k: {
        "flows": [{"account_id": "iis1", "isin": "RU000HELD", "pay_date": (TODAY - timedelta(days=1)).isoformat(), "coupon_rub": cash, "currency": "RUB"}],
    })
    monkeypatch.setattr("tg_notifier.send_telegram_text", lambda *a, **kw: True)
    monkeypatch.setattr(bp, "today_msk", lambda now=None: TODAY)
    # Делаем дату отчёта вчера-2 дня, чтобы вчерашний купон точно попал в (report, yesterday]
    db.upsert_account({
        "account_id": "iis1", "account_type": "iis3", "label": "ИИС-3",
        "cash_rub": 0.0, "cash_rub_only": 0.0,
        "report_date": (TODAY - timedelta(days=3)).isoformat(), "opened_at": "2026-01-15",
    })

    now_dt = datetime(TODAY.year, TODAY.month, TODAY.day, 15, 40, tzinfo=ZoneInfo("Europe/Moscow"))
    res = bp.run(
        dry=False, now=now_dt, value_fn=lambda p: float(p["value_rub"]),
        scout=True, scout_fn=lambda c: {"red": False},
        ignore_trading_hours=True, log=lambda *_: None, send_tg=False,
    )
    assert res["status"] in ("ok", "showcase", "fund_reserve")
    iis_picks = [p for p in db.get_bond_picks(kinds=("pick", "showcase")) if p["account_id"] == "iis1"]
    assert len(iis_picks) == 1
    only = iis_picks[0]
    assert 960 < only["details"]["lot_rub"] < 980
    target = only["details"]["coupon_target"]
    assert target["quantity"] == 28 and target["cost_rub"] <= target["gap_rub"]
    if cash < 980:
        assert only["kind"] == "showcase" and only["quantity"] == target["quantity"]
        assert not res["final"]["picks"]
    else:
        assert only["kind"] == "pick"
        assert only["quantity"] == (1 if cash == 980 else 2)
        assert only["cost_rub"] <= cash


def test_iis_coupon_showcase_tries_next_and_checks_one_real_lot(monkeypatch):
    monkeypatch.setattr(bp, "fund_rate", lambda: 12.0)
    monkeypatch.setattr(bp, "today_msk", lambda *_: TODAY)
    candidate = {
        "secid": "NEXT", "isin": "NEXT", "kind": "corp", "offer": 95.0,
        "accrued": 9.0, "offer_qty": 3, "shown_yield": 20.0, "duration_days": 365,
        "horizon_date": (TODAY + timedelta(days=365)).isoformat(), "group": "e:NEXT",
        "room_rub": 2_500.0, "premium": 2.0,
    }
    bad = {**candidate, "isin": "BAD", "secid": "BAD", "shown_yield": 8.0}
    sel = {"ranked": [bad, candidate], "ofz": [], "fx": []}
    def show():
        return bp._assemble_showcase(sel, ctx(), None, account_type="iis3", max_picks=1)["picks"]
    only, = show()
    assert only["isin"] == "NEXT" and only["quantity"] == 1
    assert 962 < only["cost_rub"] < 1000
    assert bp.size(candidate, 990, account_type="iis3", min_position_rub=bp.IIS_MIN_BUY_RUB,
                   get_fund_rate=lambda: 12)["quantity"] == 1
    assert bp.size(candidate, 960, account_type="iis3", min_position_rub=bp.IIS_MIN_BUY_RUB) is None
    assert bp.size(candidate, 990) is None
    for gap, expected in [(1100, 1), (2500, 2), (0, 0)]:
        pick, = bp._assemble_showcase(sel, ctx(bucket_gaps={"corp": gap}), None,
                                      account_type="iis3", max_picks=1)["picks"]
        assert pick["coupon_target"]["quantity"] == expected
    candidate["room_rub"] = 962
    assert not show()


def test_iis_lqdt_spread_follows_funding_including_mixed_cash():
    acc = {"account_type": "iis3", "cash_avail_rub": 980.0, "lqdt_excess_net_rub": 4999.75}
    assert not bp._requires_lqdt_spread(acc, 980.0)
    assert bp._requires_lqdt_spread(acc, 5900.0)
    acc.update(cash_avail_rub=6000.0, forced_sell_net_rub=1200.0, lqdt_excess_net_rub=15000.0)
    assert not bp._requires_lqdt_spread(acc, 7200.0)
    assert bp._requires_lqdt_spread(acc, 12000.0)
    assert not bp._requires_lqdt_spread({**acc, "lqdt_excess_net_rub": 0.0}, 12000.0)


def test_size_rejects_bond_that_only_beat_annual_fund_tax(monkeypatch):
    from datetime import date
    monkeypatch.setattr(bp, "today_msk", lambda now=None: date(2026, 6, 1))
    monkeypatch.setattr(bp, "fund_rate", lambda: 15.0)
    cand = {
        "offer": 100.0, "accrued": 0.0, "room_rub": float("inf"), "offer_qty": 1000,
        "shown_yield": 15.23, "duration_days": 730, "horizon_date": "2026-12-01",
    }
    # net ≈ 13.20%. Годовая база фонда 13.05% даёт ~1 350 ₽ за 2 года и проходит 1,5 × комиссию.
    # Отложенная база 13.16% оставляет ~340 ₽ и порог не проходит.
    assert bp.size(cand, 450_000) is None


def test_free_money_taxes_known_discount_amort_only():
    acc = {"cash_rub": 0, "report_date": "2026-11-05"}
    raw = flow("2026-11-09", amort=47_059.0)
    full = bp.free_money(acc, [raw], TODAY)
    discounted = bp.free_money(acc, [{**raw, "entry_price_pct": 85.0}], TODAY)
    tax = 47_059.0 * (1.0 - 0.85) * 0.13
    assert full["redemptions_rub"] == pytest.approx(47_059.0)
    assert discounted["redemptions_rub"] == pytest.approx(47_059.0 - tax)
    assert bp.free_money(acc, [{**raw, "entry_price_pct": 85.0}], TODAY, account_type="iis3")["redemptions_rub"] == pytest.approx(47_059.0)
    assert bp.free_money(acc, [{**raw, "entry_price_pct": 100.0}], TODAY)["redemptions_rub"] == pytest.approx(47_059.0)
    assert bp.free_money(acc, [{**raw, "entry_price_pct": 70.0}], TODAY)["redemptions_rub"] == pytest.approx(
        47_059.0 - 47_059.0 * 0.30 * 0.13
    )


def test_big_payments_uses_row_account_type_for_coupon():
    from datetime import date
    pay = date(2026, 11, 11)
    iis = {**flow(pay.isoformat(), coupon=11_000.0), "account_type": "iis3"}
    broker = flow(pay.isoformat(), coupon=11_000.0)
    assert bp.big_payments([iis], pay, pay, redemptions_only=False)[0]["amount_rub"] == pytest.approx(11_000.0)
    assert bp.big_payments([broker], pay, pay, redemptions_only=False) == []
    assert bp.big_payments([broker], pay, pay) == []
