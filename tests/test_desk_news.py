"""Регрессионные тесты для desk14/news: N04, N05, N09, N10, N11."""
from __future__ import annotations

import gzip
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

import data_guard as dg
import db
import dossier
import learning
import news_archive as na
import news_radar as nr
import ratings


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    db_path = tmp_path / "agent.db"
    raw_path = tmp_path / "agent_news_raw.db"
    monkeypatch.setattr(db, "DB_PATH", db_path)
    monkeypatch.setattr(db, "raw_news_path", lambda: raw_path)
    monkeypatch.setattr(db, "_INITIALIZED_PATHS", set())
    db.init_db(db_path)
    dg.reset_memory()
    return db_path, raw_path


# ---------------------------------------------------------------------------
# N04: разбор RSS — пустой канал vs HTML vs испорченная кодировка
# ---------------------------------------------------------------------------

def test_n04_valid_empty_rss_and_atom_channels():
    empty_rss = b'<?xml version="1.0" encoding="utf-8"?><rss version="2.0"><channel><title>Empty</title></channel></rss>'
    res_rss = nr.parse_rss_feed(empty_rss, "Тест RSS", 10, [])
    assert res_rss["status"] == "empty"
    assert res_rss["item_count"] == 0
    assert res_rss["picked_count"] == 0
    assert res_rss["parser_ver"] == nr.RSS_PARSER_VER
    assert res_rss["diagnostic"] is None
    assert res_rss["items"] == []

    empty_atom = b'<?xml version="1.0" encoding="utf-8"?><feed xmlns="http://www.w3.org/2005/Atom"><title>Empty</title></feed>'
    res_atom = nr.parse_rss_feed(empty_atom, "Тест Atom", 10, [])
    assert res_atom["status"] == "empty"
    assert res_atom["item_count"] == 0
    assert res_atom["diagnostic"] is None


def test_n04_html_instead_of_xml_is_error_not_empty():
    broken_html = b"<!DOCTYPE html><html><head><meta charset=utf-8></head><body>Access denied & blocked</body></html>"
    res1 = nr.parse_rss_feed(broken_html, "РБК", 10, [])
    assert res1["status"] == "error"
    assert res1["item_count"] == 0
    assert res1["diagnostic"] and res1["diagnostic"].startswith("html_instead_of_xml")
    assert len(res1["diagnostic"]) <= nr.RSS_DIAG_MAX_LEN

    xhtml_stub = b"<html><body><p>Service temporarily unavailable</p></body></html>"
    res2 = nr.parse_rss_feed(xhtml_stub, "РБК", 10, [])
    assert res2["status"] == "error"
    assert res2["item_count"] == 0
    assert res2["diagnostic"] == "html_instead_of_xml: root=<html>"


def test_n04_corrupted_encoding_and_empty_payload_diagnostics():
    bad_utf8 = b'<?xml version="1.0" encoding="utf-8"?><rss><channel><item><title>\xff\xfe\x80</title></item></channel></rss>'
    res1 = nr.parse_rss_feed(bad_utf8, "Прайм", 10, [])
    assert res1["status"] == "error"
    assert res1["item_count"] == 0
    assert res1["diagnostic"] and "invalid_encoding" in res1["diagnostic"]
    assert len(res1["diagnostic"]) <= nr.RSS_DIAG_MAX_LEN

    unknown_enc = b'<?xml version="1.0" encoding="bogus-999"?><rss><channel></channel></rss>'
    res2 = nr.parse_rss_feed(unknown_enc, "Прайм", 10, [])
    assert res2["status"] == "error"
    assert res2["diagnostic"] and "invalid_encoding" in res2["diagnostic"]

    res3 = nr.parse_rss_feed(b"   ", "Прайм", 10, [])
    assert res3["status"] == "error"
    assert res3["diagnostic"] == "empty_payload"


