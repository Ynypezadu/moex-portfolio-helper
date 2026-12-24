"""Сторож: раз в час с сервера проверяет агента (cron) и пишет в Telegram только при поломке и при починке.
Отдельный процесс: он сработает, даже если сам агент завис или упал. Если упал весь сервер,
сообщит проверка в GitHub (.github/workflows/server-watch.yml)."""
from __future__ import annotations

import shutil
import time
from pathlib import Path

import httpx

import db
import health
from tg_notifier import send_telegram_text

DASHBOARD_URL = "http://127.0.0.1:8000/"
HEALTH_URL = "http://127.0.0.1:8000/internal/health"
SITE_CHECKS = 4          # перезапуск при обновлении занимает секунды: одна неудача ещё не поломка
SITE_CHECK_PAUSE = 30
DISK_ALERT_PCT = 85      # диск заполнен больше — тревога
DISK_OK_PCT = 80         # после тревоги «норма» только при заполнении ниже этого (между 80 и 85 — тревога держится)
DISK_PREFIX = "диск сервера заполнен"


def disk_problem(alerted: bool = False) -> str | None:
    """Текст про заполненный диск или None. Диск на сервере маленький (10 ГБ), копии базы копятся.
    alerted — о диске уже сообщали: тогда проблема снимается только ниже DISK_OK_PCT (гистерезис: у границы 85%
    иначе были бы ежедневные «🚨/✅», аудит 18.11)."""
    try:
        du = shutil.disk_usage(Path(__file__).parent)
    except OSError:
        return None
    pct = du.used / du.total * 100 if du.total else 0
    if pct <= DISK_ALERT_PCT and not (alerted and pct >= DISK_OK_PCT):
        return None
    free_gb = f"{du.free / 1024 ** 3:.1f}".replace(".", ",")
    return f"{DISK_PREFIX} на {pct:.0f}%, свободно {free_gb} ГБ"


def same_state(a: str | None, b: str | None) -> bool:
    """Тот же ли это сбой: у диска процент меняется каждый час, но сообщение нужно одно."""
    if a and b and a.startswith(DISK_PREFIX) and b.startswith(DISK_PREFIX):
        return True
    return a == b


def problem() -> str | None:
    """Что сейчас не так; None — всё в порядке. Ответ 401 — сайт работает и просит пароль.
    О чём сторож сообщил в прошлый раз (agent_state['watchdog_alert']), нужно для гистерезиса диска."""
    for attempt in range(SITE_CHECKS):
        try:
            if httpx.get(DASHBOARD_URL, timeout=20).status_code < 500:
                break
            raise httpx.HTTPError("ошибка сервера")
        except httpx.HTTPError:
            if attempt == SITE_CHECKS - 1:
                return "сайт не отвечает"
            time.sleep(SITE_CHECK_PAUSE)
    for attempt in range(SITE_CHECKS):
        try:
            h_resp = httpx.get(HEALTH_URL, timeout=20)
            if h_resp.status_code != 200:
                raise httpx.HTTPError(f"health {h_resp.status_code}")
            if hasattr(h_resp, "json"):
                payload = h_resp.json()
                if not (isinstance(payload, dict) and payload.get("ok") is True):
                    raise httpx.HTTPError("health not ok")
            break
        except (httpx.HTTPError, ValueError):
            if attempt == SITE_CHECKS - 1:
                return "сайт отвечает, но главная страница падает"
            time.sleep(SITE_CHECK_PAUSE)
    quotes = db.get_state("price_sync") or {}
    text = health.status(db.get_state("last_run"), quotes.get("quotes_at"), price_sync=quotes, task_runs=db.get_state("task_runs"))["text"]
    if text:
        return text
    last_alert = db.get_state("watchdog_alert")
    return disk_problem(alerted=bool(last_alert and str(last_alert).startswith(DISK_PREFIX)))


def main() -> None:
    import data_guard
    data_guard.check_market_halt(send_telegram_text)  # биржа отвечает, но не торгует: одно сообщение за день
    data_guard.notify(send_telegram_text)  # молчащий источник данных: своё сообщение, свой повтор и «снова работает»
    now_problem = problem()
    last_alert = db.get_state("watchdog_alert")
    if now_problem and not same_state(now_problem, last_alert):
        if send_telegram_text(f"🚨 Агент: {now_problem}. Загляните на сайт или напишите разработчику."):
            db.set_state("watchdog_alert", now_problem)
    elif not now_problem and last_alert:
        if send_telegram_text("✅ Агент снова работает."):
            db.set_state("watchdog_alert", None)


if __name__ == "__main__":
    main()
