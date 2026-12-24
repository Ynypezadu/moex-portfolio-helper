"""Издержки пользователя и правило «минимальный смысл сделки» — одно место для всех модулей.

Тариф ВТБ «Мой Онлайн Привилегия» (с 19.11.2026): комиссия брокера 0,08–0,1% от оборота по уровню клиента (Изумруд 0,1 /
Сапфир 0,09 / Рубин 0,085 / Бриллиант 0,08); уровень неизвестен — берём худший, 0,1% за покупку и 0,1% за продажу;
фонды (БПИФ) без комиссии до 31.12.2026, с 2027-01-01 — по стандартному тарифу SIDE_FEE_PCT. До 19.11.2026 был «Мой онлайн: Серебряный» (0,2%). Налог 13% (купоны, дивиденды, прибыль при продаже).
Правило (решение пользователя 18.11.2026): совет купить/заменить/продать РАДИ ВЫГОДЫ выдаётся, только если ожидаемая
чистая выгода за срок владения (после комиссий обеих сторон, спреда и налога) ≥ MIN_NET_RATIO × все издержки сделки
И ≥ MIN_NET_RUB. Сделки по риску (знаки Е, Ж, З, И, «на вылет», дефолт, сигналы выхода и стопа) этим правилом
не блокируются никогда — туда `worth_it` не вызывают.
"""
from __future__ import annotations

import math
import os
from datetime import date, datetime
from zoneinfo import ZoneInfo

_MSK = ZoneInfo("Europe/Moscow")

SIDE_FEE_PCT = 0.1              # комиссия за одну сторону сделки, % (Привилегия, худший уровень; с 19.11.2026, раньше 0,2)
OFZ_SIDE_FEE_PCT = 0.005        # ОФЗ в основную сессию (10:00–18:40): 0,005% (ответ ВТБ 18.11.2026; вечером 26.10 взято 0,2%)
FUND_ZERO_FEE_UNTIL = date(2026, 12, 31)   # акция ВТБ: биржевые фонды (LQDT, EQMX и др.) без комиссии по 31.12.2026 включительно
FUND_SIDE_FEE_PCT: float | None = None  # явное переопределение из локальной конфигурации
# Полуспред оценки продажи LQDT (0,05% вала). Один коэффициент у резерва налога/перевода и у transfer_hint.
LQDT_SELL_SPREAD_RATE = 0.0005
OFZ_HINT = "ОФЗ покупать в основную сессию (10:00–18:40): там комиссия почти ноль."
TAX_RATE = 0.13                 # НДФЛ
TAX_KEEP = 1 - TAX_RATE         # доля, остающаяся после налога
MIN_NET_RATIO = 1.5             # чистая выгода ≥ 1,5 × издержки
MIN_NET_RUB = 200.0             # базовый порог для крупных позиций и вызовов без суммы
MIN_SMALL_NET_RUB = 100.0       # нижний порог для мелких позиций
MIN_NET_POS_RATIO = 0.008       # 0,8% от суммы позиции (для лотов 5–25 тыс. ₽)
MIN_YEARS = 0.25                # срок владения короче четверти года считаем четвертью (чтобы не завышать годовую комиссию)


def is_ofz(item: dict | None) -> bool:
    """ОФЗ: доска TQOB (кроме валютных не различаем — они тоже госбумаги), SECID SU…RMFS, вид «ofz» или имя «ОФЗ…»."""
    it = item or {}
    secid = str(it.get("secid") or it.get("SECID") or "").upper()
    return (it.get("kind") == "ofz" or it.get("board") == "TQOB" or it.get("BOARDID") == "TQOB"
            or (secid.startswith("SU") and "RMFS" in secid)
            or str(it.get("name") or "").upper().replace(" ", "").startswith("ОФЗ"))


