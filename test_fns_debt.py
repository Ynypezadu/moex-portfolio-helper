"""Тесты налоговой недоимки ФНС (fns_debt.py), сид-загрузки в app.py и строки в dossier.py."""
from __future__ import annotations

import io
import json
import sqlite3
import zipfile
from contextlib import closing
from datetime import date, timedelta

import httpx
import pytest

import db
import default_risk
import dossier
import fns_debt


@pytest.fixture(autouse=True)
def _tmp_dbs(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "fns.db")
    raw = tmp_path / "fns_raw.db"
    monkeypatch.setattr(db, "raw_news_path", lambda: raw)
    db.init_db()
    yield


def _seed_issuer_inn(code: str, inn: str) -> None:
    rpath = db.raw_news_path()
    with closing(sqlite3.connect(rpath)) as c, c:
        c.execute("CREATE TABLE IF NOT EXISTS issuer_inn (code TEXT PRIMARY KEY, inn TEXT, checked_at TEXT)")
        c.execute("INSERT OR REPLACE INTO issuer_inn (code, inn, checked_at) VALUES (?, ?, '2026-11-24')", (code, inn))


def test_thresholds_by_rating_and_exchange_debt():
    # Рейтинг A− и выше или неизвестен: >= 1 млн ₽ ИЛИ >= 0.1% биржевого долга
    assert not fns_debt.is_above_threshold(999_999.0, "A-")
    assert fns_debt.is_above_threshold(1_000_000.0, "A-")
    assert not fns_debt.is_above_threshold(500_000.0, None)
    assert fns_debt.is_above_threshold(1_000_000.0, None)
    assert fns_debt.is_above_threshold(500_000.0, "AA", exchange_debt_bn=0.5)   # 0.1% от 500 млн = 500 тыс.
    assert not fns_debt.is_above_threshold(499_999.0, "AA", exchange_debt_bn=0.5)

    # Рейтинг ниже A−: >= 100 тыс. ₽
    assert not fns_debt.is_above_threshold(99_999.0, "BBB+")
    assert fns_debt.is_above_threshold(100_000.0, "BBB+")
    assert fns_debt.is_above_threshold(100_000.0, "BB")


def test_load_seed_if_empty_only_when_empty(tmp_path):
    seed_file = tmp_path / "seed.json"
    seed_file.write_text(json.dumps({
        "7700000001": {"debt_rub": 2_500_000.0, "as_of": "2026-10-01"},
        "bad_inn": {"debt_rub": 100.0, "as_of": "2026-10-01"},
    }), encoding="utf-8")
    assert fns_debt.load_seed_if_empty(seed_path=seed_file) == 1
    assert db.get_fns_debt("7700000001")["debt_rub"] == 2_500_000.0
    # Повторный вызов при непустой таблице ничего не перезаписывает
    seed_file.write_text(json.dumps({"7700000002": {"debt_rub": 5_000_000.0, "as_of": "2026-10-01"}}), encoding="utf-8")
    assert fns_debt.load_seed_if_empty(seed_path=seed_file) == 0
    assert db.get_fns_debt("7700000002") is None


def test_parse_zip_stream_and_discover_zip_url():
    html = (
        '<a href="https://data.nalog.gov.ru/opendata/7707329152-debtam/data-20260401-structure-20200408.zip">old</a>'
        '<a href="https://data.nalog.gov.ru/opendata/7707329152-debtam/data-20261001-structure-20200408.zip">new</a>'
        '<a href="https://data.nalog.gov.ru/opendata/7707329152-debtam/data-20260701-structure-20200408.zip">mid</a>'
    )
    url, rel = fns_debt.discover_zip_url(html)
    assert url.endswith("data-20261001-structure-20200408.zip") and rel == "2026-10-01"

    xml1 = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<Файл>'
        '<Документ ДатаСост="01.10.2026"><СведНП ИННЮЛ="7700000001"/>'
        '<СведНедоим ОбщСумНедоим="1500000.5"/></Документ>'
        '<Документ ДатаСост="01.10.2026"><СведНП ИННЮЛ="9999999999"/>'
        '<СведНедоим ОбщСумНедоим="9000000"/></Документ>'
        '</Файл>'
    ).encode("utf-8")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("part1.xml", xml1)
    buf.seek(0)
    found, as_of = fns_debt.parse_zip_stream(buf, {"7700000001"})
    assert as_of == "2026-10-01"
    assert found == {"7700000001": (1500000.5, "2026-10-01")}


