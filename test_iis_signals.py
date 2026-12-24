"""Тесты Этапа 3: учёт пополнений ИИС-3 (лимит 400 тыс. ₽), сверка ручных отметок, покрытие года и 4 сигнала."""
from __future__ import annotations

from datetime import date

import pytest

import db
import iis_signals
import target_portfolio
import vtb_parser


def _setup_iis_db(tmp_path, monkeypatch, *, acc_id="DEMOIS2", opened_at="2026-01-10"):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "iis_stage3.db")
    db.init_db()
    db.upsert_account({"account_id": "DEMOBS", "account_type": "broker", "label": "БС", "report_date": "2026-12-06"})
    db.upsert_account({
        "account_id": acc_id,
        "account_type": "iis3",
        "label": "ИИС-3",
        "opened_at": opened_at,
        "report_date": "2026-12-06",
        "period_from": "2026-01-01",
    })


def test_iis_400k_plus_2k_idempotent_and_same_day_duplicates(tmp_path, monkeypatch):
    _setup_iis_db(tmp_path, monkeypatch)
    db.record_report_import("DEMOIS2", "2026-12-06", "h1", period_from="2026-01-01")

    ext = [
        {"date": "2026-02-10", "amount": 400_000.0, "currency": "RUR", "comment": "Зачисление денежных средств"},
        {"date": "2026-03-01", "amount": 2_000.0, "currency": "RUR", "comment": "Пополнение ИИС"},
        {"date": "2026-03-01", "amount": 100.0, "currency": "CNY", "comment": "Зачисление ДС в валюте"},
        {"date": "2026-03-02", "amount": -5_000.0, "currency": "RUR", "comment": "Вывод"},
    ]
    st1 = db.record_iis_contributions_from_report("DEMOIS2", ext)
    assert st1 == {"inserted": 2, "reconciled": 0, "skipped": 0}
    # Повторная загрузка того же отчёта дублей не создаёт
    st2 = db.record_iis_contributions_from_report("DEMOIS2", ext)
    assert st2 == {"inserted": 0, "reconciled": 0, "skipped": 2}
    # Перекрывающийся отчёт с другим комментарием на ту же дату и сумму тоже не создаёт дублей
    st_overlap = db.record_iis_contributions_from_report("DEMOIS2", [
        {"date": "2026-02-10", "amount": 400_000.0, "currency": "RUR", "comment": "Зачисление ДС по договору ВТБ"},
    ])
    assert st_overlap == {"inserted": 0, "reconciled": 0, "skipped": 1}

    cov = iis_signals.year_coverage(2026, today=date(2026, 12, 8))
    assert cov["total_rub"] == pytest.approx(402_000.0)
    assert cov["limit_reached"] is True
    assert cov["pct"] == 100.0
    assert cov["est_deduction_rub"] == pytest.approx(52_000.0)
    assert cov["label"] == "402\u00a0000 / 400\u00a0000 ₽ (лимит выбран)"

    # Два одинаковых пополнения в один день сохраняются оба, но повторный импорт не удваивает
    db.upsert_account({"account_id": "IIS2", "account_type": "iis3", "label": "ИИС-3 №2", "opened_at": "2026-02-01"})
    same_day = [
        {"date": "2026-04-05", "amount": 50_000.0, "currency": "RUR", "comment": "Зачисление ДС"},
        {"date": "2026-04-05", "amount": 50_000.0, "currency": "RUR", "comment": "Зачисление ДС"},
    ]
    assert db.record_iis_contributions_from_report("IIS2", same_day) == {"inserted": 2, "reconciled": 0, "skipped": 0}
    assert db.record_iis_contributions_from_report("IIS2", same_day) == {"inserted": 0, "reconciled": 0, "skipped": 2}
    rows_iis2 = db.get_iis_contributions(year=2026, account_id="IIS2")
    assert len(rows_iis2) == 2 and sum(r["amount_rub"] for r in rows_iis2) == pytest.approx(100_000.0)


