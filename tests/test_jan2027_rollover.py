"""Регрессия перехода 2026 → 2027: календарь MOEX, ИИС, налог и бюджет января.

Сеть не используется. Календарные проверки идут через настоящие
`is_trading_day` / `is_settlement_day` / `is_buy_day`; перекрытие 2027 года
кладётся в `agent_state['moex:dailytable']`, а не подменой функций.
"""
from __future__ import annotations

from datetime import date

import pytest

import agent_schedule
import app
import calendar_utils
import db
import fees
import iis_signals
import market_history as mh
import report_period
import target_portfolio as tp
import tax_december


@pytest.fixture(autouse=True)
def _rollover_db(tmp_path, monkeypatch):
    path = tmp_path / "rollover.db"
    monkeypatch.setattr(db, "DB_PATH", path)
    db._invalidate_caches()
    db.init_db(path)
    mh._reset_dailytable_cache()
    yield path
    mh._reset_dailytable_cache()


def _iis(account_id: str = "IIS1", **extra) -> None:
    row = {
        "account_id": account_id,
        "account_type": "iis3",
        "label": "ИИС-3",
        "opened_at": "2025-04-12",
    }
    row.update(extra)
    db.upsert_account(row)


def _broker(account_id: str = "BS1", **extra) -> None:
    row = {"account_id": account_id, "account_type": "broker", "label": "БС"}
    row.update(extra)
    db.upsert_account(row)


def test_moex_dailytable_refresh_is_scheduled_and_reports_status(monkeypatch):
    job = app.scheduler.get_job("moex_dailytable_refresh")
    assert job is not None
    assert "moex_dailytable_refresh" in agent_schedule.KNOWN_JOB_IDS
    fields = {f.name: str(f) for f in job.trigger.fields}
    assert fields["hour"] == "3" and fields["minute"] == "15"
    assert getattr(job.trigger.timezone, "key", str(job.trigger.timezone)) == "Asia/Yekaterinburg"
    assert job.misfire_grace_time == 6 * 3600
    assert job.coalesce is True and job.max_instances == 1
    assert job.func.__qualname__.startswith("_logged")

    backup = app.scheduler.get_job("daily_backup")
    assert backup is not None
    backup_fields = {f.name: str(f) for f in backup.trigger.fields}
    moex_min = int(fields["hour"]) * 60 + int(fields["minute"])
    backup_min = int(backup_fields["hour"]) * 60 + int(backup_fields["minute"])
    assert moex_min < backup_min

    schedule = agent_schedule.build_schedule(
        app.scheduler,
        has_iis3=True,
        bond_picker_enabled=True,
        bond_swap_enabled=True,
    )
    daily = next(sec["rows"] for sec in schedule["sections"] if sec["key"] == "daily")
    times = [row["when"].split(",")[0].strip() for row in daily]
    assert times == sorted(times)
    by_title = {row["title"]: row for row in daily}
    assert by_title["Календарь торгов Мосбиржи"]["when"] == "03:15"
    assert "кэш без сети" in by_title["Календарь торгов Мосбиржи"]["detail"]
    assert daily.index(by_title["Календарь торгов Мосбиржи"]) < daily.index(by_title["Резервная копия баз"])

    from datetime import datetime, timedelta, timezone
    fresh_at = datetime.now(timezone.utc).isoformat()
    db.set_state(mh.DAILYTABLE_KEY, {"fetched_at": fresh_at, "days": {"2027-01-11": True}})
    monkeypatch.setattr(mh, "refresh_dailytable", lambda: {"2027-01-11": True})
    assert app._moex_dailytable_job() == {"task_status": "ok"}

    stale_at = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
    db.set_state(mh.DAILYTABLE_KEY, {"fetched_at": stale_at, "days": {"2027-01-11": True}})
    stale = app._moex_dailytable_job()
    assert stale["task_status"] == "error"
    assert "прошлый кэш" in stale["task_detail"]

    monkeypatch.setattr(mh, "refresh_dailytable", lambda: None)
    failed = app._moex_dailytable_job()
    assert failed["task_status"] == "error"
    assert "ручные списки" in failed["task_detail"]

    db.log_task("moex_dailytable_refresh", False, "Не удалось обновить календарь MOEX")
    view = app._task_failures_view()
    assert view[0]["task"] == "Календарь торгов Мосбиржи"


