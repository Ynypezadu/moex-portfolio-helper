"""Анкеты новостей: тихо копим разметку, чтобы со временем сверить типы новостей с реакцией цены.
На сигналы и карточки не влияет. Исходный текст сохраняется, чтобы позже переразметить новости
более сильной моделью. Реакцию цены можно посчитать в любой момент по истории биржи."""
from __future__ import annotations

import json
import re
from typing import Any

import httpx

import db
import llm_usage
from agent_brain import MODEL_FLASH, _call_llm_json, _llm_available, issuer_aliases
from moex_client import BASE_URL
from news_radar import clean_text, fetch_russian_market_news, news_key

BATCH = 30   # 2026-11-09: крупнее пачка — длинная инструкция повторяется реже
MAX_PER_RUN = 200
TEXT_FOR_LLM = 400
KINDS = ("новость", "итог торгов", "личный пост", "мнение", "обзор нескольких тем")
EVENTS = (
    "отчётность", "дивиденды и выкуп", "долг и рейтинг", "дефолт и реструктуризация", "решение ЦБ и ставка",
    "инфляция и макроданные", "налоги и законы", "санкции и геополитика", "сделка и слияние", "размещение бумаг",
    "цены на сырьё и валюту", "суд и расследование", "авария и взлом", "смена руководства",
    "производство и продажи", "прогноз аналитика", "прочее",
)
AREAS = (
    "нефть и газ", "металлы и добыча", "банки и финансы", "лизинг", "строительство и недвижимость", "IT и связь",
    "транспорт и логистика", "торговля и потребление", "энергетика", "химия и удобрения", "агро", "криптовалюта",
    "госфинансы и ОФЗ", "рынок в целом", "другое",
)
_SYSTEM = "Ты размечаешь финансовые новости для российского инвестора. Отвечай строго JSON-массивом, без пояснений."
_PROMPT = f"""Заполни анкету на каждую новость. Поля:
n — номер новости;
kind — что это, строго одно из: {", ".join(KINDS)}. "итог торгов" — описание уже случившегося движения цен; "личный пост" — итоги, впечатления и заметки частного автора;
event — что случилось, строго одно из: {", ".join(EVENTS)};
area — область, строго одно из: {", ".join(AREAS)};
who — главный участник новости, коротко, одна компания или ведомство;
direct — тикеры акций Мосбиржи, на бизнес которых новость влияет прямо, массив. Не притягивай; нет связи — пустой массив;
indirect — до 2 бумаг Мосбиржи, которые новость заметно задевает косвенно (поставщики, покупатели, конкуренты): массив объектов {{"ticker": "XXXX", "why": "событие → звено → компания, 5-10 слов"}}. Бумаги из direct сюда не пиши; нет явной цепочки — пустой массив;
effect — для прямо задетых бумаг: "хорошо", "плохо" или "непонятно".

Новости:
"""


def known_tickers() -> set[str]:
    """Коды акций основного режима. Если биржа не ответила — пустое множество: коды не отбрасываем."""
    url = f"{BASE_URL}/engines/stock/markets/shares/boards/TQBR/securities.json"
    params = {"iss.meta": "off", "iss.only": "securities", "securities.columns": "SECID"}
    try:
        rows = httpx.get(url, params=params, timeout=30).json()["securities"]["data"]
    except Exception as exc:  # noqa: BLE001
        print(f"[news_forms] список бумаг не получен: {exc}")
        return set()
    return {r[0] for r in rows}


def _valid(tickers: list[Any], known: set[str]) -> list[str]:
    codes = [str(t).upper() for t in tickers if t]
    return [t for t in codes if t in known] if known else codes


def _bond_issuer(who: str | None, aliases: dict[str, str]) -> str | None:
    """Бумага портфеля, эмитент которой — главный участник новости."""
    words = re.findall(r"[A-ZА-Я0-9]+", (who or "").upper().replace("Ё", "Е"))
    return next((name for alias, name in aliases.items() if any(w.startswith(alias) for w in words)), None)