def test_n04_collect_records_parser_status_and_archives_valid_sources(isolated_db, monkeypatch):
    valid_rss = (
        b'<?xml version="1.0" encoding="utf-8"?><rss version="2.0"><channel>'
        b"<item><title>\xd0\xa6\xd0\x91 \xd1\x81\xd0\xbe\xd1\x85\xd1\x80\xd0\xb0\xd0\xbd\xd0\xb8\xd0\xbb \xd1\x81\xd1\x82\xd0\xb0\xd0\xb2\xd0\xba\xd1\x83</title>"
        b"<link>https://cbr.ru/n/1</link><pubDate>Mon, 14 Dec 2026 10:00:00 +0300</pubDate></item>"
        b"</channel></rss>"
    )
    html_stub = b"<html><body>Captcha</body></html>"
    empty_rss = b'<?xml version="1.0" encoding="utf-8"?><rss version="2.0"><channel><title>Quiet</title></channel></rss>'
    payloads = {
        "https://ok.local/rss": valid_rss,
        "https://bad.local/rss": html_stub,
        "https://empty.local/rss": empty_rss,
    }

    class _FakeResp:
        def __init__(self, content: bytes):
            self.content = content

        def raise_for_status(self) -> None:
            return None

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url: str):
            return _FakeResp(payloads[url])

    monkeypatch.setattr(nr.httpx, "Client", _FakeClient)
    report: list[dict] = []
    items = nr._collect(
        [
            ("OK", "https://ok.local/rss"),
            ("BAD", "https://bad.local/rss"),
            ("EMPTY", "https://empty.local/rss"),
        ],
        per_source=10,
        report=report,
    )
    assert len(items) == 1
    by_src = {r["source"]: r for r in report}
    assert by_src["OK"]["status"] == "ok" and by_src["OK"]["item_count"] == 1
    assert by_src["BAD"]["status"] == "error" and "html_instead_of_xml" in (by_src["BAD"]["diagnostic"] or "")
    assert by_src["EMPTY"]["status"] == "empty" and by_src["EMPTY"]["item_count"] == 0
    saved_state = db.get_state(nr.RSS_STATUS_STATE_KEY)
    assert saved_state["BAD"]["status"] == "error"
    assert saved_state["EMPTY"]["status"] == "empty"
    assert nr.get_last_collect_status()["OK"]["parser_ver"] == nr.RSS_PARSER_VER


# ---------------------------------------------------------------------------
# N05: news_archive — подтверждение идентичности статьи
# ---------------------------------------------------------------------------

def _make_article_html(
    *,
    item_id: str | None = "1001",
    title: str = "Заголовок",
    body: str = "Первый абзац новости.",
    modified_at: str = "2026-12-14T10:00:00+03:00",
    update_block: str = "",
) -> str:
    meta_id = f'<meta itemprop="mainEntityOfPage" content="https://www.interfax.ru/business/{item_id}">' if item_id else ""
    return (
        f"<html><head>{meta_id}"
        f'<meta itemprop="datePublished" content="2026-12-14T09:00:00+03:00">'
        f'<meta itemprop="dateModified" content="{modified_at}">'
        f"</head><body><article><h1>{title}</h1>{update_block}<p>{body}</p></article></body></html>"
    )


class _ArchiveResp:
    def __init__(self, url: str, text: str, status_code: int = 200):
        self.url = url
        self.text = text
        self.content = text.encode("utf-8")
        self.status_code = status_code
        self.encoding = "utf-8"
        self.headers = {"content-type": "text/html; charset=utf-8"}


class _FakeSession:
    def __init__(self, resp: _ArchiveResp):
        self._resp = resp

    def get(self, kind: str, key: str, url: str):
        return self._resp, None