def test_parse_zip_stream_rejects_oversized_unpacked(monkeypatch):
    monkeypatch.setattr(fns_debt, "MAX_UNPACKED_BYTES", 10)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("part1.xml", '<?xml version="1.0" encoding="utf-8"?><Файл><Документ/></Файл>'.encode("utf-8"))
    buf.seek(0)
    with pytest.raises(fns_debt.UnpackedTooLargeError):
        fns_debt.parse_zip_stream(buf, {"7700000001"})


def test_malformed_number_is_not_unpacked_too_large():
    # Ошибка разбора (не число) — обычный ValueError, НЕ UnpackedTooLargeError:
    # диагностика «слишком большой архив» не должна приклеиваться к другим ошибкам парсера.
    xml = ('<?xml version="1.0" encoding="utf-8"?><Файл>'
           '<Документ ДатаСост="01.10.2026"><СведНП ИННЮЛ="7700000001"/>'
           '<СведНедоим ОбщСумНедоим="не-число"/></Документ></Файл>').encode("utf-8")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("part1.xml", xml)
    buf.seek(0)
    with pytest.raises(ValueError) as excinfo:
        fns_debt.parse_zip_stream(buf, {"7700000001"})
    assert not isinstance(excinfo.value, fns_debt.UnpackedTooLargeError)


def test_extract_doc_debt_handles_empty_and_whitespace_sums():
    import xml.etree.ElementTree as ET

    # Пустой и пробельный ОбщСумНедоим не роняют парсинг; сумма берётся из fallback
    xml = (
        '<Документ ДатаСост="01.10.2026"><СведНП ИННЮЛ="7700000001"/>'
        '<СведНедоим ОбщСумНедоим=""/>'
        '<СведНедоим ОбщСумНедоим="  " СумНедНалог="800000" СумПени="300000" СумШтраф="100000"/>'
        '</Документ>'
    ).encode("utf-8")
    inn, total, as_of = fns_debt._extract_doc_debt(ET.fromstring(xml))
    assert inn == "7700000001"
    assert total == 1_200_000.0
    assert as_of == "2026-10-01"


def test_parse_xml_stream_sums_distinct_docs_and_ignores_duplicates():
    xml = (
        '<?xml version="1.0" encoding="utf-8"?><Файл>'
        '<Документ ИдДок="doc1" ДатаСост="01.10.2026"><СведНП ИННЮЛ="7700000001"/>'
        '<СведНедоим ОбщСумНедоим="100"/></Документ>'
        '<Документ ИдДок="doc2" ДатаСост="01.10.2026"><СведНП ИННЮЛ="7700000001"/>'
        '<СведНедоим ОбщСумНедоим="200"/></Документ>'
        '<Документ ИдДок="doc2" ДатаСост="01.10.2026"><СведНП ИННЮЛ="7700000001"/>'
        '<СведНедоим ОбщСумНедоим="999"/></Документ>'
        '<Документ ИдДок="doc3" ДатаСост="01.10.2026"><СведНП ИННЮЛ="9999999999"/>'
        '<СведНедоим ОбщСумНедоим="999"/></Документ>'
        '</Файл>'
    ).encode("utf-8")
    out = {}
    last = fns_debt.parse_xml_stream(io.BytesIO(xml), set(), out)
    assert last == "2026-10-01"
    assert out["7700000001"][0] == 300.0  # 100 + 200; дубль doc2 не удваивается
    assert out["9999999999"][0] == 999.0


