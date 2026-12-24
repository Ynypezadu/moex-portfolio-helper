"""Зашифрованная копия базы на Яндекс Диск (WebDAV). Решение пользователя 18.11.2026.

После ночной копии (app._backup_db_job): agent-ДАТА.db → xz (lzma) → openssl AES-256-CBC (пароль из переменной окружения,
не из аргументов) → HMAC-SHA256 → PUT на https://webdav.yandex.ru/autemn-backups/. Расшифровка поддерживает как xz, так и прежний gzip.
Хранится последние 30, удаляются только свои файлы по шаблону имени. Без YADISK_USER / YADISK_APP_PASSWORD / BACKUP_ENC_KEY модуль молча выключен.
Сбой отправки ночную задачу не ломает; в Telegram — только если облачной копии нет больше 3 суток.
Описание и восстановление вручную — docs/protocols/cloud-backup.md."""
from __future__ import annotations

import gzip
import hashlib
import hmac
import lzma
import os
import re
import shutil
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import httpx

import db

BASE_URL = "https://webdav.yandex.ru"
FOLDER = "autemn-backups"
KEEP = 30
PUT_TIMEOUT = httpx.Timeout(600.0, connect=20.0)   # Яндекс отвечает на PUT только после обработки файла (>120 с)
STALE_DAYS = 3                 # облачной копии нет дольше — сообщение в Telegram
ALERT_REPEAT_DAYS = 3          # повтор того же сообщения — не чаще
STATE_KEY = "cloud_backup"         # {"last_ok", "file", "since", "alerted_at", "error"}
STATE_KEY_PIT = "cloud_backup_pit"
NAME_RE = re.compile(r"^agent-\d{8}\.db\.(?:gz|xz)(?:\.v2)?\.enc$")
PIT_NAME_RE = re.compile(r"^agent_pit-\d{8}\.db\.(?:gz|xz)(?:\.v2)?\.enc$")
_FAMILY_RES = {"agent": NAME_RE, "agent_pit": PIT_NAME_RE}
XZ_PRESET = 3                  # словарь 4 МБ (~32 МБ RAM при кодировании): ~1,5x меньше трафика и ~7 мин вместо >10 мин
VERIFY_DELAYS = (0.0, 5.0, 10.0, 15.0, 20.0, 30.0)  # паузы проверки размера после обрыва PUT (~80 с суммарно)
_XZ_MAGIC = b"\xfd7zXZ\x00"
_AUTH_MAGIC = b"AUTEMN02"
_AUTH_SALT_BYTES = 16
_AUTH_TAG_BYTES = 32
_BLOCK_BYTES = 1024 * 1024
ENV_NAMES = ("YADISK_USER", "YADISK_APP_PASSWORD", "BACKUP_ENC_KEY")
KEY_VAR = "BACKUP_ENC_KEY"
OPENSSL_ARGS = ["enc", "-aes-256-cbc", "-pbkdf2", "-iter", "200000", "-md", "sha256", "-salt"]

_TRANSPORT: httpx.BaseTransport | None = None   # подмена в тестах (httpx.MockTransport)


def enabled() -> bool:
    return all(os.environ.get(n) for n in ENV_NAMES)


def _client() -> httpx.Client:
    return httpx.Client(base_url=BASE_URL, auth=(os.environ["YADISK_USER"], os.environ["YADISK_APP_PASSWORD"]),
                        timeout=httpx.Timeout(120.0, connect=20.0), transport=_TRANSPORT)


def _openssl(extra: list[str], src: Path, dst: Path) -> None:
    """openssl enc: пароль — через -pass env:, в переменной окружения только дочернего процесса."""
    env = {**os.environ, KEY_VAR: os.environ[KEY_VAR]}
    subprocess.run(["openssl", *OPENSSL_ARGS, *extra, "-pass", f"env:{KEY_VAR}", "-in", str(src), "-out", str(dst)],
                   check=True, env=env, capture_output=True, timeout=600)


