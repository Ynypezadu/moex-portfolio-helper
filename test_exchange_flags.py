"""Слежка за отметками биржи о дефолте (exchange_flags). Без сети, без нейросетей, без Telegram."""
from __future__ import annotations

from typing import Any

import pytest

import db
import exchange_flags as ef
from tg_notifier import DEFAULT_MARK, is_urgent_card, tg_allowed


@pytest.fixture(autouse=True)
def _tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "ef.db")
    import tg_notifier
    monkeypatch.setattr(tg_notifier, "TG_BOT_TOKEN", "")
    db.init_db()
    yield


def bond(isin: str = "RU000B1", price: float = 100.5, **kw: Any) -> dict[str, Any]:
    b = {"isin": isin, "secid": isin, "name": f"Бумага {isin}", "sec_type": "bond", "quantity": 5, "currency": "RUB",
         "report_price": price, "live_price": price, "nominal": 1000, "value_rub": price * 50}
    b.update(kw)
    return b


def card(default: str = "0", tech: str = "0", emitter: str = "1") -> dict[str, Any]:
    return {"HASDEFAULT": default, "HASTECHNICALDEFAULT": tech, "EMITTER_ID": emitter, "ISIN": "x"}


def cards_of(isin: str) -> list[dict[str, Any]]:
    with db.get_conn() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM sent_ideas WHERE isin = ? ORDER BY id", (isin,)).fetchall()]


def run(portfolio, flags: dict[str, dict[str, Any]], today: str | None = None, logs: list | None = None):
    return ef.check(portfolio, lambda key: flags[key], pause=0, log=(logs.append if logs is not None else (lambda *_: None)),
                    today=today)


def cached(isin: str) -> dict[str, Any]:
    return db.get_bond_cards()[isin]["card"]


def test_flag_present_at_first_check_is_site_only():
    p = [bond("B1"), bond("B2")]
    res = run(p, {"B1": card(tech="1"), "B2": card()})
    assert res["site"] == ["B1"] and res["urgent"] == []
    c = cards_of("B1")[0]
    assert c["signal_type"] == ef.SIGNAL_SITE and not tg_allowed(c) and not is_urgent_card(c)
    assert "Биржа отмечает технический дефолт по «Бумага B1»" in c["reason"] and "100,5%" in c["reason"]
    for word in ("присмотр", "рассмотр", "подума"):
        assert word not in c["reason"].lower()
    assert cards_of("B2") == []
    # На следующий день та же отметка — повторной карточки нет
    run(p, {"B1": card(tech="1"), "B2": card()})
    assert len(cards_of("B1")) == 1


def test_flag_appeared_goes_to_telegram_and_scout_watch():
    p = [bond("B1")]
    run(p, {"B1": card()})
    res = run(p, {"B1": card(tech="1")})
    assert res["urgent"] == ["B1"]
    c = cards_of("B1")[0]
    assert c["source_type"] == "portfolio_alert" and c["signal_type"] == "issuer_news"
    assert DEFAULT_MARK in c["reason"] and tg_allowed(c) and is_urgent_card(c)
    assert "B1" in ef.watched()
    import scout
    entry = next(iter(scout.issuers([bond("B1", name="Компания Ромашка БО-1")]).values()))
    assert entry["watch"]


def test_default_on_top_of_technical_default_is_urgent():
    p = [bond("B1")]
    run(p, {"B1": card(tech="1")})              # первый раз — сайт
    res = run(p, {"B1": card(default="1", tech="1")})
    reason = cards_of("B1")[-1]["reason"]
    assert res["urgent"] == ["B1"] and "технический" not in reason.lower()
    assert "дефолт по «Бумага B1»" in reason


@pytest.mark.parametrize("kw, held", [({"price": 20.0}, False), ({}, True)])
def test_quiet_for_held_and_price_below_25(kw, held):
    p = [bond("B1", **kw)]
    if held:
        db.add_held_bond("B1")
    run(p, {"B1": card()})
    res = run(p, {"B1": card(tech="1")})
    assert res["urgent"] == [] and res["site"] == [] and cards_of("B1") == []