def test_iis_manual_reconciliation_broker_isolation_and_multi_iis(tmp_path, monkeypatch):
    _setup_iis_db(tmp_path, monkeypatch)
    # Пополнение БС никогда не попадает в iis_contributions
    assert db.record_iis_contributions_from_report("DEMOBS", [
        {"date": "2026-05-01", "amount": 300_000.0, "currency": "RUR", "comment": "Зачисление"},
    ]) == {"inserted": 0, "reconciled": 0, "skipped": 0}
    with pytest.raises(ValueError, match="ИИС-3"):
        db.add_manual_iis_contribution("DEMOBS", "2026-05-01", 10_000.0)

    # Ручная отметка -> затем периодный отчёт с суммой ±3 дня заменяет manual -> report без двойного счёта
    man = db.add_manual_iis_contribution("DEMOIS2", "2026-05-11", 150_000.0, comment="Перевод")
    assert man["source"] == "manual"
    st = db.record_iis_contributions_from_report("DEMOIS2", [
        {"date": "2026-05-10", "amount": 150_000.0, "currency": "RUR", "comment": "Зачисление денежных средств"},
    ])
    assert st == {"inserted": 0, "reconciled": 1, "skipped": 0}
    all_rows = db.get_iis_contributions(year=2026)
    assert len(all_rows) == 1
    assert all_rows[0]["source"] == "report"
    assert all_rows[0]["op_date"] == "2026-05-10"
    assert db.delete_manual_iis_contribution(all_rows[0]["id"]) is False

    # Повторное ручное добавление близкого уже учтённого из отчёта пополнения отклоняется
    with pytest.raises(ValueError, match="уже учтено"):
        db.add_manual_iis_contribution("DEMOIS2", "2026-05-12", 150_000.0)

    # Удаление ручной записи работает
    man2 = db.add_manual_iis_contribution("DEMOIS2", "2026-06-01", 25_000.0)
    assert db.delete_manual_iis_contribution(man2["id"]) is True
    assert len(db.get_iis_contributions(year=2026)) == 1

    # Суммирование лимита 400к по нескольким открытым ИИС-3
    db.upsert_account({"account_id": "DEMOIS3", "account_type": "iis3", "label": "ИИС-3 №2", "opened_at": "2026-03-01", "report_date": "2026-12-06", "period_from": "2026-03-01"})
    db.add_manual_iis_contribution("DEMOIS3", "2026-07-01", 250_000.0)
    cov = iis_signals.year_coverage(2026, today=date(2026, 12, 8))
    assert cov["total_rub"] == pytest.approx(400_000.0)
    assert cov["limit_reached"] is True


def test_iis_year_coverage_partial_vs_full(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "iis_cov.db")
    db.init_db()
    db.upsert_account({
        "account_id": "IIS1",
        "account_type": "iis3",
        "label": "ИИС-3",
        "opened_at": "2025-04-12",
        "report_date": "2026-12-06",
        "period_from": "2026-12-06",  # загружен только 1-дневный отчёт
    })
    db.record_report_import("IIS1", "2026-12-06", "h_one_day", period_from="2026-12-06")
    db.record_iis_contributions_from_report("IIS1", [
        {"date": "2026-12-06", "amount": 50_000.0, "currency": "RUR", "comment": "Зачисление ДС"},
    ])
    cov_partial = iis_signals.year_coverage(2026, today=date(2026, 12, 8))
    assert cov_partial["all_covered"] is False
    assert cov_partial["is_partial"] is True
    assert cov_partial["label"] == "пополнено от 50\u00a0000 ₽"

    # Одна ручная строка не снимает is_partial при дырявом годе (F6)
    db.add_manual_iis_contribution("IIS1", "2026-03-01", 10_000.0)
    cov_manual = iis_signals.year_coverage(2026, today=date(2026, 12, 8))
    assert cov_manual["has_manual"] is True
    assert cov_manual["all_covered"] is False
    assert cov_manual["is_partial"] is True
    assert cov_manual["label"].startswith("пополнено от")

    # Дозагружаем периодный отчёт с 01.01 до 04.12 (пятница), а затем 07.12 (понедельник) — выходные склеиваются!
    db.record_report_import("IIS1", "2026-12-04", "h_full", period_from="2026-01-01")
    db.record_report_import("IIS1", "2026-12-07", "h_mon", period_from="2026-12-07")
    cov_full = iis_signals.year_coverage(2026, today=date(2026, 12, 8))
    assert cov_full["all_covered"] is True
    assert cov_full["is_partial"] is False
    assert "60\u00a0000 / 400\u00a0000 ₽" in cov_full["label"]


