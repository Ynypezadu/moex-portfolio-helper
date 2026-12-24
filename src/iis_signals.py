"""Учёт годового лимита пополнений ИИС-3 (400 000 ₽/год), неполного покрытия отчётов и 4 стратегических сигнала (Этап 3)."""
from __future__ import annotations

import math
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import calendar_utils as cu
import db

IIS_ANNUAL_LIMIT_RUB = 400_000.0
IIS_DEDUCTION_RATE = 0.13
JAN_SIGNAL_MIN_RUB = 10_000.0
LOCK_SIGNAL_DAYS = 30
STATE_KEY = "iis_signals:sent"


def _parse_date(val: Any) -> date | None:
    s = str(val or "").strip()[:10]
    if not s:
        return None
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def _money(val: float) -> str:
    return f"{round(float(val or 0.0)):,}".replace(",", "\u00a0").replace("-", "−")


def _no_trading_gap(d1: date, d2: date) -> bool:
    """True, если между d1 и d2 (не включая границы) нет торговых дней и разрыв ≤ 14 календарных дней."""
    if d2 <= d1 + timedelta(days=1):
        return True
    if (d2 - d1).days > 14:
        return False
    cur = d1 + timedelta(days=1)
    while cur < d2:
        if cu.is_trading_day(cur):
            return False
        cur += timedelta(days=1)
    return True


def _account_covered_for_year(
    acc: dict[str, Any],
    imports: list[dict[str, Any]],
    year: int,
    today: date,
) -> bool:
    """True, если загруженные отчёты по счёту покрывают все торговые дни с 01.01 (или даты открытия)."""
    y_start = date(year, 1, 1)
    y_end = date(year, 12, 31)
    opened_d = _parse_date(acc.get("opened_at"))
    if opened_d and opened_d > y_end:
        return True
    need_start = max(y_start, opened_d) if opened_d else y_start
    if need_start > today and year >= today.year:
        return True

    intervals: list[tuple[date, date]] = []
    acc_id = acc.get("account_id")
    for imp in imports:
        if imp.get("account_id") != acc_id:
            continue
        pf = _parse_date(imp.get("period_from"))
        rd = _parse_date(imp.get("report_date"))
        if pf and rd and pf <= rd:
            s_clamped = max(pf, y_start)
            e_clamped = min(rd, y_end)
            if s_clamped <= e_clamped:
                intervals.append((s_clamped, e_clamped))

    pf_acc = _parse_date(acc.get("period_from"))
    rd_acc = _parse_date(acc.get("report_date"))
    if pf_acc and rd_acc and pf_acc <= rd_acc:
        s_clamped = max(pf_acc, y_start)
        e_clamped = min(rd_acc, y_end)
        if s_clamped <= e_clamped:
            intervals.append((s_clamped, e_clamped))

    if not intervals:
        return False

    intervals.sort(key=lambda pair: (pair[0], pair[1]))
    merged: list[list[date]] = [[intervals[0][0], intervals[0][1]]]
    for pf, rd in intervals[1:]:
        if _no_trading_gap(merged[-1][1], pf):
            if rd > merged[-1][1]:
                merged[-1][1] = rd
        else:
            merged.append([pf, rd])

    starts_ok = merged[0][0] <= need_start or _no_trading_gap(need_start - timedelta(days=1), merged[0][0])
    if not starts_ok:
        return False
    if year < today.year:
        return len(merged) == 1 and (merged[0][1] >= y_end or _no_trading_gap(merged[0][1], y_end + timedelta(days=1)))

    min_recent = max(need_start, min(today, y_end) - timedelta(days=14))
    return len(merged) == 1 and merged[0][1] >= min_recent