def fund_side_fee_pct(today: date | None = None) -> float:
    """Комиссия за покупку/продажу биржевых фондов ВТБ (LQDT, EQMX и др.), % за сторону:
    до 2026-12-31 включительно — 0,0%; с 2027-01-01 — SIDE_FEE_PCT, если не переопределено."""
    if FUND_SIDE_FEE_PCT is not None:
        return float(FUND_SIDE_FEE_PCT)
    env_fee = (os.getenv("FUND_SIDE_FEE_PCT") or "").strip()
    if env_fee:
        try:
            configured = float(env_fee.replace(",", "."))
            if math.isfinite(configured) and configured >= 0:
                return configured
        except ValueError:
            pass
    day = today or datetime.now(_MSK).date()
    return 0.0 if day <= FUND_ZERO_FEE_UNTIL else SIDE_FEE_PCT


def side_fee_pct(ofz: bool = False, fund: bool = False, today: date | None = None) -> float:
    if ofz:
        return OFZ_SIDE_FEE_PCT
    if fund:
        return fund_side_fee_pct(today)
    return SIDE_FEE_PCT


def broker_income_rate(today: date | None = None) -> float:
    """НДФЛ брокерского счёта: 15%, если в налоговом отчёте этого года есть база по ставке 15%, иначе 13%.
    Отчёта нет — показываем и считаем 13%."""
    try:
        import db
        raw = db.get_state("tax_report")
    except Exception:  # noqa: BLE001 — нет базы не должен ломать расчёт доходности
        return TAX_RATE
    if not isinstance(raw, dict):
        return TAX_RATE
    year = today.year if today is not None else datetime.now(_MSK).year
    report = raw.get(str(year))
    if not isinstance(report, dict):
        return TAX_RATE
    try:
        base_15 = float(report.get("rate_15_base_rub") or 0.0)
    except (TypeError, ValueError):
        return TAX_RATE
    if math.isfinite(base_15) and base_15 > 0:
        return 0.15
    return TAX_RATE


def broker_tax_pct_label() -> str:
    """«13%» или «15%» — ставка, которой сейчас считается брокерский счёт."""
    return f"{broker_income_rate() * 100:g}%".replace(".", ",")


def tax_phrase(account_type: str = "broker") -> str:
    """Подпись доходности: на ИИС-3 «без НДФЛ», на БС «после налога 13%» или «после налога 15%»."""
    if (account_type or "broker").strip().lower() == "iis3":
        return "без НДФЛ"
    return f"после налога {broker_tax_pct_label()}"


def tax_rate(account_type: str = "broker", income_type: str = "coupon", today: date | None = None) -> float:
    """Ставка НДФЛ по паре (account_type, income_type):
    на ИИС-3 купоны, сделки и рост паёв = 0%, дивиденды акций = 13%;
    на БС — 13% или 15%, если загруженный налоговый отчёт этого года содержит базу 15%."""
    if (account_type or "broker").strip().lower() == "iis3":
        if (income_type or "").strip().lower() in ("dividend", "dividends", "stock_dividend"):
            return TAX_RATE
        return 0.0
    return broker_income_rate(today)


def tax_keep(account_type: str = "broker", income_type: str = "coupon", today: date | None = None) -> float:
    """Доля дохода, остающаяся после НДФЛ для данного типа счёта и дохода."""
    return 1.0 - tax_rate(account_type, income_type, today)


def fund_after_tax_yield(
    rate_pct: float,
    years: float | None,
    account_type: str = "broker",
    today: date | None = None,
    *,
    exit_day: date | None = None,
) -> float:
    """Годовая ставка накапливающего фонда после отложенного налога и комиссий входа/выхода."""
    if rate_pct is None or not math.isfinite(rate_pct):
        return rate_pct
    y = _safe_years(years)
    day = today or datetime.now(_MSK).date()
    exit_d = exit_day or day
    fees_pp = fund_side_fee_pct(day) + fund_side_fee_pct(max(day, exit_d))
    r = rate_pct / 100.0
    if r <= 0.0 or r <= -1.0:
        return rate_pct - fees_pp / y
    t = tax_rate(account_type, "fund", today=day)
    if t == 0.0 or y == 1.0:
        deferred = rate_pct * (1.0 - t)
    else:
        growth = (1.0 + r) ** y
        deferred = (((1.0 - t) * growth + t) ** (1.0 / y) - 1.0) * 100.0
    return deferred - fees_pp / y