def test_n05_article_identity_matrix(tmp_path, monkeypatch):
    monkeypatch.setattr(na, "DB", tmp_path / "archive.db")
    conn = na.connect()
    try:
        # 1. Изменённая статья (тот же item_id, подтверждённый page_item_id, новый текст и update_block)
        url1 = f"{na.BASE}/business/1001"
        html_v1 = _make_article_html(item_id="1001", body="Исходный текст новости.", modified_at="2026-12-14T09:05:00+03:00")
        html_v2 = _make_article_html(
            item_id="1001",
            body="Обновлённый текст новости с уточнением.",
            modified_at="2026-12-14T11:30:00+03:00",
            update_block='<aside class="textMUpdate"><a href="/business/1002">Есть обновление</a></aside>',
        )
        assert na.fetch_article(conn, _FakeSession(_ArchiveResp(url1, html_v1)), "1001", url1) == "ok"
        assert na.fetch_article(conn, _FakeSession(_ArchiveResp(url1, html_v2)), "1001", url1) == "ok"
        parses_1001 = conn.execute(
            "SELECT status, text_sha256, modified_at, body, update_links FROM parses WHERE item_id='1001' ORDER BY fetch_id"
        ).fetchall()
        assert len(parses_1001) == 2
        assert parses_1001[0][0] == "ok" and parses_1001[1][0] == "ok"
        assert parses_1001[0][1] != parses_1001[1][1]
        assert "Есть обновление" not in parses_1001[1][3]
        assert "1002" in (parses_1001[1][4] or "")

        # 2. Заглушка без <article> -> empty; заглушка с <article>, но без page_item_id -> unverified
        url2 = f"{na.BASE}/business/1002"
        stub_no_art = "<html><body><div>Доступ временно ограничен</div></body></html>"
        assert na.fetch_article(conn, _FakeSession(_ArchiveResp(url2, stub_no_art)), "1002", url2) == "empty"
        stub_with_art = "<html><body><article><p>Технические работы на сайте</p></article></body></html>"
        assert na.fetch_article(conn, _FakeSession(_ArchiveResp(url2, stub_with_art)), "1002", url2) == na.STATUS_UNVERIFIED

        # 3. Перенаправление на другой адрес и на чужой домен -> error
        url3 = f"{na.BASE}/business/1003"
        redir_resp = _ArchiveResp(f"{na.BASE}/business/9999", _make_article_html(item_id="9999"))
        assert na.fetch_article(conn, _FakeSession(redir_resp), "1003", url3) == "error"
        foreign_resp = _ArchiveResp("https://evil.example/business/1003", _make_article_html(item_id="1003"))
        assert na.fetch_article(conn, _FakeSession(foreign_resp), "1003", url3) == "error"

        # 4. Отсутствующий page_item_id при совпавшем пути и непустом body -> unverified (НЕ ok)
        url4 = f"{na.BASE}/business/1004"
        no_id_html = _make_article_html(item_id=None, body="Текст статьи без мета-тега идентификатора.")
        st4 = na.fetch_article(conn, _FakeSession(_ArchiveResp(url4, no_id_html)), "1004", url4)
        assert st4 == na.STATUS_UNVERIFIED
        row4 = conn.execute("SELECT status, error, body FROM parses WHERE item_id='1004'").fetchone()
        assert row4[0] == na.STATUS_UNVERIFIED
        assert "идентичность не подтверждена" in (row4[1] or "")
        assert "Текст статьи" in (row4[2] or "")
        assert na._same_article(url4, url4, "1004", na.parse_article(no_id_html)) == na.UNVERIFIED_ERR

        # 5. Несовпадающий page_item_id -> error
        url5 = f"{na.BASE}/business/1005"
        wrong_id_html = _make_article_html(item_id="7777", body="Текст другой новости.")
        assert na.fetch_article(conn, _FakeSession(_ArchiveResp(url5, wrong_id_html)), "1005", url5) == "error"
        row5 = conn.execute("SELECT status, error FROM parses WHERE item_id='1005'").fetchone()
        assert row5[0] == "error" and "7777" in (row5[1] or "")

        # Проверка _DONE_SQL: только подтверждённый ok (1001) считается готовым
        for nid in ("1001", "1002", "1003", "1004", "1005"):
            conn.execute(
                "INSERT INTO items (source, item_id, day, list_time, path, list_title, first_listed_at) VALUES (?,?,?,?,?,?,?)",
                (na.SOURCE, nid, "2026-12-14", "10:00", f"/business/{nid}", f"Title {nid}", na._now()),
            )
        conn.commit()
        done_ids = {
            r[0]
            for r in conn.execute(
                "SELECT i.item_id FROM items i WHERE i.source=? AND " + na._DONE_SQL,
                (na.SOURCE, na.PARSER_VER, na.PARSER_VER),
            )
        }
        assert done_ids == {"1001"}
    finally:
        conn.close()


