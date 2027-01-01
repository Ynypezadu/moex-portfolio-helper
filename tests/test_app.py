"""Интеграционные тесты веб-панели через fastapi.testclient.TestClient.

Тестовая база создаётся в conftest.py отдельно для каждого прогона.
"""
from __future__ import annotations

import base64
import sys
from pathlib import Path

import pytest

if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, *sys.argv[1:]]))

# Убедимся, что используем локальный .env, если он есть
env_path = Path(__file__).with_name(".env")
if env_path.exists():
    from dotenv import load_dotenv
    load_dotenv(env_path)

import db

from fastapi.testclient import TestClient

# Добавляем корень проекта в путь
sys.path.insert(0, str(Path(__file__).resolve().parent))

from app import app, DASHBOARD_PASSWORD
import agent_brain as _ab
import app as _app_mod
import market_history
import moex_client as _mc
import trades as _tr


def _no_real_llm(*args):
    raise RuntimeError("в тестах настоящая нейросеть запрещена")


@pytest.fixture(autouse=True)
def _isolate_test_app_mocks(monkeypatch):
    """Тесты test_app.py не ходят во внешние источники и к реальным LLM; после теста функции возвращаются."""
    monkeypatch.setattr(market_history, "_fetch_dividends", lambda secid: [])
    monkeypatch.setattr(_mc, "get_lot_info", lambda *a, **k: {"lot": None, "step": None})
    monkeypatch.setattr(_app_mod, "get_key_rate", lambda *a, **k: None)
    monkeypatch.setattr(_tr, "get_index_value", lambda *a, **k: None)
    monkeypatch.setattr(_ab, "_client", _no_real_llm)


def basic_auth_header(username: str = "admin", password: str = "") -> dict[str, str]:
    token = base64.b64encode(f"{username}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}", "X-Requested-With": "XMLHttpRequest"}


client = TestClient(app, raise_server_exceptions=True)


def auth_headers() -> dict[str, str]:
    pw = DASHBOARD_PASSWORD
    if not pw or pw.lower() == "changeme":
        return {"X-Requested-With": "XMLHttpRequest"}
    return basic_auth_header(password=pw)


def test_get_index():
    r = client.get("/", headers=auth_headers())
    assert r.status_code == 200, f"GET / failed: {r.status_code} {r.text[:200]}"
    html = r.text
    assert "<title>MOEX Portfolio Helper</title>" in html
    assert '<p class="brand">MOEX Portfolio Helper</p>' in html
    assert "Состав портфеля" in html
    assert 'class="bybit-tile"' not in html
    print(f"[OK] GET / -> {r.status_code}, длина HTML {len(html)}")


def test_index_shows_zero_bybit_balance_separately_from_vtb(monkeypatch):
    import app as app_module

    monkeypatch.setattr(app_module.bybit_balance, "site_view", lambda: {
        "amount": "0", "breakdown": {"investment": "17.89", "bot": "49.68"},
        "checked_at": "2026-12-02T20:07:00+05:00", "checked_label": "02.12 20:07", "failed": False,
        "funding": [{"amount": "7.12", "currency": "USD"}],
    })
    page = client.get("/", headers=auth_headers())
    assert page.status_code == 200
    assert "Всего на счёте" in page.text
    assert 'class="mini-card bybit-mini"' in page.text
    assert "0.00" in page.text and "USDT" in page.text
    assert 'aria-label="Карта Bybit, доллары"><span aria-hidden="true">18</span>' in page.text and "боты 50 $" not in page.text
    assert "7.12 USD" in page.text
    assert 'aria-label="Bybit, USDT"' in page.text and 'data-hint="Кошелёк 7.12 USD' in page.text
    tile = page.text.split('class="mini-card bybit-mini"', 1)[1].split("</div>", 1)[0]
    assert "02.12 20:07" in tile


def test_index_shows_routerai_token_renewal_in_balance_row(monkeypatch):
    import app as app_module

    monkeypatch.setattr(app_module.llm_balances, "site_view", lambda: [{
        "label": "RouterAI", "amounts": [], "checked_at": None, "failed": True,
        "token_days": -1, "renew_token": True,
    }])
    page = client.get("/", headers=auth_headers())
    assert page.status_code == 200
    assert '<span class="api-balance-renew">Обновить токен</span>' in page.text


def test_index_shows_glm_api_balance_with_last_update_time(monkeypatch):
    from hashlib import sha256

    monkeypatch.setenv("LLM_BALANCES_ENABLED", "1")
    monkeypatch.setenv("GLM_BALANCE_API_KEY", "fake-glm-key")
    db.set_state("llm_balance:glm", {
        "token_hash": sha256(b"fake-glm-key").hexdigest(),
        "amounts": [{"amount": "5.00", "currency": "USD"}],
        "checked_at": "2026-12-02T07:10:00+05:00",
    })
    page = client.get("/", headers=auth_headers())
    assert page.status_code == 200
    html = page.text
    assert "GLM" in html and ">5.00&nbsp;USD</span>" in html
    assert '<time datetime="2026-12-02T07:10:00+05:00">02.12 07:10</time>' in html


def test_weak_password_rejected_when_forwarded_header_present(monkeypatch):
    import app as app_module

    monkeypatch.setattr(app_module, "DASHBOARD_PASSWORD", "changeme")
    assert client.get("/").status_code == 200
    assert client.get("/", headers={"X-Forwarded-For": "203.0.113.10"}).status_code == 401
    assert client.get("/", headers={"X-Real-IP": "203.0.113.10"}).status_code == 401



def test_portfolio_summary_formula():
    """Проверяет корректность суммы портфеля и годовой доходности."""
    from app import _portfolio_summary
    db.save_portfolio([
        {
            "isin": "BONDTEST01",
            "name": "Тест облигация",
            "sec_type": "bond",
            "quantity": 10,
            "currency": "RUB",
            "report_price": 90.0,
            "live_price": 90.0,
            "coupon_rate": 18.25,
            "nominal": 1000.0,
            "aci": 5.0,
            "value_rub": 9050.0,
            "updated_at": "2024-01-01T00:00:00+00:00",
        },
        {
            "isin": "STOCKTEST1",
            "name": "Тест акция",
            "sec_type": "stock",
            "quantity": 10,
            "currency": "RUB",
            "report_price": 100.0,
            "live_price": 100.0,
            "value_rub": 1000.0,
            "updated_at": "2024-01-01T00:00:00+00:00",
        },
    ])
    summary = _portfolio_summary(db.get_portfolio())
    # Облигация: 90% * 1000 * 10 + 5 * 10 = 9050, но value_rub = 9050 > qty*50, берем его
    # Акция: value_rub = 1000
    assert summary["total_value_rub"] == 10050.0, summary
    # Ставка купона без биржевой YTM и акция не дают доходности к погашению.
    assert summary["annual_yield_pct"] is None
    assert summary["yield_coverage"] == 0
    print(f"[OK] Сумма и доходность корректны: {summary['total_value_rub']} ₽, {summary['annual_yield_pct']}%")


def test_annual_yield_in_index():
    db.save_portfolio([{
        "isin": "BONDYIELD1",
        "name": "Тест облигация",
        "sec_type": "bond",
        "quantity": 10,
        "currency": "RUB",
        "report_price": 90.0,
        "live_price": 90.0,
        "coupon_rate": 18.25,
        "nominal": 1000.0,
        "aci": 5.0,
        "value_rub": 9050.0,
        "updated_at": "2024-01-01T00:00:00+00:00",
    }])
    r = client.get("/", headers=auth_headers())
    assert r.status_code == 200
    html = r.text
    assert "Средняя доходность облигаций к погашению" in html
    print("[OK] Годовая доходность отображается в HTML")


def test_clear_and_delete_ideas():
    # сначала очистим market_ideas (теперь это скрытие, а не удаление)
    r = client.post("/api/clear-ideas?source_type=market_idea", headers=auth_headers())
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["ok"] is True
    assert data.get("hidden") is not None
    print(f"[OK] POST /api/clear-ideas -> {r.status_code}, скрыто: {data['hidden']}")

    # добавим тестовую идею напрямую в БД
    idea_id = db.save_idea("TESTISIN", "🟢 КУПИТЬ", "тест", "10", "тестовая идея", source_type="market_idea")
    r = client.delete(f"/api/ideas/{idea_id}", headers=auth_headers())
    assert r.status_code == 200, r.text
    # строка осталась в БД, но скрыта
    with db.get_conn() as conn:
        row = conn.execute("SELECT is_hidden FROM sent_ideas WHERE id = ?", (idea_id,)).fetchone()
    assert row and row[0] == 1
    print(f"[OK] DELETE /api/ideas/{idea_id} -> скрыто, is_hidden={row[0]}")


def test_decision_buttons(monkeypatch):
    import trades
    monkeypatch.setattr(trades, "get_index_value", lambda index="IMOEX": 2800.0)
    monkeypatch.setattr(trades, "_live_price", lambda item: None)
    # Добавляем тестовую бумагу в портфель и идею на продажу
    db.save_portfolio([{
        "isin": "SELLTEST01",
        "name": "Тест продажа",
        "sec_type": "stock",
        "quantity": 10,
        "currency": "RUB",
        "report_price": 100.0,
        "live_price": 105.0,
        "value_rub": 1050.0,
        "updated_at": "2024-01-01T00:00:00+00:00",
    }])
    sell_idea = db.save_idea(
        "SELLTEST01", "🔴 Продать", "тест", "10", "тест продажи",
        source_type="portfolio_alert", entry_price=105.0, name="Тест продажа", isin="SELLTEST01", sec_type="stock",
    )

    # Принимаем идею на продажу — бумага должна удалиться из портфеля
    r = client.post(f"/api/ideas/{sell_idea}/decision", headers={**auth_headers(), "Content-Type": "application/json"}, json={"decision": "accepted"})
    assert r.status_code == 200, r.text
    portfolio = db.get_portfolio()
    assert not any(p["isin"] == "SELLTEST01" for p in portfolio)
    print(f"[OK] accepted 'Продать' -> бумага удалена из портфеля")

    # Добавляем идею на покупку
    buy_idea = db.save_idea(
        "BUYTEST001", "🟢 КУПИТЬ", "тест", "10", "тест покупки",
        source_type="market_idea", entry_price=200.0, name="Тест покупка", isin="BUYTEST001", sec_type="stock",
    )
    r = client.post(f"/api/ideas/{buy_idea}/decision", headers={**auth_headers(), "Content-Type": "application/json"}, json={"decision": "accepted"})
    assert r.status_code == 200, r.text
    portfolio = db.get_portfolio()
    # По рыночной идее "КУПИТЬ" принятое решение фиксируется, но фейковая позиция в portfolio НЕ добавляется
    assert not any(p["isin"] == "BUYTEST001" for p in portfolio)
    with db.get_conn() as conn:
        row = conn.execute("SELECT user_decision, is_hidden FROM sent_ideas WHERE id = ?", (buy_idea,)).fetchone()
    assert row and row[0] == "accepted" and row[1] == 1
    print(f"[OK] accepted 'КУПИТЬ' -> решение сохранено, фейковая позиция не добавлена")

    # Отказываемся — карточка скрывается, но строка остаётся
    reject_idea = db.save_idea(
        "REJECTTEST", "🟢 КУПИТЬ", "тест", "10", "тест отказа",
        source_type="market_idea", entry_price=300.0, name="Тест отказ", isin="REJECTTEST", sec_type="stock",
    )
    r = client.post(f"/api/ideas/{reject_idea}/decision", headers={**auth_headers(), "Content-Type": "application/json"}, json={"decision": "rejected"})
    assert r.status_code == 200, r.text
    with db.get_conn() as conn:
        row = conn.execute("SELECT is_hidden, user_decision FROM sent_ideas WHERE id = ?", (reject_idea,)).fetchone()
    assert row and row[0] == 1 and row[1] == "rejected"
    print(f"[OK] rejected -> карточка скрыта, решение={row[1]}")


def test_hidden_ideas_not_duplicated():
    # После скрытия идея всё ещё считается recent, чтобы не дублировалась
    reject_idea = db.save_idea(
        "REJECTTEST_DUP", "🟢 КУПИТЬ", "тест", "10", "тест отказа",
        source_type="market_idea", entry_price=300.0, name="Тест отказ", isin="REJECTTEST_DUP", sec_type="stock",
    )
    r = client.post(
        f"/api/ideas/{reject_idea}/decision",
        headers={**auth_headers(), "Content-Type": "application/json"},
        json={"decision": "rejected"},
    )
    assert r.status_code == 200, r.text
    recent = db.get_recent_tickers(days=30)
    assert "REJECTTEST_DUP" in recent
    # Новый алерт по тому же тикеру не сохранится
    health = {
        "advice": [{
            "ticker_or_isin": "REJECTTEST_DUP",
            "action": "🟢 КУПИТЬ",
            "horizon": "тест",
            "target": "10",
            "reason": "тест дедупликации",
            "source_type": "portfolio_alert",
            "entry_price": 300.0,
            "name": "Тест отказ",
        }]
    }
    from app import _save_health_alerts
    new_alerts = _save_health_alerts(health)
    assert len(new_alerts) == 0
    print("[OK] скрытая идея с тем же action блокирует повторный алерт")


def test_html_buttons_and_no_sec_id():
    new_id = db.save_idea(
        "VISIBLETEST", "🟢 КУПИТЬ", "тест", "10", "тест видимости",
        source_type="market_idea", entry_price=100.0, name="Видимая идея", isin="VISIBLETEST", sec_type="stock",
    )
    with db.get_conn() as conn:
        conn.execute("UPDATE sent_ideas SET is_hidden = 0 WHERE id = ?", (new_id,))
        conn.commit()
    r = client.get("/", headers=auth_headers())
    html = r.text
    assert "✅ Принял" in html
    assert "✕ Отказался" in html
    # Кнопки находятся внизу карточек (после описания)
    assert html.count("btn-decision") >= 2
    # Не должно быть дублирования кода (ISIN · ISIN)
    assert "VISIBLETEST · VISIBLETEST" not in html
    print("[OK] Кнопки внизу карточек, дублирования ISIN нет")


def test_refresh_market(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "refresh.db")
    db.save_portfolio([{"isin": "REFRESH", "name": "Проверка цены", "sec_type": "stock",
                        "quantity": 1, "currency": "RUB"}])
    monkeypatch.setattr(_app_mod, "enrich_portfolio", lambda rows: [dict(row, live_price=125) for row in rows])
    monkeypatch.setattr(_app_mod, "calculate_current_month_cashflows", lambda rows: {"flows": []})
    monkeypatch.setattr(_app_mod.shorts, "refresh", lambda: None)

    r = client.post("/api/refresh-market", headers=auth_headers())
    assert r.status_code == 200, r.text
    assert r.json()["updated_prices"] == 1
    assert db.get_portfolio()[0]["live_price"] == 125


def test_run_agent(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "run.db")
    monkeypatch.setattr(_app_mod, "analyze_portfolio_health", lambda: {"advice": []})
    monkeypatch.setattr(_app_mod, "generate_market_ideas", lambda: [])

    r = client.post("/api/run-agent", headers=auth_headers())
    assert r.status_code == 200, r.text
    assert r.json() == {
        "ok": True, "status": "ok", "alerts_count": 0, "ideas_count": 0,
        "steps": {"portfolio": {"status": "ok", "count": 0}, "market": {"status": "ok", "count": 0},
                  "telegram": {"status": "ok"}},
    }


def test_shadow_hypotheses(monkeypatch, tmp_path):
    import learning

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "shadow.db")
    monkeypatch.setattr(learning, "regime_snapshot", lambda: {})
    stock = {"isin": "SHADOWTEST", "secid": "SHADOW", "name": "Тест", "price": 100, "price_change_pct": -5}
    hypotheses = _ab._generate_shadow_hypotheses([], {"anomalies": [stock], "top_stocks": [stock]}, [], set())

    hypothesis, = hypotheses
    assert hypothesis["signal_type"] == "anomaly_down_buy"
    assert hypothesis["id"] > 0


# ---------------------------------------------------------------------------
# Контур обучения: журнал прогнозов, оценка против индекса, выводы по сигналам
# ---------------------------------------------------------------------------

def _no_network_history(monkeypatch):
    """Оценка берёт историю только из тестовой БД, без запросов к MOEX и ЦБ."""
    import learning
    import market_history

    monkeypatch.setattr(market_history, "ensure_bars", lambda *a, **k: None)
    monkeypatch.setattr(learning, "regime_snapshot", lambda: {"key_rate": 14.0, "imoex_trend": "тест"})


def test_journal_fields(monkeypatch):
    import learning
    _no_network_history(monkeypatch)

    dip = learning.journal_fields({"signal_type": "stock_dip_buy", "entry_price": 100.0, "sec_type": "stock"})
    assert dip["in_stats"] == 1 and dip["direction"] == 1 and dip["horizon_days"] == 20 and dip["benchmark"] == "IMOEX"

    # Без цены входа прогноз невозможно проверить — в статистику не идёт
    assert learning.journal_fields({"signal_type": "stock_dip_buy", "sec_type": "stock"})["in_stats"] == 0
    # Информационное предупреждение об оферте — не торговый прогноз
    assert learning.journal_fields({"signal_type": "bond_offer", "entry_price": 99.0})["in_stats"] == 0
    # Идея LLM: направление из текста, индекс — по типу бумаги, вероятность обрезается в [0, 1]
    llm = learning.journal_fields({
        "signal_type": "llm_market", "action": "🔴 ШОРТ / ПРОДАТЬ", "entry_price": 50.0,
        "sec_type": "bond", "horizon_days": 5, "probability": 1.7,
    })
    assert llm["direction"] == -1 and llm["benchmark"] == "RGBITR" and llm["horizon_days"] == 20  # облигации — не короче 20
    assert llm["probability"] == 1.0
    # Старые записи без типа сигнала не попадают в статистику
    assert learning.journal_fields({"action": "🟢 КУПИТЬ", "entry_price": 1.0})["in_stats"] == 0


def test_stats_commission_is_vtb_tariff_and_eval_method_bumped():
    """Пункт 9: издержки по умолчанию в статистике сигналов = 0,4% (литерал, не зависит от fees.py); метод оценки помечен."""
    import knowledge
    import learning
    assert learning.COMMISSION_PCT == pytest.approx(0.4)   # не 2 * fees.SIDE_FEE_PCT: тариф сменился, журнал — нет
    assert knowledge.EVAL_METHOD == 3
    sig = next(s for s in learning.SIGNALS.values() if s.key == "stock_dip_buy") if isinstance(learning.SIGNALS, dict) \
        else next(s for s in learning.SIGNALS if s.key == "stock_dip_buy")
    assert learning.trade_costs_pct(sig, 20, 1) == pytest.approx(0.4)


def test_div_gap_short_costs():
    import learning

    sig = learning.SIGNALS["div_gap_short"]
    # 7 календарных дней = 5 торговых: комиссия 0,4% + перенос 13% годовых
    assert abs(learning.trade_costs_pct(sig, 5, -1) - (0.4 + 13.0 * 7 / 365)) < 1e-9
    assert abs(0.4 + 13.0 * 7 / 365 - 0.649) < 0.001
    # другой шорт-сигнал: комиссия по умолчанию 0,4% (с 18.11 тариф ВТБ 0,2%×2) + 20% годовых
    other = learning.SIGNALS["anomaly_up_short"]
    assert abs(learning.trade_costs_pct(other, 5, -1) - (0.4 + 20.0 * 7 / 365)) < 1e-9


def test_excess_return_and_costs():
    import learning

    short = learning.SIGNALS["anomaly_up_short"]
    costs = learning.trade_costs_pct(short, short.horizon_days, short.direction)
    # Комиссия 0,4% + перенос шорта 20% годовых за ~2,8 календарных дня
    assert abs(costs - (0.4 + 20.0 * 2 * 7 / 5 / 365)) < 1e-9
    # Шорт: акция −5%, индекс −1% → идея обыграла индекс на 4% минус издержки
    assert abs(learning.excess_return_pct(-1, -0.05, -0.01, costs) - (4.0 - costs)) < 1e-9
    # Покупка, которая выросла вместе с рынком, — не заслуга агента
    assert learning.outcome_for(learning.excess_return_pct(1, 0.03, 0.03, 0.1)) == "neutral"
    assert learning.parse_horizon_days("1–2 недели") == 10
    assert learning.parse_horizon_days("до 3–6 месяцев") == 126
    assert learning.parse_horizon_days("немедленно") == 5


def test_bond_total_return_counts_coupon_and_amortization():
    from market_history import _chain_bond_tr

    bars = [
        {"trade_date": "2025-01-01", "close": 100.0, "facevalue": 1000.0, "accint": 40.0, "couponvalue": 45.0},
        # Купон 45 ₽ выплачен (НКД обнулился), цена не изменилась
        {"trade_date": "2025-01-02", "close": 100.0, "facevalue": 1000.0, "accint": 0.0, "couponvalue": 45.0},
        # Амортизация: номинал 1000 → 500, вернули 500 ₽
        {"trade_date": "2025-01-03", "close": 100.0, "facevalue": 500.0, "accint": 0.0, "couponvalue": 22.5},
    ]
    out = _chain_bond_tr(bars, None)
    assert out[0]["tr"] == 100.0
    assert abs(out[1]["tr"] - 100.0 * (1000 + 45) / 1040) < 1e-9
    assert abs(out[2]["tr"] - out[1]["tr"]) < 1e-9  # амортизация — возврат своих денег, не доход


def test_evaluate_idea_once_against_index(monkeypatch):
    import learning
    _no_network_history(monkeypatch)

    days = ["2025-03-03", "2025-03-04", "2025-03-05", "2025-03-06"]
    db.upsert_bars("EVALSEC", [{"trade_date": d, "close": c, "tr": c} for d, c in zip(days, [100, 101, 104, 108])])
    db.upsert_bars("MCFTR", [{"trade_date": d, "close": c, "tr": c} for d, c in zip(days, [1000, 1000, 1010, 1020])])

    idea = {
        "ticker_or_isin": "EVALSEC", "secid": "EVALSEC", "sec_type": "stock", "name": "Тест",
        "action": "🟢 КУПИТЬ", "entry_price": 100.0, "signal_type": "stock_dip_buy", "horizon_days": 2,
    }
    idea_id = learning.save_idea(idea, "shadow_hypothesis")
    with db.get_conn() as conn:
        # Создана 3 марта в 15:00 МСК → вход по закрытию 3 марта
        conn.execute("UPDATE sent_ideas SET created_at = ?, horizon_days = 2 WHERE id = ?",
                     ("2025-03-03T12:00:00+00:00", idea_id))
        conn.commit()

    row = next(r for r in db.get_journal_ideas_to_evaluate() if r["id"] == idea_id)
    # Срок ещё не вышел: закрыт только 4 марта
    assert learning.evaluate_idea(row, "2025-03-04", {}) is None

    result = learning.evaluate_idea(row, "2025-03-06", {})
    assert result["entry_date"] == "2025-03-03" and result["eval_date"] == "2025-03-05"
    # Бумага +4%, индекс +1% → +3% минус комиссия 0,1%
    assert abs(result["excess_pct"] - 2.6) < 1e-6
    assert db.save_journal_evaluation(idea_id, **result)
    assert not db.save_journal_evaluation(idea_id, **result)  # повторная оценка невозможна


def test_signal_verdicts():
    import learning

    def sample(n, mean, std=1.0):
        return {"n": n, "hits": n // 2, "mean_excess": mean, "std_excess": std}

    assert learning.verdict({"backtest_test": sample(10, 2.0)})["status"] == learning.STATUS_TESTING
    assert learning.verdict({"backtest_train": sample(80, 0.3), "backtest_test": sample(40, 0.5)})["status"] == learning.STATUS_WORKS
    # На обучающем периоде сигнал проигрывал — одного удачного периода мало
    assert learning.verdict({"backtest_train": sample(80, -0.3), "backtest_test": sample(40, 0.5)})["status"] == learning.STATUS_NO_EDGE
    assert learning.verdict({"backtest_test": sample(40, -0.5)})["status"] == learning.STATUS_FAILS
    assert learning.verdict({"backtest_test": sample(40, 0.05)})["status"] == learning.STATUS_NO_EDGE
    # Уверенно проигрывал до 2024 и чуть хуже индекса после — не работает
    assert learning.verdict({"backtest_train": sample(274, -1.2, 6.0), "backtest_test": sample(197, -0.16, 5.4)})["status"] == learning.STATUS_FAILS
    # Живые результаты объединяются с проверкой на истории
    pooled = learning.pool(sample(20, 1.0), sample(20, 0.0))
    assert pooled["n"] == 40 and abs(pooled["mean_excess"] - 0.5) < 1e-9


def test_backtest_events_do_not_overlap():
    import backtest

    bars = [{"trade_date": f"2025-01-{d:02d}", "close": 100.0 + d, "tr": 100.0 + d} for d in range(1, 31)]
    bench = [{"trade_date": b["trade_date"], "close": 100.0, "tr": 100.0} for b in bars]
    events = backtest._collect_events(bars, bench, "anomaly_down_buy", lambda i: True)
    dates = [e[0] for e in events]
    # Сигнал «горит» каждый день, но новый случай начинается только после выхода из прошлого.
    # Вход — на следующем закрытии после сигнала (день 2 при сигнале в день 1), выход — через 2 дня
    assert dates[0] == "2025-01-03"
    as_index = [int(d[-2:]) for d in dates]
    assert all(b - a >= 3 for a, b in zip(as_index, as_index[1:]))


def test_open_signal_is_not_reopened(monkeypatch):
    import learning
    _no_network_history(monkeypatch)

    learning.save_idea({
        "ticker_or_isin": "OPENSIG001", "isin": "OPENSIG001", "sec_type": "stock",
        "action": "🟢 КУПИТЬ", "entry_price": 10.0, "signal_type": "anomaly_down_buy",
    }, "shadow_hypothesis")
    assert ("OPENSIG001", "anomaly_down_buy") in db.get_open_signal_keys()


def test_telegram_sends_each_idea_once(monkeypatch):
    monkeypatch.setattr("learning.quiet_visible_cards", lambda: {})  # тест про отправку, тихий режим проверяется отдельно
    """Каждая новая карточка уходит в Telegram ровно один раз, даже при повторных прогонах."""
    import app as app_module

    db.hide_all_ideas()
    first = db.save_idea("TGONCE0001", "🟢 КУПИТЬ", "тест", "10", "тест ТГ", source_type="market_idea")
    second = db.save_idea("TGONCE0002", "⚠️ Внимание", "тест", "10", "тест ТГ", source_type="portfolio_alert")

    sent_ids: list[int] = []

    def fake_send(ideas):
        sent_ids.extend(i["id"] for i in ideas)
        return True, list(ideas)

    monkeypatch.setattr(app_module, "send_telegram_digest", fake_send)
    monkeypatch.setattr(app_module, "send_daily", fake_send)
    app_module._send_unsent_to_telegram(daily=True)
    app_module._send_unsent_to_telegram(daily=True)
    assert sorted(sent_ids) == sorted([first, second])


def test_partial_telegram_failure_marks_only_delivered(monkeypatch):
    monkeypatch.setattr("learning.quiet_visible_cards", lambda: {})  # тест про отправку, тихий режим проверяется отдельно
    """Если часть сообщений не ушла, доставленные не отправляются повторно, а недоставленные досылаются."""
    import app as app_module

    db.hide_all_ideas()
    ok_id = db.save_idea("TGPART0001", "🟢 КУПИТЬ", "тест", "10", "тест", source_type="market_idea")
    fail_id = db.save_idea("TGPART0002", "🟢 КУПИТЬ", "тест", "10", "тест", source_type="market_idea")

    def flaky_send(ideas):
        delivered = [i for i in ideas if i["id"] == ok_id]
        return False, delivered

    monkeypatch.setattr(app_module, "send_telegram_digest", flaky_send)
    monkeypatch.setattr(app_module, "send_daily", flaky_send)
    app_module._send_unsent_to_telegram(daily=True)
    remaining = {i["id"] for i in db.get_unsent_telegram_ideas()}
    assert remaining == {fail_id}


@pytest.mark.parametrize(("result", "delivery_ok", "send_called", "errors"), [
    (None, True, False, ["Не удалось проверить отметки биржи"]),
    ({"failed": ["BOND-A"], "urgent": []}, True, False, ["Не проверены отметки по бумагам: 1"]),
    ({"failed": ["BOND-A"], "urgent": ["BOND-B"]}, False, True,
     ["Не проверены отметки по бумагам: 1", "Telegram: не все срочные сообщения отправлены"]),
    ({"failed": [], "urgent": ["BOND-B"]}, True, True, []),
])
def test_exchange_flags_job_logs_failed_checks_and_delivery(monkeypatch, result, delivery_ok, send_called, errors):
    import app as app_module

    calls = []
    records = []

    def send():
        calls.append(True)
        return delivery_ok

    monkeypatch.setattr(app_module.exchange_flags, "run", lambda: result)
    monkeypatch.setattr(app_module, "_send_unsent_to_telegram", send)
    monkeypatch.setattr(db, "log_task", lambda task, ok, text="": records.append((task, ok, text)))
    app_module._logged("exchange_flags", app_module._exchange_flags_job)()

    assert len(calls) == int(send_called)
    [(task, ok, text)] = records
    assert task == "exchange_flags" and ok == (not errors)
    assert all(error in text for error in errors)


def test_duplicate_isin_in_report_is_merged():
    """Одна бумага дважды в отчёте ВТБ не должна ронять загрузку."""
    counts = db.save_portfolio([
        {"isin": "DUPISIN001", "name": "Дубль", "sec_type": "bond", "quantity": 3, "currency": "RUB", "value_rub": 300.0},
        {"isin": "DUPISIN001", "name": "Дубль", "sec_type": "bond", "quantity": 2, "currency": "RUB", "value_rub": 200.0},
    ])
    rows = [p for p in db.get_portfolio() if p["isin"] == "DUPISIN001"]
    assert len(rows) == 1 and rows[0]["quantity"] == 5 and rows[0]["value_rub"] == 500.0
    assert counts == {"bond": 1}


def test_broken_report_is_rejected():
    """Если колонки отчёта «съехали», портфель не перезаписывается мусором."""
    from vtb_parser import validate_items

    good = [{"isin": "A", "currency": "RUR", "value_rub": 600.0}, {"isin": "B", "currency": "RUR", "value_rub": 400.0}]
    assert validate_items(good, 1000.0) == []
    broken = [{"isin": "A", "name": "Реиннол", "currency": "5.0", "value_rub": 515272115867.75}]
    problems = validate_items(broken, 1171802.0)
    assert len(problems) == 3


def _report_rows(offset: int) -> list[tuple]:
    """Мини-отчёт ВТБ; offset сдвигает все колонки, как это делает брокер при смене формата."""
    def row(**cells):
        width = 12 + offset
        r = [None] * width
        for col, value in cells.items():
            r[{"b": 1, "q": 3, "p": 4, "c": 5, "pr": 6, "nom": 7, "aci": 8, "v": 9, "vp": 10}[col] + (offset if col != "b" else 0)] = value
        return tuple(r)

    return [
        row(b="ОЦЕНКА активов по Курсу (в том числе денежных средств)", q=1310.0),
        row(b="Отчёт об остатках ценных бумаг"),
        row(b="Наименование ценной бумаги, № гос. регистрации, ISIN", q="Исходящий остаток\n(шт)",
            p="Плановый исходящий остаток\n(шт)", c="Валюта цены", pr="Цена (% для облигаций)", nom="Номинал",
            aci="НКД в валюте номинала", v="Оценка исходящего остатка (с учетом НКД, руб)",
            vp="Оценка планового исходящего остатка (с учетом НКД, руб)"),
        row(b="АКЦИЯ"),
        row(b="Акция Один, 1-01, RU000A0JPNM1", q=10.0, p=10.0, c="RUR", pr=10.0, v=100.0, vp=100.0),
        row(b="Шорт, 1-02, RU0007288411", q=0.0, p=-5.0, c="RUR", pr=20.0, v=0.0, vp=-100.0),
        row(b="ОБЛИГАЦИЯ"),
        row(b="Облигация, 4B02, RU000A108X38", q=1.0, p=1.0, c="RUR", pr=100.0, nom=1000.0, aci=5.0, v=1005.0, vp=1005.0),
        row(b="ПАЙ"),
        row(b="LQDT ETF, 3915, RU000A1014L8", q=0.0, p=100.0, c="RUR", pr=2.1, v=0.0, vp=210.0),
        row(b="НОВЫЙ РАЗДЕЛ"),
        row(b="Непонятное, 1-01, RU000A0JNAB6", q=1.0, p=1.0, c="RUR", pr=5.0, v=5.0, vp=5.0),
        row(b="ИТОГО:"),
        row(b="Заключенные в отчетном периоде сделки с ценными бумагами"),
        row(b="Акция Один, 1-01, RU000A0JPNM1", q=999.0, c="RUR", v=999999.0),
    ]


def test_parser_finds_columns_by_name_when_they_shift():
    """Брокер сдвинул колонки — парсер находит их по названиям и не читает таблицу сделок."""
    from vtb_parser import _extract_total_value, _parse_securities, validate_items

    for offset in (0, 3):
        rows = _report_rows(offset)
        items, shorts = _parse_securities(rows)
        assert [i["isin"] for i in items] == ["RU000A0JPNM1", "RU000A108X38", "RU000A1014L8"]
        assert items[2]["sec_type"] == "stock" and items[2]["value_rub"] == 210.0  # пай фонда — поштучно
        assert items[1]["sec_type"] == "bond" and items[1]["value_rub"] == 1005.0 and items[1]["aci"] == 5.0
        assert [s["isin"] for s in shorts] == ["RU0007288411"]
        assert validate_items(items, _extract_total_value(rows)) == []


def test_my_trades_open_alert_close(monkeypatch):
    """Принял идею «шорт» → сделка открыта; ушла против на 5% → одна подсказка; «Закрыл» → результат."""
    import trades

    prices = {"now": 100.0}
    monkeypatch.setattr(trades, "_live_price", lambda item: prices["now"])
    monkeypatch.setattr(trades, "get_index_value", lambda bench: 1000.0)
    sent: list[str] = []
    # Считаем только подсказки по этой сделке (другие тесты тоже могли открыть сделки)
    monkeypatch.setattr(trades, "send_telegram_text", lambda text, **_: (sent.append(text) if "Тест шорт" in text else None) or True)

    idea_id = db.save_idea(
        "TRADE00001", "🔴 ШОРТ / ПРОДАТЬ", "1 месяц", "90 ₽ (−10%)", "тест сделки",
        source_type="market_idea", entry_price=100.0, name="Тест шорт", isin="TRADE00001", sec_type="stock",
    )
    r = client.post(f"/api/ideas/{idea_id}/decision", headers={**auth_headers(), "Content-Type": "application/json"},
                    json={"decision": "accepted"})
    trade_id = r.json()["trade_id"]
    trade = db.get_trade(trade_id)
    assert trade["direction"] == -1 and trade["entry_price"] == 100.0 and trade["target_pct"] == 10.0

    # Повторное «Принял» по той же идее не создаёт вторую сделку
    assert trades.open_from_idea(idea_id) == trade_id and sum(t["idea_id"] == idea_id for t in db.get_trades()) == 1

    # Цена выросла на 6% — для шорта это −6%: одна подсказка, при повторном обновлении не дублируется
    prices["now"] = 106.0
    trades.refresh_open_trades()
    trades.refresh_open_trades()
    assert len(sent) == 1 and "против" in sent[0]

    # Цена упала на 12% — ориентир −10% достигнут (сразу в Telegram)
    prices["now"] = 88.0
    trades.refresh_open_trades()
    assert len(sent) == 2 and "ориентир" in sent[1]

    # Пока сделка открыта, блок «Мои сделки» показан на странице
    html_open = client.get("/", headers=auth_headers()).text
    assert 'id="trades"' in html_open and "Тест шорт" in html_open

    r = client.post(f"/api/trades/{trade_id}/close", headers=auth_headers())
    assert r.status_code == 200 and abs(r.json()["result_pct"] - 11.8) < 0.1
    assert db.get_trade(trade_id)["status"] == "closed"
    html = client.get("/", headers=auth_headers()).text
    assert "Тест шорт" not in html


def test_telegram_digest_is_one_message_and_splits_when_long():
    from tg_notifier import build_digest

    idea = {"action": "🟢 КУПИТЬ", "name": "Тест", "ticker_or_isin": "RU000A0JPNM1", "horizon": "1 месяц",
            "target": "+5%", "reason": "причина " * 20}
    assert len(build_digest([idea] * 3)) == 1
    chunks = build_digest([idea] * 40)
    assert len(chunks) > 1 and all(len(text) <= 4096 for text, _ in chunks)
    assert sum(len(batch) for _, batch in chunks) == 40


def test_only_confident_llm_ideas_are_shown():
    import learning

    assert learning.is_confident({"probability": 0.7})
    assert not learning.is_confident({"probability": 0.53})
    assert not learning.is_confident({})


def test_quiet_mode_cleans_visible_cards(monkeypatch):
    """Слабые карточки уходят в тихую проверку, старые слабые скрываются, защитные остаются."""
    import learning
    _no_network_history(monkeypatch)

    db.hide_all_ideas()
    weak = learning.save_idea({"ticker_or_isin": "QUIET00001", "isin": "QUIET00001", "sec_type": "stock",
                               "action": "🔴 ШОРТ / ПРОДАТЬ", "entry_price": 10.0, "signal_type": "llm_market",
                               "probability": 0.53}, "market_idea")
    strong = learning.save_idea({"ticker_or_isin": "QUIET00002", "isin": "QUIET00002", "sec_type": "stock",
                                 "action": "🟢 КУПИТЬ", "entry_price": 10.0, "signal_type": "llm_market",
                                 "probability": 0.7}, "market_idea")
    legacy_noise = db.save_idea("QUIET00003", "⚠️ Внимание", "1–3 дня", None, "Резкое дневное падение -2.30%.",
                                source_type="portfolio_alert")
    legacy_risk = db.save_idea("QUIET00004", "⚠️ Сократить позицию", "1–2 недели", None,
                               "Цена 77.50% ниже 80% номинала — повышенный кредитный риск.", source_type="portfolio_alert")

    # Аудит 2026-11-11: пока нейросеть не доказала пользу вживую, даже уверенная идея рынка не показывается
    assert not learning.should_show(db.get_idea(strong))
    monkeypatch.setattr(learning, "market_ideas_proven", lambda: True)
    assert learning.should_show(db.get_idea(strong))
    assert not learning.should_show(db.get_idea(weak))
    monkeypatch.setattr(learning, "market_ideas_proven", lambda: False)

    learning.quiet_visible_cards()
    visible = {c["id"] for c in db.get_visible_cards()}
    assert visible == {legacy_risk}
    assert db.get_idea(weak)["source_type"] == "shadow_hypothesis"  # итог всё равно посчитается
    assert db.get_idea(strong)["source_type"] == "shadow_hypothesis"
    assert db.get_idea(legacy_noise)["is_hidden"] == 1


def test_one_alert_card_per_bond():
    from app import _load_ideas

    db.hide_all_ideas()
    db.save_idea("ONECARD001", "сократить", "1–2 недели", None, "первая", source_type="portfolio_alert", isin="ONECARD001")
    db.save_idea("ONECARD001", "Присмотреться к продаже на пике", "1 месяц", None, "вторая",
                 source_type="portfolio_alert", isin="ONECARD001")
    alerts = [a for a in _load_ideas()["alerts"] if a["isin"] == "ONECARD001"]
    assert len(alerts) == 1


def test_same_open_forecast_is_not_counted_twice(monkeypatch):
    """Пока прогноз по бумаге не проверен, повтор той же идеи не попадает в статистику."""
    import learning
    _no_network_history(monkeypatch)

    idea = {"ticker_or_isin": "TWICE00001", "isin": "TWICE00001", "sec_type": "stock",
            "action": "🔴 ШОРТ / ПРОДАТЬ", "entry_price": 10.0, "signal_type": "llm_market", "probability": 0.5}
    assert learning.save_idea(dict(idea), "shadow_hypothesis")
    assert learning.save_idea(dict(idea), "shadow_hypothesis") is None
    shown_id = learning.save_idea({**idea, "probability": 0.8}, "market_idea")
    assert shown_id and db.get_idea(shown_id)["in_stats"] == 0


def test_sold_button_on_reduce_alert_removes_bond():
    """На тревоге «Сократить позицию» кнопка «Продал» убирает бумагу из портфеля."""
    db.hide_all_ideas()
    db.save_portfolio([{"isin": "REDUCE0001", "name": "Тест сократить", "sec_type": "bond", "quantity": 5,
                        "currency": "RUR", "value_rub": 4000.0}])
    alert = db.save_idea("REDUCE0001", "⚠️ Сократить позицию", "1–2 недели", None,
                         "Цена ниже 80% номинала — повышенный кредитный риск.",
                         source_type="portfolio_alert", isin="REDUCE0001", name="Тест сократить", sec_type="bond")
    html = client.get("/", headers=auth_headers()).text
    assert "✅ Продал" in html
    r = client.post(f"/api/ideas/{alert}/decision", headers={**auth_headers(), "Content-Type": "application/json"},
                    json={"decision": "accepted", "quantity": 5})
    assert r.status_code == 200
    assert not any(p["isin"] == "REDUCE0001" for p in db.get_portfolio())


def test_llm_horizon_in_words_is_parsed(monkeypatch):
    import learning
    _no_network_history(monkeypatch)

    base = {"signal_type": "llm_market", "action": "🟢 КУПИТЬ", "entry_price": 10.0, "sec_type": "stock"}
    assert learning.journal_fields({**base, "horizon_days": "5 дней"})["horizon_days"] == 5
    assert learning.journal_fields({**base, "horizon_days": "5"})["horizon_days"] == 5
    assert learning.journal_fields({**base, "horizon_days": 20})["horizon_days"] == 20
    assert learning.journal_fields({**base, "horizon": "1 месяц"})["horizon_days"] == 20


def test_news_selection_is_balanced_relevant_and_fresh():
    from datetime import datetime, timedelta
    import news_radar as nr

    now = datetime.now().astimezone()
    def news(source, title, hours_ago):
        return {"source": source, "title": title, "description": "", "published": (now - timedelta(hours=hours_ago)).isoformat()}

    assert nr.is_finance_news(news("Интерфакс", "Сбербанк допускает сохранение ставки ЦБ", 1))
    assert not nr.is_finance_news(news("Интерфакс", "Иволгинского потрошителя обвиняют в убийстве", 1))
    assert not nr._is_fresh(news("Интерфакс", "старое", 60), now)
    assert nr._is_fresh(news("ЦБ РФ", "решение по ставке", 60), now)  # у ЦБ срок длиннее

    flood = [news("Интерфакс", f"новость {k}", k / 10) for k in range(20)]
    picked = nr.balanced_pick(flood + [news("ЦБ РФ", "Рост кредита замедлился", 19)], 5)
    assert "ЦБ РФ" in {p["source"] for p in picked}  # частая лента не вытесняет ЦБ
    assert len(nr._dedupe([news("A", "Одна и та же новость", 1), news("B", "Одна  и та же новость", 2)])) == 1


def test_issuer_news_matching():
    from agent_brain import _match_news

    pool = [
        {"title": "«Техно Лизинг» разместит новый выпуск облигаций", "description": ""},
        {"title": "Минфин разместил ОФЗ на 50 млрд рублей", "description": ""},
        {"title": "Норникель отчитался о росте выручки", "description": ""},
        {"title": "Новая система оплаты в метро", "description": ""},
        {"title": "РЖД повысит тарифы", "description": ""},
    ]
    titles = lambda name: [n["title"].split()[0] for n in _match_news({"name": name}, pool)]
    assert titles("ТЕХЛиз 1P6") == ["«Техно"]
    assert titles("ОФЗ 26238") == []                 # ОФЗ — не эмитент-компания
    assert titles("ГМКНорНик а.о.") == ["Норникель"]
    assert titles("Систем2P06") == []                # «система» — слишком общее слово
    assert titles("РЖД 1Р-26R") == ["РЖД"]
    assert titles("Капитал1Р1") == [] and titles("О'КЕЙ Б1Р2") == []   # общие слова и предлог «о»

    import news_radar as nr
    assert not nr._is_geopolitical({"title": "Свежая газета о кометах", "description": ""})
    assert nr._is_geopolitical({"title": "ОПЕК+ сократит добычу нефти", "description": ""})


def test_offer_advisor(monkeypatch):
    """Советник по оферте: ждём купон → совет по объявленному купону; одна актуальная карточка на бумагу."""
    from datetime import date, timedelta
    import offers
    _no_network_history(monkeypatch)

    offer_day = (date.today() + timedelta(days=20)).isoformat()
    bond = {"isin": "OFFER00001", "name": "Тест оферта", "sec_type": "bond", "offer_date": offer_day,
            "live_price": 99.9, "currency": "RUR"}
    far = {"isin": "OFFER00002", "name": "Далеко", "sec_type": "bond", "offer_date": "2099-01-01"}
    assert [b["isin"] for b in offers.upcoming([bond, far])] == ["OFFER00001"]

    info = {"kind": "put", "window_start": None, "window_end": None, "new_rate": None}
    assert offers.advise(bond, info, 16.0)["action"] == offers.STAGE_WAIT
    assert offers.advise(bond, {**info, "new_rate": 19.0}, 16.0)["action"] == offers.STAGE_KEEP
    assert offers.advise(bond, {**info, "new_rate": 16.2}, 16.0)["action"] == offers.STAGE_SELL
    assert offers.advise(bond, {**info, "new_rate": 17.0}, 16.0)["action"] == offers.STAGE_SELL
    assert "выставить заявку на продажу на бирже" in offers.advise(bond, {**info, "new_rate": 16.2}, 16.0)["reason"]

    state = {"rate": None}
    monkeypatch.setattr(offers, "offer_info", lambda isin, day: {**info, "new_rate": state["rate"]})
    monkeypatch.setattr(offers, "_ofz_curve", lambda: [(365.0, 16.0)])
    monkeypatch.setattr(offers, "_ofz_yield", lambda *_: 16.0)
    assert offers.run_offer_advisor([bond]) == 1
    assert offers.run_offer_advisor([bond]) == 0          # тот же этап — новую карточку не создаём
    state["rate"] = 19.0                                   # эмитент объявил купон
    assert offers.run_offer_advisor([bond]) == 1
    visible = [c for c in db.get_visible_cards() if c["isin"] == "OFFER00001"]
    assert [c["action"] for c in visible] == [offers.STAGE_KEEP]


def test_fund_rate_rejects_old_regime_and_preserves_cbr_observation_time(monkeypatch, tmp_path):
    from datetime import datetime, timedelta, timezone
    import bond_picker
    import moex_client

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "fund-rate.db")
    db.init_db()
    monkeypatch.setattr(moex_client, "get_key_rate", lambda: None)
    idea_id = db.save_idea("FUND", "Купить", "Неделя", "100", "Тест", regime='{"key_rate": 6.0}')
    now = datetime.now(timezone.utc)
    with db.get_conn() as conn:
        conn.execute("UPDATE sent_ideas SET created_at = ? WHERE id = ?", ((now - timedelta(days=8)).isoformat(), idea_id))
        conn.commit()
    assert bond_picker.fund_rate() is None

    with db.get_conn() as conn:
        conn.execute("UPDATE sent_ideas SET created_at = ? WHERE id = ?", (now.isoformat(), idea_id))
        conn.commit()
    assert bond_picker.fund_rate() == 5.5

    cached = {"rate": 17.0, "at": (now - timedelta(days=8)).isoformat()}
    db.set_state("key_rate_cbr", cached)
    attempts = []
    monkeypatch.setattr(_app_mod, "get_key_rate", lambda: attempts.append(True))
    assert _app_mod._site_key_rate(None) == 17.0
    assert _app_mod._site_key_rate(None) == 17.0
    assert attempts == [True]
    assert db.get_state("key_rate_cbr") == cached
    assert bond_picker.fund_rate() is None


def test_issuer_scout(monkeypatch):
    """Разведка: один запрос на эмитента, рискованные первыми, старые события отсеиваются,
    серьёзное — карточка «Важное об эмитенте», не чаще раза в день."""
    from datetime import date, timedelta
    import scout
    _no_network_history(monkeypatch)

    today = date.today()
    portfolio = [
        {"isin": "SCOUT00001", "name": "Полипл2Б11", "sec_type": "bond", "value_rub": 4000, "live_price": 85.0, "ytm": 30.0},
        {"isin": "SCOUT00002", "name": "Полипл П2Б5", "sec_type": "bond", "value_rub": 4500, "live_price": 88.0},
        {"isin": "SCOUT00003", "name": "РЖД 1Р-26R", "sec_type": "bond", "value_rub": 9000, "live_price": 99.0, "ytm": 16.0},
        {"isin": "SCOUT00004", "name": "ОФЗ 26238", "sec_type": "bond", "value_rub": 60000},
    ]
    groups = scout.issuers(portfolio)
    assert set(groups) == {"ПОЛИПЛАСТ", "РЖД"} and len(groups["ПОЛИПЛАСТ"]["bonds"]) == 2
    queue = scout.due_queue(portfolio, {}, today)
    assert [q["key"] for q in queue] == ["ПОЛИПЛАСТ", "РЖД"]           # рискованный первым, ОФЗ нет
    assert scout.due_queue(portfolio, {"РЖД": today.isoformat()}, today)[-1]["key"] == "ПОЛИПЛАСТ"

    old = (today - timedelta(days=40)).isoformat()
    fresh = (today - timedelta(days=2)).isoformat()
    assert [e["date"] for e in scout.fresh_events([{"date": old}, {"date": fresh}, "мусор"], today)] == [fresh]

    calls = []
    def fake_ask(issuer, day):
        calls.append(issuer)
        if issuer == "Полипласт":
            return {"severity": "warning", "summary": "НКР понизило рейтинг.",
                    "events": [{"date": fresh, "type": "rating", "text": "Понижение до BBB+", "url": "https://example.org"}]}
        return {"severity": "warning", "summary": "Старое.", "events": [{"date": old, "text": "давно"}]}
    monkeypatch.setattr(scout, "ask", fake_ask)
    monkeypatch.setattr(scout, "verify_event", lambda event, issuer, day: "ok")
    monkeypatch.setattr(scout, "_llm_available", lambda *args: True)

    # force: без него «раз в день» зависит от отчётов, которые оставили другие тесты в общей базе (плавало)
    assert scout.run_scout(portfolio, force=True) == 1     # тревога без свежих фактов карточкой не становится
    card = next(c for c in db.get_visible_cards() if c["isin"] == "SCOUT00002")
    assert card["action"] == scout.ACTION_WARNING and "BBB+" in card["reason"]
    # Тревога записана как проверяемый прогноз: через 20 торговых дней сравним бумагу с индексом ОФЗ
    assert card["in_stats"] == 1 and card["direction"] == -1 and card["benchmark"] == "RGBITR"
    # С 2026-11-09 одна попытка и для рискованных; второй раз за день в интернет не ходим
    assert scout.run_scout(portfolio, force=True) == 0 and calls == ["Полипласт", "Ржд"]
    assert any("Полипласт" in line for line in scout.prompt_lines())


def test_scout_rejects_stale_news_and_explains_simply(monkeypatch):
    """Реальный случай «Легенда»: статья 2024 года пришла как свежая — тревоги быть не должно."""
    from datetime import date, timedelta
    import scout

    real_verify = scout.verify_event
    today = date.today()
    fresh = (today - timedelta(days=1)).isoformat()
    result = {"severity": "warning", "events": [
        {"date": fresh, "type": "rating", "text": "Эксперт РА отозвало рейтинг", "url": "https://example.org/old"},
        {"date": fresh, "type": "issuance", "text": "Размещён новый выпуск", "url": "https://example.org/new"},
    ]}
    monkeypatch.setattr(scout, "verify_event", lambda event, issuer, day: "stale")
    severity, events = scout.confirm_serious(result, "Легенда", today)
    assert severity == "info" and [e["type"] for e in events] == ["issuance"]

    # Источник не открылся — тревогу не теряем, но честно помечаем
    monkeypatch.setattr(scout, "verify_event", lambda event, issuer, day: "unknown")
    severity, events = scout.confirm_serious(result, "Легенда", today)
    assert severity == "warning"
    entry = {"bonds": [{"isin": "LEGEND0001", "name": "ЛЕГЕНДА2P4", "value_rub": 5000, "live_price": 100.0}]}
    card = scout._card(entry, severity, "За период с 2026-10-23 по 2026-10-30 найдено", events)
    assert "За период" not in card["reason"] and "источник проверить не удалось" in card["reason"]
    assert "Что это значит" in card["reason"] and "Что делать" in card["reason"]

    # Дата статьи определяется по странице
    monkeypatch.setattr(scout, "_page_text", lambda url: "Легенда 28 апреля 2024 Эксперт РА отозвало рейтинг")
    monkeypatch.setattr(scout, "_call_llm_json", lambda *a, **k: {"published": "2024-04-28"})
    assert real_verify(result["events"][0], "Легенда", today) == "stale"
    monkeypatch.setattr(scout, "_call_llm_json", lambda *a, **k: {"published": None})
    assert real_verify(result["events"][0], "Легенда", today) == "unknown"   # неясно — тревогу не теряем

    # Дата рядом с фактом — подтверждено без нейросети (страница бумаги с лентой новостей)
    event = {"date": "2026-10-26", "text": "НКР понизило кредитный рейтинг эмитента Полипласт", "url": "https://example.org"}
    page = "Шапка сайта " + "x " * 500 + "Новости 26.10.2026 НКР понизило эмитенту кредитный рейтинг"
    monkeypatch.setattr(scout, "_page_text", lambda url: page)
    assert real_verify(event, "Полипласт", date(2026, 10, 30)) == "ok"
    # Та же дата, но в боковой колонке, далеко от слов события — само по себе не подтверждает
    assert not scout.date_next_to_fact("Эксперт РА отозвало рейтинг " + "x " * 500 + "Иволга Капитал 26.10.2026", event)


def test_short_needs_one_point_more_confidence():
    import learning
    # 2026-11-09: идеи рынка — порог 0.60, советы по портфелю — 0.65; шорт — на 1 п.п. выше
    m = {"signal_type": "llm_market"}
    assert learning.is_confident({**m, "action": "КУПИТЬ", "probability": 0.60})
    assert not learning.is_confident({**m, "action": "КУПИТЬ", "probability": 0.59})
    assert not learning.is_confident({**m, "action": "ШОРТ", "probability": 0.60})
    assert learning.is_confident({**m, "action": "ШОРТ", "probability": 0.61})
    assert not learning.is_confident({"action": "ПРОДАТЬ", "probability": 0.62})   # портфель: нужно 0.65
    assert learning.is_confident({"action": "ПРОДАТЬ", "probability": 0.65})


def test_trade_amount_counted_from_quantity(monkeypatch):
    import trades
    assert trades.unit_cost("bond", 98.0, 1000.0) == 980.0
    assert trades.unit_cost("stock", 300.0, None) == 300.0
    trade_id = db.open_trade({"idea_id": 999001, "isin": "RU000A0QTY01", "sec_type": "bond", "name": "Штуки",
                              "direction": 1, "entry_price": 98.0})
    monkeypatch.setattr(trades, "_bond_face", lambda item: (1000.0, "SUR"))
    result = trades.set_size(trade_id, 5)
    assert result["quantity"] == 5 and result["amount_rub"] == 4900.0
    assert trades.set_size(trade_id, None)["amount_rub"] is None
    # Номинал в юанях: рублёвую сумму не выдумываем, количество сохраняем
    monkeypatch.setattr(trades, "_bond_face", lambda item: (1000.0, "CNY"))
    result = trades.set_size(trade_id, 5)
    assert result["quantity"] == 5 and result["amount_rub"] is None and result["result_rub"] is None


def test_short_stop_alert_is_delivered(monkeypatch):
    import shorts
    calls = []
    monkeypatch.setattr(shorts, "send_telegram_text", lambda text: calls.append(text) or True)
    monkeypatch.setattr(shorts, "_remind_entry_price", lambda p: None)
    monkeypatch.setattr(shorts.db, "get_shorts", lambda: [{"isin": "RU1", "secid": "S1"}])
    monkeypatch.setattr(shorts.db, "update_short_mark", lambda *a, **k: None)
    monkeypatch.setattr(shorts, "get_market_data", lambda *a, **k: {"live_price": 150.0, "secid": "S1"})
    monkeypatch.setattr(shorts, "view", lambda p, **kw: {"result_pct": -12.0, "result_rub": -1200.0, "name": "Шорт"})
    assert shorts.refresh() == 1 and len(calls) == 1
    assert "убыток" in calls[0]


def test_short_missing_entry_reminder_waits_for_real_delivery(monkeypatch):
    import shorts
    position = {"isin": "SHORTNOENTRY", "name": "Шорт без цены", "entry_price": None}
    monkeypatch.setattr(shorts, "send_telegram_text", lambda *a, **k: False)
    shorts._remind_entry_price([position])
    assert db.get_state(shorts.REMINDED_KEY) is None
    monkeypatch.setattr(shorts, "send_telegram_text", lambda *a, **k: True)
    shorts._remind_entry_price([position])
    assert db.get_state(shorts.REMINDED_KEY) == ["SHORTNOENTRY"]


def test_short_view_counts_profit_when_price_falls():
    import shorts
    v = shorts.view({"quantity": -100.0, "entry_price": 110.0, "live_price": 100.0, "report_price": 105.0})
    assert v["value_rub"] == 10000.0
    assert v["result_rub"] == 1000.0
    assert round(v["result_pct"], 2) == 9.09
    no_entry = shorts.view({"quantity": -100.0, "report_price": 105.0})
    assert no_entry["result_rub"] is None and no_entry["value_rub"] == 10500.0


def test_saving_shorts_keeps_entry_and_removes_closed():
    db.save_shorts([{"isin": "RU0000000001", "name": "А", "quantity": -10, "report_price": 50.0, "entry_price": 55.0},
                    {"isin": "RU0000000002", "name": "Б", "quantity": -5, "report_price": 20.0}])
    db.save_shorts([{"isin": "RU0000000001", "name": "А", "quantity": -7, "report_price": 51.0, "entry_price": None}])
    rows = db.get_shorts()
    assert len(rows) == 1 and rows[0]["quantity"] == -7 and rows[0]["entry_price"] == 55.0
    db.save_shorts([])
    assert db.get_shorts() == []


def test_short_fees_not_doubled_by_same_report():
    db.save_short_fees({"2026-10-27": 2.06})
    db.save_short_fees({"2026-10-27": 2.06})
    assert sum(f["amount_rub"] for f in db.get_short_fees() if f["fee_date"] == "2026-10-27") == 2.06


def test_report_cash_fees_and_short_entry():
    import vtb_parser
    rows = [
        (None, "Отчет за период с 27.10.2026 по 27.10.2026"),
        (None, "Валюта", "Входящий остаток денежных средств", None, "Плановый\nисходящий остаток"),
        (None, "RUR", 0.0, None, 100.0),
        (None, "Сумма денежных средств\n(в рублях РФ по Курсу)", 0.0, None, 105.5),
        (None, __import__("datetime").datetime(2026, 10, 27), -2.06, "RUR", "Вознаграждение брокера", "Разница между суммами по специальным сделкам РЕПО1"),
        (None, "Наименование", "Дата", "Вид сделки", "Количество\n(шт.)", "Цена"),
        (None, "ГМКНорНик а.о., 1-01, RU0007288411", "2026-10-27", "Продажа", 60.0, 110.0),
        (None, "ГМКНорНик а.о., 1-01, RU0007288411", "2026-10-27", "Продажа", 40.0, 120.0),
        (None, "ЛУКОЙЛ, 1-01, RU0009024277", "2026-10-27", "Покупка", 1.0, 5000.0),
    ]
    assert vtb_parser._extract_cash(rows) == 105.5
    assert vtb_parser._extract_report_date(rows) == "2026-10-27"
    assert vtb_parser._extract_short_fees(rows) == {"2026-10-27": 2.06}
    assert vtb_parser._extract_sell_prices(rows) == {"RU0007288411": 114.0}


def test_health_lamp_shows_missed_runs_and_errors():
    from datetime import datetime, timezone
    import health
    # Понедельник 02.11.2026, 14:00 Екб (09:00 UTC): утренний запуск был в 12:30
    now = datetime(2026, 11, 2, 9, 0, tzinfo=timezone.utc)
    after_morning = "2026-11-02T07:40:00+00:00"
    friday_evening = "2026-10-30T13:00:00+00:00"
    thursday = "2026-10-29T13:00:00+00:00"
    assert health.status({"at": after_morning, "errors": []}, None, now)["level"] == "good"
    assert health.status({"at": friday_evening, "errors": []}, None, now)["level"] == "warn"
    assert health.status({"at": thursday, "errors": []}, None, now)["level"] == "bad"
    broken = health.status({"at": after_morning, "errors": ["Telegram"]}, None, now)
    assert broken["level"] == "warn" and "Telegram" in broken["text"]


def test_weekend_is_not_a_missed_run():
    from datetime import datetime, timezone
    import health
    sunday = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)
    assert health.status({"at": "2026-10-30T13:00:00+00:00", "errors": []}, None, sunday)["level"] == "good"


def test_risk_overview_groups_issuer_and_ignores_ofz():
    import risk
    portfolio = [
        {"name": "ОФЗ 26238", "sec_type": "bond", "value": 700.0, "live_price": 60.0, "ytm": 15.0, "duration_days": 365},
        {"name": "Полипласт 1", "sec_type": "bond", "value": 200.0, "live_price": 70.0, "ytm": 30.0},
        {"name": "Полипласт 2", "sec_type": "bond", "value": 100.0, "live_price": 95.0, "ytm": 18.0},
    ]
    result = risk.overview(portfolio, lambda i: i["value"])
    top, risky = result["rows"]
    assert top["value"] == "30.0%" and top["level"] == "bad"
    assert risky["value"] == "20%" and risky["level"] == "warn"  # ОФЗ дешевле 75% не считается рискованной
    assert result["level"] == "bad"
    assert risk.overview([], lambda i: 0) is None


def test_risk_overview_ignores_funds_as_issuers():
    import risk
    portfolio = [
        {"name": "Полипласт 1", "sec_type": "bond", "value": 100.0, "live_price": 95.0, "ytm": 18.0},
        {"name": "LQDT ETF", "secid": "LQDT", "sec_type": "stock", "value": 400.0},
        {"name": "GOLD ETF", "secid": "GOLD", "sec_type": "stock", "value": 200.0},
        {"name": "EQMX ETF", "secid": "EQMX", "sec_type": "stock", "value": 100.0},
    ]
    result = risk.overview(portfolio, lambda i: i["value"])
    top = result["rows"][0]
    assert top["title"] == "Крупнейший эмитент"
    assert top["value"] == "12.5%"          # 100 из 800 — только облигация
    assert "LQDT" not in top["note"] and "GOLD" not in top["note"]
    # Портфель из одних фондов — строки «крупнейший эмитент» нет
    only_funds = risk.overview(portfolio[1:], lambda i: i["value"])
    assert only_funds is not None and not only_funds["rows"]


def test_partial_sell_reduces_position():
    db.save_portfolio([{"isin": "RU000A0PART1", "name": "Частичная", "sec_type": "bond", "quantity": 10, "currency": "RUR", "value_rub": 10000.0}])
    idea_id = db.save_idea("RU000A0PART1", "ПРОДАТЬ", "1 мес", "—", "тест", source_type="portfolio_alert", isin="RU000A0PART1", name="Частичная")
    result = db.record_decision(idea_id, "accepted", sold_quantity=4)
    item = next(p for p in db.get_portfolio() if p["isin"] == "RU000A0PART1")
    assert item["quantity"] == 6 and item["value_rub"] == 6000.0
    assert result["portfolio_changed"]["operation"] == "reduced"


def test_page_shows_account_total_like_broker():
    db.save_portfolio([{"isin": "RU000A0TOTAL", "name": "Итоговая", "sec_type": "stock", "quantity": 1, "currency": "RUR", "value_rub": 1000.0}])
    db.set_state("account", {"cash_rub": 500.0, "report_date": "2026-10-27"})
    db.save_shorts([{"isin": "RU0000000001", "name": "Шортовая", "quantity": -1, "report_price": 200.0}])
    db.add_llm_usage(__import__("llm_usage")._today(), "test-model", 1.5)
    response = client.get("/", headers=basic_auth_header(password=DASHBOARD_PASSWORD))
    assert response.status_code == 200
    assert "Всего на счёте" in response.text
    assert "1\u00a0300" in response.text  # 1000 + 500 − 200
    assert "Шортовая" in response.text and "Нейросети:" in response.text
    assert 'id="top-issuer-line"' in response.text and "Крупнейший эмитент:" in response.text
    assert 'id="risk"' not in response.text
    db.save_shorts([])
    db.set_state("account", {})


def test_currency_bond_is_not_swapped_for_low_yield():
    from agent_brain import _drop_currency_swaps
    portfolio = [
        {"isin": "RU000A10CP52", "sec_type": "bond", "currency": "CNY", "faceunit": "CNY"},
        {"isin": "RU000A0RUB01", "sec_type": "bond", "currency": "RUR", "faceunit": "SUR"},
    ]
    advice = [
        {"ticker_or_isin": "RU000A10CP52", "action": "Продать и заменить"},
        {"ticker_or_isin": "RU000A0RUB01", "action": "Продать и заменить"},
        {"ticker_or_isin": "RU000A10CP52", "action": "Следить"},
    ]
    kept = _drop_currency_swaps(advice, portfolio)
    assert [(a["ticker_or_isin"], a["action"]) for a in kept] == [
        ("RU000A0RUB01", "Продать и заменить"), ("RU000A10CP52", "Следить")]


def test_cleanup_keeps_confident_llm_card():
    db.save_portfolio([{"isin": "RU000A0KEEP1", "name": "Держим", "sec_type": "bond", "quantity": 1, "currency": "RUR", "value_rub": 1000.0}])
    kept = db.save_idea("RU000A0KEEP1", "Продать", "1 мес", "—", "совет", source_type="portfolio_alert", isin="RU000A0KEEP1", signal_type="llm_portfolio")
    other = db.save_idea("RU000A0KEEP1", "Следить", "1 мес", "—", "старое", source_type="portfolio_alert", isin="RU000A0KEEP1")
    db.cleanup_invalid_alerts(db.get_portfolio(), set(), {"RU000A0KEEP1"})
    assert db.get_idea(kept)["is_hidden"] == 0
    assert db.get_idea(other)["is_hidden"] == 1


def test_ratings_parse_takes_lowest_agency():
    import ratings
    page = ('<div>Кредитный рейтинг <span>?</span></div><div>&#x410;&#x41A;&#x420;&#x410; A&#x2B;</div>'
            '<div>&#x42D;&#x43A;&#x441;&#x43F;&#x435;&#x440;&#x442; &#x420;&#x410; A-</div><div>НКР BBB+</div>')
    found = ratings.parse(page)
    assert found == {"АКРА": "A+", "Эксперт РА": "A-", "НКР": "BBB+"}
    assert ratings.lowest(found) == "BBB+"
    assert ratings.is_low("BBB+") and not ratings.is_low("A-")
    assert ratings.parse("<div>Кредитный рейтинг — нет</div>") == {}
    assert ratings.parse("<div>Кредитный рейтинг</div><div>АКРА AA−</div><div>АКРА BBB+ (отозван)</div>") == {"АКРА": "AA-"}
    assert ratings.parse("<div>Кредитный рейтинг</div><div>АКРА BBB+ — отозван</div>") == {}


def test_dividend_note_for_short(monkeypatch):
    from datetime import date
    import agent_brain
    idea = {"name": "Х", "ticker_or_isin": "X", "horizon_days": 10}
    today = date(2026, 11, 2)
    monkeypatch.setattr(agent_brain, "_call_llm_json", lambda *a, **k: {"status": "confirmed", "record_date": "2026-11-10", "dividend_rub": 5})
    note = agent_brain._dividend_note(idea, today)
    assert "назначена 10.11" in note and "5 ₽" in note
    monkeypatch.setattr(agent_brain, "_call_llm_json", lambda *a, **k: {"status": "confirmed", "record_date": "2027-05-10"})
    assert "не найдено" in agent_brain._dividend_note(idea, today)
    monkeypatch.setattr(agent_brain, "_call_llm_json", lambda *a, **k: None)
    assert "не удалось" in agent_brain._dividend_note(idea, today)


def test_watchdog_alerts_once_and_on_recovery(monkeypatch):
    import watchdog
    sent = []
    monkeypatch.setattr(watchdog, "send_telegram_text", lambda text, **kw: sent.append(text) or True)
    db.set_state("watchdog_alert", None)
    monkeypatch.setattr(watchdog, "problem", lambda: "сайт не отвечает")
    watchdog.main(); watchdog.main()
    assert len(sent) == 1
    monkeypatch.setattr(watchdog, "problem", lambda: None)
    watchdog.main(); watchdog.main()
    assert len(sent) == 2 and "снова работает" in sent[1]


def test_health_prompt_includes_rating_and_currency():
    import agent_brain
    db.save_rating("RU000A0PROMP", "BBB+", "АКРА BBB+")
    item = {"isin": "RU000A0PROMP", "name": "Промпт", "sec_type": "bond", "currency": "CNY", "faceunit": "CNY", "ytm": 6.0, "live_price": 90.0}
    prompt = agent_brain._build_health_prompt([item], [], [], {"gainers": [], "losers": []})
    assert "рейтинг=BBB+" in prompt and "currency=CNY" in prompt


def test_second_check_rejects_flawed_and_hides_on_silence(monkeypatch):
    import agent_brain
    good = {"ticker_or_isin": "A", "action": "КУПИТЬ", "reason": "хорошо"}
    bad = {"ticker_or_isin": "B", "action": "ПРОДАТЬ", "reason": "плохо"}
    silent = {"ticker_or_isin": "C", "action": "КУПИТЬ", "reason": "молчит"}
    calls = []
    def fake(system, user, model, temperature=0.2):
        calls.append(user)  # все советы — одним запросом; на C критик не ответил
        return [{"n": 1, "verdict": "ok"}, {"n": 2, "verdict": "flawed", "flaw": "сравнил разные валюты"}]
    monkeypatch.setattr(agent_brain, "_call_llm_json", fake)
    monkeypatch.setattr(agent_brain, "get_market_data", lambda *a, **k: {})
    passed, rejected = agent_brain._second_check([good, bad, silent], [])
    # Критик промолчал (C) — идея не показывается, а уходит в тихую проверку
    assert [i["ticker_or_isin"] for i in passed] == ["A"]
    assert [i["ticker_or_isin"] for i in rejected] == ["B", "C"]
    assert "разные валюты" in rejected[0]["reason"] and "Проверка не ответила" in rejected[1]["reason"]
    assert len(calls) == 1 and all(f'"ticker_or_isin": "{k}"' in calls[0] for k in "ABC")
    # Совсем молчит — никто не показывается
    monkeypatch.setattr(agent_brain, "_call_llm_json", lambda *a, **k: None)
    passed, rejected = agent_brain._second_check([dict(good)], [])
    assert passed == [] and len(rejected) == 1
    # Один совет и ответ объектом без номера — тоже понимаем
    monkeypatch.setattr(agent_brain, "_call_llm_json", lambda *a, **k: {"verdict": "ok"})
    assert len(agent_brain._second_check([dict(good)], [])[0]) == 1


def test_stronger_bar_for_working_signal():
    import learning
    def stats(mean, n=100, std=5.0):
        return {"n": n, "hits": n // 2, "mean_excess": mean, "std_excess": std}
    # t = 1.2 / 5 * 10 = 2.4: при одном сигнале прошло бы, при двадцати — ещё нет
    assert learning.verdict({"backtest_test": stats(1.2), "backtest_train": stats(1.0)})["status"] == learning.STATUS_NO_EDGE
    assert learning.verdict({"backtest_test": stats(1.6), "backtest_train": stats(1.0)})["status"] == learning.STATUS_WORKS


def test_index_membership_uses_composition_of_that_day():
    import backtest
    m = backtest.IndexMembership({"2020-01-15": {"POLY", "SBER"}, "2024-01-15": {"SBER", "OZON"}})
    assert m.universe() == ["OZON", "POLY", "SBER"]
    assert m.has("POLY", "2021-06-01") and not m.has("POLY", "2024-06-01")
    assert not m.has("OZON", "2021-06-01") and m.has("OZON", "2024-01-15")
    assert not m.has("SBER", "2019-01-01")


def test_backtest_keeps_stats_when_historical_membership_is_unavailable(monkeypatch):
    import backtest

    monkeypatch.setattr(backtest.mh, "last_closed_day", lambda: "2026-12-01")
    monkeypatch.setattr(backtest, "load_index_membership", lambda *args: backtest.IndexMembership({}))
    monkeypatch.setattr(backtest, "get_index_constituents", lambda *args: pytest.fail("Подменён состав"))
    monkeypatch.setattr(backtest, "backtest_bonds", lambda *args: pytest.fail("Неполный бэктест продолжился"))
    monkeypatch.setattr(backtest.db, "replace_signal_stats", lambda *args: pytest.fail("Статистика перезаписана"))
    assert backtest.run_backtest(lambda line: None) == {"signals": 0, "events": 0, "saved": False}


def test_liquidity_note_only_for_selling_thin_bond():
    import agent_brain
    db.save_rating("RU000A0THIN1", "A", "АКРА A", 20000.0)
    db.save_rating("RU000A0THICK", "A", "АКРА A", 900000.0)
    note = agent_brain._liquidity_note({"isin": "RU000A0THIN1", "action": "Продать"})
    assert "20 000" in note
    assert agent_brain._liquidity_note({"isin": "RU000A0THICK", "action": "Продать"}) is None
    assert agent_brain._liquidity_note({"isin": "RU000A0THIN1", "action": "Купить"}) is None


def test_weekend_forecast_enters_on_monday_close():
    import learning
    assert learning._entry_day("2026-10-31T10:00:00+00:00") == "2026-11-02"  # суббота
    assert learning._entry_day("2026-11-01T10:00:00+00:00") == "2026-11-02"  # воскресенье
    assert learning._entry_day("2026-10-30T10:00:00+00:00") == "2026-10-30"  # пятница днём


def test_llm_horizon_snaps_to_allowed_and_bonds_wait_longer():
    import learning
    assert learning.llm_horizon(7, "share") == 5
    assert learning.llm_horizon(15, "share") == 10
    assert learning.llm_horizon(40, "share") == 20
    assert learning.llm_horizon(130, "share") == 60
    assert learning.llm_horizon(5, "bond") == 20
    assert learning.llm_horizon(60, "bond") == 60


def test_weekend_bars_do_not_shorten_horizon(monkeypatch):
    import learning, market_history as mh
    days = ["2026-10-29", "2026-10-30", "2026-10-31", "2026-11-01", "2026-11-02",
            "2026-11-03", "2026-11-05", "2026-11-06"]
    for secid in ("WKND", "MCFTR"):
        db.upsert_bars(secid, [{"trade_date": d, "close": 100.0 + i, "tr": 100.0 + i} for i, d in enumerate(days)])
    monkeypatch.setattr(mh, "ensure_bars", lambda *a, **k: None)
    assert "2026-10-31" not in [b["trade_date"] for b in mh.get_series("WKND", "share", "2026-10-01")]
    idea = {"horizon_days": 5, "created_at": "2026-10-29T08:00:00+00:00", "secid": "WKND",
            "sec_type": "share", "direction": -1, "benchmark": "IMOEX", "signal_type": "llm_market"}
    res = learning.evaluate_idea(idea, "2026-11-06", {})
    assert res["entry_date"] == "2026-10-29" and res["eval_date"] == "2026-11-06"


def test_watchdog_survives_short_restart(monkeypatch):
    import httpx, watchdog
    state = {"calls": 0}
    def flaky(url, *a, **k):
        state["calls"] += 1
        if state["calls"] < 3:
            raise httpx.ConnectError("перезапуск")
        if url == watchdog.HEALTH_URL:
            return type("R", (), {"status_code": 200, "json": staticmethod(lambda: {"ok": True})})()
        return type("R", (), {"status_code": 401})()
    monkeypatch.setattr(watchdog.httpx, "get", flaky)
    monkeypatch.setattr(watchdog.time, "sleep", lambda s: None)
    monkeypatch.setattr(watchdog.health, "status", lambda *a, **kw: {"text": None})
    assert watchdog.problem() is None
    def down(*a, **k):
        raise httpx.ConnectError("лежит")
    monkeypatch.setattr(watchdog.httpx, "get", down)
    assert watchdog.problem() == "сайт не отвечает"


def test_llm_answer_records_exact_model(monkeypatch):
    import agent_brain, learning
    class Msg: content = '[{"ticker_or_isin": "A"}]'
    class Choice: message = Msg()
    class Resp:
        choices = [Choice()]
        usage = {"prompt_tokens": 0, "completion_tokens": 0}
        model = "deepseek/deepseek-v4.1-flash-1017"
    class Completions:
        def create(self, **kwargs): return Resp()
    class Client:
        class chat: completions = Completions()
    monkeypatch.setattr(agent_brain, "_client", lambda *args: Client())
    monkeypatch.setattr(agent_brain, "_llm_available", lambda *args: True)
    monkeypatch.setattr(learning, "regime_snapshot", lambda: {"key_rate": 16.0, "imoex_trend": None})
    answer = agent_brain._call_llm_json("с", "п", "deepseek-flash")
    assert answer[0]["llm_model"] == "deepseek/deepseek-v4.1-flash-1017"
    idea = {"ticker_or_isin": "RU000MODEL1", "isin": "RU000MODEL1", "action": "КУПИТЬ", "signal_type": "llm_market", "probability": 0.5,
            "horizon": "5 дней", "entry_price": 10.0, "sec_type": "stock", "reason": "т", "llm_model": answer[0]["llm_model"]}
    learning.save_idea(idea, "shadow_hypothesis")
    assert db.get_idea(idea["id"])["llm_model"] == "deepseek/deepseek-v4.1-flash-1017"


def _fake_llm_client(content: str, finish_reason: str = "stop"):
    class Msg: pass
    Msg.content = content
    class Choice:
        message = Msg()
    Choice.finish_reason = finish_reason
    class Resp:
        choices = [Choice()]
        usage = {"prompt_tokens": 0, "completion_tokens": 0}
        model = "served-x"
    class Completions:
        def create(self, **kwargs): return Resp()
    class Client:
        class chat: completions = Completions()
    return Client()


def _ask_like_a_task(system):
    import agent_brain
    return agent_brain._call_llm_json(system, "вход", "deepseek-flash", temperature=0.0)


def test_llm_samples_saved_with_task_and_status(monkeypatch):
    import agent_brain
    monkeypatch.setattr(agent_brain, "_llm_available", lambda *args: True)
    monkeypatch.setattr(agent_brain, "_client", lambda *args: _fake_llm_client('{"a": 1}'))
    assert _ask_like_a_task("сис-образец") == {"a": 1}
    monkeypatch.setattr(agent_brain, "_client", lambda *args: _fake_llm_client("не json"))
    assert _ask_like_a_task("сис-образец") is None
    rows = db.list_llm_samples("test_app._ask_like_a_task")
    assert [r["status"] for r in rows[-2:]] == ["ok", "broken"]
    last = rows[-1]
    assert last["system"] == "сис-образец" and last["user"] == "вход" and last["response"] == "не json"
    assert last["served_model"] == "served-x" and last["temperature"] == 0.0 and len(last["prompt_hash"]) == 10


def test_llm_samples_json_ex_truncated_and_cap(monkeypatch):
    import agent_brain
    monkeypatch.setattr(agent_brain, "_llm_available", lambda *args: True)
    monkeypatch.setattr(agent_brain, "_client", lambda *args: _fake_llm_client('{"x"', "length"))
    res = agent_brain._call_llm_json_ex("с", "п", "deepseek-v4-pro", max_tokens=10)
    assert res["status"] == "truncated"
    assert db.list_llm_samples("test_app.test_llm_samples_json_ex_truncated_and_cap")[-1]["status"] == "truncated"
    for i in range(db.LLM_SAMPLES_KEEP + 5):
        db.add_llm_sample("cap-task", "m", "s", "u" * (db.LLM_SAMPLE_MAX_CHARS + 1) if i == 0 else str(i), "r", "ok")
    rows = db.list_llm_samples("cap-task")
    assert len(rows) == db.LLM_SAMPLES_KEEP and rows[-1]["user"] == str(db.LLM_SAMPLES_KEEP + 4)


def test_llm_sample_failure_does_not_break_call(monkeypatch):
    import agent_brain
    monkeypatch.setattr(agent_brain, "_llm_available", lambda *args: True)
    monkeypatch.setattr(agent_brain, "_client", lambda *args: _fake_llm_client('[{"t": 1}]'))
    def boom(*a, **k): raise RuntimeError("база занята")
    monkeypatch.setattr(db, "add_llm_sample", boom)
    assert agent_brain._call_llm_json("с", "п", "deepseek-flash")[0]["t"] == 1


def test_llm_sample_truncates_long_text():
    db.add_llm_sample("long-task", "m", "s", "я" * (db.LLM_SAMPLE_MAX_CHARS + 10), None, "failed")
    row = db.list_llm_samples("long-task")[-1]
    assert row["truncated"] == 1 and len(row["user"]) == db.LLM_SAMPLE_MAX_CHARS and row["response"] is None


def test_news_form_row_cleans_values():
    import news_forms
    item = {"title": "<b>Прибыль</b> Норникеля  выросла", "description": "<p>Текст &amp; цифры</p>", "source": "Финам", "link": "u", "published": "2026-11-01T10:00:00+03:00"}
    form = {"kind": "странное", "event": "отчётность", "area": "что-то", "who": "Норникель", "direct": ["gmkn", "VK"],
            "indirect": [{"ticker": "RUAL", "why": "цепочка"}, {"ticker": "НЕТ", "why": "x"}, "мусор"], "effect": "отлично"}
    row = news_forms.build_row(item, form, {"GMKN", "RUAL"}, {"НОРНИКЕЛЬ": "Норникель БО"})
    assert row["title"] == "Прибыль Норникеля выросла" and row["body"] == "Текст & цифры"
    assert row["kind"] == "новость" and row["event"] == "отчётность" and row["area"] == "другое" and row["effect"] == "непонятно"
    assert row["direct"] == '["GMKN"]' and "НЕТ" not in row["indirect"] and "RUAL" in row["indirect"]
    assert row["bond_issuer"] == "Норникель БО"


def test_news_forms_collect_skips_seen_and_retries_failed_batch(monkeypatch):
    import news_forms
    news = [{"title": f"Новость анкеты {i}", "description": "т", "source": "Финам"} for i in range(news_forms.BATCH + 5)]
    monkeypatch.setattr(news_forms, "_llm_available", lambda: True)
    monkeypatch.setattr(news_forms, "fetch_russian_market_news", lambda limit: news)
    monkeypatch.setattr(news_forms, "known_tickers", set)
    calls = {"n": 0}
    def fake(system, user, model, temperature=0.0):
        calls["n"] += 1
        if calls["n"] == 2:
            return None  # вторая пачка не ответила
        count = user.count("[Финам]")
        return [{"n": i, "kind": "новость", "event": "прочее", "area": "другое"} for i in range(1, count + 1)]
    monkeypatch.setattr(news_forms, "_call_llm_json", fake)
    assert news_forms.collect() == news_forms.BATCH
    assert news_forms.collect() == 5   # уже сохранённые не размечаются заново, сбойные — да
    assert calls["n"] == 3
    assert news_forms.collect() == 0 and calls["n"] == 3


def test_idea_is_linked_to_its_news():
    import json, agent_brain, learning
    from news_radar import news_key
    shown = [{"title": "Первая <b>новость</b>"}, {"title": "Вторая новость"}]
    ideas = [{"news_refs": [2, "1", 2, 99, "мусор"]}, {"news_refs": []}, {}, "не идея"]
    agent_brain._link_news(ideas, shown)
    assert json.loads(ideas[0]["news_refs"]) == ["вторая новость", "первая новость"]
    assert ideas[1]["news_refs"] is None and ideas[2]["news_refs"] is None
    assert news_key("Первая <b>новость</b>") == "первая новость"
    idea = {"ticker_or_isin": "RU000LINK01", "isin": "RU000LINK01", "action": "КУПИТЬ", "signal_type": "llm_market", "probability": 0.5,
            "horizon": "5 дней", "entry_price": 10.0, "sec_type": "stock", "reason": "т", "news_refs": ideas[0]["news_refs"]}
    learning.save_idea(idea, "shadow_hypothesis")
    assert json.loads(db.get_idea(idea["id"])["news_refs"])[0] == "вторая новость"


def test_market_prompt_numbers_match_links():
    import agent_brain
    news = [{"source": "А", "title": f"Рынок {i}", "description": ""} for i in range(20)]
    geo = {"news": [{"source": "Б", "title": f"Гео {i}"} for i in range(12)]}
    shown = agent_brain._market_prompt_news(news, geo)
    prompt = agent_brain._build_market_prompt([], {}, news, [], geo)
    assert len(shown) == 25
    assert "15. [А] Рынок 14" in prompt and "16. [Б] Гео 0" in prompt and "25. [Б] Гео 9" in prompt


def test_watchdog_treats_server_error_as_problem(monkeypatch):
    import watchdog
    monkeypatch.setattr(watchdog.httpx, "get", lambda *a, **k: type("R", (), {"status_code": 500})())
    monkeypatch.setattr(watchdog.time, "sleep", lambda s: None)
    assert watchdog.problem() == "сайт не отвечает"


def test_llm_market_short_pays_borrow_and_morning_entry_is_same_day():
    import learning
    llm = learning.SIGNALS["llm_market"]
    assert learning.trade_costs_pct(llm, 5, -1) > learning.trade_costs_pct(llm, 5, 1) == learning.COMMISSION_PCT
    assert learning._entry_day("2026-11-02T05:30:00+00:00") == "2026-11-02"  # 08:30 МСК


def _freeze_db_today(monkeypatch, day: str, *modules) -> None:
    """«Сегодня» для db.valid_trade_date только внутри теста. Порог (<= завтра МСК) тот же, 2099-12-31 режется."""
    from datetime import datetime, timezone

    fixed = datetime.fromisoformat(day).replace(hour=12, tzinfo=timezone.utc)

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed.replace(tzinfo=None) if tz is None else fixed.astimezone(tz)

    for module in (db, *modules):
        monkeypatch.setattr(module, "datetime", _Clock)


def test_outlook_forecast_evaluated_after_trading_days(monkeypatch):
    import market_history as mh, outlook
    _freeze_db_today(monkeypatch, "2027-04-30")
    monkeypatch.setattr(mh, "ensure_bars", lambda *a, **k: None)
    monkeypatch.setattr(mh, "last_closed_day", lambda: "2027-04-30")
    monkeypatch.setattr(mh, "days_ago", lambda n: "2027-01-01")
    # Вход 8 марта — праздник: считаем от следующего торгового дня
    days = [f"2027-03-{d:02d}" for d in (5, 9, 10, 11, 12, 15, 16, 17, 18, 19, 22, 23, 24, 25, 26, 29, 30, 31)]
    days += [f"2027-04-{d:02d}" for d in (1, 2, 5, 6, 7)]
    db.upsert_bars("IMOEX", [{"trade_date": d, "close": 2400.0 + i, "tr": 2400.0 + i} for i, d in enumerate(days)])
    with db.get_conn() as c:
        fid = c.execute("INSERT INTO outlook_forecasts (run_id, target, direction, horizon_days, probability, start_date, created_at) "
                        "VALUES (1, 'imoex', 'up', 20, 0.6, '2027-03-08', '2027-03-08T08:00:00+00:00')").lastrowid
    outlook.evaluate_forecasts()
    f = next(x for x in db.get_outlook_forecasts() if x["id"] == fid)
    assert f["hit"] == 1 and f["start_value"] == 2401.0 and f["end_date"] == "2027-04-06"


def test_holiday_idea_enters_on_next_trading_day(monkeypatch):
    import learning, market_history as mh
    _freeze_db_today(monkeypatch, "2027-06-30")
    monkeypatch.setattr(mh, "ensure_bars", lambda *a, **k: None)
    days = ["2027-06-10", "2027-06-11", "2027-06-15", "2027-06-16", "2027-06-17", "2027-06-18", "2027-06-21", "2027-06-22"]
    for secid in ("HOLI", "MCFTR"):
        db.upsert_bars(secid, [{"trade_date": d, "close": 100.0 + i, "tr": 100.0 + i} for i, d in enumerate(days)])
    # 14 июня — понедельник, но праздник (перенос Дня России): торгов нет
    idea = {"horizon_days": 5, "created_at": "2027-06-14T08:00:00+00:00", "secid": "HOLI",
            "sec_type": "share", "direction": 1, "benchmark": "IMOEX", "signal_type": "llm_market"}
    res = learning.evaluate_idea(idea, "2027-06-30", {})
    assert res["entry_date"] == "2027-06-15" and res["eval_date"] == "2027-06-22"


def test_evening_idea_enters_on_next_trading_day():
    import learning
    assert learning._entry_day("2026-11-02T17:14:00+00:00") == "2026-11-03"  # понедельник 20:14 МСК: закрытие уже известно
    assert learning._entry_day("2026-10-30T17:14:00+00:00") == "2026-11-02"  # пятница вечером — понедельник
    assert learning._entry_day("2026-11-02T12:30:00+00:00") == "2026-11-02"  # 15:30 МСК — торги идут


def test_idea_waits_for_price_on_first_market_session(monkeypatch):
    import learning

    days = ["2026-06-15", "2026-06-16", "2026-06-17"]
    prices = [{"trade_date": day, "close": 100.0 + i, "tr": 100.0 + i} for i, day in enumerate(days)]
    series = {"TESTBOND": prices[1:], "RGBITR": prices}
    monkeypatch.setattr(market_history, "get_series", lambda secid, *_: series[secid])
    idea = {"horizon_days": 1, "created_at": "2026-06-15T08:00:00+00:00", "secid": "TESTBOND",
            "sec_type": "bond", "direction": 1, "benchmark": "RGBITR"}

    assert learning.evaluate_idea(idea, days[-1], {}) is None

    series["TESTBOND"] = prices
    result = learning.evaluate_idea(idea, days[-1], {})
    assert result["entry_date"] == days[0]
    assert result["eval_date"] == days[1]


def test_calibration_counts_only_ideas_gated_by_threshold(monkeypatch):
    import learning
    rows = [
        {"signal_type": "llm_market", "probability": 0.6, "excess_pct": 1.0, "source_type": "shadow_hypothesis"},
        {"signal_type": "llm_portfolio", "probability": 0.7, "excess_pct": -1.0, "source_type": "shadow_hypothesis"},
        {"signal_type": "llm_outlook", "probability": 0.9, "excess_pct": -5.0, "source_type": "shadow_hypothesis"},
        {"signal_type": "llm_portfolio_pro", "probability": 0.9, "excess_pct": -5.0, "source_type": "shadow_hypothesis"},
    ]
    monkeypatch.setattr(learning.db, "get_live_results", lambda: rows)
    assert learning.llm_calibration()["n"] == 2
    assert learning.llm_calibration(("llm_outlook",))["n"] == 1


def test_prompt_does_not_tell_model_its_own_ideas_fail(monkeypatch):
    import learning
    fail = {"n": 40, "hits": 10, "mean_excess": -1.5, "std_excess": 1.0}
    monkeypatch.setattr(learning, "knowledge_rows", lambda: [
        {"signal_type": "llm_market", "title": "Идея LLM по рынку", "train": None, "test": None, "live": fail,
         "oos": fail, "status": learning.STATUS_FAILS},
        {"signal_type": "stock_dip_buy", "title": "Отскок", "train": None, "test": fail, "live": None,
         "oos": fail, "status": learning.STATUS_FAILS},
    ])
    monkeypatch.setattr(learning.db, "get_live_results", lambda: [
        {"signal_type": "llm_market", "probability": 0.6, "excess_pct": -1.5, "source_type": "shadow_hypothesis"},
    ])
    text = "\n".join(learning.knowledge_for_prompt("llm_market"))
    assert "Идея LLM по рынку" not in text and "Отскок" in text
    assert "Твои прошлые идеи этого типа: оценено 1, в среднем -1.50%" in text


def test_market_idea_by_ticker_not_repeated_while_isin_is_open(monkeypatch):
    import agent_brain, learning
    monkeypatch.setenv("LLM_MARKET_IDEAS_ENABLED", "1")
    monkeypatch.setattr(agent_brain, "_llm_available", lambda *args: True)
    monkeypatch.setattr(agent_brain.db, "get_recent_tickers", lambda days=30: [])
    monkeypatch.setattr(agent_brain.db, "get_portfolio", lambda: [])
    monkeypatch.setattr(agent_brain.db, "get_open_signal_keys", lambda: {("RU0007252813", "llm_market")})
    monkeypatch.setattr(agent_brain, "fetch_market_movers", lambda: {})
    monkeypatch.setattr(agent_brain, "fetch_russian_market_news", lambda limit=35: [])
    monkeypatch.setattr(agent_brain, "analyze_geopolitical_context", lambda: {})
    monkeypatch.setattr(agent_brain, "_build_market_prompt", lambda *a: "")
    monkeypatch.setattr(agent_brain, "_call_llm_json", lambda *a, **k: [
        {"ticker_or_isin": "ALRS", "action": "🟢 КУПИТЬ", "probability": 0.5, "horizon_days": 5}])
    monkeypatch.setattr(agent_brain, "_validate_ideas",
                        lambda ideas, p, m: [{**i, "isin": "RU0007252813", "entry_price": 50.0} for i in ideas])
    monkeypatch.setattr(agent_brain, "_rule_based_market_ideas", lambda movers: [])
    monkeypatch.setattr(agent_brain, "_generate_shadow_hypotheses", lambda **k: [])
    saved = []
    monkeypatch.setattr(agent_brain, "_save_all", lambda ideas, source: saved.extend(ideas) or ideas)
    agent_brain.generate_market_ideas()
    assert saved == []


def test_weak_password_lets_in_only_this_computer(monkeypatch):
    import app as app_module
    monkeypatch.setattr(app_module, "DASHBOARD_PASSWORD", "")
    assert client.get("/").status_code == 200
    outsider = TestClient(app, client=("203.0.113.5", 50000))
    assert outsider.get("/").status_code == 401
    assert outsider.get("/", headers=basic_auth_header(password="")).status_code == 401


def test_cross_site_post_is_rejected():
    r = client.post("/api/run-agent", headers={**auth_headers(), "Origin": "https://evil.example"})
    assert r.status_code == 403
    r = client.post("/api/run-agent", headers={**auth_headers(), "Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 403
    r = client.post("/api/clear-ideas", headers={**auth_headers(), "Origin": "http://testserver"})
    assert r.status_code == 200


def test_mutating_request_without_xml_http_request_header_is_rejected():
    r = client.post("/api/run-agent")
    assert r.status_code == 403


def test_get_request_without_xml_http_request_header_is_allowed(monkeypatch):
    import app as app_module
    monkeypatch.setattr(app_module, "DASHBOARD_PASSWORD", "")  # слабый пароль: GET без заголовка и без auth работает
    r = client.get("/")
    assert r.status_code == 200


def test_scout_skips_local_addresses(monkeypatch):
    import scout
    fake = {"evil.example": "127.0.0.1", "meta.example": "169.254.169.254", "news.example": "93.184.215.14"}
    monkeypatch.setattr(scout.socket, "getaddrinfo", lambda host, port: [(0, 0, 0, "", (fake[host], port))])
    assert not scout._is_public_url("http://evil.example/")
    assert not scout._is_public_url("http://meta.example/latest")
    assert not scout._is_public_url("ftp://news.example/")
    assert scout._is_public_url("https://news.example/a")


def test_currency_bond_with_rub_in_report_is_not_counted_one_to_one(monkeypatch):
    import app as app_module
    import moex_client
    monkeypatch.setattr(moex_client, "get_currency_rate", lambda cur: None)   # курса нет — по отчёту (с курсом см. test_currency_picker)
    moex_client._FX_CACHE.clear()
    moex_client._FX_FAIL.clear()
    item = {"sec_type": "bond", "quantity": 10, "currency": "RUB", "faceunit": "USD",
            "nominal": 1000, "live_price": 95.0, "value_rub": 820_000.0}
    assert app_module._position_value(item) == 820_000.0


def test_currency_swap_filter_matches_secid():
    import agent_brain
    portfolio = [{"sec_type": "bond", "isin": "RU000A10CNY1", "secid": "RU000A10CNY1X", "faceunit": "CNY"}]
    advice = [{"ticker_or_isin": "ru000a10cny1x", "action": "ПРОДАТЬ"}]
    assert agent_brain._drop_currency_swaps(advice, portfolio) == []


def test_upload_rejects_report_that_unpacks_huge(tmp_path):
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("xl/worksheets/sheet1.xml", b"0" * (81 * 1024 * 1024))
    assert len(buf.getvalue()) < 1024 * 1024
    r = client.post("/api/upload-report", headers=auth_headers(),
                    files={"file": ("report.xlsx", buf.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")})
    assert r.status_code == 400 and "распакованном" in r.json()["detail"]
    r = client.post("/api/upload-report", headers=auth_headers(), files={"file": ("report.xlsx", b"not a zip", "application/octet-stream")})
    assert r.status_code == 400


def test_dividend_counts_for_stock_and_against_short(monkeypatch):
    import learning
    _no_network_history(monkeypatch)
    # Реестр в понедельник 13.07.2026 → последний день с дивидендом пятница 10.07, гэп 13.07
    days = ["2026-07-08", "2026-07-09", "2026-07-10", "2026-07-13", "2026-07-14"]
    db.upsert_bars("DIVSEC", [{"trade_date": d, "close": c, "tr": c} for d, c in zip(days, [100, 100, 100, 90, 90])])
    db.upsert_bars("MCFTR", [{"trade_date": d, "close": 1000.0, "tr": 1000.0} for d in days])
    monkeypatch.setattr(market_history, "_fetch_dividends", lambda secid: [{"record_date": "2026-07-13", "amount": 10.0}])
    bars = market_history.get_series("DIVSEC", "share", "2026-07-01")
    assert abs(bars[-1]["tr"] / bars[0]["tr"] - 1) < 1e-9  # гэп ровно на дивиденд: акционер ничего не потерял
    base = {"secid": "DIVSEC", "sec_type": "share", "benchmark": "IMOEX", "horizon_days": 3,
            "created_at": "2026-07-08T08:00:00+00:00", "signal_type": "llm_market"}
    long = learning.evaluate_idea({**base, "direction": 1}, "2026-07-31", {})
    short = learning.evaluate_idea({**base, "direction": -1}, "2026-07-31", {})
    assert long["excess_pct"] > -1 and short["excess_pct"] < 1  # шорт не зарабатывает на гэпе


def test_matured_share_waits_after_dividend_refresh_failure(monkeypatch):
    import learning
    _no_network_history(monkeypatch)
    days = ["2026-07-08", "2026-07-09", "2026-07-10", "2026-07-13", "2026-07-14"]
    db.upsert_bars("DIVFAIL", [{"trade_date": d, "close": c, "tr": c} for d, c in zip(days, [100, 101, 102, 95, 96])])
    db.upsert_bars("MCFTR", [{"trade_date": d, "close": 1000.0, "tr": 1000.0} for d in days])
    db.set_state("dividends:DIVFAIL", {"fetched_at": "2020-01-01T00:00:00+00:00", "items": []})
    monkeypatch.setattr(market_history, "_fetch_dividends", lambda secid: None)
    market_history._DIVIDENDS_FAILED.discard("DIVFAIL")
    idea = {"secid": "DIVFAIL", "sec_type": "share", "direction": 1, "benchmark": "IMOEX",
            "horizon_days": 2, "created_at": "2026-07-08T08:00:00+00:00", "signal_type": "llm_market"}
    # Выход был 10.07, до истечения 14 дней ждём восстановления источника вместо фиксации результата без дивидендов.
    assert learning.evaluate_idea(idea, "2026-07-13", {}) is None
    assert market_history.dividends_failed("DIVFAIL")


def test_last_cum_day_rules():
    assert market_history._last_cum_day("2026-05-04") == "2026-04-30"  # 1 мая расчётов нет
    assert market_history._last_cum_day("2023-12-17") == "2023-12-14"  # реестр в воскресенье
    assert market_history._last_cum_day("2021-07-19") == "2021-07-15"  # до 31.07.2023 — T+2
    assert market_history._last_cum_day("2026-01-06") == "2026-01-05"
    # Перенесённые выходные: биржа закрыта 2–3 мая 2016, реестр 14.06.2016 → 13.06 закрыто → T+2 = 09.06
    assert market_history._last_cum_day("2016-05-05") == "2016-04-29"
    assert market_history._last_cum_day("2016-06-14") == "2016-06-09"
    assert market_history._last_cum_day("2021-05-05") == "2021-04-30"  # 3 мая 2021 биржа закрыта
    assert market_history._last_cum_day("2026-01-01") == "2025-12-29"
    assert market_history._last_cum_day("2022-01-03") == "2021-12-29"  # 31.12 и 01.01 расчётов нет, T+2
    assert market_history._last_cum_day("2018-06-10") == "2018-06-07"  # рабочая суббота 09.06.2018  # реестр 01.01 → последний расчёт 30.12, T+1 → 29.12


# ---------------------------------------------------------------- дивидендное ралли
_DOHOD_PAGE = """<table class="content-table"><tr><th>Дата объявления дивиденда</th><th>Дата закрытия реестра</th>
<th>Год для учета дивиденда</th><th>Дивиденд</th></tr>
<tr><td>n/a</td><td>04.05.2027 (прогноз)</td><td>n/a</td><td>550</td></tr>
<tr><td>n/a</td><td>09.12.2026</td><td>n/a</td><td>535</td></tr>
<tr><td>20.03.2026</td><td>04.05.2026</td><td>2026</td><td>278</td></tr>
<tr><td>25.03.2026</td><td>04.05.2026</td><td>2026</td><td>278</td></tr>
</table>"""


def test_div_rally_parse_dohod():
    import div_rally
    rows = div_rally.parse_dohod(_DOHOD_PAGE)
    assert rows == [
        {"announced": "2026-03-20", "record_date": "2026-05-04", "amount": 278.0},  # дубль схлопнут, ранняя дата
        {"announced": None, "record_date": "2026-12-09", "amount": 535.0},           # без даты объявления
    ]  # прогноз отброшен
    assert div_rally.parse_dohod("<html></html>") is None


def test_div_rally_calendar_and_buy_day():
    import div_rally
    from datetime import date
    assert not div_rally.is_trading_day(date(2026, 11, 4))   # праздник, биржа закрыта
    assert div_rally.is_trading_day(date(2026, 3, 9))        # перенос выходного, биржа торговала
    assert not div_rally.is_trading_day(date(2026, 11, 7))   # суббота
    # Реестр 09.12.2026 (ср) → последний день с дивидендом 08.12; за 19 торговых дней — 11.11
    divs = {"LKOH": [{"announced": "2026-11-06", "record_date": "2026-12-09", "amount": 535.0}]}
    assert div_rally.buy_candidates(date(2026, 11, 10), divs) == []
    got = div_rally.buy_candidates(date(2026, 11, 11), divs)
    assert [(c["secid"], c["sell_day"]) for c in got] == [("LKOH", "2026-12-08")]
    assert div_rally.trading_days_after(date(2026, 11, 11), date(2026, 12, 8)) == 19
    # Объявлен в день решения (накануне покупки) — по правилу ещё нельзя
    late = {"LKOH": [{"announced": "2026-11-10", "record_date": "2026-12-09", "amount": 535.0}]}
    assert div_rally.buy_candidates(date(2026, 11, 11), late) == []
    # Через праздник 04.11: реестр 30.11 (пн) → последний день 27.11 → покупка 30.10
    cnru = {"CNRU": [{"announced": "2026-10-01", "record_date": "2026-11-30", "amount": 33.0}]}
    assert [c["sell_day"] for c in div_rally.buy_candidates(date(2026, 10, 30), cnru)] == ["2026-11-27"]


def test_div_rally_run_buy_sell_once(monkeypatch):
    import div_rally
    import learning
    from datetime import date
    sent: list[str] = []
    monkeypatch.setattr(div_rally, "send_telegram_text", lambda t: sent.append(t) or True)
    monkeypatch.setattr(div_rally, "get_index_constituents", lambda idx: [{"secid": "LKOH", "name": "Лукойл"}])
    page = {"rows": [{"announced": None, "record_date": "2026-12-09", "amount": 535.0}]}
    monkeypatch.setattr(div_rally, "fetch_dividends", lambda s: [dict(r) for r in page["rows"]])
    monkeypatch.setattr(div_rally, "_last_price", lambda s: 7000.0)
    monkeypatch.setattr(div_rally.time, "sleep", lambda s: None)
    db.set_state(div_rally.STATE_KEY, None)

    # Суббота: только запоминаем, что выплата уже на сайте
    assert div_rally.run(date(2026, 11, 7))["buys"] == 0
    assert db.get_state(div_rally.STATE_KEY)["first_seen"] == {"LKOH:2026-12-09": "2026-11-07"}
    assert div_rally.run(date(2026, 11, 10))["buys"] == 0
    r = div_rally.run(date(2026, 11, 11))
    assert r["buys"] == 1 and "КУПИТЬ Лукойл" in sent[-1] and "08.12.2026" in sent[-1]
    # Бумага должна быть в портфеле до любого следующего прогона — иначе «ПРОДАТЬ» тихо закроется (11.12)
    db.save_portfolio([{"isin": "RU0009024277", "secid": "LKOH", "name": "Лукойл", "sec_type": "stock",
                        "quantity": 1, "currency": "RUR", "value_rub": 7000.0}])
    assert div_rally.run(date(2026, 11, 11))["buys"] == 0  # повторный запуск в тот же день — без дубля

    st = db.get_state(div_rally.STATE_KEY)
    idea = db.get_idea(st["positions"]["LKOH:2026-12-09"]["idea_id"])
    assert idea["signal_type"] == "div_rally" and idea["horizon_days"] == 19 and idea["in_stats"] == 1
    assert idea["rule_rev"] == learning.current_rule_rev("div_rally")
    assert idea["tg_sent"] == 1 and learning.should_show(idea)
    assert learning.trade_costs_pct(learning.SIGNALS["div_rally"], 19, 1) == 0.5

    n = len(sent)
    assert div_rally.run(date(2026, 12, 7))["sells"] == 0
    assert div_rally.run(date(2026, 12, 8))["sells"] == 1 and "ПРОДАТЬ Лукойл" in sent[-1]
    assert div_rally.run(date(2026, 12, 8))["sells"] == 0 and len(sent) == n + 1

    # Выплата пропала с сайта, пока позиция открыта, — предупреждение один раз
    db.set_state(div_rally.STATE_KEY, None)
    page["rows"] = [{"announced": "2026-11-01", "record_date": "2026-12-09", "amount": 535.0}]
    div_rally.run(date(2026, 11, 11))
    db.save_portfolio([{"isin": "RU0009024277", "secid": "LKOH", "name": "Лукойл", "sec_type": "stock",
                        "quantity": 1, "currency": "RUR", "value_rub": 7000.0}])
    page["rows"] = []
    assert div_rally.run(date(2026, 11, 12))["warnings"] == 1
    assert div_rally.run(date(2026, 11, 13))["warnings"] == 0
    db.set_state(div_rally.STATE_KEY, None)


def test_div_rally_site_glitch_uses_last_good_table(monkeypatch):
    """Сбой одной страницы dohod.ru: повтор, потом вчерашняя таблица — покупка не теряется, тревоги нет."""
    import div_rally
    from datetime import date
    sent: list[str] = []
    monkeypatch.setattr(div_rally, "send_telegram_text", lambda t: sent.append(t) or True)
    monkeypatch.setattr(div_rally, "get_index_constituents", lambda idx: [{"secid": "T", "name": "Т-Технологии"}])
    monkeypatch.setattr(div_rally, "_last_price", lambda s: 3000.0)
    monkeypatch.setattr(div_rally.time, "sleep", lambda s: None)
    rows = [{"announced": None, "record_date": "2026-12-14", "amount": 4.8}]
    calls = {"n": 0, "fail": False}

    def fetch(s):
        calls["n"] += 1
        return None if calls["fail"] else [dict(r) for r in rows]
    monkeypatch.setattr(div_rally, "fetch_dividends", fetch)
    db.set_state(div_rally.STATE_KEY, None)
    assert div_rally.run(date(2026, 11, 10))["buys"] == 0  # увидели выплату
    assert div_rally.run(date(2026, 11, 11))["buys"] == 0
    calls["fail"] = True
    calls["n"] = 0
    r = div_rally.run(date(2026, 11, 13))
    assert calls["n"] == 2 and r["errors"] == [] and r["stale"] == ["T"]  # повтор, потом вчерашняя таблица
    r = div_rally.run(date(2026, 11, 16))
    assert r["buys"] == 1 and "КУПИТЬ Т-Технологии" in sent[-1] and not any("не удалось" in t for t in sent)
    # Таблица старше 5 дней — уже не верим, честно говорим о сбое
    assert div_rally.run(date(2026, 11, 20))["errors"] == ["dohod.ru T"]
    db.set_state(div_rally.STATE_KEY, None)


def test_div_rally_robust_to_broken_pages():
    import div_rally
    from datetime import date
    bad = _DOHOD_PAGE.replace("09.12.2026", "31.02.2027")
    assert all(r["record_date"] != "2027-02-31" for r in div_rally.parse_dohod(bad))
    renamed = _DOHOD_PAGE.replace("Дата закрытия реестра", "Реестр")

    class R:
        status_code, text = 200, renamed
    orig = div_rally.httpx.get
    div_rally.httpx.get = lambda *a, **k: R()
    try:
        assert div_rally.fetch_dividends("LKOH") is None  # не падает, а считается сбоем
    finally:
        div_rally.httpx.get = orig
    # Последний день с дивидендом в рабочую субботу 01.11.2025 — сделку пропускаем, как в проверке
    sat = {"X": [{"announced": "2025-09-01", "record_date": "2025-11-03", "amount": 1.0}]}
    assert all(div_rally.buy_candidates(date(2025, 10, d), sat) == [] for d in range(1, 32) if date(2025, 10, d).weekday() < 5)


def test_raw_news_saved_before_filters_and_versioned():
    import news_radar
    feed = ("<rss><channel>" + "".join(
        f"<item><title>Сырая новость {i}</title><link>https://x/{i}</link><description>{'д' * 700}</description>"
        f"<pubDate>Sat, 07 Nov 2026 10:0{i % 10}:00 +0300</pubDate></item>" for i in range(5)) + "</channel></rss>").encode()
    raw: list = []
    items = news_radar._extract_rss_items(feed, "Тест-лента", 2, raw)
    assert len(items) == 2 and len(raw) == 5            # в работу — 2, в архив — все 5
    assert len(raw[0]["description"]) == 700 and raw[0]["published_raw"].startswith("Sat")
    assert db.save_raw_news(raw) == 5
    assert db.save_raw_news(raw) == 0                    # та же версия повторно не пишется
    raw[0]["description"] = "исправлено"
    assert db.save_raw_news(raw[:1]) == 1                # новое описание — новая версия, старая остаётся
    import sqlite3
    assert db.raw_news_path() != db.DB_PATH
    with sqlite3.connect(db.raw_news_path()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM news_raw WHERE source='Тест-лента'").fetchone()[0] == 6


def test_trade_real_prices_from_vtb(monkeypatch):
    """Пользователь вписывает настоящие цены покупки и продажи — результат считается по ним."""
    import trades

    monkeypatch.setattr(trades, "_live_price", lambda item: 50.0)
    monkeypatch.setattr(trades, "get_index_value", lambda bench: 1000.0)
    idea_id = db.save_idea(
        "TRADE00002", "🟢 КУПИТЬ (дивидендное ралли)", "до 08.12", "обогнать MCFTR", "тест цен",
        source_type="market_idea", entry_price=50.0, name="Тест цены", isin="TRADE00002", sec_type="stock",
    )
    h = {**auth_headers(), "Content-Type": "application/json"}
    trade_id = client.post(f"/api/ideas/{idea_id}/decision", headers=h, json={"decision": "accepted", "quantity": 10}).json()["trade_id"]
    assert client.post(f"/api/trades/{trade_id}/price", headers=h, json={"entry_price": "40"}).status_code == 200
    t = db.get_trade(trade_id)
    assert t["entry_price"] == 40.0 and t["amount_rub"] == 400.0
    # Цену продажи у открытой сделки не принимаем
    assert client.post(f"/api/trades/{trade_id}/price", headers=h, json={"exit_price": 44}).status_code == 404
    assert client.post(f"/api/trades/{trade_id}/price", headers=h, json={}).status_code == 400
    # Непонятная цена — ошибка, а не тихое закрытие по бирже
    for bad in ("abc", "inf", "0", "-5"):
        assert client.post(f"/api/trades/{trade_id}/close", headers=h, json={"exit_price": bad}).status_code == 400
    assert db.get_trade(trade_id)["status"] == "open"
    r = client.post(f"/api/trades/{trade_id}/close", headers=h, json={"exit_price": "44,0 ₽"})
    assert r.status_code == 200 and abs(r.json()["result_pct"] - 9.8) < 0.01
    assert client.post(f"/api/trades/{trade_id}/price", headers=h, json={"exit_price": "46"}).status_code == 200
    assert abs(trades.view(db.get_trade(trade_id))["result_pct"] - 14.8) < 0.01
    # Поля с ценами на сайте спрятаны: цифры даёт отчёт ВТБ. «Исправить» есть только там, где отчёт сделку не увидел
    html = client.get("/", headers=auth_headers()).text
    assert "Купил по" not in html and "Продал по" not in html
    db.set_trade_fields(trade_id, status="open", exit_price=None, closed_at=None, exit_basis=None, basis="unclear")
    html = client.get("/", headers=auth_headers()).text
    assert "Купил по" in html


def test_scout_bad_rating_words_are_serious():
    """Аудит 2026-11-08: «присвоило рейтинг D» и «суд подтвердил иск» — серьёзно, а не «хорошая новость»."""
    import scout
    assert scout._is_serious({"type": "rating", "text": "АКРА присвоило рейтинг D"})
    assert scout._is_serious({"type": "rating", "text": "Эксперт РА понизило рейтинг до ruBB"})
    # С 19.11 суд без банкротства эмитента — тихо
    assert not scout._is_serious({"type": "court", "text": "Суд подтвердил иск банка"})
    assert scout._is_serious({"type": "court", "text": "Суд принял заявление о банкротстве эмитента"})
    assert not scout._is_serious({"type": "rating", "text": "АКРА подтвердило рейтинг A(RU)"})
    assert not scout._is_serious({"type": "rating", "text": "Эксперт РА присвоило рейтинг ruA+"})


def test_scout_critical_with_unpaid_coupon_stays_critical(monkeypatch):
    from datetime import date, timedelta
    import scout
    today = date.today()
    fresh = (today - timedelta(days=1)).isoformat()
    result = {"severity": "critical", "events": [
        {"date": fresh, "type": "other", "text": "Компания не выплатила купон", "url": "https://example.org/x"}]}
    severity, events = scout.confirm_serious(result, "Эмитент", today)
    assert severity == "critical" and len(events) == 1   # неплатёж модель отнесла к «other» — не теряем


def test_security_info_exact_only(monkeypatch):
    """Выдуманный тикер не должен превращаться в первую похожую бумагу из поиска."""
    import moex_client
    rows = {"columns": ["secid", "isin", "is_traded", "shortname", "name", "group"],
            "data": [["SBERP", "RU0009029557", 1, "Сбербанк-п", "Сбербанк ап", "stock_shares"]]}
    monkeypatch.setattr(moex_client, "_get_json", lambda url, params=None: {"securities": rows})
    assert moex_client.get_security_info("SBRX", exact_only=True) is None
    assert moex_client.get_security_info("SBERP", exact_only=True)["secid"] == "SBERP"


def test_news_form_who_list_is_text():
    import news_forms
    assert news_forms._as_text(["Газпром", "Новатэк"]) == "Газпром, Новатэк"
    assert news_forms._as_text(None) is None and news_forms._as_text("ВТБ") == "ВТБ"


def test_evaluate_waits_when_dividends_never_loaded(monkeypatch):
    """Сайт дивидендов не ответил ни разу — акцию не оцениваем (иначе навсегда без дивидендов)."""
    import learning
    bars = [{"trade_date": f"2026-01-{d:02d}", "close": 100.0, "tr": 100.0} for d in range(5, 31)]
    monkeypatch.setattr(learning.mh, "get_series", lambda *a, **k: bars)
    monkeypatch.setattr(learning.mh, "dividends_loaded", lambda secid: False)
    idea = {"horizon_days": 5, "created_at": "2026-01-05T08:00:00+00:00", "secid": "SBER", "sec_type": "stock",
            "direction": 1, "benchmark": "IMOEX", "signal_type": "llm_market"}
    assert learning.evaluate_idea(idea, "2026-01-20", {}) is None  # ждём до двух недель после срока
    assert learning.evaluate_idea(idea, "2026-01-30", {}) is not None  # потом — без дивидендов
    monkeypatch.setattr(learning.mh, "dividends_loaded", lambda secid: True)
    assert learning.evaluate_idea(idea, "2026-01-30", {}) is not None


def test_scout_default_and_downgrade_words():
    import scout
    assert not scout._is_serious({"type": "default", "text": "Эмитент погасил выпуск в срок"})
    assert scout._is_serious({"type": "default", "text": "Технический дефолт по купону"})
    assert scout._is_serious({"type": "rating", "text": "АКРА подтвердило рейтинг, снизило прогноз"})


_DISCLOSURE_DAY = """<div class="messages-subjects">
<div class="item"><div class="date">06.11.2026 20:10:18</div><div class="link">
<a href="/messages/4605426/" alt="x">Решения совета директоров (наблюдательного совета)</a></div>
<div class="info">Организация: <b>Публичное акционерное общество &quot;Тест-Нефть&quot;</b><br />
ИНН организации: <b>7706107510</b><br />Дата события: <b>06.11.2026</b></div></div>
<div class="item"><div class="date">06.11.2026 20:00:10</div><div class="link">
<a href="/messages/4605402/" alt="y">Выплаченные доходы по эмиссионным ценным бумагам эмитента</a></div>
<div class="info">Организация: <b>ООО Чужая</b><br />ИНН организации: <b>1234567890</b><br />Дата события: <b>06.11.2026</b></div></div>
</div>"""


def test_disclosure_feed_parse_save_pool_and_telegram(monkeypatch):
    from datetime import datetime, timezone
    """Лента раскрытий: разбор, сырое сохранение без повторов, наши бумаги — в пул новостей, в Telegram — только существенное."""
    import gzip
    import sqlite3
    import disclosure_feed as df
    import news_radar
    import tg_notifier

    items = df.parse_day(_DISCLOSURE_DAY)
    assert [i["msg_id"] for i in items] == [4605426, 4605402]
    assert items[0]["inn"] == "7706107510" and items[0]["org"] == 'Публичное акционерное общество "Тест-Нефть"'
    assert items[0]["published"].startswith("2026-11-06T17:10:18")          # 20:10:18 МСК → UTC
    with sqlite3.connect(db.raw_news_path()) as c:
        c.executescript(df._SCHEMA)
        c.execute("DELETE FROM disclosures WHERE msg_id IN (4605426, 4605402)")
    maps = ({"7706107510": "ROSN"}, {"7706107510"}, set())
    assert len(df.save(items, *maps[:2])) == 2
    assert df.save(items, *maps[:2]) == []                                    # повтор не пишется
    with sqlite3.connect(db.raw_news_path()) as c:
        assert c.execute("SELECT secid, holding FROM disclosures WHERE msg_id=4605426").fetchone() == ("ROSN", 1)
        assert c.execute("SELECT interest FROM disclosures WHERE msg_id=4605402").fetchone() == (0,)

    body = ("Решения совета директоров\n1. Общие сведения\n1.1. ПАО Тест-Нефть\n2. Содержание сообщения\n"
            "2.1. Рекомендовать дивиденды 11,56 руб. на акцию; дата, на которую определяются лица — 12.01.2027")
    assert df.tg_kind("Решения совета директоров (наблюдательного совета)", body) == "дивиденды"
    assert df.tg_kind("Выплаченные доходы по облигациям", "дивиденд") is None
    assert df.tg_kind("Совершение эмитентом существенной сделки", "") == "сделка"
    assert df.tg_kind("Проведение заседания совета директоров и его повестка дня", "дивиденд") is None
    assert df.snippet(body).startswith("2.1. Рекомендовать дивиденды")
    # Свежим считаем «сейчас», а не 06.11
    with sqlite3.connect(db.raw_news_path()) as c:
        c.execute("UPDATE disclosures SET published=?, body_gz=?, tg_kind='дивиденды' WHERE msg_id=4605426",
                  (datetime.now(timezone.utc).isoformat(), gzip.compress(body.encode())))
    pool = df.news_items()
    assert len(pool) == 1 and "(ROSN): Решения совета директоров" in pool[0]["title"]
    assert pool[0]["source"] == "Раскрытия" and "дивиденды 11,56" in pool[0]["description"]
    monkeypatch.setattr(news_radar, "_collect", lambda sources, per_source: [])
    assert any(n["source"] == "Раскрытия" for n in news_radar.fetch_russian_market_news(limit=10))

    sent: list = []
    monkeypatch.setattr(_app_mod, "TG_DAILY_DIGEST_ENABLED", True)
    monkeypatch.setattr(tg_notifier, "send_telegram_text", lambda text, **kw: sent.append(text) or True)
    monkeypatch.setattr(tg_notifier, "queue_text", lambda text: sent.append(text) or True)
    # Нейросеть не ответила, по заготовке делать нечего (дивиденды) — не беспокоим
    monkeypatch.setattr(df, "_plain", lambda *a: None)
    assert df.send_telegram() == 0 and sent == []
    with sqlite3.connect(db.raw_news_path()) as c:
        assert c.execute("SELECT tg_sent FROM disclosures WHERE msg_id=4605426").fetchone() == (3,)
        c.execute("UPDATE disclosures SET tg_sent=0 WHERE msg_id=4605426")
    # Flash сказал «нужно действие» — шлём его пересказ
    monkeypatch.setattr(df, "_plain", lambda *a: "Отмена дивиденда.\n👉 Проверьте позицию.")
    assert df.send_telegram() == 1 and "Тест-Нефть — ваша акция" in sent[0] and "Отмена дивиденда" in sent[0]
    assert df.send_telegram() == 0                                            # второй раз не шлём
    monkeypatch.setattr(df, "_plain", lambda *a: "Сделка.\n👉 Ничего.")

    # Два одинаковых сообщения одной компании — одно письмо; сделка по облигации — не шлём (шум)
    now = datetime.now(timezone.utc).isoformat()
    with db.get_conn() as c:
        c.execute("INSERT OR REPLACE INTO portfolio (isin, name, sec_type, quantity, currency, secid) "
                  "VALUES ('RU000TESTB01', 'ТестОбл1P1', 'bond', 1, 'RUB', 'RU000TESTB01')")
        c.execute("INSERT OR REPLACE INTO portfolio (isin, name, sec_type, quantity, currency, secid) "
                  "VALUES ('RU000TESTS01', 'Тестсталь ао', 'stock', 1, 'RUB', 'TSTL')")
    with sqlite3.connect(db.raw_news_path()) as c:
        for mid, sec, inn in ((7001, "TSTL", "1"), (7002, "TSTL", "1"), (7003, "RU000TESTB01", "2")):
            c.execute("INSERT INTO disclosures (msg_id, published, org, inn, title, url, secid, interest, holding, "
                      "tg_kind, first_seen_at) VALUES (?, ?, 'ПАО \"Тестсталь\"', ?, 'Совершение эмитентом существенной сделки', "
                      "'u', ?, 1, 1, 'сделка', ?)", (mid, now, inn, sec, now))
    sent.clear()
    assert df.send_telegram() == 1 and "(сообщений" not in sent[0] and "Тестсталь" in sent[0]
    with sqlite3.connect(db.raw_news_path()) as c:
        assert c.execute("SELECT tg_sent FROM disclosures WHERE msg_id=7003").fetchone() == (2,)
    with db.get_conn() as c:
        c.execute("DELETE FROM portfolio WHERE isin IN ('RU000TESTB01', 'RU000TESTS01')")


def test_disclosure_feed_stops_when_site_asks(monkeypatch):
    import httpx
    import disclosure_feed as df
    monkeypatch.setattr(df, "_paused_until", None)
    monkeypatch.setattr(df.time, "sleep", lambda s: None)
    monkeypatch.setattr(df, "send_telegram", lambda path=None: 0)
    calls: list = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(429, headers={"retry-after": "3600"})
    client = httpx.Client(transport=httpx.MockTransport(handler))
    assert df.poll(client=client, maps=({}, set(), set())) == 0
    assert len(calls) == 1 and df._paused_until is not None
    assert df.poll(client=client, maps=({}, set(), set())) == 0 and len(calls) == 1   # на паузе — ни одного запроса


def test_dossier_builds_case_from_own_data(monkeypatch):
    """Дело эмитента: дивиденды, цена за год, тревога разведки, раскрытия, анкеты новостей, прошлые идеи —
    только из прошлого и без сети; сбой одной части не ломает остальное."""
    import gzip
    import sqlite3
    from datetime import date, datetime, timedelta, timezone
    import disclosure_feed as df
    import dossier
    import tg_notifier

    today = date.today()
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(market_history, "_fetch_dividends", lambda secid: [
        {"record_date": (today - timedelta(days=400)).isoformat(), "amount": 10.0},
        {"record_date": (today - timedelta(days=100)).isoformat(), "amount": 12.5},
        {"record_date": (today + timedelta(days=30)).isoformat(), "amount": 99.0},   # будущая — не показываем
    ])
    monkeypatch.setattr(df, "_iss_inn", lambda code: (_ for _ in ()).throw(AssertionError("сеть")))
    with db.get_conn() as c:
        c.execute("DELETE FROM news_forms WHERE news_key IN ('k1', 'k2', 'k3')")
        c.execute("DELETE FROM sent_ideas WHERE ticker_or_isin = 'TSTN'")
        c.execute("DELETE FROM portfolio")
        c.execute("INSERT INTO portfolio (isin, name, sec_type, quantity, currency, secid, live_price) "
                  "VALUES ('RU000DOSS001', 'Тестнефть ао', 'stock', 10, 'RUB', 'TSTN', 250)")
        for i in range(200):
            d = (today - timedelta(days=199 - i)).isoformat()
            c.execute("INSERT OR REPLACE INTO daily_bars (secid, trade_date, close) VALUES ('TSTN', ?, ?)", (d, 200 + i * 0.25))
        c.execute("INSERT INTO issuer_reports (issuer, severity, summary, created_at) VALUES ('ТЕСТНЕФТЬ', 'warning', "
                  "'Суд арестовал счета', ?)", (now.isoformat(),))
        c.execute("INSERT INTO issuer_reports (issuer, severity, summary, created_at) VALUES ('ТЕСТНЕФТЬ', 'info', "
                  "'Ничего нового', ?)", (now.isoformat(),))
        c.execute("INSERT INTO news_forms (news_key, title, who, event, created_at, published) VALUES "
                  "('k1', 'Тестнефть увеличила добычу', 'Тестнефть', 'операционные', ?, ?)", (now.isoformat(), now.isoformat()))
        c.execute("INSERT INTO news_forms (news_key, title, who, event, created_at, published) VALUES "
                  "('k2', 'Тестнефтяные сбережения граждан выросли', 'Правительство', 'макро', ?, ?)", (now.isoformat(), now.isoformat()))
        c.execute("INSERT INTO news_forms (news_key, title, who, event, created_at, published) VALUES "
                  "('k3', 'Аналитики ждут роста Тестнефти', 'Тестнефть', 'прогноз аналитика', ?, ?)", (now.isoformat(), now.isoformat()))
        c.execute("INSERT INTO sent_ideas (ticker_or_isin, source_type, isin, secid, in_stats, excess_pct, evaluated_at) "
                  "VALUES ('TSTN', 'market_idea', 'RU000DOSS001', 'TSTN', 1, -2.0, ?)", (now.isoformat(),))
        c.execute("INSERT INTO sent_ideas (ticker_or_isin, source_type, isin, in_stats) VALUES ('TSTN', 'market_idea', NULL, 1)")
    with sqlite3.connect(db.raw_news_path()) as c:
        c.executescript(df._SCHEMA)
        c.execute("INSERT OR REPLACE INTO issuer_inn VALUES ('TSTN', '7700000001', ?)", (now.isoformat(),))
        c.execute("INSERT OR REPLACE INTO disclosures (msg_id, published, org, inn, title, url, secid, interest, holding, "
                  "body_gz, tg_kind, first_seen_at) VALUES (9001, ?, 'ПАО Тестнефть', '7700000001', "
                  "'Решения совета директоров', 'u', 'TSTN', 1, 1, ?, 'дивиденды', ?)",
                  (now.isoformat(), gzip.compress("2.1. Рекомендовать дивиденды".encode()), now.isoformat()))
        c.execute("INSERT OR REPLACE INTO disclosures (msg_id, published, org, inn, title, url, secid, first_seen_at) "
                  "VALUES (9000, ?, 'ПАО Тестнефть', '7700000001', 'Существенный факт о сделке', 'u', 'TSTN', ?)",
                  ((now - timedelta(days=3)).isoformat(), now.isoformat()))

    item = db.get_portfolio()[0]
    lines = dossier.build(item)
    text = "\n".join(lines)
    assert "12,5 ₽" in text and "99" not in text and "1 выпл. на 12,5 ₽ ≈ 5,0% от цены" in text
    assert text.count("Цена с ") == 1 and "+25%" in text      # 200 дней истории — не «за год»
    assert "Суд арестовал" in text and "Ничего нового" not in text
    assert "Существенный факт о сделке" in text and "Решения совета директоров" in text
    assert "Тестнефть увеличила добычу" in text
    assert "сбережения" not in text and "Аналитики ждут" not in text   # не тот эмитент; чужой прогноз
    # Более поздний отчёт разведки без тревоги — так и пишем
    with db.get_conn() as c:
        c.execute("INSERT INTO issuer_reports (issuer, severity, summary, created_at) VALUES ('ТЕСТНЕФТЬ', 'none', '', ?)",
                  ((now + timedelta(seconds=1)).isoformat(),))
    assert "позже новых тревог не нашла" in "\n".join(dossier.build(item))
    assert "оценено 1, в плюсе к индексу 0, в среднем -2.0%" in text and "на проверке 1" in text
    # Само раскрытие не повторяем в его же фоне
    assert "Решения совета" not in "\n".join(dossier.build(item, skip_msg=9001))

    # Часть сломалась — остальные строки на месте
    monkeypatch.setattr(dossier, "news_lines", lambda *a, **k: 1 / 0)
    assert any(x.startswith("Дивиденды") for x in dossier.build(item))

    # Telegram под раскрытием: коротко, без «Фона» (решение пользователя 09.11: дело эмитента — на сайте)
    sent: list = []
    monkeypatch.setattr(_app_mod, "TG_DAILY_DIGEST_ENABLED", True)
    monkeypatch.setattr(tg_notifier, "send_telegram_text", lambda t, **kw: sent.append(t) or True)
    monkeypatch.setattr(tg_notifier, "queue_text", lambda t: sent.append(t) or True)
    monkeypatch.setattr(df, "_plain", lambda *a: "Пересказ.\n👉 Ничего не делать.")
    assert df.send_telegram() == 1 and "Пересказ." in sent[0]
    assert "Фон:" not in sent[0] and "Прошлые идеи" not in sent[0] and sent[0].count("\n") <= 3

    # Вторая проверка и советы по портфелю получают дело
    import agent_brain
    facts = agent_brain._critic_facts({"ticker_or_isin": "RU000DOSS001", "isin": "RU000DOSS001"}, db.get_portfolio())
    assert any("Дивиденды" in x for x in facts["дело_эмитента"])
    assert not any("Прошлые идеи" in x for x in facts["дело_эмитента"])   # критика не сбиваем прошлыми промахами
    # Дробление акций (цена вдвое за день) — строку цены не показываем
    with db.get_conn() as c:
        c.execute("UPDATE daily_bars SET close = close / 10 WHERE secid = 'TSTN' AND trade_date >= ?",
                  ((today - timedelta(days=50)).isoformat(),))
    assert not any(x.startswith("Цена") for x in dossier.build(item))
    prompt = agent_brain._build_health_prompt(db.get_portfolio(), [], [], {})
    assert "=== Дела эмитентов" in prompt and "Тестнефть ао (TSTN)" in prompt
    with db.get_conn() as c:
        c.execute("DELETE FROM news_forms WHERE news_key IN ('k1', 'k2', 'k3')")
        c.execute("DELETE FROM sent_ideas WHERE ticker_or_isin = 'TSTN'")
        c.execute("DELETE FROM portfolio")


def test_dohod_summary_only_page_means_no_dividends():
    """UGLD: компания дивидендов не платила — на dohod.ru только сводка «прогноз 0». Это не сбой сайта."""
    import div_rally
    page = ('<table class="content-table"><tr><th>Год</th><th>Дивиденд (руб.)</th><th>Изм. к пред. году</th></tr>'
            '<tr><td>след 12m. (прогноз)</td><td>0</td><td>-</td></tr></table>')
    assert div_rally.parse_dohod(page) == []
    assert div_rally.parse_dohod("<html>новая вёрстка</html>") is None
    assert div_rally.parse_dohod('<table class="content-table"><tr><th>Что-то</th></tr></table>') is None


def test_rating_is_not_share_issue_and_gap_short_logged(monkeypatch):
    """Сообщение о рейтинге акций — не допэмиссия. Тихий шорт после отсечки: только в первый день без
    дивиденда, только при дивиденде ≥5% цены до гэпа, один раз на выплату, в Telegram не идёт."""
    from datetime import date
    import disclosure_feed as df
    import div_rally
    import learning
    assert df.tg_kind("Присвоение или изменение рейтинга эмиссионных ценных бумаг эмитента рейтинговым агентсвом",
                      "2.3. регистрационный номер дополнительного выпуска акций") is None
    assert df.tg_kind("Решение о размещении ценных бумаг", "дополнительные акции") == "допэмиссия"

    today = date(2026, 7, 15)                                # среда; вторник 14.07 — последний день с дивидендом
    monkeypatch.setattr(div_rally, "previous_trading_day", lambda d: date(2026, 7, 14))
    monkeypatch.setattr(div_rally.mh, "_last_cum_day", lambda rec: "2026-07-14" if rec == "2026-07-16" else "2026-01-01")
    monkeypatch.setattr(div_rally.mh, "get_series", lambda s, k, start: [{"trade_date": "2026-07-14", "close": 106.0 if s == "BIGD" else 104.0}])
    saved: list = []
    monkeypatch.setattr(learning, "save_idea", lambda idea, src: saved.append((idea, src)) or 1)
    divs = {"BIGD": [{"record_date": "2026-07-16", "amount": 6.0}],      # 6/106 вчерашнего закрытия = 5,7% → да
            "SMLD": [{"record_date": "2026-07-16", "amount": 4.0}],      # 4/104 = 3,8% → нет
            "OLDD": [{"record_date": "2026-03-01", "amount": 20.0}]}     # не вчера → нет
    state: dict = {}
    assert div_rally._log_gap_shorts(today, divs, {"BIGD": "Большой дивиденд"}, state) == 1
    idea, src = saved[0]
    assert src == "shadow_hypothesis" and idea["signal_type"] == "div_gap_short" and idea["horizon_days"] == 5
    assert idea["entry_price"] == 100.0
    assert learning.SIGNALS["div_gap_short"].short and learning.SIGNALS["div_gap_short"].direction == -1
    assert div_rally._log_gap_shorts(today, divs, {}, state) == 0          # второй запуск дня — не дублирует


def test_cleanup_keeps_protective_cards_of_safe_discount_bond():
    db.save_portfolio([{"isin": "RU000A0PROT1", "name": "Защита", "sec_type": "bond", "quantity": 1, "currency": "RUR", "value_rub": 1000.0}])
    prot = db.save_idea("RU000A0PROT1", "Внимание", "1 мес", "—", "новость эмитента", source_type="portfolio_alert", isin="RU000A0PROT1", signal_type="issuer_news")
    soft = db.save_idea("RU000A0PROT1", "Следить", "1 мес", "—", "мелочь", source_type="portfolio_alert", isin="RU000A0PROT1", signal_type="bond_daily_drop_x")
    db.cleanup_invalid_alerts(db.get_portfolio(), set(), {"RU000A0PROT1"})
    assert db.get_idea(prot)["is_hidden"] == 0
    assert db.get_idea(soft)["is_hidden"] == 1


def test_protective_alert_not_muted_by_softer_advice():
    from app import _save_health_alerts
    db.save_portfolio([{"isin": "RU000A0DEDU1", "name": "Дедуп", "sec_type": "bond", "quantity": 1, "currency": "RUR", "value_rub": 1000.0}])
    db.save_idea("RU000A0DEDU1", "Сократить", "1 мес", "—", "совет LLM", source_type="portfolio_alert", isin="RU000A0DEDU1", signal_type="llm_portfolio")
    def card(signal):
        return {"ticker_or_isin": "RU000A0DEDU1", "isin": "RU000A0DEDU1", "action": "🚨 Продать / заменить", "horizon": "немедленно",
                "reason": "стресс", "signal_type": signal, "source_type": "portfolio_alert", "name": "Дедуп"}
    # Мягкий совет за 30 дней защитную тревогу не глушит
    assert len(_save_health_alerts({"advice": [card("bond_credit_stress")]})) == 1
    # Повтор той же защитной тревоги — глушится
    assert _save_health_alerts({"advice": [card("bond_credit_stress")]}) == []


def test_health_prompt_allows_empty_advice_and_empty_list_is_valid(monkeypatch):
    import agent_brain
    prompt = agent_brain._build_health_prompt([], [], [], {"gainers": [], "losers": []})
    assert "0–5" in prompt and "[]" in prompt and "1–5" not in prompt
    # [] от нейросети — «советов нет»: ни тихих гипотез, ни выдуманных советов (fallback лишь ловит жёсткие риски)
    monkeypatch.setattr(agent_brain, "_llm_available", lambda *args: True)
    monkeypatch.setattr(agent_brain, "_call_llm_json", lambda *a, **k: [])
    monkeypatch.setattr(agent_brain, "_portfolio_context", lambda: ([], {}, [], [], []))
    assert agent_brain.analyze_portfolio_health()["advice"] == []


def test_stale_unsent_cards_are_closed_not_sent(monkeypatch):
    monkeypatch.setattr("learning.quiet_visible_cards", lambda: {})  # тест про отправку, тихий режим проверяется отдельно
    import app as app_module
    db.hide_all_ideas()
    old = db.save_idea("TGOLD00001", "🟢 КУПИТЬ", "тест", "10", "старая", source_type="market_idea")
    fresh = db.save_idea("TGOLD00002", "🟢 КУПИТЬ", "тест", "10", "свежая", source_type="market_idea")
    with db.get_conn() as c:
        c.execute("UPDATE sent_ideas SET created_at = datetime('now', '-3 days'), is_hidden = 0 WHERE id = ?", (old,))
        c.execute("UPDATE sent_ideas SET is_hidden = 0 WHERE id = ?", (fresh,))
    sent_ids: list[int] = []
    monkeypatch.setattr(app_module, "send_telegram_digest", lambda ideas: (sent_ids.extend(i["id"] for i in ideas) or True, list(ideas)))
    monkeypatch.setattr(app_module, "send_daily", lambda ideas: (sent_ids.extend(i["id"] for i in ideas) or True, list(ideas)))
    app_module._send_unsent_to_telegram(daily=True)
    assert sent_ids == [fresh]
    assert old not in {i["id"] for i in db.get_unsent_telegram_ideas()}
    with db.get_conn() as c:   # просроченная — не «доставлена», а отдельный статус
        assert c.execute("SELECT tg_sent FROM sent_ideas WHERE id = ?", (old,)).fetchone()[0] == 2


def test_disclosure_default_ignores_daily_limit(monkeypatch):
    import sqlite3
    from datetime import datetime, timezone
    import disclosure_feed as df
    import tg_notifier
    now = datetime.now(timezone.utc).isoformat()
    kinds = [(8001 + n, "сделка") for n in range(df.TG_PER_DAY)] + [(8100, "неисполнение обязательств")]
    with sqlite3.connect(db.raw_news_path()) as c:
        c.executescript(df._SCHEMA)
        for mid, kind in kinds:
            c.execute("INSERT INTO disclosures (msg_id, published, org, inn, title, url, secid, interest, holding, tg_kind, tg_sent, first_seen_at) "
                      "VALUES (?, ?, 'ПАО \"Лимит\"', ?, 'т', 'u', 'LIM', 1, 1, ?, ?, ?)",
                      (mid, now, str(mid), kind, 1 if kind == "сделка" else 0, now))
    sent: list = []
    monkeypatch.setattr(_app_mod, "TG_DAILY_DIGEST_ENABLED", True)
    monkeypatch.setattr(tg_notifier, "send_telegram_text", lambda text, **kw: sent.append(text) or True)
    monkeypatch.setattr(tg_notifier, "queue_text", lambda text: sent.append(text) or True)
    monkeypatch.setattr(df, "_plain", lambda *a: "Дефолт.\n👉 Проверьте.")
    assert df.send_telegram() == 1 and len(sent) == 1   # дефолт ушёл при исчерпанном лимите


# --- Решения после панели 10 моделей (2026-11-09) ---


def test_weekly_outlook_not_scheduled_only_evaluation_remains():
    import app as app_module
    import outlook
    assert app_module.scheduler.get_job("weekly_outlook") is None
    assert callable(outlook.evaluate_forecasts) and not hasattr(outlook, "run")


def test_geopolitical_context_without_llm(monkeypatch):
    import agent_brain
    monkeypatch.setattr(agent_brain, "fetch_geopolitics_and_macro",
                        lambda limit=25: {"news": [{"title": "x", "source": "s"}], "macro": {"usdrub": 90.0}})
    monkeypatch.setattr(agent_brain, "_call_llm_json", lambda *a, **k: (_ for _ in ()).throw(AssertionError("LLM")))
    ctx = agent_brain.analyze_geopolitical_context()
    assert ctx["summary"] == "нет оценки" and ctx["macro"]["usdrub"] == 90.0 and ctx["news"]


def test_llm_idea_card_gets_experiment_note_once(monkeypatch):
    import agent_brain
    monkeypatch.setenv("LLM_MARKET_IDEAS_ENABLED", "1")
    monkeypatch.setattr(agent_brain, "_llm_available", lambda *args: True)
    monkeypatch.setattr(agent_brain.db, "get_recent_tickers", lambda days=30: [])
    monkeypatch.setattr(agent_brain.db, "get_portfolio", lambda: [])
    monkeypatch.setattr(agent_brain.db, "get_open_signal_keys", lambda: set())
    monkeypatch.setattr(agent_brain.db, "get_state", lambda k, *a: None)
    monkeypatch.setattr(agent_brain.db, "set_state", lambda *a, **k: None)
    monkeypatch.setattr(agent_brain, "fetch_market_movers", lambda: {})
    monkeypatch.setattr(agent_brain, "fetch_russian_market_news", lambda limit=35: [])
    monkeypatch.setattr(agent_brain, "analyze_geopolitical_context", lambda: {})
    monkeypatch.setattr(agent_brain, "_build_market_prompt", lambda *a: "")
    monkeypatch.setattr(agent_brain, "_link_news", lambda *a: None)
    monkeypatch.setattr(agent_brain, "_call_llm_json", lambda *a, **k: [
        {"ticker_or_isin": "ALRS", "action": "🟢 КУПИТЬ", "probability": 0.61, "horizon_days": 5,
         "reason": "причина"}])
    monkeypatch.setattr(agent_brain, "_validate_ideas", lambda ideas, p, m: [{**i, "isin": "RU0007252813"} for i in ideas])
    monkeypatch.setattr(agent_brain, "_second_check", lambda ideas, p: (ideas, []))
    monkeypatch.setattr(agent_brain, "_rule_based_market_ideas", lambda movers: [])
    monkeypatch.setattr(agent_brain, "_generate_shadow_hypotheses", lambda **k: [])
    saved = []
    monkeypatch.setattr(agent_brain, "_save_all",
                        lambda ideas, source: saved.extend(i for i in ideas if source == "market_idea") or ideas)
    # Аудит 2026-11-11: пока нейросеть не доказала пользу вживую — идея уходит в тихий журнал, не в карточку
    monkeypatch.setattr(agent_brain.learning, "market_ideas_proven", lambda: False)
    agent_brain.generate_market_ideas()
    assert saved == []
    monkeypatch.setattr(agent_brain.learning, "market_ideas_proven", lambda: True)
    agent_brain.generate_market_ideas()
    assert len(saved) == 1 and saved[0]["reason"].count("Эксперимент: небольшой суммой.") == 1


def test_stock_drop_advice_is_neutral_not_averaging():
    import agent_brain
    item = {"isin": "RU0009029540", "name": "Сбер", "sec_type": "stock", "price_change_pct": -7.0}
    ideas = agent_brain._fallback_health([item], [item], [])
    drop = [i for i in ideas if i.get("signal_type") == "stock_drop_watch"]
    assert drop and "усредн" not in (drop[0]["action"] + drop[0]["reason"]).lower()
    assert "докупать не стоит" in drop[0]["reason"]
    assert db._event_category("👀 Наблюдать") == "other"


def test_div_rally_pause_switch(monkeypatch):
    import div_rally
    rows = lambda xs: [{"signal_type": "div_rally", "excess_pct": x} for x in xs]
    monkeypatch.setattr(div_rally.db, "get_live_results", lambda: rows([5, 3, 1, 1, -1, -1, -2, -1]))
    assert div_rally.pause_reason() == 4
    monkeypatch.setattr(div_rally.db, "get_live_results", lambda: rows([-3, -3, -3, 1, -3, 1, -3, 1]))
    assert div_rally.pause_reason() == -8  # сумма -12 < -8, но не 4 подряд
    monkeypatch.setattr(div_rally.db, "get_live_results", lambda: rows([-1, -1, -1, 2]))
    assert div_rally.pause_reason() is None


def test_div_rally_pause_blocks_buys_and_tells_once(monkeypatch):
    import div_rally
    from datetime import date
    sent: list[str] = []
    monkeypatch.setattr(div_rally, "send_telegram_text", lambda t: sent.append(t) or True)
    monkeypatch.setattr(div_rally, "get_index_constituents", lambda idx: [{"secid": "LKOH", "name": "Лукойл"}])
    monkeypatch.setattr(div_rally, "fetch_dividends",
                        lambda s: [{"announced": "2026-11-01", "record_date": "2026-12-09", "amount": 535.0}])
    monkeypatch.setattr(div_rally, "_last_price", lambda s: 7000.0)
    monkeypatch.setattr(div_rally.time, "sleep", lambda s: None)
    monkeypatch.setattr(div_rally, "pause_reason", lambda: 4)
    db.set_state(div_rally.STATE_KEY, None)
    assert div_rally.run(date(2026, 11, 11))["buys"] == 0
    assert div_rally.run(date(2026, 11, 11))["buys"] == 0
    assert not [t for t in sent if "на паузе" in t]                             # в Telegram пауза не шлётся
    assert db.get_state(div_rally.STATE_KEY)["pause_told"] == "2026-11-11"     # но «сказано» хранится
    monkeypatch.setattr(div_rally, "pause_reason", lambda: None)
    assert div_rally.run(date(2026, 11, 11))["buys"] == 1
    db.set_state(div_rally.STATE_KEY, None)


def test_tax_card_only_in_december(monkeypatch):
    import app as app_module
    monkeypatch.setattr(app_module.tax_december, "panel", lambda **kw: None)
    r = client.get("/", headers=auth_headers())
    assert r.status_code == 200
    assert 'id="tax"' not in r.text
    monkeypatch.setattr(app_module.tax_december, "panel", lambda **kw: {
        "year": 2026, "last_sale": "29.12", "checked_at": "2026-12-08",
        "losers": [{"name": "Полюс", "secid": "PLZL", "pct": -56.0, "loss_rub": 34363.0}]})
    r = client.get("/", headers=auth_headers())
    assert r.status_code == 200
    assert 'id="tax"' in r.text and "29.12" in r.text and "Полюс" in r.text


def test_tax_last_sale_day():
    from datetime import date
    import tax_december
    assert tax_december.last_sale_day(2026) == date(2026, 12, 29)
    assert tax_december.first_reminder_day(2026) == date(2026, 12, 8)


def test_tg_card_is_short():
    import tg_notifier as t
    reason = ('06.11: НКР понизило рейтинг, а формального дефолта нет. (источник проверить не удалось) '
              'Источник: https://x.ru/a Что это значит: агентство считает компанию менее надёжной. '
              'Что делать: срочно продавать незачем. Не докупать. Твои бумаги этого эмитента: A, B.')
    msg = t.format_idea_message({"action": "🔎 Важное об эмитенте", "name": "Полипл2Б11", "reason": reason,
                                 "horizon": "", "target": ""})
    assert "http" not in msg and "источник" not in msg.lower() and "Что это значит" not in msg
    assert "🎯" not in msg and "⏳" not in msg and msg.count("\n") <= 3
    assert "👉 Срочно продавать незачем." in msg
    msg = t.format_idea_message({"action": "🚨 Продать", "name": "X", "reason": "Цена упала. Фон: Раскрытие 09.11 — АО: Выплаченные доход"})
    assert "Фон" not in msg


def test_plain_hint_respects_no_default():
    import scout
    assert "не платит" not in scout.plain_hint({"type": "rating", "text": "Рейтинг понижен, формального дефолта нет"})
    assert "не платит" in scout.plain_hint({"type": "other", "text": "Компания допустила дефолт по купону"})


def test_daily_digest_urgent_now_rest_at_16(monkeypatch):
    from calendar_utils import ddmm, today_msk
    from datetime import timedelta

    monkeypatch.setattr("learning.quiet_visible_cards", lambda: {})  # тест про отправку, тихий режим проверяется отдельно
    import app as app_module
    import tg_notifier
    monkeypatch.setattr(tg_notifier, "DAILY_DIGEST_ENABLED", True)
    with db.get_conn() as c:
        c.execute("UPDATE sent_ideas SET tg_sent=1")
    db.set_state(tg_notifier.QUEUE_KEY, [])
    offer_day = today_msk() + timedelta(days=7)
    monkeypatch.setattr(db, "get_portfolio", lambda: [
        {"isin": "RU000URG0001", "sec_type": "bond", "offer_date": offer_day.isoformat()},
    ])
    urgent = db.save_idea("RU000URG0001", "⏳ Оферта", f"до {ddmm(offer_day)}", "", "Оферта скоро.", source_type="portfolio_alert",
                          name="Облиг", signal_type="bond_offer")
    calm = db.save_idea("RU000CLM0001", "📈 Присмотреться", "1–2 недели", "", "Рост.", source_type="portfolio_alert",
                        name="Акция", signal_type="stock_peak")
    now: list = []
    monkeypatch.setattr(app_module, "send_telegram_digest", lambda ideas: (now.extend(i["id"] for i in ideas) or True, list(ideas)))
    texts: list = []
    monkeypatch.setattr(tg_notifier, "send_telegram_text", lambda t, **kw: texts.append(t) or True)
    app_module._send_unsent_to_telegram()
    assert now == [urgent]
    tg_notifier.queue_text("📄 Раскрытие: купон выплачен.")
    app_module._send_unsent_to_telegram(daily=True)
    assert len(texts) == 1 and texts[0].startswith("🗞 Сводка дня")
    assert "Рост." in texts[0] and "купон выплачен" in texts[0] and "Оферта скоро" not in texts[0]
    assert db.get_state(tg_notifier.QUEUE_KEY) == []
    app_module._send_unsent_to_telegram(daily=True)
    assert len(texts) == 1          # пусто — ничего не шлём


def test_human_reason_polyplast_and_templates():
    import plain_text as p
    r = ('Цена облигации 69.95% — ниже 80% номинала; YTM 74.50% указывает на кредитный стресс. Фон: Раскрытие 09.11 19:29 — '
         'Акционерное общество "Полипласт" (RU000A10CTH9): Выплаченные доход; Раскрытие 09.11 18:18 — Акционерное общество '
         '"Полипласт" (RU000A10CTH9): Выплаченные доход')
    t = p.human_reason(r)
    assert "YTM" not in t and "Раскрытие" not in t and "стресс" not in t
    assert "70% от номинала" in t and "09.11 компания выплатила купон" in t and "Что делать:" in t
    assert t.count("выплатила") == 1
    a = p.human_reason("Аномалия: падение -3.21% против индекса — проверим отскок.")
    assert "Аномалия" not in a and "3,2%" in a
    assert p.human_reason("Цепочка второго порядка: рубль крепнет (новость 11).") == "Рубль крепнет."
    r = client.get("/", headers=auth_headers())
    assert "указывает на кредитный стресс." not in r.text  # в журнале проекта эта фраза в кавычках — не карточка


def test_live_stats_count_days_not_ideas(monkeypatch):
    """Десять идей одного дня — одно наблюдение: живая статистика считает дни входа (аудит 2026-11-11)."""
    import learning
    rows = [{"signal_type": "llm_market", "excess_pct": x, "entry_date": d}
            for d, xs in (("2026-11-02", [2.0, 4.0]), ("2026-11-03", [-1.0]), (None, [5.0])) for x in xs]
    saved = {}
    monkeypatch.setattr(learning.db, "get_live_results", lambda: rows)
    monkeypatch.setattr(learning.db, "replace_signal_stats", lambda source, stats: saved.update({source: stats}))
    monkeypatch.setattr(learning, "_imoex_trading_days", lambda: None)
    learning.refresh_live_stats()
    s = saved["live"][0]
    # llm_market: горизонт из идей нет → 1 день; 02.11 и 03.11 — разные блоки
    assert s["n"] == 3 and s["hits"] == 2 and s["ties"] == 0
    assert abs(s["mean_excess"] - (3.0 - 1.0 + 5.0) / 3) < 1e-3
    assert (s["period_from"], s["period_to"]) == ("2026-11-02", "2026-11-03")


def test_backtest_test_period_stops_before_live_journal():
    """Проверка на истории не берёт дни, которые уже считает живой журнал (иначе двойной счёт)."""
    import backtest, learning
    train, test = backtest._split_stats({"x": [("2023-05-05", 1.0), ("2025-05-05", 2.0), (learning.LIVE_SINCE, 9.0)]})
    assert train[0]["n"] == 1 and test[0]["n"] == 1 and test[0]["period_to"] == "2025-05-05"


def test_market_ideas_proven_needs_live_proof(monkeypatch):
    """Идеи нейросети по рынку открываются только живой статистикой: 30+ дней и уверенный плюс."""
    import learning
    monkeypatch.setattr(learning.db, "get_signal_stats", lambda: [])
    assert not learning.market_ideas_proven()
    row = {"signal_type": "llm_market", "source": "live", "n": 12, "hits": 10, "mean_excess": 2.0, "std_excess": 1.0}
    monkeypatch.setattr(learning.db, "get_signal_stats", lambda: [row])
    assert not learning.market_ideas_proven()      # мало дней
    monkeypatch.setattr(learning.db, "get_signal_stats", lambda: [{**row, "n": 40, "hits": 30}])
    assert learning.market_ideas_proven()
    monkeypatch.setattr(learning.db, "get_signal_stats", lambda: [{**row, "n": 40, "hits": 15, "mean_excess": -1.0}])
    assert not learning.market_ideas_proven()


def test_telegram_send_applies_quiet_mode_first(monkeypatch):
    """Перед отправкой в Telegram применяется тихий режим: старая карточка идеи рынка не уходит."""
    import app as app_module
    calls = []
    monkeypatch.setattr(app_module.learning, "quiet_visible_cards", lambda: calls.append("quiet") or {})
    monkeypatch.setattr(app_module.db, "get_unsent_telegram_ideas", lambda: calls.append("unsent") or [])
    app_module._send_unsent_to_telegram()
    assert calls[:2] == ["quiet", "unsent"]


def test_retired_llm_signals_stay_quiet():
    """Отключённые задания нейросети: их старые идеи журнал досчитывает, но пользователю не показывает."""
    import learning
    for key in ("llm_portfolio_pro", "llm_outlook", "geo_sector_buy"):
        assert key in learning.SIGNALS
        assert not learning.should_show({"signal_type": key, "probability": 0.99, "action": "КУПИТЬ"})


def test_bond_stress_alert_says_look_closer_not_sell(monkeypatch):
    """Тревога по подешевевшей облигации — повод присмотреться (проверка на истории 2026-11-11), кнопки «Продал/Оставить» остаются."""
    import agent_brain, plain_text, tg_notifier
    item = {"sec_type": "bond", "name": "Тест 1Р1", "isin": "RU000STRESS1", "live_price": 70.0, "report_price": 70.0,
            "ytm": 41.0, "coupon_rate": 15.0, "currency": "RUR"}
    monkeypatch.setattr(agent_brain, "_is_credit_stress_bond", lambda i: True)
    monkeypatch.setattr(agent_brain, "_bond_price", lambda i: 70.0)
    ideas = agent_brain._fallback_health([item], [item], [])
    card = next(i for i in ideas if i.get("signal_type") == "bond_credit_stress")
    assert "ПРОДАТЬ" in card["action"].upper() and "Присмотреться" in card["action"]   # слово держит кнопку «Продал»
    text = plain_text.human_reason(card["reason"])
    assert "не спешить продавать" in text and text.count("Что делать") == 1
    why, todo = tg_notifier.short_reason(text)
    assert "не докупать" in todo and "Агент сам проверяет" in todo


# --- Этап 0 «боевые правки» (2026-11-12) ---


def test_keep_button_mutes_bond_until_manual_unmute():
    """«Оставить» на тревоге по облигации В ДЕФОЛТЕ — больше не тревожить: ни стресс, ни разведка. Оферта — можно."""
    import learning
    isin = "RU000HELD001"
    db.save_portfolio([{"isin": isin, "name": "Дефолт 1", "sec_type": "bond", "quantity": 5, "currency": "RUR", "live_price": 12.0}])
    idea = db.save_idea(isin, "⚠️ Внимание", "", None, "новость", source_type="portfolio_alert", isin=isin,
                        sec_type="bond", signal_type="issuer_news")
    res = db.record_decision(idea, "rejected")
    assert res["held_muted"] == isin and res["kept_muted"] is None and isin in db.get_held_bonds()
    for sig in ("bond_credit_stress", "issuer_news", "llm_portfolio"):
        card = {"ticker_or_isin": isin, "isin": isin, "sec_type": "bond", "action": "⚠️", "signal_type": sig,
                "reason": "компания не платит вовремя"}
        assert learning.save_idea(card, "portfolio_alert") is None
    offer = {"ticker_or_isin": isin, "isin": isin, "sec_type": "bond", "action": "📅 Оферта", "signal_type": "bond_offer"}
    assert learning.save_idea(offer, "portfolio_alert")
    # «Отказался» на идее рынка и «Продал» ничего не глушат
    other = db.save_idea("RU000HELD002", "👀 Присмотреться: продать или оставить", "", None, "стресс",
                         source_type="portfolio_alert", isin="RU000HELD002", signal_type="bond_credit_stress")
    assert db.record_decision(other, "accepted")["held_muted"] is None and "RU000HELD002" not in db.get_held_bonds()
    assert db.unmute_held_bond(isin) and isin not in db.get_held_bonds() and not db.unmute_held_bond(isin)


def test_keep_on_paying_bond_mutes_only_that_alert():
    """Консилиум 12.11 №1: «Оставить» на стрессе по ещё платящей бумаге не глушит будущий неплатёж."""
    import learning
    import tg_notifier
    isin = "RU000KEEP001"
    db.save_portfolio([{"isin": isin, "name": "Платит 1", "sec_type": "bond", "quantity": 5, "currency": "RUR", "live_price": 70.0}])
    stress = db.save_idea(isin, "👀 Присмотреться: продать или оставить", "", None, "стресс", source_type="portfolio_alert",
                          isin=isin, sec_type="bond", signal_type="bond_credit_stress")
    res = db.record_decision(stress, "rejected")
    assert res["held_muted"] is None and res["kept_muted"] == isin and isin not in db.get_held_bonds()
    card = lambda sig, reason: {"ticker_or_isin": isin, "isin": isin, "sec_type": "bond", "action": "⚠️",  # noqa: E731
                                "signal_type": sig, "reason": reason}
    assert learning.save_idea(card("bond_credit_stress", "Цена 65%."), "portfolio_alert") is None   # стресс не повторяем
    assert learning.save_idea(card("issuer_news", "Что это значит: компания не платит вовремя."), "portfolio_alert")
    assert learning.save_idea(card("issuer_news", f"{tg_notifier.SHARP_MARK} — …"), "portfolio_alert")
    assert learning.save_idea(card("bond_daily_drop", "Падение за день."), "portfolio_alert")
    # Совет нейросети — только скрыть карточку
    llm = db.save_idea("RU000KEEP002", "🔴 ПРОДАТЬ", "", None, "совет", source_type="portfolio_alert",
                       isin="RU000KEEP002", sec_type="bond", signal_type="llm_portfolio")
    res = db.record_decision(llm, "rejected")
    assert res["held_muted"] is None and res["kept_muted"] is None
    # Карточка о неплатеже при цене 70% — ещё не дефолт (у разведки бывают ложные: иски кредиторов)
    default = db.save_idea(isin, "⚠️ Внимание", "", None, "Что это значит: компания не платит вовремя.",
                           source_type="portfolio_alert", isin=isin, sec_type="bond", signal_type="issuer_news")
    assert db.record_decision(default, "rejected")["held_muted"] is None
    # Карточка о неплатеже и цена ниже 60% — «Оставить» уже значит «держу после дефолта»
    db.save_portfolio([{"isin": isin, "name": "Платит 1", "sec_type": "bond", "quantity": 5, "currency": "RUR",
                        "live_price": 40.0}])
    assert db.record_decision(default, "rejected")["held_muted"] == isin
    assert db.unmute_kept_alerts(isin) and not db.unmute_kept_alerts(isin)
    db.unmute_held_bond(isin)


def test_bond_alerts_in_telegram_only_with_concrete_action(monkeypatch):
    from calendar_utils import ddmm, today_msk
    import app as app_module
    import tg_notifier
    monkeypatch.setattr("learning.quiet_visible_cards", lambda: {})
    db.hide_all_ideas()
    mk = lambda isin, sig, reason, action="⚠️ Внимание": db.save_idea(  # noqa: E731
        isin, action, "", None, reason, source_type="portfolio_alert", isin=isin, sec_type="bond", signal_type=sig)
    stress = mk("RU000TGB0001", "bond_credit_stress", "Цена упала до 70% от номинала.", "👀 Присмотреться: продать или оставить")
    drop = mk("RU000TGB0002", "bond_daily_drop", "Резкое дневное падение -4%.")
    court = mk("RU000TGB0003", "issuer_news", "Суд. Что делать: срочных действий обычно не нужно.")
    default = mk("RU000TGB0004", "issuer_news", "Просрочка купона. Что это значит: компания не платит вовремя.")
    sharp = mk("RU000TGB0005", "issuer_news", f"Понизили до BB. Что это значит: {tg_notifier.SHARP_MARK} — …")
    offer = mk("RU000TGB0006", "bond_offer", "Оферта 20.11.", "📅 Оферта")
    day = today_msk() + app_module.timedelta(days=7)
    monkeypatch.setattr(db, "get_portfolio", lambda: [
        {"isin": "RU000TGB0006", "sec_type": "bond", "offer_date": day.isoformat()},
    ])
    with db.get_conn() as c:
        c.execute("UPDATE sent_ideas SET horizon = ? WHERE id = ?", (f"до {ddmm(day)}", offer))
        c.execute("UPDATE sent_ideas SET is_hidden = 0 WHERE id IN (?, ?, ?, ?, ?, ?)", (stress, drop, court, default, sharp, offer))
    sent: list[int] = []
    monkeypatch.setattr(app_module, "send_daily", lambda ideas: (sent.extend(i["id"] for i in ideas) or True, list(ideas)))
    app_module._send_unsent_to_telegram(daily=True)
    assert sorted(sent) == sorted([default, sharp, offer])
    with db.get_conn() as c:
        rows = dict(c.execute("SELECT id, tg_sent FROM sent_ideas WHERE id IN (?, ?, ?)", (stress, drop, court)).fetchall())
        assert set(rows.values()) == {3}                          # только сайт, в Telegram не ушло
        assert c.execute("SELECT is_hidden FROM sent_ideas WHERE id = ?", (stress,)).fetchone()[0] == 0  # карточка на сайте
    # Повтор той же тревоги через месяц не появится дублем: карточка «только сайт» его глушит
    assert ("RU000TGB0001", "bond_credit_stress") in db.get_recent_protective_pairs()
    assert tg_notifier.tg_allowed({"source_type": "portfolio_alert", "sec_type": "stock", "signal_type": "stock_peak"})


def test_scout_watches_stressed_issuers_and_skips_defaults():
    from datetime import date, timedelta
    import scout
    today = date.today()
    portfolio = [
        {"isin": "W1", "name": "ВУШ 1Р4", "sec_type": "bond", "value_rub": 3000, "live_price": 77.5, "ytm": 48.0},
        {"isin": "W2", "name": "ВЕРАТЕК-01", "sec_type": "bond", "value_rub": 100, "live_price": 2.12},
        {"isin": "W3", "name": "Сибавто1Р3", "sec_type": "bond", "value_rub": 500, "live_price": 60.0, "ytm": 40.0},
        {"isin": "W4", "name": "РЖД 1Р-26R", "sec_type": "bond", "value_rub": 9000, "live_price": 99.0, "ytm": 16.0},
    ]
    held = {"W3"}
    groups = scout.issuers(portfolio, held)
    assert set(groups) == {"ВУШ", "РЖД"} and groups["ВУШ"]["watch"] and not groups["РЖД"]["watch"]
    assert [q["key"] for q in scout.watch_queue(portfolio, {}, today, held)] == ["ВУШ"]
    assert [q["key"] for q in scout.due_queue(portfolio, {}, today, held)] == ["РЖД"]       # стресс — вне общей очереди
    yesterday, two_days = (today - timedelta(days=1)).isoformat(), (today - timedelta(days=2)).isoformat()
    assert scout.watch_queue(portfolio, {"ВУШ": yesterday}, today, held) == []
    assert scout.watch_queue(portfolio, {"ВУШ": two_days}, today, held)                     # раз в 2 дня
    # Одна бумага эмитента в дефолте — другие его выпуски проверяются (консилиум 12.11 №1)
    two = portfolio + [{"isin": "W5", "name": "Сибавто1Р4", "sec_type": "bond", "value_rub": 400, "live_price": 90.0}]
    assert [b["isin"] for b in scout.issuers(two, held)["СИБАВТО"]["bonds"]] == ["W5"]


def test_sharp_downgrade_and_default_texts():
    import scout
    import tg_notifier
    sharp = lambda text: scout.is_sharp_downgrade({"type": "rating", "text": text})  # noqa: E731
    assert not sharp("отмечено понижение кредитного рейтинга до BBB+(RU) агентством АКРА")   # Уралкуз 11.11 — не резкое
    assert sharp("Эксперт РА понизил рейтинг с ruA- до ruBBB")                               # две ступени
    assert sharp("НКР снизило рейтинг компании до BB+.ru")                                   # ниже BBB-
    assert sharp("АКРА понизило рейтинг до ВВ- (кириллицей)")
    assert not sharp("АКРА подтвердило рейтинг BB+, прогноз понижен до негативного")
    assert not sharp("Эксперт РА отозвал рейтинг")
    assert not scout.is_sharp_downgrade({"type": "court", "text": "понизили до BB"})
    hint = scout.plain_hint({"type": "rating", "text": "понизили с A до BBB"})
    assert tg_notifier.SHARP_MARK in hint and "продать" in hint
    high, low = scout.plain_hint({"type": "default", "text": "просрочка"}, 90.0), scout.plain_hint({"type": "default", "text": "x"}, 20.0)
    assert tg_notifier.DEFAULT_MARK in high and "продать" in high and "ждать выплат" in low
    for text in (high, low, hint):
        assert "прочита" not in text and "посмотр" not in text.lower()


def test_buy_and_short_signals_carry_stop_and_10k_size(monkeypatch):
    import moex_client
    import trades
    import tg_notifier
    import div_rally
    import imoex_rebalance
    monkeypatch.setattr(moex_client, "get_lot_info", lambda *a, **k: {"lot": 10.0, "step": 0.01})
    buy = trades.safety_lines(250.0, 1, "stock", secid="TEST")
    assert buy[0].startswith("💵 На 10 тыс. ₽: 40 шт.") and buy[1] == "🛡 Стоп-заявка: 237,5 ₽ (исполнить не ниже 235,12)"
    short = trades.safety_lines(250.0, -1, "stock", secid="TEST")
    assert short[1] == "🛡 Стоп-заявка: 262,5 ₽ (исполнить не выше 265,12)"
    assert trades.experiment_quantity(5920.5, 1) == 2 and trades.experiment_quantity(50000, 1) == 1
    monkeypatch.setattr(moex_client, "get_lot_info", lambda *a, **k: {"lot": None, "step": None})
    assert "проверьте лот" in trades.safety_lines(250.0, 1, "stock", secid="TEST")[0]
    assert "% номинала" in trades.safety_lines(80.0, 1, "bond", secid="RU000OFZ")[1]
    # Карточка идеи рынка в Telegram
    card = tg_notifier.format_idea_message({"action": "🔴 ШОРТ", "name": "Тест", "source_type": "market_idea",
                                            "entry_price": 100.0, "secid": "TEST", "reason": "Почему."})
    assert "🛡 Стоп-заявка: 105 ₽ (исполнить не выше 106,05)" in card
    assert "Стоп-заявка" not in tg_notifier.format_idea_message({"action": "⚠️ Внимание", "name": "Обл", "source_type": "portfolio_alert", "entry_price": 70.0})
    # Ралли и индекс
    c = {"secid": "LKOH", "sell_day": "2026-12-01", "amount": 400.0}
    assert "🛡 Стоп-заявка: 5624 ₽" in div_rally._buy_text(c, "ЛУКОЙЛ", 5920.0) and "2 шт." in div_rally._buy_text(c, "ЛУКОЙЛ", 5920.0)
    assert "на 5% ниже" in div_rally._buy_text(c, "ЛУКОЙЛ", None)
    rv = {"sell": "2026-12-18", "cover": "2026-12-25", "E": "2026-12-19"}
    assert "🛡 Стоп-заявка: 95 ₽ (исполнить не ниже 94,05)" in imoex_rebalance._buy_text("TEST", "Тест", rv, 100.0)
    assert "🛡 Стоп-заявка: 105 ₽ (исполнить не выше 106,05)" in imoex_rebalance._short_text("TEST", "Тест", rv, 100.0)
    assert "на 5% выше" in imoex_rebalance._short_text("TEST", "Тест", rv)


def test_disclosure_default_silent_for_defaulted_or_held_bonds(monkeypatch):
    import sqlite3
    from datetime import datetime, timezone
    import disclosure_feed as df
    import tg_notifier
    now = datetime.now(timezone.utc).isoformat()
    with db.get_conn() as c:
        for isin, price in (("RU000DEF0001", 2.12), ("RU000DEF0002", 90.0), ("RU000DEF0003", 70.0)):
            c.execute("INSERT OR REPLACE INTO portfolio (isin, name, sec_type, quantity, currency, secid, live_price) "
                      "VALUES (?, ?, 'bond', 1, 'RUB', ?, ?)", (isin, "Обл " + isin[-1], isin, price))
    db.add_held_bond("RU000DEF0003")
    with sqlite3.connect(db.raw_news_path()) as c:
        c.executescript(df._SCHEMA)
        c.execute("UPDATE disclosures SET tg_sent=1 WHERE tg_sent=0")   # чужие тесты не мешают
        for mid, isin in ((9601, "RU000DEF0001"), (9602, "RU000DEF0002"), (9603, "RU000DEF0003")):
            c.execute("INSERT INTO disclosures (msg_id, published, org, inn, title, url, secid, interest, holding, tg_kind, first_seen_at) "
                      "VALUES (?, ?, 'АО \"Тест\"', ?, 'Неисполнение обязательств', 'u', ?, 1, 1, 'неисполнение обязательств', ?)",
                      (mid, now, str(mid), isin, now))
    sent: list = []
    monkeypatch.setattr(_app_mod, "TG_DAILY_DIGEST_ENABLED", True)
    monkeypatch.setattr(tg_notifier, "send_telegram_text", lambda text, **kw: sent.append(text) or True)
    monkeypatch.setattr(tg_notifier, "queue_text", lambda text: sent.append(text) or True)
    monkeypatch.setattr(df, "_plain", lambda *a: "Не заплатили купон по выпуску БО-02.\n👉 Проверьте позицию.")
    assert df.send_telegram() == 1 and len(sent) == 1
    assert "Обл 2" in sent[0] and "продать" in sent[0] and "Проверьте" not in sent[0]
    with sqlite3.connect(db.raw_news_path()) as c:
        assert dict(c.execute("SELECT msg_id, tg_sent FROM disclosures WHERE msg_id IN (9601, 9603)").fetchall()) == {9601: 4, 9603: 4}


def test_sold_on_peak_alert_removes_position():
    """«Продал» на тревоге «Присмотреться к продаже на пике» убирает бумагу из портфеля (раньше — только прятал карточку)."""
    with db.get_conn() as c:
        c.execute("INSERT OR REPLACE INTO portfolio (isin, name, sec_type, quantity, currency, value_rub) "
                  "VALUES ('RU000PEAK001', 'Пик ао', 'stock', 10, 'RUB', 1000)")
    idea = db.save_idea("RU000PEAK001", "📈 Присмотреться к продаже на пике", "1–2 недели", None, "рост",
                        source_type="portfolio_alert", isin="RU000PEAK001", sec_type="stock", signal_type="stock_peak")
    assert db.record_decision(idea, "accepted")["portfolio_changed"] == {"operation": "sold", "isin": "RU000PEAK001"}
    with db.get_conn() as c:
        assert c.execute("SELECT 1 FROM portfolio WHERE isin = 'RU000PEAK001'").fetchone() is None
    # «Наблюдать» — не продажа: позиция остаётся
    with db.get_conn() as c:
        c.execute("INSERT OR REPLACE INTO portfolio (isin, name, sec_type, quantity, currency, value_rub) "
                  "VALUES ('RU000PEAK002', 'Пад ао', 'stock', 10, 'RUB', 1000)")
    watch = db.save_idea("RU000PEAK002", "👀 Наблюдать", "", None, "падение", source_type="portfolio_alert",
                         isin="RU000PEAK002", sec_type="stock", signal_type="stock_drop_watch")
    assert db.record_decision(watch, "accepted")["portfolio_changed"] is None


def test_detective_legacy_ack_does_not_sell_but_explicit_sale_does():
    def held(isin):
        db.save_portfolio([{"isin": isin, "name": "Тест эмитент", "sec_type": "bond", "quantity": 10,
                            "currency": "RUB", "value_rub": 1000.0}])

    held("DETACK0001")
    legacy = db.save_idea("DETACK0001", "🔴 Продать", "1–2 недели", None, "детектив", source_type="portfolio_alert",
                          isin="DETACK0001", name="Тест эмитент", sec_type="bond", signal_type="issuer_news")
    legacy_result = db.record_decision(legacy, "accepted")
    assert legacy_result["portfolio_changed"] is None
    assert any(p["isin"] == "DETACK0001" for p in db.get_portfolio())
    headers = {**auth_headers(), "Content-Type": "application/json"}
    explicit_response = client.post(f"/api/ideas/{legacy}/decision", headers=headers,
                                    json={"decision": "accepted", "sold_confirmed": True})
    explicit_result = explicit_response.json()
    assert explicit_response.status_code == 200
    assert explicit_result["portfolio_changed"] == {"operation": "sold", "isin": "DETACK0001"}
    assert not any(p["isin"] == "DETACK0001" for p in db.get_portfolio())
    duplicate = client.post(f"/api/ideas/{legacy}/decision", headers=headers,
                            json={"decision": "accepted", "sold_confirmed": True}).json()
    assert duplicate["already_decided"] is True and duplicate["portfolio_changed"] is None

    held("DETACK0002")
    explicit = db.save_idea("DETACK0002", "🔴 Продать", "1–2 недели", None, "детектив", source_type="portfolio_alert",
                            isin="DETACK0002", name="Тест эмитент", sec_type="bond", signal_type="issuer_news")
    result = db.record_decision(explicit, "accepted", sold_confirmed=True)
    assert result["portfolio_changed"] == {"operation": "sold", "isin": "DETACK0002"}
    assert not any(p["isin"] == "DETACK0002" for p in db.get_portfolio())
    again = db.record_decision(explicit, "accepted", sold_confirmed=True)
    assert again["already_decided"] and again["portfolio_changed"] is None


def test_confirmed_sale_without_current_holding_is_still_consumed():
    idea = db.save_idea("DETACK0003", "🔴 Продать", "1–2 недели", None, "детектив", source_type="portfolio_alert",
                        isin="DETACK0003", name="Тест эмитент", sec_type="bond", signal_type="issuer_news")
    first = db.record_decision(idea, "accepted", sold_confirmed=True)
    assert first["portfolio_changed"] is None and first["already_decided"] is False
    db.save_portfolio([{"isin": "DETACK0003", "name": "Тест эмитент", "sec_type": "bond", "quantity": 10,
                        "currency": "RUB", "value_rub": 1000.0}])
    retry = db.record_decision(idea, "accepted", sold_confirmed=True)
    assert retry["already_decided"] is True
    assert any(p["isin"] == "DETACK0003" for p in db.get_portfolio())


def test_detective_sell_card_uses_explicit_sale_payload():
    idea = db.save_idea("DETUI00001", "🔴 Продать", "1–2 недели", None, "детектив", source_type="portfolio_alert",
                        isin="DETUI00001", name="Тест эмитент", sec_type="bond", signal_type="issuer_news")
    html = client.get("/", headers=auth_headers()).text
    assert f"makeDecision({idea}, 'accepted', this, true)" in html
    assert "✅ Продал" in html and "✕ Оставить" in html


def test_unconfirmed_closed_trade_remains_visible(monkeypatch):
    trade_id = db.open_trade({"idea_id": None, "isin": "EXITWAIT001", "secid": "EXITWAIT001", "sec_type": "stock",
                              "name": "Выход не подтверждён", "direction": 1, "entry_price": 100.0,
                              "benchmark": "IMOEX", "bench_entry": 3000.0, "quantity": 1.0, "basis": "manual"})
    assert db.close_trade(trade_id, 102.0, 3000.0)
    db.set_trade_fields(trade_id, exit_basis="assumed")
    html = client.get("/", headers=auth_headers()).text
    assert "Выход не подтверждён" in html
    assert f"tradeAct({trade_id}, 'not-sold'" in html


def test_empty_bond_pick_explains_why_it_has_no_rows(monkeypatch):
    import app as app_module
    monkeypatch.setattr(app_module.bond_swap, "merged_view", lambda **kwargs: {
        "rows": [], "fx_cash_lines": [], "note": "Нет подходящих бумаг по правилам сегодня."
    })
    html = client.get("/", headers=auth_headers()).text
    assert 'id="bond-pick"' in html and "Нет подходящих бумаг по правилам сегодня." in html


def test_stage0_audit_fixes(monkeypatch):
    """Находки аудита 12.11: неплатёж — главное событие карточки, мелочи текста."""
    from datetime import date
    import moex_client
    import scout
    import tg_notifier
    import trades
    portfolio = [
        {"isin": "H1", "name": "ВУШ 1Р4", "sec_type": "bond", "value_rub": 3000, "live_price": 77.5, "ytm": 48.0},
        {"isin": "H2", "name": "ВУШ 1Р5", "sec_type": "bond", "value_rub": 5000, "live_price": 90.0},
    ]
    # Консилиум 12.11 №1: дефолтный выпуск пропускаем, остальные выпуски эмитента проверяем
    assert [b["isin"] for b in scout.issuers(portfolio, {"H1"})["ВУШ"]["bonds"]] == ["H2"]
    assert scout.watch_queue(portfolio, {}, date.today(), {"H1"}) == []   # H2 не в стрессе — общая очередь
    entry = {"bonds": [portfolio[1]]}
    card = scout._card(entry, "critical", "", [
        {"date": "2026-11-10", "type": "court", "text": "Иск банка"},
        {"date": "2026-11-11", "type": "default", "text": "Просрочка купона"},
    ])
    assert tg_notifier.tg_allowed({**card, "source_type": "portfolio_alert"})   # неплатёж не потерялся за судом
    sharp = lambda text: scout.is_sharp_downgrade({"type": "rating", "text": text})  # noqa: E731
    assert not sharp("АКРА снизило прогноз по рейтингу ruBB+ до негативного")
    assert scout._ratings_in("понизил до BBB–") == ["BBB-"]
    monkeypatch.setattr(moex_client, "get_lot_info", lambda *a, **k: {"lot": None, "step": None})
    line = trades.safety_lines(250.0, 1, "stock", secid="TEST")[0]
    assert line.endswith("; проверьте лот)") and "  " not in line
    sell = {"action": "🔴 ПРОДАТЬ", "name": "Тест", "source_type": "market_idea", "entry_price": 100.0, "secid": "TEST"}
    assert "Стоп-заявка" not in tg_notifier.format_idea_message(sell)


def test_scout_default_not_hidden_by_earlier_court_card():
    import scout
    isin = "RU000CARD001"
    since = "2000-01-01"
    db.save_idea(isin, scout.ACTION_CRITICAL, "", None, "Суд. Что делать: срочных действий обычно не нужно.",
                 source_type="portfolio_alert", isin=isin, signal_type="issuer_news")
    court = {"isin": isin, "action": scout.ACTION_CRITICAL, "reason": "Другой суд."}
    default = {"isin": isin, "action": scout.ACTION_CRITICAL, "reason": "Что это значит: компания не платит вовремя."}
    assert scout._already_carded(court, since) and not scout._already_carded(default, since)
    db.save_idea(isin, scout.ACTION_CRITICAL, "", None, default["reason"], source_type="portfolio_alert",
                 isin=isin, signal_type="issuer_news")
    assert scout._already_carded(default, since)
    offer = db.save_idea("RU000OFFR001", "📅 Оферта", "", None, "оферта", source_type="portfolio_alert",
                         isin="RU000OFFR001", sec_type="bond", signal_type="bond_offer")
    assert db.record_decision(offer, "rejected")["held_muted"] is None



def test_calendar_pages_through_months(monkeypatch):
    """Сайт 12.11: календарь листается по месяцам; другие месяцы — по расписанию биржи, один расчёт на день."""
    import app as app_module
    from datetime import datetime
    today = datetime.now(app_module._LOCAL_TZ).date()
    nxt = app_module._shift_month(today.year, today.month, 1)
    calls: list[set[str]] = []

    def fake_cashflows(items, months):
        calls.append(set(months))
        return {"flows": [
            {"isin": "CAL0000001", "name": "Тест календарь", "pay_date": f"{nxt}-15", "coupon_rub": 100.0, "amort_rub": 0.0},
            {"isin": "CAL0000001", "name": "Тест календарь", "pay_date": f"{nxt}-15", "coupon_rub": 0.0, "amort_rub": 1000.0},
        ]}

    monkeypatch.setattr(app_module, "calculate_cashflows", fake_cashflows)
    db.set_state("calendar_schedule", None)
    db.save_portfolio([{"isin": "CAL0000001", "name": "Тест календарь", "sec_type": "bond", "quantity": 1,
                        "currency": "RUB", "value_rub": 1000.0}])
    r = client.get(f"/api/calendar?month={nxt}", headers=auth_headers())
    assert r.status_code == 200
    data = r.json()
    assert data["coupons"] == 100.0 and data["amort"] == 1000.0 and not data["is_current"]
    day = next(d for d in data["days"] if d and d["date"] == f"{nxt}-15")
    assert day["flows"] == [{"name": "Тест календарь", "coupon_rub": 100.0, "amort_rub": 1000.0}]  # купон и погашение — одна строка
    assert data["prev"] == f"{today:%Y-%m}"
    client.get(f"/api/calendar?month={app_module._shift_month(today.year, today.month, 2)}", headers=auth_headers())
    assert len(calls) == 1  # расписание биржи считается один раз
    assert client.get("/api/calendar?month=1999-01", headers=auth_headers()).status_code == 400


def test_upload_button_turns_red_when_report_is_old():
    """Кнопка «Загрузить отчёт ВТБ» краснеет, если отчёту больше 14 дней."""
    from datetime import date, timedelta
    db.set_state("account", {"cash_rub": 0, "report_date": (date.today() - timedelta(days=20)).isoformat()})
    assert 'class="btn btn-primary is-stale"' in client.get("/", headers=auth_headers()).text
    db.set_state("account", {"cash_rub": 0, "report_date": (date.today() - timedelta(days=2)).isoformat()})
    html = client.get("/", headers=auth_headers()).text
    assert 'id="btn-upload" class="btn btn-primary" ' in html


def test_short_entry_price_accepts_comma():
    """Цена шорта с телефона: «290,5»."""
    db.save_shorts([{"isin": "SHORTCOMMA1", "name": "Тест шорт запятая", "quantity": 1, "report_price": 300.0}])
    r = client.post("/api/shorts/SHORTCOMMA1/entry", headers={**auth_headers(), "Content-Type": "application/json"},
                    json={"entry_price": "290,5"})
    assert r.status_code == 200
    assert next(s for s in db.get_shorts() if s["isin"] == "SHORTCOMMA1")["entry_price"] == 290.5
    db.save_shorts([])


# --- Консилиум по живым сигналам (2026-11-12): №2–6, 8–10 ---


def _imoex_offline(monkeypatch, sent):
    import imoex_rebalance as ir
    monkeypatch.setattr(ir, "send_telegram_text", lambda t: sent.append(t) or True)
    notes: list[str] = []
    monkeypatch.setattr(ir, "_note", lambda t: notes.append(t) or True)      # «ℹ️» — только в журнал
    monkeypatch.setattr(ir, "notes", notes, raising=False)
    monkeypatch.setattr(ir, "fetch_calendar", lambda: [])
    monkeypatch.setattr(ir, "get_index_constituents", lambda idx: [])
    monkeypatch.setattr(ir, "moex_articles", lambda client: [])
    monkeypatch.setattr(ir, "interfax_articles", lambda day, client: [])
    monkeypatch.setattr(ir, "_last_price", lambda s: 100.0)
    monkeypatch.setattr("moex_client.get_lot_info", lambda *a, **k: {"lot": 1, "step": 0.01})
    return ir


def test_imoex_late_cover_survives_next_quarter(monkeypatch):
    """№2: откуп шорта, не ушедший в день E+5, напоминается и после смены квартала; пересмотр не удаляется."""
    from datetime import date
    sent: list[str] = []
    ir = _imoex_offline(monkeypatch, sent)
    pos = {"secid": "OLDX", "name": "Старый", "type": "exc", "entry": "2026-12-04", "exit": "2026-12-25"}
    db.set_state(ir.STATE_KEY, {"reviews": {"2026-12-18": {"E": "2026-12-18", "include": [], "exclude": ["OLDX"],
                                                          "articles": {}, "positions": {"exc:OLDX": pos}}}})
    db.save_shorts([{"isin": "OLDX", "secid": "OLDX", "name": "Старый", "quantity": -1, "report_price": 100.0}])
    assert ir.review_for(date(2026, 12, 28), [])["E"] > "2027"   # текущим стал мартовский пересмотр
    ir.run(date(2026, 12, 28))
    assert any("ОТКУПИТЬ шорт Старый" in t and "вовремя не ушёл" in t for t in sent)
    assert db.get_state(ir.STATE_KEY)["reviews"]["2026-12-18"]["positions"]["exc:OLDX"]["closed"]
    sent.clear()
    ir.run(date(2026, 12, 29))
    assert not any("Старый" in t for t in sent)
    # Пересмотр старше полугода с незакрытой позицией не удаляется (сообщение не ушло)
    monkeypatch.setattr(ir, "send_telegram_text", lambda t: False)
    db.set_state(ir.STATE_KEY, {"reviews": {"2026-06-19": {"E": "2026-06-19", "include": [], "exclude": [],
                                                          "articles": {}, "positions": {"exc:OLDX": dict(pos)}}}})
    ir.run(date(2027, 1, 11))
    assert "2026-06-19" in db.get_state(ir.STATE_KEY)["reviews"]
    db.set_state(ir.STATE_KEY, None)


def test_imoex_short_skips_dividend_and_evening_entry(monkeypatch):
    """№3: отсечка в сроке шорта — шорт не предлагаем; №5: после 18:00 МСК вход не шлём."""
    from datetime import date, datetime as real_dt
    import div_rally
    sent: list[str] = []
    ir = _imoex_offline(monkeypatch, sent)
    day = date(2026, 12, 4)  # D декабрьского пересмотра (E 18.12, окно — за 2 недели)
    rv = ir.review_for(day, [])
    assert rv["D"] == day.isoformat()
    clock = {"h": 19}

    class FakeDT(real_dt):
        @classmethod
        def now(cls, tz=None):
            return real_dt(2026, 12, 4, clock["h"], 5, tzinfo=tz)
    monkeypatch.setattr(ir, "datetime", FakeDT)
    divs = {"DIVX": [{"record_date": "2026-12-15", "amount": 12.5}], "NODV": [], "BADX": None}
    monkeypatch.setattr(div_rally, "fetch_dividends", lambda s: divs[s])
    db.set_state(ir.STATE_KEY, {"reviews": {rv["E"]: {**rv, "include": ["NEWA"], "exclude": ["DIVX", "NODV", "BADX"],
                                                      "articles": {}, "positions": {}, "names": {}}}})
    r = ir.run(day)
    assert r["buys"] == r["shorts"] == 0 and not sent                      # вечер: вход завтра
    clock["h"] = 11
    r = ir.run(day)
    pos = db.get_state(ir.STATE_KEY)["reviews"][rv["E"]]["positions"]
    assert r["buys"] == 1 and r["shorts"] == 1 and "exc:NODV" in pos
    assert pos["exc:DIVX"]["skipped"] == "dividend" and pos["exc:DIVX"]["closed"]
    assert any("DIVX" in t and "12.5 ₽" in t and "шорт не предлагаю" in t for t in ir.notes)
    assert not any("шорт не предлагаю" in t for t in sent)
    assert "exc:BADX" not in pos and any("BADX" in e for e in r["errors"])   # сайт не открылся — попробуем позже
    # Последний день входа (E−3), сайт так и не открылся — один раз говорим, что шорта не будет
    last = ir.previous_trading_day(ir.previous_trading_day(ir.previous_trading_day(date.fromisoformat(rv["E"]))))
    ir.run(last)
    pos = db.get_state(ir.STATE_KEY)["reviews"][rv["E"]]["positions"]
    assert pos["exc:BADX"]["skipped"] == "no_dividend_check" and any("BADX" in t and "пропускаю" in t for t in ir.notes) and not any("ℹ️" in t for t in sent)
    db.set_state(ir.STATE_KEY, None)


def test_imoex_calendar_fallback_and_flash_checks(monkeypatch):
    """№6: запасная третья пятница не встаёт рядом с официальной датой; №8: «false» строкой и пустая дата."""
    from datetime import date
    import agent_brain
    import imoex_rebalance as ir
    rv = ir.review_for(date(2027, 1, 10), [(date(2027, 3, 12), date(2027, 3, 26))])
    assert rv["E"] == "2027-03-26"
    monkeypatch.setattr(agent_brain, "_call_llm_json", lambda *a, **k: {"imoex_review": "false", "include": ["NEWA"]})
    assert ir.extract("т", {}, {"NEWA": "Новая"})["imoex_review"] is False
    sent: list[str] = []
    monkeypatch.setattr(ir, "send_telegram_text", lambda t: sent.append(t) or True)
    monkeypatch.setattr(ir, "_note", lambda t: sent.append("NOTE " + t) or True)
    monkeypatch.setattr(ir, "article_text", lambda a, c: "т")
    monkeypatch.setattr(ir, "extract", lambda *a: {"imoex_review": True, "effective_date": None, "include": ["NEWA"],
                                                    "exclude": [], "dropped": []})
    rec = {"articles": {}, "include": [], "exclude": [], "names": {}}
    a = {"id": "moex:1", "url": "https://www.moex.com/n1", "title": "т"}
    assert ir._use_article(a, rec, date(2027, 3, 19), {}, {}, None, date(2027, 2, 27), {"errors": []}) == 0
    assert rec["include"] == [] and rec["articles"]["moex:1"]["no_date"] and "проверьте вручную" in sent[0] and sent[0].startswith("NOTE")
    # «ℹ️» в Telegram не шлём, но «сказано» сохраняется — не копится и не повторяется
    assert not [t for t in sent if not t.startswith("NOTE")]


def test_imoex_year_guessed_by_model_is_fixed(monkeypatch):
    """Этап 7: «с 20 марта» без года, Flash поставил прошлый год — новость не теряется; названный год не трогаем."""
    from datetime import date
    import imoex_rebalance as ir
    assert ir.fix_year(date(2025, 3, 20), date(2026, 3, 20)) == date(2026, 3, 20)
    assert ir.fix_year(date(2027, 12, 19), date(2026, 12, 18)) == date(2026, 12, 19)
    assert ir.fix_year(date(2024, 2, 29), date(2026, 3, 1)) in (date(2024, 2, 29),)  # 29.02 нет в 2025–2027
    page = {"text": "Мосбиржа с 20 марта включит акции «Ленты»"}
    monkeypatch.setattr(ir, "article_text", lambda a, c: page["text"])
    monkeypatch.setattr(ir, "extract", lambda *a: {"imoex_review": True, "effective_date": "2025-03-20",
                                                    "include": ["LENT"], "exclude": [], "dropped": []})
    a = {"id": "moex:2", "url": "u", "title": "т"}
    rec = {"articles": {}, "include": [], "exclude": [], "names": {}}
    assert ir._use_article(a, rec, date(2026, 3, 20), {}, {"LENT": "Лента"}, None, date(2026, 2, 27), {"errors": []}) == 1
    assert rec["include"] == ["LENT"]
    page["text"] = "С 20 марта 2025 года в индекс включены акции «Ленты»"  # прошлый пересмотр — не берём
    rec = {"articles": {}, "include": [], "exclude": [], "names": {}}
    assert ir._use_article(a, rec, date(2026, 3, 20), {}, {"LENT": "Лента"}, None, date(2026, 2, 27), {"errors": []}) == 0


def test_div_rally_moved_record_date_and_unsent_warning(monkeypatch):
    """№4: сдвиг реестра — новый день продажи; предупреждение, которое не ушло, повторяется."""
    import div_rally
    from datetime import date
    out = {"ok": True}
    sent: list[str] = []
    monkeypatch.setattr(div_rally, "send_telegram_text", lambda t: (sent.append(t) or True) if out["ok"] else False)
    monkeypatch.setattr(div_rally, "get_index_constituents", lambda idx: [{"secid": "LKOH", "name": "Лукойл"}])
    page = {"rows": [{"announced": "2026-11-01", "record_date": "2026-12-09", "amount": 535.0}]}
    monkeypatch.setattr(div_rally, "fetch_dividends", lambda s: [dict(r) for r in page["rows"]])
    monkeypatch.setattr(div_rally, "_last_price", lambda s: 7000.0)
    monkeypatch.setattr(div_rally.time, "sleep", lambda s: None)
    monkeypatch.setattr("moex_client.get_lot_info", lambda *a, **k: {"lot": 1, "step": 0.5})
    db.set_state(div_rally.STATE_KEY, None)
    assert div_rally.run(date(2026, 11, 11))["buys"] == 1
    db.save_portfolio([{"isin": "RU0009024277", "secid": "LKOH", "name": "Лукойл", "sec_type": "stock",
                        "quantity": 1, "currency": "RUR", "value_rub": 7000.0}])
    page["rows"] = [{"announced": "2026-11-01", "record_date": "2026-12-03", "amount": 535.0}]
    out["ok"] = False
    assert div_rally.run(date(2026, 11, 12))["warnings"] == 0          # не ушло — дату не меняем
    p = db.get_state(div_rally.STATE_KEY)["positions"]["LKOH:2026-12-09"]
    assert p["sell_day"] == "2026-12-08" and not p.get("warned")
    out["ok"] = True
    assert div_rally.run(date(2026, 11, 13))["warnings"] == 1
    p = db.get_state(div_rally.STATE_KEY)["positions"]["LKOH:2026-12-09"]
    assert p["record_date"] == "2026-12-03" and p["sell_day"] == "2026-12-02" and "02.12.2026" in sent[-1]
    # Дальняя выплата (через полгода) — не сдвиг, а отмена этой: предупреждение «проверьте»
    page["rows"] = [{"announced": "2026-11-01", "record_date": "2027-06-20", "amount": 300.0}]
    out["ok"] = False
    div_rally.run(date(2026, 11, 16))
    assert not db.get_state(div_rally.STATE_KEY)["positions"]["LKOH:2026-12-09"].get("warned")
    out["ok"] = True
    assert div_rally.run(date(2026, 11, 17))["warnings"] == 1 and "больше не показан" in sent[-1]
    db.set_state(div_rally.STATE_KEY, None)


def test_daily_digest_partial_failure_no_duplicates(monkeypatch):
    """№10: из сводки дня, ушедшей частично, повторяется только недошедшее."""
    import tg_notifier
    monkeypatch.setattr(tg_notifier, "TG_MESSAGE_LIMIT", 20)  # каждый блок — отдельное сообщение
    db.set_state(tg_notifier.QUEUE_KEY, [{"at": "x", "text": "очередь один"}, {"at": "y", "text": "очередь два"}])
    calls: list[str] = []
    monkeypatch.setattr(tg_notifier, "send_telegram_text", lambda t, **kw: calls.append(t) or "два" not in t)
    ok, went = tg_notifier.send_daily([])
    assert not ok and went == [] and len(calls) == 2
    assert [q["text"] for q in db.get_state(tg_notifier.QUEUE_KEY)] == ["очередь два"]
    db.set_state(tg_notifier.QUEUE_KEY, [])


def test_scout_drops_assignment_misread_as_downgrade():
    """13.11: «присвоил рейтинг облигациям … ruA-» — не понижение; настоящее понижение и прочие флаги остаются."""
    import scout
    assert scout._not_a_downgrade({"type": "downgrade", "text": "«Эксперт РА» присвоил кредитный рейтинг облигациям ПАО «ИЭК ХОЛДИНГ» серии 001P-06 на уровне ruA-."})
    assert not scout._not_a_downgrade({"type": "downgrade", "text": "«Эксперт РА» понизил кредитный рейтинг ООО «Биннофарм Групп» до уровня ruA- и снял статус «под наблюдением»."})
    assert not scout._not_a_downgrade({"type": "downgrade", "text": "АКРА подтвердило рейтинг, прогноз изменён на негативный"})
    assert not scout._not_a_downgrade({"type": "nonpayment", "text": "присвоил статус технического дефолта"})
    assert not scout._not_a_downgrade({"type": "downgrade", "text": "Рейтинг подтверждён на уровне ruBBB и отозван"})
    assert not scout._not_a_downgrade({"type": "downgrade", "text": "АКРА подтвердило рейтинг и снизило прогноз"})


def test_nightly_backup_includes_raw_news_db_with_same_retention(monkeypatch, tmp_path):
    """Ночная копия берёт и agent_news_raw.db (раскрытия, сырые новости); старые копии — тот же срок хранения."""
    import sqlite3
    import app as app_module
    import cloud_backup
    monkeypatch.setattr(cloud_backup, "upload_latest", lambda p: None)
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "source.db")
    db.init_db()
    assert db.save_raw_news([{"source": "Тест-копия", "title": "Заголовок", "link": "https://x/backup",
                              "description": "текст"}]) in (0, 1)
    monkeypatch.setattr(app_module, "BACKUP_DIR", tmp_path)
    monkeypatch.setattr(app_module, "BACKUPS_KEEP", 2)
    for d in ("20200101", "20200102", "20200103"):
        (tmp_path / f"agent_news_raw-{d}.db").write_bytes(b"old")
        (tmp_path / f"agent-{d}.db").write_bytes(b"old")
    app_module._backup_db_job()
    raw_copies = sorted(p.name for p in tmp_path.glob("agent_news_raw-*.db"))
    main_copies = sorted(p.name for p in tmp_path.glob("agent-*.db"))
    assert len(raw_copies) == 2 and len(main_copies) == 2           # срок хранения общий
    assert "agent_news_raw-20200101.db" not in raw_copies
    newest = tmp_path / raw_copies[-1]
    with sqlite3.connect(newest) as conn:
        assert conn.execute("SELECT COUNT(*) FROM news_raw WHERE source='Тест-копия'").fetchone()[0] == 1
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "sent_ideas" not in tables                               # копия — файл новостей, а не основной базы


def test_nightly_failed_integrity_keeps_good_main_and_skips_cloud(monkeypatch, tmp_path):
    import sqlite3
    import app as app_module
    import cloud_backup
    import db

    live = tmp_path / "live.db"
    copies = tmp_path / "copies"
    copies.mkdir()
    stamp = app_module.datetime.now(app_module._LOCAL_TZ).strftime("%Y%m%d")
    final = copies / f"agent-{stamp}.db"
    with sqlite3.connect(final) as conn:
        conn.execute("CREATE TABLE saved (id)")
    previous = final.read_bytes()
    live.write_bytes(b"broken sqlite file")
    monkeypatch.setattr(db, "DB_PATH", live)
    monkeypatch.setattr(app_module, "BACKUP_DIR", copies)
    uploaded = []
    logged = []
    monkeypatch.setattr(cloud_backup, "upload_latest", uploaded.append)
    monkeypatch.setattr(db, "log_task", lambda *row: logged.append(row))
    app_module._logged("daily_backup", app_module._backup_db_job)()
    assert not uploaded
    assert logged and logged[0][:2] == ("daily_backup", False)
    assert list(copies.iterdir()) == [final]
    assert final.read_bytes() == previous


def test_nightly_good_main_goes_to_cloud_if_raw_fails(monkeypatch, tmp_path):
    import sqlite3
    import app as app_module
    import cloud_backup
    import db

    live = tmp_path / "live.db"
    with sqlite3.connect(live) as conn:
        conn.execute("CREATE TABLE saved (id)")
    monkeypatch.setattr(db, "DB_PATH", live)
    monkeypatch.setattr(app_module, "BACKUP_DIR", tmp_path / "copies")

    def raw_failed(dest):
        raise OSError("raw failed")

    uploaded = []
    logged = []
    monkeypatch.setattr(db, "backup_raw_news_to", raw_failed)
    monkeypatch.setattr(cloud_backup, "upload_latest", uploaded.append)
    monkeypatch.setattr(db, "log_task", lambda *row: logged.append(row))
    app_module._logged("daily_backup", app_module._backup_db_job)()
    assert logged == [("daily_backup", False, "OSError: raw failed")]
    (copy,) = uploaded
    with sqlite3.connect(copy) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert conn.execute("SELECT COUNT(*) FROM saved").fetchone() == (0,)

    rotated = []

    def rotate_failed(directory, family, keep):
        rotated.append(family)
        if family == "agent":
            raise OSError("gzip failed")

    def upload_after_rotation(path):
        assert rotated == ["agent", "agent_news_raw", "agent_pit"]
        assert path.is_file()
        uploaded.append(path)

    monkeypatch.setattr(db, "rotate_backups", rotate_failed)
    monkeypatch.setattr(cloud_backup, "upload_latest", upload_after_rotation)
    app_module._logged("daily_backup", app_module._backup_db_job)()
    assert rotated == ["agent", "agent_news_raw", "agent_pit"]
    assert logged[-1][:2] == ("daily_backup", False)
    assert "raw failed" in logged[-1][2] and "gzip failed" in logged[-1][2]
    assert uploaded == [copy, copy]


def test_nightly_cloud_error_has_separate_task_log(monkeypatch, tmp_path):
    import app as app_module
    import cloud_backup

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "source.db")
    db.init_db()
    monkeypatch.setattr(app_module, "BACKUP_DIR", tmp_path / "copies")
    monkeypatch.setattr(db, "backup_raw_news_to", lambda _: False)
    monkeypatch.setattr(cloud_backup, "upload_latest", lambda _: "error")
    logged = []
    monkeypatch.setattr(db, "log_task", lambda *row: logged.append(row))

    app_module._logged("daily_backup", app_module._backup_db_job)()

    assert [row[:2] for row in logged] == [("cloud_backup", False), ("daily_backup", True)]


def test_nightly_pit_cloud_upload_runs_and_isolates_failure(monkeypatch, tmp_path):
    import app as app_module
    import cloud_backup
    import pit_store

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "source.db")
    db.init_db()
    pit_store.log_decision("bond_pick_bought", subject_isin="RU000A10DOSS", db_path=tmp_path / "source.db")
    monkeypatch.setattr(app_module, "BACKUP_DIR", tmp_path / "copies")
    monkeypatch.setattr(db, "backup_raw_news_to", lambda _: False)
    monkeypatch.setattr(cloud_backup, "upload_latest", lambda _: "ok")
    pit_uploads = []
    monkeypatch.setattr(cloud_backup, "upload_pit", lambda p: pit_uploads.append(p.name) or "error")
    logged = []
    monkeypatch.setattr(db, "log_task", lambda *row: logged.append(row))

    app_module._logged("daily_backup", app_module._backup_db_job)()

    assert len(pit_uploads) == 1 and pit_uploads[0].startswith("agent_pit-")
    assert [row[:2] for row in logged] == [("cloud_backup", True), ("cloud_backup_pit", False), ("daily_backup", True)]


def test_startup_sequence_isolates_job_error(monkeypatch):
    import app as app_module

    called = []
    logs = []

    def pit_bootstrap():
        called.append("pit")
        raise RuntimeError("не удалось")

    monkeypatch.setattr(app_module, "_maybe_run_startup_chain", lambda: called.append("agent"))
    monkeypatch.setattr(app_module.pit_store, "bootstrap_from_live", pit_bootstrap)
    monkeypatch.setattr(app_module.ratings, "refresh", lambda: called.append("ratings"))
    monkeypatch.setattr(app_module.benefit_book, "site_view", lambda: None)
    monkeypatch.setattr(app_module.benefit_book, "refresh", lambda: called.append("book"))
    monkeypatch.setattr(app_module.db, "log_task", lambda *row: logs.append(row))
    app_module._startup_sequence()
    assert called == ["pit", "agent", "ratings", "book"]
    assert logs == [("pit_bootstrap_startup", False, "RuntimeError: не удалось"), ("benefit_book_startup", True)]


def test_lifespan_starts_scheduler_and_background_jobs_without_waiting(monkeypatch):
    import asyncio
    import app as app_module
    import knowledge

    events = []

    class BackgroundThread:
        def __init__(self, *, target, daemon):
            assert daemon
            self.target = target

        def start(self):
            events.append(self.target)

    monkeypatch.setattr(app_module.threading, "Thread", BackgroundThread)
    monkeypatch.setattr(app_module.db, "init_db", lambda *args: None)
    monkeypatch.setattr(app_module.fns_debt, "load_seed_if_empty", lambda: None)
    monkeypatch.setattr(knowledge, "import_knowledge_if_present", lambda: None)
    monkeypatch.setattr(app_module, "_cleanup_old_uploads", lambda: None)
    monkeypatch.setattr(app_module.scheduler, "start", lambda: events.append("scheduler"))
    monkeypatch.setattr(app_module.scheduler, "shutdown", lambda **kwargs: events.append("shutdown"))
    monkeypatch.setattr(app_module, "_logged", lambda task, fn, **kw: fn)
    monkeypatch.setenv("LLM_BALANCES_ENABLED", "1")
    monkeypatch.setenv("ROUTERAI_MCP_TOKEN", "rmcp_test_token")

    async def run():
        async with app_module.lifespan(app_module.app):
            events.append("ready")

    asyncio.run(run())
    assert events == [
        "scheduler", app_module._startup_sequence,
        app_module.llm_balances.refresh_if_due, app_module.llm_balances.remind_routerai_token,
        "ready", "shutdown",
    ]


def test_raw_news_backup_skips_missing_file(tmp_path):
    assert db.backup_raw_news_to(tmp_path / "x.db", tmp_path / "нет.db") is False
    assert not (tmp_path / "x.db").exists()


def test_default_risk_daily_job_is_scheduled(monkeypatch):
    """Задача риска дефолта есть в расписании и передаёт доски TQCB+TQOB в default_risk.refresh; сбой не роняет."""
    import app as app_module
    import default_risk
    assert app_module.scheduler.get_job("default_risk_daily") is not None
    seen = {}
    monkeypatch.setattr(app_module, "fetch_board", lambda board: [{"BOARDID": board, "SECID": board}])
    monkeypatch.setattr(default_risk, "refresh", lambda rows: seen.update(rows=rows) or {"status": "ok"})
    app_module._default_risk_job()
    assert [r["BOARDID"] for r in seen["rows"]] == ["TQCB", "TQOB"]
    failures = []
    monkeypatch.setattr(app_module.db, "log_task", lambda task, ok, text="": failures.append((task, ok, text)))
    monkeypatch.setattr(app_module, "fetch_board", lambda board: 1 / 0)
    app_module._logged("default_risk_daily", app_module._default_risk_job)()
    assert len(failures) == 1 and failures[0][0:2] == ("default_risk_daily", False)
    flushed = []
    monkeypatch.setattr(app_module, "_send_unsent_to_telegram", lambda: flushed.append(True) or True)
    monkeypatch.setattr(app_module, "fetch_board", lambda board: [])
    monkeypatch.setattr(default_risk, "refresh", lambda rows: {"status": "no_board"})
    app_module._logged("default_risk_daily", app_module._default_risk_job)()
    assert len(failures) == 2 and "нет данных TQCB" in failures[1][2]
    assert flushed == [True]


def test_quiet_window_uses_calendar_utils(monkeypatch, capsys):
    """Тихий режим выходных в _default_risk_job и _refresh_dashboard_market видит calendar_utils."""
    from datetime import date
    import app as app_module
    import calendar_utils
    import default_risk

    # 1. _default_risk_job пропускает загрузку досок в неторговый день при свежем кэше, но шлёт Telegram.
    flushed = []
    monkeypatch.setattr(calendar_utils, "today_msk", lambda: date(2026, 12, 20))
    monkeypatch.setattr(calendar_utils, "is_settlement_day", lambda d: False)
    monkeypatch.setattr(default_risk, "load_state", lambda: {"date": "2026-12-18", "failed": False})
    monkeypatch.setattr(app_module, "fetch_board", lambda board: (_ for _ in ()).throw(AssertionError("must skip")))
    monkeypatch.setattr(app_module, "_send_unsent_to_telegram", lambda: flushed.append(True) or True)
    app_module._default_risk_job()
    assert flushed == [True]

    # 2. _refresh_dashboard_market ставит TTL 6 ч в тихое окно и не падает на NameError.
    seen_ttl = []
    monkeypatch.setattr(app_module, "_site_key_rate", lambda *a, **k: None)
    monkeypatch.setattr(app_module.bybit_balance, "enabled", lambda: False)
    monkeypatch.setattr(app_module.db, "get_portfolio", lambda: [])
    monkeypatch.setitem(app_module._moex_index_cache, "value", 0.5)
    monkeypatch.setattr(
        app_module,
        "_get_cached_moex_index_change",
        lambda max_age_seconds=900: seen_ttl.append(max_age_seconds),
    )
    app_module._refresh_dashboard_market()
    out = capsys.readouterr().out
    assert "background moex index update failed" not in out
    assert seen_ttl == [6 * 3600]



def test_stop_line_is_separate_short_line_after_quantity(monkeypatch):
    import moex_client
    import trades
    import div_rally
    monkeypatch.setattr(moex_client, "get_lot_info", lambda *a, **k: {"lot": 1.0, "step": 0.01})
    lines = trades.safety_lines(290.78, 1, "stock", secid="TEST")
    assert lines[1] == "🛡 Стоп-заявка: 276,24 ₽ (исполнить не ниже 273,48)"        # пример пользователя
    monkeypatch.setattr(moex_client, "get_lot_info", lambda *a, **k: {"lot": 1.0, "step": 0.05})
    assert trades.safety_lines(290.78, 1, "stock", secid="TEST")[1] == "🛡 Стоп-заявка: 276,25 ₽ (исполнить не ниже 273,5)"
    # Telegram: строка со штуками, сразу за ней стоп-заявка; длинной истории нет
    text = div_rally._buy_text({"secid": "TEST", "sell_day": "2026-12-01", "amount": 10.0}, "Тест", 290.78)
    rows = text.splitlines()
    i = next(n for n, r in enumerate(rows) if r.startswith("💵 На 10 тыс. ₽"))
    assert rows[i + 1].startswith("🛡 Стоп-заявка: 276,25")
    assert "история" not in text and "2019" not in text
    assert div_rally._safety("TEST", None) == ["🛡 Стоп-заявка: на 5% ниже цены покупки (исполнить на 1% ниже)."]


def test_site_card_shows_stop_line_as_own_paragraph(monkeypatch):
    from fastapi.testclient import TestClient
    import app as app_module
    import db
    monkeypatch.setattr(app_module, "auth_dependency", lambda request: None)
    reason = ("Дивиденд объявлен. История 2019–2026: +1,6% за сделку. Продать до гэпа.\n"
              "💵 На 10 тыс. ₽: 34 шт. (≈9 900 ₽)\n🛡 Стоп-заявка: 276,24 ₽ (исполнить не ниже 273,48)")
    db.save_idea("TEST", "🟢 КУПИТЬ (дивидендное ралли)", "до даты", "цель", reason, source_type="market_idea",
                 entry_price=290.78, name="Тест", sec_type="stock", secid="TEST", signal_type="div_rally", direction=1)
    html = TestClient(app_module.app).get("/").text
    assert 'class="idea-safety"' in html and "🛡 Стоп-заявка: 276,24 ₽ (исполнить не ниже 273,48)" in html
    assert "История 2019–2026" in html          # длинное объяснение остаётся на сайте


def test_portfolio_filter_has_one_risk_chip_with_distinct_bond_count(monkeypatch):
    import re
    from fastapi.testclient import TestClient
    import app as app_module
    import db
    monkeypatch.setattr(app_module, "auth_dependency", lambda request: None)
    mk = lambda low=None, risk=None, swap=None: {"low": low, "swap": swap, "risk": risk}  # noqa: E731
    marks = {"rows": {"B1": mk(low="ниже A−", risk={"code": "double", "reason": "причина 1"}),   # две метки — одна бумага
                      "B2": mk(low="ниже A−"), "B3": mk(risk={"code": "high_premium", "reason": "причина 3"})},
             "risk_rows": {"B1": {"tier": 1, "order": 1, "why": ""}, "B3": {"tier": 2, "order": 2, "why": ""}},
             "swap_n": 0, "low_n": 2, "risk_n": 2}
    monkeypatch.setattr(app_module, "_bond_marks", lambda *a, **k: marks)
    items = [{"isin": i, "name": f"Бумага {i}", "sec_type": "bond", "quantity": 1, "currency": "RUB", "report_price": 99.0,
              "value_rub": 990.0, "secid": i} for i in ("B1", "B2", "B3", "B4", "B5")]
    db.save_portfolio(items)
    db.update_live_prices([{"isin": "B5", "live_price": 70.0}, {"isin": "B4", "live_price": 99.0}])
    html = TestClient(app_module.app).get("/").text
    pb_block = html.split('id="portfolio-block"', 1)[1].split("</section>", 1)[0]
    chips = re.findall(r'data-filter="(\w+)"', pb_block)
    assert chips == ["all", "stock", "bond"]
    assert "Риск (" not in pb_block and "Ниже 80%</button>" not in pb_block and "Ниже A−</button>" not in pb_block and "Риск дефолта</button>" not in pb_block
    assert "причина 1" in pb_block and "причина 3" in pb_block          # маленькие метки у строк остались


def test_risk_ranks_rules_and_order():
    from datetime import datetime, timezone
    import app as app_module
    now = datetime.now(timezone.utc)
    fresh = now.isoformat()
    bond = lambda isin, name, price: {"isin": isin, "name": name, "sec_type": "bond", "live_price": price}  # noqa: E731
    pf = [bond("OFZ", "ОФЗ 26240", 51.0), bond("AAA", "Газпром нефть", 64.0), bond("BBBP", "Бумага BBB+", 101.0),
          bond("NOR", "Без рейтинга дефолт", 2.07), bond("DBL", "Двойной", 90.0), bond("HP", "Высокая", 90.0),
          bond("HP2", "Высокая 2", 90.0), bond("JNK", "Рейтинг B", 95.0), bond("BBB75", "BBB дёшево", 75.0),
          bond("NR86", "Без рейтинга", 86.0), bond("HELD", "Холд", 90.0),
          bond("DWN", "Понижен до BBB", 99.0), bond("DWNA", "Понижен до A", 99.0),
          {"isin": "STK", "name": "Акция", "sec_type": "stock", "live_price": 5.0}]
    row = lambda r: {"rating": r, "updated_at": fresh}  # noqa: E731
    ratings = {"OFZ": row(None), "AAA": row("AAA"), "BBBP": row("BBB+"), "NOR": row(None), "JNK": row("B"),
               "BBB75": row("BBB"), "NR86": row(None), "DWN": row("BBB"), "DWNA": row("A"), "DBL": row("BB"), "HP": row("BBB"), "HP2": row("BBB")}
    mk = lambda low=None, risk=None: {"low": low, "swap": None, "risk": risk}  # noqa: E731
    rows = {"BBBP": mk(low="ниже A−"), "NOR": mk(low="без рейтинга"), "JNK": mk(low="ниже A−"),
            "BBB75": mk(low="ниже A−"), "NR86": mk(low="без рейтинга"), "DWN": mk(low="ниже A−"), "HELD": mk(low="без рейтинга"),
            "DBL": mk(low="ниже A−", risk={"code": "double", "premium": 8.0}),
            "HP": mk(risk={"code": "high_premium", "premium": 11.0}),
            "HP2": mk(risk={"code": "high_premium", "premium": 14.0})}
    out = app_module._risk_ranks(pf, rows, ratings, now, is_defaulted=lambda i: False, held={"HELD"},
                                 downgrades={"dwn": "2026-11-16", "DWNA": "2026-11-16", "AAA": "2026-11-16"})
    assert [i for i, _ in sorted(out.items(), key=lambda kv: kv[1]["order"])] == \
        ["DBL", "HP2", "HP", "DWN", "JNK", "BBB75"]
    assert [out[i]["tier"] for i in ("DBL", "HP2", "HP", "DWN", "JNK", "BBB75")] == [1, 2, 2, 3, 4, 5]
    assert "DWNA" not in out                     # понижен, но остался A− и выше — не риск
    assert "NR86" not in out                     # одно лишь «без рейтинга» — не риск (консилиум 16.11.2026)
    assert all(i not in out for i in ("OFZ", "AAA", "BBBP", "NOR", "HELD", "STK"))
    # признанный дефолтом — тоже вне списка
    assert "DBL" not in app_module._risk_ranks(pf, rows, ratings, now, is_defaulted=lambda i: i == "DBL", held=set(), downgrades={})


def test_index_curve_without_privacy_button(monkeypatch):
    # 18.11: кривая IMOEX в шапке (из кэша, страница биржу не ждёт)
    import index_curve
    from datetime import datetime, timezone
    bars = [{"trade_date": f"2026-11-{d:02d}", "close": 2400.0 + d} for d in range(1, 18)]
    day_bars = [
        {"begin": "2026-11-16 10:00", "close": 2410.0},
        {"begin": "2026-11-17 10:00", "close": 2415.0},
        {"begin": "2026-11-17 10:10", "close": 2418.5},
    ]
    assert index_curve.refresh(
        datetime(2026, 11, 17, 12, tzinfo=timezone.utc),
        fetch=lambda start: bars,
        fetch_day=lambda start: day_bars,
    )
    # пустой ответ биржи прежнюю кривую не затирает
    assert not index_curve.refresh(fetch=lambda start: [])
    pts = index_curve.site_points(datetime(2026, 11, 17, 12, 5, tzinfo=timezone.utc))
    assert pts[0] == ["2026-11-01", 2401.0] and len(pts) == 17
    dpts = index_curve.site_day_points()
    assert dpts == [["2026-11-17 10:00", 2415.0], ["2026-11-17 10:10", 2418.5]]
    html = client.get("/", headers=auth_headers()).text
    assert 'id="index-spark"' in html and 'id="imoex-data"' in html and 'id="imoex-day-data"' in html
    assert '"2026-11-17"' in html and '"2026-11-17 10:10"' in html
    assert 'data-years="1d"' in html and '1 д' in html and 'за день' in html
    assert 'data-years="1m"' in html and '1 мес' in html and 'за 1 мес' in html
    assert 'Object.prototype.hasOwnProperty.call(SPARK_LABELS' in html
    assert 'data-years="1"' in html and 'data-years="2"' in html and 'data-years="5"' in html
    assert "btn-privacy" not in html and "togglePrivacy" not in html
    # без данных кривой нет
    db.set_state(index_curve.STATE_KEY, {})
    html = client.get("/", headers=auth_headers()).text
    assert 'id="index-spark"' not in html and "btn-privacy" not in html


def test_balances_are_private_on_initial_render(monkeypatch, tmp_path):
    import app
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "balances.db")
    db.init_db()
    for acc, kind in [("b", "broker"), ("i", "iis3")]:
        db.upsert_account(dict(account_id=acc, account_type=kind, report_date="2026-12-16", cash_rub=2500))
    monkeypatch.setattr(app.bybit_balance, "site_view", lambda: {
        "amount": 77.25, "breakdown": {"investment": "13", "unified": "64.25"}, "funding": []})
    html = client.get("/", headers=auth_headers()).text
    assert "autemn-privacy" not in html and "btn-privacy" not in html
    assert html.count('class="balance" tabindex="0"') == 5
    for label in ("Всего на счёте, рубли", "БС, рубли", "ИИС-3, рубли", "Карта Bybit, доллары"):
        assert f'aria-label="{label}"><span aria-hidden="true">' in html
    assert 'aria-label="Bybit, USDT" data-hint="Торговый счёт 64.25' in html
    assert 'title="Торговый счёт' not in html
    assert '.balance>span' in html and 'filter:blur(' in html
    assert "all('#equity .acc-val .balance')" in html
    assert "all('.bybit-mini .balance')" in html
    assert 'for (const item of revealed)' in html


def test_frontend_small_fixes():
    from markupsafe import escape

    dangerous = "RU'X&A\"<b>"
    db.save_shorts([{"isin": dangerous, "name": "Шорт тест", "quantity": -1, "report_price": 200.0}])
    try:
        html = client.get("/", headers=auth_headers()).text

        # 1.1: ISIN шорта — в data-isin (экранирован), JS берёт значение из dataset;
        # апостроф/кавычка в ISIN больше не ломают атрибут
        assert f'data-isin="{escape(dangerous)}"' in html
        assert "setShortEntry(this.dataset.isin" in html
        assert "setShortEntry('" not in html

        assert 'id="target-line"' not in html
    finally:
        db.save_shorts([])


def test_index_curve_refreshes_only_when_stale(monkeypatch):
    import index_curve
    from datetime import datetime, timezone
    started: list[int] = []
    monkeypatch.delenv("AUTEMN_OFFLINE", raising=False)
    monkeypatch.setattr(index_curve.threading, "Thread", lambda target, daemon: type("T", (), {"start": lambda self: started.append(1)})())
    db.set_state(index_curve.STATE_KEY, {"fetched_at": "2026-11-17T12:00:00+00:00", "points": [["2026-11-17", 1.0]]})
    index_curve.site_points(datetime(2026, 11, 17, 12, 10, tzinfo=timezone.utc))
    assert started == []
    try:
        index_curve.site_points(datetime(2026, 11, 17, 12, 30, tzinfo=timezone.utc))
        assert started == [1]
    finally:
        if index_curve._LOCK.locked():
            index_curve._LOCK.release()


def test_index_curve_extras_refresh_warm_and_render(monkeypatch):
    import index_curve
    from datetime import datetime, timezone

    now = datetime(2026, 12, 25, 10, tzinfo=timezone.utc)
    imoex_bars = [{"trade_date": f"2026-12-{d:02d}", "close": 2100.0 + d} for d in range(15, 25)]
    rgbi_bars = [{"trade_date": f"2026-12-{d:02d}", "close": 107.0 + d * 0.1} for d in range(15, 25)]
    rvi_bars = [{"trade_date": f"2026-12-{d:02d}", "close": 30.0 + d * 0.2} for d in range(15, 24)]
    rvi_day = [{"begin": "2026-12-23 10:00", "close": 32.1}, {"begin": "2026-12-23 10:10", "close": 32.4}]

    for idx in index_curve.SERIES:
        db.set_state(index_curve.state_key(idx), {})

    assert index_curve.refresh(now, fetch=lambda start: imoex_bars)
    assert index_curve.refresh(now, fetch=lambda start: rgbi_bars, index="RGBI")
    assert index_curve.refresh(now, fetch=lambda start: rvi_bars, fetch_day=lambda start: rvi_day, index="RVI")

    assert db.get_state("index_curve:RGBI")["points"][-1] == ["2026-12-24", 109.4]
    assert db.get_state("index_curve:RVI")["points"][-1] == ["2026-12-23", 34.6]
    extras = index_curve.site_extra_curves()
    assert set(extras) == {"RGBI", "RVI"}
    assert len(extras["RGBI"]["points"]) == 10
    assert extras["RVI"]["day_points"] == [["2026-12-23 10:00", 32.1], ["2026-12-23 10:10", 32.4]]

    html = client.get("/", headers=auth_headers()).text
    assert 'id="extra-curves-data"' in html
    assert 'id="spark-rgbi"' not in html and 'id="spark-rvi"' not in html
    assert '"RGBI"' in html and '"RVI"' in html

    # Без IMOEX весь блок графика по-прежнему скрыт, даже если RGBI/RVI есть в кэше
    db.set_state(index_curve.STATE_KEY, {})
    html_empty = client.get("/", headers=auth_headers()).text
    assert 'id="index-spark"' not in html_empty

    # refresh_all изолирует ошибку одного индекса от остальных
    calls: list[str] = []

    def fake_refresh(now=None, *, index="IMOEX", **kw):
        calls.append(index)
        if index == "RGBI":
            raise RuntimeError("boom")
        return True

    monkeypatch.setattr(index_curve, "refresh", fake_refresh)
    assert index_curve.refresh_all(now) == {"IMOEX": True, "RGBI": False, "RVI": True}
    assert calls == ["IMOEX", "RGBI", "RVI"]

    # ensure_extras_warmed: молчит при AUTEMN_OFFLINE=1, иначе догружает только отсутствующие индексы
    db.set_state("index_curve:RGBI", {"points": [["2026-12-23", 107.0], ["2026-12-24", 107.5]]})
    db.set_state("index_curve:RVI", {})
    warmed: list[str] = []
    monkeypatch.setattr(index_curve, "refresh", lambda now=None, *, index="IMOEX", **kw: warmed.append(index) or True)
    monkeypatch.setenv("AUTEMN_OFFLINE", "1")
    assert index_curve.ensure_extras_warmed(now) is False
    assert warmed == []
    monkeypatch.delenv("AUTEMN_OFFLINE", raising=False)
    assert index_curve.ensure_extras_warmed(now) is True
    assert warmed == ["RVI"]


def test_legacy_vacation_state_has_no_controls_jobs_or_delivery_effect(monkeypatch):
    import tg_notifier

    pending = {"text": "Старая сводка"}
    db.set_state("vacation_until", "2099-12-31")
    db.set_state("vacation_return_pending", pending)
    db.set_state("task_runs", {"vacation_return": {"status": "retry"}})
    db.log_task("vacation_return", False, pending["text"])
    db.log_task("daily_backup", False, "Проверка копии")

    page = client.get("/", headers=auth_headers())
    assert page.status_code == 200
    assert 'id="btn-vacation"' not in page.text and 'id="vacation-dialog"' not in page.text
    assert pending["text"] not in page.text
    for path in ("/api/vacation", "/api/vacation/end"):
        assert client.post(path, headers=auth_headers(), json={}).status_code == 404
    assert _app_mod.scheduler.get_job("vacation_return") is None
    graph = client.get("/api/system-graph", headers=auth_headers()).json()
    assert all(node["id"] != "vacation" for node in graph["nodes"])
    assert [row["task"] for row in _app_mod._task_failures_view()] == ["Резервная копия"]
    assert any(row["task"] == "vacation_return" for row in db.get_task_failures())

    monkeypatch.setenv("AUTEMN_TG_DRY", "1")
    assert tg_notifier.send_telegram_result("Обычный сигнал")["status"] == "dry_run"
    assert db.get_state("vacation_return_pending") == pending


def test_llm_market_ideas_off_by_default_but_formal_signals_work(monkeypatch):
    import agent_brain
    monkeypatch.delenv("LLM_MARKET_IDEAS_ENABLED", raising=False)
    monkeypatch.setenv("FORMAL_PRICE_SIGNALS_ENABLED", "1")
    monkeypatch.setattr(agent_brain, "_llm_available", lambda *args: True)
    monkeypatch.setattr(agent_brain.db, "get_recent_tickers", lambda days=30: [])
    monkeypatch.setattr(agent_brain.db, "get_portfolio", lambda: [])
    monkeypatch.setattr(agent_brain.db, "get_open_signal_keys", lambda: set())
    monkeypatch.setattr(agent_brain.db, "get_state", lambda k, *a: None)
    monkeypatch.setattr(agent_brain, "fetch_market_movers", lambda: {})
    monkeypatch.setattr(agent_brain, "fetch_russian_market_news", lambda limit=35: [])
    monkeypatch.setattr(agent_brain, "analyze_geopolitical_context", lambda: {})
    calls = []
    monkeypatch.setattr(agent_brain, "_call_llm_json", lambda *a, **k: calls.append(1) or [])
    monkeypatch.setattr(agent_brain, "_validate_ideas", lambda ideas, p, m: ideas)
    monkeypatch.setattr(agent_brain, "_rule_based_market_ideas", lambda movers: [
        {"ticker_or_isin": "SBER", "signal_type": "div_rally", "reason": "r", "action": "КУПИТЬ"}])
    monkeypatch.setattr(agent_brain, "_generate_shadow_hypotheses", lambda **k: [])
    saved = []
    monkeypatch.setattr(agent_brain, "_save_all", lambda ideas, source: saved.extend(ideas) or ideas)
    agent_brain.generate_market_ideas()
    assert calls == []
    assert [i["signal_type"] for i in saved] == ["div_rally"]
    monkeypatch.setenv("LLM_MARKET_IDEAS_ENABLED", "1")
    agent_brain.generate_market_ideas()
    assert calls == [1]


def test_market_breaker_keeps_formal_and_llm_ideas_in_quiet_review(monkeypatch):
    import agent_brain as brain
    import learning

    monkeypatch.setenv("LLM_MARKET_IDEAS_ENABLED", "1")
    monkeypatch.setenv("FORMAL_PRICE_SIGNALS_ENABLED", "1")
    monkeypatch.setattr(brain, "_llm_available", lambda: True)
    monkeypatch.setattr(brain.db, "get_recent_tickers", lambda **kwargs: [])
    monkeypatch.setattr(brain.db, "get_portfolio", lambda: [])
    monkeypatch.setattr(brain.db, "get_open_signal_keys", lambda: set())
    monkeypatch.setattr(brain.db, "get_state", lambda key: None)
    monkeypatch.setattr(brain.db, "set_state", lambda *args: None)
    monkeypatch.setattr(brain, "fetch_market_movers", lambda: {})
    monkeypatch.setattr(brain, "fetch_russian_market_news", lambda **kwargs: [])
    monkeypatch.setattr(brain, "analyze_geopolitical_context", lambda: {})
    monkeypatch.setattr(brain, "_build_market_prompt", lambda *args: "")
    monkeypatch.setattr(brain, "_generate_shadow_hypotheses", lambda **kwargs: [])
    monkeypatch.setattr(brain, "_call_llm_json", lambda *args, **kwargs: [
        {"ticker_or_isin": "SBER", "action": "КУПИТЬ", "probability": 0.99},
    ])
    monkeypatch.setattr(brain, "_rule_based_market_ideas", lambda movers: [
        {"ticker_or_isin": "LKOH", "signal_type": "stock_dip_buy"},
        {"ticker_or_isin": "ROSN", "signal_type": "stock_spike_short"},
    ])
    passes = []

    def breaker(signal):
        passes.append(signal)
        return {"paused": signal in {"stock_dip_buy", "llm_market"}}

    def validate(ideas, *args):
        if any(i["signal_type"] == "stock_dip_buy" for i in ideas):
            assert "stock_dip_buy" in passes
        return ideas

    monkeypatch.setattr(brain, "_validate_ideas", validate)
    monkeypatch.setattr(brain, "_second_check", lambda *args: (_ for _ in ()).throw(AssertionError("проверка на паузе")))
    monkeypatch.setattr(learning, "breaker_status", breaker)
    monkeypatch.setattr(learning, "signal_status", lambda signal: learning.STATUS_WORKS)
    monkeypatch.setattr(learning, "evidence_text", lambda signal: "")
    saved = {}
    monkeypatch.setattr(brain, "_save_all", lambda ideas, source: saved.setdefault(source, ideas))
    assert [i["signal_type"] for i in brain.generate_market_ideas()] == ["stock_spike_short"]
    assert {i["signal_type"] for i in saved["shadow_hypothesis"]} == {"stock_dip_buy", "llm_market"}


def test_formal_price_signals_disabled_by_default(monkeypatch):
    import agent_brain as brain

    monkeypatch.delenv("FORMAL_PRICE_SIGNALS_ENABLED", raising=False)
    monkeypatch.delenv("LLM_MARKET_IDEAS_ENABLED", raising=False)
    monkeypatch.setattr(brain, "_llm_available", lambda *args: False)
    monkeypatch.setattr(brain.db, "get_recent_tickers", lambda **kwargs: [])
    monkeypatch.setattr(brain.db, "get_portfolio", lambda: [])
    monkeypatch.setattr(brain.db, "get_open_signal_keys", lambda: set())
    monkeypatch.setattr(brain.db, "get_state", lambda *a: None)
    monkeypatch.setattr(brain, "fetch_market_movers", lambda: {})
    monkeypatch.setattr(brain, "fetch_russian_market_news", lambda **kwargs: [])
    monkeypatch.setattr(brain, "analyze_geopolitical_context", lambda: {})
    monkeypatch.setattr(
        brain, "_rule_based_market_ideas",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("rule-based signals should stay off")),
    )
    monkeypatch.setattr(
        brain, "_generate_shadow_hypotheses",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("shadow price hypotheses should stay off")),
    )
    monkeypatch.setattr(brain, "_save_all", lambda ideas, source: ideas)
    assert brain.formal_price_signals_enabled() is False
    assert brain.generate_market_ideas() == []


def test_imoex_rebalance_paused_logs_shadow_and_keeps_exits(monkeypatch):
    from datetime import date, datetime as real_dt
    import div_rally
    import learning
    import trades
    sent: list[str] = []
    ir = _imoex_offline(monkeypatch, sent)
    day = date(2026, 12, 4)
    rv = ir.review_for(day, [])

    class FakeDT(real_dt):
        @classmethod
        def now(cls, tz=None):
            return real_dt(2026, 12, 4, 11, 5, tzinfo=tz)

    monkeypatch.setattr(ir, "datetime", FakeDT)
    monkeypatch.setattr(div_rally, "fetch_dividends", lambda s: [])
    assumed_calls: list[int] = []
    monkeypatch.setattr(trades, "assume_from_signal", lambda *a, **k: assumed_calls.append(1))
    monkeypatch.setattr(learning, "breaker_status", lambda sig: {"paused": True, "reason": "4 подряд хуже индекса", "live_n": 8})

    db.hide_all_ideas()
    with db.get_conn() as c:
        c.execute("DELETE FROM sent_ideas WHERE ticker_or_isin IN ('NEWA', 'OUTA')")
    # Старая открытая позиция на выход (exit <= today) продолжает работать, новые входы на паузе
    old_pos = {"secid": "OLDZ", "name": "СтарыйВыход", "type": "inc", "entry": "2026-11-20", "exit": "2026-12-04"}
    db.set_state(ir.STATE_KEY, {"reviews": {rv["E"]: {
        **rv, "include": ["NEWA"], "exclude": ["OUTA"], "articles": {},
        "positions": {"inc:OLDZ": old_pos}, "names": {"NEWA": "Новая", "OUTA": "Выходящая"},
    }}})
    db.save_portfolio([{"isin": "OLDZ", "secid": "OLDZ", "name": "СтарыйВыход", "sec_type": "stock",
                        "quantity": 1, "currency": "RUR", "value_rub": 1000.0}])
    try:
        res = ir.run(day)
        assert res["buys"] == 0 and res["shorts"] == 0 and res["closes"] == 1
        assert assumed_calls == []
        assert len(sent) == 1 and "ПРОДАТЬ СтарыйВыход" in sent[0]
        pos = db.get_state(ir.STATE_KEY)["reviews"][rv["E"]]["positions"]
        assert pos["inc:NEWA"]["skipped"] == "paused" and pos["inc:NEWA"]["closed"] is True
        assert pos["exc:OUTA"]["skipped"] == "paused" and pos["exc:OUTA"]["closed"] is True
        with db.get_conn() as c:
            rows = c.execute(
                "SELECT ticker_or_isin, source_type, in_stats FROM sent_ideas WHERE ticker_or_isin IN ('NEWA', 'OUTA') ORDER BY ticker_or_isin"
            ).fetchall()
        assert [(r[0], r[1], r[2]) for r in rows] == [("NEWA", "shadow_hypothesis", 1), ("OUTA", "shadow_hypothesis", 1)]
    finally:
        db.set_state(ir.STATE_KEY, None)


def test_tg_daily_disabled_by_default():
    import app as app_module
    assert app_module.TG_DAILY_DIGEST_ENABLED is False
    assert app_module.scheduler.get_job("tg_daily") is None


def test_vtb_report_reminder_rules(monkeypatch):
    from datetime import date
    import app as app_module
    sent: list[str] = []
    monkeypatch.setattr(app_module, "send_telegram_text", lambda text, **kw: sent.append(text) or True)

    today = date(2026, 11, 25)  # среда
    prev_account = db.get_state("account")
    prev_rem = db.get_state(app_module.VTB_REMIND_STATE_KEY)
    try:
        # 1) Отчёт свежий (10 дней) -> молчим
        db.set_state("account", {"report_date": "2026-11-15"})
        db.set_state(app_module.VTB_REMIND_STATE_KEY, None)
        assert app_module._remind_stale_vtb_report(today) is False
        assert sent == []

        # 2) Отчёт устарел (14 дней), напоминаний не было -> одно сообщение
        db.set_state("account", {"report_date": "2026-11-11"})
        assert app_module._remind_stale_vtb_report(today) is True
        assert len(sent) == 1
        assert "Отчёт ВТБ не обновлялся 14 дн." in sent[0]
        assert db.get_state(app_module.VTB_REMIND_STATE_KEY) == {"report_date": "2026-11-11", "sent_at": "2026-11-25"}

        # 3) Повторный вызов в тот же день или через 13 дней -> не шлёт
        assert app_module._remind_stale_vtb_report(today) is False
        assert app_module._remind_stale_vtb_report(date(2026, 12, 8)) is False
        assert len(sent) == 1

        # 4) Через >= 14 дней после прошлого напоминания -> шлёт снова
        assert app_module._remind_stale_vtb_report(date(2026, 12, 9)) is True
        assert len(sent) == 2
        assert db.get_state(app_module.VTB_REMIND_STATE_KEY) == {"report_date": "2026-11-11", "sent_at": "2026-12-09"}

        # 5) Выходной день -> не шлёт
        db.set_state(app_module.VTB_REMIND_STATE_KEY, None)
        assert app_module._remind_stale_vtb_report(date(2026, 11, 28)) is False
        assert len(sent) == 2

        db.set_state(app_module.VTB_REMIND_STATE_KEY,
                     {"report_date": "2026-11-11", "sent_at": "2026-12-09"})
        db.set_state("account", {"report_date": "2026-11-24"})
        assert app_module._remind_stale_vtb_report(date(2026, 12, 10)) is True
        assert len(sent) == 3
    finally:
        db.set_state("account", prev_account)
        db.set_state(app_module.VTB_REMIND_STATE_KEY, prev_rem)


def test_index_renders_market_regime_and_paused_knowledge(monkeypatch):
    import app as app_module
    import calendar_utils as cu
    import learning
    prev_mr = db.get_state("market_regime")
    try:
        db.set_state("market_regime", {
            "regime": "bear", "date": cu.today_msk().isoformat(), "close": 2350.0, "sma50": 2450.0, "diff_pct": -4.08,
        })
        monkeypatch.setattr(learning, "knowledge_rows", lambda: [{
            "signal_type": "div_rally", "title": "Дивидендное ралли", "horizon_days": 19, "backtest": False,
            "train": None, "test": None, "live": {"n": 8, "hits": 2, "ties": 0, "mean_excess": -1.5, "std_excess": 1.0},
            "oos": {"n": 8, "hits": 2, "ties": 0, "mean_excess": -1.5, "std_excess": 1.0},
            "status": learning.STATUS_TESTING, "paused": True, "pause_reason": "4 подряд хуже индекса",
        }])
        html = client.get("/", headers=auth_headers()).text
        assert 'id="market-regime"' in html
        assert "Режим рынка: медвежий" in html
        assert 'id="learning"' not in html
        rows = learning.knowledge_rows()
        assert rows and rows[0]["paused"] is True and rows[0]["pause_reason"] == "4 подряд хуже индекса"

        # Неполный словарь market_regime (close/sma50/diff_pct = None) не роняет шаблон
        db.set_state("market_regime", {"regime": "bear", "close": None, "sma50": None, "diff_pct": None})
        assert client.get("/", headers=auth_headers()).status_code == 200
    finally:
        db.set_state("market_regime", prev_mr)


def test_disclosure_skips_dead_queue_when_daily_digest_disabled(monkeypatch):
    import sqlite3
    from datetime import datetime, timezone
    import app as app_module
    import disclosure_feed as df
    import tg_notifier

    assert app_module.TG_DAILY_DIGEST_ENABLED is False
    now = datetime.now(timezone.utc).isoformat()
    with df._conn() as c:
        c.execute("DELETE FROM disclosures")
        c.execute(
            "INSERT INTO disclosures (msg_id, published, org, inn, title, url, secid, interest, holding, tg_kind, tg_sent, first_seen_at) "
            "VALUES (9801, ?, 'ПАО \"Инфо\"', '9801', 'Дивиденды', 'u', 'INFO', 1, 1, 'дивиденды', 0, ?)",
            (now, now),
        )
        c.execute(
            "INSERT INTO disclosures (msg_id, published, org, inn, title, url, secid, interest, holding, tg_kind, tg_sent, first_seen_at) "
            "VALUES (9802, ?, 'ПАО \"Дефолт\"', '9802', 'Неисполнение обязательств', 'u', 'DEFL', 1, 1, 'неисполнение обязательств', 0, ?)",
            (now, now),
        )
    sent: list[str] = []
    queued: list[str] = []
    monkeypatch.setattr(tg_notifier, "send_telegram_text", lambda text, **kw: sent.append(text) or True)
    monkeypatch.setattr(tg_notifier, "queue_text", lambda text: queued.append(text) or True)
    monkeypatch.setattr(df, "_plain", lambda *a: "Факт.\n👉 Действие.")
    assert df.send_telegram() == 1
    assert queued == []
    assert len(sent) == 1 and "Дефолт" in sent[0]
    with sqlite3.connect(db.raw_news_path()) as c:
        assert dict(c.execute("SELECT msg_id, tg_sent FROM disclosures WHERE msg_id IN (9801, 9802)").fetchall()) == {
            9801: 2, 9802: 1,
        }


def test_tax_december_sends_directly_without_queue(monkeypatch):
    from datetime import date
    import tax_december
    import tg_notifier
    sent: list[str] = []
    monkeypatch.setattr(tax_december, "send_telegram_text", lambda text, **kw: sent.append(text) or True)
    monkeypatch.setattr(tax_december, "losers_since_new_year", lambda y: [])
    db.set_state(tax_december.STATE_KEY, None)
    db.set_state(tg_notifier.QUEUE_KEY, [])
    res = tax_december.run(date(2026, 12, 8))
    assert res["sent"] == ["first"] and len(sent) == 1
    assert (db.get_state(tg_notifier.QUEUE_KEY) or []) == []


def test_weekly_review_next_to_calendar_and_simplified_ui(monkeypatch):
    """Упрощённая шапка без Google Fonts, #weekly-review/#weekly-review-dialog/#learning/#risk и скрытых #trades."""
    import app as app_module
    monkeypatch.setattr(app_module.risk, "overview", lambda *a, **k: {
        "rows": [{"title": "Крупнейший эмитент", "value": "8.0%", "note": "Сбербанк: если не заплатит, теряете до 80 000 ₽", "level": "good"}],
        "level": "good",
        "label": "спокойно",
    })
    monkeypatch.setattr(app_module.target_portfolio, "site_line", lambda *a, **k: "Цель портфеля: всё в норме.")
    monkeypatch.setattr(app_module.db, "get_trades", lambda *a, **k: [])
    monkeypatch.setattr(app_module.shorts, "overview", lambda *a, **k: {"positions": [], "value_rub": 0.0, "fee_last": None, "fee_total": 0.0, "fee_day_estimate": 0.0})
    monkeypatch.setattr(app_module.assumed, "site_view", lambda *a, **k: {"waiting": 0, "nag": False, "last_lines": []})
    html = client.get("/", headers=auth_headers()).text
    assert "fonts.googleapis.com" not in html
    assert 'id="weekly-review"' not in html
    assert 'id="weekly-review-dialog"' not in html
    assert 'id="learning"' not in html
    assert 'id="risk"' not in html
    assert ".ring-focus" in html and ".ring-skew-line" not in html
    # «Календарь выплат» стоит в верхней .overview над «Составом портфеля» (пустые «Мои сделки» скрыты)
    cal_pos = html.index('id="calendar"')
    assert 'id="trades"' not in html
    pb_pos = html.index('id="portfolio-block"')
    issuer_pos = html.index('id="top-issuer-line"')
    assert 'class="portfolio-trades"' not in html
    assert "#portfolio-block:not(.collapsed)" not in html
    assert cal_pos < pb_pos < issuer_pos
    # При наличии открытой сделки «Мои сделки» появляются между верхней шапкой и «Составом портфеля»
    monkeypatch.setattr(app_module.db, "get_trades", lambda *a, **k: [
        {"id": 1, "status": "open", "basis": "manual", "exit_basis": None, "direction": 1,
         "sec_type": "stock", "name": "Тест", "isin": "SBER", "entry_price": 100.0,
         "price_now": 102.0, "quantity": 1, "amount_rub": 102.0, "result_pct": 2.0, "result_rub": 2.0,
         "market_pct": 1.0, "days_left": 5},
    ])
    monkeypatch.setattr(app_module.trades, "view", lambda t, *a, **k: t)
    html_with_trade = client.get("/", headers=auth_headers()).text
    assert html_with_trade.index('id="calendar"') < html_with_trade.index('id="trades"') < html_with_trade.index('id="portfolio-block"')
    assert "Крупнейший эмитент: 8.0%" in html
    assert '<h2 class="section-title">Куда вложить свободные деньги</h2>' not in html
    assert "💰 Куда вложить свободные деньги" not in html


def test_bond_sell_block_under_bond_pick_and_rotation_note(monkeypatch):
    import app as app_module
    from datetime import date
    import bond_picker as bp
    import bond_swap as bs

    monkeypatch.setattr(app_module, "auth_dependency", lambda request: None)
    monkeypatch.setattr(bp, "today_msk", lambda now=None: date(2026, 12, 4))
    db.save_portfolio([{"isin": "P1", "name": "Бумага P1", "sec_type": "bond", "quantity": 10, "currency": "RUB",
                        "report_price": 99.0, "value_rub": 9900.0, "secid": "P1"}])
    db.save_bond_picks([{
        "run_id": "p_rot", "kind": "pick", "isin": "B1", "secid": "B1", "name": "Лучшая",
        "emitter_id": "E1", "quantity": 10, "price_limit": 99.5, "cost_rub": 9950.0,
        "yield_pct": 18.0, "rating": "AA", "free_rub": 10000.0, "text": "",
        "details": {"kind": "corp", "no": 1},
    }])
    bs.save_view(date(2026, 12, 4), [],
                 [], "текст", {"free_rub": 10000.0},
                 rotation={"buys": 1, "unchecked_issuers": 3, "missing_positions": 2})
    html = client.get("/").text
    assert html.index('id="bond-pick"') < html.index('id="portfolio-block"')
    sell_block = html.split('account-group-title">Продать', 1)[1].split("</section>", 1)[0]
    pb_block = html.split('id="portfolio-block"', 1)[1].split("</section>", 1)[0]
    assert "Почему нет замен" in sell_block
    assert "Выгодных замен среди проверенных кандидатов не найдено." in sell_block
    assert "Ещё не проверены эмитенты-кандидаты: 3." in sell_block
    assert "Мало котировок по 2 позициям" in sell_block
    assert "Выгодных замен" not in pb_block and "эмитенты-кандидаты" not in pb_block


def test_index_handles_empty_idea_boards_and_an_empty_weekly_review(monkeypatch):
    import app as app_module

    monkeypatch.setattr(app_module, "_load_ideas", lambda: {"market": [], "alerts": []})
    review = {"week": "2026-11-30", "portfolio_facts": [], "market_facts": [], "dates": [], "facts": []}
    monkeypatch.setattr(app_module.weekly_review, "site_view", lambda: {
        "latest": review, "reviews": [review], "backlog": [],
    })
    page = client.get("/", headers=auth_headers())
    assert page.status_code == 200 and '<section class="boards">' not in page.text
    assert 'id="weekly-review"' not in page.text


def _upload_payload():
    """Минимальный валидный отчёт ВТБ для тестов загрузки."""
    return {
        "items": [{"isin": "RU000A0TEST1", "name": "Тест", "sec_type": "stock", "quantity": 5, "currency": "RUR",
                   "report_price": 100.0, "live_price": 100.0, "value_rub": 500.0}],
        "shorts": [], "short_fees": {}, "report_date": "2026-11-25", "total_value_rub": 500.0,
    }


def test_upload_progress_ui_and_upload_status_endpoint(monkeypatch, tmp_path):
    """C3: пульсирующая надпись, полоса прогресса и GET /api/upload-status до конца пересчёта."""
    import app as app_module

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "upload-progress.db")
    db.init_db()
    html = client.get("/", headers=auth_headers()).text
    assert "@keyframes pulse" in html
    assert ".toast.loading" in html
    assert 'id="upload-progress"' in html and 'id="upload-progress-bar"' in html
    feedback = html.split('id="action-feedback"', 1)[1].split('id="recalc-notice"', 1)[0]
    assert feedback.index('id="action-status"') < feedback.index('id="upload-progress"')
    assert 'recalcNotice.hidden = running;' in html
    for line in html.splitlines():
        if line.strip().startswith(('.toast {', '.upload-progress {')):
            assert 'margin-top: -' not in line
    assert "/api/upload-status" in html and "waitUploadRecalc" in html
    # Ответ теперь быстрый, цепочка в фоне: опрос до 5 минут и честное предупреждение вместо «✓» по таймауту
    assert "waitUploadRecalc(recalcId, timeoutMs = 300000)" in html
    assert "Отчёт ВТБ сохранён. Пересчитываю портфель" in html
    assert "Пересчёт завершился с ошибкой" in html
    assert ".toast.warning" in html

    # В покое пересчёт не идёт
    st = client.get("/api/upload-status", headers=auth_headers())
    assert st.status_code == 200
    assert st.json()["ok"] is True
    assert st.json()["recalculating"] is False
    missing = client.get("/api/upload-status", params={"recalc_id": "missing"}, headers=auth_headers()).json()
    assert missing["recalc_status"] == "unknown"

    # Пока занят BOND_SWAP_LOCK — recalculating=True
    with app_module.BOND_SWAP_LOCK:
        st_busy = client.get("/api/upload-status", headers=auth_headers())
        assert st_busy.status_code == 200
        assert st_busy.json()["recalculating"] is True
        assert st_busy.json()["bond_swap_busy"] is True


def test_upload_report_returns_before_full_chain_finishes(monkeypatch, tmp_path):
    """POST отвечает сразу, пока _run_full_chain висит в фоне; upload-status держит recalculating=True (carbon P2.1)."""
    import threading
    import time
    import app as app_module
    import bond_swap

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "upload-hang.db")
    db.init_db()
    monkeypatch.setattr(app_module, "BASE_DIR", tmp_path)
    monkeypatch.setattr(app_module, "parse_vtb_report", lambda path: _upload_payload())
    monkeypatch.setattr(app_module.assumed, "reconcile", lambda *a, **k: {})

    entered = threading.Event()
    release = threading.Event()

    def gated_chain(*a, **k):
        entered.set()
        release.wait(10)
        return {"cashflows": {}}

    monkeypatch.setattr(app_module, "_run_full_chain", gated_chain)
    monkeypatch.setattr(bond_swap, "run", lambda **kw: {"status": "ok"})

    started = time.monotonic()
    r = client.post("/api/upload-report", headers=auth_headers(),
                    files={"file": ("report.xlsx", b"dummy", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")})
    elapsed = time.monotonic() - started
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["recalculating"] is True
    assert body["recalc_status"] == "running"
    assert "cashflows" not in body  # ответ больше не несёт результат синхронной цепочки
    assert elapsed < 5, f"POST завис на {elapsed:.1f} с, а должен вернуться сразу"
    assert entered.wait(5)  # цепочка действительно стартовала в фоне
    # Цепочка ещё висит на release — recalculating=True
    assert client.get("/api/upload-status", headers=auth_headers()).json()["recalculating"] is True
    release.set()
    for _ in range(100):
        if not client.get("/api/upload-status", headers=auth_headers()).json()["recalculating"]:
            break
        time.sleep(0.05)
    assert client.get("/api/upload-status", headers=auth_headers()).json()["recalculating"] is False
    result = client.get("/api/upload-status", params={"recalc_id": body["recalc_id"]}, headers=auth_headers()).json()
    assert result["recalc_status"] == "succeeded"


@pytest.mark.parametrize("partial", [False, True])
def test_upload_full_chain_failure_still_runs_bond_swap(monkeypatch, tmp_path, partial):
    """Полный и частичный сбои цепочки видны браузеру, подбор всё равно запускается."""
    import threading
    import time
    import app as app_module
    import bond_swap

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "upload-fail.db")
    db.init_db()
    monkeypatch.setattr(app_module, "BASE_DIR", tmp_path)
    monkeypatch.setattr(app_module, "parse_vtb_report", lambda path: _upload_payload())
    monkeypatch.setattr(app_module.assumed, "reconcile", lambda *a, **k: {})
    def broken_chain():
        if partial:
            return {"problems": ["boom"]}
        raise RuntimeError("boom")

    monkeypatch.setattr(app_module, "_run_full_chain", broken_chain)

    swap_called = threading.Event()

    def fake_run(**kw):
        swap_called.set()
        return {"status": "ok"}

    monkeypatch.setattr(bond_swap, "run", fake_run)

    r = client.post("/api/upload-report", headers=auth_headers(),
                    files={"file": ("report.xlsx", b"dummy", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")})
    assert r.status_code == 200
    assert r.json()["ok"] is True and r.json()["recalculating"] is True
    assert swap_called.wait(5)  # bond_swap.run вызван даже после сбоя цепочки
    for _ in range(100):
        if not client.get("/api/upload-status", headers=auth_headers()).json()["recalculating"]:
            break
        time.sleep(0.05)
    assert client.get("/api/upload-status", headers=auth_headers()).json()["recalculating"] is False
    result = client.get("/api/upload-status", params={"recalc_id": r.json()["recalc_id"]}, headers=auth_headers()).json()
    assert result["recalc_status"] == "failed" and "boom" not in str(result)
    # в task_log записана неудача цепочки (портфель уже сохранён — загрузку не теряем)
    failures = db.get_task_failures(7)
    expected = "частично" if partial else "RuntimeError"
    assert any(f["task"] == "upload_recalc" and expected in (f["text"] or "") for f in failures)


def test_two_uploads_recalc_waits_lock(monkeypatch, tmp_path):
    """Две загрузки подряд дают разные результаты, второй пересчёт ждёт BOND_SWAP_LOCK."""
    import threading
    import time
    import app as app_module
    import bond_swap

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "upload-two.db")
    db.init_db()
    monkeypatch.setattr(app_module, "BASE_DIR", tmp_path)
    monkeypatch.setattr(app_module, "parse_vtb_report", lambda path: _upload_payload())
    monkeypatch.setattr(app_module.assumed, "reconcile", lambda *a, **k: {})
    monkeypatch.setattr(app_module, "_run_full_chain", lambda *a, **k: {"cashflows": {}})

    calls = 0
    first_started = threading.Event()
    release_first = threading.Event()

    def two_uploads_swap(**kw):
        nonlocal calls
        calls += 1
        if calls == 1:
            first_started.set()
            release_first.wait(5)
            return {"status": "portfolio_changed"}
        return {"status": "ok"}

    monkeypatch.setattr(bond_swap, "run", two_uploads_swap)
    r1 = client.post("/api/upload-report", headers=auth_headers(),
                     files={"file": ("r1.xlsx", b"dummy", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")})
    assert r1.status_code == 200 and first_started.wait(5)
    r2 = client.post("/api/upload-report", headers=auth_headers(),
                     files={"file": ("r2.xlsx", b"dummy", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")})
    assert r2.status_code == 200
    assert client.get("/api/upload-status", headers=auth_headers()).json()["recalculating"] is True
    release_first.set()
    for _ in range(100):
        if not client.get("/api/upload-status", headers=auth_headers()).json()["recalculating"]:
            break
        time.sleep(0.05)
    assert calls == 2
    assert client.get("/api/upload-status", headers=auth_headers()).json()["recalculating"] is False
    ids = [r.json()["recalc_id"] for r in (r1, r2)]
    assert ids[0] != ids[1]
    results = [client.get("/api/upload-status", params={"recalc_id": recalc_id}, headers=auth_headers()).json()
               for recalc_id in ids]
    assert [result["recalc_status"] for result in results] == ["superseded", "succeeded"]
    assert not any(f["task"] == "upload_recalc" for f in db.get_task_failures(7))


def test_bond_swap_after_upload_respects_lock_timeout(monkeypatch):
    import app as app_module
    import bond_swap

    monkeypatch.setattr(app_module, "BOND_SWAP_LOCK_TIMEOUT", 0.05)
    monkeypatch.setattr(bond_swap, "run", lambda **kw: (_ for _ in ()).throw(AssertionError("should not run")))
    with app_module.BOND_SWAP_LOCK:
        assert app_module._bond_swap_after_upload(wait=True) == "busy"
    assert not app_module.BOND_SWAP_LOCK.locked()


def test_stale_upload_recalc_does_not_pick_after_lock(monkeypatch):
    """После ожидания BOND_SWAP_LOCK старый recalc_id не вызывает подбор и не держит TASK_LOCK."""
    import app as module
    import bond_picker
    import bond_swap

    module._UPLOAD_RECALC_LATEST = "old"
    monkeypatch.setattr(module, "_run_full_chain", lambda: {"problems": []})
    finished = []
    monkeypatch.setattr(module, "_finish_upload_recalc", lambda *args: finished.append(args))
    called = []

    def track(name):
        def run(**kwargs):
            assert not module.TASK_LOCK.locked()
            called.append(name)
            return {"status": "ok"}
        return run

    monkeypatch.setattr(bond_swap, "run", track("swap"))
    monkeypatch.setattr(bond_picker, "run", track("pick"))
    real_lock = module.BOND_SWAP_LOCK

    class SupersedingLock:
        def acquire(self, *args, **kwargs):
            ok = real_lock.acquire(*args, **kwargs)
            module._UPLOAD_RECALC_LATEST = "new"
            return ok

        def release(self):
            return real_lock.release()

        def locked(self):
            return real_lock.locked()

    monkeypatch.setattr(module, "BOND_SWAP_LOCK", SupersedingLock())
    module._recalculate_upload("old")
    assert called == []
    assert finished == [("old", "superseded")]
    assert not real_lock.locked()
    assert not module.TASK_LOCK.locked()


def test_manual_bond_refresh_ignores_upload_generation(monkeypatch):
    import app as module
    import bond_picker
    import bond_swap

    module._UPLOAD_RECALC_LATEST = "newer-upload"
    monkeypatch.setattr(bond_swap, "run", lambda **kw: {"status": "ok"})
    monkeypatch.setattr(bond_picker, "run", lambda **kw: {"status": "ok"})
    assert module._bond_swap_after_upload() == "ok"


def test_offer_delivery_checks_portfolio_before_late_or_current_notifications(monkeypatch):
    from datetime import timedelta
    import app as app_module
    import calendar_utils as cu
    import offers

    today = cu.today_msk()
    day = today + timedelta(days=7)
    position = {"isin": "RU000TGCHG01", "sec_type": "bond", "offer_date": day.isoformat()}
    card = offers.advise(position, {}, None)
    card.update(id=1, source_type="portfolio_alert", action=offers.STAGE_SELL,
                created_at=(today - timedelta(days=4)).isoformat())
    notifications = []
    monkeypatch.setattr("learning.quiet_visible_cards", lambda: {})
    monkeypatch.setattr(db, "get_unsent_telegram_ideas", lambda: [card])
    monkeypatch.setattr(app_module, "send_telegram_text", lambda *a, **k: notifications.append(a))
    monkeypatch.setattr(app_module, "send_telegram_digest", lambda *a: notifications.append(a))
    for holdings in ([], [{**position, "offer_date": None}],
                     [{**position, "offer_date": (day + timedelta(days=1)).isoformat()}]):
        monkeypatch.setattr(db, "get_portfolio", lambda: holdings)
        assert app_module._send_unsent_to_telegram()
    assert notifications == []


def test_vtb_keeps_foreign_bond_without_ruble_value():
    from vtb_parser import _parse_securities, validate_items

    rows = _report_rows(0)
    header = list(rows[2])
    header[9] = "Оценка исходящего остатка в валюте"
    rows[2] = tuple(header)
    rows[6] = ("", "ЕВРООБЛИГАЦИЯ")
    bond = list(rows[7])
    bond[5], bond[9], bond[10] = "USD", 1005.0, None
    rows[7] = tuple(bond)
    items, _ = _parse_securities(rows)
    eurobond = next(i for i in items if i["sec_type"] == "eurobond")
    assert eurobond["value_rub"] is None
    assert eurobond["report_price"] == 100.0 and eurobond["nominal"] == 1000.0
    assert validate_items(items, 80_000.0) == []


def test_cold_dashboard_reads_market_data_and_calendar_from_cache(monkeypatch):
    import app as module

    def unexpected(*args, **kwargs):
        pytest.fail("Главная не должна ждать Биржу или ЦБ")

    monkeypatch.setattr(module, "get_moex_index_change", unexpected)
    monkeypatch.setattr(module, "get_key_rate", unexpected)
    monkeypatch.setattr(module, "calculate_cashflows", unexpected)
    assert client.get("/", headers=auth_headers()).status_code == 200


def test_upload_recalc_retries_busy_bond_refresh(monkeypatch):
    import app as module

    key = "upload-test"
    calls = iter(("busy", "ok"))
    done = []
    monkeypatch.setattr(module, "_UPLOAD_RECALC_LATEST", key)
    monkeypatch.setattr(module, "_run_full_chain", lambda: {"problems": []})
    monkeypatch.setattr(module, "_bond_swap_after_upload", lambda wait, recalc_id=None: next(calls))
    monkeypatch.setattr(module, "_finish_upload_recalc", lambda *args: done.append(args))
    module._upload_recalc_worker(key)
    assert done == [(key, "succeeded")]


def test_bond_swap_sold_rejects_stale_account_generation():
    """Устаревшее поколение карточки замены — 409, портфель и сделки не меняются."""
    import json

    db.save_portfolio([{
        "isin": "RU000A10SOLD1", "secid": "SOLD1", "name": "Замена", "sec_type": "bond",
        "quantity": 10, "currency": "RUB", "report_price": 99.0, "nominal": 1000, "value_rub": 9900.0,
    }])
    (sid,) = db.save_bond_picks([{
        "run_id": "swap-stale", "kind": "swap", "isin": "RU000A10SOLD1", "secid": "SOLD1", "name": "Замена",
        "quantity": 4, "price_limit": 99.0, "details": {"sign": "Б"},
    }])
    assert db.get_bond_pick(sid)["account_generation"] == 1
    db.save_portfolio([{
        "isin": "RU000A10SOLD1", "secid": "SOLD1", "name": "Замена", "sec_type": "bond",
        "quantity": 10, "currency": "RUB", "report_price": 99.0, "nominal": 1000, "value_rub": 9900.0,
    }])
    assert db.get_account_portfolio_generation() == 2
    trades_before = db.get_trades()
    response = client.post(
        f"/api/bond-picks/{sid}/sold", headers=auth_headers(), json={"quantity": 4, "price": 99},
    )
    assert response.status_code == 409
    assert response.json()["detail"] == "Портфель обновился — пересчитайте замены перед отметкой продажи"
    held = {row["isin"]: row["quantity"] for row in db.get_portfolio()}
    assert held == {"RU000A10SOLD1": 10}
    pick = db.get_bond_pick(sid)
    assert pick["status"] == "shown" and pick["bought_qty"] is None
    details = json.loads(pick["details"] or "{}")
    assert "basis" not in details and "undo" not in details
    assert db.get_trades() == trades_before
    assert db.get_state(f"pit_outbox:bond_swap_sold:{sid}") is None


def test_upload_recalc_waits_past_three_attempts_then_drops_stale(monkeypatch):
    """Актуальный пересчёт ждёт замок дольше трёх попыток; более новый recalc_id завершает ожидание сразу."""
    import app as module

    calls = {"n": 0}

    def busy_then_ok(wait, recalc_id=None):
        calls["n"] += 1
        assert recalc_id == "still-current"
        return "busy" if calls["n"] < 5 else "ok"

    done = []
    monkeypatch.setattr(module, "_UPLOAD_RECALC_LATEST", "still-current")
    monkeypatch.setattr(module, "_run_full_chain", lambda: {"problems": []})
    monkeypatch.setattr(module, "_bond_swap_after_upload", busy_then_ok)
    monkeypatch.setattr(module, "_finish_upload_recalc", lambda *args: done.append(args))
    module._recalculate_upload("still-current")
    assert calls["n"] == 5 and calls["n"] > 3
    assert done == [("still-current", "succeeded")]

    def busy_then_newer(wait, recalc_id=None):
        calls["n"] += 1
        module._UPLOAD_RECALC_LATEST = "newer"
        return "busy"

    calls["n"] = 0
    done.clear()
    monkeypatch.setattr(module, "_UPLOAD_RECALC_LATEST", "old")
    monkeypatch.setattr(module, "_bond_swap_after_upload", busy_then_newer)
    module._recalculate_upload("old")
    assert calls["n"] == 1
    assert done == [("old", "superseded")]
    assert not module.TASK_LOCK.locked()


def test_dashboard_throttles_repeated_bad_passwords(monkeypatch):
    import base64
    import app as module

    password = "test-a-strong-dashboard-password"
    monkeypatch.setattr(module, "DASHBOARD_PASSWORD", password)
    monkeypatch.setattr(module, "_AUTH_FAILURES", {})
    wrong = "Basic " + base64.b64encode(b"agent:incorrect-password").decode()
    for _ in range(module._AUTH_FAILURE_LIMIT):
        assert client.get("/", headers={"Authorization": wrong}).status_code == 401
    blocked = client.get("/", headers=basic_auth_header(password=password))
    assert blocked.status_code == 429 and blocked.headers.get("retry-after")


def test_auth_throttle_uses_real_ip_behind_nginx(monkeypatch):
    """Лимит Basic Auth ключуется по X-Real-IP / X-Forwarded-For, а не по 127.0.0.1 (F9)."""
    import base64
    from unittest.mock import MagicMock
    import app as module

    password = "test-a-strong-dashboard-password-nginx"
    monkeypatch.setattr(module, "DASHBOARD_PASSWORD", password)
    monkeypatch.setattr(module, "_AUTH_FAILURES", {})

    def fake_request(ip_header: str, peer: str = "127.0.0.1"):
        req = MagicMock()
        req.client = MagicMock(host=peer)
        req.headers = {
            "authorization": "Basic " + base64.b64encode(b"agent:wrong").decode(),
            "x-real-ip": ip_header,
        }
        return req

    for _ in range(module._AUTH_FAILURE_LIMIT):
        assert module._reject_basic_attempt(fake_request("203.0.113.10"), authorized=False).status_code == 401
    blocked = module._reject_basic_attempt(fake_request("203.0.113.10"), authorized=True)
    assert blocked is not None and blocked.status_code == 429
    # Другой клиентский IP за тем же nginx не заблокирован
    assert module._reject_basic_attempt(fake_request("203.0.113.20"), authorized=True) is None
    assert "qwerty" in module.WEAK_PASSWORDS and module.app.openapi_url is None


def test_index_renders_target_portfolio_donut_card_without_privacy_blur(monkeypatch, tmp_path):
    from datetime import date
    import app as app_module
    import bond_picker as bp
    import bond_swap as bs

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "target-card.db")
    db.init_db()
    monkeypatch.setattr(app_module, "auth_dependency", lambda request: None)
    today = date.today().isoformat()
    db.set_state("account", {"cash_rub": 50_000.0, "report_date": today})
    db.set_state("market_regime", {"regime": "bear", "date": today, "close": 2300.0, "sma50": 2500.0, "diff_pct": -8.0})
    db.save_portfolio([
        {"isin": "SU26238RMFS4", "secid": "SU26238RMFS4", "name": "ОФЗ 26238", "sec_type": "bond",
         "quantity": 100, "currency": "RUB", "report_price": 60.0, "live_price": 60.0,
         "duration_days": 2500, "value_rub": 300_000.0},
        {"isin": "RU000A10TEST", "secid": "RU000A10TEST", "name": "ТестКорп 1Р1", "sec_type": "bond",
         "quantity": 100, "currency": "RUB", "report_price": 100.0, "live_price": 100.0,
         "duration_days": 700, "value_rub": 400_000.0},
        {"isin": "SBER", "secid": "SBER", "name": "Сбербанк ао", "sec_type": "stock",
         "quantity": 100, "currency": "RUB", "report_price": 250.0, "live_price": 250.0,
         "value_rub": 250_000.0},
    ])
    db.save_bond_picks([{
        "run_id": "p_donut", "kind": "pick", "isin": "B1", "secid": "B1", "name": "Лучшая",
        "emitter_id": "E1", "quantity": 10, "price_limit": 99.5, "cost_rub": 9950.0,
        "yield_pct": 18.0, "rating": "AA", "free_rub": 10000.0, "text": "",
        "details": {"kind": "corp", "no": 1},
    }])
    bs.save_view(date.today(), [], [], "текст", {"free_rub": 10000.0})

    html = client.get("/").text
    assert 'class="accounts-grid' in html
    assert 'id="target-portfolio"' in html
    assert 'id="target-donut"' in html
    assert 'id="target-card-data"' in html
    assert "drawTargetDonut" in html
    assert html.index('id="target-portfolio"') < html.index('id="bond-pick"')
    assert 'id="target-legend"' not in html
    assert "внешнее — факт · внутреннее — цель" not in html
    assert "Новые деньги · 🐻 медвежий:" not in html

    privacy_rules = [line for line in html.splitlines() if ".balance>" in line]
    assert privacy_rules and all("target-portfolio" not in line and ".target-" not in line for line in privacy_rules)

    # При пустом портфеле карточка не рисуется
    db.save_portfolio([])
    empty_html = client.get("/").text
    assert 'id="target-portfolio"' not in empty_html
    assert 'id="bond-pick"' in empty_html


def test_compact_ui_tax_toggle_sell_title_and_fx_no_overlap(monkeypatch, tmp_path):
    from datetime import date
    import app as app_module
    import bond_picker as bp
    import bond_swap as bs

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "compact-ui.db")
    db.init_db()
    monkeypatch.setattr(app_module, "auth_dependency", lambda request: None)
    monkeypatch.setattr(bp, "today_msk", lambda now=None: date(2026, 12, 5))
    monkeypatch.setattr(app_module.tax_december, "panel", lambda **kwargs: {
        "year": 2026, "last_sale": "29.12", "checked_at": "2026-12-05",
        "losers": [{"name": "Полюс", "secid": "PLZL", "pct": -15.0, "loss_rub": 12000.0}],
    })
    db.upsert_account(dict(account_id=db.DEFAULT_ACCOUNT_ID,account_type="broker",cash_rub=100000,
                           cash_rub_only=100000,report_date="2026-12-05"))
    fx_pick = {
        "secid": "FX1", "isin": "RU000FX1", "name": "Валютная 1", "quantity": 5,
        "price_limit": 99.0, "cost_rub": 60000.0, "yield_pct": 7.5, "shown_yield": 7.5,
        "kind": "fx", "rating": "AA", "fx_unit": "CNY", "fx_rate": 12.0,
        "fx_rate_source": "ЦБ", "fx_rate_date": "2026-12-05",
    }
    swap_sell = {
        "isin": "RU000S1", "secid": "S1", "name": "Продажа 1", "sign": "Б",
        "qty": 5.0, "sell_qty": 5, "sell_limit": 95.0, "proceeds": 4750.0,
        "sell_yield": 16.0, "premium": 0.4, "rating": "A", "accrued": 0.0,
        "group_share": 0.01, "gain": 2.0, "pair": {"secid": "B2", "isin": "RU000B2", "name": "B2", "no": 2,
                                                    "quantity": 5, "price_limit": 99.0, "cost_rub": 4950.0, "net_benefit_rub": 250.0},
    }
    db.save_portfolio([{
        "isin": "RU000S1", "secid": "S1", "name": "Продажа 1", "sec_type": "bond",
        "quantity": 5, "currency": "RUB", "report_price": 95.0, "value_rub": 4750.0,
    }])
    db.save_bond_picks([{
        "run_id": "p_fx_ui", "kind": "pick", "isin": fx_pick["isin"], "secid": fx_pick["secid"],
        "name": fx_pick["name"], "emitter_id": "EFX", "quantity": fx_pick["quantity"],
        "price_limit": fx_pick["price_limit"], "cost_rub": fx_pick["cost_rub"],
        "yield_pct": fx_pick["shown_yield"], "rating": fx_pick["rating"],
        "free_rub": 10000.0, "text": "", "details": dict(fx_pick, no=1, insurance=True),
    }])
    bs.save_view(date(2026, 12, 5), [], [swap_sell], "текст", {"free_rub": 10000.0})

    html = client.get("/").text
    tax_block = html.split('id="tax"', 1)[1].split("</section>", 1)[0]
    assert 'id="tax-toggle"' in tax_block and 'id="tax-body"' in tax_block
    assert 'autemn-tax-folded' in html

    sell_block = html.split('account-group-title">Продать', 1)[1].split("</section>", 1)[0]
    assert 'account-group-title">Продать' in html and "На вылет и замены" not in html

    buy_block = html.split('id="bond-pick"', 1)[1].split("</section>", 1)[0]
    assert '<h3 class="account-group-title">Купить</h3>' in buy_block
    assert '<h2 class="section-title">Куда вложить свободные деньги</h2>' not in html
    assert '<span class="muted"> курсовая прибыль — налог 13%</span>' not in buy_block
    assert "в юанях, до налога" in buy_block
    assert "страховка от рубля" in buy_block

    bs.save_view(date(2026, 12, 5), [fx_pick], [swap_sell], "текст", {"free_rub": 10000.0}, rotation={"found": 1})
    mv = bs.merged_view()
    assert mv is not None and "блоке «Продать»" in mv["note"]


def test_layout_order_insights_above_alerts_and_compact_closed_trades(monkeypatch, tmp_path):
    import app as app_module

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "layout-v2.db")
    db.init_db()
    monkeypatch.setattr(app_module, "auth_dependency", lambda request: None)
    monkeypatch.setattr(app_module, "_load_ideas", lambda: {
        "market": [],
        "alerts": [{"id": 1, "action": "⚠️ Внимание", "name": "Тест", "isin": "RU1", "sec_type": "bond",
                    "source_type": "portfolio_alert", "signal_type": "issuer_news", "reason": "Тест причины",
                    "probability": None, "excess_pct": None}],
    })
    monkeypatch.setattr(app_module.db, "get_trades", lambda *a, **k: [
        {"id": 10, "status": "closed", "basis": "confirmed", "exit_basis": "confirmed",
         "direction": 1, "sec_type": "stock", "name": "Закрытая", "isin": "RU10",
         "entry_price": 100.0, "price_now": 110.0, "quantity": 1, "result_pct": 10.0},
    ])
    monkeypatch.setattr(app_module.trades, "view", lambda t, *a, **k: t)
    monkeypatch.setattr(app_module.trades, "summary", lambda *a, **k: {"closed": 1, "wins": 1, "avg_result_pct": 10.0, "avg_bonds_pct": None})

    html = client.get("/").text
    assert 'id="weekly-review"' not in html
    assert 'id="learning"' not in html
    assert html.index('id="calendar"') < html.index('id="alerts-list"') < html.index('id="portfolio-block"')
    assert 'id="trades"' not in html
    assert 'class="card slim"' not in html
    assert "Закрытая" not in html
    assert "applyFilter()" in html

    # При наличии assumed.nag даже без открытых сделок и шортов блок #trades появляется на своём месте
    monkeypatch.setattr(app_module.assumed, "site_view", lambda *a, **k: {
        "nag": True, "waiting": 1, "last_lines": [],
    })
    html_nag = client.get("/").text
    assert html_nag.index('id="alerts-list"') < html_nag.index('id="trades"') < html_nag.index('id="portfolio-block"')
    assert 'class="assume-nag"' in html_nag

    # С открытыми сделками, спорной закрытой, шортом, assumed.nag и assumed.last_lines
    rows_open = [
        {"id": 11, "idea_id": 11, "status": "open", "basis": "assumed", "exit_basis": None, "direction": 1,
         "sec_type": "stock", "name": "Сбербанк", "isin": "SBER", "entry_price": 250.0,
         "price_now": 260.0, "quantity": 10, "amount_rub": 2600.0, "result_pct": 4.0, "result_rub": 100.0,
         "market_pct": 1.0, "days_left": 5},
        {"id": 12, "idea_id": 12, "status": "closed", "basis": "confirmed", "exit_basis": "unclear", "direction": 1,
         "sec_type": "bond", "name": "Спорная 1Р", "isin": "RU12", "entry_price": 99.0,
         "price_now": 100.0, "quantity": 5, "amount_rub": 5000.0, "result_pct": 1.0, "result_rub": 50.0,
         "market_pct": 0.5, "days": 3},
    ]
    monkeypatch.setattr(app_module.db, "get_trades", lambda status=None: [r for r in rows_open if status is None or r["status"] == status])
    monkeypatch.setattr(app_module.shorts, "overview", lambda *a, **k: {
        "positions": [{"isin": "VTBR", "name": "ВТБ ао", "entry_price": 90.0, "price_now": 88.0,
                       "qty": 10, "result_rub": 20.0, "result_pct": 2.2, "value_rub": 880.0}],
        "value_rub": 880.0, "fee_last": None, "fee_total": 0.0, "fee_day_estimate": 5.0,
    })
    monkeypatch.setattr(app_module.assumed, "site_view", lambda *a, **k: {
        "nag": True, "waiting": 1, "last_lines": ["Сбербанк: ждёт отчёта"],
    })
    html_open = client.get("/").text
    assert html_open.index('id="alerts-list"') < html_open.index('id="trades"') < html_open.index('id="portfolio-block"')
    trades_open = html_open.split('id="trades"', 1)[1].split("</section>", 1)[0]
    assert 'class="trades-scroll"' in trades_open
    assert 'class="trade-title-row"' in trades_open
    assert 'class="assume-nag"' in trades_open and 'class="assume-last"' in trades_open
    assert "Сбербанк" in trades_open and "Спорная 1Р" in trades_open and "ВТБ ао" in trades_open


def test_bond_sell_shows_eqmx_p2_in_bear_and_hides_in_bull(monkeypatch, tmp_path):
    from datetime import date
    import app as app_module

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "p2-ui.db")
    db.init_db()
    monkeypatch.setattr(app_module, "auth_dependency", lambda request: None)
    monkeypatch.setattr(app_module.market_regime.cu, "today_msk", lambda now=None: date(2026, 12, 5))
    import bond_picker as bp
    monkeypatch.setattr(bp, "today_msk", lambda now=None: date(2026, 12, 5))  # витрина bond_swap не устаревает
    db.save_portfolio([
        {"isin": "RU000A101EJ5", "secid": "EQMX", "name": "EQMX ETF", "sec_type": "stock",
         "quantity": 165.0, "currency": "RUB", "report_price": 125.0, "live_price": 125.5, "value_rub": 20707.5},
        {"isin": "RU000A101NZ2", "secid": "GOLD", "name": "GOLD ETF", "sec_type": "stock",
         "quantity": 1501.0, "currency": "RUB", "report_price": 2.6, "live_price": 2.6, "value_rub": 3902.6},
        {"isin": "RU0009029540", "secid": "SBER", "name": "Сбербанк ао", "sec_type": "stock",
         "quantity": 130.0, "currency": "RUB", "report_price": 283.0, "live_price": 283.0, "value_rub": 36790.0},
        {"isin": "RU000A108X50", "secid": "X5", "name": "ИКС 5 ао", "sec_type": "stock",
         "quantity": 4.0, "currency": "RUB", "report_price": 2500.0, "live_price": 2500.0, "value_rub": 10000.0},
    ])
    db.set_state("div_rally", {"positions": {"X5:2026-12-11": {"secid": "X5", "sell_day": "2026-12-10"}}})

    # Bear + EQMX >= 1000 ₽ + отдельные акции -> #bond-sell показывает EQMX (P2), div_rally и Сбербанк, а GOLD не трогает
    import json
    db.set_state("market_regime", {"regime": "bear", "date": "2026-12-04", "close": 2272.22, "sma50": 2433.05, "diff_pct": -6.61})
    db.set_state("account", {"cash_rub": 0.0, "report_date": "2026-12-04"})
    html_bear = client.get("/").text
    assert 'account-group-title">Продать' in html_bear
    card_bear = json.loads(html_bear.split('id="target-card-data" type="application/json">', 1)[1].split("</script>", 1)[0])
    assert card_bear["buckets"][0]["center_note"] == "bear: EQMX → 0%"
    assert card_bear["buckets"][0]["tooltip_target"] == "в медвежьем цель 0% (EQMX → LQDT/короткие)"
    sell_block = html_bear.split('account-group-title">Продать', 1)[1].split("</section>", 1)[0]
    assert "EQMX ETF" in sell_block
    assert "165 шт." in sell_block
    assert "LQDT или защитные корзины" in sell_block
    assert "до бычьего режима" in sell_block
    assert "ИКС 5 ао" in sell_block and "дивидендное ралли: продать 10.12 до гэпа, обратно не брать" in sell_block
    assert "Сбербанк ао" in sell_block and "медвежий режим · ядро акций только EQMX" in sell_block
    assert "bondPick(" not in sell_block
    assert "GOLD ETF" not in sell_block

    # Bear + EQMX + облигационная замена вместе -> у облигации bondPick есть, у EQMX — нет ("до бычьего режима")
    import bond_swap as bs
    db.save_portfolio([
        {"isin": "RU000A101EJ5", "secid": "EQMX", "name": "EQMX ETF", "sec_type": "stock",
         "quantity": 165.0, "currency": "RUB", "report_price": 125.0, "live_price": 125.5, "value_rub": 20707.5},
        {"isin": "RU000S1", "secid": "S1", "name": "Продажа 1", "sec_type": "bond",
         "quantity": 5, "currency": "RUB", "report_price": 95.0, "value_rub": 4750.0},
    ])
    bs.save_view(date(2026, 12, 5), [], [{
        "isin": "RU000S1", "secid": "S1", "name": "Продажа 1", "sign": "Б",
        "qty": 5.0, "sell_qty": 5, "sell_limit": 95.0, "proceeds": 4750.0,
        "sell_yield": 16.0, "premium": 0.4, "rating": "A", "accrued": 0.0,
        "group_share": 0.01, "gain": 2.0, "pair": {"secid": "B2", "isin": "RU000B2", "name": "B2", "no": 2,
                                                    "quantity": 5, "price_limit": 99.0, "cost_rub": 4950.0, "net_benefit_rub": 250.0},
    }], "текст", {"free_rub": 10000.0})
    html_combo = client.get("/").text
    combo_sell = html_combo.split('account-group-title">Продать', 1)[1].split("</section>", 1)[0]
    assert "EQMX ETF" in combo_sell and "Продажа 1" in combo_sell
    assert combo_sell.count("bondPick(") == 1 and "до бычьего режима" in combo_sell

    # Bull с EQMX, GOLD и отдельной акцией -> EQMX не продаём, в #bond-sell только отдельная акция
    bs.save_view(date(2026, 12, 5), [], [], "текст", {"free_rub": 10000.0})
    db.save_portfolio([
        {"isin": "RU000A101EJ5", "secid": "EQMX", "name": "EQMX ETF", "sec_type": "stock",
         "quantity": 165.0, "currency": "RUB", "report_price": 125.0, "live_price": 125.5, "value_rub": 20707.5},
        {"isin": "RU000A101NZ2", "secid": "GOLD", "name": "GOLD ETF", "sec_type": "stock",
         "quantity": 1501.0, "currency": "RUB", "report_price": 2.6, "live_price": 2.6, "value_rub": 3902.6},
        {"isin": "RU0009029540", "secid": "SBER", "name": "Сбербанк ао", "sec_type": "stock",
         "quantity": 130.0, "currency": "RUB", "report_price": 283.0, "live_price": 283.0, "value_rub": 36790.0},
    ])
    db.set_state("market_regime", {"regime": "bull", "date": "2026-12-04", "close": 2600.0, "sma50": 2433.05, "diff_pct": 6.86})
    html_bull_stock = client.get("/").text
    assert 'account-group-title">Продать' in html_bull_stock
    bull_sell = html_bull_stock.split('account-group-title">Продать', 1)[1].split("</section>", 1)[0]
    assert "Сбербанк ао" in bull_sell and "ядро акций — только EQMX" in bull_sell
    assert "EQMX ETF" not in bull_sell and "GOLD ETF" not in bull_sell
    assert "до бычьего режима" not in bull_sell
    card_bull = json.loads(html_bull_stock.split('id="target-card-data" type="application/json">', 1)[1].split("</script>", 1)[0])
    assert "center_note" not in card_bull["buckets"][0]
    assert "tooltip_target" not in card_bull["buckets"][0]

    # Bull только с EQMX и GOLD -> #bond-sell скрыт
    db.save_portfolio([
        {"isin": "RU000A101EJ5", "secid": "EQMX", "name": "EQMX ETF", "sec_type": "stock",
         "quantity": 165.0, "currency": "RUB", "report_price": 125.0, "live_price": 125.5, "value_rub": 20707.5},
        {"isin": "RU000A101NZ2", "secid": "GOLD", "name": "GOLD ETF", "sec_type": "stock",
         "quantity": 1501.0, "currency": "RUB", "report_price": 2.6, "live_price": 2.6, "value_rub": 3902.6},
    ])
    html_bull_clean = client.get("/").text
    assert 'id="bond-sell"' not in html_bull_clean

    # Bear только с GOLD и LQDT (без EQMX и отдельных акций) -> #bond-sell скрыт
    db.set_state("market_regime", {"regime": "bear", "date": "2026-12-04", "close": 2272.22, "sma50": 2433.05, "diff_pct": -6.61})
    db.save_portfolio([
        {"isin": "RU000A101NZ2", "secid": "GOLD", "name": "GOLD ETF", "sec_type": "stock",
         "quantity": 1501.0, "currency": "RUB", "report_price": 2.6, "live_price": 2.6, "value_rub": 3902.6},
        {"isin": "RU000LQDT", "secid": "LQDT", "name": "ВИМ Ликвидность", "sec_type": "stock",
         "quantity": 5000.0, "currency": "RUB", "report_price": 1.5, "live_price": 1.5, "value_rub": 7500.0},
    ])
    html_no_eqmx = client.get("/").text
    assert 'id="bond-sell"' not in html_no_eqmx


def test_bond_pick_renders_target_buys_in_bull_and_bear(monkeypatch, tmp_path):
    from datetime import date
    import app as app_module
    import bond_picker as bp
    import bond_swap as bs

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "target-buys-ui.db")
    db.init_db()
    monkeypatch.setattr(app_module, "auth_dependency", lambda request: None)
    monkeypatch.setattr(app_module.market_regime.cu, "today_msk", lambda now=None: date(2026, 12, 5))
    monkeypatch.setattr(bp, "today_msk", lambda now=None: date(2026, 12, 5))

    db.save_portfolio([
        {"isin": "SU26238RMFS4", "secid": "SU26238RMFS4", "name": "ОФЗ 26238", "sec_type": "bond",
         "quantity": 950, "currency": "RUB", "report_price": 100.0, "value_rub": 950_000.0},
        {"isin": "RU0009029540", "secid": "SBER", "name": "Сбербанк ао", "sec_type": "stock",
         "quantity": 200, "currency": "RUB", "report_price": 250.0, "value_rub": 50_000.0},
    ])
    db.set_state("account", {"cash_rub": 0.0, "report_date": "2026-12-04"})

    # Бычий режим без облигационных подборов: #bond-pick всё равно рисуется с EQMX и GOLD
    db.set_state("market_regime", {"regime": "bull", "date": "2026-12-04", "close": 2600.0, "sma50": 2433.05, "diff_pct": 6.86})
    html_bull = client.get("/").text
    assert 'id="bond-pick"' in html_bull
    buy_bull = html_bull.split('id="bond-pick"', 1)[1].split("</section>", 1)[0]
    assert "ВИМ — Индекс МосБиржи (EQMX)" in buy_bull
    assert "цель · акции" in buy_bull
    assert "акции 5,0% при цели 15% (бычий режим)" in buy_bull
    assert "ВИМ — Золото (GOLD)" in buy_bull
    assert "страховка" in buy_bull
    assert "золото 0,0% при цели 5%" in buy_bull
    assert "has-bond-rows" not in buy_bull

    # Вместе со строками подбора облигаций: сохраняется №1 и появляется разделитель has-bond-rows
    db.save_bond_picks([{
        "run_id": "p_combo", "kind": "pick", "isin": "RU000B1", "secid": "B1", "name": "Облигация 1",
        "emitter_id": "E1", "quantity": 10, "price_limit": 99.5, "cost_rub": 9950.0,
        "yield_pct": 18.0, "rating": "AA", "free_rub": 10000.0, "text": "",
        "details": {"kind": "corp", "no": 1},
    }])
    bs.save_view(date(2026, 12, 5), [], [], "текст", {"free_rub": 10000.0})
    blocked = client.get("/").text
    assert "На весь подбор уже не хватает денег" in blocked
    assert "Облигация 1" not in blocked
    db.upsert_account({"account_id": db.DEFAULT_ACCOUNT_ID, "account_type": "broker",
                       "cash_rub": 300000.0, "cash_rub_only": 300000.0, "report_date": "2026-12-04"})
    html_combo = client.get("/").text
    buy_combo = html_combo.split('id="bond-pick"', 1)[1].split("</section>", 1)[0]
    assert "№1" in buy_combo
    assert "target-buy-list has-bond-rows" in buy_combo
    assert buy_combo.index("Облигация 1") < buy_combo.index("ВИМ — Индекс МосБиржи (EQMX)")

    # Медвежий режим -> LQDT (резерв под EQMX) + GOLD, EQMX не показывается
    db.set_state("market_regime", {"regime": "bear", "date": "2026-12-04", "close": 2272.22, "sma50": 2433.05, "diff_pct": -6.61})
    html_bear = client.get("/").text
    buy_bear = html_bear.split('id="bond-pick"', 1)[1].split("</section>", 1)[0]
    assert "ВИМ — Ликвидность (LQDT)" in buy_bear
    assert "резерв под EQMX" in buy_bear
    assert "ВИМ — Золото (GOLD)" in buy_bear
    assert "ВИМ — Индекс МосБиржи (EQMX)" not in buy_bear


def test_bond_sell_shows_excess_ofz_and_target_card_uses_key_rate(monkeypatch, tmp_path):
    import json
    from datetime import date
    import app as app_module
    import bond_picker as bp

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "excess-ofz-ui.db")
    db.init_db()
    monkeypatch.setattr(app_module, "auth_dependency", lambda request: None)
    monkeypatch.setattr(app_module.market_regime.cu, "today_msk", lambda now=None: date(2026, 12, 7))
    monkeypatch.setattr(bp, "today_msk", lambda now=None: date(2026, 12, 7))

    db.set_state("account", {"cash_rub": 0.0, "report_date": "2026-12-06"})
    db.set_state("key_rate_cbr", {"rate": 16.0, "at": "2026-12-07T08:00:00+00:00"})
    db.set_state("market_regime", {"regime": "bear", "date": "2026-12-06", "close": 2300.0, "sma50": 2500.0, "diff_pct": -8.0, "key_rate": 16.0})
    db.save_portfolio([
        {"isin": "SU26238RMFS4", "secid": "SU26238RMFS4", "name": "ОФЗ 26238", "sec_type": "bond",
         "quantity": 400, "currency": "RUB", "report_price": 100.0, "live_price": 100.0,
         "ytm": 14.2, "value_rub": 400_000.0},
        {"isin": "RU000A10TEST", "secid": "RU000A10TEST", "name": "ТестКорп 1Р1", "sec_type": "bond",
         "quantity": 600, "currency": "RUB", "report_price": 100.0, "live_price": 100.0,
         "ytm": 18.0, "value_rub": 600_000.0},
    ])
    db.update_live_prices([
        {"isin": "SU26238RMFS4", "live_price": 100.0, "ytm": 14.2, "duration_days": 2500.0},
        {"isin": "RU000A10TEST", "live_price": 100.0, "ytm": 18.0, "duration_days": 700.0},
    ])

    html = client.get("/").text
    assert 'account-group-title">Продать' in html
    sell_block = html.split('account-group-title">Продать', 1)[1].split("</section>", 1)[0]
    assert "ОФЗ 26238" in sell_block
    assert "перевес ОФЗ 40,0% при цели 25% (КС 16%)" in sell_block
    assert "LQDT или другие корзины с недобором" in sell_block
    assert "14.2%" in sell_block and "ОФЗ" in sell_block
    assert "до цели" in sell_block
    assert "bondPick(" not in sell_block

    card = json.loads(html.split('id="target-card-data" type="application/json">', 1)[1].split("</script>", 1)[0])
    by_id = {b["id"]: b for b in card["buckets"]}
    assert by_id["long_ofz"]["target"] == 25.0
    assert by_id["long_ofz"]["tooltip_target"].startswith("КС 16% → цель 25% (<9%: 10%, 9–16%: 25%, >16%: 35%)")
    assert "ModD " in by_id["long_ofz"]["tooltip_target"]
    assert by_id["money"]["target"] == 10.0
    assert len(card["buckets"]) == 7

    # При КС > 16% (например 18%) цель длинных ОФЗ становится 35%, перевес +5 п.п. <= 5 -> продажа исчезает
    db.set_state("key_rate_cbr", {"rate": 18.0, "at": "2026-12-07T08:00:00+00:00"})
    html_18 = client.get("/").text
    assert 'id="bond-sell"' not in html_18
    card_18 = json.loads(html_18.split('id="target-card-data" type="application/json">', 1)[1].split("</script>", 1)[0])
    assert {b["id"]: b for b in card_18["buckets"]}["long_ofz"]["target"] == 35.0

    # При наличии swap-замены на ту же ОФЗ дедупликация в _bond_sells оставляет одну строку
    import bond_swap as bs
    db.set_state("key_rate_cbr", {"rate": 16.0, "at": "2026-12-07T08:00:00+00:00"})
    bs.save_view(date(2026, 12, 7), [], [{
        "id": 88, "isin": "SU26238RMFS4", "secid": "SU26238RMFS4", "name": "ОФЗ 26238",
        "sign": "Б", "reason": "замена на лучшую", "order": 10, "qty": 400.0, "sell_qty": 400, "sell_limit": 99.0,
        "proceeds": 396_000.0, "sell_yield": 14.2, "premium": 1.0, "rating": "AAA", "accrued": 0.0,
        "group_share": 0.4, "gain": 1.5,
    }], "текст", {"free_rub": 0.0})
    html_dedup = client.get("/").text
    sell_dedup = html_dedup.split('account-group-title">Продать', 1)[1].split("</section>", 1)[0]
    assert sell_dedup.count("SU26238RMFS4") == 1
    assert "перевес ОФЗ" not in sell_dedup

    # При отсутствии валютного пересчёта (missing_fx_values) избыточные ОФЗ не выводятся
    bs.save_view(date(2026, 12, 7), [], [], "текст", {"free_rub": 0.0})
    orig_summary = app_module._portfolio_summary
    monkeypatch.setattr(app_module, "_portfolio_summary", lambda *a, **k: {**orig_summary(*a, **k), "missing_fx_values": True})
    html_missing_fx = client.get("/").text
    assert 'id="bond-sell"' not in html_missing_fx


def _make_vtb_xlsx_bytes(
    *,
    header: str = "Отчет Банка ВТБ (ПАО) за период с 01.12.2026 по 07.12.2026 о сделках, операциях и состоянии счетов Клиента",
    agreement_id: str = "DEMOBS",
    agreement_desc: str = "о предоставлении услуг на финансовых рынках",
    opened_at: str = "12.04.2025",
    subaccount_id: str = "DEMOBS",
    cash_rur: float = 5_000.0,
    items: list[tuple[str, str, float, float, float]] | None = None,
) -> bytes:
    from io import BytesIO
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "brokerage_report"
    ws.append([None, header])
    ws.append([])
    ws.append([None, "Клиент:", "Тестов Т. Т."])
    ws.append([])
    ws.append([None, "№ и дата Соглашения", agreement_id])
    ws.append([])
    ws.append([None, agreement_desc, opened_at])
    ws.append([None, "№ субсчета:", subaccount_id])
    ws.append([])
    ws.append([None, "Отчёт об остатках денежных средств"])
    ws.append([None, "Валюта", "Входящий остаток денежных средств", None, None, "Исходящий остаток денежных средств"])
    ws.append([None, None, "Основной рынок", "Срочный рынок", "Внебирж. рынок", "Итого", "Основной рынок", "Срочный рынок", "Внебирж. рынок", "Итого"])
    ws.append([None, "RUR", cash_rur, 0.0, 0.0, cash_rur, cash_rur, 0.0, 0.0, cash_rur])
    ws.append([None, "Сумма денежных средств (в рублях РФ по Курсу)", cash_rur, 0.0, 0.0, cash_rur, cash_rur, 0.0, 0.0, cash_rur])
    ws.append([])
    ws.append([None, "Отчёт об остатках ценных бумаг"])
    ws.append([
        None,
        "Наименование ценной бумаги, № гос. регистрации, ISIN",
        "Площадка", "Входящий остаток (шт)", "Изменение за период",
        "Исходящий остаток (шт)", "Плановый исходящий остаток (шт)",
        "Валюта", "Цена закрытия на конец периода", "НКД", "Оценка исходящего остатка (руб.)",
    ])
    for kind, title_isin, qty, price, val in (items or [
        ("ОБЛИГАЦИЯ", "ТестЛикв, 4B02-01, RU000A10SAM0", 10.0, 100.0, 10_000.0),
    ]):
        ws.append([None, kind])
        ws.append([None, title_isin, "Фондовый рынок ПАО «Московская биржа»", qty, 0.0, qty, qty, "RUR", price, 0.0, val])
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_stage1_dual_account_upload_isolation_ui_and_benefit_book(tmp_path, monkeypatch):
    from datetime import date as _date
    import app as app_module
    import benefit_book
    import bond_picker as bp
    import bond_swap as bs

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "stage1-e2e.db")
    db.init_db()
    monkeypatch.setattr(app_module, "BASE_DIR", tmp_path)
    monkeypatch.setattr(app_module, "_run_full_chain", lambda *a, **k: {"cashflows": {}, "problems": []})
    monkeypatch.setattr(bs, "run", lambda **kw: {"status": "ok"})

    # 1. До загрузки ИИС-3 интерфейс не показывает двухсчётных элементов
    html_single = client.get("/").text
    assert 'class="accounts-strip' not in html_single
    assert 'id="acc-chips"' not in html_single

    bs_bytes = _make_vtb_xlsx_bytes(
        agreement_id="DEMOBS",
        subaccount_id="DEMOBS",
        cash_rur=15_000.0,
        items=[
            ("ОБЛИГАЦИЯ", "ВИМ Ликв, 4B02-01, RU000A10SAM0", 10.0, 100.0, 10_000.0),
            ("ОБЛИГАЦИЯ", "БС Облиг, 4B02-02, RU000A10BS01", 5.0, 100.0, 5_000.0),
        ],
    )
    iis_bytes = _make_vtb_xlsx_bytes(
        header="Отчет Банка ВТБ (ПАО) за 07.12.2026 (на ведение ИИС)",
        agreement_id="DEMOIS",
        agreement_desc="Договор на ведение индивидуального инвестиционного счета",
        opened_at="10.02.2026",
        subaccount_id="DEMOIS",
        cash_rur=40_000.0,
        items=[
            ("ОБЛИГАЦИЯ", "ВИМ Ликв, 4B02-01, RU000A10SAM0", 30.0, 100.0, 30_000.0),
            ("ОБЛИГАЦИЯ", "ИИС Облиг, 4B02-03, RU000A10IIS1", 8.0, 100.0, 8_000.0),
        ],
    )
    slash_bytes = _make_vtb_xlsx_bytes(
        agreement_id="DEMOBS",
        subaccount_id="DEMOBS/DEMOIS",
        cash_rur=1_000.0,
    )

    # 2. Пакет с субсчётом с '/' отклоняется целиком и не меняет БД
    r_bad = client.post(
        "/api/upload-report",
        headers=auth_headers(),
        files=[
            ("files", ("bs.xlsx", bs_bytes, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")),
            ("files", ("bad.xlsx", slash_bytes, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")),
        ],
    )
    assert r_bad.status_code == 400
    assert "не поддерживается" in r_bad.json()["detail"]
    assert db.get_portfolio() == []

    # 3. Загрузка двух реальных счетов за один запрос сохраняет оба без перезаписи RU000A10SAM0
    r_ok = client.post(
        "/api/upload-report",
        headers=auth_headers(),
        files=[
            ("files", ("bs.xlsx", bs_bytes, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")),
            ("files", ("iis.xlsx", iis_bytes, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")),
        ],
    )
    assert r_ok.status_code == 200
    data = r_ok.json()
    assert data["ok"] is True
    assert data["counts"] == {"bond": 4}
    assert len(data["accounts"]) == 2
    assert db.has_iis3() is True
    assert db.get_account(db.DEFAULT_ACCOUNT_ID) is None
    assert len(db.get_portfolio(account_id="DEMOBS")) == 2
    assert len(db.get_portfolio(account_id="DEMOIS")) == 2

    # 4. Повторная загрузка только ИИС-3 не затирает шорты и состояние БС
    db.save_shorts([{"isin": "SBER", "secid": "SBER", "name": "Сбер ао", "quantity": 10.0, "value_rub": 3_000.0}])
    iis_day2 = _make_vtb_xlsx_bytes(
        header="Отчет Банка ВТБ (ПАО) за 08.12.2026 (на ведение ИИС)",
        agreement_id="DEMOIS",
        agreement_desc="Договор на ведение индивидуального инвестиционного счета",
        opened_at="10.02.2026",
        subaccount_id="DEMOIS",
        cash_rur=45_000.0,
        items=[("ОБЛИГАЦИЯ", "ВИМ Ликв, 4B02-01, RU000A10SAM0", 30.0, 100.0, 30_000.0)],
    )
    r_iis_only = client.post(
        "/api/upload-report",
        headers=auth_headers(),
        files=[("files", ("iis2.xlsx", iis_day2, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"))],
    )
    assert r_iis_only.status_code == 200
    assert len(db.get_portfolio(account_id="DEMOBS")) == 2
    assert len(db.get_shorts()) == 1
    assert db.get_state("account")["cash_rub"] == pytest.approx(15_000.0)

    # 5. Ручная установка даты открытия счёта ИИС-3
    r_open = client.post(
        "/api/accounts/DEMOIS/opened-at",
        headers={**auth_headers(), "Content-Type": "application/json"},
        json={"opened_at": "15.01.2026"},
    )
    assert r_open.status_code == 200
    assert r_open.json()["account"]["opened_at"] == "2026-01-15"
    assert r_open.json()["account"]["lock_until"] == "2031-01-15"

    # 6. Рендер главной страницы с БС + ИИС-3: полоса счетов, чипы, группы, защита от ЛДВ на ИИС-3
    monkeypatch.setattr(bp, "today_msk", lambda now=None: _date(2026, 12, 8))
    bs.save_view(_date(2026, 12, 8), [], [
        {"id": 10, "account_id": "DEMOBS", "account_type": "broker", "isin": "RU000A10BS01", "secid": "RU000A10BS01",
         "name": "БС Облиг", "sign": "Ж", "fixed": ("Ж", "дефолт близко"), "reason": "дефолт близко", "order": 10,
         "qty": 5.0, "sell_qty": 5, "sell_limit": 80.0, "proceeds": 4000.0, "sell_yield": 22.0, "premium": 8.0,
         "rating": "BB", "accrued": 0.0, "group_share": 0.05, "gain": 0.0},
        {"id": 11, "account_id": "DEMOIS", "account_type": "iis3", "isin": "RU000A10SAM0", "secid": "RU000A10SAM0",
         "name": "ВИМ Ликв", "sign": "Г", "reason": "замена", "order": 40,
         "qty": 30.0, "sell_qty": 30, "sell_limit": 99.0, "proceeds": 29700.0, "sell_yield": 14.0, "premium": 1.0,
         "rating": "AAA", "accrued": 0.0, "group_share": 0.2, "gain": 2.5,
         "pair": {"isin": "RU000A10NEW1", "secid": "RU000A10NEW1", "name": "Новая Облиг", "quantity": 29, "price_limit": 99.5,
                  "rating": "AA", "shown_yield": 17.0, "net_benefit_rub": 450.0, "costs_rub": 60.0}},
    ], "ok", {"free_rub": 0.0})
    import ldv
    ldv.set_manual_date("RU000A10SAM0", "2025-01-10", qty=10.0)
    html_dual = client.get("/").text
    assert 'accounts-strip' in html_dual
    assert 'id="acc-chips"' in html_dual
    assert "✕ Оставляю · БС" in html_dual
    assert "✕ Оставляю · ИИС-3" in html_dual
    assert "is-urgent-row" in html_dual
    # На строке ИИС-3 метки ЛДВ (ldv-btn / ldv-add) не должно быть даже при совпадении ISIN с БС
    iis_tr = html_dual.split('<tr class="acc-row-iis3"', 1)[1].split("</tr>", 1)[0]
    assert "ldv-btn" not in iis_tr and "ldv-add" not in iis_tr

    # 7. Календарь возвращает account_label при наличии ИИС-3
    import calendar_utils as cu
    cur_month = cu.today_msk().strftime("%Y-%m")
    pay_day = f"{cur_month}-15"
    import app as app_module
    flows = [
        {"account_type": "broker", "isin": "RU000A10BS01", "name": "БС Облиг", "pay_date": pay_day, "coupon_rub": 120.0, "amort_rub": 0.0},
        {"account_type": "iis3", "isin": "RU000A10SAM0", "name": "ВИМ Ликв", "pay_date": pay_day, "coupon_rub": 340.0, "amort_rub": 0.0},
    ]
    monkeypatch.setattr(app_module, "_schedule_flows", lambda t, **kw: ({cur_month: flows}, {"complete": True}))
    cal_resp = client.get(f"/api/calendar?month={cur_month}", headers=auth_headers())
    assert cal_resp.status_code == 200
    day_obj = next(d for d in cal_resp.json()["days"] if d and d["date"] == pay_day)
    assert {f["account_label"] for f in day_obj["flows"]} == {"БС", "ИИС-3"}

    # 8. benefit_book не падает на схеме с двумя счетами и совпадающими ISIN (без сети)
    monkeypatch.setattr(benefit_book, "_load_lqdt_closes", lambda *a, **k: ({}, None)) if hasattr(benefit_book, "_load_lqdt_closes") else None
    bb_res = benefit_book.refresh(_date(2026, 12, 8))
    assert isinstance(bb_res, dict) and "updated" in bb_res
    assert benefit_book.site_view() is not None


def test_stage2_dual_account_ui_buy_groups_and_mobile_bar(tmp_path, monkeypatch):
    import app as app_module
    import bond_picker as bp
    import calendar_utils as cu

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "stage2-ui.db")
    db.init_db()
    monkeypatch.setattr(app_module, "BASE_DIR", tmp_path)

    # 1. На одном счёте мобильной панели счетов и .acc-buy-group нет
    db.upsert_account({"account_id": "bs1", "account_type": "broker", "label": "БС", "cash_rub": 50_000.0, "cash_rub_only": 50_000.0, "report_date": cu.today_msk().isoformat()})
    db.set_state("account", {"cash_rub": 50_000.0, "cash_rub_only": 50_000.0, "report_date": cu.today_msk().isoformat()})
    db.save_portfolio([
        {"account_id": "bs1", "isin": "SU26243", "secid": "SU26243", "name": "ОФЗ 26243", "sec_type": "bond",
         "quantity": 200, "currency": "RUB", "duration_days": 2000, "value_rub": 200_000.0},
    ])
    html_single = client.get("/").text
    assert 'id="acc-mobile-bar"' not in html_single
    assert 'class="acc-buy-group"' not in html_single

    # 2. Добавляем ИИС-3 и два подбора с одинаковым ISIN на БС и ИИС-3
    today_iso = cu.today_msk().isoformat()
    db.upsert_account({"account_id": "iis1", "account_type": "iis3", "label": "ИИС-3", "cash_rub": 273_000.0, "cash_rub_only": 273_000.0, "report_date": today_iso, "opened_at": "2026-02-01"})
    db.save_portfolio([
        {"isin": "SU26243", "secid": "SU26243", "name": "ОФЗ 26243", "sec_type": "bond",
         "quantity": 200, "currency": "RUB", "duration_days": 2000, "value_rub": 200_000.0},
    ], account_id="bs1")
    db.save_portfolio([
        {"isin": "RU000A10EQMX", "secid": "EQMX", "name": "ВИМ Индекс МосБиржи", "sec_type": "stock",
         "quantity": 400, "currency": "RUB", "value_rub": 40_000.0},
    ], account_id="iis1")
    db.set_state("market_regime", {
        "regime": "bull", "date": today_iso, "close": 2800.0, "sma50": 2700.0, "diff_pct": 3.7,
    })
    db.save_bond_picks([
        {
            "account_id": "bs1", "run_id": "r_dual", "kind": "pick",
            "isin": "RU000A10SAME", "secid": "RU000A10SAME", "name": "Корп Общий", "emitter_id": "E1",
            "quantity": 20, "price_limit": 100.5, "cost_rub": 20_000.0, "yield_pct": 15.8,
            "premium_pp": 1.2, "rating": "AA", "mmf_rate": 14.0, "free_rub": 50_000.0, "text": "dual",
            "details": {"account_id": "bs1", "account_type": "broker", "kind": "corp", "no": 1},
        },
        {
            "account_id": "iis1", "run_id": "r_dual", "kind": "pick",
            "isin": "RU000A10SAME", "secid": "RU000A10SAME", "name": "Корп Общий", "emitter_id": "E1",
            "quantity": 100, "price_limit": 100.5, "cost_rub": 100_000.0, "yield_pct": 18.2,
            "premium_pp": 3.6, "rating": "AA", "mmf_rate": 14.0, "free_rub": 273_000.0, "text": "dual",
            "details": {"account_id": "iis1", "account_type": "iis3", "kind": "corp", "no": 1,
                        "funding_note": "ИИС-3: кэш 273 000 ₽."},
        },
    ])
    db.set_state(bp.STATE_DUAL_SUMMARY, {
        "date": today_iso,
        "accounts": [
            {"account_id": "bs1", "account_type": "broker", "label": "БС", "fresh": True, "available_rub": 50_000.0, "funding_note": None},
            {"account_id": "iis1", "account_type": "iis3", "label": "ИИС-3", "fresh": True, "available_rub": 273_000.0, "funding_note": "ИИС-3: кэш 273 000 ₽."},
        ],
    })
    html_dual = client.get("/").text
    assert 'id="acc-mobile-bar"' in html_dual
    assert "@media (min-width: 761px) { #acc-mobile-bar { display: none; } }" in html_dual
    assert "\n    #acc-mobile-bar { display: none; }" not in html_dual
    pos_bs = html_dual.index('data-acc-group="broker"')
    pos_iis = html_dual.index('data-acc-group="iis3"')
    assert pos_bs < pos_iis
    # «Доступно» из free_money: на БС −3 000 ₽ запас (50k→47k), на ИИС-3 без запаса (273k→273k)
    assert "Доступно ≈47\u00a0000 ₽" in html_dual
    assert "Доступно ≈273\u00a0000 ₽" in html_dual
    assert "без НДФЛ (ИИС-3)" in html_dual
    assert "✕ Не предлагать · БС" in html_dual
    assert "✕ Не предлагать · ИИС-3" in html_dual

    # 3. Медвежий: резерв LQDT (10%) добирается приоритетно кэшем БС, остаток — с ИИС-3.
    db.set_state("market_regime", {
        "regime": "bear", "date": today_iso, "close": 2400.0, "sma50": 2600.0, "diff_pct": -7.7,
    })
    html_bear = client.get("/").text
    assert "Доступно ≈0 ₽" in html_bear
    import fees
    eqmx_net = round(40_000.0 * (1.0 - fees.fund_side_fee_pct(cu.today_msk()) / 100.0))
    iis_expected = f"{264_000 + eqmx_net:,}".replace(",", "\u00a0")
    assert f"Доступно ≈{iis_expected} ₽" in html_bear
    bs_html = html_bear.split('data-acc-group="broker"', 1)[1].split('data-acc-group="iis3"', 1)[0]
    iis_html = html_bear.split('data-acc-group="iis3"', 1)[1]
    assert "LQDT" in bs_html
    assert "LQDT" in iis_html
    assert "RU000A10SAME" in iis_html


def test_stage3_iis_contributions_ui_and_endpoints(tmp_path, monkeypatch):
    from io import BytesIO
    from openpyxl import Workbook
    import app as app_module
    import calendar_utils as cu

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "stage3-e2e.db")
    db.init_db()
    monkeypatch.setattr(app_module, "BASE_DIR", tmp_path)
    monkeypatch.setattr(app_module, "_run_full_chain", lambda *a, **k: {"cashflows": {}, "problems": []})
    monkeypatch.setattr(app_module.bond_swap, "run", lambda **kw: {"status": "ok"})

    # 1. На одном БС (без ИИС-3) нет hairline-лимита и кнопки + Пополнение ИИС
    db.upsert_account({"account_id": "DEMOBS", "account_type": "broker", "label": "БС", "cash_rub": 20_000.0, "report_date": cu.today_msk().isoformat()})
    db.set_state("account", {"cash_rub": 20_000.0, "report_date": cu.today_msk().isoformat()})
    html_single = client.get("/").text
    assert 'id="iis-limit-wrap"' not in html_single
    assert 'id="iis-contrib-dialog"' not in html_single

    # 2. Загрузка периодного отчёта ИИС-3 с 400 000 + 2 000 ₽
    cur_year = cu.today_msk().year
    wb = Workbook()
    ws = wb.active
    ws.append([None, f"Отчет Банка ВТБ (ПАО) за период с 01.01.{cur_year} по 06.12.{cur_year} (на ведение ИИС)"])
    ws.append([None, "№ и дата Соглашения", "DEMOIS2"])
    ws.append([None, "Договор на ведение индивидуального инвестиционного счета", "12.04.2025"])
    ws.append([None, "№ субсчета:", "DEMOIS2"])
    ws.append([None, "Движение денежных средств"])
    ws.append([f"10.02.{cur_year}", 400_000.0, "RUR", "Зачисление денежных средств"])
    ws.append([f"12.03.{cur_year}", 2_000.0, "RUR", "Пополнение ИИС"])
    ws.append([None, "Отчёт об остатках денежных средств"])
    ws.append([None, "Валюта", "Основной рынок", "Срочный рынок", "Внебирж. рынок", "Итого", "Основной рынок", "Срочный рынок", "Внебирж. рынок", "Итого"])
    ws.append([None, "RUR", 402_000.0, 0.0, 0.0, 402_000.0, 402_000.0, 0.0, 0.0, 402_000.0])
    ws.append([None, "Сумма денежных средств (в рублях РФ по Курсу)", 402_000.0, 0.0, 0.0, 402_000.0, 402_000.0, 0.0, 0.0, 402_000.0])
    ws.append([None, "Отчёт об остатках ценных бумаг"])
    ws.append([None, "Наименование ценной бумаги, № гос. регистрации, ISIN", "Площадка", "Входящий остаток (шт)", "Изменение за период", "Исходящий остаток (шт)", "Плановый исходящий остаток (шт)", "Валюта", "Цена закрытия на конец периода", "НКД", "Оценка исходящего остатка (руб.)"])
    ws.append([None, "ОБЛИГАЦИЯ"])
    ws.append([None, "ТестЛикв, 4B02-01, RU000A10SAM0", "Фондовый рынок ПАО «Московская биржа»", 10.0, 0.0, 10.0, 10.0, "RUR", 100.0, 0.0, 10_000.0])
    buf = BytesIO()
    wb.save(buf)
    iis_bytes = buf.getvalue()

    for _ in range(2):  # повторная загрузка без дублей
        r_up = client.post(
            "/api/upload-report",
            headers=auth_headers(),
            files=[("files", ("iis.xlsx", iis_bytes, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"))],
        )
        assert r_up.status_code == 200

    html_dual = client.get("/").text
    assert 'id="iis-limit-wrap"' in html_dual
    assert 'id="btn-iis-contrib"' not in html_dual
    assert 'id="iis-contrib-dialog"' not in html_dual
    assert "iis-limit-ring is-full" in html_dual
    assert "лимит выбран" not in html_dual
    assert "402\u00a0000 / 400\u00a0000 ₽" in html_dual

    # 3. Ручное добавление и удаление через API (отчётную запись удалить нельзя, ручную можно)
    rep_rows = db.get_iis_contributions(year=cur_year)
    assert len(rep_rows) == 2
    r_del_rep = client.delete(f"/api/iis/contributions/{rep_rows[0]['id']}", headers=auth_headers())
    assert r_del_rep.status_code == 404

    r_add = client.post(
        "/api/iis/contributions",
        headers={**auth_headers(), "Content-Type": "application/json"},
        json={"account_id": "DEMOIS2", "op_date": f"05.05.{cur_year}", "amount_rub": 15_000, "comment": "тест"},
    )
    assert r_add.status_code == 200
    cid = r_add.json()["contribution"]["id"]
    r_del = client.delete(f"/api/iis/contributions/{cid}", headers=auth_headers())
    assert r_del.status_code == 200
    assert len(db.get_iis_contributions(year=cur_year)) == 2



def test_risk_sees_short_issuer_names_and_rate_risk():
    """«ТД РКС 2Р5» не даёт алиаса, но риск и концентрация у неё должны считаться; рост ставок — отдельной строкой."""
    import risk
    portfolio = [
        {"name": "ОФЗ 26238", "sec_type": "bond", "value": 500_000.0, "live_price": 50.2, "ytm": 16.68,
         "duration_days": 2557},
        {"name": "ТД РКС 2Р5", "sec_type": "bond", "value": 300_000.0, "live_price": 40.0, "ytm": 30.0},
        {"name": "ЛУКОЙЛ 3", "sec_type": "bond", "value": 200_000.0, "live_price": 95.0, "ytm": 12.0},
    ]
    result = risk.overview(portfolio, lambda i: i["value"])
    titles = {r["title"]: r for r in result["rows"]}
    assert "Рискованные облигации" in titles          # было бы пропущено: у имени «ТД РКС» нет алиаса
    assert titles["Рискованные облигации"]["value"] == "30%"
    assert "Рост ставок" in titles
    assert titles["Крупнейший эмитент"]["note"].lower().startswith("тд ркс")


def test_disclosure_upgrades_interest_when_issuer_becomes_known():
    """Строка, сохранённая до появления ИНН (interest=0), должна подняться, когда эмитент стал известен."""
    import sqlite3
    from datetime import datetime, timezone
    import disclosure_feed as df

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    items = [{"msg_id": 991001, "published": now, "org": "ПАО Тест", "inn": "7700999001",
              "title": "Событие", "event_date": now[:10], "url": "u"}]
    with sqlite3.connect(db.raw_news_path()) as c:
        c.executescript(df._SCHEMA)
        c.execute("DELETE FROM disclosures WHERE msg_id = 991001")
    assert df.save(items, {}, set())                      # ИНН ещё не знали — interest=0
    with sqlite3.connect(db.raw_news_path()) as c:
        assert c.execute("SELECT secid, interest FROM disclosures WHERE msg_id=991001").fetchone() == (None, 0)
    assert df.save(items, {"7700999001": "TST"}, set()) == []   # повтор не «новое сообщение»
    with sqlite3.connect(db.raw_news_path()) as c:
        assert c.execute("SELECT secid, interest FROM disclosures WHERE msg_id=991001").fetchone() == ("TST", 1)
        c.execute("DELETE FROM disclosures WHERE msg_id = 991001")


def test_dual_accounts_show_common_block_notes(tmp_path, monkeypatch):
    """При двух колонках предупреждения/валютная подсказка блока «Купить» должны быть видны (а не только в одной колонке)."""
    import app as app_module
    import bond_swap as bs
    import calendar_utils as cu

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "dual-notes.db")
    db.init_db()
    monkeypatch.setattr(app_module, "BASE_DIR", tmp_path)
    today = cu.today_msk().isoformat()
    db.upsert_account({"account_id": "bs1", "account_type": "broker", "label": "БС", "cash_rub": 50_000.0,
                       "cash_rub_only": 50_000.0, "report_date": today})
    db.upsert_account({"account_id": "iis1", "account_type": "iis3", "label": "ИИС-3", "cash_rub": 100_000.0,
                       "cash_rub_only": 100_000.0, "report_date": today, "opened_at": "2026-02-01"})
    db.set_state("account", {"cash_rub": 50_000.0, "cash_rub_only": 50_000.0, "report_date": today})
    db.save_portfolio([{"account_id": "bs1", "isin": "SU26243", "secid": "SU26243", "name": "ОФЗ 26243",
                        "sec_type": "bond", "quantity": 200, "currency": "RUB", "duration_days": 2000,
                        "value_rub": 200_000.0}], account_id="bs1")
    db.save_portfolio([{"account_id": "iis1", "isin": "SU26244", "secid": "SU26244", "name": "ОФЗ 26244",
                        "sec_type": "bond", "quantity": 100, "currency": "RUB", "duration_days": 1500,
                        "value_rub": 100_000.0}], account_id="iis1")
    db.set_state("market_regime", {"regime": "bull", "date": today, "close": 2800.0, "sma50": 2700.0, "diff_pct": 3.7})
    monkeypatch.setattr(bs, "merged_view", lambda **kw: {
        "rows": [], "sources": [], "fx_cash_lines": ["На счёте есть 100 $ — хватает на одну валютную бумагу."],
        "note": "Сначала проверьте предложенные замены в блоке «Продать».", "dual_summary": [],
    })
    monkeypatch.setattr(app_module.bond_picker, "blocked_line", lambda: "Часть бумаг: тест")
    html = client.get("/").text
    assert html.count("Сначала проверьте предложенные замены") == 1
    # Скрытый список отказов на сайте временно не показываем (11.12)
    assert "Часть бумаг: тест" not in html
    assert "Часть бумаг временно не предлагаю" not in html
    assert "хватает на одну валютную бумагу" in html

    # Нет групп покупок (денег меньше 1000 ₽ и подходящих бумаг нет) — общий блок не должен задвоиться старой веткой
    db.upsert_account({"account_id": "bs1", "account_type": "broker", "label": "БС", "cash_rub": 500.0,
                       "cash_rub_only": 500.0, "report_date": today})
    db.upsert_account({"account_id": "iis1", "account_type": "iis3", "label": "ИИС-3", "cash_rub": 500.0,
                       "cash_rub_only": 500.0, "report_date": today, "opened_at": "2026-02-01"})
    html_empty = client.get("/").text
    assert html_empty.count("Сначала проверьте предложенные замены") == 1
    assert "Часть бумаг: тест" not in html_empty


def test_disclosure_marks_suspect_only_when_messages_present_but_parse_fails(monkeypatch):
    """Пустой выходной день — не сбой; страница с датами сообщений, которую не удалось разобрать, — сбой."""
    import httpx
    import data_guard
    import disclosure_feed as df

    monkeypatch.setattr(df, "_paused_until", None)
    monkeypatch.setattr(df.time, "sleep", lambda s: None)
    monkeypatch.setattr(df, "send_telegram", lambda path=None: 0)
    monkeypatch.setattr(df, "fill_bodies", lambda *a, **k: 0)
    data_guard.reset_memory()

    def poll(page: str) -> dict:
        db.set_state(data_guard.STATE_KEY, {})
        client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=page)))
        df.poll(client=client, maps=({}, set(), set()))
        return (db.get_state(data_guard.STATE_KEY) or {}).get("azipi") or {}

    assert not poll("<html><body><p>Сообщений за дату нет</p></body></html>").get("suspects")
    broken = poll('<div class="date">01.12.2026 10:00:00</div><div class="messages-subjects">новая вёрстка</div>')
    assert broken.get("suspects")


def test_unified_picker_showcase_and_lqdt_sell_invariant_dual_accounts(monkeypatch, tmp_path):
    """Единый подбор + гибкий буфер LQDT + жёсткий инвариант: без реальных покупок нет «Продать LQDT»."""
    from datetime import date as _date
    import app as app_module
    import bond_picker as bp
    import calendar_utils

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "dual-showcase.db")
    db.init_db()
    monkeypatch.setattr(app_module, "auth_dependency", lambda request: None)
    monkeypatch.setattr(bp, "today_msk", lambda now=None: _date(2026, 12, 12))
    # market_regime.current читает calendar_utils.today_msk; саму функцию режима не подменяем.
    monkeypatch.setattr(calendar_utils, "today_msk", lambda now=None: _date(2026, 12, 12))
    today = "2026-12-12"

    # Резерв 15% сначала на ИИС (60k LQDT — не продаём). Избыток остаётся на БС.
    db.upsert_account({"account_id": "BS1", "account_type": "broker", "label": "БС", "cash_rub": 0.0,
                       "cash_rub_only": 0.0, "report_date": today})
    db.upsert_account({"account_id": "IIS1", "account_type": "iis3", "label": "ИИС-3", "cash_rub": 0.0,
                       "cash_rub_only": 0.0, "report_date": today, "opened_at": "2026-02-01"})
    db.save_portfolio([
            {"account_id": "BS1", "isin": "RU000A1014L8", "secid": "LQDT", "name": "ВИМ — Ликвидность",
             "sec_type": "stock", "quantity": 1000, "currency": "RUB", "report_price": 165.0, "value_rub": 165_000.0},
            {"account_id": "BS1", "isin": "RU000A10GOLD", "secid": "TGLD", "name": "Т-Капитал Золото",
             "sec_type": "stock", "quantity": 500, "currency": "RUB", "report_price": 100.0, "value_rub": 50_000.0},
            {"account_id": "BS1", "isin": "RU000CORP1", "secid": "CORP1", "name": "Корп 1",
             "sec_type": "bond", "quantity": 725, "currency": "RUB", "report_price": 1000.0, "value_rub": 725_000.0},
        ], account_id="BS1")
    db.save_portfolio([
            {"account_id": "IIS1", "isin": "RU000A1014L8", "secid": "LQDT", "name": "ВИМ — Ликвидность",
             "sec_type": "stock", "quantity": 360, "currency": "RUB", "report_price": 166.67, "value_rub": 60_000.0},
        ], account_id="IIS1")
    db.set_state("market_regime", {"regime": "bear", "date": today, "close": 2300.0, "sma50": 2450.0, "diff_pct": -6.1})

    # 1) Когда на обоих счетах ТОЛЬКО справочные showcase (нет реальных покупок) — на ИИС-3 НЕТ «Продать LQDT»!
    (sh_bs, sh_iis) = db.save_bond_picks([
        {"run_id": "u1", "kind": "showcase", "account_id": "BS1", "account_type": "broker",
         "isin": "RU000SH_BS", "secid": "SH_BS", "name": "Лучшая БС", "emitter_id": "E1",
         "quantity": 10, "price_limit": 99.0, "cost_rub": 10_000.0, "yield_pct": 18.0,
         "rating": "AA", "free_rub": 0.0, "text": "", "details": {"showcase": True, "ceiling_rub": 10_000.0, "kind": "corp"}},
        {"run_id": "u1", "kind": "showcase", "account_id": "IIS1", "account_type": "iis3",
         "isin": "RU000SH_IIS", "secid": "SH_IIS", "name": "Лучшая ИИС", "emitter_id": "E2",
         "quantity": 10, "price_limit": 99.0, "cost_rub": 10_000.0, "yield_pct": 17.5,
         "rating": "AA", "free_rub": 60_000.0, "text": "",
         "details": {"showcase": True, "ceiling_rub": 10_000.0, "kind": "corp", "unit_rub": 1025.0, "lot_size": 1, "lot_rub": 1025.0}},
    ])
    html_only_sh = client.get("/").text
    assert "справочно" in html_only_sh and "на купоны" in html_only_sh
    assert "1 лот ≈1\u00a0025 ₽" in html_only_sh
    assert "Лучшая БС" in html_only_sh and "Лучшая ИИС" in html_only_sh
    assert "Продать LQDT" not in html_only_sh

    # Проверка API-контракта для showcase: /bought -> 404, /mute и /cancel -> 200
    assert client.post(f"/api/bond-picks/{sh_bs}/bought", headers={"X-Requested-With": "XMLHttpRequest"}, json={}).status_code == 404
    assert client.post(f"/api/bond-picks/{sh_bs}/mute", headers={"X-Requested-With": "XMLHttpRequest"}).status_code == 200
    visible, muted = client.get("/").text.split('id="pick-mutes"', 1)
    assert "Лучшая БС" not in visible and "Лучшая БС" in muted
    assert f"bondPick({sh_bs}, 'cancel'" in muted
    assert client.post(f"/api/bond-picks/{sh_bs}/cancel", headers={"X-Requested-With": "XMLHttpRequest"}).status_code == 200
    assert "Лучшая БС" in client.get("/").text

    # 2) Реальная покупка ОФЗ на БС на 45 000 ₽: продажа LQDT только на БС и только на эту сумму.
    db.save_bond_picks([
        {"run_id": "u2", "kind": "showcase", "account_id": "IIS1", "account_type": "iis3",
         "isin": "RU000SH_IIS", "secid": "SH_IIS", "name": "Лучшая ИИС", "emitter_id": "E2",
         "quantity": 10, "price_limit": 99.0, "cost_rub": 10_000.0, "yield_pct": 17.5,
         "rating": "AA", "free_rub": 0.0, "text": "", "details": {"showcase": True, "ceiling_rub": 10_000.0, "kind": "corp"}},
        {"run_id": "u2", "kind": "pick", "account_id": "BS1", "account_type": "broker",
         "isin": "SU26248RMFS3", "secid": "SU26248RMFS3", "name": "ОФЗ 26248", "emitter_id": "OFZ",
         "quantity": 50, "price_limit": 89.5, "cost_rub": 45_000.0, "yield_pct": 15.2,
         "rating": "AAA", "free_rub": 75_000.0, "text": "", "details": {"kind": "ofz", "no": 1}},
    ])
    html_real = client.get("/").text
    assert "ОФЗ 26248" in html_real
    assert "под покупки" in html_real
    assert "избыток LQDT сверх резерва" in html_real


def test_portfolio_summary_splits_lqdt_and_gold_from_equities(tmp_path, monkeypatch):
    import app as app_module
    import calendar_utils as cu

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "summary-split.db")
    db.init_db()
    today = cu.today_msk().isoformat()
    db.upsert_account({"account_id": "BS1", "account_type": "broker", "label": "БС", "cash_rub": 5_000.0, "report_date": today})
    db.set_state("account", {"cash_rub": 5_000.0, "report_date": today})

    items_with_eq = [
        {"account_id": "BS1", "account_type": "broker", "isin": "RU000A10LQDT", "secid": "LQDT", "name": "ВИМ Ликвидность",
         "sec_type": "stock", "quantity": 100, "live_price": 1_000.0, "currency": "RUB"},
        {"account_id": "BS1", "account_type": "broker", "isin": "RU000A10GOLD", "secid": "TGLD", "name": "Т-Капитал Золото",
         "sec_type": "stock", "quantity": 50, "live_price": 1_000.0, "currency": "RUB"},
        {"account_id": "BS1", "account_type": "broker", "isin": "RU000A10EQMX", "secid": "EQMX", "name": "ВИМ Индекс Мосбиржи",
         "sec_type": "stock", "quantity": 25, "live_price": 1_000.0, "currency": "RUB"},
        {"account_id": "BS1", "account_type": "broker", "isin": "SU26243", "secid": "SU26243", "name": "ОФЗ 26243",
         "sec_type": "bond", "quantity": 100, "live_price": 100.0, "facevalue": 1_000.0, "accruedint": 0.0, "currency": "RUB", "ytm": 15.0},
    ]
    s1 = app_module._portfolio_summary(items_with_eq)
    assert s1["equity_value_rub"] == pytest.approx(25_000.0)
    assert s1["stock_value_rub"] == pytest.approx(25_000.0)
    assert s1["money_value_rub"] == pytest.approx(100_000.0)
    assert s1["gold_value_rub"] == pytest.approx(50_000.0)
    assert s1["bond_value_rub"] == pytest.approx(100_000.0)
    assert s1["stock_count"] == 1

    db.save_portfolio(items_with_eq, account_id="BS1")
    html1 = client.get("/").text
    assert "Резерв LQDT" in html1
    assert "Золото" in html1
    assert "Акции" in html1

    # Если настоящих акций (EQMX и др.) нет — в легенде строки «Акции» быть не должно
    items_no_eq = [x for x in items_with_eq if x["secid"] != "EQMX"]
    s2 = app_module._portfolio_summary(items_no_eq)
    assert s2["equity_value_rub"] == 0.0
    db.save_portfolio(items_no_eq, account_id="BS1")
    html2 = client.get("/").text
    legend_block = html2[html2.index('class="alloc-legend"'):html2.index('class="alloc-legend"') + 900]
    assert "Резерв LQDT" in legend_block
    assert "Золото" in legend_block
    assert "Акции" not in legend_block


def test_tax_wash_done_endpoint_and_ui_and_iis_transfer_hint(tmp_path, monkeypatch):
    import app as app_module
    import calendar_utils as cu
    # Сценарий декабрьской подготовки к переводу, независимо от даты запуска тестов.
    from datetime import date
    monkeypatch.setattr(cu, "today_msk", lambda now=None: date(2026, 12, 14))

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "wash-transfer.db")
    db.init_db()
    cur_year = cu.today_msk().year
    today = cu.today_msk().isoformat()
    db.upsert_account({"account_id": "BS1", "account_type": "broker", "label": "БС", "cash_rub": 10_000.0, "report_date": today})
    db.upsert_account({"account_id": "IIS1", "account_type": "iis3", "label": "ИИС-3", "cash_rub": 20_000.0, "report_date": today, "opened_at": f"{cur_year}-01-10"})
    db.set_state("account", {"cash_rub": 10_000.0, "report_date": today})

    db.save_portfolio([
        {"account_id": "BS1", "account_type": "broker", "isin": "RU000A10LQDT", "secid": "LQDT",
         "name": "ВИМ Ликвидность", "sec_type": "stock", "quantity": 100, "live_price": 1_000.0, "currency": "RUB"},
        {"account_id": "IIS1", "account_type": "iis3", "isin": "SU29014", "secid": "SU29014",
         "name": "ОФЗ 29014", "sec_type": "bond", "quantity": 20, "live_price": 100.0, "facevalue": 1_000.0, "currency": "RUB"},
    ], account_id="BS1")

    headers = {**auth_headers(), "X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
    r_on = client.post(
        "/api/tax/wash-done",
        headers=headers,
        json={"year": cur_year, "key": "SU26247RMFS5", "name": "ОФЗ 26247", "done": True, "loss_rub": 11762, "applied_loss_rub": 11762},
    )
    assert r_on.status_code == 409
    assert not db.get_state("tax_december")
    # Старые отметки можно снять после перехода на проверку версии.
    db.set_state("tax_december", {str(cur_year): {"done_wash": {"SU26247RMFS5": {"loss_rub": 11762}}}})

    r_off = client.post(
        "/api/tax/wash-done",
        headers=headers,
        json={"year": cur_year, "key": "SU26247RMFS5", "done": False},
    )
    assert r_off.status_code == 200
    st2 = db.get_state("tax_december") or {}
    assert "SU26247RMFS5" not in (st2.get(str(cur_year), {}).get("done_wash") or {})

    # ИИС-3 с неиспользованным лимитом и подходящим LQDT на БС -> collapsible .iis-transfer-hint в колонке ИИС-3
    html = client.get("/").text
    assert 'class="iis-transfer-hint"' in html
    assert "Пополнение ИИС-3 · нужны свежие отчёты" in html


def test_index_zero_network_fx_and_tax_panel_fast(tmp_path, monkeypatch):
    import moex_client as mc
    import calendar_utils as cu

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "no-net-index.db")
    db.init_db()
    today = cu.today_msk().isoformat()
    db.upsert_account({"account_id": "BS1", "account_type": "broker", "label": "БС", "cash_rub": 15_000.0, "report_date": today})
    db.set_state("account", {"cash_rub": 15_000.0, "report_date": today})
    db.save_portfolio([
        {"account_id": "BS1", "account_type": "broker", "isin": "RU000FX1", "secid": "FX1",
         "name": "ЮаньОбл", "sec_type": "bond", "faceunit": "CNY", "currency": "CNY",
         "facevalue": 1000.0, "quantity": 10, "live_price": 100.0, "value_rub": 120_000.0, "duration_days": 600},
    ], account_id="BS1")
    db.set_state("tax_report", {str(cu.today_msk().year): {
        "period_end": today, "taxable_base_rub": 10_000.0, "tax_accrued_rub": 1_300.0,
        "tax_paid_rub": 0.0, "tax_to_pay_rub": 1_300.0, "tax_to_refund_rub": 0.0,
    }})

    def _boom(*a, **k):
        raise AssertionError("GET / must not make synchronous FX or MOEX cashflow network calls")

    monkeypatch.setattr(mc, "get_currency_rate", _boom)
    monkeypatch.setattr(mc, "fx_rate", _boom)
    monkeypatch.setattr(mc, "calculate_cashflows", _boom)
    res = client.get("/")
    assert res.status_code == 200
    assert "ЮаньОбл" in res.text

    # Если целевой портфель скрыт (например, отчёт старше 14 дн.), .overview получает is-no-target (P1-1)
    from datetime import timedelta
    stale_day = (cu.today_msk() - timedelta(days=20)).isoformat()
    db.upsert_account({"account_id": "BS1", "account_type": "broker", "label": "БС", "cash_rub": 15_000.0, "report_date": stale_day})
    db.set_state("account", {"cash_rub": 15_000.0, "report_date": stale_day})
    res_stale = client.get("/")
    assert res_stale.status_code == 200
    assert 'id="target-portfolio"' not in res_stale.text
    assert "overview is-no-target" in res_stale.text

    # Монкипатч app.position_value тоже учитывается _site_position_value
    import app as app_module
    monkeypatch.setattr(app_module, "position_value", lambda it: 777_000.0)
    assert app_module._site_position_value({"isin": "RU000FX1"}) == 777_000.0


def test_polygonal_overview_crypto_core_and_december_piggybank(tmp_path, monkeypatch):
    import json
    import app as app_module
    import bybit_balance
    import calendar_utils as cu
    import moex_client as mc

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "poly-core.db")
    db.init_db()
    today = cu.today_msk().isoformat()
    db.upsert_account({"account_id": "BS1", "account_type": "broker", "label": "БС", "cash_rub": 25_000.0, "report_date": today})
    db.upsert_account({"account_id": "IIS1", "account_type": "iis3", "label": "ИИС-3", "cash_rub": 15_000.0, "report_date": today, "opened_at": "2026-01-10"})
    db.set_state("account", {"cash_rub": 25_000.0, "report_date": today})
    db.save_portfolio([
        {"account_id": "BS1", "account_type": "broker", "isin": "RU000A10LQDT", "secid": "LQDT",
         "name": "ВИМ Ликвидность", "sec_type": "stock", "currency": "RUB", "quantity": 200, "live_price": 1_000.0, "value_rub": 200_000.0},
        {"account_id": "BS1", "account_type": "broker", "isin": "SU26243RMFS4", "secid": "SU26243RMFS4",
         "name": "ОФЗ 26243", "sec_type": "bond", "currency": "RUB", "quantity": 400, "live_price": 100.0, "facevalue": 1_000.0, "value_rub": 400_000.0, "duration_days": 2000},
    ], account_id="BS1")
    db.save_portfolio([
        {"account_id": "IIS1", "account_type": "iis3", "isin": "RU000CORP", "secid": "CORP1",
         "name": "КорпИИС", "sec_type": "bond", "currency": "RUB", "quantity": 200, "live_price": 100.0, "facevalue": 1_000.0, "value_rub": 200_000.0, "duration_days": 500},
    ], account_id="IIS1")
    db.add_manual_iis_contribution("IIS1", f"{cu.today_msk().year}-01-15", 400_000.0)
    db.set_state("market_regime", {"regime": "bear", "date": today, "close": 2350.0, "sma50": 2450.0, "diff_pct": -4.0})

    monkeypatch.setattr(mc, "cached_fx_rate", lambda c: 100.0 if c == "USD" else None)
    monkeypatch.setattr(mc, "stale_fx_rate", lambda c: 100.0 if c == "USD" else None)
    monkeypatch.setattr(mc, "calculate_cashflows", lambda *a, **k: {"flows": []})

    # Без Bybit crypto_core отсутствует; вёрстка чистая без hero-foot и легенды Купоны в календаре; без повторной сводки по взносам
    monkeypatch.setattr(bybit_balance, "site_view", lambda: None)
    html_no_crypto = client.get("/").text
    assert 'class="hero-foot"' not in html_no_crypto
    assert "Погашения и амортизация" not in html_no_crypto
    assert "Копилка ИИС-3" not in html_no_crypto and "Взносы для вычета" not in html_no_crypto
    assert 'id="iis-limit-wrap"' in html_no_crypto
    card_no_c = json.loads(html_no_crypto.split('id="target-card-data" type="application/json">', 1)[1].split("</script>", 1)[0])
    assert "crypto_core" not in card_no_c

    # При подключённом Bybit 47.62 USDT в target-card-data появляется crypto_core (5% Вариант А) и не меняет 7 корзин
    monkeypatch.setattr(bybit_balance, "site_view", lambda: {"amount": 47.62, "funding": [], "checked_label": "13.12", "failed": False})
    html_with_crypto = client.get("/").text
    card_with_c = json.loads(html_with_crypto.split('id="target-card-data" type="application/json">', 1)[1].split("</script>", 1)[0])
    assert len(card_with_c["buckets"]) == 7
    core = card_with_c["crypto_core"]
    assert core["amount_usdt"] == pytest.approx(47.62)
    assert core["target"] == 5.0
    assert core["value_rub"] == pytest.approx(4762.0)
    assert core["gap_rub"] > 0

    # Проверка реального связывания GET / -> ldv.portfolio_marks(portfolio, cards=...) -> iis_signals.transfer_hint:
    # сбрасываем лимит ИИС, задаём бумаге БС близкую ЛДВ через ldv.set_manual_date -> она не попадает в sell_candidates
    import ldv
    with db.get_conn() as conn:
        conn.execute("DELETE FROM iis_contributions")
    db.save_portfolio([
        {"account_id": "BS1", "account_type": "broker", "isin": "RU000A10LQDT", "secid": "LQDT",
         "name": "ВИМ Ликвидность", "sec_type": "stock", "currency": "RUB", "quantity": 100, "live_price": 1_000.0, "value_rub": 100_000.0},
        {"account_id": "BS1", "account_type": "broker", "isin": "RU000BSLDV", "secid": "BSLDV",
         "name": "КорпБлизЛДВ", "sec_type": "bond", "currency": "RUB", "quantity": 150, "live_price": 100.0, "facevalue": 1_000.0, "value_rub": 150_000.0, "duration_days": 600},
    ], account_id="BS1")
    from datetime import timedelta
    buy_for_soon_ldv = (cu.today_msk() - timedelta(days=3 * 365 - 60)).isoformat()
    ldv.set_manual_date("RU000BSLDV", buy_for_soon_ldv, qty=150)
    for account in db.get_accounts():
        db.upsert_account({**account, "period_from": f"{cu.today_msk().year}-01-01"})
    html_hint = client.get("/").text
    hint_block = html_hint.split('class="iis-transfer-hint"', 1)[1].split("</details>", 1)[0]
    assert "ВИМ Ликвидность" in hint_block
    assert "КорпБлизЛДВ" not in hint_block


def test_tax_post_wash_header_summary_and_zero_credit_label(tmp_path, monkeypatch):
    """F1/F2: когда все wash-бумаги отмечены «Сделал», шапка и #tax-body показывают остаток после продаж; done_at<=period_end помечен честно."""
    import app as app_module
    import calendar_utils as cu
    import tax_december as td

    _freeze_db_today(monkeypatch, "2026-12-13", app_module, cu, td)
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "tax-ui.db")
    db.init_db()
    cur_year = cu.today_msk().year
    db.upsert_account({"account_id": "BS1", "account_type": "broker", "label": "БС", "cash_rub": 10_000.0, "report_date": f"{cur_year}-12-10"})
    db.save_portfolio([
        {"account_id": "BS1", "account_type": "broker", "isin": "SU26247RMFS5", "secid": "SU26247RMFS5",
         "name": "ОФЗ 26247", "sec_type": "bond", "currency": "RUB", "quantity": 100, "live_price": 78.0, "facevalue": 1_000.0, "value_rub": 78_000.0},
    ], account_id="BS1")
    monkeypatch.setattr(app_module.moex_client, "calculate_cashflows", lambda *a, **k: {"flows": []})
    db.set_state(td.TAX_REPORT_KEY, {str(cur_year): {
        "period_end": f"{cur_year}-12-08",
        "period_end_ddmm": "08.12",
        "taxable_base_rub": 20_000.0,
        "tax_accrued_rub": 2_600.0,
        "tax_paid_rub": 0.0,
        "tax_to_pay_rub": 2_600.0,
        "tax_to_refund_rub": 0.0,
    }})
    monkeypatch.setattr(td, "losers_from_snapshot", lambda y, allow_net=False: (
        [{"name": "ОФЗ 26247", "isin": "SU26247RMFS5", "secid": "SU26247RMFS5", "sec_type": "bond",
          "quantity": 100, "pct": -22.0, "value_rub": 78_000.0, "loss_rub": 11_762.0}],
        f"{cur_year}-12-09",
    ))
    db.set_state(td.STATE_KEY, {str(cur_year): {
        "losers": [{"name": "ОФЗ 26247", "isin": "SU26247RMFS5", "secid": "SU26247RMFS5", "sec_type": "bond",
                    "quantity": 100, "pct": -22.0, "value_rub": 78_000.0, "loss_rub": 11_762.0}],
        "done_wash": {"SU26247RMFS5": {"name": "ОФЗ 26247", "loss_rub": 11_762.0, "applied_loss_rub": 11_762.0, "done_at": f"{cur_year}-12-10T12:00:00"}},
    }})

    html_post = client.get("/").text
    tax_brief = html_post.split('class="tax-brief', 1)[1].split("</p>", 1)[0]
    assert "1\u00a0071" in tax_brief  # round((20000 - 11762) * 0.13) = 1071 ₽
    assert "После отмеченных продаж:" in html_post
    assert "к уплате останется ≈<b>1\u00a0071 ₽</b>" in html_post

    # Если done_at <= period_end — в строке «Уже выполнено» не вводим в заблуждение новым вычетом
    monkeypatch.setattr(td, "losers_from_snapshot", lambda y, allow_net=False: (
        [{"name": "ОФЗ 26247", "isin": "SU26247RMFS5", "secid": "SU26247RMFS5", "sec_type": "bond",
          "quantity": 100, "pct": -22.0, "value_rub": 78_000.0, "loss_rub": 11_762.0}],
        f"{cur_year}-12-09",
    ))
    db.set_state(td.STATE_KEY, {str(cur_year): {
        "losers": [{"name": "ОФЗ 26247", "isin": "SU26247RMFS5", "secid": "SU26247RMFS5", "sec_type": "bond",
                    "quantity": 100, "pct": -22.0, "value_rub": 78_000.0, "loss_rub": 11_762.0}],
        "done_wash": {"SU26247RMFS5": {"name": "ОФЗ 26247", "loss_rub": 11_762.0, "applied_loss_rub": 11_762.0, "done_at": f"{cur_year}-12-07T12:00:00"}},
    }})
    html_old = client.get("/").text
    assert "уже учтено в отчёте ВТБ" in html_old
    assert "После отмеченных продаж:" not in html_old


def test_december_piggybank_hides_broker_showcase_and_frameless_target_ui(tmp_path, monkeypatch):
    """В декабрьскую копилку ИИС-3 БС не показывает showcase-облигации; «Целевой портфель» без синей коробки и с корректным F3 JS."""
    from datetime import date as _date
    import app as app_module
    import bond_picker as bp

    import calendar_utils as cu
    _freeze_db_today(monkeypatch, "2026-12-13", app_module, cu, app_module.tax_december, bp)
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "dec-piggy-ui.db")
    db.init_db()
    monkeypatch.setattr(bp, "today_msk", lambda now=None: _date(2026, 12, 13))
    monkeypatch.setattr(app_module.moex_client, "calculate_cashflows", lambda *a, **k: {"flows": []})
    dec_today = "2026-12-13"
    db.upsert_account({"account_id": "BS1", "account_type": "broker", "label": "БС", "cash_rub": 0.0, "cash_rub_only": 0.0, "report_date": dec_today})
    db.upsert_account({"account_id": "IIS1", "account_type": "iis3", "label": "ИИС-3", "cash_rub": 0.0, "cash_rub_only": 0.0, "report_date": dec_today, "opened_at": "2026-01-15"})
    db.add_manual_iis_contribution("IIS1", "2026-01-20", 400_000.0)
    db.set_state("market_regime", {"regime": "bear", "date": dec_today, "close": 2350.0, "sma50": 2450.0, "diff_pct": -4.0})
    db.save_portfolio([
        {"account_id": "BS1", "account_type": "broker", "isin": "RU000LQDT", "secid": "LQDT", "name": "LQDT",
         "sec_type": "stock", "currency": "RUB", "quantity": 100, "live_price": 1500.0, "value_rub": 150_000.0},
        {"account_id": "BS1", "account_type": "broker", "isin": "SU26243", "secid": "SU26243", "name": "ОФЗ 26243",
         "sec_type": "bond", "currency": "RUB", "quantity": 500, "live_price": 100.0, "facevalue": 1000.0, "value_rub": 500_000.0, "duration_days": 2000},
    ], account_id="BS1")
    db.save_portfolio([
        {"account_id": "IIS1", "account_type": "iis3", "isin": "RU000CORP", "secid": "C_IIS", "name": "Корп ИИС",
         "sec_type": "bond", "currency": "RUB", "quantity": 60, "live_price": 100.0, "facevalue": 1000.0, "value_rub": 60_000.0, "duration_days": 600},
    ], account_id="IIS1")
    db.save_bond_picks([
        {"run_id": "sh1", "kind": "showcase", "account_id": "BS1", "account_type": "broker",
         "isin": "RU000BS_SH", "secid": "BS_SH", "name": "СкрытаяБС", "emitter_id": "E1",
         "quantity": 10, "price_limit": 99.0, "cost_rub": 10_000.0, "yield_pct": 16.0,
         "rating": "AAA", "free_rub": 0.0, "text": "", "details": {"showcase": True, "ceiling_rub": 50_000.0, "kind": "corp"}},
        {"run_id": "sh1", "kind": "showcase", "account_id": "IIS1", "account_type": "iis3",
         "isin": "RU000A100A82", "secid": "SU26228RMFS5", "name": "ОФЗ 26228", "emitter_id": "1228",
         "quantity": 10, "price_limit": 81.2, "cost_rub": 8_120.0, "yield_pct": 15.6,
         "rating": None, "free_rub": 0.0, "text": "", "details": {"showcase": True, "ceiling_rub": 50_000.0, "kind": "ofz"}},
        {"run_id": "sh1", "kind": "showcase", "account_id": "IIS1", "account_type": "iis3",
         "isin": "RU000IIS_SH", "secid": "IIS_SH", "name": "ПСБ 4Р-02", "emitter_id": "E2",
         "quantity": 10, "price_limit": 98.6, "cost_rub": 10_000.0, "yield_pct": 15.7,
         "rating": "AAA", "free_rub": 0.0, "text": "", "details": {"showcase": True, "ceiling_rub": 50_000.0, "kind": "corp"}},
    ])

    html = client.get("/").text
    bs_col = html.split('id="bond-pick"', 1)[1].split('id="bond-sell"', 1)[0]
    iis_col = html.split('id="bond-sell"', 1)[1].split('</section>', 1)[0]
    assert "СкрытаяБС" not in bs_col
    assert "Ждём январь" not in bs_col and "Копилка ИИС-3" not in bs_col
    assert "Лимит для вычета выбран" not in iis_col
    assert 'aria-label="Сигналы БС"' in bs_col and 'aria-label="Сигналы ИИС-3"' in iis_col
    assert "ОФЗ 26228" not in iis_col
    assert "ПСБ 4Р-02" in iis_col and "на купоны" in iis_col
    assert "Свободных денег нет" not in iis_col
    assert "ring-selector" not in html
    # Цель над календарём, пустые сектора не рисуем и оставляем зазор для крошечных.
    assert "clip-path: polygon" not in html
    assert "move('#rail', '#target-portfolio', '#calendar')" in html
    assert "max-width: 1220px" in html
    assert "Math.min(0.023,span*.14)" in html
    assert "if (!v) return" in html


def test_reversal_watch_banner_and_no_lqdt_sell_on_site(tmp_path, monkeypatch):
    """При подходе к SMA50 в bear сайт показывает баннер разворота (резерв 15%) и не предлагает продажу LQDT."""
    from datetime import date as _date
    import app as app_module
    import bond_picker as bp

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "rev-watch.db")
    db.init_db()
    today_iso = "2026-12-13"
    monkeypatch.setattr(bp, "today_msk", lambda now=None: _date(2026, 12, 13))
    monkeypatch.setattr(app_module.market_regime.cu, "today_msk", lambda now=None: _date(2026, 12, 13))
    monkeypatch.setattr(app_module.moex_client, "calculate_cashflows", lambda *a, **k: {"flows": []})
    db.set_state("market_regime", {
        "regime": "bear", "date": today_iso, "close": 2512.0, "sma50": 2500.0, "diff_pct": 0.5, "reversal_watch": True,
    })
    db.upsert_account({"account_id": "bs1", "account_type": "broker", "label": "БС", "cash_rub": 0.0, "cash_rub_only": 0.0, "report_date": today_iso})
    db.upsert_account({"account_id": "iis1", "account_type": "iis3", "label": "ИИС-3", "cash_rub": 0.0, "cash_rub_only": 0.0, "report_date": today_iso, "opened_at": "2026-01-15"})
    db.save_portfolio([
        {"account_id": "bs1", "account_type": "broker", "isin": "SU26243", "secid": "SU26243", "name": "ОФЗ 26243",
         "sec_type": "bond", "currency": "RUB", "quantity": 500, "live_price": 100.0, "facevalue": 1000.0, "value_rub": 500_000.0, "duration_days": 2000},
        {"account_id": "bs1", "account_type": "broker", "isin": "RU000LQDT", "secid": "LQDT", "name": "LQDT",
         "sec_type": "stock", "currency": "RUB", "quantity": 250_000, "live_price": 1.0, "value_rub": 250_000.0},
    ], account_id="bs1")
    db.save_portfolio([
        {"account_id": "iis1", "account_type": "iis3", "isin": "RU000CORP", "secid": "CORP1", "name": "Корп 1",
         "sec_type": "bond", "currency": "RUB", "quantity": 200, "live_price": 100.0, "facevalue": 1000.0, "value_rub": 200_000.0, "duration_days": 600},
        {"account_id": "iis1", "account_type": "iis3", "isin": "RU000LQDT", "secid": "LQDT", "name": "LQDT",
         "sec_type": "stock", "currency": "RUB", "quantity": 60_000, "live_price": 1.0, "value_rub": 60_000.0},
    ], account_id="iis1")

    html = client.get("/").text
    assert "Индекс у средней 50 дн." in html
    assert "+0,5%" in html
    assert "пауза на продажу LQDT" in html
    assert "Продать LQDT" not in html
    assert "excess_lqdt_funding" not in html