def test_flag_cleared_hides_cards_after_3_trading_days():
    p = [bond("B1")]
    run(p, {"B1": card()}, "2026-11-09")
    run(p, {"B1": card(tech="1")}, "2026-11-10")
    assert cards_of("B1")[0]["is_hidden"] in (0, None)
    for day in ("2026-11-11", "2026-11-12"):                 # ср, чт — два дня «0»: ещё не подтверждено
        res = run(p, {"B1": card()}, day)
        assert res["cleared"] == [] and cards_of("B1")[0]["is_hidden"] in (0, None) and "B1" in ef.watched()
    res = run(p, {"B1": card()}, "2026-11-13")                # пт — третий
    assert res["cleared"] == ["B1"] and cards_of("B1")[0]["is_hidden"] == 1 and "B1" not in ef.watched()


def test_weekend_does_not_move_counter_and_confirmation_spans_weekend():
    p = [bond("B1")]
    run(p, {"B1": card(tech="1")}, "2026-11-12")             # чт: первый раз (сайт)
    run(p, {"B1": card()}, "2026-11-13")                     # пт: 1
    for d in ("2026-11-14", "2026-11-15"):                   # сб, вс — не считаются
        run(p, {"B1": card()}, d)
    assert ef.db.get_state(ef.STATE_FLAGS)["B1"]["f"]["HASTECHNICALDEFAULT"]["zero_days"] == 1
    run(p, {"B1": card()}, "2026-11-16")                     # пн: 2
    res = run(p, {"B1": card()}, "2026-11-16")               # повтор в тот же день не считается
    assert res["cleared"] == []
    res = run(p, {"B1": card()}, "2026-11-17")               # вт: 3
    assert res["cleared"] == ["B1"]


def test_reproduce_1113_1117_flap_no_urgent_cache_always_marked():
    names = ["G", "S3", "V", "S4", "E", "B"]
    p = [bond(n, price=100.5 if n == "B" else 10.0) for n in names]
    marked = {n: card("1", "1") for n in names}
    marked["B"] = card("0", "1")
    zero = {n: card() for n in names}
    logs: list = []
    run(p, marked, "2026-11-13")
    run(p, marked, "2026-11-14")
    for day in ("2026-11-15", "2026-11-16"):                  # вс, пн: ISS отдал нули у всех
        res = run(p, zero, day, logs)
        assert res["cleared"] == [] and res["urgent"] == []
        for n in names:
            assert cached(n)["HASDEFAULT"] == marked[n]["HASDEFAULT"] and cached(n)["HASTECHNICALDEFAULT"] == "1"
    assert any("массовое исчезновение" in l for l in logs)
    res = run(p, marked, "2026-11-17")
    assert res["urgent"] == [] and res["site"] == []
    assert [c for c in cards_of("B") if c["signal_type"] == "issuer_news"] == []
    assert cards_of("B")[0]["is_hidden"] in (0, None) and len(cards_of("B")) == 1


def _confirm_clear(p, day_marked="2026-11-02"):
    run(p, {"B1": card(tech="1")}, day_marked)                       # пн
    for d in ("2026-11-03", "2026-11-05", "2026-11-06"):             # 4.11 — праздник
        res = run(p, {"B1": card()}, d)
    assert res["cleared"] == ["B1"]


def test_return_within_10_trading_days_is_site_only_and_watched():
    p = [bond("B1")]
    _confirm_clear(p)
    res = run(p, {"B1": card(tech="1")}, "2026-11-12")               # 4 торговых дня после снятия 6.11
    assert res["urgent"] == [] and res["site"] == ["B1"] and "B1" in ef.watched()
    last = cards_of("B1")[-1]
    assert last["signal_type"] == ef.SIGNAL_SITE and last["is_hidden"] in (0, None)
    assert "биржа вернула отметку после снятия" in last["reason"] and "при первой проверке" not in last["reason"]


def test_returned_card_hides_after_reconfirmed_clear():
    p = [bond("B1")]
    _confirm_clear(p)
    run(p, {"B1": card(tech="1")}, "2026-11-12")
    assert cards_of("B1")[-1]["is_hidden"] in (0, None)
    for day in ("2026-11-13", "2026-11-16"):
        assert run(p, {"B1": card()}, day)["cleared"] == []
        assert cards_of("B1")[-1]["is_hidden"] in (0, None)
    res = run(p, {"B1": card()}, "2026-11-17")
    assert res["cleared"] == ["B1"] and all(c["is_hidden"] == 1 for c in cards_of("B1"))


