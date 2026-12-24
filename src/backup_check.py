"""Проверка восстановления (идея №28): раз в месяц берём последнюю ночную копию agent.db, открываем во временной папке
и убеждаемся, что из неё можно жить: база не битая, ключевые таблицы на месте и не пустые, строк не меньше ~90% живой базы.
Живую базу и замок цепочки агента не трогаем (только чтение). Результат — agent_state['restore_check'] и task_log;
в Telegram только если копия битая или неполная."""
from __future__ import annotations

import gzip
import inspect
import lzma
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import zlib
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import httpx

import db

KEY_TABLES = (
    "portfolio",
    "sent_ideas",
    "agent_state",
    "bond_ratings",
    "user_trades",
    "daily_bars",
    "task_log",
    "accounts",
    "iis_contributions",
    "bond_picks",
    "report_imports",
)
# Для таблиц, которые активно дописываются/чистятся между копией и проверкой, проверяем пустоту при непустой живой базе.
GROWING = {"daily_bars", "task_log", "sent_ideas", "llm_usage", "tg_log", "news_raw"}
# Таблицы с малым числом записей, где потеря даже одной строки значима (например, счёта ИИС-3).
EXACT_MIN_TABLES = {"accounts", "user_trades", "iis_contributions", "report_imports"}
PIT_EXACT_MIN_TABLES = {"decision_log"}
# В копии сырых новостей достаточно одной из основных таблиц: RSS или раскрытия АЗИПИ.
NEWS_RAW_TABLES = ("news_raw", "disclosures")
PIT_KEY_TABLES = (
    "capture_runs",
    "snap_universe",
    "snap_ratings",
    "snap_fns",
    "snap_card_versions",
    "snap_quotes",
    "decision_log",
    "decision_outcomes",
)
MIN_SHARE = 0.9      # у остальных строк в копии не меньше 90% живой базы…
MIN_ABS_SLACK = 3    # …либо отстаёт не больше чем на 3 строки (маленькие таблицы)
MAX_AGE_DAYS = 2     # последняя копия старше — проблема: иначе сломанная ночная копия прячется за старой целой
SPACE_FACTOR = 2.5   # свободного места нужно: размер копии × это
STATE_KEY = "restore_check"


def _is_disabled(disabled_env: str, state_key: str, *, enabled_env: str | None = None) -> bool:
    if str(os.getenv(disabled_env) or "").strip().lower() in ("1", "true", "yes", "on"):
        return True
    if enabled_env:
        raw = os.getenv(enabled_env)
        if raw is not None and str(raw).strip().lower() in ("0", "false", "no", "off"):
            return True
    return bool(db.get_state(state_key))


def latest_backup(backup_dir: Path) -> Path | None:
    files = sorted(Path(backup_dir).glob("agent-*.db"))
    return files[-1] if files else None


def _counts(path: Path, tables: tuple[str, ...] = KEY_TABLES) -> dict[str, int | None]:
    """Число строк ключевых таблиц (None — таблицы нет). Открываем только на чтение, без init_db."""
    conn = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=30.0)
    try:
        have = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        return {t: (conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] if t in have else None) for t in tables}
    finally:
        conn.close()


def _verify_app_read(work: Path) -> str | None:
    """Проверяет, что восстановленную копию с полной схемой открывает слой приложения db."""
    try:
        conn = sqlite3.connect(work.resolve().as_uri() + "?mode=ro", uri=True, timeout=30.0)
        try:
            p_cols = {r[1] for r in conn.execute("PRAGMA table_info(portfolio)")}
            a_cols = {r[1] for r in conn.execute("PRAGMA table_info(accounts)")}
        finally:
            conn.close()
        if "isin" not in p_cols or "account_id" not in a_cols:
            return None
        db.get_accounts(db_path=work)
        db.get_portfolio(db_path=work)
        db.get_state("account", db_path=work)
        return None
    except Exception as exc:  # noqa: BLE001
        return f"{type(exc).__name__}: {exc}"
    finally:
        init_paths = getattr(db, "_INITIALIZED_PATHS", None)
        if isinstance(init_paths, set):
            init_paths.discard(work)


