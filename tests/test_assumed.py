"""Тесты «сделок по умолчанию» (assumed.py, docs/protocols/assumed-trades.md).
Без сети, без нейросетей, без Telegram; своя временная база."""
from __future__ import annotations

import sqlite3
from datetime import date, datetime, time
from typing import Any

import pytest

import assumed
import benefit_book
import bond_picker
import db
import moex_client
import trades

ISIN = "RU0009024277"
BOND = "RU000A0BOND01"
OPENED = "2026-11-10"          # день совета
TODAY = date(2026, 11, 20)


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "as.db")
    import tg_notifier
    monkeypatch.setattr(tg_notifier, "TG_BOT_TOKEN", "")
    monkeypatch.setattr(trades, "_live_price", lambda item: None)
    monkeypatch.setattr(trades, "get_index_value", lambda name: 100.0)
    monkeypatch.setattr(moex_client, "get_lot_info", lambda secid, sec_type=None: {"lot": 1, "step": 0.5})
    monkeypatch.setattr(assumed, "_close_on", lambda secid, day: None)
    yield


# ---------------------------------------------------------------------------- помощники

def resolve(secid: str) -> str | None:
    return {"LKOH": ISIN}.get(secid)


def idea(signal: str | None = "div_rally", action: str = "🟢 КУПИТЬ (дивидендное ралли)", direction: int = 1,
         secid: str = "LKOH", price: float = 1000.0) -> int:
    kw: dict[str, Any] = {"direction": direction}
    if signal:
        kw["signal_type"] = signal
    return db.save_idea(secid, action, "1 мес", "—", "тест", source_type="market_idea", entry_price=price,
                        name="Лукойл", sec_type="stock", secid=secid, **kw)


def stock_row(qty: float, isin: str = ISIN, secid: str = "LKOH") -> dict[str, Any]:
    return {"isin": isin, "name": "Лукойл", "sec_type": "stock", "quantity": qty, "currency": "RUB",
            "value_rub": qty * 1000.0, "secid": secid}


def bond_row(qty: float) -> dict[str, Any]:
    return {"isin": BOND, "name": "Бонд", "sec_type": "bond", "quantity": qty, "currency": "RUB",
            "report_price": 99.0, "nominal": 1000, "value_rub": qty * 990.0, "secid": "BOND1"}


def backdate(trade_id: int, opened: str = OPENED, closed: str | None = None) -> None:
    with db.get_conn() as conn:
        conn.execute("UPDATE user_trades SET opened_at = ? WHERE id = ?", (f"{opened}T09:00:00+00:00", trade_id))
        if closed:
            conn.execute("UPDATE user_trades SET closed_at = ? WHERE id = ?", (f"{closed}T09:00:00+00:00", trade_id))


def report(day: str, deals: list[dict[str, Any]] | None = None, period_from: str | None = None) -> dict[str, Any]:
    return {"report_date": day, "trades": deals or [], "period_from": period_from}


