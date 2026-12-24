"""Единая панель. Проверки без реальных данных и запросов к бирже."""
import sqlite3

from fastapi.testclient import TestClient
import pytest

import app
import db
import shorts


@pytest.fixture
def panel(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / 'desk.db')
    monkeypatch.setattr(app, 'DASHBOARD_PASSWORD', 'desk-test-password')
    db.init_db()
    client = TestClient(app.app)
    client.auth = ('admin', 'desk-test-password')
    return client


def test_single_system_panel_even_for_old_bookmarks(panel):
    panel.cookies.set('autemn-view', 'classic')
    for url in ('/', '/?view=classic', '/?view=desk'):
        page = panel.get(url)
        assert page.status_code == 200 and 'id="dashboard"' in page.text
        assert 'id="welcome"' in page.text and '?view=classic' not in page.text
        assert 'prefers-color-scheme' in page.text and 'autemn-theme' not in page.text
        assert 'id="jumps"' not in page.text and 'id="btn-theme"' not in page.text


def test_panel_snapshot(panel, monkeypatch):
    for account, kind in [('a','broker'), ('b','iis3')]:
        db.upsert_account(dict(account_id=account, account_type=kind, cash_rub=1500, report_date='2026-12-10'))
        db.save_portfolio([dict(isin='RU0000000001', name='Тест', quantity=5, sec_type='bond',
                                currency='RUB', nominal=1000, report_price=100, value_rub=5000)], account_id=account)
    opened = []
    real = sqlite3.connect
    def connect(*args, **kwargs):
        opened.append(str(args[0]))
        return real(*args, **kwargs)
    monkeypatch.setattr(sqlite3, 'connect', connect)
    r = panel.get('/')
    assert r.status_code == 200
    assert opened.count(str(db.DB_PATH)) == 1
    assert 'id="acc-chips"' in r.text and 'id="acc-mobile-bar"' in r.text


def test_short_vtb_overlap_and_ambiguous_day(panel):
    item = dict(isin='RU0000000001', name='Тест', quantity=5, report_price=105, entry_price=100)
    shorts.sync_report_shorts([item], report_date='2026-12-01')
    db.set_short_entry(item['isin'], 123.0)
    def trade(day, kind):
        return dict(isin=item['isin'], kind=kind, qty=5, date='2026-12-0' + str(day))
    shorts.sync_report_shorts([item], report_date='2026-12-02', trades=[trade(1,'buy'),trade(1,'sell')])
    assert db.get_shorts()[0]['entry_price'] == 123.0
    shorts.sync_report_shorts([item], report_date='2026-12-03', trades=[trade(3,'buy'),trade(3,'sell')])
    position = shorts.overview()['positions'][0]
    assert position['entry_price'] == 123 and position['entry_needs_review']
    shorts.sync_report_shorts([item], report_date='2026-12-05', trades=[trade(5,'sell'),trade(4,'buy')])
    assert db.get_shorts()[0]['entry_price'] == 100


def test_iis_without_broker_keeps_budget_recalculation(panel, monkeypatch):
    db.upsert_account(dict(account_id='i', account_type='iis3', cash_rub=35000, report_date='2026-12-10'))
    db.save_portfolio([dict(isin='RU0000000001', name='Тест', quantity=5, sec_type='bond',
                            currency='RUB', nominal=1000, report_price=100, value_rub=5000)], account_id='i')
    render = app.templates.TemplateResponse
    def with_warning(request, name, context, **options):
        context['budget_warning'] = 'Проверка суммы временно недоступна'
        return render(request, name, context, **options)
    monkeypatch.setattr(app.templates, 'TemplateResponse', with_warning)
    page = panel.get('/').text
    assert 'id="bond-pick"' not in page
    iis = page.split('id="bond-sell"', 1)[1].split('</section>', 1)[0]
    assert 'Проверка суммы временно недоступна' in iis and 'Пересчитать подбор' in iis


def test_archived_tax_requires_a_complete_decision(panel, monkeypatch):
    plan = dict(needed=True, cost_unknown=True, items=[], done_items=[], remaining_base_rub=5000,
                tax_after_rub=650, pay_after_rub=0, refund_after_rub=0)
    report = dict(tax_to_pay_rub=0, tax_to_refund_rub=0, tax_accrued_rub=650,
                  taxable_base_rub=5000, tax_paid_rub=650)
    tax = dict(year=2026, plan=plan, report=report, losers=[], last_sale='29.12')
    monkeypatch.setattr(app.tax_december, 'panel', lambda **kwargs: tax)
    html = panel.get('/').text
    assert 'data-archived="false"' in html and 'нет цен покупки' in html
    plan['needed'] = False
    html = panel.get('/').text
    assert 'data-archived="true" hidden' in html and 'id="btn-tax-upload"' in html


