from __future__ import annotations

import threading
import time
from datetime import date
from typing import Any

import calendar_utils
import db
import report_period


def _setup(
    monkeypatch: Any,
    accounts: list[dict[str, Any]],
    imports: dict[str, list[dict[str, Any]]],
    holidays: set[date] | None = None,
) -> dict[str, Any]:
    state: dict[str, Any] = {}
    hol = holidays or set()
    monkeypatch.setattr(db, "get_state", lambda k, default=None: state.get(k, default))
    monkeypatch.setattr(db, "set_state", lambda k, v: state.__setitem__(k, v))
    monkeypatch.setattr(db, "get_accounts", lambda: accounts)
    monkeypatch.setattr(db, "get_report_imports", lambda aid: list(imports.get(aid, [])))
    monkeypatch.setattr(calendar_utils, "is_trading_day", lambda d: d.weekday() < 5 and d not in hol)
    return state


def _acc(aid: str = "bs", atype: str = "broker", **extra: Any) -> dict[str, Any]:
    return {"account_id": aid, "account_type": atype, "label": "ИИС-3" if atype == "iis3" else "БС", **extra}


def _imp(p_from: str | None, r_date: str | None) -> dict[str, Any]:
    return {"period_from": p_from, "report_date": r_date}


def test_normal_gap_and_full_coverage(monkeypatch: Any) -> None:
    sent: list[str] = []
    _setup(monkeypatch, [_acc()], {"bs": [_imp("2026-05-01", "2026-05-14")]})
    assert report_period.remind(date(2026, 6, 1), lambda t: (sent.append(t), True)[1]) is True
    assert len(sent) == 1
    assert "Загрузите в агент отчёт ВТБ за период с 15.05.2026 по 31.05.2026." in sent[0]

    sent.clear()
    _setup(monkeypatch, [_acc()], {"bs": [_imp("2026-05-01", "2026-05-31")]})
    assert report_period.remind(date(2026, 6, 1), lambda t: (sent.append(t), True)[1]) is False
    assert sent == []


def test_no_history_and_no_active_days_silent(monkeypatch: Any) -> None:
    sent: list[str] = []
    _setup(monkeypatch, [_acc()], {"bs": []})
    assert report_period.remind(date(2026, 6, 1), lambda t: (sent.append(t), True)[1]) is False
    assert sent == []

    # Открыт в субботу в конце месяца — активных торговых дней в мае нет
    _setup(monkeypatch, [_acc(opened_at="2026-05-30")], {"bs": [_imp("2026-05-30", "2026-05-30")]})
    assert report_period.remind(date(2026, 6, 1), lambda t: (sent.append(t), True)[1]) is False
    assert sent == []


def test_friday_to_monday_trailing_weekend(monkeypatch: Any) -> None:
    sent: list[str] = []
    # Пятница 29.05.2026 закрыта, 30–31.05 выходные -> в понедельник 01.06 молчим
    _setup(monkeypatch, [_acc()], {"bs": [_imp("2026-05-01", "2026-05-29")]})
    assert report_period.remind(date(2026, 6, 1), lambda t: (sent.append(t), True)[1]) is False
    assert sent == []

    # Пятница 29.05.2026 не покрыта -> в понедельник 01.06 просим с 29.05 по 31.05
    _setup(monkeypatch, [_acc()], {"bs": [_imp("2026-05-01", "2026-05-28")]})
    assert report_period.remind(date(2026, 6, 1), lambda t: (sent.append(t), True)[1]) is True
    assert "с 29.05.2026 по 31.05.2026" in sent[0]


def test_weekend_silent(monkeypatch: Any) -> None:
    sent: list[str] = []
    _setup(monkeypatch, [_acc()], {"bs": [_imp("2026-05-01", "2026-05-14")]})
    assert report_period.remind(date(2026, 6, 6), lambda t: (sent.append(t), True)[1]) is False
    assert report_period.remind(date(2026, 6, 7), lambda t: (sent.append(t), True)[1]) is False
    assert sent == []


