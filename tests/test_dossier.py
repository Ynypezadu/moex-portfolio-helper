"""Тесты dossier.py: TTL словаря неудачных сетевых запросов `_net_failed` (Carbon P1.3, п.7)."""
from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta, timezone

import pytest

import db
import disclosure_feed
import dossier
import market_history


@pytest.fixture(autouse=True)
def _tmp_dbs(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "dossier.db")
    monkeypatch.setattr(db, "raw_news_path", lambda: tmp_path / "dossier_raw.db")
    db.init_db()
    monkeypatch.setattr(dossier, "_net_failed", {})
    yield


def _div_item(secid: str = "SBER") -> dict:
    return {"secid": secid, "sec_type": "stock", "name": "Сбербанк", "price": 300.0}


def test_prune_net_failed_drops_stale_keeps_fresh_and_yesterday():
    today = date.today()
    old = today - timedelta(days=5)
    yesterday = today - timedelta(days=1)
    dossier._net_failed.update({"div:OLD": old, "inn:OLD": old,
                                "div:YDAY": yesterday, "div:NEW": today})

    dossier._prune_net_failed(today)

    assert "div:OLD" not in dossier._net_failed
    assert "inn:OLD" not in dossier._net_failed
    # TTL=2 дня: вчерашняя отметка ещё не мусор, свежая тем более
    assert dossier._net_failed["div:YDAY"] == yesterday
    assert dossier._net_failed["div:NEW"] == today


def test_prune_net_failed_respects_ttl_boundary():
    today = date.today()
    dossier._net_failed.update({"div:EDGE": today - timedelta(days=dossier.NET_FAILED_TTL_DAYS),
                                "div:OLDER": today - timedelta(days=dossier.NET_FAILED_TTL_DAYS + 1)})

    dossier._prune_net_failed(today)

    assert "div:EDGE" in dossier._net_failed        # ровно на границе TTL — ещё держим
    assert "div:OLDER" not in dossier._net_failed   # строго старше — удаляем


def test_dividends_line_skips_network_when_today_marked(monkeypatch):
    today = date.today()
    dossier._net_failed["div:SBER"] = today
    db.set_state("dividends:SBER", {"fetched_at": "2026-11-25T00:00:00+00:00",
                                    "items": [{"record_date": "2026-07-10", "amount": 33.0}]})
    calls: list[str] = []

    def boom(secid):
        calls.append(secid)
        raise AssertionError("сеть при свежей отметке о сбое не нужна")

    monkeypatch.setattr(market_history, "get_dividends", boom)
    monkeypatch.setattr(market_history, "dividends_loaded", lambda secid: True)
    monkeypatch.setattr(market_history, "dividends_fresh", lambda secid: False)

    line = dossier.dividends_line(_div_item(), today)

    assert calls == []
    assert line and line.startswith("Дивиденды")
    assert dossier._net_failed["div:SBER"] == today  # блокировка «тот же день» не сломана


def test_dividends_line_requests_network_when_mark_is_yesterday(monkeypatch):
    today = date.today()
    dossier._net_failed["div:SBER"] = today - timedelta(days=1)
    calls: list[str] = []

    monkeypatch.setattr(market_history, "get_dividends", lambda secid: calls.append(secid) or [])
    monkeypatch.setattr(market_history, "dividends_loaded", lambda secid: True)
    monkeypatch.setattr(market_history, "dividends_fresh", lambda secid: False)

    dossier.dividends_line(_div_item(), today)

    assert calls == ["SBER"]                          # вчерашняя отметка не блокирует
    assert dossier._net_failed["div:SBER"] == today   # сбой обновил отметку на сегодня


def test_inn_skips_network_when_today_marked(monkeypatch):
    today = date.today()
    dossier._net_failed["inn:SBER"] = today
    calls: list[str] = []
    monkeypatch.setattr(disclosure_feed, "_iss_inn", lambda code: calls.append(code) or "7700000001")

    assert dossier._inn("SBER") is None
    assert calls == []
    assert dossier._net_failed["inn:SBER"] == today


