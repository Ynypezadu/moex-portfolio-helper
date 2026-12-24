"""Фоновая классическая музыка из локальной папки music/ (опционально)."""
from __future__ import annotations

import os
import re
from pathlib import Path
from urllib.parse import quote

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_MUSIC_DIR = BASE_DIR / "music"

SUPPORTED_EXTS: dict[str, str] = {
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".ogg": "audio/ogg",
    ".opus": "audio/opus",
    ".wav": "audio/wav",
    ".flac": "audio/flac",
}

_LEADING_NUM_RE = re.compile(r"^\d{1,3}[\s._-]+(?=[A-Za-zА-Яа-яЁё])")


def music_dir() -> Path:
    """Возвращает каталог с треками (из AUTEMN_MUSIC_DIR или ./music)."""
    override = os.getenv("AUTEMN_MUSIC_DIR", "").strip()
    return Path(override) if override else DEFAULT_MUSIC_DIR


def track_title(filename: str) -> str:
    """Аккуратное название трека из имени файла для подсказки в шапке."""
    raw_stem = Path(filename).stem
    stem = raw_stem.strip()
    if " " not in stem and "_" in stem:
        stem = stem.replace("_", " ")
    stem = _LEADING_NUM_RE.sub("", stem)
    cleaned = " ".join(stem.split()).strip()
    return cleaned or raw_stem


def list_tracks(directory: Path | None = None) -> list[dict[str, str]]:
    """Список доступных аудиофайлов из каталога (без рекурсии), отсортированный по имени."""
    root = directory if directory is not None else music_dir()
    if not root.is_dir():
        return []
    root_resolved = root.resolve()
    entries: list[Path] = []
    for entry in root.iterdir():
        if entry.name.startswith("."):
            continue
        if entry.suffix.lower() not in SUPPORTED_EXTS:
            continue
        try:
            resolved = entry.resolve()
        except OSError:
            continue
        if resolved.parent != root_resolved or resolved.name.startswith(".") or not resolved.is_file():
            continue
        entries.append(entry)
    entries.sort(key=lambda p: p.name.lower())
    return [
        {
            "file": p.name,
            "title": track_title(p.name),
            "url": f"/music/{quote(p.name)}",
        }
        for p in entries
    ]


def resolve_track(filename: str, directory: Path | None = None) -> tuple[Path, str] | None:
    """Безопасно проверяет имя трека и возвращает (путь, mime) либо None."""
    if not filename or filename.startswith("."):
        return None
    if "/" in filename or "\\" in filename or "\x00" in filename:
        return None
    if Path(filename).name != filename:
        return None
    ext = Path(filename).suffix.lower()
    media_type = SUPPORTED_EXTS.get(ext)
    if not media_type:
        return None
    root = (directory if directory is not None else music_dir()).resolve()
    if not root.is_dir():
        return None
    try:
        candidate = (root / filename).resolve()
    except OSError:
        return None
    if candidate.parent != root or candidate.name.startswith(".") or not candidate.is_file():
        return None
    return candidate, media_type
