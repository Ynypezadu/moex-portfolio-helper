"""«Книга пользы»: сколько рублей принесло или сберегло каждое направление агента
против простого варианта «те же деньги на тот же срок лежат в фонде денежного рынка».

Описание: docs/protocols/benefit-book.md. Правила коротко:
- настоящие деньги (сделки пользователя, купленные облигации, расходы на нейросети) и «на бумаге»
  (тихие и сухие идеи, по 10 тыс. ₽ на идею) никогда не складываются;
- фонд — настоящая цена пая LQDT за те же дни; нет цены — ключевая ставка на тот же срок;
- комиссии вычтены; налог 13% показан отдельной цифрой «на руки»;
- в будущее не подглядываем: открытая сделка считается по последней записанной цене, идея — только после срока.

build() — чистая функция (без сети и базы); refresh() собирает данные и кладёт книгу в agent_state.
В Telegram книга ничего не шлёт.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import math
from typing import Any

import calendar_utils as cu
import db
import fees
import learning
import market_history as mh

STATE_KEY = "benefit_book"
FUND = "LQDT"                 # фонд денежного рынка для сравнения
TAX = fees.TAX_RATE                    # НДФЛ с прибыли (и у сделки, и у фонда)
PAPER_RUB = 10_000            # условная сумма одной идеи «на бумаге» (как trades.EXPERIMENT_RUB)
USER_COMMISSION_SIDE_PCT = fees.SIDE_FEE_PCT   # тариф пользователя в ВТБ («Мой Онлайн Привилегия», худший уровень, с 19.11.2026) за сторону сделки; настоящие сделки — по тарифу fees
USER_COMMISSION_PCT = 2 * USER_COMMISSION_SIDE_PCT   # круг «купил и продал» у настоящих сделок
BOND_COMMISSION_PCT = USER_COMMISSION_SIDE_PCT        # покупка облигации, одна сторона
FUND_GAP_DAYS = 7             # цена фонда не дальше стольких дней от нужной даты, иначе считаем по ставке
THESIS_COSTS_PCT = float(learning.SIGNALS["weekly_thesis"].cost_pct or 0.5)  # 0,5 п.п., как в weekly_thesis.COSTS_PCT

REAL_TITLES = {
    "div_rally": "Дивидендное ралли",
    "weekly_thesis": "Тезис недели",
    "llm": "Идеи нейросети",
    "rules": "Идеи по правилам",
    "other": "Прочие сделки",
}
PAPER_TITLES = {
    "div_rally": "Дивидендное ралли",
    "div_gap_short": "Шорт после дивидендной отсечки",
    "llm": "Идеи нейросети",
    "rules": "Идеи по правилам (цена, новости)",
}


def family(signal_type: str | None) -> str:
    """Направление по типу сигнала идеи."""
    s = signal_type or ""
    if s in ("div_rally", "div_gap_short", "weekly_thesis"):
        return s
    if s.startswith("llm_") or s == "weekly_review_idea":
        return "llm"
    return "rules" if s else "other"


def _day(stamp: str | None) -> str | None:
    """День по Москве из отметки времени (или сама дата)."""
    if not stamp:
        return None
    s = str(stamp).strip()
    if not s:
        return None
    if len(s) <= 10:
        return s
    try:
        dt = datetime.fromisoformat(s[:-1] + "+00:00" if s.endswith("Z") else s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(mh.MOSCOW_TZ).date().isoformat()
    except ValueError:
        return s[:10]


def _days(d0: str, d1: str) -> int:
    return max(0, (date.fromisoformat(d1) - date.fromisoformat(d0)).days)


def _at(series: list[tuple[str, float]], day: str) -> tuple[str, float] | None:
    """Последняя точка ряда с датой не позже day."""
    found = None
    for point in series:
        if point[0] > day:
            break
        found = point
    return found


def _norm_rates(raw: Any) -> list[tuple[str, float]]:
    out: dict[str, float] = {}
    for item in raw or ():
        try:
            d, v = item
            fv = float(v)
        except (TypeError, ValueError):
            continue
        if d and math.isfinite(fv) and fv > 0:
            out[str(d)[:10]] = fv
    return sorted(out.items())


def _rate_pct_period(rates: list[tuple[str, float]], d0: str, d1: str) -> float | None:
    start = _at(rates, d0)
    if not start:
        return None
    pts = [(d0, start[1]), *((d, r) for d, r in rates if d0 < d < d1)]
    return sum(r * _days(d, nxt) / 365 for (d, r), nxt in zip(pts, [p[0] for p in pts[1:]] + [d1]))


def fund_pct(fund: list[tuple[str, float]], d0: str, d1: str, rate_pct: float | None = None,
             rate_series: list[tuple[str, float]] | None = None) -> tuple[float | None, str]:
    """Сколько процентов дал фонд с d0 по d1 и на чём это посчитано: 'fund' (цена пая), 'rate' (ставка) или 'none'.
    Цена и ставка берутся на дату или раньше — будущая или текущая ставка в прошлый период не подставляется."""
    if d1 < d0:
        return None, "none"
    if d1 == d0:
        return 0.0, "fund"
    a, b = _at(fund, d0), _at(fund, d1)
    # Один и тот же бар допустим на выходных. После пропущенной сессии это не нулевая доходность.
    if (a and b and a[1] > 0 and b[1] > 0
            and _days(a[0], d0) <= FUND_GAP_DAYS and _days(b[0], d1) <= FUND_GAP_DAYS
            and (a[0] != b[0] or cu.next_trading_day(date.fromisoformat(d0)).isoformat() > d1)):
        return (b[1] / a[1] - 1) * 100, "fund"
    if rate_series is not None:
        pct = _rate_pct_period(_norm_rates(rate_series), d0, d1)
        return (pct, "rate") if pct is not None else (None, "none")
    if rate_pct:
        return rate_pct * _days(d0, d1) / 365, "rate"
    return None, "none"


def after_tax(rub: float) -> float:
    """На руки: с прибыли — налог, убыток остаётся убытком (зачёт убытков не считаем)."""
    return rub - TAX * rub if rub > 0 else rub


def _row(key: str, title: str) -> dict[str, Any]:
    return {"key": key, "title": title, "n": 0, "open_n": 0, "invested_rub": 0.0, "result_rub": 0.0, "fund_rub": 0.0,
            "diff_rub": 0.0, "diff_net_rub": 0.0, "skipped": 0, "by_rate": 0, "items": [], "notes": []}


def _add(row: dict[str, Any], name: str, amount: float, result_pct: float, fund: tuple[float | None, str],
         d0: str, d1: str, is_open: bool = False) -> None:
    pct, basis = fund
    if pct is None:
        row["skipped"] += 1
        return
    result, fund_rub = amount * result_pct / 100, amount * pct / 100
    row["n"] += 1
    row["open_n"] += int(is_open)
    row["by_rate"] += int(basis == "rate")
    row["invested_rub"] += amount
    row["result_rub"] += result
    row["fund_rub"] += fund_rub
    row["diff_rub"] += result - fund_rub
    row["diff_net_rub"] += after_tax(result) - after_tax(fund_rub)
    row["items"].append({"name": name, "amount_rub": round(amount, 2), "from": d0, "to": d1, "open": is_open,
                         "result_rub": round(result, 2), "fund_rub": round(fund_rub, 2),
                         "diff_rub": round(result - fund_rub, 2)})


def _finish(row: dict[str, Any], keep_items: int = 30) -> dict[str, Any]:
    for k in ("invested_rub", "result_rub", "fund_rub", "diff_rub", "diff_net_rub"):
        row[k] = None if (row["n"] == 0 and k != "invested_rub") or row[k] is None else round(row[k], 2)
    row["items"] = sorted(row["items"], key=lambda i: i["to"], reverse=True)[:keep_items]
    return row


def trade_result_pct(t: dict[str, Any], days: int) -> float | None:
    """Результат сделки в процентах после комиссии за вход и выход (и платы за шорт)."""
    price = t.get("exit_price") if t.get("status") == "closed" else t.get("last_price")
    entry = t.get("entry_price")
    if price is None or entry is None or price <= 0 or entry <= 0:
        return None
    raw_dir = t.get("direction")
    if raw_dir == 0:
        return None
    direction = 1 if raw_dir is None or raw_dir > 0 else -1
    pct = direction * (price / entry - 1) * 100 - USER_COMMISSION_PCT
    if direction < 0 and t.get("sec_type") == "stock":
        pct -= learning.SHORT_BORROW_ANNUAL_PCT * max(0, days) / 365
    return pct


def _basis(row: dict[str, Any]) -> str:
    """Основание записи (docs/protocols/assumed-trades.md); старые записи без него — вписаны руками."""
    return row.get("basis") or "manual"


def _face_rub(pick: dict[str, Any]) -> float:
    """Номинал одной бумаги в рублях на день подбора (1000 ₽; у валютных — по курсу)."""
    import bond_picker
    return bond_picker.pick_face_rub(pick.get("details"))


def _pending(trades: list[dict[str, Any]], picks: list[dict[str, Any]]) -> dict[str, Any]:
    """Предположения, которые ещё не подтвердил портфель, и записи, которые проверить не удалось.
    В «настоящие деньги» не входят — только счёт и сумма."""
    wait = [t for t in trades if _basis(t) == "assumed"]
    wait_picks = [p for p in picks if p.get("status") in ("bought", "sold")
                  and p.get("kind") != "showcase"
                  and (p.get("details") or {}).get("kind") != "fx"
                  and (p.get("details") or {}).get("basis") == "assumed"]
    amount = sum(float(t.get("amount_rub") or 0) for t in wait) \
        + sum(float(p.get("bought_qty") or 0) * (float(p.get("bought_price") or 0) * _face_rub(p) / 100
                                                + float(p["details"].get("accrued") or 0))
              for p in wait_picks)
    unclear_trades = sum(1 for t in trades if _basis(t) == "unclear"
                         or (_basis(t) in ("manual", "confirmed") and t.get("status") == "closed"
                             and t.get("exit_basis") == "unclear"))
    unclear_picks = sum(1 for p in picks if p.get("kind") != "showcase"
                        and (p.get("details") or {}).get("kind") != "fx"
                        and (p.get("details") or {}).get("basis") == "unclear")
    return {"n": len(wait) + len(wait_picks), "amount_rub": round(amount, 2),
            "names": [t.get("name") or t.get("secid") or "?" for t in wait][:10] + [p.get("name") or "?" for p in wait_picks][:10],
            "unclear_n": unclear_trades + unclear_picks}


def _real_trades(trades: list[dict[str, Any]], fund: list[tuple[str, float]],
                 rates: list[tuple[str, float]], today: str) -> list[dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}
    for t in trades:
        if _basis(t) not in ("manual", "confirmed"):
            continue   # предположение, «не покупал», «не удалось проверить» — не настоящие деньги
        if t.get("status") == "closed" and t.get("exit_basis") == "unclear":
            continue   # выход проверить не удалось — учтено в pending.unclear_n, в итог не входит
        key = family(t.get("signal_type"))
        key = key if key in REAL_TITLES else "rules"
        row = rows.setdefault(key, _row(key, REAL_TITLES[key]))
        # Вход настоящий, а выход — пока предположение: считаем как открытую (до цены сигнала продажи)
        exit_waits = t.get("status") == "closed" and t.get("exit_basis") == "assumed"
        is_open = t.get("status") != "closed" or exit_waits
        d0 = _day(t.get("opened_at"))
        # Открытая сделка — по дню последней записанной цены, а не «сегодня»: фонд и бумага за один и тот же срок
        d1 = _day(t.get("closed_at")) if t.get("status") == "closed" else _day(t.get("updated_at")) or d0
        if not d0 or not d1 or not d0 <= d1 <= today:
            row["skipped"] += 1
            continue
        amount = float(t.get("amount_rub") or 0)
        pct = trade_result_pct(t, _days(d0, d1))
        if amount <= 0 or pct is None:
            row["skipped"] += 1   # сумма не указана — рубли посчитать не из чего
            continue
        counted = row["n"]
        _add(row, t.get("name") or t.get("secid") or "?", amount, pct, fund_pct(fund, d0, d1, rate_series=rates),
             d0, d1, is_open)
        if row["n"] > counted:
            row["exit_waits"] = row.get("exit_waits", 0) + int(exit_waits)
            if t.get("price_src") == "signal":   # только по тем, что вошли в цифру
                row["by_signal_price"] = row.get("by_signal_price", 0) + 1
            if t.get("rule_rev"):
                row.setdefault("_revs", set()).add(str(t["rule_rev"]))
            if (t.get("direction") or 1) < 0 and t.get("sec_type") == "stock":
                row["_short_borrow"] = True
    for row in rows.values():
        if row["skipped"]:
            row["notes"].append(f"без суммы или цены, не посчитано: {row['skipped']}")
        if row["open_n"]:
            row["notes"].append(f"ещё открыто: {row['open_n']} — цифра изменится")
        if row.pop("exit_waits", 0):
            row["notes"].append("у части сделок выход ждёт подтверждения портфелем")
        n_signal = row.pop("by_signal_price", 0)
        if n_signal:
            row["notes"].append(f"по цене сигнала, а не вашей: {n_signal} — штуки по портфелю, цену можно исправить")
        row["rule_revs"] = sorted(row.pop("_revs", set()))
        if row["rule_revs"]:
            row["notes"].append(f"версии правил: {', '.join(row['rule_revs'])}")
        if row.pop("_short_borrow", False):
            row["notes"].append(f"перенос шорта (сделка): {learning.SHORT_BORROW_ANNUAL_PCT:g}% годовых")
    return [_finish(r) for r in rows.values() if r["n"] or r["skipped"]]


def _real_bonds(picks: list[dict[str, Any]], bond_tr: dict[str, list[tuple[str, float]]],
                fund: list[tuple[str, float]], rates: list[tuple[str, float]], today: str) -> list[dict[str, Any]]:
    bought = _row("bond_picks", "Подбор облигаций (куплено)")
    swaps = _row("bond_swaps", "Замены облигаций (оценка)")
    swaps["estimate"], swaps["result_rub"], swaps["fund_rub"] = True, None, None
    legacy_bought = legacy_swaps = 0
    for p in picks:
        details = p.get("details") or {}
        qty, price = float(p.get("bought_qty") or 0), float(p.get("bought_price") or 0)
        d0 = _day(p.get("bought_at"))
        if (details.get("basis") or "manual") not in ("manual", "confirmed"):
            continue   # «Купил» / «Продал» одним нажатием, портфель ещё не подтвердил
        if details.get("kind") == "fx":
            continue   # валютные — страховка от рубля, не выгода: в книгу пользы не входят (ряд цен в процентах валютного номинала)
        used_default_face = not (details.get("face_rub") or (details.get("facevalue") and details.get("fx_rate")))
        if p.get("kind") in ("pick", "week") and p.get("status") == "bought":
            series = sorted(bond_tr.get(p.get("secid") or "") or [])
            a, b = (_at(series, d0), _at(series, today)) if d0 else (None, None)
            if not (qty > 0 and price > 0 and a and b and a[1] > 0 and b[1] > 0
                    and _days(a[0], d0) <= FUND_GAP_DAYS and b[0] >= d0):
                bought["skipped"] += 1
                continue
            amount = qty * (price / 100 * _face_rub(p) + float(details.get("accrued") or 0))
            pct = (b[1] / a[1] - 1) * 100 - BOND_COMMISSION_PCT   # цена + купоны, минус комиссия покупки
            fund_result = fund_pct(fund, a[0], b[0], rate_series=rates)
            _add(bought, p.get("name") or p.get("secid") or "?", amount, pct, fund_result, a[0], b[0], True)
            legacy_bought += int(used_default_face and fund_result[0] is not None)
        elif p.get("kind") == "swap" and p.get("status") == "sold":
            gain = details.get("gain_pp")
            if not (qty > 0 and price > 0 and d0 and gain and d0 <= today):
                swaps["skipped"] += 1   # признаки А и Д — про риск, прибавки доходности у них нет
                continue
            proceeds, days = qty * price / 100 * _face_rub(p), _days(d0, today)
            saved = proceeds * gain / 100 * days / 365
            legacy_swaps += int(used_default_face)
            swaps["n"] += 1
            swaps["invested_rub"] += proceeds
            swaps["diff_rub"] += saved
            swaps["diff_net_rub"] += after_tax(saved)
            swaps["items"].append({"name": p.get("name") or "?", "amount_rub": round(proceeds, 2), "from": d0, "to": today,
                                   "open": True, "result_rub": None, "fund_rub": None, "diff_rub": round(saved, 2)})
    if bought["skipped"]:
        bought["notes"].append(f"не хватает данных для оценки: {bought['skipped']}")
    if bought["n"]:
        bought["notes"].append("расчёт по ценам облигаций и купонам до последней доступной даты")
    if swaps["skipped"]:
        swaps["notes"].append(f"замены без оценки прибавки доходности: {swaps['skipped']}")
    if swaps["n"]:
        swaps["notes"].append("оценка: сумма продажи × прибавка доходности × срок; в общий итог не входит")
    for row, count in ((bought, legacy_bought), (swaps, legacy_swaps)):
        if count:
            row["notes"].append(f"Для старых записей без номинала ({count}) принят номинал 1 000 ₽ за бумагу.")
    return [_finish(r) for r in (bought, swaps) if r["n"] or r["skipped"]]


def idea_net_pct(idea: dict[str, Any]) -> float | None:
    """Результат идеи журнала с учётом направления и издержек:
    excess = направление × (бумага − индекс) − издержки, значит результат = excess + направление × индекс."""
    if idea.get("excess_pct") is None or idea.get("bench_return_pct") is None:
        return None
    raw_dir = idea.get("direction")
    if raw_dir == 0:
        return None
    sign = 1 if raw_dir is None or raw_dir > 0 else -1
    return idea["excess_pct"] + sign * idea["bench_return_pct"]


def _paper_ideas(ideas: list[dict[str, Any]], fund: list[tuple[str, float]],
                 rates: list[tuple[str, float]], today: str, current_only: bool = False) -> list[dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}
    for i in ideas:
        if i.get("source_type") not in ("market_idea", "shadow_hypothesis", None):
            continue   # тревоги по бумагам портфеля — не ставки по 10 тыс. ₽ к фонду
        if i.get("eval_quality") not in (None, "", "complete"):
            continue   # неполные оценки не смешиваем со сравнимыми результатами
        # Даже без отправки предупреждение по своей позиции не является идеей для входа.
        kind = i.get("signal_type")
        signal = learning.SIGNALS.get(kind)
        if (kind in learning.PROTECTIVE_SIGNALS or (signal and not signal.tradeable)
                or kind in {"stock_peak", "stock_drop_watch", "bond_yield_jump", "llm_portfolio", "llm_portfolio_pro"}):
            continue
        fam = family(kind)
        if fam == "weekly_thesis" or fam not in PAPER_TITLES:
            continue   # тезисы считаются по своей книге — второй раз не берём
        rev = str(i.get("rule_rev") or "").strip()
        if current_only and (cur := learning.current_rule_rev(i.get("signal_type") or "")) and rev != cur:
            continue
        quiet = i.get("source_type") == "shadow_hypothesis"
        key = f"{fam}:{'quiet' if quiet else 'shown'}"
        row = rows.setdefault(key, _row(key, PAPER_TITLES[fam] + (" — тихие" if quiet else " — показанные")))
        pct, d0, d1 = idea_net_pct(i), i.get("entry_date"), i.get("eval_date")
        if pct is None or not d0 or not d1 or not d0 <= d1 <= today:
            row["skipped"] += 1
            continue
        counted = row["n"]
        _add(row, i.get("name") or i.get("secid") or i.get("ticker_or_isin") or "?", PAPER_RUB, pct,
             fund_pct(fund, d0, d1, rate_series=rates), d0, d1)
        if row["n"] > counted:
            row.setdefault("_revs", set()).add(rev or "без версии")
            sig = learning.SIGNALS.get(i.get("signal_type"))
            if (i.get("direction") or 1) < 0 and sig and (sig.short or sig.key in ("llm_market", "weekly_review_idea")):
                row.setdefault("_borrows", set()).add(learning.short_borrow_annual_pct(i.get("signal_type")))
    for row in rows.values():
        row["rule_revs"], row["scope"] = sorted(row.pop("_revs", set())), ("current_rule" if current_only else "all_versions")
        if row["rule_revs"]:
            row["notes"].append(("текущее правило" if current_only else "все версии правил") + ": " + ", ".join(row["rule_revs"]))
        if borrows := sorted(row.pop("_borrows", set())):
            row["notes"].append("перенос шорта (модель): " + ", ".join(f"{b:g}%" for b in borrows) + " годовых")
        if row["skipped"]:
            row["notes"].append(f"нет цены фонда или итога, не посчитано: {row['skipped']}")
    return [_finish(r, keep_items=10) for r in rows.values() if r["n"] or r["skipped"]]


def _paper_theses(theses: list[dict[str, Any]], fund: list[tuple[str, float]],
                  rates: list[tuple[str, float]], today: str) -> list[dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}
    for t in theses:
        if t.get("status") not in ("shown", "passed"):
            continue   # отсечённые проверками пользователю бы не показали
        mode = t.get("mode") or "dry"
        row = rows.setdefault(mode, _row(f"weekly_thesis:{mode}",
                                         "Тезис недели — " + ("сухой режим" if mode == "dry" else "боевые тезисы на бумаге")))
        pct, d0, d1 = t.get("rules_ret_pct"), t.get("entry_date"), t.get("rules_exit_date")
        if not (d1 or t.get("rules_exit")):
            row["open_n"] += 1   # срок ещё идёт
            continue
        if pct is None or not d0 or not d1 or not d0 <= d1 <= today:
            row["skipped"], row["_unfinished"] = row["skipped"] + 1, row.get("_unfinished", 0) + 1
            continue
        _add(row, f"{t.get('name') or t.get('ticker') or '?'} ({t.get('llm_model') or '?'})", PAPER_RUB,
             pct - THESIS_COSTS_PCT, fund_pct(fund, d0, d1, rate_series=rates), d0, d1)
    for row in rows.values():
        if row["open_n"]:
            row["notes"].append(f"ещё идёт срок: {row['open_n']}")
            row["open_n"] = 0
        if unfinished := row.pop("_unfinished", 0):
            row["notes"].append(f"незавершённый расчёт (выход без итога): {unfinished}")
        if row["skipped"] > unfinished:
            row["notes"].append(f"нет цены фонда или исторической ставки: {row['skipped'] - unfinished}")
        if row["n"]:
            row["notes"].append(f"издержки тезиса: {THESIS_COSTS_PCT:g} п.п. (по закрытию, как в weekly_thesis)")
    return [_finish(r) for r in rows.values() if r["n"] or r["skipped"]]


_FORMAL_PRICE_KEYS = frozenset({
    "stock_spike_short",
    "stock_dip_buy",
    "ofz_yield_buy",
    "anomaly_up_short",
    "anomaly_down_buy",
})


def _annotate_quality_status(groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Помечает отключённые источники сигналов в таблице качества как архив (работает и на старом кэше)."""
    if not groups:
        return []
    try:
        import agent_brain
        llm_on = bool(agent_brain.llm_market_ideas_enabled())
        formal_on = bool(agent_brain.formal_price_signals_enabled())
    except Exception:  # noqa: BLE001
        llm_on = False
        formal_on = False
    title_to_key = {sig.title: sig.key for sig in learning.SIGNALS.values()}
    out: list[dict[str, Any]] = []
    for raw in groups:
        g = dict(raw)
        key = g.get("key") or title_to_key.get(g.get("title") or "")
        if key:
            g["key"] = key
        if key in ("llm_outlook", "weekly_review_idea"):
            g["archived"] = True
            g["status_label"] = "отключено · архив"
            g["status_note"] = "Новые идеи этого типа больше не создаются. Оценка старых записей продолжается."
        elif key == "llm_market" and not llm_on:
            g["archived"] = True
            g["status_label"] = "отключено · архив"
            g["status_note"] = (
                "Модуль отключён с 19.11, новые идеи не создаются; "
                "в подсчёт доходят только старые идеи после срока. Сам не включится."
            )
        elif key in _FORMAL_PRICE_KEYS and not formal_on:
            g["archived"] = True
            g["status_label"] = "отключено · архив"
            g["status_note"] = "Формальные ценовые сигналы отключены, новые идеи не создаются. Сами не включатся."
        elif key == "llm_market" or key in _FORMAL_PRICE_KEYS:
            g.pop("archived", None)
            g.pop("status_label", None)
            g.pop("status_note", None)
        out.append(g)
    return out


