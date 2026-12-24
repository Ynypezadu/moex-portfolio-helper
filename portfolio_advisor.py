"""Параллельная оценка размера рублёвой покупки. Сигналы, деньги и лимиты не изменяет."""

import math
import os
from datetime import date, datetime, timedelta

from bond_picker import IIS_MIN_BUY_RUB as _MIN_IIS3_RUB
from bond_picker import MIN_POSITION_RUB as _MIN_BROKER_RUB

KIND = "advisor_shadow_pick"
VERSION = "rates_v2"
_MAX_REPORT_AGE_DAYS = 14
_RUB_CCY = frozenset({"RUB", "SUR", "RUR"})


def _num(v):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    f = float(v)
    return f if math.isfinite(f) else None


def _pos_int(v):
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else None


def _parse_date(v):
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    if isinstance(v, str):
        s = v.strip()
        try:
            return datetime.fromisoformat(s).date() if ("T" in s or " " in s) else date.fromisoformat(s)
        except ValueError:
            return None
    return None


def _unknown(acc_id, secid, reason):
    return {"account_id": acc_id, "secid": secid, "action": "unknown", "reason": reason, "reliable": False}


def _report_status(reports, acc_id, today_d):
    """Проверка свежести отчёта строго для одного счёта (устаревший БС не обнуляет свежий ИИС-3)."""
    if acc_id is None or isinstance(acc_id, bool):
        return "missing_report"
    if acc_id in reports:
        raw = reports[acc_id]
    elif str(acc_id) in reports:
        raw = reports[str(acc_id)]
    else:
        return "missing_report"
    rep_d = _parse_date(raw)
    if rep_d is None:
        return "invalid_report_date"
    age = (today_d - rep_d).days
    if age > _MAX_REPORT_AGE_DAYS or age < 0:
        return "stale_report"
    return None


def _portfolio_loss_1pp(ctx, target_portfolio, fees):
    port = ctx.get("port")
    if not isinstance(port, (list, tuple)):
        return None, "missing_portfolio"
    cards = ctx.get("cards") if isinstance(ctx.get("cards"), dict) else {}
    loss_rub = 0.0
    for p in port:
        if not isinstance(p, dict):
            return None, "invalid_portfolio_position"
        if not target_portfolio.is_bond(p):
            continue
        val = _num(p.get("value"))
        if val is None or val < 0.0:
            return None, "invalid_bond_value"
        if val == 0.0 or p.get("_unvalued"):
            return None, "invalid_bond_value"
        raw_secid = p.get("secid")
        if str(raw_secid or "").upper().startswith("SU52") or str(p.get("isin") or "").upper().startswith("SU52"):
            continue
        if (
            p.get("is_floater") is True
            or target_portfolio.is_fx_bond(p)
            or target_portfolio.is_bond_floater(p, target_portfolio._card_for(p, cards))
        ):
            continue
        days, ytm = _num(p.get("duration_days")), _num(p.get("ytm"))
        if days is None or days <= 0.0 or ytm is None:
            return None, "incomplete_bond_risk_data"
        mod_d = _num(fees.modified_duration(days, ytm))
        if mod_d is None or mod_d < 0.0:
            return None, "invalid_modified_duration"
        loss_rub += val * mod_d * 0.01
    return loss_rub, None


def _utility(x, spread_rate, r, s0, warn_rub, a, b, y_scale=1.0):
    excess = max(0.0, s0 + r * x - warn_rub) - max(0.0, s0 - warn_rub)
    return x * spread_rate - 2.0 * excess / y_scale - (b * x + 0.5 * a * x * x)