def year_coverage(
    year: int,
    today: date | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Сводка пополнений ИИС-3 за календарный год относительно общего лимита 400 000 ₽."""
    today = today or cu.today_msk()
    iis_accounts = db.get_accounts(account_type="iis3", db_path=db_path)
    contribs = db.get_iis_contributions(year=year, db_path=db_path)
    imports = db.get_report_imports(db_path=db_path) if iis_accounts else []

    total_rub = round(sum(float(c.get("amount_rub") or 0.0) for c in contribs), 2)
    has_manual = any(c.get("source") == "manual" for c in contribs)
    all_covered = bool(iis_accounts) and all(
        _account_covered_for_year(acc, imports, year, today) for acc in iis_accounts
    )
    limit_reached = total_rub >= IIS_ANNUAL_LIMIT_RUB - 0.5
    # Одна ручная строка пополнения не закрывает дыры в покрытии года отчётами (аудит 11.12 F6).
    is_partial = (not all_covered) and (not limit_reached)
    remaining_rub = max(0.0, round(IIS_ANNUAL_LIMIT_RUB - total_rub, 2))
    pct = min(100.0, round(total_rub / IIS_ANNUAL_LIMIT_RUB * 100.0, 1)) if IIS_ANNUAL_LIMIT_RUB > 0 else 0.0
    est_deduction_rub = float(round(min(total_rub, IIS_ANNUAL_LIMIT_RUB) * IIS_DEDUCTION_RATE))

    if limit_reached:
        label = f"{_money(total_rub)} / {_money(IIS_ANNUAL_LIMIT_RUB)} ₽ (лимит выбран)"
        hint = (
            f"Годовой лимит вычета на взносы ({_money(IIS_ANNUAL_LIMIT_RUB)} ₽) выбран "
            f"по всем открытым ИИС-3 — потенциальный возврат НДФЛ до {_money(est_deduction_rub)} ₽."
        )
    elif is_partial:
        label = f"пополнено от {_money(total_rub)} ₽"
        hint = (
            f"Загруженные отчёты не покрывают весь {year} год с 01.01 — реальная сумма может быть больше. "
            "Загрузите отчёт с начала года или внесите пополнения вручную."
        )
    else:
        label = f"{_money(total_rub)} / {_money(IIS_ANNUAL_LIMIT_RUB)} ₽"
        hint = (
            f"До годового лимита вычета ({_money(IIS_ANNUAL_LIMIT_RUB)} ₽) осталось {_money(remaining_rub)} ₽ "
            f"(уже даёт вычет ~{_money(est_deduction_rub)} ₽ при ставке 13%)."
        )

    return {
        "year": year,
        "total_rub": total_rub,
        "limit_rub": IIS_ANNUAL_LIMIT_RUB,
        "remaining_rub": remaining_rub,
        "pct": pct,
        "limit_reached": limit_reached,
        "is_partial": is_partial,
        "all_covered": all_covered,
        "has_manual": has_manual,
        "est_deduction_rub": est_deduction_rub,
        "label": label,
        "hint": hint,
    }


def site_summary(today: date | None = None, db_path: Path | str | None = None) -> dict[str, Any] | None:
    """Данные для тонкого прогресс-бара и диалога пополнений ИИС-3 на главной странице. None, если ИИС-3 нет."""
    if not db.has_iis3(db_path):
        return None
    today = today or cu.today_msk()
    cov = year_coverage(today.year, today=today, db_path=db_path)
    iis_accounts = db.get_accounts(account_type="iis3", db_path=db_path)
    contribs = db.get_iis_contributions(year=today.year, db_path=db_path)
    return {
        **cov,
        "today_iso": today.isoformat(),
        "accounts": [
            {
                "account_id": a["account_id"],
                "label": a.get("label") or "ИИС-3",
                "opened_at": a.get("opened_at"),
                "lock_until": a.get("lock_until"),
            }
            for a in iis_accounts
        ],
        "contributions": contribs,
    }


def plan_items(
    today: date | None = None,
    months: int = 2,
    db_path: Path | str | None = None,
) -> list[tuple[date, str, str]]:
    """Пункты календаря ИИС-3 для окна «План». При отсутствии ИИС-3 возвращает []."""
    if not db.has_iis3(db_path):
        return []
    today = today or cu.today_msk()
    past_start = today - timedelta(days=7)
    end = today + timedelta(days=months * 31)
    out: list[tuple[date, str, str]] = []

    years = sorted({past_start.year, end.year})
    for yr in years:
        march_day = date(yr, 3, 15)
        if past_start <= march_day <= end:
            prev_cov = year_coverage(yr - 1, today=today, db_path=db_path)
            if prev_cov["total_rub"] > 0:
                out.append((
                    march_day,
                    f"подать на упрощённый вычет ФНС за {yr - 1} г. (≈{_money(prev_cov['est_deduction_rub'])} ₽)",
                    "ИИС-3",
                ))

        dec_day = date(yr, 12, 1)
        if past_start <= dec_day <= end:
            cur_cov = year_coverage(yr, today=today, db_path=db_path)
            if cur_cov["remaining_rub"] > 0:
                out.append((
                    dec_day,
                    f"окно пополнения ИИС-3 (осталось до лимита ≈{_money(cur_cov['remaining_rub'])} ₽)",
                    "ИИС-3",
                ))

    lock_end = today + timedelta(days=max(months * 31, LOCK_SIGNAL_DAYS))
    for acc in db.get_accounts(account_type="iis3", db_path=db_path):
        lock_d = _parse_date(acc.get("lock_until"))
        if lock_d and past_start <= lock_d <= lock_end:
            lbl = acc.get("label") or acc.get("account_id")
            out.append((
                lock_d,
                f"истекает минимальный срок ИИС-3 ({lbl}) — проверить налоговые правила закрытия",
                "ИИС-3",
            ))

    return out


def build_signals(
    today: date | None = None,
    db_path: Path | str | None = None,
) -> list[dict[str, str]]:
    """Формирует актуальные на `today` календарные сигналы ИИС-3 (не чаще 1 раза по каждому ключу)."""
    if not db.has_iis3(db_path):
        return []
    today = today or cu.today_msk()
    y = today.year
    signals: list[dict[str, str]] = []

    brokers = db.get_accounts(account_type="broker", db_path=db_path)
    if today.month == 1 and cu.is_trading_day(today) and len(brokers) == 1:
        cov = year_coverage(y, today=today, db_path=db_path)
        if not cov["limit_reached"] and cov["remaining_rub"] >= JAN_SIGNAL_MIN_RUB:
            ready = _reports_ready(today, cov, db_path)
            action = ("Обновите отчёты БС и ИИС с начала года перед расчётом перевода."
                      if not ready else
                      f"Проверьте план перевода с БС на панели ИИС. До цели осталось {_money(cov['remaining_rub'])} ₽.")
            key = f"jan_plan:{y}" if ready else f"jan_transfer:{y}"
            signals.append({"key": key, "text": f"ИИС-3 · январь {y}. {action}"})

    # 1. ~15 марта: упрощённый вычет ФНС за прошлый год
    if date(y, 3, 15) <= today <= date(y, 3, 31):
        prev_cov = year_coverage(y - 1, today=today, db_path=db_path)
        if prev_cov["total_rub"] > 0:
            ded = prev_cov["est_deduction_rub"]
            part_note = (
                f" По отчётам видно от {_money(prev_cov['total_rub'])} ₽ (неполный период года)."
                if prev_cov["is_partial"] else ""
            )
            signals.append({
                "key": f"march_deduction:{y}",
                "text": (
                    f"🏛 ИИС-3: пора проверить упрощённый вычет ФНС за {y - 1} год.\n"
                    f"Пополнения за {y - 1} г.: {_money(prev_cov['total_rub'])} ₽ — "
                    f"ориентир возврата ~{_money(ded)} ₽ (13%).{part_note}"
                ),
            })

    # 2. Начало декабря: окно пополнения до 400 000 ₽
    if date(y, 12, 1) <= today <= date(y, 12, 20):
        cur_cov = year_coverage(y, today=today, db_path=db_path)
        if not cur_cov["limit_reached"]:
            rem = cur_cov["remaining_rub"]
            spring_ded = round(rem * IIS_DEDUCTION_RATE)
            part_note = " (данные за год неполные — уточните фактические взносы)" if cur_cov["is_partial"] else ""
            signals.append({
                "key": f"dec_window:{y}",
                "text": (
                    f"📅 ИИС-3: окно пополнения за {y} год до 31 декабря.\n"
                    f"Учтено по счетам: {_money(cur_cov['total_rub'])} ₽{part_note}; "
                    f"до лимита {_money(IIS_ANNUAL_LIMIT_RUB)} ₽ осталось ≈{_money(rem)} ₽ "
                    f"(потенциальный возврат до {_money(spring_ded)} ₽ при ставке 13%)."
                ),
            })

    # 3. За 30 дней до lock_until: закрытие, 0% НДФЛ внутри ИИС и два правила ст. 219.2 НК РФ
    for acc in db.get_accounts(account_type="iis3", db_path=db_path):
        lock_d = _parse_date(acc.get("lock_until"))
        if not lock_d:
            continue
        days_left = (lock_d - today).days
        if 0 <= days_left <= LOCK_SIGNAL_DAYS:
            lbl = acc.get("label") or acc.get("account_id")
            jan_tip = (
                f" Поскольку дата приходится на конец {lock_d.year} г., выгоднее перенести закрытие на январь {lock_d.year + 1} г., "
                f"чтобы сохранить вычет на взносы за {lock_d.year} г."
                if lock_d.month >= 11 else ""
            )
            signals.append({
                "key": f"lock_expiry:{acc['account_id']}:{lock_d.isoformat()}",
                "text": (
                    f"⏳ ИИС-3 ({lbl}): до минимального срока {lock_d.strftime('%d.%m.%Y')} осталось {days_left} дн.\n"
                    "Что важно перед закрытием:\n"
                    "1. Продавайте бумаги ВНУТРИ ИИС до подачи заявления на закрытие, чтобы сработал 0% НДФЛ на доход.\n"
                    f"2. Пп. 1 п. 2 ст. 219.2 НК РФ: в календарный год закрытия вычет на взносы не предоставляется.{jan_tip}\n"
                    "3. Пп. 2 п. 2 ст. 219.2 НК РФ: штатное закрытие одного ИИС-3 отключает вычеты на взносы "
                    "по другим ИИС-3, открытым до этого закрытия (0% НДФЛ на доход на них сохраняется)."
                ),
            })

    return signals


def run(
    today: date | None = None,
    *,
    dry: bool = False,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Проверяет и идемпотентно отправляет 4 редких календарных сигнала ИИС-3 в Telegram."""
    today = today or cu.today_msk()
    if not db.has_iis3(db_path):
        return {"status": "no_iis3", "task_status": "skip", "sent": [], "pending": []}

    all_signals = build_signals(today=today, db_path=db_path)
    sent_state = dict(db.get_state(STATE_KEY, db_path=db_path) or {})
    # Если январский план на этот год уже доставлен, устаревший позже отчёт не шлёт повторное jan_transfer.
    jan_plan_sent = f"jan_plan:{today.year}" in sent_state
    pending = [
        s for s in all_signals
        if s["key"] not in sent_state
        and not (jan_plan_sent and s["key"] == f"jan_transfer:{today.year}")
    ]
    if dry:
        return {"status": "dry", "task_status": "skip", "sent": [], "pending": [s["key"] for s in pending], "signals": pending}

    from tg_notifier import send_telegram_text

    sent_keys: list[str] = []
    for sig in pending:
        try:
            delivered = send_telegram_text(sig["text"])
        except Exception as exc:  # noqa: BLE001
            print(db.scrub_secrets(f"[iis_signals] сигнал не доставлен: {exc}"))
            continue
        if delivered:
            key = sig["key"]
            stamp = today.isoformat()
            db.update_state(STATE_KEY, lambda cur, k=key, st=stamp: ({**(cur or {}), k: st}, True), db_path=db_path)
            sent_keys.append(key)
    print(f"[iis_signals] {today}: отправлено {sent_keys or 'ничего'}")
    remaining = [s["key"] for s in pending if s["key"] not in sent_keys]
    status = "partial" if sent_keys else "retry"
    return {
        "status": status if remaining else "ok",
        "task_status": status if remaining else "ok" if sent_keys else "skip",
        "task_detail": f"Telegram: не доставлено сигналов ИИС-3: {len(remaining)}" if remaining else "",
        "sent": sent_keys,
        "pending": remaining,
    }


def _known_december_tax(year: int, db_path: Path | str | None = None) -> float:
    raw = db.get_state("tax_report", db_path=db_path)
    report = raw.get(str(year)) if isinstance(raw, dict) else None
    if not isinstance(report, dict) or "tax_to_pay_rub" not in report:
        return 0.0
    import target_portfolio as tp
    amount = tp._f(report.get("tax_to_pay_rub"))
    if amount is None:
        return 0.0
    return max(0.0, amount)


def december_iis_piggybank(
    portfolio: list[dict[str, Any]],
    value_fn: Any,
    *,
    today: date | None = None,
    cash_rub: float = 0.0,
    regime: str | None = None,
    reversal_watch: bool | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any] | None:
    """Декабрьская копилка на БС под январское пополнение ИИС-3 нового года.
    Активна только в декабре при наличии ИИС-3 и уже выбранном годовом лимите вычета (400 000 ₽).
    Использует единый расчёт неснижаемого рыночного резерва LQDT из target_portfolio."""
    today = today or cu.today_msk()
    if today.month != 12 or not db.has_iis3(db_path):
        return None
    cov = year_coverage(today.year, today=today, db_path=db_path)
    if not cov.get("limit_reached"):
        return None

    import target_portfolio as tp

    reg = regime if regime is not None else tp._current_regime()
    rev = (
        (tp._current_reversal_watch() if reg == "bear" else False)
        if reversal_watch is None
        else (reg == "bear" and bool(reversal_watch))
    )
    free_cash = max(0.0, float(cash_rub or 0.0))
    state = tp.broker_piggybank_readiness(
        portfolio, value_fn, cash_rub=free_cash, regime=reg, reversal_watch=rev,
    )
    target_rub = IIS_ANNUAL_LIMIT_RUB
    tax_due = _known_december_tax(today.year, db_path)
    ready_rub = round(max(0.0, state["ready_rub"] - tax_due), 2) if tax_due else state["ready_rub"]
    return {
        "active": True,
        "next_year": today.year + 1,
        "target_rub": round(target_rub, 2),
        "tax_to_pay_rub": round(tax_due, 2),
        "lqdt_bs_rub": state["lqdt_bs_rub"],
        "lqdt_reserve_rub": state["lqdt_reserve_rub"],
        "lqdt_free_rub": state["lqdt_free_rub"],
        "cash_bs_rub": round(free_cash, 2),
        "cash_after_reserve_rub": state["cash_after_reserve_rub"],
        "ready_rub": ready_rub,
        "remaining_rub": round(max(0.0, target_rub - ready_rub), 2),
    }


def _cand_pnl(p: dict[str, Any], snapshot_pnl: dict[str, float] | None) -> float | None:
    if not snapshot_pnl:
        return None
    acc = (p.get("account_id") or "").strip()
    for code_key in ("isin", "secid"):
        code = str(p.get(code_key) or "").strip().upper()
        if not code:
            continue
        for prefix in (acc, ""):
            key = f"{prefix}|{code}"
            if key in snapshot_pnl:
                return float(snapshot_pnl[key])
    return None


def _cand_ldv_protected(p: dict[str, Any], ldv_marks: dict[str, dict[str, Any]] | None) -> bool:
    if not ldv_marks:
        return False
    for code_key in ("isin", "secid"):
        code = str(p.get(code_key) or "").strip().upper()
        info = ldv_marks.get(code) if code else None
        if isinstance(info, dict):
            if info.get("protected") or str(info.get("status") or "") in ("soon", "active", "near", "achieved"):
                return True
    return False


def funding_need(today: date | None = None, db_path: Path | str | None = None) -> float:
    """Продолжаем ежегодное пополнение с БС у владельца, уже вносившего деньги."""
    today = today or cu.today_msk()
    if not db.has_iis3(db_path):
        return 0.0
    cov = year_coverage(today.year, today=today, db_path=db_path)
    if cov["limit_reached"] or (cov["is_partial"] and today.month != 1):
        return 0.0
    if not cov["total_rub"] and not db.get_iis_contributions(year=today.year - 1, db_path=db_path):
        return 0.0
    return cov["remaining_rub"]


def _reports_ready(today: date, cov: dict[str, Any], db_path=None) -> bool:
    if cov["is_partial"]:
        return False
    brokers = db.get_accounts(account_type="broker", db_path=db_path)
    rd = _parse_date(brokers[0].get("report_date")) if len(brokers) == 1 else None
    return bool(rd and rd.year == today.year and 0 <= (today - rd).days <= 14)


def _forecast(today: date, schedule: dict[str, list[dict]], tax_rate: float) -> float:
    """Только будущие поступления на БС до контрольной даты, никогда не в бюджет."""
    import fees
    cutoff = date(today.year, 12, 20)
    total = 0.0
    for flows in schedule.values():
        for row in flows:
            pay = _parse_date(row.get("pay_date"))
            if row.get("account_type") != "broker" or not pay or not today < pay <= cutoff:
                continue
            amort = float(row.get("amort_rub") or 0)
            total += float(row.get("coupon_rub") or 0) * (1 - tax_rate) + amort - fees.amort_discount_tax_rub(
                amort, row.get("entry_price_pct"), tax_rate,
            )
    return round(total, 2)


def transfer_hint(
    portfolio: list[dict[str, Any]],
    value_fn: Any,
    *,
    today: date | None = None,
    db_path: Path | str | None = None,
    cards: dict[str, dict[str, Any]] | None = None,
    ldv_marks: dict[str, dict[str, Any]] | None = None,
    snapshot_pnl: dict[str, float] | None = None,
    budget: dict[str, Any] | None = None,
    planned_rub: float = 0.0,
    blocked: set[str] | None = None,
    fund_sales: dict[str, float] | None = None,
    schedule: dict[str, list[dict]] | None = None,
    schedule_complete: bool = False,
) -> dict[str, Any] | None:
    """Только подтверждённые рубли и свободные паи сверх резерва. Перекладки оценивает bond_swap."""
    if not db.has_iis3(db_path):
        return None
    brokers = db.get_accounts(account_type="broker", db_path=db_path)
    if len(brokers) != 1:
        return None
    today = today or cu.today_msk()
    cov = year_coverage(today.year, today=today, db_path=db_path)
    rem_limit = float(cov.get("remaining_rub") or 0.0)
    if cov.get("limit_reached"):
        return None

    import fees
    import target_portfolio as tp

    if not _reports_ready(today, cov, db_path) or not budget or not budget.get("fresh"):
        return {"year": today.year, "is_partial": True, "sell_candidates": [],
                "net_rub": 0.0, "cash_rub": 0.0, "remaining_limit_rub": rem_limit}

    lot_state = db.get_state("iis_signals:lots", db_path=db_path) or {}
    lot_day = _parse_date(lot_state.get("day"))
    sizes = (lot_state.get("sizes") or {}) if lot_day and 0 <= (today - lot_day).days <= 14 else {}

    # Единая модель двух непересекающихся карманов из account_rebalance_budgets:
    # 1) уже зарезервированное под ИИС (iis_cash_avail_rub + iis_lqdt_excess_gross_rub);
    # 2) остаток бюджета БС после planned_rub (с учётом forced_sell_net_rub и фактических fund_sales).
    iis_cash = max(0.0, float(budget.get("iis_cash_avail_rub") or 0.0))
    iis_lqdt_gross = max(0.0, float(budget.get("iis_lqdt_excess_gross_rub") or 0.0))
    iis_lqdt_pool = max(iis_lqdt_gross, float(budget.get("iis_lqdt_pool_gross_rub") or 0.0))

    passed_bs_cash = max(0.0, float(budget.get("cash_avail_rub") or 0.0))
    orig_bs_cash = max(0.0, float(budget.get("bs_cash_avail_rub") or 0.0)) if "bs_cash_avail_rub" in budget else passed_bs_cash
    bs_cash_for_buys = max(orig_bs_cash, passed_bs_cash)
    bs_cash_confirmed = passed_bs_cash

    if iis_cash > 0:
        rep_cash = tp._f(brokers[0].get("cash_rub_only"))
        if rep_cash is None:
            rep_cash = tp._f(brokers[0].get("cash_rub"))
        if rep_cash is not None:
            tax_cash = max(0.0, float(budget.get("tax_hold_cash_rub") or 0.0))
            res_cash = max(0.0, float(budget.get("reserve_need_from_cash_rub") or 0.0))
            iis_cash = min(iis_cash, max(0.0, rep_cash - tax_cash - res_cash))

    committed = max(0.0, float(planned_rub or 0.0))
    forced = max(0.0, float(budget.get("forced_sell_net_rub") or 0.0))
    bs_lqdt_net = max(0.0, float(budget.get("lqdt_excess_net_rub") or 0.0))
    bs_lqdt_gross = max(0.0, float(budget.get("lqdt_excess_gross_rub") or 0.0))
    rem_planned_lqdt_net = max(0.0, committed - bs_cash_for_buys - forced)
    planned_lqdt_gross = (
        rem_planned_lqdt_net * (bs_lqdt_gross / bs_lqdt_net)
        if bs_lqdt_net > 0 and bs_lqdt_gross > 0 else 0.0
    )

    fund_sales_gross = 0.0
    max_lot_rub = 0.0
    for p in portfolio:
        if (p.get("account_type") or "broker") != "broker" or not tp.is_money_fund(p):
            continue
        if budget.get("account_id") and p.get("account_id") and p["account_id"] != budget["account_id"]:
            continue
        codes = [str(p[k]).upper() for k in ("isin", "secid") if p.get(k)]
        value = tp._f(value_fn(p)) or 0.0
        units = tp._f(p.get("quantity")) or 0.0
        if not (math.isfinite(value) and math.isfinite(units) and value > 0 and units > 0):
            continue
        unit = value / units
        lot = tp._f(next((sizes[k] for k in codes if k in sizes), p.get("lot_size") or 1)) or 1.0
        if lot >= 1 and lot.is_integer():
            max_lot_rub = max(max_lot_rub, unit * lot)
        if fund_sales:
            reserved_u = max((float(fund_sales.get(k) or 0.0) for k in codes), default=0.0)
            if reserved_u > 0:
                fund_sales_gross += min(units, reserved_u) * unit

    if "iis_lqdt_pool_gross_rub" in budget:
        # Неполный список продаж не освобождает деньги, уже обещанные покупкам.
        used_lqdt_gross = max(planned_lqdt_gross, fund_sales_gross)
    elif fund_sales is not None and planned_lqdt_gross > fund_sales_gross + max_lot_rub:
        used_lqdt_gross = fund_sales_gross
    else:
        used_lqdt_gross = planned_lqdt_gross

    leftover_bs_cash = max(0.0, bs_cash_confirmed - committed)
    leftover_bs_lqdt_gross = max(0.0, bs_lqdt_gross - used_lqdt_gross)
    fund_left = max(0.0, iis_lqdt_pool - used_lqdt_gross) if iis_lqdt_gross > 0 else leftover_bs_lqdt_gross
    tax_hold = float(budget.get("tax_hold_rub") or 0.0)
    tax_shortfall = float(budget.get("tax_shortfall_rub") or 0.0)
    cash = round(min(rem_limit, iis_cash + leftover_bs_cash), 2)
    # Непродаваемый по отдельности остаток допускается только в составе
    # одной продажи под налог в декабре или январе и перевод ИИС, без конкурирующих покупок БС.
    joint_pool = float(budget.get("joint_tax_iis_gross_rub") or 0.0)
    joint_tax = 0.0
    bs_fund_count = sum(1 for p in portfolio if (p.get("account_type") or "broker") == "broker"
                        and (not p.get("account_id") or p["account_id"] == brokers[0]["account_id"])
                        and tp.is_money_fund(p)) if joint_pool else 0
    if (today.month in (1, 12) and bs_fund_count == 1 and fund_left <= 0 and not fund_sales and committed <= 0
            and joint_pool >= tp.EXCESS_LQDT_MIN_SELL_RUB and not tax_shortfall and cash < rem_limit):
        joint_tax = max(0.0, tax_hold - float(budget.get("tax_hold_cash_rub") or 0.0))
        if joint_tax:
            fund_left = joint_pool


    tax_rate = fees.broker_income_rate(today)
    sell_fee = fees.fund_side_fee_pct(today) / 100 + fees.LQDT_SELL_SPREAD_RATE
    sell_candidates = []
    sale_cost = sale_tax = sold = 0.0
    unknown_tax = False
    need_net = round(max(0.0, rem_limit - cash + joint_tax), 2)
    for p in portfolio:
        if need_net <= 0 or fund_left <= 0:
            break
        if (p.get("account_type") or "broker") != "broker" or not tp.is_money_fund(p):
            continue
        if budget.get("account_id") and p.get("account_id") and p["account_id"] != budget["account_id"]:
            continue
        codes = [str(p[k]).upper() for k in ("isin", "secid") if p.get(k)]
        if not codes or db.archived_instrument(p) or any(k in (blocked or set()) for k in codes):
            continue
        if _cand_ldv_protected(p, ldv_marks):
            continue
        value = tp._f(value_fn(p)) or 0.0
        units = tp._f(p.get("quantity")) or 0.0
        lot = tp._f(next((sizes[k] for k in codes if k in sizes), p.get("lot_size") or 1))
        if not (math.isfinite(value) and math.isfinite(units) and value > 0 and units > 0
                and lot and lot >= 1 and lot.is_integer()):
            continue
        reserved = max((fund_sales or {}).get(k, 0) for k in codes)
        unit = value / units
        pnl = _cand_pnl(p, snapshot_pnl)
        pnl_known = pnl is not None and math.isfinite(pnl)
        if joint_tax and not pnl_known:
            continue
        tax_per_rub = (max(0.0, pnl) / value * tax_rate) if pnl_known else 0.0
        net_per_rub = 1.0 - sell_fee - tax_per_rub
        if net_per_rub <= 0:
            continue
        gross_for_need = need_net / net_per_rub
        max_lots = min(
            math.floor((units - reserved) / lot),
            math.floor((fund_left + 1e-8) / (unit * lot)),
        )
        if max_lots <= 0:
            continue
        lots_floor = math.floor((gross_for_need + 1e-8) / (unit * lot))
        lots_ceil = math.ceil((gross_for_need - 1e-8) / (unit * lot))
        if lots_floor < lots_ceil <= max_lots and lots_floor * unit * lot * net_per_rub < need_net - 1e-6:
            lots = lots_ceil
        else:
            lots = min(max_lots, lots_floor)
        if joint_tax:
            lots = max(lots, math.ceil(tp.EXCESS_LQDT_MIN_SELL_RUB / (unit * lot) - 1e-10))
            if lots > max_lots or round(unit * lot * lots, 2) * net_per_rub <= joint_tax + 0.01:
                continue
        qty = int(lots * lot)
        take = round(unit * qty, 2)
        if qty <= 0 or take <= 0 or take > round(fund_left + 1e-6, 2):
            continue
        if not pnl_known:
            unknown_tax = True
        else:
            sale_tax += max(0.0, pnl) * qty / units * tax_rate
        sale_cost += take * sell_fee
        fund_left = max(0.0, fund_left - take)
        sold += take
        need_net = max(0.0, round(need_net - take * net_per_rub, 2))
        sell_candidates.append({"name": p.get("name") or p.get("secid") or "LQDT",
                                "isin": p.get("isin") or "", "secid": p.get("secid") or "",
                                "sell_rub": take, "qty": qty, "bucket": "LQDT"})
        if joint_tax:
            break
    tax_from_sale = joint_tax if sell_candidates else 0.0
    gross_proceeds = round(cash + sold - tax_from_sale, 2)
    target_rub = min(rem_limit, gross_proceeds)
    sale_cost, sale_tax = round(sale_cost, 2), round(sale_tax, 2)
    net_rub = min(rem_limit, max(0.0, round(gross_proceeds - sale_cost - sale_tax, 2)))
    shortfall = max(0.0, round(rem_limit - net_rub, 2))
    future = _forecast(today, schedule, tax_rate) if schedule is not None else None
    # Сценарий владельца, а не актив счёта. После марта возможный возврат
    # больше не показываем, факт учитывается через взносы из отчёта.
    refund = 0.0
    if today.month <= 3:
        prev = year_coverage(today.year - 1, today=today, db_path=db_path)
        refund = min(50_000.0, prev["est_deduction_rub"], shortfall)

    iis_accounts = db.get_accounts(account_type="iis3", db_path=db_path)
    locks = sorted(str(a["lock_until"])[:10] for a in iis_accounts if a.get("lock_until"))
    lock_ddmmyyyy = None
    if locks:
        ld = _parse_date(locks[0])
        lock_ddmmyyyy = ld.strftime("%d.%m.%Y") if ld else locks[0]
    return {
        "year": today.year,
        "remaining_limit_rub": round(rem_limit, 2),
        "is_partial": False, "cash_rub": cash, "net_rub": net_rub,
        "sale_cost_rub": sale_cost, "sale_tax_rub": sale_tax, "tax_hold_rub": tax_hold,
        "tax_shortfall_rub": round(tax_shortfall, 2), "tax_from_sale_rub": tax_from_sale,
        "unknown_tax": unknown_tax, "shortfall_rub": shortfall,
        "target_transfer_rub": target_rub,
        "est_deduction_rub": round(min(net_rub, rem_limit) * IIS_DEDUCTION_RATE, 0),
        "lock_until": lock_ddmmyyyy, "sell_candidates": sell_candidates,
        "future_rub": future, "schedule_complete": schedule_complete, "refund_rub": refund,
        "gap_rub": max(0, round(shortfall - future, 2)) if future is not None else None,
        "buy_plan_note": "План покупок на ИИС обновится после загрузки отчёта с пополнением.",
    }
