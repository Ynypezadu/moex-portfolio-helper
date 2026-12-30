"""«Облигации недели» и «первые на вылет» (раздел 9 описания docs/protocols/bond-picker-rules.md).

Решение пользователя 13.11: «Деньги — моя забота. Если идея цельная, я что-то продам для неё. Или подсказывай
бумаги в моём портфеле, которые стоят первыми на вылет». Поэтому:
  9.1  в день покупок (11-е и 26-е число, с 17.11), когда свободных денег меньше порога, — до 3 лучших бумаг
       подбора (те же правила 1–16, тот же отбор bond_picker.prepare/assemble) по 10 000 ₽ на бумагу
       и блок «первые на вылет»; повтор того же — не слать, но не реже раза в 28 дней;
  9.2  «первые на вылет» — бумаги портфеля по признакам А–Г, с запретами, парой для замены и лимитом 5%.
Только правила, без нейросети (разведка новичков — та же, что в подборе). Сомневаешься — НЕ предлагай продавать.

Выключатель: BOND_SWAP_ENABLED=1 (отдельно от BOND_PICKER_ENABLED). По умолчанию выключено. Сухой прогон: run(dry=True).
"""
from __future__ import annotations

import functools
import math
import os
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

import bond_picker as bp
import db
import signal_guard
import default_risk
import fees

# --- 9.1 -------------------------------------------------------------------------------------------
WEEK_PER_BOND_RUB = 10_000     # «на 10 тыс. ₽ — N шт.»
WEEK_RESEND_DAYS = 28          # то же самое — не слать, но не реже раза в месяц

# --- 9.2 -------------------------------------------------------------------------------------------
SIGN_B_RATING = "AA-"          # Б: рейтинг ниже AA−
SIGN_B_PREMIUM_PP = 1.0        #    и премия к ОФЗ меньше 1 п.п.
SIGN_V_RATING = "A-"           # В: рейтинг ниже A− (или нет) и премия меньше медианы ступени A−
BV_MAX_LOSS_PP = 0.3           # Б, В (замена ради риска): допустимо потерять до 0,3 п.п. доходности после налога, если рейтинг строго выше
SELL_PAD_PP = 0.3              # «не дешевле» = лучшая покупка − 0,3; доходность продаваемой + 0,3 / дюрация
MIN_PRICE = 80.0               # цена ниже 80% — не трогаем
MIN_HORIZON_MONTHS = 6         # до погашения/оферты меньше 6 месяцев — погасится сама
MIN_HORIZON_DAYS = 183         # те же 6 месяцев — в днях (без прыжков из-за длины месяцев)
SPREAD_MAX_PP = 1.0            # нормально продать: разница лучших цен ≤ 1 п.п.
MIN_TURNOVER_RUB = 300_000     # и оборот ≥ 300 тыс. ₽ в день
RECENT_PICK_DAYS = 90          # купленные по подбору меньше 90 дней назад — не трогаем
KEEP_DAYS = 90                 # «Оставляю»
KEEP_DAYS_A = 30               # «Оставляю» для признака А
CAP_EXCESS_MIN_RUB = 10_000    # порог превышения над одним базовым потолком для «на вылет»
SWAP_DUR_FREE_BUFFER_Y = 0.5   # допустимое удлинение модифицированной дюрации без штрафа, лет
SWAP_DUR_PENALTY_PP_PER_Y = 0.30  # требуемая премия к доходности за +1 год удлинения ModD сверх буфера
MAX_RISK_SWAPS = 3
MAX_INCOME_HORIZON_DAYS = 365
# Г: чистая выгода ≥ 1,5 × издержки и ≥ 200 ₽; для Д это справочная оценка.
# Замены ради риска проходят собственные правила.
SOURCE_MAX = 5                 # 9.2а: «откуда взять деньги» — до пяти строк
# 13.11 (решение пользователя): «всегда видеть самую худшую бумагу портфеля» и «лучшие — в связке с „на вылет“».
# Поэтому «откуда взять деньги» считается всегда: самые низкие доходности, пока не наберётся на все лучшие бумаги
TG_SOURCES = 1                 #       в Telegram — первая, остальные на сайте (коротко)
LONG_OFZ_YEARS = 5             #       длинные ОФЗ (до погашения больше 5 лет) не предлагаем
FIXED = ("Е", "Ж", "З", "И")  # знаки с решением «продать» без обычных запретов: Е — пользователь, Ж, З и И — правила риска
SIGN_ORDER = {"Е": -4, "Ж": -3, "З": -2, "И": -1, "А": 0, "Б": 1, "В": 2, "Г": 3}
SIGN_TITLE = {"А": "доля эмитента выше двух потолков", "Б": "риск не оплачен", "В": "низкий рейтинг без доплаты",
              "Г": "есть замена заметно лучше", "Д": "откуда взять деньги (самая низкая доходность)",
              "Е": "решение пользователя 15.11.2026",
              "Ж": "мелкий эмитент и очень высокая премия", "З": "очень высокая премия и слабый рейтинг",
              "И": "рейтинг ниже A−: риск не окупается"}

# Автоправила (15.11.2026, решение пользователя; пороги — docs/results/bond-default-classes-results.md и
# docs/results/vdo-angels-results.md). Нужны свежий дневной расчёт default_risk (≤3 дней) и свежий рейтинг (≤30 дней).
RATING_DOWNGRADE_DAYS = 365    # З (вторая часть): рейтинг понижен за последние 12 месяцев — только там, где история есть
Z_REASON = "доходность намного выше ОФЗ и рейтинг {r} — в прошлом такие бумаги не платили в несколько раз чаще обычных"
# «И» (17.11.2026, исследование М3: docs/results/rating-premium-plus-results.md): бумаги ниже A− или без рейтинга (кроме ОФЗ)
# держим только если до погашения/оферты ≤ 12 месяцев И долг эмитента на бирже > 1 млрд ₽ И нет других знаков; иначе — «на вылет»
I_REASON = "рейтинг ниже A−: риск не окупается (исследование 17.11)"
I_KEEP_MONTHS = 12
Z10_REASON = "доходность намного выше ОФЗ, а рейтинг недавно понижали — в прошлом такие бумаги не платили в несколько раз чаще обычных"

# Решение пользователя 15.11.2026 (итог docs/results/vdo-angels-results.md): избавиться от этих бумаг. Знак «Е» —
# человек решил сам, поэтому для них не действуют запреты «цена ниже 80%», спред, оборот, срок до погашения и
# «куплена по подбору <90 дней». Действуют: «дефолт уже был» (бумага после дефолта), «Оставляю», нет карточки/доски/заявки.
# Список можно менять без правки кода: db.set_state("bond_swap:user_sell", [{"isin", "name", "reason"}, ...]);
# пока в базе ничего нет — берётся этот.
USER_SELL_KEY = "bond_swap:user_sell"
USER_SELL_DEFAULT = [
    {"isin": "RU000A10CB66", "name": "Сегежа3P6R", "reason": "рейтинг понижен до B, денег на погашение 2027 не видно"},
    {"isin": "RU000A10DY50", "name": "Сегежа3P8R", "reason": "рейтинг понижен до B, денег на погашение 2027 не видно"},
    {"isin": "RU000A10BS76", "name": "ВУШ 1Р4", "reason": "рейтинг понижен, процентов едва хватает платить"},
    {"isin": "RU000A106GB6", "name": "ЛТрейд 1P9", "reason": "рейтинг понижен, прибыль упала почти вдвое"},
    {"isin": "RU000A10DA74", "name": "ЭталонФин4", "reason": "рейтинг понижен, на погашение 2027 денег не видно"},
    {"isin": "RU000A10C6M3", "name": "Уралкуз1Р1", "reason": "рейтинг понижен, прогноз негативный"},
    {"isin": "RU000A107P62", "name": "СибКХП 1P2", "reason": "мелкий эмитент и очень высокая доходность"},
    {"isin": "RU000A10C6Z5", "name": "Легенда2P4", "reason": "погашение 2027 больше годовой выручки, прибыль падает"},
    {"isin": "RU000A10BQM7", "name": "ТД РКС 2Р5", "reason": "про эмитента почти ничего не известно — оценить нечем"},
    {"isin": "RU000A10B2F7", "name": "Роделен 2Р3", "reason": "рейтинг недавно понижали, отчётности нет"},
    {"isin": "RU000A10BTT6", "name": "УЛК 1Р1", "reason": "про эмитента почти ничего не известно — оценить нечем"},
    {"isin": "RU000A10D1J9", "name": "ЭЛРЕШ 1Р2", "reason": "налоговые претензии, процентов едва хватает платить"},
]
SITE_STALE_DAYS = 3            # карточки сайта старше 3 дней не показываем
STATE_PROTECTION = "bond_swap:protection"
STATE_VIEW = "bond_swap:view"   # последняя выдача для сайта: {'date', 'run_id', 'content'}
STATE_SELLS_SENT = "bond_swap:sells_sent"  # ISIN бумаг Е/Ж/З, о которых уже писали: {'date', 'isins'}
STATE_SENT = "bond_swap:sent"   # последняя отправка «Облигаций недели»: {'date', 'sig'}


def enabled() -> bool:
    return os.getenv("BOND_SWAP_ENABLED", "").strip() == "1"


def _ceil2(x: float) -> float:
    return math.ceil(x * 100 - 1e-6) / 100


def _price(x: float) -> str:
    return bp._pct(x, 2).rstrip("0").rstrip(",")


def _rating_text(r: str | None) -> str:
    return (r or "").replace("-", "−")


# ---------------------------------------------------------------------------------------------------
# 9.2. Признаки и запреты
# ---------------------------------------------------------------------------------------------------

def is_ofz(p: dict[str, Any], row: dict[str, Any] | None) -> bool:
    import fees
    merged = {**(p or {}), **({"BOARDID": (row or {}).get("BOARDID")} if row else {})}
    return fees.is_ofz(merged)


def _sell_ofz(v: dict[str, Any]) -> bool:
    return is_ofz(v, v.get("row")) or fees.is_ofz(v)


def _sell_fee(v: dict[str, Any]) -> float:
    """Доля комиссии при продаже позиции v: ОФЗ 0,005%, остальные — как в подборе (fees.SIDE_FEE_PCT, 0,1%)."""
    return fees.side_fee_pct(_sell_ofz(v)) / 100


def comparable(p: dict[str, Any], row: dict[str, Any] | None, card: dict[str, Any] | None, today: date) -> str | None:
    """Почему доходность бумаги несравнима (флоатер, линкер, валютная, амортизируемая, тип неизвестен) — или None.
    Для признаков Б, В, Г. Сомневаемся (нет карточки, тип не из списка) — несравнима."""
    if p.get("sec_type") != "bond":
        return "валютная/еврооблигация"
    if not row:
        return "нет данных доски"
    rej = bp.static_reject(row, today)
    if rej and rej[0] in ("1", "2"):
        return f"тип: {rej[1]}"
    if not card:
        return "нет карточки бумаги"
    if str(card.get("AMORTBOND") or "0") != "0":
        return "амортизируемая"
    if card.get("BOND_TYPE") not in bp.ALLOWED_BONDTYPE:
        return f"тип: {card.get('BOND_TYPE')}"
    return None


def bans(p: dict[str, Any], row: dict[str, Any] | None, card: dict[str, Any] | None, today: date,
         facts: dict[str, Any]) -> list[str]:
    """Запреты 9.2 (кроме оборота — он проверяется последним, только для попавших). Пустой список — можно."""
    isin = (p.get("isin") or "").upper()
    out = []
    if is_ofz(p, row):
        out.append("ОФЗ")
    if isin in facts["held"]:
        out.append("в списке «держу после дефолта»")
    if not card:
        out.append("нет карточки бумаги")
    elif isin in facts["defaulted"] or str(card.get("HASDEFAULT")) != "0" or str(card.get("HASTECHNICALDEFAULT")) != "0":
        out.append("признак дефолта")
    if isin in facts["alerts"]:
        out.append("открыта тревога")
    if isin in facts["recent"]:
        out.append(f"куплена по подбору меньше {RECENT_PICK_DAYS} дней назад")
    if isin in facts["keeps"]:
        out.append("«Оставляю»")
    if not row:
        out.append("нет на основной доске — продать нормально нельзя")
        return out
    if row.get("TRADINGSTATUS") != "T":
        out.append("торги по бумаге не подтверждены")
    bid, offer = bp._f(row.get("BID")), bp._f(row.get("OFFER"))
    price = bid or bp._f(row.get("LAST")) or bp._f(row.get("PREVPRICE"))
    if price is None:
        out.append("цены нет")
    elif price < MIN_PRICE:
        out.append(f"цена {bp._pct(price)}% < {MIN_PRICE:.0f}%")
    horizon, _ = bp.horizon_date(row)
    if not horizon:
        out.append("срок погашения неизвестен")
    elif horizon <= today + timedelta(days=MIN_HORIZON_DAYS):
        out.append(f"до погашения/оферты не больше {MIN_HORIZON_MONTHS} мес. ({bp._ddmm(horizon, year=True)})")
    if not bid or bid <= 0:
        out.append("нет заявки на покупку")
    elif not offer or offer <= 0:
        out.append("нет заявки на продажу — разница цен неизвестна")
    elif offer - bid > SPREAD_MAX_PP + 1e-9:
        out.append(f"разница цен {bp._pct(offer - bid, 2)} п.п. > 1")
    if bp._f(row.get("ACCRUEDINT")) is None:
        out.append("НКД неизвестен")
    return out


def user_sell_list() -> dict[str, dict[str, Any]]:
    """ISIN (верх. регистр) → {'name', 'reason'} — бумаги, которые пользователь решил продать."""
    try:
        items = db.get_state(USER_SELL_KEY)
    except Exception:  # noqa: BLE001
        items = None
    items = items if isinstance(items, list) else USER_SELL_DEFAULT
    return {str(i["isin"]).upper(): i for i in items if isinstance(i, dict) and i.get("isin")}


def user_bans(p: dict[str, Any], row: dict[str, Any] | None, card: dict[str, Any] | None,
              facts: dict[str, Any]) -> list[str]:
    """Запреты для бумаг из решения пользователя: только «после дефолта», «Оставляю» и невозможность выставить цену."""
    isin = (p.get("isin") or "").upper()
    out = []
    if (bp._f(p.get("quantity")) or 0) <= 0:
        out.append("нет штук")
    if isin in facts["held"]:
        out.append("в списке «держу после дефолта»")
    if not card:
        out.append("нет карточки бумаги")
    elif isin in facts["defaulted"] or str(card.get("HASDEFAULT")) != "0" or str(card.get("HASTECHNICALDEFAULT")) != "0":
        out.append("признак дефолта")
    if isin in facts["keeps"]:
        out.append("«Оставляю»")
    if not row:
        out.append("нет на основной доске — продать нормально нельзя")
    elif row.get("TRADINGSTATUS") != "T":
        out.append("торги по бумаге не подтверждены")
    elif (bp._f(row.get("BID")) or 0) <= SELL_PAD_PP:
        out.append("нет заявки на покупку — цену продажи не назвать")
    elif bp._f(row.get("ACCRUEDINT")) is None:
        out.append("НКД неизвестен")
    return out


def auto_sign(isin: str, facts: dict[str, Any]) -> tuple[str, str] | None:
    """Знак «Ж» или «З» по дневному расчёту риска и свежему рейтингу, либо None (в том числе «нет данных»).
    Ж: «двойной риск» — долг эмитента на бирже меньше 1 млрд ₽ и премия к ОФЗ ≥ 6 п.п.
    З: премия ≥ 6 п.п. и рейтинг сейчас ниже A− или его нет; или премия ≥ 10 п.п. и рейтинг понижен за 12 месяцев."""
    fl = (facts.get("auto") or {}).get(isin)
    if not fl:
        return None
    debt = fl.get("debt_bn")
    if fl.get("p6") and debt is not None and debt < default_risk.SMALL_DEBT_BN:
        return "Ж", default_risk.REASONS[default_risk.CODE_DOUBLE]
    state = (facts.get("rating_state") or {}).get(isin)
    if not state or not state[0]:      # свежей строки рейтинга нет — молчим
        return None
    rating = state[1]
    from ratings import is_low
    if fl.get("p6") and (rating is None or is_low(rating)):
        return "З", Z_REASON.format(r=_rating_text(rating) if rating else "не найден")
    if fl.get("p10") and isin in (facts.get("downgrades") or {}):
        return "З", Z10_REASON
    return None