def quality(ideas, picks, history, fund, today):
    """Равные веса, раздельно по версии, сроку и источнику. Только точные цены LQDT."""
    from statistics import median
    prices = dict(fund)
    groups = {}

    def add(key, title, rev, term, source, start, end, result, waiting=False):
        rev = str(rev or "").strip()
        group = groups.setdefault((key, rev, term, source), dict(
            key=key, title=title, rev=rev or "без версии", term=term, source=source,
            pending=0, missing=0, values=[]))
        if waiting:
            group["pending"] += 1
        elif (result is None or not start or not end or not start < end <= today
              or not math.isfinite(result) or not (prices.get(start, 0) > 0 and prices.get(end, 0) > 0)):
            group["missing"] += 1
        else:
            group["values"].append(round(result - (prices[end] / prices[start] - 1) * 100, 6))

    for idea in ideas:
        key = idea.get("signal_type")
        signal = learning.SIGNALS.get(key)
        if (not signal or not signal.tradeable or key in learning.PROTECTIVE_SIGNALS
                or key in {"weekly_thesis", "stock_peak", "stock_drop_watch", "bond_yield_jump",
                           "llm_portfolio", "llm_portfolio_pro"}
                or idea.get("source_type") not in ("market_idea", "shadow_hypothesis")):
            continue
        source = "Для показа" if idea["source_type"] == "market_idea" else "Без уведомления"
        result = idea_net_pct(idea) if idea.get("eval_quality") in (None, "", "complete") else None
        add(key, signal.title, idea.get("rule_rev"), f"{idea.get('horizon_days') or '—'} торг. дн.",
            source, idea.get("entry_date"), idea.get("eval_date"), result)

    eligible = {(p.get("run_id"), p.get("isin"), p.get("account_id")) for p in picks
                if p.get("kind") == "pick" and (p.get("details") or {}).get("kind") not in (None, "fx")}
    seen = set()
    for item in history:
        if (item["run"], item["isin"], item["account"]) not in eligible:
            continue
        ident = (item["day"], item["isin"], str(item["rev"] or "").strip())
        if ident in seen or item["day"] > today:
            continue
        seen.add(ident)
        for days in (30, 90, 180):
            start, end, result = item["returns"].get(days, (None, None, None))
            add("pick", "Подбор облигаций", item["rev"], f"{days} кал. дн.", "Для показа",
                start, end, result - 2 * BOND_COMMISSION_PCT if result is not None else None,
                waiting=_days(item["day"], today) <= days + (7 if result is None else 0))

    for group in groups.values():
        values = group.pop("values")
        group.update(n=len(values), wins=sum(v > 0 for v in values), ties=values.count(0),
                     mean=round(sum(values)/len(values), 2) if values else None,
                     median=round(median(values), 2) if values else None)
    return _annotate_quality_status(sorted(groups.values(), key=lambda g: (g["source"] != "Для показа", g["title"], g["rev"])))