def test_iis_three_calendar_signals_idempotency_and_single_mode(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "iis_sigs.db")
    db.init_db()
    sent_msgs: list[str] = []
    send_ok = {"val": True}
    monkeypatch.setattr("tg_notifier.send_telegram_text", lambda txt, **kw: sent_msgs.append(txt) or send_ok["val"])

    # 1. Без ИИС-3 сигналы и site_summary полностью молчат
    assert iis_signals.site_summary(today=date(2026, 12, 8)) is None
    assert iis_signals.plan_items(today=date(2026, 12, 8)) == []
    assert iis_signals.run(today=date(2026, 12, 8))["status"] == "no_iis3"
    assert sent_msgs == []

    # 2. Открыт ИИС-3 от 2025-04-12 (lock_until = 2030-04-12) и второй от 2026-12-08 (lock_until = 2031-12-08)
    db.upsert_account({"account_id": "IIS_A", "account_type": "iis3", "label": "ИИС-3 А", "opened_at": "2025-04-12"})
    db.upsert_account({"account_id": "IIS_B", "account_type": "iis3", "label": "ИИС-3 Б", "opened_at": "2026-12-08"})
    db.add_manual_iis_contribution("IIS_A", "2025-12-10", 300_000.0)
    db.add_manual_iis_contribution("IIS_A", "2026-10-01", 100_000.0)

    # 2b. Сбой отправки не записывает флаг «отправлено»; повторный запуск досылает
    send_ok["val"] = False
    r_fail = iis_signals.run(today=date(2026, 3, 16))
    assert r_fail["sent"] == [] and "march_deduction:2026" in r_fail["pending"]
    send_ok["val"] = True
    sent_msgs.clear()

    # 2c. Мартовский сигнал (15..31 марта)
    r_mar = iis_signals.run(today=date(2026, 3, 16))
    assert r_mar["sent"] == ["march_deduction:2026"]
    assert "39\u00a0000 ₽" in sent_msgs[-1]
    assert iis_signals.run(today=date(2026, 3, 17))["sent"] == []

    # 2d. Декабрьский сигнал (осталось 300к из 400к)
    r_dec = iis_signals.run(today=date(2026, 12, 8))
    assert r_dec["sent"] == ["dec_window:2026"]
    assert "300\u00a0000 ₽" in sent_msgs[-1]

    # 2e. Сигнал за 30 дней до lock_until (2031-12-08 -> 2031-11-20)
    r_lock = iis_signals.run(today=date(2031, 11, 20))
    assert r_lock["sent"] == ["lock_expiry:IIS_B:2031-12-08"]
    lock_msg = sent_msgs[-1]
    assert "ВНУТРИ ИИС" in lock_msg
    assert "январь 2032" in lock_msg
    assert "пп. 2 п. 2 ст. 219.2 нк рф" in lock_msg.lower()

    # 2f. plan_items включает декабрьское окно и мартовский вычет
    dec_plan = iis_signals.plan_items(today=date(2026, 11, 15), months=2)
    assert any(d == date(2026, 12, 1) and "окно пополнения" in w for d, w, _ in dec_plan)


def test_vtb_parser_cash_movements_with_comment_and_currency(tmp_path):
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.append([None, "Отчет Банка ВТБ (ПАО) за период с 01.01.2026 по 06.12.2026 о сделках, операциях и состоянии счетов Клиента"])
    ws.append([None, "№ и дата Соглашения", "DEMOIS2"])
    ws.append([None, "Договор на ведение индивидуального инвестиционного счета", "12.04.2025"])
    ws.append([None, "Движение денежных средств"])
    ws.append(["10.02.2026", 400_000.0, "RUR", "Зачисление денежных средств", "Пополнение ИИС"])
    ws.append(["12.03.2026", 2_000.0, "RUR", "Зачисление денежных средств"])
    ws.append(["15.03.2026", 5_000.0, "RUR", "Перевод между площадками"])
    ws.append(["20.03.2026", 3_500.0, "RUR", "Выплата купонного дохода"])
    ws.append([None, "Отчёт об остатках денежных средств"])
    ws.append([None, "Валюта", "Основной рынок"])
    ws.append([None, "RUR", 402_000.0])
    ws.append([None, "Сумма денежных средств (в рублях РФ по Курсу)", 402_000.0])
    ws.append([None, "Отчёт об остатках ценных бумаг"])
    ws.append([None, "Наименование ценной бумаги, № гос. регистрации, ISIN", "Площадка", "Входящий остаток (шт)", "Изменение за период", "Исходящий остаток (шт)", "Плановый исходящий остаток (шт)", "Валюта", "Цена закрытия на конец периода", "НКД", "Оценка исходящего остатка (руб.)"])
    xlsx_path = tmp_path / "iis_period.xlsx"
    wb.save(xlsx_path)

    rep = vtb_parser.parse_vtb_report(xlsx_path)
    assert rep["account_type"] == "iis3"
    ext = rep["cash_movements"]["external"]
    assert len(ext) == 2
    assert ext[0]["amount"] == pytest.approx(400_000.0) and ext[0]["currency"] == "RUR"
    assert "Зачисление денежных средств" in ext[0]["comment"]
    assert ext[1]["amount"] == pytest.approx(2_000.0)