def sign_i(v: dict[str, Any], facts: dict[str, Any], today: date) -> tuple[str, str] | None:
    """Знак «И»: рейтинг сейчас ниже A− или его нет (свежая строка ≤30 дней) и не выполнено условие «держим»:
    до погашения/оферты ≤ 12 месяцев, других знаков нет, долг > 1 млрд ₽ или неизвестен.
    Нет свежего дневного расчёта долгов или свежего рейтинга — знака нет («нет данных — нет знака», как у Ж и З).
    """
    debts = facts.get("debts")
    state = (facts.get("rating_state") or {}).get(v["isin"])
    if debts is None or not state or not state[0]:
        return None
    from ratings import is_low
    rating = state[1]
    if not (rating is None or is_low(rating)):
        return None
    debt = debts.get(str(v.get("emitter_id") or ""))
    near = bool(v.get("horizon")) and v["horizon"] <= bp._add_months(today, I_KEEP_MONTHS).isoformat()
    if not any(s != "Г?" for s in v["signs"]):
        if near and debt is not None and debt > default_risk.SMALL_DEBT_BN:
            return None
        if debt is None and (near or not v.get("horizon")):
            return None
    return "И", I_REASON


def sell_yield(row: dict[str, Any] | None) -> float | None:
    """Доходность продаваемой бумаги В ПОЛЬЗУ ТОГО, ЧТОБЫ НЕ ПРОДАВАТЬ: биржевая + 0,3 / дюрация (лет).
    Зеркально покупке (bond_picker.shown_yield): если цена продажи (лучшая покупка − 0,3) ниже цены, по которой биржа
    считала доходность, больше чем на 0,3 п.п., запас берём на всю эту разницу. Цены расчёта нет — None."""
    if not row:
        return None
    y, _ = bp.exchange_yield(row)
    dur = bp._f(row.get("Y_DURATION"))
    base, bid = bp._f(row.get("Y_PRICE")), bp._f(row.get("BID"))
    if y is None or not dur or dur <= 0 or not base:
        return None
    pad = SELL_PAD_PP
    if bid and base - (bid - SELL_PAD_PP) > pad:
        pad = base - (bid - SELL_PAD_PP)
    return y + pad / (dur / 365)


def _spread(row: dict[str, Any] | None) -> float:
    """Разница лучших цен, п.п. (нет данных — 0: издержку спреда не придумываем)."""
    bid, offer = bp._f((row or {}).get("BID")), bp._f((row or {}).get("OFFER"))
    return offer - bid if bid and offer and offer > bid else 0.0


def _duration_penalty_pp(v: dict[str, Any], pk: dict[str, Any]) -> tuple[float, float]:
    """(штраф в п.п. за скачок модифицированной дюрации ΔModD, сам скачок ModD в годах).
    Если данных по дюрации любой из сторон нет — возвращаем (0.0, 0.0)."""
    sell_days = bp._f((v.get("row") or {}).get("Y_DURATION"))
    buy_days = bp._f(pk.get("duration_days"))
    if not sell_days or sell_days <= 0 or not buy_days or buy_days <= 0:
        return 0.0, 0.0
    sell_md = fees.modified_duration(sell_days, v.get("sell_yield"))
    buy_md = fees.modified_duration(buy_days, pk.get("shown_yield"))
    if sell_md is None or buy_md is None:
        return 0.0, 0.0
    raw_delta = max(0.0, buy_md - sell_md)
    excess = max(0.0, raw_delta - SWAP_DUR_FREE_BUFFER_Y)
    return excess * SWAP_DUR_PENALTY_PP_PER_Y, raw_delta


def _mid_price(*pairs: Any) -> float | None:
    """Середина лучших цен (в % номинала) из пар (bid, offer) — для пересчёта спреда в рубли."""
    bids = [bp._f(b) for b, _ in pairs]
    offers = [bp._f(o) for _, o in pairs]
    lo = next((x for x in bids if x and x > 0), None)
    hi = next((x for x in offers if x and x > 0), None)
    if lo is not None and hi is not None:
        return (lo + hi) / 2
    return lo or hi


def swap_verdict(v: dict[str, Any], pk: dict[str, Any], gain: float) -> tuple[bool, float, float]:
    """Правило «минимальный смысл» для замены v → pk: (стоит ли, чистая выгода ₽, издержки ₽).
    Срок владения — до погашения/оферты покупаемой бумаги."""
    years = (pk.get("duration_days") or 365) / 365
    buy_spread = (pk["offer"] - pk["bid"]) if pk.get("offer") and pk.get("bid") and pk["offer"] > pk["bid"] else 0.0
    dur_pen, _ = _duration_penalty_pp(v, pk)
    eff_gain = gain - dur_pen
    acc_type = v.get("account_type") or "broker"
    row = v.get("row") or {}
    net, costs = fees.swap_net_benefit(
        v["proceeds"], eff_gain, years, _spread(row), buy_spread,
        sell_ofz=_sell_ofz(v), buy_ofz=fees.is_ofz(pk),
        account_type=acc_type,
        sell_price_pct=_mid_price((row.get("BID"), row.get("OFFER"))),
        buy_price_pct=_mid_price((pk.get("bid"), pk.get("offer"))),
    )
    return fees.worth_it(net, costs, proceeds_rub=v["proceeds"]), net, costs


def _strictly_better(pick: dict[str, Any], rating: str | None) -> bool:
    """Рейтинг бумаги подбора строго выше рейтинга продаваемой (ОФЗ — выше любой корпоративной; у продаваемой нет — любой рейтинг выше)."""
    if pick.get("kind") == "ofz":
        return True
    return bp._rating_index(pick.get("rating")) < bp._rating_index(rating)


def _not_worse(pick: dict[str, Any], rating: str | None) -> bool:
    """Рейтинг бумаги подбора не хуже рейтинга продаваемой (ОФЗ — лучше всех; у продаваемой нет — любой)."""
    return pick.get("kind") == "ofz" or bp._rating_index(pick.get("rating")) <= bp._rating_index(rating)