def _new_mac(header: bytes) -> hmac.HMAC:
    salt = header[len(_AUTH_MAGIC):]
    key = hashlib.pbkdf2_hmac("sha256", os.environ[KEY_VAR].encode(), b"Autemn backup MAC v2:" + salt, 200_000)
    return hmac.new(key, header, "sha256")


def encrypt_file(src: Path, dst: Path) -> None:
    """Сжимает базу (xz/lzma), шифрует и аутентифицирует весь шифротекст перед публикацией."""
    with tempfile.TemporaryDirectory(prefix=".backup-encrypt-", dir=dst.parent) as stage:
        compressed, enc, sealed = (Path(stage) / name for name in ("copy.xz", "copy.enc", "sealed"))
        with src.open("rb") as f, lzma.open(compressed, "wb", preset=XZ_PRESET) as xzf:
            shutil.copyfileobj(f, xzf, _BLOCK_BYTES)
        _openssl([], compressed, enc)
        header = _AUTH_MAGIC + os.urandom(_AUTH_SALT_BYTES)
        mac = _new_mac(header)
        with enc.open("rb") as f, sealed.open("wb") as out:
            out.write(header)
            while chunk := f.read(_BLOCK_BYTES):
                mac.update(chunk)
                out.write(chunk)
            out.write(mac.digest())
        sealed.replace(dst)


class BackupIntegrityError(ValueError):
    """Формат повреждён либо шифротекст не прошёл аутентификацию."""


def _verify_ciphertext(src: Path, enc: Path) -> bool:
    """Проверяет MAC до расшифровки. Старый формат OpenSSL имеет отдельное имя."""
    with src.open("rb") as f:
        magic = f.read(len(_AUTH_MAGIC))
        if magic != _AUTH_MAGIC:
            if magic == b"Salted__" and not src.name.endswith(".v2.enc"):
                return False
            raise BackupIntegrityError("неизвестный или повреждённый заголовок облачной копии")
        salt = f.read(_AUTH_SALT_BYTES)
        remaining = os.fstat(f.fileno()).st_size - len(magic) - len(salt) - _AUTH_TAG_BYTES
        if len(salt) != _AUTH_SALT_BYTES or remaining <= 0:
            raise BackupIntegrityError("облачная копия обрезана")
        mac = _new_mac(magic + salt)
        with enc.open("wb") as out:
            while remaining:
                chunk = f.read(min(_BLOCK_BYTES, remaining))
                if not chunk:
                    raise BackupIntegrityError("облачная копия обрезана")
                mac.update(chunk)
                out.write(chunk)
                remaining -= len(chunk)
        if not hmac.compare_digest(mac.digest(), f.read(_AUTH_TAG_BYTES)):
            raise BackupIntegrityError("подлинность облачной копии не подтверждена")
    return True


def decrypt_file(src: Path, dst: Path) -> None:
    """Восстанавливает проверенную копию (поддерживает xz и прежний gzip) через временный файл рядом с результатом."""
    with tempfile.TemporaryDirectory(prefix=".backup-decrypt-", dir=dst.parent) as stage:
        enc, compressed, restored = (Path(stage) / name for name in ("copy.enc", "copy.comp", "restored"))
        verified = _verify_ciphertext(src, enc)
        _openssl(["-d"], enc if verified else src, compressed)
        with compressed.open("rb") as raw:
            head = raw.read(len(_XZ_MAGIC))
        opener = lzma.open if head == _XZ_MAGIC else gzip.open
        with opener(compressed, "rb") as dec, restored.open("wb") as f:
            shutil.copyfileobj(dec, f, _BLOCK_BYTES)
        restored.replace(dst)


def _remote(name: str) -> str:
    return f"/{FOLDER}/{name}"


def ensure_folder(c: httpx.Client) -> None:
    r = c.request("MKCOL", f"/{FOLDER}/")
    if r.status_code not in (201, 405):   # 405 — папка уже есть
        r.raise_for_status()