def test_n05_reparse_catches_redirect_and_missing_id(tmp_path, monkeypatch):
    monkeypatch.setattr(na, "DB", tmp_path / "reparse.db")
    conn = na.connect()
    try:
        url = f"{na.BASE}/business/2001"
        no_id = _make_article_html(item_id=None, body="Сохранённый HTML без ID")
        conn.execute(
            "INSERT INTO fetches (source, item_id, url, fetched_at, http_status, final_url, status, error, sha256, raw_gz, parser_ver, encoding) "
            "VALUES (?,?,?,?,200,?, 'ok', 'старая ошибка разбора', 'sha', ?, '4', 'utf-8')",
            (na.SOURCE, "2001", url, na._now(), url, gzip.compress(no_id.encode("utf-8"))),
        )
        url_r = f"{na.BASE}/business/2002"
        valid = _make_article_html(item_id="2002", body="Перенаправленная статья")
        conn.execute(
            "INSERT INTO fetches (source, item_id, url, fetched_at, http_status, final_url, status, error, sha256, raw_gz, parser_ver, encoding) "
            "VALUES (?,?,?,?,200,?, 'ok', NULL, 'sha2', ?, '4', 'utf-8')",
            (na.SOURCE, "2002", url_r, na._now(), f"{na.BASE}/business/9999", gzip.compress(valid.encode("utf-8"))),
        )
        conn.commit()
    finally:
        conn.close()

    na.reparse()
    conn = na.connect()
    try:
        r1 = conn.execute("SELECT status FROM parses WHERE item_id='2001' AND parser_ver=?", (na.PARSER_VER,)).fetchone()
        r2 = conn.execute("SELECT status, error FROM parses WHERE item_id='2002' AND parser_ver=?", (na.PARSER_VER,)).fetchone()
        assert r1[0] == na.STATUS_UNVERIFIED
        assert r2[0] == "error" and "перенаправление" in (r2[1] or "")
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# N09: ratings — история vs карточка, агентство/ступени, processed vs shown
# ---------------------------------------------------------------------------

def test_n09_same_worst_rating_a_to_a_explains_agency_steps_and_no_alert(isolated_db, monkeypatch):
    isin = "RU000A10TEST1"
    portfolio = [{"isin": isin, "secid": isin, "sec_type": "bond", "name": "Эмитент Тест 01", "live_price": 99.0}]
    saved_cards: list[dict] = []
    monkeypatch.setattr(learning, "save_idea", lambda card, src: saved_cards.append(card) or 101)

    db.save_rating(isin, "A", "АКРА AA, Эксперт РА A")
    db.save_rating(isin, "A", "АКРА A+, Эксперт РА A")

    # Порог срочности не меняется: при A -> A (упало более высокое агентство) карточка не создаётся
    shown_count = ratings.alert_pending(portfolio)
    assert shown_count == 0
    assert saved_cards == []

    with db.get_conn() as conn:
        row = dict(conn.execute("SELECT * FROM bond_rating_changes WHERE isin = ?", (isin,)).fetchone())
    assert row["old_rating"] == "A" and row["new_rating"] == "A"
    assert row["alerted"] == 1  # обработано

    desc = ratings.describe_rating_change(row)
    assert desc["processed"] is True
    assert desc["shown"] is False
    assert desc["status"] == "suppressed"
    assert desc["worst_old"] == "A" and desc["worst_new"] == "A" and desc["worst_steps"] == 0
    assert desc["agency_changes"] and desc["agency_changes"][0]["agency"] == "АКРА"
    assert desc["agency_changes"][0]["steps"] == 2
    assert "−2 ст." in desc["agency_changes"][0]["label"]
    assert desc["skip_reason"] and "худший рейтинг не ухудшился" in desc["skip_reason"]
    assert "АКРА AA → A+" in desc["skip_reason"]