def test_transfer_hint_priorities_and_limits(tmp_path, monkeypatch):
    _setup_iis_db(tmp_path, monkeypatch)
    monkeypatch.setattr(iis_signals, "DB_PATH", db.DB_PATH, raising=False)
    monkeypatch.setattr("db.DB_PATH", db.DB_PATH)

    portfolio = [
        {"account_type": "broker", "secid": "LQDT", "name": "ВИМ Ликвидность", "sec_type": "stock", "val": 120_000.0},
        {"account_type": "broker", "secid": "TGLD", "name": "Т-Капитал Золото", "sec_type": "stock", "val": 80_000.0},
        {"account_type": "broker", "secid": "SU26243RMFS4", "name": "ОФЗ 26243", "sec_type": "bond", "duration_days": 2200, "coupon_rate": 9.8, "val": 150_000.0},
        {"account_type": "broker", "secid": "RU000A10MATUR", "name": "КороткийВып", "sec_type": "bond", "duration_days": 120, "coupon_rate": 16.0, "val": 60_000.0},
        {"account_type": "broker", "secid": "RU000A10CORP1", "name": "НовотэкКорп", "sec_type": "bond", "duration_days": 540, "coupon_rate": 16.5, "val": 180_000.0},
        {"account_type": "broker", "secid": "RU000A10FX001", "name": "НОВАТЭК1Р2", "sec_type": "bond", "currency": "USD", "duration_days": 720, "coupon_rate": 6.25, "val": 150_000.0},
        {"account_type": "broker", "secid": "RU000A10SHRT1", "name": "РусГидроФл", "sec_type": "bond", "duration_days": 300, "coupon_rate": 15.0, "val": 90_000.0},
        {"account_type": "iis3", "secid": "LQDT", "name": "ВИМ Ликвидность", "sec_type": "stock", "val": 50_000.0},
    ]
    cards = {
        "SU26243RMFS4": {"secid": "SU26243RMFS4", "is_ofz": True, "duration_years": 6.0},
        "RU000A10MATUR": {"secid": "RU000A10MATUR", "is_ofz": False, "duration_years": 0.33},
        "RU000A10CORP1": {"secid": "RU000A10CORP1", "is_ofz": False, "duration_years": 1.5},
        "RU000A10FX001": {"secid": "RU000A10FX001", "is_ofz": False, "currency": "USD", "duration_years": 2.0},
        "RU000A10SHRT1": {"secid": "RU000A10SHRT1", "is_ofz": False, "duration_years": 0.8},
    }
    value_fn = lambda p: p.get("val", 0.0)

    for row in portfolio:
        row["quantity"] = row["val"] // 1000

    day = date(2026, 6, 15)
    assert iis_signals.transfer_hint(portfolio, value_fn, today=day)["is_partial"]
    _fresh(day)
    hint = iis_signals.transfer_hint(portfolio, value_fn, today=day, cards=cards, budget=_budget())
    assert hint["remaining_limit_rub"] == 400_000.0
    assert hint["target_transfer_rub"] == 120_000.0
    assert hint["est_deduction_rub"] == round(hint["net_rub"] * iis_signals.IIS_DEDUCTION_RATE)
    assert [r["secid"] for r in hint["sell_candidates"]] == ["LQDT"]
    assert hint["unknown_tax"]

    # Когда годовой лимит 400к уже выбран — подсказка скрыта (None)
    db.add_manual_iis_contribution("DEMOIS2", "2026-06-15", 400_000.0)
    assert iis_signals.transfer_hint(portfolio, value_fn, today=date(2026, 6, 15), cards=cards) is None

    # Без ИИС-3 — None
    with db.get_conn() as conn:
        conn.execute("DELETE FROM accounts WHERE account_type = 'iis3'")
    assert iis_signals.transfer_hint(portfolio, value_fn, today=date(2026, 6, 15), cards=cards) is None