def evaluate(today: date, holdings: list[dict[str, Any]], board_rows: list[dict[str, Any]], steps: dict[str, Any],
             picks: list[dict[str, Any]], total: float, group_value: Callable[[str, dict[str, Any]], float],
             facts: dict[str, Any], liquidity_fn: Callable[[str, str], float | None], *,
             pick_for_sales: Callable[[list[dict[str, Any]]], list[dict[str, Any]]] | None = None,
             pair_conflict: Callable[..., bool] | None = None,
             rotation_ctx: dict[str, Any] | None = None,
             rotation_picks: list[dict[str, Any]] | None = None,
             income_picks: list[dict[str, Any]] | None = None,
             account_id: str | None = None,
             account_type: str = "broker",
             all_holdings: list[dict[str, Any]] | None = None,
             shared_issuer_spent: dict[str, float] | None = None,
             shared_bought_qty: dict[str, int] | None = None) -> dict[str, Any]:
    """Вердикты по портфелю, рисковые и финансовые замены, источники денег и покрытие расчёта.
    holdings — ctx['port'] из bond_picker.build_context (с group, value, emitter_id)."""
    by_secid = {r.get("SECID"): r for r in board_rows}
    by_isin = {(r.get("ISIN") or "").upper(): r for r in board_rows if r.get("ISIN")}
    curve = bp.ofz_curve(board_rows)
    med_am = (steps.get(SIGN_V_RATING) or (None, 0))[0]
    liq_cache: dict[str, float | None] = {}

    def turnover(r: dict[str, Any]) -> float | None:
        key = r["SECID"]
        if key not in liq_cache:
            try:
                liq_cache[key] = liquidity_fn(key, r.get("BOARDID"))
            except Exception:  # noqa: BLE001
                liq_cache[key] = None
        return liq_cache[key]

    bond_value: dict[str, float] = {}
    for p in (all_holdings if all_holdings is not None else holdings):
        if p.get("sec_type") in ("bond", "eurobond"):
            bond_value[p.get("group")] = bond_value.get(p.get("group"), 0.0) + (p.get("value") or 0.0)
    rows: list[dict[str, Any]] = []
    user_list = user_sell_list()
    for p in holdings:
        if p.get("sec_type") not in ("bond", "eurobond"):
            continue
        isin = (p.get("isin") or "").upper()
        r = by_secid.get(p.get("secid")) or by_isin.get(isin)
        card = facts["cards"].get(isin)
        rating_known = isin in facts["ratings"]          # строки нет — рейтинг не собран (не путать с «рейтинга нет»)
        rating = facts["ratings"].get(isin) or None
        y = sell_yield(r)
        bid = bp._f((r or {}).get("BID"))
        ofz = is_ofz(p, r)
        acc_t = p.get("account_type") or account_type
        # Та же формула «после налога», что у покупаемой ноги (net_yield), без повторной комиссии покупки.
        dur_days = bp._f((r or {}).get("Y_DURATION"))
        price_pct = bid or bp._f((r or {}).get("LAST")) or bp._f((r or {}).get("Y_PRICE"))
        coupon_pct = bp._f((r or {}).get("COUPONPERCENT"))
        net_y = (
            fees.net_yield(
                y, (dur_days or 365.0) / 365.0, ofz=ofz,
                price_pct=price_pct, coupon_pct=coupon_pct,
                account_type=acc_t, buy_fee=False,
            )
            if y is not None else None
        )
        v: dict[str, Any] = {
            "account_id": p.get("account_id") or account_id,
            "account_type": acc_t,
            "account_label": p.get("account_label"),
            "isin": isin, "secid": (r or {}).get("SECID") or p.get("secid"), "name": p.get("name"),
            "emitter_id": p.get("emitter_id"), "group": p.get("group"), "inn": p.get("inn") or (card or {}).get("INN"),
            "sovereign": ofz, "qty": float(p.get("quantity") or 0),
            "value": p.get("value") or 0.0, "rating": rating, "sell_yield": y, "net_yield": net_y,
            "premium": bp.premium_pp(r, curve) if r else None, "bid": bid,
            "accrued": bp._f((r or {}).get("ACCRUEDINT")) or 0.0,
            "sell_limit": _ceil2(bid - SELL_PAD_PP) if bid else None,
            "horizon": (bp.horizon_date(r)[0].isoformat() if r and bp.horizon_date(r)[0] else None),
            "bans": bans(p, r, card, today, facts), "signs": [], "sign": None, "why": "", "row": r,
        }
        fixed = ("Е", user_list[isin]["reason"]) if isin in user_list else (None if is_ofz(p, r) else auto_sign(isin, facts))
        if fixed:   # решение человека или правила риска: свои, более узкие запреты
            v["fixed"] = fixed
            v["bans"] = user_bans(p, r, card, facts)
        v["not_comparable"] = comparable(p, r, card, today)
        if v["not_comparable"] is None and not rating_known and not is_ofz(p, r):
            v["not_comparable"] = "рейтинг не собран"
        # А — только облигации эмитента: продажей облигаций перевес в акциях не исправить.
        # Базовый потолок по рейтингу (без половинного множителя малого долга): уже купленное сверх потолка не продаём,
        # пока доля <= 2 * base_cap; строго выше И превышение >= 10 000 ₽ → «на вылет до потолка».
        share = bond_value.get(p.get("group"), 0.0) / total if total else 0
        v["group_share"] = share
        base_cap = bp.issuer_cap(rating) if rating_known else (bp.issuer_cap(None) or bp.issuer_cap("A-"))
        v["base_cap"] = base_cap
        if total > 0 and share > 2 * base_cap + 1e-9 and (share * total - base_cap * total) >= CAP_EXCESS_MIN_RUB - 1e-9 and not is_ofz(p, r):
            v["signs"].append("А")
        if v["not_comparable"] is None and v["premium"] is not None:
            ri = bp._rating_index(rating)
            if ri > bp._rating_index(SIGN_B_RATING) and v["premium"] < SIGN_B_PREMIUM_PP:
                v["signs"].append("Б")
            if ri > bp._rating_index(SIGN_V_RATING) and med_am is not None and v["premium"] < med_am:
                v["signs"].append("В")
        if not v.get("fixed") and not is_ofz(p, r):   # И: после других признаков — «нет других знаков»
            fixed_i = sign_i(v, facts, today)
            if fixed_i:
                v["fixed"] = fixed_i
                v["bans"] = user_bans(p, r, card, facts)
        if v["not_comparable"] is None and y is not None:
            v["signs"].append("Г?")  # проверится парой (выигрыш ≥ 2 п.п.)
        rows.append(v)

    def unit(v: dict[str, Any]) -> float:
        face = bp._f((v.get("row") or {}).get("FACEVALUE")) or 1000.0   # у амортизируемых текущий номинал меньше 1000
        return v["sell_limit"] * face / 100 + v["accrued"]

    # Оборот (последний запрет) — только для попавших по признаку и без других запретов
    def liquid(v: dict[str, Any]) -> bool:
        if v["bans"]:
            return False
        t = turnover(v["row"])
        v["turnover"] = t
        if t is None:
            v["bans"].append("оборот неизвестен")
        elif t < MIN_TURNOVER_RUB:
            v["bans"].append(f"оборот {t / 1e3:.0f} тыс. ₽ в день < 300 тыс.")
        return not v["bans"]

    def liquid_source(v: dict[str, Any]) -> bool:
        """Оборот для «откуда взять деньги» (ОФЗ здесь можно)."""
        t = turnover(v["row"])
        v["turnover"] = t
        return t is not None and t >= MIN_TURNOVER_RUB

    cands: list[dict[str, Any]] = []
    # Е: решение пользователя — вся позиция, первыми и без лимита «до 3»
    for v in rows:
        if v.get("fixed") and not v["bans"]:
            qty = int(v["qty"])
            if qty > 0 and v["sell_limit"]:
                v.update(sign=v["fixed"][0], sell_qty=qty, proceeds=qty * unit(v) * (1 - _sell_fee(v)))
                cands.append(v)

    # А: по группе эмитента — продаём излишек начиная с выпуска с самой низкой доходностью.
    groups: dict[str, list[dict[str, Any]]] = {}
    # Эмитент уже продаётся по решению пользователя («Е») — перевес не продаём второй раз. Для «Ж» и «З» (автоправила)
    # перевес считаем после их продажи: излишек уменьшается на вырученное
    user_groups = {v["group"] for v in cands if v["sign"] == "Е"}
    fixed_proceeds: dict[str, float] = {}
    for v in cands:
        if v["sign"] in ("Ж", "З", "И"):
            fixed_proceeds[v["group"]] = fixed_proceeds.get(v["group"], 0.0) + v["proceeds"]
    for v in rows:
        if "А" in v["signs"] and not v.get("fixed") and v["group"] not in user_groups:
            groups.setdefault(v["group"], []).append(v)
    for g, members in groups.items():
        ok = [v for v in members if liquid(v)]
        if not ok:
            continue
        ok.sort(key=lambda v: (v["base_cap"],
                               v["sell_yield"] if v["sell_yield"] is not None else float("inf"), -v["value"]))
        remaining = ok[0]["group_share"] * total - fixed_proceeds.get(g, 0.0)
        triggered_caps = set()
        for v in ok:
            base_cap = v["base_cap"]
            if remaining > 2 * base_cap * total + 1e-9:
                triggered_caps.add(base_cap)
            excess = remaining - base_cap * total
            if base_cap not in triggered_caps or excess < CAP_EXCESS_MIN_RUB - 1e-9:
                v["why"] = "А: продажи других выпусков уменьшают долю до допустимого уровня"
                continue
            unit_rub = unit(v)
            if unit_rub <= 0:
                continue
            qty = min(math.ceil(excess / unit_rub - 1e-9), int(v["qty"]))
            gross = qty * unit_rub
            if qty <= 0 or gross < CAP_EXCESS_MIN_RUB - 1e-9:
                continue
            v.update(sign="А", sell_qty=qty, proceeds=gross * (1 - _sell_fee(v)), excess_rub=excess)
            cands.append(v)
            remaining -= gross

    protection = [v for v in rows if v["qty"] > 0 and
                  (v.get("fixed") or "А" in v["signs"] or "Б" in v["signs"])]
    if pick_for_sales is not None:
        picks = pick_for_sales(protection)
    else:
        blocked = bp.purchase_blocker(today, protection, tainted={}, with_db=False)
        picks = [pk for pk in picks if not blocked(pk)]
    if pair_conflict is None:
        pair_conflict = bp.purchase_blocker(today, [], tainted={}, with_db=False)

    # Пары: бумага подбора с рейтингом не хуже (для А — лучшая из подбора), лимит 5% после замены
    # Место до потолка эмитента бумаги подбора. Её саму не вычитаем: продажа «на вылет» и есть деньги на эту покупку
    # (13.11: суммы подбора — до потолка, так что «место минус покупка» почти всегда ноль)
    def issuer_room(pk: dict[str, Any]) -> float:
        return pk.get("issuer_room_rub", pk.get("room_rub", float("inf")))

    issuer_spent: dict[str, float] = shared_issuer_spent if shared_issuer_spent is not None else {}

    def issuer_available(pk: dict[str, Any]) -> float:
        return issuer_room(pk) - issuer_spent.get(pk["group"], 0.0)

    bought_qty: dict[str, int] = shared_bought_qty if shared_bought_qty is not None else {}
    bought: list[dict[str, Any]] = []
    rotation_missing: set[str] = set()

    rotation_ctx = rotation_ctx or {}
    category_used: dict[tuple[str, str], float] = rotation_ctx.get("shared_category_used", {})
    sector_of = rotation_ctx.get("sector_of", lambda _: None)
    low_state = rotation_ctx.get("low_state")
    sector_state = rotation_ctx.get("sector_state")

    def categories(item: dict[str, Any], *, sale: bool = False) -> dict[tuple[str, str], float]:
        if item.get("sovereign") or item.get("kind") == "ofz":
            return {}
        limits = {}
        sector = sector_of(item)
        if sector and sector_state:
            held, base, corp = sector_state(sector)
            if corp >= bp.SECTOR_MIN_BASE_RUB:
                limits[("sector", sector)] = bp.SECTOR_CAP_SHARE * base - held
        rating = item.get("rating")
        if sale:
            rating = (facts.get("rating_state") or {}).get(item["isin"], (False, None))[1]
        if low_state and low_state[2] >= bp.SECTOR_MIN_BASE_RUB and bp._below_aa_minus(rating):
            held, base, _ = low_state
            limits[("rating", "below_AA-")] = bp.LOW_RATING_CAP_SHARE * base - held
        return limits

    def sold_value(v: dict[str, Any], qty: int) -> float:
        return v["value"] * qty / v["qty"] if v["qty"] else 0.0

    def rotation_room(v: dict[str, Any], pk: dict[str, Any], qty: int) -> float:
        sold = categories(v, sale=True)
        return min((headroom - category_used.get(key, 0.0) + (sold_value(v, qty) if key in sold else 0.0)
                    for key, headroom in categories(pk).items()), default=float("inf"))

    def spend_rotation(v: dict[str, Any], pk: dict[str, Any], amount: float) -> None:
        sold = categories(v, sale=True)
        purchased = categories(pk)
        credit = sold_value(v, v["sell_qty"])
        for key in sold.keys() | purchased.keys():
            category_used[key] = category_used.get(key, 0.0) + (
                (amount if key in purchased else 0.0) - (credit if key in sold else 0.0)
            )

    def replacement(v: dict[str, Any], pk: dict[str, Any], n: int | None) -> dict[str, Any] | None:
        group_room = issuer_available(pk)
        cap_room = rotation_room(v, pk, v["sell_qty"])
        planned = pk.get("cost_rub") or v["proceeds"]
        if (n is not None and v["proceeds"] <= group_room + 1e-6
                and planned <= cap_room + 1e-6
                and (cap_room == float("inf") or planned <= v["proceeds"] + 1e-6)):
            return {**pk, "no": n}
        if not rotation_ctx or (n is not None and cap_room == float("inf")):
            return None
        budget = min(group_room, cap_room, v["proceeds"], rotation_ctx.get("per_bond_cap", float("inf")))
        acc_type = v.get("account_type") or "broker"
        sized = bp.size({**pk, "room_rub": budget}, budget, account_type=acc_type) if budget >= bp.MIN_POSITION_RUB else None
        return {**sized, "no": None} if sized else None

    def income_pair(v: dict[str, Any], pk: dict[str, Any], gain: float, *, gain_is_net: bool = False) -> tuple[dict[str, Any] | None, str]:
        acc_type = v.get("account_type") or "broker"
        if acc_type == "broker":
            ldv_info = (facts.get("ldv_protected") or {}).get((v.get("isin") or "").upper())
            if ldv_info:
                return None, f"до 3-летней ЛДВ осталось {ldv_info['days_left']} дн. (с {ldv_info['ldv_ddmm']}) — не трогаем"
        row = v["row"]
        price = unit(v) * (1 - _sell_fee(v))
        group_room = issuer_available(pk)
        # У реального снимка используем объём у лучшей цены и размер лота.
        if rotation_ctx:
            lot = int(bp._f(row.get("LOTSIZE")) or 1)
            depth = bp._f(row.get("BIDDEPTH")) or bp._f(row.get("BIDDEPTHT")) or 0
            offer_depth = pk.get("best_offer_qty") or 0
            next_depth = offer_depth - bought_qty.get(pk["isin"], 0)
            if depth <= 0 or offer_depth <= 0:
                rotation_missing.add(v["isin"])
                return None, "нет проверенного объёма по лучшим ценам"
            max_qty = min(int(v["qty"]), int(depth) * lot)
            max_qty -= max_qty % lot
            if max_qty <= 0 or next_depth <= 0 or price <= 0:
                return None, "мало лотов в заявках"
            asset_days = bp._f(row.get("Y_DURATION"))
            buy_days = pk.get("duration_days")
            if not asset_days or not buy_days or not pk.get("bid") or not pk.get("offer"):
                rotation_missing.add(v["isin"])
                return None, "нет дюрации или двух цен"
            candidate = None
            # При меньшей продаже отрасль и рейтинг могут освободить меньше места.
            # Если так, уменьшаем покупку в целых лотах до осуществимой пары.
            while next_depth > 0:
                budget = min(group_room, rotation_room(v, pk, max_qty), max_qty * price,
                             rotation_ctx.get("per_bond_cap", float("inf")))
                candidate = bp.size({**pk, "room_rub": budget, "offer_qty": next_depth}, budget,
                                    get_fund_rate=rotation_ctx.get("rotation_fund_rate"),
                                    lot_size=pk["buy_lot_size"], account_type=acc_type)
                if not candidate:
                    return None, "не хватает лотов или места до потолка"
                qty = math.ceil(candidate["cost_rub"] / (price * lot) - 1e-9) * lot
                if qty <= max_qty and candidate["cost_rub"] <= rotation_room(v, pk, qty) + 1e-6:
                    break
                next_depth = candidate["quantity"] - 1
            if not candidate or next_depth <= 0:
                return None, "не хватает места до потолка после частичной продажи"
            candidate = {**candidate, "no": None, "sell_qty": qty, "proceeds": qty * price}
        else:
            candidate = replacement(v, pk, 1)
            if candidate is None:
                return None, "у бумаги подбора не хватает места до потолка эмитента"
            candidate = {**candidate, "no": None, "sell_qty": v["sell_qty"], "proceeds": v["proceeds"]}

        amount = min(candidate["cost_rub"], candidate["proceeds"])
        # Одинаковый горизонт для двух бумаг, не дольше года и их оставшихся сроков.
        days = [MAX_INCOME_HORIZON_DAYS, bp._f(row.get("Y_DURATION")) or 365, pk.get("duration_days") or 365]
        for horizon in (v.get("horizon"), pk.get("horizon_date")):
            if (day := bp._d(horizon)) is not None:
                days.append((day - today).days)
        years = min(days) / 365
        if years <= 0:
            return None, "срок сравнения истёк"
        sell_price_pct = _mid_price((row.get("BID"), row.get("OFFER")))
        buy_price_pct = _mid_price((pk.get("bid"), pk.get("offer")))
        costs = fees.swap_costs(
            amount, _spread(row), _spread({"BID": pk.get("bid"), "OFFER": pk.get("offer")}),
            sell_ofz=_sell_ofz(v), buy_ofz=fees.is_ofz(pk),
            sell_price_pct=sell_price_pct, buy_price_pct=buy_price_pct,
        )
        dur_pen, raw_delta = _duration_penalty_pp(v, pk)
        eff_gain = gain - dur_pen
        if eff_gain <= 0:
            return None, f"удлинение дюрации (+{raw_delta:.1f} г.) съедает выигрыш по доходности"
        eff_gain_after_tax = eff_gain if gain_is_net else fees.after_tax_pp(eff_gain, account_type=acc_type)
        net = amount * eff_gain_after_tax / 100 * years - costs
        # Комиссия и спред продажи относятся ко всем проданным лотам, в том числе к остатку.
        remainder = candidate["proceeds"] - amount
        extra = (remainder * fees.side_fee_pct(_sell_ofz(v)) / 100
                 + fees.spread_cost_rub(remainder, _spread(row), sell_price_pct))
        net, costs = net - extra, costs + extra
        if not fees.worth_it(net, costs, proceeds_rub=candidate["proceeds"]):
            return None, "пользы мало: " + fees.why_not(net, costs, proceeds_rub=candidate["proceeds"])
        return {**candidate, "account_id": v.get("account_id"), "account_type": acc_type,
                "net_benefit_rub": net, "swap_cost_rub": costs}, ""

    def pair_for(v: dict[str, Any]) -> tuple[dict[str, Any] | None, float | None, str]:
        best, best_gain, why = None, None, "в подборе нет бумаги"
        indexed = list(enumerate(picks, 1))
        indexed.extend((None, pk) for pk in rotation_picks or [])
        if v["sign"] == "Г" and income_picks is not None:
            indexed = [(None, pk) for pk in income_picks]
        acc_type = v.get("account_type") or "broker"
        v_acc = v.get("account_id")
        for n, pk in indexed:
            if pk.get("kind") == "fx" or pair_conflict(pk, against=v):
                continue
            if pk.get("account_id") and v_acc and pk["account_id"] != v_acc:
                continue
            if v["sign"] == "Г" and any(pair_conflict(pk, against=sale) for sale in swaps):
                continue
            # Прибавка после налога: одна формула net_yield на обеих ногах (F4).
            buy_net = pk.get("net_yield")
            sell_net = v.get("net_yield")
            if buy_net is not None and sell_net is not None:
                gain = buy_net - sell_net
                gain_after_tax = gain
                gain_is_net = True
            elif v["sell_yield"] is not None and pk.get("shown_yield") is not None:
                gain = pk["shown_yield"] - v["sell_yield"]
                gain_after_tax = fees.after_tax_pp(gain, account_type=acc_type)
                gain_is_net = False
            else:
                gain = None
                gain_after_tax = None
                gain_is_net = False
            if v["sign"] in FIXED:   # решение человека или правила риска: замена — первая бумага подбора, на которую хватает места
                candidate = replacement(v, pk, n)
                if candidate is not None:
                    return {**candidate, "account_id": v_acc, "account_type": acc_type}, gain, ""
                continue
            if v["sign"] != "А":
                if not _not_worse(pk, v["rating"]):
                    why = "в подборе нет бумаги с рейтингом не хуже"
                    continue
                if gain is None:
                    why = "доходность не определена"
                    continue
                if v["sign"] == "Г":
                    if gain <= 0:
                        why = "выигрыша в доходности нет"
                        continue
                    candidate, why = income_pair(v, pk, gain, gain_is_net=gain_is_net)
                    if candidate and (not best or candidate["net_benefit_rub"] > best["net_benefit_rub"]):
                        best, best_gain = candidate, gain
                    continue
                # Б и В заменяют ради снижения риска.
                if not _strictly_better(pk, v["rating"]):
                    why = "в подборе нет бумаги с рейтингом строго выше"
                    continue
                if (gain_after_tax if gain_after_tax is not None else 0.0) < -BV_MAX_LOSS_PP - 1e-9:
                    why = f"потеря доходности после налога больше {bp._pct(BV_MAX_LOSS_PP)} п.п."
                    continue
            candidate = replacement(v, pk, n)
            if candidate is None:
                why = ("у бумаги подбора не хватает места до потолка эмитента"
                       if v["proceeds"] > issuer_available(pk) + 1e-6
                       else "у замены не хватает места до потолка отрасли или рейтинга")
                continue
            candidate = {**candidate, "account_id": v_acc, "account_type": acc_type}
            if v["sign"] == "А":
                return candidate, gain, ""
            if best is None or gain > best_gain:
                best, best_gain = candidate, gain
        return best, best_gain, ("" if best else why)

    swaps: list[dict[str, Any]] = []
    for v in cands:
        v["pair"], v["gain"], v["pair_why"] = pair_for(v)

    # Б, В, Г — вся позиция. Сначала пара (без сети), оборот — последним (запрос к бирже)
    for v in rows:
        if v["sign"] or v["why"] or v["bans"]:
            continue
        sign = "Б" if "Б" in v["signs"] else "В" if "В" in v["signs"] else "Г" if "Г?" in v["signs"] else None
        if not sign:
            continue
        v.update(sign=sign, sell_qty=int(v["qty"]), proceeds=int(v["qty"]) * unit(v) * (1 - _sell_fee(v)))
        if sign == "Г":
            cands.append(v)
            continue
        v["pair"], v["gain"], v["pair_why"] = pair_for(v)
        if not v["pair"]:
            v["why"] = f"{sign}: {v['pair_why']}"
            v["sign"] = "Г" if "Г?" in v["signs"] else None
            if v["sign"]:
                cands.append(v)
            continue
        if not liquid(v):
            v["sign"] = None
            continue
        cands.append(v)

    def order(v: dict[str, Any]) -> tuple[int, float]:
        return SIGN_ORDER[v["sign"]], -(v["gain"] if v["gain"] is not None else -99)

    def record(v: dict[str, Any]) -> None:
        if pk := v.get("pair"):
            amount = min(v["proceeds"], pk.get("cost_rub") or v["proceeds"]) if rotation_ctx else v["proceeds"]
            issuer_spent[pk["group"]] = issuer_spent.get(pk["group"], 0.0) + amount
            spend_rotation(v, pk, amount)
            bought.append(pk)
            bought_qty[pk["isin"]] = bought_qty.get(pk["isin"], 0) + pk.get("quantity", 0)
        swaps.append(v)

    for v in sorted((p for p in cands if p["sign"] != "Г"), key=order):
        if v["sign"] not in FIXED and sum(1 for x in swaps if x["sign"] not in FIXED) >= MAX_RISK_SWAPS:
            v["why"] = v["why"] or f"{v['sign']}: не вошла в первые {MAX_RISK_SWAPS}"
            if v["sign"] in ("Б", "В") and "Г?" in v["signs"]:
                v["sign"] = "Г"
            continue
        v["pair"], v["gain"], v["pair_why"] = pair_for(v)
        if v["sign"] not in ("А",) + FIXED and not v["pair"]:
            v["why"] = f"{v['sign']}: {v['pair_why']}"
            v["sign"] = "Г" if "Г?" in v["signs"] else None
            continue
        record(v)

    remaining = [v for v in cands if v["sign"] == "Г"]
    while remaining:
        feasible = []
        for v in remaining:
            if any(pair_conflict(pk, against=v) for pk in bought):
                v["why"] = "Г: выпуск или эмитент уже есть в плане покупок"
                continue
            v["pair"], v["gain"], v["pair_why"] = pair_for(v)
            if v["pair"] and liquid(v):
                feasible.append(v)
            elif v["pair"]:
                if v.get("turnover") is None:
                    rotation_missing.add(v["isin"])
                v["why"] = "Г: " + "; ".join(v["bans"])
            else:
                risk_reason = v["why"].split("; Г:", 1)[0] if v["why"].startswith(("Б:", "В:")) else None
                v["why"] = (f"{risk_reason}; Г: {v['pair_why']}" if risk_reason else f"Г: {v['pair_why']}")
        if not feasible:
            break
        chosen = max(feasible, key=lambda v: v["pair"]["net_benefit_rub"])
        chosen.update(sell_qty=chosen["pair"]["sell_qty"], proceeds=chosen["pair"]["proceeds"])
        record(chosen)
        remaining.remove(chosen)
    for v in remaining:
        v["sign"], v["pair"] = None, None
    # 9.2а. «Откуда взять деньги» (Д): бумаги портфеля с самой низкой доходностью (с запасом) среди тех, что можно
    # продать, — пока проданного не хватит на все лучшие бумаги; каждая — в пару к лучшей бумаге, на которую ещё
    # не хватает денег. Здесь можно ОФЗ (кроме длинных) и AAA–AA+. Пусто в подборе — продавать не в пользу чего.
    sources: list[dict[str, Any]] = []
    rub_picks = [(n, pk) for n, pk in enumerate(picks, 1) if pk.get("kind") != "fx"]
    acc_keys = list(dict.fromkeys(v.get("account_id") for v in rows)) or [account_id]
    need: dict[tuple[str | None, int], float] = {
        (acc_k, id(pk)): float(pk.get("cost_rub") or WEEK_PER_BOND_RUB)
        for acc_k in acc_keys
        for _, pk in rub_picks
        if not pk.get("account_id") or pk.get("account_id") == acc_k
    }
    # остаток меньше 2% суммы покупки — уже покрыт (правило пользы строку Д больше не блокирует, значит копейки отсекаем здесь)
    tiny: dict[tuple[str | None, int], float] = {k: max(1e-6, 0.02 * val) for k, val in need.items()}
    for v in swaps:  # А–Г уже дают деньги на свою пару (только в рамках того же счёта)
        pk = v.get("pair")
        v_acc = v.get("account_id")
        for _, real in rub_picks:
            if (v_acc, id(real)) in need and pk and pk.get("isin") and real.get("isin") == pk.get("isin"):
                covered = min(v["proceeds"], pk.get("cost_rub") or v["proceeds"]) if rotation_ctx else v["proceeds"]
                need[(v_acc, id(real))] = max(0.0, need[(v_acc, id(real))] - covered)
    if rub_picks:
        listed = {id(v) for v in swaps}
        pick_isins = {(pk.get("isin") or "").upper() for _, pk in rub_picks}
        keeps_set = facts.get("keeps") or set()
        long_line = bp._add_months(today, LONG_OFZ_YEARS * 12).isoformat()
        pool = []
        for v in rows:
            if (id(v) in listed or v["sell_yield"] is None or not v["row"] or v["isin"] in pick_isins
                    or any(pair_conflict(pk, against=v) for pk in bought)):
                continue
            if v["isin"] in keeps_set:
                continue
            if (v.get("account_type") or "broker") != "iis3" and (v.get("isin") or "").upper() in (facts.get("ldv_protected") or {}):
                continue  # близко к 3-летней ЛДВ — добровольно не продаём (как и знак «Г»)
            ofz = is_ofz({"isin": v["isin"], "name": v["name"]}, v["row"])
            other_bans = [b for b in v["bans"] if b != "ОФЗ"]
            if other_bans or (v["not_comparable"] is not None and not ofz):
                continue
            if ofz and (not v["horizon"] or v["horizon"] > long_line):
                continue  # длинная ОФЗ: её цена — ставка на ключевую, агент её не оценивает
            if ofz and comparable({"sec_type": "bond"}, v["row"], {"AMORTBOND": "0", "BOND_TYPE": v["row"].get("BONDTYPE")},
                                  today):
                continue  # ОФЗ-ПК/ИН/АД — доходность несравнима
            pool.append((v["sell_yield"], v, ofz))
        pool.sort(key=lambda x: x[0])
        for y, v, ofz in pool:
            if len(sources) >= SOURCE_MAX:
                break
            v_acc = v.get("account_id")
            v_type = v.get("account_type") or "broker"
            if all(val <= tiny[k] for k, val in need.items() if k[0] == v_acc):
                continue  # на все лучшие бумаги этого счёта денег уже хватает
            # первая лучшая бумага, на которую не хватает денег и ради которой продавать есть смысл (+0,1 п.п.)
            n, top = next(((n, pk) for n, pk in rub_picks
                           if (v_acc, id(pk)) in need and need[(v_acc, id(pk))] > tiny[(v_acc, id(pk))]
                           and pk["shown_yield"] - y >= 0.1 - 1e-9), (None, None))
            if top is None:
                continue  # для этого счёта дальше доходности выше — проверяем другие счета
            gain = top["shown_yield"] - y
            if not liquid_source(v):
                continue
            unit_net = unit(v) * (1 - _sell_fee(v))
            if unit_net <= 0:
                continue
            # продаём столько, сколько не хватает на эту бумагу (не всю крупную позицию)
            qty = min(int(v["qty"]), math.ceil(need[(v_acc, id(top))] / unit_net - 1e-9))
            room_left = issuer_available(top)
            if qty * unit_net > room_left + 1e-6:
                qty = min(qty, math.floor((room_left + 1e-6) / unit_net))
            if qty <= 0:
                v["why"] = f"Д: у №{n} не хватает места до потолка эмитента"
                continue
            proceeds = qty * unit_net
            amount = min(proceeds, need[(v_acc, id(top))])
            if amount > rotation_room(v, top, qty) + 1e-6:
                continue
            worth, _, _ = swap_verdict({**v, "proceeds": proceeds}, top, gain)
            issuer_spent[top["group"]] = issuer_spent.get(top["group"], 0.0) + proceeds
            need[(v_acc, id(top))] = max(0.0, need[(v_acc, id(top))] - proceeds)
            v.update(sign="Д", sell_qty=qty, proceeds=proceeds, gain_is_net=False,
                     pair={**top, "no": n, "account_id": v_acc, "account_type": v_type},
                     gain=gain, is_ofz=ofz, worth_it=worth, prev_why=v["why"])
            spend_rotation(v, top, amount)
            sources.append(v)

    in_list = {id(v) for v in swaps} | {id(v) for v in sources}
    for v in rows:
        if id(v) in in_list:
            v["why"] = f"{v['sign']}: {SIGN_TITLE[v['sign']]}" + (f" ({v['prev_why']})" if v.get("prev_why") else "")
        elif not v["why"]:
            if v["bans"] and [s for s in v["signs"] if s != "Г?"]:
                v["why"] = "признак " + ", ".join(s for s in v["signs"] if s != "Г?") + ", но запрет: " + "; ".join(v["bans"])
            elif v["bans"]:
                v["why"] = "запрет: " + "; ".join(v["bans"])
            elif v["not_comparable"] and not v["signs"]:
                v["why"] = f"признаков нет (Б–Г не применимы: {v['not_comparable']})"
            else:
                v["why"] = "признаков нет" + (" (Г: " + v["pair_why"] + ")" if v.get("pair_why") else "")
    for v in rows:
        if v["not_comparable"] in ("нет данных доски", "нет карточки бумаги", "рейтинг не собран") or (
            v["not_comparable"] is None and (v["sell_yield"] is None or any(
                reason.startswith(("нет заявки", "НКД неизвестен", "торги по бумаге не подтверждены"))
                for reason in v["bans"]
            ))
        ):
            rotation_missing.add(v["isin"])
    return {"rows": rows, "swaps": swaps, "sources": sources,
            "rotation": {"buys": len({p["isin"] for p in (income_picks if income_picks is not None else
                                                       [*picks, *(rotation_picks or [])])}),
                         "missing_positions": len(rotation_missing)}}


