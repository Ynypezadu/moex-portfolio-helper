"""Тесты фоновой классической музыки (модуль music, маршрут /music/{filename}, кнопка в шапке)."""
from __future__ import annotations

import base64
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

import app as app_mod
import music


def _basic_auth(password: str, username: str = "admin") -> dict[str, str]:
    token = base64.b64encode(f"{username}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def test_empty_or_missing_music_dir_hides_player(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    missing = tmp_path / "no-music"
    monkeypatch.setenv("AUTEMN_MUSIC_DIR", str(missing))
    monkeypatch.setattr(app_mod, "DASHBOARD_PASSWORD", "")

    assert music.list_tracks() == []

    client = TestClient(app_mod.app)
    res = client.get("/")
    assert res.status_code == 200
    assert 'id="btn-music"' not in res.text
    assert 'id="music-data"' not in res.text
    assert 'id="bg-music"' not in res.text

    empty = tmp_path / "empty-music"
    empty.mkdir()
    monkeypatch.setenv("AUTEMN_MUSIC_DIR", str(empty))
    assert music.list_tracks() == []
    res_empty = client.get("/")
    assert res_empty.status_code == 200
    assert 'id="btn-music"' not in res_empty.text


def test_list_tracks_filters_sorts_and_cleans_titles(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    mdir = tmp_path / "music"
    mdir.mkdir()
    outside = tmp_path / "outside.mp3"
    outside.write_bytes(b"ID3outside")

    (mdir / "02_Chopin_Nocturne.mp3").write_bytes(b"ID3chopin")
    (mdir / "03_Satie_Gymnopedie.flac").write_bytes(b"fLaCsatie")
    (mdir / "Franz Liszt — Liebestraum No. 3 in A-flat major.mp3").write_bytes(b"ID3liszt")
    (mdir / "01. Debussy - Clair de lune.m4a").write_bytes(b"M4Adebussy")
    (mdir / ".hidden.mp3").write_bytes(b"ID3hidden")
    (mdir / "alias-hidden.mp3").symlink_to(mdir / ".hidden.mp3")
    (mdir / "notes.txt").write_text("ignore", encoding="utf-8")
    (mdir / "sub").mkdir()
    (mdir / "sub" / "nested.mp3").write_bytes(b"ID3nested")
    (mdir / "escape.mp3").symlink_to(outside)

    monkeypatch.setenv("AUTEMN_MUSIC_DIR", str(mdir))
    tracks = music.list_tracks()
    assert [t["file"] for t in tracks] == [
        "01. Debussy - Clair de lune.m4a",
        "02_Chopin_Nocturne.mp3",
        "03_Satie_Gymnopedie.flac",
        "Franz Liszt — Liebestraum No. 3 in A-flat major.mp3",
    ]
    assert [t["title"] for t in tracks] == [
        "Debussy - Clair de lune",
        "Chopin Nocturne",
        "Satie Gymnopedie",
        "Franz Liszt — Liebestraum No. 3 in A-flat major",
    ]
    assert music.track_title("01_.mp3") == "01"
    assert music.track_title("___.mp3") == "___"
    assert tracks[3]["url"] == f"/music/{quote('Franz Liszt — Liebestraum No. 3 in A-flat major.mp3')}"


def test_index_renders_single_music_button_and_serves_range(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    mdir = tmp_path / "music"
    mdir.mkdir()
    name = "Franz Liszt — Liebestraum No. 3 in A-flat major.mp3"
    payload = b"ID3\x03\x00\x00\x00\x00\x00\x00" + b"PIANO" * 20
    (mdir / name).write_bytes(payload)

    monkeypatch.setenv("AUTEMN_MUSIC_DIR", str(mdir))
    monkeypatch.setattr(app_mod, "DASHBOARD_PASSWORD", "")

    client = TestClient(app_mod.app)
    res = client.get("/")
    assert res.status_code == 200
    html = res.text
    assert 'id="btn-music"' in html
    assert "toggleMusic()" in html
    assert 'id="music-data"' in html
    assert '<audio id="bg-music" preload="none" hidden></audio>' in html
    assert "Franz Liszt — Liebestraum No. 3 in A-flat major" in html

    url = f"/music/{quote(name)}"
    audio_res = client.get(url)
    assert audio_res.status_code == 200
    assert audio_res.headers["content-type"].startswith("audio/mpeg")
    assert audio_res.headers["cache-control"] == "private, max-age=86400"
    assert audio_res.headers["accept-ranges"] == "bytes"
    assert audio_res.content == payload

    range_res = client.get(url, headers={"Range": "bytes=0-9"})
    assert range_res.status_code == 206
    assert range_res.content == payload[:10]


def test_music_route_blocks_traversal_hidden_and_unsupported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    mdir = tmp_path / "music"
    mdir.mkdir()
    outside = tmp_path / "secret.mp3"
    outside.write_bytes(b"ID3secret")
    (mdir / ".hidden.mp3").write_bytes(b"ID3hidden")
    (mdir / "alias-hidden.mp3").symlink_to(mdir / ".hidden.mp3")
    (mdir / "readme.txt").write_text("not audio", encoding="utf-8")
    (mdir / "sub").mkdir()
    (mdir / "sub" / "nested.mp3").write_bytes(b"ID3nested")
    (mdir / "escape.mp3").symlink_to(outside)

    monkeypatch.setenv("AUTEMN_MUSIC_DIR", str(mdir))
    monkeypatch.setattr(app_mod, "DASHBOARD_PASSWORD", "")
    client = TestClient(app_mod.app)

    for bad in (
        "/music/missing.mp3",
        "/music/.hidden.mp3",
        "/music/alias-hidden.mp3",
        "/music/readme.txt",
        "/music/escape.mp3",
        "/music/sub%2Fnested.mp3",
        "/music/..%2Fapp.py",
        "/music/..%5Capp.py",
        "/music/../app.py",
        "/music/bad%00.mp3",
    ):
        assert client.get(bad).status_code == 404, bad


def test_music_route_requires_auth_when_password_configured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    mdir = tmp_path / "music"
    mdir.mkdir()
    (mdir / "track.mp3").write_bytes(b"ID3test")

    monkeypatch.setenv("AUTEMN_MUSIC_DIR", str(mdir))
    monkeypatch.setattr(app_mod, "DASHBOARD_PASSWORD", "")
    client = TestClient(app_mod.app)
    assert client.get("/music/track.mp3", headers={"X-Forwarded-For": "1.2.3.4"}).status_code == 401

    monkeypatch.setattr(app_mod, "DASHBOARD_PASSWORD", "strong-music-pass-99")
    assert client.get("/music/track.mp3").status_code == 401
    ok = client.get("/music/track.mp3", headers=_basic_auth("strong-music-pass-99"))
    assert ok.status_code == 200
    assert ok.content == b"ID3test"