def test_parse_xml_stream_docs_without_docid_are_summed():
    # Без ИдДок документы нельзя отличить от дублей → считаются отдельными и суммируются
    xml = (
        '<?xml version="1.0" encoding="utf-8"?><Файл>'
        '<Документ ДатаСост="01.10.2026"><СведНП ИННЮЛ="7700000001"/>'
        '<СведНедоим ОбщСумНедоим="100"/></Документ>'
        '<Документ ДатаСост="01.10.2026"><СведНП ИННЮЛ="7700000001"/>'
        '<СведНедоим ОбщСумНедоим="50"/></Документ>'
        '</Файл>'
    ).encode("utf-8")
    out = {}
    fns_debt.parse_xml_stream(io.BytesIO(xml), set(), out)
    assert out["7700000001"][0] == 150.0


def test_refresh_if_due_handles_unavailable_safely(monkeypatch):
    monkeypatch.setattr(fns_debt, "known_issuer_inns", lambda *a: {"7700000001"})

    def fail_handler(request):
        raise httpx.ConnectError("site down")

    client = httpx.Client(transport=httpx.MockTransport(fail_handler))
    res = fns_debt.refresh_if_due(today=date(2026, 11, 25), client=client, log=lambda *_: None)
    assert res["status"] == "unavailable"
    # В тот же день повторно не дёргает сайт (cooldown)
    res2 = fns_debt.refresh_if_due(today=date(2026, 11, 25), client=client, log=lambda *_: None)
    assert res2["status"] == "cooldown"


def test_refresh_if_due_downloads_and_respects_interval(monkeypatch):
    monkeypatch.setattr(fns_debt, "known_issuer_inns", lambda *a: {"7700000001"})
    xml_bytes = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<Файл><Документ ДатаСост="01.10.2026"><СведНП ИННЮЛ="7700000001"/>'
        '<СведНедоим СумНедНалог="800000" СумПени="300000" СумШтраф="100000"/></Документ></Файл>'
    ).encode("utf-8")
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w") as zf:
        zf.writestr("a.xml", xml_bytes)
    zip_data = zbuf.getvalue()
    zip_url = "https://data.nalog.gov.ru/opendata/7707329152-debtam/data-20261001-structure-20200408.zip"

    def handler(request):
        if str(request.url) == zip_url:
            return httpx.Response(200, content=zip_data)
        return httpx.Response(200, text=f'<a href="{zip_url}">zip</a>')

    client = httpx.Client(transport=httpx.MockTransport(handler))
    today = date(2026, 11, 25)
    res = fns_debt.refresh_if_due(today=today, client=client, log=lambda *_: None)
    assert res["status"] == "ok" and res["matched"] == 1
    assert db.get_fns_debt("7700000001")["debt_rub"] == 1_200_000.0
    assert fns_debt.refresh_if_due(today=today + timedelta(days=5), client=client)["status"] == "fresh"


def test_tainted_and_dossier_line():
    db.save_bond_card("B1", "RU000B1", {"EMITTER_ID": "E1"})
    db.save_bond_card("B2", "RU000B2", {"EMITTER_ID": "E1"})
    _seed_issuer_inn("RU000B1", "7700000001")
    db.upsert_fns_debts([{"inn": "7700000001", "debt_rub": 1_500_000.0, "as_of": "2026-10-01"}])

    t = default_risk.tainted_issuers()
    assert "7700000001" in t["inns"]
    assert "E1" in t["emitter_ids"]
    assert "RU000B1" in t["isins"] and "RU000B2" in t["isins"]
    assert default_risk.tainted_reason({"isin": "RU000B2", "emitter_id": "E1"}, t) is not None

    # ОФЗ не попадает в tainted
    assert default_risk.tainted_reason({"isin": "SU26000", "kind": "ofz", "inn": "7700000001"}, t) is None

    # Справочная строка в деле эмитента
    lines = dossier.build({"isin": "RU000B1", "secid": "B1", "emitter_id": "E1", "sec_type": "bond"}, parts=("fns_debt",))
    assert len(lines) == 1 and "Налоговая недоимка ФНС" in lines[0] and "1 500 000" in lines[0]


