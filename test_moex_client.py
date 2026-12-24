"""Тесты moex_client: разбор ответов ISS, get_market_data, calculate_cashflows. Сеть подменена (_get_json)."""
from __future__ import annotations

from datetime import date

import httpx
import pytest

import data_guard
import db
import moex_client as mc


@pytest.fixture(autouse=True)
def _no_sleep(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "moex.db")
    db.init_db()
    data_guard.reset_memory()
    monkeypatch.setattr(mc.time, "sleep", lambda s: None)
    mc._LOT_CACHE.clear()
    orig._LOT_CACHE.clear()
    yield
    data_guard.reset_memory()


def block(cols, *rows):
    return {"columns": list(cols), "data": [list(r) for r in rows]}


# ---------- мелкие функции ----------

def test_as_list_and_empty():
    assert mc._as_list(block(["A", "B"], [1, 2], [3, 4])) == [{"A": 1, "B": 2}, {"A": 3, "B": 4}]
    assert mc._as_list({}) == []


def test_group_to_engine_market():
    assert mc._group_to_engine_market("stock_shares") == ("stock", "shares")
    assert mc._group_to_engine_market("stock_etf") == ("stock", "shares")
    assert mc._group_to_engine_market("stock_index") == ("stock", "index")
    assert mc._group_to_engine_market("stock_bonds") == ("stock", "bonds")
    assert mc._group_to_engine_market(None) == ("stock", "bonds")


def test_norm_currency():
    assert mc._norm_currency(None) == "RUB"
    assert mc._norm_currency(" sur ") == "RUB"
    assert mc._norm_currency("RUR") == "RUB"
    assert mc._norm_currency("cny") == "CNY"


def test_clean_float():
    assert mc._clean_float("12.5") == 12.5
    assert mc._clean_float(None) is None
    assert mc._clean_float("abc") is None
    assert mc._clean_float(0) == 0.0


def test_parse_moex_date():
    assert mc._parse_moex_date("2026-11-20") == date(2026, 11, 20)
    assert mc._parse_moex_date("2026-11-20 00:00:00") == date(2026, 11, 20)
    assert mc._parse_moex_date("0000-00-00") is None
    assert mc._parse_moex_date(None) is None


# ---------- _get_json ----------

class _R:
    def __init__(self, code, js=None, bad_json=False):
        self.status_code, self._js, self._bad = code, js, bad_json

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("err", request=None, response=None)

    def json(self):
        if self._bad:
            raise ValueError("не json")
        return self._js


def test_get_json_retries_on_503_then_ok(monkeypatch):
    answers = iter([_R(503), _R(200, {"ok": 1})])
    monkeypatch.setattr(mc._HTTP_CLIENT, "get", lambda *a, **k: next(answers))
    assert mc._get_json("u") == {"ok": 1}


def test_get_json_gives_up_after_retries_on_transport_error(monkeypatch):
    calls = []

    def boom(*a, **k):
        calls.append(1)
        raise httpx.ConnectError("x")

    monkeypatch.setattr(mc._HTTP_CLIENT, "get", boom)
    with pytest.raises(mc.MoexError):
        mc._get_json("u", retries=3)
    assert len(calls) == 3


def test_get_json_non_json_200_is_moex_error(monkeypatch):
    monkeypatch.setattr(mc._HTTP_CLIENT, "get", lambda *a, **k: _R(200, bad_json=True))
    with pytest.raises(mc.MoexError):
        mc._get_json("u")


def test_get_json_404_not_retried(monkeypatch):
    calls = []
    monkeypatch.setattr(mc._HTTP_CLIENT, "get", lambda *a, **k: calls.append(1) or _R(404))
    with pytest.raises(httpx.HTTPStatusError):
        mc._get_json("u")
    assert len(calls) == 1


# ---------- get_security_info ----------