def test_n09_below_threshold_vs_urgent_downgrade_distinguishes_processed_and_shown(isolated_db, monkeypatch):
    isin_mild = "RU000A10MILD1"
    isin_urg = "RU000A10URG01"
    portfolio = [
        {"isin": isin_mild, "secid": isin_mild, "sec_type": "bond", "name": "Спокойный 01", "live_price": 100.0},
        {"isin": isin_urg, "secid": isin_urg, "sec_type": "bond", "name": "Срочный 01", "live_price": 95.0},
    ]
    saved_cards: list[dict] = []
    monkeypatch.setattr(learning, "save_idea", lambda card, src: saved_cards.append(card) or len(saved_cards))

    # 1 ступень выше A- -> без тревоги, но обработано с причиной
    db.save_rating(isin_mild, "AA", "АКРА AA")
    db.save_rating(isin_mild, "AA-", "АКРА AA-")
    # Падение ниже A- -> срочная карточка с агентством и ступенями
    db.save_rating(isin_urg, "A", "АКРА A, Эксперт РА A")
    db.save_rating(isin_urg, "BBB+", "АКРА BBB+, Эксперт РА A")

    report = ratings.process_pending_alerts(portfolio)
    assert len(report) == 2
    by_isin = {r["isin"]: r for r in report}

    assert by_isin[isin_mild]["processed"] is True
    assert by_isin[isin_mild]["shown"] is False
    assert by_isin[isin_mild]["status"] == "suppressed"
    assert "−1 ст." in (by_isin[isin_mild]["skip_reason"] or "")

    assert by_isin[isin_urg]["processed"] is True
    assert by_isin[isin_urg]["shown"] is True
    assert by_isin[isin_urg]["status"] == "shown"
    assert by_isin[isin_urg]["skip_reason"] is None

    assert len(saved_cards) == 1
    assert "АКРА A → BBB+ (−2 ст.)" in saved_cards[0]["reason"]
    assert "Было A → стало BBB+ (−2 ст." in saved_cards[0]["reason"]

    # Повторный запуск уже не дублирует обработку
    assert ratings.alert_pending(portfolio) == 0


# ---------------------------------------------------------------------------
# N10: data_guard — «ожидается первая успешная проверка» и отключённые источники
# ---------------------------------------------------------------------------

def test_n10_awaiting_first_ok_only_after_expected_slot_and_only_for_enabled(isolated_db, monkeypatch):
    t0 = datetime(2026, 12, 14, 0, 0, tzinfo=timezone.utc)
    dg.mark_observed(t0)

    # Через 1 час ни один слот ещё не истёк (минимальный у azipi = 3 ч)
    early = t0 + timedelta(hours=1)
    assert dg.awaiting_first_ok(early) == []
    assert dg.site_line(early) is None
    st_early = dg.source_statuses(early)
    assert st_early["iss"]["status"] == "pending_slot"
    assert st_early["azipi"]["status"] == "pending_slot"

    # Через 10 часов истекли слоты azipi (3 ч) и iss (6 ч), но не cbr (24 ч) и не dohod/corpbonds (72 ч)
    later = t0 + timedelta(hours=10)
    awaiting = {s["source"] for s in dg.awaiting_first_ok(later)}
    assert awaiting == {"iss", "azipi"}
    assert dg.silent(later) == []  # это отдельное состояние, а не ложный silent
    line = dg.site_line(later)
    assert line and "Биржа (MOEX): ожидается первая успешная проверка" in line
    assert "АЗИПИ): ожидается первая успешная проверка" in line
    assert "ЦБ" not in line

    # Отключённый источник не попадает в awaiting_first_ok и site_line, без запросов
    enabled_only_iss = {"iss", "cbr"}
    assert [s["source"] for s in dg.awaiting_first_ok(later, enabled_sources=enabled_only_iss)] == ["iss"]
    st_filtered = dg.source_statuses(later, enabled_sources=enabled_only_iss)
    assert st_filtered["azipi"]["status"] == "disabled"
    assert st_filtered["azipi"]["enabled"] is False
    line_filtered = dg.site_line(later, enabled_sources=enabled_only_iss)
    assert line_filtered and "АЗИПИ" not in line_filtered and "Биржа (MOEX)" in line_filtered

    # Первый успешный ответ переводит источник в ok
    dg.ok("iss")
    assert [s["source"] for s in dg.awaiting_first_ok(later, enabled_sources=enabled_only_iss)] == []
    assert dg.source_statuses(later, enabled_sources=enabled_only_iss)["iss"]["status"] == "ok"