def test_return_after_10_trading_days_is_urgent():
    p = [bond("B1")]
    _confirm_clear(p)
    res = run(p, {"B1": card(tech="1")}, "2026-11-23")               # >10 торговых дней
    assert res["urgent"] == ["B1"] and "B1" in ef.watched()


def test_per_field_hysteresis_no_false_appearance():
    p = [bond("B1")]
    run(p, {"B1": card("1", "1")}, "2026-11-09")
    res = run(p, {"B1": card("1", "0")}, "2026-11-10")
    assert res["urgent"] == [] and db.get_state(ef.STATE_FLAGS)["B1"]["HASTECHNICALDEFAULT"] == "1"
    assert cached("B1")["HASTECHNICALDEFAULT"] == "1"
    res = run(p, {"B1": card("1", "1")}, "2026-11-11")
    assert res["urgent"] == [] and res["site"] == []
    assert db.get_state(ef.STATE_FLAGS)["B1"]["f"]["HASTECHNICALDEFAULT"]["zero_days"] == 0


def test_escalation_urgent_even_with_mass_guards():
    p = [bond("B1")] + [bond(f"X{i}", price=10.0) for i in range(4)]
    base = {"B1": card(tech="1")}
    base.update({f"X{i}": card("1", "1") for i in range(4)})
    run(p, base, "2026-11-09")
    # день массового сбоя: у X-бумаг нули (массовое исчезновение), у B1 техдефолт -> дефолт
    flags = {f"X{i}": card() for i in range(4)}
    flags["B1"] = card("1", "1")
    res = run(p, flags, "2026-11-10")
    assert res["urgent"] == ["B1"]


def test_mass_appearance_holds_state_then_urgent_on_next_trading_day():
    p = [bond(f"B{i}") for i in range(3)]
    run(p, {f"B{i}": card(emitter=str(i)) for i in range(3)}, "2026-11-09")
    logs: list = []
    marked = {f"B{i}": card(tech="1", emitter=str(i)) for i in range(3)}
    res = run(p, marked, "2026-11-10", logs)                  # вт: три РАЗНЫХ эмитента сразу
    assert res["urgent"] == [] and sorted(res["site"]) == ["B0", "B1", "B2"]
    assert any("массовое появление" in l for l in logs)
    assert all(c["signal_type"] == ef.SIGNAL_SITE for i in range(3) for c in cards_of(f"B{i}"))
    st = db.get_state(ef.STATE_FLAGS)
    assert all(st[f"B{i}"]["HASTECHNICALDEFAULT"] == "0" and st[f"B{i}"]["mass_new"] == "2026-11-10" for i in range(3))
    assert all(cached(f"B{i}")["HASTECHNICALDEFAULT"] == "0" for i in range(3)) and ef.watched() == set()
    res = run(p, marked, "2026-11-10")                        # повтор в тот же день — ничего нового
    assert res["urgent"] == [] and all(len(cards_of(f"B{i}")) == 1 for i in range(3))
    res = run(p, marked, "2026-11-11")                        # ср: отметки держатся — обычное «новое»
    assert sorted(res["urgent"]) == ["B0", "B1", "B2"] and ef.watched() == {"B0", "B1", "B2"}
    assert all(is_urgent_card(next(c for c in cards_of(f"B{i}") if c["signal_type"] == "issuer_news")) for i in range(3))
    assert all(db.get_state(ef.STATE_FLAGS)[f"B{i}"]["HASTECHNICALDEFAULT"] == "1" for i in range(3))
    assert all("mass_new" not in db.get_state(ef.STATE_FLAGS)[f"B{i}"] for i in range(3))