def test_december_piggybank_and_transfer_candidates(tmp_path, monkeypatch):
    _setup_iis_db(tmp_path, monkeypatch)
    monkeypatch.setattr(target_portfolio, "_current_regime", lambda: "bull")
    monkeypatch.setattr(iis_signals, "DB_PATH", db.DB_PATH, raising=False)
    monkeypatch.setattr("db.DB_PATH", db.DB_PATH)

    portfolio = [
        {"account_id": "DEMOBS", "account_type": "broker", "secid": "LQDT", "isin": "LQDT", "name": "ВИМ Ликвидность", "sec_type": "etf", "quantity": 120_000, "val": 120_000.0},
        {"account_id": "DEMOBS", "account_type": "broker", "secid": "TGLD", "isin": "TGLD", "name": "Т-Капитал Золото", "sec_type": "etf", "quantity": 80, "val": 80_000.0},
        {"account_id": "DEMOBS", "account_type": "broker", "secid": "SU26243RMFS4", "isin": "SU26243RMFS4", "name": "ОФЗ 26243", "sec_type": "bond", "duration_days": 2200, "coupon_rate": 9.8, "quantity": 200, "val": 150_000.0},
        {"account_id": "DEMOBS", "account_type": "broker", "secid": "C_LDV", "isin": "RU000LDV", "name": "КорпЛДВ", "sec_type": "bond", "duration_days": 600, "coupon_rate": 16.0, "quantity": 100, "val": 100_000.0},
        {"account_id": "DEMOBS", "account_type": "broker", "secid": "C_LOSS", "isin": "RU000LOSS", "name": "КорпУбыток", "sec_type": "bond", "duration_days": 600, "coupon_rate": 15.0, "quantity": 150, "val": 150_000.0},
        {"account_id": "DEMOBS", "account_type": "broker", "secid": "FX_B", "isin": "RU000FXB", "name": "ВалВып", "sec_type": "bond", "currency": "USD", "duration_days": 720, "coupon_rate": 6.5, "quantity": 150, "val": 150_000.0},
    ]
    val_fn = lambda p: p.get("val", 0.0)

    # Пока годовой лимит НЕ выбран:
    # - в декабре копилка не включается (сначала дозакрывают лимит текущего года)
    assert iis_signals.december_iis_piggybank(portfolio, val_fn, today=date(2026, 12, 13), cash_rub=30_000.0) is None
    # Смена года требует обновления отчётов. Даже убыточную облигацию не продаём ради взноса.
    day = date(2027, 1, 10)
    _fresh(day)
    def plan(marks):
        return iis_signals.transfer_hint(portfolio, val_fn, today=day, budget=_budget(),
            ldv_marks=marks, snapshot_pnl={"DEMOBS|RU000LOSS": -8000, "DEMOBS|LQDT": 10000})
    hint = plan({})
    assert [c["secid"] for c in hint["sell_candidates"]] == ["LQDT"]
    assert hint["sale_tax_rub"] == 1300 and not hint["unknown_tax"]
    assert hint["net_rub"] == 120000 - hint["sale_cost_rub"] - 1300
    for status in ("soon", "active", "achieved"):
        assert not plan({"LQDT": {"status": status}})["sell_candidates"]

    # Закрываем лимит 2026 года -> копилка активна ТОЛЬКО в декабре (не в ноябре)
    db.add_manual_iis_contribution("DEMOIS2", "2026-12-01", 400_000.0)
    assert iis_signals.december_iis_piggybank(portfolio, val_fn, today=date(2026, 11, 29), cash_rub=30_000.0) is None
    piggy = iis_signals.december_iis_piggybank(portfolio, val_fn, today=date(2026, 12, 13), cash_rub=30_000.0)
    assert piggy is not None
    assert piggy["next_year"] == 2027
    assert piggy["lqdt_bs_rub"] == 120_000.0
    assert piggy["cash_bs_rub"] == 30_000.0
    assert piggy["ready_rub"] == 150_000.0
    assert piggy["remaining_rub"] == 250_000.0



