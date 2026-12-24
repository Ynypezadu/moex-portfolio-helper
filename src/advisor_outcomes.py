"""Исходы теневых подборов: рублёвая разница skip/resize и полной покупки за 30/90/180 дней, до НДФЛ."""

import json
import math
from contextlib import closing
from datetime import date, datetime, timedelta

import fees
import pit_store
from portfolio_advisor import KIND, VERSION

METRIC, KEEP_METRIC, HORIZONS, TOL, LQDT = "advisor_delta_rub", "advisor_keep_delta_rub", (30, 90, 180), 7, "LQDT"


def _f(v):
    """Конечный float или None. NaN не подменяется нулём."""
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _pct(v):
    p = _f(v)
    return None if p is None or not 0 <= p < 50 else p / 100.0


def _details(raw):
    try:
        obj = json.loads(raw) if isinstance(raw, str) else None
    except (TypeError, ValueError):
        return None
    return obj if isinstance(obj, dict) else None


def _bars(mconn, secid, a, b):
    if b <= a:
        return {}
    q = "SELECT trade_date, close, tr FROM daily_bars WHERE secid=? AND trade_date>? AND trade_date<=? ORDER BY trade_date"
    try:
        rows = mconn.execute(q, (secid, a.isoformat(), b.isoformat())).fetchall()
    except Exception:
        return None
    out = {}
    for r in rows:
        try:
            d = date.fromisoformat(str(r[0])[:10])
            if d.weekday() < 5:
                out[d] = (_f(r[1]), _f(r[2]))
        except ValueError:
            pass
    return out


def _session(bond, fund, start, end, today):
    """Первая общая сессия (start, end] < today. Нет TR или close — дату не сдвигаем."""
    last = end if end < today else today - timedelta(days=1)
    if last <= start:
        return ("wait",)
    if bond is None or fund is None:
        return ("miss", "сбой чтения котировок")
    days = sorted(d for d in set(bond) & set(fund) if start < d <= last)
    if not days:
        return ("miss", "нет общей сессии") if today > end else ("wait",)
    tr, px = bond[days[0]][1], fund[days[0]][0]
    if tr is None or tr <= 0:
        return ("miss", "нет TR")
    if px is None or px <= 0:
        return ("miss", "нет close LQDT")
    return ("ok", days[0], tr, px)


def _sleeve(cash, ratio, fi, fo):
    """Рубли после входа и выхода. Входная комиссия уже включена в cash."""
    if cash <= 0 or ratio <= 0 or not math.isfinite(ratio):
        return None
    if fi < 0 or fo < 0 or fi >= 1 or fo >= 1:
        return None
    return cash / (1 + fi) * ratio * (1 - fo)


def _terms(d):
    """(secid, сумма сравнения в рублях, комиссия облигации, метрика) или причина no_data."""
    secid, act = d.get("secid"), d.get("action")
    if not isinstance(secid, str) or not secid.strip() or secid.strip() == LQDT:
        return "неверный secid"
    fee, bq, aq = _pct(d.get("fee_pct")), _f(d.get("base_qty")), _f(d.get("alt_qty"))
    bc, ac = _f(d.get("base_cost")), _f(d.get("alt_cost"))
    if act == "keep":
        if fee is None or None in (bq, bc) or bc <= 0 or bq <= 0:
            return "неполные поля"
        return secid.strip(), bc, fee, KEEP_METRIC
    if fee is None or None in (bq, aq, bc, ac) or bc <= 0 or ac < 0 or ac >= bc or bq <= 0:
        return "неполные поля"
    if act == "skip" and (aq != 0 or ac != 0):
        return "skip с ненулевой позицией"
    if act == "resize" and not (bq > aq > 0 and ac > 0):
        return "неверный resize"
    return secid.strip(), bc - ac, fee, METRIC


