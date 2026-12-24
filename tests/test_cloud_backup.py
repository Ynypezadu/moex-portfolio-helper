"""Облачная копия: выключена без переменных, отправка, чистка старше 30, шифрование туда-обратно (настоящий openssl),
тревога в Telegram только при давности > 3 суток, проверка восстановления из облака."""
import gzip
import shutil
import sqlite3
import subprocess
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest

import backup_check as bc
import cloud_backup as cb
import db

needs_openssl = pytest.mark.skipif(shutil.which("openssl") is None, reason="нет openssl")
NOW = datetime(2026, 11, 18, 12, tzinfo=timezone.utc)


class FakeDav:
    """WebDAV в памяти: MKCOL / PUT / PROPFIND / DELETE / GET."""
    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.folder = False
        self.calls: list[tuple[str, str]] = []
        self.down = False
        self.put_fail: Exception | None = None   # PUT сохраняет файл (если put_store) и бросает это
        self.put_store = True
        self.size_override: int | None = None

    def __call__(self, req: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("нет сети")
        m, path = req.method, req.url.path
        self.calls.append((m, path))
        assert req.headers.get("authorization", "").startswith("Basic ")
        if m == "MKCOL":
            if self.folder:
                return httpx.Response(405)
            self.folder = True
            return httpx.Response(201)
        if m == "PUT" and self.put_fail is not None:
            if self.put_store:
                self.files[path.rsplit("/", 1)[-1]] = req.read()
            raise self.put_fail
        if m == "PROPFIND" and req.headers.get("depth") == "0":
            n = path.rsplit("/", 1)[-1]
            if n not in self.files:
                return httpx.Response(404)
            size = self.size_override if self.size_override is not None else len(self.files[n])
            return httpx.Response(207, content=(f'<?xml version="1.0"?><d:multistatus xmlns:d="DAV:"><d:response><d:href>{path}</d:href>'
                                                f'<d:propstat><d:prop><d:getcontentlength>{size}</d:getcontentlength></d:prop></d:propstat>'
                                                '</d:response></d:multistatus>').encode())
        if m == "PUT":
            self.files[path.rsplit("/", 1)[-1]] = req.read()
            return httpx.Response(201)
        if m == "GET":
            n = path.rsplit("/", 1)[-1]
            return httpx.Response(200, content=self.files[n]) if n in self.files else httpx.Response(404)
        if m == "DELETE":
            self.files.pop(path.rsplit("/", 1)[-1], None)
            return httpx.Response(204)
        if m == "PROPFIND":
            items = ["/autemn-backups/", "/autemn-backups/notes.txt", "/autemn-backups/agent-20200101.db"] + \
                    [f"/autemn-backups/{n}" for n in self.files]
            body = "".join(f"<d:response><d:href>{h}</d:href></d:response>" for h in items)
            return httpx.Response(207, content=f'<?xml version="1.0"?><d:multistatus xmlns:d="DAV:">{body}</d:multistatus>'.encode())
        return httpx.Response(400)


@pytest.fixture
def env(monkeypatch, tmp_path):
    store = {}
    monkeypatch.setattr(db, "get_state", lambda k, d=None: store.get(k, d))
    monkeypatch.setattr(db, "set_state", lambda k, v: store.__setitem__(k, v))
    for n in cb.ENV_NAMES:
        monkeypatch.setenv(n, "test-" + n.lower())
    dav = FakeDav()
    monkeypatch.setattr(cb, "_TRANSPORT", httpx.MockTransport(dav))
    sent = []
    send = lambda t, **kw: sent.append(t) or True  # noqa: E731
    bdir = tmp_path / "backups"
    bdir.mkdir()
    monkeypatch.setattr(cb.time, "sleep", lambda _: None)
    return bdir, store, dav, sent, send


def make_db(path):
    c = sqlite3.connect(path)
    for t in bc.KEY_TABLES:
        c.execute(f"CREATE TABLE {t} (id INTEGER PRIMARY KEY, v TEXT)")
        c.execute(f"INSERT INTO {t} (v) VALUES ('x')")
    c.commit()
    c.close()


def copy_for(bdir, day=None):
    p = bdir / f"agent-{(day or date.today()):%Y%m%d}.db"
    make_db(p)
    return p


@pytest.mark.parametrize("missing", cb.ENV_NAMES)
def test_disabled_without_any_variable(env, monkeypatch, missing):
    bdir, store, dav, sent, send = env
    monkeypatch.delenv(missing)
    assert cb.upload_latest(copy_for(bdir), send, NOW) == "off"
    assert dav.calls == [] and store == {} and sent == []


@needs_openssl
def test_upload_ok(env):
    bdir, store, dav, sent, send = env
    p = copy_for(bdir)
    assert cb.upload_latest(p, send, NOW) == "ok"
    name = f"agent-{date.today():%Y%m%d}.db.xz.v2.enc"
    assert list(dav.files) == [name] and dav.files[name][:8] == b"AUTEMN02"   # зашифровано, не открытый sqlite
    assert b"SQLite format" not in dav.files[name]
    assert store["cloud_backup"]["last_ok"] == NOW.isoformat() and sent == []
    assert not list(bdir.glob("cloud-backup-*"))      # временная папка убрана


@needs_openssl
def test_keeps_last_30_and_only_own_files(env):
    bdir, store, dav, sent, send = env
    for i in range(33):
        dav.files[f"agent-{20260101 + i:08d}.db.gz.enc"] = b"x"
    assert cb.upload_latest(copy_for(bdir), send, NOW) == "ok"
    names = sorted(dav.files)
    assert len(names) == 30 and names[-1] == f"agent-{date.today():%Y%m%d}.db.xz.v2.enc"
    deletes = [p for m, p in dav.calls if m == "DELETE"]
    assert len(deletes) == 4 and all(p.rsplit("/", 1)[-1].startswith("agent-") and p.endswith(".db.gz.enc") for p in deletes)
    assert "notes.txt" not in " ".join(deletes) and "agent-20200101.db" not in " ".join(deletes)


@needs_openssl
def test_encrypt_decrypt_roundtrip(env, tmp_path):
    bdir, *_ = env
    src = copy_for(bdir)
    enc, out = tmp_path / "x.enc", tmp_path / "back.db"
    cb.encrypt_file(src, enc)
    cb.decrypt_file(enc, out)
    assert out.read_bytes() == src.read_bytes()


@needs_openssl
def test_wrong_key_does_not_decrypt(env, monkeypatch):
    bdir, _, dav, _, send = env
    src = copy_for(bdir)
    assert cb.upload_latest(src, send, NOW) == "ok"
    dest = bdir / "restore"
    dest.mkdir()
    monkeypatch.setenv("BACKUP_ENC_KEY", "другой-ключ")
    with pytest.raises(cb.BackupIntegrityError):
        cb.download_latest(dest)
    assert list(dest.iterdir()) == []
    previous = dest / src.name
    previous.write_bytes(b"previous")
    with pytest.raises(cb.BackupIntegrityError):
        cb.download_latest(dest)
    assert list(dest.iterdir()) == [previous]
    assert previous.read_bytes() == b"previous"


@needs_openssl
def test_download_streams_and_preserves_previous_on_read_failure(env, monkeypatch):
    bdir, _, dav, _, send = env
    src = copy_for(bdir)
    assert cb.upload_latest(src, send, NOW) == "ok"
    dest = bdir / "restore"
    dest.mkdir()
    previous = dest / src.name
    previous.write_bytes(b"previous")

    class Body(httpx.SyncByteStream):
        def __iter__(self):
            yield bytes(128 * 1024)
            staged, = dest.glob(".cloud-restore-*/*")
            assert staged.stat().st_size == 128 * 1024
            raise httpx.ReadError("connection closed")

    def transport(req):
        if req.method == "GET":
            return httpx.Response(200, stream=Body())
        return dav(req)

    monkeypatch.setattr(cb, "_TRANSPORT", httpx.MockTransport(transport))
    with pytest.raises(httpx.ReadError):
        cb.download_latest(dest)
    assert list(dest.iterdir()) == [previous]
    assert previous.read_bytes() == b"previous"

    monkeypatch.setattr(cb, "_TRANSPORT", httpx.MockTransport(dav))
    assert cb.download_latest(dest) == previous
    assert list(dest.iterdir()) == [previous]
    assert previous.read_bytes() == src.read_bytes()


def test_password_not_in_command_line(env, monkeypatch, tmp_path):
    bdir, *_ = env
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"], seen["env"] = cmd, kw.get("env")
        open(cmd[cmd.index("-out") + 1], "wb").write(b"Salted__")
    monkeypatch.setattr(cb.subprocess, "run", fake_run)
    cb.encrypt_file(copy_for(bdir), tmp_path / "o.enc")
    assert "test-backup_enc_key" not in " ".join(seen["cmd"]) and "env:BACKUP_ENC_KEY" in seen["cmd"]
    assert "-pbkdf2" in seen["cmd"] and "200000" in seen["cmd"] and seen["env"]["BACKUP_ENC_KEY"] == "test-backup_enc_key"


@needs_openssl
def test_failure_does_not_raise_and_alerts_only_after_3_days(env):
    bdir, store, dav, sent, send = env
    dav.down = True
    p = copy_for(bdir)
    assert cb.upload_latest(p, send, NOW) == "error" and sent == []                      # первый день — молчим
    assert cb.upload_latest(p, send, NOW + timedelta(days=2)) == "error" and sent == []
    assert cb.upload_latest(p, send, NOW + timedelta(days=4)) == "error" and len(sent) == 1
    assert cb.upload_latest(p, send, NOW + timedelta(days=5)) == "error" and len(sent) == 1   # дедуп
    assert cb.upload_latest(p, send, NOW + timedelta(days=8)) == "error" and len(sent) == 2
    assert "test-yadisk" not in store["cloud_backup"]["error"]


@needs_openssl
def test_restore_check_from_cloud(env, tmp_path):
    bdir, store, dav, sent, send = env
    cb.upload_latest(copy_for(bdir), send, NOW)
    res = bc.verify_cloud(bdir)
    assert res["ok"] and res["file"].startswith("agent-")
    assert not list(bdir.glob("cloud-restore-*"))


@needs_openssl
def test_restore_check_cloud_failures(env, monkeypatch):
    bdir, store, dav, sent, send = env
    assert bc.verify_cloud(bdir)["ok"] is None  # пустое облако ещё не проверено
    cb.upload_latest(copy_for(bdir), send, NOW)
    dav.down = True
    assert "облако недоступно" in bc.verify_cloud(bdir)["note"]   # сеть — не тревога
    dav.down = False
    monkeypatch.setenv("BACKUP_ENC_KEY", "чужой")
    res = bc.verify_cloud(bdir)
    assert not res["ok"] and "не расшифровывается" in res["problems"][0]


def test_restore_check_run_unaffected_when_cloud_off(env, monkeypatch, tmp_path):
    bdir, store, dav, sent, send = env
    monkeypatch.delenv("YADISK_USER")
    copy_for(bdir, date.today() - timedelta(days=1))
    res = bc.run(bdir, tmp_path / "none.db", send)
    assert res["ok"] and "cloud" not in res and dav.calls == []


@needs_openssl
def test_restore_check_run_alerts_on_broken_cloud(env, monkeypatch, tmp_path):
    bdir, store, dav, sent, send = env
    cb.upload_latest(copy_for(bdir), send, NOW)
    monkeypatch.setenv("BACKUP_ENC_KEY", "чужой")
    res = bc.run(bdir, tmp_path / "none.db", send)
    assert not res["ok"] and len(sent) == 1 and "облачная копия" in sent[0]


@needs_openssl
def test_corrupted_cloud_copy_is_a_problem_not_a_network_note(env):
    bdir, store, dav, sent, send = env
    cb.upload_latest(copy_for(bdir), send, NOW)
    name = next(iter(dav.files))
    b = bytearray(dav.files[name])
    b[len(b) // 2] ^= 0xFF
    dav.files[name] = bytes(b)
    res = bc.verify_cloud(bdir)
    assert not res["ok"] and "не расшифровывается" in res["problems"][0]


@needs_openssl
def test_prune_failure_still_counts_as_uploaded(env, monkeypatch):
    bdir, store, dav, sent, send = env
    monkeypatch.setattr(cb, "prune", lambda c, keep=cb.KEEP, family="agent": (_ for _ in ()).throw(RuntimeError("x")))
    assert cb.upload_latest(copy_for(bdir), send, NOW) == "ok" and store["cloud_backup"]["last_ok"] == NOW.isoformat()


@needs_openssl
@pytest.mark.parametrize("error_type", [httpx.ReadTimeout, httpx.RemoteProtocolError])
def test_put_interrupted_but_file_whole_counts_as_ok(env, error_type):
    bdir, store, dav, sent, send = env
    dav.put_fail = error_type("ответ не получен")
    assert cb.upload_latest(copy_for(bdir), send, NOW) == "ok"
    name = f"agent-{date.today():%Y%m%d}.db.xz.v2.enc"
    assert store["cloud_backup"]["last_ok"] == NOW.isoformat() and store["cloud_backup"]["file"] == name
    assert store["cloud_backup"]["error"] is None and sent == []


@needs_openssl
def test_put_http_4xx_fails_without_remote_check_and_5xx_recovers(env, monkeypatch):
    bdir, store, dav, sent, send = env
    p = copy_for(bdir)

    # 403 не вызывает сверку PROPFIND Depth 0 и не засчитывает уже лежащий файл
    def auth_fail(req: httpx.Request) -> httpx.Response:
        if req.method == "PUT":
            dav.files[req.url.path.rsplit("/", 1)[-1]] = req.read()
            return httpx.Response(403, request=req)
        return dav(req)

    monkeypatch.setattr(cb, "_TRANSPORT", httpx.MockTransport(auth_fail))
    assert cb.upload_latest(p, send, NOW) == "error"
    assert not any(m == "PROPFIND" for m, _ in dav.calls[2:])   # только MKCOL + PUT, без PROPFIND
    assert "403" in store["cloud_backup"]["error"]

    # 502 запускает ожидание _wait_remote_size и засчитывает целый файл
    dav.calls.clear()
    dav.files.clear()

    def gateway_fail(req: httpx.Request) -> httpx.Response:
        if req.method == "PUT":
            dav.files[req.url.path.rsplit("/", 1)[-1]] = req.read()
            return httpx.Response(502, request=req)
        return dav(req)

    monkeypatch.setattr(cb, "_TRANSPORT", httpx.MockTransport(gateway_fail))
    assert cb.upload_latest(p, send, NOW) == "ok"
    assert store["cloud_backup"]["error"] is None


@needs_openssl
@pytest.mark.parametrize("mode", ["size_differs", "absent"])
@pytest.mark.parametrize("error_type", [httpx.ReadTimeout, httpx.RemoteProtocolError])
def test_put_interrupted_and_file_bad_is_error(env, mode, error_type):
    bdir, store, dav, sent, send = env
    dav.put_fail = error_type("ответ не получен")
    if mode == "size_differs":
        dav.size_override = 1
    else:
        dav.put_store = False
    assert cb.upload_latest(copy_for(bdir), send, NOW) == "error"
    assert "last_ok" not in store["cloud_backup"] and error_type.__name__ in store["cloud_backup"]["error"]


@needs_openssl
def test_normal_put_uses_long_timeout_and_no_verify(env):
    bdir, store, dav, sent, send = env
    assert cb.upload_latest(copy_for(bdir), send, NOW) == "ok"
    assert [m for m, _ in dav.calls].count("PROPFIND") == 1    # только чистка, без сверки размера
    assert cb.PUT_TIMEOUT.read == 600.0 and cb.PUT_TIMEOUT.connect == 20.0



@needs_openssl
def test_tampered_authenticated_backup_never_replaces_destination(env, tmp_path):
    src, enc, out = (tmp_path / name for name in ("source.db", "copy.db.gz.v2.enc", "back.db"))
    src.write_bytes(b"database")
    out.write_bytes(b"previous")
    cb.encrypt_file(src, enc)
    damaged = bytearray(enc.read_bytes())
    damaged[-33] ^= 1
    enc.write_bytes(damaged)
    with pytest.raises(ValueError, match="подлинность"):
        cb.decrypt_file(enc, out)
    assert out.read_bytes() == b"previous"


@needs_openssl
def test_restore_legacy_cloud_backup(env, tmp_path):
    import gzip

    compressed, enc, result = (tmp_path / name for name in ("source.gz", "old.db.gz.enc", "result"))
    compressed.write_bytes(gzip.compress(b"legacy"))
    cb._openssl([], compressed, enc)
    cb.decrypt_file(enc, result)
    assert result.read_bytes() == b"legacy"


@needs_openssl
def test_put_interrupted_waits_for_delayed_file_appearance(env, monkeypatch):
    bdir, store, dav, sent, send = env
    sleeps: list[float] = []
    monkeypatch.setattr(cb.time, "sleep", sleeps.append)
    dav.put_fail = httpx.RemoteProtocolError("Server disconnected without sending a response.")
    propfind_depth0_calls = 0

    def delayed_transport(req: httpx.Request) -> httpx.Response:
        nonlocal propfind_depth0_calls
        if req.method == "PROPFIND" and req.headers.get("depth") == "0":
            propfind_depth0_calls += 1
            if propfind_depth0_calls == 1:
                return httpx.Response(404)
            if propfind_depth0_calls == 2:
                raise httpx.RemoteProtocolError("temporary disconnect")
        return dav(req)

    monkeypatch.setattr(cb, "_TRANSPORT", httpx.MockTransport(delayed_transport))
    assert cb.upload_latest(copy_for(bdir), send, NOW) == "ok"
    assert propfind_depth0_calls == 3
    assert sleeps == [5.0, 10.0]
    assert store["cloud_backup"]["last_ok"] == NOW.isoformat() and store["cloud_backup"]["error"] is None
    assert sent == []


@needs_openssl
def test_restore_all_formats_legacy_gz_v2_and_xz_v2(env, tmp_path):
    import os
    bdir, _, dav, _, _ = env
    payload = b"SQLite format 3\x00" + b"test-db-content-" * 100

    # 1) Legacy v1: agent-20261201.db.gz.enc
    gz_raw = tmp_path / "v1.gz"
    enc_v1 = tmp_path / "agent-20261201.db.gz.enc"
    gz_raw.write_bytes(gzip.compress(payload))
    cb._openssl([], gz_raw, enc_v1)

    # 2) Authenticated gzip v2: agent-20261202.db.gz.v2.enc
    gz_enc = tmp_path / "gz.enc"
    enc_v2_gz = tmp_path / "agent-20261202.db.gz.v2.enc"
    cb._openssl([], gz_raw, gz_enc)
    hdr = cb._AUTH_MAGIC + os.urandom(cb._AUTH_SALT_BYTES)
    mac = cb._new_mac(hdr)
    mac.update(gz_enc.read_bytes())
    enc_v2_gz.write_bytes(hdr + gz_enc.read_bytes() + mac.digest())

    # 3) Current xz v2: agent-20261203.db.xz.v2.enc
    src_db = tmp_path / "src.db"
    src_db.write_bytes(payload)
    enc_v2_xz = tmp_path / "agent-20261203.db.xz.v2.enc"
    cb.encrypt_file(src_db, enc_v2_xz)

    for day, enc_path in [("20261201", enc_v1), ("20261202", enc_v2_gz), ("20261203", enc_v2_xz)]:
        dav.files.clear()
        dav.files[enc_path.name] = enc_path.read_bytes()
        dest = tmp_path / f"restore-{day}"
        dest.mkdir()
        restored = cb.download_latest(dest)
        assert restored is not None and restored.name == f"agent-{day}.db"
        assert restored.read_bytes() == payload

    # В смешанном каталоге за одну дату .xz.v2.enc выбирается в приоритете над .gz.v2.enc
    dav.files.clear()
    same_day_gz = b"SQLite format 3\x00old-gz"
    gz_raw2 = tmp_path / "same_day.gz"
    gz_raw2.write_bytes(gzip.compress(same_day_gz))
    gz_enc2 = tmp_path / "same_day_gz.enc"
    cb._openssl([], gz_raw2, gz_enc2)
    hdr2 = cb._AUTH_MAGIC + os.urandom(cb._AUTH_SALT_BYTES)
    mac2 = cb._new_mac(hdr2)
    mac2.update(gz_enc2.read_bytes())
    dav.files["agent-20261205.db.gz.v2.enc"] = hdr2 + gz_enc2.read_bytes() + mac2.digest()
    dav.files["agent-20261205.db.xz.v2.enc"] = enc_v2_xz.read_bytes()
    mix_dest = tmp_path / "restore-mix"
    mix_dest.mkdir()
    mix_restored = cb.download_latest(mix_dest)
    assert mix_restored is not None and mix_restored.name == "agent-20261205.db"
    assert mix_restored.read_bytes() == payload


@needs_openssl
def test_verify_cloud_catches_corrupted_xz(env, tmp_path):
    import os
    bdir, _, dav, _, _ = env
    bad_xz = tmp_path / "bad.xz"
    bad_xz.write_bytes(cb._XZ_MAGIC + b"\x00\x01corrupted-xz-stream")
    bad_enc = tmp_path / "bad.enc"
    cb._openssl([], bad_xz, bad_enc)
    hdr = cb._AUTH_MAGIC + os.urandom(cb._AUTH_SALT_BYTES)
    mac = cb._new_mac(hdr)
    mac.update(bad_enc.read_bytes())
    dav.files["agent-20261205.db.xz.v2.enc"] = hdr + bad_enc.read_bytes() + mac.digest()

    res = bc.verify_cloud(bdir)
    assert res is not None and not res["ok"] and "не расшифровывается" in res["problems"][0]


@needs_openssl
def test_upload_pit_isolates_family_pruning_and_roundtrip(env):
    bdir, store, dav, sent, send = env
    main_copy = copy_for(bdir)
    assert cb.upload_latest(main_copy, send, NOW) == "ok"

    for i in range(33):
        dav.files[f"agent_pit-{20260101 + i:08d}.db.xz.v2.enc"] = b"pit-old"

    pit_copy = bdir / f"agent_pit-{date.today():%Y%m%d}.db"
    make_db(pit_copy)
    assert cb.upload_pit(pit_copy, send, NOW) == "ok"

    pit_name = f"agent_pit-{date.today():%Y%m%d}.db.xz.v2.enc"
    main_name = f"agent-{date.today():%Y%m%d}.db.xz.v2.enc"
    assert pit_name in dav.files and main_name in dav.files
    assert store["cloud_backup_pit"]["file"] == pit_name
    assert store["cloud_backup"]["file"] == main_name

    # Семейства разделены: list_remote по умолчанию не видит agent_pit, а prune(agent_pit) оставляет 30 PIT и не трогает agent-*
    with cb._client() as c:
        assert cb.list_remote(c) == [main_name]
        pit_remote = cb.list_remote(c, family="agent_pit")
    assert len(pit_remote) == 30 and pit_remote[-1] == pit_name

    dest = bdir / "restore_pit"
    dest.mkdir()
    restored = cb.download_latest(dest, family="agent_pit")
    assert restored is not None and restored.name == pit_copy.name
    assert restored.read_bytes() == pit_copy.read_bytes()

    # Сбой upload_pit (>3 дн.) не отправляет Telegram и не портит cloud_backup
    dav.down = True
    assert cb.upload_pit(pit_copy, send, NOW + timedelta(days=5)) == "error"
    assert sent == []
    assert store["cloud_backup"]["error"] is None
    assert store["cloud_backup_pit"]["error"] is not None