def test_dossier_line_resolves_only_unambiguous_cached_issuer(monkeypatch):
    db.save_bond_card("B1", "RU000B1", {"EMITTER_ID": "E1"})
    db.save_bond_card("B1-ALT", "RU000B1", {"EMITTER_ID": "E1"})
    db.save_bond_card("B2", "RU000B2", {"EMITTER_ID": "E2"})
    db.save_bond_card("B3", "RU000B3", {})
    _seed_issuer_inn("RU000B1", "7700000001")
    db.upsert_fns_debts([{"inn": "7700000001", "debt_rub": 500_000.0, "as_of": "2026-10-01"}])
    monkeypatch.setattr(default_risk, "candidate_debts", lambda: {"E1": 0.5, "E2": 5.0})

    position = {"isin": "RU000B1", "secid": "b1", "sec_type": "bond", "rating": "AA"}
    assert "500 000" in fns_debt.dossier_line(position)
    assert fns_debt.dossier_line({**position, "isin": None, "inn": "7700000001"})
    assert fns_debt.dossier_line({**position, "emitter_id": "E2"}) is None
    assert fns_debt.dossier_line({**position, "secid": "B2"}) is None

    unknown = {"isin": "RU000UNKNOWN", "inn": "7700000001", "sec_type": "bond", "rating": "AA"}
    assert fns_debt.dossier_line(unknown) is None
    assert fns_debt.dossier_line({**unknown, "secid": "B1"}) is None
    assert fns_debt.dossier_line({**unknown, "isin": "RU000B3", "secid": "B3"}) is None

    # Тот же ISIN с двумя разными ID в кэше — долю недоимки считать небезопасно.
    db.save_bond_card("B1-ALT", "RU000B1", {"EMITTER_ID": "E2"})
    assert fns_debt.dossier_line(position) is None
    assert "500 000" in fns_debt.dossier_line({**position, "emitter_id": "E1"})


def test_bond_emitter_lookup_matches_each_code_only_in_its_own_column():
    db.save_bond_card("WITHOUT-ISIN", None, {"EMITTER_ID": "E1"})
    db.save_bond_card("B1", "RU000B1", {"EMITTER_ID": "E2"})

    assert db.find_bond_emitter_id("without-isin", None) is None
    assert db.find_bond_emitter_id(None, "ru000b1") is None
    assert db.find_bond_emitter_id(None, "without-isin") == "E1"
    assert db.find_bond_emitter_id("ru000b1", None) == "E2"


def test_empty_zip_does_not_wipe_existing_debts(monkeypatch):
    db.upsert_fns_debts([{"inn": "7700000001", "debt_rub": 2_000_000.0, "as_of": "2026-07-01"}])
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w") as zf:
        zf.writestr("empty.xml", '<?xml version="1.0" encoding="utf-8"?><Файл></Файл>'.encode("utf-8"))
    zip_data = zbuf.getvalue()
    zip_url = "https://data.nalog.gov.ru/opendata/7707329152-debtam/data-20261001-structure-20200408.zip"

    def handler(request):
        if str(request.url) == zip_url:
            return httpx.Response(200, content=zip_data)
        return httpx.Response(200, text=f'<a href="{zip_url}">zip</a>')

    client = httpx.Client(transport=httpx.MockTransport(handler))
    res = fns_debt.download_and_parse(zip_url, {"7700000001"}, client=client)
    assert res["ok"] is False
    assert db.get_fns_debt("7700000001")["debt_rub"] == 2_000_000.0

    monkeypatch.setattr(fns_debt, "known_issuer_inns", lambda *a: {"7700000001"})
    res_ref = fns_debt.refresh(today=date(2026, 11, 25), client=client, log=lambda *_: None)
    assert res_ref["ok"] is False and res_ref["status"] == "unavailable"
    assert db.get_fns_debt("7700000001")["debt_rub"] == 2_000_000.0
    assert (db.get_state(fns_debt.STATE_KEY) or {}).get("last_checked") is None


