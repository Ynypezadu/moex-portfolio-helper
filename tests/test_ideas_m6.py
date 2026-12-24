"""М6: снимки счёта и сравнение с фондом денежного рынка. Все данные выдуманные."""
from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

import account_compare as ac
import db
import vtb_parser as vp


@pytest.fixture(autouse=True)
def _tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "x.db")
    db.init_db()
    yield


def rows_with_movements():
    d = datetime(2026, 11, 3)
    return [
        (None, "Отчёт за период с 01.11.2026 по 20.11.2026"),
        (None, "Движение денежных средств", None),
        (None, "Дата", "Сумма", "Валюта", "Тип операции", "Комментарий"),
        (None, "Основной рынок"),
        (None, d, "50000.0", "RUR", "Зачисление денежных средств", "Перечисление ДС для приобретения ценных бумаг"),
        (None, d, "50000.0", "RUR", "Зачисление денежных средств", "Перечисление ДС для приобретения ценных бумаг"),
        (None, datetime(2026, 11, 5), "-20000.0", "RUR", "Списание денежных средств", "Вывод денежных средств с брокерского счета 123"),
        (None, datetime(2026, 11, 6), "-500.0", "RUR", "Списание", "Вывод ДС под нерассчитанные сделки"),
        (None, datetime(2026, 11, 7), "-12.0", "RUR", "Вознаграждение брокера", "Комиссия Банка за заключение сделок"),
        (None, datetime(2026, 11, 8), "1200.0", "RUR", "Купонный доход", "Выплата купонного дохода по облигациям ООО Икс"),
        (None, datetime(2026, 11, 9), "99999.0", "RUR", "Сальдо", "Сальдо расчетов по сделкам с ценными бумагами"),
        (None, "Отчёт об остатках ценных бумаг"),
        (None, datetime(2026, 11, 10), "777.0", "RUR", "Зачисление денежных средств", "после раздела — не читаем"),
    ]


def test_parser_reads_external_flows_and_income():
    cm = vp._extract_cash_movements(rows_with_movements())
    assert cm["found"]
    assert [(f["date"], f["amount"]) for f in cm["external"]] == [
        ("2026-11-03", 50000.0), ("2026-11-03", 50000.0), ("2026-11-05", -20000.0)]
    assert cm["income"] == [{"date": "2026-11-08", "amount": 1200.0}]
    assert vp._extract_cash_movements([(None, "что-то другое")]) == {"found": False, "external": [], "income": []}


def report(day, total, flows=None, found=True, stocks=(("RU1", 10, 1000.0),), bonds=(("RU2", 100, 90000.0),), period_from=None,
           income=None):
    items = [{"isin": i, "name": "Акция", "sec_type": "stock", "quantity": q, "value_rub": v} for i, q, v in stocks]
    items += [{"isin": i, "name": "Икс 1Р1", "sec_type": "bond", "quantity": q, "value_rub": v} for i, q, v in bonds]
    return {"report_date": day, "period_from": period_from or day, "total_rub": total, "total_value_rub": total, "items": items,
            "cash_rub": 500.0, "trades": [{}, {}],
            "cash_movements": {"found": found, "external": flows or [], "income": income or []}}


def test_snapshot_saved_with_shares_and_flows():
    rep = report("2026-11-20", 100_000.0, flows=[{"date": "2026-11-03", "amount": 30000.0}, {"date": "2026-11-05", "amount": -5000.0}])
    db.save_rating("RU2", "BBB", "АКРА BBB", None)
    snap = ac.build_snapshot(rep, 3, db.get_ratings())
    db.save_account_snapshot(snap)
    db.save_account_snapshot(snap)  # тот же отчёт повторно — одна запись
    (row,) = db.get_account_snapshots()
    assert row["deposits_rub"] == 30000.0 and row["withdrawals_rub"] == 5000.0 and row["flows_known"] == 1
    d = row["details"]
    assert d["below_a_minus_pct"] == pytest.approx(90.0) and d["stock_pct"] == pytest.approx(1.0)
    assert d["n_trades_report"] == 2 and d["n_picks_bought"] == 3 and d["stocks"]["RU1"] == [10, 1000.0]


def test_dietz_with_deposit_and_without():
    # 100 000 → 130 000; 20 000 внесли ровно в середине: прибыль 10 000 на базе 110 000
    flows = [{"date": "2026-11-16", "amount": 20_000.0}]
    assert ac.dietz(100_000, 130_000, flows, "2026-11-01", "2026-12-01") == pytest.approx(10_000 / 110_000 * 100, rel=0.05)
    assert ac.dietz(100_000, 101_000, [], "2026-11-01", "2026-12-01") == pytest.approx(1.0)
    assert ac.dietz(0, 5, [], "2026-11-01", "2026-12-01") is None


FUND = [("2026-10-20", 100.0), ("2026-11-20", 101.2)]
INDEX = [("2026-10-20", 200.0), ("2026-11-20", 204.0)]


def _two(flows_known=True, income=None, v1=103_500.0, flows=None, stock_val=1200.0):
    a = ac.build_snapshot(report("2026-10-20", 100_000.0, stocks=(("RU1", 10, 1000.0),)), 0, {})
    b = ac.build_snapshot(report("2026-11-20", v1, flows=flows, found=flows_known, period_from="2026-10-21",
                                 stocks=(("RU1", 10, stock_val),), income=income), 0, {})
    db.save_account_snapshot(a)
    db.save_account_snapshot(b)
    return db.get_account_snapshots()