def test_inn_pops_mark_on_success_and_caches(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(disclosure_feed, "_iss_inn", lambda code: calls.append(code) or "7700000001")

    assert dossier._inn("SBER") == "7700000001"
    assert calls == ["SBER"]
    assert "inn:SBER" not in dossier._net_failed   # pop при успехе сохранён

    assert dossier._inn("SBER") == "7700000001"
    assert calls == ["SBER"]                       # второй раз — из кэша, без сети


def test_inn_requests_network_when_mark_is_yesterday(monkeypatch):
    today = date.today()
    dossier._net_failed["inn:GAZP"] = today - timedelta(days=1)
    calls: list[str] = []
    monkeypatch.setattr(disclosure_feed, "_iss_inn", lambda code: calls.append(code) or "7700000001")

    assert dossier._inn("GAZP") == "7700000001"
    assert calls == ["GAZP"]


def test_inn_prunes_stale_marks_of_other_codes(monkeypatch):
    old = date.today() - timedelta(days=5)
    dossier._net_failed.update({"inn:OLD": old, "div:OLD": old})
    monkeypatch.setattr(disclosure_feed, "_iss_inn", lambda code: "7700000001")

    dossier._inn("SBER")

    assert "inn:OLD" not in dossier._net_failed
    assert "div:OLD" not in dossier._net_failed



def test_girbo_wc_line_warns_when_wc_outpaces_revenue_over_20pp(tmp_path):
    import json
    inn = "7700001234"
    (tmp_path / f"{inn}.json").write_text(json.dumps({
        "status": "ok",
        "reports": [{
            "period": 2025,
            "published": True,
            "publishedCorrectionDate": "2026-04-15",
            "typeCorrections": [{
                "correction": {
                    "balance": {"current1210": 150, "previous1210": 100, "current1230": 150, "previous1230": 100},
                    "financialResult": {"current2110": 1050, "previous2110": 1000},
                }
            }],
        }],
    }), encoding="utf-8")
    msg = dossier.girbo_wc_line({"inn": inn}, date(2026, 12, 3), girbo_dir=tmp_path)
    assert msg is not None and "2025 г." in msg and "+45 п.п." in msg
    # Lookahead protection: report published in the future is ignored
    assert dossier.girbo_wc_line({"inn": inn}, date(2026, 4, 1), girbo_dir=tmp_path) is None


def test_refresh_girbo_cache_fetches_missing_and_skips_fresh(tmp_path):
    import json
    (tmp_path / "1111111111.json").write_text('{"status": "ok"}', encoding="utf-8")
    calls = []

    def fake_get(url):
        calls.append(url)
        if "search" in url:
            return {"content": [{"id": 42, "inn": "<b>2222222222</b>", "shortName": "ООО Тест", "ogrn": "102", "statusCode": "ACTIVE"}]}
        return [{"period": 2025, "published": True}]

    res = dossier.refresh_girbo_cache(["1111111111", "2222222222"], girbo_dir=tmp_path, pause_sec=0, fetch_json=fake_get)
    assert res == {"fetched": 1, "notfound": 0, "skipped": 1, "errors": 0}
    saved = json.loads((tmp_path / "2222222222.json").read_text(encoding="utf-8"))
    assert saved["status"] == "ok" and saved["orgId"] == 42 and len(calls) == 2


def test_girbo_wc_gap_skips_non_dict_type_corrections(tmp_path):
    import json
    inn = "3333333333"
    (tmp_path / f"{inn}.json").write_text(json.dumps({
        "status": "ok",
        "reports": [{
            "period": 2025,
            "published": True,
            "publishedCorrectionDate": "2026-04-15",
            "typeCorrections": [None, "garbage", {"correction": {
                "balance": {"current1210": 150, "previous1210": 100, "current1230": 150, "previous1230": 100},
                "financialResult": {"current2110": 1050, "previous2110": 1000},
            }}],
        }],
    }), encoding="utf-8")
    res = dossier.girbo_wc_gap({"inn": inn}, date(2026, 12, 3), girbo_dir=tmp_path)
    assert res is not None and res[0] == 2025 and res[1] == pytest.approx(45.0)


def test_news_lines_empty_without_raw_db_or_news_raw_table():
    now = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
    item = {"name": "Сбербанк", "secid": "SBER", "sec_type": "stock"}
    missing = db.raw_news_path().with_name("missing_news_raw.db")
    assert not missing.exists()
    assert dossier.news_lines(item, now, raw_path=missing) == []

    empty = db.raw_news_path()
    sqlite3.connect(empty).close()
    assert empty.exists()
    assert dossier.news_lines(item, now, raw_path=empty) == []


def test_news_lines_filters_excluded_sources_and_avoids_substring_matches():
    now = datetime.now(timezone.utc)
    item = {"name": "Тестнефть ао", "secid": "TSTN", "sec_type": "stock"}
    db.save_raw_news([
        {"source": "Интерфакс", "title": "Тестнефть увеличила добычу", "link": "https://example.com/ok",
         "published": now.isoformat(), "description": "ok"},
        {"source": "ТАСС", "title": "Тестнефть увеличила добычу по данным ТАСС", "link": "https://example.com/tass",
         "published": now.isoformat(), "description": "шум"},
        {"source": "Интерфакс", "title": "Тестнефтяные сбережения граждан выросли", "link": "https://example.com/sub",
         "published": now.isoformat(), "description": "подстрока"},
        {"source": "Интерфакс", "title": "Сбережения граждан выросли", "link": "https://example.com/sber",
         "published": now.isoformat(), "description": "сбер"},
    ])
    lines = dossier.news_lines(item, now)
    text = "\n".join(lines)
    assert "Тестнефть увеличила добычу" in text
    assert "ТАСС" not in text and "по данным ТАСС" not in text
    assert "сбережения" not in text and "Тестнефтяные" not in text

    sber = dossier.news_lines({"name": "Сбербанк", "secid": "SBER", "sec_type": "stock"}, now)
    assert sber == []


def test_news_lines_aliases_stems_short_secid_and_analyst_filter():
    now = datetime.now(timezone.utc)
    db.save_raw_news([
        {"source": "Интерфакс", "title": "Банковская система выросла", "link": "https://example.com/sys1",
         "published": now.isoformat(), "description": "noise"},
        {"source": "Интерфакс", "title": "АФК Система опубликовала отчёт", "link": "https://example.com/sys2",
         "published": now.isoformat(), "description": "ok"},
        {"source": "Интерфакс", "title": "Новые тарифы вступили в силу", "link": "https://example.com/nt1",
         "published": now.isoformat(), "description": "noise"},
        {"source": "Интерфакс", "title": "Новые технологии разместили выпуск", "link": "https://example.com/nt2",
         "published": now.isoformat(), "description": "ok"},
        {"source": "Интерфакс", "title": "Прибыль Сбербанка выросла", "link": "https://example.com/sb1",
         "published": now.isoformat(), "description": "ok"},
        {"source": "Интерфакс", "title": "Сбережения граждан выросли", "link": "https://example.com/sb2",
         "published": now.isoformat(), "description": "noise"},
        {"source": "Интерфакс", "title": "Норникель объявил дивиденды", "link": "https://example.com/gmkn",
         "published": now.isoformat(), "description": "ok"},
        {"source": "Интерфакс", "title": "Торги в режиме T+1", "link": "https://example.com/t1",
         "published": now.isoformat(), "description": "noise"},
        {"source": "Интерфакс", "title": "Аналитики ждут роста Тестнефти", "link": "https://example.com/an1",
         "published": now.isoformat(), "description": "forecast"},
        {"source": "Интерфакс", "title": "Аналитик ждёт роста Тестнефти", "link": "https://example.com/an1s",
         "published": now.isoformat(), "description": "forecast-singular"},
        {"source": "Интерфакс", "title": "Аналитики АКРА понизили рейтинг Тестнефть", "link": "https://example.com/an2",
         "published": now.isoformat(), "description": "rating"},
        {"source": "Интерфакс", "title": "Акции SBER выросли на торгах", "link": "https://example.com/sber-ticker",
         "published": now.isoformat(), "description": "ticker-fallback"},
    ])

    sistema = "\n".join(dossier.news_lines({"name": "Система БО", "sec_type": "bond"}, now))
    assert "АФК Система опубликовала отчёт" in sistema
    assert "Банковская система выросла" not in sistema

    nt = "\n".join(dossier.news_lines({"name": "Новые технологии", "sec_type": "bond"}, now))
    assert "Новые технологии разместили выпуск" in nt
    assert "Новые тарифы вступили в силу" not in nt

    sber = "\n".join(dossier.news_lines({"name": "Сбербанк", "secid": "SBER", "sec_type": "stock"}, now))
    assert "Прибыль Сбербанка выросла" in sber
    assert "Сбережения граждан выросли" not in sber

    sber_pao = "\n".join(dossier.news_lines({"name": "ПАО Сбербанк", "secid": "SBER", "sec_type": "stock"}, now))
    assert "Акции SBER выросли на торгах" in sber_pao

    gmkn = "\n".join(dossier.news_lines({"name": "ГМКНорНик", "secid": "GMKN", "sec_type": "stock"}, now))
    assert "Норникель объявил дивиденды" in gmkn

    tstn = "\n".join(dossier.news_lines({"name": "Тестнефть ао", "secid": "T", "sec_type": "stock"}, now))
    assert "Торги в режиме T+1" not in tstn
    assert "Аналитики ждут роста Тестнефти" not in tstn
    assert "Аналитик ждёт роста Тестнефти" not in tstn
    assert "Аналитики АКРА понизили рейтинг Тестнефть" in tstn



