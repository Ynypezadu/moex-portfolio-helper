"""Тесты режима рынка «бык/медведь» (market_regime.py) и его интеграции с target_portfolio и app."""
from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import pytest

import db
import market_history as mh
import market_regime as mr
import target_portfolio as tp


@pytest.fixture(autouse=True)
def _tmp(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "mr.db")
    monkeypatch.setattr(mr.cu, "today_msk", lambda: date(2026, 11, 30))
    import tg_notifier
    monkeypatch.setattr(tg_notifier, "TG_BOT_TOKEN", "")
    yield


def _bars(closes: list[float], end_day: str = "2026-11-24") -> list[dict[str, Any]]:
    end = date.fromisoformat(end_day)
    # Создаём будни назад от end_day
    days: list[str] = []
    cur = end
    while len(days) < len(closes):
        if cur.weekday() < 5:
            days.append(cur.isoformat())
        cur -= timedelta(days=1)
    days.reverse()
    return [{"trade_date": d, "close": c, "tr": c} for d, c in zip(days, closes)]


def test_safe_fail_when_insufficient_bars_or_error(monkeypatch):
    sent: list[str] = []
    monkeypatch.setattr(mr, "send_telegram_text", lambda t: sent.append(t) or True)
    monkeypatch.setattr(mh, "last_closed_day", lambda: "2026-11-24")
    monkeypatch.setattr(mh, "get_series", lambda *a, **k: _bars([2500.0] * 49))
    assert mr.refresh() == {}
    assert mr.current() is None
    assert mr.is_bear() is False
    assert sent == []

    # Если предыдущий режим уже был сохранён — при сбое сохраняется он же
    saved = {"regime": "bear", "date": "2026-11-23", "close": 2300.0, "sma50": 2400.0, "diff_pct": -4.17, "changed_at": "2026-11-20"}
    db.set_state(mr.STATE_KEY, saved)

    def boom(*a, **k):
        raise RuntimeError("ISS down")

    monkeypatch.setattr(mh, "get_series", boom)
    assert mr.refresh() == saved
    assert mr.is_bear() is True
    assert sent == []


def test_initial_run_sets_regime_without_telegram_spam(monkeypatch):
    sent: list[str] = []
    monkeypatch.setattr(mr, "send_telegram_text", lambda t: sent.append(t) or True)
    monkeypatch.setattr(mh, "last_closed_day", lambda: "2026-11-24")

    # Первая инициализация внутри ±2% -> режим не определён (None), без сообщения
    closes = [2500.0] * 49 + [2510.0]
    monkeypatch.setattr(mh, "get_series", lambda *a, **k: _bars(closes))
    st_mid = mr.refresh()
    assert st_mid["regime"] is None
    assert mr.current() is None
    assert mr.is_bull() is False
    assert mr.is_bear() is False
    assert sent == []

    # Выше +2% -> bull без сообщения
    closes_bull = [2500.0] * 49 + [2600.0]
    monkeypatch.setattr(mh, "last_closed_day", lambda: "2026-11-25")
    monkeypatch.setattr(mh, "get_series", lambda *a, **k: _bars(closes_bull, "2026-11-25"))
    st = mr.refresh()
    assert st["regime"] == "bull"
    assert st["date"] == "2026-11-25"
    assert st["changed_at"] == "2026-11-25"
    assert mr.is_bear() is False
    assert mr.is_bull(today=date(2026, 11, 25)) is True
    assert sent == []