def test_real_2027_calendar_without_mocking_trading_days():
    assert calendar_utils.is_trading_day.__module__ == "calendar_utils"
    # (торговый, расчётный, день покупок) по ручным спискам, без кэша dailytable.
    expected = {
        date(2026, 12, 31): (False, False, False),
        date(2027, 1, 1): (False, False, False),
        date(2027, 1, 2): (False, False, False),
        date(2027, 1, 3): (False, False, False),
        date(2027, 1, 4): (True, True, False),
        date(2027, 1, 7): (False, False, False),
        date(2027, 1, 8): (True, True, False),
        date(2027, 1, 11): (True, True, True),
        date(2027, 1, 26): (True, True, True),
        date(2027, 2, 23): (False, False, False),
    }
    for day, (trading, settlement, buy) in expected.items():
        assert calendar_utils.is_trading_day(day) is trading, day
        assert calendar_utils.is_settlement_day(day) is settlement, day
        assert calendar_utils.is_buy_day(day) is buy, day


def test_dailytable_closes_weekday_and_opens_working_saturday_in_2027():
    db.set_state(mh.DAILYTABLE_KEY, {
        "fetched_at": "2027-01-02T00:00:00+00:00",
        "days": {"2027-05-10": False, "2027-11-13": True},
    })
    mh._reset_dailytable_cache()

    closed = date(2027, 5, 10)  # понедельник, закрыт кэшем dailytable
    assert calendar_utils.is_trading_day(closed) is False
    assert calendar_utils.is_settlement_day(closed) is False
    assert calendar_utils.is_buy_day(closed) is False

    saturday = date(2027, 11, 13)  # рабочая суббота: расчёты есть, торговый день для сигналов — нет
    assert calendar_utils.is_settlement_day(saturday) is True
    assert calendar_utils.is_trading_day(saturday) is False
    assert calendar_utils.is_buy_day(saturday) is False

    assert calendar_utils.is_trading_day(date(2027, 5, 11)) is True


def test_december_iis_piggybank_ends_on_new_year():
    _iis()
    db.add_manual_iis_contribution("IIS1", "2026-06-01", 400_000.0)
    portfolio = [{
        "account_id": "BS1",
        "account_type": "broker",
        "secid": "SU26238RMFS",
        "sec_type": "bond",
        "val": 100_000.0,
    }]

    def value_fn(position):
        return position["val"]

    dec31 = iis_signals.december_iis_piggybank(
        portfolio, value_fn, today=date(2026, 12, 31), cash_rub=0.0, regime="bull",
    )
    assert dec31 is not None and dec31["active"] is True
    assert dec31["next_year"] == 2027
    assert iis_signals.december_iis_piggybank(
        portfolio, value_fn, today=date(2027, 1, 1), cash_rub=0.0, regime="bull",
    ) is None


def test_tax_december_panel_is_absent_in_january_even_with_saved_2026_report():
    db.set_state(tax_december.TAX_REPORT_KEY, {
        "2026": {"tax_to_pay_rub": 10_000.0, "period_end": "2026-12-30"},
    })
    db.set_state(tax_december.STATE_KEY, {
        "2026": {"done_wash": {"SBER": {"done": True, "loss_rub": 1_000.0}}, "losers": [{"name": "SBER"}]},
    })
    assert tax_december.panel(date(2027, 1, 4)) is None
    assert db.get_state(tax_december.TAX_REPORT_KEY)["2026"]["tax_to_pay_rub"] == 10_000.0
    assert db.get_state(tax_december.STATE_KEY)["2026"]["done_wash"]["SBER"]["done"] is True


