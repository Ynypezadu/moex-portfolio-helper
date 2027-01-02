"""Налоги брокерского счёта (ИИС не трогаем): декабрьское напоминание о зачёте убытков.

Решение пользователя 09.11: работаем только с брокерским счётом. Цены покупки и даты покупки в отчёте ВТБ
нет, поэтому агент не считает налог сам — он напоминает, когда и что проверить в приложении ВТБ, и
подсказывает бумаги, которые подешевели с начала года (кандидаты, у которых может быть убыток).

Два сообщения в год:
- в первый торговый день с 8 декабря: «проверьте налог за год, вот бумаги в минусе с начала года»;
- за 2 торговых дня до последнего дня продажи: «продать в убыток — до DD.MM».
Последний день продажи: сделка рассчитывается на следующий торговый день (T+1), и в налог этого года
попадает только расчёт до конца года. Значит, последний день продажи — торговый день перед последним
днём расчётов года.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from openpyxl import load_workbook
from openpyxl.utils.datetime import from_excel

import calendar_utils as cu
import db
import signal_guard
import fees
import market_history as mh
import target_portfolio as tp
import vtb_parser
from div_rally import is_trading_day, previous_trading_day
from tg_notifier import send_telegram_text

STATE_KEY = "tax_december"
TAX_REPORT_KEY = "tax_report"
ENTRY_SNAPSHOT_KEY = "entry_prices_snapshot"
FIRST_DAY = 8           # первое напоминание — не раньше 8 декабря
MIN_FALL = -5.0         # кандидаты: подешевели с начала года сильнее, чем на 5%
DEEP_DISCOUNT_PRICE_PCT = 80.0  # ниже этой цены % от номинала — предупреждаем о сбросе 3-летней ЛДВ на рост тела
MAX_LIST = 5
_HEADER_MAX_ROWS = 80
_ROW_MAX_CELLS = 200
_DATE_TOKEN_RE = re.compile(r"(?<!\d)(\d{2}\.\d{2}\.\d{4}|\d{4}-\d{2}-\d{2})(?!\d)")


def last_sale_day(year: int) -> date:
    """Последний день, когда продажа ещё попадает в налог этого года (расчёт T+1 до конца года)."""
    settle = date(year, 12, 31)
    while not is_trading_day(settle):
        settle -= timedelta(days=1)
    return previous_trading_day(settle)


def first_reminder_day(year: int) -> date:
    day = date(year, 12, FIRST_DAY)
    while not is_trading_day(day):
        day += timedelta(days=1)
    return day


def deadline_reminder_day(year: int) -> date:
    return previous_trading_day(previous_trading_day(last_sale_day(year)))


def losers_since_new_year(year: int) -> list[dict[str, Any]]:
    """Бумаги портфеля, которые подешевели с конца прошлого года. Это подсказка, а не расчёт налога:
    убыток считается от цены ВАШЕЙ покупки, её видно только в приложении ВТБ."""
    start = f"{year - 1}-12-01"
    out = []
    for p in db.get_portfolio(account_type="broker"):
        secid = p.get("secid")
        if not secid:
            continue
        try:
            bars = mh.get_series(secid, mh.kind_for(p.get("sec_type"), secid), start, refresh=True)
        except Exception:  # noqa: BLE001
            continue
        k = mh.bar_on_or_before(bars, f"{year - 1}-12-31") if bars else None
        if k is None or bars[k]["trade_date"] < start:
            continue  # бумага появилась на бирже в этом году — сравнивать не с чем
        closes = [b["close"] for b in bars[k:] if b.get("close")]
        live = p.get("live_price")
        if live:
            closes.append(live)
        if len(closes) < 2:
            continue
        growth = 1.0
        for a, b in zip(closes, closes[1:]):
            r = b / a
            # у акций скачок больше 40% за день — дробление (сплит), а не убыток: пропускаем этот день
            if p.get("sec_type") == "stock" and not 0.6 < r < 1.4:
                continue
            growth *= r
        pct = (growth - 1) * 100
        value = p.get("value_rub") or 0.0
        if pct <= MIN_FALL and value > 0:
            # примерно сколько рублей потеряно с начала года (на нынешнем числе бумаг)
            out.append({
                "name": p.get("name") or secid,
                "secid": secid,
                "pct": pct,
                "loss_rub": value / growth - value,
                "quantity": float(p.get("quantity") or 0.0),
                "sec_type": p.get("sec_type") or "",
                "value_rub": float(value),
            })
    out.sort(key=lambda r: -r["loss_rub"])
    return out


def losers_from_snapshot(year: int, *, allow_net: bool = True) -> tuple[list[dict[str, Any]], str] | None:
    """Бумаги в минусе от реальной цены входа из снимка ВТБ (без сети при allow_net=False)."""
    snap = db.get_state(ENTRY_SNAPSHOT_KEY)
    if not isinstance(snap, dict):
        return None
    as_of = str(snap.get("as_of") or "")
    positions = snap.get("positions")
    if not positions or not isinstance(positions, list) or as_of[:4] != str(year):
        return None
    portfolio = db.get_portfolio(account_type="broker")
    by_isin: dict[str, list[dict[str, Any]]] = {}
    by_secid: dict[str, list[dict[str, Any]]] = {}
    for position in portfolio:
        for index, field in ((by_isin, "isin"), (by_secid, "secid")):
            identity = str(position.get(field) or "").strip().upper()
            if identity:
                index.setdefault(identity, []).append(position)
    out: list[dict[str, Any]] = []
    for pos in positions:
        if not isinstance(pos, dict):
            continue
        isin = (pos.get("isin") or "").strip().upper()
        secid = (pos.get("secid") or "").strip().upper()
        account_id = pos.get("account_id")
        matches = [p for p in by_isin.get(isin, []) if not account_id or p.get("account_id") == account_id]
        if not matches:
            matches = [p for p in by_secid.get(secid, []) if not account_id or p.get("account_id") == account_id]
        if len(matches) != 1:
            continue
        p = matches[0]
        try:
            import moex_client as _mc
            has_live = float(p.get("live_price") or 0.0) > 0
            if has_live:
                try:
                    raw_val = _mc.position_value(p, allow_net=allow_net)
                except TypeError:
                    raw_val = _mc.position_value(p)
                cur_val = float(raw_val or 0.0)
            else:
                cur_val = float(p.get("value_rub") or 0.0)
            cur_qty = float(p.get("quantity") or 0.0)
            snap_qty = float(pos.get("qty") or 0.0)
        except (TypeError, ValueError):
            continue
        if cur_val <= 0 or cur_qty <= 0 or snap_qty <= 0:
            continue
        if abs(cur_qty - snap_qty) < 1e-9:
            cost = float(pos.get("cost_rub") or 0.0)
        else:
            ratio = cur_qty / snap_qty
            if not (0.2 <= ratio <= 5.0):
                continue  # сильное расхождение числа бумаг (сплит/лоты) — безопаснее пропустить
            if pos.get("avg_price_rub") is not None:
                cost = float(pos.get("avg_price_rub") or 0.0) * cur_qty
            elif pos.get("cost_rub") is not None:
                cost = float(pos["cost_rub"]) / snap_qty * cur_qty
            else:
                continue
        if cost <= 0:
            continue
        loss_rub = cost - cur_val
        pct = (cur_val / cost - 1) * 100
        if pct <= MIN_FALL and loss_rub > 0:
            item_out: dict[str, Any] = {
                "name": p.get("name") or secid or isin,
                "isin": p.get("isin") or isin,
                "secid": p.get("secid") or secid or isin,
                "pct": pct,
                "loss_rub": loss_rub,
                "quantity": cur_qty,
                "sec_type": p.get("sec_type") or "",
                "value_rub": cur_val,
                "account_id": p.get("account_id") or "",
                "lot_size": pos.get("lot_size") or p.get("lot_size")
                or _mc._LOT_CACHE.get(p.get("secid"), {}).get("lot") or 1,
            }
            if str(p.get("sec_type") or "").lower() in ("bond", "eurobond"):
                px = tp._f(p.get("live_price")) or tp._f(p.get("report_price"))
                if px is not None and px > 0:
                    item_out["price_pct"] = px
            out.append(item_out)
    out.sort(key=lambda r: -r["loss_rub"])
    return out, as_of


_fmt = cu.ddmm


def _snapshot_ddmm(snapshot_date: str | None) -> str | None:
    if not snapshot_date:
        return None
    s = str(snapshot_date).strip()
    try:
        return _fmt(date.fromisoformat(s[:10]))
    except ValueError:
        return s


def _fmt_rub(value: float) -> str:
    return f"{value:,.0f}".replace(",", " ")


def _parse_dates_from_cell(cell: Any) -> list[date]:
    if cell is None or isinstance(cell, bool):
        return []
    if isinstance(cell, datetime):
        return [cell.date()]
    if isinstance(cell, date):
        return [cell]
    if isinstance(cell, (int, float)) and 20_000 <= cell <= 100_000:
        try:
            dt = from_excel(cell)
            return [dt.date() if isinstance(dt, datetime) else dt]
        except Exception:  # noqa: BLE001
            return []
    text = str(cell).strip()
    if not text:
        return []
    found: list[date] = []
    for token in _DATE_TOKEN_RE.findall(text):
        fmt = "%d.%m.%Y" if "." in token else "%Y-%m-%d"
        try:
            found.append(datetime.strptime(token, fmt).date())
        except ValueError:
            continue
    return found


def _row_label_and_value(row: tuple[Any, ...]) -> tuple[str, Any]:
    non_empty = [cell for cell in row if cell is not None and str(cell).strip() != ""]
    if not non_empty:
        return "", None
    label = str(non_empty[0]).strip()
    val = non_empty[1] if len(non_empty) > 1 else None
    return label, val


def _parse_rate_marker(val_cell: Any) -> int | None:
    if val_cell is None:
        return None
    s = str(val_cell).strip()
    if "15" in s:
        return 15
    if "13" in s:
        return 13
    num = vtb_parser._clean_float(val_cell)
    if num in (15.0, 0.15):
        return 15
    if num in (13.0, 0.13):
        return 13
    return None


def _parse_tax_amount(val_cell: Any, field: str, *, allow_blank_none: bool = False) -> float | None:
    """Читает денежную ячейку налогового отчёта: пустая/прочерк → 0 (или None), нечисловой мусор → ValueError."""
    if val_cell is None or (isinstance(val_cell, str) and val_cell.strip() in ("", "-", "—", "–")):
        return None if allow_blank_none else 0.0
    num = vtb_parser._clean_float(val_cell)
    if num is None:
        raise ValueError(f"Не удалось прочитать сумму «{field}» в налоговом отчёте")
    return num


def parse_tax_report(path: Path | str) -> dict[str, Any]:
    """Разбирает шапку сводного налогового отчёта ВТБ (.xlsx) без персональных данных."""
    p = Path(path)
    vtb_parser._check_report_size(p)
    try:
        wb = load_workbook(p, data_only=True, read_only=True)
    except Exception as exc:  # noqa: BLE001
        raise ValueError("Не удалось открыть файл .xlsx") from exc

    try:
        matched_ws = None
        for ws_cand in wb.worksheets:
            if "сводный налоговый отчет" in vtb_parser._norm(ws_cand.title):
                matched_ws = ws_cand
                break
        has_sheet = matched_ws is not None
        ws = matched_ws or (wb.worksheets[0] if wb.worksheets else None)
        if ws is None:
            raise ValueError("Файл .xlsx не содержит листов")
        ws.reset_dimensions()

        header_rows: list[tuple[Any, ...]] = []
        has_title = False
        for idx, raw_row in enumerate(ws.iter_rows(values_only=True), start=1):
            row = tuple(raw_row[:_ROW_MAX_CELLS])
            row_norm = " ".join(vtb_parser._norm(c) for c in row if c is not None)
            if idx <= 15 and "отчет о расчете налогооблагаемой базы" in row_norm:
                has_title = True
            if "расчет финансового результата" in row_norm:
                break
            header_rows.append(row)
            if idx >= _HEADER_MAX_ROWS:
                break
    finally:
        wb.close()

    if not has_sheet and not has_title:
        raise ValueError("Файл не похож на сводный налоговый отчёт ВТБ")

    period_dates: list[date] = []
    section: str | None = None
    current_rate: int | None = None
    seen_broker = False
    broker_taxable_income: float | None = None
    broker_bases_sum = 0.0
    rate_15_base_rub = 0.0
    tax_accrued_rub = 0.0
    tax_paid_rub = 0.0
    tax_to_refund_sum = 0.0
    tax_to_pay_sum = 0.0
    seen_refund = False
    seen_pay = False
    dep_paid: float | None = None
    dep_accrued: float | None = None

    for row in header_rows:
        row_norm = " ".join(vtb_parser._norm(c) for c in row if c is not None)
        if not row_norm:
            continue
        if not period_dates and "налоговый период" in row_norm:
            for cell in row:
                period_dates.extend(_parse_dates_from_cell(cell))
            continue

        if "информация по брокеру" in row_norm:
            section = "broker"
            current_rate = None
            seen_broker = True
            continue
        if "сводная информация депозитария" in row_norm:
            section = None
            current_rate = None
            continue
        if "информация по депозитарию" in row_norm:
            section = "depository"
            current_rate = None
            continue
        if "итоговая информация" in row_norm:
            break

        label, val_cell = _row_label_and_value(row)
        lbl = vtb_parser._norm(label)
        if not lbl:
            continue

        if section == "broker":
            if "налогооблагаемый доход" in lbl:
                num = _parse_tax_amount(val_cell, "Налогооблагаемый доход", allow_blank_none=True)
                if num is not None:
                    broker_taxable_income = num
            elif "по ставке" in lbl:
                current_rate = _parse_rate_marker(val_cell) or _parse_rate_marker(label)
            elif "общая налогооблагаемая база" in lbl:
                num = _parse_tax_amount(val_cell, "Общая налогооблагаемая база") or 0.0
                broker_bases_sum += num
                if current_rate == 15:
                    rate_15_base_rub += num
            elif "начисленный налог" in lbl:
                tax_accrued_rub += _parse_tax_amount(val_cell, "Начисленный налог") or 0.0
            elif "уплаченный налог" in lbl:
                tax_paid_rub += _parse_tax_amount(val_cell, "Уплаченный налог") or 0.0
            elif "налог к возврату" in lbl:
                tax_to_refund_sum += _parse_tax_amount(val_cell, "Налог к возврату") or 0.0
                seen_refund = True
            elif "налог к уплате" in lbl:
                tax_to_pay_sum += _parse_tax_amount(val_cell, "Налог к уплате") or 0.0
                seen_pay = True
        elif section == "depository":
            if "уплаченный налог" in lbl:
                num = vtb_parser._clean_float(val_cell)
                if num is not None:
                    dep_paid = (dep_paid or 0.0) + num
            elif "начисленный налог" in lbl:
                num = vtb_parser._clean_float(val_cell)
                if num is not None:
                    dep_accrued = (dep_accrued or 0.0) + num

    if not period_dates:
        raise ValueError("В налоговом отчёте не найден налоговый период")
    if not seen_broker:
        raise ValueError("В налоговом отчёте не найдена секция «Информация по Брокеру»")

    period_start = period_dates[0].isoformat()
    period_end_date = period_dates[-1]
    period_end = period_end_date.isoformat()

    taxable_base = round(broker_taxable_income if broker_taxable_income is not None else broker_bases_sum, 2)
    tax_accrued = round(tax_accrued_rub, 2)
    tax_paid = round(tax_paid_rub, 2)
    tax_to_refund = round(tax_to_refund_sum if seen_refund else max(0.0, tax_paid - tax_accrued), 2)
    tax_to_pay = round(tax_to_pay_sum if seen_pay else max(0.0, tax_accrued - tax_paid), 2)
    dividends_tax = round(dep_paid if dep_paid is not None else (dep_accrued or 0.0), 2)

    return {
        "year": period_end_date.year,
        "period_start": period_start,
        "period_end": period_end,
        "taxable_base_rub": taxable_base,
        "tax_accrued_rub": tax_accrued,
        "tax_paid_rub": tax_paid,
        "tax_to_refund_rub": tax_to_refund,
        "tax_to_pay_rub": tax_to_pay,
        "rate_15_base_rub": round(rate_15_base_rub, 2),
        "dividends_tax_rub": dividends_tax,
    }


def import_tax_report(path: Path | str) -> dict[str, Any]:
    """Парсит и атомарно сохраняет обезличенную сводку налогового отчёта ВТБ по году period_end."""
    parsed = parse_tax_report(path)
    saved_holder: dict[str, Any] = {}

    def _updater(cur: Any) -> tuple[dict[str, Any], bool]:
        state = dict(cur) if isinstance(cur, dict) else {}
        year_key = str(parsed["year"])
        prev = state.get(year_key)
        if isinstance(prev, dict):
            prev_end = str(prev.get("period_end") or "")
            if prev_end and parsed["period_end"] < prev_end:
                raise ValueError(
                    f"Налоговый отчёт (по {_snapshot_ddmm(parsed['period_end'])}) старее уже загруженного "
                    f"(по {_snapshot_ddmm(prev_end)})."
                )
        saved = dict(parsed)
        saved["uploaded_at"] = datetime.now(mh.MOSCOW_TZ).isoformat(timespec="seconds")
        state[year_key] = saved
        saved_holder["saved"] = saved
        return state, True

    db.update_state(TAX_REPORT_KEY, _updater)
    return saved_holder["saved"]


def _plan_context(
    today_iso: str,
    cards: dict[str, dict[str, Any]] | None = None,
    *,
    excess_ofz_isins: set[str] | None = None,
) -> tuple[str | None, dict[str, str], dict[str, dict[str, Any]], set[str]]:
    """Безопасно берёт текущий режим рынка, активные позиции div_rally, метки ЛДВ и избыточные ОФЗ для налогового плана."""
    try:
        reg = tp._current_regime()
        rally = tp._active_div_rally_map(today_iso)
    except Exception:  # noqa: BLE001
        reg, rally = None, {}
    portfolio = db.get_portfolio(account_type="broker")
    resolved_cards = db.get_bond_cards() if cards is None else cards
    try:
        import ldv
        ref_day = date.fromisoformat(today_iso[:10])
        ldv_marks = ldv.portfolio_marks(portfolio, today=ref_day, cards=resolved_cards)
    except Exception:  # noqa: BLE001
        ldv_marks = {}
    if excess_ofz_isins is not None:
        return reg, rally, ldv_marks, set(excess_ofz_isins)
    resolved_excess: set[str] = set()
    try:
        import bond_picker as bp
        import shorts as shorts_mod
        from moex_client import position_value
        account = db.get_state("account") or {}
        cash_raw = account.get("cash_rub")
        if cash_raw is not None and portfolio:
            # Кэш на счёте — брокерский: покупки ИИС-3 его не тратят, а отчёт ИИС-3 не снимает вычет с БС.
            broker_id = db.get_primary_broker_account_id() if db.has_iis3() else None
            broker = (db.get_account(broker_id) or {}) if broker_id else {}
            report_date = broker.get("report_date") or account.get("report_date")
            if broker.get("cash_rub") is not None:
                cash_raw = broker.get("cash_rub")
            pending = bp.bought_since_report(report_date, account_id=broker_id)
            cash_adj = max(0.0, float(cash_raw) - pending)
            short_info = shorts_mod.overview()
            short_v = None if any((p.get("value_rub") or 0) <= 0 for p in short_info["positions"]) else short_info["value_rub"]
            rep_d = report_date
            age = (date.fromisoformat(today_iso[:10]) - date.fromisoformat(str(rep_d)[:10])).days if rep_d else None
            ofz_sells = tp.site_excess_long_ofz_sells(
                portfolio, position_value, cash_adj,
                short_value_rub=short_v, report_age_days=age, cards=resolved_cards,
            )
            for item in ofz_sells:
                for k in ("isin", "secid"):
                    val = str(item.get(k) or "").strip().upper()
                    if val:
                        resolved_excess.add(val)
    except Exception:  # noqa: BLE001
        resolved_excess = set()
    return reg, rally, ldv_marks, resolved_excess


def _plan_side_fee_rate(raw: dict[str, Any]) -> float:
    """Комиссия одной стороны в долях: ОФЗ 0,005%, биржевой фонд по акции ВТБ, остальные 0,1%."""
    item = {"secid": raw.get("secid"), "name": raw.get("name"), "sec_type": raw.get("sec_type")}
    fund = (
        tp.is_index_fund(item) or tp.is_money_fund(item) or tp.is_gold(item)
        or str(raw.get("sec_type") or "").lower() in ("etf", "ppif", "fund")
    )
    return fees.side_fee_pct(ofz=fees.is_ofz(item) and not fund, fund=fund) / 100.0


def _no_cost_text(year: int, accrued: str, last_ddmm: str, *, deadline: bool) -> str:
    """Налоговый отчёт есть, а цены входа нет: не называем это «убытков нет»."""
    if deadline:
        return (
            f"🧾 Последний день продажи в убыток: {last_ddmm}. "
            f"Налог ≈{accrued} ₽. Цены входа нет, план зачёта не строю: "
            "убыток считается от цены вашей покупки, её видно в приложении ВТБ."
        )
    return (
        f"🧾 Налог за {year} ≈{accrued} ₽. Цены входа в отчёте нет, поэтому план зачёта не строю. "
        f"Убыток считается от цены вашей покупки — её видно в приложении ВТБ. Успеть до {last_ddmm}."
    )


class StaleWashPlanError(ValueError):
    """Строка изменилась после показа плана."""


def is_versioned_wash_key(key: str) -> bool:
    return re.fullmatch(r"W-[0-9A-F]{30}", key.strip().upper()) is not None


def _loss_amount(value: Any) -> float:
    try:
        if isinstance(value, bool):
            raise ValueError
        amount = float(value)
        if not math.isfinite(amount) or amount < 0:
            raise ValueError
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Укажите неотрицательную конечную сумму убытка") from exc
    return round(amount, 2)


def _wash_key(report: dict[str, Any], row: dict[str, Any]) -> str:
    fields = ("period_end", "uploaded_at", "taxable_base_rub", "tax_accrued_rub", "tax_paid_rub", "rate_15_base_rub")
    payload = json.dumps(([report.get(field) for field in fields], row), sort_keys=True, ensure_ascii=False)
    return "W-" + hashlib.sha256(payload.encode()).hexdigest()[:30].upper()


def build_action_plan(
    report: dict[str, Any],
    losers: list[dict[str, Any]],
    *,
    regime: str | None = None,
    active_div_rally: dict[str, str] | None = None,
    ldv_marks: dict[str, dict[str, Any]] | None = None,
    excess_ofz_isins: set[str] | None = None,
    done_wash: dict[str, dict[str, Any]] | None = None,
    buy_blocked=None,
) -> dict[str, Any]:
    """Строит приоритетный план продаж бумаг в минусе для зачёта убытков по налоговому отчёту."""
    taxable_base = float(report.get("taxable_base_rub") or 0.0)
    tax_accrued = float(report.get("tax_accrued_rub") or 0.0)
    tax_paid = float(report.get("tax_paid_rub") or 0.0)
    rem_15 = min(max(0.0, taxable_base), max(0.0, float(report.get("rate_15_base_rub") or 0.0)))
    rem_13 = max(0.0, taxable_base - rem_15)
    rate = 0.15 if rem_15 > 0 else 0.13

    rally_map = {
        str(k).strip().upper(): str(v)
        for k, v in (active_div_rally or {}).items()
        if k and v
    }
    ldv_map = {
        str(k).strip().upper(): v
        for k, v in (ldv_marks or {}).items()
        if k and isinstance(v, dict)
    }
    excess_set = {str(x).strip().upper() for x in (excess_ofz_isins or set()) if x}
    skipped_ldv: list[dict[str, Any]] = []
    candidates: list[tuple[tuple[int, float], dict[str, Any]]] = []
    for raw in losers or []:
        if (raw.get("account_type") or "broker") != "broker":
            continue
        try:
            loss_rub = float(raw.get("loss_rub") or 0.0)
            pct = float(raw.get("pct") or 0.0)
            value_rub = float(raw.get("value_rub") or 0.0)
            quantity = float(raw.get("quantity") or 0.0)
        except (TypeError, ValueError, OverflowError):
            continue
        if loss_rub <= 0 or not all(math.isfinite(x) for x in (loss_rub, pct, value_rub, quantity)):
            continue
        value_rub = max(0.0, value_rub)
        sec_type = str(raw.get("sec_type") or "").lower()
        is_bond = sec_type in ("bond", "eurobond")
        isin = str(raw.get("isin") or "").strip()
        isin_u = isin.upper()
        secid = str(raw.get("secid") or "").strip()
        secid_u = secid.upper()
        note = ""
        if is_bond and pct <= -70.0:
            action = "sell_only"
        elif is_bond and ((isin_u and isin_u in excess_set) or (secid_u and secid_u in excess_set)):
            action = "sell_only"
            note = "перевес длинных ОФЗ — без откупа"
        elif not is_bond and not tp.is_gold(raw) and not tp.is_money_fund(raw):
            if secid_u == tp.INDEX_FUND:
                if regime == "bear":
                    action = "sell_only"
                    note = "медвежий режим (P2), без откупа"
                else:
                    action = "wash"
            else:
                action = "sell_only"
                rally_day = rally_map.get(secid_u)
                if rally_day:
                    try:
                        note = f"до гэпа {cu.ddmm(date.fromisoformat(str(rally_day)[:10]))}"
                    except ValueError:
                        note = "ядро акций — только EQMX"
                else:
                    note = "ядро акций — только EQMX"
        else:
            action = "wash"

        ldv_protected: dict[str, Any] | None = None
        if action == "wash":
            ldv_info = (ldv_map.get(isin_u) if isin_u else None) or (ldv_map.get(secid_u) if secid_u else None)
            if ldv_info and ldv_info.get("protected"):
                ldv_protected = ldv_info
            else:
                disc_prefix = ""
                if is_bond:
                    try:
                        px = float(raw.get("price_pct") or 0.0)
                    except (TypeError, ValueError):
                        px = 0.0
                    if math.isfinite(px) and 0.0 < px < DEEP_DISCOUNT_PRICE_PCT:
                        disc_prefix = f"дисконт {round(100.0 - px)}%"
                if ldv_info:
                    if ldv_info.get("status") == "active":
                        ldv_note = "ЛДВ уже действует — откуп обнулит 3 года"
                    else:
                        ldv_note = f"{ldv_info.get('label')} (откуп сдвинет срок)"
                    note = f"{disc_prefix} · {ldv_note}" if disc_prefix else ldv_note
                elif disc_prefix:
                    note = f"{disc_prefix}: откуп обнулит 3-летнюю ЛДВ на рост тела"
        one_side = _plan_side_fee_rate(raw)
        fee_rate = one_side if action == "sell_only" else 2.0 * one_side
        try:
            lot_size = float(raw.get("lot_size", 1))
        except (TypeError, ValueError, OverflowError):
            continue
        if not lot_size.is_integer() or lot_size < 1:
            continue
        prio = 0 if action == "sell_only" else (1 if is_bond else 2)
        candidates.append((
            (prio, -loss_rub),
            {
                "name": raw.get("name") or secid or isin or "",
                "secid": secid or isin,
                "isin": isin or secid,
                "sec_type": sec_type,
                "quantity": quantity,
                "account_id": str(raw.get("account_id") or ""),
                "lot_size": lot_size,
                "pct": pct,
                "value_rub": value_rub,
                "loss_rub": loss_rub,
                "action": action,
                "note": note,
                "fee_rate": fee_rate,
                "ldv_protected": ldv_protected,
            },
        ))
    candidates.sort(key=lambda pair: pair[0])

    done_map = {
        str(k).strip().upper(): v
        for k, v in (done_wash or {}).items()
        if k and isinstance(v, dict)
    }
    period_end = str(report.get("period_end") or "")[:10]
    remaining_base = taxable_base
    remaining_accrued = tax_accrued
    done_applied_loss = 0.0
    done_tax_save = 0.0
    done_items: list[dict[str, Any]] = []
    hidden_positions: set[tuple[str, str]] = set()
    for done_key, dinfo in sorted(done_map.items(), key=lambda pair: str(pair[1].get("done_at") or "")):
        frozen = dinfo.get("version") == 1
        if frozen:
            isin = str(dinfo.get("isin") or done_key)
            secid = str(dinfo.get("secid") or isin)
            account_id = str(dinfo.get("account_id") or "")
            hidden_positions.add((account_id, isin.upper()))
            matched = None
        else:
            matched = next(
                (cand for _, cand in candidates
                 if done_key in (cand["isin"].upper(), cand["secid"].upper())
                 and (cand["account_id"], cand["isin"].upper()) not in hidden_positions),
                None,
            )
            isin = matched["isin"] if matched else done_key
            secid = matched["secid"] if matched else done_key
            account_id = matched["account_id"] if matched else ""
            if matched:
                hidden_positions.add((account_id, isin.upper()))
        done_at = str(dinfo.get("done_at") or "")[:10]
        after_report = (not period_end) or (not done_at) or (done_at > period_end)
        try:
            raw_loss = dinfo.get("loss_rub")
            if raw_loss is None:
                raw_loss = matched["loss_rub"] if matched else 0.0
            saved_loss = _loss_amount(raw_loss)
            raw_applied = dinfo.get("applied_loss_rub")
            saved_applied = _loss_amount(saved_loss if raw_applied is None else raw_applied)
        except ValueError:
            saved_loss = saved_applied = 0.0
        # Старые отметки не привязаны к проверенной строке и сохраняют прежнее ограничение.
        loss_cap = min(saved_loss, matched["loss_rub"]) if matched and not frozen else saved_loss
        applied_done = (
            min(saved_applied, loss_cap, remaining_base)
            if after_report and remaining_base > 0 and remaining_accrued > 0 else 0.0
        )
        if applied_done > 0:
            at_15 = min(applied_done, rem_15)
            at_13 = applied_done - at_15
            tax_save_done = min(at_15 * 0.15 + at_13 * 0.13, remaining_accrued)
            remaining_base -= applied_done
            rem_15 -= at_15
            rem_13 = max(0.0, rem_13 - at_13)
            remaining_accrued = max(0.0, remaining_accrued - tax_save_done)
            done_applied_loss += applied_done
            done_tax_save += tax_save_done
        done_items.append({
            "name": dinfo.get("name") or (matched["name"] if matched else secid),
            "secid": secid,
            "isin": isin,
            "key": done_key,
            "account_id": account_id,
            "quantity": dinfo.get("quantity") or (matched["quantity"] if matched else 0),
            "loss_rub": round(loss_cap, 2),
            "applied_loss_rub": saved_applied,
            "effective_applied_loss_rub": round(applied_done, 2),
            "after_report": after_report,
            "done_at": dinfo.get("done_at") or "",
        })

    items: list[dict[str, Any]] = []
    total_covered = 0.0
    total_tax_save = 0.0
    total_fee = 0.0

    for _, cand in candidates:
        if (cand["account_id"], cand["isin"].upper()) in hidden_positions:
            continue
        if db.archived_instrument(cand):
            continue
        if cand["action"] == "wash" and buy_blocked and buy_blocked(cand):
            continue
        if remaining_base <= 0 or remaining_accrued <= 0:
            break
        qty = cand["quantity"]
        lot = cand["lot_size"]
        if qty < lot:
            continue
        lots_held = math.floor(qty / lot)
        desired_lots = qty / lot * (min(cand["loss_rub"], remaining_base) / cand["loss_rub"])
        nearest_lot = round(desired_lots)
        if nearest_lot > 0 and abs(desired_lots - nearest_lot) <= math.ulp(desired_lots):
            desired_lots = nearest_lot
        sell_qty = min(lots_held, max(1, math.ceil(desired_lots))) * lot
        share = sell_qty / qty
        executed_loss = cand["loss_rub"] * share
        applied_loss = min(executed_loss, remaining_base)
        partial = sell_qty < qty or applied_loss < cand["loss_rub"] - 1e-6
        at_15 = min(applied_loss, rem_15)
        at_13 = applied_loss - at_15
        tax_save = min(at_15 * 0.15 + at_13 * 0.13, remaining_accrued)
        fee_rub = cand["value_rub"] * share * cand["fee_rate"]
        net_save = tax_save - fee_rub
        if net_save < 100.0:
            continue
        ldv_info = cand.get("ldv_protected")
        if ldv_info:
            skipped_ldv.append({
                "name": cand["name"],
                "secid": cand["secid"],
                "isin": cand["isin"],
                "label": ldv_info.get("label") or "",
                "days_left": ldv_info.get("days_left"),
            })
            continue
        remaining_base -= applied_loss
        rem_15 -= at_15
        rem_13 = max(0.0, rem_13 - at_13)
        remaining_accrued = max(0.0, remaining_accrued - tax_save)
        total_covered += applied_loss
        total_tax_save += tax_save
        total_fee += fee_rub
        row = {
            "name": cand["name"],
            "secid": cand["secid"],
            "isin": cand["isin"],
            "account_id": cand["account_id"],
            "sec_type": cand["sec_type"],
            "quantity": qty,
            "sell_qty": sell_qty,
            "pct": cand["pct"],
            "value_rub": round(cand["value_rub"], 2),
            "loss_rub": round(cand["loss_rub"], 2),
            "executed_loss_rub": round(executed_loss, 2),
            "applied_loss_rub": round(applied_loss, 2),
            "action": cand["action"],
            "note": cand["note"],
            "fee_rub": round(fee_rub, 2),
            "tax_save_rub": round(tax_save, 2),
            "net_save_rub": round(net_save, 2),
            "partial": partial,
        }
        row["key"] = _wash_key(report, row) if cand["action"] == "wash" else cand["isin"].upper()
        items.append(row)

    est_tax_save_rub = round(total_tax_save, 2)
    est_fee_rub = round(total_fee, 2)
    est_net_save_rub = round(total_tax_save - total_fee, 2)
    tax_after_rub = round(max(0.0, remaining_accrued), 2)
    refund_after_rub = round(max(0.0, tax_paid - tax_after_rub), 2)
    pay_after_rub = round(max(0.0, tax_after_rub - tax_paid), 2)

    return {
        "needed": taxable_base > 0 and tax_accrued > 0,
        "rate": rate,
        "tax_accrued_rub": round(max(0.0, tax_accrued), 2),
        "items": items,
        "done_items": done_items,
        "done_applied_loss_rub": round(done_applied_loss, 2),
        "done_tax_save_rub": round(done_tax_save, 2),
        "skipped_ldv": skipped_ldv,
        "covered_loss_rub": round(total_covered, 2),
        "remaining_base_rub": round(max(0.0, remaining_base), 2),
        "est_tax_save_rub": est_tax_save_rub,
        "est_fee_rub": est_fee_rub,
        "est_net_save_rub": est_net_save_rub,
        "tax_after_rub": tax_after_rub,
        "refund_after_rub": refund_after_rub,
        "pay_after_rub": pay_after_rub,
    }


def first_text(
    year: int,
    losers: list[dict[str, Any]],
    snapshot_date: str | None = None,
    report: dict[str, Any] | None = None,
    plan: dict[str, Any] | None = None,
) -> str:
    last_ddmm = _fmt(last_sale_day(year))
    if isinstance(report, dict):
        if plan is not None and not plan.get("needed"):
            lines = [f"🧾 Налог за {year} (брокерский счёт): по отчёту ВТБ налог уже 0 ₽ — продавать ничего не нужно."]
        elif plan is not None and plan.get("needed") and not plan.get("items"):
            accrued = _fmt_rub(float(report.get("tax_accrued_rub") or 0.0))
            if plan.get("done_items"):
                rem_pay = float(plan.get("pay_after_rub") or 0.0)
                if rem_pay > 0 and (plan.get("done_tax_save_rub") or 0) > 0:
                    lines = [f"🧾 Налог за {year} (брокерский счёт): после отмеченных продаж к уплате останется ≈{_fmt_rub(rem_pay)} ₽, новых продаж по плану нет."]
                else:
                    lines = [f"🧾 Налог за {year} (брокерский счёт): отмеченные продажи учтены, дополнительных продаж по плану нет."]
            elif plan.get("cost_unknown"):
                lines = [_no_cost_text(year, accrued, last_ddmm, deadline=False)]
            else:
                lines = [f"🧾 Налог за {year} ≈{accrued} ₽, но подходящих бумаг в минусе для зачёта сейчас нет."]
        else:
            accrued = _fmt_rub(float(report.get("tax_accrued_rub") or 0.0))
            save = _fmt_rub(float((plan or {}).get("est_net_save_rub") or 0.0))
            lines = [
                f"🧾 Налог за {year} (брокерский счёт): по отчёту ВТБ начислено {accrued} ₽.",
                f"План зачёта убытков уже на сайте (чистая экономия ≈{save} ₽). Успеть до {last_ddmm}.",
            ]
    else:
        lines = [
            f"🧾 Налог за {year} (брокерский счёт). Загрузите сводный налоговый отчёт ВТБ (.xlsx) на сайт — "
            f"построю конкретный план действий по портфелю.",
            f"Если налог больше нуля, бумаги в минусе можно продать и сразу купить обратно: убыток уменьшит налог. "
            f"Успеть до {last_ddmm}.",
        ]
    if losers:
        ddmm = _snapshot_ddmm(snapshot_date)
        prefix = f"В минусе от цены входа (снимок {ddmm}): " if ddmm else "Сильнее всего подешевели с начала года: "
        lines.append(prefix + ", ".join(
            f"{r['name']} {r['pct']:+.0f}% (≈{_fmt_rub(r['loss_rub'])} ₽)" for r in losers[:MAX_LIST]) + ".")
    lines.append("Подробно — на сайте, «Налоги».")
    return "\n".join(lines)


def deadline_text(
    year: int,
    has_report: bool = False,
    plan: dict[str, Any] | None = None,
    report: dict[str, Any] | None = None,
) -> str:
    last_ddmm = _fmt(last_sale_day(year))
    if plan is not None and plan.get("needed") and (plan.get("est_net_save_rub") or 0) > 0:
        save = _fmt_rub(float(plan["est_net_save_rub"]))
        return (f"🧾 Последний день продать бумаги в минусе по плану зачёта убытков за {year} "
                f"(ориентир экономии ≈{save} ₽): {last_ddmm}.")
    if (has_report or plan is not None) and plan is not None and plan.get("needed") and not plan.get("items"):
        tax_val = float((report or {}).get("tax_accrued_rub") or plan.get("tax_accrued_rub") or 0.0)
        accrued = _fmt_rub(tax_val)
        if plan.get("done_items"):
            rem_pay = float(plan.get("pay_after_rub") or 0.0)
            if rem_pay > 0 and (plan.get("done_tax_save_rub") or 0) > 0:
                return (f"🧾 Последний день продажи в убыток: {last_ddmm}. "
                        f"После отмеченных продаж налог ≈{_fmt_rub(rem_pay)} ₽, новых продаж по плану нет.")
            return (f"🧾 Последний день продажи в убыток: {last_ddmm}. "
                    "Отмеченные продажи уже учтены — дополнительных продаж не требуется.")
        if plan.get("cost_unknown"):
            return _no_cost_text(year, accrued, last_ddmm, deadline=True)
        return (f"🧾 Последний день продажи в убыток: {last_ddmm}. "
                f"По загруженному отчёту налог ≈{accrued} ₽, но подходящих бумаг в минусе не найдено.")
    if has_report and (plan is None or not plan.get("needed")):
        return f"🧾 Налог за {year} по загруженному отчёту ВТБ уже 0 ₽ — продавать бумаги в минусе до {last_ddmm} не нужно."
    return (f"🧾 Последний день продать бумаги в минусе, чтобы уменьшить налог за {year}: "
            f"{last_ddmm}. Загрузите сводный налоговый отчёт ВТБ (.xlsx) на сайт — "
            "если в ВТБ налог за год 0 ₽, ничего делать не нужно.")


def mark_wash_done(
    year: int,
    key: str,
    *,
    done: bool = True,
    name: str = "",
    loss_rub: float = 0.0,
    applied_loss_rub: float | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Отмечает или снимает отметку выполнения продажи с откупом по бумаге в плане налога."""
    clean_key = str(key or "").strip().upper()
    if not clean_key:
        raise ValueError("Не указан идентификатор бумаги (ISIN/SECID)")
    year_s = str(int(year))
    when = now or datetime.now(mh.MOSCOW_TZ)
    stamp = when.isoformat(timespec="seconds")
    holder: dict[str, Any] = {}
    execution = None
    if done:
        loss_val = _loss_amount(loss_rub)
        requested = None if applied_loss_rub is None else _loss_amount(applied_loss_rub)
        if is_versioned_wash_key(clean_key):
            view = panel(when.date()) if when.year == year else None
            plan = (view or {}).get("plan") or {}
            execution = next(
                (row for row in plan.get("items", []) if row["action"] == "wash" and row["key"] == clean_key),
                None,
            )

    def _mutate(cur: Any) -> tuple[dict[str, Any], bool]:
        state = dict(cur) if isinstance(cur, dict) else {}
        ys = dict(state.get(year_s) or {}) if isinstance(state.get(year_s), dict) else {}
        dw = dict(ys.get("done_wash") or {}) if isinstance(ys.get("done_wash"), dict) else {}
        if done and is_versioned_wash_key(clean_key):
            if clean_key in dw:
                holder["done_wash"] = dw
                return state, False
            if execution is None or any(
                entry.get("version") == 1
                and entry.get("account_id") == execution["account_id"]
                and entry.get("isin") == execution["isin"]
                for entry in dw.values() if isinstance(entry, dict)
            ):
                raise StaleWashPlanError("План изменился. Обновите страницу и проверьте строку.")
            cap = execution["applied_loss_rub"]
            dw[clean_key] = {
                "version": 1,
                "name": execution["name"],
                "isin": execution["isin"],
                "secid": execution["secid"],
                "account_id": execution["account_id"],
                "quantity": execution["sell_qty"],
                "loss_rub": execution["executed_loss_rub"],
                "applied_loss_rub": cap if requested is None else min(cap, requested),
                "done_at": stamp,
            }
        elif done:
            dw[clean_key] = {
                "name": str(name or clean_key).strip(),
                "loss_rub": loss_val,
                "applied_loss_rub": loss_val if requested is None else min(loss_val, requested),
                "done_at": stamp,
            }
        else:
            dw.pop(clean_key, None)
        ys["done_wash"] = dw
        state[year_s] = ys
        holder["done_wash"] = dw
        return state, True

    db.update_state(STATE_KEY, _mutate, default={})
    return {"year": int(year), "key": clean_key, "done": bool(done), "done_wash": holder["done_wash"]}