def test_january_plan_budget_lots_and_conflicts(tmp_path, monkeypatch):
    _setup_iis_db(tmp_path, monkeypatch)
    day = date(2027, 1, 11)
    assert [s["key"] for s in iis_signals.build_signals(day)] == ["jan_transfer:2027"]
    assert iis_signals.run(day, dry=True)["pending"] == ["jan_transfer:2027"]
    db.set_state(iis_signals.STATE_KEY, {"jan_transfer:2027": "sent"})
    assert not iis_signals.run(day, dry=True)["pending"]
    pos = [dict(account_type="broker", isin=f"C{i}", sec_type="bond", quantity=42,
                duration_days=600, val=42_000, lot_size=3) for i in range(14)]
    pos.append(dict(account_type="broker", secid="LQDT", sec_type="etf", quantity=80000, val=160_000))
    budget = dict(fresh=True, cash_avail_rub=35_000, lqdt_excess_gross_rub=40_000, lqdt_excess_net_rub=39_900)
    def plan():
        return iis_signals.transfer_hint(pos, lambda p:p["val"], today=day, budget=budget,
                                         planned_rub=10_000, blocked={"C0"})
    assert plan()["is_partial"] and not plan()["sell_candidates"]
    _fresh(day)
    assert iis_signals.run(day, dry=True)["pending"] == ["jan_plan:2027"]
    h = plan()
    entries = h["sell_candidates"]
    assert len(entries) == 1 and entries[0]["sell_rub"] == 40_000
    assert h["cash_rub"] == 25_000
    assert entries[0]["secid"] == "LQDT"
    assert h["target_transfer_rub"] == 25_000 + sum(c["sell_rub"] for c in entries) <= 400_000
    assert h["net_rub"] + h["shortfall_rub"] == pytest.approx(400_000)
    db.set_state("iis_signals:lots", {"day": day.isoformat(), "sizes": {"LQDT": 300}})
    assert plan()["sell_candidates"][0]["qty"] == 19800
    db.add_manual_iis_contribution("DEMOIS2", day.isoformat(), 375_000)
    assert not plan()["sell_candidates"]
    db.add_manual_iis_contribution("DEMOIS2", day.isoformat(), 25_000)
    assert plan() is None and not iis_signals.build_signals(day)


def test_transfer_partial_funding_and_missing_lot(tmp_path, monkeypatch):
    _setup_iis_db(tmp_path, monkeypatch)
    _fresh(date(2027, 1, 11))
    positions = [dict(secid="LQDT", isin="RU001", sec_type="etf", quantity=100000, val=200000),
                 dict(isin="B1", sec_type="bond", quantity=300, val=300000, lot_size=None)]
    h = iis_signals.transfer_hint(
        positions, lambda p: p["val"], today=date(2027, 1, 11), planned_rub=30000,
        budget=dict(fresh=True, cash_avail_rub=10000, lqdt_excess_gross_rub=150000, lqdt_excess_net_rub=149625),
        fund_sales={"LQDT": 10025},
    )
    fund, = h["sell_candidates"]
    assert fund["sell_rub"] == 129948
    assert h["cash_rub"] == 0 and h["net_rub"] < h["target_transfer_rub"]

def _fresh(day):
    for acc in db.get_accounts():
        db.upsert_account({**acc, "report_date": day.isoformat(), "period_from": f"{day.year}-01-01"})


def _budget():
    return dict(fresh=True, cash_avail_rub=0, lqdt_excess_gross_rub=120000, lqdt_excess_net_rub=119880)


def test_rollover_forecast_and_release(tmp_path, monkeypatch):
    import target_portfolio as tp
    _setup_iis_db(tmp_path, monkeypatch)
    day = date(2027, 1, 11)
    db.record_iis_contributions_from_report("DEMOIS2", [{"date": "2026-12-31", "amount": 400000}])
    _fresh(day)
    positions = [dict(account_id="DEMOBS", secid="LQDT", sec_type="etf", quantity=100000, val=200000)]
    def budget():
        accounts = [dict(a, report_age_days=0, cash_rub=10000, short_value_rub=0) for a in db.get_accounts()]
        return tp.account_rebalance_budgets(positions, [200000], accounts, today=day,
                                             regime="bear")["accounts"]["DEMOBS"]
    assert budget()["total_avail_rub"] == 0 and budget()["iis_reserved_rub"] > 0
    before = budget()["iis_reserved_rub"]
    db.set_state("tax_report", {"2026": {"tax_to_pay_rub": 45000}})
    assert budget()["tax_hold_rub"] == 45000
    assert budget()["iis_reserved_rub"] == pytest.approx(before - 45000)
    schedule = {"2027-03": [dict(account_type=t, pay_date=d, coupon_rub=1000, amort_rub=5000)
                            for t in ("broker", "iis3") for d in ("2027-01-11","2027-03-01","2027-12-24")]}
    h = iis_signals.transfer_hint(positions, lambda p:p["val"], today=day, budget=_budget(),
                                  schedule=schedule, fund_sales={"LQDT": 60000})
    assert h["future_rub"] == 5870 and h["refund_rub"] == 50000
    assert h["net_rub"] < 80000 and h["gap_rub"] == h["shortfall_rub"] - 5870
    db.add_manual_iis_contribution("DEMOIS2", "2027-01-02", 400000)
    assert budget()["total_avail_rub"] > 0 and iis_signals.funding_need(day) == 0