def test_hysteresis_and_telegram_notifications(monkeypatch):
    sent: list[str] = []
    monkeypatch.setattr(mr, "send_telegram_text", lambda t: sent.append(t) or True)
    monkeypatch.setattr(mh, "last_closed_day", lambda: "2026-11-24")

    # 1) Начально: бык (> +2%)
    monkeypatch.setattr(mh, "get_series", lambda *a, **k: _bars([2500.0] * 49 + [2600.0]))
    st = mr.refresh()
    assert st["regime"] == "bull" and sent == []

    # 2) Внутри полосы -1% (не ниже -2%): остаётся бык, changed_at не меняется
    monkeypatch.setattr(mh, "get_series", lambda *a, **k: _bars([2500.0] * 49 + [2475.0], "2026-11-25"))
    monkeypatch.setattr(mh, "last_closed_day", lambda: "2026-11-25")
    st2 = mr.refresh()
    assert st2["regime"] == "bull" and st2["changed_at"] == "2026-11-24" and sent == []

    # 3) Пробили ниже -2% -> медведь, одно сообщение в Telegram
    monkeypatch.setattr(mh, "get_series", lambda *a, **k: _bars([2500.0] * 49 + [2400.0], "2026-11-26"))
    monkeypatch.setattr(mh, "last_closed_day", lambda: "2026-11-26")
    st3 = mr.refresh()
    assert st3["regime"] == "bear" and st3["changed_at"] == "2026-11-26"
    assert len(sent) == 1
    assert sent[0].startswith("🐻 Режим рынка: медвежий")
    assert "EQMX не докупаем" in sent[0]
    assert mr.is_bear() is True

    # 4) Отскочили на +1% от средней (внутри ±2%) -> остаёмся в медведе!
    sent.clear()
    monkeypatch.setattr(mh, "get_series", lambda *a, **k: _bars([2500.0] * 49 + [2525.0], "2026-11-27"))
    monkeypatch.setattr(mh, "last_closed_day", lambda: "2026-11-27")
    st4 = mr.refresh()
    assert st4["regime"] == "bear" and st4["changed_at"] == "2026-11-26" and sent == []

    # 5) Пробили выше +2% -> бык, одно сообщение в Telegram
    monkeypatch.setattr(mh, "get_series", lambda *a, **k: _bars([2500.0] * 49 + [2600.0], "2026-11-30"))
    monkeypatch.setattr(mh, "last_closed_day", lambda: "2026-11-30")
    st5 = mr.refresh()
    assert st5["regime"] == "bull" and st5["changed_at"] == "2026-11-30"
    assert len(sent) == 1
    assert sent[0].startswith("🐂 Режим рынка: бычий")
    assert "EQMX" in sent[0]
    assert mr.is_bear() is False


def test_refresh_notify_false_suppresses_telegram(monkeypatch):
    sent: list[str] = []
    monkeypatch.setattr(mr, "send_telegram_text", lambda t: sent.append(t) or True)
    monkeypatch.setattr(mh, "last_closed_day", lambda: "2026-11-24")
    db.set_state(mr.STATE_KEY, {"regime": "bull", "changed_at": "2026-11-01"})
    monkeypatch.setattr(mh, "get_series", lambda *a, **k: _bars([2500.0] * 49 + [2300.0]))
    st = mr.refresh(notify=False)
    assert st["regime"] == "bear" and sent == []


@pytest.mark.parametrize("regime", ["bull", "bear"])
@pytest.mark.parametrize("age, valid", [(-1, False), (0, True), (10, True), (11, False)])
def test_one_freshness_window_for_both_regimes(regime, age, valid):
    today = date(2026, 11, 30)
    saved = {"regime": regime, "date": (today - timedelta(days=age)).isoformat()}
    db.set_state(mr.STATE_KEY, saved)
    assert mr.current(today) == (saved if valid else None)
    assert mr.is_bull(today) == (valid and regime == "bull")
    assert mr.is_bear(today) == (valid and regime == "bear")


def test_refresh_rejects_stale_future_and_replayed_bars(monkeypatch):
    saved = {"regime": "bull", "date": "2026-11-27", "changed_at": "2026-11-27"}
    db.set_state(mr.STATE_KEY, saved)
    sent = []
    monkeypatch.setattr(mr, "send_telegram_text", sent.append)
    monkeypatch.setattr(mh, "last_closed_day", lambda: "2026-12-04")
    for end in ("2026-11-13", "2026-11-26", "2026-11-27"):
        bars = _bars([2500.0] * 49 + [2300.0], end)
        bars += [{"trade_date": "2026-12-04", "close": 2000.0}]
        monkeypatch.setattr(mh, "get_series", lambda *a, **k: bars)
        assert mr.refresh() == saved
        assert db.get_state(mr.STATE_KEY) == saved
    assert sent == []


def test_refresh_uses_expired_state_for_hysteresis_and_notifies_fresh_transition(monkeypatch):
    sent = []
    monkeypatch.setattr(mr, "send_telegram_text", sent.append)
    monkeypatch.setattr(mh, "last_closed_day", lambda: "2026-11-27")
    old = {"regime": "bull", "date": "2026-11-05", "changed_at": "2026-11-05"}
    db.set_state(mr.STATE_KEY, old)
    monkeypatch.setattr(mh, "get_series", lambda *a, **k: _bars([2500.0] * 50, "2026-11-27"))
    assert mr.current() is None
    assert mr.refresh()["regime"] == "bull"
    assert sent == []
    db.set_state(mr.STATE_KEY, old)
    monkeypatch.setattr(mh, "get_series", lambda *a, **k: _bars([2500.0] * 49 + [2300.0], "2026-11-27"))
    assert mr.refresh()["regime"] == "bear"
    assert len(sent) == 1 and sent[0].startswith("🐻 Режим рынка: медвежий")