def execution_vs_advice(picks: list[dict]) -> list[dict]:
    """По одной записи на исполненную рекомендацию, включая сделки без нажатия кнопки."""
    from statistics import median
    from pit_store import confirmed_execution

    sides = {False: [], True: []}
    for pick in picks:
        if fill := confirmed_execution(pick):
            sides[fill["selling"]].append(fill)
    return [
        {"side": "Продажи" if selling else "Покупки", "n": len(rows),
         "within": sum(r["bps"] <= 0 for r in rows),
         "less": sum(r["quantity"] < r["suggested"] for r in rows),
         "more": sum(r["quantity"] > r["suggested"] for r in rows),
         "median_bps": round(median(r["bps"] for r in rows), 2)}
        for selling, rows in sides.items() if rows
    ]


def build(data: dict[str, Any], today: str, *, current_only: bool = False) -> dict[str, Any]:
    """Книга пользы из готовых данных (чистая функция).
    data: trades (user_trades + signal_type идеи), ideas (оценённые идеи журнала), picks (bond_picks),
    theses (weekly_theses), llm ({'cost_rub', 'since'}), fund ([(день, цена пая)]), bond_tr ({secid: [(день, tr)]}),
    rate_series (исторический ряд ключевой ставки [(день, %)] — запасной вариант, если цены фонда нет)."""
    fund = sorted(data.get("fund") or [])
    rates = _norm_rates(data.get("rate_series"))
    real = (_real_trades(data.get("trades") or [], fund, rates, today)
            + _real_bonds(data.get("picks") or [], data.get("bond_tr") or {}, fund, rates, today))
    paper = (_paper_ideas(data.get("ideas") or [], fund, rates, today, current_only=current_only)
             + _paper_theses(data.get("theses") or [], fund, rates, today))
    llm = data.get("llm") or {}
    cost = round(float(llm.get("cost_rub") or 0), 2)
    counted = [r for r in real if r["n"] and not r.get("estimate")]
    diff, diff_net = sum(r["diff_rub"] for r in counted), sum(r["diff_net_rub"] for r in counted)

    have = {r["key"] for r in real if r["n"]} | {r["key"].split(":")[0] for r in paper if r["n"]}
    waiting = [{"title": title, "why": why} for key, title, why in (
        ("bond_picks", "Подбор облигаций", "ни одной покупки по подбору портфель пока не показал"),
        ("bond_swaps", "Замены облигаций", "ни одной продажи «на вылет» портфель пока не показал"),
        ("weekly_thesis", "Тезис недели", "ждём итогов проверки тезисов"),
        ("div_rally", "Дивидендное ралли", "сигналов пока нет"),
        ("llm", "Идеи нейросети", "оценённых идей пока нет"),
    ) if key not in have]
    return {
        "updated": today,
        "execution": execution_vs_advice(data.get("picks") or []),
        "quality": quality(data.get("ideas") or [], data.get("picks") or [],
                           data.get("history") or [], fund, today) if not current_only else [],
        "fund": FUND,
        "fund_last_day": fund[-1][0] if fund else None,
        "fund_by_rate": sum(r["by_rate"] for r in real + paper),
        "alerts_excluded": True,
        "versions_scope": "current_rule" if current_only else "all_versions",
        "real": real,
        "paper": paper,
        "waiting": waiting,
        "pending": _pending(data.get("trades") or [], data.get("picks") or []),
        "llm_cost_rub": cost,
        "llm_since": llm.get("since"),
        "total": {
            "n": sum(r["n"] for r in counted),
            "open_n": sum(r["open_n"] for r in counted),
            "invested_rub": round(sum(r["invested_rub"] for r in counted), 2),
            "diff_rub": round(diff, 2),
            "diff_net_rub": round(diff_net, 2),
            "with_costs_rub": round(diff_net - cost, 2),   # на руки и за вычетом платы нейросетям
        },
        "paper_rub": PAPER_RUB,
    }


