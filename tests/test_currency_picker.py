"""Валютные облигации в подборе и в цели портфеля (решение 18.11.2026): допуск, рейтинг AA−, курс и лот, порог 9% → 10%,
строка «Цель портфеля», пересчёт стоимости позиции. Без сети, нейросетей и Telegram."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

import bond_picker as bp
import db
import moex_client as mc
import target_portfolio as tp
from test_bond_picker import TODAY, ctx, row, uni

RATE = {"CNY": 12.34, "USD": 82.45, "EUR": 90.81}


@pytest.fixture(autouse=True)
def _tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "fx.db")
    import agent_brain
    monkeypatch.setattr(bp, "fund_rate", lambda: 8.0)

    def _no_llm():
        raise RuntimeError("в тестах настоящая нейросеть запрещена")

    monkeypatch.setattr(agent_brain, "_client", _no_llm)
    import tg_notifier
    monkeypatch.setattr(tg_notifier, "TG_BOT_TOKEN", "")
    mc._FX_CACHE.clear()
    mc._FX_FAIL.clear()
    monkeypatch.setattr(mc, "get_currency_rate", lambda cur: None)   # сети в тестах нет; курс кладёт remember_fx_rate
    yield
    mc._FX_CACHE.clear()
    mc._FX_FAIL.clear()


def fx_row(secid: str = "FX1", unit: str = "CNY", **kw: Any) -> dict[str, Any]:
    """Валютная облигация на TQCB: номинал 1000 юаней, расчёты в рублях, доходность 9% в валюте."""
    base = dict(SECID=secid, ISIN=secid, FACEUNIT=unit, CURRENCYID="SUR", BONDTYPE="Валютная облигация", FACEVALUE=1000,
                OFFER=90.0, BID=89.8, LAST=90.0, PREVPRICE=90.0, ACCRUEDINT=50.0, Y_EFFECTIVEYIELD=9.0, Y_PRICE=90.0,
                Y_GSPREADBP=-500, SHORTNAME=f"Вал {secid}", SECNAME=f"Вал БО {secid}")
    base.update(kw)
    return row(**base)


def fx_uni(r: dict[str, Any], rating: str = "AAA", **kw: Any) -> dict[str, Any]:
    return uni(r, rating, kind="fx", **kw)


FX_CARD = {"TYPE": "exchange_bond", "BOND_TYPE": "Валютная облигация", "AMORTBOND": "0", "ISQUALIFIEDINVESTORS": "0",
           "HASDEFAULT": "0", "HASTECHNICALDEFAULT": "0", "EMITTER_ID": "100", "HASPROSPECTUS": "1"}


def fx_ctx(fx_value: float, bonds_total: float, **kw: Any) -> dict[str, Any]:
    return ctx(fx_rates=dict(RATE), fx_state=(fx_value, bonds_total), portfolio_total=1_000_000.0, **kw)


# ----------------------------------------------------------------------------------- допуск

def test_fx_passes_only_with_allow_fx_and_rub_settlement():
    r = fx_row()
    assert bp.static_reject(r, TODAY, live=True) == ("1", "номинал CNY")        # bond_swap без флага — как раньше
    assert bp.static_reject(r, TODAY, live=True, allow_fx=True) is None
    assert bp.static_reject(fx_row(CURRENCYID="CNY"), TODAY, live=True, allow_fx=True)[0] == "1"   # расчёты в юанях (TQOY)
    assert bp.static_reject(fx_row(unit="CHF"), TODAY, live=True, allow_fx=True)[0] == "1"
    assert bp.static_reject(fx_row(FACEVALUE=100, unit="USD"), TODAY, live=True, allow_fx=True) is None   # номинал 100 — можно


@pytest.mark.parametrize("changes, rule", [
    ({"MATDATE": (TODAY + timedelta(days=4 * 365)).isoformat()}, "5"),
    ({"MATDATE": (TODAY + timedelta(days=100)).isoformat()}, "5"),
    ({"LOTSIZE": 10}, "4"),
    ({"COUPONPERCENT": 0.5}, "2"),
    ({"BONDTYPE": "Амортизируемая облигация"}, "2"),
    ({"OFFER": None}, "7"),
])
def test_fx_other_rules_still_apply(changes, rule):
    rej = bp.static_reject(fx_row(**changes), TODAY, live=True, allow_fx=True)
    assert rej and rej[0] == rule, rej


def test_fx_card_requires_prospectus_and_ordinary_card_rules():
    assert bp.fx_card_reject(FX_CARD, False) is None
    assert bp.fx_card_reject({**FX_CARD, "HASPROSPECTUS": "0"}, False)[0] == "2"
    assert bp.fx_card_reject({k: v for k, v in FX_CARD.items() if k != "HASPROSPECTUS"}, False)[0] == "2"
    assert bp.fx_card_reject({**FX_CARD, "HASPROSPECTUS": "0"}, True) is None     # госбумаге проспект не нужен
    assert bp.card_reject(FX_CARD, 90.0) is not None and bp.card_reject(FX_CARD, 90.0, fx=True) is None   # тип «Валютная» — только для fx
    assert bp.card_reject({**FX_CARD, "AMORTBOND": "1"}, 90.0, fx=True)[0] == "2"
    assert bp.card_reject({**FX_CARD, "ISQUALIFIEDINVESTORS": "1"}, 90.0, fx=True)[0] == "8"


@pytest.mark.parametrize("rating, ok", [("AAA", True), ("AA+", True), ("AA", True), ("AA-", True), ("A+", False), ("A-", False)])
def test_fx_rating_floor_is_aa_minus(rating, ok):
    rr = {"rating": rating}
    assert (bp.rating_reject("fx", rr) is None) is ok
    assert bp.rating_reject("fx", None)[0] == "11"
    assert bp.rating_reject("fx", {"rating": None})[0] == "11"
    assert bp.rating_reject("fx", None, sovereign=True) is None                   # ОФЗ в валюте — без рейтинга
    assert bp.rating_reject("corp", {"rating": "A-"}) is None                      # у рублёвых порог прежний


# ----------------------------------------------------------------------------------- подбор

def test_fx_not_compared_with_rub_premium_and_has_separate_list():
    r = fx_row()
    sel = bp.select([r], [fx_uni(r)], fx_ctx(0.0, 500_000.0), log=lambda *_: None)
    assert [c["secid"] for c in sel["fx"]] == ["FX1"] and sel["ranked"] == [] and not sel["rejected"]
    c = sel["fx"][0]
    assert c["premium"] is None and c["fx_rate"] == RATE["CNY"]
    assert c["face_rub"] == pytest.approx(1000 * 12.34 * 1.01)


def test_fx_without_rate_is_rejected():
    r = fx_row()
    sel = bp.select([r], [fx_uni(r)], ctx(fx_rates={}), log=lambda *_: None)
    assert sel["fx"] == [] and sel["rejected"][0]["rule"] == "2" and "курса" in sel["rejected"][0]["note"]


def test_fx_sorting_new_issuer_then_rating_then_rank_yield_then_turnover():
    rows = [fx_row("A", Y_EFFECTIVEYIELD=9.9), fx_row("B", Y_EFFECTIVEYIELD=8.0), fx_row("C", Y_EFFECTIVEYIELD=9.0)]
    u = [fx_uni(rows[0], "AA", emitter_id="A"), fx_uni(rows[1], "AAA", emitter_id="B", avg_value_rub=2_000_000),
         fx_uni(rows[2], "AAA", emitter_id="C", avg_value_rub=9_000_000)]
    sel = bp.select(rows, u, fx_ctx(0.0, 500_000.0), log=lambda *_: None)
    assert [c["secid"] for c in sel["fx"]] == ["C", "B", "A"]

    # Внутри одного рейтинга AAA более доходная D обгоняет менее доходную E с большим оборотом
    rows2 = [fx_row("D", Y_EFFECTIVEYIELD=9.2), fx_row("E", Y_EFFECTIVEYIELD=7.5)]
    u2 = [fx_uni(rows2[0], "AAA", emitter_id="D", avg_value_rub=2_000_000),
          fx_uni(rows2[1], "AAA", emitter_id="E", avg_value_rub=9_000_000)]
    sel2 = bp.select(rows2, u2, fx_ctx(0.0, 500_000.0), log=lambda *_: None)
    assert [c["secid"] for c in sel2["fx"]] == ["D", "E"]


def test_fx_issuer_cap_counts_rouble_bonds_of_same_issuer():
    r = fx_row()
    held = lambda g, c: 50_000.0                                      # у эмитента уже 5% портфеля (рублёвыми)
    sel = bp.select([r], [fx_uni(r)], fx_ctx(0.0, 500_000.0, group_value=held), log=lambda *_: None)
    assert sel["fx"] == [] and sel["rejected"][0]["rule"] == "15"


def test_fx_not_in_rub_ranked_and_not_flagged_by_rub_rules():
    rows = [row(f"C{i}", Y_GSPREADBP=300 + i * 10, Y_EFFECTIVEYIELD=17.0 + i * 0.1) for i in range(6)] + [fx_row()]
    u = [uni(r) for r in rows[:6]] + [fx_uni(rows[6])]
    sel = bp.select(rows, u, fx_ctx(0.0, 500_000.0), log=lambda *_: None)
    assert all(c["kind"] == "corp" for c in sel["ranked"]) and [c["secid"] for c in sel["fx"]] == ["FX1"]


# ----------------------------------------------------------------------------------- цель 10%

def test_fx_need_formula_and_thresholds():
    assert bp.fx_need_rub(ctx()) == 0.0
    assert bp.fx_need_rub(ctx(fx_state=(0.0, 450_000.0))) == pytest.approx(0.1 * 1_000_000 / 0.9)
    assert bp.fx_need_rub(ctx(portfolio_total=None, fx_state=(0.0, 450_000.0))) == pytest.approx(0.1 * 450_000 / 0.9)
    assert bp.fx_need_rub(ctx(fx_state=(80_000.0, 500_000.0))) == pytest.approx((100_000 - 80_000) / 0.9)   # 8% < 9%
    assert bp.fx_need_rub(ctx(fx_state=(90_000.0, 500_000.0))) == 0.0                                       # ровно 9% — не предлагаем
    assert bp.fx_need_rub(ctx(fx_state=(120_000.0, 500_000.0))) == 0.0                                      # выше цели — тоже
    assert bp.fx_need_rub(ctx(portfolio_total=None, fx_state=(0.0, 0.0))) == 0.0
    assert bp.fx_need_rub(ctx(portfolio_total=0.0, fx_state=(0.0, 500_000.0))) == 0.0


def _setup(fx_value: float, bonds: float, n_rub: int = 5):
    rows = [row(f"C{i}", Y_GSPREADBP=300 + i * 10, Y_EFFECTIVEYIELD=17.0 + i * 0.1) for i in range(n_rub)]
    u = [uni(r) for r in rows]
    fx = fx_row()
    rows.append(fx)
    u.append(fx_uni(fx))
    c = fx_ctx(fx_value, bonds)
    return bp.select(rows, u, c, log=lambda *_: None), c


def test_assemble_puts_fx_first_and_limits_to_need():
    sel, c = _setup(0.0, 400_000.0)                 # нужно 0,1·400k/0,9 ≈ 44 444 ₽
    fin = bp.assemble(sel, 150_000, c)
    first = fin["picks"][0]
    assert first["kind"] == "fx" and first["fx_target"]
    need = bp.fx_need_rub(c)
    assert first["cost_rub"] <= need + 1e-6 and first["cost_rub"] >= bp.MIN_POSITION_RUB
    assert first["quantity"] >= 1 and len(fin["picks"]) >= 2 and all(p["kind"] != "fx" for p in fin["picks"][1:])


def test_assemble_no_fx_when_share_at_least_nine_percent():
    sel, c = _setup(90_000.0, 500_000.0)
    fin = bp.assemble(sel, 150_000, c)
    assert all(p["kind"] != "fx" for p in fin["picks"]) and fin["picks"]


def test_assemble_no_fx_when_not_for_week_list():
    sel, c = _setup(0.0, 400_000.0)
    fin = bp.assemble(sel, 150_000, c, with_fx=False)
    assert all(p["kind"] != "fx" for p in fin["picks"])


def test_assemble_skips_fx_when_lot_larger_than_need():
    rows = [row(f"C{i}", Y_GSPREADBP=300 + i * 10, Y_EFFECTIVEYIELD=17.0) for i in range(5)]
    fx = fx_row("BIG", unit="USD", FACEVALUE=1000)  # лот ≈ 82 тыс. ₽
    rows.append(fx)
    u = [uni(r) for r in rows[:5]] + [fx_uni(fx)]
    c = fx_ctx(0.0, 200_000.0)                      # нужно ≈ 22 тыс. ₽ — лот не влезает
    sel = bp.select(rows, u, c, log=lambda *_: None)
    fin = bp.assemble(sel, 100_000, c)
    assert all(p["kind"] != "fx" for p in fin["picks"]) and fin["picks"]


def test_assemble_takes_cheaper_fx_lot_when_first_is_too_big():
    big = fx_row("BIG", unit="USD", FACEVALUE=1000)
    small = fx_row("SMALL", unit="USD", FACEVALUE=100)   # лот ≈ 8 тыс. ₽
    u = [fx_uni(big, "AAA", emitter_id="1", avg_value_rub=9_000_000), fx_uni(small, "AAA", emitter_id="2")]
    c = fx_ctx(0.0, 200_000.0)
    sel = bp.select([big, small], u, c, log=lambda *_: None)
    fin = bp.assemble(sel, 100_000, c)
    assert [p["secid"] for p in fin["picks"] if p["kind"] == "fx"] == ["SMALL"]


def test_fx_not_offered_without_free_money_for_one_lot():
    sel, c = _setup(0.0, 400_000.0)
    fin = bp.assemble(sel, 4_000, c)                # меньше 5 000 ₽
    assert fin["picks"] == []


def test_size_fx_unit_uses_face_currency_rate_and_rub_accrued():
    r = fx_row(unit="USD", FACEVALUE=100, OFFER=90.0, ACCRUEDINT=40.0)
    sel = bp.select([r], [fx_uni(r)], fx_ctx(0.0, 500_000.0), log=lambda *_: None)
    c = sel["fx"][0]
    s = bp.size({**c, "room_rub": float("inf")}, 50_000)
    price = s["price_limit"]
    unit = price * (100 * RATE["USD"] * 1.01) / 100 + 40.0
    assert s["unit_rub"] == pytest.approx(unit)
    assert s["quantity"] == int(50_000 // (unit * 1.001))
    assert bp.size({**c, "face_rub": None, "room_rub": 1e9}, 50_000) is None


def test_size_fx_ignores_minimum_sense_but_keeps_5000_floor():
    r = fx_row(OFFER=99.0, BID=98.9, Y_EFFECTIVEYIELD=0.8, Y_PRICE=99.0)
    sel = bp.select([r], [fx_uni(r)], fx_ctx(0.0, 500_000.0), log=lambda *_: None)
    c = sel["fx"][0]
    assert bp.size({**c, "room_rub": 1e9}, 50_000) is not None                 # правило «минимальный смысл» к валюте не применяется
    assert bp.size({**c, "room_rub": 4_000}, 50_000) is None                    # но меньше 5 000 ₽ — нет


def test_text_and_row_for_fx():
    sel, c = _setup(0.0, 400_000.0)
    fin = bp.assemble(sel, 150_000, c)
    text = bp.format_text({"basis": "report", "report_date": "2026-11-12"}, fin["picks"], 150_000)
    line = [ln for ln in text.splitlines() if "Вал" in ln][0]
    assert "в юанях" in line and "Страховка от падения рубля" in line and "рейтинг AAA" in line


def test_bought_since_report_uses_fx_face():
    with db.get_conn() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS _x(a)")
    assert bp.pick_face_rub({"face_rub": 12_463.4}) == pytest.approx(12_463.4)
    assert bp.pick_face_rub({}) == 1000.0 and bp.pick_face_rub(None) == 1000.0


# ----------------------------------------------------------------------------------- цель портфеля

def pos(name: str, value: float, unit: str | None = None, sec_type: str = "bond") -> dict[str, Any]:
    return {"name": name, "sec_type": sec_type, "isin": f"RU{abs(hash(name)) % 10**10:010d}", "value_rub": value,
            "faceunit": unit}


def val(p: dict[str, Any]) -> float:
    return p["value_rub"]


def test_fx_state_and_is_fx_bond():
    port = [pos("Рубль", 300_000.0), pos("Юань", 30_000.0, "CNY"), pos("Акция", 100_000.0, None, "stock")]
    assert tp.is_fx_bond(port[1]) and not tp.is_fx_bond(port[0]) and not tp.is_fx_bond(port[2])
    assert tp.fx_state(port, [val(p) for p in port]) == (30_000.0, 330_000.0)
    assert tp.is_fx_bond({"sec_type": "bond", "currency": "RUB", "faceunit": "USD"})   # валюта с биржи важнее отчёта


def _line(port, cash):
    return [x for x in tp.violations(port, val, cash) if x.startswith("валютных")]


def test_fx_line_below_7_percent_without_cash_threshold():
    port = [pos("Рубль", 450_000.0), pos("Юань", 15_000.0, "CNY")]      # 3,1% с кэшем 20k, 3,2% без кэша
    assert _line(port, 20_000.0) and "3,1%" in _line(port, 20_000.0)[0] and "цели 10%" in _line(port, 20_000.0)[0]
    assert _line(port, 5_000.0) and "3,2%" in _line(port, 5_000.0)[0]
    assert _line(port, 0.0) and "3,2%" in _line(port, 0.0)[0]
    assert _line(port, None) == []                                      # неизвестен кэш — база неполна
    port2 = [pos("Рубль", 400_000.0), pos("Юань", 38_000.0, "CNY")]     # 38/(438+50)=7,8% — выше 7%, не пишем
    assert _line(port2, 50_000.0) == []
    port3 = [pos("Рубль", 400_000.0), pos("Юань", 20_000.0, "CNY")]     # 4,3%
    assert len(_line(port3, 50_000.0)) == 1
    assert _line([pos("Рубль", 50_000.0)], 20_000.0) == []              # портфель меньше 100 тыс. ₽ — молчим


def test_fx_line_is_silent_when_report_old():
    port = [pos("Рубль", 450_000.0), pos("Юань", 15_000.0, "CNY")]
    assert [x for x in tp.violations(port, val, 20_000.0, report_age_days=30) if x.startswith("валютных")] == []


# ----------------------------------------------------------------------------------- стоимость позиции

def _fx_item(**kw: Any) -> dict[str, Any]:
    base = {"sec_type": "bond", "quantity": 3, "faceunit": "USD", "nominal": 1000, "facevalue": 100.0,
            "live_price": 90.0, "accruedint": 40.0, "value_rub": 1.0, "report_price": 100.0}
    base.update(kw)
    return base


def test_position_value_fx_uses_cached_rate_face_and_rub_accrued():
    mc.remember_fx_rate("USD", 82.45)
    # 90% × 100 USD × 82,45 = 7420,5 ₽ + НКД 40 ₽ (уже в рублях), три бумаги
    assert mc.position_value(_fx_item()) == pytest.approx(3 * (0.9 * 100 * 82.45 + 40.0))
    # нет facevalue — берём номинал из отчёта/базы
    assert mc.position_value(_fx_item(facevalue=None, nominal=100)) == pytest.approx(3 * (0.9 * 100 * 82.45 + 40.0))
    # НКД из базы (поле aci) — тоже рубли
    assert mc.position_value(_fx_item(accruedint=None, aci=40.0)) == pytest.approx(3 * (0.9 * 100 * 82.45 + 40.0))


def test_position_value_fx_without_rate_falls_back_to_report_value():
    assert mc.cached_fx_rate("USD") is None
    assert mc.position_value(_fx_item(value_rub=23_000.0)) == 23_000.0


def test_position_value_rub_bond_unchanged():
    it = {"sec_type": "bond", "quantity": 2, "faceunit": "SUR", "nominal": 1000, "live_price": 98.0, "aci": 10.0}
    assert mc.position_value(it) == pytest.approx(2 * (980 + 10))


def test_fx_rate_cache_expires(monkeypatch):
    mc.remember_fx_rate("CNY", 12.3)
    assert mc.cached_fx_rate("CNY") == 12.3 and mc.cached_fx_rate("RUB") is None
    mc._FX_CACHE["CNY"] = (12.3, 0.0)
    assert mc.cached_fx_rate("CNY") is None


# ----------------------------------------------------------------------------------- правки по аудиту 18.11

def _scout_ok(calls: list[str]):
    def fn(c: dict[str, Any]) -> dict[str, Any]:
        calls.append(c["secid"])
        return {"red": False, "flags": []}
    return fn


def test_fx_scout_not_spent_on_lots_that_do_not_fit_and_has_own_limit():
    big = [fx_row(f"B{i}", unit="USD", FACEVALUE=1000) for i in range(4)]       # лот ≈ 82 тыс. ₽ при нужных ≈ 22 тыс.
    small = [row(f"C{i}", Y_GSPREADBP=300 + i * 10, Y_EFFECTIVEYIELD=17.0 + i * 0.1) for i in range(6)]
    u = [fx_uni(r, "AAA", emitter_id=f"F{i}") for i, r in enumerate(big)] + [uni(r) for r in small]
    c = fx_ctx(0.0, 200_000.0, in_portfolio=lambda x: False)
    sel = bp.select(big + small, u, c, log=lambda *_: None)
    calls: list[str] = []
    fin = bp.assemble(sel, 100_000, c, _scout_ok(calls))
    assert not any(x.startswith("B") for x in calls)                              # на невлезающие лоты разведки нет
    assert [p["kind"] for p in fin["picks"]] == ["corp"] * len(fin["picks"]) and fin["picks"]
    assert not any("лимит" in s_["scout"] for s_ in fin["scouted"])               # рублёвые новички не упёрлись в лимит


def test_fx_scout_limit_is_two_and_separate_from_common():
    fx_rows = [fx_row(f"S{i}", unit="CNY") for i in range(5)]
    u = [fx_uni(r, "AAA", emitter_id=f"F{i}") for i, r in enumerate(fx_rows)]
    c = fx_ctx(0.0, 400_000.0, in_portfolio=lambda x: False)
    sel = bp.select(fx_rows, u, c, log=lambda *_: None)

    def red(calls):
        def fn(cc):
            calls.append(cc["secid"])
            return {"red": True, "flags": [{"text": "флаг"}]}
        return fn
    calls: list[str] = []
    fin = bp.assemble(sel, 100_000, c, red(calls))
    assert len(calls) == bp.FX_SCOUT_MAX == 2 and fin["picks"] == [] and fin["scout_used"] == 2


def test_size_all_shares_left_between_calls():
    a = {"offer": 90.0, "accrued": 0.0, "offer_qty": 10_000, "sector": "S", "sector_room_rub": 30_000.0, "group": "ga",
         "kind": "fx", "face_rub": 12_000.0, "room_rub": 1e9}
    b = {"offer": 98.0, "accrued": 0.0, "offer_qty": 10_000, "sector": "S", "sector_room_rub": 30_000.0, "group": "gb",
         "kind": "corp", "room_rub": 1e9}
    left: dict[str, float] = {}
    first = bp.size_all([a], 30_000, left)
    second = bp.size_all([b], 30_000, left)
    spent = first[0]["cost_rub"] + (second[0]["cost_rub"] if second else 0.0)
    assert spent <= 30_000 + 1e-6                                              # отрасль — один общий предел на оба вызова


def test_add_bought_bond_fx_keeps_real_face_and_value():
    stamp = db.add_bought_bond({"isin": "FXB", "secid": "FXB", "name": "Вал", "price": 95.0, "faceunit": "USD", "nominal": 100.0,
                                "face_rub": 100.0 * 82.45}, 3)
    assert stamp.endswith("#bp")
    p = {x["isin"]: x for x in db.get_portfolio()}["FXB"]
    assert p["faceunit"] == "USD" and p["nominal"] == 100.0
    assert p["value_rub"] == pytest.approx(0.95 * 100 * 82.45 * 3)
    db.add_bought_bond({"isin": "RUB1", "secid": "RUB1", "name": "Р", "price": 99.0}, 2)   # рублёвая — как раньше
    q = {x["isin"]: x for x in db.get_portfolio()}["RUB1"]
    assert q["faceunit"] == "RUB" and q["nominal"] == 1000 and q["value_rub"] == pytest.approx(0.99 * 1000 * 2)


def test_bought_fx_via_site_uses_face(monkeypatch):
    from fastapi.testclient import TestClient
    import app as app_module
    monkeypatch.setattr(app_module, "auth_dependency", lambda request: None)
    client = TestClient(app_module.app)
    db.set_state("account", {"cash_rub": 100_000, "report_date": "2026-11-10"})
    pid = db.save_bond_picks([{"run_id": "r1", "kind": "pick", "isin": "FXB", "secid": "FXB", "name": "Вал", "quantity": 2,
                               "price_limit": 95.0, "cost_rub": 16_000, "yield_pct": 7.0,
                               "details": {"kind": "fx", "fx_unit": "CNY", "fx_rate": 12.3, "facevalue": 1000.0,
                                           "face_rub": 12_423.0, "accrued": 40.0, "insurance": True}}])[0]
    assert client.post(f"/api/bond-picks/{pid}/bought", headers={"X-Requested-With": "XMLHttpRequest"}, json={"quantity": "2", "price": "95"}).status_code == 200
    p = {x["isin"]: x for x in db.get_portfolio()}["FXB"]
    assert p["faceunit"] == "CNY" and p["nominal"] == 1000.0
    assert p["value_rub"] == pytest.approx(0.95 * 1000 * 12.3 * 2)


def test_position_value_fetches_rate_itself_and_eurobond_unchanged(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(mc, "get_currency_rate", lambda cur: calls.append(cur) or 82.45)
    mc._FX_FAIL.clear()
    v = mc.position_value(_fx_item())                       # курса в памяти нет — берёт сам
    assert v == pytest.approx(3 * (0.9 * 100 * 82.45 + 40.0)) and calls == ["USD"]
    mc.position_value(_fx_item())
    assert calls == ["USD"]                                  # второй раз — из памяти
    euro = _fx_item(sec_type="eurobond", value_rub=23_000.0)
    assert mc.position_value(euro) == pytest.approx(3 * (0.9 * 100 * 82.45 + 40.0))  # живая цена, не сумма отчёта
    assert mc.position_value(_fx_item(sec_type="eurobond", value_rub=23_000.0, live_price=None)) == 23_000.0


def test_position_value_rate_failure_is_remembered_briefly(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(mc, "get_currency_rate", lambda cur: calls.append(cur))
    mc._FX_FAIL.clear()
    assert mc.position_value(_fx_item(value_rub=23_000.0)) == 23_000.0
    assert mc.position_value(_fx_item(value_rub=23_000.0)) == 23_000.0
    assert calls == ["USD"]                                  # в ближайшие две минуты биржу не дёргаем снова


def test_cbr_rate_has_yuan(monkeypatch):
    xml = ('<ValCurs><Valute><CharCode>USD</CharCode><Nominal>1</Nominal><Value>82,4529</Value><VunitRate>82,4529</VunitRate></Valute>'
           '<Valute><CharCode>CNY</CharCode><Nominal>1</Nominal><Value>12,3419</Value><VunitRate>12,3419</VunitRate></Valute></ValCurs>')

    class R:
        content = xml.encode("cp1251")

        def raise_for_status(self):
            pass
    monkeypatch.setattr(mc.httpx, "get", lambda *a, **k: R())
    assert mc._cbr_rate("CNY") == pytest.approx(12.3419) and mc._cbr_rate("USD") == pytest.approx(82.4529)


def test_fx_rule_13_falling_price_rejects_only_itself_and_missing_data_passes():
    a, b = fx_row("FA"), fx_row("FB")
    corp = row("C0", Y_GSPREADBP=300)
    u = [fx_uni(a, "AAA", emitter_id="E1", tr30_pct=-6.0, bench_tr30_pct=1.0),
         fx_uni(b, "AAA", emitter_id="E2", tr30_pct=None, bench_tr30_pct=1.0)]
    sel = bp.select([a, b], u, fx_ctx(0.0, 500_000.0), log=lambda *_: None)
    assert [c["secid"] for c in sel["fx"]] == ["FB"]
    assert {r["secid"]: r["rule"] for r in sel["rejected"]} == {"FA": "13"}
    assert sel["tainted"] == {}                                                 # эмитента целиком не гасим


def test_universe_coverage_counts_only_rouble(monkeypatch):
    import market_history
    import ratings
    corp_rows = [row(f"K{i}") for i in range(2)]
    fx = fx_row("FX9")
    monkeypatch.setattr(mc, "fetch_board", lambda b: (corp_rows + [fx]) if b == "TQCB" else [])
    monkeypatch.setattr(mc, "get_trading_days", lambda n, today=None: [f"2026-11-{d:02d}" for d in range(2, 12)])
    monkeypatch.setattr(mc, "get_bond_liquidity", lambda s, b, days: {"avg_value_rub": 5e6, "days_with_trades": 10})
    monkeypatch.setattr(bp, "ensure_cards", lambda ids, **k: {s: (FX_CARD if s == "FX9" else
                        {"TYPE": "exchange_bond", "BOND_TYPE": "Облигация с фиксированным (известным) купоном", "AMORTBOND": "0",
                         "ISQUALIFIEDINVESTORS": "0", "HASDEFAULT": "0", "HASTECHNICALDEFAULT": "0", "EMITTER_ID": s}) for s, _ in ids})
    monkeypatch.setattr(ratings, "refresh_for", lambda isins, max_pages=None: 0)
    monkeypatch.setattr(ratings, "fresh_for", lambda isins: {i: {"rating": "AA", "details": ""} for i in isins if i.startswith("K")})
    monkeypatch.setattr(market_history, "get_series", lambda *a, **k: [])
    summary = bp.build_universe(TODAY, log=lambda *_: None)
    assert summary["ratings_coverage"] == 1.0          # валютная без рейтинга охват не роняет


# ----------------------------------------------------------------------------------- консилиум 18.11 (вечер), п. 8–10

def _sel_assemble(fx_value: float = 0.0, bonds: float = 400_000.0, invest: float = 150_000.0, **ckw):
    rows = [row(f"C{i}", Y_GSPREADBP=300 + i * 10, Y_EFFECTIVEYIELD=17.0 + i * 0.1) for i in range(6)]
    u = [uni(r) for r in rows]
    fx = fx_row()
    rows.append(fx)
    u.append(fx_uni(fx))
    c = fx_ctx(fx_value, bonds, fx_rate_info={"CNY": {"rate": 12.34, "source": "ЦБ", "date": "2026-11-11"}}, **ckw)
    sel = bp.select(rows, u, c, log=lambda *_: None)
    return sel, c, bp.assemble(sel, invest, c)


def test_p8_fx_yield_is_before_tax_in_text_and_row_and_template():
    sel, c, fin = _sel_assemble()
    p = fin["picks"][0]
    assert p["kind"] == "fx" and "net_yield" not in p                      # после налога не считаем — показываем в валюте до налога
    text = bp.format_text({"basis": "report", "report_date": "2026-11-12"}, fin["picks"], 150_000)
    line = [ln for ln in text.splitlines() if "Вал" in ln][0]
    assert "до налога" in line and "после налога" not in line and "облагается 13%" in line
    html = open("src/templates/index.html", encoding="utf-8").read()
    assert "юанях" in html and "долларах" in html and ", до налога" in html and "в валюте, после налога" not in html and "налог 13%" in html


def test_p9_rate_source_and_date_stored_with_pick():
    sel, c, fin = _sel_assemble()
    p = fin["picks"][0]
    assert p["fx_rate_source"] == "ЦБ" and p["fx_rate_date"] == "2026-11-11"


def test_p9_fresh_fx_rates_only_not_older_than_previous_trading_day(monkeypatch):
    today = TODAY                                   # четверг 12.11 → прошлый торговый день 11.11
    infos = {"CNY": {"rate": 12.3, "source": "биржа", "date": "2026-11-11"},
             "USD": {"rate": 82.0, "source": "ЦБ", "date": "2026-11-10"},          # старше — не годится
             "EUR": None}
    monkeypatch.setattr(mc, "fx_rate", lambda cur: (infos[cur] or {}).get("rate"))
    monkeypatch.setattr(mc, "fx_rate_info", lambda cur: infos[cur])
    logs: list[str] = []
    rates, got = bp.fresh_fx_rates(today, logs.append)
    assert rates == {"CNY": 12.3} and list(got) == ["CNY"]
    assert any("USD устарел" in s_ for s_ in logs)
    # валюта без свежего курса — бумаги в ней не предлагаются
    r = fx_row(unit="USD")
    sel = bp.select([r], [fx_uni(r)], ctx(fx_rates=rates), log=lambda *_: None)
    assert sel["fx"] == [] and "нет курса" in sel["rejected"][0]["note"]


def test_p9_fx_rate_info_keeps_source_and_date(monkeypatch):
    monkeypatch.setattr(mc, "get_currency_rate", lambda cur: (mc._FX_SRC.__setitem__(cur, "ЦБ") or 12.3))
    assert mc.fx_rate("CNY") == 12.3
    info = mc.fx_rate_info("CNY")
    assert info["source"] == "ЦБ" and info["rate"] == 12.3 and len(info["date"]) == 10
    mc.remember_fx_rate("USD", 80.0)
    assert mc.fx_rate_info("USD")["source"] == "биржа" and mc.fx_rate_info("EUR") is None


def test_p9_pad_is_not_counted_as_spent():
    details = {"face_rub": 1000 * 12.34 * 1.01, "facevalue": 1000.0, "fx_rate": 12.34}
    assert bp.pick_face_rub(details) == pytest.approx(1000 * 12.34)                  # без запаса 1%
    assert bp.pick_face_rub({"face_rub": 12_463.4}) == pytest.approx(12_463.4)       # старые строки — как были
    import benefit_book
    assert benefit_book._face_rub({"details": details}) == pytest.approx(1000 * 12.34)
    db.set_state("account", {"cash_rub": 100_000, "report_date": "2026-11-10"})
    ids = db.save_bond_picks([{"run_id": "r1", "kind": "pick", "isin": "FXB", "secid": "FXB", "name": "Вал", "quantity": 2,
                               "price_limit": 95.0, "cost_rub": 12_000, "yield_pct": 7.0, "details": {"kind": "fx", **details, "accrued": 40.0}}])
    db.set_bond_pick_status(ids[0], "bought", 2, 95.0, expect=("shown",))
    spent = bp.bought_since_report("2026-11-10")
    assert spent == pytest.approx(2 * (0.95 * 1000 * 12.34 + 40.0) * 1.001)          # фактическая стоимость, без запаса


def test_p9_cbr_xml_parsed_by_blocks_not_regex():
    xml = ('<?xml version="1.0" encoding="windows-1251"?><ValCurs>'
           '<Valute><CharCode>CNY</CharCode><Nominal>10</Nominal><Name>Юань</Name><Value>123,4000</Value></Valute>'   # нет VunitRate
           '<Valute><CharCode>USD</CharCode><Nominal>1</Nominal><Value>82,4529</Value><VunitRate>82,4529</VunitRate></Valute>'
           '<Valute><CharCode>EUR</CharCode><Nominal>1</Nominal><Value>90,8136</Value></Valute></ValCurs>').encode("cp1251")
    # регулярка «через блоки» взяла бы у юаня курс доллара; разбор по блокам — свой Value/Nominal
    assert mc.parse_cbr_daily(xml, "CNY") == pytest.approx(12.34)
    assert mc.parse_cbr_daily(xml, "USD") == pytest.approx(82.4529)
    assert mc.parse_cbr_daily(xml, "EUR") == pytest.approx(90.8136)
    assert mc.parse_cbr_daily(xml, "GBP") is None


def test_p10_fx_term_explicit_on_all_boards():
    ok = fx_row(MATDATE=(TODAY + timedelta(days=730)).isoformat())
    assert bp.static_reject(ok, TODAY, live=True, allow_fx=True) is None
    for days in (60, 4 * 365):
        far = fx_row(MATDATE=(TODAY + timedelta(days=days)).isoformat())
        assert bp.static_reject(far, TODAY, live=True, allow_fx=True)[0] == "5"
        gov = fx_row("OFZ", BOARDID="TQOB", SECTYPE="3", SECNAME="ОФЗ-ПД 1 01/01/36", FACEVALUE=10_000,
                     MATDATE=(TODAY + timedelta(days=days)).isoformat())
        rej = bp.static_reject(gov, TODAY, live=True, allow_fx=True)
        assert rej and rej[0] == "5" and "валютная" in rej[1]           # ОФЗ в юанях на TQOB — тоже явным фильтром


def test_p10_if_fx_fails_size_a_third_rouble_bond_is_added():
    rows = [row(f"C{i}", Y_GSPREADBP=300 + i * 10, Y_EFFECTIVEYIELD=17.0 + i * 0.1) for i in range(6)]
    u = [uni(r) for r in rows]
    fx = fx_row()
    rows.append(fx)
    u.append(fx_uni(fx))
    c = fx_ctx(0.0, 400_000.0)
    sel = bp.select(rows, u, c, log=lambda *_: None)
    # лот проходит предварительную проверку по room_rub, но общий остаток отрасли его не пускает → size() не прошёл
    sel["fx"][0].update(sector="S", sector_room_rub=1_000.0)
    fin = bp.assemble(sel, 90_000, c)
    kinds = [p["kind"] for p in fin["picks"]]
    assert "fx" not in kinds and len(kinds) == bp.MAX_PICKS               # место не потеряно: три рублёвые бумаги
    sel2, c2, fin2 = _sel_assemble(invest=90_000.0)
    assert [p["kind"] for p in fin2["picks"]].count("fx") == 1 and len(fin2["picks"]) == bp.MAX_PICKS


@pytest.mark.parametrize("kind", ["bond", "eurobond"])
def test_foreign_bond_without_ruble_value_uses_fx_or_reports_missing(monkeypatch, kind):
    item = _fx_item(sec_type=kind, value_rub=None, live_price=None, report_price=88, aci=4)
    monkeypatch.setattr(mc, "fx_rate", lambda _: 85)
    assert mc.position_value(item) == pytest.approx(3 * 0.88 * 100 * 85)
    monkeypatch.setattr(mc, "fx_rate", lambda _: None)
    value = mc.position_value(item)
    assert value == 0
    assert mc.missing_fx_bond_value(item, value)