def drop_cached_entry_losers(year: int | None = None) -> None:
    """Снимок цены входа снят: кэш утреннего плана по нему больше не план. Пометки «уже отправили» сохраняются."""
    year_s = str(year or datetime.now(mh.MOSCOW_TZ).year)

    def _mutate(cur: Any) -> tuple[Any, bool]:
        if not isinstance(cur, dict):
            return cur, False
        ys = cur.get(year_s)
        if not isinstance(ys, dict) or ys.get("source") != "snapshot":
            return cur, False
        fresh = dict(ys)
        fresh.pop("losers", None)
        fresh.pop("snapshot_date", None)
        fresh["source"] = "cleared"
        nxt = dict(cur)
        nxt[year_s] = fresh
        return nxt, True

    db.update_state(STATE_KEY, _mutate, default={})


def panel(
    today: date | None = None,
    *,
    cards: dict[str, dict[str, Any]] | None = None,
    excess_ofz_isins: set[str] | None = None,
    buy_blocked=None,
) -> dict[str, Any] | None:
    """Карточка на сайте: показывается в декабре. Без сети — снимок цен входа или то, что уже посчитал run()."""
    today = today or datetime.now(mh.MOSCOW_TZ).date()
    if today.month != 12:
        return None
    st = (db.get_state(STATE_KEY) or {}).get(str(today.year), {})
    try:
        snap = losers_from_snapshot(today.year, allow_net=False)
    except Exception:  # noqa: BLE001
        snap = None
    snap_live = snap is not None
    if snap is not None:
        losers, as_of = snap
        res: dict[str, Any] = {
            "year": today.year,
            "last_sale": _fmt(last_sale_day(today.year)),
            "losers": losers,
            "checked_at": st.get("checked_at") or as_of,
            "source": "snapshot",
            "snapshot_date": _snapshot_ddmm(as_of),
        }
    else:
        # Кэш run() может ещё говорить source=snapshot после того, как загрузка отчёта сняла сам снимок.
        cached_source = st.get("source", "ytd")
        stale_snapshot = cached_source == "snapshot"
        res = {
            "year": today.year,
            "last_sale": _fmt(last_sale_day(today.year)),
            "losers": [] if stale_snapshot else st.get("losers", []),
            "checked_at": st.get("checked_at"),
            "source": "cleared" if stale_snapshot else cached_source,
            "snapshot_date": None if stale_snapshot else _snapshot_ddmm(st.get("snapshot_date")),
        }
    raw_reports = db.get_state(TAX_REPORT_KEY)
    report = raw_reports.get(str(today.year)) if isinstance(raw_reports, dict) else None
    if isinstance(report, dict):
        report_view = dict(report)
        report_view["period_end_ddmm"] = _snapshot_ddmm(report.get("period_end"))
        res["report"] = report_view
        # План только по живому снимку цен входа, не по YTD и не по кэшу после снятия снимка.
        plan_losers = res["losers"] if snap_live else []
        regime, active_rally, ldv_marks, excess_ofz = _plan_context(
            today.isoformat(), cards=cards, excess_ofz_isins=excess_ofz_isins,
        )
        if buy_blocked is None and signal_guard.snapshot and plan_losers:
            buy_blocked = signal_guard.snapshot(before_tax=True).blocked
        res["plan"] = build_action_plan(
            report_view, plan_losers, buy_blocked=buy_blocked, regime=regime, active_div_rally=active_rally,
            ldv_marks=ldv_marks, excess_ofz_isins=excess_ofz,
            done_wash=st.get("done_wash") if isinstance(st.get("done_wash"), dict) else None,
        )
        res["plan"]["cost_unknown"] = not snap_live
    return res