# ---------------------------------------------------------------------------
# Сбор данных (база + биржа) и показ
# ---------------------------------------------------------------------------

def _closes(secid: str, kind: str, start: str, field: str = "close", refresh_bars: bool = True) -> list[tuple[str, float]]:
    if refresh_bars:
        try:
            mh.ensure_bars(secid, kind, start)
        except Exception as exc:  # noqa: BLE001  биржа не ответила — считаем по тому, что уже в базе
            print(f"[benefit_book] {secid}: история не обновилась: {exc}")
    return [(b["trade_date"], b[field]) for b in db.get_bars(secid, start) if b.get(field)]


def _rate_series(start: str, refresh_bars: bool) -> list[tuple[str, float]]:
    pts: list[tuple[str, float]] = []
    with db.get_conn() as conn:
        for created_at, entry_date, raw in conn.execute(
            "SELECT created_at, entry_date, regime FROM sent_ideas WHERE regime IS NOT NULL ORDER BY id ASC"
        ):
            try:
                kr = (json.loads(raw) or {}).get("key_rate")
            except (TypeError, ValueError):
                continue
            if (day := _day(created_at) or entry_date) and kr is not None:
                pts.append((day, kr))
    if refresh_bars:
        try:
            from moex_client import get_key_rate_history
            official = get_key_rate_history((date.fromisoformat(start) - timedelta(days=400)).isoformat())
            if official:
                return _norm_rates(official)
        except Exception as exc:  # noqa: BLE001
            print(f"[benefit_book] история ключевой ставки не обновилась: {exc}")
    return _norm_rates(pts)


