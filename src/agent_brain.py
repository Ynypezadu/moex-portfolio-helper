"""Мозг агента: анализ портфеля и генерация идей рынка."""
from __future__ import annotations

import hashlib
import json
import os
import sys
import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from typing import Any

import db
import dossier
import learning
import llm_providers as providers
import llm_usage
from learning import (
    ANOMALY_MOVE_PCT,
    ANOMALY_VS_INDEX_PCT,
    BOND_DROP_PCT,
    DEFAULT_PRICE_MIN,
    DIP_PCT,
    OFZ_MIN_YIELD,
    PORTFOLIO_STOCK_MOVE_PCT,
    SPIKE_PCT,
    STRESS_PRICE_MAX,
    STRESS_YTM_MIN,
    is_first_echelon,
)
from moex_client import _clean_float, get_market_data, get_security_info
from news_radar import (
    fetch_geopolitics_and_macro,
    fetch_market_movers,
    fetch_russian_market_news,
    news_key,
)

MODEL_FLASH = os.getenv("MODEL_FLASH", providers.DEEPSEEK_FLASH)
MODEL_PRO = os.getenv("MODEL_PRO", providers.DEEPSEEK_FLASH)  # V4 Pro не используем: только Flash (V4.1)
LOW_TURNOVER_RUB = 100_000  # средний оборот облигации за день ниже — продать по цене на экране трудно
_LOCAL_TZ = llm_usage.LOCAL_TZ  # Asia/Yekaterinburg: единый календарный день с бюджетом llm_usage
_MARKET_TZ = ZoneInfo("Europe/Moscow")  # биржевой день Мосбиржи (даты оферт)


def _llm_day() -> str:
    """Календарный день для дневных ограничителей вызовов LLM (ЕКБ, единый с llm_usage)."""
    return llm_usage._today()


def _llm_available(provider: str = providers.DEEPSEEK) -> bool:
    return providers.available(provider)


def _client(provider: str = providers.DEEPSEEK) -> Any:
    return providers.client(provider, max_retries=0)


def _caller() -> str:
    """Модуль и функция, которые позвали нейросеть (минуя сами обёртки) — для учёта расходов по задачам."""
    f = sys._getframe(2)
    while f and f.f_code.co_name in ("_call_llm_json", "_call_llm_json_ex", "_call_llm_chat", "ask_merged"):
        f = f.f_back
    if not f:
        return "?"
    return f"{os.path.splitext(os.path.basename(f.f_code.co_filename))[0]}.{f.f_code.co_name}"


def _save_sample(task: str, model: str, system: str, user: str, resp: Any, status: str, temperature: float) -> None:
    """Этап 7: вход и ответ — в llm_samples (сравнивать старое и новое задание). Сбой записи не мешает работе."""
    try:
        content = None
        choices = getattr(resp, "choices", None) if resp is not None else None
        if choices:
            content = choices[0].message.content
        db.add_llm_sample(task, model, system, user, content, status,
                          served_model=getattr(resp, "model", None) if resp is not None else None,
                          temperature=temperature,
                          prompt_hash=hashlib.sha1((system or "").encode()).hexdigest()[:10])
    except Exception as exc:  # noqa: BLE001
        print(f"[agent_brain] не удалось сохранить образец: {exc}")