def test_n10_corrupted_ok_timestamp_does_not_mask_awaiting_state(isolated_db):
    t0 = datetime(2026, 12, 14, 0, 0, tzinfo=timezone.utc)
    dg.mark_observed(t0)
    db.set_state(dg.STATE_KEY, {"iss": {"ok": "not-a-timestamp", "fail_since": None}})

    later = t0 + timedelta(hours=7)
    st = dg.source_statuses(later, enabled_sources={"iss"})
    assert st["iss"]["status"] == dg.STATUS_AWAITING_FIRST_OK
    assert st["iss"]["last_ok"] is None


# ---------------------------------------------------------------------------
# N11: разделение одинаковых заголовков по дате/источнику/ID
# ---------------------------------------------------------------------------

def test_n11_news_key_and_dedupe_do_not_merge_different_dates():
    # Обратная совместимость при одном заголовке
    assert nr.news_key("  Сбербанк отчитался по РСБУ ") == "сбербанк отчитался по рсбу"

    # С метаданными одинаковый заголовок разных дат/источников/ID даёт разные ключи
    k1 = nr.news_key("Сбербанк отчитался по РСБУ", source="РБК", published="2026-11-10T10:00:00+03:00", item_id=1)
    k2 = nr.news_key("Сбербанк отчитался по РСБУ", source="РБК", published="2026-12-10T10:00:00+03:00", item_id=2)
    k3 = nr.news_key("Сбербанк отчитался по РСБУ", source="Интерфакс", published="2026-12-10T10:00:00+03:00", item_id=2)
    assert len({k1, k2, k3}) == 3

    # _dedupe: дубль в ту же дату из разных лент схлопывается, разные даты — сохраняются
    items = [
        {"title": "Сбербанк отчитался по РСБУ", "source": "РБК", "published": "2026-12-10T10:00:00+03:00"},
        {"title": "Сбербанк отчитался по РСБУ", "source": "Интерфакс", "published": "2026-12-10T11:00:00+03:00"},
        {"title": "Сбербанк отчитался по РСБУ", "source": "РБК", "published": "2026-11-10T10:00:00+03:00"},
    ]
    deduped = nr._dedupe(items)
    assert len(deduped) == 2
    assert {i["published"][:10] for i in deduped} == {"2026-12-10", "2026-11-10"}


def test_n11_dossier_news_lines_preserves_same_title_on_different_dates_and_handles_bad_date(isolated_db):
    now = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
    _, raw_path = isolated_db
    # Одинаковый заголовок в разные даты + дубль из другого источника в ту же дату + битый published
    db.save_raw_news([
        {"source": "РБК", "title": "Сбербанк отчитался по РСБУ", "link": "https://example.com/k1",
         "published": "2026-12-10T10:00:00+03:00", "description": "a"},
        {"source": "Интерфакс", "title": "Сбербанк отчитался по РСБУ", "link": "https://example.com/k2",
         "published": "2026-12-10T11:00:00+03:00", "description": "b"},
        {"source": "РБК", "title": "Сбербанк отчитался по РСБУ", "link": "https://example.com/k3",
         "published": "2026-11-10T10:00:00+03:00", "description": "c"},
        {"source": "Ведомости", "title": "Сбербанк утвердил дивидендную политику", "link": "https://example.com/k4",
         "published": "bad-date", "description": "d"},
    ], raw_path)
    with sqlite3.connect(raw_path) as conn:
        conn.execute(
            "UPDATE news_raw SET first_seen_at = ? WHERE title = ?",
            ("2026-12-01T09:00:00+00:00", "Сбербанк утвердил дивидендную политику"),
        )
        conn.commit()

    lines = dossier.news_lines({"name": "Сбербанк", "secid": "SBER", "sec_type": "stock"}, now, raw_path=raw_path)
    assert len(lines) == 1
    text = lines[0]
    assert text.startswith("Новости: ")
    assert "10.12 Сбербанк отчитался по РСБУ" in text
    assert "10.11 Сбербанк отчитался по РСБУ" in text
    assert text.count("Сбербанк отчитался по РСБУ") == 2  # дубль 10.12 убран, а событие 10.11 сохранено
    assert "01.12 Сбербанк утвердил дивидендную политику" in text  # битый published откатился к first_seen_at


def test_same_instant_across_timezones():
    assert nr._norm_pub_day("2026-12-15T00:15:00+03:00") == nr._norm_pub_day("2026-12-14T21:15:00Z")