def test_book_legacy_rows_are_labeled_and_missing_data_is_safe(panel, monkeypatch):
    import benefit_book as book
    data = book.build({'ideas': [dict(signal_type='stock_dip_buy', source_type='shadow_hypothesis'),
                                 dict(signal_type='stock_dip_buy', source_type='market_idea')]}, '2026-12-15')
    data.pop('alerts_excluded')
    data.pop('versions_scope')
    monkeypatch.setattr(book, 'site_view', lambda: data)
    html = panel.get('/').text
    assert 'без уведомления' in html and 'сигналы для показа' in html
    assert 'могли попасть предупреждения' in html and 'недостаточно данных' in html
    assert '— тихие' not in html and '— показанные' not in html


def test_small_revoked_position_names_the_paper():
    import risk
    positions = [dict(isin='TEST', name='Пример АО', sec_type='bond', amount=256),
                 dict(isin='OFZ', name='ОФЗ 26222', sec_type='bond', amount=1_000_000)]
    result = risk.overview(positions, lambda p: p['amount'], revoked_isins={'TEST'})
    rows = result['rows']
    revoked = next(r for r in rows if r['title'] == 'Рейтинг отозван')
    assert revoked['value'] == '<0,1%' and 'Пример АО' in revoked['note']
    assert all('если не заплатит' not in r['note'] for r in rows)


def test_wash_without_explicit_year_reaches_plan_validation(panel):
    res = panel.post('/api/tax/wash-done', json={'key': 'outdated'}, headers={'X-Requested-With': 'XMLHttpRequest'})
    assert res.status_code == 409 and 'План изменился' in res.text


def test_report_dates_and_upload_times_are_separate(panel, monkeypatch):
    for aid, kind, day, hour in [('a', 'broker', '12', '14'), ('b', 'iis3', '13', '15')]:
        date = '2026-12-' + day
        db.upsert_account(dict(account_id=aid, account_type=kind, report_date=date))
        monkeypatch.setattr(db, '_now', lambda: f'2026-12-14T{hour}:41:00+00:00')
        db.record_report_import(aid, date, aid)
    html = panel.get('/').text
    assert 'БС · отчёт за 12.12, загружен 14.12 в 19:41' in html
    assert 'ИИС-3 · отчёт за 13.12, загружен 14.12 в 20:41' in html
    assert 'ВТБ · 13.12' not in html


def test_distressed_bond_keeps_quantity_without_duplicate_rating_warning():
    import risk
    bonds = [dict(isin='BAD', name='Выпуск', sec_type='bond', report_price=2.35,
                  value_rub=256, quantity=5)]
    rows = risk.overview(bonds, lambda p: p['value_rub'], revoked_isins={'BAD'},
                         defaulted_isins=db.get_defaulted_isins(bonds))['rows']
    assert all(r['title'] != 'Рейтинг отозван' for r in rows)
    assert 'Выпуск · 5 шт.' in next(r['note'] for r in rows if r['title'] == 'Признаки дефолта')


def test_delisted_issue_keeps_report_but_leaves_active_panel(panel, monkeypatch):
    from datetime import date
    import bond_picker
    import tg_notifier as tg
    import weekly_review

    isin = 'RU000A10A0H8'
    assert not db.trading_ended(isin, date(2026, 12, 2))
    assert db.trading_ended(isin.lower(), date(2026, 12, 3))
    assert bond_picker.static_reject({'ISIN': isin}, date(2026, 12, 3))
    db.upsert_account(dict(account_id='B', account_type='broker', cash_rub=100, report_date='2026-12-13'))
    old = dict(isin=isin, name='Выпуск вне торгов', quantity=5, sec_type='bond',
               currency='RUB', nominal=1000, report_price=2.35, value_rub=256.4)
    assert weekly_review._resolve_security(isin, [old]) is None
    assert weekly_review.parse_dates([dict(ticker=isin, date='2026-12-17', event='Событие')],
                                     date(2026, 12, 16), [old]) == []
    other = dict(old, isin='RU000TEST002', name='Другой выпуск')
    for _ in range(2):
        db.save_portfolio([old, other], account_id='B')
        assert [p['isin'] for p in db.get_portfolio()] == [other['isin']]
        full = db.get_portfolio(account_id='B', include_delisted=True)
        assert next(p['quantity'] for p in full if p['isin'] == isin) == 5
    db.save_monthly_cashflows([dict(p, pay_date='2027-02-03', coupon_rub=50) for p in (old, other)],
                              month='2027-02')
    assert db.sum_monthly_cashflows('2027-02')['coupons'] == 50
    db.save_idea(isin, 'Продать', '', None, 'Старый сигнал', source_type='portfolio_alert', isin=isin)
    assert not db.get_visible_cards() and not db.get_unsent_telegram_ideas()
    assert not app._load_ideas()['alerts']
    html = panel.get('/').text
    assert old['name'] not in html and other['name'] in html
    monkeypatch.setattr(tg, 'send_telegram_text', lambda *a, **k: pytest.fail('Делистинг попал в Telegram'))
    db.set_state(tg.QUEUE_KEY, [{'text': 'Дефолт ' + isin}])
    assert tg.send_daily([old]) == (True, [])
    assert tg.send_telegram_digest([old]) == (True, [])
    assert not db.get_state(tg.QUEUE_KEY)


