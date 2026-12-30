"""Тесты расписания агента в диалоге «План» (agent_schedule.py и HTML-рендер)."""
from __future__ import annotations

import re
from types import SimpleNamespace

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.combining import OrTrigger
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
import pytest

import agent_schedule
import app as app_mod
import db


@pytest.fixture(autouse=True)
def _tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "sched.db")
    db.init_db()
    yield


def _section_map(schedule: dict) -> dict[str, dict]:
    return {s["key"]: s for s in schedule["sections"]}


def _all_text(schedule: dict) -> str:
    parts = [schedule["timezone_short"], schedule["timezone_note"]]
    for sec in schedule["sections"]:
        parts.append(sec["title"])
        for it in sec["rows"]:
            parts.extend([it["when"], it["sub"], it["title"], it["detail"]])
    return "\n".join(parts)


def test_all_app_scheduler_jobs_are_known_and_covered():
    app_job_ids = {job.id for job in app_mod.scheduler.get_jobs()}
    assert app_job_ids
    unknown = app_job_ids - agent_schedule.KNOWN_JOB_IDS
    assert not unknown, f"В app.scheduler есть задачи без описания в agent_schedule: {sorted(unknown)}"

    sched = agent_schedule.build_schedule(
        app_mod.scheduler,
        has_iis3=True,
        bond_picker_enabled=True,
        bond_swap_enabled=True,
        cloud_backup_enabled=True,
        llm_balances_enabled=True,
        routerai_enabled=True,
        bybit_enabled=True,
        llm_alert_enabled=True,
    )
    assert sched["active_job_count"] == len(app_job_ids)


def test_real_ekb_hours_and_timezone_conversion():
    sched = BackgroundScheduler()
    sched.add_job(
        lambda: None,
        trigger=CronTrigger(day_of_week="mon-fri", hour="10,15", minute="30", timezone="Europe/Moscow"),
        id="daily_agent_run",
    )
    sched.add_job(
        lambda: None,
        trigger=CronTrigger(day_of_week="mon-fri", hour="23", minute="15", timezone="Europe/Moscow"),
        id="custom_late_msk_job",
    )
    sched.add_job(lambda: None, trigger=IntervalTrigger(minutes=10), id="dashboard_market")
    sched.add_job(
        lambda: None,
        trigger=CronTrigger(minute="*/10", timezone="Asia/Yekaterinburg"),
        id="disclosure_feed",
    )

    res = agent_schedule.build_schedule(sched, has_iis3=False, bond_picker_enabled=False, bond_swap_enabled=False)
    sections = _section_map(res)

    assert "Екатеринбург" in res["timezone_note"]
    assert "ЕКБ" in res["timezone_short"]

    # Интервалы прямо «Каждые 10 минут»
    intervals = sections["intervals"]["rows"]
    assert [it["when"] for it in intervals] == ["Каждые 10 минут", "Каждые 10 минут"]

    # 10:30, 15:30 МСК -> 12:30, 17:30 ЕКБ; 23:15 МСК (пн-пт) -> 01:15 ЕКБ (вт-сб)
    daily = sections["daily"]["rows"]
    assert daily[0]["when"] == "01:15"
    assert daily[0]["sub"] == "вт–сб"
    assert daily[1]["when"] == "12:30, 17:30"
    assert daily[1]["sub"] == "пн–пт"


def test_daily_cycle_chronological_order_and_real_events_not_confused_with_checks():
    res = agent_schedule.build_schedule(
        app_mod.scheduler,
        has_iis3=True,
        bond_picker_enabled=True,
        bond_swap_enabled=True,
    )
    sections = _section_map(res)

    # Хронология цикла дня по возрастанию первого часа ЕКБ
    daily_times = [it["when"].split(",")[0].strip() for it in sections["daily"]["rows"]]
    assert daily_times == sorted(daily_times)

    # Еженедельные и сезонные задачи не попадают в «Цикл дня», но показывают реальное время проверки
    daily_titles = {it["title"] for it in sections["daily"]["rows"]}
    assert "Обзор портфеля и рисков недели" not in daily_titles
    assert "Календарь ИИС-3" not in daily_titles
    assert "Налоги брокерского счёта" not in daily_titles

    weekly_text = " ".join(f"{it['when']} {it['sub']} {it['title']} {it['detail']}" for it in sections["weekly"]["rows"])
    assert "Понедельник" in weekly_text and "13:00" in weekly_text
    assert "Книги пользы" in weekly_text and "06:00" in weekly_text
    assert "Отчётность эмитентов" in weekly_text and "04:05" in weekly_text

    monthly_text = " ".join(f"{it['when']} {it['sub']} {it['title']} {it['detail']}" for it in sections["monthly"]["rows"])
    assert "11 и 26 числа" in monthly_text and "17:40" in monthly_text
    assert "отчёте ВТБ за период" in monthly_text and "раз в месяц" in monthly_text
    assert "1-е число" in monthly_text and "03:50" in monthly_text
    assert "2-е число" in monthly_text and "02:30" in monthly_text

    yearly_text = " ".join(f"{it['when']} {it['sub']} {it['title']} {it['detail']}" for it in sections["yearly"]["rows"])
    assert "Календарь ИИС-3" in yearly_text and "12:15" in yearly_text
    assert "Январь" in yearly_text and "15 марта" in yearly_text and "декабрь" in yearly_text.lower()
    assert "Налоги брокерского счёта" in yearly_text and "12:10" in yearly_text


