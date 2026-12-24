"""Тесты dossier.py: TTL словаря неудачных сетевых запросов `_net_failed` (Carbon P1.3, п.7)."""
from __future__ import annotations

from datetime import date, timedelta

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