def test_december_piggybank_subtracts_known_tax_to_pay(tmp_path, monkeypatch):
    import target_portfolio
    _setup_iis_db(tmp_path, monkeypatch)
    monkeypatch.setattr(target_portfolio, "_current_regime", lambda: "bull")
    day = date(2026, 12, 20)
    db.add_manual_iis_contribution("DEMOIS2", "2026-06-01", 400_000.0)
    port = [{"account_id": "DEMOBS", "account_type": "broker", "secid": "LQDT", "isin": "LQDT",
             "sec_type": "etf", "quantity": 350_000, "val": 350_000.0}]
    ready = iis_signals.december_iis_piggybank(port, lambda p: p["val"], today=day, cash_rub=80_000.0)
    assert ready["ready_rub"] == pytest.approx(430_000.0)
    db.set_state("tax_report", {"2025": {"tax_to_pay_rub": 45_000.0}})
    assert iis_signals.december_iis_piggybank(port, lambda p: p["val"], today=day, cash_rub=80_000.0)["ready_rub"] == pytest.approx(430_000.0)
    db.set_state("tax_report", {"2026": {"taxable_base_rub": 1.0}})
    assert iis_signals.december_iis_piggybank(port, lambda p: p["val"], today=day, cash_rub=80_000.0)["ready_rub"] == pytest.approx(430_000.0)
    db.set_state("tax_report", {"2026": {"tax_to_pay_rub": 45_000.0, "rate_15_base_rub": 0.0}})
    cut = iis_signals.december_iis_piggybank(port, lambda p: p["val"], today=day, cash_rub=80_000.0)
    assert cut["tax_to_pay_rub"] == pytest.approx(45_000.0)
    assert cut["ready_rub"] == pytest.approx(385_000.0)
    assert cut["remaining_rub"] == pytest.approx(15_000.0)


def test_december_budget_reserves_same_tax_as_piggybank(tmp_path, monkeypatch):
    """Декабрьский бюджет покупок БС удерживает тот же tax_to_pay_rub, что и копилка."""
    import target_portfolio as tp
    _setup_iis_db(tmp_path, monkeypatch)
    monkeypatch.setattr(tp, "_current_regime", lambda: "bull")
    day = date(2026, 12, 15)
    db.add_manual_iis_contribution("DEMOIS2", "2026-06-01", 400_000.0)
    _fresh(day)
    port = [{
        "account_id": "DEMOBS", "account_type": "broker", "secid": "LQDT", "isin": "LQDT",
        "sec_type": "etf", "quantity": 200_000, "val": 200_000.0,
    }]

    def broker_budget():
        accounts = []
        for acc in db.get_accounts():
            row = dict(acc, report_age_days=0, short_value_rub=0.0)
            row["cash_rub"] = 80_000.0 if acc.get("account_type") == "broker" else 0.0
            accounts.append(row)
        return tp.account_rebalance_budgets(
            port, [200_000.0], accounts, regime="bull", today=day,
        )["accounts"]["DEMOBS"]

    plain = broker_budget()
    assert plain.get("tax_hold_rub", 0.0) == 0.0
    db.set_state("tax_report", {"2025": {"tax_to_pay_rub": 12_000.0}})
    assert broker_budget().get("tax_hold_rub", 0.0) == 0.0
    db.set_state("tax_report", {"2026": {"tax_to_pay_rub": 45_000.0}})
    held = broker_budget()
    piggy = iis_signals.december_iis_piggybank(
        port, lambda p: p["val"], today=day, cash_rub=80_000.0, regime="bull",
    )
    assert piggy["tax_to_pay_rub"] == pytest.approx(45_000.0)
    assert held["tax_hold_rub"] == pytest.approx(piggy["tax_to_pay_rub"])
    assert held["cash_avail_rub"] == pytest.approx(plain["cash_avail_rub"] - 45_000.0)
    assert held["total_avail_rub"] == pytest.approx(plain["total_avail_rub"] - 45_000.0)