# ---------------------------------------------------------------------------------------------------
# Текст «Облигации недели»
# ---------------------------------------------------------------------------------------------------

def pick_line(n: int, p: dict[str, Any]) -> str:
    till = (f"до оферты {bp._ddmm(p['horizon_date'], year=True)}" if p.get("has_put")
            else f"до {bp._ddmm(p['horizon_date'], year=True)}")
    tail = "госбумага" if p["kind"] == "ofz" or p.get("sovereign") else f"рейтинг {_rating_text(p.get('rating'))}"
    verb = "докупить " if p.get("held_same") else ""
    if p["kind"] == "fx":
        cur = {"CNY": "юанях", "USD": "долларах", "EUR": "евро"}.get(p.get("fx_unit"), "валюте")
        return (f"{n}. «{p.get('name')}» — {verb}{p['quantity']} шт. не дороже {_price(p['price_limit'])}%. "
                f"Около {bp._pct(p.get('net_yield', p['shown_yield']))}% в {cur} до налога {till}, {tail}. "
                f"Страховка от падения рубля; курсовая прибыль облагается {fees.broker_tax_pct_label()}.")
    hint = f" {fees.OFZ_HINT}" if p["kind"] == "ofz" else ""
    return (f"{n}. «{p.get('name')}» — {verb}{p['quantity']} шт. не дороже {_price(p['price_limit'])}%. "
            f"Около {bp._pct(p.get('net_yield', p['shown_yield']))}% {fees.tax_phrase(p.get('account_type') or 'broker')} {till}, {tail}.{hint}")


def loss_pct(v: dict[str, Any]) -> float | None:
    """На сколько процентов цена продажи ниже номинала (None — не ниже чем на 1 п.п.). Цену вашей покупки не знаем,
    поэтому «около N%» — от номинала, а не от покупки."""
    lim = v.get("sell_limit")
    return round(100 - lim, 1) if lim is not None and lim < 99.0 else None


def user_reason(v: dict[str, Any]) -> str:
    """Для метки на сайте и строки: решение пользователя, цена и честная строка про убыток."""
    lead = "по вашему решению 15.11" if v["sign"] == "Е" else ("правило риска" if v["sign"] == "И" else "риск дефолта")
    text = f"{lead}: {v['fixed'][1]}. Продать не дешевле {_price(v['sell_limit'])}%"
    loss = loss_pct(v)
    if loss:
        text += f"; цена ниже номинала на {bp._pct(loss)}%"
    return text


def _replacement_text(pk: dict[str, Any]) -> str:
    if pk.get("no") is not None:
        return f"№{pk['no']}"
    if not pk.get("quantity"):
        return f"«{pk['name']}» на сумму продажи (не дороже {_price(pk['price_limit'])}%)"
    return f"«{pk['name']}», {pk['quantity']} шт. не дороже {_price(pk['price_limit'])}%"


def _sell_net_pp(v: dict[str, Any]) -> float | None:
    """Доходность продаваемой ноги после налога — та же шкала, что net_yield у покупки."""
    if v.get("net_yield") is not None:
        return float(v["net_yield"])
    if v.get("sell_yield") is None:
        return None
    return fees.after_tax_pp(v["sell_yield"], account_type=v.get("account_type") or "broker")


def _gain_net_pp(v: dict[str, Any]) -> float | None:
    """Прибавка замены после налога (уже net, если обе ноги через net_yield)."""
    gain = v.get("gain")
    if gain is None:
        return None
    if v.get("gain_is_net") is False:
        return fees.after_tax_pp(gain, account_type=v.get("account_type") or "broker")
    pk = v.get("pair") or {}
    if v.get("gain_is_net") is True or (v.get("net_yield") is not None and pk.get("net_yield") is not None):
        return float(gain)
    return fees.after_tax_pp(gain, account_type=v.get("account_type") or "broker")


def swap_line(v: dict[str, Any]) -> str:
    if v["sign"] in FIXED:
        pk = v.get("pair")
        return (f"• «{v['name']}» ({v['sell_qty']} шт., ≈{bp._money(round(v['proceeds'], -2))} ₽): {user_reason(v)}"
                + (f"; на эти деньги купить {_replacement_text(pk)}" if pk else "") + ".")
    sy = bp._pct(_sell_net_pp(v)) if _sell_net_pp(v) is not None else None
    if v["sign"] == "А":
        cap = v.get("base_cap")
        cap_s = f"{(bp.ISSUER_LIMIT_SHARE if cap is None else cap) * 100:g}".replace(".", ",")
        share = bp._pct(v["group_share"] * 100)
        cap_reason = (f"эмитента {share}% портфеля, допустимый предел по рейтингу 0% — закрыть позицию"
                      if cap == 0 else
                      f"эмитента {share}% портфеля (выше двух пределов по {cap_s}%) — сократить до предела {cap_s}%")
        head = f"• «{v['name']}»: {cap_reason}: продать {v['sell_qty']} шт. не дешевле {_price(v['sell_limit'])}%"
    else:
        size = f"({v['sell_qty']} шт., ≈{bp._money(round(v['proceeds'], -2))} ₽)"
        if v["sign"] == "Б":
            why = f"даёт около {sy}%, почти как ОФЗ"
        elif v["sign"] == "В":
            why = (f"рейтинг {_rating_text(v['rating'])}" if v.get("rating") else "рейтинга нет") + \
                  f", а даёт около {sy}% — не больше надёжных"
        else:
            why = f"даёт около {sy}%"
        head = f"• «{v['name']}» {size}: {why}. Продать не дешевле {_price(v['sell_limit'])}%"
    pk = v.get("pair")
    if pk:
        gain_net = _gain_net_pp(v)
        if v["sign"] == "Г" and pk.get("net_benefit_rub") is not None:
            head += f" и купить {_replacement_text(pk)} — расчётная прибавка ≈{pk['net_benefit_rub']:.0f} ₽ после издержек"
        elif gain_net is not None and gain_net < 0 and v["sign"] in ("Б", "В"):
            head += (f" и купить {_replacement_text(pk)} — доходность на ≈{bp._pct(round(-gain_net, 1))} п.п. ниже, "
                     f"зато рейтинг выше")
        elif gain_net is not None and gain_net >= 0.1:
            head += f" и купить {_replacement_text(pk)} — плюс около {bp._pct(math.floor(gain_net * 10 + 1e-9) / 10)}% годовых {fees.tax_phrase(v.get('account_type') or 'broker')}"
        else:
            head += f" и на эти деньги купить {_replacement_text(pk)}"
    return head + "."


def reliability(v: dict[str, Any], pk: dict[str, Any]) -> str:
    """Честная цена обмена (9.2а): что будет с надёжностью."""
    if pk.get("kind") == "ofz":
        return "надёжность та же" if v.get("is_ofz") else "надёжность выше"
    to = _rating_text(pk.get("rating"))
    if not to:
        return "но надёжность может быть ниже: у покупаемой рейтинг неизвестен"
    if v.get("is_ofz"):
        return f"но надёжность ниже: государство → компания с рейтингом {to}"
    if not v.get("rating"):
        return "надёжность не ниже: у продаваемой рейтинга нет"
    if _not_worse(pk, v["rating"]):
        return "надёжность та же"
    return f"но надёжность ниже: {_rating_text(v['rating'])} → {to}"


def source_line(n: int, v: dict[str, Any]) -> str:
    head = "Если нужны деньги на покупку: меньше всего теряете, продав" if n == 0 else "Следом —"
    gain_net = _gain_net_pp(v)
    gain = math.floor((gain_net or 0.0) * 10 + 1e-9) / 10
    rel = reliability(v, v["pair"])
    sell_pp = _sell_net_pp(v)
    line = (f"{head} «{v['name']}» ({v['sell_qty']} шт., ≈{bp._money(round(v['proceeds'], -2))} ₽, "
            f"даёт около {bp._pct(sell_pp)}%, не дешевле {_price(v['sell_limit'])}%). "
            f"Замена на №{v['pair']['no']} — плюс около {bp._pct(gain)}% годовых {fees.tax_phrase(v.get('account_type') or 'broker')}, {rel}.")
    if v.get("worth_it") is False:
        line += " Внимание: продавать ради замены невыгодно из-за комиссии — только если всё равно нужны деньги."
    return line


TG_PICKS = 2                   # в Telegram — не больше двух покупок и двух продаж, остальное на сайте
TG_SWAPS = 2


def _papers(n: int) -> str:
    """«1 бумага», «3 бумаги», «12 бумаг», «21 бумага»."""
    if n % 100 in range(11, 15):
        word = "бумаг"
    elif n % 10 == 1:
        word = "бумага"
    elif n % 10 in (2, 3, 4):
        word = "бумаги"
    else:
        word = "бумаг"
    return f"{n} {word}"


def has_income_swaps(swaps: list[dict[str, Any]]) -> bool:
    return any(v["sign"] == "Г" and (v.get("pair") or {}).get("net_benefit_rub") is not None for v in swaps)


def _telegram_swaps(swaps):
    rows = [v for v in swaps if v["sign"] not in FIXED]
    # Оставляем первую срочную пару и одно место для самой выгодной замены.
    if has_income_swaps(rows) and not has_income_swaps(rows[:TG_SWAPS]):
        best = max((v for v in rows if v["sign"] == "Г" and v.get("pair")),
                   key=lambda v: v["pair"].get("net_benefit_rub") or 0)
        rows.remove(best)
        rows.insert(TG_SWAPS - 1, best)
    return rows


