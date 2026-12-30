"""Сделки по умолчанию: «считаю, что пользователь последовал совету, а новый портфель покажет правду».

Описание и все правила: docs/protocols/assumed-trades.md. Коротко:
- у записи о сделке есть основание: manual (вписано руками) / confirmed (подтвердил портфель) — настоящие;
  assumed (предположение), not_seen (портфель не видит — пересматривается), declined (кнопка «Не покупал»),
  unclear (портфель не может ни подтвердить, ни опровергнуть) — в «настоящие деньги» не идут;
- snapshot() снимается ДО перезаписи портфеля отчётом, reconcile() — сразу после;
- сделки из отчёта используются только как подтверждение и источник цены; «нет» решают только остатки;
- записи manual сверка не трогает (исключение: открытая ручная запись закрывается при полном исчезновении
  бумаги, которая была в прошлом отчёте ВТБ).

В Telegram этот модуль ничего не шлёт.
"""
from __future__ import annotations

import json
import math
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

import db

MSK = ZoneInfo("Europe/Moscow")
ISIN_RE = re.compile(r"^[A-Z]{2}[0-9A-Z]{9}[0-9]$")

REAL = ("manual", "confirmed")          # основания, с которыми сделка считается настоящей
WAITING = ("assumed",)
GRACE_DAYS = 2            # «не вижу в портфеле» говорим, только если отчёт минимум на 2 дня позже совета
REVISE_DAYS = 30          # столько дней запись not_seen ещё может подтвердиться следующим отчётом
JUMP_FACTOR = 5           # прибавка больше совета в 5 раз без сделок в отчёте — похоже на сплит/перевод: unclear
NAG_DAYS = 3              # предположение старше 3 дней без нового портфеля — мягко просим отчёт (на сайте)
BOND_NAG_DAYS = 7         # подбор облигаций показывался, а портфелю больше недели
PICK_LOOKBACK_DAYS = 30   # строки подбора старше — в сверку не берём
STATE_LAST = "assumed:last"
STATE_UPLOAD = "assumed:last_upload"
STATE_PENDING = "assumed:pending_before"   # снимок «до» загрузки, сверка по которой ещё не завершилась
PENDING_DAYS = 7
PARTIAL_NOTE = "продано частично"          # запись после частичной продажи докупкой не растёт
# Поля, по которым сверка замечает, что запись изменили, пока она считала (кнопка, сигнал «продать»)
_GUARD = ("basis", "status", "quantity", "entry_price", "exit_basis", "closed_at", "base_qty", "advised_qty")


class _Stale(Exception):
    """Запись изменилась между чтением и записью — решение по ней надо принять заново."""


def _save(t: dict[str, Any], **fields: Any) -> None:
    """Пишет поля сделки, только если запись в базе всё ещё та, по которой принималось решение."""
    if not db.set_trade_fields_if(t["id"], {k: t.get(k) for k in _GUARD}, **fields):
        raise _Stale(t["id"])


def basis_of(row: dict[str, Any]) -> str:
    """Основание записи; старые записи без него — вписаны руками."""
    return row.get("basis") or "manual"


def is_real(trade: dict[str, Any]) -> bool:
    return basis_of(trade) in REAL


def pick_basis(pick: dict[str, Any]) -> str:
    return (pick.get("details") or {}).get("basis") or "manual"


def msk_day(stamp: str | None) -> str | None:
    if not stamp:
        return None
    if len(stamp) <= 10:
        return stamp
    try:
        dt = datetime.fromisoformat(stamp)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(MSK).date().isoformat()
    except ValueError:
        return stamp[:10]


def _days_between(d0: str, d1: str) -> int:
    return (date.fromisoformat(d1) - date.fromisoformat(d0)).days


def _grace_over(d0: str, d1: str) -> bool:
    """Прошла ли отсрочка «не вижу в портфеле»: 2 дня по календарю и хотя бы один будний день после d0
    (совет в пятницу, отчёт за воскресенье — купить ещё было некогда)."""
    a, b = date.fromisoformat(d0), date.fromisoformat(d1)
    work = sum(1 for n in range(1, (b - a).days + 1) if (a + timedelta(days=n)).weekday() < 5)
    return (b - a).days >= GRACE_DAYS and work >= 1


# ---------------------------------------------------------------------------------------------------
# Снимок «до» и поиск ISIN
# ---------------------------------------------------------------------------------------------------

def snapshot(account_id: str | None = None, *, account_type: str | None = None) -> dict[str, Any]:
    """Состояние счёта перед перезаписью портфеля отчётом."""
    with db.get_conn() as conn:
        if account_id:
            pairs = list(conn.execute("SELECT isin, secid FROM portfolio WHERE account_id = ?", (account_id,)))
            acc_row = conn.execute("SELECT account_type, report_date FROM accounts WHERE account_id = ?", (account_id,)).fetchone()
            acc_type = account_type or (acc_row[0] if acc_row else "broker")
            rep_date = acc_row[1] if acc_row else None
            if acc_type == "broker":
                pairs += list(conn.execute("SELECT isin, secid FROM short_positions"))
                if not rep_date:
                    rep_date = (db.get_state("account") or {}).get("report_date")
            tapped = {(r[0] or "").upper() for r in conn.execute(
                "SELECT isin FROM portfolio WHERE account_id = ? AND updated_at LIKE '%#bp'", (account_id,))}
        else:
            pairs = list(conn.execute("SELECT isin, secid FROM portfolio")) + list(conn.execute("SELECT isin, secid FROM short_positions"))
            tapped = {(r[0] or "").upper() for r in conn.execute("SELECT isin FROM portfolio WHERE updated_at LIKE '%#bp'")}
            rep_date = (db.get_state("account") or {}).get("report_date")
        gen = db._portfolio_generation(conn, account_id)
        account_gen = db._account_portfolio_generation(conn, account_id) if account_id else None
        row_global = conn.execute("SELECT value FROM agent_state WHERE key = 'portfolio_generation'").fetchone()
    return {
        "account_id": account_id,
        "tapped_isins": sorted(tapped),
        "generation": gen,
        "account_generation": account_gen,
        "generation_global": json.loads(row_global[0]) if row_global else 0,
        "holdings": db.get_holdings(account_id=account_id),
        "report_date": rep_date,
        "isin_by_secid": {(s or "").upper(): (i or "").upper() for i, s in pairs if i and s},
    }


def _undo_in_snapshot(undo: Any, before: dict[str, Any]) -> bool:
    """Сидит ли отметка «Продал» в снимке «до» по номеру перезаписи. Новые отметки помнят поколение своего
    счёта (generation_scope=account), старые — глобальное: отчёт другого счёта не должен их путать."""
    if not undo:
        return False
    if undo.get("strict_account_generation"):
        generation = before.get("account_generation")
        return undo.get("generation") == (before.get("generation") if generation is None else generation)
    if undo.get("generation_scope") == "account":
        return undo.get("generation") == before.get("generation")
    return undo.get("generation") == before.get("generation_global", before.get("generation"))


def _pending_key(account_id: str | None) -> str:
    return f"{STATE_PENDING}:{account_id}" if account_id else STATE_PENDING


def _has_report_gap(day: str, report: dict[str, Any], prev: str | None = None) -> bool:
    """Есть ли в отчёте непокрытый разрыв после дня события (period_from задан и позже day + GRACE_DAYS)."""
    pf = report.get("period_from")
    if not pf:
        return False
    if prev and pf <= (date.fromisoformat(prev) + timedelta(days=1)).isoformat():
        return False
    return pf > (date.fromisoformat(day) + timedelta(days=GRACE_DAYS)).isoformat()