def backup_day(copy: Path) -> date | None:
    """Дата копии: из имени agent-ГГГГММДД.db, иначе из времени изменения файла."""
    m = re.search(r"(\d{8})", copy.name)
    try:
        if m:
            return datetime.strptime(m.group(1), "%Y%m%d").date()
    except ValueError:
        pass
    try:
        return datetime.fromtimestamp(copy.stat().st_mtime).date()
    except OSError:
        return None


def verify(copy: Path, live: Path | None = None, tmp_root: Path | None = None, today: date | None = None) -> dict[str, Any]:
    """Проверяет копию во временной папке (по умолчанию рядом с копиями: диск сервера маленький, /tmp мог бы быть
    на другом разделе). Возвращает {"ok", "problems", "file", "counts", "skipped"}; skipped — не хватило места,
    это не порча копии (в Telegram не идёт)."""
    problems: list[str] = []
    counts: dict[str, Any] = {}
    day = backup_day(copy)
    today = today or date.today()
    if day is None or (today - day).days > MAX_AGE_DAYS:
        problems.append("последняя копия от " + (f"{day:%d.%m}" if day else "неизвестной даты") + ": ночные копии не делаются")
    root = Path(tmp_root) if tmp_root else copy.parent
    try:
        if shutil.disk_usage(root).free < copy.stat().st_size * SPACE_FACTOR:
            return {"ok": False, "problems": problems + ["мало места на диске для проверки копии"], "file": copy.name,
                    "counts": {}, "skipped": True}
    except OSError:
        pass
    tmp = Path(tempfile.mkdtemp(prefix="restore-check-", dir=root))
    try:
        work = tmp / "agent.db"
        shutil.copy2(copy, work)
        try:
            conn = sqlite3.connect(work, timeout=30.0)
            try:
                res = [r[0] for r in conn.execute("PRAGMA integrity_check")]
            finally:
                conn.close()
        except sqlite3.Error as exc:
            res = [f"{type(exc).__name__}: {exc}"]
        if res != ["ok"]:
            problems.append("integrity_check: " + "; ".join(res[:3])[:150])
        else:
            counts_ok = False
            try:
                counts = _counts(work)
                counts_ok = True
            except sqlite3.DatabaseError as exc:
                problems.append(f"не читается: {exc}")
            live_counts: dict[str, int | None] = {}
            if counts_ok and live and Path(live).exists():
                try:
                    live_counts = _counts(Path(live))
                except sqlite3.DatabaseError as exc:
                    problems.append(f"живая база не читается: {exc}")
            for t, n in counts.items():
                if n is None:
                    problems.append(f"нет таблицы {t}")
                    continue
                want = live_counts.get(t)
                if not n and want:
                    problems.append(f"{t} пуста")
                elif t in GROWING:
                    continue
                elif t in EXACT_MIN_TABLES:
                    if want and n < want:
                        problems.append(f"{t}: в копии {n} строк, в живой базе {want}")
                elif want and n < want * MIN_SHARE and want - n > MIN_ABS_SLACK:
                    problems.append(f"{t}: в копии {n} строк, в живой базе {want}")
                elif not n and (t == "agent_state" or (t == "portfolio" and want != 0)):
                    problems.append(f"{t} пуста")
            if counts_ok and all(counts.get(t) is not None for t in KEY_TABLES):
                app_err = _verify_app_read(work)
                if app_err:
                    problems.append(f"приложение не открывает копию: {app_err}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return {"ok": not problems, "problems": problems, "file": copy.name, "counts": counts}


def latest_pit_backup(backup_dir: Path) -> Path | None:
    files = sorted(Path(backup_dir).glob("agent_pit-*.db"))
    return files[-1] if files else None


def verify_pit_file(
    copy: Path,
    *,
    today: date | None = None,
    expected_day: date | None = None,
    live_pit: Path | None = None,
) -> dict[str, Any]:
    """Проверяет файл копии PIT-архива: возраст, согласованность даты с основной копией,
    PRAGMA integrity_check, наличие таблиц и полноту строк относительно живой базы PIT."""
    today = today or date.today()
    problems: list[str] = []
    counts: dict[str, int | None] = {}
    day = backup_day(copy)
    if day is None or (today - day).days > MAX_AGE_DAYS:
        problems.append("PIT-копия от " + (f"{day:%d.%m}" if day else "неизвестной даты") + ": устарела")
    if expected_day is not None and day is not None and day != expected_day:
        problems.append(f"PIT-копия от {day:%d.%m} не совпадает с основной копией от {expected_day:%d.%m}")
    try:
        conn = sqlite3.connect(copy.resolve().as_uri() + "?mode=ro", uri=True, timeout=30.0)
        try:
            res = [r[0] for r in conn.execute("PRAGMA integrity_check")]
            if res != ["ok"]:
                problems.append("PIT-копия повреждена (" + "; ".join(res[:3])[:120] + ")")
            else:
                have = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                counts = {
                    t: (conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] if t in have else None)
                    for t in PIT_KEY_TABLES
                }
                if not have:
                    problems.append("PIT-копия пуста (нет таблиц)")
                elif live_pit and Path(live_pit).exists():
                    try:
                        live_counts = _counts(Path(live_pit), PIT_KEY_TABLES)
                    except sqlite3.DatabaseError as exc:
                        problems.append(f"живая PIT-база не читается: {exc}")
                        live_counts = {}
                    for t in PIT_KEY_TABLES:
                        want = live_counts.get(t)
                        n = counts.get(t)
                        if want is None:
                            continue
                        if n is None:
                            problems.append(f"PIT: нет таблицы {t}")
                        elif not n and want:
                            problems.append(f"PIT: {t} пуста")
                        elif t in PIT_EXACT_MIN_TABLES:
                            if want and n < want:
                                problems.append(f"PIT: {t}: в копии {n} строк, в живой базе {want}")
                        elif want and n < want * MIN_SHARE and want - n > MIN_ABS_SLACK:
                            problems.append(f"PIT: {t}: в копии {n} строк, в живой базе {want}")
                elif any(t in have for t in PIT_KEY_TABLES):
                    for t in PIT_KEY_TABLES:
                        if counts.get(t) is None:
                            problems.append(f"PIT: нет таблицы {t}")
        finally:
            conn.close()
    except sqlite3.Error as exc:
        problems.append(f"PIT-копия не открывается: {exc}")
    return {"ok": not problems, "problems": problems, "file": copy.name, "counts": counts}