def weekly_text(picks: list[dict[str, Any]], swaps: list[dict[str, Any]],
                sources: list[dict[str, Any]] | None = None) -> str:
    lines = ["💼 Облигации"]
    mine = [v for v in swaps if v["sign"] in FIXED]
    swaps = _telegram_swaps(swaps)
    sources = sources or []
    if has_income_swaps(swaps):
        # Условные покупки для Г уже указаны внутри пары. На этом шаге обсуждаем замены.
        picks, sources = [], []
        swaps = [{**v, "pair": {**v["pair"], "no": None}} if v.get("pair") else v for v in swaps]
    # строки продаж ссылаются на «купить №N»: показываем покупки хотя бы до наибольшего такого номера
    nos = [v["pair"]["no"] for v in swaps[:TG_SWAPS] + sources[:TG_SOURCES] if (v.get("pair") or {}).get("no") is not None]
    shown = min(max([TG_PICKS, *nos]), len(picks))
    if picks:
        lines.append("Купить:")
        lines += [pick_line(n, p) for n, p in enumerate(picks[:shown], 1)]
    elif not any(_conditional_ticket(v) for v in swaps + mine):
        lines.append("Подходящих облигаций для покупки сейчас нет.")
    if swaps or mine:
        lines.append("Что продать:")
        if mine:   # решение пользователя — одной строкой, список на сайте
            auto = any(v["sign"] != "Е" for v in mine)
            lines.append(f"• Ждут продажи {_papers(len(mine))} — " + ("по вашему решению 15.11 и по риску дефолта" if auto
                                                                 else "по вашему решению 15.11") + "; список на сайте, в «Составе портфеля».")
        lines += [swap_line(v) for v in swaps[:TG_SWAPS]]
    lines += [source_line(n, v) for n, v in enumerate(sources[:TG_SOURCES])]
    hidden = max(len(picks) - shown, 0) + max(len(swaps) - TG_SWAPS, 0) + max(len(sources) - TG_SOURCES, 0)
    if hidden:
        lines.append(f"Ещё {hidden} — на сайте.")
    return "\n".join(lines)



def _conditional_ticket(sale: dict[str, Any]) -> list[Any]:
    pair = sale.get("pair")
    if pair and pair.get("no") is None:
        return [pair["secid"], pair["quantity"], pair["price_limit"]]
    return []

def signature(picks: list[dict[str, Any]], swaps: list[dict[str, Any]]) -> dict[str, Any]:
    """Что считается «тем же, что неделю назад»: те же бумаги подбора и те же бумаги «на вылет» (и «откуда взять
    деньги», признак Д) с тем же признаком (и worth_it для Д)."""
    return {
        "picks": sorted(p.get("secid") or "" for p in picks),
        "swaps": sorted(
            [v["isin"], v["sign"], v.get("worth_it")] if v["sign"] == "Д"
            else [v["isin"], v["sign"], *_conditional_ticket(v)]
            for v in swaps
        ),
    }


def mark_sent_today(today: date) -> None:
    """Подбор облигаций уже ушёл в сводку сегодня — «Облигации недели» в тот же день не шлём (один блок)."""
    last = db.get_state(STATE_SENT) or {}
    db.set_state(STATE_SENT, {**last, "by_picker": today.isoformat()})


def should_send(today: date, sig: dict[str, Any], last: dict[str, Any] | None) -> bool:
    if (last or {}).get("by_picker") == today.isoformat():
        return False
    if not sig["picks"] and not sig["swaps"]:
        return False  # ни купить, ни продать нечего — сообщение без действия не шлём (на сайте видно)
    last_day = bp._d((last or {}).get("date"))
    if not last_day or last.get("sig") != sig:
        return True
    return (today - last_day).days >= WEEK_RESEND_DAYS


def is_week_day(day: date) -> bool:
    """День отправки: с 17.11 — день покупок (11-е и 26-е, выходной → следующий торговый), а не понедельник.
    Имя прежнее: на него опираются тесты и ключ result['week_day']."""
    return bp.is_buy_day(day)