def _name_re(family: str) -> re.Pattern[str]:
    pat = _FAMILY_RES.get(family)
    if pat is None:
        raise ValueError(f"неизвестное семейство облачной копии: {family}")
    return pat


def list_remote(c: httpx.Client, family: str = "agent") -> list[str]:
    """Имена наших файлов в папке (по шаблону семейства), по возрастанию даты."""
    pat = _name_re(family)
    r = c.request("PROPFIND", f"/{FOLDER}/", headers={"Depth": "1"})
    r.raise_for_status()
    names = []
    for el in ET.fromstring(r.content).iter():
        if el.tag.endswith("}href") and el.text:
            base = el.text.rstrip("/").rsplit("/", 1)[-1]
            if pat.match(base):
                names.append(base)
    return sorted(set(names))


def remote_size(c: httpx.Client, name: str) -> int | None:
    """Размер нашего файла на Диске (getcontentlength через PROPFIND Depth 0); нет файла или поля — None."""
    r = c.request("PROPFIND", _remote(name), headers={"Depth": "0"})
    if r.status_code == 404:
        return None
    r.raise_for_status()
    for el in ET.fromstring(r.content).iter():
        if el.tag.endswith("}getcontentlength") or el.tag == "getcontentlength":
            try:
                return int((el.text or "").strip())
            except ValueError:
                return None
    return None


def prune(c: httpx.Client, keep: int = KEEP, family: str = "agent") -> list[str]:
    """Удаляет старые копии сверх keep; только файлы по шаблону имени семейства."""
    names = list_remote(c, family=family)
    gone = names[:-keep] if keep > 0 else names
    for n in gone:
        c.delete(_remote(n)).raise_for_status()
    return gone


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _state(key: str = STATE_KEY) -> dict[str, Any]:
    st = db.get_state(key)
    return dict(st) if isinstance(st, dict) else {}


def _age_days(iso: str | None, now: datetime) -> float | None:
    try:
        return (now - datetime.fromisoformat(iso)).total_seconds() / 86400 if iso else None
    except ValueError:
        return None


def _wait_remote_size(c: httpx.Client, name: str, expected_size: int) -> bool:
    """Ждёт появления файла на Диске с ожидаемым размером (после ~600 с обрыва PUT Яндекс ещё несколько секунд финализирует файл)."""
    for delay in VERIFY_DELAYS:
        if delay > 0:
            time.sleep(delay)
        try:
            if remote_size(c, name) == expected_size:
                return True
        except (httpx.HTTPError, ET.ParseError):
            continue
    return False


def _alert_if_stale(now: datetime, send: Callable[..., bool] | None) -> None:
    """Telegram, только если облачной копии нет дольше STALE_DAYS (отсчёт от последней удачной или от первой попытки)."""
    st = _state()
    age = _age_days(st.get("last_ok") or st.get("since"), now)
    if age is None or age <= STALE_DAYS:
        return
    since_alert = _age_days(st.get("alerted_at"), now)
    if since_alert is not None and since_alert < ALERT_REPEAT_DAYS:
        return
    if send is None:
        from tg_notifier import send_telegram_text as send
    if send(f"⚠️ Облачной копии базы (Яндекс Диск) нет уже {int(age)} дн. Ночная копия на сервере делается. "
            "Проверьте пароль приложения и ключ в .env."):
        st["alerted_at"] = now.isoformat()
        db.set_state(STATE_KEY, st)