def test_target_portfolio_suppresses_eqmx_buy_in_bear(monkeypatch):
    import calendar_utils as cu

    today_ref = date(2026, 11, 25)
    monkeypatch.setattr(cu, "today_msk", lambda now=None: today_ref)

    # Неизвестный режим -> покупку EQMX не советуем
    assert tp._index_fund_advice([], [], 50_000.0, 1_000_000.0, below=True) is None

    db.set_state(mr.STATE_KEY, {"regime": "bear", "date": "2026-11-24", "close": 2300.0, "sma50": 2500.0, "diff_pct": -8.0})
    advice = tp._index_fund_advice([], [], 50_000.0, 1_000_000.0, below=True)
    assert advice == "режим рынка медвежий: акции и EQMX не докупаем, новые деньги направляем в облигации"
    assert "докупить фонд EQMX" not in advice

    # В bear по P2 продаётся весь доступный EQMX (и при перевесе, и при недовесе), а при отсутствии EQMX покупка подавляется
    eqmx = [{"name": "EQMX фонд", "sec_type": "etf", "secid": "EQMX"}]
    sell_advice = tp._index_fund_advice(eqmx, [250_000.0], 250_000.0, 1_000_000.0, below=False)
    assert sell_advice == "медвежий режим (P2): продать доступный EQMX примерно на 250 000 ₽ (в LQDT или облигации; для P2-выхода из EQMX отдельные акции не продаём)"
    sell_low_advice = tp._index_fund_advice(eqmx, [20_700.0], 80_000.0, 1_000_000.0, below=True)
    assert sell_low_advice == "медвежий режим (P2): продать доступный EQMX примерно на 20 000 ₽ (в LQDT или облигации; для P2-выхода из EQMX отдельные акции не продаём)"

    # Устаревший бычий режим (> 10 дней) -> is_bull=False и покупку EQMX не советуем
    db.set_state(mr.STATE_KEY, {"regime": "bull", "date": "2026-11-10", "close": 2600.0, "sma50": 2500.0, "diff_pct": 4.0})
    assert mr.is_bull() is False
    assert tp._index_fund_advice([], [], 50_000.0, 1_000_000.0, below=True) is None

    db.set_state(mr.STATE_KEY, {"regime": "bull", "date": "2026-11-26"})
    assert tp._index_fund_advice([], [], 50_000.0, 1_000_000.0, below=True) is None

    # В свежем бычьем режиме (<= 10 дн.) покупка EQMX снова советуется
    db.set_state(mr.STATE_KEY, {"regime": "bull", "date": "2026-11-24", "close": 2600.0, "sma50": 2500.0, "diff_pct": 4.0})
    assert mr.is_bull() is True
    bull_advice = tp._index_fund_advice([], [], 50_000.0, 1_000_000.0, below=True)
    assert bull_advice and "докупить фонд EQMX" in bull_advice


def test_transition_to_bear_with_eqmx_sends_p2_sell_action(monkeypatch):
    sent: list[str] = []
    monkeypatch.setattr(mr, "send_telegram_text", lambda t: sent.append(t) or True)
    monkeypatch.setattr(mh, "last_closed_day", lambda: "2026-11-26")
    db.init_db()
    db.set_state(mr.STATE_KEY, {"regime": "bull", "date": "2026-11-25", "changed_at": "2026-11-01"})
    db.save_portfolio([
        {"isin": "RU000A101EJ5", "secid": "EQMX", "name": "EQMX ETF", "sec_type": "stock", "currency": "RUB", "quantity": 165.0, "report_price": 125.0, "live_price": 125.5, "value_rub": 20707.5},
        {"isin": "RU000A101NZ2", "secid": "GOLD", "name": "GOLD ETF", "sec_type": "stock", "currency": "RUB", "quantity": 1501.0, "report_price": 2.6, "live_price": 2.6, "value_rub": 3902.6},
        {"isin": "SBER", "secid": "SBER", "name": "Сбербанк ао", "sec_type": "stock", "currency": "RUB", "quantity": 130.0, "report_price": 283.0, "live_price": 283.0, "value_rub": 36790.0},
    ])
    monkeypatch.setattr(mh, "get_series", lambda *a, **k: _bars([2500.0] * 49 + [2400.0], "2026-11-26"))
    st = mr.refresh()
    assert st["regime"] == "bear"
    assert len(sent) == 1
    assert "Продайте EQMX (165 шт., ≈20 708 ₽) в LQDT или облигации" in sent[0]
    assert "GOLD и денежные фонды не трогаем" in sent[0]

    # Переход в bear без EQMX (только акции и GOLD) -> стандартное короткое сообщение
    sent.clear()
    db.set_state(mr.STATE_KEY, {"regime": "bull", "date": "2026-11-26", "changed_at": "2026-11-01"})
    db.save_portfolio([
        {"isin": "RU000A101NZ2", "secid": "GOLD", "name": "GOLD ETF", "sec_type": "stock", "currency": "RUB", "quantity": 1501.0, "report_price": 2.6, "live_price": 2.6, "value_rub": 3902.6},
    ])
    monkeypatch.setattr(mh, "last_closed_day", lambda: "2026-11-27")
    monkeypatch.setattr(mh, "get_series", lambda *a, **k: _bars([2500.0] * 49 + [2400.0], "2026-11-27"))
    mr.refresh()
    assert len(sent) == 1
    assert "Продайте EQMX" not in sent[0]
    assert "Акции и EQMX не докупаем, новые деньги — в облигации." in sent[0]