def fixed_swaps(swaps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [v for v in swaps if v["sign"] in FIXED]


def new_sells_text(new: list[dict[str, Any]]) -> str:
    """Короткое сообщение про НОВЫЕ бумаги «на вылет» (Е/Ж/З): по строке на бумагу, полный список — на сайте."""
    lines = ["💼 Облигации: новые на продажу"]
    lines += [f"• {v['name']} — {user_reason(v)}" for v in new]
    lines.append("Весь список — на сайте, в «Составе портфеля».")
    return "\n".join(lines)


# ---------------------------------------------------------------------------------------------------
# Данные из базы и запуск
# ---------------------------------------------------------------------------------------------------

def rating_states(now: datetime | None = None) -> dict[str, tuple[bool, str | None]]:
    """ISIN → (есть свежая строка рейтинга ≤30 дней, рейтинг) — та же логика, что у метки «ниже A−» на сайте."""
    import target_portfolio
    now = now or datetime.now(timezone.utc)
    return {k.upper(): target_portfolio._rating_state(v, now) for k, v in db.get_ratings().items()}


def gather_facts(today: date) -> dict[str, Any]:
    cards = {}
    for row in db.get_bond_cards().values():
        if row.get("isin"):
            cards[row["isin"].upper()] = row["card"]
    since = (today - timedelta(days=RECENT_PICK_DAYS)).isoformat()
    recent_by_account = {(p.get("account_id") or (p.get("details") or {}).get("account_id"),
                          (p.get("isin") or "").upper()) for p in db.get_bond_picks()
              if p["kind"] in ("pick", "week") and p["status"] == "bought" and bp._msk_day(p.get("bought_at")) >= since}
    port_isins = {(p.get("isin") or "").upper() for p in db.get_portfolio()}
    return {
        "held": {i.upper() for i in db.get_held_bonds()},
        "defaulted": {i for i in port_isins if i and db.is_defaulted_bond(i)},
        # Любая открытая тревога по бумаге (по цене, рейтингу, неплатежу) — продавать на тревоге не предлагаем
        "alerts": {(c.get("isin") or c.get("ticker_or_isin") or "").upper()
                   for c in db.get_visible_cards() if c.get("source_type") == "portfolio_alert"},
        "recent": {i for _, i in recent_by_account},
        "recent_by_account": recent_by_account,
        "keeps": db.get_swap_keeps(today.isoformat()),
        "keeps_by_account": db.get_swap_keeps_by_account(today.isoformat()),
        "cards": cards,
        "ratings": {k.upper(): (v.get("rating") or None) for k, v in db.get_ratings().items()},
        # Для знаков «Ж» и «З»: свежий дневной расчёт риска, рейтинг не старше 30 дней, понижения за 12 месяцев
        "auto": default_risk.auto_flags(),
        "rating_state": rating_states(),
        # Для знака «И»: долги эмитентов из свежего (≤3 дней) дневного расчёта; нет расчёта — None, знака нет
        "debts": (lambda st: (st.get("debt") or {}) if st.get("date") else None)(default_risk.load_state()),
        "downgrades": db.get_rating_downgrades((datetime.now(timezone.utc) - timedelta(days=RATING_DOWNGRADE_DAYS)).isoformat()),
        "ldv_protected": _safe_ldv_protected(today, cards),
    }


def _safe_ldv_protected(today: date, cards: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Позиции БС, защищённые близостью 3-летней ЛДВ (≤6 мес.) для блокировки добровольных замен Г."""
    try:
        import ldv
        return ldv.protected_isins(db.get_portfolio(account_type="broker"), today=today, cards=cards)
    except Exception:  # noqa: BLE001
        return {}


def default_liquidity(today: date) -> Callable[[str, str], float | None]:
    from moex_client import get_bond_liquidity, get_trading_days
    days: list[str] = []

    def fn(secid: str, board: str) -> float | None:
        if not days:
            days.extend(get_trading_days(bp.LIQ_DAYS, today))
        if len(days) < bp.LIQ_DAYS:
            return None
        return get_bond_liquidity(secid, board, days).get("avg_value_rub")
    return fn


def run(*, dry: bool = False, now: datetime | None = None, value_fn: Callable[[dict[str, Any]], float] | None = None,
        scout_fn: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None, scout: bool = True,
        liquidity_fn: Callable[[str, str], float | None] | None = None, ignore_trading_hours: bool = False,
        queue_week: bool = True, log: Callable[[str], None] = print,
        defer_publish: bool = False) -> dict[str, Any]:
    """Каждый торговый день в 15:40 МСК: обновляет карточки сайта «Лучшие облигации сейчас» и «Первые на вылет»;
    в день покупок (11-е/26-е) при деньгах меньше порога ставит «Облигации недели» в сводку 16:00.
    dry=True — не пишет выдачу и ничего не отправляет (общие кэши — карточки бумаг, разведка — пишутся).
    queue_week=False — пересчёт после загрузки отчёта: «Облигации недели» в очередь не ставит (их шлёт только прогон
    15:40); список отправленных «на вылет» также обновляет только плановый прогон."""
    if not dry and not enabled():
        return {"status": "off"}
    today = bp.today_msk(now)
    if not bp.is_trading_day(today) and not ignore_trading_hours:
        return {"status": "not_trading_day"}
    generation, portfolio, account = bp.report_snapshot()
    if value_fn is None:
        from moex_client import position_value as value_fn  # noqa: N813
    # «Свободно» и «Облигации недели» — про основной брокерский счёт. При двух счетах нельзя смешивать купоны
    # и покупки ИИС-3 с деньгами БС: сигнал «пришли деньги» сработал бы на чужих деньгах.
    if db.has_iis3():
        broker_id = db.get_primary_broker_account_id()
        broker_acc = db.get_account(broker_id) or {}
        account = {**account, **{k: v for k, v in broker_acc.items() if v is not None}}
        inputs = bp.money_inputs(today, portfolio, account, account_id=broker_id, account_type="broker")
    else:
        inputs = bp.money_inputs(today, portfolio, account,
                                 account_id=account.get("account_id"),
                                 account_type=(account.get("account_type") or "broker"))
    money = bp.free_money(account, inputs["flows"], today, purchases_rub=inputs["purchases_rub"],
                          shorts_value_rub=inputs["shorts_value_rub"], excluded_isins=inputs["excluded"],
                          account_type=(account.get("account_type") or "broker"))
    decision = bp.decide(today, money, inputs["flows"], None, inputs["excluded"])
    low = bool(decision.get("low"))
    result: dict[str, Any] = {"today": today.isoformat(), "money": money, "decision": decision, "low_money": low,
                              "generation": generation}

    prep = bp.prepare(today, portfolio, account, value_fn, dry=dry, ignore_trading_hours=ignore_trading_hours,
                      site_note=bp.enabled(), apply_mutes=not db.has_iis3(), log=log)  # заметку карточки «пришли деньги» пишет только сам подбор
    result["universe"] = prep.get("universe")
    if defer_publish:
        prep = {**prep, "picker_inputs": (portfolio, account, inputs, money), "generation": generation}
        result["prepared"] = prep
    if prep["status"] != "ok":
        return {**result, **{k: v for k, v in prep.items() if k in ("status", "unknown")}}
    board_rows = prep["board_rows"]
    two_sided_market = bp.has_live_corporate_market(board_rows)
    ctx, sel = prep["ctx"], prep["sel"]
    facts = gather_facts(today)
    # 13.11: суммы — до потолка на эмитента по рейтингу (bp.issuer_cap), а не по 10 тыс. ₽; купленное
    # возвращается строкой «Докупить», только пока до потолка есть место (правило 15 подбора)
    fin: dict[str, Any] = {"picks": [], "scouted": []}
    protection: list[dict[str, Any]] = []
    assembly_error = None
    issuer_data = ctx.get("issuer_data") or (db.get_emitter_ids(), db.get_issuer_groups())

    base_sel = sel
    rotation_by_pool: dict[str, list[dict[str, Any]]] = {}
    income_by_pool: dict[str, list[dict[str, Any]]] = {}
    rotation_ctx = dict(ctx) if "low_state" in ctx else None
    board_by_secid = {r.get("SECID"): r for r in board_rows}
    scout_impl = (scout_fn or functools.partial(bp.default_scout, log=log)) if scout else None
    scout_results: dict[str, dict[str, Any] | None] = {}
    rotation_unchecked: set[str] = set()
    has_broker_account = any((h.get("account_type") or "broker") == "broker" for h in ctx["port"]) or bool(
        db.get_accounts(account_type="broker")
    )

    def scout_once(c: dict[str, Any]) -> dict[str, Any] | None:
        key = c["group"]
        if key not in scout_results:
            scout_results[key] = scout_impl(c) if scout_impl and len(scout_results) < bp.SCOUT_MAX else None
        return scout_results[key]

    def pick_for_sales(sales: list[dict[str, Any]], account_type: str = "broker",
                       *, with_rotation: bool = True, account_id: str | None = None) -> list[dict[str, Any]]:
        nonlocal sel, fin, assembly_error
        protection.extend({key: v.get(key) for key in ("isin", "secid", "name", "emitter_id", "group", "inn", "sovereign")}
                          for v in sales)
        pool_key = account_id or account_type
        rot_list = rotation_by_pool.setdefault(pool_key, [])
        inc_list = income_by_pool.setdefault(pool_key, [])
        if not two_sided_market:
            return []
        blocked = bp.purchase_blocker(today, sales + (base_sel.get("new_drops") or []), tainted=ctx.get("tainted"), issuer_data=issuer_data)
        sel_acc = bp.restrict_selection(
            bp._filter_sel_for_account(base_sel, today, account_id, account_type, girbo_cache=ctx.setdefault("_girbo_cache", {})),
            blocked,
        )
        # Asset Location: пока есть БС, на ИИС-3 не предлагаем фиксированные ОФЗ (даже < 3 лет) в заменах и ротации.
        block_fixed_ofz_on_iis = account_type == "iis3" and has_broker_account
        if block_fixed_ofz_on_iis:
            sel_acc = {
                **sel_acc,
                "ofz": [
                    o for o in sel_acc.get("ofz") or []
                    if o.get("is_floater")
                ],
            }
        sel = sel_acc
        try:
            fin = bp.assemble(sel_acc, 0.0, ctx, scout_once if scout_impl else None,
                              log=log, per_bond_rub=float("inf"), with_fx=True,
                              account_type=account_type, allow_long_ofz=False, today=today)
            rotation_universe = prep.get("rotation_universe")
            widened = None
            fund = fin.get("fund_rate")
            if with_rotation and rotation_universe and (any(c.get("sector_room_rub") is not None or c.get("low_room_rub") is not None
                                          for c in sel_acc["ranked"]) or any(
                row["rule"] == "15" for row in sel_acc.get("rejected", [])
            )):
                widened_raw = bp.select(board_rows, rotation_universe, ctx, log=log, rotation=True)
                widened = bp.restrict_selection(
                    bp._filter_sel_for_account(widened_raw, today, account_id, account_type, girbo_cache=ctx.setdefault("_girbo_cache", {})),
                    blocked,
                )
                # ОФЗ и бумаги, уже прошедшие обычный подбор, доступны из основной выдачи.
                normal = {p["isin"] for p in fin["picks"]}
                alternatives = {**widened, "ofz": [],
                                "ranked": [p for p in widened["ranked"] if p["isin"] not in normal]}
                alternative_fin = bp.assemble(alternatives, 0.0, ctx, scout_once if scout_impl else None,
                                              log=log, per_bond_rub=float("inf"), with_fx=False,
                                              account_type=account_type, allow_long_ofz=False, today=today)
                rot_list.extend(alternative_fin["picks"])
                if fund is None:
                    fund = alternative_fin.get("fund_rate")
            if rotation_ctx is not None:
                rotation_ctx["rotation_fund_rate"] = lambda: fund
                if fund is not None:
                    candidates = [*fin["picks"], *rot_list, *sel_acc.get("ranked", []), *sel_acc.get("ofz", [])]
                    if widened:
                        candidates.extend(widened["ranked"])
                    seen: set[str] = set()
                    for c in candidates:
                        if c["isin"] in seen or c.get("kind") == "fx" or c.get("is_floater"):
                            continue
                        if c.get("kind") == "ofz" and (block_fixed_ofz_on_iis or (c.get("duration_days") or 0) >= 1095):
                            continue
                        seen.add(c["isin"])
                        result = scout_results.get(c["group"])
                        if result and result.get("red"):
                            continue
                        if c["kind"] != "ofz" and not ctx["in_portfolio"](c) and not result:
                            rotation_unchecked.add(c["group"])
                            continue
                        quote = board_by_secid.get(c["secid"], {})
                        depth = bp._f(quote.get("OFFERDEPTH")) or bp._f(quote.get("OFFERDEPTHT")) or 0
                        lot = int(bp._f(quote.get("LOTSIZE")) or 1)
                        sy_exact = c.get("shown_yield_exact") if c.get("shown_yield_exact") is not None else c.get("shown_yield")
                        net_y = c.get("net_yield")
                        if sy_exact is not None:
                            net_y = fees.net_yield(
                                sy_exact, (c.get("duration_days") or 365) / 365, fees.is_ofz(c),
                                price_pct=c.get("price_pct"), coupon_pct=c.get("coupon_pct"),
                                account_type=account_type,
                            )
                        inc_list.append({
                            **c,
                            **({"net_yield": net_y} if net_y is not None else {}),
                            "best_offer_qty": int(depth) * lot,
                            "buy_lot_size": lot,
                        })
        except Exception as exc:
            assembly_error = exc
            fin = {"picks": [], "scouted": []}
            inc_list.clear()
        return fin["picks"]

    liquidity = (liquidity_fn or default_liquidity(today)) if two_sided_market else lambda *_: None
    pair_conflict = bp.purchase_blocker(today, [], tainted={}, issuer_data=issuer_data)
    acc_groups: dict[str, list[dict[str, Any]]] = {}
    picks_by_acc: dict[str, list[dict[str, Any]]] = {}
    for p in ctx["port"]:
        acc_key = p.get("account_id") or db.DEFAULT_ACCOUNT_ID
        acc_groups.setdefault(acc_key, []).append(p)
    if len(acc_groups) <= 1:
        only_acc = next(iter(acc_groups), None)
        only_type = (acc_groups[only_acc][0].get("account_type") or "broker") if only_acc else "broker"
        only_pool = only_acc or only_type
        rot_single = rotation_by_pool.setdefault(only_pool, [])
        inc_single = income_by_pool.setdefault(only_pool, [])
        ev = evaluate(today, ctx["port"], board_rows, base_sel["steps"], [], ctx["portfolio_total"],
                      ctx["group_value"], facts, liquidity,
                      pick_for_sales=lambda sales: pick_for_sales(sales, only_type, account_id=only_acc),
                      pair_conflict=pair_conflict,
                      rotation_ctx=rotation_ctx, rotation_picks=rot_single,
                      income_picks=inc_single if rotation_ctx is not None else None,
                      account_id=only_acc, account_type=only_type)
    else:
        if rotation_ctx is not None:
            rotation_ctx["shared_category_used"] = {}
        shared_issuer_spent: dict[str, float] = {}
        shared_bought_qty: dict[str, int] = {}
        ev = {"rows": [], "swaps": [], "sources": [], "rotation": {"buys": 0, "missing_positions": 0}}
        first_broker_acc: str | None = None
        for acc_key, acc_holdings in acc_groups.items():
            acc_type = acc_holdings[0].get("account_type") or "broker"
            if acc_type == "broker" and first_broker_acc is None:
                first_broker_acc = acc_key
            acc_keeps = (
                {i for a, i in facts["keeps_by_account"] if a == acc_key}
                if "keeps_by_account" in facts
                else (facts.get("keeps") or set())
            )
            acc_facts = {**facts, "keeps": acc_keeps}
            if "recent_by_account" in facts:
                acc_facts["recent"] = {i for a, i in facts["recent_by_account"] if not a or a == acc_key}
            rot_list = rotation_by_pool.setdefault(acc_key, [])
            inc_list = income_by_pool.setdefault(acc_key, [])
            fin = {"picks": [], "scouted": []}
            # Подбор, пулы ротации и личные mute изолированы по account_id, а налог и правила ОФЗ — по account_type.
            sub = evaluate(
                today, acc_holdings, board_rows, base_sel["steps"],
                [],
                ctx["portfolio_total"], ctx["group_value"], acc_facts, liquidity,
                pick_for_sales=lambda sales, t=acc_type, a=acc_key: pick_for_sales(
                    sales, t, with_rotation=True, account_id=a),
                pair_conflict=pair_conflict,
                rotation_ctx=rotation_ctx, rotation_picks=rot_list,
                income_picks=inc_list if rotation_ctx is not None else None,
                account_id=acc_key, account_type=acc_type,
                all_holdings=ctx["port"],
                shared_issuer_spent=shared_issuer_spent,
                shared_bought_qty=shared_bought_qty,
            )
            picks_by_acc[acc_key] = list(fin["picks"])
            ev["rows"].extend(sub["rows"])
            ev["swaps"].extend(sub["swaps"])
            ev["sources"].extend(sub["sources"])
            ev["rotation"]["buys"] = max(ev["rotation"]["buys"], (sub.get("rotation") or {}).get("buys") or 0)
            # Не суммируем одну бумагу дважды по БС и ИИС — берём максимум по счетам
            ev["rotation"]["missing_positions"] = max(
                ev["rotation"]["missing_positions"],
                (sub.get("rotation") or {}).get("missing_positions") or 0,
            )
        if picks_by_acc:  # «Облигации недели» и подпись — строго по основному брокерскому счёту (без подстановки ИИС-3 при наличии БС)
            primary_broker_id = db.get_primary_broker_account_id() if has_broker_account else None
            if has_broker_account:
                fin["picks"] = list(
                    picks_by_acc.get(primary_broker_id)
                    or (picks_by_acc.get(first_broker_acc) if first_broker_acc else [])
                    or []
                )
            else:
                fin["picks"] = list(next((v for v in picks_by_acc.values() if v), []))
    if "rotation" in ev:
        ev["rotation"]["unchecked_issuers"] = len(rotation_unchecked)
    fresh_b: list[dict[str, Any]] = []
    skipped_b: set[str] = set()
    for sale in ev["swaps"]:
        if sale["sign"] != "Б" or not sale.get("pair"):
            continue
        conflict = bp.purchase_blocker(today, [sale], tainted={}, issuer_data=issuer_data)
        others = bp.purchase_blocker(today, fresh_b, tainted={}, issuer_data=issuer_data)
        # Сохраняем старшую пару, если две продажи закрывают замены друг друга.
        if others(sale["pair"]) or any(conflict(v["pair"]) for v in fresh_b):
            skipped_b.add(sale["isin"])
        else:
            fresh_b.append(sale)
    if fresh_b:
        protection.extend({key: v.get(key) for key in ("isin", "secid", "name", "emitter_id", "group", "inn", "sovereign")}
                          for v in fresh_b)
        blocked = bp.purchase_blocker(today, fresh_b, tainted={}, issuer_data=issuer_data)
        sel = bp.restrict_selection(sel, blocked)
        fin["picks"] = [p for p in fin["picks"] if not blocked(p)]
        numbers = {p["isin"]: n for n, p in enumerate(fin["picks"], 1)}
        for v in ev["swaps"] + ev.get("sources", []):
            pair = v.get("pair")
            if pair and blocked(pair):
                v["pair"] = None
                v["gain"] = None
            elif pair and pair.get("no") is not None:
                pair["no"] = numbers.get(pair.get("isin"), pair["no"])
        ev["swaps"] = [v for v in ev["swaps"] if v["isin"] not in skipped_b
                       and (v.get("pair") or v["sign"] in ("А",) + FIXED)]
        ev["sources"] = [v for v in ev.get("sources", []) if v.get("pair")]
    all_plan_picks = [
        {**pk, **({"account_id": aid} if not pk.get("account_id") else {})}
        for aid, plist in picks_by_acc.items() for pk in plist
    ] if picks_by_acc else list(fin["picks"])
    verify_swap_plan(ev, ctx.get("port") or [], all_plan_picks)
    block = ev["swaps"] + ev.get("sources", [])
    text = weekly_text(fin["picks"], ev["swaps"], ev.get("sources", []))
    sig = signature(fin["picks"], block)
    status = "ok"
    if not two_sided_market:
        status = "not_trading_now"
    elif assembly_error:
        status = "assembly_failed"
    elif not dry and not fin["picks"] and fin.get("fund_rate_unavailable"):
        status = "no_fund_rate"
    elif not dry and not fin["picks"] and any("не ответила" in s["scout"] or "лимит" in s["scout"] for s in fin["scouted"]):
        status = "scout_failed"
        log("[bond_swap] разведка не ответила — карточки не обновляем")
    result.update(status=status, select=sel, final=fin, evaluation=ev, text=text, signature=sig,
                  week_day=is_week_day(today), portfolio_total=ctx["portfolio_total"])
    if dry:
        if assembly_error:
            raise assembly_error
        return result
    if bp.portfolio_changed(result):
        result["status"] = "portfolio_changed"
        if defer_publish:
            result["prepared"] = {**prep, "status": "portfolio_changed"}
        return result
    stamped = {v.get("isin") or v.get("secid"): {**v, "observed_on": today.isoformat()} for v in protection}
    if status != "ok":
        previous = {v.get("isin") or v.get("secid"): v for v in _active_protection(today)}
        stamped = {**previous, **stamped}
        if previous:
            blocked = bp.purchase_blocker(today, list(previous.values()), tainted={}, issuer_data=issuer_data)
            sel = bp.restrict_selection(sel, blocked)
            result["select"] = sel
    db.set_state(STATE_PROTECTION, {"date": today.isoformat(), "sales": list(stamped.values())})
    try:
        import pit_store
        board_rows = prep.get("board_rows") or []
        if board_rows:
            tracked = {str(p.get("secid") or p.get("isin") or "").upper() for p in portfolio if p.get("sec_type") in ("bond", "eurobond")}
            tracked.update(str(v.get("secid") or "").upper() for v in ev["swaps"] if v.get("secid"))
            tracked.update(str((v.get("pair") or {}).get("secid") or "").upper() for v in ev["swaps"])
            quote_rows = [r for r in board_rows if str(r.get("SECID") or "").upper() in tracked]
            if quote_rows:
                pit_store.snapshot_quotes(quote_rows, context="swap", as_of=today.isoformat())
    except Exception as exc:  # noqa: BLE001
        log(f"[pit_store] swap quote snapshot skipped: {exc}")
    if defer_publish:
        result["prepared"] = {**prep, "sel": sel, "status": "ok" if two_sided_market else "not_trading_now"}
        if assembly_error:
            result["assembly_error"] = assembly_error
        return result
    publish(result, queue_week=queue_week)
    if assembly_error:
        raise assembly_error
    return result


def publish(result: dict[str, Any], *, queue_week: bool = True) -> None:
    """Публикует готовую выдачу. Срочные продажи отправляются и при сбое недельного подбора."""
    ev = result.get("evaluation")
    if ev is None or bp.portfolio_changed(result):
        return
    today = date.fromisoformat(result["today"])
    block = ev["swaps"] + ev.get("sources", [])
    text, sig = result["text"], result["signature"]
    view_error = None
    if result["status"] == "ok":
        fin = result["final"]
        empty_reason = None if fin["picks"] else _empty_picks_reason(result["select"], fin)
        try:
            save_view(today, fin["picks"], block, text, result["money"], empty_reason=empty_reason,
                      rotation=ev.get("rotation"))
        except Exception as exc:
            view_error = exc
    if queue_week:
        _send_week_and_sells(result, today, block, text, sig, weekly_ready=view_error is None)
    if view_error:
        raise view_error


def _send_week_and_sells(result: dict[str, Any], today: date, block: list[dict[str, Any]], text: str,
                         sig: dict[str, Any], *, weekly_ready: bool) -> None:
    ev = result["evaluation"]
    week_error = None
    sent_now = False
    visible = _telegram_swaps(ev["swaps"])[:TG_SWAPS]
    pairs = sorted([[v.get("account_id") or "", v["isin"], v["pair"].get("secid") or v["pair"].get("isin")]
                    for v in visible if has_income_swaps([v])])
    last = db.get_state(STATE_SENT) or {}
    new_pair = any(pair not in last.get("income_pairs", []) for pair in pairs)
    due = (new_pair and bp.is_trading_day(today)) or (
        result["week_day"] and should_send(today, sig, last))
    if (weekly_ready and result["status"] == "ok" and due
            and has_income_swaps(ev["swaps"])
            and bp._msk_day(db.get_state(bp.STATE_TG_SENT)) != today.isoformat()
            and last.get("date") != today.isoformat() and last.get("by_picker") != today.isoformat()):
        from tg_notifier import send_telegram_text
        try:
            entries = [dict(r["pair"], account_id=r["pair"].get("account_id") or r.get("account_id"))
                       for r in visible if r.get("pair")]
            sent_now = signal_guard.allow(entries) and send_telegram_text(text)
            if sent_now:
                db.set_state(STATE_SENT, {"date": today.isoformat(), "sig": sig, "income_pairs": pairs})
                result["sent"] = True
        except Exception as exc:
            week_error = exc
    # «На вылет» по Е/Ж/З не ждёт дня покупок: в первый же прогон, когда в списке НОВАЯ бумага — короткое сообщение
    # сразу в Telegram только про новые. Полное сообщение дня покупок (выше) уже называет все — тогда просто запоминаем.
    current = {v["isin"].upper(): v for v in fixed_swaps(block)}
    stored = set((db.get_state(STATE_SELLS_SENT) or {}).get("isins") or [])
    unverifiable = {
        v["isin"] for v in ev["rows"]
        if (v.get("row") or {}).get("TRADINGSTATUS") != "T" or (v.get("bid") or 0) <= SELL_PAD_PP
        or bp._f((v.get("row") or {}).get("ACCRUEDINT")) is None
    }
    # Удаляем отметку только когда положение бумаги в списке можно проверить.
    delivered = set(current) | (stored & unverifiable)
    new = [v for i, v in current.items() if i not in stored]
    sells_delivered = False
    if new and not sent_now:
        from tg_notifier import send_telegram_text
        if send_telegram_text(new_sells_text(new)):
            result["sells_sent"] = True
            sells_delivered = True
    if (new and sells_delivered) or (not new and stored != delivered) or sent_now:
        db.set_state(STATE_SELLS_SENT, {"date": today.isoformat(), "isins": sorted(delivered)})
    if week_error:
        raise week_error


def _empty_picks_reason(sel: dict[str, Any], fin: dict[str, Any]) -> str:
    """Одна понятная строка, почему на рынке сейчас нет ни одной подходящей бумаги для покупки."""
    if fin.get("fund_rate_unavailable"):
        return bp.FUND_RATE_UNAVAILABLE
    if any("красный флаг" in str(s.get("scout") or "") for s in (fin.get("scouted") or [])):
        return "Подходящих облигаций сейчас нет: кандидаты не прошли проверку разведки по рискам эмитента."
    if not (sel.get("ranked") or []) and not (sel.get("ofz") or []):
        return "Подходящих облигаций по правилам сейчас нет: ни одна бумага не прошла отбор по рейтингу, ликвидности, сроку или потолку эмитента."
    return "Подходящих облигаций сейчас нет: доходность доступных бумаг после налога и комиссии не превышает фонд денежного рынка или не хватает места до потолка эмитента."


def _strip_pair_line(line: str) -> str:
    for sfx in ("; на эти деньги купить ", " и купить ", " и на эти деньги купить "):
        line = line.split(sfx, 1)[0]
    return f"{line}." if line and not line.endswith(".") else line


def verify_swap_plan(ev: dict[str, Any], holdings: list[dict[str, Any]], picks: list[dict[str, Any]]) -> None:
    """Финальная сверка итоговых пар после сборки: остатки, дубли, счета, лоты и покрытие выручкой."""
    held_map: dict[tuple[str, str], float] = {}
    for p in holdings:
        if p.get("sec_type") in ("bond", "eurobond") and p.get("isin"):
            q = None if isinstance(p.get("quantity"), bool) else bp._f(p.get("quantity"))
            if q is None or q <= 0:
                continue
            k = (str(p.get("account_id") or db.DEFAULT_ACCOUNT_ID), str(p["isin"]).upper())
            held_map[k] = held_map.get(k, 0.0) + q
    rem_qty = dict(held_map)
    used_offer: dict[str, int] = {}
    covered_by_pick: dict[tuple[str, str], float] = {}
    pick_cost_map: dict[tuple[str, str], float] = {}
    pick_cost_by_isin: dict[str, float] = {}
    for pk in picks:
        p_isin = str(pk.get("isin") or "").upper()
        if not p_isin:
            continue
        cost_v = float(bp._f(pk.get("cost_rub")) or WEEK_PER_BOND_RUB)
        pick_cost_by_isin[p_isin] = cost_v
        if pk.get("account_id"):
            pick_cost_map[(str(pk["account_id"]), p_isin)] = cost_v

    def _clean(items: list[dict[str, Any]], *, is_source: bool) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for v in items:
            acc = str(v.get("account_id") or db.DEFAULT_ACCOUNT_ID)
            isin = str(v.get("isin") or "").upper()
            raw_qty = v.get("sell_qty")
            qty = None if isinstance(raw_qty, bool) else bp._f(raw_qty)
            raw_proc = v.get("proceeds")
            proceeds = None if isinstance(raw_proc, bool) else bp._f(raw_proc)
            raw_v_qty = v.get("qty")
            v_qty_f = 0.0 if isinstance(raw_v_qty, bool) else (bp._f(raw_v_qty) or 0.0)
            avail = rem_qty.get((acc, isin), 0.0 if held_map else max(0.0, v_qty_f))
            if not isin or not qty or qty <= 0 or qty != int(qty) or not proceeds or proceeds <= 0 or qty > avail + 1e-9:
                continue
            pk = v.get("pair")
            if pk:
                p_acc = pk.get("account_id")
                raw_p_cost, raw_p_qty = pk.get("cost_rub"), pk.get("quantity")
                raw_lot = pk.get("buy_lot_size") if pk.get("buy_lot_size") is not None else pk.get("lot_size")
                p_cost = None if isinstance(raw_p_cost, bool) else bp._f(raw_p_cost)
                p_qty = None if isinstance(raw_p_qty, bool) else bp._f(raw_p_qty)
                lot_f = 1.0 if raw_lot is None else (None if isinstance(raw_lot, bool) else bp._f(raw_lot))
                bad = bool(p_acc and str(p_acc) != acc) or (raw_p_cost is not None and p_cost is None)
                if not bad and pk.get("no") is None:
                    raw_cap = pk.get("best_offer_qty")
                    cap = None if isinstance(raw_cap, bool) else bp._f(raw_cap)
                    p_isin = str(pk.get("isin") or "").upper()
                    bad = (
                        not p_qty or p_qty <= 0 or p_qty != int(p_qty)
                        or lot_f is None or lot_f < 1 or lot_f != int(lot_f) or int(p_qty) % int(lot_f) != 0
                        or (p_cost is not None and (p_cost <= 0 or p_cost > proceeds + 1e-6))
                        or (raw_cap is not None and cap is None)
                        or (cap is not None and used_offer.get(p_isin, 0) + int(p_qty) > int(cap))
                    )
                elif not bad and pk.get("no") is not None and p_cost is not None and p_cost > proceeds + 1e-6:
                    # Ссылочная пара «до потолка» больше выручки: сохраняем ссылку №N, но не полное кол-во штук
                    v["pair"] = {**pk, "quantity": None}
                    pk = v["pair"]
                if bad:
                    if v.get("sign") in ("А",) + FIXED:
                        v["pair"], v["gain"] = None, None
                    else:
                        continue
            if is_source:
                pk_s = v.get("pair") or {}
                p_isin = str(pk_s.get("isin") or "").upper()
                if not p_isin:
                    continue
                target_cost = pick_cost_map.get(
                    (acc, p_isin),
                    pick_cost_by_isin.get(p_isin, float(bp._f(pk_s.get("cost_rub")) or WEEK_PER_BOND_RUB)),
                )
                need_left = target_cost - covered_by_pick.get((acc, p_isin), 0.0)
                if need_left <= max(1e-6, 0.02 * target_cost):
                    continue
                covered_by_pick[(acc, p_isin)] = covered_by_pick.get((acc, p_isin), 0.0) + proceeds
            elif v.get("pair") and v["pair"].get("isin"):
                p_isin = str(v["pair"]["isin"]).upper()
                covered_by_pick[(acc, p_isin)] = covered_by_pick.get((acc, p_isin), 0.0) + min(
                    proceeds, bp._f(v["pair"].get("cost_rub")) or proceeds
                )
                if v["pair"].get("no") is None and v["pair"].get("quantity"):
                    used_offer[p_isin] = used_offer.get(p_isin, 0) + int(v["pair"]["quantity"])
            rem_qty[(acc, isin)] = max(0.0, avail - qty)
            out.append(v)
        return out

    ev["swaps"] = _clean(ev.get("swaps") or [], is_source=False)
    ev["sources"] = _clean(ev.get("sources") or [], is_source=True)


def reconcile_site_view(view: dict[str, Any] | None, portfolio: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Сверка кэша замен с текущими остатками портфеля (в т.ч. после частичных продаж)."""
    if not view or not isinstance(view.get("swaps"), list):
        return view
    rem: dict[tuple[str, str], float] = {}
    for p in portfolio:
        if p.get("sec_type") in ("bond", "eurobond") and p.get("isin"):
            q = None if isinstance(p.get("quantity"), bool) else bp._f(p.get("quantity"))
            if q is None or q <= 0:
                continue
            k = (str(p.get("account_id") or db.DEFAULT_ACCOUNT_ID), str(p["isin"]).upper())
            rem[k] = rem.get(k, 0.0) + q
    clean: list[dict[str, Any]] = []
    for r in view.get("swaps") or []:
        det = dict(r.get("details") or {})
        sign = det.get("sign")
        if r.get("status") == "sold":
            if sign in ("А",) + FIXED:
                acc = str(r.get("account_id") or det.get("account_id") or db.DEFAULT_ACCOUNT_ID)
                isin = str(r.get("isin") or "").upper()
                avail = rem.get((acc, isin), 0.0)
                raw_req = r.get("quantity")
                req = 0.0 if isinstance(raw_req, bool) else (bp._f(raw_req) or 0.0)
                raw_sold = r.get("bought_qty")
                sold_q = 0.0 if isinstance(raw_sold, bool) else (bp._f(raw_sold) or 0.0)
                raw_held = det.get("held_qty")
                held = None if isinstance(raw_held, bool) else bp._f(raw_held)
                if req > 0 and avail >= 1.0 - 1e-9 and (det.get("partial_sale") or 0 < sold_q < req - 1e-9):
                    if sign == "А" and held is not None and held > 0:
                        need_left = req - max(0.0, held - avail)
                    else:
                        need_left = max(0.0, req - sold_q)
                    rem_qty = min(math.floor(need_left + 1e-9), math.floor(avail + 1e-9))
                    if rem_qty >= 1:
                        det["remaining_qty"] = rem_qty
                        if sold_q > 0:
                            det["sold_qty"] = int(sold_q) if sold_q == int(sold_q) else sold_q
                        cost = bp._f(r.get("cost_rub"))
                        r = {
                            **r,
                            "cost_rub": round(cost * rem_qty / req, 2) if cost else cost,
                            "details": det,
                        }
                        rem[(acc, isin)] = max(0.0, avail - rem_qty)
                    else:
                        det["remaining_qty"] = 0
                        r = {**r, "details": det}
                elif det.get("remaining_qty"):
                    det["remaining_qty"] = 0
                    r = {**r, "details": det}
            clean.append(r)
            continue
        if r.get("status") != "shown":
            clean.append(r)
            continue
        acc = str(r.get("account_id") or det.get("account_id") or db.DEFAULT_ACCOUNT_ID)
        isin = str(r.get("isin") or "").upper()
        raw_req = r.get("quantity")
        req = 0.0 if isinstance(raw_req, bool) else (bp._f(raw_req) or 0.0)
        avail = rem.get((acc, isin), 0.0)
        if avail < 1.0 - 1e-9 or req <= 0:
            continue
        raw_held = det.get("held_qty")
        held = None if isinstance(raw_held, bool) else bp._f(raw_held)
        if held is not None and held > 0 and avail < held - 1e-9:
            if sign not in ("А",) + FIXED:
                continue  # позиция уменьшилась после расчёта — условная замена Б/В/Г/Д устарела
            if sign == "А":
                need_left = req - max(0.0, held - avail)
                new_qty = min(math.floor(need_left + 1e-9), math.floor(avail + 1e-9))
                if new_qty < 1:
                    continue
                if new_qty < req - 1e-9:
                    cost = bp._f(r.get("cost_rub"))
                    det.update(pair=None, gain_pp=None, net_benefit_rub=None, line=_strip_pair_line(det.get("line") or ""))
                    r = {**r, "quantity": new_qty, "cost_rub": round(cost * new_qty / req, 2) if cost else cost, "details": det}
                    req = float(new_qty)
        if avail < req - 1e-9:
            if sign not in ("А",) + FIXED:
                continue  # частичный остаток не позволяет выполнить полную замену Б/В/Г/Д
            new_qty = math.floor(avail + 1e-9)
            cost = bp._f(r.get("cost_rub"))
            det.update(pair=None, gain_pp=None, net_benefit_rub=None, line=_strip_pair_line(det.get("line") or ""))
            r = {**r, "quantity": new_qty, "cost_rub": round(cost * new_qty / req, 2) if cost else cost, "details": det}
            req = float(new_qty)
        if (pair := det.get("pair")):
            p_acc = pair.get("account_id")
            raw_p_cost = pair.get("cost_rub")
            p_cost = None if isinstance(raw_p_cost, bool) else bp._f(raw_p_cost)
            raw_proceeds = r.get("cost_rub")
            proceeds = None if isinstance(raw_proceeds, bool) else bp._f(raw_proceeds)
            raw_pq, raw_lot = pair.get("quantity"), pair.get("lot_size")
            p_qty = None if isinstance(raw_pq, bool) else bp._f(raw_pq)
            lot_f = 1.0 if raw_lot is None else (None if isinstance(raw_lot, bool) else bp._f(raw_lot))
            bad = (
                bool(p_acc and str(p_acc) != acc)
                or (raw_p_cost is not None and p_cost is None)
                or (raw_proceeds is not None and proceeds is None)
            )
            if not bad and pair.get("no") is None:
                bad = bool(
                    (p_cost is not None and proceeds is not None and p_cost > proceeds + 1e-6)
                    or (raw_pq is not None and (
                        not p_qty or p_qty <= 0 or p_qty != int(p_qty)
                        or lot_f is None or lot_f < 1 or lot_f != int(lot_f) or int(p_qty) % int(lot_f) != 0
                    ))
                )
            if bad:
                if sign not in ("А",) + FIXED:
                    continue
                det.update(pair=None, gain_pp=None, net_benefit_rub=None, line=_strip_pair_line(det.get("line") or ""))
                r = {**r, "details": det}
        rem[(acc, isin)] = max(0.0, avail - req)
        clean.append(r)
    rot = view.get("rotation")
    if rot:
        rot = {**rot, "found": any(
            r["status"] == "shown" and (r.get("details") or {}).get("net_benefit_rub") is not None
            for r in clean
        )}
    return {**view, "swaps": clean, "rotation": rot}


def _content(picks: list[dict[str, Any]], swaps: list[dict[str, Any]]) -> list[list[Any]]:
    multi = any(v.get("account_type") == "iis3" for v in swaps)
    return ([["week", p["secid"], p["quantity"], p["price_limit"]] for p in picks]
            + [["swap", *([v.get("account_id")] if multi else []),
                v["isin"], v["sign"], v["sell_qty"], v["sell_limit"], (v.get("pair") or {}).get("secid"),
                *([v.get("worth_it")] if v["sign"] == "Д" else _conditional_ticket(v)),
                *([round(v["pair"]["net_benefit_rub"], 2)]
                  if (v.get("pair") or {}).get("net_benefit_rub") is not None else [])]
               for v in swaps])


def save_view(today: date, picks: list[dict[str, Any]], swaps: list[dict[str, Any]], text: str,
              money: dict[str, Any], *, empty_reason: str | None = None,
              rotation: dict[str, int] | None = None) -> str | None:
    """Пишет выдачу в bond_picks (книга пользы), если она изменилась с прошлого раза; иначе оставляет прежние строки
    (и нажатия на них). Возвращает run_id показанной выдачи."""
    content = _content(picks, swaps)
    reason_val = empty_reason if not picks else None
    state = db.get_state(STATE_VIEW) or {}
    updated = {"date": today.isoformat(), "content": content, "empty_reason": reason_val, "rotation": rotation}
    if state.get("content") == content and state.get("run_id") is not None:
        db.set_state(STATE_VIEW, {**updated, "run_id": state["run_id"]})
        return state["run_id"]
    if not content:
        db.set_state(STATE_VIEW, {**updated, "run_id": None})
        return None
    run_id = uuid.uuid4().hex[:12]
    mmf = db.get_latest_regime().get("key_rate")
    rows = [{"run_id": run_id, "kind": "week", "isin": p.get("isin"), "secid": p["secid"], "name": p.get("name"),
             "emitter_id": p.get("emitter_id"), "quantity": p["quantity"], "price_limit": p["price_limit"],
             "cost_rub": p["cost_rub"], "yield_pct": p.get("net_yield", p["shown_yield"]), "premium_pp": p.get("premium"),
             "rating": p.get("rating"), "mmf_rate": mmf, "free_rub": money.get("free_rub"), "text": text,
             "details": {"exchange_yield": p["yield_pct"], "gross_yield": p["shown_yield"], "accrued": p.get("accrued"), "avg_value_rub": p.get("avg_value_rub"),
                         "rating_details": p.get("rating_details"), "share_after": p.get("share_after"),
                         "held_same": p.get("held_same"), "held_rub": p.get("held_rub"),
                         "horizon_date": p.get("horizon_date"), "has_put": p.get("has_put"), "kind": p["kind"],
                         "no": n, "group": p.get("group"),
                         "intrinsic_score": round(p["intrinsic_score"], 2) if p.get("intrinsic_score") is not None else None,
                         "rank_yield": round(p["rank_yield"], 2) if p.get("rank_yield") is not None else None,
                         "rank_factors": list(p.get("rank_factors") or []),
                         **({"fx_unit": p.get("fx_unit"), "fx_rate": p.get("fx_rate"), "face_rub": p.get("face_rub"),
                             "sovereign": bool(p.get("sovereign")), "insurance": True, "facevalue": p.get("face_value"),
                             "fx_rate_source": p.get("fx_rate_source"), "fx_rate_date": p.get("fx_rate_date")} if p["kind"] == "fx" else {})}}
            for n, p in enumerate(picks, 1)]
    n_src = 0
    for v in swaps:
        pk = v.get("pair") or {}
        if v["sign"] == "Д":
            line = source_line(n_src, v)
            n_src += 1
        else:
            line = swap_line(v)
        acc_id = v.get("account_id")
        acc_type = v.get("account_type") or "broker"
        rows.append({"account_id": acc_id, "run_id": run_id, "kind": "swap", "isin": v["isin"], "secid": v["secid"], "name": v["name"],
                     "emitter_id": v.get("emitter_id"), "quantity": v["sell_qty"], "price_limit": v["sell_limit"],
                     "cost_rub": round(v["proceeds"], 2), "yield_pct": _sell_net_pp(v), "premium_pp": v.get("premium"),
                     "rating": v.get("rating"), "mmf_rate": mmf, "free_rub": money.get("free_rub"), "text": text,
                     "details": {"account_id": acc_id, "account_type": acc_type,
                                 "sign": v["sign"], "group": v.get("group"), "sovereign": v.get("sovereign"), "line": line, "reason": user_reason(v) if v["sign"] in FIXED else None,
                                 "worth_it": v.get("worth_it"),
                                 "held_qty": v["qty"],
                                 "group_share": v.get("group_share"), "base_cap": v.get("base_cap"),
                                 "excess_rub": v.get("excess_rub"), "accrued": v.get("accrued"),
                                 "face_rub": bp._f((v.get("row") or {}).get("FACEVALUE")) or 1000.0,
                                 "gain_pp": v.get("gain"),
                                 "gain_is_net": bool(v["gain_is_net"]) if "gain_is_net" in v else bool(
                                     v.get("net_yield") is not None and pk.get("net_yield") is not None
                                 ),
                                 "net_benefit_rub": pk.get("net_benefit_rub"), "pair": ({"secid": pk.get("secid"), "isin": pk.get("isin"),
                                                                     "account_id": pk.get("account_id") or acc_id,
                                                                     "account_type": pk.get("account_type") or acc_type,
                                                                     "name": pk.get("name"), "no": pk.get("no"),
                                                                     "group": pk.get("group"), "emitter_id": pk.get("emitter_id"),
                                                                     "yield_pct": pk.get("net_yield", pk.get("shown_yield")),
                                                                     "net_yield": pk.get("net_yield"),
                                                                     "quantity": pk.get("quantity"),
                                                                     "cost_rub": pk.get("cost_rub"),
                                                                     "lot_size": pk.get("buy_lot_size") or pk.get("lot_size") or 1,
                                                                     "price_limit": pk.get("price_limit")} if pk else None)}})
    db.save_bond_picks(rows)
    db.set_state(STATE_VIEW, {**updated, "run_id": run_id})
    try:
        import pit_store
        for v in swaps:
            pk = v.get("pair") or {}
            row = v.get("row") or {}
            pit_store.log_decision(
                "bond_swap_shown",
                subject_isin=v.get("isin"),
                subject_secid=v.get("secid"),
                subject_name=v.get("name"),
                rule_version=f"swap_{v.get('sign', '')}",
                agent_action=f"sell:{v.get('sign', '')}",
                bid_price=row.get("BID"),
                ask_price=row.get("OFFER"),
                ref_price=v.get("sell_limit"),
                quantity=v.get("sell_qty"),
                alt_isin=pk.get("isin"),
                alt_price=pk.get("price_limit"),
                details={"run_id": run_id, "sign": v.get("sign"),
                         "net_benefit_rub": pk.get("net_benefit_rub")},
            )
    except Exception as exc:  # noqa: BLE001
        print(f"[pit_store] swap log skipped: {exc}")
    return run_id


def _active_protection(today: date) -> list[dict[str, Any]]:
    state = db.get_state(STATE_PROTECTION) or {}
    stamp = bp._d(state.get("date"))
    if stamp and 0 <= (today - stamp).days <= SITE_STALE_DAYS:
        cutoff = (today - timedelta(days=SITE_STALE_DAYS)).isoformat()
        return [{**row, "observed_on": row.get("observed_on") or stamp.isoformat()}
                for row in state.get("sales") or [] if (row.get("observed_on") or stamp.isoformat()) >= cutoff]
    # Старые выдачи ещё не имеют отдельного снимка защиты.
    view = db.get_state(STATE_VIEW) or {}
    stamp = bp._d(view.get("date"))
    run_id = view.get("run_id")
    if not run_id or not stamp or not 0 <= (today - stamp).days <= SITE_STALE_DAYS:
        return []
    since = (today - timedelta(days=SITE_STALE_DAYS + 1)).isoformat()
    return [{**row, "observed_on": stamp.isoformat()} for row in db.get_bond_picks(since=since)
            if row["run_id"] == run_id and row["kind"] == "swap" and (row.get("details") or {}).get("sign") in (*FIXED, "Б")]


def site_purchase_blocker(today: date) -> Callable[..., bool]:
    return bp.purchase_blocker(today, _active_protection(today))


def site_view(now: datetime | None = None, *,
              blocked: Callable[..., bool] | None = None) -> dict[str, Any] | None:
    """Постоянные карточки сайта: «Лучшие облигации сейчас» и «Первые на вылет» (последняя выдача) + отмеченные
    за 7 дней строки прежних выдач (чтобы «Отменить» не пропадал)."""
    state = db.get_state(STATE_VIEW)
    if not state or not state.get("date"):
        return None
    if (bp.today_msk(now) - date.fromisoformat(state["date"])).days > SITE_STALE_DAYS:
        return None  # давно не обновлялось (выключили или сбой) — старые цены не показываем
    since = ((now or datetime.now(timezone.utc)) - timedelta(days=90)).isoformat()
    rows = [r for r in db.get_bond_picks(since=since, kinds=("week", "swap"))
            if not db.archived_instrument(r) and not db.archived_instrument((r.get("details") or {}).get("pair") or {})]
    run_id = state.get("run_id")
    cur = [r for r in rows if r["run_id"] == run_id] if run_id else []
    week_ago = ((now or datetime.now(timezone.utc)) - timedelta(days=7)).isoformat()
    current = {(r.get("isin") or "").upper() for r in cur}
    marked = [r for r in rows if r["run_id"] != run_id and r["status"] != "shown"
              and (r.get("bought_at") or r["created_at"]) >= week_ago and (r.get("isin") or "").upper() not in current]
    today = bp.today_msk(now)
    blocked = blocked if blocked is not None else site_purchase_blocker(today)
    mutes = db.get_bond_mutes(today.isoformat())
    scoped_mutes = db.get_bond_mutes_by_account(today.isoformat()) if db.has_iis3() else None
    picks = [r for r in cur if r["kind"] == "week" and
             (r["status"] != "shown" or ((r.get("isin") or "").upper() not in mutes and not blocked(r)))]
    swaps = []
    details_by_isin = {(r.get("isin") or "").upper(): r for r in cur if r["kind"] == "week" and r.get("isin")}
    for r in cur:
        if r["kind"] != "swap":
            continue
        details = r.get("details") or {}
        pair = details.get("pair")
        if r["status"] == "shown" and pair:
            isin = (pair.get("isin") or "").upper()
            candidate = details_by_isin.get(isin, pair)
            if pair.get("account_id") or r.get("account_id"):
                candidate = dict(candidate, account_id=pair.get("account_id") or r.get("account_id"))
            aid = candidate.get("account_id")
            muted = (aid, isin) in scoped_mutes if scoped_mutes is not None and aid else isin in mutes
            if muted or blocked(candidate, against=r if details.get("sign") != "Д" else None):
                if details.get("sign") in ("Б", "В", "Г"):
                    continue
                line = _strip_pair_line(details.get("line") or "")
                details = {**details, "pair": None, "gain_pp": None, "line": line, "blocked_pair": True}
                r = {**r, "details": details}
        swaps.append(r)
    return {"date": state.get("date"), "picks": picks, "swaps": swaps, "marked": marked,
            "keep_days": KEEP_DAYS, "keep_days_a": KEEP_DAYS_A, "empty_reason": state.get("empty_reason"),
            "rotation": ({**state["rotation"], "found": any(
                r["status"] == "shown" and (r.get("details") or {}).get("net_benefit_rub") is not None
                for r in swaps
            )} if state.get("rotation") else None)}


def merged_view(now: datetime | None = None, *, swap_view: dict[str, Any] | None = None,
                blocked: Any = None) -> dict[str, Any] | None:
    """Единый блок сайта «Купить» по облигациям: строго из единого подбора `bond_picker.site_view()`
    (`kind='pick'` на всю свободную сумму ≥ 5 000 ₽ или справочные 1–2 лучшие бумаги `kind='showcase'`).
    Бумаги из тихого карандаша `tainted` (включая 13б) скрыты; отказанные («Не предлагать») — строго по своему счёту.
    Строки «Откуда взять деньги» (знак «Д») показываются только при наличии реальных строк покупки (`kind='pick'`)."""
    today = bp.today_msk(now)
    blocked = blocked if blocked is not None else site_purchase_blocker(today)
    sv = swap_view if swap_view is not None else site_view(now, blocked=blocked)
    if ((sv or {}).get("rotation") or {}).get("found"):
        return {"rows": [], "sources": [], "fx_cash_lines": [],
                "note": "Сначала проверьте предложенные замены в блоке «Продать»."}
    pv = bp.site_view(now, blocked=blocked)
    mutes = db.get_bond_mutes(today.isoformat())
    mutes_by_acc = db.get_bond_mutes_by_account(today.isoformat())
    keeps = db.get_swap_keeps(today.isoformat())
    keeps_by_account = db.get_swap_keeps_by_account(today.isoformat())

    has_iis = db.has_iis3()

    def _is_muted_row(r: dict[str, Any]) -> bool:
        isin = (r.get("isin") or "").upper()
        if not isin:
            return False
        det = r.get("details") or {}
        aid = r.get("account_id") or det.get("account_id")
        if aid and has_iis:
            return (str(aid), isin) in mutes_by_acc
        return isin in mutes

    def _row_key(r: dict[str, Any]):
        isin = (r.get("isin") or "").upper()
        det = r.get("details") or {}
        aid = r.get("account_id") or det.get("account_id") or db.DEFAULT_ACCOUNT_ID
        return (aid, isin) if has_iis else isin

    pick_rows = [
        r for r in ((pv or {}).get("items") or [])
        if r["status"] in ("shown", "cancelled")
        and not (r["status"] == "shown" and _is_muted_row(r))
    ]
    rows: list[dict[str, Any]] = []
    seen = set()
    for r in pick_rows:
        key = _row_key(r)
        if key in seen:
            continue
        seen.add(key)
        item = dict(r)
        if item.get("kind") == "showcase":
            det = item.get("details") or {}
            item["only_ceiling"] = True
            item["is_showcase"] = True
            item["ceiling_rub"] = det.get("ceiling_rub") or item.get("cost_rub") or 0
        rows.append(item)

    # Источники «Д» показываем только когда есть реальная покупка (kind='pick'), не справочная витрина showcase
    shown_buy_keys = {
        (str(r.get("account_id") or (r.get("details") or {}).get("account_id") or db.DEFAULT_ACCOUNT_ID),
         (r.get("isin") or "").upper())
        for r in rows
        if r.get("status") == "shown" and not r.get("only_ceiling") and r.get("isin")
    }
    shown_buy_isins = {isin for _, isin in shown_buy_keys}
    has_shown_buys = any(r.get("status") == "shown" and not r.get("only_ceiling") for r in rows)

    def _source_visible(r: dict[str, Any]) -> bool:
        if not has_shown_buys or r.get("status") != "shown":
            return False
        det = r.get("details") or {}
        r_isin = (r.get("isin") or "").upper()
        r_acc = r.get("account_id") or det.get("account_id") or db.DEFAULT_ACCOUNT_ID
        is_kept = (r_acc, r_isin) in keeps_by_account if r.get("account_id") or det.get("account_id") else (r_isin in keeps)
        if det.get("sign") != "Д" or det.get("blocked_pair") or is_kept:
            return False
        pair_isin = ((det.get("pair") or {}).get("isin") or "").strip().upper()
        if pair_isin and ((str(r_acc), pair_isin) not in shown_buy_keys if has_iis else pair_isin not in shown_buy_isins):
            return False
        return True

    sources = [dict(r) for r in ((sv or {}).get("swaps") or []) if _source_visible(r)]
    note = (pv or {}).get("text") if (pv or {}).get("none") else None
    if (pv or {}).get("low_note"):   # свежий отчёт: денег мало (< 5 000 ₽), показываем справочный ориентир
        note = f"{note} {pv['low_note']}" if note else pv["low_note"]
    if not rows and not (pv or {}).get("none") and (sv or {}).get("empty_reason"):
        note = f"{note} {sv['empty_reason']}" if note else sv["empty_reason"]
    fx_lines = bp.fx_cash_lines(now, blocked=blocked)   # валюты на счёте хватает на одну валютную бумагу (19.11)
    fns_warning = (pv or {}).get("fns_warning")
    if not rows and not note and not fx_lines and not fns_warning:
        return None
    has_picker_rows = any(not r.get("only_ceiling") and r.get("status") == "shown" for r in rows)
    return {"rows": rows, "sources": sources, "note": note, "fns_warning": fns_warning, "fx_cash_lines": fx_lines,
            "funding_note": (pv or {}).get("funding_note") if has_picker_rows else None,
            "dual_summary": (pv or {}).get("dual_summary"),
            "previous_coupon_orientation": (pv or {}).get("previous_coupon_orientation"),
            "created_at": ((pv or {}).get("created_at") or (sv or {}).get("date") or "")[:10],
            "free_rub": (pv or {}).get("free_rub") if pv and (not pv.get("none") or pv.get("low_note")) else None}


def mark_reason(r: dict[str, Any]) -> str:
    """Коротко, почему бумага в «Первых на вылет» (метка в «Составе портфеля», раздел 9.2б)."""
    d = r.get("details") or {}
    sign = d.get("sign")
    if sign in FIXED:
        return d.get("reason") or "по вашему решению 15.11"
    if sign == "А":
        gs = d.get("group_share")
        bc = d.get("base_cap")
        ex = d.get("excess_rub")
        if gs is not None and bc is not None:
            cap_s = f"{bc * 100:g}".replace(".", ",")
            tail = f" — сократить на ≈{bp._money(round(ex, -2))} ₽ до потолка" if ex is not None else ""
            return f"доля эмитента {bp._pct(gs * 100)}% выше двух потолков (потолок {cap_s}%){tail}"
        return f"эмитента {bp._pct(gs * 100)}% при пределе 5%" if gs is not None else SIGN_TITLE["А"]
    if sign == "Б":
        return "почти как ОФЗ"
    if sign == "В":
        return "низкий рейтинг без доплаты" if r.get("rating") else "без рейтинга и без доплаты"
    if sign == "Г":
        if (net := d.get("net_benefit_rub")) is not None:
            return f"замена: ≈{net:.0f} ₽ после издержек"
        gain = d.get("gain_pp")
        if gain is not None and not d.get("gain_is_net"):
            gain = fees.after_tax_pp(gain, account_type=d.get("account_type") or "broker")
        return (f"есть замена +{bp._pct(math.floor(gain * 10 + 1e-9) / 10)} п.п." if gain is not None and gain >= 0.1
                else SIGN_TITLE["Г"])
    if sign == "Д":
        y = r.get("yield_pct")
        first = str(d.get("line") or "").startswith("Если нужны деньги")
        tail = "меньше всех" if first else "одна из самых слабых"
        base = f"даёт около {bp._pct(y)}% — {tail}" if y is not None else "самая низкая доходность"
        if d.get("worth_it") is False:
            return f"{base}; продавать ради замены невыгодно из-за комиссии — только если всё равно нужны деньги"
        return base
    return "есть замена"


def portfolio_marks(view: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """ISIN (в верхнем регистре) → метка «на вылет» для таблицы бумаг: только строки последней выдачи, ещё не
    отмеченные. Источники финансирования «Д» есть только в недельном подборе. Те же строки bond_picks, что в карточке, — те же id для кнопок «Продал» и «Оставляю»."""
    out: dict[str, dict[str, Any]] = {}
    for (_, isin), mark in portfolio_marks_by_account(view).items():
        if isin not in out:
            out[isin] = mark
    return out


def portfolio_marks_by_account(view: dict[str, Any] | None) -> dict[tuple[str, str], dict[str, Any]]:
    """(account_id, ISIN) → метка «на вылет» для таблицы бумаг с изоляцией по счёту."""
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for order, r in enumerate((view or {}).get("swaps") or [], 1):
        details = r.get("details") or {}
        sign = details.get("sign")
        isin = (r.get("isin") or "").upper()
        if sign == "Д" or not isin:
            continue
        status = r.get("status")
        partial_rem_qty: int | None = None
        if status == "sold":
            if sign not in ("А",) + FIXED:
                continue
            raw_rem = details.get("remaining_qty")
            rem_f = None if isinstance(raw_rem, bool) else bp._f(raw_rem)
            if not rem_f or rem_f < 1:
                continue
            partial_rem_qty = int(rem_f)
        elif status != "shown":
            continue
        acc_id = str(r.get("account_id") or details.get("account_id") or db.DEFAULT_ACCOUNT_ID)
        key = (acc_id, isin)
        if key in out:
            continue
        if partial_rem_qty is not None:
            raw_sold = details.get("sold_qty") if details.get("sold_qty") is not None else r.get("bought_qty")
            sold_f = None if isinstance(raw_sold, bool) else bp._f(raw_sold)
            base_reason = mark_reason(r)
            tail = (
                f"продано {int(sold_f)} шт., осталось продать {partial_rem_qty} шт."
                if sold_f and sold_f > 0
                else f"осталось продать {partial_rem_qty} шт."
            )
            out[key] = {"id": r["id"], "reason": f"{base_reason} · {tail}", "quantity": partial_rem_qty, "order": order,
                        "sign": sign,
                        "partial_remainder": True,
                        "account_id": acc_id,
                        "account_type": details.get("account_type") or "broker",
                        "replacement": None,
                        "price_limit": r.get("price_limit"),
                        "keep_days": KEEP_DAYS_A if sign == "А" else KEEP_DAYS}
            continue
        pair = details.get("pair")
        p_cost, proceeds = bp._f((pair or {}).get("cost_rub")), bp._f(r.get("cost_rub"))
        fits = p_cost is None or proceeds is None or p_cost <= proceeds + 1e-6
        if pair and pair.get("quantity") and pair.get("price_limit") and fits:
            replacement = _replacement_text({**pair, "no": None})
        elif pair and pair.get("no") is not None and pair.get("name") and pair.get("price_limit"):
            replacement = f"«{pair['name']}» на сумму продажи (не дороже {_price(pair['price_limit'])}%)"
        else:
            replacement = None
        out[key] = {"id": r["id"], "reason": mark_reason(r), "quantity": r.get("quantity"), "order": order,
                    "sign": sign,
                    "account_id": acc_id,
                    "account_type": details.get("account_type") or "broker",
                    "replacement": replacement,
                    "price_limit": r.get("price_limit"),
                    "keep_days": KEEP_DAYS_A if sign == "А" else KEEP_DAYS}
    return out
