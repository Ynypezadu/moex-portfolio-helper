"""Двухуровневый парсер брокерского отчёта ВТБ (.xlsx)."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import zipfile
from datetime import date, datetime
from pathlib import Path
from typing import Any

from openpyxl import load_workbook

import llm_providers as providers
import llm_usage

# Любой ISIN: две буквы страны, девять символов, контрольная цифра (RU…, SU…, XS…, US…)
ISIN_RE = re.compile(r"\b[A-Z]{2}[0-9A-Z]{9}[0-9]\b")

TYPE_MAP = {
    "АКЦИЯ": "stock",
    "ОБЛИГАЦИЯ": "bond",
    "ЕВРООБЛИГАЦИЯ": "eurobond",
    # Паи фондов (LQDT и др.) и расписки покупаются и оцениваются поштучно — как акции
    "ПАЙ": "stock",
    "ДЕПОЗИТАРНАЯ РАСПИСКА": "stock",
}

SECURITIES_TABLE_TITLE = "Отчёт об остатках ценных бумаг"


def _clean_float(value: Any) -> float | None:
    """Приводит ячейку-цену к float, корректно обрабатывая разные форматы чисел."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        res = float(value)
        return res if math.isfinite(res) else None
    s = str(value).replace("\xa0", "").replace("%", "").strip()

    # Если есть И запятая, И точка — десятичный знак тот, что последний, другой — разделитель тысяч ('2,278.5', '1.234,56')
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        # Запятая без точки: проверяем, десятичная ли она
        # '100,125' (3 цифры после запятой) или '1 234,56' (1-2 цифры) — всегда десятичная
        s = s.replace(" ", "").replace(",", ".")
    else:
        s = s.replace(" ", "")

    try:
        res = float(s)
    except ValueError:
        return None
    return res if math.isfinite(res) else None