SEC = block(["secid", "isin", "group", "primary_boardid", "shortname", "name", "is_traded"],
            ["SBERP", "RU0009029557", "stock_shares", "TQBR", "Сбер-п", "Сбербанк прив", 1],
            ["SBER", "RU0009029540", "stock_shares", "TQBR", "Сбербанк", "Сбербанк", 1],
            ["SBER2", "XS1", "stock_bonds", "TQCB", "обл", "облигация Сбера", 0])


def test_get_security_info_exact_secid_not_first_row(monkeypatch):
    monkeypatch.setattr(mc, "_get_json", lambda url, params=None, **k: {"securities": SEC})
    info = mc.get_security_info("sber")
    assert info["secid"] == "SBER" and info["isin"] == "RU0009029540" and info["primary_boardid"] == "TQBR"




def test_get_security_info_exact_only_returns_none_without_match(monkeypatch):
    monkeypatch.setattr(mc, "_get_json", lambda url, params=None, **k: {"securities": SEC})
    assert mc.get_security_info("SBE", exact_only=True) is None
    assert mc.get_security_info("SBE")["secid"] == "SBERP"        # без exact_only — первая похожая
    assert mc.get_security_info("ru0009029557", exact_only=True)["secid"] == "SBERP"


def test_get_security_info_prefers_traded_and_empty(monkeypatch):
    s = block(["secid", "isin", "is_traded"], ["OLD", "X", 0], ["NEW", "X", 1])
    monkeypatch.setattr(mc, "_get_json", lambda url, params=None, **k: {"securities": s})
    assert mc.get_security_info("X")["secid"] == "NEW"
    monkeypatch.setattr(mc, "_get_json", lambda url, params=None, **k: {"securities": block(["secid"])})
    assert mc.get_security_info("X") is None


# ---------- get_market_data ----------

def _stock_response(**md):
    base = {"BOARDID": "TQBR", "LAST": 300.5, "MARKETPRICE": 300.0, "LASTTOPREVPRICE": 1.2}
    base.update(md)
    cols = list(base)
    return {
        "securities": block(["SECID", "BOARDID", "PREVPRICE", "FACEUNIT", "CURRENCYID", "FACEVALUE", "ACCRUEDINT"],
                            ["SBER", "TQBR", 297.0, None, "SUR", 1.0, None]),
        "marketdata": block(cols, list(base.values())),
    }


def test_get_market_data_stock_cached_secid(monkeypatch):
    urls = []
    monkeypatch.setattr(mc, "_get_json", lambda url, params=None, **k: urls.append(url) or _stock_response())
    md = mc.get_market_data("RU0009029540", cached_secid="SBER", sec_type="stock")
    assert urls == [f"{mc.BASE_URL}/engines/stock/markets/shares/securities/SBER.json"]
    assert md["secid"] == "SBER" and md["live_price"] == 300.5 and md["prev_price"] == 297.0
    assert md["price_change_pct"] == 1.2 and md["currency"] == "RUB" and md["boardid"] == "TQBR"
    assert md["engine"] == "stock" and md["market"] == "shares" and md["isin"] == "RU0009029540"


def test_get_market_data_price_fallback_chain_and_computed_change(monkeypatch):
    # LAST нет → MARKETPRICE; готового дневного изменения нет → считаем от PREVPRICE
    resp = _stock_response(LAST=None, MARKETPRICE=303.0, LASTTOPREVPRICE=None)
    monkeypatch.setattr(mc, "_get_json", lambda *a, **k: resp)
    md = mc.get_market_data("X", cached_secid="SBER", sec_type="stock")
    assert md["live_price"] == 303.0
    assert md["price_change_pct"] == pytest.approx((303.0 / 297.0 - 1) * 100)
    resp2 = _stock_response(LAST=None, MARKETPRICE=None, LASTTOPREVPRICE=None)
    monkeypatch.setattr(mc, "_get_json", lambda *a, **k: resp2)
    md2 = mc.get_market_data("X", cached_secid="SBER", sec_type="stock")
    assert md2["live_price"] == 297.0 and md2["price_change_pct"] == pytest.approx(0.0)