def _upload_family(
    copy: Path,
    *,
    family: str,
    state_key: str,
    send: Callable[..., bool] | None = None,
    now: datetime | None = None,
    alert_stale: bool = True,
) -> str:
    """Шифрует и отправляет копию выбранного семейства ('agent' | 'agent_pit'). Никогда не бросает исключений."""
    if not enabled():
        print("[cloud_backup] облачная копия выключена")
        return "off"
    now = now or _now()
    st = _state(state_key)
    st.setdefault("since", now.isoformat())
    tmp: Path | None = None
    try:
        m = re.search(rf"^{re.escape(family)}-(\d{{8}})\.db$", copy.name)
        if not m:
            raise ValueError(f"имя копии не по шаблону: {copy.name}")
        name = f"{family}-{m.group(1)}.db.xz.v2.enc"
        tmp = Path(tempfile.mkdtemp(prefix="cloud-backup-", dir=copy.parent)) / name
        encrypt_file(copy, tmp)
        expected_size = tmp.stat().st_size
        with _client() as c:
            ensure_folder(c)
            try:
                with open(tmp, "rb") as f:
                    c.put(_remote(name), content=f, timeout=PUT_TIMEOUT).raise_for_status()
            except (httpx.TimeoutException, httpx.RemoteProtocolError, httpx.HTTPStatusError) as exc:
                if isinstance(exc, httpx.ConnectTimeout):
                    raise
                if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code < 500:
                    raise
                if not _wait_remote_size(c, name, expected_size):
                    raise
                print(f"[cloud_backup] ответ Яндекса не пришёл, но файл на Диске целый ({expected_size} байт) — засчитано")
            st.update(last_ok=now.isoformat(), file=name, error=None)   # копия уже в облаке — чистка её не отменяет
            db.set_state(state_key, st)
            try:
                prune(c, family=family)
            except Exception as exc:  # noqa: BLE001
                print(f"[cloud_backup] чистка старых не удалась: {type(exc).__name__}")
        return "ok"
    except Exception as exc:  # noqa: BLE001
        # текст ошибки без секретов: тип и сообщение httpx/subprocess не содержат пароль, но на всякий случай режем
        msg = f"{type(exc).__name__}: {str(exc)[:120]}"
        print(f"[cloud_backup] не отправилось ({family}): {msg}")
        st["error"] = msg
        try:
            db.set_state(state_key, st)
            if alert_stale:
                _alert_if_stale(now, send)
        except Exception as exc2:  # noqa: BLE001
            print(f"[cloud_backup] {exc2}")
        return "error"
    finally:
        if tmp is not None:
            shutil.rmtree(tmp.parent, ignore_errors=True)


def upload_latest(copy: Path, send: Callable[..., bool] | None = None, now: datetime | None = None) -> str:
    """Отправляет свежую копию agent.db. Возвращает: 'off' (выключено), 'ok' или 'error'."""
    return _upload_family(copy, family="agent", state_key=STATE_KEY, send=send, now=now, alert_stale=True)


def upload_pit(copy: Path, send: Callable[..., bool] | None = None, now: datetime | None = None) -> str:
    """Отправляет свежую копию agent_pit.db рядом с основной. Никогда не бросает исключений."""
    return _upload_family(copy, family="agent_pit", state_key=STATE_KEY_PIT, send=send, now=now, alert_stale=False)


def download_latest(dest_dir: Path, family: str = "agent") -> Path | None:
    """Скачивает последнюю облачную копию семейства, расшифровывает в dest_dir/<family>-ДАТА.db. Нет копий — None."""
    with _client() as c:
        names = list_remote(c, family=family)
        if not names:
            return None
        name = names[-1]
        dest = Path(dest_dir)
        out = dest / re.sub(r"\.(?:gz|xz)(?:\.v2)?\.enc$", "", name)
        with tempfile.TemporaryDirectory(prefix=".cloud-restore-", dir=dest) as stage:
            enc = Path(stage) / name
            restored = Path(stage) / out.name
            with c.stream("GET", _remote(name)) as r:
                r.raise_for_status()
                with enc.open("wb") as f:
                    for chunk in r.iter_bytes(chunk_size=128 * 1024):
                        f.write(chunk)
            decrypt_file(enc, restored)
            restored.replace(out)
    return out
