"""Проверка сигналов агента на истории MOEX.

Каждый формализованный сигнал из learning.SIGNALS прогоняется по дневной истории:
вход по закрытию дня сигнала, выход через horizon_days торговых дней, результат сравнивается
с индексом (MCFTR — IMOEX с дивидендами — для акций, RGBITR для облигаций) с учётом издержек.

Защита от самообмана:
- данные до SPLIT_DATE — обучающий период, после — проверочный; выводы делаются по проверочному;
- по одной бумаге новый случай сигнала засчитывается только после выхода из предыдущего
  (одно движение рынка не превращается в десяток «подтверждений»).

Известные ограничения: выборка акций — исторические квартальные срезы IMOEX, облигаций — текущий портфель
(бумаги, исчезнувшие с биржи, не попадают). Дивиденды учтены и у акций (dohod.ru), и у индекса (MCFTR);
сигналы по-прежнему срабатывают по цене закрытия.

Запуск вручную: .venv/bin/python backtest.py
"""
from __future__ import annotations

import time
from bisect import bisect_left, bisect_right
from datetime import date, timedelta
from typing import Any, Callable

import db
import learning
import market_history as mh
from moex_client import BASE_URL, _as_list, _get_json, get_index_constituents, get_key_rate_history

SPLIT_DATE = "2024-01-01"
STOCK_START = "2019-01-01"
MIN_BACKTEST_EVENTS = 1000  # обычно их около 10 000; намного меньше — значит, данные не загрузились
BOND_START = "2022-06-01"   # после открытия рынка облигаций в 2022 году
MAX_GAP_DAYS = 7            # пропуск торгов длиннее — не считаем дневное изменение (например, весна 2022)

Event = tuple[str, float, str]   # (дата входа, превышение над индексом в %, дата выхода)


def _tqbr_names() -> dict[str, str]:
    """Короткие названия акций с доски TQBR — те же, по которым живой агент определяет 1-й эшелон."""
    data = _get_json(
        f"{BASE_URL}/engines/stock/markets/shares/boards/TQBR/securities.json",
        params={"iss.meta": "off", "iss.only": "securities", "securities.columns": "SECID,SHORTNAME"},
    )
    return {r["SECID"]: r.get("SHORTNAME") or "" for r in _as_list(data.get("securities", {}))}


def _daily_changes(bars: list[dict[str, Any]]) -> list[float | None]:
    """Изменение закрытия к предыдущему торговому дню (None после длинного перерыва в торгах)."""
    out: list[float | None] = [None]
    for prev, cur in zip(bars, bars[1:]):
        gap = (date.fromisoformat(cur["trade_date"]) - date.fromisoformat(prev["trade_date"])).days
        out.append(cur["close"] / prev["close"] - 1 if gap <= MAX_GAP_DAYS and prev["close"] else None)
    return out


def _collect_events(
    bars: list[dict[str, Any]],
    bench: list[dict[str, Any]],
    signal_key: str,
    condition: Callable[[int], bool],
    *,
    drop_reasons: dict[str, int] | None = None,
) -> list[Event]:
    """Проходит по истории одной бумаги и собирает непересекающиеся случаи сигнала."""
    signal = learning.SIGNALS[signal_key]
    horizon = signal.horizon_days
    costs = learning.trade_costs_pct(signal, horizon, signal.direction)
    events: list[Event] = []
    i = 1
    while i < len(bars) - horizon:
        if not condition(i):
            i += 1
            continue
        # Сигнал виден только после закрытия дня i, поэтому вход — по следующему закрытию
        if i + 1 + horizon >= len(bars):
            if drop_reasons is not None:
                drop_reasons["insufficient_bars"] = drop_reasons.get("insufficient_bars", 0) + 1
            break
        entry, exit_ = bars[i + 1], bars[i + 1 + horizon]
        expected_entry_day = (date.fromisoformat(bars[i]["trade_date"]) + timedelta(days=1)).isoformat()
        idx_pair, reason = learning.check_eval_window(entry, exit_, bench, horizon, entry_day=expected_entry_day)
        if idx_pair is not None:
            j0, j1 = idx_pair
            ret = exit_["tr"] / entry["tr"] - 1
            bench_ret = bench[j1]["tr"] / bench[j0]["tr"] - 1
            events.append((entry["trade_date"], learning.excess_return_pct(signal.direction, ret, bench_ret, costs),
                           exit_["trade_date"]))
        elif drop_reasons is not None and reason:
            drop_reasons[reason] = drop_reasons.get(reason, 0) + 1
        i += horizon + 1  # следующий случай — только после выхода из этого
    return events


