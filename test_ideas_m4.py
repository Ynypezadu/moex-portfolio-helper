"""М4: группы и отрасли эмитентов из data/issuers.json (выдуманный файл), потолок отрасли 15%."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

import bond_picker as bp
import db
import target_portfolio as tp
from test_bond_picker import ctx, market, rejected_rules

NOW = datetime(2026, 11, 13, 12, tzinfo=timezone.utc)
FRESH = (NOW - timedelta(days=3)).isoformat()
FAKE = {
    "100": {"name": "Эмитент А", "group": "Группа Икс", "sector": "Нефтегаз"},
    "101": {"name": "Эмитент Б", "group": "Группа Икс", "sector": "Нефтегаз"},
    "102": {"name": "Эмитент В", "group": None, "sector": "Лизинг"},
    "103": {"name": "Без отрасли", "group": None, "sector": None},
}


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "x.db")
    monkeypatch.setattr(bp, "ISSUERS_PATH", tmp_path / "issuers.json")
    bp._ISSUERS_CACHE.update(key=None, data={})
    yield
    bp._ISSUERS_CACHE.update(key=None, data={})


def _write(content):
    bp.ISSUERS_PATH.write_text(content if isinstance(content, str) else json.dumps(content, ensure_ascii=False), encoding="utf-8")


def test_loader_missing_and_broken_file():
    assert bp.load_issuers() == {} and bp.issuer_groups_from_file() == {} and bp.issuer_sectors() == {}
    _write("{не json")
    assert bp.load_issuers() == {}
    _write("[1, 2]")
    assert bp.load_issuers() == {}


def test_loader_groups_and_sectors():
    _write(FAKE)
    assert bp.issuer_groups_from_file() == {"100": "Группа Икс", "101": "Группа Икс"}
    assert bp.issuer_sectors() == {"100": "Нефтегаз", "101": "Нефтегаз", "102": "Лизинг"}


def test_file_groups_feed_get_issuer_groups_and_table_wins():
    _write(FAKE)
    db.set_issuer_group("101", "Ручная группа")
    assert db.get_issuer_groups() == {"100": "Группа Икс", "101": "Ручная группа"}


def test_group_makes_one_issuer_in_target_portfolio():
    _write(FAKE)
    items = [{"name": "А 1Р1", "sec_type": "bond", "isin": "A1", "value_rub": 30_000.0},
             {"name": "Б 1Р1", "sec_type": "bond", "isin": "B1", "value_rub": 30_000.0},
             {"name": "ОФЗ 26238", "sec_type": "bond", "isin": "O1", "value_rub": 540_000.0}]
    rat = {i["isin"]: {"rating": "AA", "updated_at": FRESH} for i in items}
    found = tp.violations(items, lambda p: p["value_rub"], 400_000.0, 0.0, rat, {"A1": "100", "B1": "101"},
                          db.get_issuer_groups(), NOW, 0)
    assert any("Группа Икс 6,0% при пределе 5%" in t for t in found)   # 60 тыс. из 1 млн вместе, по отдельности 3%


def test_sector_violation_line_and_ofz_excluded():
    _write(FAKE)
    items = [{"name": "А 1Р1", "sec_type": "bond", "isin": "A1", "value_rub": 100_000.0},
             {"name": "Б 1Р1", "sec_type": "bond", "isin": "B1", "value_rub": 100_000.0},
             {"name": "В 1Р1", "sec_type": "bond", "isin": "V1", "value_rub": 100_000.0},
             {"name": "ОФЗ 26238", "sec_type": "bond", "isin": "O1", "value_rub": 700_000.0}]
    rat = {i["isin"]: {"rating": "AA", "updated_at": FRESH} for i in items}
    em = {"A1": "100", "B1": "101", "V1": "102"}
    found = tp.violations(items, lambda p: p["value_rub"], 0.0, 0.0, rat, em, {}, NOW, 0, sectors=bp.issuer_sectors())
    assert "отрасль Нефтегаз: 20,0% облигаций при пределе 15%" in found   # 200 из 1000; «Лизинг» 10% — тихо
    assert not any("Лизинг" in t for t in found)
    # без файла и со старым отчётом — молчим
    assert not [t for t in tp.violations(items, lambda p: p["value_rub"], 0.0, 0.0, rat, em, {}, NOW, 0) if "отрасль" in t]
    assert not [t for t in tp.violations(items, lambda p: p["value_rub"], 0.0, 0.0, rat, em, {}, NOW, 30,
                                         sectors=bp.issuer_sectors()) if "отрасль" in t]


def test_picker_rejects_candidate_when_sector_would_exceed_15_percent():
    rows, u = market(8)
    sectors = {"C0": "Нефтегаз", "C1": "Нефтегаз", "C2": "Лизинг"}
    state = {"Нефтегаз": (140_000.0, 1_000_000.0, 900_000.0), "Лизинг": (50_000.0, 1_000_000.0, 900_000.0)}
    sel = bp.select(rows, u, ctx(sector_of=lambda c: sectors.get(c["secid"]),
                                 sector_state=lambda s: state[s]), log=lambda *_: None)
    # Нефтегаз: (0,15·1 000 000 − 140 000)/0,85 ≈ 11 765 ₽ — места хватает, но сумма урезана; C2 — свободно
    c0 = next(c for c in sel["ranked"] if c["secid"] == "C0")
    assert c0["room_rub"] == pytest.approx(10_000 / 0.85)
    state["Нефтегаз"] = (149_000.0, 1_000_000.0, 900_000.0)       # осталось ~1 176 ₽ < 5 000
    sel = bp.select(rows, u, ctx(sector_of=lambda c: sectors.get(c["secid"]),
                                 sector_state=lambda s: state[s]), log=lambda *_: None)
    assert rejected_rules(sel) == {"C0": "15", "C1": "15"}
    why = next(r for r in sel["rejected"] if r["secid"] == "C0")
    assert "отрасль «Нефтегаз»" in why["note"] and "15%" in why["note"]


def test_sector_state_excludes_ofz_and_counts_whole_bond_part():
    port = [{"sec_type": "bond", "name": "А 1Р1", "emitter_id": "100", "value": 150.0},
            {"sec_type": "bond", "name": "ОФЗ 1", "emitter_id": "100", "value": 500.0},
            {"sec_type": "stock", "name": "Акция", "emitter_id": "100", "value": 999.0},
            {"sec_type": "bond", "name": "Б 1Р1", "emitter_id": "102", "value": 350.0}]
    assert bp.sector_state(port, "Нефтегаз", {"100": "Нефтегаз", "102": "Лизинг"}) == (150.0, 1000.0, 500.0)


def test_sector_cap_skipped_when_corporate_part_is_small():
    rows, u = market(8)
    sectors = {"C0": "Нефтегаз"}
    sel = bp.select(rows, u, ctx(sector_of=lambda c: sectors.get(c["secid"]),
                                 sector_state=lambda s: (0.0, 20_000.0, 20_000.0)), log=lambda *_: None)
    assert "C0" not in rejected_rules(sel)              # корпоративных меньше 100 000 ₽ — не ограничиваем
    c0 = next(c for c in sel["ranked"] if c["secid"] == "C0")
    assert c0["room_rub"] > 20_000


def test_target_line_silent_when_corporate_part_is_small():
    _write(FAKE)
    items = [{"name": "А 1Р1", "sec_type": "bond", "isin": "A1", "value_rub": 30_000.0},
             {"name": "ОФЗ 26238", "sec_type": "bond", "isin": "O1", "value_rub": 900_000.0}]
    rat = {i["isin"]: {"rating": "AA", "updated_at": FRESH} for i in items}
    found = tp.violations(items, lambda p: p["value_rub"], 0.0, 0.0, rat, {"A1": "100"}, {}, NOW, 0, sectors=bp.issuer_sectors())
    assert not [t for t in found if "отрасль" in t]
