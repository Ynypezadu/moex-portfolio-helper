"""Итог счёта против «ничего не делать» (М6, 17.11.2026): при каждой загрузке отчёта ВТБ пишем снимок счёта
(db.account_snapshots), раз в месяц сравниваем доходность счёта с поправкой на пополнения и выводы с тем, что дал бы
фонд денежного рынка (LQDT) и индекс облигаций RUCBTRNS за те же дни. Пользователю — одна-две строки на сайте;
остальное — для разбора разработчиком. Без нейросетей и Telegram."""
from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

import db

FUND = "LQDT"
INDEX = "RUCBTRNS"
MIN_GAP_DAYS = 25       # сравниваем снимки не ближе этого срока: «за месяц»
SHOW_DAYS = 10          # строка живёт на сайте столько дней после загрузки отчёта, по которому посчитана
STATE_LAST = "account_compare:last"
STATE_HISTORY = "account_compare:history"


def _d(s: str | None) -> date | None:
    try:
        return date.fromisoformat(str(s)[:10])
    except ValueError:
        return None


def _num(x: Any) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def build_snapshot(report: dict[str, Any], picks_bought: int = 0, ratings: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """Снимок счёта из разобранного отчёта ВТБ. None — у отчёта нет даты."""
    import target_portfolio as tp
    from ratings import is_low
    items = report.get("items") or []
    day = (report.get("report_date") or "")[:10]
    if not day:
        return {}
    cash = _num(report.get("cash_rub"))
    securities = sum(_num(i.get("value_rub")) for i in items)
    total = report.get("total_value_rub") or (securities + cash)
    classes = {"bond": 0.0, "stock": 0.0, "fund": 0.0}
    below = 0.0
    stocks: dict[str, list[float]] = {}
    ratings = ratings or {}
    for i in items:
        v = _num(i.get("value_rub"))
        if tp.is_bond(i):
            classes["bond"] += v
            row = ratings.get(i.get("isin"))
            if not tp.is_ofz(i) and row and row.get("rating") and is_low(row["rating"]):
                below += v
        elif tp.is_money_fund(i):
            classes["fund"] += v
        else:
            classes["stock"] += v
        if not tp.is_bond(i) and i.get("isin"):
            stocks[i["isin"]] = [_num(i.get("quantity")), v]
    pct = lambda x: round(x / total * 100, 2) if total else None  # noqa: E731
    cm = report.get("cash_movements") or {}
    external = cm.get("external") or []
    return {
        "report_date": day, "period_from": report.get("period_from"), "total_rub": total,
        "securities_rub": securities, "cash_rub": cash,
        "deposits_rub": round(sum(f["amount"] for f in external if f["amount"] > 0), 2),
        "withdrawals_rub": round(-sum(f["amount"] for f in external if f["amount"] < 0), 2),
        # раздел найден И в нём распознана хотя бы одна операция (пополнение, вывод или выплата): пустой разбор — не «потоков нет»
        "flows_known": bool(cm.get("found")) and bool(external or cm.get("income")),
        "details": {"bond_pct": pct(classes["bond"]), "stock_pct": pct(classes["stock"]), "fund_pct": pct(classes["fund"]),
                    "cash_pct": pct(cash), "below_a_minus_pct": pct(below),
                    "n_trades_report": len(report.get("trades") or []), "n_picks_bought": picks_bought,
                    "external": external, "income": cm.get("income") or [], "stocks": stocks},
    }


def dietz(v0: float, v1: float, flows: list[dict[str, Any]], d0: str, d1: str) -> float | None:
    """Доходность счёта за период в %, с поправкой на внешние пополнения и выводы (модифицированный Дитц:
    поток взвешен долей оставшегося срока). None — нет базы для расчёта."""
    a, b = _d(d0), _d(d1)
    if not a or not b or b <= a:
        return None
    span = (b - a).days
    net = sum(f["amount"] for f in flows)
    weighted = sum(f["amount"] * ((b - _d(f["date"])).days / span) for f in flows if _d(f["date"]))
    base = v0 + weighted
    if base <= 0:
        return None
    return (v1 - v0 - net) / base * 100


def _merge(snaps: list[dict[str, Any]], key: str, d0: str, d1: str) -> list[dict[str, Any]]:
    """Потоки/выплаты из нескольких отчётов за (d0, d1] без двойного счёта: на каждую (дата, сумма) — наибольшее
    число повторов среди отчётов (две одинаковые суммы в один день — законно, поэтому не set)."""
    best: Counter = Counter()
    for s in snaps:
        c = Counter((f["date"], round(f["amount"], 2)) for f in (s["details"].get(key) or []) if d0 < f["date"] <= d1)
        for k, n in c.items():
            best[k] = max(best[k], n)
    return [{"date": k[0], "amount": k[1]} for k, n in sorted(best.items()) for _ in range(n)]


def _covered(snaps: list[dict[str, Any]], d0: str) -> bool:
    """Отчёты после d0 покрывают период без дыр и в каждом есть раздел «Движение денежных средств»."""
    cursor = _d(d0)
    for s in snaps:
        start = _d(s.get("period_from"))
        if not s.get("flows_known") or not start or start > cursor + timedelta(days=1):
            return False
        cursor = _d(s["report_date"])
    return True


def _series_pct(series: list[tuple[str, float]], d0: str, d1: str) -> float | None:
    import benefit_book as bb
    a, b = bb._at(series, d0), bb._at(series, d1)
    if a and b and a[1] > 0 and bb._days(a[0], d0) <= bb.FUND_GAP_DAYS and bb._days(b[0], d1) <= bb.FUND_GAP_DAYS:
        return (b[1] / a[1] - 1) * 100
    return None


def compare(prev: dict[str, Any], cur: dict[str, Any], snaps: list[dict[str, Any]], fund: list[tuple[str, float]],
            index: list[tuple[str, float]], rate_pct: float | None = None) -> dict[str, Any]:
    """Счёт между двумя снимками против фонда денежного рынка и индекса облигаций. snaps — все снимки (для потоков)."""
    import benefit_book as bb
    d0, d1 = prev["report_date"], cur["report_date"]
    between = [s for s in snaps if d0 < s["report_date"] <= d1]
    known = _covered(between, d0)
    flows = _merge(between, "external", d0, d1) if known else []
    income = _merge(between, "income", d0, d1)
    v0, v1 = _num(prev["total_rub"]), _num(cur["total_rub"])
    account = dietz(v0, v1, flows, d0, d1)
    fund_pct, fund_basis = bb.fund_pct(fund, d0, d1, rate_pct)
    profit = v1 - v0 - sum(f["amount"] for f in flows)
    coupons = sum(f["amount"] for f in income)
    p_stocks, c_stocks = prev["details"].get("stocks") or {}, cur["details"].get("stocks") or {}
    stock_effect = 0.0
    for isin, (q0, val0) in p_stocks.items():
        if isin in c_stocks and q0 > 0 and c_stocks[isin][0] > 0:
            q1, val1 = c_stocks[isin]
            stock_effect += min(q0, q1) * (val1 / q1 - val0 / q0)
    bonds = profit - coupons - stock_effect
    return {
        "from": d0, "to": d1, "days": (_d(d1) - _d(d0)).days, "flows_known": known,
        "net_flows_rub": round(sum(f["amount"] for f in flows), 2),
        "account_pct": None if account is None else round(account, 2),
        "fund_pct": None if fund_pct is None else round(fund_pct, 2), "fund_basis": fund_basis,
        "index_pct": None if (x := _series_pct(index, d0, d1)) is None else round(x, 2),
        "profit_rub": round(profit, 2),
        "parts_rub": {"coupons": round(coupons, 2), "bonds": round(bonds, 2), "stocks": round(stock_effect, 2)},
        "prev_details": prev["details"].get("bond_pct"), "details": cur["details"],
    }


def _money(x: float) -> str:
    return f"{abs(x):,.0f}".replace(",", " ")


def _pc(x: float, sign: bool = True) -> str:
    return (f"{x:+.1f}" if sign else f"{x:.1f}").replace(".", ",")


def line(res: dict[str, Any]) -> str | None:
    """Строка для сайта. None — считать нечем (нет доходности счёта или фонда)."""
    if res.get("account_pct") is None or res.get("fund_pct") is None:
        return None
    if not res.get("flows_known"):
        return None  # пополнения неизвестны — они выглядели бы доходом; снимок сохраняется, человеку не показываем
    gap = res["account_pct"] - res["fund_pct"]
    verdict = "лучше" if gap > 0 else "хуже" if gap < 0 else "вровень с"
    days = res.get("days") or 0
    span = "За месяц" if 28 <= days <= 31 else f"За {days} дн."
    text = f"{span} счёт {_pc(res['account_pct'])}% — {verdict} фонда денежного рынка ({_pc(res['fund_pct'])}%)"
    text += f" на {_pc(abs(gap), False)} п.п." if gap else ""
    text += "."
    parts = res["parts_rub"]
    names = {"coupons": "купоны и дивиденды", "bonds": "остальное (переоценка облигаций, комиссии, налоги)", "stocks": "акции"}
    key = max(parts, key=lambda k: abs(parts[k]), default=None)
    if key and abs(parts[key]) >= 1:
        text += f" Больше всего повлияли: {names[key]} ({'+' if parts[key] >= 0 else '−'}{_money(parts[key])} ₽)."
    return text


def default_fund_series(start: str) -> list[tuple[str, float]]:
    import benefit_book as bb
    return bb._closes(FUND, "share", start, "close")


def default_index_series(start: str) -> list[tuple[str, float]]:
    import benefit_book as bb
    return bb._closes(INDEX, "index", start, "tr")


def maybe_compute(snaps: list[dict[str, Any]], fund_fn: Callable[[str], list[tuple[str, float]]] = default_fund_series,
                  index_fn: Callable[[str], list[tuple[str, float]]] = default_index_series,
                  rate_pct: float | None = None) -> dict[str, Any] | None:
    """Раз в месяц: последний снимок против последнего, который старше него не меньше MIN_GAP_DAYS. Результат — в
    agent_state (последний и история), на сайте его покажет site_view."""
    if len(snaps) < 2:
        return None
    cur = snaps[-1]
    last = db.get_state(STATE_LAST) or {}
    gap = (_d(cur["report_date"]) - _d(last["to"])).days if last.get("to") else None
    # тот же отчёт загрузили повторно (поправили разбор, снимок обновился) — пересчитываем; ближе месяца к прошлому — нет
    if gap is not None and gap != 0 and gap < MIN_GAP_DAYS:
        return None
    cutoff = (_d(cur["report_date"]) - timedelta(days=MIN_GAP_DAYS)).isoformat()
    older = [s for s in snaps if s["report_date"] <= cutoff]
    if not older:
        return None
    prev = older[-1]
    start = (_d(prev["report_date"]) - timedelta(days=12)).isoformat()
    res = compare(prev, cur, snaps, fund_fn(start), index_fn(start), rate_pct)
    res["computed_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    db.set_state(STATE_LAST, res)
    history = [h for h in (db.get_state(STATE_HISTORY) or []) if h.get("to") != res["to"]]
    db.set_state(STATE_HISTORY, (history + [res])[-36:])
    return res


def record(
    report: dict[str, Any], *, account_id: str | None = None, account_type: str | None = None
) -> dict[str, Any] | None:
    """Вызывается при загрузке отчёта: пишет снимок и, для БС, считает месячное сравнение с фондом. Не роняет загрузку."""
    try:
        since = (_d(report.get("report_date")) or date.today()) - timedelta(days=35)
        acc_id = account_id or report.get("account_id")
        acc_type = account_type or report.get("account_type") or "broker"
        bought = sum(1 for p in db.get_bond_picks(since.isoformat(), account_id=acc_id) if p.get("status") == "bought")
        snap = build_snapshot(report, bought, db.get_ratings())
        if not snap:
            return None
        db.save_account_snapshot(snap, account_id=acc_id)
        if acc_type != "broker":
            return None
        return maybe_compute(db.get_account_snapshots(account_type="broker"))
    except Exception as exc:  # noqa: BLE001
        print(f"[account_compare] {exc}")
        return None


def site_view(today: date | None = None) -> str | None:
    """Строка под суммой счёта: только первые SHOW_DAYS дней после расчёта."""
    last = db.get_state(STATE_LAST)
    if not last or not last.get("computed_at"):
        return None
    try:
        age = ((today or date.today()) - datetime.fromisoformat(last["computed_at"]).date()).days
    except ValueError:
        return None
    return line(last) if 0 <= age <= SHOW_DAYS else None