def test_transfer_hint_and_reserve_share_lqdt_sell_spread(tmp_path, monkeypatch):
    """transfer_hint и карман перевода ИИС снимают один и тот же спред 0,05% вала."""
    import fees
    import target_portfolio as tp
    _setup_iis_db(tmp_path, monkeypatch)
    day = date(2027, 1, 12)
    db.add_manual_iis_contribution("DEMOIS2", "2026-06-01", 100_000.0)
    _fresh(day)
    port = [{
        "account_id": "DEMOBS", "account_type": "broker", "secid": "LQDT", "isin": "LQDT",
        "sec_type": "etf", "quantity": 120_000, "val": 120_000.0,
    }]
    accounts = [
        dict(acc, report_age_days=0, short_value_rub=0.0, cash_rub=0.0)
        for acc in db.get_accounts()
    ]
    bs = tp.account_rebalance_budgets(
        port, [120_000.0], accounts, regime="bull", today=day,
    )["accounts"]["DEMOBS"]
    hint = iis_signals.transfer_hint(
        port, lambda p: p["val"], today=day, budget=bs, snapshot_pnl={"DEMOBS|LQDT": 0.0},
    )
    gross = bs["iis_lqdt_excess_gross_rub"]
    spread = fees.LQDT_SELL_SPREAD_RATE
    keep = 1.0 - fees.fund_side_fee_pct(day) / 100.0 - spread
    assert gross == pytest.approx(120_000.0)
    assert spread == pytest.approx(0.0005)
    assert bs["iis_lqdt_excess_net_rub"] == pytest.approx(gross * keep, abs=0.05)
    assert hint["sale_cost_rub"] == pytest.approx(gross * (fees.fund_side_fee_pct(day) / 100.0 + spread), abs=0.05)
    assert hint["net_rub"] == pytest.approx(bs["iis_lqdt_excess_net_rub"], abs=0.05)


def test_december_transfer_hint_restores_joint_lqdt_sale(tmp_path, monkeypatch):
    """Хвост LQDT меньше 5 000 ₽ после декабрьского налога уходит в совместную продажу и возвращается в перевод."""
    import target_portfolio as tp
    _setup_iis_db(tmp_path, monkeypatch)
    day = date(2026, 12, 18)
    _fresh(day)
    db.set_state("tax_report", {"2026": {"tax_to_pay_rub": 100_000.0}})
    port = [{
        "account_id": "DEMOBS", "account_type": "broker", "secid": "LQDT", "isin": "LQDT",
        "sec_type": "etf", "quantity": 104_000, "val": 104_000.0,
    }]
    accounts = [
        dict(acc, report_age_days=0, short_value_rub=0.0, cash_rub=0.0)
        for acc in db.get_accounts()
    ]
    bs = tp.account_rebalance_budgets(
        port, [104_000.0], accounts, regime="bull", today=day,
    )["accounts"]["DEMOBS"]
    hint = iis_signals.transfer_hint(
        port, lambda p: p["val"], today=day, budget=bs,
        snapshot_pnl={"DEMOBS|LQDT": 0.0},
    )
    assert bs["lqdt_excess_gross_rub"] == 0.0
    assert bs["joint_tax_iis_gross_rub"] == pytest.approx(104_000.0)
    assert hint["sell_candidates"][0]["sell_rub"] == pytest.approx(104_000.0)
    assert hint["net_rub"] > 0


def test_forecast_taxes_amort_only_with_entry_price(tmp_path, monkeypatch):
    _setup_iis_db(tmp_path, monkeypatch)
    day = date(2027, 1, 11)
    _fresh(day)
    row = dict(account_type="broker", pay_date="2027-03-01", coupon_rub=0, amort_rub=47_059.0, entry_price_pct=85)
    iis = dict(row, account_type="iis3")
    future = iis_signals._forecast(day, {"2027-03": [row, iis]}, 0.13)
    assert future == pytest.approx(round(47_059.0 - 47_059.0 * 0.15 * 0.13, 2))