def test_get_market_data_picks_primary_board_for_stock(monkeypatch):
    resp = {
        "securities": block(["SECID", "BOARDID", "PREVPRICE"], ["SBER", "SMAL", 1.0], ["SBER", "TQBR", 297.0]),
        "marketdata": block(["BOARDID", "LAST"], ["SMAL", 1.5], ["TQBR", 300.0]),
    }
    monkeypatch.setattr(mc, "_get_json", lambda *a, **k: resp)
    md = mc.get_market_data("X", cached_secid="SBER", sec_type="stock")
    assert md["live_price"] == 300.0 and md["boardid"] == "TQBR" and md["prev_price"] == 297.0


def test_get_market_data_bond_fields(monkeypatch):
    resp = {
        "securities": block(["SECID", "BOARDID", "PREVPRICE", "FACEUNIT", "CURRENCYID", "FACEVALUE", "ACCRUEDINT"],
                            ["SU26238RMFS4", "TQOB", 70.5, "SUR", "SUR", 1000, 12.3]),
        "marketdata": block(["BOARDID", "LAST", "YIELD", "DURATION", "OFFERDATE", "LASTTOPREVPRICE"],
                            ["TQOB", 71.0, 14.2, 2500, "0000-00-00", 0.7]),
    }
    urls = []
    monkeypatch.setattr(mc, "_get_json", lambda url, params=None, **k: urls.append(url) or resp)
    md = mc.get_market_data("RU000A1", cached_secid="SU26238RMFS4", sec_type="bond")
    assert "/markets/bonds/securities/SU26238RMFS4.json" in urls[0]
    assert md["ytm"] == 14.2 and md["duration_days"] == 2500.0 and md["facevalue"] == 1000.0
    assert md["offer_date"] is None            # «0000-00-00» — оферты нет
    assert md["accruedint"] == 12.3 and md["faceunit"] == "RUB"


def test_get_market_data_bond_offer_date_parsed(monkeypatch):
    resp = {"securities": block(["SECID", "BOARDID", "OFFERDATE"], ["B", "TQCB", "2026-12-15"]),
            "marketdata": block(["BOARDID", "LAST"], ["TQCB", 98.0])}
    monkeypatch.setattr(mc, "_get_json", lambda *a, **k: resp)
    assert mc.get_market_data("B", cached_secid="B", sec_type="bond")["offer_date"] == date(2026, 12, 15)


def test_get_market_data_foreign_currency_face(monkeypatch):
    resp = {"securities": block(["SECID", "BOARDID", "FACEUNIT", "CURRENCYID"], ["E", "TQOD", "CNY", "CNY"]),
            "marketdata": block(["BOARDID", "LAST"], ["TQOD", 99.0])}
    monkeypatch.setattr(mc, "_get_json", lambda *a, **k: resp)
    md = mc.get_market_data("E", cached_secid="E", sec_type="eurobond")
    assert md["faceunit"] == "CNY" and md["currency"] == "CNY"


def test_get_market_data_no_security_rows_none(monkeypatch):
    monkeypatch.setattr(mc, "_get_json", lambda *a, **k: {"securities": block(["SECID"]), "marketdata": block(["LAST"])})
    assert mc.get_market_data("X", cached_secid="X", sec_type="stock") is None


def test_get_market_data_unknown_query_none(monkeypatch):
    monkeypatch.setattr(mc, "get_security_info", lambda q, exact_only=False: None)
    assert mc.get_market_data("ZZZ") is None


def test_get_market_data_uses_info_group_when_type_unknown(monkeypatch):
    monkeypatch.setattr(mc, "get_security_info", lambda q, exact_only=False: {
        "secid": "FXGD", "group": "stock_etf", "primary_boardid": "TQTF"})
    urls = []
    resp = {"securities": block(["SECID", "BOARDID"], ["FXGD", "TQTF"]), "marketdata": block(["BOARDID", "LAST"], ["TQTF", 5.0])}
    monkeypatch.setattr(mc, "_get_json", lambda url, params=None, **k: urls.append(url) or resp)
    md = mc.get_market_data("FXGD")
    assert "/markets/shares/securities/FXGD.json" in urls[0] and md["live_price"] == 5.0