def verify_pit(
    backup_dir: Path,
    today: date | None = None,
    *,
    expected_day: date | None = None,
    live_pit: Path | None = None,
    expected: bool = False,
    disabled: bool = False,
) -> dict[str, Any] | None:
    """Проверяет последнюю локальную копию PIT-архива.
    На чистой установке без PIT возвращает None; при явном отключении — отметку off без тревоги;
    если источник существует или копии велись ранее, отсутствие всех копий — ошибка."""
    if disabled:
        return {"ok": None, "off": True, "note": "PIT отключён явно", "file": None}
    copy = latest_pit_backup(backup_dir)
    if copy is None:
        if live_pit and Path(live_pit).exists():
            return {"ok": False, "problems": ["нет ни одной копии PIT-архива (исходная база существует)"], "file": None}
        if expected:
            return {"ok": False, "problems": ["исчезли копии PIT-архива (ранее резервирование работало)"], "file": None}
        return None
    return verify_pit_file(copy, today=today, expected_day=expected_day, live_pit=live_pit)


def latest_news_raw_backup(backup_dir: Path) -> Path | None:
    files = sorted(Path(backup_dir).glob("agent_news_raw-*.db"))
    return files[-1] if files else None


def verify_news_raw_file(
    copy: Path,
    *,
    today: date | None = None,
    expected_day: date | None = None,
) -> dict[str, Any]:
    """Проверяет файл копии сырых новостей: возраст, согласованность даты с основной копией,
    PRAGMA integrity_check и наличие news_raw или disclosures. Соединение закрывается всегда."""
    today = today or date.today()
    problems: list[str] = []
    day = backup_day(copy)
    if day is None or (today - day).days > MAX_AGE_DAYS:
        problems.append("копия сырых новостей от " + (f"{day:%d.%m}" if day else "неизвестной даты") + ": устарела")
    if expected_day is not None and day is not None and day != expected_day:
        problems.append(
            f"копия сырых новостей от {day:%d.%m} не совпадает с основной копией от {expected_day:%d.%m}"
        )
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(copy.resolve().as_uri() + "?mode=ro", uri=True, timeout=30.0)
        res = [r[0] for r in conn.execute("PRAGMA integrity_check")]
        if res != ["ok"]:
            problems.append("копия сырых новостей повреждена (" + "; ".join(str(x) for x in res[:3])[:120] + ")")
        else:
            have = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not any(table in have for table in NEWS_RAW_TABLES):
                problems.append("копия сырых новостей: нет таблицы news_raw или disclosures")
    except sqlite3.Error as exc:
        problems.append(f"копия сырых новостей не открывается: {exc}")
    finally:
        if conn is not None:
            conn.close()
    return {"ok": not problems, "problems": problems, "file": copy.name}


