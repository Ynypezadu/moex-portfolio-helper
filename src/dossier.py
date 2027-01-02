"""«Дело» эмитента: 5–10 строк о прошлом компании из того, что агент уже собрал.

Источники только свои, без нейросети: дивиденды (кэш dohod.ru), цена за год (daily_bars), тревоги разведки
(issuer_reports), официальные раскрытия (лента АЗИПИ), сырые новости (news_raw) и прошлые идеи агента
с их итогом (sent_ideas). Всё строго из прошлого — подглядывания в будущее нет.

Дело показывается нейросети при второй проверке идеи и в советах по портфелю, а пользователю — коротко
под важным раскрытием в Telegram. Цель — не новые идеи, а меньше ошибок от незнания истории компании.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

import db

MAX_LINES = 10
FORMS_DAYS = 90        # сырые новости news_raw за столько дней
SCOUT_DAYS = 90        # тревоги разведки
DISCLOSURE_DAYS = 60   # раскрытия
STALE_BAR_DAYS = 10    # последняя свеча старше — строку цены не показываем
_ANALYST_FORECAST_RE = re.compile(
    r"(?<![A-Za-zА-Яа-яЁё0-9])("
    r"аналитик\w*\s+(?:ждут|жд[её]т|ожида(?:ют|ет)|прогнозир\w*|повысил\w*\s+целев\w*|понизил\w*\s+целев\w*"
    r"|рекоменд\w*|оценил\w*\s+потенциал|назвал\w*\s+целев\w*|дал\w*\s+прогноз|предрек\w*)"
    r"|прогноз\w*\s+аналитик\w*"
    r")",
    re.IGNORECASE,
)  # чужой прогноз — не история компании
_net_failed: dict[str, date] = {}           # неудачные сетевые запросы — не повторять в тот же день
NET_FAILED_TTL_DAYS = 2                     # сколько дней отметка о сбое занимает память


def _prune_net_failed(today: date) -> None:
    """Выбросить отметки о сбоях старше TTL: словарь живёт всё время работы процесса."""
    cutoff = today - timedelta(days=NET_FAILED_TTL_DAYS)
    for k in [k for k, v in _net_failed.items() if v < cutoff]:
        _net_failed.pop(k, None)


def _aliases(name: str | None) -> list[str]:
    from agent_brain import issuer_aliases  # здесь: agent_brain сам импортирует dossier
    return issuer_aliases(name)


def _num(x: float) -> str:
    return f"{x:,.2f}".replace(",", " ").replace(".", ",").rstrip("0").rstrip(",")


def _is_fund(item: dict[str, Any]) -> bool:
    name = (item.get("name") or "").upper()
    return "ETF" in name or "БПИФ" in name or "ПИФ" in name.split()


def _code(item: dict[str, Any]) -> str | None:
    """Код бумаги, как его кэширует лента раскрытий: тикер у акций, ISIN у облигаций."""
    if item.get("sec_type") == "stock" and item.get("secid"):
        return item["secid"]
    return item.get("isin") or item.get("secid")


# ---------- части дела ----------

def dividends_line(item: dict[str, Any], today: date, *, allow_net: bool = True) -> str | None:
    secid = item.get("secid")
    if item.get("sec_type") != "stock" or not secid or _is_fund(item):
        return None
    import market_history  # сеть только при пустом/старом кэше, раз в неделю
    _prune_net_failed(today)
    key = f"div:{secid}"
    try:
        if not allow_net or _net_failed.get(key) == today:  # сайт сегодня уже не ответил или сеть запрещена — только кэш
            raw = (db.get_state(f"dividends:{secid}") or {}).get("items")
        else:
            before = db.get_state(f"dividends:{secid}")
            raw = market_history.get_dividends(secid)
            if db.get_state(f"dividends:{secid}") == before and not market_history.dividends_fresh(secid):
                _net_failed[key] = today
        if raw is None:
            return None
        divs = sorted((d for d in raw
                       if d.get("record_date") and isinstance(d.get("amount"), (int, float))
                       and d["record_date"] <= today.isoformat()), key=lambda d: d["record_date"])
    except Exception as exc:  # noqa: BLE001
        print(f"[dossier] дивиденды {secid}: {exc}")
        return None
    if allow_net and not market_history.dividends_loaded(secid):
        return None
    if not divs:
        return "Дивиденды: выплат в истории нет."
    last = divs[-3:]
    paid = ", ".join(f"{d['record_date'][:7]} — {_num(d['amount'])} ₽" for d in reversed(last))
    year_ago = (today - timedelta(days=365)).isoformat()
    in_year = [d["amount"] for d in divs if d["record_date"] > year_ago]
    year_sum = sum(in_year)
    try:
        price = float(item.get("live_price") or item.get("report_price") or item.get("price") or 0)
    except (TypeError, ValueError):
        price = 0.0
    tail = ""
    if year_sum and price > 0:
        # Число выплат видно: сдвиг отсечки может вместить в 12 мес. две годовые или ни одной
        share = f"{year_sum / price * 100:.1f}".replace(".", ",")
        tail = f"; за 12 мес. {len(in_year)} выпл. на {_num(year_sum)} ₽ ≈ {share}% от цены"
        # «Обычная» выплата — медиана 8 выплат до последних 12 мес. (старые копеечные выплаты не в счёт)
        before = [d["amount"] for d in divs if d["record_date"] <= year_ago][-8:]
        usual = sorted(before)[len(before) // 2] if len(before) >= 3 else None
        if usual and max(in_year) > 3 * usual:
            tail += " (среди них разовая крупная выплата — повторения не ждать)"
    elif not year_sum:
        tail = "; за последние 12 мес. выплат не было"
    return f"Дивиденды (последние): {paid}{tail}."


def price_line(item: dict[str, Any], today: date, db_path: Any = None) -> str | None:
    secid = item.get("secid")
    if not secid:
        return None
    since = (today - timedelta(days=365)).isoformat()
    with db.get_conn(db_path) as conn:
        rows = conn.execute(
            "SELECT trade_date, close FROM daily_bars WHERE secid = ? AND trade_date >= ? AND trade_date <= ? "
            "AND close > 0 ORDER BY trade_date", (secid, since, today.isoformat())).fetchall()
    if len(rows) < 120:  # меньше полугода истории — не показываем, чтобы не вводить в заблуждение
        return None
    if (today - date.fromisoformat(rows[-1]["trade_date"][:10])).days > STALE_BAR_DAYS:
        return None  # свечи давно не обновлялись — цена «сейчас» была бы неправдой
    closes = [r["close"] for r in rows]
    stype = item.get("sec_type")
    # Акция: скачок больше чем вдвое за день — почти наверняка дробление, цены не сопоставимы.
    # У облигаций такой обвал — дефолт, его как раз надо показать.
    if stype == "stock" and any(b / a > 2.0 or b / a < 0.5 for a, b in zip(closes, closes[1:])):
        return None
    first, last = closes[0], closes[-1]
    try:
        live = float(item.get("live_price") or 0)
    except (TypeError, ValueError):
        live = 0.0
    if live > 0 and 0.5 < live / last < 2.0:
        last = live  # «сейчас» — та же цена, от которой считается дивидендная доходность
    unit = {"stock": " ₽", "bond": "% номинала", "eurobond": "% номинала"}.get(stype or "", "")
    label = "Цена за год" if len(rows) >= 230 else f"Цена с {rows[0]['trade_date'][:7]}"
    change = round((last / first - 1) * 100)
    return (f"{label}: {'без изменений' if change == 0 else f'{change:+d}%'} (без учёта выплат); сейчас {_num(last)}{unit}, "
            f"за период максимум {_num(max(closes + [last]))}, минимум {_num(min(closes + [last]))}.")


def scout_lines(item: dict[str, Any], now: datetime, db_path: Any = None) -> list[str]:
    keys = _aliases(item.get("name"))
    if not keys:
        return []
    since = (now - timedelta(days=SCOUT_DAYS)).isoformat()
    reports = [r for r in db.get_issuer_reports(since, db_path=db_path) if (r["issuer"] or "").upper() in keys]
    alarms = [r for r in reports if r["severity"] in ("warning", "critical") and r["summary"]]
    if not alarms:
        return []
    out = [f"Разведка {r['created_at'][:10]} [{r['severity']}]: {r['summary'][:220]}" for r in alarms[:2]]
    if reports[0]["severity"] not in ("warning", "critical"):  # отчёты — от новых к старым
        out.append(f"Разведка {reports[0]['created_at'][:10]}: позже новых тревог не нашла.")
    return out


def _inn(code: str, raw_path: Any = None, *, allow_net: bool = True) -> str | None:
    """ИНН из кэша ленты раскрытий; при allow_net=True и промахе — один запрос в ISS и в кэш."""
    import disclosure_feed as df
    today = date.today()
    _prune_net_failed(today)  # до первого обращения к _net_failed
    if not allow_net and not df._path(raw_path).exists():
        return None
    try:
        with closing(df._conn(raw_path)) as c, c:
            r = c.execute("SELECT inn, checked_at FROM issuer_inn WHERE code = ?", (code,)).fetchone()
            if r is not None:
                if r["inn"]:
                    return r["inn"]
                try:
                    if datetime.now(timezone.utc) - datetime.fromisoformat(r["checked_at"]) < timedelta(days=1):
                        return None
                except (TypeError, ValueError):
                    pass
            if not allow_net or _net_failed.get(f"inn:{code}") == today:
                return None
            _net_failed[f"inn:{code}"] = today  # снимем отметку при успехе
            inn = df._iss_inn(code)
            _net_failed.pop(f"inn:{code}", None)
            c.execute("INSERT OR REPLACE INTO issuer_inn (code, inn, checked_at) VALUES (?,?,?)",
                      (code, inn, datetime.now(timezone.utc).isoformat()))
            return inn
    except Exception as exc:  # noqa: BLE001
        print(f"[dossier] ИНН {code}: {exc}")
        return None


def _parse_iso_dt(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def disclosure_lines(item: dict[str, Any], now: datetime, raw_path: Any = None,
                     skip_msg: int | None = None, *, allow_net: bool = True) -> list[str]:
    import disclosure_feed as df
    code = _code(item)
    if _is_fund(item):
        return []  # ИНН фонда — это ИНН управляющей компании, её раскрытия не про фонд
    if not code or not df._path(raw_path).exists():
        return []
    inn = _inn(code, raw_path, allow_net=allow_net)
    if not inn:
        return []
    since = (now - timedelta(days=DISCLOSURE_DAYS)).isoformat()
    try:
        with closing(df._conn(raw_path)) as c:
            rows = c.execute(
                "SELECT msg_id, published, title FROM disclosures WHERE inn = ? AND published >= ? "
                "ORDER BY published DESC LIMIT 6", (inn, since)).fetchall()
    except sqlite3.Error as exc:
        print(f"[dossier] раскрытия {code}: {exc}")
        return []
    titles: list[str] = []
    seen: set[str] = set()
    for r in rows:
        if r["msg_id"] == skip_msg:
            continue
        pub_dt = _parse_iso_dt(r["published"])
        if pub_dt is None:
            continue
        day = pub_dt.astimezone(df.MSK)
        t = f"{day:%d.%m} {r['title'][:80]}"
        if r["title"] not in seen:
            seen.add(r["title"])
            titles.append(t)
    if not titles:
        return []
    return ["Раскрытия за 2 мес.: " + "; ".join(titles[:3]) + "."]


def _news_match_keys(item: dict[str, Any]) -> list[str]:
    """Алиасы эмитента, тикер от 3 символов и полное «СБЕРБАНК» для целого слова/основы в заголовке."""
    keys = [k.upper().replace("Ё", "Е") for k in _aliases(item.get("name")) if k]
    secid = str(item.get("secid") or "").strip().upper().replace("Ё", "Е")
    if len(secid) >= 3 and secid not in keys:
        keys.append(secid)
    # issuer_aliases("Сбербанк") даёт только «СБЕР»; точечно добавляем «СБЕРБАНК», не возвращая общие слова
    if "СБЕР" in keys and "СБЕРБАНК" not in keys:
        keys.append("СБЕРБАНК")
    return keys


def _title_has_whole_key(title: str, keys: list[str]) -> bool:
    """Алиас или тикер в заголовке: с коротким падежным окончанием для кириллических основ, иначе целым словом."""
    text = (title or "").upper().replace("Ё", "Е")
    words = set(re.findall(r"[A-ZА-Я0-9]+", text))
    for key in keys:
        if not key:
            continue
        if not re.fullmatch(r"[A-ZА-Я0-9]+", key):
            parts = re.findall(r"[A-ZА-Я0-9]+", key)
            if not parts:
                continue
            tail = r"[А-Я]{0,3}" if len(parts) > 1 and len(parts[-1]) >= 4 and re.fullmatch(r"[А-Я]+", parts[-1]) else ""
            pat = r"(?<![A-ZА-Я0-9])" + r"[^A-ZА-Я0-9]+".join(re.escape(p) for p in parts) + tail + r"(?![A-ZА-Я0-9])"
            if re.search(pat, text):
                return True
        elif len(key) >= 5 and re.fullmatch(r"[А-Я]+", key):
            if any(w.startswith(key) and len(w) - len(key) <= 3 for w in words):
                return True
        elif key in words:
            return True
    return False


def news_lines(item: dict[str, Any], now: datetime, db_path: Any = None, raw_path: Any = None) -> list[str]:
    keys = _news_match_keys(item)
    if not keys:
        return []
    path = Path(raw_path) if raw_path else db.raw_news_path()
    if not path.exists():
        return []
    from weekly_review import EXCLUDED_RAW_SOURCES  # локально: без цикла импорта на уровне модуля
    ref_now = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
    since_dt = ref_now - timedelta(days=FORMS_DAYS)
    since = since_dt.astimezone(timezone.utc).isoformat()
    try:
        with closing(sqlite3.connect(path, timeout=30.0)) as conn:
            conn.row_factory = sqlite3.Row
            has_tbl = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='news_raw'"
            ).fetchone()
            if not has_tbl:
                return []
            # Грубый отбор: битый published не должен выпасть до отката на first_seen_at
            rows = conn.execute(
                "SELECT id, source, title, published, first_seen_at FROM news_raw "
                "WHERE first_seen_at >= ? OR (published IS NOT NULL AND published != '' AND published >= ?)",
                (since, since[:10]),
            ).fetchall()
    except sqlite3.Error as exc:
        print(f"[dossier] новости: {exc}")
        return []
    candidates: list[tuple[datetime, int, Any]] = []
    for r in rows:
        source = (r["source"] or "").strip()
        if source in EXCLUDED_RAW_SOURCES:
            continue
        title_raw = r["title"] or ""
        if _ANALYST_FORECAST_RE.search(title_raw):
            continue
        if not _title_has_whole_key(title_raw, keys):
            continue
        dt = _parse_iso_dt(r["published"]) or _parse_iso_dt(r["first_seen_at"])
        if dt is None or dt < since_dt or dt > ref_now + timedelta(days=1):
            continue
        candidates.append((dt, int(r["id"] or 0), r))

    candidates.sort(key=lambda x: (x[0], x[1]), reverse=True)

    out: list[str] = []
    seen: list[tuple[str, date, str]] = []
    for dt, _, r in candidates:
        title = " ".join((r["title"] or "").lower().split())
        event_day = dt.astimezone(timezone.utc).date()
        src = (r["source"] or "").strip().lower()
        is_dup = False
        for prev_title, prev_day, prev_src in seen:
            if SequenceMatcher(None, title, prev_title).ratio() <= 0.55:
                continue
            if event_day == prev_day:
                is_dup = True
                break
            if src and prev_src and src != prev_src and abs((event_day - prev_day).days) <= 1:
                is_dup = True
                break
        if is_dup:
            continue  # одна и та же новость у разных источников в ту же дату
        seen.append((title, event_day, src))
        out.append(f"{event_day:%d.%m} {(r['title'] or '')[:90]}")
        if len(out) >= 3:
            break
    return ["Новости: " + "; ".join(out) + "."] if out else []


def ideas_line(item: dict[str, Any], db_path: Any = None) -> str | None:
    """Чем кончались прошлые идеи агента по этой бумаге (только оценённые, против индекса после издержек)."""
    keys = {k.upper() for k in (item.get("isin"), item.get("secid")) if k}
    if not keys:
        return None
    marks = ",".join("?" * len(keys))
    with db.get_conn(db_path) as conn:
        rows = conn.execute(
            f"SELECT excess_pct, evaluated_at FROM sent_ideas WHERE in_stats = 1 AND "
            f"(UPPER(isin) IN ({marks}) OR UPPER(secid) IN ({marks}) OR UPPER(ticker_or_isin) IN ({marks}))",
            [*keys, *keys, *keys]).fetchall()
    done = [r["excess_pct"] for r in rows if r["evaluated_at"] and r["excess_pct"] is not None]
    pending = len(rows) - len(done)
    if not rows:
        return None
    parts = []
    if done:
        wins = sum(1 for x in done if x > 0)
        parts.append(f"оценено {len(done)}, в плюсе к индексу {wins}, в среднем {sum(done) / len(done):+.1f}%")
    if pending:
        parts.append(f"ещё на проверке {pending}")
    note = " (мало случаев — не вывод)" if len(done) < 5 else ""
    return "Прошлые идеи агента по бумаге: " + ", ".join(parts) + note + "."


def fns_debt_line(item: dict[str, Any], db_path: Any = None, raw_path: Any = None,
                  today: date | None = None) -> str | None:
    """Справочная строка о налоговой недоимке ФНС (если превышает порог)."""
    import fns_debt
    return fns_debt.dossier_line(item, db_path=db_path, raw_path=raw_path, today=today)


GIRBO_WC_GAP_PP = 20.0


def _girbo_dir() -> Path:
    env_dir = (os.getenv("AUTEMN_GIRBO_DIR") or "").strip()
    if env_dir:
        return Path(env_dir)
    root = Path(__file__).resolve().parent
    data_dir = root / "data" / "girbo"
    return data_dir if data_dir.exists() else root / "Autemn-research" / "altdata" / "girbo"


def _num_girbo(dct: dict[str, Any] | None, key: str) -> float | None:
    if not isinstance(dct, dict):
        return None
    v = dct.get(key)
    if v is None or isinstance(v, bool):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def girbo_wc_gap(item: dict[str, Any], today: date, raw_path: Any = None,
                 girbo_dir: Path | None = None, *, allow_net: bool = True,
                 include_below_threshold: bool = False) -> tuple[int, float] | None:
    """N064: возвращает (год_отчёта, разница_пп), если запасы+дебиторка (1210+1230) выросли быстрее выручки (2110) > 20 п.п."""
    code = _code(item)
    inn = str(item.get("inn") or "").strip() or (_inn(code, raw_path, allow_net=allow_net) if code else None)
    if not inn:
        return None
    path = (girbo_dir or _girbo_dir()) / f"{inn}.json"
    if not path.exists():
        return None
    try:
        cache = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(cache, dict) or cache.get("status") != "ok":
        return None
    best: tuple[tuple[int, date], int, dict[str, Any]] | None = None
    for rep in cache.get("reports") or []:
        if rep.get("published") is False:
            continue
        try:
            per = int(rep.get("period"))
            pub_dt = date.fromisoformat(str(rep.get("publishedCorrectionDate") or rep.get("actualBfoDate"))[:10])
        except (TypeError, ValueError):
            continue
        if per < today.year - 2 or pub_dt > today:
            continue
        corr = next(
            (tc["correction"] for tc in (rep.get("typeCorrections") or [])
             if isinstance(tc, dict) and isinstance(tc.get("correction"), dict)),
            None,
        )
        if corr is not None and (best is None or (per, pub_dt) > best[0]):
            best = ((per, pub_dt), per, corr)
    if best is None:
        return None
    _, per, corr = best
    bal = corr.get("balance") or {}
    fin = corr.get("financialResult") or {}
    c1210, c1230 = _num_girbo(bal, "current1210"), _num_girbo(bal, "current1230")
    p1210, p1230 = _num_girbo(bal, "previous1210"), _num_girbo(bal, "previous1230")
    if None in (c1210, c1230, p1210, p1230):
        return None
    wc_c = c1210 + c1230
    wc_p = p1210 + p1230
    rv_c = _num_girbo(fin, "current2110")
    rv_p = _num_girbo(fin, "previous2110")
    if wc_p <= 0 or rv_c is None or rv_p is None or rv_p <= 0:
        return None
    diff_pp = ((wc_c / wc_p - 1.0) - (rv_c / rv_p - 1.0)) * 100.0
    if include_below_threshold or diff_pp > GIRBO_WC_GAP_PP:
        return (per, diff_pp)
    return None


def refresh_girbo_cache(
    inns: list[str] | set[str] | None = None,
    *,
    girbo_dir: Path | None = None,
    max_age_days: int = 30,
    limit: int = 15,
    pause_sec: float = 1.5,
    fetch_json: Any = None,
) -> dict[str, int]:
    """Тихо докачивает отсутствующие или устаревшие (> max_age_days) отчёты ГИРБО в data/girbo."""
    import re
    import time
    import urllib.parse
    import urllib.request

    if inns is None:
        import fns_debt
        inns = fns_debt.known_issuer_inns()
    env_dir = (os.getenv("AUTEMN_GIRBO_DIR") or "").strip()
    target_dir = girbo_dir or (Path(env_dir) if env_dir else Path(__file__).resolve().parent / "data" / "girbo")
    target_dir.mkdir(parents=True, exist_ok=True)
    now_ts = time.time()
    max_age_sec = max_age_days * 86400

    def _default_get(url: str) -> Any:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _atomic_write(path: Path, data: dict[str, Any]) -> None:
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)

    getter = fetch_json or _default_get
    fetched = skipped = notfound = errors = attempts = 0
    for inn in sorted({str(x).strip() for x in inns if re.fullmatch(r"\d{10}(\d{2})?", str(x).strip())}):
        if attempts >= limit:
            break
        out_path = target_dir / f"{inn}.json"
        if out_path.exists() and (now_ts - out_path.stat().st_mtime) < max_age_sec:
            skipped += 1
            continue
        attempts += 1
        try:
            q = urllib.parse.quote(inn)
            search = getter(f"https://bo.nalog.gov.ru/advanced-search/organizations/search?query={q}&page=0&size=5")
            hit = [x for x in (search or {}).get("content", []) if re.sub(r"<[^>]+>", "", str(x.get("inn") or "")) == inn]
            if not hit:
                _atomic_write(out_path, {"inn": inn, "status": "notfound", "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%S")})
                notfound += 1
            else:
                org = hit[0]
                if pause_sec > 0:
                    time.sleep(pause_sec)
                reports = getter(f"https://bo.nalog.gov.ru/nbo/organizations/{org['id']}/bfo")
                if not isinstance(reports, list):
                    errors += 1
                    continue
                payload = {
                    "inn": inn,
                    "status": "ok",
                    "orgId": org.get("id"),
                    "shortName": org.get("shortName"),
                    "ogrn": org.get("ogrn"),
                    "statusCode": org.get("statusCode"),
                    "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    "reports": reports,
                }
                _atomic_write(out_path, payload)
                fetched += 1
            if pause_sec > 0:
                time.sleep(pause_sec)
        except Exception:  # noqa: BLE001
            errors += 1
    return {"fetched": fetched, "notfound": notfound, "skipped": skipped, "errors": errors}


def girbo_wc_line(item: dict[str, Any], today: date, raw_path: Any = None,
                  girbo_dir: Path | None = None, *, allow_net: bool = True) -> str | None:
    """N064: предупреждение по ГИРБО, если запасы+дебиторка (1210+1230) растут быстрее выручки (2110) > 20 п.п."""
    gap = girbo_wc_gap(item, today, raw_path=raw_path, girbo_dir=girbo_dir, allow_net=allow_net)
    if gap is None:
        return None
    per, diff_pp = gap
    return f"ГИРБО (отчёт {per} г.): запасы и дебиторка выросли быстрее выручки на +{diff_pp:.0f} п.п. (предупреждение)."


def detective_line(item: dict[str, Any], today: date) -> str | None:
    """Справочная строка о тихом карандаше детектива просадки (с подтверждённой опасной причиной или без неё)."""
    import default_risk
    entries = default_risk.load_detective_tainted(today)
    if not entries:
        return None
    isin = str(item.get("isin") or "").strip().upper()
    secid = str(item.get("secid") or "").strip().upper()
    eid = str(item.get("emitter_id") or "").strip()
    keys = set(_aliases(item.get("name")))
    for d in entries.values():
        d_isin = str(d.get("isin") or "").upper()
        d_secid = str(d.get("secid") or "").upper()
        d_eid = str(d.get("emitter_id") or "").strip()
        d_key = str(d.get("issuer_key") or "").upper()
        matched = (
            (isin and d_isin == isin)
            or (secid and d_secid == secid)
            or (eid and d_eid == eid)
            or (d_key and d_key in keys)
        )
        if matched:
            tail = f" ({d['summary'][:160]})" if d.get("summary") else ""
            if d.get("dangerous"):
                return f"Детектив просадки ({d.get('date') or '—'}): подтверждена опасная причина, тихий карандаш до {d.get('until') or '—'}{tail}."
            return f"Детектив просадки ({d.get('date') or '—'}): подтверждённой опасной причины не найдено, тихий карандаш до {d.get('until') or '—'}{tail}."
    return None


REVIEW_DAYS = 30


def weekly_review_lines(item: dict[str, Any], today: date, db_path: Any = None) -> list[str]:
    """Недавние важные факты по эмитенту из еженедельных обзоров (weekly_reviews)."""
    since = (today - timedelta(days=REVIEW_DAYS)).isoformat()
    reviews = [r for r in db.get_weekly_reviews(limit=4, db_path=db_path) if (r.get("week") or "") >= since]
    if not reviews:
        return []
    from weekly_review import matching_positions

    matched: list[tuple[int, str, dict[str, Any]]] = []
    for r in reviews:
        week = str(r.get("week") or "")
        raw_facts = r.get("facts")
        if not isinstance(raw_facts, list):
            continue
        for f in raw_facts:
            if not isinstance(f, dict) or not f.get("summary"):
                continue
            imp = str(f.get("importance") or "").lower()
            if imp not in ("важно", "заметно"):
                continue
            if matching_positions(f.get("ticker"), f.get("issuer"), [item]):
                matched.append((0 if imp == "важно" else 1, week, f))
    matched.sort(key=lambda x: x[1], reverse=True)
    matched.sort(key=lambda x: x[0])
    out: list[str] = []
    for _, week, f in matched[:2]:
        cat = f.get("category") or "факт"
        out.append(f"Обзор недели ({week}): [{cat}] {str(f['summary'])[:200]}")
    return out


# ---------- сборка ----------

RATING_STALE_DAYS = 45


def _fmt_ddmmyyyy(iso_day: str | None) -> str | None:
    if not iso_day or len(str(iso_day)) < 10:
        return None
    s = str(iso_day)[:10]
    try:
        d = date.fromisoformat(s)
        return d.strftime("%d.%m.%Y")
    except ValueError:
        return None


def _rating_meta(item: dict[str, Any], *, today: date, db_path: Any = None) -> dict[str, Any]:
    isin = str(item.get("isin") or "").strip().upper()
    secid = str(item.get("secid") or "").strip().upper()
    ratings = db.get_ratings(db_path=db_path) if db_path else db.get_ratings()
    rate_info = ratings.get(isin) or ratings.get(secid) or {}
    rating = rate_info.get("rating")
    details = rate_info.get("details")
    raw_updated = str(rate_info.get("updated_at") or "")[:10] or None
    obs = None
    try:
        obs = db.get_latest_rating_observation(isin or secid, db_path=db_path)
    except Exception:  # noqa: BLE001
        obs = None
    obs_date = str((obs or {}).get("observed_at") or "")[:10] or None
    obs_status = (obs or {}).get("status")

    def _age(d_str: str | None) -> int | None:
        if not d_str:
            return None
        try:
            return (today - date.fromisoformat(d_str[:10])).days
        except ValueError:
            return None

    if rating:
        updated_at = raw_updated
        age_days = _age(updated_at)
        rating_status = "stale" if (age_days is not None and age_days > RATING_STALE_DAYS) else "fresh"
    elif obs_status == "revoked":
        updated_at = obs_date or raw_updated
        age_days = _age(updated_at)
        rating_status = "revoked"
    else:
        updated_at = raw_updated
        age_days = _age(updated_at)
        rating_status = "none"
    return {
        "rating": rating,
        "rating_details": details,
        "rating_updated_at": updated_at,
        "rating_age_days": age_days,
        "rating_status": rating_status,
    }


def rating_line(item: dict[str, Any], today: date, db_path: Any = None) -> str | None:
    """Предупреждение в деле, если рейтинг устарел или отозван."""
    meta = _rating_meta(item, today=today, db_path=db_path)
    dt_txt = _fmt_ddmmyyyy(meta.get("rating_updated_at"))
    if meta["rating_status"] == "stale":
        when = f" от {dt_txt}" if dt_txt else ""
        age = meta.get("rating_age_days")
        age_txt = f" ({age} дн. назад)" if age is not None else ""
        return f"Кредитный рейтинг {meta['rating']}{when}: нет свежего обновления{age_txt}."
    if meta["rating_status"] == "revoked":
        when = f" ({dt_txt})" if dt_txt else ""
        return f"Кредитный рейтинг отозван{when}."
    return None


ALL_PARTS = ("dividends", "price", "rating", "scout", "weekly_review", "fns_debt", "girbo_wc", "detective", "disclosures", "news", "ideas")
UI_PARTS = ("price", "rating", "dividends", "fns_debt", "girbo_wc", "detective", "scout", "weekly_review", "disclosures")


def build(item: dict[str, Any], *, parts: tuple[str, ...] = ALL_PARTS, db_path: Any = None, raw_path: Any = None,
          skip_msg: int | None = None, allow_net: bool = True, today: date | None = None) -> list[str]:
    """Дело одной бумаги на текущий момент: список коротких строк (может быть пустым).
    Только для живой работы агента — для проверок на истории не годится (берёт «сейчас»).
    Ошибка части не роняет остальное."""
    now = datetime.now(timezone.utc)
    ref_day = today or now.date()
    makers = {
        "dividends": lambda: [dividends_line(item, ref_day, allow_net=allow_net)],
        "price": lambda: [price_line(item, ref_day, db_path)],
        "rating": lambda: [rating_line(item, ref_day, db_path)],
        "scout": lambda: scout_lines(item, now, db_path),
        "weekly_review": lambda: weekly_review_lines(item, ref_day, db_path),
        "fns_debt": lambda: [fns_debt_line(item, db_path, raw_path, today=ref_day)],
        "girbo_wc": lambda: [girbo_wc_line(item, ref_day, raw_path, allow_net=allow_net)],
        "detective": lambda: [detective_line(item, ref_day)],
        "disclosures": lambda: disclosure_lines(item, now, raw_path, skip_msg, allow_net=allow_net),
        "news": lambda: news_lines(item, now, db_path, raw_path=raw_path),
        "ideas": lambda: [ideas_line(item, db_path)],
    }
    lines: list[str] = []
    for name in parts:
        try:
            lines.extend(x for x in makers[name]() if x)
        except Exception as exc:  # noqa: BLE001  дело — подсказка, его сбой не должен ломать совет
            print(f"[dossier] {item.get('secid') or item.get('isin')}: {exc}")
    return lines[:MAX_LINES]


def structured_view(item: dict[str, Any], *, today: date | None = None, db_path: Any = None,
                    raw_path: Any = None, allow_net: bool = False) -> dict[str, Any]:
    """Структурированная карточка эмитента для UI по клику (без LLM и по умолчанию без сети)."""
    import default_risk

    ref_day = today or date.today()
    isin = str(item.get("isin") or "").strip().upper()
    secid = str(item.get("secid") or "").strip().upper()
    rate_meta = _rating_meta(item, today=ref_day, db_path=db_path)
    tainted_reason = None
    try:
        tainted = default_risk.tainted_issuers(ref_day)
        tainted_reason = default_risk.tainted_reason(item, tainted, today=ref_day)
    except Exception:  # noqa: BLE001
        tainted_reason = None
    decisions: list[dict[str, Any]] = []
    try:
        import pit_store
        decisions = pit_store.decisions_for_security(isin=isin, secid=secid, limit=8, db_path=db_path)
    except Exception:  # noqa: BLE001
        decisions = []
    lines = build(item, parts=UI_PARTS, db_path=db_path, raw_path=raw_path, allow_net=allow_net, today=ref_day)
    # Только подробности по клику. В контекст моделей и торговые решения эти наблюдения не входят.
    try:
        import bond_terms
        lines[:0] = bond_terms.notes(item, ref_day, db_path=db_path, raw_path=raw_path)
    except (OSError, sqlite3.Error, ValueError, TypeError):
        lines.append("Сверка условий выпуска временно недоступна.")
    try:
        import portfolio_watch
        if note := portfolio_watch.price_note(item, ref_day, db_path=db_path):
            lines.insert(0, note)
    except (sqlite3.Error, ValueError, TypeError):
        pass
    return {
        "name": item.get("name") or secid or isin or "Бумага",
        "isin": isin or None,
        "secid": secid or None,
        "sec_type": item.get("sec_type") or "stock",
        "rating": rate_meta["rating"],
        "rating_details": rate_meta["rating_details"],
        "rating_updated_at": rate_meta["rating_updated_at"],
        "rating_age_days": rate_meta["rating_age_days"],
        "rating_status": rate_meta["rating_status"],
        "tainted_reason": tainted_reason,
        "lines": lines,
        "decisions": decisions,
    }


def text(item: dict[str, Any], **kw: Any) -> str:
    return "\n".join(build(item, **kw))


def prompt_block(items: list[dict[str, Any]], limit: int = 12) -> list[str]:
    """Дела для промпта советов по портфелю: по одному на эмитента, не больше limit. Порядок важен —
    первыми передавать самые нужные (рискованные позиции)."""
    out: list[str] = []
    seen: set[str] = set()
    shown = 0
    for it in items:
        # По бумаге, а не по эмитенту: у акции и облигации одной компании разные цены и дивиденды
        key = (it.get("isin") or it.get("secid") or "").upper()
        if not key or key in seen:
            continue
        seen.add(key)
        lines = build(it)
        if lines:
            out.append(f"* {it.get('name')} ({it.get('secid') or it.get('isin')}):")
            out.extend(f"  - {x}" for x in lines)
            shown += 1
        if shown >= limit:
            break
    return out