def begin_upload(today: date | None = None, *, account_id: str | None = None, account_type: str | None = None,
                 file_hash: str | None = None, report_date: str | None = None) -> dict[str, Any]:
    """Снимок «до» для загрузки отчёта. Если прошлая загрузка перезаписала портфель, а сверка не прошла
    (сбой посередине), берём её снимок: свежий уже равен новому портфелю, и покупки по нему не видны."""
    day = (today or datetime.now(MSK).date()).isoformat()
    pending_key = _pending_key(account_id)
    pending = db.get_state(pending_key)
    retry = pending_for_retry(account_id, file_hash=file_hash, report_date=report_date, today=today)
    if retry is not None:
        return retry
    if pending:
        # Сохраняем незавершённый снимок для диагностики перед заменой другим отчётом.
        db.set_state(f"{pending_key}:archived", pending)
    before = snapshot(account_id=account_id, account_type=account_type)
    state: dict[str, Any] = {"at": day, "before": before}
    if file_hash:
        state["file_hash"] = file_hash
    if report_date:
        state["report_date"] = report_date
    db.set_state(pending_key, state)
    return before


def pending_for_retry(account_id: str | None = None, *, file_hash: str | None = None,
                      report_date: str | None = None, today: date | None = None) -> dict[str, Any] | None:
    """Возвращает незавершённый снимок «до» при повторе идентичного отчёта после сбоя reconcile."""
    pending = db.get_state(_pending_key(account_id))
    if not isinstance(pending, dict) or not isinstance(pending.get("before"), dict):
        return None
    before = pending["before"]
    if "holdings" not in before:
        return None
    at_day = pending.get("at")
    if not at_day:
        return None
    day = (today or datetime.now(MSK).date()).isoformat()
    if not (0 <= _days_between(at_day, day) <= PENDING_DAYS):
        key = _pending_key(account_id)
        db.set_state(f"{key}:archived", pending)
        db.set_state(key, None)
        return None
    saved_hash = pending.get("file_hash")
    if saved_hash and (not file_hash or saved_hash != file_hash):
        return None
    saved_date = pending.get("report_date")
    if saved_date and report_date and saved_date != report_date:
        return None
    if not saved_hash and saved_date != report_date:
        return None
    if not saved_hash and not saved_date and file_hash:
        return None
    return {**before, "retry": True}
    saved_date = pending.get("report_date")
    if saved_date and report_date and saved_date != report_date:
        return None
    at_day = pending.get("at")
    if not at_day:
        return None
    day = (today or datetime.now(MSK).date()).isoformat()
    if not (0 <= _days_between(at_day, day) <= PENDING_DAYS):
        return None
    return {**before, "retry": True}


def _network_isin(secid: str) -> str | None:
    try:
        from moex_client import get_security_info
        info = get_security_info(secid, exact_only=True) or {}
        return (info.get("isin") or "").upper() or None
    except Exception as exc:  # noqa: BLE001  биржа не ответила — запись просто не сверяем
        print(f"[assumed] ISIN для {secid} не найден: {exc}")
        return None


def _trade_isin(t: dict[str, Any], before: dict[str, Any], resolve: Callable[[str], str | None]) -> str | None:
    """ISIN бумаги сделки. У сигналов по акциям в записи стоит тикер — переводим."""
    for value in (t.get("isin"), t.get("secid")):
        if value and ISIN_RE.match(value.upper()):
            return value.upper()
    secid = (t.get("secid") or t.get("isin") or "").upper()
    if not secid:
        return None
    return (before.get("isin_by_secid") or {}).get(secid) or resolve(secid)


def held_now(trade_like: dict[str, Any], *, account_id: str | None = None) -> float:
    """Сколько бумаги на счёте в момент совета (со знаком): база, от которой считается прибавка.
    Без account_id — первичный брокерский счёт (рыночные сигналы), не сумма БС+ИИС (аудит F8)."""
    acc = account_id or trade_like.get("account_id") or db.get_primary_broker_account_id()
    holdings = db.get_holdings(account_id=acc)
    for key in ((trade_like.get("isin") or "").upper(), (trade_like.get("secid") or "").upper()):
        if key and key in holdings:
            return holdings[key]
    return 0.0


# ---------------------------------------------------------------------------------------------------
# Сделки из отчёта: только «за»
# ---------------------------------------------------------------------------------------------------

def _report_deals(report: dict[str, Any], isin: str, kind: str, since: str, want: float | None = None,
                  used: dict[int, float] | None = None, until: str | None = None,
                  undated_ok: bool = False) -> tuple[float, float, str | None] | None:
    """(штук, средняя цена, день последней сделки) сделок отчёта по бумаге с датой не раньше since.
    Сделка без даты годится, только если весь период отчёта начался не раньше since.
    used — сколько штук каждой сделки отчёта уже отдано другим записям: одна покупка не подтверждает две записи.
    want — сколько штук нужно этой записи (None — всё, что осталось). Строки без штук или цены пропускаем."""
    period_from = report.get("period_from")
    used = used if used is not None else {}
    qty = paid = 0.0
    last = None
    for n, d in enumerate(report.get("trades") or []):
        if not d.get("qty") or not d.get("price") or d["qty"] <= 0 or d["price"] <= 0:
            continue
        if (d.get("isin") or "").upper() != isin or d.get("kind") != kind:
            continue
        day = d.get("date")
        if day is None and not (period_from and period_from >= since):
            continue
        if day is not None and (day < since or (until and day > until)):
            continue
        if day is None and until and not undated_ok:
            continue   # окно задано, а даты у сделки нет — не знаем, попадает ли она в окно
        free = d["qty"] - used.get(n, 0.0)
        take = free if want is None else min(free, want - qty)
        if take <= 0:
            continue
        used[n] = used.get(n, 0.0) + take
        qty += take
        paid += take * d["price"]
        last = max(last, day) if last and day else day or last
    return (qty, paid / qty, last) if qty > 0 else None


def _stamp(day: str) -> str:
    """Отметка времени для дня сделки или дня отчёта (полдень UTC — тот же день по Москве)."""
    return f"{day[:10]}T12:00:00+00:00"


# ---------------------------------------------------------------------------------------------------
# «Мои сделки»
# ---------------------------------------------------------------------------------------------------

def _amount(t: dict[str, Any], price: float, qty: float | None) -> float | None:
    """Сумма сделки в рублях без сети: у облигаций — только если сумма уже считалась (номинал в рублях)."""
    if not qty:
        return None
    if t.get("sec_type") in ("bond", "eurobond"):
        old_qty, old_amount, old_price = t.get("quantity"), t.get("amount_rub"), t.get("entry_price")
        if old_qty and old_amount and old_price:
            return old_amount / old_qty / old_price * price * qty
        return None
    return qty * price


def _fresh_alerts(t: dict[str, Any]) -> str:
    """Подсказки «стоп» и «ориентир» считались от прежней цены или до возврата сделки — пусть посчитаются заново."""
    return ",".join(k for k in (t.get("alerts_sent") or "").split(",") if k and k not in ("stop", "target"))


def _holding(t: dict[str, Any]) -> bool:
    """Настоящая запись, бумаги по которой ещё могут быть на счёте (открыта или выход не подтверждён)."""
    return basis_of(t) in REAL and bool(t.get("quantity")) and (
        t.get("status") == "open" or t.get("exit_basis") in ("assumed", "unclear"))


def _dir(t: dict[str, Any]) -> int:
    return 1 if (t.get("direction") or 1) > 0 else -1