# ---------- get_lot_info ----------
# test_app.py при импорте заменяет moex_client.get_lot_info заглушкой, поэтому настоящую функцию берём из чистой копии модуля
import importlib.util as _ilu
from pathlib import Path as _Path

_spec = _ilu.spec_from_file_location("moex_client_orig", _Path(mc.__file__))
orig = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(orig)

def test_get_lot_info_picks_main_board_and_caches(monkeypatch):
    calls = []
    resp = {"securities": block(["SECID", "BOARDID", "LOTSIZE", "MINSTEP"], ["SBER", "SMAL", 1, 0.001], ["SBER", "TQBR", 10, 0.01])}
    monkeypatch.setattr(orig, "_get_json", lambda *a, **k: calls.append(1) or resp)
    assert orig.get_lot_info("SBER") == {"lot": 10.0, "step": 0.01}
    orig.get_lot_info("SBER")
    assert len(calls) == 1


def test_get_lot_info_failure_not_cached_and_empty_secid(monkeypatch):
    def boom(*a, **k):
        raise orig.MoexError("x")

    monkeypatch.setattr(orig, "_get_json", boom)
    assert orig.get_lot_info("SBER") == {"lot": None, "step": None}
    assert "SBER" not in orig._LOT_CACHE
    assert orig.get_lot_info("") == {"lot": None, "step": None}


def test_get_lot_info_bonds_market_url(monkeypatch):
    urls = []
    monkeypatch.setattr(orig, "_get_json", lambda url, **k: urls.append(url) or {"securities": block(["BOARDID", "LOTSIZE", "MINSTEP"], ["TQCB", 1, 0.01])})
    assert orig.get_lot_info("RU000A", "bond") == {"lot": 1.0, "step": 0.01}
    assert "/markets/bonds/" in urls[0]


# ---------- get_currency_rate ----------

def test_currency_rate_rub_unknown_last_and_prevprice(monkeypatch):
    assert mc.get_currency_rate("RUB") == 1.0
    assert mc.get_currency_rate("sur") == 1.0
    assert mc.get_currency_rate("CHF") is None
    monkeypatch.setattr(mc, "_get_json", lambda *a, **k: {"marketdata": block(["LAST"], [None], [11.7])})
    assert mc.get_currency_rate("CNY") == 11.7
    monkeypatch.setattr(mc, "_get_json", lambda *a, **k: {"marketdata": block(["LAST"], [None]), "securities": block(["PREVPRICE"], [11.5])})
    assert mc.get_currency_rate("CNY") == 11.5

    def boom(*a, **k):
        raise mc.MoexError("x")

    monkeypatch.setattr(mc, "_get_json", boom)
    assert mc.get_currency_rate("USD") is None


# ---------- _per_bond_rub / _estimate_coupon_per_bond ----------

def test_per_bond_rub_prefers_value_rub_then_value_converted():
    assert mc._per_bond_rub({"value_rub": 31.2, "value": 99}, 80.0, "USD") == 31.2
    assert mc._per_bond_rub({"value": 2.0}, 80.0, "USD") == 160.0
    assert mc._per_bond_rub({"value": 2.0}, 1.0, "RUB") == 2.0
    assert mc._per_bond_rub({}, 1.0, "RUB") is None


def test_estimate_coupon_uses_period_days_and_rate():
    row = {"startdate": "2026-01-01", "coupondate": "2026-07-01", "facevalue": 1000, "valueprc": 10.0}
    # 1000 × 10% × 181/365
    assert mc._estimate_coupon_per_bond({}, row, 1.0, "RUB") == pytest.approx(1000 * 0.1 * 181 / 365)
    # без дат — 30 дней; ставка по умолчанию 21%
    assert mc._estimate_coupon_per_bond({}, {}, None, "RUB") == pytest.approx(1000 * 0.21 * 30 / 365)
    assert mc._estimate_coupon_per_bond({"coupon_rate": 12.0, "nominal": 500}, {}, 80.0, "USD") == pytest.approx(500 * 0.12 * 30 / 365 * 80)


