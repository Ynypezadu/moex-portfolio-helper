"""«Мои сделки»: идеи, по которым пользователь вошёл в рынок.

С 13.11.2026 цифры вбивать не нужно (docs/protocols/assumed-trades.md): по сигналу с моментом входа
(дивидендное ралли, включение в индекс, тезис недели) сделка открывается сама как предположение,
по остальным идеям — одним нажатием «Принял». Количество — из совета, цена — биржевая на момент сигнала;
следующий загруженный отчёт ВТБ подтверждает или исправляет запись (assumed.reconcile).
Агент дважды в день следит за сделкой: сколько заработано, что сделал рынок, не пора ли выходить.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timezone
from typing import Any

import assumed
import benefit_book
import calendar_utils as cu
import db
import learning
from moex_client import get_index_value, get_market_data
from tg_notifier import send_telegram_text

STOP_LOSS_PCT = 5.0  # сделка ушла против нас на столько — подсказываем подумать о выходе
STOP_LIMIT_GAP_PCT = 1.0   # цена исполнения стоп-заявки на 1% дальше цены срабатывания (15.11.2026)
# Сумма одного эксперимента по умолчанию (решение пользователя 11.11): ~10 тыс. ₽, штуки в сигнале считаем от неё
EXPERIMENT_RUB = 10_000
DEFAULT_NOMINAL = 1000.0  # номинал облигации, если биржа его не сообщила
_TARGET_PCT_RE = re.compile(r"\(\s*([+\-−]?\d+(?:[.,]\d+)?)\s*%\s*\)")


def _target_pct(target: str | None) -> float | None:
    """Ориентир идеи в процентах, если он записан как «108 ₽ (−7,5%)»."""
    m = _TARGET_PCT_RE.search(target or "")
    if not m:
        return None
    return abs(float(m.group(1).replace("−", "-").replace(",", ".")))


def _live_price(item: dict[str, Any]) -> float | None:
    md = get_market_data(item.get("isin") or "", cached_secid=item.get("secid"), sec_type=item.get("sec_type"))
    return md.get("live_price") if md else None


def unit_cost(sec_type: str | None, price: float, nominal: float | None) -> float:
    """Стоимость одной бумаги в рублях: цена облигации — в процентах от номинала."""
    if sec_type in ("bond", "eurobond"):
        return price / 100 * (nominal or DEFAULT_NOMINAL)
    return price


def _fmt_price(price: float, step: float | None = None) -> str:
    digits = 4 if price < 1 else 3 if price < 10 else 2 if price < 1000 else 1
    if step:
        digits = max(digits, len(f"{step:.10f}".rstrip("0").split(".")[1]))
    return f"{price:.{digits}f}".rstrip("0").rstrip(".").replace(".", ",")


def stop_price(price: float, direction: int, stop_pct: float | None = None) -> float:
    """Цена стоп-заявки: −5% от входа для покупки, +5% для шорта (или свой процент сделки)."""
    pct = stop_pct or STOP_LOSS_PCT
    return price * (1 - pct / 100) if direction > 0 else price * (1 + pct / 100)


def experiment_quantity(unit_rub: float, lot: int | None = None) -> int:
    """Сколько бумаг на EXPERIMENT_RUB: ближайшее целое число лотов, но не меньше одного лота."""
    lot = lot or 1
    lots = max(1, round(EXPERIMENT_RUB / (unit_rub * lot))) if unit_rub > 0 else 1
    return lots * lot


def safety_lines(price: float, direction: int, sec_type: str | None = "stock", secid: str | None = None,
                 lot: int | None = None, nominal: float | None = None) -> list[str]:
    """Две строки для сигнала «купить» / «шорт»: штук на 10 тыс. ₽ и стоп-заявка в ВТБ (предохранитель).
    Лот и шаг цены спрашиваем у биржи; не ответила — считаем поштучно и просим проверить лот."""
    import moex_client  # через модуль: тесты подменяют get_lot_info
    is_bond = sec_type in ("bond", "eurobond")
    step = None
    if secid and not is_bond:
        try:
            info = moex_client.get_lot_info(secid, sec_type) or {}
        except Exception as exc:  # noqa: BLE001  биржа не ответила — сигнал всё равно должен уйти
            print(f"[trades] лот {secid}: {exc}")
            info = {}
        lot = lot or (int(info["lot"]) if info.get("lot") else None)
        step = info.get("step")
    unit = unit_cost(sec_type, price, nominal)
    qty = experiment_quantity(unit, 1 if is_bond else lot)
    lot_note = "" if lot or is_bond else "; проверьте лот"
    stop = stop_price(price, direction)
    if step:
        stop = round(round(stop / step) * step, 10)  # заявку с ценой не по шагу биржа не примет
    unit_txt = "% номинала" if is_bond else " ₽"
    # Цена исполнения — на STOP_LIMIT_GAP_PCT дальше цены срабатывания (покупка: ниже, шорт: выше), по шагу цены
    limit = stop * (1 - STOP_LIMIT_GAP_PCT / 100) if direction > 0 else stop * (1 + STOP_LIMIT_GAP_PCT / 100)
    if step:
        limit = round(round(limit / step) * step, 10)
    bound = "не ниже" if direction > 0 else "не выше"
    return [
        f"💵 На {EXPERIMENT_RUB // 1000} тыс. ₽: {qty:,} шт. (≈{qty * unit:,.0f} ₽{lot_note})".replace(",", " "),
        f"🛡 Стоп-заявка: {_fmt_price(stop, step)}{unit_txt} (исполнить {bound} {_fmt_price(limit, step)})",
    ]


def _bond_face(item: dict[str, Any]) -> tuple[float | None, str]:
    """Номинал облигации и его валюта."""
    try:
        md = get_market_data(item.get("isin") or "", cached_secid=item.get("secid"), sec_type=item.get("sec_type")) or {}
    except Exception as exc:  # noqa: BLE001
        print(f"[trades] nominal failed for {item.get('isin')}: {exc}")
        md = {}
    return md.get("facevalue"), (md.get("faceunit") or "RUB").upper()


def _amount_rub(item: dict[str, Any], price: float, quantity: float | None) -> float | None:
    """Сумма сделки в рублях. У облигации в юанях или долларах номинал не в рублях: сумму не считаем,
    результат остаётся в процентах."""
    if not quantity:
        return None
    if item.get("sec_type") not in ("bond", "eurobond"):
        return quantity * price
    nominal, currency = _bond_face(item)
    if currency not in ("RUB", "RUR", "SUR"):
        return None
    return quantity * unit_cost(item.get("sec_type"), price, nominal)


def _mark_manual(trade: dict[str, Any], **extra: Any) -> None:
    """Пользователь вписал цифры сам — запись становится настоящей («не покупал» так не отменяется)."""
    if assumed.basis_of(trade) in ("assumed", "unclear", "not_seen", "confirmed"):
        # Вход теперь настоящий (и для подтверждённой отчётом: цифры пользователя сверка больше не правит), а выход закрытой записи агент придумал сам (цена сигнала или последняя биржевая):
        # настоящим его не считаем, пока пользователь не впишет цену продажи или не нажмёт «Не продавал»
        if trade.get("status") == "closed" and trade.get("exit_basis") not in ("manual", "confirmed"):
            extra = {**extra, "exit_basis": "unclear"}
        db.set_trade_fields(trade["id"], basis="manual", note=None, **extra)
    elif extra:
        db.set_trade_fields(trade["id"], **extra)


def set_size(trade_id: int, quantity: float | None) -> dict[str, Any] | None:
    """Записывает количество бумаг; сумму считаем сами."""
    trade = db.get_trade(trade_id)
    if not trade:
        return None
    db.set_trade_size(trade_id, quantity, _amount_rub(trade, trade["entry_price"], quantity))
    _mark_manual(trade)
    return view(db.get_trade(trade_id))


def set_entry(trade_id: int, price: float) -> dict[str, Any] | None:
    """Цена, по которой пользователь на самом деле купил (из ВТБ). Сумму пересчитываем."""
    trade = db.get_trade(trade_id)
    if not trade:
        return None
    db.set_trade_entry(trade_id, price, _amount_rub(trade, price, trade.get("quantity")))
    # Подсказки «ушла против» и «ориентир» считались от старой цены — пусть посчитаются заново
    kept = [k for k in (trade.get("alerts_sent") or "").split(",") if k and k not in ("stop", "target")]
    db.update_trade_mark(trade_id, trade.get("last_price") or price, None, ",".join(kept))
    _mark_manual(trade, price_src="manual")
    return view(db.get_trade(trade_id))


def set_exit(trade_id: int, price: float) -> dict[str, Any] | None:
    """Цена, по которой пользователь на самом деле продал (только у закрытой сделки)."""
    if not db.set_trade_exit(trade_id, price):
        return None
    db.set_trade_fields(trade_id, exit_basis="manual", exit_price_src="manual")
    return view(db.get_trade(trade_id))


def advised_quantity(idea: dict[str, Any], price: float) -> float | None:
    """Сколько бумаг в совете: то же число «на 10 тыс. ₽», что в сообщении. Нет номинала в рублях — None."""
    is_bond = idea.get("sec_type") in ("bond", "eurobond")
    if is_bond:
        nominal, currency = _bond_face(idea)
        if currency not in ("RUB", "RUR", "SUR"):
            return None
        return float(experiment_quantity(unit_cost(idea.get("sec_type"), price, nominal), 1))
    import moex_client  # через модуль: тесты подменяют get_lot_info
    lot = None
    if idea.get("secid"):
        try:
            lot = (moex_client.get_lot_info(idea["secid"], idea.get("sec_type")) or {}).get("lot")
        except Exception as exc:  # noqa: BLE001
            print(f"[trades] лот {idea.get('secid')}: {exc}")
    return float(experiment_quantity(price, int(lot) if lot else None))


def open_from_idea(idea_id: int, quantity: float | None = None, price: float | None = None,
                   advised: float | None = None) -> int | None:
    """Открывает сделку по идее рынка. Информационные идеи сделкой не становятся.
    Количество не указано — сделка-предположение (basis='assumed'): штуки из совета, правду покажет портфель.
    Количество вписано руками — настоящая (basis='manual').
    Тезис недели — та же идея рынка с сигналом weekly_thesis: у сделки свой стоп (stop_pct), а «срок вышел»
    и «тезис не сбылся» шлёт сам weekly_thesis (по торговым дням биржи), поэтому общая подсказка о сроке заглушена."""
    idea = db.get_idea(idea_id)
    if not idea or idea.get("source_type") != "market_idea":
        return None
    direction = learning.direction_from_action(idea.get("action"))
    if direction == 0:
        return None
    old = next((t for t in db.get_trades() if t.get("idea_id") == idea_id), None)
    if old:
        # «Принял» после «Не покупал» (или после «не видно в портфеле») — возвращаем предположение
        if assumed.basis_of(old) in ("declined", "not_seen") and not old.get("exit_basis"):
            db.set_trade_fields(old["id"], basis="assumed", status="open", exit_price=None, closed_at=None, note=None)
        elif assumed.basis_of(old) != "assumed":
            return None
        if quantity:
            set_size(old["id"], quantity)   # вписал штуки сам — запись становится настоящей
        return old["id"]
    if not price:
        try:
            price = _live_price(idea)
        except Exception as exc:  # noqa: BLE001
            print(f"[trades] live price failed for {idea.get('isin')}: {exc}")
            price = None
    price = price or idea.get("entry_price")
    if not price:
        return None
    benchmark = idea.get("benchmark") or ("RGBITR" if idea.get("sec_type") in ("bond", "eurobond") else "IMOEX")
    basis = "manual" if quantity else "assumed"
    if not quantity:
        try:
            advised = advised or advised_quantity(idea, float(price))
        except Exception as exc:  # noqa: BLE001
            print(f"[trades] штуки по совету {idea.get('secid')}: {exc}")
        quantity = advised
    amount_rub = _amount_rub(idea, float(price), quantity)
    stop_pct = None
    if idea.get("signal_type") == "weekly_thesis":
        import weekly_thesis
        stop_pct = weekly_thesis.stop_pct_for_idea(idea_id)
    broker_id = db.get_primary_broker_account_id()
    item = {
        "isin": idea.get("isin") or idea.get("ticker_or_isin"),
        "secid": idea.get("secid"),
        "account_id": broker_id,
    }
    trade_id = db.open_trade({
        "account_id": broker_id,
        "idea_id": idea_id,
        "isin": item["isin"],
        "secid": idea.get("secid"),
        "sec_type": idea.get("sec_type"),
        "name": idea.get("name") or idea.get("ticker_or_isin"),
        "direction": direction,
        "entry_price": float(price),
        "benchmark": benchmark,
        "bench_entry": get_index_value(benchmark),
        "target_pct": _target_pct(idea.get("target")),
        "horizon_days": idea.get("horizon_days") or learning.parse_horizon_days(idea.get("horizon")),
        "quantity": quantity,
        "amount_rub": amount_rub,
        "stop_pct": stop_pct,
        "basis": basis,
        # Сколько «своей» бумаги было до совета на БС (без купленного по прежним сигналам; аудит F8)
        "base_qty": assumed.held_now(item, account_id=broker_id)
                    - direction * assumed.held_by_records(item, direction, account_id=broker_id),
        "advised_qty": advised,
        "price_src": "signal",
    })
    if trade_id and idea.get("signal_type") == "weekly_thesis":
        db.update_trade_mark(trade_id, float(price), get_index_value(benchmark), "horizon")
    return trade_id


# Сигналы с моментом входа: сделка-предположение открывается сама, без нажатия (только покупка — шорт всегда по кнопке)
AUTO_SIGNALS = ("div_rally", "imoex_inclusion", "weekly_thesis")


def assume_from_signal(idea_id: int | None, price: float | None = None, advised: float | None = None) -> int | None:
    """Сигнал «купить» ушёл — считаем, что пользователь последовал. Ошибка не должна мешать самому сигналу.
    price — цена из самого сигнала (чтобы запись совпала с сообщением и не ходить на биржу второй раз)."""
    if not idea_id:
        return None
    try:
        idea = db.get_idea(idea_id) or {}
        if idea.get("signal_type") not in AUTO_SIGNALS or learning.direction_from_action(idea.get("action")) <= 0:
            return None
        return open_from_idea(idea_id, price=price, advised=advised)
    except Exception as exc:  # noqa: BLE001
        print(f"[trades] предположение по идее {idea_id} не открылось: {exc}")
        return None


def trade_for_idea(idea_id: int | None) -> dict[str, Any] | None:
    return next((t for t in db.get_trades() if idea_id and t.get("idea_id") == idea_id), None)


def entry_state(idea_id: int | None) -> str | None:
    """Что известно о входе по идее: 'real' | 'assumed' | 'not_seen' | 'declined' | 'unclear' | None (сделки нет)."""
    t = trade_for_idea(idea_id)
    if not t:
        return None
    basis = assumed.basis_of(t)
    return "real" if basis in assumed.REAL else basis


def assume_exit(idea_id: int | None) -> bool:
    """Сигнал «продать / откупить» ушёл — считаем, что пользователь вышел; портфель подтвердит или вернёт сделку.
    Сделку, вписанную руками (manual), сигнал не закрывает: сверка такие записи не трогает, и пометка
    «выход ждёт отчёта» осталась бы навсегда — пользователь закрывает её сам, как раньше."""
    t = trade_for_idea(idea_id)
    if not t or assumed.basis_of(t) in ("manual", "declined", "unclear") or t.get("exit_basis"):
        return False
    if t["status"] != "open" and assumed.basis_of(t) != "not_seen":
        return False
    try:
        price = _live_price(t)
    except Exception as exc:  # noqa: BLE001
        print(f"[trades] live price failed for {t.get('isin')}: {exc}")
        price = None
    price = price or t.get("last_price") or t["entry_price"]
    if t["status"] == "open":
        db.close_trade(t["id"], price, get_index_value(t.get("benchmark") or "IMOEX"))
        return db.set_trade_fields(t["id"], exit_basis="assumed", exit_price_src="signal")
    return db.set_trade_fields(
        t["id"],
        exit_price=price,
        closed_at=datetime.now(timezone.utc).isoformat(),
        exit_basis="assumed",
        exit_price_src="signal",
    )


def decline(trade_id: int) -> bool:
    """«Не покупал»: предположение снимается сразу, сообщений по сделке больше нет."""
    t = db.get_trade(trade_id)
    if not t or assumed.basis_of(t) not in ("assumed", "not_seen", "unclear"):
        return False
    return db.set_trade_fields(trade_id, basis="declined", status="closed",
                               exit_price=t.get("exit_price") or t.get("last_price") or t["entry_price"],
                               closed_at=t.get("closed_at") or db._now(), exit_basis=None, note=None)


def decline_by_idea(idea_id: int) -> bool:
    t = trade_for_idea(idea_id)
    return bool(t and decline(t["id"]))


def not_sold(trade_id: int) -> bool:
    """«Не продавал»: выход был предположением — сделка снова открыта."""
    t = db.get_trade(trade_id)
    if not t or t.get("exit_basis") not in ("assumed", "unclear") or assumed.basis_of(t) in ("declined", "not_seen"):
        return False
    return db.set_trade_fields(trade_id, status="open", exit_price=None, closed_at=None, exit_basis=None,
                               exit_price_src=None, note=None)


def _days_held(trade: dict[str, Any]) -> int:
    opened = datetime.fromisoformat(trade["opened_at"])
    end = datetime.fromisoformat(trade["closed_at"]) if trade.get("closed_at") else datetime.now(timezone.utc)
    return max(0, (end - opened).days)


def view(trade: dict[str, Any], annual_yield_pct: float | None = None) -> dict[str, Any]:
    """Сделка для показа: результат, рынок, срок, сравнение с облигациями."""
    days = _days_held(trade)
    price = trade.get("exit_price") or trade.get("last_price") or trade["entry_price"]
    result = trade["direction"] * (price / trade["entry_price"] - 1) * 100
    if trade["direction"] < 0 and trade.get("sec_type") == "stock":
        result -= learning.SHORT_BORROW_ANNUAL_PCT * days / 365  # плата брокеру за шорт
    market = None
    if trade.get("bench_entry") and trade.get("last_bench"):
        market = (trade["last_bench"] / trade["bench_entry"] - 1) * 100
    horizon = trade.get("horizon_days")
    days_left = None
    if horizon:
        opened = date.fromisoformat(assumed.msk_day(trade["opened_at"]))
        observed = date.fromisoformat(assumed.msk_day(trade["closed_at"])) if trade.get("closed_at") else cu.today_msk()
        days_left = max(0, (cu.add_trading_days(opened, int(horizon)) - observed).days)
    net = benefit_book.trade_result_pct(trade, days)
    net = result if net is None else net
    return {
        **trade,
        "price_now": price,
        "exit_price_estimated": trade.get("exit_price_src") == "estimated",
        "days": days,
        "result_pct": net,
        "result_before_commission_pct": result,
        "result_rub": trade["amount_rub"] * net / 100 if trade.get("amount_rub") else None,
        "market_pct": market,
        "bonds_pct": (annual_yield_pct or 0) * days / 365 if annual_yield_pct else None,
        "days_left": days_left,
    }


def summary(views: list[dict[str, Any]]) -> dict[str, Any]:
    """Итог по закрытым сделкам: заработал ли пользователь больше, чем дали бы облигации."""
    # Только настоящие сделки: вход подтверждён портфелем или вписан руками, выход не предположение
    closed = [v for v in views if v["status"] == "closed" and assumed.is_real(v)
              and v.get("exit_basis") not in ("assumed", "unclear")]
    if not closed:
        return {"closed": 0}
    avg = sum(v["result_pct"] for v in closed) / len(closed)
    bonds = [v["bonds_pct"] for v in closed if v.get("bonds_pct") is not None]
    return {
        "closed": len(closed),
        "wins": sum(1 for v in closed if v["result_pct"] > 0),
        "avg_result_pct": avg,
        "avg_bonds_pct": sum(bonds) / len(bonds) if bonds else None,
    }


def _alerts_for(v: dict[str, Any]) -> list[tuple[str, str]]:
    """Подсказки по открытой сделке: (ключ, текст). Каждая отправляется один раз."""
    name, result = v["name"], v.get("result_before_commission_pct", v["result_pct"])
    if assumed.basis_of(v) == "assumed":
        # Портфель ещё не подтвердил покупку — не пугаем продажей бумаги, которой может не быть
        name += " (если купили по сигналу)" if v["direction"] > 0 else " (если открыли шорт)"
    alerts: list[tuple[str, str]] = []
    if result <= -(v.get("stop_pct") or STOP_LOSS_PCT):
        alerts.append(("stop", f"⚠️ {name}: сделка ушла против вас на {result:+.1f}%. Подумайте о выходе, чтобы не потерять больше."))
    if v.get("target_pct") and result >= v["target_pct"]:
        alerts.append(("target", f"🎯 {name}: достигнут ориентир идеи ({result:+.1f}%). Можно фиксировать результат."))
    if v.get("days_left") == 0 and v.get("horizon_days"):
        alerts.append(("horizon", f"⏰ {name}: срок идеи вышел, результат {result:+.1f}%. Решите — закрыть или держать дальше."))
    return alerts


def refresh_open_trades() -> int:
    """Обновляет цены открытых сделок и шлёт подсказки в Telegram. Возвращает число подсказок."""
    sent_count = 0
    bench_now: dict[str, float | None] = {}
    for trade in db.get_trades("open"):
        if db.archived_instrument(trade):
            continue
        try:
            price = _live_price(trade)
        except Exception as exc:  # noqa: BLE001
            print(f"[trades] live price failed for {trade.get('isin')}: {exc}")
            continue
        if not price:
            continue
        bench = trade.get("benchmark") or "IMOEX"
        if bench not in bench_now:
            bench_now[bench] = get_index_value(bench)
        trade.update(last_price=price, last_bench=bench_now[bench] or trade.get("last_bench"))

        sent = set(filter(None, (trade.get("alerts_sent") or "").split(",")))
        for key, text in _alerts_for(view(trade)):
            if key in sent:
                continue
            if send_telegram_text(text):
                sent.add(key)
                sent_count += 1
        db.update_trade_mark(trade["id"], price, bench_now[bench], ",".join(sorted(sent)))
    return sent_count


def close_stale_manual_trades(now: datetime | None = None, max_age_days: int = 30) -> int:
    """Закрывает открытые ручные сделки старше max_age_days по последней цене или по цене входа.
    Откат на цену входа помечается exit_price_src='entry', последняя рыночная — 'market'."""
    ref = now or datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    closed = 0
    for trade in db.get_trades("open"):
        if trade.get("basis") != "manual":
            continue
        raw_opened = trade.get("opened_at")
        if not raw_opened:
            continue
        try:
            opened = datetime.fromisoformat(str(raw_opened))
        except ValueError:
            continue
        if opened.tzinfo is None:
            opened = opened.replace(tzinfo=timezone.utc)
        if (ref - opened).days <= max_age_days:
            continue
        market_price = trade.get("last_price")
        if market_price is None or market_price <= 0:
            exit_price = trade.get("entry_price")
            price_src = "entry"
        else:
            exit_price = market_price
            price_src = "market"
        if exit_price is None or exit_price <= 0:
            continue
        if db.close_trade(trade["id"], float(exit_price), trade.get("last_bench")):
            db.set_trade_fields(trade["id"], exit_basis="manual", exit_price_src=price_src)
            closed += 1
    return closed


def close(trade_id: int, price: float | None = None) -> dict[str, Any] | None:
    """Закрывает сделку по цене пользователя, а если её нет — по текущей цене биржи."""
    trade = db.get_trade(trade_id)
    if not trade or trade["status"] != "open":
        return None
    if price:
        db.close_trade(trade_id, price, get_index_value(trade.get("benchmark") or "IMOEX"))
        db.set_trade_fields(trade_id, exit_basis="manual", exit_price_src="manual")
        return view(db.get_trade(trade_id))
    try:
        price = _live_price(trade)
    except Exception as exc:  # noqa: BLE001
        print(f"[trades] live price failed for {trade.get('isin')}: {exc}")
        price = None
    price = price or trade.get("last_price") or trade["entry_price"]
    db.close_trade(trade_id, price, get_index_value(trade.get("benchmark") or "IMOEX"))
    # «Закрыл» без цены: вышел — со слов пользователя, цена — биржевая. У сделки, подтверждённой портфелем,
    # портфель уточнит; сделку, вписанную руками, сверка не трогает — выход сразу настоящий
    db.set_trade_fields(trade_id, exit_basis="assumed" if assumed.basis_of(trade) == "confirmed" else "manual",
                        exit_price_src="market")
    return view(db.get_trade(trade_id))