def _group(c: dict[str, Any], isin: str, direction: int) -> list[dict[str, Any]]:
    """Настоящие записи по той же бумаге и в ту же сторону на том же счёте.
    Чужой счёт с тем же ISIN не занимает остаток: иначе покупка на БС закрывается как «бумаги нет»."""
    acc = c.get("account_id")
    trades = db.get_trades(account_id=acc) if acc else db.get_trades()
    return [o for o in trades if _holding(o) and _dir(o) == direction and c["isin_of"](o) == isin]


def held_by_records(trade_like: dict[str, Any], direction: int, *, account_id: str | None = None) -> float:
    """Сколько бумаги на счёте уже числится за настоящими записями агента (по тикеру или ISIN записи).
    База новой записи — остаток за вычетом этого: «свои» бумаги пользователя, а не купленные по прежним сигналам.
    Счёт тот же, что у held_now (аудит F8)."""
    acc = account_id or trade_like.get("account_id") or db.get_primary_broker_account_id()
    keys = {(trade_like.get("isin") or "").upper(), (trade_like.get("secid") or "").upper()} - {""}
    return sum(float(o.get("quantity") or 0) for o in db.get_trades(account_id=acc)
               if _holding(o) and _dir(o) == direction
               and keys & {(o.get("isin") or "").upper(), (o.get("secid") or "").upper()})


def _window_end(e_day: str) -> str:
    """По записи уже ушёл «продать»: её покупки и остатки — только до дня сигнала + отсрочка."""
    return (date.fromisoformat(e_day) + timedelta(days=GRACE_DAYS)).isoformat()


def _check_entry(t: dict[str, Any], c: dict[str, Any]) -> list[dict[str, Any]]:
    """Вход записи-предположения (или «в отчёте не видно»): подтвердить, оставить ждать или снять."""
    after, report, r_day, used = c["after"], c["report"], c["r_day"], c["used"]
    basis = basis_of(t)
    d_day = msk_day(t.get("opened_at"))
    if basis not in ("assumed", "not_seen") or not d_day or r_day < d_day:
        return []   # отчёт старше совета — запись не трогаем
    # После 30 дней not_seen пересматриваем только при датированной сделке в окне сигнала (без выдумки по остатку)
    late_not_seen = basis == "not_seen" and _days_between(d_day, r_day) > REVISE_DAYS
    isin = c["isin_of"](t)
    if not isin:
        return [] if late_not_seen else [_no_isin(t)]
    direction = _dir(t)
    buy, sell = ("buy", "sell") if direction > 0 else ("sell", "buy")

    def pos(x: float) -> float:   # сколько бумаги «в нашу сторону»: шорт — только отрицательная часть остатка
        return max(0.0, direction * x)

    now_signed = after.get(isin, 0.0)
    base = float(t.get("base_qty") or 0)
    exit_locked = t.get("exit_basis") == "manual"   # выход вписан руками — сверка его не меняет
    e_day = msk_day(t.get("closed_at")) if t.get("exit_basis") == "assumed" else None
    until = _window_end(e_day) if e_day else None
    revise_end = (date.fromisoformat(d_day) + timedelta(days=REVISE_DAYS)).isoformat() if late_not_seen else None
    deal_until = min(until, revise_end) if (until and revise_end) else (until or revise_end)
    advised = float(t.get("advised_qty") or t.get("quantity") or 0)
    name = t.get("name") or isin
    reserved = sum(float(o["quantity"]) for o in _group(c, isin, direction) if o["id"] != t["id"])
    # Остаток, который ещё никому не отдан. Запись с ушедшим «продать» берёт остатки только внутри своего окна
    delta = pos(now_signed) - pos(base) - reserved
    if until and r_day > until:
        delta = 0.0
    # Пока запись ждёт: всё, что есть в этом отчёте и не подтвердило её, — не её покупка
    rebased = now_signed - direction * reserved

    deals = None
    if direction > 0 or delta > 0:   # шорт подтверждаем, только если остаток стал отрицательным
        want = advised or (delta if delta > 0 else None)   # совет без штук — не больше прибавки в портфеле
        if direction < 0:
            want = min(want, delta) if want else delta
        deals = _report_deals(report, isin, buy, d_day, want=want, used=used, until=deal_until)
    if deals:
        qty, price, _ = deals
        fields: dict[str, Any] = {"basis": "confirmed", "quantity": qty, "entry_price": price, "price_src": "report",
                                  "amount_rub": _amount(t, price, qty), "alerts_sent": _fresh_alerts(t),
                                  "note": None if qty == advised else f"по отчёту {qty:g} шт. (в совете {advised:g})"}
        if delta > 0:
            if basis == "not_seen" and not e_day and not exit_locked:
                fields.update(status="open", exit_price=None, closed_at=None, exit_basis=None)
        elif not e_day and not exit_locked:
            # По отчёту купили, а в остатках прибавки нет: купили и продали. Выход — только из продаж отчёта,
            # и только если они покрывают всё количество записи
            out = _report_deals(report, isin, sell, d_day, want=qty, used=used)
            if out and out[0] >= qty:
                fields.update(status="closed", exit_price=out[1], last_price=out[1], exit_basis="confirmed",
                              exit_price_src="report", closed_at=_stamp(out[2] or r_day))
            else:
                fields.update(basis="unclear", status="closed", exit_basis=None,
                              exit_price=t.get("exit_price") or t.get("last_price") or price,
                              closed_at=t.get("closed_at") or _stamp(r_day),
                              note="по отчёту куплено, но в остатках бумаги нет и продажи на всё количество не видно")
        _save(t, **fields)
        if fields["basis"] == "unclear":
            return [{"what": "unclear", "name": name}]
        events = [{"what": "entry_confirmed", "name": name, "qty": qty, "src": "report"}]
        if fields.get("exit_basis") == "confirmed":
            events.append({"what": "exit_confirmed", "name": name, "src": "report"})
        return events
    if late_not_seen:
        return []
    if delta > 0 and not deals:
        # В отчёте есть покупки этой бумаги с датами, но все — раньше сигнала (или позже окна записи):
        # прибавка в портфеле — не по этому сигналу (её заберёт более ранняя запись или никто)
        dated = [d["date"] for d in report.get("trades") or []
                 if (d.get("isin") or "").upper() == isin and d.get("kind") == buy and d.get("date")]
        if dated and not any(d >= d_day and (not until or d <= until) for d in dated):
            delta = 0.0
    if delta > 0:
        if advised and delta > JUMP_FACTOR * advised:
            fields = {"basis": "unclear", "note": f"в портфеле прибавилось {delta:g} шт. при совете {advised:g} — не похоже на эту сделку"}
            if not exit_locked:
                fields.update(status="closed", exit_price=t.get("exit_price") or t.get("last_price") or t["entry_price"],
                              closed_at=t.get("closed_at") or _stamp(r_day))
            _save(t, **fields)
            return [{"what": "unclear", "name": name}]
        # Не больше, чем в совете: остальное куплено не по сигналу
        qty = min(delta, advised) if advised else delta
        note = (f"в портфеле прибавилось {delta:g} шт., по сигналу учтено {qty:g}" if delta > qty else
                None if qty == advised else f"по портфелю {qty:g} шт. (в совете {advised:g})")
        fields = {"basis": "confirmed", "quantity": qty, "amount_rub": _amount(t, t["entry_price"], qty), "note": note}
        if basis == "not_seen" and not e_day and not exit_locked:
            fields.update(status="open", exit_price=None, closed_at=None, exit_basis=None, alerts_sent=_fresh_alerts(t))
        _save(t, **fields)
        return [{"what": "entry_confirmed", "name": name, "qty": qty, "src": "portfolio"}]
    if basis == "assumed" and _grace_over(d_day, r_day):
        if e_day and e_day <= r_day:
            _save(t, basis="unclear", base_qty=rebased,
                                note="купили и продали между отчётами — по остаткам не видно")
            return [{"what": "unclear", "name": name}]
        if _days_between(d_day, r_day) > REVISE_DAYS and _has_report_gap(d_day, report, c.get("prev")):
            fields = {"basis": "unclear", "base_qty": rebased,
                      "note": f"отчёт с {report['period_from']} не покрывает дату сигнала {d_day} — проверить сделку не удалось"}
            if not exit_locked:
                fields.update(status="closed", exit_price=t.get("exit_price") or t.get("last_price") or t["entry_price"],
                              closed_at=t.get("closed_at") or _stamp(r_day))
            _save(t, **fields)
            return [{"what": "unclear", "name": name}]
        fields = {"basis": "not_seen", "base_qty": rebased, "note": f"в портфеле от {r_day} бумаги нет"}
        if not exit_locked:
            fields.update(status="closed", exit_price=t.get("exit_price") or t.get("last_price") or t["entry_price"],
                          closed_at=t.get("closed_at") or _stamp(r_day))
        _save(t, **fields)
        return [{"what": "not_seen", "name": name}]
    if t.get("base_qty") != rebased:
        _save(t, base_qty=rebased)
    return []