def build_row(item: dict[str, Any], form: dict[str, Any], known: set[str], aliases: dict[str, str]) -> dict[str, Any]:
    """Строка таблицы из новости и анкеты. Значения вне списка заменяем: иначе статистика рассыплется."""
    indirect = [
        {"ticker": str(i.get("ticker")).upper(), "why": re.sub(r"^\s*цепочка:\s*", "", str(i.get("why") or ""), flags=re.I)}
        for i in (form.get("indirect") or [])
        if isinstance(i, dict) and i.get("ticker") and (not known or str(i.get("ticker")).upper() in known)
    ]
    effect = form.get("effect")
    return {
        "news_key": news_key(item.get("title")),
        "source": item.get("source"),
        "title": clean_text(item.get("title")),
        "body": clean_text(item.get("description")),
        "link": item.get("link"),
        "published": item.get("published"),
        "kind": form.get("kind") if form.get("kind") in KINDS else "новость",
        "event": form.get("event") if form.get("event") in EVENTS else "прочее",
        "area": form.get("area") if form.get("area") in AREAS else "другое",
        "who": _as_text(form.get("who")),
        "direct": json.dumps(_valid(form.get("direct") or [], known), ensure_ascii=False),
        "indirect": json.dumps(indirect, ensure_ascii=False),
        "effect": effect if effect in ("хорошо", "плохо") else "непонятно",
        "bond_issuer": _bond_issuer(_as_text(form.get("who")), aliases),
        "llm_model": form.get("llm_model") or MODEL_FLASH,
    }


def _as_text(v: Any) -> str | None:
    """Модель иногда пишет «кто» списком или объектом — в базу идёт строка."""
    if v is None or isinstance(v, str):
        return v
    if isinstance(v, list):
        return ", ".join(str(x) for x in v)
    return str(v)


def _by_number(answer: list[Any]) -> dict[int, dict[str, Any]]:
    """Анкеты по номеру новости. Модель иногда пишет номер строкой ("3") — такая анкета не должна теряться."""
    out: dict[int, dict[str, Any]] = {}
    for a in answer:
        try:
            out[int(a.get("n"))] = a
        except (AttributeError, TypeError, ValueError):
            continue
    return out


def collect() -> int:
    """Размечает новые новости и сохраняет анкеты. Неразмеченная пачка повторится при следующем запуске."""
    if not _llm_available() or llm_usage.skip_if_budget_exceeded():
        return 0
    seen = db.get_news_form_keys()
    fresh: dict[str, dict[str, Any]] = {}
    pool = fetch_russian_market_news(limit=MAX_PER_RUN)
    for item in pool:
        key = news_key(item.get("title"))
        if key and key not in seen:
            fresh.setdefault(key, item)
    items = list(fresh.values())
    if not items:
        return 0

    known = known_tickers()
    aliases: dict[str, str] = {}
    for bond in db.get_portfolio():
        if bond.get("sec_type") in ("bond", "eurobond"):
            for alias in issuer_aliases(bond.get("name")):
                aliases.setdefault(alias.upper().replace("Ё", "Е"), bond.get("name"))

    saved = 0
    for start in range(0, len(items), BATCH):
        part = items[start:start + BATCH]
        text = "\n".join(
            f"{i + 1}. [{n.get('source')}] {clean_text(n.get('title'))}. {clean_text(n.get('description'))[:TEXT_FOR_LLM]}"
            for i, n in enumerate(part)
        )
        answer = _call_llm_json(_SYSTEM, _PROMPT + text, MODEL_FLASH, temperature=0.0)
        if not isinstance(answer, list):
            continue
        forms = _by_number(answer)
        for i, item in enumerate(part, 1):
            if i in forms:
                try:
                    saved += db.save_news_form(build_row(item, forms[i], known, aliases))
                except Exception as exc:  # noqa: BLE001 — одна кривая анкета не должна останавливать остальные
                    print(f"[news_forms] анкета не сохранена: {exc}")
    print(f"[news_forms] новых анкет: {saved} из {len(items)}")
    return saved


def run() -> None:
    """Плановая задача: разметка новых новостей."""
    collect()
