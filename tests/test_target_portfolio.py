"""Тесты этапа 4 (целевой портфель): строка только при нарушении. Без сети, нейросетей и Telegram."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

import db
import target_portfolio as tp

NOW = datetime(2026, 11, 13, 12, tzinfo=timezone.utc)
FRESH = (NOW - timedelta(days=3)).isoformat()


@pytest.fixture(autouse=True)
def _safe(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "tp.db")
    import agent_brain

    def _no_llm():
        raise RuntimeError("в тестах настоящая нейросеть запрещена")

    monkeypatch.setattr(agent_brain, "_client", _no_llm)
    import tg_notifier
    monkeypatch.setattr(tg_notifier, "TG_BOT_TOKEN", "")


def pos(name: str, value: float, sec_type: str = "bond", isin: str | None = None, secid: str | None = None) -> dict[str, Any]:
    return {"name": name, "sec_type": sec_type, "isin": isin or f"RU{abs(hash(name)) % 10**10:010d}",
            "secid": secid, "value_rub": value}


def val(p: dict[str, Any]) -> float:
    return p["value_rub"]


def healthy() -> list[dict[str, Any]]:
    """1 млн: 80% облигаций (ОФЗ + 20 компаний по 2% + 2 валютные по 4%), 5% золота, 15% акций по 3%."""
    out = [pos("ОФЗ 26238", 320_000.0)]
    out += [pos(f"Компания{chr(1040 + i)} 1Р1", 20_000.0) for i in range(20)]
    out += [pos("ВалютаА 1Р1", 40_000.0) | {"faceunit": "CNY"},
            pos("ВалютаБ 1Р1", 40_000.0) | {"faceunit": "USD"}]
    out.append(pos("ВИМ Золото", 50_000.0, "etf", secid="GOLD"))
    out += [pos(f"Акция{chr(1040 + i)} ао", 30_000.0, "stock") for i in range(5)]
    return out


def ratings_for(items, rating="AA"):
    return {p["isin"]: {"rating": rating, "updated_at": FRESH} for p in items if tp.is_bond(p)}


def run(items, cash=0.0, shorts=0.0, ratings=None, emitters=None, groups=None, age=3):
    return tp.violations(items, val, cash, shorts, ratings if ratings is not None else ratings_for(items),
                         emitters, groups, NOW, age)


def test_healthy_portfolio_has_no_line():
    assert run(healthy()) == []


def test_issuer_over_limit_stock_and_bond_together():
    items = healthy()
    items.append(pos("Сбербанк ао", 40_000.0, "stock"))
    items.append(pos("Сбер Sb51R", 20_000.0))
    out = run(items, ratings=ratings_for(items))
    assert out == ["Сбербанк 5,7% при пределе 5% от всего счёта (в основном акции)"]


def test_ofz_and_money_fund_never_issuer_violation():
    items = [pos("ОФЗ 26247", 680_000.0), pos("ВТБ Ликвидность", 50_000.0, "stock", secid="LQDT"),
             pos("ВалютаА 1Р1", 35_000.0) | {"faceunit": "CNY"},
             pos("ВалютаБ 1Р1", 35_000.0) | {"faceunit": "USD"},
             pos("ВИМ Золото", 50_000.0, "etf", secid="GOLD"),
             pos("АкцияА ао", 150_000.0 / 2, "stock"), pos("АкцияБ ао", 150_000.0 / 2, "stock")]
    # акции по 7,5% — нарушение эмитента; ОФЗ, фонд и золото — нет
    out = run(items)
    assert out == ["АкцияБ 7,5% (в основном акции), АкцияА 7,5% (в основном акции) при пределе 5% от всего счёта"]


def test_group_by_emitter_id_and_manual_group():
    items = healthy()
    items += [pos("ХолдингА 1Р1", 30_000.0, isin="RU000A1"), pos("ДочкаБ 1Р2", 30_000.0, isin="RU000A2")]
    emitters = {"RU000A1": "111", "RU000A2": "222"}
    out = run(items, ratings=ratings_for(items), emitters=emitters, groups={"111": "Группа Х", "222": "Группа Х"})
    assert any("Группа Х" in t for t in out)
    assert run(items, ratings=ratings_for(items), emitters=emitters) == []  # без группы — по 3% каждый


@pytest.mark.parametrize("rating", ["BBB", None])
def test_site_line_omits_individual_low_or_unrated_bond(monkeypatch, rating):
    import bond_picker

    monkeypatch.setattr(bond_picker, "issuer_sectors", lambda: {})
    items = healthy()
    r = ratings_for(items)
    r[items[1]["isin"]] = {"rating": rating, "updated_at": datetime.now(timezone.utc).isoformat()}
    assert tp.site_line(items, val, 0.0, ratings=r) is None


def _set_bull_regime():
    import calendar_utils as cu
    db.set_state("market_regime", {"regime": "bull", "date": cu.today_msk().isoformat(), "close": 2600.0, "sma50": 2500.0, "diff_pct": 4.0})


def test_active_share_outside_range():
    _set_bull_regime()
    items = [p for p in healthy() if p["sec_type"] != "stock"]  # без акций — 0%
    out = run(items)
    assert out == [
        "активная часть 0,0% при цели 10–20% — докупить фонд EQMX (индекс МосБиржи) примерно на 128 000 ₽ — до 15%",
        "приоритет новых денег (бычий режим): акции/EQMX",
    ]
    items = healthy() + [pos(f"Акция{chr(1060 + i)} ао", 30_000.0, "stock") for i in range(3)]
    assert any(t.startswith("активная часть") for t in run(items))


def test_net_assets_and_spendable_rubles_are_independent_of_short_exposure():
    _set_bull_regime()
    items = [pos("ОФЗ 26238", 945_000.0), pos("Эмитент 1Р1", 55_000.0)]
    out = tp.violations(items, val, 120_000.0, 120_000.0, cash_rub_only=5_000.0)
    assert any("5,5%" in line for line in out)
    assert any("активная часть 0,0%" in line and "EQMX" in line for line in out)
    assert any("валютных облигаций" in line for line in out)


def test_unknown_cash_silences_base_rules():
    items = [pos("ОФЗ 26238", 800_000.0), pos("Валюта 1Р1", 100_000.0) | {"faceunit": "CNY"},
             pos("Плохая 1Р1", 30_000.0)]
    r = ratings_for(items, "BB")
    out = run(items, cash=None, ratings=r)
    assert out == []


def test_position_without_value_silences_base_rules():
    items = healthy()
    items.append(pos("Новая ао", 0.0, "stock"))
    items.append(pos("Ещё ао", 400_000.0, "stock"))
    assert run(items) == []


def test_empty_portfolio_silent():
    assert run([]) == []


def test_site_line_text_and_errors(monkeypatch):
    _set_bull_regime()
    items = [p for p in healthy() if p["sec_type"] != "stock"]
    line = tp.site_line(items, val, 0.0, 0.0, ratings_for(items))
    assert line == (
        "Цель портфеля: активная часть 0,0% при цели 10–20% — докупить фонд EQMX (индекс МосБиржи) примерно на 128 000 ₽ — до 15%;"
        " приоритет новых денег (бычий режим): акции/EQMX."
    )
    assert tp.site_line(healthy(), val, 0.0, 0.0, ratings_for(healthy())) is None

    def boom(_):
        raise ValueError("нет цены")
    assert tp.site_line(items, boom, 0.0) is None


def test_index_page_hides_target_line(monkeypatch):
    import app
    from fastapi.testclient import TestClient
    monkeypatch.setattr(app, "auth_dependency", lambda request: None)
    monkeypatch.setattr(app.target_portfolio, "site_line",
                        lambda *a, **k: "Цель портфеля: активная часть 0,0% при цели 10–20%.")
    monkeypatch.setattr(app.risk, "overview", lambda *a, **k: {"rows": [], "level": "good", "label": "спокойно"})
    client = TestClient(app.app)
    html = client.get("/").text
    assert 'id="target-line"' not in html
    assert "Цель портфеля:" not in html


def test_boundaries_compare_shown_rounded_number():
    # эмитент 5,04% показался бы как «5,0% при пределе 5%» — не нарушение; ровно 20% активной части — тоже
    items = [pos("ОФЗ 26238", 629_600.0), pos("КомпанияА 1Р1", 50_400.0),
             pos("ВалютаА 1Р1", 35_000.0) | {"faceunit": "CNY"},
             pos("ВалютаБ 1Р1", 35_000.0) | {"faceunit": "USD"},
             pos("ВИМ Золото", 50_000.0, "etf", secid="GOLD")]
    items += [pos(f"Акция{chr(1040 + i)} ао", 40_000.0, "stock") for i in range(5)]
    assert run(items) == []
    items[1]["value_rub"] = 50_600.0  # 5,06% → 5,1%
    assert run(items) == ["КомпанияА 5,1% при пределе 5% от всего счёта"]


def test_stock_not_glued_to_ambiguous_issuer_name():
    # акция «Газпром» и облигации двух разных эмитентов, которые тоже зовутся «Газпром…»: не склеиваем
    items = healthy() + [pos("Газпром ао", 30_000.0, "stock"),
                         pos("Газпнф 3Р15R", 30_000.0, isin="RU0GN"), pos("ГазпромК 3P2", 30_000.0, isin="RU0GK")]
    emitters = {"RU0GN": "1", "RU0GK": "2"}
    out = [t for t in run(items, emitters=emitters) if "предел" in t]
    assert out == []


def test_stock_glued_to_single_issuer_with_same_name():
    items = healthy() + [pos("Сбербанк ао", 40_000.0, "stock"), pos("Сбер Sb51R", 20_000.0, isin="RU0SB")]
    out = run(items, emitters={"RU0SB": "77"})
    assert out == ["Сбербанк 5,7% при пределе 5% от всего счёта (в основном акции)"]


@pytest.mark.parametrize("kw", [{"age": 20}, {"age": None}, {"cash": -5_000.0}, {"shorts": None}])
def test_stale_or_incomplete_base_silences_rules_1_and_3(kw):
    items = [p for p in healthy() if p["sec_type"] == "bond"] + [pos("Плохая 1Р1", 70_000.0)]
    r = ratings_for(items)
    r[items[-1]["isin"]] = {"rating": "BB-", "updated_at": FRESH}
    assert run(items, ratings=r, **kw) == []


def test_ofz_without_rating_is_not_counted():
    items = healthy()
    r = ratings_for(items)
    r[items[0]["isin"]] = {"rating": None, "updated_at": FRESH}
    assert run(items, ratings=r) == []


def test_issuer_mostly_stocks_suffix_and_mixed_no_suffix():
    items = healthy() + [pos("Сбербанк ао", 40_000.0, "stock"), pos("Сбер Sb51R", 20_000.0, isin="RU0SB")]
    assert run(items, emitters={"RU0SB": "77"}) == ["Сбербанк 5,7% при пределе 5% от всего счёта (в основном акции)"]
    items = healthy() + [pos("Сбербанк ао", 20_000.0, "stock"), pos("Сбер Sb51R", 40_000.0, isin="RU0SB")]
    assert run(items, emitters={"RU0SB": "77"}) == ["Сбер 5,7% при пределе 5% от всего счёта"]


def test_portfolio_table_rating_mark():
    fresh = {"rating": "BBB", "updated_at": FRESH}
    corp = pos("Компания 001Р-01", 10_000)
    assert tp.rating_mark(corp, fresh, NOW) == "ниже A−"
    assert tp.rating_mark(corp, {"rating": "", "updated_at": FRESH}, NOW) == "без рейтинга"
    assert tp.rating_mark(corp, {"rating": "A-", "updated_at": FRESH}, NOW) is None
    assert tp.rating_mark(corp, {"rating": "BBB", "updated_at": (NOW - timedelta(days=31)).isoformat()}, NOW) is None
    assert tp.rating_mark(corp, {"rating": "что-то", "updated_at": FRESH}, NOW) is None  # не распознан — молчим
    assert tp.rating_mark(corp, None, NOW) is None
    assert tp.rating_mark(pos("ОФЗ 26238", 10_000), {"rating": "", "updated_at": FRESH}, NOW) is None
    assert tp.rating_mark(pos("Сбербанк", 10_000, sec_type="stock"), fresh, NOW) is None


def test_below_aa_minus_total_cap_line():
    items = healthy()                       # облигации 800 тыс., предел 30% = 240 тыс.
    r = ratings_for(items)
    for p in items[1:13]:                   # 12 по 20 тыс. = 240 тыс. (30,0%) — в пределе
        r[p["isin"]] = {"rating": "A", "updated_at": FRESH}
    assert run(items, ratings=r) == []
    r[items[13]["isin"]] = {"rating": "A+", "updated_at": FRESH}   # 260 тыс. = 32,5%
    out = run(items, ratings=r)
    assert len(out) == 1 and out[0].startswith("облигации ниже AA−: 32,5% облигационной части при пределе 30%")


def test_below_aa_state_unknown_rating_policy():
    items = healthy()[:3]
    low, total, corp = tp.below_aa_state(items, [val(p) for p in items], {}, NOW)
    assert (low, total, corp) == (0.0, 360_000.0, 40_000.0)           # рейтинг неизвестен — «Цель» молчит
    low, _, _ = tp.below_aa_state(items, [val(p) for p in items], {}, NOW, unknown_as_low=True)
    assert low == 40_000.0                                             # подбор считает осторожно


def _with_active(active: float, eqmx: float = 0.0):
    """Портфель 1 млн: облигации + активная часть (акции и, если задано, EQMX)."""
    items = [pos(f"Компания{chr(1040 + i)} 1Р1", (1_000_000 - active) / 20, "bond") for i in range(20)]
    if active - eqmx > 0:
        items += [pos(f"Акция{chr(1040 + i)} ао", (active - eqmx) / 4, "stock") for i in range(4)]
    if eqmx:
        items.append(pos("EQMX фонд", eqmx, "etf", secid="EQMX"))
    return items


def test_active_8pct_advises_buying_eqmx():
    # Без подтверждённого бычьего режима EQMX к покупке не предлагается
    assert [t for t in run(_with_active(80_000)) if t.startswith("активная")] == ["активная часть 8,0% при цели 10–20%"]
    _set_bull_regime()
    out = [t for t in run(_with_active(80_000)) if t.startswith("активная")]
    assert out == ["активная часть 8,0% при цели 10–20% — докупить фонд EQMX (индекс МосБиржи) примерно на 70 000 ₽ — до 15%"]


def test_buy_advice_has_minimum_5000():
    _set_bull_regime()
    assert "на 5 000 ₽" in tp._index_fund_advice([], [], 148_000, 1_000_000, True)
    assert "на 50 000 ₽" in tp._index_fund_advice([], [], 99_900, 1_000_000, True)


def test_active_15pct_silent():
    assert [t for t in run(_with_active(150_000)) if t.startswith("активная")] == []


def test_active_25pct_with_eqmx_advises_selling_it():
    out = [t for t in run(_with_active(250_000, eqmx=200_000)) if t.startswith("активная")]
    assert out == ["активная часть 25,0% при цели 10–20% — долю акций снизить продажей EQMX примерно на 100 000 ₽ — до 15%"]


def test_active_25pct_without_or_not_enough_eqmx_keeps_plain_line():
    plain = ["активная часть 25,0% при цели 10–20%"]
    assert [t for t in run(_with_active(250_000)) if t.startswith("активная")] == plain
    assert [t for t in run(_with_active(250_000, eqmx=500)) if t.startswith("активная")] == plain
    partial = ["активная часть 25,0% при цели 10–20% — долю акций снизить продажей доступного EQMX примерно на 50 000 ₽ (для коррекции доли 10–20% отдельные акции не продаём — только EQMX)"]
    assert [t for t in run(_with_active(250_000, eqmx=50_000)) if t.startswith("активная")] == partial


def _set_bear_regime():
    import calendar_utils as cu
    db.set_state("market_regime", {"regime": "bear", "date": cu.today_msk().isoformat(), "close": 2300.0, "sma50": 2500.0, "diff_pct": -8.0})


def test_bear_regime_applies_p2_sell_eqmx_and_blocks_buy():
    _set_bear_regime()
    # Активная часть <10% без EQMX: покупка запрещена
    out = [t for t in run(_with_active(80_000)) if t.startswith("активная")]
    assert out == ["активная часть 8,0% при цели 10–20% — режим рынка медвежий: акции и EQMX не докупаем, новые деньги направляем в облигации"]
    # При >20% и наличии EQMX в bear по политике P2 продаётся весь доступный EQMX (200 000 ₽), не только сверх 15%
    out_sell = [t for t in run(_with_active(250_000, eqmx=200_000)) if t.startswith(("активная", "медвежий"))]
    assert out_sell == [
        "активная часть 25,0% при цели 10–20% — медвежий режим (P2): продать доступный EQMX примерно на 200 000 ₽ (в LQDT или облигации; для P2-выхода из EQMX отдельные акции не продаём)"
    ]


def test_p2_bear_eqmx_sell_across_active_ranges_and_safe_guards():
    # 1) Активная часть внутри 10–20% (15%) и есть EQMX 20 700 ₽ -> violations() советует продать EQMX
    _set_bear_regime()
    items = _with_active(150_000, eqmx=20_700)
    for p in items:
        if tp.is_index_fund(p):
            p["quantity"] = 165.0
            p["isin"] = "RU000A101EJ5"
    out_mid = run(items)
    assert any(
        "медвежий режим (P2): продать доступный EQMX примерно на 20 000 ₽ (в LQDT или облигации; для P2-выхода из EQMX отдельные акции не продаём)" == line
        for line in out_mid
    )
    sell = tp.bear_eqmx_sell(items, val)
    assert sell == {
        "secid": "EQMX",
        "isin": "RU000A101EJ5",
        "name": "EQMX фонд",
        "quantity": 165.0,
        "value_rub": 20_700.0,
        "sell_rub": 20_000,
        "reason": "медвежий режим (P2): перевести EQMX в LQDT / короткие облигации до возврата бычьего режима",
        "replacement": "LQDT или короткие облигации",
    }

    # 2) Активная часть <10% (8%), но есть EQMX 20 000 ₽ -> в bear продаём EQMX
    out_low = run(_with_active(80_000, eqmx=20_000))
    assert any("медвежий режим (P2): продать доступный EQMX примерно на 20 000 ₽" in line for line in out_low)

    # 3) Отдельные акции и GOLD не трогаем; EQMX < 1000 ₽ игнорируется
    only_stocks_gold = _with_active(150_000, eqmx=0) + [pos("ВИМ Золото", 50_000.0, "etf", secid="GOLD")]
    assert tp.bear_eqmx_sell(only_stocks_gold, val) is None
    tiny_eqmx = _with_active(150_000, eqmx=999.0)
    assert tp.bear_eqmx_sell(tiny_eqmx, val) is None

    # 4) card_data включает eqmx_sell только в bear, а сектор акций получает пометку и не ставит status='under' при <10%
    card_bear = tp.card_data(items, val, 0.0, 0.0, ratings=ratings_for(items), now=NOW, report_age_days=3, regime="bear")
    assert card_bear is not None and card_bear["eqmx_sell"] == sell
    bear_stocks = {b["id"]: b for b in card_bear["buckets"]}["stocks"]
    bear_short = {b["id"]: b for b in card_bear["buckets"]}["short"]
    assert bear_stocks["target"] == 0.0 and bear_stocks["target_text"] == "0%"
    bear_money = {b["id"]: b for b in card_bear["buckets"]}["money"]
    assert bear_short["target"] == 20.0 and bear_short["target_text"] == "≥20%"
    assert bear_money["target"] == 10.0 and bear_money["target_text"] == "10% (bear)"
    assert bear_stocks["center_note"] == "bear: EQMX → 0%"
    assert bear_stocks["tooltip_target"] == "в медвежьем цель 0% (EQMX → LQDT/короткие)"
    low_stocks_bear = tp.card_data(_with_active(80_000, eqmx=0), val, 0.0, 0.0, ratings=ratings_for(items), now=NOW, report_age_days=3, regime="bear")
    assert {b["id"]: b for b in low_stocks_bear["buckets"]}["stocks"]["status"] == "ok"
    low_stocks_bull = tp.card_data(_with_active(80_000, eqmx=0), val, 0.0, 0.0, ratings=ratings_for(items), now=NOW, report_age_days=3, regime="bull")
    assert {b["id"]: b for b in low_stocks_bull["buckets"]}["stocks"]["status"] == "under"
    assert "center_note" not in {b["id"]: b for b in low_stocks_bull["buckets"]}["stocks"]
    card_bull = tp.card_data(items, val, 0.0, 0.0, ratings=ratings_for(items), now=NOW, report_age_days=3, regime="bull")
    assert card_bull is not None and card_bull["eqmx_sell"] is None
    assert "center_note" not in {b["id"]: b for b in card_bull["buckets"]}["stocks"]

    # 5) В бычьем режиме и при устаревшем/отсутствующем режиме P2-продажи нет
    _set_bull_regime()
    assert tp.bear_eqmx_sell(items, val) is None
    import calendar_utils as cu
    db.set_state("market_regime", {"regime": "bear", "date": (cu.today_msk() - timedelta(days=15)).isoformat()})
    assert tp.bear_eqmx_sell(items, val) is None
    db.init_db()
    stale_card = tp.site_card(items, val, 0.0, 0.0, ratings=ratings_for(items), report_age_days=3)
    assert stale_card is not None and stale_card["regime"] is None and stale_card["eqmx_sell"] is None
    db.set_state("market_regime", None)
    assert tp.bear_eqmx_sell(items, val) is None

    # 6) Граничные случаи bear_eqmx_sell: пустой портфель, сбой value_fn на посторонней бумаге, NaN/отсутствие quantity
    _set_bear_regime()
    assert tp.bear_eqmx_sell([], val) is None
    eqmx_only = [{"isin": "RU000A101EJ5", "secid": "EQMX", "name": "EQMX ETF", "sec_type": "stock", "value_rub": 15_000.0}]
    mixed = [pos("Акция_сбой", 10_000.0, "stock"), *eqmx_only]
    def only_eqmx_val(p):
        if not tp.is_index_fund(p):
            raise RuntimeError("boom on non-eqmx")
        return p["value_rub"]
    edge = tp.bear_eqmx_sell(mixed, only_eqmx_val)
    assert edge is not None and edge["quantity"] is None and edge["sell_rub"] == 15_000
    assert tp.bear_eqmx_sell(eqmx_only, lambda _: float("nan")) is None


def test_gold_excluded_from_active_and_issuer_and_warns_below_3pct():
    for secid in ("GOLD", "TGLD", "AKGD", "SBGD", "GLDRUB_TOM"):
        assert tp.is_gold({"name": "Фонд", "sec_type": "etf", "secid": secid})
    assert tp.is_gold({"name": "ВИМ Золото", "sec_type": "etf"})
    assert not tp.is_gold({"name": "Южуралзолото 1Р1", "sec_type": "bond", "secid": "UGLD"})

    # Золото 6% при 15% акций: активная часть остаётся 15%, лимит эмитента на фонд золота не срабатывает
    items = healthy() + [pos("ВИМ Золото", 64_000.0, "etf", secid="GOLD")]
    assert run(items, ratings=ratings_for(items)) == []

    # Золото 2% (< 3%) -> предупреждение даже при малых или нулевых свободных деньгах
    items2 = [p for p in healthy() if not tp.is_gold(p)] + [pos("ВИМ Золото", 20_000.0, "etf", secid="GOLD")]
    out = run(items2, cash=20_000.0, ratings=ratings_for(items2))
    assert any("золото 2,0% при цели 5%" in t for t in out)
    assert any("золото 2,1% при цели 5%" in t for t in run(items2, cash=5_000.0, ratings=ratings_for(items2)))
    assert any("золото 2,1% при цели 5%" in t for t in run(items2, cash=0.0, ratings=ratings_for(items2)))


def test_long_ofz_and_defensive_short_rules_and_missing_duration_silence():
    floater = {"name": "ОФЗ 29014", "sec_type": "bond", "isin": "RU000A1", "secid": "SU29014RMFS6", "value_rub": 100_000.0}
    linker = {"name": "ОФЗ 52004", "sec_type": "bond", "isin": "RU000A2", "secid": "SU52004RMFS7", "duration_days": 2000, "value_rub": 300_000.0}
    long_ofz = {"name": "ОФЗ 26238", "sec_type": "bond", "isin": "RU000A3", "secid": "SU26238RMFS4", "duration_days": 2500, "value_rub": 300_000.0}
    short_corp = {"name": "КомпанияА 1Р1", "sec_type": "bond", "isin": "RU000A4", "duration_days": 200, "value_rub": 100_000.0}
    assert tp.is_ofz_floater(floater)
    assert not tp.is_long_ofz_fixed(floater) and not tp.is_long_ofz_fixed(linker)
    assert tp.is_long_ofz_fixed(long_ofz)
    assert tp.is_defensive_short(floater) and tp.is_defensive_short(short_corp) and not tp.is_defensive_short(long_ofz)

    # Длинные ОФЗ 30% (> 25%), а коротких + флоатеров 10% (< 15%)
    items = [
        {"name": "ОФЗ 26238", "sec_type": "bond", "isin": "O1", "secid": "SU26238RMFS4", "duration_days": 2500, "value_rub": 300_000.0},
        {"name": "КорпБуфер 1Р1", "sec_type": "bond", "isin": "C0", "duration_days": 600, "value_rub": 250_000.0},
        {"name": "ОФЗ 29014", "sec_type": "bond", "isin": "O3", "secid": "SU29014RMFS6", "value_rub": 100_000.0},
        *[pos(f"Корп{i} 1Р1", 20_000.0) | {"duration_days": 600} for i in range(10)],
        *[pos(f"Акция{i} ао", 30_000.0, "stock") for i in range(5)],
    ]
    out = run(items, ratings=ratings_for(items))
    assert "длинные ОФЗ 30,0% при пределе 25% — новые деньги в них не направляем" in out
    assert "короткие и флоатеры 10,0% при минимуме 15%" in out

    # Большой свободный кэш идёт в резерв LQDT, а не закрывает дефицит коротких/флоатеров;
    # дефицит защитной корзины закрывает короткая бумага / флоатер или ОФЗ-ИН (при этом ОФЗ-ИН не попадает в длинные ОФЗ)
    out_cash = run(items, cash=80_000.0, ratings=ratings_for(items))
    assert any("короткие и флоатеры" in t for t in out_cash)
    items_with_floater = [*items, pos("ОФЗ 29015", 80_000.0, isin="O4", secid="SU29015RMFS3")]
    out_floater = run(items_with_floater, ratings=ratings_for(items_with_floater))
    assert not any("короткие и флоатеры" in t for t in out_floater)
    items_with_linker = [*items, linker]
    out_linker = run(items_with_linker, ratings=ratings_for(items_with_linker))
    assert not any("короткие и флоатеры" in t for t in out_linker)
    assert not any("длинные ОФЗ" in t for t in out_linker)  # 300k / 1300k = 23.1% <= 25%

    # Без duration_days у всех облигаций оба правила молчат
    no_dur = [{k: v for k, v in p.items() if k != "duration_days"} for p in items]
    out_no_dur = run(no_dur, ratings=ratings_for(no_dur))
    assert not any("длинные ОФЗ" in t or "короткие и флоатеры" in t for t in out_no_dur)


def test_regime_money_priority_line():
    items = [
        {"name": "КорпБаза 1Р1", "sec_type": "bond", "isin": "C_BASE", "duration_days": 700, "value_rub": 600_000.0},
        *[pos(f"Корп{i} 1Р1", 30_000.0) | {"duration_days": 700} for i in range(10)],
        pos("ОФЗ 29014", 80_000.0, isin="O2", secid="SU29014RMFS6"),
    ]
    # active=0%, defensive=(80+20)/1000=10% (<15%, gap=5pp), fx=0% (<7%, gap=10pp), gold=0% (<3%, gap=5pp)
    # Нет режима -> строки приоритета нет
    out_none = run(items, cash=20_000.0, ratings=ratings_for(items))
    assert not any("приоритет новых денег" in t for t in out_none)

    # Медвежий режим: только защитные корзины по убыванию недовеса, без акций/EQMX
    _set_bear_regime()
    out_bear = run(items, cash=20_000.0, ratings=ratings_for(items))
    prio_bear = [t for t in out_bear if t.startswith("приоритет новых денег")]
    assert prio_bear == ["приоритет новых денег (медвежий режим): короткие/флоатеры, валюта, резерв LQDT, золото"]

    # Медвежий режим без недовешенных защитных корзин (20% коротких + 10% LQDT) -> без лишнего шума
    items_def_ok = [
        pos("ОФЗ 29014", 200_000.0, isin="O2", secid="SU29014RMFS6"),
        pos("ВТБ Ликвидность", 100_000.0, "etf", secid="LQDT"),
        {"name": "КорпБаза 1Р1", "sec_type": "bond", "isin": "C_BASE", "duration_days": 700, "value_rub": 550_000.0},
        {"name": "Вал 1Р1", "sec_type": "bond", "isin": "FX1", "faceunit": "CNY", "duration_days": 700, "value_rub": 100_000.0},
        pos("ВИМ Золото", 50_000.0, "etf", secid="GOLD"),
    ]
    out_bear_clean = run(items_def_ok, cash=0.0, ratings=ratings_for(items_def_ok))
    assert not any("приоритет новых денег" in t for t in out_bear_clean)

    # Бычий режим: акции/EQMX идут первыми
    _set_bull_regime()
    out_bull = run(items, cash=20_000.0, ratings=ratings_for(items))
    prio_bull = [t for t in out_bull if t.startswith("приоритет новых денег")]
    assert prio_bull == ["приоритет новых денег (бычий режим): акции/EQMX, валюта, короткие/флоатеры, золото"]

    # Малые или нулевые свободные рубли (< 10 тыс. ₽) -> строка приоритета всё равно видна
    assert any("приоритет новых денег" in t for t in run(items, cash=5_000.0, ratings=ratings_for(items)))
    assert any("приоритет новых денег" in t for t in run(items, cash=0.0, ratings=ratings_for(items)))


def test_is_defensive_short_excludes_zero_duration_and_fx_bonds():
    defaulted = {"name": "ВЕРАТЕК-01", "sec_type": "bond", "isin": "RU000VER", "duration_days": 0.0, "value_rub": 100_000.0}
    euro = {"name": "ЕврХол 3Р03", "sec_type": "eurobond", "isin": "RU000EUR", "faceunit": "USD", "duration_days": 0.0, "value_rub": 100_000.0}
    fx_short = {"name": "ГазКап3P19", "sec_type": "bond", "isin": "RU000GAZ", "faceunit": "CNY", "duration_days": 200.0, "value_rub": 100_000.0}
    rub_short = {"name": "Короткая 1Р1", "sec_type": "bond", "isin": "RU000RUB", "duration_days": 200.0, "value_rub": 100_000.0}
    money = {"name": "ВТБ Ликвидность", "sec_type": "etf", "secid": "LQDT", "isin": "LQDT", "value_rub": 100_000.0}
    floater = {"name": "ОФЗ 29014", "sec_type": "bond", "isin": "SU29014", "secid": "SU29014RMFS6", "duration_days": 0.0, "value_rub": 100_000.0}

    assert not tp.is_defensive_short(defaulted)
    assert not tp.is_defensive_short(euro)
    assert not tp.is_defensive_short(fx_short)
    assert tp.is_defensive_short(rub_short)
    assert tp.is_defensive_short(money)
    assert tp.is_defensive_short(floater)

    # Нулевые заглушки duration_days=0.0 не включают правила длинных ОФЗ и защитной подушки
    only_zero_dur = [
        {**defaulted, "value_rub": 300_000.0},
        {**euro, "value_rub": 100_000.0},
        pos("ОФЗ 26238", 600_000.0),
    ]
    out_zero = run(only_zero_dur, ratings=ratings_for(only_zero_dur))
    assert not any("короткие и флоатеры" in t or "длинные ОФЗ" in t for t in out_zero)

    # Когда есть бумага с duration_days > 0, нулевые и валютные облигации в короткую подушку не засчитываются
    with_pos_dur = [
        defaulted,
        fx_short,
        {"name": "Корп 1Р1", "sec_type": "bond", "isin": "RU000CORP", "duration_days": 700.0, "value_rub": 800_000.0},
    ]
    out_pos = run(with_pos_dur, ratings=ratings_for(with_pos_dur))
    assert "короткие и флоатеры 0,0% при минимуме 15%" in out_pos


def test_zero_cash_shows_fx_gold_and_regime_priority():
    _set_bear_regime()
    items = [
        {"name": "КорпБаза 1Р1", "sec_type": "bond", "isin": "C_BASE", "duration_days": 700, "value_rub": 700_000.0},
        *[pos(f"Корп{i} 1Р1", 30_000.0) | {"duration_days": 700} for i in range(10)],
    ]
    out = tp.violations(items, val, 0.0, 0.0, ratings_for(items), None, None, NOW, 3, cash_rub_only=0.0)
    assert any(t.startswith("валютных облигаций 0,0%") for t in out)
    assert any(t == "золото 0,0% при цели 5%" for t in out)
    assert any(t == "приоритет новых денег (медвежий режим): короткие/флоатеры, резерв LQDT, валюта, золото" for t in out)


def test_card_data_buckets_imbalance_statuses_and_priorities():
    items = [
        {"name": "ОФЗ 26238", "sec_type": "bond", "isin": "O1", "secid": "SU26238RMFS4", "duration_days": 2500, "value_rub": 436_000.0},
        *[pos(f"Корп{chr(1040 + i)} 1Р1", 23_300.0) | {"duration_days": 700} for i in range(10)],
        pos("ОФЗ 29014", 129_000.0, isin="O2", secid="SU29014RMFS6"),
        {"name": "Вал 1Р1", "sec_type": "bond", "isin": "FX1", "faceunit": "CNY", "duration_days": 700, "value_rub": 42_000.0},
        pos("ВИМ Золото", 3_000.0, "etf", secid="GOLD"),
        *[pos(f"Акция{chr(1040 + i)} ао", 27_400.0, "stock") for i in range(5)],
    ]
    # База 1_000_000: short = 129_000/1_000_000 = 12.9% (under), cash 20_000 -> money = 2.0% (under в bear)
    card = tp.card_data(items, val, 20_000.0, 0.0, ratings=ratings_for(items), now=NOW, report_age_days=3, regime="bear")
    assert card is not None
    assert [b["id"] for b in card["buckets"]] == ["stocks", "long_ofz", "corp", "short", "money", "fx", "gold"]
    assert abs(sum(b["fact"] for b in card["buckets"]) - 100.0) <= 0.2
    assert sum(b["target"] for b in card["buckets"]) == 100.0
    by_id = {b["id"]: b for b in card["buckets"]}
    assert by_id["stocks"]["status"] == "ok" and by_id["stocks"]["fact"] == 13.7
    assert by_id["long_ofz"]["status"] == "over" and by_id["long_ofz"]["fact"] == 43.6
    assert by_id["corp"]["status"] == "under" and by_id["corp"]["fact"] == 23.3
    assert by_id["corp"]["target"] == 30.0 and by_id["corp"]["target_text"] == "30%"
    assert by_id["short"]["status"] == "under" and by_id["short"]["fact"] == 12.9
    assert by_id["short"]["target"] == 20.0 and by_id["short"]["target_text"] == "≥20%"
    assert by_id["money"]["status"] == "under" and by_id["money"]["fact"] == 2.0
    assert by_id["money"]["target"] == 10.0 and by_id["money"]["target_text"] == "10% (bear)"
    assert "в медвежьем резерв 10% под вход в EQMX" in by_id["money"]["tooltip_target"]
    assert "сначала на БС" in by_id["money"]["tooltip_target"]
    assert by_id["fx"]["status"] == "under" and by_id["fx"]["fact"] == 4.2
    assert by_id["fx"]["target"] == 10.0 and by_id["fx"]["target_text"] == "10%"
    assert by_id["fx"]["fx_bond_share"] == 5.0
    assert "sub" not in by_id["fx"]
    assert by_id["gold"]["status"] == "under" and by_id["gold"]["fact"] == 0.3
    assert card["imbalance_pp"] == 32.3
    assert card["regime"] == "bear"
    assert card["priority"] == ["Резерв LQDT", "Короткие/флоатеры", "Валюта", "Золото"]
    assert card["priority_hint"] == "акции и длинные ОФЗ на стопе"
    assert card["limits"] == []

    # В бычьем режиме при 14.9% коротких (<15%) статус under_mild
    items_mild = [dict(p) for p in items]
    items_mild[11]["value_rub"] = 149_000.0
    bull_mild = tp.card_data(items_mild, val, 0.0, 0.0, ratings=ratings_for(items_mild), now=NOW, report_age_days=3, regime="bull")
    assert {b["id"]: b for b in bull_mild["buckets"]}["short"]["status"] == "under_mild"

    # Бычий режим при акциях < 10% ставит Акции/EQMX первым; перевес и лимиты работают
    bull_items = [
        {"name": "ОФЗ 26238", "sec_type": "bond", "isin": "O1", "secid": "SU26238RMFS4", "duration_days": 2500, "value_rub": 570_000.0},
        *[pos(f"Корп{chr(1040 + i)} 1Р1", 40_000.0) | {"duration_days": 700} for i in range(9)],
        pos("Сбер Sb51R", 70_000.0, isin="RU0SB") | {"duration_days": 700},
    ]
    r_bull = ratings_for(bull_items)
    for p in bull_items[1:9]:
        r_bull[p["isin"]] = {"rating": "A", "updated_at": FRESH}
    bull_card = tp.card_data(
        bull_items, val, 0.0, 0.0, ratings=r_bull, emitters={"RU0SB": "77"},
        now=NOW, report_age_days=3, sectors={"77": "Финансы"}, regime="bull",
    )
    assert bull_card is not None
    assert bull_card["priority"] == ["Акции/EQMX", "Короткие/флоатеры", "Валюта", "Золото"]
    assert bull_card["priority_hint"] == "длинные ОФЗ выше предела — не докупаем"
    assert any("7,0%" in lim for lim in bull_card["limits"])
    assert any("ниже AA−" in lim for lim in bull_card["limits"])

    # При отсутствии режима приоритет и подсказка пустые
    no_reg = tp.card_data(items, val, 20_000.0, 0.0, ratings=ratings_for(items), now=NOW, report_age_days=3, regime=None)
    assert no_reg is not None and no_reg["regime"] is None and no_reg["priority"] == [] and no_reg["priority_hint"] == ""


@pytest.mark.parametrize("kw", [{"report_age_days": 20}, {"report_age_days": None}, {"cash_rub": None}, {"cash_rub": -100.0}, {"short_value_rub": None}])
def test_card_data_and_site_card_return_none_on_incomplete_or_error(monkeypatch, kw):
    items = healthy()
    assert tp.card_data([], val, 0.0) is None
    assert tp.card_data(items, val, kw.get("cash_rub", 0.0), kw.get("short_value_rub", 0.0),
                        report_age_days=kw.get("report_age_days", 3)) is None
    assert tp.site_card(items, lambda _: (_ for _ in ()).throw(ValueError("boom")), 0.0) is None

    import market_regime
    import bond_picker
    monkeypatch.setattr(bond_picker, "issuer_sectors", lambda: {})
    monkeypatch.setattr(market_regime, "current", lambda: (_ for _ in ()).throw(RuntimeError("no regime")))
    card = tp.site_card(items, val, 0.0, 0.0, ratings=ratings_for(items), report_age_days=3)
    assert card is not None and card["regime"] is None and len(card["buckets"]) == 7


def test_corporate_floater_recognized_in_short_bucket_and_not_corp():
    floater_corp = {
        "name": "Россети 1Р15R",
        "sec_type": "bond",
        "isin": "RU000A10FLT1",
        "secid": "RU000A10FLT1",
        "duration_days": 900,
        "value_rub": 200_000.0,
    }
    fixed_corp = {
        "name": "ГазпромКап 1Р1",
        "sec_type": "bond",
        "isin": "RU000A10FIX1",
        "secid": "RU000A10FIX1",
        "duration_days": 900,
        "value_rub": 300_000.0,
    }
    fx_floater = {
        "name": "ЮаньФлоат 1Р1",
        "sec_type": "bond",
        "isin": "RU000A10FXF1",
        "secid": "RU000A10FXF1",
        "faceunit": "CNY",
        "duration_days": 900,
        "value_rub": 100_000.0,
    }
    flat_card = {"BOND_TYPE": "Облигация с плавающим купоном"}
    nested_cards = {
        "RU000A10FLT1": {"secid": "RU000A10FLT1", "isin": "RU000A10FLT1", "card": flat_card},
        "RU000A10FXF1": {"secid": "RU000A10FXF1", "isin": "RU000A10FXF1", "card": flat_card},
    }

    assert tp.is_bond_floater(floater_corp, flat_card) is True
    assert tp.is_defensive_short(floater_corp, flat_card) is True
    assert tp.is_bond_floater(fixed_corp, {"BOND_TYPE": "Облигация с фиксированным (известным) купоном"}) is False
    assert tp.is_defensive_short(fixed_corp, {"BOND_TYPE": "Облигация с фиксированным (известным) купоном"}) is False
    assert tp.is_bond_floater(fx_floater, flat_card) is False
    assert tp.is_defensive_short(fx_floater, flat_card) is False

    items = [
        {"name": "ОФЗ 26238", "sec_type": "bond", "isin": "O1", "secid": "SU26238RMFS4", "duration_days": 2000, "value_rub": 200_000.0},
        floater_corp,
        fixed_corp,
        fx_floater,
        pos("ВИМ Золото", 50_000.0, "etf", secid="GOLD"),
        *[pos(f"Акция{chr(1040 + i)} ао", 50_000.0, "stock") for i in range(3)],
    ]
    # Без cards корпоративный флоатер считается обычной корп. облигацией (50% corp, 0% short)
    card_no_cards = tp.card_data(items, val, 0.0, 0.0, ratings=ratings_for(items), now=NOW, report_age_days=3)
    by_no_cards = {b["id"]: b for b in card_no_cards["buckets"]}
    assert by_no_cards["short"]["fact"] == 0.0
    assert by_no_cards["corp"]["fact"] == 50.0

    # С cards (в формате db.get_bond_cards()) корпоративный флоатер попадает в short (20%), а не в corp (30%)
    card_with_cards = tp.card_data(items, val, 0.0, 0.0, ratings=ratings_for(items), now=NOW, report_age_days=3, cards=nested_cards)
    by_id = {b["id"]: b for b in card_with_cards["buckets"]}
    assert by_id["short"]["fact"] == 20.0
    assert by_id["corp"]["fact"] == 30.0
    assert by_id["fx"]["fact"] == 10.0

    # И в violations() короткие и флоатеры теперь 20% >= 15% — предупреждения о нехватке нет
    v_with_cards = tp.violations(items, val, 0.0, 0.0, ratings=ratings_for(items), now=NOW, report_age_days=3, cards=nested_cards)
    assert not any("короткие и флоатеры" in t for t in v_with_cards)

    # site_card() автоматически читает карточки из db.get_bond_cards()
    import bond_picker
    db.init_db()
    db.save_bond_card("RU000A10FLT1", "RU000A10FLT1", flat_card)
    sc = tp.site_card(items, val, 0.0, 0.0, ratings=ratings_for(items), report_age_days=3)
    assert sc is not None
    sc_by_id = {b["id"]: b for b in sc["buckets"]}
    assert sc_by_id["short"]["fact"] == 20.0
    assert sc_by_id["corp"]["fact"] == 30.0
    assert bond_picker is not None


def test_fx_long_ofz_not_double_counted_as_rub_long_ofz():
    fx_ofz = {
        "name": "ОФЗ CNY 2030", "sec_type": "bond", "isin": "SU99999CNY1", "secid": "SU99999CNY1",
        "currency": "CNY", "duration_days": 1500, "value_rub": 200_000.0,
    }
    assert tp.is_fx_bond(fx_ofz) is True
    assert tp.is_long_ofz_fixed(fx_ofz) is False
    items = [
        fx_ofz,
        {"name": "ОФЗ 26238", "sec_type": "bond", "isin": "O1", "secid": "SU26238RMFS4", "duration_days": 2000, "value_rub": 200_000.0},
        {"name": "Корп фикс", "sec_type": "bond", "isin": "C1", "secid": "C1", "duration_days": 700, "value_rub": 400_000.0},
        pos("АкцияА ао", 200_000.0, "stock"),
    ]
    card = tp.card_data(items, val, 0.0, 0.0, ratings=ratings_for(items), now=NOW, report_age_days=3)
    by_id = {b["id"]: b for b in card["buckets"]}
    assert by_id["fx"]["fact"] == 20.0
    assert by_id["long_ofz"]["fact"] == 20.0
    assert by_id["corp"]["fact"] == 40.0
    assert sum(b["fact"] for b in card["buckets"]) == pytest.approx(100.0)


def test_card_data_balanced_flag():
    corp_names = ("Альфа", "Бета", "Гамма", "Дельта", "Эпсилон", "Дзета", "Эта", "Тета")
    items = [
        {"name": "EQMX фонд", "sec_type": "stock", "isin": "EQMX", "secid": "EQMX", "value_rub": 150_000.0},
        {"name": "ОФЗ 26238", "sec_type": "bond", "isin": "O1", "secid": "SU26238RMFS4", "duration_days": 2000, "value_rub": 250_000.0},
        {"name": "ОФЗ 29027", "sec_type": "bond", "isin": "O2", "secid": "SU29027RMFS8", "duration_days": 1500, "value_rub": 150_000.0},
        {"name": "СибурUSD", "sec_type": "bond", "isin": "FX1", "secid": "FX1", "faceunit": "USD", "duration_days": 600, "value_rub": 50_000.0},
        {"name": "НоватэкCNY", "sec_type": "bond", "isin": "FX2", "secid": "FX2", "faceunit": "CNY", "duration_days": 600, "value_rub": 50_000.0},
        {"name": "GOLD ETF", "sec_type": "stock", "isin": "G1", "secid": "GOLD", "value_rub": 50_000.0},
    ] + [
        {"name": nm, "sec_type": "bond", "isin": f"C{i}", "secid": f"C{i}", "duration_days": 700, "value_rub": 37_500.0}
        for i, nm in enumerate(corp_names)
    ]
    r = {p["isin"]: {"rating": "AA", "updated_at": NOW.isoformat()} for p in items if p["sec_type"] == "bond"}
    cd = tp.card_data(items, val, 0.0, 0.0, ratings=r, now=NOW, report_age_days=2, regime="bull")
    assert cd is not None
    assert cd["balanced"] is True
    assert cd["imbalance_pp"] == 0.0
    # Отдельные акции >= 500 ₽ в бычьем режиме снимают balanced (твёрдый режим: ядро только EQMX)
    items_stocks = [
        {"name": "Сбербанк", "sec_type": "stock", "isin": "S1", "secid": "S1", "value_rub": 50_000.0},
        {"name": "Лукойл", "sec_type": "stock", "isin": "S2", "secid": "S2", "value_rub": 50_000.0},
        {"name": "ФосАгро", "sec_type": "stock", "isin": "S3", "secid": "S3", "value_rub": 50_000.0},
        *items[1:],
    ]
    cd_stocks = tp.card_data(items_stocks, val, 0.0, 0.0, ratings=r, now=NOW, report_age_days=2, regime="bull")
    assert cd_stocks is not None
    assert cd_stocks["balanced"] is False
    # Перевес длинных ОФЗ (>25%) снимает balanced
    items_over = [dict(p) for p in items]
    items_over[1]["value_rub"] = 450_000.0
    cd_over = tp.card_data(items_over, val, 0.0, 0.0, ratings=r, now=NOW, report_age_days=2, regime="bull")
    assert cd_over is not None
    assert cd_over["balanced"] is False

    # В медвежьем режиме при 0% акций (20% коротких + 10% резерв LQDT) — баланс и нулевой перекос
    items_bear = [
        {"name": "ОФЗ 26238", "sec_type": "bond", "isin": "O1", "secid": "SU26238RMFS4", "duration_days": 2000, "value_rub": 250_000.0},
        {"name": "ОФЗ 29027", "sec_type": "bond", "isin": "O2", "secid": "SU29027RMFS8", "duration_days": 1500, "value_rub": 200_000.0},
        {"name": "ВИМ Ликвидность", "sec_type": "etf", "isin": "M1", "secid": "LQDT", "value_rub": 100_000.0},
        {"name": "СибурUSD", "sec_type": "bond", "isin": "FX1", "secid": "FX1", "faceunit": "USD", "duration_days": 600, "value_rub": 50_000.0},
        {"name": "НоватэкCNY", "sec_type": "bond", "isin": "FX2", "secid": "FX2", "faceunit": "CNY", "duration_days": 600, "value_rub": 50_000.0},
        {"name": "GOLD ETF", "sec_type": "stock", "isin": "G1", "secid": "GOLD", "value_rub": 50_000.0},
    ] + [
        {"name": nm, "sec_type": "bond", "isin": f"C{i}", "secid": f"C{i}", "duration_days": 700, "value_rub": 37_500.0}
        for i, nm in enumerate(corp_names)
    ]
    r_bear = {p["isin"]: {"rating": "AA", "updated_at": NOW.isoformat()} for p in items_bear if p["sec_type"] == "bond"}
    cd_bear = tp.card_data(items_bear, val, 0.0, 0.0, ratings=r_bear, now=NOW, report_age_days=2, regime="bear")
    assert cd_bear is not None
    assert cd_bear["balanced"] is True
    assert cd_bear["imbalance_pp"] == 0.0
    by_id = {b["id"]: b for b in cd_bear["buckets"]}
    assert by_id["stocks"]["fact"] == 0.0 and by_id["stocks"]["target"] == 0.0
    assert by_id["short"]["fact"] == 20.0 and by_id["short"]["target"] == 20.0
    assert by_id["money"]["fact"] == 10.0 and by_id["money"]["target"] == 10.0
    # Даже мелкая отдельная акция >= 500 ₽ в bear снимает balanced
    items_bear_stock = [*items_bear, {"name": "Сбербанк", "sec_type": "stock", "isin": "S1", "secid": "S1", "value_rub": 1_000.0}]
    cd_bear_stock = tp.card_data(items_bear_stock, val, 0.0, 0.0, ratings=r_bear, now=NOW, report_age_days=2, regime="bear")
    assert cd_bear_stock is not None and cd_bear_stock["balanced"] is False


def test_target_buy_suggestions_bull_bear_and_balanced(monkeypatch):
    under_items = [pos("ОФЗ 26238", 1_000_000.0)]

    # Медвежий режим -> LQDT (резерв под EQMX) + GOLD, EQMX не предлагается
    bear_out = tp.target_buy_suggestions(under_items, val, 0.0, 0.0, report_age_days=3, regime="bear")
    assert [r["secid"] for r in bear_out] == ["LQDT", "GOLD"]
    assert bear_out[0] == {
        "secid": "LQDT",
        "name": "ВИМ — Ликвидность (LQDT)",
        "tag": "резерв под EQMX",
        "need_rub": 100_000,
        "current_pct": 0.0,
        "target_pct": 10.0,
        "reason": "денежный фонд 0,0% при резерве 10% под вход в EQMX",
    }
    assert bear_out[1] == {
        "secid": "GOLD",
        "name": "ВИМ — Золото (GOLD)",
        "tag": "страховка",
        "need_rub": 50_000,
        "current_pct": 0.0,
        "target_pct": 5.0,
        "reason": "золото 0,0% при цели 5%",
    }

    # Без режима -> только GOLD
    none_out = tp.target_buy_suggestions(under_items, val, 0.0, 0.0, report_age_days=3, regime=None)
    assert [r["secid"] for r in none_out] == ["GOLD"]

    # Бычий режим при акциях < 10% -> EQMX + GOLD
    bull_out = tp.target_buy_suggestions(under_items, val, 0.0, 0.0, report_age_days=3, regime="bull")
    assert [r["secid"] for r in bull_out] == ["EQMX", "GOLD"]
    assert bull_out[0] == {
        "secid": "EQMX",
        "name": "ВИМ — Индекс МосБиржи (EQMX)",
        "tag": "цель · акции",
        "need_rub": 150_000,
        "current_pct": 0.0,
        "target_pct": 15.0,
        "reason": "акции 0,0% при цели 15% (бычий режим)",
    }
    assert bull_out[1]["need_rub"] == 50_000

    # Сбалансированный портфель -> [] в bull; в bear при 0% денежного фонда предлагает только LQDT
    bal = healthy()
    assert tp.target_buy_suggestions(bal, val, 0.0, 0.0, report_age_days=3, regime="bull") == []
    assert [r["secid"] for r in tp.target_buy_suggestions(bal, val, 0.0, 0.0, report_age_days=3, regime="bear")] == ["LQDT"]
    bal_with_lqdt = [*bal, pos("ВИМ Ликвидность", 150_000.0, "etf", secid="LQDT")]
    assert tp.target_buy_suggestions(bal_with_lqdt, val, 0.0, 0.0, report_age_days=3, regime="bear") == []

    # Устаревший отчёт / неполная база -> []
    assert tp.target_buy_suggestions(under_items, val, 0.0, 0.0, report_age_days=20, regime="bull") == []
    assert tp.target_buy_suggestions(under_items, val, 0.0, 0.0, report_age_days=None, regime="bull") == []
    assert tp.target_buy_suggestions(under_items, val, None, 0.0, report_age_days=3, regime="bull") == []
    assert tp.target_buy_suggestions(under_items, val, 0.0, None, report_age_days=3, regime="bull") == []
    assert tp.target_buy_suggestions([], val, 0.0, 0.0, report_age_days=3, regime="bull") == []

    # site_buy_suggestions: берёт режим из market_regime.current() и не падает при ошибке
    _set_bull_regime()
    assert [r["secid"] for r in tp.site_buy_suggestions(under_items, val, 0.0, 0.0, report_age_days=3)] == ["EQMX", "GOLD"]
    assert tp.site_buy_suggestions(under_items, lambda _: (_ for _ in ()).throw(ValueError("boom")), 0.0) == []


def test_strict_equity_sells_bear_bull_div_rally_and_exclusions(monkeypatch):
    items = [
        {"isin": "RU000EQMX", "secid": "EQMX", "name": "EQMX фонд", "sec_type": "stock", "quantity": 100, "value_rub": 12_500.0},
        {"isin": "RU000SBER", "secid": "SBER", "name": "Сбербанк", "sec_type": "stock", "quantity": 50, "value_rub": 14_000.0},
        {"isin": "RU000SBMX", "secid": "SBMX", "name": "Первая Топ акций", "sec_type": "etf", "quantity": 200, "value_rub": 4_000.0},
        {"isin": "RU000FIVE", "secid": "X5", "name": "ИКС 5", "sec_type": "stock", "quantity": 3, "value_rub": 9_000.0},
        {"isin": "RU000TINY", "secid": "TINY", "name": "Мелочь", "sec_type": "stock", "quantity": 1, "value_rub": 499.0},
        {"isin": "RU000GOLD", "secid": "GOLD", "name": "ВИМ Золото", "sec_type": "etf", "quantity": 1000, "value_rub": 25_000.0},
        {"isin": "RU000LQDT", "secid": "LQDT", "name": "ВИМ Ликвидность", "sec_type": "etf", "quantity": 5000, "value_rub": 50_000.0},
        {"isin": "SU26238RMFS4", "secid": "SU26238RMFS4", "name": "ОФЗ 26238", "sec_type": "bond", "quantity": 20, "value_rub": 15_000.0},
    ]
    rally = {"X5": "2026-12-10"}

    # Bear: продаём EQMX (order 50), div_rally X5 (order 52), SBER и SBMX (order 55 по -value_rub); GOLD, LQDT, ОФЗ и <500 ₽ не трогаем
    bear = tp.strict_equity_sells(items, val, regime="bear", active_div_rally=rally)
    assert [r["secid"] for r in bear] == ["EQMX", "X5", "SBER", "SBMX"]
    assert bear[0]["kind"] == "regime_eqmx" and bear[0]["order"] == 50
    assert bear[0]["reason"] == "медвежий режим (P2): продать EQMX до бычьего режима"
    assert bear[0]["replacement"] == "LQDT или защитные корзины"
    assert bear[1]["kind"] == "strict_equity" and bear[1]["order"] == 52
    assert bear[1]["reason"] == "дивидендное ралли: продать 10.12 до гэпа, обратно не брать"
    assert bear[1]["replacement"] == "LQDT / защитные корзины"
    assert bear[2]["order"] == 55 and bear[2]["reason"] == "медвежий режим · ядро акций только EQMX"
    assert bear[2]["replacement"] == "LQDT / GOLD / валютные облигации (в бычьем — в EQMX)"
    assert bear[3]["secid"] == "SBMX"

    # Bull: EQMX оставляем, остальные акции и SBMX к переводу в EQMX
    bull = tp.strict_equity_sells(items, val, regime="bull", active_div_rally=rally)
    assert [r["secid"] for r in bull] == ["X5", "SBER", "SBMX"]
    assert bull[0]["replacement"] == "EQMX"
    assert "10.12" in bull[0]["reason"]
    assert bull[1]["reason"] == "ядро акций — только EQMX (без налога на дивиденды и одиночного риска)"
    assert bull[1]["replacement"] == "EQMX"

    # Неизвестный/пустой режим -> []
    db.set_state("market_regime", None)
    assert tp.strict_equity_sells(items, val) == []
    assert tp.strict_equity_sells(items, val, regime="sideways") == []

    # _active_div_rally_map фильтрует прошлые и проданные позиции
    import calendar_utils as cu
    from datetime import date
    monkeypatch.setattr(cu, "today_msk", lambda now=None: date(2026, 12, 6))
    db.set_state("div_rally", {
        "positions": {
            "X5:2026-12-11": {"secid": "x5", "sell_day": "2026-12-10"},
            "LKOH:2026-12-05": {"secid": "LKOH", "sell_day": "2026-12-04"},
            "SBER:2026-12-12": {"secid": "SBER", "sell_day": "2026-12-11", "sold": True},
        }
    })
    assert tp._active_div_rally_map() == {"X5": "2026-12-10"}


@pytest.mark.parametrize("key_rate, expected", [
    (None, 25.0),
    (float("nan"), 25.0),
    ("bad", 25.0),
    (8.9, 10.0),
    (7.5, 10.0),
    (9.0, 25.0),
    (14.0, 25.0),
    (16.0, 25.0),
    (16.5, 35.0),
    (21.0, 35.0),
])
def test_long_ofz_target_pct_thresholds(key_rate, expected):
    assert tp.long_ofz_target_pct(key_rate) == expected


@pytest.mark.parametrize("regime", ["bull", "bear"])
@pytest.mark.parametrize("key_rate, expected_ofz", [(8.5, 10.0), (14.0, 25.0), (18.0, 35.0)])
def test_card_data_targets_sum_to_100_across_all_6_combinations(regime, key_rate, expected_ofz):
    items = healthy()
    cd = tp.card_data(items, val, 0.0, 0.0, ratings=ratings_for(items), now=NOW, report_age_days=3,
                      regime=regime, key_rate=key_rate)
    assert cd is not None
    assert len(cd["buckets"]) == 7
    assert sum(b["target"] for b in cd["buckets"]) == pytest.approx(100.0)
    by_id = {b["id"]: b for b in cd["buckets"]}
    assert by_id["long_ofz"]["target"] == expected_ofz
    assert by_id["long_ofz"]["target_text"] == f"≤{expected_ofz:.0f}%"
    assert by_id["long_ofz"]["tooltip_target"].startswith(f"КС {key_rate:g}% → цель {expected_ofz:.0f}% (<9%: 10%, 9–16%: 25%, >16%: 35%)")
    expected_money = 10.0 if regime == "bear" else 0.0
    expected_short = round(100.0 - (0.0 if regime == "bear" else 15.0) - expected_money - expected_ofz - 30.0 - 10.0 - 5.0, 1)
    assert by_id["money"]["target"] == expected_money
    assert by_id["short"]["target"] == expected_short
    assert by_id["short"]["target_text"] == f"≥{expected_short:.0f}%"
    assert by_id["short"]["tooltip_target"] == f"КС {key_rate:g}% → цель {expected_short:.0f}% (короткие <1 г. и флоатеры)"
    if regime == "bear":
        assert by_id["money"]["target_text"] == "10% (bear)"
        assert "резерв 10% под вход в EQMX" in by_id["money"]["tooltip_target"]
    else:
        assert by_id["money"]["target_text"] == "0–5%"
        assert "гибкий запас под идеи" in by_id["money"]["tooltip_target"]


def test_violations_uses_key_rate_and_portfolio_base_for_fx():
    items = [
        {"name": "ОФЗ 26238", "sec_type": "bond", "isin": "O1", "secid": "SU26238RMFS4", "duration_days": 2500, "value_rub": 300_000.0},
        *[pos(f"Корп{i} 1Р1", 30_000.0) | {"duration_days": 700} for i in range(10)],
        {"name": "Вал 1Р1", "sec_type": "bond", "isin": "FX1", "faceunit": "CNY", "duration_days": 700, "value_rub": 50_000.0},
        pos("ОФЗ 29014", 200_000.0, isin="O2", secid="SU29014RMFS6"),
        pos("ВИМ Золото", 50_000.0, "etf", secid="GOLD"),
        *[pos(f"Акция{i} ао", 20_000.0, "stock") for i in range(5)],
    ]
    # Валюта 50k из 1M = 5,0% всего портфеля (<7%) при том что в облигациях это 50/850 = 5,9%, при КС 18% лимит ОФЗ 35% (30% <= 35%)
    out_high = tp.violations(items, val, 0.0, 0.0, ratings_for(items), now=NOW, report_age_days=3, key_rate=18.0)
    assert any("валютных облигаций 5,0% портфеля при цели 10%" in t for t in out_high)
    assert not any("длинные ОФЗ" in t for t in out_high)

    # При КС 8% лимит ОФЗ 10% -> 30% ОФЗ превышает предел
    out_low = tp.violations(items, val, 0.0, 0.0, ratings_for(items), now=NOW, report_age_days=3, key_rate=8.0)
    assert any("длинные ОФЗ 30,0% при пределе 10%" in t for t in out_low)


def test_lqdt_bear_suggestion_thresholds():
    # < 8% в bear -> предлагает LQDT; >= 8% в bear и в bull -> не предлагает; base < 100k -> нет
    items_7 = [
        pos("ОФЗ 26238", 880_000.0),
        pos("ВИМ Ликвидность", 70_000.0, "etf", secid="LQDT"),
        pos("ВИМ Золото", 50_000.0, "etf", secid="GOLD"),
    ]
    out_7 = tp.target_buy_suggestions(items_7, val, 0.0, 0.0, report_age_days=3, regime="bear")
    assert len(out_7) == 1 and out_7[0]["secid"] == "LQDT"
    assert out_7[0]["need_rub"] == 30_000
    assert out_7[0]["current_pct"] == 7.0

    items_8 = [
        pos("ОФЗ 26238", 870_000.0),
        pos("ВИМ Ликвидность", 80_000.0, "etf", secid="LQDT"),
        pos("ВИМ Золото", 50_000.0, "etf", secid="GOLD"),
    ]
    assert tp.target_buy_suggestions(items_8, val, 0.0, 0.0, report_age_days=3, regime="bear") == []
    items_7_with_eqmx = [
        pos("ОФЗ 26238", 730_000.0),
        pos("EQMX фонд", 150_000.0, "etf", secid="EQMX"),
        pos("ВИМ Ликвидность", 70_000.0, "etf", secid="LQDT"),
        pos("ВИМ Золото", 50_000.0, "etf", secid="GOLD"),
    ]
    assert tp.target_buy_suggestions(items_7_with_eqmx, val, 0.0, 0.0, report_age_days=3, regime="bull") == []
    assert [r["secid"] for r in tp.target_buy_suggestions(items_7, val, 0.0, 0.0, report_age_days=3, regime="bull")] == ["EQMX"]
    assert tp.target_buy_suggestions([pos("ОФЗ 26238", 80_000.0)], val, 0.0, 0.0, report_age_days=3, regime="bear") == []


def test_excess_long_ofz_sells_thresholds_priority_partial_and_site_wrapper():
    def ofz(secid: str, value_rub: float, qty: int, ytm: float, dur: int = 2000) -> dict[str, Any]:
        return {
            "isin": secid, "secid": secid, "name": f"ОФЗ {secid[2:7]}", "sec_type": "bond",
            "quantity": qty, "duration_days": dur, "ytm": ytm, "value_rub": value_rub,
        }

    # 1) Перевес <= 5 п.п. (30% при цели 25% -> +5.0 п.п.) -> молчим
    port_5 = [
        ofz("SU26238RMFS4", 300_000.0, 500, 14.2),
        pos("Корп 1Р1", 700_000.0) | {"duration_days": 500},
    ]
    assert tp.excess_long_ofz_sells(port_5, val, 0.0, key_rate=16.0, snapshot_pnl={"SU26238RMFS4": -20_000.0}) == []

    # 2) Перевес +5..+10 п.п. (+8 п.п., 33% при цели 25%): продаём только убыточные, прибыльные не трогаем
    port_8 = [
        ofz("SU26238RMFS4", 165_000.0, 275, 14.0),   # прибыль -> не продаём при +8 п.п.
        ofz("SU26243RMFS4", 165_000.0, 200, 15.0),   # убыток -> продаём
        pos("Корп 1Р1", 670_000.0) | {"duration_days": 500},
    ]
    assert tp.excess_long_ofz_sells(port_8, val, 0.0, key_rate=16.0, snapshot_pnl={"SU26238RMFS4": 5_000.0, "SU26243RMFS4": 3_000.0}) == []
    loss_only = tp.excess_long_ofz_sells(port_8, val, 0.0, key_rate=16.0, snapshot_pnl={"SU26238RMFS4": 5_000.0, "SU26243RMFS4": -12_000.0})
    assert len(loss_only) == 1
    assert loss_only[0]["secid"] == "SU26243RMFS4"
    assert loss_only[0]["quantity"] == 97   # excess 80k / unit 825 = 96.97 -> 97 шт.
    assert loss_only[0]["reason"] == "перевес ОФЗ 33,0% при цели 25% (КС 16%), в минусе (без НДФЛ)"
    assert loss_only[0]["kind"] == "excess_ofz" and loss_only[0]["order"] == 60
    assert loss_only[0]["rating"] == "ОФЗ" and loss_only[0]["yield_pct"] == 15.0

    # 3) Перевес > 10 п.п. (+16.5 п.п., 41.5% при цели 25%): приоритет убыточных, затем по мин. YTM, частичная продажа последнего выпуска
    port_many = [
        ofz("SU26240RMFS0", 78_000.0, 100, 15.5, 2100),   # +5k (высокий YTM, в плюсе)
        ofz("SU26238RMFS4", 60_000.0, 100, 14.0, 2500),   # -8k (убыточная -> 1-я)
        ofz("SU26241RMFS8", 75_000.0, 100, 14.3, 1800),   # +2k (низкий YTM -> 2-я)
        ofz("SU26244RMFS2", 72_000.0, 100, 14.6, 1700),   # +1k (3-я, частичная)
        ofz("SU26247RMFS5", 130_000.0, 150, 15.8, 2200),  # не дойдёт
        pos("Корп 1Р1", 585_000.0) | {"duration_days": 500},
    ]
    # total long = 415k (41.5%), target = 25% (250k), excess = 165k
    pnl = {"SU26238RMFS4": -8_000.0, "SU26240RMFS0": 5_000.0, "SU26241RMFS8": 2_000.0, "SU26244RMFS2": 1_000.0}
    hard = tp.excess_long_ofz_sells(port_many, val, 0.0, key_rate=16.0, snapshot_pnl=pnl)
    assert [s["secid"] for s in hard] == ["SU26238RMFS4", "SU26241RMFS8", "SU26244RMFS2"]
    assert hard[0]["quantity"] == 100 and hard[0]["value_rub"] == 60_000.0
    assert hard[1]["quantity"] == 100 and hard[1]["value_rub"] == 75_000.0
    # Остаток 165 - 60 - 75 = 30k; третья бумага 72k (> 30k + 15k) -> 30k / 720 = 42 шт.
    assert hard[2]["quantity"] == 42 and hard[2]["value_rub"] == pytest.approx(42 * 720.0)
    assert "в минусе (без НДФЛ)" in hard[0]["reason"]
    assert "в минусе" not in hard[1]["reason"]

    # 4) Граничный случай: один выпуск 100 шт. (100k из 200k = 50% при цели 25% -> продаёт 50 шт.)
    single = [
        ofz("SU26238RMFS4", 100_000.0, 100, 14.5),
        pos("Корп 1Р1", 100_000.0) | {"duration_days": 500},
    ]
    one_sell = tp.excess_long_ofz_sells(single, val, 0.0, key_rate=16.0)
    assert len(one_sell) == 1 and one_sell[0]["quantity"] == 50 and one_sell[0]["value_rub"] == 50_000.0

    # 5) site_excess_long_ofz_sells читает entry_prices_snapshot и не падает при сбоях
    db.init_db()
    db.set_state("key_rate_cbr", {"rate": 16.0})
    db.set_state("entry_prices_snapshot", {
        "as_of": "2026-12-04",
        "positions": [
            {"isin": "SU26238RMFS4", "secid": "SU26238RMFS4", "qty": 275.0, "cost_rub": 150_000.0},
            {"isin": "SU26243RMFS4", "secid": "SU26243RMFS4", "qty": 100.0, "cost_rub": 95_000.0},  # cur 200 шт. за 165k -> cost 190k -> -25k
        ],
    })
    site_out = tp.site_excess_long_ofz_sells(port_8, val, 0.0, 0.0, report_age_days=2)
    assert len(site_out) == 1 and site_out[0]["secid"] == "SU26243RMFS4"
    assert "в минусе (без НДФЛ)" in site_out[0]["reason"]
    assert tp.site_excess_long_ofz_sells(port_8, lambda _: (_ for _ in ()).throw(ValueError("boom")), 0.0) == []

    # 6) Дробные количества (0 < qty < 1 и 1.6), NaN и фильтр отношения количеств [0.2, 5.0] + avg_price_rub
    frac_port = [
        ofz("SU26238RMFS4", 200_000.0, 0.4, 14.0),   # < 1 шт. и крупнее остатка -> не выдумать sell_qty = 1
        ofz("SU26243RMFS4", 250_000.0, 1.6, 14.5),   # floor(1.6) = 1 шт., никогда не округлять до 2
        pos("Корп 1Р1", 550_000.0) | {"duration_days": 500},
    ]
    frac_out = tp.excess_long_ofz_sells(frac_port, val, 0.0, key_rate=16.0)
    assert len(frac_out) == 1 and frac_out[0]["secid"] == "SU26243RMFS4" and frac_out[0]["quantity"] == 1
    nan_qty_port = [
        ofz("SU26238RMFS4", 450_000.0, float("nan"), 14.0),
        pos("Корп 1Р1", 550_000.0) | {"duration_days": 500},
    ]
    assert tp.excess_long_ofz_sells(nan_qty_port, val, 0.0, key_rate=16.0) == []

    snap_avg = {
        "positions": [
            {"isin": "SU26238RMFS4", "secid": "SU26238RMFS4", "qty": 100.0, "avg_price_rub": 1100.0},  # cur 100 шт за 90k -> -20k
            {"isin": "SU26243RMFS4", "secid": "SU26243RMFS4", "qty": 10.0, "cost_rub": 50_000.0},       # ratio 100/10=10 -> вне [0.2, 5.0]
        ],
    }
    pnl_res = tp._snapshot_pnl_map(
        [ofz("SU26238RMFS4", 90_000.0, 100, 14.0), ofz("SU26243RMFS4", 40_000.0, 100, 14.5)],
        val,
        snap_avg,
    )
    assert pnl_res["SU26238RMFS4"] == pytest.approx(-20_000.0)
    assert "SU26243RMFS4" not in pnl_res


def test_short_target_consistent_across_violations_and_card_data():
    _set_bear_regime()
    corp_names = ("Альфа", "Бета", "Гамма", "Дельта", "Эпсилон", "Дзета", "Эта", "Тета", "Иота", "Каппа")
    items = [
        {"name": "ОФЗ 26238", "sec_type": "bond", "isin": "O1", "secid": "SU26238RMFS4", "duration_days": 2000, "value_rub": 200_000.0},
        *[pos(f"{nm} 1Р1", 40_000.0) | {"duration_days": 700} for nm in corp_names],
        {"name": "Вал 1Р1", "sec_type": "bond", "isin": "FX1", "faceunit": "CNY", "duration_days": 700, "value_rub": 100_000.0},
        pos("ВИМ Золото", 50_000.0, "etf", secid="GOLD"),
        pos("ОФЗ 29014", 100_000.0, isin="O2", secid="SU29014RMFS6"),
        pos("ВТБ Ликвидность", 150_000.0, "etf", secid="LQDT"),
    ]
    # В bear при КС=14% (цель коротких 20%, LQDT 10%) на базе 900k -> short 11.1%, money 5.6%
    items_both = items[:-1] + [pos("ВТБ Ликвидность", 50_000.0, "etf", secid="LQDT")]
    v_bear = tp.violations(items_both, val, 0.0, 0.0, ratings_for(items_both), None, None, NOW, 3, key_rate=14.0)
    assert any("короткие и флоатеры 11,1% при минимуме 20%" in t for t in v_bear)
    assert any("резерв LQDT 5,6% при цели 10%" in t for t in v_bear)
    assert any("резерв LQDT" in t and "короткие/флоатеры" in t for t in v_bear)
    # При КС=18% в bull цель длинных ОФЗ 35%, цель коротких = 5%, факт 10% -> ок и нет в priority
    import calendar_utils as cu
    db.set_state("market_regime", {"regime": "bull", "date": cu.today_msk().isoformat(), "close": 2600.0, "sma50": 2500.0, "diff_pct": 4.0})
    items_bull = [
        {"name": "ОФЗ 26238", "sec_type": "bond", "isin": "O1", "secid": "SU26238RMFS4", "duration_days": 2000, "value_rub": 350_000.0},
        *[pos(f"{nm} 1Р1", 30_000.0) | {"duration_days": 700} for nm in corp_names],
        {"name": "ВалА 1Р1", "sec_type": "bond", "isin": "FX1", "faceunit": "CNY", "duration_days": 700, "value_rub": 50_000.0},
        {"name": "ВалБ 1Р1", "sec_type": "bond", "isin": "FX2", "faceunit": "USD", "duration_days": 700, "value_rub": 50_000.0},
        pos("ВИМ Золото", 50_000.0, "etf", secid="GOLD"),
        pos("EQMX фонд", 150_000.0, "stock", secid="EQMX", isin="EQMX"),
        pos("ОФЗ 29014", 50_000.0, isin="O2", secid="SU29014RMFS6"),
    ]
    cd = tp.card_data(items_bull, val, 0.0, 0.0, ratings=ratings_for(items_bull), now=NOW, report_age_days=3, regime="bull", key_rate=18.0)
    assert cd is not None and cd["balanced"] is True and cd["priority"] == []


def test_excess_long_ofz_sells_duration_cap_and_low_rate():
    # 1) При ModD > 5.0 (и КС=16%) сначала режем сверхдлинную 26238 (ModD ~6.0), пока остаток не станет <= 5.0
    port = [
        {"isin": "SU26238RMFS4", "secid": "SU26238RMFS4", "name": "ОФЗ 26238", "sec_type": "bond",
         "quantity": 260, "duration_days": 2557, "ytm": 16.68, "live_price": 50.2, "coupon_rate": 7.1, "value_rub": 160_000.0},
        {"isin": "SU26243RMFS4", "secid": "SU26243RMFS4", "name": "ОФЗ 26243", "sec_type": "bond",
         "quantity": 200, "duration_days": 2226, "ytm": 17.06, "live_price": 66.4, "coupon_rate": 9.8, "value_rub": 140_000.0},
        {"isin": "SU26252RMFS5", "secid": "SU26252RMFS5", "name": "ОФЗ 26252", "sec_type": "bond",
         "quantity": 180, "duration_days": 1640, "ytm": 16.80, "live_price": 86.0, "coupon_rate": 12.5, "value_rub": 150_000.0},
        pos("Корп 1Р1", 550_000.0) | {"duration_days": 500},
    ]
    # total long = 450k (45%), target 25% (250k) -> excess 200k. Weighted ModD = 5.04 > 5.0 -> 26238 уходит первой!
    sells = tp.excess_long_ofz_sells(port, val, 0.0, key_rate=16.0)
    assert sells
    assert sells[0]["secid"] == "SU26238RMFS4"
    assert "ModD > 5" in sells[0]["reason"]
    assert sells[0]["mod_dur"] > 5.9

    # 2) При КС < 9% даже при ModD <= 5.0 режем самую длинную дюрацию
    port_low = [
        {"isin": "SU26244RMFS2", "secid": "SU26244RMFS2", "name": "ОФЗ 26244", "sec_type": "bond",
         "quantity": 150, "duration_days": 1500, "ytm": 8.5, "live_price": 98.0, "coupon_rate": 11.25, "value_rub": 150_000.0},
        {"isin": "SU26243RMFS4", "secid": "SU26243RMFS4", "name": "ОФЗ 26243", "sec_type": "bond",
         "quantity": 150, "duration_days": 2100, "ytm": 9.0, "live_price": 99.0, "coupon_rate": 9.8, "value_rub": 150_000.0},
        pos("Корп 1Р1", 700_000.0) | {"duration_days": 500},
    ]
    sells_low = tp.excess_long_ofz_sells(port_low, val, 0.0, key_rate=8.0)
    assert sells_low
    assert sells_low[0]["secid"] == "SU26243RMFS4"
    assert "низкая КС" in sells_low[0]["reason"]

    # 3) При КС=16% и ModD <= 5.0 у всех -> побеждает сценарный скор (продаётся слабая, высокая остаётся)
    port_ok_dur = [
        {"isin": "SU26252RMFS5", "secid": "SU26252RMFS5", "name": "ОФЗ 26252", "sec_type": "bond",
         "quantity": 200, "duration_days": 1640, "ytm": 16.5, "live_price": 86.0, "coupon_rate": 13.0, "value_rub": 200_000.0},
        {"isin": "SU26245RMFS9", "secid": "SU26245RMFS9", "name": "ОФЗ 26245", "sec_type": "bond",
         "quantity": 200, "duration_days": 1850, "ytm": 17.2, "live_price": 80.0, "coupon_rate": 12.0, "value_rub": 200_000.0},
        pos("Корп 1Р1", 600_000.0) | {"duration_days": 500},
    ]
    sells_ok = tp.excess_long_ofz_sells(port_ok_dur, val, 0.0, key_rate=16.0)
    assert len(sells_ok) == 1 and sells_ok[0]["secid"] == "SU26252RMFS5"


def test_bear_balanced_consistency_for_small_eqmx_and_cash_only_reserve():
    corp_names = ["Газпром", "Лукойл", "РЖД", "ВЭБ", "Сбер", "МТС", "Яндекс", "Росатом", "НЛМК", "Фосагро"]
    base_items = [
        {"name": "ОФЗ 26238", "sec_type": "bond", "isin": "O1", "secid": "SU26238RMFS4", "duration_days": 2000, "value_rub": 250_000.0},
        *[pos(f"{nm} 1Р1", 30_000.0) | {"duration_days": 700} for nm in corp_names],
        {"name": "ВалА 1Р1", "sec_type": "bond", "isin": "FX1", "faceunit": "CNY", "duration_days": 700, "value_rub": 50_000.0},
        {"name": "ВалБ 1Р1", "sec_type": "bond", "isin": "FX2", "faceunit": "USD", "duration_days": 700, "value_rub": 50_000.0},
        pos("ВИМ Золото", 50_000.0, "etf", secid="GOLD"),
        pos("ОФЗ 29014", 200_000.0, isin="O2", secid="SU29014RMFS6"),
    ]
    # 1) В bear 10% лежат в LQDT + мелкий хвост EQMX (700 ₽ < 1000 ₽) не продаётся и не ломает balanced
    items_with_lqdt = [*base_items, pos("ВИМ Ликвидность", 100_000.0, "etf", secid="LQDT"), pos("EQMX", 700.0, "stock", secid="EQMX", isin="EQMX")]
    cd_ok = tp.card_data(items_with_lqdt, val, 0.0, 0.0, ratings=ratings_for(items_with_lqdt), now=NOW, report_age_days=3, regime="bear", key_rate=16.0)
    assert cd_ok is not None and cd_ok["eqmx_sell"] is None and cd_ok["balanced"] is True

    # 2) В bear 10% лежат свободным кэшем (0% LQDT) -> есть совет докупить LQDT, поэтому balanced=False
    cd_cash = tp.card_data(base_items, val, 100_000.0, 0.0, ratings=ratings_for(base_items), now=NOW, report_age_days=3, regime="bear", key_rate=16.0)
    buys = tp.target_buy_suggestions(base_items, val, 100_000.0, 0.0, regime="bear")
    assert any(b["secid"] == "LQDT" for b in buys)
    assert cd_cash is not None and cd_cash["balanced"] is False


def test_key_rate_hysteresis_and_seven_buckets_sum():
    # Без prev_band — стандартные границы 9% и 16%
    assert tp.long_ofz_rate_band(8.9) == "low"
    assert tp.long_ofz_rate_band(9.0) == "mid"
    assert tp.long_ofz_rate_band(16.0) == "mid"
    assert tp.long_ofz_rate_band(16.1) == "high"
    # Гистерезис ±0.5 п.п. удерживает прежнюю ступень на границе
    assert tp.long_ofz_rate_band(9.4, prev_band="low") == "low"
    assert tp.long_ofz_rate_band(9.5, prev_band="low") == "mid"
    assert tp.long_ofz_rate_band(8.5, prev_band="mid") == "mid"
    assert tp.long_ofz_rate_band(8.49, prev_band="mid") == "low"
    assert tp.long_ofz_rate_band(16.5, prev_band="mid") == "mid"
    assert tp.long_ofz_rate_band(16.51, prev_band="mid") == "high"
    assert tp.long_ofz_rate_band(15.6, prev_band="high") == "high"
    assert tp.long_ofz_rate_band(15.5, prev_band="high") == "mid"
    # Сумма 7 корзин строго 100.0% для любой комбинации (regime, band)
    for reg in ("bull", "bear"):
        for band, kr in (("low", 8.0), ("mid", 12.0), ("high", 18.0)):
            stocks = 0.0 if reg == "bear" else tp.ACTIVE_TARGET_PCT
            money = tp.money_target_pct(reg)
            ofz = tp.long_ofz_target_pct(kr, prev_band=band)
            short = tp.short_target_pct(reg, kr, prev_band=band)
            total = stocks + money + ofz + tp.CORP_TARGET_PCT + short + tp.FX_TARGET_PCT + tp.GOLD_TARGET_PCT
            assert total == pytest.approx(100.0)


def test_bull_lqdt_switch_sells_and_fund_reserve():
    port = [
        pos("ВИМ Ликвидность", 150_000.0, "etf", secid="LQDT", isin="LQDT") | {"quantity": 100_000},
        pos("Корп 1Р1", 850_000.0) | {"duration_days": 500},
    ]
    # В bear перекладки нет
    assert tp.bull_lqdt_switch_sells(port, val, 0.0, regime="bear") == []
    # В bull: акции 0% < 15% (150k) -> переложить весь LQDT (150k) в EQMX
    sw = tp.bull_lqdt_switch_sells(port, val, 0.0, regime="bull")
    assert len(sw) == 1 and sw[0]["secid"] == "LQDT" and sw[0]["value_rub"] == pytest.approx(150_000.0)
    assert "EQMX" in sw[0]["replacement"]
    # base = 1_100_000 -> EQMX need = 165k (покрыто 150k LQDT -> остаток 15k) + GOLD need = 55k -> 70k
    reserve = tp.target_fund_reserve_rub(port, val, 100_000.0, regime="bull")
    assert reserve == pytest.approx(70_000.0)


def test_ldv_protection_in_strict_equity_and_excess_ofz_sells():
    # 1) Отдельная прибыльная акция с <= 6 мес. до ЛДВ пропускается; убыточная — продаётся; EQMX в bear — с предупреждением
    port_eq = [
        pos("Сбер", 50_000.0, "stock", secid="SBER", isin="RU000SBER"),
        pos("Полюс", 40_000.0, "stock", secid="PLZL", isin="RU000PLZL"),
        pos("EQMX", 30_000.0, "stock", secid="EQMX", isin="RU000EQMX"),
    ]
    ldv_marks = {
        "RU000SBER": {"protected": True, "label": "ЛДВ с 03.2027"},
        "RU000PLZL": {"protected": True, "label": "ЛДВ с 03.2027"},
        "RU000EQMX": {"protected": True, "label": "ЛДВ с 02.2027"},
    }
    snap_pnl = {"RU000SBER": 10_000.0, "RU000PLZL": -5_000.0, "RU000EQMX": 3_000.0}
    sells = tp.strict_equity_sells(port_eq, val, regime="bear", ldv_marks=ldv_marks, snapshot_pnl=snap_pnl)
    secids = [s["secid"] for s in sells]
    assert "SBER" not in secids  # прибыльная с защитой ЛДВ пропущена
    assert "PLZL" in secids      # убыточная продаётся
    unknown = tp.strict_equity_sells(port_eq, val, regime="bull", ldv_marks=ldv_marks, snapshot_pnl=None)
    assert [s["secid"] for s in unknown] == []  # без цены входа добровольную продажу не показываем
    rally = tp.strict_equity_sells(
        port_eq, val, regime="bull", ldv_marks=ldv_marks, snapshot_pnl=None,
        active_div_rally={"SBER": "2026-12-20"},
    )
    assert [s["secid"] for s in rally] == ["SBER"]
    eqmx_row = next(s for s in sells if s["secid"] == "EQMX")
    assert "⚠️" in eqmx_row["reason"] and "ЛДВ" in eqmx_row["reason"]

    # 2) excess_long_ofz_sells при перевесе > +10 п.п.: прибыльную ОФЗ с защитой ЛДВ не режет, убыточную — режет
    port_ofz = [
        {"isin": "RU000OFZ1", "secid": "SU26238RMFS4", "name": "ОФЗ 26238", "sec_type": "bond",
         "quantity": 300, "duration_days": 2200, "ytm": 16.5, "live_price": 60.0, "coupon_rate": 7.1, "value_rub": 250_000.0},
        {"isin": "RU000OFZ2", "secid": "SU26243RMFS4", "name": "ОФЗ 26243", "sec_type": "bond",
         "quantity": 250, "duration_days": 2000, "ytm": 16.8, "live_price": 70.0, "coupon_rate": 9.8, "value_rub": 200_000.0},
        pos("Корп 1Р1", 550_000.0) | {"duration_days": 500},
    ]
    ofz_ldv = {"RU000OFZ1": {"protected": True, "label": "ЛДВ с 03.2027"}}
    ofz_sells = tp.excess_long_ofz_sells(
        port_ofz, val, 0.0, key_rate=16.0,
        snapshot_pnl={"RU000OFZ1": 20_000.0, "RU000OFZ2": 5_000.0},
        ldv_marks=ofz_ldv,
    )
    assert len(ofz_sells) == 1 and ofz_sells[0]["secid"] == "SU26243RMFS4"


def test_bond_bucket_gaps_exact_math():
    port = [
        {"name": "ОФЗ 26238", "sec_type": "bond", "isin": "O1", "secid": "SU26238RMFS4", "duration_days": 2000, "value_rub": 100_000.0},
        pos("Корп 1Р1", 400_000.0) | {"duration_days": 700},
        {"name": "ВалА 1Р1", "sec_type": "bond", "isin": "FX1", "faceunit": "CNY", "duration_days": 700, "value_rub": 50_000.0},
        pos("ОФЗ 29014", 50_000.0, isin="O2", secid="SU29014RMFS6"),
        pos("EQMX", 150_000.0, "stock", secid="EQMX", isin="EQMX"),
        pos("GOLD", 50_000.0, "etf", secid="GOLD"),
    ]
    # sum(values) = 800k + cash 200k = pie_base 1_000_000; bull + КС 16% -> long_ofz 250k, corp 300k, short 150k, fx 100k
    gaps = tp.bond_bucket_gaps(port, [val(p) for p in port], 200_000.0, 0.0, regime="bull", key_rate=16.0)
    assert gaps == {
        "long_ofz": pytest.approx(150_000.0),
        "corp": pytest.approx(-100_000.0),
        "short": pytest.approx(100_000.0),
        "fx": pytest.approx(50_000.0),
    }


def test_rebalance_budget_all_cases_and_invariant():
    from datetime import date
    base_port = [
        pos("Корп 1Р1", 800_000.0) | {"duration_days": 600},
        pos("GOLD", 50_000.0, "etf", secid="GOLD"),
    ]
    # 1) Весь свободный кэш запаркован в LQDT (cash=0, LQDT=240k при цели bear 10% = 109_000 + гибкий буфер 2% = 21_800 → пол 130_800 → избыток 109_200)
    p1 = [*base_port, pos("ВИМ Ликвидность", 240_000.0, "etf", secid="LQDT", isin="LQDT")]
    b1 = tp.rebalance_budget(p1, [val(x) for x in p1], 0.0, 0.0, regime="bear", today=date(2026, 12, 7))
    assert b1["lqdt_val_rub"] == pytest.approx(240_000.0)
    assert b1["target_lqdt_rub"] == pytest.approx(109_000.0)
    assert b1["lqdt_sell_floor_rub"] == pytest.approx(130_800.0)
    assert b1["reserve_need_from_cash_rub"] == 0.0
    assert b1["cash_avail_rub"] == 0.0
    assert b1["lqdt_excess_gross_rub"] == pytest.approx(109_200.0)
    assert b1["lqdt_fee_pct"] == 0.0
    assert b1["total_avail_rub"] == pytest.approx(109_200.0)

    # 2) В 2027 году учитывается комиссия 0.1% на продажу LQDT
    b1_2027 = tp.rebalance_budget(p1, [val(x) for x in p1], 0.0, 0.0, regime="bear", today=date(2027, 1, 15))
    assert b1_2027["lqdt_fee_pct"] == pytest.approx(0.1)
    assert b1_2027["lqdt_excess_net_rub"] == pytest.approx(109_200.0 * 0.999)

    # 3) 80k LQDT (<8%) + 160k кэш при цели bear 109k -> кэш сначала добивает резерв 29k, остаток 131k доступен
    p3_short = [*base_port, pos("ВИМ Ликвидность", 80_000.0, "etf", secid="LQDT", isin="LQDT")]
    b3 = tp.rebalance_budget(p3_short, [val(x) for x in p3_short], 160_000.0, 0.0, regime="bear", today=date(2026, 12, 7))
    assert b3["reserve_need_from_cash_rub"] == pytest.approx(29_000.0)
    assert b3["cash_avail_rub"] == pytest.approx(131_000.0)
    assert b3["lqdt_excess_gross_rub"] == 0.0
    assert b3["total_avail_rub"] == pytest.approx(131_000.0)

    p3 = [*base_port, pos("ВИМ Ликвидность", 141_000.0, "etf", secid="LQDT", isin="LQDT")]

    # 4) Bull при недовесе акций (< 10%): весь LQDT доступен для входа в EQMX (sell_floor = 0)
    b4 = tp.rebalance_budget(p3, [val(x) for x in p3], 50_000.0, 0.0, regime="bull", today=date(2026, 12, 7))
    assert b4["target_lqdt_rub"] == 0.0
    assert b4["lqdt_sell_floor_rub"] == 0.0
    assert b4["cash_avail_rub"] == pytest.approx(50_000.0)
    assert b4["lqdt_excess_gross_rub"] == pytest.approx(141_000.0)
    assert b4["total_avail_rub"] == pytest.approx(191_000.0)

    # 5) Bull при акциях уже в норме (>= 10%): держим 5% гибкий запас LQDT под идеи
    p5 = [*p3, pos("ВИМ Индекс", 150_000.0, "etf", secid="EQMX", isin="EQMX")]  # pie_base = 1_191_000 + 0 = 1_141_000
    b5 = tp.rebalance_budget(p5, [val(x) for x in p5], 0.0, 0.0, regime="bull", today=date(2026, 12, 7))
    assert b5["lqdt_sell_floor_rub"] == pytest.approx(0.05 * 1_141_000.0)
    assert b5["lqdt_excess_gross_rub"] == pytest.approx(141_000.0 - 0.05 * 1_141_000.0)

    # 6) Неизвестный режим (None): LQDT не продаём
    b_none = tp.rebalance_budget(p1, [val(x) for x in p1], 0.0, 0.0, regime=None, today=date(2026, 12, 7))
    assert b_none["lqdt_excess_gross_rub"] == 0.0


def test_ranked_bucket_gaps_hybrid_priority_and_excess_lqdt_sells():
    from datetime import date
    # Портфель 1_090_000: все 4 облигационные корзины имеют равный недовес по 5% -> порядок строго по BUCKET_PRIORITY в bear:
    # corp (1.20) > long_ofz (1.15) > gold (1.10) > short (1.00) > fx (0.95)
    port_eq = [
        {"name": "ОФЗ 26243", "sec_type": "bond", "isin": "O1", "secid": "SU26243RMFS4", "duration_days": 2000, "value_rub": 200_000.0},  # 20% при цели 25% -> gap 5%
        pos("Корп 1Р1", 250_000.0) | {"duration_days": 600},   # 25% при цели 30% -> gap 5%
        pos("ОФЗ 29014", 100_000.0, isin="O2", secid="SU29014RMFS6"),  # 10% при цели 15% -> gap 5%
        {"name": "ВалА 1Р1", "sec_type": "bond", "isin": "FX1", "faceunit": "CNY", "duration_days": 600, "value_rub": 50_000.0},  # 5% при цели 10% -> gap 5%
        pos("GOLD", 0.001) | {"name": "ВИМ Золото", "secid": "GOLD", "sec_type": "etf", "value_rub": 1.0},  # заглушка? лучше >0
    ]
    # Возьмём чистый портфель ровно на 1_000_000 ₽ без долей-сдвигов
    clean_port = [
        {"name": "ОФЗ 26243", "sec_type": "bond", "isin": "O1", "secid": "SU26243RMFS4", "duration_days": 2000, "value_rub": 200_000.0},  # target 250k, gap 50k
        pos("Корп 1Р1", 250_000.0) | {"duration_days": 600},                                                                              # target 300k, gap 50k
        pos("ОФЗ 29014", 150_000.0, isin="O2", secid="SU29014RMFS6"),                                                                      # target 200k, gap 50k
        {"name": "ВалА 1Р1", "sec_type": "bond", "isin": "FX1", "faceunit": "CNY", "duration_days": 600, "value_rub": 50_000.0},           # target 100k, gap 50k
        pos("ВИМ Ликвидность", 350_000.0, "etf", secid="LQDT", isin="LQDT") | {"quantity": 350_000},                                        # 35% при цели bear 10% -> пол 120k, избыток 230k
    ]
    ranked = tp.ranked_bucket_gaps(clean_port, [val(x) for x in clean_port], 0.0, 0.0, regime="bear", key_rate=14.0)
    assert [r["id"] for r in ranked] == ["corp", "long_ofz", "gold", "short", "fx"]

    # Избыточный LQDT = 230k (350k - 120k при гибком пороге 10%+2%), кэш = 0 -> продаём LQDT в корп. и длинные ОФЗ
    sells = tp.excess_lqdt_funding_sells(
        clean_port, val, 0.0, 0.0, regime="bear", key_rate=14.0, today=date(2026, 12, 7),
    )
    assert len(sells) == 1 and sells[0]["kind"] == "excess_lqdt_funding"
    assert sells[0]["value_rub"] == pytest.approx(230_000.0)
    assert "корп. облигации" in sells[0]["replacement"]

    # Жёсткий инвариант: при planned_buy_total_rub=0 продажа LQDT не показывается; при 45 000 ₽ режется ровно до 45 000 ₽
    assert tp.excess_lqdt_funding_sells(
        clean_port, val, 0.0, 0.0, regime="bear", key_rate=14.0, today=date(2026, 12, 7),
        planned_buy_total_rub=0.0,
    ) == []
    capped = tp.excess_lqdt_funding_sells(
        clean_port, val, 0.0, 0.0, regime="bear", key_rate=14.0, today=date(2026, 12, 7),
        planned_buy_total_rub=45_000.0,
    )
    assert len(capped) == 1 and capped[0]["value_rub"] == pytest.approx(45_000.0)

    # Если нет избытка LQDT (например, 100k в LQDT + 300k кэш -> LQDT=10% ровно), продажи LQDT нет
    no_sells_cash = tp.excess_lqdt_funding_sells(
        [
            {"name": "ОФЗ 26243", "sec_type": "bond", "isin": "O1", "secid": "SU26243RMFS4", "duration_days": 2000, "value_rub": 200_000.0},
            pos("Корп 1Р1", 250_000.0) | {"duration_days": 600},
            pos("ОФЗ 29014", 100_000.0, isin="O2", secid="SU29014RMFS6"),
            {"name": "ВалА 1Р1", "sec_type": "bond", "isin": "FX1", "faceunit": "CNY", "duration_days": 600, "value_rub": 50_000.0},
            pos("ВИМ Ликвидность", 100_000.0, "etf", secid="LQDT", isin="LQDT") | {"quantity": 100_000},
        ],
        val, 300_000.0, 0.0, regime="bear", key_rate=14.0, today=date(2026, 12, 7),
    )
    assert no_sells_cash == []

    # И если избыток LQDT есть, но кэш полностью покрывает единственный известный недовес (GOLD=10k < кэш=100k) -> продажи LQDT нет
    no_sells_unknown_dur = tp.excess_lqdt_funding_sells(
        [
            {"name": "ВалА 1Р1", "sec_type": "bond", "isin": "FX1", "faceunit": "CNY", "value_rub": 150_000.0},
            pos("GOLD", 40_000.0, "etf", secid="GOLD"),
            pos("ВИМ Ликвидность", 710_000.0, "etf", secid="LQDT", isin="LQDT") | {"quantity": 710_000},
        ],
        val, 100_000.0, 0.0, regime="bear", key_rate=14.0, today=date(2026, 12, 7),
    )
    assert no_sells_unknown_dur == []

    # Два денежных фонда по 5 200 ₽ (сумма избытка в bull = 10 400 ₽) должны оба попасть в продажу (порог позиции 1 000 ₽)
    two_funds = [
        {"name": "ОФЗ 26243", "sec_type": "bond", "isin": "O1", "secid": "SU26243RMFS4", "duration_days": 2000, "value_rub": 250_000.0},
        pos("Корп 1Р1", 200_000.0) | {"duration_days": 600},
        pos("ОФЗ 29014", 50_000.0, isin="O2", secid="SU29014RMFS6"),
        {"name": "ВалА 1Р1", "sec_type": "bond", "isin": "FX1", "faceunit": "CNY", "duration_days": 600, "value_rub": 100_000.0},
        pos("GOLD", 50_000.0, "etf", secid="GOLD"),
        pos("LQDT", 5_200.0, "etf", secid="LQDT", isin="LQDT") | {"quantity": 2_400},
        pos("SBMM", 5_200.0, "etf", secid="SBMM", isin="SBMM") | {"quantity": 520},
    ]
    multi_sells = tp.excess_lqdt_funding_sells(two_funds, val, 0.0, 0.0, regime="bull", key_rate=14.0, today=date(2026, 12, 7))
    assert {s["secid"] for s in multi_sells} == {"LQDT", "SBMM"}
    assert sum(s["value_rub"] for s in multi_sells) == pytest.approx(10_400.0)


def test_account_rebalance_budgets_isolation_and_stale():
    from datetime import date
    port = [
        {"name": "ОФЗ 26243", "sec_type": "bond", "isin": "O1", "secid": "SU26243", "duration_days": 2000, "value_rub": 650_000.0, "account_id": "bs1"},
        {"name": "Корп 1Р1", "sec_type": "bond", "isin": "C1", "secid": "C1", "duration_days": 600, "value_rub": 100_000.0, "account_id": "bs1"},
        {"name": "ВИМ Ликвидность", "sec_type": "etf", "isin": "LQDT", "secid": "LQDT", "value_rub": 50_000.0, "account_id": "iis1"},
        {"name": "Яндекс", "sec_type": "stock", "isin": "YDEX", "secid": "YDEX", "value_rub": 50_000.0, "account_id": "iis1"},
    ]
    forced = tp.forced_equity_sell_proceeds_by_account([
        {"account_id": "iis1", "value_rub": 50_000.0},
    ])
    accounts_info = [
        {"account_id": "bs1", "account_type": "broker", "label": "БС", "cash_rub": 100_000.0, "short_value_rub": 0.0, "report_age_days": 0, "forced_sell_net_rub": forced.get("bs1", 0.0)},
        {"account_id": "iis1", "account_type": "iis3", "label": "ИИС-3", "cash_rub": 50_000.0, "short_value_rub": 0.0, "report_age_days": 0, "forced_sell_net_rub": forced.get("iis1", 0.0)},
    ]
    # V = 1_000k. Bear R* = 100k. LQDT 50k уже на ИИС (на БС LQDT нет) — это часть резерва R*, не избыток.
    # Недостающие 50k добираем кэшем сначала с БС (50k из 100k), на ИИС весь кэш 50k свободен.
    b = tp.account_rebalance_budgets(port, [val(p) for p in port], accounts_info, regime="bear", today=date(2026, 12, 7))
    assert b["pie_base"] == pytest.approx(1_000_000.0)
    assert b["accounts"]["iis1"]["target_lqdt_rub"] == pytest.approx(50_000.0)
    assert b["accounts"]["bs1"]["target_lqdt_rub"] == 0.0
    assert b["accounts"]["bs1"]["reserve_need_from_cash_rub"] == pytest.approx(50_000.0)
    assert b["accounts"]["bs1"]["cash_avail_rub"] == pytest.approx(50_000.0)
    assert b["accounts"]["bs1"]["total_avail_rub"] == pytest.approx(50_000.0)
    assert b["accounts"]["iis1"]["reserve_need_from_cash_rub"] == 0.0
    assert b["accounts"]["iis1"]["cash_avail_rub"] == pytest.approx(50_000.0)
    assert b["accounts"]["iis1"]["forced_sell_net_rub"] == pytest.approx(49_950.0)
    assert b["accounts"]["iis1"]["lqdt_excess_gross_rub"] == 0.0
    assert b["accounts"]["iis1"]["total_avail_rub"] == pytest.approx(99_950.0)

    # Устаревший ИИС-3 не обнуляет бюджет свежего БС и наоборот получает budget=0
    accounts_stale_iis = [
        {"account_id": "bs1", "account_type": "broker", "label": "БС", "cash_rub": 200_000.0, "short_value_rub": 0.0, "report_age_days": 0, "forced_sell_net_rub": 0.0},
        {"account_id": "iis1", "account_type": "iis3", "label": "ИИС-3", "cash_rub": 50_000.0, "short_value_rub": 0.0, "report_age_days": 25, "forced_sell_net_rub": 0.0},
    ]
    b_stale = tp.account_rebalance_budgets(port, [val(p) for p in port], accounts_stale_iis, regime="bull", today=date(2026, 12, 7))
    assert b_stale["accounts"]["bs1"]["fresh"] is True
    assert b_stale["accounts"]["bs1"]["total_avail_rub"] == pytest.approx(200_000.0)
    assert b_stale["accounts"]["iis1"]["fresh"] is False
    assert b_stale["accounts"]["iis1"]["total_avail_rub"] == 0.0

    # И наоборот (аудит K2): устаревший БС в bear не «съедает» резерв R*, ИИС-3 не продаёт свой LQDT как лишний
    accounts_stale_bs = [
        {"account_id": "bs1", "account_type": "broker", "label": "БС", "cash_rub": 100_000.0, "short_value_rub": 0.0, "report_age_days": 25, "forced_sell_net_rub": 0.0},
        {"account_id": "iis1", "account_type": "iis3", "label": "ИИС-3", "cash_rub": 50_000.0, "short_value_rub": 0.0, "report_age_days": 0, "forced_sell_net_rub": 0.0},
    ]
    b_stale_bs = tp.account_rebalance_budgets(port, [val(p) for p in port], accounts_stale_bs, regime="bear", today=date(2026, 12, 7))
    assert b_stale_bs["accounts"]["bs1"]["fresh"] is False
    assert b_stale_bs["accounts"]["bs1"]["target_lqdt_rub"] == 0.0
    assert b_stale_bs["accounts"]["iis1"]["target_lqdt_rub"] > 0.0
    assert b_stale_bs["accounts"]["iis1"]["lqdt_excess_gross_rub"] == 0.0


def test_allocate_buckets_asset_location_routing_and_isolated_lqdt_sells():
    from datetime import date
    # Равные ~10% недовесы в corp (цель 30%, факт 20%) и long_ofz (цель 25%, факт 15%) в bear + по 100k кэша БС/ИИС-3
    port = [
        {"name": "ОФЗ 26243", "sec_type": "bond", "isin": "O1", "secid": "SU26243", "duration_days": 2000, "value_rub": 150_000.0, "account_id": "bs1"},
        {"name": "Корп 1Р1", "sec_type": "bond", "isin": "C1", "secid": "C1", "duration_days": 600, "value_rub": 200_000.0, "account_id": "bs1"},
        {"name": "ОФЗ 29014", "sec_type": "bond", "isin": "S1", "secid": "SU29014", "duration_days": 200, "value_rub": 150_000.0, "account_id": "bs1"},
        {"name": "ВалА 1Р1", "sec_type": "bond", "isin": "F1", "secid": "F1", "faceunit": "CNY", "duration_days": 600, "value_rub": 100_000.0, "account_id": "bs1"},
        {"name": "GOLD", "sec_type": "etf", "isin": "G1", "secid": "GOLD", "value_rub": 50_000.0, "account_id": "bs1"},
        {"name": "LQDT", "sec_type": "etf", "isin": "L1", "secid": "LQDT", "quantity": 150_000, "value_rub": 150_000.0, "account_id": "iis1"},
    ]
    acc_info = [
        {"account_id": "bs1", "account_type": "broker", "label": "БС", "cash_rub": 100_000.0, "short_value_rub": 0.0, "report_age_days": 0, "forced_sell_net_rub": 0.0},
        {"account_id": "iis1", "account_type": "iis3", "label": "ИИС-3", "cash_rub": 100_000.0, "short_value_rub": 0.0, "report_age_days": 0, "forced_sell_net_rub": 0.0},
    ]
    budgets = tp.account_rebalance_budgets(port, [val(p) for p in port], acc_info, regime="bear", today=date(2026, 12, 7))
    alloc = tp.allocate_buckets_asset_location(port, [val(p) for p in port], budgets, regime="bear", key_rate=14.0)
    assert alloc["allocations"]["iis1"].get("corp", 0.0) >= 90_000.0
    assert alloc["allocations"]["bs1"].get("long_ofz", 0.0) >= 90_000.0

    # LQDT избыток в bull есть только на ИИС-3 -> продажа LQDT помечается именно iis1 / iis3
    sells = tp.excess_lqdt_funding_sells(port, val, None, 0.0, regime="bull", key_rate=14.0, today=date(2026, 12, 7), accounts_info=acc_info)
    assert len(sells) == 1
    assert sells[0]["account_id"] == "iis1"
    assert sells[0]["account_type"] == "iis3"
    assert sells[0]["value_rub"] == pytest.approx(150_000.0)

    # В бычьем режиме EQMX, если на ИИС есть деньги, предлагается на ИИС
    tb = tp.target_buy_suggestions(port, val, None, 0.0, regime="bull", accounts_info=acc_info)
    eqmx = [x for x in tb if x["secid"] == "EQMX"]
    assert eqmx and eqmx[0]["account_type"] == "iis3"


def test_iis_absorbs_corp_short_fx_before_broker():
    """Корп/короткие/валюта сначала забирают бюджет ИИС. На БС — только хвост дырки."""
    from datetime import date
    port = [
        {"name": "ОФЗ", "sec_type": "bond", "isin": "O1", "secid": "SU26243", "duration_days": 2000,
         "value_rub": 150_000.0, "account_id": "bs1"},
        {"name": "Корп", "sec_type": "bond", "isin": "C1", "secid": "C1", "duration_days": 600,
         "value_rub": 250_000.0, "account_id": "bs1"},
        {"name": "Корот", "sec_type": "bond", "isin": "S1", "secid": "SU29014", "duration_days": 200,
         "value_rub": 150_000.0, "account_id": "bs1"},
        {"name": "FX", "sec_type": "bond", "isin": "F1", "secid": "F1", "faceunit": "CNY", "duration_days": 600,
         "value_rub": 100_000.0, "account_id": "bs1"},
        {"name": "GOLD", "sec_type": "etf", "isin": "G1", "secid": "GOLD", "value_rub": 50_000.0, "account_id": "bs1"},
        {"name": "EQMX", "sec_type": "stock", "isin": "EQMX", "secid": "EQMX", "value_rub": 100_000.0, "account_id": "bs1"},
    ]
    acc = [
        {"account_id": "bs1", "account_type": "broker", "label": "БС", "cash_rub": 100_000.0,
         "short_value_rub": 0.0, "report_age_days": 0, "forced_sell_net_rub": 0.0},
        {"account_id": "iis1", "account_type": "iis3", "label": "ИИС-3", "cash_rub": 100_000.0,
         "short_value_rub": 0.0, "report_age_days": 0, "forced_sell_net_rub": 0.0},
    ]
    budgets = tp.account_rebalance_budgets(port, [val(p) for p in port], acc, regime="bull", today=date(2026, 12, 11))
    alloc = tp.allocate_buckets_asset_location(
        port, [val(p) for p in port], budgets, regime="bull", key_rate=14.0, prev_band="mid",
    )
    assert alloc["allocations"]["iis1"].get("corp", 0.0) == pytest.approx(50_000.0)
    assert alloc["allocations"]["bs1"].get("corp", 0.0) == 0.0
    assert alloc["allocations"]["iis1"].get("short", 0.0) == 0.0
    assert alloc["allocations"]["iis1"].get("fx", 0.0) == 0.0
    assert alloc["allocations"]["bs1"].get("long_ofz", 0.0) >= 90_000.0

    wide = [dict(p) for p in port]
    wide[0] = {**wide[0], "value_rub": 250_000.0}
    wide[1] = {**wide[1], "value_rub": 100_000.0}
    wide[5] = {**wide[5], "value_rub": 150_000.0}
    budgets2 = tp.account_rebalance_budgets(wide, [val(p) for p in wide], acc, regime="bull", today=date(2026, 12, 11))
    alloc2 = tp.allocate_buckets_asset_location(
        wide, [val(p) for p in wide], budgets2, regime="bull", key_rate=14.0, prev_band="mid",
    )
    assert alloc2["allocations"]["iis1"].get("corp", 0.0) == pytest.approx(100_000.0)
    assert alloc2["allocations"]["bs1"].get("corp", 0.0) == pytest.approx(100_000.0)
    assert alloc2["allocations"]["bs1"].get("long_ofz", 0.0) == 0.0


def test_card_data_corp_underweight_breaks_balanced():
    """Корп. 10% при цели 30% не даёт nirvana (status under), даже если остальные корзины в допуске."""
    items = [
        {"name": "EQMX", "sec_type": "stock", "isin": "EQMX", "secid": "EQMX", "value_rub": 150_000.0},
        {"name": "ОФЗ 26238", "sec_type": "bond", "isin": "O1", "secid": "SU26238RMFS4", "duration_days": 2000, "value_rub": 250_000.0},
        {"name": "Альфавыпуск", "sec_type": "bond", "isin": "C1", "secid": "C1", "duration_days": 500, "value_rub": 50_000.0},
        {"name": "Бетавыпуск", "sec_type": "bond", "isin": "C2", "secid": "C2", "duration_days": 500, "value_rub": 50_000.0},
        {"name": "Гаммавыпуск", "sec_type": "bond", "isin": "S1", "secid": "S1", "duration_days": 200, "value_rub": 50_000.0},
        {"name": "Дельтавыпуск", "sec_type": "bond", "isin": "S2", "secid": "S2", "duration_days": 200, "value_rub": 50_000.0},
        {"name": "Эпсилонвыпуск", "sec_type": "bond", "isin": "S3", "secid": "S3", "duration_days": 200, "value_rub": 50_000.0},
        {"name": "Дзетавыпуск", "sec_type": "bond", "isin": "S4", "secid": "S4", "duration_days": 200, "value_rub": 50_000.0},
        {"name": "Этавыпуск", "sec_type": "bond", "isin": "S5", "secid": "S5", "duration_days": 200, "value_rub": 50_000.0},
        {"name": "Тетавыпуск", "sec_type": "bond", "isin": "S6", "secid": "S6", "duration_days": 200, "value_rub": 50_000.0},
        {"name": "Йотавыпуск", "sec_type": "bond", "isin": "S7", "secid": "S7", "duration_days": 200, "value_rub": 50_000.0},
        {"name": "Долларвыпуск", "sec_type": "bond", "isin": "F1", "secid": "F1", "faceunit": "USD", "duration_days": 400, "value_rub": 50_000.0},
        {"name": "Евровпуск", "sec_type": "bond", "isin": "F2", "secid": "F2", "faceunit": "EUR", "duration_days": 400, "value_rub": 50_000.0},
        {"name": "GOLD", "sec_type": "stock", "isin": "G1", "secid": "GOLD", "value_rub": 50_000.0},
    ]
    r = {p["isin"]: {"rating": "AA", "updated_at": NOW.isoformat()} for p in items if p["sec_type"] == "bond"}
    cd = tp.card_data(items, val, 0.0, 0.0, ratings=r, now=NOW, report_age_days=2, regime="bull", key_rate=14.0, prev_band="mid")
    assert cd is not None
    by_id = {b["id"]: b for b in cd["buckets"]}
    assert by_id["corp"]["fact"] == 10.0
    assert by_id["corp"]["status"] == "under"
    assert cd["balanced"] is False


def test_lqdt_excess_only_above_global_reserve():
    """LQDT на ИИС при ненабранном глобальном R* не считается избытком (не финансирует облигации ИИС)."""
    from datetime import date
    port = [
        {"name": "ОФЗ", "sec_type": "bond", "isin": "O1", "secid": "SU26243", "duration_days": 2000,
         "value_rub": 800_000.0, "account_id": "bs1", "account_type": "broker"},
        {"name": "LQDT", "sec_type": "etf", "isin": "L1", "secid": "LQDT", "quantity": 100_000,
         "value_rub": 100_000.0, "account_id": "iis1", "account_type": "iis3"},
    ]
    acc_info = [
        {"account_id": "bs1", "account_type": "broker", "label": "БС", "cash_rub": 50_000.0,
         "short_value_rub": 0.0, "report_age_days": 0, "forced_sell_net_rub": 0.0},
        {"account_id": "iis1", "account_type": "iis3", "label": "ИИС-3", "cash_rub": 50_000.0,
         "short_value_rub": 0.0, "report_age_days": 0, "forced_sell_net_rub": 0.0},
    ]
    # V = 800k + 100k + 100k cash = 1M, bear R* = 100k, LQDT ровно 100k на ИИС (на БС LQDT нет) → избытка 0
    b = tp.account_rebalance_budgets(port, [val(p) for p in port], acc_info, regime="bear", today=date(2026, 12, 11))
    assert b["pie_base"] == pytest.approx(1_000_000.0)
    assert b["target_lqdt_rub"] == pytest.approx(100_000.0)
    assert b["accounts"]["iis1"]["lqdt_excess_gross_rub"] == 0.0
    assert b["accounts"]["bs1"]["lqdt_excess_gross_rub"] == 0.0
    # Сверх R*+2% буфер: LQDT 150k при pie 1M и поле 120k → избыток ровно 30k на ИИС
    port2 = [dict(p) for p in port]
    port2[0] = {**port2[0], "value_rub": 750_000.0}
    port2[1] = {**port2[1], "value_rub": 150_000.0}
    b2 = tp.account_rebalance_budgets(port2, [val(p) for p in port2], acc_info, regime="bear", today=date(2026, 12, 11))
    assert b2["pie_base"] == pytest.approx(1_000_000.0)
    assert b2["accounts"]["iis1"]["lqdt_excess_gross_rub"] == pytest.approx(30_000.0)


def test_lqdt_reserve_need_counts_global_holdings():
    """Добор LQDT = R* − ΣLQDT по всем счетам, не r_target_БС − 0 (аудит DSH 11.12)."""
    from datetime import date
    # pie ≈ 1M: LQDT 70k на ИИС (7% < 8%), кэш БС 100k → добрать только 30k, не 100k
    port = [
        {"name": "ОФЗ", "sec_type": "bond", "isin": "O1", "secid": "SU26243", "duration_days": 2000,
         "value_rub": 730_000.0, "account_id": "bs1", "account_type": "broker"},
        {"name": "Корп", "sec_type": "bond", "isin": "C1", "secid": "C1", "duration_days": 500,
         "value_rub": 100_000.0, "account_id": "bs1", "account_type": "broker"},
        {"name": "LQDT", "sec_type": "etf", "isin": "L1", "secid": "LQDT", "quantity": 70_000,
         "value_rub": 70_000.0, "account_id": "iis1", "account_type": "iis3"},
    ]
    acc_info = [
        {"account_id": "bs1", "account_type": "broker", "label": "БС", "cash_rub": 100_000.0,
         "short_value_rub": 0.0, "report_age_days": 0, "forced_sell_net_rub": 0.0},
        {"account_id": "iis1", "account_type": "iis3", "label": "ИИС-3", "cash_rub": 0.0,
         "short_value_rub": 0.0, "report_age_days": 0, "forced_sell_net_rub": 0.0},
    ]
    b = tp.account_rebalance_budgets(port, [val(p) for p in port], acc_info, regime="bear", today=date(2026, 12, 11))
    assert b["pie_base"] == pytest.approx(1_000_000.0)
    assert b["needs_reserve"] is True
    assert b["accounts"]["bs1"]["reserve_need_from_cash_rub"] == pytest.approx(30_000.0)
    assert b["accounts"]["bs1"]["cash_avail_rub"] == pytest.approx(70_000.0)
    # Кэш только на ИИС: добор уходит на ИИС, а не «съедается» пустым БС
    acc_iis_cash = [
        {"account_id": "bs1", "account_type": "broker", "label": "БС", "cash_rub": 0.0,
         "short_value_rub": 0.0, "report_age_days": 0, "forced_sell_net_rub": 0.0},
        {"account_id": "iis1", "account_type": "iis3", "label": "ИИС-3", "cash_rub": 100_000.0,
         "short_value_rub": 0.0, "report_age_days": 0, "forced_sell_net_rub": 0.0},
    ]
    port3 = [
        {"name": "ОФЗ", "sec_type": "bond", "isin": "O1", "secid": "SU26243", "duration_days": 2000,
         "value_rub": 850_000.0, "account_id": "bs1", "account_type": "broker"},
        {"name": "LQDT", "sec_type": "etf", "isin": "L1", "secid": "LQDT", "quantity": 50_000,
         "value_rub": 50_000.0, "account_id": "iis1", "account_type": "iis3"},
    ]
    b3 = tp.account_rebalance_budgets(port3, [val(p) for p in port3], acc_iis_cash, regime="bear", today=date(2026, 12, 11))
    assert b3["pie_base"] == pytest.approx(1_000_000.0)
    assert b3["accounts"]["bs1"]["reserve_need_from_cash_rub"] == 0.0
    assert b3["accounts"]["iis1"]["reserve_need_from_cash_rub"] == pytest.approx(50_000.0)


def test_target_buy_suggestions_no_fallback_over_bond_budget():
    """Если аллокатор отдал весь кэш облигациям, не показываем полный недовес EQMX поверх них."""
    from datetime import date
    port = [
        {"name": "EQMX", "sec_type": "stock", "isin": "EQMX", "secid": "EQMX", "value_rub": 50_000.0,
         "account_id": "bs1", "account_type": "broker"},
        {"name": "ОФЗ", "sec_type": "bond", "isin": "O1", "secid": "SU26243", "duration_days": 2000,
         "value_rub": 200_000.0, "account_id": "bs1", "account_type": "broker"},
        {"name": "Корп", "sec_type": "bond", "isin": "C1", "secid": "C1", "duration_days": 500,
         "value_rub": 80_000.0, "account_id": "bs1", "account_type": "broker"},
        {"name": "Корот", "sec_type": "bond", "isin": "S1", "secid": "S1", "duration_days": 200,
         "value_rub": 120_000.0, "account_id": "bs1", "account_type": "broker"},
        {"name": "FX", "sec_type": "bond", "isin": "F1", "secid": "F1", "faceunit": "USD", "duration_days": 400,
         "value_rub": 80_000.0, "account_id": "bs1", "account_type": "broker"},
        {"name": "GOLD", "sec_type": "stock", "isin": "G1", "secid": "GOLD", "value_rub": 40_000.0,
         "account_id": "bs1", "account_type": "broker"},
    ]
    acc_info = [
        {"account_id": "bs1", "account_type": "broker", "label": "БС", "cash_rub": 20_000.0,
         "short_value_rub": 0.0, "report_age_days": 0, "forced_sell_net_rub": 0.0},
        {"account_id": "iis1", "account_type": "iis3", "label": "ИИС-3", "cash_rub": 0.0,
         "short_value_rub": 0.0, "report_age_days": 0, "forced_sell_net_rub": 0.0},
    ]
    budgets = tp.account_rebalance_budgets(port, [val(p) for p in port], acc_info, regime="bull", today=date(2026, 12, 11))
    alloc = tp.allocate_buckets_asset_location(
        port, [val(p) for p in port], budgets, regime="bull", key_rate=14.0, prev_band="mid",
    )
    stocks_fund = float((alloc["fund_allocations"].get("bs1") or {}).get("stocks") or 0.0)
    tb = tp.target_buy_suggestions(port, val, None, 0.0, regime="bull", accounts_info=acc_info)
    eqmx = [x for x in tb if x["secid"] == "EQMX"]
    if stocks_fund < 5_000.0:
        assert eqmx == []
    else:
        assert eqmx and eqmx[0]["need_rub"] <= stocks_fund + 1_000.0


def test_excess_long_ofz_sells_fresh_account_despite_stale_peer():
    """Устаревший ИИС не отключает продажу лишних длинных ОФЗ на свежем БС."""
    from datetime import date
    port = [
        {"name": "ОФЗ длинная", "sec_type": "bond", "isin": "O1", "secid": "SU26243", "duration_days": 2000,
         "quantity": 400, "ytm": 14.0, "value_rub": 400_000.0, "account_id": "bs1", "account_type": "broker",
         "account_label": "БС"},
        {"name": "Корп", "sec_type": "bond", "isin": "C1", "secid": "C1", "duration_days": 500,
         "value_rub": 200_000.0, "account_id": "bs1", "account_type": "broker"},
        {"name": "Корот", "sec_type": "bond", "isin": "S1", "secid": "S1", "duration_days": 200,
         "value_rub": 150_000.0, "account_id": "iis1", "account_type": "iis3", "account_label": "ИИС-3"},
        {"name": "GOLD", "sec_type": "stock", "isin": "G1", "secid": "GOLD", "value_rub": 50_000.0,
         "account_id": "bs1", "account_type": "broker"},
        {"name": "FX", "sec_type": "bond", "isin": "F1", "secid": "F1", "faceunit": "USD", "duration_days": 400,
         "value_rub": 100_000.0, "account_id": "bs1", "account_type": "broker"},
    ]
    # pie ≈ 900k + cash; long ofz 400/950 ≈ 42% > 25%+10pp
    acc_info = [
        {"account_id": "bs1", "account_type": "broker", "label": "БС", "cash_rub": 50_000.0,
         "short_value_rub": 0.0, "report_age_days": 1, "forced_sell_net_rub": 0.0},
        {"account_id": "iis1", "account_type": "iis3", "label": "ИИС-3", "cash_rub": 0.0,
         "short_value_rub": 0.0, "report_age_days": 25, "forced_sell_net_rub": 0.0},
    ]
    # Старый путь с max age глушил бы всё; пер-счётный — продаёт с БС
    assert tp.excess_long_ofz_sells(
        port, val, 50_000.0, 0.0, report_age_days=25, key_rate=14.0, prev_band="mid",
    ) == []
    sells = tp.excess_long_ofz_sells(
        port, val, None, 0.0, key_rate=14.0, prev_band="mid", accounts_info=acc_info,
    )
    assert sells and all(s.get("account_id") == "bs1" for s in sells)


def test_snapshot_pnl_isolated_by_account():
    """Одинаковый ISIN на БС и ИИС не затирает PnL друг друга."""
    port = [
        {"isin": "RU000A0JX0J0", "secid": "SBER", "account_id": "bs1", "account_type": "broker",
         "quantity": 10, "value_rub": 3_000.0},
        {"isin": "RU000A0JX0J0", "secid": "SBER", "account_id": "iis1", "account_type": "iis3",
         "quantity": 10, "value_rub": 2_000.0},
    ]
    snap = {
        "positions": [
            {"isin": "RU000A0JX0J0", "secid": "SBER", "account_id": "bs1", "qty": 10, "cost_rub": 2_000.0},
            {"isin": "RU000A0JX0J0", "secid": "SBER", "account_id": "iis1", "qty": 10, "cost_rub": 2_500.0},
        ]
    }
    pnl = tp._snapshot_pnl_map(port, val, snap)
    assert pnl[tp._pnl_lookup_key("bs1", "RU000A0JX0J0")] == pytest.approx(1_000.0)
    assert pnl[tp._pnl_lookup_key("iis1", "RU000A0JX0J0")] == pytest.approx(-500.0)
    assert tp._pnl_for_position(pnl, port[0]) == pytest.approx(1_000.0)
    assert tp._pnl_for_position(pnl, port[1]) == pytest.approx(-500.0)


def test_dual_account_flexible_lqdt_buffer_and_strict_planned_buys_invariant():
    """Резерв 15% сначала садится на LQDT ИИС. Сверх резерва продаём LQDT брокерского счёта
    и только под реальные покупки того же счёта."""
    from datetime import date
    port = [
        {"account_id": "bs1", "account_type": "broker", "name": "ОФЗ 26243", "sec_type": "bond",
         "isin": "O1", "secid": "SU26243", "duration_days": 2000, "value_rub": 200_000.0},
        {"account_id": "bs1", "account_type": "broker", "name": "Корп 1Р1", "sec_type": "bond",
         "isin": "C1", "secid": "C1", "duration_days": 600, "value_rub": 300_000.0},
        {"account_id": "bs1", "account_type": "broker", "name": "ОФЗ 29014", "sec_type": "bond",
         "isin": "S1", "secid": "SU29014", "duration_days": 100, "value_rub": 150_000.0},
        {"account_id": "bs1", "account_type": "broker", "name": "Вал 1Р1", "sec_type": "bond",
         "isin": "FX1", "secid": "FX1", "faceunit": "CNY", "duration_days": 600, "value_rub": 100_000.0},
        {"account_id": "bs1", "account_type": "broker", "name": "ВИМ Золото", "sec_type": "etf",
         "isin": "GOLD", "secid": "GOLD", "value_rub": 30_000.0},
        {"account_id": "bs1", "account_type": "broker", "name": "ВИМ Ликвидность", "sec_type": "etf",
         "isin": "LQDT", "secid": "LQDT", "quantity": 160_000, "value_rub": 160_000.0},
        {"account_id": "iis1", "account_type": "iis3", "name": "ВИМ Ликвидность", "sec_type": "etf",
         "isin": "LQDT", "secid": "LQDT", "quantity": 60_000, "value_rub": 60_000.0},
    ]
    accs = [
        {"account_id": "bs1", "account_type": "broker", "label": "БС", "cash_rub": 0.0, "short_value_rub": 0.0, "report_age_days": 1},
        {"account_id": "iis1", "account_type": "iis3", "label": "ИИС-3", "cash_rub": 0.0, "short_value_rub": 0.0, "report_age_days": 1},
    ]
    budgets = tp.account_rebalance_budgets(port, [val(p) for p in port], accs, regime="bear", today=date(2026, 12, 12))
    # pie = 1_000_000, пол 12% = 120_000 (цель 10% + буфер 2%) садится на БС (160k LQDT → 40k избыток).
    # На ИИС 60k LQDT освобождается целиком в пользу безналоговых облигаций ИИС-3.
    assert budgets["accounts"]["bs1"]["lqdt_excess_gross_rub"] == pytest.approx(40_000.0)
    assert budgets["accounts"]["iis1"]["lqdt_excess_gross_rub"] == pytest.approx(60_000.0)

    no_buys = tp.excess_lqdt_funding_sells(
        port, val, 0.0, 0.0, regime="bear", key_rate=14.0, today=date(2026, 12, 12),
        accounts_info=accs, planned_buys_by_account={"bs1": 0.0, "iis1": 0.0}, budgets_override=budgets,
    )
    assert no_buys == []

    matched = tp.excess_lqdt_funding_sells(
        port, val, 0.0, 0.0, regime="bear", key_rate=14.0, today=date(2026, 12, 12),
        accounts_info=accs, planned_buys_by_account={"bs1": 40_000.0, "iis1": 0.0}, budgets_override=budgets,
    )
    assert len(matched) == 1
    assert matched[0]["account_id"] == "bs1"
    assert matched[0]["value_rub"] == pytest.approx(40_000.0)

    # Неизвестный режим → 0 избытка на обоих счетах
    b_none = tp.account_rebalance_budgets(port, [val(p) for p in port], accs, regime=None, today=date(2026, 12, 12))
    assert b_none["accounts"]["bs1"]["lqdt_excess_gross_rub"] == 0.0
    assert b_none["accounts"]["iis1"]["lqdt_excess_gross_rub"] == 0.0


def test_ofz_and_gold_funded_by_broker_lqdt_not_iis():
    """Дыра в длинных ОФЗ закрывается LQDT брокерского счёта. На ИИС освобождённый LQDT идёт в корп./короткие/валютные, а не в ОФЗ и золото."""
    from datetime import date
    port = [
        {"account_id": "bs1", "account_type": "broker", "name": "ОФЗ 26243", "sec_type": "bond",
         "isin": "O1", "secid": "SU26243", "duration_days": 2000, "value_rub": 200_000.0},
        {"account_id": "bs1", "account_type": "broker", "name": "Корп", "sec_type": "bond",
         "isin": "C1", "secid": "C1", "duration_days": 600, "value_rub": 300_000.0},
        {"account_id": "bs1", "account_type": "broker", "name": "Корот", "sec_type": "bond",
         "isin": "S1", "secid": "SU29014", "duration_days": 150, "value_rub": 150_000.0},
        {"account_id": "bs1", "account_type": "broker", "name": "Вал", "sec_type": "bond",
         "isin": "FX1", "secid": "FX1", "faceunit": "CNY", "duration_days": 600, "value_rub": 100_000.0},
        {"account_id": "bs1", "account_type": "broker", "name": "Золото", "sec_type": "etf",
         "isin": "G1", "secid": "GOLD", "value_rub": 50_000.0},
        {"account_id": "bs1", "account_type": "broker", "name": "LQDT", "sec_type": "etf",
         "isin": "LBS", "secid": "LQDT", "quantity": 200_000, "value_rub": 200_000.0},
        {"account_id": "iis1", "account_type": "iis3", "name": "LQDT", "sec_type": "etf",
         "isin": "LIIS", "secid": "LQDT", "quantity": 60_000, "value_rub": 60_000.0},
    ]
    accs = [
        {"account_id": "bs1", "account_type": "broker", "label": "БС", "cash_rub": 0.0, "short_value_rub": 0.0, "report_age_days": 0},
        {"account_id": "iis1", "account_type": "iis3", "label": "ИИС-3", "cash_rub": 0.0, "short_value_rub": 0.0, "report_age_days": 0},
    ]
    budgets = tp.account_rebalance_budgets(port, [val(p) for p in port], accs, regime="bear", today=date(2026, 12, 12))
    assert budgets["accounts"]["iis1"]["lqdt_excess_gross_rub"] == pytest.approx(60_000.0)
    assert budgets["accounts"]["bs1"]["lqdt_excess_gross_rub"] > 5_000.0
    alloc = tp.allocate_buckets_asset_location(
        port, [val(p) for p in port], budgets, regime="bear", key_rate=14.0,
    )
    assert alloc["allocations"]["iis1"].get("long_ofz", 0.0) == 0.0
    assert alloc["allocations"]["iis1"].get("gold", 0.0) == 0.0
    assert alloc["allocations"]["bs1"].get("long_ofz", 0.0) >= 5_000.0


def test_lqdt_sell_row_exact_cap_never_exceeds_target():
    """Под реальные покупки продажа LQDT не превышает потребность: остаток позиции меньше минимума
    больше не раздувает продажу до всей позиции."""
    p = {"secid": "LQDT", "isin": "LQDT", "name": "ВИМ Ликвидность", "quantity": 65, "value_rub": 6_500.0}
    capped = tp._lqdt_sell_row(p, 6_500.0, 6_000.0, kind="excess_lqdt_funding", order=53, reason="r", replacement="x", exact=True)
    assert capped is not None and capped["value_rub"] == pytest.approx(6_000.0) and capped["quantity"] == 60
    # Без жёсткого предела остаток меньше минимума по-прежнему продаёт всю позицию (пыль не оставляем)
    loose = tp._lqdt_sell_row(p, 6_500.0, 6_000.0, kind="excess_lqdt_funding", order=53, reason="r", replacement="x")
    assert loose is not None and loose["value_rub"] == pytest.approx(6_500.0)


def test_ofz_linker_excluded_from_corp_and_gold_39_buy_and_no_crumbs():
    """ОФЗ-ИН не попадает в Корп. AA−, золото 3.9% докупается до 5%, а во 2-й фазе нет крошек < 5 000 ₽."""
    from datetime import date
    port = [
        {"account_id": "bs1", "account_type": "broker", "name": "ОФЗ 26243", "sec_type": "bond",
         "isin": "O1", "secid": "SU26243RMFS4", "duration_days": 2000, "value_rub": 182_000.0},
        {"account_id": "bs1", "account_type": "broker", "name": "ОФЗ 52004", "sec_type": "bond",
         "isin": "O52", "secid": "SU52004RMFS7", "duration_days": 1783, "value_rub": 50_000.0},
        {"account_id": "bs1", "account_type": "broker", "name": "Корп", "sec_type": "bond",
         "isin": "C1", "secid": "C1", "duration_days": 600, "value_rub": 296_000.0},
        {"account_id": "bs1", "account_type": "broker", "name": "Корот", "sec_type": "bond",
         "isin": "S1", "secid": "SU29014", "duration_days": 200, "value_rub": 150_000.0},
        {"account_id": "bs1", "account_type": "broker", "name": "Вал", "sec_type": "bond",
         "isin": "F1", "secid": "F1", "faceunit": "CNY", "duration_days": 600, "value_rub": 100_000.0},
        {"account_id": "bs1", "account_type": "broker", "name": "GOLD", "sec_type": "etf",
         "isin": "G1", "secid": "GOLD", "value_rub": 39_000.0},
        {"account_id": "bs1", "account_type": "broker", "name": "LQDT", "sec_type": "etf",
         "isin": "L1", "secid": "LQDT", "quantity": 183_000, "value_rub": 183_000.0},
    ]
    r = {p["isin"]: {"rating": "AA", "updated_at": NOW.isoformat()} for p in port if p["sec_type"] == "bond"}
    cd = tp.card_data(port, val, 0.0, 0.0, ratings=r, now=NOW, report_age_days=1, regime="bear", key_rate=14.0, prev_band="mid")
    assert cd is not None
    by_id = {b["id"]: b for b in cd["buckets"]}
    assert by_id["corp"]["fact"] == 29.6
    assert by_id["long_ofz"]["fact"] == 18.2
    assert "ofz_other" not in by_id
    assert by_id["short"]["fact"] == 20.0
    assert by_id["gold"]["status"] == "under_mild"
    gaps = tp.bond_bucket_gaps(port, [val(p) for p in port], 0.0, regime="bear", key_rate=14.0, prev_band="mid")
    assert gaps["short"] == pytest.approx(0.0)  # 200k цель (20% при 10% LQDT) - (150k корот + 50k ОФЗ 52004) = 0

    accs = [
        {"account_id": "bs1", "account_type": "broker", "label": "БС", "cash_rub": 72_000.0,
         "short_value_rub": 0.0, "report_age_days": 1, "forced_sell_net_rub": 0.0},
    ]
    # В предыдущем тесте: long_ofz gap = 68k, corp gap = 4k (< 5k) -> corp не открывается крошкой 4k
    port_crumb = [
        {"account_id": "bs1", "account_type": "broker", "name": "ОФЗ 26243", "sec_type": "bond",
         "isin": "O1", "secid": "SU26243RMFS4", "duration_days": 2000, "value_rub": 182_000.0},
        {"account_id": "bs1", "account_type": "broker", "name": "Корп", "sec_type": "bond",
         "isin": "C1", "secid": "C1", "duration_days": 600, "value_rub": 296_000.0},
        {"account_id": "bs1", "account_type": "broker", "name": "Корот", "sec_type": "bond",
         "isin": "S1", "secid": "SU29014", "duration_days": 200, "value_rub": 150_000.0},
        {"account_id": "bs1", "account_type": "broker", "name": "Вал", "sec_type": "bond",
         "isin": "F1", "secid": "F1", "faceunit": "CNY", "duration_days": 600, "value_rub": 100_000.0},
        {"account_id": "bs1", "account_type": "broker", "name": "GOLD", "sec_type": "etf",
         "isin": "G1", "secid": "GOLD", "value_rub": 50_000.0},
        {"account_id": "bs1", "account_type": "broker", "name": "LQDT", "sec_type": "etf",
         "isin": "L1", "secid": "LQDT", "quantity": 150_000, "value_rub": 150_000.0},
    ]
    budgets = tp.account_rebalance_budgets(port_crumb, [val(p) for p in port_crumb], accs, regime="bear", today=date(2026, 12, 13))
    alloc = tp.allocate_buckets_asset_location(port_crumb, [val(p) for p in port_crumb], budgets, regime="bear", key_rate=14.0, prev_band="mid")
    assert alloc["allocations"]["bs1"].get("corp", 0.0) == 0.0
    assert alloc["allocations"]["bs1"].get("long_ofz", 0.0) >= 67_000.0


def test_bull_eqmx_priority_on_iis3():
    """В бычьем режиме при недовесе EQMX бюджет ИИС-3 сначала идёт в EQMX, остаток — в корпораты/короткие/валюту."""
    from datetime import date
    port = [
        {"account_id": "bs1", "account_type": "broker", "name": "ОФЗ", "sec_type": "bond",
         "isin": "O1", "secid": "SU26243RMFS4", "duration_days": 2000, "value_rub": 250_000.0},
        {"account_id": "bs1", "account_type": "broker", "name": "Корп", "sec_type": "bond",
         "isin": "C1", "secid": "C1", "duration_days": 600, "value_rub": 200_000.0},
        {"account_id": "bs1", "account_type": "broker", "name": "Корот", "sec_type": "bond",
         "isin": "S1", "secid": "SU29014", "duration_days": 200, "value_rub": 300_000.0},
        {"account_id": "bs1", "account_type": "broker", "name": "Вал", "sec_type": "bond",
         "isin": "F1", "secid": "F1", "faceunit": "CNY", "duration_days": 600, "value_rub": 100_000.0},
        {"account_id": "bs1", "account_type": "broker", "name": "GOLD", "sec_type": "etf",
         "isin": "G1", "secid": "GOLD", "value_rub": 50_000.0},
        {"account_id": "iis1", "account_type": "iis3", "name": "LQDT", "sec_type": "etf",
         "isin": "L1", "secid": "LQDT", "quantity": 100_000, "value_rub": 100_000.0},
    ]
    accs = [
        {"account_id": "bs1", "account_type": "broker", "label": "БС", "cash_rub": 0.0, "short_value_rub": 0.0, "report_age_days": 0},
        {"account_id": "iis1", "account_type": "iis3", "label": "ИИС-3", "cash_rub": 0.0, "short_value_rub": 0.0, "report_age_days": 0},
    ]
    budgets = tp.account_rebalance_budgets(port, [val(p) for p in port], accs, regime="bull", today=date(2026, 12, 13))
    alloc = tp.allocate_buckets_asset_location(port, [val(p) for p in port], budgets, regime="bull", key_rate=14.0, prev_band="mid")
    assert alloc["allocations"]["iis1"].get("stocks", 0.0) == pytest.approx(100_000.0)
    assert alloc["allocations"]["iis1"].get("corp", 0.0) == 0.0


def test_december_piggybank_protects_bs_lqdt_and_keeps_iis3_active():
    """Копилка БС (400 000 ₽) удерживает LQDT/деньги БС от трат, не мешая ИИС-3."""
    from datetime import date
    port = [
        {"account_id": "bs1", "account_type": "broker", "name": "ОФЗ", "sec_type": "bond",
         "isin": "O1", "secid": "SU26243RMFS4", "duration_days": 2000, "value_rub": 250_000.0},
        {"account_id": "bs1", "account_type": "broker", "name": "Корп", "sec_type": "bond",
         "isin": "C1", "secid": "C1", "duration_days": 600, "value_rub": 300_000.0},
        {"account_id": "bs1", "account_type": "broker", "name": "Корот", "sec_type": "bond",
         "isin": "S1", "secid": "SU29014", "duration_days": 200, "value_rub": 150_000.0},
        {"account_id": "bs1", "account_type": "broker", "name": "LQDT", "sec_type": "etf",
         "isin": "L1", "secid": "LQDT", "quantity": 215_000, "value_rub": 215_000.0},
        {"account_id": "iis1", "account_type": "iis3", "name": "КорпИИС", "sec_type": "bond",
         "isin": "C2", "secid": "C2", "duration_days": 600, "value_rub": 150_000.0},
    ]
    accs = [
        {"account_id": "bs1", "account_type": "broker", "label": "БС", "cash_rub": 40_000.0, "short_value_rub": 0.0, "report_age_days": 1},
        {"account_id": "iis1", "account_type": "iis3", "label": "ИИС-3", "cash_rub": 30_000.0, "short_value_rub": 0.0, "report_age_days": 1},
    ]
    budgets = tp.account_rebalance_budgets(
        port, [val(p) for p in port], accs, regime="bear", today=date(2026, 12, 13), iis_piggybank_rub=400_000.0,
    )
    bs_b = budgets["accounts"]["bs1"]
    iis_b = budgets["accounts"]["iis1"]
    assert bs_b["lqdt_sell_floor_rub"] == pytest.approx(215_000.0)
    assert bs_b["lqdt_excess_gross_rub"] == 0.0
    assert bs_b["piggybank_need_rub"] == pytest.approx(40_000.0)
    assert bs_b["cash_avail_rub"] == 0.0
    assert iis_b["cash_avail_rub"] == pytest.approx(30_000.0)  # ИИС-3 не затронут копилкой

    buys = tp.target_buy_suggestions(
        port, val, None, regime="bear", accounts_info=accs, iis_piggybank_rub=400_000.0, piggybank_next_year=2027,
    )
    bs_lqdt_buys = [b for b in buys if b.get("account_id") == "bs1" and b.get("secid") == "LQDT"]
    assert len(bs_lqdt_buys) == 1
    assert bs_lqdt_buys[0]["tag"] == "копилка ИИС"
    assert bs_lqdt_buys[0]["need_rub"] == 40_000
    assert "2027" in bs_lqdt_buys[0]["reason"]

    # Округление вниз (floor): 5 500 ₽ кэша -> 5 000 ₽ в покупке (не просит больше удержанного кэша)
    accs_floor = [
        {"account_id": "bs1", "account_type": "broker", "label": "БС", "cash_rub": 5_500.0, "short_value_rub": 0.0, "report_age_days": 1},
        {"account_id": "iis1", "account_type": "iis3", "label": "ИИС-3", "cash_rub": 0.0, "short_value_rub": 0.0, "report_age_days": 1},
    ]
    buys_floor = tp.target_buy_suggestions(
        port, val, None, regime="bear", accounts_info=accs_floor, iis_piggybank_rub=400_000.0, piggybank_next_year=2027,
    )
    lqdt_floor = [b for b in buys_floor if b.get("account_id") == "bs1" and b.get("secid") == "LQDT"]
    assert len(lqdt_floor) == 1 and lqdt_floor[0]["need_rub"] == 5_000


def test_bs_first_bear_reserve_frees_iis_lqdt_and_december_piggybank():
    """В bear 10% резерв LQDT садится сначала на БС; ИИС-3 освобождает свой LQDT под 0% НДФЛ облигации."""
    from datetime import date
    port = [
        {"account_id": "bs1", "account_type": "broker", "name": "ОФЗ 26243", "sec_type": "bond",
         "isin": "O1", "secid": "SU26243", "duration_days": 2000, "value_rub": 700_000.0},
        {"account_id": "bs1", "account_type": "broker", "name": "GOLD", "sec_type": "etf",
         "isin": "G1", "secid": "GOLD", "value_rub": 54_000.0},
        {"account_id": "bs1", "account_type": "broker", "name": "LQDT", "sec_type": "etf",
         "isin": "LBS", "secid": "LQDT", "quantity": 154_600, "value_rub": 154_600.0},
        {"account_id": "iis1", "account_type": "iis3", "name": "КорпИИС", "sec_type": "bond",
         "isin": "C1", "secid": "C1", "duration_days": 600, "value_rub": 415_000.0},
        {"account_id": "iis1", "account_type": "iis3", "name": "LQDT", "sec_type": "etf",
         "isin": "LIIS", "secid": "LQDT", "quantity": 39_500, "value_rub": 39_500.0},
    ]
    accs = [
        {"account_id": "bs1", "account_type": "broker", "label": "БС", "cash_rub": 0.0, "short_value_rub": 0.0, "report_age_days": 1},
        {"account_id": "iis1", "account_type": "iis3", "label": "ИИС-3", "cash_rub": 0.0, "short_value_rub": 0.0, "report_age_days": 1},
    ]
    b = tp.account_rebalance_budgets(
        port, [val(p) for p in port], accs, regime="bear", today=date(2026, 12, 13), iis_piggybank_rub=400_000.0,
    )
    assert b["target_lqdt_rub"] == pytest.approx(136_310.0)
    assert b["accounts"]["bs1"]["target_lqdt_rub"] == pytest.approx(136_310.0)
    assert b["accounts"]["bs1"]["lqdt_sell_floor_rub"] == pytest.approx(163_572.0)
    assert b["accounts"]["bs1"]["lqdt_excess_gross_rub"] == 0.0
    assert b["accounts"]["iis1"]["target_lqdt_rub"] == 0.0
    assert b["accounts"]["iis1"]["lqdt_excess_gross_rub"] == pytest.approx(30_528.0)


def test_reversal_watch_raises_bear_target_to_15_and_pauses_lqdt_sells():
    """На развороте у SMA50 в bear цель LQDT поднимается до 15%, а продажа избыточного LQDT ставится на паузу."""
    from datetime import date
    assert tp.money_target_pct("bear", reversal_watch=True) == 15.0
    assert tp.short_target_pct("bear", 14.0, reversal_watch=True) == 15.0

    port = [
        {"account_id": "bs1", "account_type": "broker", "name": "ОФЗ 26243", "sec_type": "bond",
         "isin": "O1", "secid": "SU26243", "duration_days": 2000, "value_rub": 500_000.0},
        {"account_id": "bs1", "account_type": "broker", "name": "LQDT", "sec_type": "etf",
         "isin": "LBS", "secid": "LQDT", "quantity": 250_000, "value_rub": 250_000.0},
        {"account_id": "iis1", "account_type": "iis3", "name": "Корп", "sec_type": "bond",
         "isin": "C1", "secid": "C1", "duration_days": 600, "value_rub": 200_000.0},
        {"account_id": "iis1", "account_type": "iis3", "name": "LQDT", "sec_type": "etf",
         "isin": "LIIS", "secid": "LQDT", "quantity": 50_000, "value_rub": 50_000.0},
    ]
    accs = [
        {"account_id": "bs1", "account_type": "broker", "label": "БС", "cash_rub": 0.0, "short_value_rub": 0.0, "report_age_days": 0},
        {"account_id": "iis1", "account_type": "iis3", "label": "ИИС-3", "cash_rub": 0.0, "short_value_rub": 0.0, "report_age_days": 0},
    ]
    single_b = tp.rebalance_budget(port, [val(p) for p in port], 0.0, 0.0, regime="bear", today=date(2026, 12, 13), reversal_watch=True)
    assert single_b["target_lqdt_rub"] == pytest.approx(150_000.0)
    assert single_b["lqdt_excess_gross_rub"] == 0.0

    dual_b = tp.account_rebalance_budgets(port, [val(p) for p in port], accs, regime="bear", today=date(2026, 12, 13), reversal_watch=True)
    assert dual_b["target_lqdt_rub"] == pytest.approx(150_000.0)
    assert dual_b["accounts"]["bs1"]["lqdt_excess_gross_rub"] == 0.0
    assert dual_b["accounts"]["iis1"]["lqdt_excess_gross_rub"] == 0.0
    assert tp.excess_lqdt_funding_sells(
        port, val, 0.0, 0.0, regime="bear", key_rate=14.0, today=date(2026, 12, 13),
        accounts_info=accs, reversal_watch=True,
    ) == []









def test_panel_gap_respects_minimum_ceiling_and_cash_range():
    items = [pos('Ликвидность', 40_000, 'stock', secid='LQDT'),
             pos('ОФЗ 26238', 100_000) | {'duration_days': 3500},
             pos('Короткие', 860_000) | {'duration_days': 90}]
    card = tp.card_data(items, val, 0, regime='bull', key_rate=14)
    buckets = {b['id']: b for b in card['buckets']}
    assert buckets['long_ofz']['fact'] < buckets['long_ofz']['target']
    assert buckets['short']['fact'] > buckets['short']['target']
    assert buckets['money']['fact'] == 4
    assert all(buckets[key]['gap_pp'] == 0 for key in ('long_ofz', 'short', 'money'))
    assert buckets['gold']['gap_pp'] == -5


def test_snapshot_does_not_apply_broker_cost_to_iis():
    item = dict(isin='RU000TEST001', secid='TEST', account_id='iis', quantity=2, value_rub=900)
    cost = dict(isin=item['isin'], secid='TEST', qty=2, cost_rub=1000)
    assert not tp._snapshot_pnl_map([item], val, {'positions': [dict(cost, account_id='broker')]})
    legacy = tp._snapshot_pnl_map([item], val, {'positions': [cost]})
    assert tp._pnl_for_position(legacy, item) == -100


def test_dual_bear_floor_matches_single_account_buffer():
    from datetime import date
    port = [
        {"account_id": "bs1", "account_type": "broker", "name": "ОФЗ", "sec_type": "bond",
         "isin": "O1", "secid": "SU26243", "duration_days": 2000, "value_rub": 890_000.0},
        {"account_id": "iis1", "account_type": "iis3", "name": "LQDT", "sec_type": "etf",
         "isin": "L1", "secid": "LQDT", "value_rub": 110_000.0},
    ]
    accs = [
        {"account_id": "bs1", "account_type": "broker", "cash_rub": 0.0, "short_value_rub": 0.0, "report_age_days": 0},
        {"account_id": "iis1", "account_type": "iis3", "cash_rub": 0.0, "short_value_rub": 0.0, "report_age_days": 0},
    ]
    day = date(2026, 12, 7)
    single = tp.rebalance_budget(port, [val(p) for p in port], 0.0, 0.0, regime="bear", today=day)
    dual = tp.account_rebalance_budgets(port, [val(p) for p in port], accs, regime="bear", today=day)
    floors = sum(a["lqdt_sell_floor_rub"] for a in dual["accounts"].values())
    excess = sum(a["lqdt_excess_gross_rub"] for a in dual["accounts"].values())
    assert dual["target_lqdt_rub"] == pytest.approx(100_000.0)
    assert single["lqdt_sell_floor_rub"] == pytest.approx(120_000.0)
    assert floors == pytest.approx(120_000.0)
    assert single["lqdt_excess_gross_rub"] == excess == 0.0


def test_bear_zero_active_omits_10_20_phrase():
    _set_bear_regime()
    items = [p for p in healthy() if p["sec_type"] != "stock"]
    assert all("10–20%" not in line for line in run(items))
    assert "10–20%" not in (tp.site_line(items, val, 0.0, 0.0, ratings_for(items)) or "")
    assert [t for t in run(_with_active(80_000)) if t.startswith("активная")] == [
        "активная часть 8,0% при цели 10–20% — режим рынка медвежий: акции и EQMX не докупаем, новые деньги направляем в облигации"
    ]


def test_issuer_share_base_demo_numbers_and_other_limits_unchanged():
    import risk

    # Демо: бумага эмитента 69 720 ₽ из 609 817,3 ₽ бумаг + 80 000 ₽ наличных = 689 817,3 ₽ всего счёта.
    # risk.overview делит на стоимость бумаг -> 11.4%; target_portfolio делит на весь счёт -> 10,1%.
    items = [
        pos("Эмитент 1Р1", 69_720.0, isin="RU000DEMO01"),
        pos("КорпАльфа 1Р1", 20_000.0, isin="RU000DEMO02"),
        pos("КорпБета 1Р1", 20_000.0, isin="RU000DEMO03"),
        pos("ОФЗ 26238", 500_097.3, isin="SU26238RMFS4"),
    ]
    assert sum(val(p) for p in items) == pytest.approx(609_817.3)

    r_out = risk.overview(items, val)
    assert r_out is not None
    top = next(row for row in r_out["rows"] if row["title"] == "Крупнейший эмитент")
    assert top["value"] == "11.4%"
    assert top["level"] == "warn"
    assert top["basis"] == "от стоимости бумаг"

    emitters = {"RU000DEMO01": "101", "RU000DEMO02": "102", "RU000DEMO03": "103"}
    sectors = {"101": "Финансы", "102": "Финансы", "103": "Финансы"}
    ratings = {
        "RU000DEMO01": {"rating": "AA", "updated_at": FRESH},
        "RU000DEMO02": {"rating": "AA", "updated_at": FRESH},
        "RU000DEMO03": {"rating": "AA", "updated_at": FRESH},
        "SU26238RMFS4": {"rating": "AAA", "updated_at": FRESH},
    }
    card = tp.card_data(
        items, val, cash_rub=80_000.0, short_value_rub=0.0,
        ratings=ratings, emitters=emitters, sectors=sectors,
        now=NOW, report_age_days=1,
    )
    assert card is not None
    assert "Эмитент 10,1% при пределе 5% от всего счёта" in card["limits"]
    # Отрасль по-прежнему считается от облигационной части (109 720 / 609 817.3 = 18,0%) с прежней подписью
    assert "отрасль Финансы: 18,0% облигаций при пределе 15%" in card["limits"]

    v = tp.violations(
        items, val, cash_rub=80_000.0, short_value_rub=0.0,
        ratings=ratings, emitters=emitters, sectors=sectors,
        now=NOW, report_age_days=1,
    )
    assert "Эмитент 10,1% при пределе 5% от всего счёта" in v
    assert "отрасль Финансы: 18,0% облигаций при пределе 15%" in v

    # Более двух эмитентов сверх предела: база «от всего счёта» пишется один раз компактно
    many = [
        pos("ОФЗ 26238", 760_000.0),
        pos("Альфа 1Р1", 90_000.0),
        pos("Бета 1Р1", 80_000.0),
        pos("Гамма 1Р1", 70_000.0),
    ]
    many_v = run(many, ratings=ratings_for(many))
    assert any(line == "Альфа 9,0%, Бета 8,0% и ещё 1 при пределе 5% от всего счёта" for line in many_v)