def test_disabled_integrations_hidden_and_iis3_conditional():
    res_off = agent_schedule.build_schedule(
        app_mod.scheduler,
        has_iis3=False,
        bond_picker_enabled=False,
        bond_swap_enabled=False,
        cloud_backup_enabled=False,
        llm_balances_enabled=False,
        routerai_enabled=False,
        bybit_enabled=False,
        llm_alert_enabled=False,
    )
    txt_off = _all_text(res_off)
    assert "ИИС-3" not in txt_off
    assert "Подбор" not in txt_off
    assert "11 и 26" not in txt_off
    assert "Bybit" not in txt_off
    assert "RouterAI" not in txt_off
    assert "облак" not in txt_off.lower()
    assert "Проверка цен портфеля" in txt_off  # независимый обход портфеля

    # При включении только ИИС-3 появляется календарь ИИС-3, но подбор всё ещё скрыт
    res_iis = agent_schedule.build_schedule(
        app_mod.scheduler,
        has_iis3=True,
        bond_picker_enabled=False,
        bond_swap_enabled=False,
        cloud_backup_enabled=False,
        llm_balances_enabled=False,
        routerai_enabled=False,
        bybit_enabled=False,
        llm_alert_enabled=False,
    )
    txt_iis = _all_text(res_iis)
    assert "Календарь ИИС-3" in txt_iis
    assert "11 и 26" not in txt_iis


def test_optional_scheduler_jobs_shown_when_registered_and_enabled():
    sched = BackgroundScheduler()
    sched.add_job(
        lambda: None,
        trigger=CronTrigger(hour="9", minute="0", timezone="Asia/Yekaterinburg"),
        id="llm_monthly_spend_alert",
    )
    sched.add_job(
        lambda: None,
        trigger=CronTrigger(hour="7", minute="10", timezone="Asia/Yekaterinburg"),
        id="llm_balances_refresh",
    )
    sched.add_job(
        lambda: None,
        trigger=CronTrigger(hour="9-23", minute="0", timezone="Asia/Yekaterinburg"),
        id="routerai_mcp_reminder",
    )
    sched.add_job(
        lambda: None,
        trigger=CronTrigger(hour="7,19", minute="20", timezone="Asia/Yekaterinburg"),
        id="bybit_balance_refresh",
    )

    res = agent_schedule.build_schedule(
        sched,
        llm_balances_enabled=True,
        routerai_enabled=True,
        bybit_enabled=True,
        llm_alert_enabled=True,
    )
    sections = _section_map(res)
    daily_txt = " ".join(f"{it['when']} {it['title']}" for it in sections["daily"]["rows"])
    cond_txt = " ".join(f"{it['when']} {it['sub']} {it['title']}" for it in sections["conditional"]["rows"])

    assert "07:10" in daily_txt and "Остатки на счетах нейросетей" in daily_txt
    assert "07:20, 19:20" in daily_txt and "Оценка активов Bybit" in daily_txt
    assert "09:00" in cond_txt and "Лимит расходов на нейросети" in cond_txt
    assert "09:00–23:00" in cond_txt and "Продление ключа RouterAI" in cond_txt
    # Не путаем условные проверки с циклом дня
    assert "Продление ключа RouterAI" not in daily_txt
    assert "Лимит расходов на нейросети" not in daily_txt