def _no_isin(t: dict[str, Any]) -> dict[str, Any]:
    """Тикер не перевёлся в ISIN (биржа не ответила): запись не сверена — говорим об этом, а не молчим."""
    return {"what": "no_isin", "name": t.get("name") or t.get("secid") or t.get("isin") or "?"}


def _check_topup(t: dict[str, Any], c: dict[str, Any]) -> list[dict[str, Any]]:
    """Докупка частями: запись подтверждена на меньшее количество, чем в совете, а следующий отчёт показал
    ещё покупку. Растёт не больше совета и не больше прибавки в остатках; цена входа — средняя."""
    after, report, r_day, used = c["after"], c["report"], c["r_day"], c["used"]
    d_day = msk_day(t.get("opened_at"))
    qty, advised = float(t.get("quantity") or 0), float(t.get("advised_qty") or 0)
    if (basis_of(t) != "confirmed" or t.get("status") != "open" or t.get("exit_basis") or not qty or advised <= qty
            or not d_day or r_day < d_day
            or (t.get("note") or "").startswith(PARTIAL_NOTE)):
        return []
    late_topup = _days_between(d_day, r_day) > REVISE_DAYS
    isin = c["isin_of"](t)
    if not isin:
        return []   # о несверенной записи скажет проверка выхода
    direction = _dir(t)
    buy = "buy" if direction > 0 else "sell"
    reserved = sum(float(o["quantity"]) for o in _group(c, isin, direction) if o["id"] != t["id"])
    room = (max(0.0, direction * after.get(isin, 0.0)) - max(0.0, direction * float(t.get("base_qty") or 0))
            - reserved - qty)
    if room <= 0:
        return []
    want = min(advised - qty, room)
    revise_end = (date.fromisoformat(d_day) + timedelta(days=REVISE_DAYS)).isoformat() if late_topup else None
    deals = _report_deals(report, isin, buy, d_day, want=want, used=used, until=revise_end)
    price = float(t["entry_price"])
    if deals:
        add = deals[0]
        price = (qty * price + add * deals[1]) / (qty + add)
    elif late_topup:
        return []   # после 30 дней без датированной сделки в окне сигнала докупку не выдумываем
    elif any((d.get("isin") or "").upper() == isin and d.get("kind") == buy for d in report.get("trades") or []):
        return []   # покупки в отчёте есть, но не этой записи (раньше сигнала или уже отданы другим)
    else:
        add = want
    new = qty + add
    fields: dict[str, Any] = {"quantity": new, "amount_rub": _amount(t, price, new),
                              "note": None if new == advised else f"по отчёту {new:g} шт. (в совете {advised:g})"}
    if deals:
        fields.update(entry_price=price, price_src="report", alerts_sent=_fresh_alerts(t))
    _save(t, **fields)
    return [{"what": "entry_topped", "name": t.get("name") or isin, "qty": add}]


def _close_confirmed_exit(t: dict[str, Any], name: str, out: tuple[float, float, str | None] | None,
                          qty: float, r_day: str, fallback_day: str, *,
                          allow_market: bool) -> list[dict[str, Any]] | None:
    """Закрывает сделку подтверждённым выходом из отчёта (или по рынку при полном исчезновении бумаги)."""
    if out and out[0] >= qty:
        _save(t, status="closed", exit_basis="confirmed", exit_price=out[1], last_price=out[1],
              exit_price_src="report", closed_at=_stamp(out[2] or fallback_day))
        return [{"what": "exit_confirmed", "name": name, "src": "report"}]
    if allow_market:
        price = t.get("last_price") or t["entry_price"]
        _save(t, status="closed", exit_basis="confirmed", exit_price=price, last_price=price,
              exit_price_src="market", closed_at=_stamp(r_day))
        return [{"what": "exit_confirmed", "name": name, "src": "market"}]
    return None