def _closed(bars: list[dict[str, Any]], closed_day: str) -> list[dict[str, Any]]:
    return [b for b in bars if b["trade_date"] <= closed_day and b.get("tr")]


class IndexMembership:
    """Кто был в индексе на каждую дату. Если брать только нынешний состав, из проверки выпадают
    компании, которые упали и вылетели из индекса, и результаты выглядят лучше настоящих."""

    def __init__(self, snapshots: dict[str, set[str]], names: dict[str, str] | None = None):
        self.dates = sorted(snapshots)
        self.snapshots = snapshots
        self.names = names or {}

    def universe(self) -> list[str]:
        return sorted(set().union(*self.snapshots.values())) if self.snapshots else []

    def has(self, secid: str, day: str) -> bool:
        k = bisect_right(self.dates, day) - 1
        return k >= 0 and secid in self.snapshots[self.dates[k]]


def load_index_membership(closed_day: str, log: Callable[[str], None]) -> IndexMembership:
    """Состав IMOEX раз в квартал: индекс пересматривается четыре раза в год."""
    snapshots: dict[str, set[str]] = {}
    names: dict[str, str] = {}
    year = int(STOCK_START[:4])
    while str(year) <= closed_day[:4]:
        for month in (1, 4, 7, 10):
            planned = date(year, month, 15)
            for shift in range(5):  # на выходные и праздники биржа состав не отдаёт
                day = (planned + timedelta(days=shift)).isoformat()
                if day > closed_day:
                    break
                rows = [r for r in get_index_constituents("IMOEX", on_date=day) if r.get("secid")]
                if rows:
                    snapshots[day] = {r["secid"] for r in rows}
                    names.update({r["secid"]: r.get("name") for r in rows})
                    break
                time.sleep(0.05)
        year += 1
    log(f"  состав индекса: {len(snapshots)} срезов, всего бумаг {len(set().union(*snapshots.values())) if snapshots else 0}")
    return IndexMembership(snapshots, names)


def backtest_stocks(
    closed_day: str,
    log: Callable[[str], None],
    *,
    drop_reasons: dict[str, int] | None = None,
) -> dict[str, list[Event]] | None:
    membership = load_index_membership(closed_day, log)
    universe = membership.universe()
    if not universe:
        log("[backtest] исторический состав IMOEX недоступен, прежнюю статистику сохраняем")
        return None
    imoex = _closed(mh.get_series("IMOEX", "index", STOCK_START), closed_day)
    imoex_change = dict(zip((b["trade_date"] for b in imoex), _daily_changes(imoex)))
    bench = _closed(mh.get_series(mh.total_return_benchmark("IMOEX"), "index", STOCK_START), closed_day)
    names = _tqbr_names()

    series: dict[str, list[dict[str, Any]]] = {}
    for n, secid in enumerate(universe, 1):
        try:
            series[secid] = _closed(mh.get_series(secid, "share", STOCK_START), closed_day)
        except Exception as exc:  # noqa: BLE001
            log(f"  {secid}: история не загружена ({exc})")
        if n % 10 == 0:
            log(f"  акции: загружено {n}/{len(universe)}")
        time.sleep(0.05)

    # «Топ ликвидных» на каждый день — как в живом агенте: 15 самых торгуемых по обороту
    turnover_by_day: dict[str, list[tuple[float, str]]] = {}
    for secid, bars in series.items():
        for b in bars:
            if membership.has(secid, b["trade_date"]):
                turnover_by_day.setdefault(b["trade_date"], []).append((b.get("value_rub") or 0.0, secid))
    top_by_day = {
        d: {s for _, s in sorted(items, reverse=True)[: learning.TOP_LIQUID_STOCKS]}
        for d, items in turnover_by_day.items()
    }

    events: dict[str, list[Event]] = {}
    for secid, bars in series.items():
        changes = _daily_changes(bars)
        # Название ушедших с биржи бумаг есть только в старых составах индекса
        first_echelon = learning.is_first_echelon(names.get(secid) or membership.names.get(secid))

        def pct(i: int) -> float | None:
            return None if changes[i] is None else changes[i] * 100

        def vs_index(i: int) -> float | None:
            idx = imoex_change.get(bars[i]["trade_date"])
            return None if changes[i] is None or idx is None else (changes[i] - idx) * 100

        def liquid(i: int) -> bool:
            return first_echelon and secid in top_by_day.get(bars[i]["trade_date"], set())

        conditions: dict[str, Callable[[int], bool]] = {
            "stock_spike_short": lambda i: liquid(i) and (pct(i) or 0) >= learning.SPIKE_PCT,
            "stock_dip_buy": lambda i: liquid(i) and pct(i) is not None and pct(i) <= learning.DIP_PCT,
            "anomaly_up_short": lambda i: (pct(i) or 0) >= learning.ANOMALY_MOVE_PCT
                and (vs_index(i) or 0) >= learning.ANOMALY_VS_INDEX_PCT,
            "anomaly_down_buy": lambda i: pct(i) is not None and pct(i) <= -learning.ANOMALY_MOVE_PCT
                and vs_index(i) is not None and vs_index(i) <= -learning.ANOMALY_VS_INDEX_PCT,
            "stock_peak": lambda i: (pct(i) or 0) >= learning.PORTFOLIO_STOCK_MOVE_PCT,
            "stock_drop_watch": lambda i: pct(i) is not None and pct(i) <= -learning.PORTFOLIO_STOCK_MOVE_PCT,
            "big_up_short": lambda i: (pct(i) or 0) >= learning.BIG_MOVE_PCT,
            "big_down_buy": lambda i: pct(i) is not None and pct(i) <= -learning.BIG_MOVE_PCT,
        }
        for key, condition in conditions.items():
            # Случай считается, только если бумага в тот день уже была в индексе
            def counted(i: int, condition: Callable[[int], bool] = condition) -> bool:
                return membership.has(secid, bars[i]["trade_date"]) and condition(i)

            events.setdefault(key, []).extend(_collect_events(bars, bench, key, counted, drop_reasons=drop_reasons))
    events["momentum_buy"] = _momentum_events(series, bench, membership, drop_reasons=drop_reasons)
    return events