@pytest.mark.parametrize(
    "trigger",
    [
        CronTrigger(day_of_week="mon-fri", hour="10-18", minute="0,30", timezone="Europe/Moscow"),
        CronTrigger(day_of_week="mon-fri", hour="12-20", minute="*/30", timezone="Asia/Yekaterinburg"),
        OrTrigger([
            CronTrigger(day_of_week="mon-fri", hour="10-17", minute="0,30", timezone="Europe/Moscow"),
            CronTrigger(day_of_week="mon-fri", hour="18", minute="0,30", timezone="Europe/Moscow"),
        ]),
        IntervalTrigger(minutes=30),
    ],
)
def test_upcoming_portfolio_price_watch_supported(trigger):
    sched = BackgroundScheduler()
    sched.add_job(lambda: None, trigger=trigger, id="portfolio_price_watch")

    res = agent_schedule.build_schedule(sched)
    intervals = _section_map(res)["intervals"]["rows"]
    assert len(intervals) == 1
    item = intervals[0]
    assert item["when"] == "Каждые 30 минут"
    assert "пн–пт" in item["sub"]
    assert "12:00–20:30" in item["sub"]
    assert item["title"] == "Проверка цен портфеля"
    assert "без пересчёта подбора" in item["detail"]


def test_unknown_jobs_not_lost_and_no_raw_identifiers_leaked():
    sched = BackgroundScheduler()
    sched.add_job(lambda: None, trigger=IntervalTrigger(minutes=15), id="mystery_fast_poll")
    sched.add_job(
        lambda: None,
        trigger=CronTrigger(day_of_week="wed", hour="8", minute="40", timezone="Asia/Yekaterinburg"),
        id="mystery_weekly_sync",
        name="Синхронизация справочника",
    )
    sched.add_job(
        lambda: None,
        trigger=CronTrigger(day="15", hour="11", minute="0", timezone="Asia/Yekaterinburg"),
        id="mystery_monthly_job",
    )
    sched.add_job(
        lambda: None,
        trigger=CronTrigger(month="6", day="1", hour="10", minute="0", timezone="Asia/Yekaterinburg"),
        id="mystery_june_job",
    )
    sched.add_job(
        lambda: None,
        trigger=CronTrigger(hour="14", minute="25", timezone="Asia/Yekaterinburg"),
        id="mystery_daily_job",
    )

    res = agent_schedule.build_schedule(sched)
    assert res["active_job_count"] == 5
    sections = _section_map(res)

    assert any(it["when"] == "Каждые 15 минут" for it in sections["intervals"]["rows"])
    assert any(it["when"] == "14:25" for it in sections["daily"]["rows"])
    assert any(
        it["when"] == "Среда" and it["sub"] == "08:40" and it["title"] == "Синхронизация справочника"
        for it in sections["weekly"]["rows"]
    )
    assert any(it["when"] == "15-е число" and it["sub"] == "11:00" for it in sections["monthly"]["rows"])
    assert any(it["when"] == "Июнь" and "10:00" in it["sub"] for it in sections["yearly"]["rows"])

    txt = _all_text(res)
    for raw_id in ("mystery_fast_poll", "mystery_weekly_sync", "mystery_monthly_job", "mystery_june_job", "mystery_daily_job"):
        assert raw_id not in txt


def test_plan_dialog_renders_collapsible_schedule_without_raw_ids():
    from fastapi.testclient import TestClient
    from test_app import auth_headers

    html = TestClient(app_mod.app).get("/", headers=auth_headers()).text
    m = re.search(r'<dialog id="plan-dialog".*?</dialog>', html, re.S)
    assert m is not None, "Диалог «План» не найден на странице"
    plan_html = m.group(0)

    # Блок свёрнут по умолчанию и подписан по-человечески
    assert '<details class="plan-schedule">' in plan_html
    assert "Расписание агента" in plan_html
    assert "Екатеринбург" in plan_html
    assert "Каждые 10 минут" in plan_html
    assert "Цикл дня" in plan_html
    assert "Каждую неделю" in plan_html
    assert "Каждый месяц" in plan_html
    assert "По годам и сезонам" in plan_html
    assert "По ситуации" in plan_html
    assert "При запуске и после ВТБ" in plan_html

    # Никаких технических идентификаторов задач внутри UI-блока
    for jid in agent_schedule.KNOWN_JOB_IDS:
        assert jid not in plan_html, f"В UI просочился технический идентификатор {jid}"


def test_unusual_trigger_does_not_crash():
    fake_sched = SimpleNamespace(
        get_jobs=lambda: [SimpleNamespace(id="weird_unknown_job", name="weird_unknown_job", trigger=object(), next_run_time=None)]
    )
    res = agent_schedule.build_schedule(fake_sched)
    assert res["active_job_count"] == 1
    cond = _section_map(res)["conditional"]["rows"]
    assert any(it["title"] == "Дополнительная задача агента" and it["when"] == "По расписанию" for it in cond)
    assert "weird_unknown_job" not in _all_text(res)