def test_year_boundary_and_holidays(monkeypatch: Any) -> None:
    sent: list[str] = []
    holidays = {date(2026, 12, 31)}
    _setup(monkeypatch, [_acc()], {"bs": [_imp("2026-12-01", "2026-12-18")]}, holidays=holidays)
    assert report_period.remind(date(2027, 1, 4), lambda t: (sent.append(t), True)[1]) is True
    assert "с 21.12.2026 по 03.01.2027" in sent[0]


def test_two_accounts_single_message_without_ids(monkeypatch: Any) -> None:
    sent: list[str] = []
    accs = [_acc("secret_acc_1", "broker"), _acc("secret_acc_2", "iis3")]
    imps = {
        "secret_acc_1": [_imp("2026-05-01", "2026-05-14")],
        "secret_acc_2": [_imp("2026-05-01", "2026-05-21")],
    }
    _setup(monkeypatch, accs, imps)
    assert report_period.remind(date(2026, 6, 1), lambda t: (sent.append(t), True)[1]) is True
    assert len(sent) == 1
    assert "Загрузите в агент отчёт ВТБ за период" in sent[0]
    assert "БС: с 15.05.2026 по 31.05.2026" in sent[0]
    assert "ИИС-3: с 22.05.2026 по 31.05.2026" in sent[0]
    assert "secret_acc_1" not in sent[0] and "secret_acc_2" not in sent[0]

    sent.clear()
    imps["secret_acc_2"] = [_imp("2026-05-01", "2026-05-14")]
    _setup(monkeypatch, accs, imps)
    assert report_period.remind(date(2026, 6, 1), lambda t: (sent.append(t), True)[1]) is True
    assert len(sent) == 1
    assert "с 15.05.2026 по 31.05.2026 (БС и ИИС-3)" in sent[0]


def test_overlaps_and_bad_dates(monkeypatch: Any) -> None:
    sent: list[str] = []
    rows = [
        _imp("2026-05-12", "2026-05-22"),
        _imp("2026-05-01", "2026-05-15"),
        _imp("2026-05-20", "2026-05-29"),
        _imp("bad", "2026-05-15"),
        _imp("2026-05-25", "2026-05-10"),
        _imp(None, "2099-12-31"),
        _imp(None, None),
    ]
    _setup(monkeypatch, [_acc(opened_at="not-a-date")], {"bs": rows}, holidays={date(2026, 5, 1)})
    assert report_period.remind(date(2026, 6, 1), lambda t: (sent.append(t), True)[1]) is False
    assert sent == []


def test_end_date_not_before_last_import(monkeypatch: Any) -> None:
    sent: list[str] = []
    rows = [_imp("2026-05-01", "2026-05-14"), _imp("2026-06-01", "2026-06-01")]
    _setup(monkeypatch, [_acc(report_date="2026-06-01")], {"bs": rows})
    assert report_period.remind(date(2026, 6, 1), lambda t: (sent.append(t), True)[1]) is True
    assert "с 15.05.2026 по 01.06.2026" in sent[0]


def test_retry_dedup_and_14_day_suppression(monkeypatch: Any) -> None:
    sent: list[str] = []
    state = _setup(monkeypatch, [_acc()], {"bs": [_imp("2026-05-01", "2026-05-14")]})

    # Сбой отправки: возвращаем True (подавляем старое), но штамп sent_at не ставим
    assert report_period.remind(date(2026, 6, 1), lambda _: False) is True
    assert "sent_at" not in state.get(report_period.STATE_KEY, {})

    # Повтор в тот же день после сбоя: уходит и ставит штамп
    assert report_period.remind(date(2026, 6, 1), lambda t: (sent.append(t), True)[1]) is True
    assert len(sent) == 1

    # Повторный вызов того же дня: дедуп без отправки, возвращает True
    assert report_period.remind(date(2026, 6, 1), lambda t: (sent.append(t), True)[1]) is True
    assert len(sent) == 1

    # Через 11 дней (< 14): не шлёт, подавляет старое напоминание (ключ app не трогает)
    assert report_period.remind(date(2026, 6, 12), lambda t: (sent.append(t), True)[1]) is True
    assert len(sent) == 1
    assert "vtb_report_reminded_at" not in state

    # Через 14 дней: не мешает обычному напоминанию
    assert report_period.remind(date(2026, 6, 15), lambda t: (sent.append(t), True)[1]) is False
    assert len(sent) == 1