def test_mass_appearance_that_vanishes_next_day_stays_silent():
    p = [bond(f"B{i}") for i in range(3)]
    run(p, {f"B{i}": card(emitter=str(i)) for i in range(3)}, "2026-11-09")
    res = run(p, {f"B{i}": card(tech="1", emitter=str(i)) for i in range(3)}, "2026-11-10")
    assert sorted(res["site"]) == ["B0", "B1", "B2"] and res["cleared"] == []
    # В сам день массового появления карточки видимы: ждём подтверждения на следующий торговый день.
    assert all(len(cards_of(f"B{i}")) == 1 and cards_of(f"B{i}")[0]["is_hidden"] in (0, None) for i in range(3))
    res = run(p, {f"B{i}": card(emitter=str(i)) for i in range(3)}, "2026-11-11")
    assert res["urgent"] == [] and sorted(res["cleared"]) == ["B0", "B1", "B2"] and ef.watched() == set()
    assert all("mass_new" not in db.get_state(ef.STATE_FLAGS)[f"B{i}"] for i in range(3))
    assert all(len(cards_of(f"B{i}")) == 1 and cards_of(f"B{i}")[0]["is_hidden"] == 1 for i in range(3))
    res = run(p, {f"B{i}": card(tech="1", emitter=str(i)) for i in range(3)}, "2026-11-12")   # и снова массово — снова ждём
    assert res["urgent"] == []


def test_mass_card_hidden_on_partial_resolution():
    """Частичное снятие (один флаг остался, второй ушёл) тоже прячет карточку «возможно, сбой»."""
    p = [bond(f"B{i}") for i in range(3)]
    run(p, {f"B{i}": card(emitter=str(i)) for i in range(3)}, "2026-11-09")
    run(p, {f"B{i}": card(default="1", tech="1", emitter=str(i)) for i in range(3)}, "2026-11-10")  # массовое 1/1
    assert all(any("возможно, сбой данных биржи" in c["reason"] for c in cards_of(f"B{i}")) for i in range(3))
    # B0 подтверждается (дефолт остался), B1/B2 гаснут — mass-карточка прячется у всех
    run(p, {"B0": card(default="1", tech="0", emitter="0"), "B1": card(emitter="1"), "B2": card(emitter="2")}, "2026-11-11")
    for i in range(3):
        mass = [c for c in cards_of(f"B{i}") if "возможно, сбой данных биржи" in c["reason"]]
        assert mass and all(c["is_hidden"] == 1 for c in mass)


def test_mass_appearance_not_confirmed_on_weekend():
    p = [bond(f"B{i}") for i in range(3)]
    run(p, {f"B{i}": card(emitter=str(i)) for i in range(3)}, "2026-11-12")
    marked = {f"B{i}": card(tech="1", emitter=str(i)) for i in range(3)}
    run(p, marked, "2026-11-13")                              # пт
    assert run(p, marked, "2026-11-14")["urgent"] == []       # сб: торгов нет, ждём
    assert run(p, marked, "2026-11-15")["urgent"] == []       # вс
    assert db.get_state(ef.STATE_FLAGS)["B0"]["mass_new"] == "2026-11-13"
    assert sorted(run(p, marked, "2026-11-16")["urgent"]) == ["B0", "B1", "B2"]   # пн


def test_three_issues_of_one_issuer_is_not_mass_urgent_at_once():
    """Перекрёстный дефолт: у эмитента 3 выпуска в портфеле, отметки у всех сразу — это настоящее событие."""
    p = [bond(f"B{i}") for i in range(3)]
    run(p, {f"B{i}": card(emitter="77") for i in range(3)}, "2026-11-09")
    res = run(p, {f"B{i}": card(tech="1", emitter="77") for i in range(3)}, "2026-11-10")
    assert sorted(res["urgent"]) == ["B0", "B1", "B2"] and ef.watched() == {"B0", "B1", "B2"}


def test_mass_counts_only_non_quiet_bonds_and_distinct_emitters():
    db.add_held_bond("Q1")
    db.add_held_bond("Q2")
    p = [bond("B0"), bond("B1"), bond("Q1"), bond("Q2"), bond("L1", price=10.0)]
    em = {"B0": "0", "B1": "1", "Q1": "2", "Q2": "3", "L1": "4"}
    run(p, {k: card(emitter=e) for k, e in em.items()}, "2026-11-09")
    res = run(p, {k: card(tech="1", emitter=e) for k, e in em.items()}, "2026-11-10")
    # тихие (после дефолта, цена <25%) не считаются: остались 2 эмитента — обычное «новое» срочно, сбоя нет
    assert sorted(res["urgent"]) == ["B0", "B1"]