def _momentum_events(
    series: dict[str, list[dict[str, Any]]],
    bench: list[dict[str, Any]],
    membership: IndexMembership,
    *,
    drop_reasons: dict[str, int] | None = None,
) -> list[Event]:
    """Раз в месяц (последний торговый день) покупаем лидеров роста за полгода без последнего месяца
    и держим месяц. Каждая покупка — отдельный случай; сравнение с индексом за тот же месяц."""
    signal = learning.SIGNALS["momentum_buy"]
    costs = learning.trade_costs_pct(signal, signal.horizon_days, signal.direction)
    index_by_date = {sec: {b["trade_date"]: k for k, b in enumerate(bars)} for sec, bars in series.items()}
    month_ends = [
        cur["trade_date"] for cur, nxt in zip(bench, bench[1:]) if cur["trade_date"][:7] != nxt["trade_date"][:7]
    ]
    events: list[Event] = []
    for day in month_ends:
        ranked: list[tuple[float, str, int]] = []
        for sec, bars in series.items():
            i = index_by_date[sec].get(day)
            if not membership.has(sec, day):
                continue
            # Выход в будущем при отборе не проверяем: на дату решения он ещё неизвестен
            if i is None or i < learning.MOMENTUM_LOOKBACK:
                continue
            past, recent = bars[i - learning.MOMENTUM_LOOKBACK], bars[i - learning.MOMENTUM_SKIP]
            if past["close"]:
                ranked.append((recent["close"] / past["close"] - 1, sec, i))
        expected_entry_day = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
        for _, sec, i in sorted(ranked, reverse=True)[: learning.MOMENTUM_TOP]:
            bars = series[sec]
            if i + 1 + signal.horizon_days >= len(bars):
                if drop_reasons is not None:
                    drop_reasons["insufficient_bars"] = drop_reasons.get("insufficient_bars", 0) + 1
                continue  # бумага выбыла или ещё не прошёл срок: результата нет
            entry, exit_ = bars[i + 1], bars[i + 1 + signal.horizon_days]
            idx_pair, reason = learning.check_eval_window(
                entry, exit_, bench, signal.horizon_days, entry_day=expected_entry_day
            )
            if idx_pair is None:
                if drop_reasons is not None and reason:
                    drop_reasons[reason] = drop_reasons.get(reason, 0) + 1
                continue
            j0, j1 = idx_pair
            ret = exit_["tr"] / entry["tr"] - 1
            bench_ret = bench[j1]["tr"] / bench[j0]["tr"] - 1
            events.append((entry["trade_date"], learning.excess_return_pct(signal.direction, ret, bench_ret, costs),
                           exit_["trade_date"]))
    return events