def _optimize_lots(
    k_base,
    lot_cost,
    base_cost,
    spread_rate,
    r,
    s0,
    warn_rub,
    hard_rub,
    a,
    b,
    min_pos,
    small_ok,
    small_check,
    regular_floor,
    y_scale=1.0,
):
    """Проверяем края, излом у порога и вершины двух парабол в целых лотах."""
    if r > 0.0:
        if s0 > hard_rub + 1e-9:
            k_hard = 0
        else:
            k_hard = min(k_base, max(0, int(math.floor((max(0.0, (hard_rub - s0) / r) + 1e-9) / lot_cost))))
            while k_hard > 0 and s0 + r * (base_cost if k_hard == k_base else k_hard * lot_cost) > hard_rub + 1e-9:
                k_hard -= 1
    else:
        k_hard = k_base
    eff_min = min_pos if (min_pos >= _MIN_BROKER_RUB or small_ok) else _MIN_BROKER_RUB
    k_min = max(1, int(math.ceil((eff_min - 1e-9) / lot_cost)))
    if k_min * lot_cost < eff_min - 1e-9:
        k_min += 1
    x_hi = base_cost if k_hard == k_base else k_hard * lot_cost
    # На ИИС мелкие покупки допустимы даже если сразу над 5000 ₽ выгода ниже минимума.
    pts = [0.0, x_hi, _MIN_BROKER_RUB - 1e-6, regular_floor]
    if r > 0.0 and 0.0 < (warn_rub - s0) / r < x_hi:
        pts.append((warn_rub - s0) / r)
    if a > 0.0:
        for x_opt in ((spread_rate - b) / a, (spread_rate - b - 2.0 * r / y_scale) / a):
            if 0.0 < x_opt < x_hi:
                pts.append(x_opt)
    cands = {0} | ({k_base} if k_base <= k_hard else set())
    if k_min <= k_hard:
        cands.update((k_min, k_hard))
        for x in pts:
            for k in (int(math.floor(x / lot_cost)), int(math.ceil(x / lot_cost))):
                if k_min <= k <= k_hard:
                    cands.add(k)
    evals = {
        k: _utility(base_cost if k == k_base else k * lot_cost, spread_rate, r, s0, warn_rub, a, b, y_scale)
        for k in cands
        if k in (0, k_base) or (k * lot_cost >= min_pos - 1e-9 and small_check(k * lot_cost))
    }
    best_u = max(evals.values())
    if best_u <= 1e-9:
        best_k = 0
    elif k_base in evals and evals[k_base] >= best_u - 1e-9:
        best_k = k_base
    else:
        best_k = max(evals, key=lambda k: (round(evals[k], 9), -k))
    u_base = _utility(base_cost, spread_rate, r, s0, warn_rub, a, b, y_scale)
    if best_k == k_base:
        reason = "ok"
    elif spread_rate <= 0.0:
        reason = "non_positive_spread"
    elif k_hard == 0 or (best_k == 0 and k_min > k_hard) or (k_hard < k_base and best_k == k_hard):
        reason = "rate_hard_limit"
    elif s0 + r * base_cost > warn_rub + 1e-9 and a > 0.0:
        x_w = min(base_cost, max(0.0, (warn_rub - s0) / r)) if r > 0.0 else base_cost
        no_grp = (
            _utility(base_cost, spread_rate, r, s0, warn_rub, 0.0, 0.0, y_scale)
            < _utility(x_w, spread_rate, r, s0, warn_rub, 0.0, 0.0, y_scale) - 1e-9
        )
        reason = "rate_and_group_penalty" if no_grp else "group_penalty"
    elif s0 + r * base_cost > warn_rub + 1e-9:
        reason = "rate_warning"
    elif a > 0.0:
        reason = "group_penalty"
    else:
        reason = "min_benefit"
    return best_k, u_base, evals[best_k], reason


def _is_fund_fee_overridden(fees_mod) -> bool:
    """True, если комиссия фонда явно переопределена глобалом или переменной окружения."""
    if getattr(fees_mod, "FUND_SIDE_FEE_PCT", None) is not None:
        return True
    env_fee = (os.getenv("FUND_SIDE_FEE_PCT") or "").strip()
    if env_fee:
        try:
            configured = float(env_fee.replace(",", "."))
            if math.isfinite(configured) and configured >= 0:
                return True
        except ValueError:
            pass
    return False


def _reserve_group(p, group_held):
    """Исключённый из пересчёта выпуск всё равно занимает лимит группы."""
    group = p.get("group")
    cost, held = _num(p.get("cost_rub")), _num(p.get("held_rub"))
    if group and cost and cost > 0 and (group in group_held or (held is not None and held >= 0)):
        group_held[group] = group_held.get(group, held) + cost