def test_unknown_emitter_counts_by_issue():
    p = [bond(f"B{i}") for i in range(3)]
    no_emitter = lambda **kw: {**card(**kw), "EMITTER_ID": ""}  # noqa: E731
    run(p, {f"B{i}": no_emitter() for i in range(3)}, "2026-11-09")
    res = run(p, {f"B{i}": no_emitter(tech="1") for i in range(3)}, "2026-11-10")
    assert res["urgent"] == [] and sorted(res["site"]) == ["B0", "B1", "B2"]


def test_fetch_failure_does_not_move_counter():
    p = [bond("B1")]
    run(p, {"B1": card(tech="1")}, "2026-11-09")
    run(p, {"B1": card()}, "2026-11-10")

    def boom(key):
        raise RuntimeError("сеть")
    res = ef.check(p, boom, pause=0, log=lambda *_: None, today="2026-11-11")
    assert res["failed"] == ["B1"]
    run(p, {"B1": {"HASDEFAULT": "", "HASTECHNICALDEFAULT": None}}, "2026-11-12")
    assert db.get_state(ef.STATE_FLAGS)["B1"]["f"]["HASTECHNICALDEFAULT"]["zero_days"] == 1
    res = run(p, {"B1": card()}, "2026-11-13")
    assert res["cleared"] == [] and db.get_state(ef.STATE_FLAGS)["B1"]["f"]["HASTECHNICALDEFAULT"]["zero_days"] == 2


def test_quiet_bonds_keep_counter_and_stay_silent():
    db.add_held_bond("B1")
    p = [bond("B1")]
    run(p, {"B1": card(tech="1")}, "2026-11-09")
    for d in ("2026-11-10", "2026-11-11", "2026-11-12"):
        res = run(p, {"B1": card()}, d)
    assert res["cleared"] == ["B1"] and cards_of("B1") == []


def test_old_state_format_migrates_without_false_urgent():
    db.set_state(ef.STATE_FLAGS, {"B1": {"HASDEFAULT": "0", "HASTECHNICALDEFAULT": "1", "seen": "2026-11-16"}})
    p = [bond("B1")]
    res = run(p, {"B1": card("0", "1")}, "2026-11-17")
    assert res["urgent"] == [] and res["site"] == []
    res = run(p, {"B1": card("0", "0")}, "2026-11-18")        # старый формат: счётчик 0 -> снятие не сразу
    assert res["cleared"] == []
    assert cached("B1")["HASTECHNICALDEFAULT"] == "1"


def test_fetch_failure_or_unknown_value_keeps_state():
    p = [bond("B1")]
    run(p, {"B1": card()})

    def boom(key):
        raise RuntimeError("сеть")
    res = ef.check(p, boom, pause=0, log=lambda *_: None)
    assert res["failed"] == ["B1"]
    res = run(p, {"B1": {"HASDEFAULT": "", "HASTECHNICALDEFAULT": None}})
    assert res["failed"] == ["B1"]
    assert {k: v for k, v in db.get_state(ef.STATE_FLAGS)["B1"].items() if k not in ("seen", "f")} == \
        {"HASDEFAULT": "0", "HASTECHNICALDEFAULT": "0"}
    res = run(p, {"B1": card(tech="1")})
    assert res["urgent"] == ["B1"]              # после сбоя — по-прежнему «появилась», а не «первый раз»


def test_stocks_ignored_and_sold_bond_forgotten_after_30_days():
    stock = {"isin": "S1", "secid": "S1", "name": "Акция", "sec_type": "stock", "quantity": 1}
    ef.check([stock, bond("B1")], lambda k: card(), pause=0, log=lambda *_: None, today="2026-11-01")
    assert set(db.get_state(ef.STATE_FLAGS)) == {"B1"}
    ef.check([stock], lambda k: {}, pause=0, log=lambda *_: None, today="2026-11-10")   # пустой отчёт — помним
    assert set(db.get_state(ef.STATE_FLAGS)) == {"B1"}
    res = ef.check([bond("B1")], lambda k: card(tech="1"), pause=0, log=lambda *_: None, today="2026-11-11")
    assert res["urgent"] == ["B1"]                      # вернулась с новой отметкой — срочно, а не «впервые»
    ef.check([stock], lambda k: {}, pause=0, log=lambda *_: None, today="2026-12-20")
    assert db.get_state(ef.STATE_FLAGS) == {} and ef.watched() == set()