def backtest_bonds(
    closed_day: str,
    log: Callable[[str], None],
    *,
    drop_reasons: dict[str, int] | None = None,
) -> dict[str, list[Event]]:
    rgbitr = _closed(mh.get_series("RGBITR", "index", BOND_START), closed_day)
    bonds = [
        p for p in db.get_portfolio()
        if p.get("sec_type") in ("bond", "eurobond") and p.get("secid")
        and str(p.get("faceunit") or p.get("currency") or "RUB").upper() in ("RUB", "RUR", "SUR")
    ]
    events: dict[str, list[Event]] = {"bond_credit_stress": [], "bond_yield_jump": []}
    for n, item in enumerate(bonds, 1):
        try:
            bars = _closed(mh.get_series(item["secid"], "bond", BOND_START), closed_day)
        except Exception as exc:  # noqa: BLE001
            log(f"  {item['secid']}: история не загружена ({exc})")
            continue
        if n % 20 == 0:
            log(f"  облигации: загружено {n}/{len(bonds)}")

        def stressed(i: int) -> bool:
            b = bars[i]
            return (
                learning.DEFAULT_PRICE_MIN <= b["close"] < learning.STRESS_PRICE_MAX
                and (b.get("yield_pct") or 0) > learning.STRESS_YTM_MIN
            )

        def yield_jumped(i: int) -> bool:
            """Доходность «здоровой» бумаги резко выросла за неделю — ранний признак проблем."""
            k = i - learning.YIELD_JUMP_DAYS
            if k < 0:
                return False
            before, now = bars[k].get("yield_pct"), bars[i].get("yield_pct")
            return (
                before is not None and now is not None
                and before < learning.YIELD_JUMP_FROM_MAX
                and now - before >= learning.YIELD_JUMP_PP
                and bars[i]["close"] >= learning.DEFAULT_PRICE_MIN
            )

        events["bond_yield_jump"].extend(_collect_events(bars, rgbitr, "bond_yield_jump", yield_jumped, drop_reasons=drop_reasons))
        events["bond_credit_stress"].extend(_collect_events(bars, rgbitr, "bond_credit_stress", stressed, drop_reasons=drop_reasons))
        time.sleep(0.05)
    return events


def backtest_ofz_after_rate_decisions(
    closed_day: str,
    log: Callable[[str], None],
    *,
    drop_reasons: dict[str, int] | None = None,
) -> dict[str, list[Event]]:
    """Индекс ОФЗ (RGBITR) после изменения ключевой ставки: продолжает ли он двигаться в ту же сторону.
    Сравнение — с деньгами под ключевую ставку за тот же срок (RGBITR и есть сам инструмент)."""
    rgbitr = _closed(mh.get_series("RGBITR", "index", STOCK_START), closed_day)
    rates = get_key_rate_history(STOCK_START)
    events: dict[str, list[Event]] = {"ofz_after_cut": [], "ofz_after_hike": []}
    sessions = [bar["trade_date"] for bar in rgbitr]
    for (_, prev_rate), (day, rate) in zip(rates, rates[1:]):
        if rate == prev_rate:
            continue
        key = "ofz_after_cut" if rate < prev_rate else "ofz_after_hike"
        signal = learning.SIGNALS[key]
        # Новая ставка действует со следующего рабочего дня после решения: входим по закрытию этого дня
        i0 = bisect_left(sessions, day)
        if i0 + signal.horizon_days >= len(rgbitr):
            if drop_reasons is not None:
                drop_reasons["insufficient_bars"] = drop_reasons.get("insufficient_bars", 0) + 1
            continue
        entry, exit_ = rgbitr[i0], rgbitr[i0 + signal.horizon_days]
        if not entry.get("tr") or exit_.get("tr") is None:
            if drop_reasons is not None:
                drop_reasons["missing_security_tr"] = drop_reasons.get("missing_security_tr", 0) + 1
            continue
        days = (date.fromisoformat(exit_["trade_date"]) - date.fromisoformat(entry["trade_date"])).days
        if days > learning.max_horizon_calendar_days(signal.horizon_days):
            if drop_reasons is not None:
                drop_reasons["calendar_gap"] = drop_reasons.get("calendar_gap", 0) + 1
            continue
        ret = exit_["tr"] / entry["tr"] - 1
        cash = rate / 100 * days / 365
        costs = learning.trade_costs_pct(signal, signal.horizon_days, signal.direction)
        events[key].append((entry["trade_date"], learning.excess_return_pct(signal.direction, ret, cash, costs),
                            exit_["trade_date"]))
    log(f"  решений ЦБ: снижений {len(events['ofz_after_cut'])}, повышений {len(events['ofz_after_hike'])}")
    return events