def _check_exit(t: dict[str, Any], c: dict[str, Any]) -> list[dict[str, Any]]:
    """Выход записи, вход которой подтверждён портфелем (или ручной при исчезновении из отчёта):
    бумага на месте, продана целиком, частично или «не понять»."""
    after, report, r_day, used = c["after"], c["report"], c["r_day"], c["used"]
    d_day = msk_day(t.get("opened_at"))
    qty = float(t.get("quantity") or 0)
    basis = basis_of(t)
    if basis not in ("confirmed", "manual") or t.get("exit_basis") == "manual" or not qty or not d_day or r_day < d_day:
        return []
    isin = c["isin_of"](t)
    direction = _dir(t)
    sell = "sell" if direction > 0 else "buy"
    now_pos = max(0.0, direction * after.get(isin, 0.0))
    e_day = msk_day(t.get("closed_at")) if t.get("exit_basis") == "assumed" else None
    is_open = t.get("status") == "open"
    if not is_open and not e_day:
        return []
    name = t.get("name") or isin
    if basis == "manual":
        estimated_exit = not is_open and t.get("exit_basis") == "assumed" and t.get("exit_price_src") == "estimated"
        if (not is_open and not estimated_exit) or not isin:
            return []
        secid = (t.get("secid") or "").upper()
        if secid and c["isin_now"].get(secid) not in (None, isin):
            return []  # смена ISIN у бумаги — не закрываем ручную сделку как продажу
        if estimated_exit:
            if r_day < e_day:
                return []
            # Не приписываем более раннюю продажу новому выходу. Один частичный
            # лот не доказывает цену всей записи, даже при нулевом остатке.
            allocated = used.copy()
            out = _report_deals(report, isin, sell, max(d_day, e_day), want=qty, used=allocated,
                                until=r_day, undated_ok=True)
            if out and out[0] >= qty:
                _save(t, status="closed", exit_basis="confirmed", exit_price=out[1], last_price=out[1],
                      exit_price_src="report", closed_at=_stamp(out[2] or r_day), note=None)
                used.update(allocated)
                return [{"what": "exit_confirmed", "name": name, "src": "report"}]
            if not _grace_over(e_day, r_day):
                return []
            if not out and now_pos <= 0:
                _save(t, exit_basis="confirmed")
                return [{"what": "exit_confirmed", "name": name, "src": "portfolio"}]
            if out and now_pos <= 0:
                _save(t, exit_basis="unclear",
                      note="продажа в отчёте не покрывает весь объём — проверьте цену выхода")
                return [{"what": "unclear", "name": name}]
            _save(t, exit_basis="unclear",
                  note="в отчёте сохранился остаток бумаги без полной продажи — проверьте выход")
            return [{"what": "unclear", "name": name}]
        before_pos = max(0.0, direction * (c.get("before") or {}).get(isin, 0.0))
        if before_pos <= 0 or now_pos > 0:
            return []
        allocated = used.copy()
        out = _report_deals(report, isin, sell, d_day, want=qty, used=allocated, until=r_day, undated_ok=True)
        if out and out[0] >= qty:
            used.update(allocated)
        return _close_confirmed_exit(t, name, out, qty, r_day, r_day, allow_market=True) or []
    base_pos = max(0.0, direction * float(t.get("base_qty") or 0))
    own = base_pos > 0                      # до сигнала у пользователя уже была эта бумага — остаток двусмыслен
    if not isin:
        return [_no_isin(t)]
    # Остаток сверх «своих» делим между записями по очереди: сначала тем, по которым «продать» не уходил
    # (самая поздняя — первой), потом — тем, что ждут подтверждения выхода
    left = max(0.0, now_pos - base_pos)
    held = 0.0
    group = sorted(_group(c, isin, direction),
                   key=lambda o: (0 if o.get("status") == "open" else 1, o.get("opened_at") or ""), reverse=False)
    group = [o for o in group if o.get("status") == "open"][::-1] + [o for o in group if o.get("status") != "open"]
    for o in group:
        give = min(float(o.get("quantity") or 0), left)
        left -= give
        if o["id"] == t["id"]:
            held = give
            break
    since = d_day if is_open else e_day
    if is_open and (held >= qty or not _grace_over(d_day, r_day)):
        return []                           # бумага на месте
    if not is_open and r_day < e_day:
        return []
    # Бумага ещё в остатках — продано не всё, что бы ни стояло в сделках: продажи отчёта не трогаем (они — другой записи)
    out = _report_deals(report, isin, sell, since, want=qty, used=used) if held <= 0 else None
    closed_by_report = _close_confirmed_exit(t, name, out, qty, r_day, r_day if is_open else e_day, allow_market=False)
    if closed_by_report is not None:
        return closed_by_report
    if held >= qty:                         # только для записи с ушедшим «продать»: бумага вся на месте
        if not _grace_over(e_day, r_day):
            return []
        _save(t, status="open", exit_price=None, closed_at=None, exit_basis=None,
                            exit_price_src=None, note="по портфелю не продано", alerts_sent=_fresh_alerts(t))
        return [{"what": "exit_not_done", "name": name}]
    if is_open and held <= 0 and not any((d.get("isin") or "").upper() == isin and d.get("kind") == sell
                           for d in report.get("trades") or []):
        # Бумаги не стало совсем, а продаж в отчёте нет (осталась часть — обычное «продано частично»). Если у тикера теперь другой ISIN или отчёт покрывает всё время
        # с прошлого отчёта — это не продажа (смена ISIN, конвертация, перевод): продажу не выдумываем
        secid = (t.get("secid") or "").upper()
        moved = bool(secid) and c["isin_now"].get(secid) not in (None, isin)
        pf, prev = report.get("period_from"), c.get("prev")
        covered = bool(pf) and (pf <= d_day or bool(prev) and pf <= (date.fromisoformat(prev) + timedelta(days=1)).isoformat())
        if moved or covered:
            _save(t, status="closed", closed_at=_stamp(r_day), exit_basis="unclear", exit_price_src="market",
                  exit_price=t.get("last_price") or t["entry_price"],
                  note="у бумаги сменился код (ISIN) — по отчёту не понять, продана ли" if moved else
                       "бумаги в портфеле стало меньше, а продаж в отчёте нет — не понять, что произошло")
            return [{"what": "unclear", "name": name}]
    if own:
        fields = {"exit_basis": "unclear", "note": "бумага была и до сигнала — по остаткам не понять, что продано"}
        if is_open:
            fields.update(status="closed", closed_at=_stamp(r_day), exit_price=t.get("last_price") or t["entry_price"],
                          exit_price_src="market")
        _save(t, **fields)
        return [{"what": "unclear", "name": name}]
    if held <= 0:
        if is_open:
            return _close_confirmed_exit(t, name, None, qty, r_day, r_day, allow_market=True) or []
        _save(t, exit_basis="confirmed")
        return [{"what": "exit_confirmed", "name": name, "src": "portfolio"}]
    if not is_open and not _grace_over(e_day, r_day):
        return []
    fields = {"quantity": held, "amount_rub": _amount(t, t["entry_price"], held),
              "note": f"{PARTIAL_NOTE}: осталось {held:g} шт."}
    if not is_open:
        fields.update(status="open", exit_price=None, closed_at=None, exit_basis=None, exit_price_src=None,
                      alerts_sent=_fresh_alerts(t))
    _save(t, **fields)
    return [{"what": "exit_partial", "name": name}]