def test_app_scheduler_has_fns_job():
    import app
    job_ids = {j.id for j in app.scheduler.get_jobs()}
    assert "fns_debt_refresh" in job_ids


def test_download_and_parse_disk_and_size_guards_and_inn_cache(monkeypatch):
    import shutil
    from types import SimpleNamespace

    # 1. Проверка свободного места < 500 МБ
    monkeypatch.setattr(shutil, "disk_usage", lambda p: SimpleNamespace(total=10**9, used=9 * 10**8, free=100 * 1024 * 1024))
    res_disk = fns_debt.download_and_parse("https://example.com/a.zip", {"7700000001"})
    assert res_disk["ok"] is False and res_disk["status"] == "low_disk"

    # 2. Лимит MAX_ZIP_BYTES и удаление временного файла в finally
    monkeypatch.setattr(shutil, "disk_usage", lambda p: SimpleNamespace(total=10**10, used=10**9, free=9 * 10**9))
    monkeypatch.setattr(fns_debt, "MAX_ZIP_BYTES", 10)
    zip_url = "https://data.nalog.gov.ru/opendata/7707329152-debtam/data-20261001-structure-20200408.zip"
    client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, content=b"0123456789ABCDEF")))
    res_big = fns_debt.download_and_parse(zip_url, {"7700000001"}, client=client)
    assert res_big["ok"] is False and res_big["status"] == "too_large"

    # 3. inn_map кэширует запрос к bond_cards
    db.save_bond_card("C1", "RU000C1", {"EMITTER_ID": "EC1", "EMITENT_INN": "7700001111"})
    fns_debt.invalidate_inn_cache()
    calls = 0
    orig_cards = db.get_bond_cards

    def counted_cards(*a, **kw):
        nonlocal calls
        calls += 1
        return orig_cards(*a, **kw)

    monkeypatch.setattr(db, "get_bond_cards", counted_cards)
    assert fns_debt.inn_for_item({"isin": "RU000C1"}) == "7700001111"
    assert fns_debt.inn_for_item({"emitter_id": "EC1"}) == "7700001111"
    assert calls == 1


def test_tmp_dir_is_project_local_not_tmp():
    import tempfile
    from pathlib import Path

    d = fns_debt._tmp_dir()
    assert d.name == "Autemn-research"
    assert d.exists()
    assert d.resolve() != Path(tempfile.gettempdir()).resolve()


def test_download_and_parse_writes_and_cleans_temp_in_research_dir(monkeypatch, tmp_path):
    import shutil
    from types import SimpleNamespace

    tmpdir = tmp_path / "research_tmp"
    tmpdir.mkdir()
    monkeypatch.setattr(fns_debt, "_tmp_dir", lambda: tmpdir)
    monkeypatch.setattr(shutil, "disk_usage", lambda p: SimpleNamespace(total=10**10, used=10**9, free=9 * 10**9))
    xml = (
        '<?xml version="1.0" encoding="utf-8"?><Файл>'
        '<Документ ДатаСост="01.10.2026"><СведНП ИННЮЛ="7700000001"/>'
        '<СведНедоим ОбщСумНедоим="1500000.5"/></Документ></Файл>'
    ).encode("utf-8")
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w") as zf:
        zf.writestr("a.xml", xml)
    client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, content=zbuf.getvalue())))
    res = fns_debt.download_and_parse("https://example.com/a.zip", {"7700000001"}, client=client)
    assert res["ok"] is True and res["matched"] == 1
    assert db.get_fns_debt("7700000001")["debt_rub"] == 1_500_000.5
    assert list(tmpdir.iterdir()) == []