def amort_discount_tax_rub(amort_rub: float, entry_price_pct: float | None, tax: float) -> float:
    """Налог с дисконтной части амортизационной выплаты, когда цена входа < 100% известна явно."""
    if amort_rub <= 0 or tax <= 0 or entry_price_pct is None:
        return 0.0
    try:
        px = float(entry_price_pct)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(px) or px <= 0.0 or px >= 100.0:
        return 0.0
    return amort_rub * (1.0 - px / 100.0) * tax


def after_tax_pp(pp: float, *, account_type: str = "broker", income_type: str = "coupon") -> float:
    """Доходность/выигрыш в п.п. годовых после налога (БС — 13%, ИИС-3 — 0%, кроме дивидендов 13%)."""
    return pp * tax_keep(account_type, income_type)


def _safe_years(years: float | None) -> float:
    """Корректный срок владения (лет) с защитой от None/NaN/<=0."""
    if years is None or not math.isfinite(years) or years <= 0:
        return 1.0
    return max(years, MIN_YEARS)


def net_yield(
    gross_pp: float,
    years: float | None,
    ofz: bool = False,
    *,
    price_pct: float | None = None,
    coupon_pct: float | None = None,
    maturity_years: float | None = None,
    ldv: bool = False,
    account_type: str = "broker",
    buy_fee: bool = True,
    amort_schedule: list[tuple[float, float]] | None = None,
    today: date | None = None,
) -> float:
    """Доходность «на руки»: после налога и (по умолчанию) комиссии покупки, п.п. годовых.
    При заданных цене и купоне учитывает тайминг налога на купон/дисконт и зачёт убытка по премии.
    buy_fee=False — для уже купленной ноги замены (комиссия покупки уже понесена)."""
    if price_pct is not None and coupon_pct is not None:
        return bond_after_tax_yield(
            gross_pp,
            years,
            ofz=ofz,
            price_pct=price_pct,
            coupon_pct=coupon_pct,
            maturity_years=maturity_years,
            ldv=ldv,
            account_type=account_type,
            buy_fee=buy_fee,
            amort_schedule=amort_schedule,
            today=today,
        )
    y = _safe_years(years)
    fee = side_fee_pct(ofz) / y if buy_fee else 0.0
    return gross_pp * tax_keep(account_type, "coupon", today) - fee


def modified_duration(duration_days: float | None, ytm_pct: float | None) -> float | None:
    """Модифицированная дюрация (в годах) по дюрации Маколея (в днях MOEX Y_DURATION) и эффективной YTM."""
    if duration_days is None or not math.isfinite(duration_days) or duration_days <= 0:
        return None
    mac_dur = duration_days / 365.0
    if ytm_pct is None or not math.isfinite(ytm_pct) or ytm_pct <= -95.0:
        return mac_dur
    return mac_dur / (1.0 + ytm_pct / 100.0)


def _bond_pv(n_periods: float, coupon_pct: float, ytm_eff_pct: float, redemption: float = 100.0) -> float:
    """Текущая стоимость полугодовой облигации (% от номинала) при эффективной годовой ставке ytm_eff_pct."""
    r_semi = (1.0 + ytm_eff_pct / 100.0) ** 0.5 - 1.0
    c_semi = coupon_pct / 2.0
    if abs(r_semi) < 1e-9:
        return c_semi * n_periods + redemption
    disc = (1.0 + r_semi) ** (-n_periods)
    return c_semi * (1.0 - disc) / r_semi + redemption * disc


