"""Публикация SQLite-снимка и сжатие предыдущих ночных копий."""
import gzip
import sqlite3
from contextlib import closing
from datetime import date, timedelta

import pytest

import db


@pytest.mark.parametrize("backup", [db.backup_to, db.backup_raw_news_to])
def test_backup_contains_committed_wal_without_sidecars(backup, tmp_path):
    live, copy = tmp_path / "live.db", tmp_path / "copy.db"
    with closing(sqlite3.connect(live)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("CREATE TABLE saved (v)")
        conn.execute("INSERT INTO saved VALUES ('from WAL')")
        conn.commit()
        assert (tmp_path / "live.db-wal").stat().st_size > 0
        backup(copy, live)
        assert sorted(p.name for p in tmp_path.glob("copy.db*")) == ["copy.db"]
        with closing(sqlite3.connect(copy)) as restored:
            assert restored.execute("SELECT v FROM saved").fetchall() == [("from WAL",)]
            assert restored.execute("PRAGMA integrity_check").fetchall() == [("ok",)]


@pytest.mark.parametrize("family", ["agent", "agent_news_raw"])
def test_rotation_retains_fourteen_dates_and_recovers_duplicates(family, tmp_path):
    files = [
        tmp_path / f"{family}-{date(2026, 11, 1) + timedelta(days=i):%Y%m%d}.db"
        for i in range(16)
    ]
    chunks = {path: (path.name.encode() + b"\n") * 10_000 for path in files}
    for path, content in chunks.items():
        path.write_bytes(content)
    files[1].with_suffix(".db.gz").write_bytes(b"expired")
    # Прерывание между публикацией gzip и удалением .db; второй случай — старый неполный архив.
    files[3].with_suffix(".db.gz").write_bytes(gzip.compress(chunks[files[3]]))
    files[4].with_suffix(".db.gz").write_bytes(gzip.compress(chunks[files[4]])[:-3])
    files[-1].with_suffix(".db.gz").write_bytes(gzip.compress(chunks[files[-1]]))
    unrelated = tmp_path / f"{family}-not-a-date.db"
    unrelated.write_bytes(b"other")
    for _ in range(2):
        db.rotate_backups(tmp_path, family, 14)
    assert {p for p in tmp_path.iterdir()} == (
        {unrelated, *files[-2:]} | {p.with_suffix(".db.gz") for p in files[2:-2]}
    )
    for path in files[2:-2]:
        assert gzip.decompress(path.with_suffix(".db.gz").read_bytes()) == chunks[path]


def test_failed_gzip_verification_does_not_remove_source(monkeypatch, tmp_path):
    source = tmp_path / "agent-20261101.db"
    target = source.with_suffix(".db.gz")
    source.write_bytes(b"x" * 20_000)
    target.write_bytes(b"existing gzip")
    monkeypatch.setattr(db, "_gzip_matches", lambda source, gzip_path: False)
    with pytest.raises(OSError, match="проверка gzip"):
        db._compress_backup(source, target)
    assert set(tmp_path.iterdir()) == {source, target}
    assert source.read_bytes() == b"x" * 20_000
    assert target.read_bytes() == b"existing gzip"