def _reconcile_trades(before: dict[str, Any], after: dict[str, float], report: dict[str, Any], r_day: str | None,
                      resolve: Callable[[str], str | None], today: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    if r_day is None:
        return events   # дата отчёта не прочиталась — ничего не подтверждаем и не опровергаем
    cache: dict[str, str | None] = {}

    def cached(secid: str) -> str | None:   # биржу спрашиваем один раз на тикер
        if secid not in cache:
            cache[secid] = resolve(secid)
        return cache[secid]

    def isin_of(t: dict[str, Any]) -> str | None:
        return _trade_isin(t, before, cached)

    acc_id = before.get("account_id")
    rows = sorted(db.get_trades(account_id=acc_id), key=lambda t: t.get("opened_at") or "")
    prev = before.get("report_date")
    with db.get_conn() as conn:   # какой ISIN у тикера в новом портфеле: смена ISIN — не продажа
        if acc_id:
            port_pairs = conn.execute("SELECT isin, secid FROM portfolio WHERE account_id = ?", (acc_id,))
        else:
            port_pairs = conn.execute("SELECT isin, secid FROM portfolio")
        isin_now = {(s or "").upper(): (i or "").upper() for i, s in port_pairs if i and s}
    c: dict[str, Any] = {"before": before.get("holdings") or {}, "after": after, "report": report,
                         "r_day": r_day, "isin_of": isin_of, "prev": prev, "isin_now": isin_now,
                         "account_id": acc_id,
                         "used": {}}    # сколько штук каждой сделки отчёта уже отдано записям
    # Запись, подтверждённая прошлым отчётом, берёт только сделки не позже него: покупки нового отчёта — для новых
    # записей и докупок. Сделки без дат — её, только если период отчёта не начался после прошлого отчёта
    # Период отчёта начался после прошлого отчёта — старых сделок в нём нет вовсе (сделка «задним числом» — новая).
    # Повтор после сбоя (снимок «до» взят из прошлой попытки): записи могли подтвердиться этим же отчётом — без окна
    pf = report.get("period_from")
    retry = bool(before.get("retry"))
    all_new = bool(pf and prev and pf > prev) and not retry
    old_until = prev if prev and prev <= r_day and not retry else None

    def run(check: Callable[..., list[dict[str, Any]]], t: dict[str, Any], what: str) -> list[dict[str, Any]]:
        """Решение — по свежей записи из базы; если её изменили, пока считали (кнопка, сигнал), — считаем заново.
        Ошибка на одной записи не обрывает остальные."""
        for _ in range(3):
            fresh = db.get_trade(t["id"])
            if not fresh:
                return []
            saved = dict(c["used"])
            try:
                return check(fresh, c)
            except _Stale:
                c["used"].clear()
                c["used"].update(saved)
            except Exception:
                raise
        print(f"[assumed] сделка {t.get('id')} не сверена ({what}): запись меняется во время сверки")
        return []

    # Уже настоящие записи (подтверждённые раньше и вписанные руками) сначала забирают свои сделки отчёта:
    # повторная загрузка или второй отчёт не подтвердит теми же штуками ещё одну запись
    for t in rows:
        try:
            d_day, qty = msk_day(t.get("opened_at")), float(t.get("quantity") or 0)
            if basis_of(t) not in REAL or not d_day or not qty:
                continue
            isin = isin_of(t)
            if not isin:
                continue
            buy, sell = ("buy", "sell") if _dir(t) > 0 else ("sell", "buy")
            until = old_until if basis_of(t) == "confirmed" else None   # вписанное руками — без окна
            if all_new and basis_of(t) == "confirmed":
                continue
            undated_ok = True   # сделки без дат при перекрытии периодов — её
            _report_deals(report, isin, buy, d_day, want=qty, used=c["used"], until=until, undated_ok=undated_ok)
            if t.get("status") == "closed" and t.get("exit_basis") in ("confirmed", "manual", None):
                closed_day = msk_day(t.get("closed_at"))
                sell_until = min(until, closed_day) if (until and closed_day) else (until or closed_day)
                _report_deals(report, isin, sell, d_day, want=qty, used=c["used"], until=sell_until, undated_ok=undated_ok)
        except Exception as exc:  # noqa: BLE001
            print(f"[assumed] запись {t.get('id')}: {exc}")
    # Вход: сначала записи, по которым «продать» ещё не уходил (самая поздняя — первой: остаток без дат — ей),
    # потом записи с ушедшим «продать» (им — только их окно). Ошибка на одной записи не обрывает остальные
    pending = [t for t in rows if basis_of(t) in ("assumed", "not_seen")]
    order = [t for t in pending if t.get("exit_basis") != "assumed"][::-1] + [t for t in pending if t.get("exit_basis") == "assumed"]
    for t in order:
        events += run(_check_entry, t, "вход")
    # Докупка частями — после входов (новой записи прибавка нужнее), самая ранняя запись первой
    for t in rows:
        if basis_of(t) == "confirmed":
            events += run(_check_topup, t, "докупка")
    # Выход — после всех входов, по свежим записям
    for t in sorted(db.get_trades(account_id=acc_id), key=lambda t: t.get("opened_at") or ""):
        events += run(_check_exit, t, "выход")
    return events


# ---------------------------------------------------------------------------------------------------
# Облигации: подбор и «на вылет» — по факту
# ---------------------------------------------------------------------------------------------------

def _set_pick(pick: dict[str, Any], status: str, qty: float | None, price: float | None, at: str | None, **details: Any) -> bool:
    """Статус и основание строки подбора — одной записью в базу (без половины изменений при сбое)."""
    if pick.get("status") in ("bought", "sold") and "snapshot_qty" not in pick["details"]:
        details["snapshot_qty"] = pick.get("bought_qty")
    return db.set_bond_pick_reconciled(
        pick["id"], status, qty, price, at, details, expect_status=pick.get("status"),
    )


def _pending_pick(pick: dict[str, Any]) -> bool:
    """Отметка «Купил» / «Продал» ещё не сверена ни с одним отчётом (не должна зависать после 30 дней)."""
    return pick.get("status") in ("bought", "sold") and not (pick.get("details") or {}).get("checked_report")


def _close_on(secid: str | None, day: str | None) -> float | None:
    if not secid or not day:
        return None
    try:
        bars = [b for b in db.get_bars(secid, day) if b.get("trade_date") == day and b.get("close")]
        return bars[0]["close"] if bars else None
    except Exception:  # noqa: BLE001
        return None


def _check_bond(isin: str, rows: list[dict[str, Any]], before: dict[str, Any], after: dict[str, float],
                report: dict[str, Any], r_day: str, h0: dict[str, float]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    prev = before.get("report_date")

    def at(p: dict[str, Any]) -> str:
        return msk_day(p.get("bought_at")) or msk_day(p.get("created_at")) or ""

    def fresh(p: dict[str, Any]) -> bool:
        return not p["details"].get("checked_report")   # нажатие ещё не сверено окончательно ни с одним отчётом

    def in_snapshot(p: dict[str, Any]) -> bool:
        """Сидит ли нажатие в снимке «до». «Купил» прибавил штуки к портфелю, «Продал» убрал — но только пока
        портфель не перезаписал отчёт. После перезаписи снимок — это уже остатки отчёта, и вычитать нажатие
        второй раз нельзя: иначе нажатие без покупки подтвердит само себя."""
        if p["kind"] == "swap":
            undo = p["details"].get("undo")
            undo = json.loads(undo) if isinstance(undo, str) else undo
            return _undo_in_snapshot(undo, before)
        details = p["details"]
        if details.get("added_generation") is not None and before.get("account_generation") is not None:
            return (details.get("added_account") == before.get("account_id")
                    and details["added_generation"] == before["account_generation"])
        return isin in (before.get("tapped_isins") or [])

    def shown_day(candidates: list[dict[str, Any]]) -> str:
        """Первый день, когда бумага была в подборе: сделки раньше него — не по совету."""
        return min(msk_day(p["created_at"]) or r_day for p in candidates)

    tapped_buy = [p for p in rows if p["kind"] != "swap" and p["status"] == "bought" and fresh(p)]
    tapped_sell = [p for p in rows if p["kind"] == "swap" and p["status"] == "sold" and fresh(p)]
    retry = bool(before.get("retry"))
    done_buy = [p for p in rows if retry and p["kind"] != "swap" and p["status"] == "bought"
                and p["details"].get("checked_report") == r_day]
    done_sell = [p for p in rows if retry and p["kind"] == "swap" and p["status"] == "sold"
                 and p["details"].get("checked_report") == r_day]
    cancelled_buy = [p for p in rows if retry and p["kind"] != "swap" and p["status"] == "cancelled"
                     and p["details"].get("checked_report") == r_day]
    cancelled_sell = [p for p in rows if retry and p["kind"] == "swap" and p["status"] == "cancelled"
                      and p["details"].get("checked_report") == r_day]
    # База — остаток по прошлому отчёту: снимок «до» минус то, что добавили кнопки «Купил», плюс убранное «Продал»
    def snapshot_qty(p):
        return p["details"].get("snapshot_qty", p.get("bought_qty")) or 0

    base = (h0.get(isin, 0.0)
            - sum(snapshot_qty(p) for p in (*tapped_buy, *done_buy, *cancelled_buy) if in_snapshot(p))
            + sum(snapshot_qty(p) for p in (*tapped_sell, *done_sell, *cancelled_sell) if in_snapshot(p)))
    change = after.get(isin, 0.0) - base
    name = rows[-1].get("name") or isin
    any_buys = any((d.get("isin") or "").upper() == isin and d.get("kind") == "buy" for d in report.get("trades") or [])
    any_sells = any((d.get("isin") or "").upper() == isin and d.get("kind") == "sell" for d in report.get("trades") or [])
    used_deals: dict[int, float] = {}
    if retry:
        for p in done_buy:
            _report_deals(report, isin, "buy", msk_day(p["created_at"]) or at(p),
                          want=p.get("bought_qty") or 0, used=used_deals)
        for p in done_sell:
            _report_deals(report, isin, "sell", msk_day(p["created_at"]) or at(p),
                          want=p.get("bought_qty") or 0, used=used_deals)
    handled_ids: set[int] = set()

    def execution(p: dict, qty: float) -> dict | None:
        """Независимая сверка для статистики. Остатки и введённые вручную цифры не заменяют сделки."""
        selling = p["kind"] == "swap"
        if (len(tapped_buy) + len(tapped_sell) > 1 or done_buy or done_sell
                or (any_buys and any_sells) or (pick_basis(p) == "manual" and p["status"] in ("sold", "bought")
                                                and p.get("bought_qty") != qty)):
            return None
        since = msk_day(p["created_at"])
        if not since or (before.get("account_id") and p.get("account_id") != before["account_id"]):
            return None
        # Не обрезаем сделки до желаемого количества. Должен совпасть весь объём по выпуску.
        trades = _report_deals(report, isin, "sell" if selling else "buy", since, until=r_day, undated_ok=True)
        if not trades or trades[0] != qty or not math.isfinite(trades[1]) or trades[1] <= 0:
            return None
        if p["status"] not in ("sold", "bought"):
            eligible = [r for r in rows if (r["kind"] == "swap") == selling
                        and (r["status"] == "shown"
                             or (not selling and r["status"] == "cancelled" and pick_basis(r) == "not_seen"))
                        and (msk_day(r["created_at"]) or "") <= (trades[2] or r_day)]
            if len(eligible) != 1 or eligible[0]["id"] != p["id"]:
                return None
        return {"quantity": qty, "price": trades[1], "report": r_day}

    if change > 0:
        already_bought = sum(p.get("bought_qty") or 0 for p in done_buy)
        left = max(0.0, change - already_bought)
        for p in tapped_buy:
            if at(p) > r_day or left <= 0:
                continue
            qty = left if p is tapped_buy[-1] else min(left, p.get("bought_qty") or 0)
            left -= qty
            handled_ids.add(p["id"])
            if pick_basis(p) == "manual":
                db.set_bond_pick_detail(p["id"], "execution", execution(p, qty))
                db.set_bond_pick_detail(p["id"], "checked_report", r_day)   # цифры пользователя не правим
                continue
            deals = _report_deals(report, isin, "buy", msk_day(p["created_at"]) or at(p), want=qty, used=used_deals)
            if _set_pick(p, "bought", qty, deals[1] if deals else p.get("bought_price"), p.get("bought_at"),
                         basis="confirmed", price_src="report" if deals else "limit", checked_report=r_day,
                         execution=execution(p, qty)):
                events.append({"what": "bond_bought", "name": name, "qty": qty})
        if left > 0 and not tapped_buy:
            # Показанные строки и строки «в отчёте не видно» (нажимал «Купил», прошлый отчёт не показал — этот показал)
            shown = [p for p in rows if p["kind"] != "swap" and (msk_day(p["created_at"]) or "") <= r_day
                     and (p["status"] == "shown" or (p["status"] == "cancelled" and pick_basis(p) == "not_seen"))]
            if shown:
                deals = _report_deals(report, isin, "buy", shown_day(shown), used=used_deals)
                if any_buys and not deals:
                    return events   # в отчёте есть покупки этой бумаги, но все — раньше показа в подборе: не по совету
                # строка, показанная последней не позже дня покупки (нет даты сделки — просто последняя)
                ok = [p for p in shown if deals and deals[2] and (msk_day(p["created_at"]) or "") <= deals[2]] or shown
                p = ok[-1]
                close = None if deals else _close_on(p.get("secid"), msk_day(p["created_at"]))
                price, src = (deals[1], "report") if deals else (close, "market") if close else (p.get("price_limit"), "limit")
                when = _stamp(deals[2]) if deals and deals[2] else p["created_at"]
                if _set_pick(p, "bought", left, price, when, basis="confirmed", price_src=src, checked_report=r_day,
                             execution=execution(p, left)):
                    events.append({"what": "bond_bought", "name": name, "qty": left})
    elif change < 0:
        already_sold = sum(p.get("bought_qty") or 0 for p in done_sell)
        gone = max(0.0, -change - already_sold)
        for p in tapped_sell:
            if at(p) > r_day or gone <= 0:
                continue
            qty = gone if p is tapped_sell[-1] else min(gone, p.get("bought_qty") or 0)
            gone -= qty
            handled_ids.add(p["id"])
            if pick_basis(p) == "manual":
                db.set_bond_pick_detail(p["id"], "execution", execution(p, qty))
                db.set_bond_pick_detail(p["id"], "checked_report", r_day)
                continue
            deals = _report_deals(report, isin, "sell", msk_day(p["created_at"]) or at(p), want=qty, used=used_deals)
            if _set_pick(p, "sold", qty, deals[1] if deals else p.get("bought_price"), p.get("bought_at"),
                         basis="confirmed", price_src="report" if deals else "limit", checked_report=r_day,
                         execution=execution(p, qty)):
                events.append({"what": "bond_sold", "name": name, "qty": qty})
        if gone > 0 and not tapped_sell:
            shown = [p for p in rows if p["kind"] == "swap" and p["status"] == "shown" and (msk_day(p["created_at"]) or "") <= r_day]
            if shown:
                deals = _report_deals(report, isin, "sell", shown_day(shown), used=used_deals)
                if any_sells and not deals:
                    return events   # продажи были раньше, чем появилась метка «на вылет»
                p = shown[-1]
                price, src = (deals[1], "report") if deals else (p.get("price_limit"), "limit")
                if _set_pick(p, "sold", gone, price, _stamp(deals[2]) if deals and deals[2] else _stamp(r_day),
                             basis="confirmed", price_src=src, checked_report=r_day, execution=execution(p, gone)):
                    events.append({"what": "bond_sold", "name": name, "qty": gone})

    mutual_cancel = bool(change == 0 and tapped_buy and tapped_sell and not (any_buys or any_sells))
    if mutual_cancel and all(_days_between(at(p), r_day) <= REVISE_DAYS for p in (*tapped_buy, *tapped_sell) if at(p)):
        return events   # «Купил» и «Продал» по одной бумаге гасят друг друга, таблицы сделок нет — не отменяем ни то, ни другое
    # Нажатие-предположение (или ручная отметка), которое портфель не подтвердил (отчёт минимум на 2 дня позже нажатия)
    for p, kind in [(p, "buy") for p in tapped_buy] + [(p, "sell") for p in tapped_sell]:
        if p["id"] in handled_ids:
            continue
        day = at(p)
        if not (day and _grace_over(day, r_day)):
            continue
        if pick_basis(p) == "manual":
            # Ручную отметку не отменяем и цифры не правим, но помечаем сверенной с отчётом без повторного списания.
            db.set_bond_pick_detail(p["id"], "checked_report", r_day)
            continue
        if pick_basis(p) != "assumed":
            continue
        # Купил и продал между отчётами или разрыв в отчёте после простоя — не «не покупал», а «не понять»
        seen = _report_deals(report, isin, kind, msk_day(p["created_at"]) or day)
        gap = _days_between(day, r_day) > REVISE_DAYS and _has_report_gap(day, report, prev)
        is_unclear = bool((seen and change == 0) or gap or mutual_cancel)
        extra = {"note": f"отчёт с {report['period_from']} не покрывает дату отметки {day} — проверить не удалось"} if gap else {}
        if _set_pick(p, "cancelled", p.get("bought_qty"), p.get("bought_price"), None,
                     basis="unclear" if is_unclear else "not_seen", checked_report=r_day, **extra):
            events.append({"what": "bond_unclear" if is_unclear else "bond_not_seen", "name": name})
    return events


def _pick_after_snapshot(pick: dict[str, Any], before: dict[str, Any]) -> bool:
    account_generation = before.get("account_generation")
    if account_generation is None:
        return False
    details = pick["details"]
    if pick["status"] == "bought":
        generation = details.get("added_generation")
        return (generation is not None and details.get("added_account") == before.get("account_id")
                and generation > account_generation)
    if pick["status"] != "sold":
        return False
    undo = details.get("undo")
    undo = json.loads(undo) if isinstance(undo, str) else undo
    return bool(undo and undo.get("strict_account_generation")
                and undo["generation"] > account_generation)


def _reconcile_bonds(before: dict[str, Any], after: dict[str, float], report: dict[str, Any], r_day: str | None,
                     today: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    if r_day is None or not (before.get("report_date") or before.get("holdings")):
        return events   # ни прежнего отчёта, ни портфеля: весь остаток выглядел бы покупкой — облигации не сверяем
    since = (date.fromisoformat(min(today, r_day)) - timedelta(days=PICK_LOOKBACK_DAYS)).isoformat()
    acc_id = before.get("account_id")
    current_run = (db.get_state("bond_swap:view") or {}).get("run_id")
    excluded = set(db.get_state(db.UNSEEN_BOND_PICKS_KEY) or [])
    picks = [p for p in db.get_bond_picks(account_id=acc_id) if p.get("isin") and p["kind"] in ("pick", "week", "swap")
             and (max(p["created_at"], p.get("bought_at") or "") >= since
                  or p["run_id"] == current_run
                  or _pending_pick(p))
             and not (p["status"] == "shown" and p["id"] in excluded)]
    if "items" in report:
        after = {}
        for item in report["items"]:
            for key in {(item.get("isin") or "").upper(), (item.get("secid") or "").upper()} - {""}:
                after[key] = after.get(key, 0.0) + float(item.get("quantity") or 0)
    h0 = before.get("holdings") or {}
    by_isin: dict[str, list[dict[str, Any]]] = {}
    for p in picks:
        by_isin.setdefault(p["isin"].upper(), []).append(p)

    for isin, rows in by_isin.items():
        try:   # ошибка на одной бумаге не обрывает остальные
            visible = [p for p in rows if not _pick_after_snapshot(p, before)]
            if visible:
                events += _check_bond(isin, visible, before, after, report, r_day, h0)
        except Exception:
            raise
    return events


# ---------------------------------------------------------------------------------------------------
# Сверка целиком, напоминание, показ
# ---------------------------------------------------------------------------------------------------

def reconcile(before: dict[str, Any], report: dict[str, Any], *, resolve=None,
              today: date | None = None, account_id: str | None = None) -> dict[str, Any]:
    from bond_picker import REPORT_SNAPSHOT_LOCK
    with REPORT_SNAPSHOT_LOCK, db.atomic():
        return _reconcile(before, report, resolve=resolve, today=today, account_id=account_id)


def _reconcile(before: dict[str, Any], report: dict[str, Any], *, resolve: Callable[[str], str | None] | None = None,
              today: date | None = None, account_id: str | None = None) -> dict[str, Any]:
    """Вызывается сразу после перезаписи портфеля и шортов отчётом. before — snapshot() до перезаписи.
    Возвращает и кладёт в agent_state итог: что подтвердилось, что нет."""
    acc_id = account_id if account_id is not None else before.get("account_id") or report.get("account_id")
    if acc_id and not before.get("account_id"):
        before = {**before, "account_id": acc_id}
    pending_key = _pending_key(acc_id)
    day = (today or datetime.now(MSK).date()).isoformat()
    r_day = report.get("report_date")
    result: dict[str, Any] = {"account_id": acc_id, "date": day, "report_date": r_day, "events": [], "skipped": None}
    prev = before.get("report_date")
    if r_day and not (prev and r_day < prev):
        # Напоминание «загрузите отчёт» гасит только годный отчёт: с датой и не старше прежнего
        db.set_state(STATE_UPLOAD, day)
    if r_day and prev and r_day < prev:
        # Загрузили отчёт старше прежнего: по нему нельзя судить о сделках после него
        result["skipped"] = f"отчёт от {r_day} старше прежнего ({prev}) — сделки по нему не сверялись"
        db.set_state(STATE_LAST, result)
        db.set_state(pending_key, None)
        return result
    after = db.get_holdings(account_id=acc_id)
    result["events"] = _reconcile_trades(before, after, report, r_day, resolve or _network_isin, day)
    # Сверка сделок выше может обращаться к бирже. Сверка облигаций читает только локальные данные.
    result["events"] += _reconcile_bonds(before, after, report, r_day, day)
    db.set_state(STATE_LAST, result)
    db.set_state(pending_key, None)
    print(f"[assumed] отчёт {r_day}: " + (", ".join(f"{e['what']} {e['name']}" for e in result["events"]) or "без изменений"))
    return result


_EVENT_TEXT = {
    "entry_confirmed": "покупка подтверждена", "not_seen": "в портфеле не видно — считаю, что не покупали",
    "unclear": "проверить не удалось", "entry_topped": "докупка подтверждена",
    "no_isin": "биржа не ответила — сверю при следующей загрузке отчёта",
    "exit_confirmed": "выход подтверждён", "exit_not_done": "ещё в портфеле — сделка снова открыта",
    "exit_partial": "продано частично", "bond_bought": "куплено (по портфелю)", "bond_sold": "продано (по портфелю)",
    "bond_not_seen": "покупка/продажа по кнопке в портфеле не видна — отменено",
    "bond_unclear": "куплено и продано между отчётами — проверить не удалось",
}


def site_view(now: datetime | None = None) -> dict[str, Any]:
    """Для сайта: сколько записей ждут портфеля, просьба загрузить отчёт, итог последней сверки (7 дней)."""
    today = (now or datetime.now(MSK)).astimezone(MSK).date().isoformat()
    last_upload = db.get_state(STATE_UPLOAD) or msk_day(db.get_last_portfolio_update())
    waiting, oldest = 0, None
    for t in db.get_trades():
        marks = [msk_day(t.get("opened_at"))] if basis_of(t) == "assumed" else []
        if t.get("exit_basis") == "assumed" and is_real(t):
            marks.append(msk_day(t.get("closed_at")))
        marks = [m for m in marks if m]
        if marks:
            waiting += 1
            oldest = min([oldest, *marks]) if oldest else min(marks)
    for p in db.get_bond_picks(statuses=("bought", "sold")):
        if pick_basis(p) == "assumed" and not p["details"].get("checked_report"):
            waiting += 1
            day = msk_day(p.get("bought_at"))
            oldest = min(oldest, day) if oldest and day else oldest or day
    nag = bool(waiting and oldest and _days_between(oldest, today) >= NAG_DAYS and (not last_upload or last_upload <= oldest))
    last = db.get_state(STATE_LAST) or {}
    lines = []
    if last.get("date") and _days_between(last["date"], today) <= 7:
        lines = [f"{e['name']}: {_EVENT_TEXT.get(e['what'], e['what'])}" for e in last.get("events") or []]
        if last.get("skipped"):
            lines.append(last["skipped"])
    return {"waiting": waiting, "nag": nag, "last_lines": lines[:8], "last_date": last.get("date")}