def _implied_semiannual_periods(price_pct: float, coupon_pct: float, gross_pp: float) -> float | None:
    """Оценка оставшегося числа полугодовых периодов по цене, купону и YTM.
    None, если пара (цена, купон) не согласована со стандартной купонной формулой при gross_pp."""
    if gross_pp <= -99.0:
        return None
    r_semi = (1.0 + gross_pp / 100.0) ** 0.5 - 1.0
    c_semi = coupon_pct / 2.0
    if r_semi > 1e-6 and abs(100.0 - c_semi / r_semi) > 1e-3:
        d = (price_pct - c_semi / r_semi) / (100.0 - c_semi / r_semi)
        if 0.002 < d < 0.995:
            n = -math.log(d) / math.log(1.0 + r_semi)
            return max(0.2, min(120.0, n))
    return None


def bond_after_tax_yield(
    gross_pp: float,
    years: float | None,
    ofz: bool = False,
    *,
    price_pct: float | None = None,
    coupon_pct: float | None = None,
    maturity_years: float | None = None,
    ldv: bool = False,
    account_type: str = "broker",
    buy_fee: bool = True,
    amort_schedule: list[tuple[float, float]] | None = None,
    today: date | None = None,
) -> float:
    """Посленалоговая доходность к погашению (эффективная % годовых): купон 13% по ходу, дисконт 13% в конце
    (на ИИС-3 или при ЛДВ — 0%; комиссия брокера при buy_fee=True).
    При заданном amort_schedule ([(t_years, amort_pct_of_orig_face), ...]) считает точный XIRR с купонами
    на оставшийся номинал и налогом на дисконт/премию каждой амортизационной выплаты.
    Сумма долей выше 100 или цена вне вилки бисекции — обычная формула, без прижатия к краю."""
    y = _safe_years(years)
    keep_coupon = tax_keep(account_type, "coupon", today)
    gain_tax = 0.0 if ldv else tax_rate(account_type, "capital_gain", today)
    fee_pp = side_fee_pct(ofz) if buy_fee else 0.0
    if (
        price_pct is None or coupon_pct is None
        or not math.isfinite(price_pct) or not math.isfinite(coupon_pct)
        or not math.isfinite(gross_pp)
        or price_pct <= 0 or coupon_pct < 0 or gross_pp <= -90.0
    ):
        return gross_pp * keep_coupon - fee_pp / y

    if amort_schedule:
        sched = sorted(
            (float(t), float(a))
            for t, a in amort_schedule
            if math.isfinite(float(t)) and math.isfinite(float(a)) and float(t) > 0 and float(a) > 0
        )
        if sched:
            total_am = sum(a for _, a in sched)
            # Рубли вместо процентов (сумма > 100) не должны тихо давать 100%.
            if total_am <= 100.0 + 1e-6:
                if total_am < 100.0 - 1e-6:
                    end_t = max(float(maturity_years or 0.0), sched[-1][0])
                    sched.append((end_t, 100.0 - total_am))
                by_t: dict[float, float] = {}
                max_t = sched[-1][0]
                # Полугодовые даты купонов, объединённые с датами амортизаций.
                t_cur = 0.5
                while t_cur < max_t - 1e-6:
                    by_t[round(t_cur, 6)] = by_t.get(round(t_cur, 6), 0.0)
                    t_cur += 0.5
                for t_val, a_val in sched:
                    key = round(t_val, 6)
                    by_t[key] = by_t.get(key, 0.0) + a_val
                cfs: list[tuple[float, float]] = []
                rem_face = 100.0
                prev_t = 0.0
                for t_val in sorted(by_t):
                    dt = t_val - prev_t
                    coupon_cf = rem_face * (coupon_pct * keep_coupon / 100.0) * dt
                    am = by_t[t_val]
                    am_net = am * (1.0 - gain_tax * (1.0 - price_pct / 100.0)) if am > 0 else 0.0
                    if coupon_cf + am_net > 0:
                        cfs.append((t_val, coupon_cf + am_net))
                    rem_face = max(0.0, rem_face - am)
                    prev_t = t_val
                target_price = price_pct * (1.0 + fee_pp / 100.0)
                if cfs and target_price > 0:
                    lo_r, hi_r = -0.5, max(1.0, gross_pp / 100.0 * 2.5)
                    for _ in range(70):
                        mid_r = 0.5 * (lo_r + hi_r)
                        pv = sum(c / ((1.0 + mid_r) ** t) for t, c in cfs)
                        if pv > target_price:
                            lo_r = mid_r
                        else:
                            hi_r = mid_r
                    pv_lo = sum(c / ((1.0 + lo_r) ** t) for t, c in cfs)
                    pv_hi = sum(c / ((1.0 + hi_r) ** t) for t, c in cfs)
                    if pv_lo >= target_price >= pv_hi:
                        return 0.5 * (lo_r + hi_r) * 100.0

    if maturity_years is not None and math.isfinite(maturity_years) and maturity_years > 0:
        n_periods: float | None = maturity_years * 2.0
    else:
        n_periods = _implied_semiannual_periods(price_pct, coupon_pct, gross_pp)

    if n_periods is None:
        return gross_pp * keep_coupon - fee_pp / y

    c_net_annual = coupon_pct * keep_coupon
    # Дисконт: налог на прирост к 100; премия ≥100%: зачёт убытка к погашению (аудит 11.12 F4).
    # При ldv / ИИС-3 gain_tax=0 → redemption=100.
    redemption = 100.0 - gain_tax * (100.0 - price_pct)
    target_price = price_pct * (1.0 + fee_pp / 100.0)

    lo = -50.0
    hi = max(100.0, gross_pp * 2.5)
    for _ in range(50):
        mid = 0.5 * (lo + hi)
        pv = _bond_pv(n_periods, c_net_annual, mid, redemption)
        if pv > target_price:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def ofz_stress_return_1y(
    ytm_pct: float | None,
    duration_days: float | None,
    dy_pp: float = 2.0,
    *,
    price_pct: float | None = None,
    coupon_pct: float | None = None,
    account_type: str = "broker",
) -> float:
    """Ожидаемая полная посленалоговая доходность за 1 год (%) при параллельном сдвиге кривой на dy_pp п.п."""
    if ytm_pct is None or not math.isfinite(ytm_pct) or not math.isfinite(dy_pp):
        return 0.0
    keep = tax_keep(account_type, "coupon")
    if duration_days is None or not math.isfinite(duration_days) or duration_days <= 0:
        return ytm_pct * keep
    if (
        price_pct is not None and coupon_pct is not None
        and math.isfinite(price_pct) and math.isfinite(coupon_pct)
        and price_pct > 0 and coupon_pct >= 0
    ):
        n_periods = _implied_semiannual_periods(price_pct, coupon_pct, ytm_pct)
        if n_periods is not None and n_periods > 2.0:
            p1 = _bond_pv(n_periods - 2.0, coupon_pct, max(1.0, ytm_pct + dy_pp), 100.0)
            cap_gain = p1 - price_pct
            net_cap_gain = cap_gain * keep if cap_gain > 0 else cap_gain
            return (coupon_pct * keep + net_cap_gain) / price_pct * 100.0

    mod_d = modified_duration(duration_days, ytm_pct) or 0.0
    d_price = -mod_d * dy_pp + 0.5 * mod_d * (mod_d + 1.0) * (dy_pp / 100.0) * dy_pp
    net_d_price = d_price * keep if d_price > 0 else d_price
    return ytm_pct * keep + net_d_price