def evaluate(picks, ctx, fund_rate, today, reports):
    """Только уже отобранные покупки. Сравнение годовой премии с приростом риска.

    Внутри пакета последовательно учитываем включённые в теневой план лоты
    обоих счетов. Свободный остаток сравниваем с LQDT без перераспределения.
    """
    picks_list = list(picks) if picks is not None else []
    if not picks_list:
        return []
    import bond_picker
    import fees
    import risk
    import target_portfolio

    today_d = _parse_date(today)
    g_err = "invalid_today" if today_d is None else (None if isinstance(reports, dict) and reports else "missing_reports")
    fr = _num(fund_rate)
    if not g_err and (fr is None or fr < 0.0):
        g_err = "invalid_fund_rate"
    if not g_err and not isinstance(ctx, dict):
        g_err = "invalid_ctx"
    port_total = _num(ctx.get("portfolio_total")) if isinstance(ctx, dict) else None
    if not g_err and (port_total is None or port_total <= 0.0):
        g_err = "invalid_portfolio_total"
    levels = getattr(risk, "RATE_LEVELS", None)
    warn_pct = _num(levels[0]) if isinstance(levels, (tuple, list)) and len(levels) >= 2 else None
    hard_pct = _num(levels[1]) if isinstance(levels, (tuple, list)) and len(levels) >= 2 else None
    if not g_err and (
        warn_pct is None or hard_pct is None or warn_pct < 0.0 or hard_pct <= 0.0 or warn_pct > hard_pct
    ):
        g_err = "invalid_rate_levels"
    held_span_pp = _num(getattr(bond_picker, "HELD_PENALTY_SPAN_PP", None))
    if not g_err and (held_span_pp is None or held_span_pp < 0.0):
        g_err = "invalid_held_penalty"
    cur_s0, p_err = (None, g_err) if g_err else _portfolio_loss_1pp(ctx, target_portfolio, fees)
    if p_err:
        return [
            _unknown(
                p.get("account_id") if isinstance(p, dict) else None,
                p.get("secid") if isinstance(p, dict) else None,
                p_err,
            )
            for p in picks_list
        ]
    warn_rub, hard_rub = port_total * (warn_pct / 100.0), port_total * (hard_pct / 100.0)
    cards = ctx.get("cards") if isinstance(ctx.get("cards"), dict) else {}
    group_held, out = {}, []
    funding = {str(k): v for k, v in (ctx.get("funding") or {}).items()}
    for p in picks_list:
        if not isinstance(p, dict):
            out.append(_unknown(None, None, "invalid_pick"))
            continue
        acc_id, secid = p.get("account_id"), p.get("secid")
        rep_err = _report_status(reports, acc_id, today_d)
        if rep_err:
            out.append(_unknown(acc_id, secid, rep_err))
            continue
        if not isinstance(secid, str) or not secid.strip():
            out.append(_unknown(acc_id, secid, "missing_secid"))
            continue
        acc_type, kind = p.get("account_type"), p.get("kind")
        if acc_type not in ("broker", "iis3"):
            out.append(_unknown(acc_id, secid, "invalid_account_type"))
            continue
        ccy_bad = any(
            p.get(k) is not None and str(p.get(k)).upper() not in _RUB_CCY for k in ("currency", "faceunit")
        )
        if kind == "fx" or ccy_bad:
            if not p.get("sovereign"):
                _reserve_group(p, group_held)
            out.append(_unknown(acc_id, secid, "fx_candidate"))
            continue
        if secid.upper().startswith("SU52"):
            out.append(_unknown(acc_id, secid, "su52_candidate"))
            continue
        if kind not in ("corp", "ofz"):
            out.append(_unknown(acc_id, secid, "unsupported_kind"))
            continue
        is_fl = p.get("is_floater")
        if is_fl is not None and not isinstance(is_fl, bool):
            out.append(_unknown(acc_id, secid, "invalid_floater_flag"))
            continue
        if (
            is_fl
            or secid.upper().startswith("SU29")
            or target_portfolio.is_bond_floater({**p, "sec_type": "bond"}, target_portfolio._card_for(p, cards))
        ):
            if not p.get("sovereign") and kind != "ofz":
                _reserve_group(p, group_held)
            out.append(_unknown(acc_id, secid, "floater_candidate"))
            continue
        base_qty, lot_size = _pos_int(p.get("quantity")), _pos_int(p.get("lot_size"))
        base_cost, days, shown_y, net_y = (
            _num(p.get("cost_rub")),
            _num(p.get("duration_days")),
            _num(p.get("shown_yield")),
            _num(p.get("net_yield")),
        )
        if (
            not base_qty
            or not lot_size
            or base_qty % lot_size
            or base_cost is None
            or base_cost <= 0.0
            or days is None
            or days <= 0.0
            or shown_y is None
            or net_y is None
        ):
            out.append(_unknown(acc_id, secid, "incomplete_pick_data"))
            continue
        mod_d = _num(fees.modified_duration(days, shown_y))
        fee_pct = _num(fees.side_fee_pct(kind == "ofz"))
        tax_keep = _num(fees.tax_keep(acc_type, "fund", today_d))
        if mod_d is None or mod_d < 0.0 or fee_pct is None or fee_pct < 0.0 or tax_keep is None or tax_keep < 0.0:
            out.append(_unknown(acc_id, secid, "invalid_fee_or_duration"))
            continue
        grp, cur_held, cap, a, b = None, 0.0, None, 0.0, 0.0
        if kind == "corp":
            grp, held_in, cap = p.get("group"), _num(p.get("held_rub")), _num(p.get("issuer_cap_rub"))
            if (
                not isinstance(grp, str)
                or not grp.strip()
                or held_in is None
                or held_in < 0.0
                or cap is None
                or cap <= 0.0
            ):
                out.append(_unknown(acc_id, secid, "incomplete_corp_limits"))
                continue
            cur_held = group_held.get(grp, held_in)
            a = held_span_pp / (100.0 * cap)
            b = a * cur_held
        fund_net, comm = fr * tax_keep, fee_pct / 100.0
        spread_pp = net_y - fund_net
        min_pos = p.get("_min_position_rub", _MIN_BROKER_RUB if acc_type == "broker" else _MIN_IIS3_RUB)
        # Для уменьшенного размера сохраняем экономический минимум из bond_picker.size.
        y = max(days / 365.0, fees.MIN_YEARS)
        y_scale = max(y, 1.0)
        exit_d = _parse_date(p.get("horizon_date")) or (today_d + timedelta(days=round(days)))
        fund_fees = fees.fund_side_fee_pct(today_d) + fees.fund_side_fee_pct(max(today_d, exit_d))
        # По умолчанию сравниваем с покупкой LQDT, недостающие рубли сначала берутся из фонда.
        # При сохранении паёв вместо их продажи входную комиссию фонда вычитаем и из spread_pp, и из gain.
        available_fund = max(0.0, funding.get(str(acc_id), 0.0))
        fund_part = min(1.0, available_fund / base_cost)
        spread_pp += (fund_fees - 2 * fees.fund_side_fee_pct(today_d) * fund_part) / y
        gain = (spread_pp * y) / 100
        small_ok = gain >= max(fees.MIN_NET_POS_RATIO, fees.MIN_NET_RATIO * comm) - 1e-12

        def small_check(cost):
            if cost < _MIN_BROKER_RUB:
                return small_ok
            return fees.worth_it(cost * gain, cost * comm, cost)

        # Экономически значимый минимум для обычных позиций. Округление вверх делает оптимизатор.
        floor = fees.MIN_SMALL_NET_RUB if gain >= fees.MIN_NET_POS_RATIO else fees.MIN_NET_RUB
        regular_floor = min(base_cost, floor / gain) if gain > 0 else base_cost
        if not (min_pos < _MIN_BROKER_RUB and small_ok):
            min_pos = max(min_pos, regular_floor)
        k_base, r = base_qty // lot_size, mod_d * 0.01
        lot_cost = base_cost / k_base
        best_k, u_base, u_alt, reason = _optimize_lots(
            k_base,
            lot_cost,
            base_cost,
            spread_pp / 100.0,
            r,
            cur_s0,
            warn_rub,
            hard_rub,
            a,
            b,
            min_pos,
            small_ok,
            small_check,
            regular_floor,
            y_scale,
        )
        alt_qty = best_k * lot_size
        alt_cost = 0.0 if best_k == 0 else (base_cost if best_k == k_base else best_k * lot_cost)
        action = "skip" if alt_qty == 0 else ("keep" if alt_qty == base_qty else "resize")
        out.append(
            {
                "account_id": acc_id,
                "account_type": acc_type,
                "secid": secid,
                "action": action,
                "reason": reason,
                "base_qty": base_qty,
                "alt_qty": alt_qty,
                "base_cost": round(base_cost, 2),
                "alt_cost": round(alt_cost, 2),
                "fee_pct": fee_pct,
                "reliable": True,
                "mod_duration": round(mod_d, 4),
                "spread_pp": round(spread_pp, 4),
                "loss_1pp_before_pct": round(cur_s0 / port_total * 100.0, 4),
                "loss_1pp_base_pct": round((cur_s0 + base_cost * r) / port_total * 100.0, 4),
                "loss_1pp_after_pct": round((cur_s0 + alt_cost * r) / port_total * 100.0, 4),
                "group_fill_before": round(cur_held / cap, 4) if cap else None,
                "group_fill_after": round((cur_held + alt_cost) / cap, 4) if cap else None,
                "utility_base_rub": round(u_base, 2),
                "utility_alt_rub": round(u_alt, 2),
                "lqdt_shift_rub": round(base_cost - alt_cost, 2),
            }
        )
        saved = min(available_fund, base_cost - alt_cost)
        out[-1]["fund_retained_rub"] = round(saved, 2)
        if action == "keep":
            out[-1]["keep_fund_retained_rub"] = round(min(available_fund, base_cost), 2)
        out[-1]["fund_fee_in_pct"] = fees.fund_side_fee_pct(today_d)
        out[-1]["fund_fee_frozen"] = _is_fund_fee_overridden(fees)
        # Списываем задействованный пул LQDT и при keep, чтобы следующая бумага не использовала те же паи повторно.
        funding[str(acc_id)] = max(0.0, available_fund - min(available_fund, base_cost))
        cur_s0 += alt_cost * r
        if grp is not None:
            group_held[grp] = cur_held + alt_cost
    return out