def _fund_fees_for(d, entry_d, exit_d):
    """Комиссии входа и выхода фонда с учётом замороженных полей решения (и совместимости со старыми записями)."""
    raw_in = d.get("fund_fee_in_pct")
    if raw_in is not None:
        fin = _pct(raw_in)
        if d.get("fund_fee_frozen") is True:
            fout = fin
        else:
            try:
                fout = _pct(0.0 if exit_d <= fees.FUND_ZERO_FEE_UNTIL else fees.SIDE_FEE_PCT)
            except Exception:
                fout = None
        return fin, fout
    try:
        return _pct(fees.fund_side_fee_pct(entry_d)), _pct(fees.fund_side_fee_pct(exit_d))
    except Exception:
        return None, None


def measure(dec, mconn, today_dt, existing, record, *, fetched=None) -> None:
    """advisor_delta_rub (skip/resize) и advisor_keep_delta_rub (keep) = LQDT минус облигация. measured не трогает."""
    if isinstance(today_dt, datetime):
        today_dt = today_dt.date()
    if (
        not isinstance(dec, dict)
        or dec.get("kind") != KIND
        or dec.get("rule_version") not in ("rates_v1", VERSION)
        or not isinstance(today_dt, date)
    ):
        return
    try:
        did = int(dec["id"])
    except (KeyError, TypeError, ValueError):
        return
    d = _details(dec.get("details_json"))
    if d and not d.get("secid"):
        d["secid"] = dec.get("subject_secid")
    if not d or d.get("reliable") is not True or d.get("action") not in ("skip", "resize", "keep"):
        return
    metric = KEEP_METRIC if d.get("action") == "keep" else METRIC

    def put(h, value, note):
        if existing.get((did, h, metric)) != "measured":
            record(did, h, metric, value, note)

    terms = _terms(d)
    if isinstance(terms, str):
        for h in HORIZONS:
            put(h, None, terms)
        return
    try:
        sig = pit_store._decision_time(dec.get("ts")).date()
    except Exception:
        for h in HORIZONS:
            put(h, None, "плохая дата сигнала")
        return
    if today_dt <= sig + timedelta(days=HORIZONS[0]) or all(
        existing.get((did, h, metric)) == "measured" for h in HORIZONS
    ):
        return
    secid, diff, bfee, metric = terms
    last = min(sig + timedelta(days=HORIZONS[-1] + TOL), today_dt - timedelta(days=1))
    bond, fund = _bars(mconn, secid, sig, last), _bars(mconn, LQDT, sig, last)
    # При штатной догрузке используем отдельный лимит «раз за бумагу за ночь» для тени.
    if fetched is not None:
        due = [
            sig + timedelta(days=h)
            for h in HORIZONS
            if sig + timedelta(days=h) < today_dt
            and existing.get((did, h, metric)) != "measured"
            and ((did, h, metric) not in existing or today_dt <= sig + timedelta(days=h + 2 * TOL))
        ]
        yesterday = today_dt - timedelta(days=1)
        for code, kind, bars in ((secid, "bond", bond), (LQDT, "share", fund)):
            if not due or code in fetched:
                continue
            needs_refresh = (not bars or max(bars) < max(due)) or max(due) == yesterday
            if not needs_refresh:
                continue
            fetched.add(code)
            try:
                import market_history

                market_history.ensure_bars(code, kind, (sig + timedelta(days=1)).isoformat())
            except Exception as exc:
                print(f"[advisor] История {code} пока недоступна: {exc}")
                continue
            if code == LQDT:
                fund = _bars(mconn, code, sig, last)
            else:
                bond = _bars(mconn, code, sig, last)
    entry = _session(bond, fund, sig, sig + timedelta(days=TOL), today_dt)
    if entry[0] == "wait":
        return
    for h in HORIZONS:
        anchor = sig + timedelta(days=h)
        if existing.get((did, h, metric)) == "measured" or today_dt <= anchor:
            continue
        if entry[0] != "ok":
            put(h, None, "вход: " + entry[1])
            continue
        ex = _session(bond, fund, anchor - timedelta(days=1), anchor + timedelta(days=TOL), today_dt)
        if ex[0] == "wait":
            continue
        if ex[0] != "ok":
            put(h, None, "выход: " + ex[1])
            continue
        if ex[1] <= entry[1]:
            put(h, None, "выход не позже входа")
            continue
        fin, fout = _fund_fees_for(d, entry[1], ex[1])
        bnet = _sleeve(diff, ex[2] / entry[2], bfee, bfee)
        fnet = None if fin is None or fout is None else _sleeve(diff, ex[3] / entry[3], fin, fout)
        # Уже купленные паи не требуют нового входа. diff — бюджет после комиссии их продажи.
        retained_key = "keep_fund_retained_rub" if metric == KEEP_METRIC else "fund_retained_rub"
        retained = _f(d.get(retained_key, 0))
        if fnet is not None and retained is not None and 0 < retained <= diff + 0.01:
            fnet += retained * (ex[3] / entry[3]) * (1 - fout) * (1 / (1 - fin) - 1 / (1 + fin))
        delta = None if bnet is None or fnet is None else fnet - bnet
        bad = delta is None or not math.isfinite(delta)
        put(h, None if bad else round(delta, 2), "неполный расчёт" if bad else f"{entry[1]}→{ex[1]}")