def test_report_period_does_not_require_new_year_eve_on_real_calendar():
    assert calendar_utils.is_trading_day(date(2026, 12, 31)) is False
    assert calendar_utils.is_trading_day(date(2027, 1, 4)) is True
    _broker(report_date="2026-12-30", period_from="2026-12-01")
    db.record_report_import("BS1", "2026-12-30", "dec-full", period_from="2026-12-01")
    sent: list[str] = []
    assert report_period.remind(date(2027, 1, 4), lambda text: sent.append(text) or True) is False
    assert sent == []


def test_report_period_finds_december_gap_on_4_january():
    assert calendar_utils.is_trading_day.__module__ == "calendar_utils"
    _broker(report_date="2026-12-18", period_from="2026-12-01")
    db.record_report_import("BS1", "2026-12-18", "dec-gap", period_from="2026-12-01")
    sent: list[str] = []

    def send(text: str) -> bool:
        sent.append(text)
        return True

    assert report_period.remind(date(2026, 12, 31), send) is False
    assert sent == []
    assert report_period.remind(date(2027, 1, 4), send) is True
    assert sent == ["📄 Загрузите в агент отчёт ВТБ за период с 21.12.2026 по 03.01.2027."]
    assert "31.12.2026" not in sent[0]


def test_year_coverage_2027_is_partial_when_last_report_is_2026():
    _iis(report_date="2026-12-30", period_from="2026-01-01")
    db.record_report_import("IIS1", "2026-12-30", "iis-2026", period_from="2026-01-01")
    cov = iis_signals.year_coverage(2027, today=date(2027, 1, 4))
    assert cov["year"] == 2027
    assert cov["is_partial"] is True
    assert cov["total_rub"] == 0


def test_january_two_account_budget_reserves_prior_tax_and_new_iis_target():
    jan11 = date(2027, 1, 11)
    assert fees.fund_side_fee_pct(jan11) == 0.1
    _broker(report_date=jan11.isoformat(), period_from="2027-01-01")
    _iis(report_date="2026-12-30", period_from="2026-01-01")
    db.add_manual_iis_contribution("IIS1", "2026-06-01", 400_000.0)
    db.set_state("tax_report", {
        "2026": {"tax_to_pay_rub": 80_000.0},
        "2027": {"tax_to_pay_rub": 1.0},
    })
    assert tp._january_tax_due(jan11) == 80_000.0

    portfolio = [
        {"account_id": "BS1", "account_type": "broker", "secid": "SU26238RMFS", "sec_type": "bond", "val": 800_000.0},
        {"account_id": "IIS1", "account_type": "iis3", "secid": "RU000A1000A1", "sec_type": "bond", "val": 400_000.0},
    ]
    accounts = [
        {
            "account_id": "BS1", "account_type": "broker", "label": "БС",
            "cash_rub": 500_000.0, "short_value_rub": 0.0, "report_age_days": 0,
        },
        {
            "account_id": "IIS1", "account_type": "iis3", "label": "ИИС-3",
            "cash_rub": 0.0, "short_value_rub": 0.0, "report_age_days": 0,
        },
    ]
    budgets = tp.account_rebalance_budgets(
        portfolio, [800_000.0, 400_000.0], accounts, regime="bull", today=jan11,
    )
    assert budgets["lqdt_fee_pct"] == 0.1
    broker = budgets["accounts"]["BS1"]
    assert broker["tax_due_rub"] == pytest.approx(80_000.0)
    assert broker["tax_hold_rub"] == pytest.approx(80_000.0)
    assert broker["iis_reserved_rub"] == pytest.approx(400_000.0)
    assert broker["piggybank_need_rub"] == 0.0
    assert budgets["accounts"]["IIS1"].get("tax_due_rub", 0.0) == 0.0