def test_compare_account_vs_fund_and_index():
    snaps = _two(income=[{"date": "2026-11-01", "amount": 2000.0}])
    res = ac.compare(snaps[0], snaps[1], snaps, FUND, INDEX)
    assert res["account_pct"] == pytest.approx(3.5) and res["fund_pct"] == pytest.approx(1.2) and res["index_pct"] == pytest.approx(2.0)
    assert res["flows_known"] and res["parts_rub"]["coupons"] == 2000.0 and res["parts_rub"]["stocks"] == pytest.approx(200.0)
    assert res["parts_rub"]["bonds"] == pytest.approx(1300.0)  # 3500 − 2000 − 200
    text = ac.line(res)
    assert text.startswith("За месяц счёт +3,5% — лучше фонда денежного рынка (+1,2%) на 2,3 п.п.")
    assert "купоны и дивиденды (+2 000 ₽)" in text and "Без учёта пополнений" not in text


def test_compare_without_flows_says_so_and_ignores_deposits():
    snaps = _two(flows_known=False, v1=99_000.0)
    res = ac.compare(snaps[0], snaps[1], snaps, FUND, INDEX)
    assert not res["flows_known"] and res["net_flows_rub"] == 0
    assert ac.line(res) is None            # потоки неизвестны — человеку сравнение не показываем


def test_deposit_is_not_counted_as_profit():
    snaps = _two(v1=130_000.0, flows=[{"date": "2026-11-05", "amount": 25_000.0}])
    res = ac.compare(snaps[0], snaps[1], snaps, FUND, INDEX)
    assert res["profit_rub"] == pytest.approx(5_000.0) and res["account_pct"] < 6.0


def test_gap_in_report_coverage_makes_flows_unknown():
    snaps = _two(flows=[])
    snaps[1]["period_from"] = "2026-11-10"      # отчёт начинается позже предыдущего снимка — потоки между не видны
    assert ac.compare(snaps[0], snaps[1], snaps, FUND, INDEX)["flows_known"] is False


def test_monthly_state_and_site_line(monkeypatch):
    _two(income=[{"date": "2026-11-01", "amount": 2000.0}])
    res = ac.maybe_compute(db.get_account_snapshots(), lambda s: FUND, lambda s: INDEX)
    assert res and db.get_state(ac.STATE_LAST)["to"] == "2026-11-20"
    # тот же отчёт загрузили повторно — сравнение пересчитано, в истории одна запись за дату
    assert ac.maybe_compute(db.get_account_snapshots(), lambda s: FUND, lambda s: INDEX)
    assert len(db.get_state(ac.STATE_HISTORY)) == 1
    db.save_account_snapshot(ac.build_snapshot(report("2026-11-25", 104_000.0, period_from="2026-11-21"), 0, {}))
    assert ac.maybe_compute(db.get_account_snapshots(), lambda s: FUND, lambda s: INDEX) is None  # раньше месяца не повторяем
    assert ac.site_view(date.today()).startswith("За месяц счёт")
    assert ac.site_view(date(2099, 1, 1)) is None   # старая строка с сайта уходит


def test_no_baseline_no_line():
    db.save_account_snapshot(ac.build_snapshot(report("2026-11-20", 100_000.0), 0, {}))
    assert ac.maybe_compute(db.get_account_snapshots(), lambda s: FUND, lambda s: INDEX) is None
    assert ac.site_view() is None


def test_line_none_without_fund():
    assert ac.line({"account_pct": 1.0, "fund_pct": None, "parts_rub": {}}) is None


def test_site_shows_line(monkeypatch):
    from fastapi.testclient import TestClient
    import app as app_module
    monkeypatch.setattr(app_module, "auth_dependency", lambda request: None)
    monkeypatch.setattr(ac, "site_view", lambda today=None: "За месяц счёт +1,0% — тест")
    assert "За месяц счёт +1,0% — тест" in TestClient(app_module.app).get("/").text


def test_record_writes_snapshot_and_never_raises(monkeypatch):
    assert ac.record(report("2026-11-20", 100_000.0)) is None
    assert len(db.get_account_snapshots()) == 1
    assert ac.record({"items": []}) is None          # без даты отчёта — тихо
    monkeypatch.setattr(db, "save_account_snapshot", lambda s: 1 / 0)
    assert ac.record(report("2026-11-21", 1.0)) is None


def test_label_days_when_not_a_month():
    res = {"account_pct": 1.0, "fund_pct": 0.5, "parts_rub": {}, "flows_known": True, "days": 30}
    assert ac.line(res).startswith("За месяц счёт")
    assert ac.line({**res, "days": 60}).startswith("За 60 дн. счёт")
    assert ac.line({**res, "days": 26}).startswith("За 26 дн. счёт")


def test_empty_cash_section_is_not_known_flows():
    # раздел найден, но ни одной операции не распознано — «потоков нет» утверждать нельзя
    snap = ac.build_snapshot(report("2026-11-20", 100_000.0, flows=[], found=True), 0, {})
    assert snap["flows_known"] is False
    snap = ac.build_snapshot(report("2026-11-20", 100_000.0, flows=[], found=True, income=[{"date": "2026-11-01", "amount": 1.0}]), 0, {})
    assert snap["flows_known"] is True


def test_line_names_remainder_as_revaluation_fees_taxes():
    res = {"account_pct": 1.0, "fund_pct": 0.5, "flows_known": True, "days": 30,
           "parts_rub": {"coupons": 10.0, "bonds": 5000.0, "stocks": 20.0}}
    assert "остальное (переоценка облигаций, комиссии, налоги)" in ac.line(res)