def test_book_marks_disabled_llm_market_as_archived_even_on_legacy_cache(panel, monkeypatch):
    import benefit_book as book
    monkeypatch.delenv('LLM_MARKET_IDEAS_ENABLED', raising=False)
    legacy = book.build({}, '2026-12-18')
    legacy['quality'] = [
        dict(title='Идея LLM по рынку', rev='5fd57986000f', term='20 торг. дн.',
             source='Для показа', pending=0, missing=0, n=23, wins=7, ties=0, mean=-2.20, median=-2.40),
        dict(title='Идея LLM по рынку', rev='5fd57986000f', term='5 торг. дн.',
             source='Для показа', pending=0, missing=0, n=37, wins=15, ties=0, mean=-2.35, median=-1.00),
    ]
    db.set_state(book.STATE_KEY, legacy)
    view = book.site_view()
    assert all(g.get('archived') for g in view['quality'])
    html = panel.get('/').text
    assert 'отключено · архив' in html
    assert html.count('Модуль отключён с 19.11') == 1
    assert 'M2 5.5A2.5 2.5' in html  # иконка книги вместо весов


def _panel_context(panel, monkeypatch):
    snapshot = {}
    render = app.templates.TemplateResponse

    def capture(request, name, context, **options):
        snapshot.update(context)
        return render(request, name, context, **options)

    monkeypatch.setattr(app.templates, 'TemplateResponse', capture)
    assert panel.get('/').status_code == 200
    return snapshot


def test_unknown_broker_cash_does_not_reduce_iis(panel, monkeypatch):
    import bond_picker
    day = bond_picker.today_msk().isoformat()
    db.upsert_account(dict(account_id='B', account_type='broker', cash_rub=None, report_date=day))
    db.upsert_account(dict(account_id='I', account_type='iis3', cash_rub=100000, report_date=day))
    monkeypatch.setattr(bond_picker, 'bought_since_report',
                        lambda *a, account_id=None, **kw: 50000 if account_id == 'B' else 0)
    ctx = _panel_context(panel, monkeypatch)
    broker, iis = ctx['accounts_view']
    assert broker['cash_rub'] is None and not broker['valuation_complete']
    assert iis['cash_rub'] == iis['exact_total_rub'] == 100000
    assert ctx['exact_net_total'] is None and ctx['cash_rub'] is None
    assert ctx['valuation_warning'] and not ctx['target_card']


def test_missing_iis_date_keeps_combined_target_unknown(panel, monkeypatch):
    import bond_picker
    day = bond_picker.today_msk().isoformat()
    db.upsert_account(dict(account_id='B', account_type='broker', cash_rub=0, report_date=day))
    db.upsert_account(dict(account_id='I', account_type='iis3', cash_rub=0, report_date=None))
    db.save_portfolio([dict(isin='RU0000000001', name='Тест', quantity=5, sec_type='bond',
                            currency='RUB', nominal=1000, report_price=100, value_rub=5000)], account_id='B')
    ctx = _panel_context(panel, monkeypatch)
    assert ctx['report_stale'] and ctx['target_card'] is None


def test_same_guard_for_panel_and_outgoing_orders(panel, monkeypatch):
    import signal_guard
    monkeypatch.setattr(signal_guard, "snapshot", app._signal_snapshot)
    monkeypatch.setattr(app, "_load_ideas", lambda: dict(alerts=[], market=[
        dict(name="Встречная заявка", secid="TST", direction=1, source_type="market_idea")]))
    monkeypatch.setattr(app.tax_december, "panel", lambda **kw: {
        "plan": {"items": [{"secid":"TST", "action":"sell_only"}]}})
    assert not signal_guard.allow([dict(secid="TST")])
    assert signal_guard.allow([dict(secid="OTHER")])
    html = panel.get("/").text
    assert "Сигналы расходятся · Встречная заявка" in html
    assert 'id="market-list"' not in html