# ---------- calculate_cashflows ----------

def _bond_item(**kw):
    item = {"sec_type": "bond", "isin": "RU000A1", "secid": "SU1", "name": "Облигация", "quantity": 10}
    item.update(kw)
    return item


@pytest.fixture
def bondization(monkeypatch):
    holder = {"coupons": block([]), "amortizations": block([])}

    def fake(url, params=None, **k):
        if "bondization" in url:
            return {"coupons": holder["coupons"], "amortizations": holder["amortizations"]}
        raise AssertionError(url)

    monkeypatch.setattr(mc, "_get_json", fake)
    return holder


def test_cashflows_coupon_and_amort_for_requested_months(bondization):
    bondization["coupons"] = block(["coupondate", "value_rub", "value", "valueprc", "startdate", "facevalue"],
                                   ["2026-11-20", 35.5, 35.5, 14.0, "2026-08-20", 1000],
                                   ["2026-12-20", 36.0, 36.0, 14.0, "2026-11-20", 1000])
    bondization["amortizations"] = block(["amortdate", "value_rub", "valueprc", "facevalue"],
                                         ["2026-11-20", 100.0, 10.0, 1000])
    out = mc.calculate_cashflows([_bond_item()], {"2026-11"})
    assert out["total_coupons_rub"] == 355.0 and out["total_amort_rub"] == 1000.0
    assert [(f["pay_date"], f["coupon_rub"], f["amort_rub"]) for f in out["flows"]] == [
        ("2026-11-20", 355.0, 0.0), ("2026-11-20", 0.0, 1000.0)]
    assert out["failed_isins"] == [] and all(f["estimated"] is False for f in out["flows"])
    both = mc.calculate_cashflows([_bond_item()], {"2026-11", "2026-12"})
    assert both["total_coupons_rub"] == 715.0


def test_cashflows_estimated_coupon_when_amount_unannounced(bondization):
    bondization["coupons"] = block(["coupondate", "value_rub", "value", "valueprc", "startdate", "facevalue"],
                                   ["2026-11-20", None, None, 12.0, "2026-10-20", 1000])
    out = mc.calculate_cashflows([_bond_item()], {"2026-11"})
    (f,) = out["flows"]
    assert f["estimated"] is True
    assert f["coupon_rub"] == pytest.approx(round(1000 * 0.12 * 31 / 365 * 10, 2))


def test_cashflows_amort_fallback_from_percent(bondization):
    bondization["amortizations"] = block(["amortdate", "value_rub", "value", "valueprc", "facevalue"],
                                         ["2026-11-25", None, None, 25.0, 800])
    out = mc.calculate_cashflows([_bond_item(quantity=3)], {"2026-11"})
    assert out["total_amort_rub"] == 600.0 and out["flows"][0]["estimated"] is True


def test_cashflows_skips_non_bonds_zero_qty_and_no_isin(bondization):
    items = [{"sec_type": "stock", "isin": "S", "quantity": 5}, _bond_item(quantity=0), _bond_item(isin=None)]
    assert mc.calculate_cashflows(items, {"2026-11"})["flows"] == []


def test_cashflows_bondization_failure_marks_failed_isin(monkeypatch):
    def boom(*a, **k):
        raise mc.MoexError("нет")

    monkeypatch.setattr(mc, "_get_json", boom)
    out = mc.calculate_cashflows([_bond_item()], {"2026-11"})
    assert out["failed_isins"] == ["RU000A1"] and out["flows"] == []