def verify_news_raw(
    backup_dir: Path,
    today: date | None = None,
    *,
    expected_day: date | None = None,
    expected: bool = False,
) -> dict[str, Any] | None:
    """Проверяет последнюю локальную копию сырых новостей и раскрытий.

    На старой установке, где agent_news_raw-*.db ещё ни разу не создавался, возвращает None.
    Если копии уже были и пропали — ошибка, как у PIT. Живой файл сам по себе копию не требует:
    ночная копия новостей появилась позже, чем сама база.
    """
    copy = latest_news_raw_backup(backup_dir)
    if copy is None:
        if expected:
            return {
                "ok": False,
                "problems": ["исчезли копии сырых новостей (ранее резервирование работало)"],
                "file": None,
            }
        return None
    return verify_news_raw_file(copy, today=today, expected_day=expected_day)


def _download_supports_family(fn: Any) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return "family" in sig.parameters or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )


def verify_cloud_pit(
    backup_dir: Path,
    live_pit: Path | None = None,
    *,
    expected_day: date | None = None,
    expected: bool = False,
    disabled: bool = False,
    today: date | None = None,
) -> dict[str, Any] | None:
    """Проверяет последнюю облачную копию PIT-архива (family='agent_pit'), если облако включено."""
    if disabled:
        return None
    import cloud_backup
    if not cloud_backup.enabled():
        return None
    if not _download_supports_family(cloud_backup.download_latest):
        return None
    tmp = Path(tempfile.mkdtemp(prefix="cloud-pit-restore-", dir=backup_dir))
    try:
        try:
            path = cloud_backup.download_latest(tmp, family="agent_pit")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (401, 403):
                return {"ok": False, "problems": ["облако PIT: не принимает пароль приложения"], "file": None}
            return {"ok": None, "note": f"облако PIT недоступно: HTTP {exc.response.status_code}"}
        except httpx.HTTPError as exc:
            return {"ok": None, "note": f"облако PIT недоступно: {type(exc).__name__}"}
        except (cloud_backup.BackupIntegrityError, subprocess.CalledProcessError, gzip.BadGzipFile, EOFError, zlib.error, lzma.LZMAError):
            return {"ok": False, "problems": ["облако PIT: копия не расшифровывается (ключ не тот или файл битый)"], "file": None}
        if path is None:
            if expected or (live_pit and Path(live_pit).exists()):
                return {"ok": False, "problems": ["облако PIT: нет копий в облаке (ранее отправлялись или источник существует)"], "file": None}
            return {"ok": None, "note": "в облаке ещё нет PIT-копий"}
        res = verify_pit_file(path, today=today, expected_day=expected_day, live_pit=live_pit)
        res["problems"] = [f"облако PIT: {p_}" for p_ in res["problems"]]
        return res
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def verify_cloud(backup_dir: Path, live: Path | None = None) -> dict[str, Any] | None:
    """Облачная копия: скачать последнюю, расшифровать во временной папке рядом с копиями, прогнать verify().
    None — облако выключено. Сеть не отвечает — {"ok": None, "note": …} (это не порча копии; о давности копии
    скажет cloud_backup). Скачалась, но не расшифровалась или не проходит проверку — {"ok": False, "problems"}."""
    import cloud_backup
    if not cloud_backup.enabled():
        return None
    tmp = Path(tempfile.mkdtemp(prefix="cloud-restore-", dir=backup_dir))
    try:
        try:
            path = cloud_backup.download_latest(tmp)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (401, 403):   # пароль приложения не принят — копия недоступна совсем
                return {"ok": False, "problems": ["облако не принимает пароль приложения"], "file": None}
            return {"ok": None, "note": f"облако недоступно: HTTP {exc.response.status_code}"}
        except httpx.HTTPError as exc:
            return {"ok": None, "note": f"облако недоступно: {type(exc).__name__}"}
        except (cloud_backup.BackupIntegrityError, subprocess.CalledProcessError, gzip.BadGzipFile, EOFError, zlib.error, lzma.LZMAError):
            return {"ok": False, "problems": ["облачная копия не расшифровывается (ключ не тот или файл битый)"], "file": None}
        if path is None:
            return {"ok": None, "note": "в облаке ещё нет копий"}
        res = verify(path, live, tmp_root=tmp)
        res["problems"] = [f"облако: {p_}" for p_ in res["problems"]]
        return res
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def run(backup_dir: Path | None = None, live: Path | None = None, send: Any = None) -> dict[str, Any]:
    """Плановая задача: 1-го числа ночью, после ночной копии и до бэктеста. Результат — agent_state['restore_check'];
    запись в task_log делает обёртка расписания (app._logged): при провале она получает исключение из _restore_check_job
    и не пишет «успех»."""
    if backup_dir is None:
        from app import BACKUP_DIR as backup_dir  # noqa: N811
    backup_dir = Path(backup_dir)
    live = Path(live) if live is not None else Path(db.DB_PATH)
    prev_state = db.get_state(STATE_KEY)
    prev_cloud = prev_state.get("cloud") if isinstance(prev_state, dict) else None
    prev_pit = prev_state.get("pit") if isinstance(prev_state, dict) else None
    prev_cloud_pit = prev_state.get("cloud_pit") if isinstance(prev_state, dict) else None

    cloud_disabled = _is_disabled("CLOUD_BACKUP_DISABLED", "cloud_backup_disabled", enabled_env="CLOUD_BACKUP_ENABLED")
    pit_disabled = _is_disabled("PIT_BACKUP_DISABLED", "pit_backup_disabled", enabled_env="PIT_BACKUP_ENABLED")

    cloud_was_active = bool(
        db.get_state("task_ok:cloud_backup")
        or db.get_state("task_ok:cloud_backup_pit")
        or (isinstance(prev_cloud, dict) and prev_cloud.get("ok") is True)
        or (isinstance(db.get_state("cloud_backup"), dict) and db.get_state("cloud_backup").get("ok"))
    )
    pit_was_active = bool(
        db.get_state("pit_backup_state")
        or db.get_state("task_ok:cloud_backup_pit")
        or (isinstance(prev_pit, dict) and (prev_pit.get("ok") is True or prev_pit.get("file")))
        or (isinstance(prev_cloud_pit, dict) and (prev_cloud_pit.get("ok") is True or prev_cloud_pit.get("file")))
        or (isinstance(db.get_state("cloud_backup_pit"), dict) and db.get_state("cloud_backup_pit").get("ok"))
    )

    copy = latest_backup(backup_dir)
    main_day = backup_day(copy) if copy is not None else None
    if copy is None:
        res: dict[str, Any] = {"ok": False, "problems": ["нет ни одной ночной копии"], "file": None, "counts": {}}
    else:
        try:
            res = verify(copy, live)
        except Exception as exc:  # noqa: BLE001
            res = {"ok": False, "problems": [f"проверка не удалась: {type(exc).__name__}: {exc}"], "file": copy.name, "counts": {}}
    notify = [] if res.get("skipped") else list(res.get("problems", []))
    try:
        cloud = None if cloud_disabled else verify_cloud(backup_dir, live)
    except Exception as exc:  # noqa: BLE001
        cloud = {"ok": None, "note": f"проверка облака не удалась: {type(exc).__name__}"}
    if cloud is None:
        if cloud_disabled:
            res["cloud"] = {"ok": None, "off": True, "note": "облако отключено явно"}
        elif cloud_was_active:
            cloud = {
                "ok": False,
                "problems": ["облако: пропала конфигурация облачного копирования (ранее работало)"],
                "file": None,
            }
    if cloud is not None:
        res["cloud"] = {k: v for k, v in cloud.items() if k in ("ok", "note", "file", "off")}
        if cloud["ok"] is False and not cloud.get("skipped"):
            res["problems"] = list(res.get("problems", [])) + cloud["problems"]
            notify.extend(cloud["problems"])
            res["ok"] = False

    import pit_store
    live_pit = pit_store.pit_path(live)
    pit_res = verify_pit(
        backup_dir,
        expected_day=main_day,
        live_pit=live_pit,
        expected=pit_was_active,
        disabled=pit_disabled,
    )
    if pit_res is not None:
        res["pit"] = {k: v for k, v in pit_res.items() if k in ("ok", "file", "note", "off")}
        if pit_res.get("ok") is False:
            res["problems"] = list(res.get("problems", [])) + pit_res["problems"]
            notify.extend(pit_res["problems"])
            res["ok"] = False

    news_prev = prev_state.get("news_raw") if isinstance(prev_state, dict) else None
    news_expected = isinstance(news_prev, dict)
    news_res = verify_news_raw(backup_dir, expected_day=main_day, expected=news_expected)
    if news_res is not None:
        res["news_raw"] = {k: v for k, v in news_res.items() if k in ("ok", "file", "note", "off")}
        if news_res.get("ok") is False:
            res["problems"] = list(res.get("problems", [])) + list(news_res.get("problems") or [])
            notify.extend(news_res.get("problems") or [])
            res["ok"] = False

    if cloud is not None and cloud.get("file") is not None and not cloud_disabled and not pit_disabled:
        cloud_main_day = backup_day(Path(cloud["file"]))
        cloud_pit_expected = bool(
            db.get_state("task_ok:cloud_backup_pit")
            or (isinstance(prev_cloud_pit, dict) and (prev_cloud_pit.get("ok") is True or prev_cloud_pit.get("file")))
            or (isinstance(db.get_state("cloud_backup_pit"), dict) and db.get_state("cloud_backup_pit").get("ok"))
        )
        try:
            cloud_pit = verify_cloud_pit(
                backup_dir,
                live_pit=live_pit,
                expected_day=cloud_main_day,
                expected=cloud_pit_expected,
                disabled=pit_disabled,
            )
        except Exception as exc:  # noqa: BLE001
            cloud_pit = {"ok": None, "note": f"проверка облачного PIT не удалась: {type(exc).__name__}"}
        if cloud_pit is not None:
            res["cloud_pit"] = {k: v for k, v in cloud_pit.items() if k in ("ok", "note", "file")}
            if cloud_pit.get("ok") is False:
                res["problems"] = list(res.get("problems", [])) + cloud_pit["problems"]
                notify.extend(cloud_pit["problems"])
                res["ok"] = False

    res["at"] = datetime.now(timezone.utc).isoformat()
    db.set_state(STATE_KEY, res)
    if notify:
        if send is None:
            from tg_notifier import send_telegram_text as send
        send("⚠️ Ночная копия базы не проходит проверку восстановления: " + "; ".join(notify[:3])
             + ". Скопируйте базу с сервера вручную и напишите разработчику.")
    return res