def test_reversal_watch_hysteresis_and_first_run(monkeypatch):
    sent: list[str] = []
    monkeypatch.setattr(mr, "send_telegram_text", lambda t: sent.append(t) or True)
    monkeypatch.setattr(mr.cu, "today_msk", lambda: date(2026, 12, 7))
    db.init_db()

    # 1) Первый запуск (prev is None) при -4% -> bear, reversal_watch=False
    monkeypatch.setattr(mh, "last_closed_day", lambda: "2026-11-30")
    monkeypatch.setattr(mh, "get_series", lambda *a, **k: _bars([2500.0] * 49 + [2400.0], "2026-11-30"))
    st1 = mr.refresh(notify=False)
    assert st1["regime"] == "bear" and st1["reversal_watch"] is False
    assert mr.is_reversal_watch(date(2026, 11, 30)) is False

    # 2) Подход к SMA50: -0.8% -> reversal_watch=True (при этом остаёмся в bear)
    monkeypatch.setattr(mh, "last_closed_day", lambda: "2026-12-01")
    monkeypatch.setattr(mh, "get_series", lambda *a, **k: _bars([2500.0] * 49 + [2480.0], "2026-12-01"))
    st2 = mr.refresh(notify=False)
    assert st2["regime"] == "bear" and st2["reversal_watch"] is True
    assert mr.is_reversal_watch(date(2026, 12, 1)) is True

    # 3) Откат до -1.5% (коридор -2% .. -1%) -> пауза удерживается
    monkeypatch.setattr(mh, "last_closed_day", lambda: "2026-12-02")
    monkeypatch.setattr(mh, "get_series", lambda *a, **k: _bars([2500.0] * 49 + [2462.0], "2026-12-02"))
    st3 = mr.refresh(notify=False)
    assert st3["regime"] == "bear" and st3["reversal_watch"] is True

    # 4) Провал ниже -2.0% -> пауза снимается
    monkeypatch.setattr(mh, "last_closed_day", lambda: "2026-12-03")
    monkeypatch.setattr(mh, "get_series", lambda *a, **k: _bars([2500.0] * 49 + [2440.0], "2026-12-03"))
    st4 = mr.refresh(notify=False)
    assert st4["regime"] == "bear" and st4["reversal_watch"] is False

    # 5) Заход чуть выше SMA50 (+0.5%, ещё bear из-за +2% гистерезиса) -> снова пауза True
    monkeypatch.setattr(mh, "last_closed_day", lambda: "2026-12-04")
    monkeypatch.setattr(mh, "get_series", lambda *a, **k: _bars([2500.0] * 49 + [2512.0], "2026-12-04"))
    st5 = mr.refresh(notify=False)
    assert st5["regime"] == "bear" and st5["reversal_watch"] is True

    # 6) Пробой выше +2% -> bull, reversal_watch=False
    monkeypatch.setattr(mh, "last_closed_day", lambda: "2026-12-07")
    monkeypatch.setattr(mh, "get_series", lambda *a, **k: _bars([2500.0] * 49 + [2600.0], "2026-12-07"))
    st6 = mr.refresh(notify=False)
    assert st6["regime"] == "bull" and st6["reversal_watch"] is False
    assert mr.is_reversal_watch(date(2026, 12, 7)) is False