def ofz_scenario_score(
    ytm_pct: float | None,
    duration_days: float | None,
    *,
    price_pct: float | None = None,
    coupon_pct: float | None = None,
    account_type: str = "broker",
) -> float:
    """Средняя 1-летняя посленалоговая доходность по равновесным сценариям сдвига ставки (-2 / 0 / +2 п.п.)."""
    return sum(
        ofz_stress_return_1y(ytm_pct, duration_days, dy, price_pct=price_pct, coupon_pct=coupon_pct,
                             account_type=account_type)
        for dy in (-2.0, 0.0, 2.0)
    ) / 3.0


def spread_cost_rub(money_rub: float, spread_pp: float, price_pct: float | None = None) -> float:
    """Половина спреда с одной стороны в рублях. Спред задан в п.п. НОМИНАЛА (биржевые BID/OFFER — проценты
    от номинала), поэтому деньги делим на цену: при цене 50% спред стоит вдвое дороже, чем при 100%."""
    if not money_rub or money_rub <= 0 or not spread_pp or spread_pp <= 0:
        return 0.0
    price = price_pct if price_pct and price_pct > 0 else 100.0
    return money_rub * spread_pp / (2.0 * price)


def swap_costs(proceeds_rub: float, sell_spread_pp: float = 0.0, buy_spread_pp: float = 0.0,
               sell_ofz: bool = False, buy_ofz: bool = False, *,
               sell_price_pct: float | None = None, buy_price_pct: float | None = None) -> float:
    """Издержки замены на сумму proceeds_rub: комиссия продажи и покупки + половина спреда с каждой стороны.
    Цены нужны, чтобы спред в п.п. номинала перевести в рубли; без них считаем как при 100% (обратная совместимость)."""
    fee = proceeds_rub * (side_fee_pct(sell_ofz) + side_fee_pct(buy_ofz)) / 100
    spread = spread_cost_rub(proceeds_rub, max(sell_spread_pp, 0.0), sell_price_pct) \
        + spread_cost_rub(proceeds_rub, max(buy_spread_pp, 0.0), buy_price_pct)
    return fee + spread