def _split_stats(
    events: dict[str, list[tuple]], trading_days: list[str] | None = None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Делит события на обучающий и проверочный периоды и сводит их в статистику по независимым блокам
    (learning.cluster_cases). События, у которых выход (вход + срок) позже начала живого журнала, не берём:
    иначе проверочный период пересекался бы с живым (консилиум 18.11, пункт 4)."""
    import knowledge  # поздний импорт: knowledge импортирует learning
    train, test = [], []
    for key, evs in events.items():
        # у события без даты выхода (2 поля) граница — день входа
        evs = [e for e in evs if (e[2] if len(e) > 2 else e[0]) <= learning.LIVE_SINCE and e[0] < learning.LIVE_SINCE]
        signal = learning.SIGNALS.get(key)
        horizon = signal.horizon_days if signal else 1
        rev = learning.current_rule_rev(key)
        for bucket, part in ((train, [e for e in evs if e[0] < SPLIT_DATE]), (test, [e for e in evs if SPLIT_DATE <= e[0]])):
            if not part:
                continue
            dates = sorted(e[0] for e in part)
            bucket.append({
                "signal_type": key,
                "rule_rev": rev,
                "eval_method": knowledge.EVAL_METHOD,
                **learning.summarize(learning.cluster_cases(part, horizon, trading_days)),
                "period_from": dates[0],
                "period_to": dates[-1],
            })
    return train, test


def run_backtest(log: Callable[[str], None] = print) -> dict[str, Any]:
    """Прогоняет все проверяемые на истории сигналы и сохраняет статистику в signal_stats."""
    started = time.time()
    closed_day = mh.last_closed_day()
    drop_reasons: dict[str, int] = {}
    log("[backtest] акции из индекса МосБиржи…")
    events = backtest_stocks(closed_day, log, drop_reasons=drop_reasons)
    if events is None:
        return {"signals": 0, "events": 0, "saved": False, **({"dropped": drop_reasons} if drop_reasons else {})}
    log("[backtest] облигации портфеля…")
    events.update(backtest_bonds(closed_day, log, drop_reasons=drop_reasons))
    log("[backtest] ОФЗ после решений ЦБ…")
    try:
        events.update(backtest_ofz_after_rate_decisions(closed_day, log, drop_reasons=drop_reasons))
    except Exception as exc:  # noqa: BLE001
        log(f"  проверка ОФЗ после решений ЦБ не удалась: {exc}")

    if drop_reasons:
        summary = ", ".join(f"{k}={v}" for k, v in sorted(drop_reasons.items()))
        log(f"[backtest] выбытия по полноте данных: {summary}")
    total = sum(len(e) for e in events.values())
    if total < MIN_BACKTEST_EVENTS:
        log(f"[backtest] собрано всего {total} случаев — похоже на сбой данных, прежнюю статистику не трогаем")
        return {"signals": len(events), "events": total, "saved": False, "dropped": drop_reasons}
    train, test = _split_stats(events, sorted(b["trade_date"] for b in mh.get_series("IMOEX", "index", STOCK_START)))
    db.replace_signal_stats("backtest_train", train)
    db.replace_signal_stats("backtest_test", test)
    log(f"[backtest] готово за {time.time() - started:.0f} с: "
        f"{sum(len(e) for e in events.values())} случаев по {len(events)} сигналам")
    return {"signals": len(events), "events": sum(len(e) for e in events.values()), "dropped": drop_reasons}


if __name__ == "__main__":
    run_backtest()
    for row in learning.knowledge_rows():
        if not row["backtest"]:
            continue
        print(f"\n{row['title']} ({row['horizon_days']} дн.) → {row['status']}")
        for label, s in (("до 2024", row["train"]), ("с 2024", row["test"])):
            if s and s["n"]:
                print(f"  {label}: n={s['n']}, лучше индекса {s['hits'] / s['n']:.0%}, "
                      f"среднее {s['mean_excess']:+.2f}%, разброс {s['std_excess']:.2f}%")