def gather(today: str, refresh_bars: bool = True) -> dict[str, Any]:
    trades = []
    for t in db.get_trades():
        idea = db.get_idea(t["idea_id"]) if t.get("idea_id") else None
        trades.append({**t, "signal_type": (idea or {}).get("signal_type"), "rule_rev": (idea or {}).get("rule_rev")})
    with db.get_conn() as conn:
        ideas = [dict(r) for r in conn.execute(
            "SELECT id, name, secid, ticker_or_isin, source_type, signal_type, rule_rev, direction, entry_date, eval_date, "
            "return_pct, bench_return_pct, excess_pct, horizon_days, eval_quality FROM sent_ideas "
            "WHERE COALESCE(in_stats, 0) = 1 AND evaluated_at IS NOT NULL AND excess_pct IS NOT NULL "
            "AND source_type IN ('market_idea', 'shadow_hypothesis') "
            "AND (eval_quality IS NULL OR eval_quality='complete')")]
        llm = conn.execute("SELECT COALESCE(SUM(cost_rub), 0), MIN(day) FROM llm_usage").fetchone()
    picks = db.get_bond_picks()
    try:
        import weekly_thesis
        theses = weekly_thesis.book()
    except Exception as exc:  # noqa: BLE001  книги тезисов может ещё не быть
        print(f"[benefit_book] тезисы не прочитались: {exc}")
        theses = []

    import pit_store
    try:
        history = pit_store.pick_history()
    except Exception as exc:
        print(f"[benefit_book] архив показов недоступен: {type(exc).__name__}")
        history = []
    starts = [item["day"] for item in history] + ([_day(t.get("opened_at")) for t in trades] + [i.get("entry_date") for i in ideas]
              + [_day(p.get("bought_at")) for p in picks] + [t.get("entry_date") for t in theses])
    first = min((d for d in starts if d), default=today)
    start = (date.fromisoformat(first) - timedelta(days=FUND_GAP_DAYS + 3)).isoformat()
    bond_tr = {p["secid"]: _closes(p["secid"], "bond", start, "tr", refresh_bars)
               for p in picks if p.get("status") == "bought" and p.get("kind") in ("pick", "week") and p.get("secid")
               and (p.get("details") or {}).get("kind") != "fx"
               and ((p.get("details") or {}).get("basis") or "manual") in ("manual", "confirmed")}
    return {"trades": trades, "history": history, "ideas": ideas, "picks": picks, "theses": theses,
            "llm": {"cost_rub": llm[0], "since": llm[1]},
            "fund": _closes(FUND, "share", start, "close", refresh_bars), "bond_tr": bond_tr,
            "rate_series": _rate_series(start, refresh_bars)}


def refresh(today: date | None = None, refresh_bars: bool = True) -> dict[str, Any]:
    """Раз в неделю: пересчитать книгу и положить в agent_state. Ничего никуда не шлёт."""
    day = (today or datetime.now(mh.MOSCOW_TZ).date()).isoformat()
    book = build(gather(day, refresh_bars), day)
    db.set_state(STATE_KEY, book)
    print(f"[benefit_book] {day}: настоящих сделок {book['total']['n']}, против фонда {book['total']['diff_rub']:+.0f} ₽, "
          f"нейросети {book['llm_cost_rub']:.0f} ₽")
    return book


def site_view() -> dict[str, Any] | None:
    """Последняя посчитанная книга для сайта (без сети)."""
    book = db.get_state(STATE_KEY) or None
    if isinstance(book, dict) and book.get("quality"):
        return {**book, "quality": _annotate_quality_status(book.get("quality") or [])}
    return book