def swap_net_benefit(proceeds_rub: float, gain_pp: float, years: float | None,
                     sell_spread_pp: float = 0.0, buy_spread_pp: float = 0.0,
                     sell_ofz: bool = False, buy_ofz: bool = False,
                     *, account_type: str = "broker",
                     sell_price_pct: float | None = None, buy_price_pct: float | None = None) -> tuple[float, float]:
    """(чистая выгода после издержек и налога, издержки) в рублях за срок владения."""
    y = max(years or 1.0, MIN_YEARS)
    costs = swap_costs(proceeds_rub, sell_spread_pp, buy_spread_pp, sell_ofz, buy_ofz,
                       sell_price_pct=sell_price_pct, buy_price_pct=buy_price_pct)
    gross_after_tax = proceeds_rub * gain_pp / 100 * y * tax_keep(account_type, "coupon")
    return gross_after_tax - costs, costs


def min_net_rub(proceeds_rub: float | None = None) -> float:
    """Минимальный смысл в рублях: 200 ₽ для крупных позиций, для мелких (<25 тыс. ₽) — max(100 ₽, 0,8% позиции)."""
    if proceeds_rub is None or proceeds_rub <= 0:
        return MIN_NET_RUB
    return min(MIN_NET_RUB, max(MIN_SMALL_NET_RUB, proceeds_rub * MIN_NET_POS_RATIO))


def worth_it(net_benefit_rub: float, costs_rub: float, proceeds_rub: float | None = None) -> bool:
    """Правило «минимальный смысл»: чистая выгода ≥ 1,5 × издержки и ≥ min_net_rub(proceeds_rub)."""
    floor = min_net_rub(proceeds_rub)
    return net_benefit_rub >= floor - 1e-9 and net_benefit_rub >= MIN_NET_RATIO * costs_rub - 1e-9


def why_not(net_benefit_rub: float, costs_rub: float, proceeds_rub: float | None = None) -> str:
    """Короткая причина отказа для журнала («пользы нет — …»)."""
    floor = min_net_rub(proceeds_rub)
    return (f"чистая выгода около {net_benefit_rub:.0f} ₽ при издержках {costs_rub:.0f} ₽ "
            f"(нужно ≥ {max(floor, MIN_NET_RATIO * costs_rub):.0f} ₽)")