def log_batch(picks, ctx, fund_rate, today, reports, run_id, *, db_path=None):
    """Первый пригодный пакет дня с разделением счетов. Разрешаем дозапись после unknown."""
    import json
    from contextlib import closing

    import pit_store

    ts = pit_store._now()
    if pit_store._decision_time(ts).date() != today:
        return 0
    day = today.isoformat()
    out = evaluate(picks, ctx, fund_rate, today, reports)
    if not isinstance(out, list) or len(out) != len(picks) or not out:
        return 0
    pit_store.init_pit_db(db_path)
    with closing(pit_store._conn(db_path)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        seen = {}
        lo = (today - timedelta(days=1)).isoformat()
        for row in conn.execute(
            "SELECT details_json FROM decision_log WHERE kind=? AND rule_version=? AND ts>=?", (KIND, VERSION, lo)
        ):
            try:
                d = json.loads(row["details_json"] or "")
            except (TypeError, ValueError):
                continue
            if isinstance(d, dict) and d.get("day") == day:
                k = (str(d.get("account_id")), str(d.get("secid")))
                seen[k] = seen.get(k, False) or d.get("reliable") is True
        # Все счета используют одну оценку портфеля. Не смешиваем утренний и вечерний пакеты.
        if any(seen.values()) or (seen and not any(d.get("reliable") for d in out)):
            return 0
        rows = []
        for pick, dec in zip(picks, out):
            if not isinstance(pick, dict) or not isinstance(dec, dict):
                continue
            action = dec.get("action")
            if action not in ("keep", "resize", "skip", "unknown"):
                continue
            acc, secid = dec.get("account_id"), dec.get("secid")
            if acc is None or not isinstance(secid, str) or not secid:
                continue
            reliable = action != "unknown" and dec.get("reliable") is True
            key = (str(acc), secid)
            if seen.get(key) is True or (key in seen and not reliable):
                continue
            details = {**dec, "run_id": run_id, "day": day}
            blob = json.dumps(details, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            rows.append(
                (
                    ts,
                    KIND,
                    pick.get("isin"),
                    secid,
                    VERSION,
                    action,
                    _num(pick.get("price_limit")),
                    _num(pick.get("quantity")),
                    "LQDT" if action == "skip" else None,
                    blob,
                )
            )
            seen[key] = reliable
        if rows:
            conn.executemany(
                "INSERT INTO decision_log (ts,kind,subject_isin,subject_secid,rule_version,agent_action,"
                "ref_price,quantity,alt_isin,details_json) VALUES (?,?,?,?,?,?,?,?,?,?)",
                rows,
            )
    return len(rows)