def summary(horizon: int = 90, db_path=None, version: str = VERSION) -> dict:
    """Сводка указанной версии (по умолчанию текущей). Версии никогда не смешиваются."""
    import statistics

    if horizon not in HORIZONS:
        raise ValueError("Ожидается 30, 90 или 180 дней")
    res = {
        "horizon": horizon,
        "version": version,
        "decisions": 0,
        "changed": 0,
        "skips": 0,
        "measured": 0,
        "waiting": 0,
        "no_data": 0,
        "unknown": 0,
        "mean": None,
        "median": None,
        "worst": None,
        "win_share": None,
        "keep_measured": 0,
        "keep_waiting": 0,
        "keep_no_data": 0,
        "keep_mean": None,
        "keep_median": None,
    }
    vals = []
    keep_vals = []
    seen = set()
    pit_store.init_pit_db(db_path)
    with closing(pit_store._conn(db_path)) as conn:
        for row in conn.execute(
            "SELECT d.details_json, o.status, o.value, ok.status AS k_status, ok.value AS k_value "
            "FROM decision_log d "
            "LEFT JOIN decision_outcomes o ON o.decision_id=d.id AND o.horizon_days=? AND o.metric=? "
            "LEFT JOIN decision_outcomes ok ON ok.decision_id=d.id AND ok.horizon_days=? AND ok.metric=? "
            "WHERE d.kind=? AND d.rule_version=? ORDER BY d.id DESC",
            (horizon, METRIC, horizon, KEEP_METRIC, KIND, version),
        ):
            d = _details(row["details_json"]) or {}
            acc = d.get("account_id")
            key = (d.get("day"), None if acc is None else str(acc), d.get("secid"))
            if key in seen:
                continue
            seen.add(key)
            res["decisions"] += 1
            if d.get("reliable") is not True:
                res["unknown"] += 1
                continue
            if d.get("action") == "keep":
                k_val = _f(row["k_value"])
                if row["k_status"] == "measured" and k_val is not None:
                    keep_vals.append(k_val)
                else:
                    res["keep_waiting" if row["k_status"] is None else "keep_no_data"] += 1
                continue
            if d.get("action") not in ("skip", "resize"):
                continue
            res["changed"] += 1
            res["skips"] += d["action"] == "skip"
            value = _f(row["value"])
            if row["status"] == "measured" and value is not None:
                vals.append(value)
            else:
                res["waiting" if row["status"] is None else "no_data"] += 1
    if vals:
        res.update(
            measured=len(vals),
            mean=statistics.mean(vals),
            median=statistics.median(vals),
            worst=min(vals),
            win_share=sum(v > 0 for v in vals) / len(vals),
        )
    if keep_vals:
        res.update(
            keep_measured=len(keep_vals),
            keep_mean=statistics.mean(keep_vals),
            keep_median=statistics.median(keep_vals),
        )
    return res
