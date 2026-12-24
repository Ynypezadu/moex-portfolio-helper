"""Файл знаний агента (knowledge.json): переносимый опыт без личных данных.

Выгрузка берёт статистику сигналов (signal_stats) и реестр закрытых идей (PROJECT_MAP, раздел 8).
Загрузка: историю (backtest_*) принимает как свою, только если версия правила и версия оценки совпали
с кодом получателя; живые результаты дарителя кладёт в gifted_stats — это справка, на выводы
(verdict / pool / should_show) она не влияет. Решения: docs/audits/consilium-1118-summary.md.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import subprocess
from dataclasses import asdict
from pathlib import Path
from typing import Any

import db
import learning

SCHEMA_VERSION = 1
ROOT = Path(__file__).resolve().parent
KNOWLEDGE_PATH = ROOT / "knowledge.json"
PROJECT_MAP = ROOT / "docs" / "PROJECT_MAP.md"
SOURCES = ("backtest_train", "backtest_test", "live")

# Область сигнала. Список зафиксирован в тесте: новый сигнал без записи здесь — ошибка теста.
SCOPE_PORTFOLIO = {
    "llm_portfolio", "llm_portfolio_pro",
    "stock_peak", "stock_drop_watch", "bond_daily_drop", "bond_credit_stress",  # вселенная — бумаги владельца
    "issuer_news", "geo_sector_short", "geo_sector_buy", "geo_ofz_buy",
}
SCOPE_LLM = {"llm_market", "llm_outlook", "weekly_thesis", "weekly_review_idea"}


def scope_of(key: str) -> str:
    if key in SCOPE_PORTFOLIO:
        return "portfolio"
    if key in SCOPE_LLM:
        return "llm"
    return "market"


# Какие числовые константы learning.py задают порог именно этого сигнала (по backtest.py).
# Сигналы вне списка берут пороги только из параметров Signal.
_RULE_CONSTANTS: dict[str, tuple[str, ...]] = {
    "stock_spike_short": ("SPIKE_PCT", "TOP_LIQUID_STOCKS"),
    "stock_dip_buy": ("DIP_PCT", "TOP_LIQUID_STOCKS"),
    "ofz_yield_buy": ("OFZ_MIN_YIELD",),
    "anomaly_up_short": ("ANOMALY_MOVE_PCT", "ANOMALY_VS_INDEX_PCT"),
    "anomaly_down_buy": ("ANOMALY_MOVE_PCT", "ANOMALY_VS_INDEX_PCT"),
    "stock_peak": ("PORTFOLIO_STOCK_MOVE_PCT",),
    "stock_drop_watch": ("PORTFOLIO_STOCK_MOVE_PCT",),
    "bond_credit_stress": ("STRESS_PRICE_MAX", "STRESS_YTM_MIN", "DEFAULT_PRICE_MIN"),
    "big_up_short": ("BIG_MOVE_PCT",),
    "big_down_buy": ("BIG_MOVE_PCT",),
    "momentum_buy": ("MOMENTUM_LOOKBACK", "MOMENTUM_SKIP", "MOMENTUM_TOP"),
    "bond_yield_jump": ("YIELD_JUMP_PP", "YIELD_JUMP_DAYS", "YIELD_JUMP_FROM_MAX", "DEFAULT_PRICE_MIN"),
}


def _hash(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:12]


def rule_params(signal: learning.Signal) -> dict[str, Any]:
    params = asdict(signal)
    params.pop("title", None)
    return params


def rule_rev(signal: learning.Signal) -> str:
    consts = {name: getattr(learning, name) for name in _RULE_CONSTANTS.get(signal.key, ())}
    return _hash({"params": rule_params(signal), "constants": consts})


# Метод оценки статистики: 2 — независимые блоки дней входа и нейтральная полоса (18.11.2026);
# 3 — то же, но издержки по умолчанию 0,4% за круг (тариф ВТБ 0,2%×2; в методе 2 было 0,1%) — 18.11.2026, вечер.
# Файл знаний старого метода (n по перекрывающимся случаям) не принимается как своя история;
# строки метода 2 в файл знаний не идут, пока их не пересчитает бэктест (1-го числа) или цикл обучения
EVAL_METHOD = 3


def eval_rev(signal: learning.Signal) -> str:
    return _hash({
        "method": EVAL_METHOD,
        "commission": learning.COMMISSION_PCT,
        "borrow": learning.SHORT_BORROW_ANNUAL_PCT,
        "neutral_band": learning.NEUTRAL_BAND_PCT,
        "benchmark": signal.benchmark,
        "horizon": signal.horizon_days,
    })


def _git_hash() -> str | None:
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True,
                             text=True, timeout=5)
        return out.stdout.strip() or None if out.returncode == 0 else None
    except Exception:  # noqa: BLE001
        return None


def _block(row: sqlite3.Row) -> dict[str, Any]:
    return {"n": row["n"], "hits": row["hits"], "ties": row["ties"] if "ties" in row.keys() else 0, "mean": row["mean_excess"], "sd": row["std_excess"],
            "period_from": row["period_from"], "period_to": row["period_to"]}


def _verdict_asof(blocks: dict[str, dict[str, Any]]) -> dict[str, Any]:
    per_source = {src: {"n": b["n"], "hits": b["hits"], "ties": b.get("ties", 0), "mean_excess": b["mean"], "std_excess": b["sd"]}
                  for src, b in blocks.items()}
    v = learning.verdict(per_source)
    return {"status": v["status"], "t": v["t"], "note": "справка на дату выгрузки, не вывод получателя"}


def research_rows(path: Path = PROJECT_MAP) -> list[dict[str, Any]]:
    """Строки таблицы раздела 8 PROJECT_MAP: идея | итог | где."""
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    in_section = False
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("## "):
            in_section = line.startswith("## 8.")
            continue
        if line.startswith("### "):
            in_section = False
        if not in_section or not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 3 or cells[0] in ("Идея", "") or set(cells[0]) <= set("-: "):
            continue
        rows.append({"hypothesis": cells[0], "conclusion": cells[1], "report": cells[2], "reopen_if": None})
    return rows


def export_knowledge(conn: sqlite3.Connection, project_map: Path = PROJECT_MAP) -> dict[str, Any]:
    conn.row_factory = sqlite3.Row
    # Только текущая версия правила и только строки, посчитанные ТЕКУЩИМ методом оценки (eval_method): строки, оставшиеся
    # от метода до 18.11.2026 (NULL), под новой меткой в файл не попадут (аудит 18.11, С1)
    stats = [r for r in conn.execute("SELECT * FROM signal_stats ORDER BY signal_type, source").fetchall()
             if ("rule_rev" not in r.keys() or r["rule_rev"] in ("", learning.current_rule_rev(r["signal_type"])))
             and ("eval_method" in r.keys() and r["eval_method"] == EVAL_METHOD)]
    by_signal: dict[str, dict[str, sqlite3.Row]] = {}
    for r in stats:
        by_signal.setdefault(r["signal_type"], {})[r["source"]] = r
    as_of = max((r["updated_at"] for r in stats), default=None)
    signals = []
    for key, sig in learning.SIGNALS.items():
        if not sig.tradeable:
            continue
        scope = scope_of(key)
        blocks = {}
        for src, row in by_signal.get(key, {}).items():
            if src == "live" and scope == "portfolio":
                continue  # живые результаты по бумагам владельца не выгружаем
            blocks[src] = _block(row)
        signals.append({
            "signal_id": key,
            "title": sig.title,
            "horizon_days": sig.horizon_days,
            "benchmark": sig.benchmark,
            "rule_params": rule_params(sig),
            "rule_rev": rule_rev(sig),
            "eval_rev": eval_rev(sig),
            "scope": scope,
            "portable": scope == "market",
            "blocks": blocks,
            "status_asof": _verdict_asof(blocks),
        })
    return {
        "schema_version": SCHEMA_VERSION,
        "as_of": as_of[:10] if as_of else None,
        "exporter": _git_hash(),
        "signals": signals,
        "research": research_rows(project_map),
    }


def write_knowledge(path: Path | str, conn: sqlite3.Connection) -> dict[str, Any]:
    data = export_knowledge(conn)
    p = Path(path)
    try:  # хэш коммита меняется при каждом коммите: если больше ничего не изменилось, файл не трогаем
        old = json.loads(p.read_text(encoding="utf-8"))
        if {**old, "exporter": None} == {**data, "exporter": None}:
            data["exporter"] = old.get("exporter")
    except (OSError, ValueError):
        pass
    Path(path).write_text(json.dumps(data, sort_keys=True, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return data


def import_knowledge(conn: sqlite3.Connection, data: dict[str, Any]) -> dict[str, int]:
    """Загружает знания. Своё не трогает; live дарителя — только в gifted_stats."""
    if data.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(f"неизвестная версия файла знаний: {data.get('schema_version')}")
    conn.executescript(db.KNOWLEDGE_DDL)
    as_of = data.get("as_of") or ""
    done = {"history_imported": 0, "gifted": 0, "research": 0}
    for item in data.get("signals", []):
        sig = learning.SIGNALS.get(item.get("signal_id"))
        if sig is None:
            continue
        blocks = item.get("blocks") or {}
        same = item.get("rule_rev") == rule_rev(sig) and item.get("eval_rev") == eval_rev(sig)
        if same and scope_of(sig.key) == "market" and item.get("portable"):
            for src in ("backtest_train", "backtest_test"):
                b = blocks.get(src)
                if not b:
                    continue
                if conn.execute("SELECT 1 FROM signal_stats WHERE signal_type=? AND source=? AND rule_rev=?",
                                (sig.key, src, rule_rev(sig))).fetchone():
                    continue
                conn.execute(
                    "INSERT INTO signal_stats (signal_type, source, n, hits, ties, mean_excess, std_excess, "
                    "period_from, period_to, updated_at, rule_rev, eval_method) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (sig.key, src, b["n"], b["hits"], b.get("ties", 0), b.get("mean"), b.get("sd"),
                     b.get("period_from"), b.get("period_to"), f"{as_of}T00:00:00", rule_rev(sig), EVAL_METHOD))
                done["history_imported"] += 1
        live = blocks.get("live")
        if live and scope_of(sig.key) != "portfolio":
            cur = conn.execute(
                "INSERT OR IGNORE INTO gifted_stats (signal_id, rule_rev, eval_rev, n, hits, mean, sd, "
                "period_from, period_to, as_of) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (sig.key, item.get("rule_rev"), item.get("eval_rev"), live["n"], live["hits"], live.get("mean"),
                 live.get("sd"), live.get("period_from"), live.get("period_to"), as_of))
            done["gifted"] += cur.rowcount
    for r in data.get("research", []):
        if not r.get("hypothesis"):
            continue
        conn.execute(
            "INSERT INTO research_registry (hypothesis, conclusion, report, reopen_if) VALUES (?,?,?,?) "
            "ON CONFLICT(hypothesis) DO UPDATE SET conclusion=excluded.conclusion, report=excluded.report, "
            "reopen_if=excluded.reopen_if",
            (r["hypothesis"], r.get("conclusion"), r.get("report"), r.get("reopen_if")))
        done["research"] += 1
    conn.commit()
    return done


def import_knowledge_if_present(path: Path | str = KNOWLEDGE_PATH) -> dict[str, int] | None:
    """Вызов при старте приложения: ошибка не должна ронять запуск."""
    try:
        p = Path(path)
        if not p.exists():
            return None
        data = json.loads(p.read_text(encoding="utf-8"))
        with db.get_conn() as conn:
            result = import_knowledge(conn, data)
        print(f"[knowledge] загружено: {result}")
        return result
    except Exception as exc:  # noqa: BLE001
        print(f"[knowledge] ошибка загрузки: {exc}")
        return None
