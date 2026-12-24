"""М1: «чёрный ящик» — сбои задач расписания в task_log, строка «Сбоев за неделю»."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

import db


@pytest.fixture(autouse=True)
def _tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "x.db")
    db.init_db()
    yield


def test_failure_logged_scrubbed_and_truncated(monkeypatch):
    secrets = {"DEEPSEEK_API_KEY": "sk-secret-123", "PERPLEXITY_API_KEY": "pplx-secret-456",
               "ROUTERAI_API_KEY": "router-secret-789", "LLM_API_KEY": "old-secret-012",
               "KIMI_API_KEY": "kimi-secret-345", "YADISK_APP_PASSWORD": "yadisk-pass-678",
               "BACKUP_ENC_KEY": "backup-enc-901", "DASHBOARD_PASSWORD": "dash-pass-234"}
    for name, secret in secrets.items():
        monkeypatch.setenv(name, secret)
    db.log_task("t1", False, "boom bot123456:ABC-def " + " ".join(secrets.values()) + " " + "x" * 500)
    (row,) = db.get_task_failures(7)
    assert row["task"] == "t1" and len(row["text"]) <= 300
    assert all(secret not in row["text"] for secret in secrets.values())
    assert "ABC-def" not in row["text"]


def test_scrub_secrets(monkeypatch):
    monkeypatch.setenv("APP_NAME", "autemn")
    monkeypatch.setenv("KIMI_API_KEY", "kimi-secret-value")
    monkeypatch.setenv("SHORT_KEY", "abc")
    out = db.scrub_secrets("bot123456:ABC-def app=autemn kimi-secret-value abc")
    assert "kimi-secret-value" not in out      # секретное имя вырезается
    assert "autemn" in out                     # несекретное имя остаётся
    assert "abc" in out                        # значение короче 6 символов не вырезается
    assert "ABC-def" not in out                # паттерн бота (_scrub_token) по-прежнему вырезается


def test_scrub_secrets_uses_whole_words(monkeypatch):
    # MONKEY/TOKENIZERS_* — не секретные имена: иначе очистка портила бы обычный текст
    monkeypatch.setenv("MONKEY", "monkey-value-123")
    monkeypatch.setenv("TOKENIZERS_PARALLELISM", "tokenizers-value-456")
    monkeypatch.setenv("SMTP_PASS", "smtp-pass-789")
    out = db.scrub_secrets("monkey-value-123 tokenizers-value-456 smtp-pass-789")
    assert "monkey-value-123" in out
    assert "tokenizers-value-456" in out
    assert "smtp-pass-789" not in out


def test_logged_prints_without_secret(capsys, monkeypatch):
    # Обёртка задач печатает ошибку в журнал сервера — там тоже не должно быть секрета
    import app as app_module

    monkeypatch.setenv("KIMI_API_KEY", "kimi-live-secret-123456")

    def boom() -> None:
        raise RuntimeError("llm auth failed key=kimi-live-secret-123456")

    app_module._logged("demo_job", boom)()
    out = capsys.readouterr().out
    assert "kimi-live-secret-123456" not in out
    assert "***" in out
    row = db.get_task_failures(7)[0]
    assert row["task"] == "demo_job" and "kimi-live-secret-123456" not in (row["text"] or "")


def test_success_only_sets_state():
    db.log_task("t2", True)
    assert db.get_state("task_ok:t2")
    assert db.get_task_failures(7) == []


def test_old_rows_purged_and_week_window():
    old = (datetime.now(timezone.utc) - timedelta(days=100)).isoformat()
    mid = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
    with db.get_conn() as conn:
        conn.execute("INSERT INTO task_log (task, at, ok, text) VALUES ('a', ?, 0, 'old')", (old,))
        conn.execute("INSERT INTO task_log (task, at, ok, text) VALUES ('b', ?, 0, 'mid')", (mid,))
        conn.commit()
    db.log_task("c", False, "new")  # заодно чистит старше 90 дней
    with db.get_conn() as conn:
        assert [r[0] for r in conn.execute("SELECT task FROM task_log ORDER BY id")] == ["b", "c"]
    assert [f["task"] for f in db.get_task_failures(7)] == ["c"]


def test_logged_wrapper(monkeypatch):
    import app as app_module
    def bad():
        raise RuntimeError("упало")
    app_module._logged("job_bad", bad)()
    app_module._logged("job_good", lambda: None)()
    assert db.get_task_failures(7)[0]["task"] == "job_bad" and "упало" in db.get_task_failures(7)[0]["text"]
    assert db.get_state("task_ok:job_good") and not db.get_state("task_ok:job_bad")


def test_all_scheduler_jobs_wrapped():
    import app as app_module
    jobs = app_module.scheduler.get_jobs()
    assert jobs and all(j.func.__name__ == "job" and j.func.__qualname__.startswith("_logged") for j in jobs)


def test_view_empty_and_filled():
    import app as app_module
    assert app_module._task_failures_view() == []
    db.log_task("ratings", False, "нет сети")
    (v,) = app_module._task_failures_view()
    assert v["task"] == "ratings" and v["text"] == "нет сети"


def test_site_shows_failure_line_only_when_failures(monkeypatch):
    from fastapi.testclient import TestClient
    import app as app_module
    monkeypatch.setattr(app_module, "auth_dependency", lambda request: None)
    page = TestClient(app_module.app).get("/").text
    assert "Сбоев за неделю" not in page
    db.log_task("ratings", False, "нет <сети>")
    page = TestClient(app_module.app).get("/").text
    assert "Сбоев за неделю: 1" in page and "ratings" in page and "нет &lt;сети&gt;" in page


def test_safe_wrapper_failure_reaches_task_log_without_task_ok():
    import app as app_module
    def bad():
        raise RuntimeError("тезис упал")
    app_module._logged("weekly_thesis_run", app_module._safe("weekly_thesis", bad))()
    (f,) = db.get_task_failures(7)
    assert f["task"] == "weekly_thesis_run" and "тезис упал" in f["text"]
    assert not db.get_state("task_ok:weekly_thesis_run")