def test_cashflows_foreign_currency_converted_with_rate(monkeypatch, bondization):
    bondization["coupons"] = block(["coupondate", "value", "value_rub"], ["2026-11-20", 2.0, None])
    monkeypatch.setattr(mc, "get_currency_rate", lambda c: 12.0)
    out = mc.calculate_cashflows([_bond_item(faceunit="CNY", quantity=5)], {"2026-11"})
    assert out["total_coupons_rub"] == 120.0 and out["flows"][0]["currency"] == "CNY" and out["flows"][0]["rate"] == 12.0


def test_cashflows_missing_rate_is_failed_not_a_constant(monkeypatch, bondization):
    bondization["coupons"] = block(["coupondate", "value", "value_rub"], ["2026-11-20", 1.0, None])
    monkeypatch.setattr(mc, "get_currency_rate", lambda c: None)
    mc._FX_CACHE.pop("USD", None)
    mc._FX_FAIL.pop("USD", None)
    try:
        out = mc.calculate_cashflows([_bond_item(faceunit="USD", quantity=1)], {"2026-11"})
        assert out["failed_isins"] == ["RU000A1"] and out["flows"] == [] and out["total_coupons_rub"] == 0.0
    finally:
        mc._FX_CACHE.pop("USD", None)
        mc._FX_FAIL.pop("USD", None)


def test_cashflows_unknown_currency_without_rate_is_failed(monkeypatch, bondization):
    monkeypatch.setattr(mc, "get_currency_rate", lambda c: None)
    out = mc.calculate_cashflows([_bond_item(faceunit="CHF")], {"2026-11"})
    assert out["failed_isins"] == ["RU000A1"] and out["flows"] == []


def test_cashflows_report_coupon_date_estimate_only_when_moex_silent(bondization):
    item = _bond_item(coupon_date="2026-11-18", coupon_rate=12.0, nominal=1000)
    out = mc.calculate_cashflows([item], {"2026-11"})
    (f,) = out["flows"]
    assert f["pay_date"] == "2026-11-18" and f["estimated"] is True
    assert f["coupon_rub"] == pytest.approx(round(1000 * 0.12 * 30 / 365 * 10, 2))
    # MOEX дала ту же дату — оценку из отчёта не добавляем (без дубля)
    bondization["coupons"] = block(["coupondate", "value_rub"], ["2026-11-18", 30.0])
    out2 = mc.calculate_cashflows([item], {"2026-11"})
    assert len(out2["flows"]) == 1 and out2["total_coupons_rub"] == 300.0


def test_cashflows_secid_looked_up_when_missing(monkeypatch):
    urls = []

    def fake(url, params=None, **k):
        urls.append(url)
        if url.endswith("securities.json"):
            return {"securities": block(["secid", "isin", "is_traded"], ["REALSECID", "RU000A1", 1])}
        return {"coupons": block(["coupondate", "value_rub"], ["2026-11-20", 10.0]), "amortizations": block([])}

    monkeypatch.setattr(mc, "_get_json", fake)
    out = mc.calculate_cashflows([_bond_item(secid=None)], {"2026-11"})
    assert any("/securities/REALSECID/bondization.json" in u for u in urls) and out["total_coupons_rub"] == 100.0


def test_cashflows_flows_sorted_by_date_then_name(bondization):
    bondization["coupons"] = block(["coupondate", "value_rub"], ["2026-12-05", 1.0], ["2026-11-05", 1.0])
    out = mc.calculate_cashflows([_bond_item()], {"2026-11", "2026-12"})
    assert [f["pay_date"] for f in out["flows"]] == ["2026-11-05", "2026-12-05"]


def test_current_month_wrapper(monkeypatch, bondization):
    monkeypatch.setattr(mc, "_current_month", lambda: "2026-11")
    bondization["coupons"] = block(["coupondate", "value_rub"], ["2026-11-20", 10.0], ["2026-12-20", 10.0])
    out = mc.calculate_current_month_cashflows([_bond_item()])
    assert out["month"] == "2026-11" and out["total_coupons_rub"] == 100.0
