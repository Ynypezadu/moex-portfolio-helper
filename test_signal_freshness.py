"""Регрессионные тесты контроля устаревших уведомлений, связки ISIN/SECID и дедупликации сигналов.

Только синтетические данные, без реальной сети, .env и боевых баз.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

import bond_picker as bp
import bond_swap as bs
import db
import signal_guard as sg
import tg_notifier as tg


def _import_app():
    orig = Path.read_bytes
    Path.read_bytes = lambda self: (b"<svg/>" if self.name == "favicon.svg" and not self.exists() else orig(self))
    try:
        import app as app_mod
        return app_mod
    finally:
        Path.read_bytes = orig


@pytest.fixture(autouse=True)
def _clean_guard_and_digest(monkeypatch):
    monkeypatch.setattr(sg, "snapshot", None)
    monkeypatch.setattr(tg, "DAILY_DIGEST_ENABLED", True)
    monkeypatch.setattr(tg, "_log_sent", lambda text: None)
    yield


# ---------------------------------------------------------------------------
# 1. Срок жизни 48ч и валидная отправка после сбоя
# ---------------------------------------------------------------------------

def test_queue_ttl_48h_boundary_and_valid_retry(monkeypatch):
    t0 = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)
    sent: list[str] = []
    fail_mode = {"fail": True}
    monkeypatch.setattr(
        tg, "send_telegram_text",
        lambda text, **kw: False if fail_mode["fail"] else (sent.append(text) or True),
    )

    assert tg.queue_text("Купить BOND1 на БС", secid="BOND1", account_id="BS-1", side=1, now=t0)
    assert tg.queue_text("📄 Раскрытие: купон выплачен.", now=t0)

    # Первая попытка сорвалась — оба сообщения остаются в очереди
    ok, _ = tg.send_daily([], now=t0 + timedelta(hours=1))
    assert ok is False and sent == []
    assert len(db.get_state(tg.QUEUE_KEY) or []) == 2

    # Повтор на границе < 48ч (47ч 59м 59с) — валидная отправка обоих сообщений
    fail_mode["fail"] = False
    ok2, _ = tg.send_daily([], now=t0 + timedelta(hours=48) - timedelta(seconds=1))
    assert ok2 is True and len(sent) == 1
    assert "Купить BOND1 на БС" in sent[0]
    assert "📄 Раскрытие: купон выплачен." in sent[0]
    assert db.get_state(tg.QUEUE_KEY) == []

    # Ровно 48ч — оба элемента просрочены и удалены без отправки
    sent.clear()
    assert tg.queue_text("Старый совет", secid="BOND1", account_id="BS-1", side=1, now=t0)
    assert tg.queue_text("Старое раскрытие", now=t0)
    ok3, _ = tg.send_daily([], now=t0 + timedelta(hours=48))
    assert ok3 is True and sent == []
    assert db.get_state(tg.QUEUE_KEY) == []
    assert any(row["status"] == "expired" for row in tg.delivery_log())


# ---------------------------------------------------------------------------
# 2. Повтор после нового отчёта: изоляция счетов и сохранение полезных уведомлений
# ---------------------------------------------------------------------------

def test_queue_retry_after_new_report_isolates_accounts_and_keeps_useful(monkeypatch):
    t0 = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)
    db.save_portfolio(
        [{"isin": "RU000A10B001", "secid": "B001", "name": "Облиг БС", "sec_type": "bond",
          "quantity": 10, "currency": "RUB", "report_price": 100.0, "nominal": 1000.0, "value_rub": 10000.0}],
        account_id="BS-1",
    )
    db.save_portfolio(
        [{"isin": "RU000A10B001", "secid": "B001", "name": "Облиг ИИС", "sec_type": "bond",
          "quantity": 5, "currency": "RUB", "report_price": 100.0, "nominal": 1000.0, "value_rub": 5000.0}],
        account_id="IIS-1",
    )

    assert tg.queue_text("Совет БС: купить B001", secid="B001", account_id="BS-1", side=1, now=t0)
    assert tg.queue_text("Совет ИИС: купить B001", secid="B001", account_id="IIS-1", side=1, now=t0)
    assert tg.queue_text("Общий совет: купить STOCK1", secid="STOCK1", side=1, now=t0)
    assert tg.queue_text("📄 Раскрытие: выплачен купон по B001.", now=t0)

    # Первая попытка сорвалась
    monkeypatch.setattr(tg, "send_telegram_text", lambda text, **kw: False)
    assert tg.send_daily([], now=t0 + timedelta(minutes=10))[0] is False

    # Пришёл новый отчёт ТОЛЬКО по счёту BS-1
    db.save_portfolio(
        [{"isin": "RU000A10B001", "secid": "B001", "name": "Облиг БС", "sec_type": "bond",
          "quantity": 15, "currency": "RUB", "report_price": 100.0, "nominal": 1000.0, "value_rub": 15000.0}],
        account_id="BS-1",
    )

    sent: list[str] = []
    monkeypatch.setattr(tg, "send_telegram_text", lambda text, **kw: sent.append(text) or True)
    ok, _ = tg.send_daily([], now=t0 + timedelta(hours=2))
    assert ok is True and len(sent) == 1
    assert "Совет БС: купить B001" not in sent[0]
    assert "Общий совет: купить STOCK1" not in sent[0]
    assert "Совет ИИС: купить B001" in sent[0]
    assert "📄 Раскрытие: выплачен купон по B001." in sent[0]
    assert db.get_state(tg.QUEUE_KEY) == []


# ---------------------------------------------------------------------------
# 3. Повтор после отмены покупки, скрытия/мьюта и отказа по сделке
# ---------------------------------------------------------------------------

def test_queue_retry_after_cancelled_purchase_and_mute_isolated_by_account(monkeypatch):
    t0 = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)
    db.save_bond_card("BOND1", "RU000A10B001", {"ISIN": "RU000A10B001", "SECID": "BOND1"})
    db.save_bond_card("BOND2", "RU000A10B002", {"ISIN": "RU000A10B002", "SECID": "BOND2"})

    pid_bs, pid_iis = db.save_bond_picks([
        {"account_id": "BS-1", "run_id": "r1", "kind": "pick", "isin": "RU000A10B001",
         "secid": "BOND1", "name": "Бонд 1", "quantity": 2, "price_limit": 99.0},
        {"account_id": "IIS-1", "run_id": "r1", "kind": "pick", "isin": "RU000A10B001",
         "secid": "BOND1", "name": "Бонд 1", "quantity": 1, "price_limit": 99.0},
    ])
    idea_id = db.save_idea("STOCK3", "🟢 КУПИТЬ", "1 мес", "+5%", "идея", source_type="market_idea",
                           entry_price=100.0, name="Акция 3", sec_type="stock", direction=1)
    db.mark_ideas_site_only([idea_id])
    trade_id = db.open_trade({
        "idea_id": idea_id, "account_id": "BS-1", "isin": "RU000A10S003", "secid": "STOCK3",
        "name": "Акция 3", "sec_type": "stock", "direction": 1, "advised_qty": 10, "entry_price": 100.0,
        "basis": "assumed",
    })

    # Ставим в очередь: явный pick_id, неявно отслеживаемый pick (по secid/account), второй выпуск под мьют, и идею
    assert tg.queue_text("Покупка BS явная", secid="BOND1", account_id="BS-1", side=1, pick_id=pid_bs, now=t0)
    assert tg.queue_text("Покупка IIS живая", secid="BOND1", account_id="IIS-1", side=1, now=t0)
    assert tg.queue_text("Покупка BS под мьют", secid="BOND2", account_id="BS-1", side=1, now=t0)
    assert tg.queue_text("Покупка IIS не замьючена", secid="BOND2", account_id="IIS-1", side=1, now=t0)
    assert tg.queue_text("Покупка по отменённой сделке", secid="STOCK3", account_id="BS-1", side=1, idea_id=idea_id, now=t0)

    # Первая отправка сорвалась
    monkeypatch.setattr(tg, "send_telegram_text", lambda text, **kw: False)
    assert tg.send_daily([], now=t0 + timedelta(minutes=5))[0] is False

    # Отменяем покупку BS-1, мьютим BOND2 только на BS-1, и отклоняем сделку по idea_id
    assert db.set_bond_pick_status(pid_bs, "cancelled", expect=("shown",))
    db.mute_bond("RU000A10B002", "2027-01-10", account_id="BS-1")
    db.set_trade_fields(trade_id, basis="declined")

    sent: list[str] = []
    monkeypatch.setattr(tg, "send_telegram_text", lambda text, **kw: sent.append(text) or True)
    ok, _ = tg.send_daily([], now=t0 + timedelta(hours=1))
    assert ok is True and len(sent) == 1
    assert "Покупка BS явная" not in sent[0]
    assert "Покупка BS под мьют" not in sent[0]
    assert "Покупка по отменённой сделке" not in sent[0]
    assert "Покупка IIS живая" in sent[0]
    assert "Покупка IIS не замьючена" in sent[0]
    assert db.get_state(tg.QUEUE_KEY) == []


def test_queue_tracks_implicit_pick_cancellation_without_explicit_pick_id(monkeypatch):
    t0 = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)
    (pid_bs,) = db.save_bond_picks([
        {"account_id": "BS-1", "run_id": "r1", "kind": "pick", "isin": "RU000A10B099",
         "secid": "B099", "name": "Бонд 99", "quantity": 3, "price_limit": 98.5},
    ])
    assert tg.queue_text("Купить B099", secid="B099", account_id="BS-1", side=1, now=t0)
    assert db.set_bond_pick_status(pid_bs, "cancelled", expect=("shown",))

    sent: list[str] = []
    monkeypatch.setattr(tg, "send_telegram_text", lambda text, **kw: sent.append(text) or True)
    ok, _ = tg.send_daily([], now=t0 + timedelta(hours=1))
    assert ok is True and sent == []
    assert db.get_state(tg.QUEUE_KEY) == []


# ---------------------------------------------------------------------------
# 4. Смена рекомендации, конфликт без позднего «воскрешения» и отказ сверки
# ---------------------------------------------------------------------------

def test_queue_conflict_removed_permanently_and_no_late_resurrection(monkeypatch):
    t0 = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)
    guard = sg.Guard([])
    guard.register([{"secid": "X1", "account_id": "B"}], -1)
    monkeypatch.setattr(sg, "snapshot", lambda: guard)

    sent: list[str] = []
    monkeypatch.setattr(tg, "send_telegram_text", lambda text, **kw: sent.append(text) or True)

    tg.queue_text("blocked_B", secid="X1", account_id="B", side=1, now=t0)
    tg.queue_text("allowed_I", secid="X1", account_id="I", side=1, now=t0)
    tg.queue_text("exit_B", secid="X1", account_id="B", side=-1, now=t0)
    tg.queue_text("useful_notice", now=t0)

    ok1, _ = tg.send_daily([], now=t0 + timedelta(minutes=10))
    assert ok1 is True and len(sent) == 1
    assert "allowed_I" in sent[0] and "exit_B" in sent[0] and "useful_notice" in sent[0]
    assert "blocked_B" not in sent[0]
    assert db.get_state(tg.QUEUE_KEY) == []

    # Конфликт снят — заблокированный ранее совет НЕ должен воскреснуть и уйти с опозданием
    monkeypatch.setattr(sg, "snapshot", lambda: sg.Guard([]))
    ok2, _ = tg.send_daily([], now=t0 + timedelta(hours=1))
    assert ok2 is True and len(sent) == 1


def test_queue_recommendation_flip_in_queue_and_in_ideas_isolates_accounts(monkeypatch):
    t0 = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)
    sent: list[str] = []
    monkeypatch.setattr(tg, "send_telegram_text", lambda text, **kw: sent.append(text) or True)

    # Внутри очереди: на счёте B рекомендация сменилась с покупки на продажу, а на счёте I осталась покупка
    tg.queue_text("Купить X2 на B", secid="X2", account_id="B", side=1, now=t0)
    tg.queue_text("Купить X2 на I", secid="X2", account_id="I", side=1, now=t0 + timedelta(minutes=1))
    tg.queue_text("Продать X2 на B", secid="X2", account_id="B", side=-1, now=t0 + timedelta(minutes=5))

    # По X3 рекомендация сменилась в sent_ideas после постановки в очередь
    tg.queue_text("Купить X3", secid="X3", side=1, now=t0)
    db.save_idea("X3", "🔴 ПРОДАТЬ", "1 нед", None, "смена рекомендации",
                 source_type="market_idea", name="X3", secid="X3", direction=-1)

    ok, _ = tg.send_daily([], now=t0 + timedelta(hours=1))
    assert ok is True and len(sent) == 1
    assert "Купить X2 на B" not in sent[0]
    assert "Купить X3" not in sent[0]
    assert "Продать X2 на B" in sent[0]
    assert "Купить X2 на I" in sent[0]
    assert db.get_state(tg.QUEUE_KEY) == []


def test_queue_guard_error_holds_trade_item_and_delivers_after_recovery(monkeypatch):
    t0 = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)
    sent: list[str] = []
    monkeypatch.setattr(tg, "send_telegram_text", lambda text, **kw: sent.append(text) or True)

    tg.queue_text("Торговый совет X4", secid="X4", account_id="B", side=1, now=t0)
    tg.queue_text("Полезное уведомление", now=t0)

    monkeypatch.setattr(sg, "snapshot", lambda: 1 / 0)
    ok1, _ = tg.send_daily([], now=t0 + timedelta(minutes=10))
    assert ok1 is False and len(sent) == 1
    assert "Полезное уведомление" in sent[0]
    assert "Торговый совет X4" not in sent[0]
    assert len(db.get_state(tg.QUEUE_KEY) or []) == 1

    # Сверка восстановилась в пределах 48ч — валидный торговый совет уходит
    monkeypatch.setattr(sg, "snapshot", lambda: sg.Guard([]))
    ok2, _ = tg.send_daily([], now=t0 + timedelta(hours=1))
    assert ok2 is True and len(sent) == 2
    assert "Торговый совет X4" in sent[1]
    assert db.get_state(tg.QUEUE_KEY) == []


# ---------------------------------------------------------------------------
# 5. Связка ISIN/SECID при пустом SECID в портфеле и отказ от неоднозначных связей
# ---------------------------------------------------------------------------

def test_isin_secid_linked_from_reliable_db_when_portfolio_secid_empty(monkeypatch):
    app_mod = _import_app()
    buy_day = date(2026, 12, 11)
    monkeypatch.setattr(bp, "today_msk", lambda now=None: buy_day)

    # В портфеле SECID пустой, но в bond_cards есть достоверное сопоставление RU000A10CON1 <-> CON1
    db.save_bond_card("CON1", "RU000A10CON1", {"ISIN": "RU000A10CON1", "SECID": "CON1"})
    db.save_portfolio([{
        "isin": "RU000A10CON1", "name": "ОблигКонфликт", "sec_type": "bond",
        "quantity": 10, "currency": "RUB", "report_price": 99.0, "nominal": 1000.0, "value_rub": 9900.0,
    }], account_id="BS-1")
    # Даже если в bond_picks записано secid == isin, это не конфликтует с CON1
    db.save_bond_picks([{
        "account_id": "BS-1", "run_id": "r1", "kind": "swap", "isin": "RU000A10CON1",
        "secid": "RU000A10CON1", "name": "ОблигКонфликт", "quantity": 10, "price_limit": 98.7,
    }])
    db.save_idea("CON1", "🟢 КУПИТЬ", "1 мес", "+5%", "покупка CON1",
                 source_type="market_idea", entry_price=99.0, name="BuyCardCON1", sec_type="bond")
    db.save_idea("RU000A10CON1", "⚠️ Сократить позицию", "1 нед", None, "тревога CON1",
                 source_type="portfolio_alert", name="AlertCardCON1", isin="RU000A10CON1", sec_type="bond")

    ideas = app_mod._load_ideas()
    snap = app_mod._signal_snapshot()
    visible_names = {c["name"] for c in snap.cards(ideas["market"] + ideas["alerts"])}
    assert visible_names == {"AlertCardCON1"}

    # Проверяем прямую изоляцию счетов со связкой ISIN <-> SECID при пустом SECID в портфеле
    guard = sg.Guard([{"isin": "RU000A10CON1", "account_id": "BS-1"}])
    guard.register([{"isin": "RU000A10CON1", "account_id": "BS-1"}], -1)
    assert guard.blocked({"secid": "CON1", "account_id": "BS-1"}, 1) is True
    assert guard.blocked({"secid": "CON1", "account_id": "IIS-1"}, 1) is False

    # И в очереди Telegram связка тоже срабатывает строго в рамках счёта
    monkeypatch.setattr(sg, "snapshot", lambda: guard)
    sent: list[str] = []
    monkeypatch.setattr(tg, "send_telegram_text", lambda text, **kw: sent.append(text) or True)
    t0 = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)
    tg.queue_text("Купить CON1 на БС", secid="CON1", account_id="BS-1", side=1, now=t0)
    tg.queue_text("Купить CON1 на ИИС", secid="CON1", account_id="IIS-1", side=1, now=t0)
    assert tg.send_daily([], now=t0 + timedelta(minutes=5))[0] is True
    assert len(sent) == 1
    assert "Купить CON1 на БС" not in sent[0]
    assert "Купить CON1 на ИИС" in sent[0]
    assert db.get_state(tg.QUEUE_KEY) == []


def test_ambiguous_or_missing_isin_secid_mapping_is_not_linked():
    # Неоднозначный кэш: один SECID (AMBIG) указывает на два разных ISIN,
    # и один ISIN (RU000A10TWO1) указывает на два разных SECID
    db.save_bond_card("AMBIG", "RU000A10AMB1", {"ISIN": "RU000A10AMB1"})
    db.replace_bond_universe([
        {"secid": "AMBIG", "isin": "RU000A10AMB2", "name": "Другой выпуск"},
        {"secid": "TWOA", "isin": "RU000A10TWO1", "name": "Выпуск 2"},
        {"secid": "TWOB", "isin": "RU000A10TWO1", "name": "Выпуск 2"},
    ])
    guard = sg.Guard([
        {"isin": "RU000A10AMB1", "account_id": "B"},
        {"isin": "RU000A10TWO1", "account_id": "B"},
        {"isin": "RU000A10NOMAP", "account_id": "B"},
    ])
    guard.register([
        {"isin": "RU000A10AMB1", "account_id": "B"},
        {"isin": "RU000A10TWO1", "account_id": "B"},
        {"isin": "RU000A10NOMAP", "account_id": "B"},
    ], -1)

    assert guard.blocked({"secid": "AMBIG", "account_id": "B"}, 1) is False
    assert guard.blocked({"secid": "TWOA", "account_id": "B"}, 1) is False
    assert guard.blocked({"secid": "TWOB", "account_id": "B"}, 1) is False
    assert guard.blocked({"secid": "NOMAP", "account_id": "B"}, 1) is False


# ---------------------------------------------------------------------------
# 6. Дедупликация одинаковых дублей и сохранение разных сигналов / разных счетов
# ---------------------------------------------------------------------------

def test_dedup_identical_signals_and_preserve_distinct_signals_and_accounts(monkeypatch):
    db.save_bond_card("CON1", "RU000A10CON1", {"ISIN": "RU000A10CON1", "SECID": "CON1"})
    guard = sg.Guard([{"isin": "RU000A10CON1"}])

    # 1) Одинаковые дубли одной бумаги (по SECID и по ISIN) схлопываются в более свежий
    c_old = {"id": 1, "ticker_or_isin": "CON1", "action": "🟢 КУПИТЬ", "source_type": "market_idea",
             "name": "BuyOld", "created_at": "2026-12-14T08:00:00Z"}
    c_new = {"id": 2, "ticker_or_isin": "RU000A10CON1", "isin": "RU000A10CON1", "action": "🟢 КУПИТЬ",
             "source_type": "market_idea", "name": "BuyNew", "created_at": "2026-12-14T09:00:00Z"}
    assert [c["name"] for c in guard.cards([c_old, c_new])] == ["BuyNew"]

    # 2) Одинаковые продажи по разным кодам на одном счёте схлопываются, на разных счетах — сохраняются
    sells = [
        {"isin": "RU000A10CON1", "account_id": "BS-1", "name": "SwapSell"},
        {"secid": "CON1", "account_id": "BS-1", "name": "DupSell"},
        {"secid": "CON1", "account_id": "IIS-1", "name": "IisSell"},
    ]
    assert [r["name"] for r in guard.dedup(sells, side=-1)] == ["SwapSell", "IisSell"]

    # 3) Совпадающий и противоположный сигнал в разных счетах — оба сохраняются
    cross_acc = [
        {"secid": "CON1", "account_id": "BS-1", "action": "🟢 КУПИТЬ", "source_type": "market_idea", "name": "BuyBS"},
        {"isin": "RU000A10CON1", "account_id": "IIS-1", "action": "🟢 КУПИТЬ", "source_type": "market_idea", "name": "BuyIIS"},
        {"isin": "RU000A10CON1", "account_id": "IIS-1", "action": "🔴 ПРОДАТЬ", "source_type": "market_idea", "name": "SellIIS"},
    ]
    assert [c["name"] for c in guard.cards(cross_acc)] == ["BuyBS", "BuyIIS", "SellIIS"]

    # 4) Разные типы сигналов по одной бумаге НЕ удаляются
    distinct = [
        {"secid": "CON1", "action": "🟢 КУПИТЬ", "source_type": "market_idea", "signal_type": "div_rally", "name": "Div"},
        {"isin": "RU000A10CON1", "action": "🟢 КУПИТЬ", "source_type": "market_idea", "signal_type": "weekly_thesis", "name": "Thesis"},
        {"isin": "RU000A10CON1", "action": "⚠️ Внимание", "source_type": "portfolio_alert", "reason": "Оферта", "name": "Alert1"},
        {"isin": "RU000A10CON1", "action": "⚠️ Внимание", "source_type": "portfolio_alert", "reason": "Снижение рейтинга", "name": "Alert2"},
        {"action": "A", "name": "NoCode1"},
        {"action": "A", "name": "NoCode2"},
    ]
    assert [c["name"] for c in guard.cards(distinct)] == ["Div", "Thesis", "Alert1", "Alert2", "NoCode1", "NoCode2"]

    # 5) Без достоверного сопоставления ISIN/SECID два разных кода НЕ склеиваются
    unlinked = [
        {"ticker_or_isin": "UNKN1", "action": "🟢 КУПИТЬ", "source_type": "market_idea", "name": "U1"},
        {"isin": "RU000A10UNKN", "action": "🟢 КУПИТЬ", "source_type": "market_idea", "name": "U2"},
    ]
    assert [c["name"] for c in guard.cards(unlinked)] == ["U1", "U2"]

    # 6) Дедуп в очереди Telegram: одинаковый торговый дубль (SECID + ISIN) на одном счёте схлопывается,
    #    сигнал на другом счёте, разные signal_type и разные текстовые уведомления сохраняются
    t0 = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)
    sent: list[str] = []
    monkeypatch.setattr(tg, "send_telegram_text", lambda text, **kw: sent.append(text) or True)

    tg.queue_text("Купить CON1 v1", secid="CON1", account_id="BS-1", side=1, now=t0)
    tg.queue_text("Купить CON1 v2", isin="RU000A10CON1", account_id="BS-1", side=1, now=t0 + timedelta(minutes=1))
    tg.queue_text("Купить CON1 на ИИС", isin="RU000A10CON1", account_id="IIS-1", side=1, now=t0 + timedelta(minutes=2))
    tg.queue_text("Дивралли CON1", secid="CON1", account_id="BS-1", side=1, signal_type="div_rally", now=t0 + timedelta(minutes=3))
    tg.queue_text("Тезис CON1", secid="CON1", account_id="BS-1", side=1, signal_type="weekly_thesis", now=t0 + timedelta(minutes=4))
    tg.queue_text("Полезное сообщение A", now=t0)
    tg.queue_text("Полезное сообщение A", now=t0 + timedelta(minutes=1))
    tg.queue_text("Полезное сообщение B", now=t0 + timedelta(minutes=2))

    ok, _ = tg.send_daily([], now=t0 + timedelta(minutes=10))
    assert ok is True and len(sent) == 1
    body = sent[0]
    assert "Купить CON1 v1" not in body
    assert "Купить CON1 v2" in body
    assert "Купить CON1 на ИИС" in body
    assert "Дивралли CON1" in body
    assert "Тезис CON1" in body
    assert body.count("Полезное сообщение A") == 1
    assert "Полезное сообщение B" in body
    assert db.get_state(tg.QUEUE_KEY) == []


def test_unknown_queue_direction_does_not_replace_sell(monkeypatch):
    t0 = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(sg, "snapshot", lambda: sg.Guard([]))
    sent = []
    monkeypatch.setattr(tg, "send_telegram_text", lambda text, **kw: sent.append(text) or True)
    tg.queue_text("Продажа", secid="X5", side=-1, now=t0)
    tg.queue_text("Справка", secid="X5", now=t0 + timedelta(minutes=1))
    assert tg.send_daily([], now=t0 + timedelta(minutes=2))[0]
    assert "Продажа" in sent[0] and "Справка" in sent[0]


def test_queue_distinct_signal_types_do_not_replace_each_other(monkeypatch):
    t0 = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(sg, "snapshot", lambda: sg.Guard([]))
    sent = []
    monkeypatch.setattr(tg, "send_telegram_text", lambda text, **kw: sent.append(text) or True)
    tg.queue_text("Покупка", secid="X5", side=1, signal_type="weekly", now=t0)
    tg.queue_text("Продажа", secid="X5", side=-1, signal_type="swap", now=t0 + timedelta(minutes=1))
    assert tg.send_daily([], now=t0 + timedelta(minutes=2))[0]
    assert "Покупка" in sent[0] and "Продажа" in sent[0]


def test_dedup_collapses_same_buy_across_source_type():
    db.save_bond_card("CON1", "RU000A10CON1", {"ISIN": "RU000A10CON1", "SECID": "CON1"})
    guard = sg.Guard([{"isin": "RU000A10CON1"}])
    rows = [
        {"secid": "CON1", "action": "🟢 КУПИТЬ", "source_type": "market_idea",
         "signal_type": "div_rally", "name": "Idea", "created_at": "2026-12-14T08:00:00Z"},
        {"isin": "RU000A10CON1", "action": "🟢 КУПИТЬ", "source_type": "portfolio_alert",
         "signal_type": "div_rally", "name": "Alert", "created_at": "2026-12-14T09:00:00Z"},
    ]
    assert [r["name"] for r in guard.dedup(rows)] == ["Alert"]