def _call_llm_json(system: str, user: str, model: str, temperature: float = 0.2,
                   *, provider: str = providers.DEEPSEEK) -> Any:
    if not _llm_available(provider):
        return None
    task = _caller()
    try:
        resp = llm_usage.complete(
            lambda: _client(provider), provider,
            model=model, task=task,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            temperature=temperature,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[agent_brain] LLM call failed: {providers.error_label(exc)}")
        llm_usage.note_failure()
        return None
    if resp is None:
        return None
    failure = getattr(resp, "failure", None) if provider == providers.PERPLEXITY else None
    if failure:
        print(f"[agent_brain] Perplexity: {failure}")
        _save_sample(task, model, system, user, resp, "failed", temperature)
        return None
    if not getattr(resp, "choices", None):
        print("[agent_brain] LLM response has no choices")
        _save_sample(task, model, system, user, resp, "broken", temperature)
        return None
    choice = resp.choices[0]
    if provider == providers.PERPLEXITY and getattr(choice, "finish_reason", None) == "length":
        _save_sample(task, model, system, user, resp, "truncated", temperature)
        return None
    content = _strip_fence(_choice_text(choice))
    try:
        parsed = _loads_json(content)
    except ValueError as exc:
        print(f"[agent_brain] LLM JSON parse failed: {providers.error_label(exc)}")
        _save_sample(task, model, system, user, resp, "broken", temperature)
        return None
    _save_sample(task, model, system, user, resp, "ok", temperature)
    if isinstance(parsed, list):
        # Точная версия модели: сравнить статистику, когда модель обновится
        served = getattr(resp, "model", None) or model
        for item in parsed:
            if isinstance(item, dict):
                item["llm_model"] = served
    return parsed


def _choice_text(choice: Any) -> str:
    content = getattr(getattr(choice, "message", None), "content", None)
    return content if isinstance(content, str) else ""


def _strip_fence(content: str) -> str:
    content = (content or "").strip()
    if content.startswith("```"):
        content = content.strip("`")
        if content.lower().startswith("json"):
            content = content[4:].strip()
    return content


def _loads_json(content: str) -> Any:
    """JSON из ответа модели, даже если перед ним/после него есть проза («Вот данные: {...}», ссылка в конце).
    Модели не всегда следуют «отвечай строго JSON»; без этого оплаченный ответ уходил в broken и повторялся."""
    text = (content or "").strip()
    try:
        return json.loads(text)
    except ValueError:
        pass
    decoder = json.JSONDecoder()
    for i, ch in enumerate(text):
        if ch not in "{[":
            continue
        try:  # пробуем каждый кандидат: проза может содержать свои скобки («[источник]»)
            value, _ = decoder.raw_decode(text, i)
            return value
        except ValueError:
            continue
    raise ValueError("в ответе нет JSON")


def _call_llm_json_ex(system: str, user: str, model: str, temperature: float = 0.2,
                      max_tokens: int | None = None, *, provider: str = providers.DEEPSEEK,
                      strict_json: bool = False) -> dict[str, Any]:
    """Как _call_llm_json, но с лимитом ответа и с причиной неудачи — чтобы отличить «модель ответила пусто»
    от «ответ обрезан или сломан» (тезис недели: первое — «идей нет», второе — повтор на следующий день).
    Возвращает {'status': 'ok' | 'truncated' | 'broken' | 'failed' | 'unavailable', 'data', 'model'}."""
    if not _llm_available(provider):
        return {"status": "unavailable", "data": None, "model": model}
    task = _caller()
    try:
        kwargs: dict[str, Any] = {"max_tokens": max_tokens} if max_tokens else {}
        resp = llm_usage.complete(
            lambda: _client(provider), provider,
            model=model, task=task,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            temperature=temperature,
            **kwargs,
        )
        if resp is None:
            return {"status": "unavailable", "data": None, "model": model}
        failure = getattr(resp, "failure", None) if provider == providers.PERPLEXITY else None
        if failure:
            print(f"[agent_brain] Perplexity: {failure}")
            _save_sample(task, model, system, user, resp, "failed", temperature)
            return {"status": "failed", "data": None, "model": resp.model or model}
    except Exception as exc:  # noqa: BLE001
        print(f"[agent_brain] LLM call failed: {providers.error_label(exc)}")
        llm_usage.note_failure()
        return {"status": "failed", "data": None, "model": model}
    result = _parse_json_ex(resp, model, strict_json=strict_json)
    _save_sample(task, model, system, user, resp, result["status"], temperature)
    return result


def _parse_json_ex(resp: Any, model: str, *, strict_json: bool = False) -> dict[str, Any]:
    served = getattr(resp, "model", None) or model
    if not getattr(resp, "choices", None):  # пустой список вариантов — ответ сломан, не IndexError
        return {"status": "broken", "data": None, "model": served}
    choice = resp.choices[0]
    content = _strip_fence(_choice_text(choice))
    if getattr(choice, "finish_reason", None) == "length":
        return {"status": "truncated", "data": None, "model": served}
    try:
        return {"status": "ok", "data": json.loads(content) if strict_json else _loads_json(content), "model": served}
    except (TypeError, ValueError):
        return {"status": "broken", "data": None, "model": served}


def _call_llm_chat(messages: list[dict[str, str]], model: str, temperature: float = 0.3) -> tuple[str | None, str | None]:
    """Один шаг разговора: модель сама ничего не помнит, поэтому messages — вся переписка до этого вопроса.
    Возвращает (текст ответа, точная версия модели) или (None, None)."""
    if not _llm_available():
        return None, None
    try:
        resp = llm_usage.complete(_client, providers.DEEPSEEK, model=model, task=_caller(),
                                  messages=messages, temperature=temperature)
    except Exception as exc:  # noqa: BLE001
        print(f"[agent_brain] LLM chat failed: {providers.error_label(exc)}")
        llm_usage.note_failure()
        return None, None
    if resp is None or not getattr(resp, "choices", None):
        return None, None
    return _choice_text(resp.choices[0]).strip() or None, getattr(resp, "model", None) or model


# ---------------------------------------------------------------------------
# Вспомогательные фильтры и matching
# ---------------------------------------------------------------------------


def _is_long_ofz(item: dict[str, Any]) -> bool:
    """Длинные ОФЗ (все гособлигации с пометкой ОФЗ) — исключение из правила <80%."""
    name = (item.get("name") or "").upper()
    return "ОФЗ" in name


_SAFE_FIRST_ECHELON_EMITENTS = {
    "ГАЗП", "СБЕР", "РЖД", "АТОМ", "РОСНЕФТ", "ЛУКОЙЛ", "НОВАТЭК",
    "ВЭБ", "РУСГИД", "РОСТЕЛ", "МЕГАФОН", "МТС", "КАМАЗ", "СИБУР",
    "ТРАНСК", "ФПК", "ПГК", "ГАЗПРОМ",
}


def _is_safe_discount_bond(item: dict[str, Any]) -> bool:
    """True для надежных дисконтных облигаций (не дефолт).
    Если ytm от МосБиржи в нормальном диапазоне (<= 24.5%), это просто длинная бумага под ставку ЦБ.
    """
    name = (item.get("name") or "").upper()
    if _is_long_ofz(item):
        return True
    if any(emit in name for emit in _SAFE_FIRST_ECHELON_EMITENTS):
        return True

    ytm = _clean_float(item.get("ytm"))
    if ytm is not None and 2.0 < ytm <= 24.5:
        return True

    price = _bond_price(item)
    coupon_rate = _clean_float(item.get("coupon_rate"))
    if coupon_rate and 0 < coupon_rate <= 13.5 and price is not None and price >= 55.0:
        return True
    return False


def _bond_price(item: dict[str, Any]) -> float | None:
    return _clean_float(item.get("live_price") or item.get("report_price"))


def _stock_change(item: dict[str, Any]) -> float | None:
    return _clean_float(item.get("price_change_pct"))


def _is_credit_stress_bond(item: dict[str, Any]) -> bool:
    """True, если облигация в дисконте И её ytm указывает на кредитный стресс."""
    price = _bond_price(item)
    if price is None or not (DEFAULT_PRICE_MIN <= price < STRESS_PRICE_MAX):
        return False
    ytm = _clean_float(item.get("ytm"))
    if ytm is not None and ytm > STRESS_YTM_MIN:
        return True
    coupon_rate = _clean_float(item.get("coupon_rate"))
    if ytm is None and coupon_rate is not None and coupon_rate > 15.0:
        return True
    return False


def _find_risky_items(portfolio: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Python-фильтр рисковых/сильно подросших позиций с учётом YTM с МосБиржи."""
    risky: list[dict[str, Any]] = []
    for item in portfolio:
        sec_type = item.get("sec_type")
        if sec_type in ("bond", "eurobond"):
            price = _bond_price(item)
            change = _stock_change(item)

            # Старые дефолты (<25%) — не трогаем
            if price is not None and price < DEFAULT_PRICE_MIN:
                continue

            # Реальный кредитный стресс: дисконт + ytm > 26% (или отсутствие ytm + купон > 15%)
            if _is_credit_stress_bond(item):
                risky.append(item)
                continue

            # Оферты ведёт отдельный советник (offers.py)

            # Сильное дневное падение
            if change is not None and change <= BOND_DROP_PCT:
                risky.append(item)
        elif sec_type == "stock":
            change = _stock_change(item)
            if change is not None and abs(change) >= PORTFOLIO_STOCK_MOVE_PCT:
                risky.append(item)
    return risky


# Эмитент по короткому названию бумаги → как его пишут в новостях. Нужен для сокращений
# («ТЕХЛиз» = «Техно Лизинг») и для слишком общих слов («Система», «Позитив»), которые иначе
# совпадали бы с любой новостью.
_ISSUER_ALIASES: dict[str, list[str]] = {
    "СБЕРБАНК": ["СБЕР"],
    "ГМКНОРНИК": ["НОРНИКЕЛ", "НОРИЛЬСК"],
    "ТЕХЛИЗ": ["ТЕХНО ЛИЗИНГ", "ТЕХНОЛИЗИНГ"],
    "ВТБЛИЗ": ["ВТБ ЛИЗИНГ"],
    "АТОМЭНПР": ["АТОМЭНЕРГОПРОМ"],
    "ГАЗПНФ": ["ГАЗПРОМ НЕФТ"],
    "РУСГИД": ["РУСГИДРО"],
    "ИНАРКТ": ["ИНАРКТИК"],
    "СИСТЕМ": ["АФК СИСТЕМ"],
    "СИСТЕМА": ["АФК СИСТЕМ"],
    "ПОЗИТИВ": ["ГРУППА ПОЗИТИВ", "POSITIVE TECHNOLOGIES"],
    "ИНТЕРРАО": ["ИНТЕР РАО"],
    "КЦ": ["X5", "ИКС 5"],
    "IГЕНЕТИКО": ["ГЕНЕТИКО"],
    "ЕВРХОЛ": ["ЕВРОХОЛДИНГ"],
    "ПОЛИПЛ": ["ПОЛИПЛАСТ"],
    "СЕГЕЖА": ["СЕГЕЖ"],
    "ТОМСКОБЛ": ["ТОМСКОЙ ОБЛАСТ", "ТОМСКАЯ ОБЛАСТ"],
    "О'КЕЙ": ["О'КЕЙ", "ОКЕЙ"],
    "НОВЫЕ": ["НОВЫЕ ТЕХНОЛОГИИ"],
}

# Слишком общие слова: по ним одним эмитента не искать (иначе совпадёт с любой новостью)
_GENERIC_ISSUER_WORDS = {"КАПИТАЛ", "НОВЫЙ", "ГРУППА", "ПАО", "АО", "ОАО", "БАНК", "ЛИЗИНГ"}


def issuer_aliases(name: str | None) -> list[str]:
    """Как эмитент бумаги может называться в новостях. Для ОФЗ — ничего (это не эмитент-компания)."""
    head = re.match(r"[A-Za-zА-Яа-яЁё']+", name or "")
    if not head:
        return []
    key = head.group(0).upper().replace("Ё", "Е")
    if key in _ISSUER_ALIASES:
        return _ISSUER_ALIASES[key]
    if key.startswith("ОФЗ") or key in _GENERIC_ISSUER_WORDS or len(key) < 3:
        return []
    return [key]


def _mentions(alias: str, text: str, words: set[str]) -> bool:
    """Фраза — подстрокой; короткое сокращение (РЖД, МТС) — целым словом; длинное — началом слова."""
    if " " in alias:
        return alias in text
    if len(alias) <= 3:
        return alias in words
    return any(w.startswith(alias) for w in words)


def _match_news(item: dict[str, Any], news: list[dict[str, Any]]) -> list[dict[str, Any]]:
    aliases = issuer_aliases(item.get("name"))
    if not aliases:
        return []
    matched = []
    for n in news:
        text = f" {n.get('title', '')} {n.get('description', '')} ".upper().replace("Ё", "Е")
        words = set(re.findall(r"[A-ZА-Я0-9]+", text))
        if any(_mentions(alias, text, words) for alias in aliases):
            matched.append(n)
    return matched


def _resolve_entry_price(
    ticker_or_isin: str,
    portfolio: list[dict[str, Any]],
    movers: dict[str, list[dict[str, Any]]],
) -> float | None:
    """Ищет текущую цену бумаги в портфеле или в топе MOEX."""
    key = (ticker_or_isin or "").strip().upper()
    # 1. Портфель (по ISIN)
    for item in portfolio:
        if (item.get("isin") or "").upper() == key:
            price = _clean_float(item.get("live_price") or item.get("report_price"))
            if price:
                return price
    # 2. Топ MOEX и аномалии (по secid / isin)
    for bucket in ("top_stocks", "top_bonds", "anomalies"):
        for s in movers.get(bucket, []):
            if (s.get("secid") or "").upper() == key or (s.get("isin") or "").upper() == key:
                price = _clean_float(s.get("price"))
                if price:
                    return price
    return None


def _attach_entry_prices(
    ideas: list[dict[str, Any]],
    portfolio: list[dict[str, Any]],
    movers: dict[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    """Дополняет идеи полем entry_price: из портфеля/топа MOEX, иначе прямым запросом к бирже.
    Без цены входа идею невозможно проверить, поэтому запрашиваем её сразу при создании."""
    for idea in ideas:
        ticker = idea.get("ticker_or_isin")
        if ticker and not idea.get("entry_price"):
            price = _resolve_entry_price(ticker, portfolio, movers)
            if not price:
                try:
                    md = get_market_data(ticker, cached_secid=idea.get("secid"), sec_type=idea.get("sec_type"),
                                         exact_only=True)
                    price = md.get("live_price") if md else None
                except Exception as exc:  # noqa: BLE001
                    print(f"[agent_brain] entry price lookup failed for {ticker}: {exc}")
            if price:
                idea["entry_price"] = price
    return ideas


def _enrich_ideas_meta(
    ideas: list[dict[str, Any]],
    portfolio: list[dict[str, Any]],
    movers: dict[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    """Дополняет идеи названием, ISIN, secid и типом (stock/bond)."""
    portfolio_idx: dict[str, dict[str, Any]] = {}
    for item in portfolio:
        isin = (item.get("isin") or "").upper()
        secid = (item.get("secid") or "").upper()
        if isin:
            portfolio_idx[isin] = item
        if secid:
            portfolio_idx[secid] = item

    mover_idx: dict[str, dict[str, Any]] = {}
    for key in ("top_stocks", "top_bonds"):
        for m in movers.get(key, []):
            secid = (m.get("secid") or "").upper()
            isin = (m.get("isin") or "").upper()
            if secid:
                mover_idx[secid] = m
            if isin:
                mover_idx[isin] = m

    for idea in ideas:
        key = (idea.get("ticker_or_isin") or "").upper()
        if not key:
            continue

        # 1. Портфель
        source = portfolio_idx.get(key)
        # 2. Топ MOEX
        if not source:
            source = mover_idx.get(key)
        # 3. Прямой поиск по ISIN/secid
        if not source and (key.startswith("RU") or key.isalnum()):
            try:
                info = get_security_info(key, exact_only=True)
                if info:
                    # Название — биржевое: имя от модели могло относиться к другой бумаге
                    idea["name"] = info.get("shortname") or info.get("name")
                    source = {
                        "name": info.get("shortname") or info.get("name"),
                        "isin": info.get("isin"),
                        "secid": info.get("secid"),
                        "sec_type": _moex_group_to_type(info.get("group")),
                    }
            except Exception as exc:  # noqa: BLE001
                print(f"[agent_brain] enrich idea failed for {key}: {exc}")

        if not source:
            continue

        if not idea.get("name"):
            idea["name"] = source.get("name")
        if not idea.get("isin"):
            idea["isin"] = source.get("isin")
        if not idea.get("secid"):
            idea["secid"] = source.get("secid")
        if not idea.get("sec_type"):
            idea["sec_type"] = source.get("sec_type")

    # Дополнительно: если secid всё ещё не заполнен, но есть ISIN — ищем secid
    for idea in ideas:
        if idea.get("secid"):
            continue
        key = (idea.get("isin") or idea.get("ticker_or_isin") or "").upper()
        if not key:
            continue
        try:
            info = get_security_info(key, exact_only=True)
            if info and info.get("secid"):
                idea["secid"] = info["secid"]
                if not idea.get("name"):
                    idea["name"] = info.get("shortname") or info.get("name")
                if not idea.get("isin"):
                    idea["isin"] = info.get("isin")
                if not idea.get("sec_type"):
                    idea["sec_type"] = _moex_group_to_type(info.get("group"))
        except Exception as exc:  # noqa: BLE001
            print(f"[agent_brain] secid lookup failed for {key}: {exc}")

    return ideas


def _idea_instrument_exists(idea: dict[str, Any], movers: dict[str, list[dict[str, Any]]]) -> bool:
    """Проверяет, есть ли инструмент идеи в данных movers."""
    key = (idea.get("isin") or idea.get("ticker_or_isin") or "").upper()
    secid = (idea.get("secid") or "").upper()
    for bucket in ("top_stocks", "top_bonds", "anomalies"):
        for m in movers.get(bucket, []):
            if key and key == (m.get("isin") or "").upper():
                return True
            if secid and secid == (m.get("secid") or "").upper():
                return True
            if key and key == (m.get("secid") or "").upper():
                return True
    return False


def _merge_advice(
    llm_advice: list[dict[str, Any]],
    fallback_advice: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Объединяет советы LLM и fallback, приоритет отдаётся fallback для критических рисков (оферта, дефолт)."""
    merged = list(llm_advice)
    seen_isin = {
        (a.get("isin") or a.get("ticker_or_isin") or "").upper()
        for a in merged
    }
    for fb in fallback_advice:
        isin = (fb.get("isin") or fb.get("ticker_or_isin") or "").upper()
        action = (fb.get("action") or "").upper()
        is_offer = "ОФЕРТ" in action or "OFFER" in action
        is_critical = any(k in action for k in ("ПРОДАТЬ", "ЗАМЕНИТЬ", "СОКРАТИТЬ", "СТРЕСС", "ДЕФОЛТ"))
        if isin in seen_isin:
            # Если fallback находит оферту/критический риск — заменяем более мягкий LLM-совет
            if is_offer or is_critical:
                for i, existing in enumerate(merged):
                    if (existing.get("isin") or existing.get("ticker_or_isin") or "").upper() == isin:
                        merged[i] = fb
                        break
            continue
        merged.append(fb)
        seen_isin.add(isin)
    return merged


def _moex_group_to_type(group: str | None) -> str:
    if group in ("stock_bonds", "stock_gsecs"):
        return "bond"
    return "stock"


def _build_health_prompt(
    portfolio: list[dict[str, Any]],
    risky: list[dict[str, Any]],
    news_matches: list[dict[str, Any]],
    movers: dict[str, list[dict[str, Any]]],
) -> str:
    ratings = db.get_ratings()
    lines = [
        "Проанализируй портфель пользователя и дай 0–5 коротких, простых советов.",
        "Если существенных проблем нет, верни пустой массив [] — это нормальный и предпочтительный ответ.",
        "Советуй действие только при конкретной причине, учитывая издержки сделки и вариант «оставить как есть».",
        "Каждый совет — конкретное действие: продать/сократить/заменить бумагу или присмотреться к продаже на пике.",
        "Ответ строго JSON-массив объектов с полями: action, name, ticker_or_isin, reason, horizon, horizon_days, probability.",
        "Важно:",
        "- облигации с ценой < 25% (случившиеся дефолты) — НЕ предлагай продавать;",
        "- надежные дисконтные облигации 1-го эшелона (Газпром нефть, Сбер, РЖД, Атом и др.) с ценой < 80% — НЕ считай проблемными;",
        "- исключи ОФЗ из правила < 80%.",
        "",
        "=== Портфель (ключевые позиции) ===",
    ]
    # В промпт передаём ВСЕ акции, ВСЕ рисковые позиции и топ-15 крупнейших по стоимости облигаций,
    # чтобы LLM видел и акции пользователя, и облигации.
    stocks = [p for p in portfolio if p.get("sec_type") == "stock"]
    bonds_sorted = sorted(
        [p for p in portfolio if p.get("sec_type") in ("bond", "eurobond")],
        key=lambda x: (_clean_float(x.get("value_rub")) or 0.0),
        reverse=True,
    )
    risky_isins = {(r.get("isin") or "").upper() for r in risky}
    key_isins = set()

    prompt_portfolio: list[dict[str, Any]] = []
    prompt_portfolio.extend(stocks)
    prompt_portfolio.extend(risky)
    prompt_portfolio.extend(bonds_sorted[:15])

    for p in prompt_portfolio:
        isin = (p.get("isin") or "").upper()
        if isin in key_isins and isin:
            continue
        key_isins.add(isin)
        lines.append(
            f"- {p.get('name')} ({p.get('isin')}), тип={p.get('sec_type')}, "
            f"цена={p.get('live_price') or p.get('report_price')}, "
            f"изм_дня={p.get('price_change_pct')}, "
            f"ytm={p.get('ytm')}%, offer_date={p.get('offer_date')}, "
            f"currency={p.get('faceunit') or p.get('currency')}, "
            f"рейтинг={(ratings.get(p.get('isin')) or {}).get('rating') or 'нет данных'}, "
            f"оборот_в_день_руб={(ratings.get(p.get('isin')) or {}).get('avg_turnover_rub')}"
        )
    lines.append("\n=== Проблемные/сильно подросшие позиции ===")
    for p in risky:
        lines.append(
            f"- {p.get('name')} ({p.get('isin')}), цена={p.get('live_price') or p.get('report_price')}, "
            f"изм_дня={p.get('price_change_pct')}"
        )
    lines.append("\n=== Новости по эмитентам портфеля ===")
    for number, m in enumerate(news_matches[:10], 1):
        lines.append(f"{number}. {m['item_name']} | {m['news']['title']} ({m['news']['source']})")
    lines.append("\n=== Топ движения рынка (акции) ===")
    for s in movers.get("top_stocks", [])[:10]:
        lines.append(f"- {s['name']} ({s['secid']}): {s['price_change_pct']}%")
    # Дела эмитентов: история компании, чтобы советы не противоречили известному прошлому (с 2026-11-09)
    cases = dossier.prompt_block(risky + stocks)
    if cases:
        lines.append("\n=== Дела эмитентов (история компании из данных агента; только для проверки, не повод для прогноза) ===")
        lines.extend(cases)
    import scout  # здесь, а не наверху: scout сам импортирует agent_brain

    found = scout.prompt_lines()
    if found:
        lines.append("\n=== Разведка по эмитентам портфеля (поиск в интернете за неделю) ===")
        lines.extend(found)
    lines.append("\n=== Что агент знает о своих сигналах (проверено на истории MOEX и вживую) ===")
    lines.extend(learning.knowledge_for_prompt("llm_portfolio"))
    lines.append("\nСоставь советы только по портфелю пользователя. Опирайся на статистику сигналов: не советуй действий по логике, которая не обыгрывает индекс.")
    return "\n".join(lines)


def _fallback_health(
    portfolio: list[dict[str, Any]],
    risky: list[dict[str, Any]],
    news: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Детерминированный аналитический разбор, если LLM недоступен."""
    ideas: list[dict[str, Any]] = []
    for item in risky:
        sec_type = item.get("sec_type")
        name = item.get("name", "")
        isin = item.get("isin", "")
        price = _bond_price(item)
        change = _stock_change(item)
        matched = _match_news(item, news)
        news_hint = ""
        if matched:
            # одинаковые заголовки (два раскрытия «Выплаченные доход») не повторяем
            titles = list(dict.fromkeys(n["title"][:90] for n in matched))
            news_hint = "Фон: " + "; ".join(titles[:2])

        if sec_type in ("bond", "eurobond"):
            if price is not None and price < DEFAULT_PRICE_MIN:
                # Глубокий дефолт: продавать за копейки нет смысла
                continue
            if _is_credit_stress_bond(item):
                signal_type = "bond_credit_stress"
                ytm = _clean_float(item.get("ytm"))
                # Проверка на истории 2026-11-11 (docs/results/bond-default-results.md, 5008 выпусков): такая тревога
                # приходит в среднем за 4 месяца до дефолта, но около 19 из 20 проходят сами. Поэтому это повод
                # присмотреться, а не команда «продай». В действии остаётся слово «продать»: на нём держатся
                # кнопки «Продал / Оставить» на сайте (db.record_decision, templates/index.html direction)
                action = "👀 Присмотреться: продать или оставить"
                fear = (
                    f"Цена упала до {price:.0f}% от номинала, рынок требует {ytm:.0f}% годовых — "
                    f"рынок сомневается, что компания вернёт долг."
                    if ytm is not None
                    else f"Цена упала до {price:.0f}% от номинала — рынок сомневается, что компания вернёт долг."
                )
                reason = f"{fear} {news_hint}".strip()  # «что делать» дописывает plain_text.STRESS_TODO
                horizon = "1–2 недели"
            else:
                if change is not None and change <= BOND_DROP_PCT:
                    signal_type = "bond_daily_drop"
                    action = "⚠️ Внимание"
                    reason = f"Резкое дневное падение {change:.2f}%. {news_hint}".strip()
                    horizon = "1–3 дня"
                else:
                    continue
        else:
            if change is not None and change >= PORTFOLIO_STOCK_MOVE_PCT:
                signal_type = "stock_peak"
                action = "📈 Присмотреться к продаже на пике"
                reason = f"Есть сильный рост (+{change:.2f}% за день) — можно присмотреться к продаже на пике. {news_hint}".strip()
                horizon = "1–2 недели"
            elif change is not None and change <= -PORTFOLIO_STOCK_MOVE_PCT:
                signal_type = "stock_drop_watch"
                # 2026-11-09 (решение пользователя после панели 10 моделей): совет «усреднять» противоречил
                # проверке на истории — после плохих новостей падение часто продолжается
                action = "👀 Наблюдать"
                reason = (
                    f"Акция сильно упала ({change:.2f}% за день). Сразу докупать не стоит: по проверке на истории "
                    "после плохих новостей падение часто продолжается. Ничего делать не нужно, если не было своей причины. "
                    f"{news_hint}"
                ).strip()
                horizon = "1–2 недели"
            else:
                continue

        ideas.append({
            "action": action,
            "name": name,
            "ticker_or_isin": isin,
            "isin": isin,
            "secid": item.get("secid"),
            "sec_type": sec_type,
            "reason": reason,
            "horizon": horizon,
            "signal_type": signal_type,
            "source_type": "portfolio_alert",
        })
    return ideas


def _dividend_note(idea: dict[str, Any], today: date | None = None) -> str:
    """Что с дивидендами за срок шорта: если отсечка попадёт в этот срок, дивиденд спишут с шортиста."""
    today = today or date.today()
    days = idea.get("horizon_days") or learning.parse_horizon_days(idea.get("horizon")) or 20
    until = today + timedelta(days=round(days * 7 / 5) + 1)
    answer = _call_llm_json(
        "Ты — аналитик рынка акций РФ. Ищи в интернете и отвечай строго JSON.",
        f"Акция: {idea.get('name')} ({idea.get('ticker_or_isin')}). Есть ли дата закрытия реестра по дивидендам "
        f"(отсечка) с {today.isoformat()} по {until.isoformat()}? Учитывай рекомендации совета директоров и решения "
        'собраний. Ответ: {"status": "confirmed|expected|none", "record_date": "YYYY-MM-DD или null", '
        '"dividend_rub": число на акцию или null}. confirmed — дата объявлена, expected — только ожидается.',
        providers.PERPLEXITY_SEARCH_EFFORT,
        provider=providers.PERPLEXITY,
        temperature=0.0,
    )
    if not isinstance(answer, dict) or answer.get("status") not in ("confirmed", "expected", "none"):
        return "⚠️ Дивиденды за срок шорта проверить не удалось — посмотрите дату отсечки сами."
    try:
        record = date.fromisoformat(str(answer.get("record_date"))[:10])
    except ValueError:
        record = None
    if answer["status"] == "none" or (record and not today <= record <= until):
        return f"Дивиденды: отсечек до {until.strftime('%d.%m')} не найдено."
    when = record.strftime("%d.%m") if record else "в срок шорта"
    amount = _clean_float(answer.get("dividend_rub"))
    size = f" Это примерно {amount:g} ₽ на акцию." if amount else ""
    word = "назначена" if answer["status"] == "confirmed" else "ожидается"
    return f"⚠️ Дивиденды: отсечка {word} {when}. Если держать шорт через эту дату, дивиденд спишут с вас.{size}"


# Простой язык в reason (пользователь 11.11: карточки должны быть понятны начинающему)
PLAIN_REASON = ("Поле reason пиши для начинающего инвестора: 2–3 коротких предложения простыми словами — что "
                "происходит и почему бумага должна обогнать (или отстать от) рынок. Без профессиональных терминов "
                "(дюрация, кривая доходности, дисконтирование, YTM, второй порядок, эшелон) и без ссылок на номера "
                "новостей — номера только в news_refs.")


_CRITIC_SYSTEM = (
    "Ты проверяешь совет инвестиционного ассистента перед показом частному инвестору. Ищи только конкретные "
    "ошибки: совет противоречит приведённым фактам, сравнивает несравнимое (например, доходности в разных "
    "валютах), опирается на цену последней сделки при малом обороте, выводит причину из случайного совпадения. "
    "Обычная неопределённость рынка ошибкой не считается: не отклоняй совет только за то, что будущее неизвестно. "
    "В фактах может быть «дело_эмитента» — короткая история компании (дивиденды, цена, раскрытия, новости). "
    "Используй его только чтобы найти противоречие совета с этой историей, а не как повод для прогноза. "
    "Советов может быть несколько — проверяй каждый отдельно, по его собственным фактам. "
    'Ответь строго JSON-массивом, по объекту на каждый совет в том же порядке: '
    '[{"n": номер совета, "verdict": "ok" или "flawed", "flaw": "в чём ошибка, одной фразой, или пустая строка"}].'
)


def _critic_facts(idea: dict[str, Any], portfolio: list[dict[str, Any]]) -> dict[str, Any]:
    """Проверенные данные о бумаге: у проверяющего должны быть факты, а не только текст совета."""
    key = (idea.get("isin") or idea.get("ticker_or_isin") or "").upper()
    # Совет по акции нейросеть может назвать тикером (SBER), а не ISIN — ищем по обоим
    item = next((p for p in portfolio if key and key in ((p.get("isin") or "").upper(), (p.get("secid") or "").upper())), None)
    if not item:
        try:
            item = get_market_data(key, cached_secid=idea.get("secid"), sec_type=idea.get("sec_type")) or {}
        except Exception as exc:  # noqa: BLE001
            print(f"[agent_brain] critic facts failed for {key}: {exc}")
            item = {}
    known = db.get_ratings().get(item.get("isin") or key) or {}
    return {
        "в_портфеле": bool(item.get("quantity")),
        "валюта": item.get("faceunit") or item.get("currency"),
        "цена": item.get("live_price") or item.get("report_price"),
        "изменение_за_день_%": item.get("price_change_pct"),
        "доходность_к_погашению_%": item.get("ytm"),
        "дюрация_дней": item.get("duration_days"),
        "дата_оферты": item.get("offer_date"),
        "рейтинг": known.get("rating"),
        "средний_оборот_в_день_руб": known.get("avg_turnover_rub"),
        # Без прошлых идей агента: его прошлый промах — не факт о компании и не повод отклонять новую идею
        "дело_эмитента": dossier.build({**item, "name": item.get("name") or idea.get("name"),
                                        "isin": item.get("isin") or idea.get("isin"),
                                        "secid": item.get("secid") or idea.get("secid"),
                                        "sec_type": item.get("sec_type") or idea.get("sec_type"),
                                        "price": item.get("live_price") or item.get("price") or idea.get("entry_price")},
                                       parts=tuple(p for p in dossier.ALL_PARTS if p != "ideas")),
    }


def _second_check(
    ideas: list[dict[str, Any]], portfolio: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Другой взгляд перед показом: (прошли, отклонены). Отклонённые проверяются тихо — так со временем
    видно, по делу ли проверка. Если проверяющий не ответил, совет НЕ показываем: непроверенное уходит в тихую проверку."""
    passed: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    if not ideas:
        return passed, rejected
    # Все советы одним запросом (2026-11-09, экономия): длинная инструкция и вызов Pro — один раз на пачку
    batch = [
        {"n": n, "совет": {k: idea.get(k) for k in ("action", "name", "ticker_or_isin", "horizon", "target", "reason", "probability")},
         "факты": _critic_facts(idea, portfolio)}
        for n, idea in enumerate(ideas, 1)
    ]
    raw = _call_llm_json(_CRITIC_SYSTEM, json.dumps(batch, ensure_ascii=False, default=str), MODEL_PRO, temperature=0.0)
    if isinstance(raw, dict):
        raw = [raw] if len(ideas) == 1 else []
    by_n: dict[int, Any] = {}
    for item in raw if isinstance(raw, list) else []:
        try:
            by_n[int(item.get("n"))] = item
        except (AttributeError, TypeError, ValueError):
            continue
    if len(ideas) == 1 and not by_n and isinstance(raw, list) and len(raw) == 1 and isinstance(raw[0], dict):
        by_n[1] = raw[0]  # один совет — модель могла не написать номер
    for n, idea in enumerate(ideas, 1):
        answer = by_n.get(n)
        if isinstance(answer, dict) and answer.get("verdict") == "flawed":
            idea["reason"] = f"{idea.get('reason') or ''} Проверка отклонила: {answer.get('flaw') or 'без пояснения'}".strip()
            print(f"[agent_brain] второй взгляд отклонил {idea.get('ticker_or_isin')}: {answer.get('flaw')}")
            rejected.append(idea)
        elif isinstance(answer, dict) and answer.get("verdict") == "ok":
            passed.append(idea)
        else:
            # Критик промолчал или ответил мусором — пользователю без проверки не показываем
            idea["reason"] = f"{idea.get('reason') or ''} Проверка не ответила.".strip()
            rejected.append(idea)
    return passed, rejected


def _liquidity_note(idea: dict[str, Any]) -> str | None:
    """Совет продать облигацию с малым оборотом: цена на экране может быть недостижима."""
    key = (idea.get("isin") or idea.get("ticker_or_isin") or "").upper()
    turnover = (db.get_ratings().get(key) or {}).get("avg_turnover_rub")
    if turnover is None or turnover >= LOW_TURNOVER_RUB or learning.direction_from_action(idea.get("action")) >= 0:
        return None
    amount = f"{turnover:,.0f}".replace(",", " ")
    return (
        f"⚠️ Бумага торгуется мало: в среднем {amount} ₽ в день. "
        "Продать по цене на экране может не получиться, смотрите стакан."
    )


def is_foreign_currency(item: dict[str, Any]) -> bool:
    """Бумага в юанях или долларах: её доходность нельзя сравнивать с рублёвой."""
    currency = (item.get("faceunit") or item.get("currency") or "RUB").upper()
    return currency not in ("RUB", "RUR", "SUR")


def _drop_currency_swaps(advice: list[dict[str, Any]], portfolio: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Убирает советы «продать/заменить» валютные облигации: низкая доходность в юанях или долларах —
    не повод менять их на рублёвые. Настоящие проблемы эмитента ловят разведка и кредитный стресс."""
    currency_isins = {
        (code or "").upper()
        for p in portfolio
        if p.get("sec_type") in ("bond", "eurobond") and is_foreign_currency(p)
        for code in (p.get("isin"), p.get("secid"))
        if code
    }
    return [
        a for a in advice
        if not ((a.get("ticker_or_isin") or "").upper() in currency_isins
                and learning.direction_from_action(a.get("action")) < 0)
    ]


def _save_quiet_advice(
    advice: list[dict[str, Any]],
    portfolio: list[dict[str, Any]],
    movers: dict[str, list[dict[str, Any]]],
) -> None:
    """Сохраняет неуверенные советы нейросети по портфелю как тихие гипотезы."""
    by_isin = {(p.get("isin") or "").upper(): p for p in portfolio}
    for idea in advice:
        item = by_isin.get((idea.get("ticker_or_isin") or "").upper(), {})
        idea.update(
            isin=item.get("isin") or idea.get("ticker_or_isin"),
            secid=item.get("secid"),
            sec_type=item.get("sec_type"),
            name=idea.get("name") or item.get("name"),
        )
    advice = _enrich_ideas_meta(advice, portfolio, movers)
    # Без типа бумаги журнал оценил бы облигацию как акцию против IMOEX (аудит 2026-11-08)
    advice = [a for a in advice if a.get("secid") and a.get("sec_type")]
    _save_all(_attach_entry_prices(advice, portfolio, movers), "shadow_hypothesis")


_HEALTH_SYSTEM = (
        "Ты — практичный инвестиционный ассистент для частного инвестора РФ. "
        "Отвечай строго JSON-массивом объектов. Поля: action, name, ticker_or_isin, reason, horizon, "
        "horizon_days (срок в торговых днях: 5, 10, 20 или 60), "
        "news_refs (массив номеров новостей, на которых основан совет; если таких нет — пустой массив), "
        "probability (вероятность от 0 до 1, что совет окажется верным относительно индекса за этот срок; "
        "будь честен — твои вероятности будут проверены по факту). "
        "Совет должен быть коротким, понятным и конкретным (что сделать и почему). "
        f"{PLAIN_REASON} "
        "Не давай общих рекомендаций — опирайся на данные портфеля. "
        "Если существенных проблем нет, верни пустой массив [] — это нормальный ответ; не выдумывай советы ради количества. "
        "Учитывай статистику сигналов агента — она проверена на реальных котировках. "
        "Доходность бумаг с currency или faceunit не в рублях (CNY, USD) указана в этой валюте: "
        "не сравнивай её с рублёвыми доходностями и не советуй заменять такие бумаги из-за низкой доходности."
)


def _portfolio_context() -> tuple[list[dict[str, Any]], dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Портфель, движения рынка, новости и новости по эмитентам портфеля — общие данные для разбора."""
    portfolio = db.get_portfolio()
    movers = fetch_market_movers() if llm_portfolio_enabled() else {}
    # Для поиска новостей по эмитентам берём весь свежий пул, а не только топ для промпта
    news = fetch_russian_market_news(limit=200)
    risky = _find_risky_items(portfolio)
    news_matches = []
    for item in portfolio:
        matched = _match_news(item, news)
        for n in matched[:2]:
            news_matches.append({"item_name": item.get("name"), "news": n})

    return portfolio, movers, news, risky, news_matches


LLM_PORTFOLIO_ENABLED = False


def llm_portfolio_enabled() -> bool:
    """Генерация советов нейросети по портфелю (`llm_portfolio`) выключена по умолчанию (этап C1-Б)."""
    if LLM_PORTFOLIO_ENABLED:
        return True
    return (os.getenv("LLM_PORTFOLIO_ENABLED") or "").strip().lower() in {"1", "true", "yes", "on"}


def analyze_portfolio_health() -> dict[str, Any]:
    """
    Анализирует портфель: жёсткие детерминированные проверки (+ опционально LLM при LLM_PORTFOLIO_ENABLED).
    Возвращает словарь с advice (список идей), risky_items и news_matches.
    Каждая идея дополнена entry_price, если цена найдена в портфеле или MOEX.
    """
    portfolio, movers, news, risky, news_matches = _portfolio_context()
    # Вечером нейросеть зовём, только если с прошлого разбора сегодня что-то поменялось: состав портфеля,
    # список рискованных бумаг или новости по эмитентам (2026-11-09, экономия). Жёсткие проверки ниже — всегда
    if llm_portfolio_enabled():
        sig = json.dumps([
            sorted((str(p.get("isin") or p.get("secid")), p.get("quantity")) for p in portfolio),
            sorted(str(r.get("isin") or r.get("name")) for r in risky),
            sorted(news_key(m["news"].get("title")) for m in news_matches),
        ], ensure_ascii=False, default=str)
        today_ekb = _llm_day()
        unchanged = db.get_state("health_llm_sig") == {"day": today_ekb, "sig": sig}
        if unchanged:
            print("[agent_brain] разбор портфеля: с утра ничего не поменялось — нейросеть не зовём")
    else:
        sig = ""
        today_ekb = ""
        unchanged = True
    if llm_portfolio_enabled() and _llm_available() and not unchanged:
        user = _build_health_prompt(portfolio, risky, news_matches, movers)
        advice = _call_llm_json(_HEALTH_SYSTEM, user, MODEL_FLASH, temperature=0.2)
        if isinstance(advice, list):
            db.set_state("health_llm_sig", {"day": today_ekb, "sig": sig})
            _link_news(advice, [m["news"] for m in news_matches[:10]])
            advice = _drop_currency_swaps([a for a in advice if isinstance(a, dict)], portfolio)
            for idea in advice:
                idea["source_type"] = "portfolio_alert"
                idea["signal_type"] = "llm_portfolio"
            if not learning.breaker_status("llm_portfolio")["paused"] and learning.portfolio_advice_proven():
                # Неуверенные советы не показываем, но проверяем тихо — так агент узнаёт, можно ли верить нейросети
                confident, rejected = _second_check([a for a in advice if learning.is_confident(a)], portfolio)
                _save_quiet_advice([a for a in advice if not learning.is_confident(a)] + rejected, portfolio, movers)
                advice = confident
                for idea in advice:
                    note = _liquidity_note(idea)
                    if note:
                        idea["reason"] = f"{idea.get('reason') or ''} {note}".strip()
            else:
                # Пока живые итоги не доказали пользу, все советы нейросети — только в тихий журнал
                # (без платного второго взгляда). На сайт и в Telegram идут лишь жёсткие проверки ниже.
                _save_quiet_advice(advice, portfolio, movers)
                advice = []
        else:
            advice = None
    else:
        advice = None

    # ВСЕГДА добавляем детерминированную проверку критических рисков, даже если LLM что-то вернул
    fallback = _fallback_health(portfolio, risky, news)
    if not advice:
        advice = fallback
    else:
        advice = _merge_advice(advice, fallback)

    advice = _attach_entry_prices(advice, portfolio, movers)

    return {
        "advice": advice,
        "risky_items": risky,
        "news_matches": news_matches,
    }


def analyze_geopolitical_context() -> dict[str, Any]:
    """Геополитический и макро-срез для двухфазного анализа. Оценку нейросетью пользователь отключил
    (2026-11-09: платный вызов без доказанной пользы), поэтому summary всегда «нет оценки»; макро и заголовки остаются."""
    geo = fetch_geopolitics_and_macro(limit=25)
    geo_news = geo.get("news", [])
    macro = geo.get("macro", {})

    context: dict[str, Any] = {"summary": "нет оценки"}
    context["news"] = geo_news
    context["macro"] = macro
    return context


# ---------------------------------------------------------------------------
# Генерация идей рынка
# ---------------------------------------------------------------------------


def _build_market_prompt(
    recent_tickers: list[str],
    movers: dict[str, list[dict[str, Any]]],
    news: list[dict[str, Any]],
    portfolio: list[dict[str, Any]],
    geo_context: dict[str, Any],
) -> str:
    # Правила, формат ответа и срок — в системной инструкции generate_market_ideas; здесь только данные
    # (2026-11-09: повтор правил убран по итогам панели «где сэкономить»)
    lines = [
        "Данные для идей. Корпоративные облигации — рейтинг не ниже А-. "
        "probability — вероятность обыграть индекс за horizon_days после издержек; 0.5 — «как монетка».",
        "",
        f"=== Уже отправленные тикеры (за 30 дней) ===\n{recent_tickers}",
        "\n=== Геополитический и макро-срез ===",
        f"Оценка внешнего фона: {geo_context.get('summary', 'нет данных')}",
        f"Макро-снимок: USD/RUB={geo_context.get('macro', {}).get('usdrub')}, CNY/RUB={geo_context.get('macro', {}).get('cnyrub')}, IMOEX={(geo_context.get('macro', {}).get('imoex_change_pct') or 0.0):+.2f}%",
        "\n=== Аномалии рынка (бумаги против индекса / с повышенным оборотом) ===",
    ]
    for a in movers.get("anomalies", [])[:10]:
        signal = "против индекса" if a.get("signal") == "against_index" else "высокий оборот"
        lines.append(
            f"- {a['name']} ({a['isin']}): {a['price_change_pct']:+.2f}%, индекс {a.get('index_change_pct', 0):+.2f}%, "
            f"объём {a.get('volume_rub', 0):,.0f} ₽ — {signal}"
        )
    lines.append("\n=== Топ-ликвидные акции (TQBR) ===")
    for s in movers.get("top_stocks", []):
        lines.append(
            f"- {s['name']} ({s['isin']}): цена={s['price']}, "
            f"изм={s['price_change_pct']}%, объём={s['volume_rub']}"
        )
    lines.append("\n=== Топ-ликвидные ОФЗ (TQOB, без оферты) ===")
    for b in movers.get("top_bonds", []):
        lines.append(
            f"- {b['name']} ({b['isin']}): цена={b['price']}%, "
            f"купон={b['coupon_percent']}%, доходность={b['yield_pct']}%, объём={b['volume_rub']}"
        )
    lines.append("\n=== Свежие новости (понемногу из каждого источника) ===")
    shown_news = _market_prompt_news(news, geo_context)
    fresh_count = len(news[:15])
    for number, n in enumerate(shown_news[:fresh_count], 1):
        lines.append(f"{number}. {_news_line(n)}")
    lines.append("\n=== Геополитика / макро / сырьё ===")
    for number, n in enumerate(shown_news[fresh_count:], fresh_count + 1):
        lines.append(f"{number}. [{n['source']}] {n['title']}")
    lines.append("\n=== Портфель пользователя (кратко) ===")
    for p in portfolio[:15]:
        lines.append(f"- {p.get('name')} ({p.get('isin')}) {p.get('sec_type')}")
    lines.append("\n=== Что агент знает о своих сигналах (проверено на истории MOEX и вживую) ===")
    lines.extend(learning.knowledge_for_prompt("llm_market"))
    lines.append(
        "\nОпирайся на эту статистику: не предлагай идеи по логике сигналов, которые не обыгрывают индекс. "
        "Учитывай геополитику и макро."
    )
    return "\n".join(lines)


def _market_prompt_news(news: list[dict[str, Any]], geo_context: dict[str, Any]) -> list[dict[str, Any]]:
    """Новости в том порядке и с теми номерами, под которыми их видит нейросеть."""
    return news[:15] + geo_context.get("news", [])[:10]


def _link_news(ideas: list[Any], shown: list[dict[str, Any]]) -> None:
    """Заменяет номера новостей в идее на ключи: по ним идея найдёт анкеты своих новостей."""
    for idea in ideas:
        if not isinstance(idea, dict):
            continue
        keys: list[str] = []
        raw = idea.get("news_refs")
        for ref in raw if isinstance(raw, list) else []:
            try:
                number = int(ref)
            except (TypeError, ValueError):
                continue
            if 1 <= number <= len(shown):
                key = news_key(shown[number - 1].get("title"))
                if key not in keys:
                    keys.append(key)
        idea["news_refs"] = json.dumps(keys, ensure_ascii=False) if keys else None


def _news_line(n: dict[str, Any]) -> str:
    """Новость для промпта: источник, заголовок и начало текста (если оно что-то добавляет)."""
    desc = re.sub(r"<[^>]+>", " ", n.get("description") or "")
    desc = " ".join(desc.split())[:160]
    line = f"[{n['source']}] {n['title']}"
    return f"{line} — {desc}" if desc and not desc.startswith(n["title"][:40]) else line


def _rule_based_market_ideas(movers: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """Кандидаты по формализованным сигналам. Ровно эти условия проверяются на истории MOEX."""
    ideas: list[dict[str, Any]] = []

    for s in movers.get("top_stocks", []):
        change = s.get("price_change_pct")
        if change is None or not is_first_echelon(s.get("name", "")):
            continue
        base = {
            "ticker_or_isin": s.get("isin") or s["secid"],
            "name": s["name"],
            "isin": s.get("isin"),
            "secid": s.get("secid"),
            "sec_type": "stock",
            "entry_price": s.get("price"),
        }
        if change >= SPIKE_PCT:
            ideas.append({
                **base,
                "signal_type": "stock_spike_short",
                "action": "🔴 ШОРТ / ПРОДАТЬ",
                "horizon": "1–2 недели",
                "target": f"зафиксировать при {round(s['price'] * 0.97, 2)} или ниже",
                "reason": (
                    f"Ликвидная акция 1-го эшелона подросла на {change:.2f}% за день, "
                    "выглядит перекупленной на фоне рынка."
                ),
            })
        elif change <= DIP_PCT:
            ideas.append({
                **base,
                "signal_type": "stock_dip_buy",
                "action": "🟢 КУПИТЬ",
                "horizon": "2–4 недели",
                "target": f"краткосрочный отскок к {round(s['price'] * 1.03, 2)}",
                "reason": (
                    f"Надёжная акция 1-го эшелона упала на {abs(change):.2f}% — "
                    "возможна краткосрочная коррекция."
                ),
            })

    # Самая ликвидная ОФЗ без оферты с достаточной доходностью
    for b in movers.get("top_bonds", []):
        yld = b.get("yield_pct")
        if yld is None or yld < OFZ_MIN_YIELD:
            continue
        ideas.append({
            "ticker_or_isin": b.get("isin") or b["secid"],
            "name": b["name"],
            "isin": b.get("isin"),
            "secid": b.get("secid"),
            "sec_type": "bond",
            "entry_price": b.get("price"),
            "signal_type": "ofz_yield_buy",
            "action": "🟢 КУПИТЬ",
            "horizon": "до 3–6 месяцев",
            "target": f"доходность к погашению ~{yld:.2f}%",
            "reason": (
                f"Ликвидный ОФЗ без оферты с доходностью {yld:.2f}% — понятный защитный актив "
                "для неквалифицированного инвестора."
            ),
        })
        break

    return ideas


def _instrument_key(idea: dict[str, Any]) -> str:
    return (idea.get("isin") or idea.get("ticker_or_isin") or "").upper()


def _validate_ideas(
    ideas: list[dict[str, Any]],
    portfolio: list[dict[str, Any]],
    movers: dict[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    """Дополняет идеи метаданными и ценой входа; отбрасывает несуществующие бумаги и облигации с офертой."""
    # Сначала метаданные (secid, тип), затем цена входа — так прямой запрос к MOEX идёт на правильный рынок
    ideas = _enrich_ideas_meta(ideas, portfolio, movers)
    ideas = _attach_entry_prices(ideas, portfolio, movers)
    valid: list[dict[str, Any]] = []
    for idea in ideas:
        if idea.get("sec_type") in ("bond", "eurobond"):
            # у идей нет offer_date: берём из портфеля, иначе один запрос к бирже; сбой проверки — идею отбрасываем
            # (консилиум 17.11: не знаем, есть ли оферта — не предлагаем бумагу)
            offer = idea.get("offer_date")
            check_failed = False
            if not offer:
                key = (idea.get("isin") or idea.get("ticker_or_isin") or "").upper()
                for p in portfolio:
                    if key and key in ((p.get("isin") or "").upper(), (p.get("secid") or "").upper()):
                        offer = p.get("offer_date")
                        break
                else:
                    try:
                        md = get_market_data(idea.get("ticker_or_isin", ""), cached_secid=idea.get("secid"),
                                             sec_type=idea.get("sec_type"), exact_only=True)
                        offer = (md or {}).get("offer_date")
                    except Exception as exc:  # noqa: BLE001
                        print(f"[agent_brain] offer date lookup failed: {exc}")
                        check_failed = True
            if check_failed:
                print(f"[agent_brain] idea rejected: offer check failed {_instrument_key(idea)}")
                continue
            # Даты оферт на Мосбирже заданы по биржевому календарю (МСК), отдельно от денежного дня ЕКБ.
            if offer and str(offer)[:10] >= datetime.now(_MARKET_TZ).date().isoformat():
                print(f"[agent_brain] idea rejected: bond with offer {offer} {_instrument_key(idea)}")
                continue
        if not _idea_instrument_exists(idea, movers):
            md = None
            try:
                md = get_market_data(idea.get("ticker_or_isin", ""), exact_only=True)
            except Exception:  # noqa: BLE001
                pass
            if not md:
                print(f"[agent_brain] idea rejected: instrument not found {_instrument_key(idea)}")
                continue
        valid.append(idea)
    return valid


def _save_all(ideas: list[dict[str, Any]], source_type: str) -> list[dict[str, Any]]:
    saved: list[dict[str, Any]] = []
    for idea in ideas:
        try:
            learning.save_idea(idea, source_type)
            saved.append(idea)
        except Exception as exc:  # noqa: BLE001
            print(f"[agent_brain] save {source_type} failed: {exc}")
    return saved


# Способ поиска косвенных связей — общий для идей и анкет новостей. Без него Flash находил почти только
# «Ближний Восток → нефть → нефтяники», а такое рынок учитывает первым
INDIRECT_GUIDE = (
    "Как искать косвенную связь: 1) что изменилось в мире — цена, спрос, предложение, запрет, маршрут, ставка, курс; "
    "2) кому это меняет выручку или издержки, кроме главного героя новости: поставщикам, покупателям, конкурентам, "
    "производителям заменителей, перевозчикам, кредиторам; 3) есть ли такая компания на Мосбирже и заметна ли для нее "
    "эта часть бизнеса. Примеры, чтобы понять способ (компании подбирай сам под конкретную новость): "
    "засуха или вредители в крупных зерновых странах → зерно дороже → у фермеров больше денег на удобрения → "
    "производители удобрений выигрывают, но медленно, через сезон; крупный взлом банка или госсервиса в России → "
    "компании больше тратят на защиту → выигрывают российские разработчики кибербезопасности (взлом за рубежом "
    "их выручку почти не меняет); удары по танкерам и проливам → фрахт дороже → выигрывают танкерные перевозчики, "
    "а удары по российским портам бьют по их операторам; газ в Азии дороже → выигрывают экспортеры СПГ; "
    "иностранные пошлины на российский металл → теряют экспортеры металла, а российские пошлины на импорт → "
    "выигрывают местные производители. Курс рубля и цена нефти — общий фон для всех: не записывай экспортеров "
    "или нефтяников на каждую новость о курсе или нефти, рынок учитывает это первым — ищи следующее звено. "
    "Ищи и тех, кто выигрывает, и тех, кто теряет. Нет правдоподобной цепочки — не придумывай."
)

MAX_MARKET_IDEAS = 3   # столько сильных идей максимум показываем пользователю за раз
MAX_LLM_IDEAS = 8      # столько идей просим у нейросети: слабые уходят в тихую проверку, так она быстрее проверяется

# Срок идеи — по природе причины, а не по квоте: идеи «на 5 дней ради быстрой проверки» превращались
# в шум, а облигация за неделю почти не двигается, и результат съедают издержки
HORIZON_RULE = (
    "horizon_days выбирай по причине идеи, только из 5, 10, 20 или 60 торговых дней: "
    "5 — быстрая реакция на свежую новость, которая отыграется за неделю; "
    "10 — событие в ближайшие две недели (заседание ЦБ, отчетность, отсечка дивидендов); "
    "20 — отраслевой или макроэкономический сдвиг на месяц; 60 — оценка бизнеса и долгие причины. "
    "Для облигаций срок не короче 20: за неделю их движение меньше издержек. "
    "Не подгоняй срок под быструю проверку: прогноз проверяется честно, когда срок совпадает с причиной. "
    "Для шорта выбирай самый короткий срок, за который причина успеет отыграться (обычно 5 или 10, не больше 20): "
    "перенос шорта стоит ~0,2 ₽ в день на 1000 ₽, лишние дни съедают результат."
)


EXPERIMENT_NOTE = "Эксперимент: небольшой суммой."
SHORT_MAX_DAYS = 20    # шорт дольше месяца не держим: перенос платный


FORMAL_PRICE_SIGNALS_ENABLED = False


def llm_market_ideas_enabled() -> bool:
    """Решение 19.11.2026: ежедневные идеи нейросети по акциям выключены; включаются LLM_MARKET_IDEAS_ENABLED=1."""
    return (os.getenv("LLM_MARKET_IDEAS_ENABLED") or "").strip().lower() in {"1", "true", "yes", "on"}


def formal_price_signals_enabled() -> bool:
    """Решение 05.12.2026: фоновые ценовые сигналы (anomaly_*, spike_short, ofz_yield_buy) выключены по умолчанию."""
    if FORMAL_PRICE_SIGNALS_ENABLED:
        return True
    return (os.getenv("FORMAL_PRICE_SIGNALS_ENABLED") or "").strip().lower() in {"1", "true", "yes", "on"}


def generate_market_ideas() -> list[dict[str, Any]]:
    """
    Генерирует до 3 идей по рынку РФ для пользователя и сохраняет их в журнал прогнозов.
    Формализованные сигналы записываются всегда: в карточки — если сигнал не опровергнут
    статистикой, иначе — тихой теневой гипотезой, чтобы продолжать его проверку.
    """
    if not llm_market_ideas_enabled() and not formal_price_signals_enabled():
        return []
    recent_tickers = db.get_recent_tickers(days=30)
    movers = fetch_market_movers()
    news = fetch_russian_market_news(limit=35)
    geo_context = analyze_geopolitical_context()
    portfolio = db.get_portfolio()

    blocked = {t.upper() for t in recent_tickers}
    blocked |= {(p.get("isin") or "").upper() for p in portfolio}
    blocked |= {(p.get("secid") or "").upper() for p in portfolio}
    open_signals = db.get_open_signal_keys()

    llm_ideas: list[dict[str, Any]] = []
    # Нейросеть придумывает идеи раз в день (утренний запуск), второй запуск — только формальные сигналы.
    # Аудит 2026-11-08: на новостях быстрее рынка не успеть, а Pro — самая дорогая статья расходов.
    llm_day = _llm_day()
    if llm_market_ideas_enabled() and _llm_available() and db.get_state("llm_market_day") != llm_day:
        system = (
            "Ты — инвестиционный аналитик Московской биржи. "
            "Фокусируйся на рынке РФ, инструментах для неквалифицированного инвестора. "
            "Давай до 8 идей, но не добивай количество натянутыми: лучше меньше, зато с настоящей причиной. "
            "Объекты: ликвидные акции 1-го эшелона, понятные ОФЗ и надежные корпоративные облигации (без оферты). "
            "Направление выбирай только по сути: купить, если ждешь, что бумага обгонит рынок, шорт — если отстанет. "
            "Помни, что шорт платит за перенос, а результат оценивается против индекса, а не по абсолютному движению цены. "
            f"{HORIZON_RULE} "
            "Не повторяй тикеры из списка recent_tickers. Если идей нет — верни пустой JSON-массив []. "
            "Ответ строго JSON-массив объектов: ticker_or_isin (для акций — тикер Мосбиржи, например SBER; для облигаций — ISIN), name, action (🔴 ШОРТ / ПРОДАТЬ или 🟢 КУПИТЬ), "
            "horizon, horizon_days, target, reason, probability, "
            "news_refs (массив номеров новостей из запроса, на которых основана идея; если таких нет — пустой массив). "
            "Ищи неочевидные идеи второго порядка: как внешняя политика, курс рубля, ставка ЦБ или отраслевые проблемы "
            "ударят по конкретному эмитенту раньше, чем это поймет толпа. "
            f"{INDIRECT_GUIDE} "
            "Сводки военных действий, тревоги и сбитые беспилотники сами по себе не причина для идеи, если не меняют "
            "чей-то бизнес. "
            "Опирайся на статистику сигналов агента — она проверена на реальных котировках. "
            f"{PLAIN_REASON}"
        )
        # Бумаги, по которым идея нейросети уже на проверке, тоже не повторяем — пусть ищет новые
        checking = sorted({key for key, signal in open_signals if signal == "llm_market"})
        user = _build_market_prompt(recent_tickers + checking, movers, news, portfolio, geo_context)
        response = _call_llm_json(system, user, MODEL_PRO, temperature=0.3)
        if isinstance(response, list):
            db.set_state("llm_market_day", llm_day)  # только удачный ответ занимает дневной вызов
            _link_news(response, _market_prompt_news(news, geo_context))
            for idea in response:
                if not isinstance(idea, dict) or _instrument_key(idea) in blocked:
                    continue
                if (_instrument_key(idea), "llm_market") in open_signals:
                    continue
                idea["signal_type"] = "llm_market"
                llm_ideas.append(idea)
    # Нейросеть называет акции тикером, а журнал хранит ISIN: повторную проверку делаем, когда ISIN уже известен
    llm_ideas = [
        i for i in _validate_ideas(llm_ideas, portfolio, movers)
        if _instrument_key(i) not in blocked and (_instrument_key(i), "llm_market") not in open_signals
    ][:MAX_LLM_IDEAS]

    # Пользователю — только идеи, в которых нейросеть уверена; остальные проверяем тихо.
    # Шорты снова показываем (решение пользователя 09.11.2026): порог на 1 п.п. выше (learning.min_confidence),
    # срок короткий (HORIZON_RULE, не больше SHORT_MAX_DAYS), и предупреждение о дивидендной отсечке в срок шорта
    def _is_short(i: dict[str, Any]) -> bool:
        return "ШОРТ" in (i.get("action") or "").upper()
    for i in llm_ideas:
        if _is_short(i):
            try:
                days = int(i.get("horizon_days") or 0)
            except (TypeError, ValueError):
                days = 0
            if not days or days > SHORT_MAX_DAYS:
                i["horizon_days"] = SHORT_MAX_DAYS
                i["horizon"] = f"{SHORT_MAX_DAYS} торговых дней"
    # Аудит 2026-11-11: пока живые результаты нейросети не доказали пользу, все её идеи рынка идут в тихий
    # журнал (и вторая проверка на них не тратится). Покажутся сами, когда статус llm_market станет «работает».
    proven = bool(llm_ideas) and not learning.breaker_status("llm_market")["paused"] and learning.market_ideas_proven()
    to_user: list[dict[str, Any]] = [i for i in llm_ideas if proven and learning.is_confident(i)][:MAX_MARKET_IDEAS]
    to_shadow: list[dict[str, Any]] = [i for i in llm_ideas if not any(i is u for u in to_user)]
    if to_user:
        to_user, rejected = _second_check(to_user, portfolio)
        to_shadow.extend(rejected)
    for idea in to_user:
        if _is_short(idea):
            idea["reason"] = f"{idea.get('reason') or ''} {_dividend_note(idea)}".strip()
    # 2026-11-09 (решение пользователя после панели 10 моделей): порог снижен до 0.60, поэтому честно предупреждаем
    for idea in to_user:
        if EXPERIMENT_NOTE not in (idea.get("reason") or ""):
            idea["reason"] = f"{idea.get('reason') or ''} {EXPERIMENT_NOTE}".strip()
    candidates = (
        [
            c for c in _rule_based_market_ideas(movers)
            if (_instrument_key(c), c["signal_type"]) not in open_signals
        ]
        if formal_price_signals_enabled()
        else []
    )
    shown_types = {
        signal for signal in {idea["signal_type"] for idea in candidates}
        if not learning.breaker_status(signal)["paused"] and learning.signal_status(signal) == learning.STATUS_WORKS
    }
    for idea in _validate_ideas(candidates, portfolio, movers):
        # В тихом журнале сохраняем прежнюю проверку бумаги и цены входа.
        if idea["signal_type"] in shown_types and _instrument_key(idea) not in blocked and len(to_user) < MAX_MARKET_IDEAS:
            evidence = learning.evidence_text(idea["signal_type"])
            if evidence:
                idea["reason"] = f"{idea['reason']} {evidence}"
            to_user.append(idea)
            blocked.add(_instrument_key(idea))
        else:
            to_shadow.append(idea)

    saved = _save_all(to_user, "market_idea")
    _save_all(to_shadow, "shadow_hypothesis")

    if formal_price_signals_enabled():
        # Теневые гипотезы для ускоренного самообучения (не отображаются пользователю)
        try:
            _generate_shadow_hypotheses(
                recent_tickers=recent_tickers,
                movers=movers,
                portfolio=portfolio,
                open_signals=open_signals,
            )
        except Exception as exc:  # noqa: BLE001
            print(f"[agent_brain] shadow hypotheses failed: {exc}")

    return saved


def _generate_shadow_hypotheses(
    recent_tickers: list[str],
    movers: dict[str, list[dict[str, Any]]],
    portfolio: list[dict[str, Any]],
    open_signals: set[tuple[str, str]],
) -> list[dict[str, Any]]:
    """Скрытые гипотезы для проверки агентом, не спамя пользователю.
    Одна и та же гипотеза по бумаге не открывается повторно, пока не вышел срок предыдущей."""
    recent_set = {t.upper() for t in recent_tickers}
    portfolio_set = {(p.get("isin") or "").upper() for p in portfolio}
    blocked = recent_set | portfolio_set

    hypotheses: list[dict[str, Any]] = []

    def add(item: dict[str, Any], **fields: Any) -> None:
        key = (item.get("isin") or item.get("secid") or "").upper()
        if not key or key in blocked or (key, fields["signal_type"]) in open_signals:
            return
        hypotheses.append({
            "ticker_or_isin": item.get("isin") or item.get("secid"),
            "name": item.get("name"),
            "isin": item.get("isin"),
            "secid": item.get("secid"),
            "entry_price": item.get("price"),
            **fields,
        })
        blocked.add(key)

    # 1. Противоположные идеи по аномалиям: сильное движение против индекса
    for a in movers.get("anomalies", []):
        change = a.get("price_change_pct")
        if change is None:
            continue
        vs_index = change - (a.get("index_change_pct") or 0.0)
        if change >= ANOMALY_MOVE_PCT and vs_index >= ANOMALY_VS_INDEX_PCT:
            add(a, signal_type="anomaly_up_short", sec_type="stock", action="🔴 ШОРТ / ПРОДАТЬ",
                horizon="1–2 дня", target="тест аномалии",
                reason=f"Аномалия: рост +{change:.2f}% против индекса — проверим, откатится ли быстро.")
        elif change <= -ANOMALY_MOVE_PCT and vs_index <= -ANOMALY_VS_INDEX_PCT:
            add(a, signal_type="anomaly_down_buy", sec_type="stock", action="🟢 КУПИТЬ",
                horizon="1–2 дня", target="тест аномалии",
                reason=f"Аномалия: падение {change:.2f}% против индекса — проверим отскок.")

    hypotheses = _enrich_ideas_meta(hypotheses, portfolio, movers)
    hypotheses = _attach_entry_prices(hypotheses, portfolio, movers)
    return _save_all(hypotheses, "shadow_hypothesis")


if __name__ == "__main__":
    print("=== Анализ здоровья портфеля ===")
    health = analyze_portfolio_health()
    print(json.dumps(health.get("advice", []), ensure_ascii=False, indent=2))
    print("\n=== Идеи рынка ===")
    ideas = generate_market_ideas()
    print(json.dumps(ideas, ensure_ascii=False, indent=2))