def test_preserves_old_gap_across_months_until_closed(monkeypatch: Any) -> None:
    sent: list[str] = []
    imports = {"bs": [_imp("2026-05-01", "2026-05-14")]}
    state = _setup(monkeypatch, [_acc()], imports)

    assert report_period.remind(date(2026, 6, 1), lambda t: (sent.append(t), True)[1]) is True
    assert "с 15.05.2026 по 31.05.2026" in sent[-1]

    # Прошёл июнь без загрузки: майская дыра не потеряна
    assert report_period.remind(date(2026, 7, 1), lambda t: (sent.append(t), True)[1]) is True
    assert "с 15.05.2026 по 30.06.2026" in sent[-1]

    # Даже если загрузили только июнь и июль без закрытия мая, старый пропуск хранится
    imports["bs"].append(_imp("2026-06-01", "2026-07-31"))
    assert report_period.remind(date(2026, 8, 3), lambda t: (sent.append(t), True)[1]) is True
    assert "с 15.05.2026 по 02.08.2026" in sent[-1]

    # Закрыли майский пропуск — состояние дыр очистилось, напоминание молчит
    imports["bs"].append(_imp("2026-05-15", "2026-05-31"))
    assert report_period.remind(date(2026, 8, 4), lambda t: (sent.append(t), True)[1]) is False
    assert state[report_period.STATE_KEY]["open_gaps"] == {}


def test_parallel_send_guard(monkeypatch: Any) -> None:
    sent: list[str] = []
    _setup(monkeypatch, [_acc()], {"bs": [_imp("2026-05-01", "2026-05-14")]})
    barrier = threading.Barrier(2)
    results: list[bool] = []

    def slow_send(text: str) -> bool:
        time.sleep(0.05)
        sent.append(text)
        return True

    def worker() -> None:
        barrier.wait()
        results.append(report_period.remind(date(2026, 6, 1), slow_send))

    threads = [threading.Thread(target=worker), threading.Thread(target=worker)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert results == [True, True]
    assert len(sent) == 1

def test_no_back_to_back_messages_across_months(monkeypatch):
    _setup(monkeypatch, [_acc()], {"bs": [_imp("2026-04-01", "2026-04-14")]})
    sent = []
    for day in (date(2026, 5, 29), date(2026, 6, 1)):
        assert report_period.remind(day, lambda text: sent.append(text) or True)
    assert len(sent) == 1


def test_period_replaces_stale_message_in_trade_watch(monkeypatch):
    import app
    today = date(2026, 6, 1)
    _setup(monkeypatch, [_acc(report_date="2026-05-01")], {"bs": [_imp("2026-05-01", "2026-05-01")]})
    sent = []
    monkeypatch.setattr(calendar_utils, "today_msk", lambda: today)
    monkeypatch.setattr(app, "send_telegram_text", lambda text: sent.append(text) or True)
    monkeypatch.setattr(app.trades, "refresh_open_trades", lambda: None)
    monkeypatch.setattr(app.trades, "close_stale_manual_trades", lambda: None)
    monkeypatch.setattr(app.shorts, "refresh", lambda: None)
    app._refresh_trade_watch([])
    app._refresh_trade_watch([])
    assert len(sent) == 1 and "за период" in sent[0]

def test_no_holiday_alert_and_late_first_daily_import(monkeypatch):
    import app
    first = date(2026, 6, 1)
    sent = []
    _setup(monkeypatch, [_acc(report_date="2026-05-04", opened_at="2025-08-20")],
           {"bs": [_imp(None, "2026-05-29")]}, holidays={first})
    send = lambda t: sent.append(t) or True
    monkeypatch.setattr(app, "send_telegram_text", send)
    assert not report_period.remind(first, send) and not app._remind_stale_vtb_report(first)
    assert sent == []
    assert report_period.remind(date(2026, 6, 2), send)
    assert "с 01.05.2026 по 01.06.2026" in sent[0]