def test_site_card_survives_quiet_mode():
    import learning
    run([bond("B1")], {"B1": card(tech="1")})
    learning.quiet_visible_cards()
    assert cards_of("B1")[0]["is_hidden"] in (0, None)


def test_no_second_urgent_card_after_scout_default_card():
    import learning
    p = [bond("B1")]
    run(p, {"B1": card()})
    learning.save_idea({"ticker_or_isin": "B1", "isin": "B1", "sec_type": "bond", "action": "🚨",
                        "reason": f"Эмитент {DEFAULT_MARK}.", "signal_type": "issuer_news"}, "portfolio_alert")
    res = run(p, {"B1": card(tech="1")})
    assert res["urgent"] == ["B1"] and len(cards_of("B1")) == 1 and "B1" in ef.watched()


def test_error_midway_keeps_state_of_done_bonds(monkeypatch):
    p = [bond("B1"), bond("B2")]
    run(p, {"B1": card(), "B2": card()})
    calls = []

    def save_idea(*a, **k):
        calls.append(1)
        raise RuntimeError("база занята")
    import learning
    original = learning.save_idea
    monkeypatch.setattr(learning, "save_idea", save_idea)
    res = run(p, {"B1": card(tech="1"), "B2": card(tech="1")})
    assert res["failed"] == ["B1", "B2"] and calls, res
    assert "B1" in ef.watched() and "B2" in ef.watched()    # присмотр включён до записи карточки
    monkeypatch.setattr(learning, "save_idea", original)
    res = run(p, {"B1": card(tech="1"), "B2": card(tech="1")})
    assert res["urgent"] == ["B1", "B2"] and len(cards_of("B1")) == 1   # завтра карточка всё-таки создаётся


def test_flagged_issuer_first_in_watch_queue():
    import scout
    from datetime import date
    db.set_state(ef.STATE_WATCH, ["B9"])
    big = bond("B1", price=60.0, ytm=30.0, name="Альфа БО-1", value_rub=900_000)       # кредитный стресс, крупная
    small = bond("B9", name="Бета БО-1", value_rub=1_000)
    q = scout.watch_queue([big, small], {}, date(2026, 11, 13))
    assert q[0]["bonds"][0]["isin"] == "B9"


# --- аудит 18.11: И1 (правило «половина обнулилась» убрано, предел на массовые дни) ---------------------------

def test_two_marked_one_really_cleared_is_counted_not_mass():
    """Раньше: ≥2 отмеченных и половина обнулилась = «массовый сбой» навсегда, карточка висела вечно."""
    p = [bond("B1"), bond("B2")]
    both = {"B1": card(tech="1", emitter="1"), "B2": card(tech="1", emitter="2")}
    run(p, both, "2026-11-09")
    one_cleared = {"B1": card(emitter="1"), "B2": card(tech="1", emitter="2")}
    logs: list = []
    for d in ("2026-11-10", "2026-11-11"):
        assert run(p, one_cleared, d, logs)["cleared"] == []
    res = run(p, one_cleared, "2026-11-12")
    assert res["cleared"] == ["B1"] and cards_of("B1")[0]["is_hidden"] == 1
    assert not any("массовое исчезновение" in l for l in logs)


def _mass_zero_run(day, p, marked, logs=None):
    return run(p, {b["isin"]: card() for b in p}, day, logs)


def test_mass_zero_day_counts_at_most_5_trading_days_in_a_row():
    from datetime import date, timedelta
    from calendar_utils import is_trading_day
    names = ["B1", "B2", "B3"]
    p = [bond(n) for n in names]
    marked = {n: card("1", "1", emitter=n) for n in names}
    run(p, marked, "2026-11-02")
    days, d = [], date(2026, 11, 3)
    while len(days) < 8:                                 # 8 торговых дней подряд (выходные и 4.11 пропускаем)
        if is_trading_day(d):
            days.append(d.isoformat())
        d += timedelta(days=1)
    for n, day in enumerate(days[:5], 1):                # 5 «массовых» дней: нули не засчитываются
        logs: list = []
        res = _mass_zero_run(day, p, marked, logs)
        assert res["cleared"] == [] and any("массовое исчезновение" in l for l in logs), (n, day)
        assert all(db.get_state(ef.STATE_FLAGS)[x]["f"]["HASDEFAULT"]["zero_days"] == 0 for x in names)
    zd = lambda: db.get_state(ef.STATE_FLAGS)["B1"]["f"]["HASDEFAULT"]["zero_days"]  # noqa: E731
    _mass_zero_run(days[5], p, marked)                   # 6-й день: дальше подтверждение идёт как обычно
    assert zd() == 1
    _mass_zero_run(days[6], p, marked)
    assert zd() == 2
    res = _mass_zero_run(days[7], p, marked)             # третий обычный день — снятие подтверждено у всех трёх
    assert sorted(res["cleared"]) == names
    assert all(db.get_state(ef.STATE_FLAGS)[x]["HASDEFAULT"] == "0" for x in names)