def upload(items: list[dict[str, Any]], rep: dict[str, Any], shorts: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Как загрузка отчёта: снимок до, перезапись портфеля и шортов, сверка."""
    before = assumed.snapshot()
    db.save_portfolio(items)
    db.save_shorts(shorts or [])
    result = assumed.reconcile(before, rep, resolve=resolve, today=TODAY)
    db.set_state("account", {"report_date": rep["report_date"]})
    return result


def new_trade(held: float = 0.0, **idea_kw: Any) -> tuple[int, int]:
    """Сделка-предположение по сигналу; в портфеле до совета held бумаг. Возвращает (id сделки, id идеи)."""
    if held:
        db.save_portfolio([stock_row(held)])
    iid = idea(**idea_kw)
    tid = trades.assume_from_signal(iid)
    assert tid
    backdate(tid)
    return tid, iid


def confirmed_trade() -> tuple[int, int]:
    """Подтверждённая сделка: базы нет, портфель 11.11 показал 10 шт."""
    tid, iid = new_trade()
    upload([stock_row(10)], report("2026-11-11"))
    assert db.get_trade(tid)["basis"] == "confirmed"
    return tid, iid


# ---------------------------------------------------------------------------- 1. открытие

def test_signal_opens_assumed_trade_with_advised_qty():
    # Сигнал div_rally: сделка assumed, штук на 10 тыс. ₽, base_qty — сколько было в портфеле
    db.save_portfolio([stock_row(3)])
    tid = trades.assume_from_signal(idea())
    t = db.get_trade(tid)
    assert t["basis"] == "assumed" and t["quantity"] == 10 and t["advised_qty"] == 10 and t["base_qty"] == 3
    assert t["price_src"] == "signal" and t["status"] == "open"


def test_signal_does_not_open_short_or_plain_idea_but_accept_button_does():
    # Шорт и идея без сигнала сами не открываются; «Принял» (open_from_idea) открывает как assumed
    short = idea("imoex_exclusion_short", "🔴 ШОРТ", -1)
    plain = idea(None)
    assert trades.assume_from_signal(short) is None and trades.assume_from_signal(plain) is None
    assert db.get_trades() == []
    tid = trades.open_from_idea(plain)
    assert db.get_trade(tid)["basis"] == "assumed"


# ---------------------------------------------------------------------------- 2. сверка, вход

def test_entry_confirmed_by_portfolio_increase():
    # Бумаги прибавилось ровно по совету -> confirmed, quantity = прибавка, заметки нет
    tid, _ = new_trade(held=3)
    upload([stock_row(13)], report("2026-11-12"))
    t = db.get_trade(tid)
    assert t["basis"] == "confirmed" and t["quantity"] == 10 and t["note"] is None


def test_entry_confirmed_with_different_qty_leaves_note():
    # Прибавка не равна совету -> quantity по портфелю, в note сказано про несовпадение
    tid, _ = new_trade(held=3)
    upload([stock_row(7)], report("2026-11-12"))
    t = db.get_trade(tid)
    assert t["basis"] == "confirmed" and t["quantity"] == 4 and "по портфелю" in t["note"] and "в совете 10" in t["note"]


def test_entry_not_seen_after_grace_days():
    # Прибавки нет, отчёт на 2 дня позже совета -> not_seen, закрыта
    tid, _ = new_trade(held=3)
    result = upload([stock_row(3)], report("2026-11-12"))
    t = db.get_trade(tid)
    assert t["basis"] == "not_seen" and t["status"] == "closed"
    assert [e["what"] for e in result["events"]] == ["not_seen"]


@pytest.mark.parametrize("day", ["2026-11-10", "2026-11-11"])
def test_entry_within_grace_untouched(day):
    # Отчёт в тот же день или на 1 день позже совета -> запись не тронута
    tid, _ = new_trade(held=3)
    upload([stock_row(3)], report(day))
    t = db.get_trade(tid)
    assert t["basis"] == "assumed" and t["status"] == "open"


def test_entry_older_report_untouched():
    # Отчёт старше совета -> запись не тронута, даже с прибавкой
    tid, _ = new_trade(held=3)
    upload([stock_row(13)], report("2026-11-09"))
    assert db.get_trade(tid)["basis"] == "assumed"


def test_entry_confirmed_by_report_deal():
    # Покупка из отчёта с датой >= дня совета -> confirmed с ценой и штуками отчёта (а не по прибавке остатков)
    tid, _ = new_trade(held=3)
    deals = [{"isin": ISIN, "kind": "buy", "qty": 7, "price": 1010.0, "date": "2026-11-10"}]
    upload([stock_row(10)], report("2026-11-10", deals))
    t = db.get_trade(tid)
    assert t["basis"] == "confirmed" and t["quantity"] == 7 and t["entry_price"] == 1010.0 and t["price_src"] == "report"
    assert t["status"] == "open"


def test_entry_report_deal_before_advice_day_not_counted():
    # Покупка раньше дня совета не засчитывается
    tid, _ = new_trade(held=3)
    deals = [{"isin": ISIN, "kind": "buy", "qty": 7, "price": 1010.0, "date": "2026-11-09"}]
    upload([stock_row(3)], report("2026-11-10", deals))
    assert db.get_trade(tid)["basis"] == "assumed"


def test_entry_huge_jump_is_unclear():
    # Прибавка больше совета в >5 раз без сделок -> unclear (похоже на сплит), закрыта
    tid, _ = new_trade(held=3)
    upload([stock_row(63)], report("2026-11-12"))
    t = db.get_trade(tid)
    assert t["basis"] == "unclear" and t["status"] == "closed"


def test_not_seen_revived_by_next_report():
    # not_seen, а следующий отчёт показывает бумагу -> confirmed и сделка снова open
    tid, _ = new_trade(held=3)
    upload([stock_row(3)], report("2026-11-12"))
    assert db.get_trade(tid)["basis"] == "not_seen"
    upload([stock_row(13)], report("2026-11-14"))
    t = db.get_trade(tid)
    assert t["basis"] == "confirmed" and t["status"] == "open" and t["quantity"] == 10


def test_old_manual_trade_without_base_qty_never_changed():
    # Старая запись manual без base_qty сверкой не меняется вообще
    tid = db.open_trade({"idea_id": None, "isin": ISIN, "secid": "LKOH", "sec_type": "stock", "name": "Лукойл",
                         "direction": 1, "entry_price": 1000.0, "quantity": 5, "amount_rub": 5000.0})
    backdate(tid)
    before = db.get_trade(tid)
    upload([], report("2026-11-18"))
    after = db.get_trade(tid)
    assert after["basis"] == "manual" and after["status"] == "open" and after["quantity"] == 5
    assert {k: v for k, v in after.items() if k != "updated_at"} == {k: v for k, v in before.items() if k != "updated_at"}


# ---------------------------------------------------------------------------- 3. сверка, выход

def sold_trade() -> tuple[int, int]:
    tid, iid = confirmed_trade()
    assert trades.assume_exit(iid)
    backdate(tid, closed="2026-11-12")
    t = db.get_trade(tid)
    assert t["status"] == "closed" and t["exit_basis"] == "assumed"
    return tid, iid


def test_assume_exit_closes_with_assumed_basis():
    # Сигнал продажи -> сделка closed, exit_basis='assumed'
    tid, _ = sold_trade()
    assert db.get_trade(tid)["exit_price_src"] == "signal"


def test_exit_confirmed_when_paper_gone():
    # Бумаги нет -> выход подтверждён портфелем
    tid, _ = sold_trade()
    upload([], report("2026-11-13"))
    t = db.get_trade(tid)
    assert t["exit_basis"] == "confirmed" and t["status"] == "closed"


def test_exit_not_done_reopens_trade():
    # Бумага вся на месте, отчёт на >=2 дня позже продажи -> сделка снова open
    tid, _ = sold_trade()
    upload([stock_row(10)], report("2026-11-14"))
    t = db.get_trade(tid)
    assert t["status"] == "open" and t["exit_basis"] is None and t["closed_at"] is None


def test_exit_partial_reopens_with_remainder():
    # Осталась часть -> open, quantity = остаток, в note сказано про частичную продажу
    tid, _ = sold_trade()
    upload([stock_row(4)], report("2026-11-14"))
    t = db.get_trade(tid)
    assert t["status"] == "open" and t["quantity"] == 4 and "частично" in t["note"]


def test_bought_and_sold_between_reports_is_unclear():
    # Вход assumed + выход assumed, остатки пусты, сделок нет -> unclear
    tid, iid = new_trade()
    assert trades.assume_exit(iid)
    backdate(tid, closed="2026-11-11")
    upload([], report("2026-11-13"))
    assert db.get_trade(tid)["basis"] == "unclear"


def test_open_confirmed_trade_closed_when_paper_vanished():
    # Открытая confirmed-сделка без сигнала продажи, бумаги в новом отчёте нет (>=2 дня) -> closed, exit confirmed
    tid, _ = confirmed_trade()
    upload([], report("2026-11-13"))
    t = db.get_trade(tid)
    assert t["status"] == "closed" and t["exit_basis"] == "confirmed" and t["exit_price_src"] == "market"


# ---------------------------------------------------------------------------- 4. две сделки на бумагу

def test_two_assumed_trades_share_one_increase():
    # Две assumed-сделки на одну бумагу и одна прибавка: прибавка делится, сумма не больше прибавки
    t1, _ = new_trade()
    t2 = trades.assume_from_signal(idea())
    backdate(t2, "2026-11-11")
    upload([stock_row(15)], report("2026-11-13"))
    a, b = db.get_trade(t1), db.get_trade(t2)
    # остаток без дат — сначала самой поздней записи, остальное — более ранней
    assert b["basis"] == "confirmed" and b["quantity"] == 10
    total = sum(x["quantity"] for x in (a, b) if x["basis"] == "confirmed")
    assert total <= 15
    assert a["basis"] == "confirmed" and a["quantity"] == 5


def test_two_assumed_trades_increase_smaller_than_advice():
    # Прибавка 10 при двух советах по 10: вторая не получает ту же прибавку
    t1, _ = new_trade()
    t2 = trades.assume_from_signal(idea())
    backdate(t2, "2026-11-11")
    upload([stock_row(10)], report("2026-11-13"))
    got = sum(db.get_trade(x)["quantity"] for x in (t1, t2) if db.get_trade(x)["basis"] == "confirmed")
    assert got <= 10


# ---------------------------------------------------------------------------- 5. шорт

def test_short_accept_then_negative_balance_confirms():
    # «Принял» шорт -> assumed, direction -1; отрицательный остаток в отчёте -> confirmed
    iid = idea(None, "🔴 ШОРТ", -1)
    tid = trades.open_from_idea(iid)
    backdate(tid)
    t = db.get_trade(tid)
    assert t["basis"] == "assumed" and t["direction"] == -1
    upload([], report("2026-11-12"), shorts=[{"isin": ISIN, "name": "Лукойл", "quantity": -10, "report_price": 1000.0}])
    t = db.get_trade(tid)
    assert t["basis"] == "confirmed" and t["quantity"] == 10


# ---------------------------------------------------------------------------- 6. старый отчёт

def test_older_report_changes_nothing():
    # Загрузка отчёта старше прежнего: ничего не меняется, skipped заполнен
    tid, _ = new_trade(held=3)
    db.set_state("account", {"report_date": "2026-11-15"})
    result = upload([stock_row(13)], report("2026-11-12"))
    assert result["skipped"] and result["events"] == []
    assert db.get_trade(tid)["basis"] == "assumed"


# ---------------------------------------------------------------------------- 7. кнопки и показ

def test_decline_and_accept_again():
    # decline -> declined/closed; повторное «Принял» возвращает ту же сделку assumed/open
    tid, iid = new_trade()
    assert trades.decline(tid)
    t = db.get_trade(tid)
    assert t["basis"] == "declined" and t["status"] == "closed"
    assert trades.entry_state(iid) == "declined"
    assert trades.open_from_idea(iid) == tid
    t = db.get_trade(tid)
    assert t["basis"] == "assumed" and t["status"] == "open"
    assert not trades.decline(999)


def test_not_sold_reopens():
    # «Не продавал» -> сделка снова open
    tid, iid = confirmed_trade()
    trades.assume_exit(iid)
    assert trades.not_sold(tid)
    t = db.get_trade(tid)
    assert t["status"] == "open" and t["exit_basis"] is None
    assert not trades.not_sold(tid)


def test_set_size_makes_assumed_manual():
    # Вписанные штуки делают запись настоящей (manual)
    tid, _ = new_trade()
    trades.set_size(tid, 7)
    t = db.get_trade(tid)
    assert t["basis"] == "manual" and t["quantity"] == 7


def test_alerts_text_depends_on_basis():
    # Подсказки: у assumed — «(если купили по сигналу)», у confirmed — нет
    tid, _ = new_trade()
    db.set_trade_fields(tid, last_price=900.0)
    texts = [t for _, t in trades._alerts_for(trades.view(db.get_trade(tid)))]
    assert texts and all("(если купили по сигналу)" in t for t in texts)
    db.set_trade_fields(tid, basis="confirmed")
    texts = [t for _, t in trades._alerts_for(trades.view(db.get_trade(tid)))]
    assert texts and all("если купили" not in t for t in texts)


def test_summary_counts_only_real_closed():
    # summary не считает закрытые assumed / declined / not_seen
    ids = []
    for basis in ("assumed", "declined", "not_seen", "confirmed"):
        iid = idea(secid="LKOH" if basis == "assumed" else f"T{len(ids)}")
        tid = trades.open_from_idea(iid)
        db.set_trade_fields(tid, basis=basis, status="closed", exit_price=1100.0, closed_at=db._now(),
                            **({"exit_basis": "confirmed"} if basis == "confirmed" else {}))
        ids.append(tid)
    views = [trades.view(db.get_trade(i)) for i in ids]
    assert trades.summary(views[:3]) == {"closed": 0}
    assert trades.summary(views)["closed"] == 1


# ---------------------------------------------------------------------------- 8. облигации

def pick_row(kind: str = "pick", created: str = "2026-11-10T09:00:00+00:00", qty: int = 10) -> dict[str, Any]:
    return {"run_id": "r1", "kind": kind, "isin": BOND, "secid": "BOND1", "name": "Бонд", "quantity": qty,
            "price_limit": 99.5, "cost_rub": 9950.0, "created_at": created, "details": {"accrued": 5.0}}


def set_bought_at(pick_id: int, day: str = OPENED) -> None:
    with db.get_conn() as conn:
        conn.execute("UPDATE bond_picks SET bought_at = ? WHERE id = ?", (f"{day}T09:00:00+00:00", pick_id))


def get_pick(pick_id: int) -> dict[str, Any]:
    return next(p for p in db.get_bond_picks() if p["id"] == pick_id)


def test_bond_shown_pick_confirmed_by_portfolio_increase():
    # Строка pick/shown, бумаги в портфеле стало больше -> bought, basis confirmed, bought_qty = прибавка
    (pid,) = db.save_bond_picks([pick_row()])
    db.save_portfolio([bond_row(5)])
    upload([bond_row(15)], report("2026-11-12"))
    p = get_pick(pid)
    assert p["status"] == "bought" and p["details"]["basis"] == "confirmed" and p["bought_qty"] == 10


@pytest.fixture
def client(monkeypatch):
    from fastapi.testclient import TestClient
    import app as app_module
    monkeypatch.setattr(app_module, "auth_dependency", lambda request: None)
    return TestClient(app_module.app)


def test_bond_one_click_buy_assumed_then_confirmed(client):
    # «Купил» без quantity -> basis assumed, бумага в портфеле; отчёт с ней -> confirmed
    (pid,) = db.save_bond_picks([pick_row()])
    assert client.post(f"/api/bond-picks/{pid}/bought", headers={"X-Requested-With": "XMLHttpRequest"}, json={}).status_code == 200
    assert get_pick(pid)["details"]["basis"] == "assumed"
    assert {p["isin"]: p["quantity"] for p in db.get_portfolio()}[BOND] == 10
    set_bought_at(pid)
    upload([bond_row(10)], report("2026-11-12"))
    p = get_pick(pid)
    assert p["status"] == "bought" and p["details"]["basis"] == "confirmed"


def test_bond_one_click_buy_not_seen_cancelled(client):
    # «Купил» одним нажатием, отчёт без бумаги на >=2 дня позже -> cancelled, basis not_seen
    (pid,) = db.save_bond_picks([pick_row()])
    assert client.post(f"/api/bond-picks/{pid}/bought", headers={"X-Requested-With": "XMLHttpRequest"}, json={}).status_code == 200
    set_bought_at(pid)
    upload([], report("2026-11-13"))
    p = get_pick(pid)
    assert p["status"] == "cancelled" and p["details"]["basis"] == "not_seen"


def test_bond_typed_quantity_is_manual_and_not_overwritten(client):
    # «Купил» с quantity -> manual; сверка цифру не меняет, только отмечает checked_report
    (pid,) = db.save_bond_picks([pick_row()])
    assert client.post(f"/api/bond-picks/{pid}/bought", headers={"X-Requested-With": "XMLHttpRequest"}, json={"quantity": 10}).status_code == 200
    assert get_pick(pid)["details"]["basis"] == "manual"
    set_bought_at(pid)
    upload([bond_row(7)], report("2026-11-12"))
    p = get_pick(pid)
    assert p["details"]["basis"] == "manual" and p["bought_qty"] == 10 and p["details"]["checked_report"] == "2026-11-12"


def test_bond_swap_shown_sold_by_decrease():
    # Строка swap/shown, бумаги стало меньше -> sold, confirmed, bought_qty = убыль
    (pid,) = db.save_bond_picks([pick_row("swap", qty=8)])
    db.save_portfolio([bond_row(20)])
    db.set_state("account", {"report_date": "2026-11-09"})
    upload([bond_row(12)], report("2026-11-12"))
    p = get_pick(pid)
    assert p["status"] == "sold" and p["details"]["basis"] == "confirmed" and p["bought_qty"] == 8


def test_bond_vanished_without_pick_row_no_events():
    # Бумага без строки подбора исчезла — событий нет
    db.save_portfolio([bond_row(5)])
    result = upload([], report("2026-11-12"))
    assert result["events"] == []


def test_bought_since_report_skips_already_checked():
    # Покупка, сверенная с отчётом (checked_report), в «куплено после отчёта» не считается
    (pid,) = db.save_bond_picks([pick_row()])
    db.set_bond_pick_status(pid, "bought", 10, 99.5, expect=("shown",), at="2026-11-12T09:00:00+00:00")
    assert bond_picker.bought_since_report("2026-11-10") > 0
    db.set_bond_pick_detail(pid, "checked_report", "2026-11-12")
    assert bond_picker.bought_since_report("2026-11-10") == 0.0


# ---------------------------------------------------------------------------- 9. книга пользы

def book_trade(basis: str, **kw: Any) -> dict[str, Any]:
    t = {"basis": basis, "signal_type": "div_rally", "status": "open", "direction": 1, "entry_price": 1000.0,
         "last_price": 1050.0, "exit_price": None, "quantity": 10, "amount_rub": 10_000.0, "name": basis,
         "opened_at": "2026-11-01T09:00:00+00:00", "closed_at": None, "updated_at": "2026-11-10T09:00:00+00:00",
         "exit_basis": None, "price_src": "report", "sec_type": "stock"}
    t.update(kw)
    return t


def build(trade_list: list[dict[str, Any]], picks: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return benefit_book.build({"trades": trade_list, "picks": picks or [], "rate_series": [("2026-10-31", 15.0)]}, "2026-11-20")


def real_n(book: dict[str, Any]) -> int:
    return sum(r["n"] for r in book["real"])


def test_benefit_book_assumed_is_pending_only():
    # assumed: не в real и не в total, но в pending (n, amount_rub)
    book = build([book_trade("assumed")])
    assert real_n(book) == 0 and book["total"]["n"] == 0
    assert book["pending"]["n"] == 1 and book["pending"]["amount_rub"] == 10_000.0


def test_benefit_book_confirmed_is_real():
    # confirmed попадает в real и в total
    book = build([book_trade("confirmed")])
    assert real_n(book) == 1 and book["total"]["n"] == 1 and book["pending"]["n"] == 0


@pytest.mark.parametrize("basis", ["declined", "not_seen"])
def test_benefit_book_declined_and_not_seen_nowhere(basis):
    # declined / not_seen не видны ни в real, ни в pending
    book = build([book_trade(basis, status="closed", closed_at="2026-11-05T09:00:00+00:00", exit_price=1000.0)])
    assert real_n(book) == 0 and book["pending"]["n"] == 0 and book["pending"]["unclear_n"] == 0


def test_benefit_book_confirmed_with_assumed_exit_counts_as_open():
    # confirmed + closed + exit_basis assumed считается как открытая
    book = build([book_trade("confirmed", status="closed", exit_basis="assumed", exit_price=1050.0,
                             closed_at="2026-11-05T09:00:00+00:00")])
    row = book["real"][0]
    assert row["open_n"] == 1 and any("выход ждёт" in n for n in row["notes"])


def test_benefit_book_unclear_goes_to_pending():
    # unclear -> pending.unclear_n, в real нет
    book = build([book_trade("unclear", status="closed", exit_price=1000.0, closed_at="2026-11-05T09:00:00+00:00")])
    assert book["pending"]["unclear_n"] == 1 and real_n(book) == 0


# ---------------------------------------------------------------------------- 10. разбор отчёта

def test_vtb_parser_trades_and_period():
    # Покупки/продажи с датами; сделка РЕПО пропускается; период — начало и конец
    import vtb_parser
    rows = [
        (None, "Отчет за период с 26.10.2026 по 27.10.2026"),
        (None, "Наименование", "Дата", "Вид сделки", "Количество\n(шт.)", "Цена"),
        (None, "ГМКНорНик а.о., 1-01, RU0007288411", "2026-10-26", "Продажа", 60.0, 110.0),
        (None, "ЛУКОЙЛ, 1-01, RU0009024277", "2026-10-27", "Покупка", 1.0, 5000.0),
        (None, "ЛУКОЙЛ, 1-01, RU0009024277", "2026-10-27", "Сделка РЕПО", 5.0, 4000.0),
    ]
    assert vtb_parser._extract_period(rows) == ("2026-10-26", "2026-10-27")
    assert vtb_parser._extract_trades(rows) == [
        {"isin": "RU0007288411", "kind": "sell", "qty": 60.0, "price": 110.0, "date": "2026-10-26"},
        {"isin": "RU0009024277", "kind": "buy", "qty": 1.0, "price": 5000.0, "date": "2026-10-27"},
    ]


# ---------------------------------------------------------------------------- 11. миграция

def test_migration_old_user_trades_become_manual(tmp_path):
    # Старая таблица user_trades без новых колонок -> строка на месте, basis manual, колонки добавлены
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute("""CREATE TABLE user_trades (
        id INTEGER PRIMARY KEY AUTOINCREMENT, idea_id INTEGER UNIQUE, isin TEXT, secid TEXT, sec_type TEXT, name TEXT,
        direction INTEGER NOT NULL, entry_price REAL NOT NULL, benchmark TEXT, bench_entry REAL, target_pct REAL,
        horizon_days INTEGER, opened_at TEXT NOT NULL, last_price REAL, last_bench REAL, updated_at TEXT,
        alerts_sent TEXT DEFAULT '', status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','closed')),
        exit_price REAL, closed_at TEXT, quantity REAL, amount_rub REAL, stop_pct REAL)""")
    conn.execute("INSERT INTO user_trades (idea_id, isin, direction, entry_price, opened_at, quantity) "
                 "VALUES (1, ?, 1, 100.0, '2026-10-01T09:00:00+00:00', 5)", (ISIN,))
    conn.commit()
    conn.close()
    db._INITIALIZED_PATHS.discard(path)
    db.init_db(path)
    rows = db.get_trades(db_path=path)
    assert len(rows) == 1 and rows[0]["basis"] == "manual" and rows[0]["quantity"] == 5
    assert {"basis", "exit_basis", "base_qty", "advised_qty", "price_src", "exit_price_src", "note"} <= set(rows[0])


# ---------------------------------------------------------------------------- 12. сайт

def test_site_decline_and_not_sold_routes(client):
    # POST decline и not-sold работают (и дают 404, когда делать нечего)
    tid, iid = new_trade()
    assert client.post(f"/api/trades/{tid}/not-sold", headers={"X-Requested-With": "XMLHttpRequest"}).status_code == 404
    assert client.post(f"/api/trades/{tid}/decline", headers={"X-Requested-With": "XMLHttpRequest"}).status_code == 200
    assert db.get_trade(tid)["basis"] == "declined"
    assert client.post(f"/api/trades/{tid}/decline", headers={"X-Requested-With": "XMLHttpRequest"}).status_code == 404
    t3 = trades.open_from_idea(idea(secid="SBER"))
    db.set_trade_fields(t3, basis="confirmed")
    assert trades.assume_exit(db.get_trade(t3)["idea_id"])
    assert client.post(f"/api/trades/{t3}/not-sold", headers={"X-Requested-With": "XMLHttpRequest"}).status_code == 200
    assert db.get_trade(t3)["status"] == "open"


def test_index_shows_waiting_trade_and_decline_button(client):
    # Главная: «ждёт отчёта ВТБ», кнопка «Не покупал», нет поля size-qty
    new_trade()
    r = client.get("/")
    assert r.status_code == 200
    assert "ждёт отчёта ВТБ" in r.text and "Не покупал" in r.text
    assert 'class="size-input size-qty"' not in r.text


# ---------------------------------------------------------------------------- 13. аудит кода 14.11

def manual_trade(with_base: bool) -> tuple[int, int]:
    """Сделка, вписанная руками: старая (без base_qty) или предположение, которому пользователь вписал штуки."""
    iid = idea()
    tid = trades.open_from_idea(iid, quantity=2)
    backdate(tid)
    if not with_base:
        with db.get_conn() as conn:
            conn.execute("UPDATE user_trades SET base_qty = NULL WHERE id = ?", (tid,))
    assert db.get_trade(tid)["basis"] == "manual"
    return tid, iid


@pytest.mark.parametrize("with_base", [False, True])
def test_sell_signal_never_closes_manual_trade(with_base):
    # п. 1: сигнал «продать» не закрывает сделку, вписанную руками — иначе «выход ждёт отчёта» навсегда
    tid, iid = manual_trade(with_base)
    assert trades.assume_exit(iid) is False
    t = db.get_trade(tid)
    assert t["status"] == "open" and t["exit_basis"] is None
    assert trades.entry_state(iid) == "real"       # в Telegram — обычный текст «продать», без оговорки


def test_one_report_purchase_does_not_confirm_two_trades():
    # п. 2: две записи по одной бумаге и одна покупка 20 шт. в отчёте — подтверждено не больше 20
    t1, _ = new_trade()
    t2, _ = new_trade()
    backdate(t2, opened="2026-11-11")
    deals = [{"isin": ISIN, "kind": "buy", "qty": 20, "price": 1000.0, "date": "2026-11-11"}]
    upload([stock_row(20)], report("2026-11-14", deals))
    a, b = db.get_trade(t1), db.get_trade(t2)
    assert a["basis"] == "confirmed" and a["quantity"] == 10
    assert b["basis"] == "confirmed" and b["quantity"] == 10
    assert a["quantity"] + b["quantity"] == 20


def test_one_report_sale_does_not_confirm_two_exits():
    # п. 2: одна продажа 10 шт. в отчёте закрывает выход только одной из двух записей
    t1, i1 = new_trade()
    t2, i2 = new_trade()
    backdate(t2, opened="2026-11-11")
    upload([stock_row(20)], report("2026-11-11"))
    assert trades.assume_exit(i1) and trades.assume_exit(i2)
    for tid in (t1, t2):
        backdate(tid, opened=db.get_trade(tid)["opened_at"][:10], closed="2026-11-12")
    deals = [{"isin": ISIN, "kind": "sell", "qty": 10, "price": 1100.0, "date": "2026-11-12"}]
    upload([stock_row(10)], report("2026-11-14", deals))
    srcs = sorted(str(db.get_trade(t)["exit_price_src"]) for t in (t1, t2))
    assert srcs.count("report") == 1


def test_reconcile_never_closes_or_reopens_manual_trade():
    # п. 3: вписал цифры сам, а бумаги в отчёте нет (другой счёт) — сверка сделку не закрывает
    tid, _ = manual_trade(with_base=True)
    upload([], report("2026-11-15"))
    assert db.get_trade(tid)["status"] == "open" and db.get_trade(tid)["basis"] == "manual"
    # «Закрыл» на ручной сделке — выход сразу настоящий, и сверка не открывает её обратно
    trades.close(tid)
    assert db.get_trade(tid)["exit_basis"] == "manual"
    upload([stock_row(50)], report("2026-11-18"))
    assert db.get_trade(tid)["status"] == "closed"


def test_close_on_confirmed_trade_waits_for_report():
    # п. 3: «Закрыл» на подтверждённой портфелем сделке — выход-предположение, отчёт уточнит
    tid, _ = confirmed_trade()
    trades.close(tid)
    assert db.get_trade(tid)["exit_basis"] == "assumed"


def _not_seen_trade() -> int:
    tid, _ = new_trade()
    upload([], report("2026-11-13"))
    assert db.get_trade(tid)["basis"] == "not_seen"
    return tid


def test_not_seen_bought_and_sold_takes_exit_from_report():
    # п. 4: not_seen, в отчёте покупка и продажа, в остатках пусто — выход из продаж отчёта, а не выдуманный
    tid = _not_seen_trade()
    deals = [{"isin": ISIN, "kind": "buy", "qty": 10, "price": 1000.0, "date": "2026-11-14"},
             {"isin": ISIN, "kind": "sell", "qty": 10, "price": 1080.0, "date": "2026-11-15"}]
    upload([], report("2026-11-16", deals))
    t = db.get_trade(tid)
    assert t["basis"] == "confirmed" and t["status"] == "closed"
    assert t["exit_basis"] == "confirmed" and t["exit_price"] == 1080.0 and t["exit_price_src"] == "report"


def test_not_seen_bought_without_sale_in_report_is_unclear():
    # п. 4: покупка в отчёте есть, в остатках пусто, продажи не видно — unclear, в настоящие деньги не идёт
    tid = _not_seen_trade()
    deals = [{"isin": ISIN, "kind": "buy", "qty": 10, "price": 1000.0, "date": "2026-11-14"}]
    upload([], report("2026-11-16", deals))
    t = db.get_trade(tid)
    assert t["basis"] == "unclear" and t["status"] == "closed"
    book = benefit_book.build({"trades": [{**t, "signal_type": "div_rally"}], "picks": [], "rate_pct": 15.0}, "2026-11-20")
    assert real_n(book) == 0 and book["pending"]["unclear_n"] == 1


def test_manual_numbers_on_closed_unclear_do_not_make_exit_real():
    # п. 4: вписал штуки в закрытую «не удалось проверить» — вход настоящий, выдуманный выход настоящим не стал
    tid = _not_seen_trade()
    db.set_trade_fields(tid, basis="unclear")
    trades.set_size(tid, 5)
    t = db.get_trade(tid)
    assert t["basis"] == "manual" and t["exit_basis"] == "unclear"
    assert trades.summary([trades.view(t)]) == {"closed": 0}
    trades.set_exit(tid, 1100.0)                      # вписал цену продажи — теперь выход настоящий
    assert db.get_trade(tid)["exit_basis"] == "manual"


def test_cancelled_bond_row_cannot_be_bought(client, monkeypatch):
    # Отменённая строка видна без кнопки покупки.
    (pid,) = db.save_bond_picks([{"run_id": "v1", "kind": "pick", "isin": "RU000A1", "secid": "A1", "name": "Бумага А",
                                 "emitter_id": "E1", "quantity": 10, "price_limit": 99.0, "cost_rub": 10_000.0,
                                 "yield_pct": 15.0, "free_rub": 30_000.0, "text": "", "details": {"kind": "corp", "no": 1}}])
    assert client.post(f"/api/bond-picks/{pid}/bought", headers={"X-Requested-With": "XMLHttpRequest"}, json={}).status_code == 200
    set_bought_at(pid)
    upload([], report("2026-11-13"))
    assert get_pick(pid)["status"] == "cancelled"
    html = client.get("/").text
    assert "в отчёте не видно" in html and f"bondAccept({pid}, this)" not in html
    assert f"bondPick({pid}, 'mute')" not in html
    assert client.post(f"/api/bond-picks/{pid}/bought", headers={"X-Requested-With": "XMLHttpRequest"}, json={}).status_code == 409
    assert get_pick(pid)["status"] == "cancelled"


def test_bond_basis_written_before_status(client, monkeypatch):
    # п. 7: основание пишется до смены статуса — при сбое строка не читается как вписанная руками
    (pid,) = db.save_bond_picks([pick_row()])
    seen: list[Any] = []
    real = db.set_bond_pick_status

    def spy(pick_id, status, *a, **kw):
        seen.append(get_pick(pick_id)["details"].get("basis"))
        return real(pick_id, status, *a, **kw)

    monkeypatch.setattr(db, "set_bond_pick_status", spy)
    assert client.post(f"/api/bond-picks/{pid}/bought", headers={"X-Requested-With": "XMLHttpRequest"}, json={}).status_code == 200
    (sid,) = db.save_bond_picks([pick_row("swap")])
    db.save_portfolio([bond_row(10)])
    assert client.post(f"/api/bond-picks/{sid}/sold", headers={"X-Requested-With": "XMLHttpRequest"}, json={}).status_code == 200
    assert seen == ["assumed", "assumed"]


def _rally_state(iid: int, sell_day: str) -> None:
    import div_rally
    db.set_state(div_rally.STATE_KEY, {"positions": {"LKOH:2026-11-21": {
        "secid": "LKOH", "name": "Лукойл", "record_date": "2026-11-21", "buy_day": "2026-11-10",
        "sell_day": sell_day, "idea_id": iid}}})
    # Без позиции в портфеле div_rally больше не шлёт «ПРОДАТЬ» (11.12)
    db.save_portfolio([stock_row(10)])


def _run_rally(monkeypatch, sent: list[str], today: date) -> None:
    import div_rally
    monkeypatch.setattr(div_rally, "get_index_constituents", lambda name: [])
    monkeypatch.setattr(div_rally, "fetch_dividends", lambda secid: [{"record_date": "2026-11-21", "amount": 50.0}])
    monkeypatch.setattr(div_rally, "is_trading_day", lambda day: True)
    monkeypatch.setattr(div_rally.time, "sleep", lambda s: None)
    monkeypatch.setattr(div_rally, "pause_reason", lambda: None)
    monkeypatch.setattr(div_rally, "_log_gap_shorts", lambda *a, **k: 0)
    monkeypatch.setattr(div_rally, "send_telegram_text", lambda text: sent.append(text) or True)
    div_rally.run(today)


@pytest.mark.parametrize("basis,maybe", [("assumed", True), ("not_seen", True), ("unclear", True), ("confirmed", False)])
def test_late_rally_reminder_has_caveat_only_when_unconfirmed(monkeypatch, basis, maybe):
    # п. 6: в позднем напоминании «сигнал вовремя не ушёл» оговорка есть, пока портфель покупку не подтвердил
    tid, iid = new_trade()
    db.set_trade_fields(tid, basis=basis)
    _rally_state(iid, "2026-11-19")
    sent: list[str] = []
    _run_rally(monkeypatch, sent, date(2026, 11, 20))
    assert len(sent) == 1 and "Продайте" in sent[0]
    assert ("если покупали по сигналу" in sent[0]) is maybe


def test_rally_sell_survives_failing_assume_exit(monkeypatch):
    # п. 8: сбой записи выхода не обрывает прогон, «продать» уходит один раз
    tid, iid = new_trade()
    _rally_state(iid, "2026-11-20")
    monkeypatch.setattr(trades, "assume_exit", lambda idea_id: (_ for _ in ()).throw(RuntimeError("база занята")))
    sent: list[str] = []
    _run_rally(monkeypatch, sent, date(2026, 11, 20))
    _run_rally(monkeypatch, sent, date(2026, 11, 20))
    assert len(sent) == 1 and "ПРОДАТЬ" in sent[0]


def test_no_report_date_changes_nothing():
    # п. 9: дата отчёта не прочиталась — ничего не подтверждаем и не опровергаем
    tid, _ = new_trade()
    res = upload([stock_row(10)], {"report_date": None, "trades": [], "period_from": None})
    assert res["events"] == [] and db.get_trade(tid)["basis"] == "assumed"


def test_jump_check_uses_quantity_when_advice_is_empty():
    # п. 9: совет пуст — скачок сравниваем с количеством записи
    tid, _ = new_trade()
    db.set_trade_fields(tid, advised_qty=None, quantity=10)
    upload([stock_row(500)], report("2026-11-12"))
    assert db.get_trade(tid)["basis"] == "unclear"


def test_book_signal_price_note_counts_only_counted_trades():
    # п. 9: «по цене сигнала» считаем только по сделкам, вошедшим в цифру (без суммы — не вошла)
    book = build([book_trade("confirmed", price_src="signal"),
                  book_trade("confirmed", price_src="signal", amount_rub=None)])
    notes = " ".join(book["real"][0]["notes"])
    assert "по цене сигнала, а не вашей: 1 " in notes


def test_index_exit_caveat_wording():
    # п. 6: у шорта оговорка «если открывали шорт», у покупки — «если покупали»; подтверждённым — без оговорки
    import imoex_rebalance as ir
    for entry in (None, "assumed", "not_seen", "unclear"):
        assert "открывали шорт" in ir._exit_caveat("exc", entry)
    for entry in ("assumed", "not_seen", "unclear"):
        assert "покупали по сигналу" in ir._exit_caveat("inc", entry)
    assert ir._exit_caveat("inc", "real") == "" and ir._exit_caveat("exc", "real") == "" and ir._exit_caveat("inc", None) == ""


# ---------------------------------------------------------------------------- 14. консилиум 14.11

def deal(kind: str, qty: float | None, price: float | None, day: str | None, isin: str = ISIN) -> dict[str, Any]:
    return {"isin": isin, "kind": kind, "qty": qty, "price": price, "date": day}


def test_second_upload_does_not_confirm_second_trade_with_same_shares():
    # п. 1: покупка 10 шт., две записи. Первая подтверждена; повторная загрузка не подтверждает вторую теми же штуками
    t1, _ = new_trade()
    t2, _ = new_trade()
    backdate(t2, opened="2026-11-11")
    upload([stock_row(10)], report("2026-11-11"))
    # остаток без дат — самой поздней записи; первая ждёт дальше
    assert db.get_trade(t2)["basis"] == "confirmed" and db.get_trade(t1)["basis"] == "assumed"
    upload([stock_row(10)], report("2026-11-11"))
    upload([stock_row(10)], report("2026-11-14"))
    assert db.get_trade(t1)["basis"] == "not_seen"
    real = [t for t in db.get_trades() if assumed.is_real(t)]
    assert sum(t["quantity"] for t in real) == 10


def test_second_upload_does_not_reuse_report_deals():
    # п. 1: то же по сделкам отчёта — одна покупка 10 шт. в двух загрузках не даёт 20 настоящих
    t1, _ = new_trade()
    t2, _ = new_trade()
    backdate(t2, opened="2026-11-11")
    deals = [deal("buy", 10, 1000.0, "2026-11-11")]
    upload([stock_row(10)], report("2026-11-11", deals))
    upload([stock_row(10)], report("2026-11-14", deals))
    real = [t for t in db.get_trades() if assumed.is_real(t)]
    assert sum(t["quantity"] for t in real) == 10


def test_selling_own_long_does_not_confirm_short():
    # п. 2: было +100, продал 10 (стало +90) — это не шорт
    db.save_portfolio([stock_row(100)])
    tid = trades.open_from_idea(idea("imoex_exclusion_short", "🔴 ШОРТ", -1))
    backdate(tid)
    upload([stock_row(90)], report("2026-11-14", [deal("sell", 10, 1000.0, "2026-11-11")]))
    assert db.get_trade(tid)["basis"] == "not_seen"


def test_short_confirmed_only_for_negative_part():
    # п. 2: было +5, стало −10: шорт подтверждён на 10, а не на 15
    db.save_portfolio([stock_row(5)])
    tid = trades.open_from_idea(idea("imoex_exclusion_short", "🔴 ШОРТ", -1))
    backdate(tid)
    upload([], report("2026-11-12"), shorts=[{"isin": ISIN, "name": "Лукойл", "quantity": -10, "report_price": 1000.0}])
    t = db.get_trade(tid)
    assert t["basis"] == "confirmed" and t["quantity"] == 10


def test_one_share_sold_does_not_close_whole_trade():
    # п. 3: продажа 1 шт. из отчёта не закрывает запись на 10 — частичная продажа, осталось 9
    tid, iid = sold_trade()
    upload([stock_row(9)], report("2026-11-15", [deal("sell", 1, 1200.0, "2026-11-12")]))
    t = db.get_trade(tid)
    assert t["status"] == "open" and t["quantity"] == 9 and "частично" in t["note"]
    assert t["exit_price"] is None


def test_own_shares_before_signal_make_exit_unclear_not_closed():
    # п. 4: до сигнала было 100 своих, купил 10 по сигналу, потом продал старые 100 — запись не закрываем наугад
    tid, _ = new_trade(held=100)
    upload([stock_row(110)], report("2026-11-12"))
    assert db.get_trade(tid)["basis"] == "confirmed" and db.get_trade(tid)["quantity"] == 10
    upload([stock_row(10)], report("2026-11-16"))
    t = db.get_trade(tid)
    assert t["exit_basis"] == "unclear" and t["exit_basis"] != "confirmed"
    assert trades.summary([trades.view(t)]) == {"closed": 0}


def test_own_shares_before_signal_exit_decided_by_dated_deals():
    # п. 4: то же, но в отчёте есть продажа 10 шт. после сигнала — выход подтверждён по ней
    tid, _ = new_trade(held=100)
    upload([stock_row(110)], report("2026-11-12"))
    upload([stock_row(100)], report("2026-11-16", [deal("sell", 10, 1100.0, "2026-11-15")]))
    t = db.get_trade(tid)
    assert t["status"] == "closed" and t["exit_basis"] == "confirmed" and t["exit_price"] == 1100.0


def test_two_trades_one_base_share_the_remainder():
    # п. 4: две записи по 10 с одной базой, осталось 10 — держит одна, вторая продана (а не обе «на месте»)
    t1, _ = new_trade()
    t2, _ = new_trade()
    backdate(t2, opened="2026-11-11")
    upload([stock_row(20)], report("2026-11-12"))
    assert [db.get_trade(t)["quantity"] for t in (t1, t2)] == [10, 10]
    upload([stock_row(10)], report("2026-11-16"))
    assert sorted(db.get_trade(t)["status"] for t in (t1, t2)) == ["closed", "open"]


def test_confirmed_quantity_capped_by_advice():
    # п. 5: совет на 10, в портфеле прибавилось 40 — по сигналу учтено 10, остальное в заметке
    tid, _ = new_trade()
    upload([stock_row(40)], report("2026-11-12"))
    t = db.get_trade(tid)
    assert t["basis"] == "confirmed" and t["quantity"] == 10 and "40" in t["note"]
    # и по сделкам отчёта: купил 10 и позже ещё 90
    tid2, _ = new_trade(secid="LKOH")
    backdate(tid2, opened="2026-11-13")
    upload([stock_row(140)], report("2026-11-14", [deal("buy", 10, 1000.0, "2026-11-13"), deal("buy", 90, 1010.0, "2026-11-14")]))
    assert db.get_trade(tid2)["quantity"] == 10


def test_editing_confirmed_trade_makes_it_manual_and_manual_exit_is_kept():
    # п. 6: правка количества у подтверждённой записи делает её ручной; ручной выход сверка не перезаписывает
    tid, _ = confirmed_trade()
    trades.set_size(tid, 7)
    assert db.get_trade(tid)["basis"] == "manual"
    tid2, _ = new_trade()
    trades.close(tid2, 1234.0)                       # пользователь закрыл сам и вписал цену
    assert db.get_trade(tid2)["exit_basis"] == "manual"
    upload([stock_row(17)], report("2026-11-14", [deal("buy", 10, 1000.0, "2026-11-11"), deal("sell", 10, 900.0, "2026-11-12")]))
    t = db.get_trade(tid2)
    assert t["exit_basis"] == "manual" and t["exit_price"] == 1234.0 and t["status"] == "closed"


def test_close_date_is_deal_or_report_date_not_upload_time():
    # п. 7: дата закрытия — день сделки из отчёта (или день отчёта), а не момент загрузки
    tid, _ = confirmed_trade()
    upload([], report("2026-11-15", [deal("sell", 10, 1100.0, "2026-11-13")]))
    assert assumed.msk_day(db.get_trade(tid)["closed_at"]) == "2026-11-13"
    tid2, _ = new_trade()
    backdate(tid2, opened="2026-11-16")
    upload([stock_row(10)], report("2026-11-16"))
    upload([], report("2026-11-19"))                 # сделок в отчёте нет — день отчёта
    t = db.get_trade(tid2)
    assert t["status"] == "closed" and assumed.msk_day(t["closed_at"]) == "2026-11-19"
    tid3, _ = new_trade()
    backdate(tid3, opened="2026-11-16")
    upload([], report("2026-11-19"))                 # «в отчёте не видно» — тоже день отчёта
    assert assumed.msk_day(db.get_trade(tid3)["closed_at"]) == "2026-11-19"


def test_not_seen_window_counts_to_report_date_not_today():
    # п. 8: 30 дней считаем от сигнала до ДАТЫ ОТЧЁТА: отчёт от 20.11, загруженный через два месяца, сделку вернёт
    tid, _ = new_trade()
    upload([], report("2026-11-13"))
    assert db.get_trade(tid)["basis"] == "not_seen"
    before = assumed.snapshot()
    db.save_portfolio([stock_row(10)])
    assumed.reconcile(before, report("2026-11-20"), resolve=resolve, today=date(2027, 1, 20))
    assert db.get_trade(tid)["basis"] == "confirmed"
    # а отчёт позже 30 дней от сигнала — уже нет
    tid2, _ = new_trade()
    backdate(tid2, opened="2026-11-21")
    upload([stock_row(10)], report("2026-11-24"))
    assert db.get_trade(tid2)["basis"] == "not_seen"
    upload([stock_row(20)], report("2026-12-30"))
    assert db.get_trade(tid2)["basis"] == "not_seen"


def test_cancelled_bond_row_restored_by_next_report(client):
    # п. 8: строка облигации «в отчёте не видно» возвращается, если следующий отчёт показал прибавку
    (pid,) = db.save_bond_picks([pick_row()])
    assert client.post(f"/api/bond-picks/{pid}/bought", headers={"X-Requested-With": "XMLHttpRequest"}, json={}).status_code == 200
    set_bought_at(pid)
    upload([], report("2026-11-13"))
    assert get_pick(pid)["status"] == "cancelled"
    upload([bond_row(10)], report("2026-11-16"))
    p = get_pick(pid)
    assert p["status"] == "bought" and p["details"]["basis"] == "confirmed" and p["bought_qty"] == 10


def test_bond_purchase_before_pick_was_shown_is_not_by_advice():
    # п. 9: покупка в отчёте раньше дня показа подбора — не по совету: строку не трогаем
    (pid,) = db.save_bond_picks([pick_row(created="2026-11-12T09:00:00+00:00")])
    db.save_portfolio([bond_row(5)])
    upload([bond_row(15)], report("2026-11-14", [deal("buy", 10, 98.0, "2026-11-10", isin=BOND)]))
    assert get_pick(pid)["status"] == "shown"
    # а покупка после показа — по совету, цена и день из сделки
    upload([bond_row(25)], report("2026-11-16", [deal("buy", 10, 98.5, "2026-11-13", isin=BOND)]))
    p = get_pick(pid)
    assert p["status"] == "bought" and p["bought_price"] == 98.5 and p["details"]["price_src"] == "report"
    assert assumed.msk_day(p["bought_at"]) == "2026-11-13"


def test_bond_bought_and_sold_between_reports(client):
    # п. 9: купил и продал между отчётами (остаток тот же): есть сделка в отчёте — «не понять», нет — «не видно»
    (pid,) = db.save_bond_picks([pick_row()])
    client.post(f"/api/bond-picks/{pid}/bought", headers={"X-Requested-With": "XMLHttpRequest"}, json={})
    set_bought_at(pid)
    upload([], report("2026-11-13", [deal("buy", 10, 99.0, "2026-11-10", isin=BOND), deal("sell", 10, 99.4, "2026-11-12", isin=BOND)]))
    p = get_pick(pid)
    assert p["status"] == "cancelled" and p["details"]["basis"] == "unclear"
    # без нажатия и без изменения остатка — строку не трогаем
    (pid2,) = db.save_bond_picks([pick_row(created="2026-11-14T09:00:00+00:00")])
    upload([], report("2026-11-17"))
    assert get_pick(pid2)["status"] == "shown"


def test_bad_report_does_not_hide_upload_reminder():
    # п. 10: отчёт старше прежнего или без даты не гасит напоминание «загрузите отчёт»
    db.set_state("account", {"report_date": "2026-11-12"})
    db.set_state(assumed.STATE_UPLOAD, "2026-11-12")
    before = assumed.snapshot()
    assumed.reconcile(before, report("2026-11-05"), resolve=resolve, today=TODAY)
    assumed.reconcile(before, {"report_date": None, "trades": [], "period_from": None}, resolve=resolve, today=TODAY)
    assert db.get_state(assumed.STATE_UPLOAD) == "2026-11-12"
    assumed.reconcile(before, report("2026-11-14"), resolve=resolve, today=TODAY)
    assert db.get_state(assumed.STATE_UPLOAD) == TODAY.isoformat()


def test_alerts_reset_after_new_price_and_after_reopen():
    # п. 10: подтверждение с другой ценой и возврат «не продано» сбрасывают «стоп» и «ориентир», остальное остаётся
    tid, iid = new_trade()
    db.set_trade_fields(tid, alerts_sent="horizon,stop,target")
    upload([stock_row(10)], report("2026-11-11", [deal("buy", 10, 1100.0, "2026-11-10")]))
    assert db.get_trade(tid)["alerts_sent"] == "horizon"
    db.set_trade_fields(tid, alerts_sent="stop")
    assert trades.assume_exit(iid)
    backdate(tid, closed="2026-11-12")
    upload([stock_row(10)], report("2026-11-15"))
    t = db.get_trade(tid)
    assert t["status"] == "open" and t["alerts_sent"] == ""


def test_empty_values_and_one_bad_row_do_not_break_the_rest(monkeypatch):
    # п. 11: пустые qty/price/дата открытия/название пропускаются; ошибка на одной записи не обрывает остальные
    bad, _ = new_trade()
    good, _ = new_trade()
    backdate(good, opened="2026-11-11")
    with db.get_conn() as conn:
        conn.execute("UPDATE user_trades SET name = NULL WHERE id = ?", (good,))
    real = assumed._trade_isin

    def flaky(t, before, resolver):
        if t["id"] == bad:
            raise RuntimeError("сбой на одной записи")
        return real(t, before, resolver)

    monkeypatch.setattr(assumed, "_trade_isin", flaky)
    deals = [deal("buy", None, 1000.0, "2026-11-11"), deal("buy", 10, None, "2026-11-11"),
             deal("buy", 10, 1005.0, "2026-11-11")]
    with pytest.raises(RuntimeError, match="сбой на одной записи"):
        upload([stock_row(10)], report("2026-11-12", deals))
    assert db.get_trade(good)["basis"] == "assumed"
    assert db.get_trade(bad)["basis"] == "assumed"
    monkeypatch.setattr(assumed, "_trade_isin", real)
    res = upload([stock_row(10)], report("2026-11-12", deals))
    assert any(e["what"] == "entry_confirmed" for e in res["events"])



def test_bond_rows_with_empty_fields_do_not_break_reconcile():
    # п. 11: строка подбора без details и без дня покупки не роняет сверку остальных бумаг
    (pid,) = db.save_bond_picks([pick_row()])
    db.save_bond_picks([{"run_id": "r2", "kind": "pick", "isin": "RU000A0EMPTY1", "secid": None, "name": None,
                         "quantity": None, "price_limit": None, "created_at": "2026-11-10T09:00:00+00:00"}])
    with db.get_conn() as conn:
        conn.execute("UPDATE bond_picks SET status = 'bought', bought_at = NULL, details = NULL WHERE isin = 'RU000A0EMPTY1'")
    db.save_portfolio([bond_row(5)])
    upload([bond_row(15)], report("2026-11-12"))
    assert get_pick(pid)["status"] == "bought"


# ---------------------------------------------------------------------------- 15. вторая модель консилиума и «отпуск»

def test_bond_tap_without_purchase_is_not_confirmed_by_itself(client):
    # A: «Купил» нажат, покупки не было; отчёт в тот же день перезаписал портфель — нажатие само себя не подтверждает
    (pid,) = db.save_bond_picks([pick_row()])
    client.post(f"/api/bond-picks/{pid}/bought", headers={"X-Requested-With": "XMLHttpRequest"}, json={})
    set_bought_at(pid, "2026-11-10")
    db.set_state("account", {"report_date": "2026-11-08"})
    upload([], report("2026-11-10"))                 # бумаги в отчёте нет, отсрочка ещё идёт
    assert get_pick(pid)["status"] == "bought" and get_pick(pid)["details"]["basis"] == "assumed"
    upload([], report("2026-11-11"))                 # и на следующий день нет
    assert get_pick(pid)["details"]["basis"] == "assumed"
    upload([], report("2026-11-13"))
    p = get_pick(pid)
    assert p["status"] == "cancelled" and p["details"]["basis"] == "not_seen"


def test_bond_real_purchase_after_tap_is_not_doubled(client):
    # A: «Купил» нажат и куплено 10 — подтверждено 10, а не 20, в том числе при повторной загрузке
    (pid,) = db.save_bond_picks([pick_row()])
    client.post(f"/api/bond-picks/{pid}/bought", headers={"X-Requested-With": "XMLHttpRequest"}, json={})
    set_bought_at(pid, "2026-11-10")
    db.set_state("account", {"report_date": "2026-11-08"})
    upload([bond_row(10)], report("2026-11-10"))
    upload([bond_row(10)], report("2026-11-10"))
    upload([bond_row(10)], report("2026-11-12"))
    p = get_pick(pid)
    assert p["status"] == "bought" and p["details"]["basis"] == "confirmed" and p["bought_qty"] == 10
    assert sum(1 for x in db.get_bond_picks() if x["status"] == "bought") == 1


def test_bond_tap_then_same_day_report_then_purchase_seen_later(client):
    # A: нажал, отчёт того же дня покупку ещё не показал, следующий показал — подтверждено 10
    (pid,) = db.save_bond_picks([pick_row()])
    client.post(f"/api/bond-picks/{pid}/bought", headers={"X-Requested-With": "XMLHttpRequest"}, json={})
    set_bought_at(pid, "2026-11-10")
    db.set_state("account", {"report_date": "2026-11-08"})
    upload([], report("2026-11-10"))
    upload([bond_row(10)], report("2026-11-11"))
    p = get_pick(pid)
    assert p["status"] == "bought" and p["details"]["basis"] == "confirmed" and p["bought_qty"] == 10


def test_older_report_problem_text():
    # B: отчёт старее уже загруженного — ясный отказ; тот же день, более новый, первый — можно
    import app as app_module
    text = app_module._older_report_problem({"report_date": "2026-11-05"}, {"report_date": "2026-11-12"})
    assert app_module._older_report_problem({"report_date": None}, {"report_date": "2026-11-12"})
    assert text and "05.11" in text and "12.11" in text and "старее" in text
    for rep, acc in (({"report_date": "2026-11-12"}, {"report_date": "2026-11-12"}),
                     ({"report_date": "2026-11-13"}, {"report_date": "2026-11-12"}),
                     ({"report_date": "2026-11-05"}, {})):
        assert app_module._older_report_problem(rep, acc) is None


def test_upload_route_refuses_older_report(client, monkeypatch, tmp_path):
    # B: через сам маршрут загрузки — 400, портфель и дата отчёта прежние
    import app as app_module
    db.save_portfolio([stock_row(7)])
    db.set_state("account", {"report_date": "2026-11-12"})
    monkeypatch.setattr(app_module, "BASE_DIR", tmp_path)
    monkeypatch.setattr(app_module, "parse_vtb_report", lambda path: {
        "items": [stock_row(99)], "shorts": [], "short_fees": {}, "report_date": "2026-11-05", "total_value_rub": 99_000.0})
    r = client.post("/api/upload-report", headers={"X-Requested-With": "XMLHttpRequest"}, files={"file": ("r.xlsx", b"x", "application/octet-stream")})
    assert r.status_code == 400 and "старее" in r.json()["detail"]
    assert db.get_portfolio()[0]["quantity"] == 7
    assert db.get_state("account")["report_date"] == "2026-11-12"


def test_upload_refreshes_best_bonds_in_background(client, monkeypatch, tmp_path):
    # 18.11: после загрузки отчёта «Лучшие облигации сейчас» пересчитываются сразу, в любой час (не ждут 15:40)
    import threading
    import app as app_module
    import bond_swap
    monkeypatch.setattr(app_module, "BASE_DIR", tmp_path)
    monkeypatch.setattr(app_module, "parse_vtb_report", lambda path: {
        "items": [stock_row(5)], "shorts": [], "short_fees": {}, "report_date": "2026-11-17", "total_value_rub": 5_000.0})
    monkeypatch.setattr(app_module, "_run_full_chain", lambda *a, **k: {})
    done = threading.Event()
    calls: list[dict[str, Any]] = []

    def fake_run(**kw: Any) -> dict[str, Any]:
        calls.append(kw)
        done.set()
        return {"status": "ok"}
    monkeypatch.setattr(bond_swap, "run", fake_run)
    r = client.post("/api/upload-report", headers={"X-Requested-With": "XMLHttpRequest"}, files={"file": ("r.xlsx", b"x", "application/octet-stream")})
    assert r.status_code == 200 and r.json()["ok"]
    assert done.wait(5) and calls == [{"ignore_trading_hours": True, "queue_week": False}]
    # идёт ежедневный прогон — второй не запускаем
    calls.clear()
    with app_module.BOND_SWAP_LOCK:
        app_module._bond_swap_after_upload()
    assert calls == []


def test_short_over_existing_long_confirms_only_negative_part():
    # C: было +10, продал 20, стало −10 → шорт 10, а не 20
    db.save_portfolio([stock_row(10)])
    tid = trades.open_from_idea(idea("imoex_exclusion_short", "🔴 ШОРТ", -1))
    db.set_trade_fields(tid, advised_qty=20, quantity=20)
    backdate(tid)
    upload([], report("2026-11-12", [deal("sell", 20, 1000.0, "2026-11-11")]),
           shorts=[{"isin": ISIN, "name": "Лукойл", "quantity": -10, "report_price": 1000.0}])
    t = db.get_trade(tid)
    assert t["basis"] == "confirmed" and t["quantity"] == 10


def test_sell_signal_on_one_of_two_trades_closes_that_one():
    # D: две подтверждённые покупки, «продать» по первой, осталось 10 без таблицы сделок —
    # закрыта та, по которой был сигнал, а не открыта обратно
    t1, i1 = new_trade()
    t2, _ = new_trade()
    backdate(t2, opened="2026-11-11")
    upload([stock_row(20)], report("2026-11-12"))
    assert trades.assume_exit(i1)
    backdate(t1, closed="2026-11-13")
    upload([stock_row(10)], report("2026-11-16"))
    a, b = db.get_trade(t1), db.get_trade(t2)
    assert a["status"] == "closed" and a["exit_basis"] == "confirmed"
    assert b["status"] == "open" and b["quantity"] == 10


def test_bond_buy_and_sell_taps_cancel_out_without_deals_table(client):
    # E: «Купил» и «Продал» по одной бумаге между отчётами гасят друг друга; таблицы сделок нет — не отменяем
    db.save_portfolio([bond_row(10)])
    (bid,) = db.save_bond_picks([pick_row()])
    (sid,) = db.save_bond_picks([pick_row("swap")])
    db.set_state("account", {"report_date": "2026-11-08"})
    client.post(f"/api/bond-picks/{bid}/bought", headers={"X-Requested-With": "XMLHttpRequest"}, json={})
    client.post(f"/api/bond-picks/{sid}/sold", headers={"X-Requested-With": "XMLHttpRequest"}, json={})
    set_bought_at(bid)
    set_bought_at(sid)
    upload([bond_row(10)], report("2026-11-14"))
    assert get_pick(bid)["status"] == "bought" and get_pick(sid)["status"] == "sold"


def test_safety_lines_survive_missing_lot_info(monkeypatch):
    # F: биржа вернула None или упала — строки сигнала всё равно собираются
    monkeypatch.setattr(moex_client, "get_lot_info", lambda *a, **k: None)
    lines = trades.safety_lines(1000.0, 1, "stock", secid="LKOH")
    assert len(lines) == 2 and "проверьте лот" in lines[0]

    def boom(*a, **k):
        raise RuntimeError("нет связи")

    monkeypatch.setattr(moex_client, "get_lot_info", boom)
    assert len(trades.safety_lines(1000.0, 1, "stock", secid="LKOH")) == 2


def test_purchase_goes_to_fresh_signal_not_to_one_already_sold():
    # «отпуск», находка 1: первый сигнал уже закрыт «продать», второй свежий; купил только по второму
    t1, i1 = new_trade()
    assert trades.assume_exit(i1)
    backdate(t1, closed="2026-11-12")
    t2, _ = new_trade()
    backdate(t2, opened="2026-11-17")
    upload([stock_row(10)], report("2026-11-19"))
    a, b = db.get_trade(t1), db.get_trade(t2)
    assert b["basis"] == "confirmed" and b["quantity"] == 10 and b["status"] == "open"
    assert a["basis"] == "unclear"                    # первая: купил ли и продал — по остаткам не видно


def test_sold_signal_takes_deals_only_from_its_window():
    # «отпуск»: запись с ушедшим «продать» берёт покупки только из окна [вход; «продать» + 2 дня]
    t1, i1 = new_trade()
    assert trades.assume_exit(i1)
    backdate(t1, closed="2026-11-12")
    t2, _ = new_trade()
    backdate(t2, opened="2026-11-17")
    deals = [deal("buy", 10, 1000.0, "2026-11-10"), deal("sell", 10, 1050.0, "2026-11-12"),
             deal("buy", 10, 1100.0, "2026-11-17")]
    upload([stock_row(10)], report("2026-11-19", deals))
    a, b = db.get_trade(t1), db.get_trade(t2)
    assert a["basis"] == "confirmed" and a["entry_price"] == 1000.0 and a["exit_price"] == 1050.0 and a["status"] == "closed"
    assert b["basis"] == "confirmed" and b["entry_price"] == 1100.0 and b["status"] == "open"


def test_new_signal_base_excludes_shares_of_earlier_signal():
    # база новой записи — «свои» бумаги пользователя, без купленного по прежнему сигналу
    confirmed_trade()                                 # 10 шт. по первому сигналу уже в портфеле
    t2 = trades.assume_from_signal(idea())
    assert db.get_trade(t2)["base_qty"] == 0


def test_vtb_parser_same_trade_in_two_tables_counted_once():
    # 15.11: сделка дня стоит и в «заключённых», и в «незавершённых» — по «№ сделки» читаем один раз
    import vtb_parser
    head = (None, "Наименование", "Дата и время заключения сделки", "Вид сделки", "Количество\n(шт.)", "Цена", "№ заявки",
            "№ сделки", "№ сделки у\nорганизатора торгов")
    a = (None, "ЛУКОЙЛ, 1-01, RU0009024277", "2026-11-13", "Покупка", 1.0, 5000.0, "z1", "d1", "o1")
    b = (None, "ЛУКОЙЛ, 1-01, RU0009024277", "2026-11-13", "Покупка", 1.0, 5000.0, "z1", "d2", "o2")
    rows = [(None, "Заключенные в отчетном периоде сделки"), head, a, b,
            (None, "Незавершенные в отчетном периоде сделки"), head, a, b]
    assert [t["qty"] for t in vtb_parser._extract_trades(rows)] == [1.0, 1.0]


# ---------------------------------------------------------------------------- аудит 15.11

def test_purchase_before_later_signal_goes_to_earlier_record():
    # Два сигнала (10.11 и 12.11), покупка 11.11: её получает первый, второй — «не покупали»
    t1, _ = new_trade()
    t2, _ = new_trade()
    backdate(t1, opened="2026-11-10")
    backdate(t2, opened="2026-11-12")
    deals = [{"isin": ISIN, "kind": "buy", "qty": 10, "price": 1000.0, "date": "2026-11-11"}]
    upload([stock_row(10)], report("2026-11-14", deals))
    assert db.get_trade(t1)["basis"] == "confirmed" and db.get_trade(t1)["status"] == "open"
    assert db.get_trade(t2)["basis"] == "not_seen"


def test_partial_sale_with_repeated_rows_is_not_full_exit():
    # Продали 5 из 10, а в отчёте две строки «продажа 5»: в остатках ещё 5 — выход не полный
    t1, _ = new_trade()
    upload([stock_row(10)], report("2026-11-11"))
    assert db.get_trade(t1)["basis"] == "confirmed"
    deals = [{"isin": ISIN, "kind": "sell", "qty": 5, "price": 1100.0, "date": "2026-11-13"}] * 2
    upload([stock_row(5)], report("2026-11-14", deals))
    t = db.get_trade(t1)
    assert t["status"] == "open" and t["quantity"] == 5


def test_grace_skips_weekend():
    # Совет в пятницу 13.11, отчёт за воскресенье 15.11 без бумаги: купить ещё было некогда — запись ждёт
    assert not assumed._grace_over("2026-11-13", "2026-11-15")
    assert assumed._grace_over("2026-11-13", "2026-11-16") and assumed._grace_over("2026-11-10", "2026-11-12")


def test_failed_reconcile_keeps_snapshot_for_next_upload():
    # Портфель перезаписан, сверка не прошла: при повторной загрузке берётся прежний снимок «до»
    db.save_portfolio([stock_row(3)])
    before = assumed.begin_upload(today=TODAY)
    db.save_portfolio([stock_row(13)])                      # сбой: reconcile не вызван
    again = assumed.begin_upload(today=TODAY)
    assert again["holdings"] == before["holdings"] and again["holdings"][ISIN] == 3
    assumed.reconcile(again, report("2026-11-14"), resolve=resolve, today=TODAY)
    assert assumed.begin_upload(today=TODAY)["holdings"][ISIN] == 13   # сверка прошла — снимок свежий


# ---------------------------------------------------------------------------- долги аудита 15.11 (handoff, раздел 6)

def test_topup_in_next_report_grows_confirmed_record():
    # Совет 10 шт. Первый отчёт: куплено 4 по 1000 -> запись на 4. Второй отчёт: ещё 6 по 1100 -> запись на 10,
    # цена входа средняя; повторная загрузка второго отчёта ничего не добавляет
    tid, _ = new_trade()
    upload([stock_row(4)], report("2026-11-11", [deal("buy", 4, 1000.0, "2026-11-11")], "2026-11-11"))
    t = db.get_trade(tid)
    assert t["basis"] == "confirmed" and t["quantity"] == 4
    second = report("2026-11-12", [deal("buy", 6, 1100.0, "2026-11-12")], "2026-11-12")
    res = upload([stock_row(10)], second)
    t = db.get_trade(tid)
    assert t["quantity"] == 10 and t["entry_price"] == pytest.approx(1060.0) and t["note"] is None
    assert t["amount_rub"] == pytest.approx(10600.0) and t["status"] == "open"
    assert [e["what"] for e in res["events"]] == ["entry_topped"] and res["events"][0]["qty"] == 6
    assert upload([stock_row(10)], second)["events"] == []
    assert db.get_trade(tid)["quantity"] == 10 and db.get_trade(tid)["entry_price"] == pytest.approx(1060.0)


def test_topup_never_exceeds_advice_or_portfolio_and_skips_partly_sold():
    # Докупка не больше совета и не больше прибавки в портфеле; без таблицы сделок — по остаткам, цена прежняя
    tid, _ = new_trade()
    upload([stock_row(4)], report("2026-11-11"))
    upload([stock_row(7)], report("2026-11-12"))
    t = db.get_trade(tid)
    assert t["quantity"] == 7 and t["entry_price"] == 1000.0 and "в совете 10" in t["note"]
    upload([stock_row(30)], report("2026-11-13", [deal("buy", 23, 1200.0, "2026-11-13")], "2026-11-13"))
    assert db.get_trade(tid)["quantity"] == 10          # сверх совета — не по сигналу
    # Запись после частичной продажи обратно не растёт
    upload([stock_row(6)], report("2026-11-16"))
    assert db.get_trade(tid)["quantity"] == 6
    upload([stock_row(9)], report("2026-11-17"))
    assert db.get_trade(tid)["quantity"] == 6


def test_old_confirmed_record_does_not_take_deals_of_next_report():
    # Первая запись подтверждена отчётом 11.11. Второй сигнал 12.11, покупка 13.11 по 1200 видна в отчёте 13.11:
    # вторая запись получает цену отчёта, а не цену сигнала (раньше сделку забирала первая запись)
    first, _ = new_trade()
    upload([stock_row(10)], report("2026-11-11", [deal("buy", 10, 1000.0, "2026-11-11")], "2026-11-11"))
    second = trades.assume_from_signal(idea("imoex_inclusion", "🟢 КУПИТЬ (включение в индекс)"))
    backdate(second, "2026-11-12")
    upload([stock_row(20)], report("2026-11-13", [deal("buy", 10, 1200.0, "2026-11-13")], "2026-11-12"))
    a, b = db.get_trade(first), db.get_trade(second)
    assert b["basis"] == "confirmed" and b["entry_price"] == 1200.0 and b["price_src"] == "report" and b["quantity"] == 10
    assert a["quantity"] == 10 and a["entry_price"] == 1000.0
    # Отчёт с перекрытием периода (в нём снова сделка 11.11): первая запись забирает свою, вторая — свою
    both = report("2026-11-14", [deal("buy", 10, 1000.0, "2026-11-11"), deal("buy", 10, 1200.0, "2026-11-13")], "2026-11-01")
    assert upload([stock_row(20)], both)["events"] == []
    assert db.get_trade(second)["entry_price"] == 1200.0 and db.get_trade(first)["entry_price"] == 1000.0


def test_isin_change_of_open_record_is_unclear_not_a_sale():
    # У тикера в новом портфеле другой ISIN: старого ISIN нет, продаж нет -> «не понять», а не выход по рынку
    tid, _ = confirmed_trade()
    res = upload([stock_row(10, isin="RU000A0NEW01")], report("2026-11-16"))
    t = db.get_trade(tid)
    assert t["basis"] == "confirmed" and t["exit_basis"] == "unclear" and t["status"] == "closed"
    assert "ISIN" in t["note"] and [e["what"] for e in res["events"]] == ["unclear"]


def test_paper_gone_without_sales_in_covering_report_is_unclear_but_gap_is_market_exit():
    # Отчёт покрывает всё время с прошлого отчёта, продаж нет, бумаги нет -> «не понять»
    tid, _ = confirmed_trade()
    upload([stock_row(5, isin="RU000OTHER02", secid="SBER")], report("2026-11-16", [], "2026-11-12"))
    assert db.get_trade(tid)["exit_basis"] == "unclear"
    # Между отчётами дыра (период начался позже) -> продажа могла быть в дыре: выход по рыночной цене, как раньше
    with db.get_conn() as conn:
        conn.execute("DELETE FROM user_trades")
        conn.execute("DELETE FROM portfolio")
    db.set_state("account", None)
    tid, _ = confirmed_trade()
    upload([stock_row(5, isin="RU000OTHER02", secid="SBER")], report("2026-11-16", [], "2026-11-16"))
    t = db.get_trade(tid)
    assert t["exit_basis"] == "confirmed" and t["exit_price_src"] == "market"
    # Продажа в отчёте видна -> обычный подтверждённый выход по цене отчёта
    with db.get_conn() as conn:
        conn.execute("DELETE FROM user_trades")
        conn.execute("DELETE FROM portfolio")
    db.set_state("account", None)
    tid, _ = confirmed_trade()
    upload([], report("2026-11-16", [deal("sell", 10, 1300.0, "2026-11-13")], "2026-11-12"))
    t = db.get_trade(tid)
    assert t["exit_basis"] == "confirmed" and t["exit_price"] == 1300.0


def test_record_changed_during_reconcile_is_not_overwritten():
    # Пока сверка считает (ждёт биржу), пользователь нажал «Не покупал»: сверка не затирает его решение
    tid, _ = new_trade()
    calls = []

    def slow_resolve(secid: str) -> str | None:
        if not calls:
            db.set_trade_fields(tid, basis="declined", status="closed", note="кнопка")
        calls.append(secid)
        return ISIN

    before = assumed.snapshot()
    db.save_portfolio([stock_row(10)])
    res = assumed.reconcile(before, report("2026-11-12"), resolve=slow_resolve, today=TODAY)
    t = db.get_trade(tid)
    assert t["basis"] == "declined" and t["status"] == "closed" and t["note"] == "кнопка" and res["events"] == []
    # Условная запись: чужое изменение -> False и ничего не записано; без изменений -> True
    row = db.get_trade(tid)
    assert db.set_trade_fields_if(tid, {"basis": "assumed", "exit_basis": None}, note="x") is False
    assert db.get_trade(tid)["note"] == "кнопка"
    assert db.set_trade_fields_if(tid, {"basis": row["basis"], "exit_basis": row["exit_basis"]}, note="y") is True


def test_sell_signal_during_reconcile_is_recounted_on_fresh_record(monkeypatch):
    # Между чтением записи и записью итога ушёл сигнал «продать»: решение принимается заново по свежей записи
    tid, _ = new_trade()
    real, hit = assumed._report_deals, []

    def racing(*a: Any, **kw: Any):
        if not hit:
            hit.append(1)
            db.set_trade_fields(tid, exit_basis="assumed", status="closed", closed_at="2026-11-12T09:00:00+00:00",
                                exit_price=1100.0)
        return real(*a, **kw)

    monkeypatch.setattr(assumed, "_report_deals", racing)
    upload([stock_row(10)], report("2026-11-12", [deal("buy", 10, 1010.0, "2026-11-11")], "2026-11-10"))
    t = db.get_trade(tid)
    # вход подтверждён по отчёту, а выход по сигналу остался (не «открыта» по устаревшей копии)
    assert t["basis"] == "confirmed" and t["entry_price"] == 1010.0
    assert t["exit_basis"] == "assumed" and t["status"] == "closed" and t["exit_price"] == 1100.0


def test_exchange_silent_on_ticker_gives_event_instead_of_silence():
    # Биржа не перевела тикер в ISIN: запись не тронута, но в итоге сверки есть строка об этом
    tid, _ = new_trade()
    before = assumed.snapshot()
    db.save_portfolio([stock_row(10, secid="")])      # тикера в портфеле нет — узнать ISIN можно только у биржи
    res = assumed.reconcile(before, report("2026-11-13"), resolve=lambda secid: None, today=TODAY)
    assert db.get_trade(tid)["basis"] == "assumed"
    assert [e["what"] for e in res["events"]] == ["no_isin"] and res["events"][0]["name"] == "Лукойл"
    now = datetime.combine(TODAY, time(12), tzinfo=assumed.MSK)
    assert any("биржа не ответила" in line for line in assumed.site_view(now=now)["last_lines"])
    # Подтверждённая открытая запись — то же самое, один раз
    db.set_trade_fields(tid, basis="confirmed")
    res = assumed.reconcile(assumed.snapshot(), report("2026-11-16"), resolve=lambda secid: None, today=TODAY)
    assert [e["what"] for e in res["events"]] == ["no_isin"] and db.get_trade(tid)["status"] == "open"


def test_price_refresh_keeps_bought_mark_in_portfolio():
    # Обновление цен не стирает отметку «#bp» (строка, добавленная кнопкой «Купил»), а обычным строкам её не ставит
    db.save_portfolio([bond_row(5), stock_row(1)])
    with db.get_conn() as conn:
        conn.execute("UPDATE portfolio SET updated_at = updated_at || '#bp' WHERE isin = ?", (BOND,))
    assert db.update_live_prices([{"isin": BOND, "live_price": 99.5}, {"isin": ISIN, "live_price": 1001.0}]) == 2
    with db.get_conn() as conn:
        marks = dict(conn.execute("SELECT isin, updated_at FROM portfolio"))
    assert marks[BOND].endswith("#bp") and marks[BOND].count("#bp") == 1 and "#bp" not in marks[ISIN]
    assert assumed.snapshot()["tapped_isins"] == [BOND]


def test_part_left_in_covering_report_is_partial_sale_not_unclear():
    # Аудит правок: отчёт покрывает период, продаж не видно, но 6 из 10 шт. на месте -> «продано частично», запись открыта
    tid, _ = confirmed_trade()
    upload([stock_row(6)], report("2026-11-16", [], "2026-11-12"))
    t = db.get_trade(tid)
    assert t["status"] == "open" and t["quantity"] == 6 and t["exit_basis"] is None


def test_retry_after_failed_reconcile_does_not_share_one_purchase():
    # Аудит правок: сверка упала, повтор идёт по прежнему снимку. Запись, уже подтверждённая этим же отчётом,
    # держит свою покупку — вторая запись её не получает
    a, _ = new_trade()
    b = trades.assume_from_signal(idea("imoex_inclusion", "🟢 КУПИТЬ (включение в индекс)"))
    backdate(b)
    db.set_state("account", {"report_date": "2026-11-10"})
    rep = report("2026-11-14", [deal("buy", 10, 1100.0, "2026-11-13")], "2026-11-11")
    before = assumed.begin_upload(today=TODAY)
    db.save_portfolio([stock_row(10)])
    assumed.reconcile(before, rep, resolve=resolve, today=TODAY)
    first = {i: (db.get_trade(i)["basis"], db.get_trade(i)["quantity"], db.get_trade(i)["entry_price"]) for i in (a, b)}
    assert sorted(v[0] for v in first.values()) == ["confirmed", "not_seen"]
    db.set_state(assumed.STATE_PENDING, {"at": TODAY.isoformat(), "before": before})   # как будто сверка не дошла до конца
    again = assumed.begin_upload(today=TODAY)
    assert again.get("retry")
    assumed.reconcile(again, rep, resolve=resolve, today=TODAY)
    assert {i: (db.get_trade(i)["basis"], db.get_trade(i)["quantity"], db.get_trade(i)["entry_price"]) for i in (a, b)} == first


def test_late_deal_dated_on_previous_report_day_goes_to_topup():
    # Аудит правок: покупка 11.11 попала только в отчёт за 12.11 (период с 12.11) -> это докупка, а не старая доля
    tid, _ = new_trade()
    upload([stock_row(4)], report("2026-11-11", [deal("buy", 4, 1000.0, "2026-11-11")], "2026-11-11"))
    upload([stock_row(10)], report("2026-11-12", [deal("buy", 6, 1100.0, "2026-11-11")], "2026-11-12"))
    t = db.get_trade(tid)
    assert t["quantity"] == 10 and t["entry_price"] == pytest.approx(1060.0)


def test_manual_trade_closed_by_report_deal_when_paper_vanishes_from_vtb():
    # Открытая manual-сделка по бумаге из прошлого отчёта ВТБ закрывается при исчезновении бумаги, по сделке продажи
    db.save_portfolio([stock_row(5)])
    tid, _ = manual_trade(with_base=True)
    # Если бумага остаётся в новом отчёте (даже частично), manual-сделку не трогаем
    upload([stock_row(2)], report("2026-11-12"))
    assert db.get_trade(tid)["status"] == "open"
    # Бумага исчезла и есть продажа в отчёте -> closed, exit_basis=confirmed, exit_price_src=report
    res = upload([], report("2026-11-15", [deal("sell", 2, 1150.0, "2026-11-14")]))
    t = db.get_trade(tid)
    assert t["status"] == "closed" and t["exit_basis"] == "confirmed"
    assert t["exit_price_src"] == "report" and t["exit_price"] == 1150.0
    assert assumed.msk_day(t["closed_at"]) == "2026-11-14"
    assert [{"what": "exit_confirmed", "name": "Лукойл", "src": "report"}] == res["events"]


def test_manual_trade_closed_by_market_price_without_deals_when_paper_vanishes():
    # Открытая manual-сделка (даже с base_qty > 0 и покрывающим period_from) без списка сделок при исчезновении
    # бумаги из отчёта закрывается по рынку (НЕ уводится в unclear)
    db.save_portfolio([stock_row(5)])
    tid = db.open_trade({"idea_id": None, "isin": ISIN, "secid": "LKOH", "sec_type": "stock", "name": "Лукойл",
                         "direction": 1, "entry_price": 1000.0, "quantity": 5, "amount_rub": 5000.0,
                         "basis": "manual", "base_qty": 3})
    db.set_trade_fields(tid, last_price=1085.0)
    backdate(tid, opened="2026-11-10")
    res = upload([], report("2026-11-15", [], period_from="2026-11-01"))
    t = db.get_trade(tid)
    assert t["status"] == "closed" and t["exit_basis"] == "confirmed"
    assert t["exit_price_src"] == "market" and t["exit_price"] == 1085.0
    assert assumed.msk_day(t["closed_at"]) == "2026-11-15"
    assert [{"what": "exit_confirmed", "name": "Лукойл", "src": "market"}] == res["events"]


def test_snapshot_generation_is_per_account(tmp_path, monkeypatch):
    """Снимок «до» должен помнить поколение своего счёта: отчёт другого счёта не ломает сверку «Продал»."""
    db_path = tmp_path / "snap-gen.db"
    monkeypatch.setattr(db, "DB_PATH", db_path)
    db.init_db(db_path)
    db.upsert_account({"account_id": "DEMOBS", "account_type": "broker", "report_date": "2026-12-06"})
    db.upsert_account({"account_id": "DEMOIS", "account_type": "iis3", "report_date": "2026-12-06"})
    bond = {"isin": "RU000A10SNAP", "secid": "RU000A10SNAP", "name": "Снимок 1Р1", "sec_type": "bond",
            "quantity": 10.0, "currency": "RUB", "value_rub": 10_000.0}
    db.save_portfolio([bond], account_id="DEMOIS")
    before_iis = assumed.snapshot(account_id="DEMOIS", account_type="iis3")
    db.save_portfolio([{**bond, "isin": "SU26243", "secid": "SU26243", "name": "ОФЗ 26243"}], account_id="DEMOBS")
    after_iis = assumed.snapshot(account_id="DEMOIS", account_type="iis3")
    assert after_iis["generation"] == before_iis["generation"]


def test_same_isin_on_iis_does_not_close_broker_buy():
    """Подтверждённые штуки ИИС не занимают остаток брокерского счёта."""
    isin = "RU0009024277"
    db.upsert_account({"account_id": "BS1", "account_type": "broker", "label": "БС", "report_date": "2026-12-01"})
    db.upsert_account({"account_id": "IIS1", "account_type": "iis3", "label": "ИИС-3", "report_date": "2026-12-01"})
    bond = {"isin": isin, "name": "Тест", "sec_type": "bond", "quantity": 40, "currency": "RUB",
            "report_price": 100, "nominal": 1000, "value_rub": 40_000, "secid": isin}
    db.save_portfolio([bond], account_id="IIS1")
    db.save_portfolio([], account_id="BS1")
    db.open_trade({"account_id": "IIS1", "idea_id": None, "isin": isin, "secid": isin, "sec_type": "bond",
                   "name": "Тест", "direction": 1, "entry_price": 1000, "quantity": 40, "amount_rub": 40_000,
                   "basis": "confirmed", "base_qty": 0, "advised_qty": 40})
    bs = db.open_trade({"account_id": "BS1", "idea_id": None, "isin": isin, "secid": isin, "sec_type": "bond",
                        "name": "Тест", "direction": 1, "entry_price": 1000, "quantity": 10, "amount_rub": 10_000,
                        "basis": "assumed", "base_qty": 0, "advised_qty": 10})
    with db.get_conn() as conn:
        conn.execute("UPDATE user_trades SET opened_at = ? WHERE id = ?", ("2026-12-01T09:00:00+00:00", bs))
    before = assumed.snapshot(account_id="BS1", account_type="broker")
    db.save_portfolio([{**bond, "quantity": 10, "value_rub": 10_000}], account_id="BS1")
    res = assumed.reconcile(before, {
        "report_date": "2026-12-11", "period_from": "2026-12-02", "account_id": "BS1",
        "trades": [{"isin": isin, "kind": "buy", "qty": 10, "price": 990, "date": "2026-12-10"}],
    }, resolve=lambda _s: None, today=date(2026, 12, 11), account_id="BS1")
    row = db.get_trade(bs)
    assert res["events"][0]["what"] == "entry_confirmed"
    assert row["basis"] == "confirmed" and row["status"] == "open" and row["quantity"] == 10


def test_undo_in_snapshot_handles_legacy_global_generation():
    before = {"generation": 5, "generation_global": 9}
    assert assumed._undo_in_snapshot({"generation": 5, "generation_scope": "account"}, before)
    assert not assumed._undo_in_snapshot({"generation": 9, "generation_scope": "account"}, before)
    # Старая отметка без scope помнит глобальное поколение — отчёт любого счёта её снимает, как раньше.
    assert assumed._undo_in_snapshot({"generation": 9}, before)
    assert not assumed._undo_in_snapshot({"generation": 5}, before)


def _measured_execution():
    import pit_store
    from contextlib import closing

    pit_store.outcome_sweep(today=TODAY)
    with closing(sqlite3.connect(pit_store.pit_path())) as conn:
        return conn.execute(
            "SELECT status, value FROM decision_outcomes WHERE metric='slippage_bps' ORDER BY decision_id"
        ).fetchall()


def test_bond_click_waits_for_report_and_replaces_old_zero(client):
    import pit_store
    from contextlib import closing

    pid, = db.save_bond_picks([pick_row()])
    assert client.post(f"/api/bond-picks/{pid}/bought",
                       headers={"X-Requested-With": "XMLHttpRequest"}, json={}).status_code == 200
    set_bought_at(pid)
    assert _measured_execution() == [("no_data", None)]
    # Моделируем уже рассчитанный ноль в старой установке.
    with closing(sqlite3.connect(pit_store.pit_path())) as conn, conn:
        conn.execute("UPDATE decision_outcomes SET status='measured', value=0 WHERE metric='slippage_bps'")
        original = conn.execute("SELECT * FROM decision_log").fetchall()
    upload([bond_row(10)], report("2026-11-12", [deal("buy", 5, 99.0, OPENED, isin=BOND),
                                               deal("buy", 5, 99.2, OPENED, isin=BOND)]))
    assert _measured_execution() == [("measured", -40.2)]
    assert _measured_execution() == [("measured", -40.2)]
    with closing(sqlite3.connect(pit_store.pit_path())) as conn:
        assert conn.execute("SELECT * FROM decision_log").fetchall() == original
    assert benefit_book.execution_vs_advice([get_pick(pid)]) == [
        dict(side="Покупки", n=1, within=1, less=0, more=0, median_bps=-40.2)]


@pytest.mark.parametrize("qty,price,expected", [(0, 0, None), (6, 99.5, None), (10, 99.5, 0.0), (12, 99.7, None)])
def test_only_fully_priced_volume_counts_against_limit(client, qty, price, expected):
    pid, = db.save_bond_picks([pick_row()])
    assert client.post(f"/api/bond-picks/{pid}/bought",
                       headers={"X-Requested-With": "XMLHttpRequest"}, json={}).status_code == 200
    set_bought_at(pid)
    upload([bond_row(10)], report("2026-11-12", [deal("buy", qty, price, OPENED, isin=BOND)] if qty else []))
    assert _measured_execution() == [("no_data" if expected is None else "measured", expected)]
    assert bool(benefit_book.execution_vs_advice([get_pick(pid)])) == (expected is not None)


@pytest.mark.parametrize("side,price", [("buy", 99.1), ("sell", 99.9)])
def test_report_execution_without_click_and_smaller_volume(side, price):
    selling = side == "sell"
    pid, = db.save_bond_picks([pick_row("swap" if selling else "pick")])
    db.save_portfolio([bond_row(20)])
    rep = report("2026-11-12", [deal(side, 6, price, OPENED, isin=BOND)])
    for _ in range(2):
        upload([bond_row(14 if selling else 26)], rep)
        assert benefit_book.execution_vs_advice([get_pick(pid)]) == [
            dict(side="Продажи" if selling else "Покупки", n=1, within=1, less=1, more=0, median_bps=-40.2)]


def test_sell_click_slippage_uses_report_not_limit(client):
    db.save_portfolio([bond_row(20)])
    pid, = db.save_bond_picks([pick_row("swap")])
    assert client.post(f"/api/bond-picks/{pid}/sold",
                       headers={"X-Requested-With": "XMLHttpRequest"}, json={}).status_code == 200
    set_bought_at(pid)
    upload([bond_row(10)], report("2026-11-12", [deal("sell", 10, 99.1, OPENED, isin=BOND)]))
    assert _measured_execution() == [("measured", 40.2)]


def test_repeat_click_409_after_reconcile_preserves_confirmed_execution(client):
    hdr = {"X-Requested-With": "XMLHttpRequest"}
    (pid,) = db.save_bond_picks([pick_row()])
    assert client.post(f"/api/bond-picks/{pid}/bought", headers=hdr, json={}).status_code == 200
    set_bought_at(pid)
    upload([bond_row(10)], report("2026-11-12", [deal("buy", 10, 99.1, OPENED, isin=BOND)]))
    before_buy = get_pick(pid)
    assert before_buy["details"]["basis"] == "confirmed" and before_buy["details"]["execution"]["price"] == 99.1
    assert client.post(f"/api/bond-picks/{pid}/bought", headers=hdr, json={}).status_code == 409
    assert get_pick(pid)["details"] == before_buy["details"] and get_pick(pid)["status"] == "bought"

    db.save_portfolio([bond_row(20)])
    (sid,) = db.save_bond_picks([pick_row("swap")])
    assert client.post(f"/api/bond-picks/{sid}/sold", headers=hdr, json={}).status_code == 200
    set_bought_at(sid)
    upload([bond_row(10)], report("2026-11-12", [deal("sell", 10, 99.2, OPENED, isin=BOND)]))
    before_sell = get_pick(sid)
    assert before_sell["details"]["basis"] == "confirmed" and before_sell["details"]["execution"]["price"] == 99.2
    assert client.post(f"/api/bond-picks/{sid}/sold", headers=hdr, json={}).status_code == 409
    assert get_pick(sid)["details"] == before_sell["details"] and get_pick(sid)["status"] == "sold"


def test_manual_price_mismatch_uses_report_price_and_excess_volume_skips_execution(client):
    hdr = {"X-Requested-With": "XMLHttpRequest"}
    (pid,) = db.save_bond_picks([pick_row()])
    assert client.post(
        f"/api/bond-picks/{pid}/bought",
        headers=hdr,
        json={"qty": 10, "price_pct": 98.0},
    ).status_code == 200
    set_bought_at(pid)
    upload([bond_row(10)], report("2026-11-12", [deal("buy", 10, 99.1, OPENED, isin=BOND)]))
    ex = get_pick(pid)["details"]["execution"]
    assert ex["price"] == pytest.approx(99.1) and ex["quantity"] == 10

    (oid,) = db.save_bond_picks([pick_row()])
    assert client.post(
        f"/api/bond-picks/{oid}/bought",
        headers=hdr,
        json={"qty": 10, "price_pct": 99.5},
    ).status_code == 200
    set_bought_at(oid)
    upload([bond_row(20)], report("2026-11-12", [deal("buy", 15, 99.2, OPENED, isin=BOND)]))
    assert get_pick(oid)["details"].get("execution") is None