def _to_date_str(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    s = str(value).strip()
    for fmt in ("%d.%m.%Y", "%Y-%m-%d", "%d.%m.%y"):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _extract_isin_name(cell: Any) -> tuple[str | None, str | None]:
    if cell is None:
        return None, None
    text = str(cell).strip()
    m = ISIN_RE.search(text)
    if not m:
        return None, None
    isin = m.group(0)
    name = text.split(",")[0].strip()
    return isin, name


def _norm(text: Any) -> str:
    return " ".join(str(text or "").lower().replace("ё", "е").split())


def _col_letter(idx: int) -> str:
    letters = ""
    idx += 1
    while idx:
        idx, rem = divmod(idx - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


# Поля таблицы остатков и как их узнать по заголовку колонки. Номера колонок ВТБ меняет,
# а названия — гораздо реже, поэтому ищем по названиям.
_HEADER_RULES: list[tuple[str, Any]] = [
    ("name", lambda h: h.startswith("наименование")),
    ("qty_planned", lambda h: "плановый исходящий остаток" in h and "шт" in h),
    ("qty_out", lambda h: "исходящий остаток" in h and "шт" in h and "планов" not in h),
    ("currency", lambda h: h.startswith("валюта")),
    ("price", lambda h: h.startswith("цена")),
    ("nominal", lambda h: h.startswith("номинал")),
    ("aci", lambda h: h.startswith("нкд")),
    ("coupon_date", lambda h: h.startswith("дата выплаты")),
    ("coupon_rate", lambda h: h.startswith("ставка купона")),
    ("value_rub", lambda h: "оценка исходящего" in h and "руб" in h and "планов" not in h),
    ("value_ccy", lambda h: "оценка исходящего" in h and "руб" not in h and "планов" not in h),
    ("value_planned", lambda h: "оценка планового" in h),
]
_REQUIRED = ("name", "currency")


def _header_priority(field: str, h: str) -> int:
    """Приоритет совпадения заголовка (выше — точнее), чтобы избегать коллизий префиксов."""
    if field == "currency":
        if h in ("валюта", "валюта цены", "валюта расчетов", "валюта оценки", "валюта котировки"):
            return 3
        if "номинал" not in h:
            return 2
        return 1
    if field == "price":
        if h == "цена" or h.startswith(("цена закрытия", "цена (%", "цена рыноч")):
            return 3
        if not any(w in h for w in ("приобретен", "покупк", "средн", "учетн", "балансов")):
            return 2
        return 1
    return 2


def _map_columns(header: tuple) -> dict[str, int]:
    """Сопоставляет поля с номерами колонок по тексту заголовков."""
    mapping: dict[str, int] = {}
    scores: dict[str, int] = {}
    for idx, cell in enumerate(header):
        h = _norm(cell)
        if not h:
            continue
        for field, rule in _HEADER_RULES:
            if rule(h):
                score = _header_priority(field, h)
                if field not in mapping or score > scores[field]:
                    mapping[field] = idx
                    scores[field] = score
                break
    return mapping


def _mapping_complete(mapping: dict[str, int]) -> bool:
    has_qty = "qty_out" in mapping or "qty_planned" in mapping
    has_value = any(k in mapping for k in ("value_rub", "value_ccy", "value_planned"))
    return all(k in mapping for k in _REQUIRED) and has_qty and has_value


def _llm_map_columns(header: tuple) -> dict[str, int]:
    """Если ВТБ переименовал колонки: нейросеть смотрит только на шапку таблицы и говорит,
    какая колонка что означает. Сами числа она не переписывает — их берёт код."""
    if not providers.available(providers.DEEPSEEK):
        return {}
    columns = {_col_letter(i): " ".join(str(c).split()) for i, c in enumerate(header) if c is not None}
    fields = ", ".join(field for field, _ in _HEADER_RULES)
    prompt = (
        "Это заголовки таблицы остатков ценных бумаг из брокерского отчёта ВТБ. "
        f"Сопоставь поля ({fields}) с буквами колонок. "
        "qty_out — исходящий остаток в штуках, qty_planned — плановый исходящий остаток в штуках, "
        "value_rub — оценка исходящего остатка в рублях, value_ccy — в валюте, value_planned — оценка планового остатка. "
        "Ответь строго JSON-объектом {\"поле\": \"буква\"}; поле без подходящей колонки не указывай.\n"
        + json.dumps(columns, ensure_ascii=False)
    )
    model = os.getenv("MODEL_FLASH", providers.DEEPSEEK_FLASH)
    try:
        resp = llm_usage.complete(
            lambda: providers.client(providers.DEEPSEEK, timeout=60, max_retries=0), providers.DEEPSEEK,
            model=model, task="vtb_parser._llm_map_columns",
            messages=[{"role": "user", "content": prompt}],
            temperature=0.0,
        )
        if resp is None:
            return {}
        content = (resp.choices[0].message.content or "").strip().strip("`")
        if content.lower().startswith("json"):
            content = content[4:].strip()
        raw = json.loads(content)
        if not isinstance(raw, dict):
            return {}
        try:  # этап 7: вход и ответ — в образцы (в шапке таблицы нет личных данных, только названия колонок)
            import db
            db.add_llm_sample("vtb_parser._llm_map_columns", model, None, prompt, resp.choices[0].message.content,
                              "ok", served_model=getattr(resp, "model", None), temperature=0.0)
        except Exception as exc:  # noqa: BLE001
            print(f"[vtb_parser] образец не сохранён: {exc}")
    except Exception as exc:  # noqa: BLE001
        print(f"[vtb_parser] LLM column mapping failed: {providers.error_label(exc)}")
        return {}
    letter_to_idx = {_col_letter(i): i for i in range(len(header))}
    known = {field for field, _ in _HEADER_RULES}
    return {
        field: letter_to_idx[str(letter).upper()]
        for field, letter in raw.items()
        if field in known and str(letter).upper() in letter_to_idx
    }


def _extract_total_value_detailed(rows: list[tuple]) -> tuple[float | None, bool]:
    """Оценка всех активов из шапки отчёта: последнее число в строке «ОЦЕНКА активов по Курсу».
    Возвращает (значение или None, найдена ли сама строка оценки)."""
    for row in rows:
        for idx, cell in enumerate(row):
            if isinstance(cell, str):
                cn = _norm(cell)
                if "оценка активов по курсу" in cn or cn.startswith("оценка активов"):
                    for val_cell in reversed(row[idx + 1:]):
                        value = _clean_float(val_cell)
                        if value is not None:
                            return value, True
                    return None, True
    return None, False


def _extract_total_value(rows: list[tuple]) -> float | None:
    """Оценка всех активов из шапки отчёта: последнее число в строке «ОЦЕНКА активов по Курсу»."""
    value, _ = _extract_total_value_detailed(rows)
    return value


_NEXT_TABLE_PREFIXES = (
    "заключенные в отчетном периоде",
    "завершенные в отчетном периоде",
    "незавершенные в отчетном периоде",
    "сделки с ценными бумагами",
    "сделки репо",
    "движение денежных средств",
    "движение ценных бумаг",
    "отчет о ",
    "отчет об ",
)


def _find_securities_header(rows: list[tuple]) -> int | None:
    """Номер строки с заголовками таблицы остатков ценных бумаг."""
    title_norm = _norm(SECURITIES_TABLE_TITLE)
    for idx, row in enumerate(rows):
        if any(isinstance(c, str) and _norm(c).startswith(title_norm) for c in row):
            for k in range(idx + 1, min(idx + 12, len(rows))):
                cand = rows[k]
                if any(_norm(c).startswith("наименование") for c in cand if c is not None):
                    return k
                if any(isinstance(c, str) and _norm(c).startswith(_NEXT_TABLE_PREFIXES) for c in cand):
                    break
    return None


def _cell(row: tuple, mapping: dict[str, int], field: str) -> Any:
    idx = mapping.get(field)
    return row[idx] if idx is not None and 0 <= idx < len(row) else None


def _foreign_bond(sec_type: str | None, currency: str) -> bool:
    return sec_type in ("bond", "eurobond") and currency not in ("RUB", "RUR", "SUR")


_GRAND_TOTAL_LABELS = frozenset({
    "итого",
    "итого по таблице",
    "итого по отчету",
    "итого по ценным бумагам",
    "итого ценных бумаг",
    "всего",
    "всего по таблице",
    "всего по отчету",
    "всего по ценным бумагам",
})

_SECTION_CLOSE_SUBTOTAL_PREFIXES = (
    "итого по разделу",
    "итого по виду",
    "итого по типу",
    "итого по категории",
    "итого по акци",
    "итого по облигаци",
    "итого по еврооблигаци",
    "итого по па",
    "итого по расписк",
    "итого по депозитарн",
    "подытог по разделу",
)


def _strip_label_punct(norm_text: str) -> str:
    return norm_text.rstrip(":.; ").strip()


def _is_grand_total(norm_text: str) -> bool:
    return _strip_label_punct(norm_text) in _GRAND_TOTAL_LABELS


def _subtotal_kind(norm_text: str) -> str | None:
    """'section' — подытог раздела (закрывает текущий раздел), 'inner' — промежуточный подытог внутри раздела."""
    clean = _strip_label_punct(norm_text)
    if not clean or clean in _GRAND_TOTAL_LABELS:
        return None
    if any(clean.startswith(p) for p in _SECTION_CLOSE_SUBTOTAL_PREFIXES):
        return "section"
    if clean.startswith(("итого по ", "итого (", "промежуточный итог", "подытог")):
        return "inner"
    return None


def _is_next_table_start(row: tuple) -> bool:
    for c in row:
        if not isinstance(c, str):
            continue
        cn = _norm(c)
        if cn.startswith(_NEXT_TABLE_PREFIXES) or cn.startswith("вид сделки"):
            return True
    return False


def _row_has_nonzero_position_data(row: tuple, mapping: dict[str, int]) -> bool:
    for field in ("qty_out", "qty_planned", "value_rub", "value_ccy", "value_planned"):
        val = _clean_float(_cell(row, mapping, field))
        if val is not None and val != 0.0:
            return True
    return False


def _parse_securities_detailed(
    rows: list[tuple],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Читает таблицу остатков ценных бумаг до её строки «ИТОГО».
    Возвращает (бумаги в портфеле, короткие позиции, список проблем структуры таблицы)."""
    header_idx = _find_securities_header(rows)
    if header_idx is None:
        raise ValueError("В отчёте не найдена таблица «Отчёт об остатках ценных бумаг»")
    header = rows[header_idx]
    mapping = _map_columns(header)
    if not _mapping_complete(mapping):
        print(f"[vtb_parser] колонки не распознаны по названиям ({sorted(mapping)}), спрашиваем нейросеть")
        mapping = {**mapping, **_llm_map_columns(header)}
    if not _mapping_complete(mapping):
        raise ValueError("Не удалось понять колонки таблицы ценных бумаг — возможно, ВТБ сильно поменял формат")

    board_col = next(
        (i for i, c in enumerate(header) if _norm(c).startswith(("площадка", "торговая площадка", "место хранения"))),
        None,
    )

    items: list[dict[str, Any]] = []
    shorts: list[dict[str, Any]] = []
    issues: list[str] = []
    current_type: str | None = None
    unknown_section: str | None = None
    planned_in_rubles = "руб" in _norm(_cell(header, mapping, "value_planned"))

    seen_exact: set[tuple[Any, ...]] = set()
    seen_isin_board: dict[tuple[str, str], str] = {}
    seen_isin_val_state: dict[str, bool] = {}

    for row in rows[header_idx + 1:]:
        if all(c is None or str(c).strip() == "" for c in row):
            continue
        label = _cell(row, mapping, "name")
        isin, name = _extract_isin_name(label)
        if not isin:
            if _is_next_table_start(row):
                break
            label_norm = _norm(label) if isinstance(label, str) else ""
            if not label_norm:
                # При переставленных колонках строка «ИТОГО» может оказаться не в колонке name
                if any(isinstance(c, str) and _is_grand_total(_norm(c)) for c in row):
                    break
                if any(isinstance(c, str) and _subtotal_kind(_norm(c)) is not None for c in row):
                    continue
                if _row_has_nonzero_position_data(row, mapping):
                    issues.append("в таблице ценных бумаг есть строка с остатком без наименования и ISIN")
                continue
            if _is_grand_total(label_norm):
                break  # таблица закончилась — дальше идут сделки, их не читаем
            sub_kind = _subtotal_kind(label_norm)
            if sub_kind is not None:
                if sub_kind == "section":
                    current_type = None
                    unknown_section = None
                continue
            sec_key = " ".join(str(label).strip().upper().split())
            mapped_type = TYPE_MAP.get(sec_key)
            if mapped_type is not None:
                current_type = mapped_type
                unknown_section = None
                continue
            # Неизвестная текстовая строка без ISIN
            label_str = " ".join(str(label).split())
            if _row_has_nonzero_position_data(row, mapping):
                issues.append(f"нераспознанная строка с остатком без ISIN: «{label_str}»")
                continue
            current_type = None
            unknown_section = label_str
            print(f"[vtb_parser] незнакомый раздел отчёта: {label.strip()!r}")
            continue

        qty_out = _clean_float(_cell(row, mapping, "qty_out"))
        qty_planned = _clean_float(_cell(row, mapping, "qty_planned"))
        # Плановый остаток учитывает незавершённые сделки: проданная сегодня бумага уже не наша
        qty = qty_planned if qty_planned is not None else qty_out
        if qty is None:
            if _row_has_nonzero_position_data(row, mapping):
                issues.append(f"у бумаги «{name or isin}» ({isin}) не распознано количество при ненулевой оценке")
            continue
        if qty == 0:
            continue

        if not current_type:
            if unknown_section:
                issues.append(
                    f"неизвестный раздел или строка «{unknown_section}» в таблице ценных бумаг (позиция {name or isin}, {isin})"
                )
            else:
                issues.append(f"позиция {name or isin} ({isin}) без заголовка раздела")
            continue

        raw_ccy = _cell(row, mapping, "currency")
        currency = (str(raw_ccy).strip().upper() if raw_ccy is not None else "") or "RUR"
        is_ruble_ccy = currency in ("RUB", "RUR", "SUR")
        foreign_bond = _foreign_bond(current_type, currency)
        value_rub = _clean_float(_cell(row, mapping, "value_rub"))
        if value_rub is None and is_ruble_ccy:
            value_rub = _clean_float(_cell(row, mapping, "value_ccy"))

        if qty_out is not None and qty_planned is not None and qty_planned != qty_out:
            planned_val = _clean_float(_cell(row, mapping, "value_planned"))
            if planned_val is not None and (planned_in_rubles or is_ruble_ccy):
                value_rub = planned_val
            else:
                value_rub = None
                issues.append(
                    f"у бумаги «{name or isin}» ({isin}) плановый остаток ({qty_planned:g}) отличается от "
                    f"исходящего ({qty_out:g}), но в отчёте нет оценки планового остатка в рублях"
                )
        elif qty_out is None and qty_planned is not None and value_rub is None:
            planned_val = _clean_float(_cell(row, mapping, "value_planned"))
            if planned_val is not None and (planned_in_rubles or is_ruble_ccy):
                value_rub = planned_val

        item = {
            "isin": isin,
            "name": name,
            "sec_type": current_type,
            "quantity": qty,
            "currency": currency,
            "report_price": _clean_float(_cell(row, mapping, "price")),
            "nominal": _clean_float(_cell(row, mapping, "nominal")),
            "aci": _clean_float(_cell(row, mapping, "aci")),
            "coupon_date": _to_date_str(_cell(row, mapping, "coupon_date")),
            "coupon_rate": _clean_float(_cell(row, mapping, "coupon_rate")),
            "value_rub": value_rub,
        }

        board_raw = row[board_col] if (board_col is not None and board_col < len(row)) else None
        board_norm = _norm(board_raw)
        side = -1 if qty < 0 else 1

        if qty < 0:
            exact_key = (
                side,
                isin,
                current_type,
                currency,
                round(qty, 6),
                round(value_rub, 4) if value_rub is not None else None,
                round(item["report_price"], 6) if item["report_price"] is not None else None,
                board_norm,
            )
            if exact_key in seen_exact:
                issues.append(f"дубль строки по короткой позиции «{name or isin}» ({isin})")
            else:
                seen_exact.add(exact_key)
                if board_norm:
                    ib_key = (f"{side}:{isin}", board_norm)
                    if ib_key in seen_isin_board:
                        issues.append(
                            f"дубль короткой позиции по бумаге «{name or isin}» ({isin}) на площадке «{str(board_raw).strip()}»"
                        )
                    else:
                        seen_isin_board[ib_key] = str(board_raw).strip()
            shorts.append(item)  # шорт: в портфель (то, чем владеешь) не записываем
            continue

        # Списанные бумаги-призраки с явно нулевой оценкой, без цены и без номинала пропускаем
        if (
            value_rub is not None
            and value_rub == 0
            and not (item["nominal"] and item["nominal"] > 0)
            and not (item["report_price"] and item["report_price"] > 0)
        ):
            continue

        exact_key = (
            side,
            isin,
            current_type,
            currency,
            round(qty, 6),
            round(value_rub, 4) if value_rub is not None else None,
            round(item["report_price"], 6) if item["report_price"] is not None else None,
            board_norm,
        )
        if exact_key in seen_exact:
            issues.append(f"дубль строки по бумаге «{name or isin}» ({isin})")
        else:
            seen_exact.add(exact_key)
            if board_norm:
                ib_key = (f"{side}:{isin}", board_norm)
                if ib_key in seen_isin_board:
                    issues.append(f"дубль позиции по бумаге «{name or isin}» ({isin}) на площадке «{str(board_raw).strip()}»")
                else:
                    seen_isin_board[ib_key] = str(board_raw).strip()

        has_val = value_rub is not None
        prev_has_val = seen_isin_val_state.get(isin)
        if prev_has_val is not None and prev_has_val != has_val:
            issues.append(f"противоречивая оценка дублирующейся бумаги «{name or isin}» ({isin})")
        else:
            seen_isin_val_state[isin] = has_val

        items.append(item)

    if shorts and items:
        long_isins = {i["isin"] for i in items}
        short_isins = {s["isin"] for s in shorts}
        for conflict_isin in sorted(long_isins & short_isins):
            issues.append(f"бумага {conflict_isin} одновременно в длинной и короткой позиции")

    return items, shorts, issues


def _parse_securities(rows: list[tuple]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Читает таблицу остатков ценных бумаг до её строки «ИТОГО».
    Возвращает (бумаги в портфеле, короткие позиции)."""
    items, shorts, _ = _parse_securities_detailed(rows)
    return items, shorts


_ORIG_PARSE_SECURITIES = _parse_securities


def _extract_cash_table(rows: list[tuple]) -> dict[str, Any]:
    """Таблица «Отчёт об остатках денежных средств»: плановый (или исходящий, если планового нет) остаток
    по строкам валют и итоговая строка «Сумма денежных средств (в рублях РФ по Курсу)». Итог включает валюту,
    пересчитанную в рубли по курсу отчёта; потратить на рублёвые бумаги можно только рублёвую строку (RUR)."""
    target_col: int | None = None
    has_planned = False
    outgoing_col: int | None = None
    label_col = 1
    by_currency: dict[str, float] = {}
    total: float | None = None
    found = False
    awaiting_subheader = False

    for row in rows:
        if not found:
            has_sec_hdr = any(
                _norm(c).startswith("наименование") or "(шт)" in _norm(c) or " шт" in _norm(c)
                for c in row
            )
            if not has_sec_hdr and any("остаток денежных" in _norm(c) for c in row):
                for idx, cell in enumerate(row):
                    if _norm(cell).startswith("валюта"):
                        label_col = idx
                        planned_idx = next((i for i, c in enumerate(row) if "плановый" in _norm(c)), None)
                        outgoing_idx = next(
                            (i for i, c in enumerate(row) if "исходящий остаток" in _norm(c) and "планов" not in _norm(c)),
                            None,
                        )
                        if planned_idx is not None:
                            target_col = planned_idx
                            has_planned = True
                        elif outgoing_idx is not None:
                            outgoing_col = outgoing_idx
                            target_col = outgoing_idx
                        by_currency = {}
                        found = True
                        awaiting_subheader = True
                        break
            continue

        if all(c is None or str(c).strip() == "" for c in row):
            continue
        if _is_next_table_start(row):
            break

        label = _norm(row[label_col] if label_col < len(row) else None)
        if awaiting_subheader and not re.fullmatch(r"[a-z]{3}", label) and not label.startswith("сумма денежных средств"):
            base_col = target_col if has_planned else outgoing_col
            if base_col is not None:
                itogo_cols = [i for i, c in enumerate(row) if i >= base_col and _norm(c) == "итого"]
                if itogo_cols:
                    target_col = itogo_cols[-1]
            awaiting_subheader = False
            continue
        awaiting_subheader = False

        if label.startswith("сумма денежных средств"):
            if target_col is not None and target_col < len(row):
                total = _clean_float(row[target_col])
            if total is None:
                total = next((v for v in map(_clean_float, reversed(row[label_col + 1:])) if v is not None), None)
            break
        if target_col is not None and target_col < len(row) and re.fullmatch(r"[a-z]{3}", label):
            amount = _clean_float(row[target_col])
            if amount is not None:
                by_currency[label.upper()] = round(amount, 2)

    if not found:
        # старый разбор: итог без шапки таблицы
        for row in rows:
            for idx, cell in enumerate(row):
                if _norm(cell).startswith("сумма денежных средств"):
                    total = next((v for v in map(_clean_float, reversed(row[idx + 1:])) if v is not None), None)
                    break
            if total is not None:
                break

    return {"total": total, "by_currency": by_currency, "found": found, "col_known": target_col is not None}


def _extract_cash(rows: list[tuple]) -> float | None:
    """Деньги на счёте в рублях: плановый остаток с учётом незавершённых сделок, как итог у ВТБ
    (включает валюту по курсу отчёта — для «рублей на покупки» см. `_extract_cash_rub_only`)."""
    return _extract_cash_table(rows)["total"]


def _extract_cash_by_currency(rows: list[tuple]) -> dict[str, float]:
    """Плановый остаток по валютам: {"RUR": 80.73, "CNY": 355.16}. Пусто, если таблицы нет."""
    return _extract_cash_table(rows)["by_currency"]


def _extract_cash_rub_only(rows: list[tuple]) -> float | None:
    """Плановый (или исходящий) остаток именно в рублях (строка RUR). None — таблицы нет или разбивка не распознана;
    таблица распознана, а строки RUR нет — 0 (рублей на счёте нет, только валюта)."""
    t = _extract_cash_table(rows)
    if not t["found"] or t["total"] is None or not t.get("col_known"):
        return None
    if not t["by_currency"] and abs(t["total"]) > 0.01:
        return None
    return t["by_currency"].get("RUR", t["by_currency"].get("RUB", 0.0))


def _owner_fingerprint(raw: Any) -> str | None:
    """Устойчивый отпечаток нормализованного поля «Клиент» без хранения и логирования ФИО."""
    if raw is None:
        return None
    text = str(raw).replace("\xa0", " ").strip().lower().replace("ё", "е")
    text = re.sub(r"[.,:;]+", " ", text)
    text = " ".join(text.split())
    if not text:
        return None
    return hashlib.sha256(f"autemn:vtb_owner:v1:{text}".encode("utf-8")).hexdigest()

_HEADER_STOP_MARKERS = (
    "отчет об остатках денежных средств",
    "отчет об остатках ценных бумаг",
    "движение денежных средств",
    "заключенные в отчетном периоде",
    "завершенные в отчетном периоде",
    "незавершенные в отчетном периоде",
)


def _header_rows(rows: list[tuple], *, max_non_empty: int = 25, max_scan: int = 200) -> list[tuple]:
    """Непустые строки шапки отчёта до начала таблиц (устойчиво к сдвигу шапки пустыми строками)."""
    out: list[tuple] = []
    for row in rows[:max_scan]:
        non_empty = [c for c in row if c is not None and str(c).strip() != ""]
        if not non_empty:
            continue
        row_norm = " ".join(_norm(c) for c in non_empty)
        if any(marker in row_norm for marker in _HEADER_STOP_MARKERS):
            break
        if _norm(non_empty[0]).startswith("валюта") and "входящий остаток денежных" in row_norm:
            break
        out.append(row)
        if len(out) >= max_non_empty:
            break
    return out


def _extract_account_meta(rows: list[tuple]) -> dict[str, Any]:
    """Извлекает из шапки отчёта ВТБ номер соглашения (account_id), субсчёт, тип счёта ('broker'|'iis3'),
    дату открытия и устойчивый отпечаток владельца (owner_hash, без хранения ФИО).
    Отчёты по субсчетам автоследования (со знаком '/' в номере субсчёта/соглашения) отклоняет с ValueError."""
    account_id: str | None = None
    subaccount_id: str | None = None
    account_type = "broker"
    opened_at: str | None = None
    agreement_date: str | None = None
    owner_hash: str | None = None

    for row in _header_rows(rows, max_non_empty=25):
        non_empty = [c for c in row if c is not None and str(c).strip() != ""]
        if not non_empty:
            continue
        row_norm = " ".join(_norm(c) for c in non_empty)
        if "на ведение иис" in row_norm or "индивидуального инвестиционного счета" in row_norm:
            account_type = "iis3"

        if owner_hash is None:
            for idx, c in enumerate(non_empty):
                cn = _norm(c)
                if cn in ("клиент", "клиент:"):
                    for nxt in non_empty[idx + 1:]:
                        fp = _owner_fingerprint(nxt)
                        if fp is not None:
                            owner_hash = fp
                            break
                    break
                if cn.startswith("клиент:"):
                    owner_hash = _owner_fingerprint(str(c).split(":", 1)[1])
                    break

        first_norm = _norm(non_empty[0])
        if ("№ и дата соглашения" in first_norm or "номер и дата соглашения" in first_norm
                or "№ и дата соглашения" in row_norm or "номер и дата соглашения" in row_norm):
            for c in non_empty:
                cn = _norm(c)
                if "соглашен" in cn:
                    continue
                d = _to_date_str(c)
                if d and agreement_date is None:
                    agreement_date = d
                elif isinstance(c, str) and c.strip() and account_id is None:
                    account_id = c.strip().upper()
                elif isinstance(c, (int, float)) and not isinstance(c, bool) and account_id is None:
                    account_id = str(c).strip().upper()
        elif first_norm.startswith("№ субсчета") or first_norm.startswith("номер субсчета") or "№ субсчета" in row_norm:
            for c in non_empty:
                if "субсчета" in _norm(c):
                    if ":" in str(c) and subaccount_id is None:
                        after = str(c).split(":", 1)[1].strip().upper()
                        if after:
                            subaccount_id = after
                            break
                    continue
                val = str(c).strip().upper()
                if val:
                    subaccount_id = val
                    break
        elif "о предоставлении услуг" in row_norm or "на ведение иис" in row_norm or "индивидуального инвестиционного счета" in row_norm:
            for c in non_empty:
                d = _to_date_str(c)
                if d and opened_at is None:
                    opened_at = d
                    break

    if opened_at is None:
        opened_at = agreement_date

    bad_sub = subaccount_id if (subaccount_id and "/" in subaccount_id) else None
    bad_acc = account_id if (account_id and "/" in account_id) else None
    if bad_sub or bad_acc:
        bad = bad_sub or bad_acc
        raise ValueError(
            f"Отчёт по субсчёту «{bad}» (автоследование) не поддерживается — "
            "загрузите отчёт по основному счёту БС или ИИС."
        )

    return {
        "account_id": account_id,
        "subaccount_id": subaccount_id,
        "account_type": account_type,
        "opened_at": opened_at,
        "owner_hash": owner_hash,
    }


def _extract_period(rows: list[tuple]) -> tuple[str | None, str | None]:
    """Первый и последний день периода отчёта (поддерживает периодные и однодневные отчёты)."""
    hdr = _header_rows(rows, max_non_empty=15)
    for row in hdr:
        for cell in row:
            m = re.search(r"за период с (\S+) по (\d{2}\.\d{2}\.\d{4})", " ".join(str(cell or "").split()), re.I)
            if m:
                return _to_date_str(m.group(1)), _to_date_str(m.group(2))
    for row in hdr:
        for cell in row:
            m = re.search(r"(?:за|на(?:\s+дату)?)\s+(\d{2}\.\d{2}\.\d{4})", " ".join(str(cell or "").split()), re.I)
            if m:
                d = _to_date_str(m.group(1))
                return d, d
    return None, None


def _extract_report_date(rows: list[tuple]) -> str | None:
    """Последний день периода отчёта."""
    return _extract_period(rows)[1]


def _extract_short_fees(rows: list[tuple]) -> dict[str, float]:
    """Плата за перенос шортов по дням: строки «Разница между суммами по специальным сделкам РЕПО»."""
    fees: dict[str, float] = {}
    for row in rows:
        if not any("специальным сделкам репо" in _norm(c) for c in row if isinstance(c, str)):
            continue
        cells = [c for c in row if c is not None]
        day = _to_date_str(cells[0])
        amount = _clean_float(cells[1]) if len(cells) > 1 else None
        if day and amount is not None:
            fees[day] = round(fees.get(day, 0.0) + abs(amount), 2)
    return fees


_DEPOSIT_RE = re.compile(r"(ввод|зачисление|пополнение|поступление)\s+(денежных\s+средств|дс|иис)\b")
_WITHDRAW_RE = re.compile(r"вывод\s+денежных\s+средств\s+с\s+брокерск")
_INCOME_RE = re.compile(r"выплата\s+(купонного\s+дохода|дивидендов|дохода\s+по)")
_CORP_EVENT_RE = re.compile(r"\b(купон\w*|дивиденд\w*|погашен\w*|амортизац\w*|выкуп\w*)\b")
_INTERNAL_MOVE_RE = re.compile(r"(между\s+площадками|нерассчитанн)")
_SAFE_DEPOSIT_PHRASE_RE = re.compile(
    r"\b(?:ввод|зачисление|пополнение|поступление)\s+(?:денежных\s+средств|дс|иис)\b",
    re.I,
)
_SAFE_WITHDRAW_PHRASE_RE = re.compile(
    r"\bвывод\s+денежных\s+средств(?:\s+с\s+брокерск\w*(?:\s+сч[её]т\w*)?)?\b",
    re.I,
)


def _safe_movement_comment(comment_parts: list[str], kind: str) -> str:
    """Оставляет только типовые формулировки операции (без ФИО и произвольного комментария перевода)."""
    rx = _SAFE_WITHDRAW_PHRASE_RE if kind == "withdraw" else _SAFE_DEPOSIT_PHRASE_RE
    phrases: list[str] = []
    seen: set[str] = set()
    for part in comment_parts:
        for m in rx.finditer(" ".join(str(part or "").split())):
            phrase = m.group(0).strip()
            key = _norm(phrase)
            if key and key not in seen:
                seen.add(key)
                phrases.append(phrase)
    if phrases:
        return " ".join(phrases)[:240]
    return "Вывод денежных средств" if kind == "withdraw" else "Пополнение"


def _extract_cash_movements(rows: list[tuple]) -> dict[str, Any]:
    """Раздел «Движение денежных средств»: внешние пополнения и выводы (для сравнения счёта с фондом и ИИС) и выплаты
    (купоны, дивиденды). {'found': bool, 'external': [{'date', 'amount', 'currency', 'comment'}],
    'income': [{'date', 'amount'}]}. «Вывод ДС под нерассчитанные сделки», комиссии, налоги, перечисления между
    площадками и сальдо сделок — не внешние потоки, их не берём. Раздела нет — found=False (потоки неизвестны)."""
    start = next((i for i, r in enumerate(rows)
                  if any(isinstance(c, str) and c.strip().startswith("Движение денежных средств") for c in r)), None)
    out: dict[str, Any] = {"found": False, "external": [], "income": []}
    if start is None:
        return out
    out["found"] = True
    for row in rows[start + 1:]:
        cells = [c for c in row if c is not None]
        if any(isinstance(c, str) and (c.strip().startswith("Отчёт об остатках ценных бумаг")
                                       or c.strip().startswith("Наименование ценной бумаги")) for c in cells):
            break
        if len(cells) < 2:
            continue
        day, amount = _to_date_str(cells[0]), _clean_float(cells[1])
        if not day or amount is None:
            continue
        str_cells = [str(c).strip() for c in cells[2:] if isinstance(c, str) and str(c).strip()]
        currency = next((s.upper() for s in str_cells if re.fullmatch(r"[A-Za-z]{3}", s)), "RUR")
        comment_parts = [" ".join(s.split()) for s in str_cells if not re.fullmatch(r"[A-Za-z]{3}", s)]
        text = " ".join(_norm(s) for s in str_cells)
        if _INTERNAL_MOVE_RE.search(text):
            continue
        if _WITHDRAW_RE.search(text):
            comment = _safe_movement_comment(comment_parts, "withdraw")
            out["external"].append({"date": day, "amount": -abs(amount), "currency": currency, "comment": comment})
        elif _INCOME_RE.search(text):
            out["income"].append({"date": day, "amount": abs(amount)})
        elif _DEPOSIT_RE.search(text) and not _CORP_EVENT_RE.search(text):
            comment = _safe_movement_comment(comment_parts, "deposit")
            out["external"].append({"date": day, "amount": abs(amount), "currency": currency, "comment": comment})
    return out


def _extract_trades(rows: list[tuple]) -> list[dict[str, Any]]:
    """Сделки из таблиц отчёта: [{'isin', 'kind': 'buy' | 'sell', 'qty', 'price', 'date'}].
    Таблица узнаётся по шапке с «Вид сделки», «Количество» и «Цена»; дата — первая колонка «Дата…»
    (может не найтись — тогда date = None). Чего не поняли — пропускаем: сделки нужны только как подтверждение.
    В отчёте три таблицы (заключённые, завершённые, незавершённые), и сделка дня стоит сразу в двух —
    повторы убираем по «№ сделки»."""
    columns: dict[str, int] = {}
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        kind_col = next((i for i, c in enumerate(row) if _norm(c).startswith("вид сделки")), None)
        if kind_col is not None:
            columns = {
                "kind": kind_col,
                "qty": next((i for i, c in enumerate(row) if _norm(c).startswith("количество")), -1),
                "price": next((i for i, c in enumerate(row) if _norm(c).startswith("цена")), -1),
                "date": next((i for i, c in enumerate(row) if _norm(c).startswith("дата")), -1),
                "num": next((i for i, c in enumerate(row) if _norm(c) == "№ сделки"), -1),
            }
            continue
        if not columns:
            continue
        isin, _ = _extract_isin_name(row[1] if len(row) > 1 else None)
        kind = {"покупка": "buy", "продажа": "sell"}.get(_norm(_cell(row, columns, "kind")))
        if not isin or not kind:
            continue
        qty = _clean_float(_cell(row, columns, "qty"))
        price = _clean_float(_cell(row, columns, "price"))
        if qty and price and qty > 0 and price > 0:
            num = str(_cell(row, columns, "num") or "").strip()
            if num:
                if num in seen:
                    continue   # та же сделка уже прочитана из другой таблицы
                seen.add(num)
            raw_date = _cell(row, columns, "date")
            day = _to_date_str(raw_date)
            if day is None and raw_date:
                parts = str(raw_date).split(maxsplit=1)
                day = _to_date_str(parts[0]) if parts else None
            out.append({"isin": isin, "kind": kind, "qty": qty, "price": price, "date": day})
    return out


def _extract_sell_prices(rows: list[tuple]) -> dict[str, float]:
    """Средняя цена продаж по ISIN из таблиц сделок: для шорта это цена входа."""
    totals: dict[str, list[float]] = {}
    for t in _extract_trades(rows):
        if t["kind"] == "sell":
            bucket = totals.setdefault(t["isin"], [0.0, 0.0])
            bucket[0] += t["qty"]
            bucket[1] += t["qty"] * t["price"]
    return {isin: round(paid / qty, 4) for isin, (qty, paid) in totals.items()}


CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
_FOREIGN_FX_CAP = {"CNY": 40.0, "HKD": 30.0, "AED": 50.0, "KZT": 1.0, "BYN": 60.0}


def _unvalued_bounds(items: list[dict[str, Any]]) -> tuple[float, list[str]]:
    """Верхняя консервативная оценка неоценённых валютных облигаций и ошибки по прочим неоценённым бумагам."""
    max_unvalued_rub = 0.0
    non_foreign: list[str] = []
    for item in items:
        if isinstance(item.get("value_rub"), (int, float)):
            continue
        label = str(item.get("name") or item.get("isin") or "бумага")
        ccy = str(item.get("currency") or "").strip().upper()
        if not _foreign_bond(item.get("sec_type"), ccy):
            non_foreign.append(label)
            continue
        qty = float(item.get("quantity") or 0.0)
        nom = float(item.get("nominal") or 0.0)
        if qty > 0 and nom > 0:
            rp = item.get("report_price")
            pct = (float(rp) / 100.0) if isinstance(rp, (int, float)) and rp > 0 else 1.2
            fx_cap = _FOREIGN_FX_CAP.get(ccy, 200.0)
            max_unvalued_rub += qty * nom * pct * fx_cap * 1.25
    return max_unvalued_rub, non_foreign


def report_coverage(
    items: list[dict[str, Any]],
    total_value: float | None = None,
    *,
    cash_rub: float | None = None,
    shorts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Доля распознанных в рублях бумаг и число позиций без рублёвой оценки."""
    total_items = len(items)
    values = [float(i["value_rub"]) for i in items if isinstance(i.get("value_rub"), (int, float))]
    valued_items = len(values)
    unvalued_items = total_items - valued_items
    cash = float(cash_rub) if isinstance(cash_rub, (int, float)) else 0.0
    short_val = sum(abs(float(s["value_rub"])) for s in (shorts or []) if isinstance(s.get("value_rub"), (int, float)))
    account_est = sum(values) + cash - short_val
    recognized_pct: float | None = None
    if total_value is not None:
        if total_value > 0:
            recognized_pct = round(max(0.0, min(100.0, account_est / float(total_value) * 100.0)), 1)
        elif total_value == 0 and abs(account_est) <= 1.0:
            recognized_pct = 100.0
    return {
        "total_items": total_items,
        "valued_items": valued_items,
        "unvalued_items": unvalued_items,
        "recognized_pct": recognized_pct,
    }


def is_recognized_empty_report(report: dict[str, Any]) -> bool:
    """Распознан ли отчёт ВТБ без длинных позиций (выход полностью в деньги или только шорты)."""
    return bool(
        not report.get("items")
        and report.get("report_date")
        and report.get("cash_rub") is not None
        and report.get("total_value_rub") is not None
        and (report.get("account_id") or report.get("shorts") or report.get("cash_rub_only") is not None)
    )


def validate_items(
    items: list[dict[str, Any]],
    total_value: float | None,
    *,
    cash_rub: float | None = None,
    shorts: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Проверяет, что отчёт прочитан правдоподобно. Возвращает список проблем (пустой — всё в порядке).
    Нужна потому, что брокер может поменять формат файла, и колонки «съедут»."""
    problems: list[str] = []
    bad_currency = [i.get("name") or i.get("isin") for i in items if not CURRENCY_RE.match(str(i.get("currency") or ""))]
    if bad_currency:
        problems.append(f"непонятная валюта у {len(bad_currency)} бумаг (например, {bad_currency[0]})")
    max_unvalued_rub, non_foreign_unvalued = _unvalued_bounds(items)
    if non_foreign_unvalued:
        problems.append(f"не распознана оценка в рублях ({non_foreign_unvalued[0]})")
    neg_longs = [
        i.get("name") or i.get("isin")
        for i in items
        if isinstance(i.get("value_rub"), (int, float)) and float(i["value_rub"]) < 0
    ]
    if neg_longs:
        problems.append(f"отрицательная оценка у длинной позиции ({neg_longs[0]})")
    if shorts:
        long_isins = {str(i.get("isin") or "").upper() for i in items if i.get("isin")}
        short_isins = {str(s.get("isin") or "").upper() for s in shorts if s.get("isin")}
        both = sorted(long_isins & short_isins)
        if both:
            problems.append(f"бумага одновременно в длинной и короткой позиции ({both[0]})")
    values = [float(i["value_rub"]) for i in items if isinstance(i.get("value_rub"), (int, float))]
    if total_value is not None and (values or cash_rub is not None or shorts):
        total_items = sum(values)
        cash = float(cash_rub) if isinstance(cash_rub, (int, float)) else 0.0
        short_val = sum(abs(float(s["value_rub"])) for s in (shorts or []) if isinstance(s.get("value_rub"), (int, float)))
        account_est = total_items + cash - short_val
        if total_value == 0:
            if abs(account_est) > 1.0:
                problems.append(
                    f"сумма активов ({account_est:,.0f} ₽) не сходится с нулевой оценкой в отчёте".replace(",", " ")
                )
        else:
            tol = max(10.0, 0.05 * abs(total_value))
            if account_est > total_value + tol or (account_est + max_unvalued_rub) < total_value - tol:
                problems.append(
                    f"сумма активов ({account_est:,.0f} ₽) не сходится с оценкой в отчёте ({total_value:,.0f} ₽)".replace(",", " ")
                )
        max_base = max(total_value, 0.0) + short_val
        too_big = [i.get("name") or i.get("isin") for i in items if (i.get("value_rub") or 0) > max_base * 1.01]
        if too_big:
            problems.append(f"стоимость бумаги больше всего портфеля ({too_big[0]})")
    return problems


# Отчёт ВТБ весит сотни килобайт. Внутри .xlsx — сжатый архив: маленький файл может
# развернуться в гигабайты и уронить сервер с 1 ГБ памяти, поэтому меряем его до открытия.
MAX_UNPACKED_BYTES = 80 * 1024 * 1024
MAX_ROWS = 50_000
MAX_CELLS = 1_000_000
MAX_SHARED_STRINGS_BYTES = 16 * 1024 * 1024


def _check_report_size(p: Path) -> None:
    try:
        with zipfile.ZipFile(p) as z:
            unpacked = sum(info.file_size for info in z.infolist())
            strings = sum(info.file_size for info in z.infolist() if info.filename.endswith("/sharedStrings.xml"))
    except zipfile.BadZipFile as exc:
        raise ValueError("Файл не похож на отчёт .xlsx") from exc
    if unpacked > MAX_UNPACKED_BYTES or strings > MAX_SHARED_STRINGS_BYTES:
        raise ValueError("Отчёт слишком большой в распакованном виде — это не похоже на отчёт ВТБ")


def _read_sheet_rows(ws: Any, *, row_budget: int, cell_budget: int) -> tuple[list[tuple], int, int]:
    ws.reset_dimensions()   # размеры в XML некоторых отчётов ВТБ не совпадают с фактическими
    rows: list[tuple] = []
    used_rows = 0
    used_cells = 0
    for row in ws.iter_rows(values_only=True):
        used_rows += 1
        if used_rows > row_budget:
            raise ValueError("В отчёте слишком много строк — это не похоже на отчёт ВТБ")
        used_cells += len(row)
        if used_cells > cell_budget:
            raise ValueError("В отчёте слишком много ячеек — это не похоже на отчёт ВТБ")
        rows.append(row)
    return rows, used_rows, used_cells


def parse_vtb_report(path: str | Path) -> dict[str, Any]:
    """Возвращает бумаги (items), шорты (shorts), деньги (cash_rub), плату за шорты (short_fees),
    оценку всего счёта (total_value_rub), дату отчёта (report_date), начало периода (period_from)
    и сделки за период (trades)."""
    p = Path(path)
    _check_report_size(p)
    wb = load_workbook(p, data_only=True, read_only=True)
    try:
        if "brokerage_report" in wb.sheetnames:
            rows, _, _ = _read_sheet_rows(wb["brokerage_report"], row_budget=MAX_ROWS, cell_budget=MAX_CELLS)
        elif len(wb.worksheets) == 1:
            rows, _, _ = _read_sheet_rows(wb.worksheets[0], row_budget=MAX_ROWS, cell_budget=MAX_CELLS)
        else:
            rem_rows, rem_cells = MAX_ROWS, MAX_CELLS
            first_rows: list[tuple] = []
            selected: list[tuple] | None = None
            for idx, ws in enumerate(wb.worksheets):
                sheet_rows, used_r, used_c = _read_sheet_rows(ws, row_budget=rem_rows, cell_budget=rem_cells)
                rem_rows -= used_r
                rem_cells -= used_c
                if idx == 0:
                    first_rows = sheet_rows
                if _find_securities_header(sheet_rows) is not None:
                    selected = sheet_rows
                    break
            rows = selected if selected is not None else first_rows
    finally:
        wb.close()
    meta = _extract_account_meta(rows)
    if _parse_securities is _ORIG_PARSE_SECURITIES:
        items, shorts, sec_issues = _parse_securities_detailed(rows)
        if sec_issues:
            raise ValueError("Ошибка чтения таблицы ценных бумаг: " + "; ".join(sec_issues))
    else:
        items, shorts = _parse_securities(rows)
    total_value_rub, total_found = _extract_total_value_detailed(rows)
    if total_found and total_value_rub is None:
        raise ValueError("В строке «ОЦЕНКА активов по Курсу» отсутствует итоговая сумма — портфель не изменён")
    sell_prices = _extract_sell_prices(rows)
    for short in shorts:
        short["entry_price"] = sell_prices.get(short["isin"])
    period_from, report_date = _extract_period(rows)
    return {
        **meta,
        "total_value_rub": total_value_rub,
        "items": items,
        "shorts": shorts,
        "cash_rub": _extract_cash(rows),   # всего, включая валюту по курсу отчёта (стоимость счёта, account_compare)
        "cash_rub_only": _extract_cash_rub_only(rows),   # только рубли (RUR): то, что можно потратить на рублёвые бумаги
        "cash_by_currency": _extract_cash_by_currency(rows),
        "short_fees": _extract_short_fees(rows),
        "report_date": report_date,
        "period_from": period_from,
        "trades": _extract_trades(rows),
        "cash_movements": _extract_cash_movements(rows),
    }


if __name__ == "__main__":
    import sys

    report = sys.argv[1] if len(sys.argv) > 1 else "report.xlsx"
    result = parse_vtb_report(report)
    print(f"Всего бумаг: {len(result['items'])}")
    print(f"Оценка активов: {result['total_value_rub']}")
    from collections import Counter

    print(Counter(i["sec_type"] for i in result["items"]))