def test_mass_zero_streak_resets_after_normal_day_and_rerun_same_day_is_stable():
    names = ["B1", "B2", "B3"]
    p = [bond(n) for n in names]
    marked = {n: card("1", "1", emitter=n) for n in names}
    run(p, marked, "2026-11-02")
    for day in ("2026-11-03", "2026-11-03", "2026-11-05"):          # повтор в тот же день счётчик не двигает
        _mass_zero_run(day, p, marked)
    assert db.get_state(ef.STATE_MASS)["zero_streak"] == 2
    run(p, marked, "2026-11-06")                                   # день без нулей — подряд идущие сброшены
    assert db.get_state(ef.STATE_MASS)["zero_streak"] == 0
    run(p, marked, "2026-11-07")                                   # суббота — счётчик не трогаем
    assert db.get_state(ef.STATE_MASS)["zero_streak"] == 0


def test_escalation_is_not_silenced_by_recent_technical_card():
    p = [bond("B1")]
    run(p, {"B1": card()}, "2026-11-10")
    run(p, {"B1": card(tech="1")}, "2026-11-11")          # появление техдефолта — срочная карточка с маркером
    res = run(p, {"B1": card(default="1", tech="1")}, "2026-11-12")
    urgent = [c for c in cards_of("B1") if c["signal_type"] == "issuer_news"]
    assert res["urgent"] == ["B1"] and len(urgent) == 2
    assert "дефолт по «Бумага B1»" in urgent[-1]["reason"]
    assert "технический" not in urgent[-1]["reason"].lower()


def test_dedup_window_follows_check_day():
    import learning
    from tg_notifier import DEFAULT_MARK
    p = [bond("B1")]
    run(p, {"B1": card()}, "2026-11-11")
    learning.save_idea({"ticker_or_isin": "B1", "isin": "B1", "sec_type": "bond", "action": "🚨",
                        "reason": f"Эмитент {DEFAULT_MARK}.", "signal_type": "issuer_news"}, "portfolio_alert")
    with db.get_conn() as conn:
        conn.execute("UPDATE sent_ideas SET created_at = ? WHERE isin = 'B1'", ("2026-11-10T12:00:00+00:00",))
    res = run(p, {"B1": card(tech="1")}, "2026-11-12")    # 2 дня до today, больше 7 дней до стенных часов
    assert res["urgent"] == ["B1"]
    assert len([c for c in cards_of("B1") if c["signal_type"] == "issuer_news"]) == 1


def test_quiet_flag_surfaces_after_price_recovers():
    p_cheap = [bond("B1", price=20.0)]
    run(p_cheap, {"B1": card(default="1")}, "2026-11-10")
    assert cards_of("B1") == []
    res = run([bond("B1", price=90.0)], {"B1": card(default="1")}, "2026-11-11")
    assert res["site"] == ["B1"] and res["urgent"] == []
    card_row = cards_of("B1")[0]
    assert card_row["signal_type"] == ef.SIGNAL_SITE
    assert "дефолт по «Бумага B1»" in card_row["reason"]


def test_quiet_appearance_surfaces_when_hold_is_lifted():
    p = [bond("B1")]
    db.add_held_bond("B1")
    run(p, {"B1": card()}, "2026-11-10")
    run(p, {"B1": card(tech="1")}, "2026-11-11")
    assert cards_of("B1") == []
    db.set_state(db.HELD_BONDS_KEY, [])
    res = run(p, {"B1": card(tech="1")}, "2026-11-12")
    assert res["urgent"] == ["B1"]
    assert cards_of("B1")[0]["signal_type"] == "issuer_news"