def run(today: date | None = None) -> dict[str, Any]:
    today = today or datetime.now(mh.MOSCOW_TZ).date()
    result: dict[str, Any] = {"sent": []}
    if today.month != 12 or not is_trading_day(today):
        return result
    state = db.get_state(STATE_KEY) or {}
    ys = state.setdefault(str(today.year), {"sent": []})
    ys.setdefault("sent", [])
    if today >= first_reminder_day(today.year) and today <= last_sale_day(today.year):
        try:
            snap = losers_from_snapshot(today.year)
            if snap is not None:
                ys["losers"], as_of = snap
                ys["source"] = "snapshot"
                ys["snapshot_date"] = as_of
            else:
                ys["losers"] = losers_since_new_year(today.year)
                ys["source"] = "ytd"
                ys.pop("snapshot_date", None)
            ys["checked_at"] = today.isoformat()
        except Exception as exc:  # noqa: BLE001 — список только подсказка, напоминание важнее
            print(f"[tax_december] список бумаг в минусе не посчитался: {exc}")
            ys.setdefault("losers", [])
        raw_reports = db.get_state(TAX_REPORT_KEY)
        report = raw_reports.get(str(today.year)) if isinstance(raw_reports, dict) else None
        has_report = isinstance(report, dict)
        plan_losers = (ys.get("losers") or []) if ys.get("source") == "snapshot" else []
        regime, active_rally, ldv_marks, excess_ofz = _plan_context(today.isoformat())
        plan = (
            build_action_plan(
                report, plan_losers, regime=regime, active_div_rally=active_rally,
                buy_blocked=signal_guard.snapshot(before_tax=True).blocked if signal_guard.snapshot and plan_losers else None,
                ldv_marks=ldv_marks, excess_ofz_isins=excess_ofz,
                done_wash=ys.get("done_wash") if isinstance(ys.get("done_wash"), dict) else None,
            )
            if has_report else None
        )
        if plan is not None:
            plan["cost_unknown"] = ys.get("source") != "snapshot"
        if "first" not in ys["sent"]:
            if send_telegram_text(first_text(
                today.year, ys["losers"], ys.get("snapshot_date"), report=report, plan=plan,
            )):
                ys["sent"].append("first")
                result["sent"].append("first")
        # второе — в другой день, не следом за первым (если агент стоял и первое ушло поздно)
        elif today >= deadline_reminder_day(today.year) and "deadline" not in ys["sent"]:
            if send_telegram_text(deadline_text(today.year, has_report=has_report, plan=plan, report=report)):
                ys["sent"].append("deadline")
                result["sent"].append("deadline")
    yr_k = str(today.year)

    def _merge_tax_state(cur: Any) -> dict[str, Any]:
        root = dict(cur) if isinstance(cur, dict) else {}
        cur_y = root.get(yr_k) if isinstance(root.get(yr_k), dict) else {}
        merged_y = {**cur_y, **ys}
        if isinstance(cur_y.get("done_wash"), dict):
            merged_y["done_wash"] = cur_y["done_wash"]
        root[yr_k] = merged_y
        return root, True

    db.update_state(STATE_KEY, _merge_tax_state)
    print(f"[tax_december] {today}: отправлено {result['sent'] or 'ничего'}")
    return result
