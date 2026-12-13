"""The one explicit, bounded way to fill the back catalogue's labels [e-backfill].

The owner chose to fill fights.bout_label ONLY on title bouts or 5-round bouts
(~900 UFCStats requests), not on the ~8.800 fights of the whole history. The
tool is scripts/backfill_bout_labels.py, run by hand:

  - it selects only bout_label NULL AND (is_title_fight OR scheduled_rounds = 5),
    not cancelled, already fought; so a re-run skips what is filled (resumable);
  - a ufcstats bout costs ONE request (its source_id IS the fight-details link);
    a ufc.com bout goes through its event page + the same matching as backfill;
  - --dry-run opens a READ-ONLY session, writes nothing and reports how many
    bouts it would touch, how many labels it would store and how many title
    flags it would RAISE (asked with a SELECT) [codex-c8];
  - the flag only ever rises, and only for a UFC belt [e-title-fix].

fakedb + fake client: no network, no real database.
"""

from __future__ import annotations

import datetime
import sqlite3
from types import SimpleNamespace

import pytest
from bs4 import BeautifulSoup

from scripts import backfill_bout_labels as bbl
from src.scrapers.config import Settings

SETTINGS = Settings(database_url="postgres://fake/db", anthropic_api_key=None)

F1 = "/fight-details/aaa111"
F2 = "/fight-details/bbb222"
URL_F1 = "http://ufcstats.com/fight-details/aaa111"
URL_F2 = "http://ufcstats.com/fight-details/bbb222"
EVENT_URL = "http://ufcstats.com/event-details/e335"
UFC_COM_FIGHT_URL = "http://ufcstats.com/fight-details/ccc333"
RED_HREF = "http://ufcstats.com/fighter-details/r1"
BLUE_HREF = "http://ufcstats.com/fighter-details/b1"


def _details(label: str) -> str:
    return (
        '<html><body><div class="b-fight-details__fight"><div class="b-fight-details__fight-head">'
        f'<i class="b-fight-details__fight-title"><img src="http://x/belt.png"> {label}</i>'
        "</div></div></body></html>"
    )


def _event_html() -> str:
    return f"""<html><body><table><tbody>
<tr data-link="{UFC_COM_FIGHT_URL}">
  <td><p>W</p><p>L</p></td>
  <td><p><a href="{RED_HREF}">Charles Oliveira</a></p>
      <p><a href="{BLUE_HREF}">Diego Lopes</a></p></td>
  <td><p>1</p><p>1</p></td><td><p>0</p><p>0</p></td>
  <td><p>0</p><p>0</p></td><td><p>0</p><p>0</p></td>
  <td><p>Lightweight</p></td>
  <td><p>KO/TKO</p><p>Punches</p></td><td><p>1</p></td><td><p>1:00</p></td>
</tr></tbody></table></body></html>"""


class _FakeClient:
    def __init__(self, pages):
        self.pages = pages
        self.fetched: list[str] = []

    def fetch(self, url):
        self.fetched.append(url)
        return SimpleNamespace(soup=BeautifulSoup(self.pages[url], "lxml"))


D = datetime.date(2025, 3, 8)


def _cand(fight_id, source, source_id, event_id=900, name="UFC 313", red="Red", blue="Blue"):
    # (id, event_id, event name, event date, source, source_id, red name, blue name)
    return (fight_id, event_id, name, D, source, source_id, red, blue)


def _flat(sql: str) -> str:
    return " ".join(sql.split())


def _responder(candidates, total=None, column=True, would_rise=True, bout_rows=()):
    def respond(sql, params=None):
        flat = _flat(sql)
        if "information_schema.columns" in flat:
            return [(1,)] if column else []
        if flat.startswith("SELECT COUNT(*)"):
            return [(len(candidates) if total is None else total,)]
        if "AS red_name_c" in flat:
            return list(candidates)
        if flat.startswith("SELECT 1 FROM fights"):
            return [(1,)] if would_rise else []
        if "WHERE fi.event_id = %s" in flat:
            return list(bout_rows)
        return [(1,)]  # UPDATE ... RETURNING id: one row changed

    return respond


def _writes(conn, marker):
    return [
        params for cur in conn.cursors for sql, params in cur.executed if marker in _flat(sql)
    ]


def _run(fakedb, candidates, pages, dry_run, limit=None, **kw):
    conn = fakedb.Connection(_responder(candidates, **kw))
    client = _FakeClient(pages)
    counts = bbl.run(conn, client, SETTINGS, dry_run=dry_run, limit=limit)
    return conn, client, counts


TWO_UFCSTATS = [_cand(101, "ufcstats", F1), _cand(102, "ufcstats", F2)]
TWO_PAGES = {URL_F1: _details("UFC Lightweight Title Bout"), URL_F2: _details("Lightweight Bout")}


# --------------------------------------------------------------- the selection


def test_selects_only_unlabelled_title_or_five_round_fought_bouts():
    sql, params = bbl.candidates_sql(limit=None)
    flat = _flat(sql)
    assert "fi.bout_label IS NULL" in flat
    assert "(fi.is_title_fight IS TRUE OR fi.scheduled_rounds = 5)" in flat
    assert "fi.status IS DISTINCT FROM 'cancelled'" in flat
    assert "fi.method IS NOT NULL" in flat
    assert "e.event_date < CURRENT_DATE" in flat
    assert "ORDER BY e.event_date DESC" in flat
    assert "LIMIT" not in flat and params == []


def test_limit_goes_to_the_sql_as_a_parameter():
    sql, params = bbl.candidates_sql(limit=20)
    assert _flat(sql).endswith("LIMIT %s")
    assert params == [20]


def test_the_total_counts_the_same_selection():
    count, _ = bbl.count_sql()
    sql, _ = bbl.candidates_sql(limit=None)
    where = _flat(sql).split("WHERE", 1)[1].split("ORDER BY")[0].strip()
    assert where in _flat(count)


# ----------------------------------------------------------------- the dry-run


def test_dry_run_writes_nothing_and_reports_what_it_would_do(fakedb):
    conn, client, counts = _run(fakedb, TWO_UFCSTATS, TWO_PAGES, dry_run=True, total=900)
    assert fakedb.mutating_statements(conn) == []
    assert conn.commits == 0
    assert counts["candidatos_total"] == 900
    assert counts["combates_en_tanda"] == 2
    assert counts["rotulos_a_guardar"] == 2
    # Only the UFC belt whose flag is not TRUE yet would be raised.
    assert counts["titulos_a_subir"] == 1
    # One request per ufcstats bout: its source_id is the fight-details link.
    assert client.fetched == [URL_F1, URL_F2]
    assert counts["peticiones"] == 2


def test_dry_run_does_not_count_a_flag_already_true(fakedb):
    _conn, _client, counts = _run(fakedb, TWO_UFCSTATS, TWO_PAGES, dry_run=True, would_rise=False)
    assert counts["titulos_a_subir"] == 0


# ---------------------------------------------------------------- the real run


def test_real_run_stores_the_labels_and_only_raises_the_belt(fakedb):
    conn, _client, counts = _run(fakedb, TWO_UFCSTATS, TWO_PAGES, dry_run=False)
    assert _writes(conn, "SET bout_label") == [
        ("UFC Lightweight Title Bout", 101, "UFC Lightweight Title Bout"),
        ("Lightweight Bout", 102, "Lightweight Bout"),
    ]
    assert _writes(conn, "SET is_title_fight = TRUE") == [(101,)]
    assert counts["rotulos_guardados"] == 2
    assert counts["titulos_subidos"] == 1
    # Committed bout by bout: a cut run keeps what it did (resumable).
    assert conn.commits == 2


@pytest.mark.parametrize("fails_on", ["SET is_title_fight", "COMMIT"])
def test_a_bout_rolled_back_is_not_counted_as_stored(fakedb, fails_on):
    """The label UPDATE goes through, then the title UPDATE (or the commit)
    fails and the bout is rolled back: the report must not count it."""
    respond = _responder(TWO_UFCSTATS[:1])

    def failing(sql, params=None):
        if fails_on in _flat(sql):
            raise RuntimeError("boom")
        return respond(sql, params)

    conn = fakedb.Connection(failing)
    if fails_on == "COMMIT":
        def boom():
            raise RuntimeError("commit lost")

        conn.commit = boom
    counts = bbl.run(conn, _FakeClient(TWO_PAGES), SETTINGS, dry_run=False, limit=None)
    assert _writes(conn, "SET bout_label"), "the label UPDATE did run"
    assert counts["errores"] == 1
    assert counts["rotulos_guardados"] == 0
    assert counts["titulos_subidos"] == 0
    assert counts["siguen_sin_rotulo"] == 1


@pytest.mark.parametrize(
    "label", ["UFC BMF Title Bout", "Ultimate Fighter 33 Welterweight Tournament Title Bout"]
)
def test_bmf_and_tournament_finals_never_raise_the_flag(fakedb, label):
    conn, _client, counts = _run(
        fakedb, [_cand(101, "ufcstats", F1)], {URL_F1: _details(label)}, dry_run=False
    )
    assert _writes(conn, "SET bout_label") == [(label, 101, label)]
    assert _writes(conn, "SET is_title_fight") == []
    assert _writes(conn, "SELECT 1 FROM fights") == []
    assert counts["titulos_subidos"] == 0


def test_a_page_without_label_is_counted_and_writes_nothing(fakedb):
    conn, _client, counts = _run(
        fakedb, [_cand(101, "ufcstats", F1)], {URL_F1: "<html><body></body></html>"}, dry_run=False
    )
    assert fakedb.mutating_statements(conn) == []
    assert counts["sin_rotulo"] == 1


def test_without_the_column_it_stops_before_any_request(fakedb):
    conn, client, counts = _run(fakedb, TWO_UFCSTATS, TWO_PAGES, dry_run=False, column=False)
    assert counts["sin_columna"] == 1
    assert client.fetched == []
    assert fakedb.mutating_statements(conn) == []


# ------------------------------------------------------- a ufc.com-keyed bout


def test_a_ufc_com_bout_goes_through_its_event_page(fakedb, monkeypatch):
    index = [
        SimpleNamespace(
            event=SimpleNamespace(event_date=D, name="UFC 313: Oliveira vs. Lopes"),
            detail_url=EVENT_URL,
        )
    ]
    asked_down_to: list = []

    def fake_index(_client, _settings, hasta):
        asked_down_to.append(hasta)
        return index

    monkeypatch.setattr(bbl, "cargar_indice_completo", fake_index)
    bout_row = (
        103, 201, 202, "Charles Oliveira", "Diego Lopes", "KO/TKO",
        True, True, "Herb Dean", False, None, None, None, None, None, None, 201,
    )
    conn, client, counts = _run(
        fakedb,
        [_cand(103, "ufc.com", "ufc-313-oliveira-lopes", name="UFC 313: Oliveira vs. Lopes")],
        {EVENT_URL: _event_html(), UFC_COM_FIGHT_URL: _details("UFC Lightweight Title Bout")},
        dry_run=False,
        bout_rows=[bout_row],
    )
    assert asked_down_to == [D]
    assert client.fetched == [EVENT_URL, UFC_COM_FIGHT_URL]
    assert _writes(conn, "SET bout_label") == [
        ("UFC Lightweight Title Bout", 103, "UFC Lightweight Title Bout")
    ]


UFC_COM_FIGHT_URL_2 = "http://ufcstats.com/fight-details/ddd444"


def test_one_failing_ufc_com_bout_does_not_drop_the_rest_of_its_event(fakedb, monkeypatch):
    """Two ufc.com bouts of the same event: the first one's page fails, the
    second one is still labelled."""
    index = [
        SimpleNamespace(
            event=SimpleNamespace(event_date=D, name="UFC 313: Oliveira vs. Lopes"),
            detail_url=EVENT_URL,
        )
    ]
    monkeypatch.setattr(bbl, "cargar_indice_completo", lambda *_a: index)
    second_row = (
        _event_html()
        .split("<tbody>")[1]
        .split("</tbody>")[0]
        .replace(UFC_COM_FIGHT_URL, UFC_COM_FIGHT_URL_2)
        .replace("Charles Oliveira", "Alex Pereira")
        .replace("Diego Lopes", "Magomed Ankalaev")
        .replace("fighter-details/r1", "fighter-details/r2")
        .replace("fighter-details/b1", "fighter-details/b2")
    )
    event_html = _event_html().replace("</tbody>", second_row + "</tbody>")
    rest = ("KO/TKO", True, True, "Herb Dean", False, None, None, None, None, None, None, None)
    bouts = [
        (103, 201, 202, "Charles Oliveira", "Diego Lopes", *rest),
        (104, 203, 204, "Alex Pereira", "Magomed Ankalaev", *rest),
    ]
    name = "UFC 313: Oliveira vs. Lopes"
    conn, client, counts = _run(
        fakedb,
        [_cand(103, "ufc.com", "a", name=name), _cand(104, "ufc.com", "b", name=name)],
        # The first bout's page is missing: the fake client raises KeyError.
        {EVENT_URL: event_html, UFC_COM_FIGHT_URL_2: _details("UFC Light Heavyweight Title Bout")},
        dry_run=False,
        bout_rows=bouts,
    )
    assert client.fetched == [EVENT_URL, UFC_COM_FIGHT_URL, UFC_COM_FIGHT_URL_2]
    assert counts["errores"] == 1
    assert _writes(conn, "SET bout_label") == [
        ("UFC Light Heavyweight Title Bout", 104, "UFC Light Heavyweight Title Bout")
    ]
    assert counts["rotulos_guardados"] == 1


def test_no_index_walk_when_every_bout_has_its_own_link(fakedb, monkeypatch):
    monkeypatch.setattr(
        bbl, "cargar_indice_completo", lambda *_a: pytest.fail("index walked for nothing")
    )
    _run(fakedb, TWO_UFCSTATS, TWO_PAGES, dry_run=True)


# ---------------------------------------------------------------------- the CLI


def _spy_main(monkeypatch, argv, result=None):
    seen: dict = {}

    class _Conn:
        def close(self):
            seen["closed"] = True

    def fake_open(_dsn, readonly):
        seen["readonly"] = readonly
        return _Conn()

    def fake_run(_conn, _client, _settings, dry_run, limit, after=None):
        seen.update(dry_run=dry_run, limit=limit)
        if after:
            seen["after"] = after
        return result or {"candidatos_total": 900}

    monkeypatch.setattr(bbl, "get_settings", lambda: SETTINGS)
    monkeypatch.setattr(bbl, "_open_connection", fake_open)
    monkeypatch.setattr(bbl, "run", fake_run)
    monkeypatch.setattr(bbl, "configure_logging", lambda: None)
    monkeypatch.setattr("sys.argv", ["backfill_bout_labels", *argv])
    bbl.main()
    return seen


def test_main_dry_run_opens_a_read_only_session(monkeypatch, capsys):
    seen = _spy_main(monkeypatch, ["--dry-run", "--limit", "20"])
    assert seen == {"readonly": True, "dry_run": True, "limit": 20, "closed": True}
    assert "no se ha escrito nada" in capsys.readouterr().out


def test_main_dry_run_without_limit_is_capped(monkeypatch, capsys):
    """A bare --dry-run would select the ~900 bouts and read every page: it
    gets a safe default batch instead; a bigger one needs an explicit --limit."""
    seen = _spy_main(monkeypatch, ["--dry-run"])
    assert seen["limit"] == bbl.DRY_RUN_DEFAULT_LIMIT == 20
    assert "--limit" in capsys.readouterr().out
    assert _spy_main(monkeypatch, ["--dry-run", "--limit", "300"])["limit"] == 300


def test_main_exits_non_zero_when_a_bout_failed(monkeypatch, capsys):
    """A run with errors must not look green to whoever runs it: the report is
    still printed, then exit 1."""
    with pytest.raises(SystemExit) as exc:
        _spy_main(monkeypatch, ["--limit", "2"], result={"combates_en_tanda": 2, "errores": 1})
    assert exc.value.code == 1
    assert '"errores": 1' in capsys.readouterr().out


def test_main_exits_zero_without_errors(monkeypatch):
    _spy_main(monkeypatch, ["--limit", "2"], result={"combates_en_tanda": 2, "errores": 0})


def test_main_real_run_opens_a_writable_session(monkeypatch):
    seen = _spy_main(monkeypatch, [])
    assert seen["readonly"] is False and seen["dry_run"] is False and seen["limit"] is None


# ------------------------------------------- the SQL, EXECUTED (SQLite in memory)
#
# That the SQL contains a phrase proves nothing about WHO it selects. Here the
# whole run() goes against a minimal schema: the dry-run changes nothing, the
# real run fills only the selection, never lowers a true, and a second run
# finds nothing left to do (resumable).


SCHEMA = """
CREATE TABLE events (id INTEGER PRIMARY KEY, name TEXT, event_date TEXT);
CREATE TABLE fighters (id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE fights (
    id INTEGER PRIMARY KEY, event_id INTEGER, source TEXT, source_id TEXT,
    fighter_red_id INTEGER, fighter_blue_id INTEGER,
    fighter_red_name TEXT, fighter_blue_name TEXT,
    bout_label TEXT, is_title_fight BOOLEAN, scheduled_rounds INTEGER,
    status TEXT, updated_at TEXT, method TEXT
);
INSERT INTO events VALUES (900, 'UFC 313', '2025-03-08'), (901, 'UFC 999', '2099-01-01');
--          id   ev   source      source_id          label         title  rnds status   method
INSERT INTO fights VALUES
 (101, 900, 'ufcstats', '/fight-details/aaa111', NULL, NULL, 'A', 'B', NULL, 0, 5, NULL, NULL, 'KO/TKO'),
 (102, 900, 'ufcstats', '/fight-details/bbb222', NULL, NULL, 'C', 'D', NULL, 1, 3, NULL, NULL, 'Decision'),
 (104, 900, 'ufcstats', '/fight-details/ddd444', NULL, NULL, 'E', 'F', NULL, 0, 3, NULL, NULL, 'KO/TKO'),
 (105, 900, 'ufcstats', '/fight-details/eee555', NULL, NULL, 'G', 'H', 'Heavyweight Bout', 0, 5, NULL, NULL, 'KO/TKO'),
 (106, 900, 'ufcstats', '/fight-details/fff666', NULL, NULL, 'I', 'J', NULL, 1, 5, 'cancelled', NULL, NULL),
 (107, 901, 'ufcstats', '/fight-details/ggg777', NULL, NULL, 'K', 'L', NULL, 1, 5, NULL, NULL, NULL),
 (108, 900, 'ufcstats', '/fight-details/jjj000', NULL, NULL, 'Q', 'R', NULL, 1, 5, 'scheduled', NULL, NULL);
"""


class _SqliteCursor:
    def __init__(self, db):
        self._cur = db.cursor()
        self._rows: list = []
        self.rowcount = -1

    def execute(self, sql, params=None):
        self._cur.execute(sql.replace("%s", "?"), list(params or []))
        self._rows = self._cur.fetchall()
        self.rowcount = len(self._rows) if "RETURNING" in sql else self._cur.rowcount

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _SqliteConn:
    def __init__(self):
        self.db = sqlite3.connect(":memory:")
        self.db.create_function("NOW", 0, lambda: "now")
        self.db.executescript(SCHEMA)

    def cursor(self):
        return _SqliteCursor(self.db)

    def commit(self):
        self.db.commit()

    def rollback(self):
        self.db.rollback()

    def rows(self):
        return self.db.execute(
            "SELECT id, bout_label, is_title_fight FROM fights ORDER BY id"
        ).fetchall()


def test_run_against_a_real_sql_engine(monkeypatch):
    monkeypatch.setattr(bbl, "fights_have_bout_label", lambda _c: True)
    conn = _SqliteConn()
    before = conn.rows()

    dry_client = _FakeClient(TWO_PAGES)
    dry = bbl.run(conn, dry_client, SETTINGS, dry_run=True, limit=None)
    assert conn.rows() == before, "the dry-run changed the table"
    assert (dry["candidatos_total"], dry["combates_en_tanda"]) == (2, 2)
    assert (dry["rotulos_a_guardar"], dry["titulos_a_subir"]) == (2, 1)
    assert sorted(dry_client.fetched) == [URL_F1, URL_F2]

    real = bbl.run(conn, _FakeClient(TWO_PAGES), SETTINGS, dry_run=False, limit=1)
    assert (real["candidatos_total"], real["combates_en_tanda"]) == (2, 1)
    real2 = bbl.run(conn, _FakeClient(TWO_PAGES), SETTINGS, dry_run=False, limit=None)
    assert real2["candidatos_total"] == 1, "the batch already filled is not selected again"
    assert conn.rows() == [
        (101, "UFC Lightweight Title Bout", 1),  # 5 rounds, belt: raised
        (102, "Lightweight Bout", 1),  # ufc.com said title: never lowered
        (104, None, 0),  # 3 rounds, no title: out of scope
        (105, "Heavyweight Bout", 0),  # already labelled
        (106, None, 1),  # cancelled
        (107, None, 1),  # not fought yet
        (108, None, 1),  # past event but never fought (scheduled, no method)
    ]

    last_client = _FakeClient(TWO_PAGES)
    last = bbl.run(conn, last_client, SETTINGS, dry_run=False, limit=None)
    assert last["candidatos_total"] == 0 and last_client.fetched == []


# ------------------------------------- a batch stuck on bouts that never fill
#
# A bout whose page has no label, that cannot be matched or that fails stays
# NULL, so it is selected again — newest first, at the top of every --limit
# batch. Without a way past them, a batched run asks for the same pages forever
# and fills nothing. --after starts the next batch right after the last bout of
# this one (keyset on event date + id), and the report says it. Not an OFFSET:
# the cron filling a stuck bout between batches made an offset skip one never
# tried (review of 7-dic-2026).


def test_after_goes_to_the_sql_as_a_keyset_parameter():
    sql, params = bbl.candidates_sql(limit=20, after=("2025-06-01", 202))
    flat = _flat(sql)
    assert "AND (e.event_date < %s OR (e.event_date = %s AND fi.id > %s))" in flat
    assert "OFFSET" not in flat
    assert flat.endswith("ORDER BY e.event_date DESC, fi.id LIMIT %s")
    assert params == ["2025-06-01", "2025-06-01", 202, 20]
    sql, params = bbl.candidates_sql(limit=20)
    assert _flat(sql).endswith("LIMIT %s") and params == [20]


STUCK_EMPTY = "<html><body></body></html>"
URL_STUCK1 = "http://ufcstats.com/fight-details/hhh888"
URL_STUCK2 = "http://ufcstats.com/fight-details/iii999"


def _stuck_conn():
    """Two 5-round bouts NEWER than the rest whose pages carry no label."""
    conn = _SqliteConn()
    conn.db.executescript(
        """
        INSERT INTO events VALUES (902, 'UFC 316', '2025-06-01');
        INSERT INTO fights VALUES
         (201, 902, 'ufcstats', '/fight-details/hhh888', NULL, NULL, 'M', 'N', NULL, 0, 5, NULL, NULL, 'KO/TKO'),
         (202, 902, 'ufcstats', '/fight-details/iii999', NULL, NULL, 'O', 'P', NULL, 0, 5, NULL, NULL, 'KO/TKO');
        """
    )
    return conn


STUCK_PAGES = {**TWO_PAGES, URL_STUCK1: STUCK_EMPTY, URL_STUCK2: STUCK_EMPTY}


def test_a_limited_batch_moves_past_the_bouts_that_never_fill(monkeypatch):
    monkeypatch.setattr(bbl, "fights_have_bout_label", lambda _c: True)
    conn = _stuck_conn()

    first_client = _FakeClient(STUCK_PAGES)
    first = bbl.run(conn, first_client, SETTINGS, dry_run=False, limit=2)
    assert sorted(first_client.fetched) == [URL_STUCK1, URL_STUCK2]
    assert first["rotulos_guardados"] == 0
    assert first["siguen_sin_rotulo"] == 2
    assert first["siguiente_after"] == "2025-06-01:202"

    second_client = _FakeClient(STUCK_PAGES)
    after = bbl.parse_after(first["siguiente_after"])
    second = bbl.run(conn, second_client, SETTINGS, dry_run=False, limit=2, after=after)
    assert sorted(second_client.fetched) == [URL_F1, URL_F2]
    assert second["rotulos_guardados"] == 2
    assert second["siguen_sin_rotulo"] == 0
    assert second["siguiente_after"] == "2025-03-08:102"

    third_client = _FakeClient(STUCK_PAGES)
    after = bbl.parse_after(second["siguiente_after"])
    third = bbl.run(conn, third_client, SETTINGS, dry_run=False, limit=2, after=after)
    assert third["candidatos_total"] == 2  # only the two that never fill
    assert third["combates_en_tanda"] == 0 and third_client.fetched == []


def test_the_cron_filling_a_stuck_bout_between_batches_skips_nothing(monkeypatch):
    """The daily cron fills bout 201 between two batches: the next batch must
    still try 101 (an OFFSET of 2 skipped it)."""
    monkeypatch.setattr(bbl, "fights_have_bout_label", lambda _c: True)
    conn = _stuck_conn()
    first = bbl.run(conn, _FakeClient(STUCK_PAGES), SETTINGS, dry_run=False, limit=2)
    conn.db.execute("UPDATE fights SET bout_label = 'Welterweight Bout' WHERE id = 201")
    conn.db.commit()

    client = _FakeClient(STUCK_PAGES)
    after = bbl.parse_after(first["siguiente_after"])
    bbl.run(conn, client, SETTINGS, dry_run=False, limit=2, after=after)
    assert sorted(client.fetched) == [URL_F1, URL_F2]


def test_a_dry_run_batch_counts_every_bout_as_still_unlabelled(fakedb):
    _conn, _client, counts = _run(fakedb, TWO_UFCSTATS, TWO_PAGES, dry_run=True, limit=2)
    assert counts["siguen_sin_rotulo"] == 2
    assert counts["siguiente_after"] == "2025-03-08:102"


def test_main_passes_after_and_tells_the_next_one(monkeypatch, capsys):
    seen = _spy_main(
        monkeypatch, ["--limit", "2", "--after", "2025-06-01:202"],
        result={"combates_en_tanda": 2, "siguen_sin_rotulo": 0, "siguiente_after": "2025-03-08:102"},
    )
    assert seen["limit"] == 2 and seen["after"] == ("2025-06-01", 202)
    # Even with nothing stuck in THIS batch: earlier stuck ones still head the selection.
    assert "--limit 2 --after 2025-03-08:102" in capsys.readouterr().out


def test_main_says_nothing_about_after_when_the_batch_was_empty(monkeypatch, capsys):
    _spy_main(monkeypatch, ["--limit", "2"], result={"combates_en_tanda": 0, "siguen_sin_rotulo": 0})
    assert "--after" not in capsys.readouterr().out


@pytest.mark.parametrize("bad", ["2025-06-01", "202", "2025-13-01:202", "2025-06-01:x"])
def test_main_rejects_a_malformed_after(monkeypatch, bad):
    with pytest.raises(SystemExit) as exc:
        _spy_main(monkeypatch, ["--limit", "2", "--after", bad])
    assert exc.value.code == 2


@pytest.mark.parametrize("readonly", [True, False])
def test_open_connection_sets_the_session_read_only_on_the_dry_run(monkeypatch, readonly):
    """The second barrier of the dry-run: Postgres itself rejects any write.
    main() is tested with _open_connection faked, so this checks the real one
    (with psycopg2.connect faked: no database)."""
    calls: list = []

    class _Conn:
        def set_session(self, **kw):
            calls.append(kw)

    monkeypatch.setattr(bbl.psycopg2, "connect", lambda dsn: _Conn())
    bbl._open_connection("postgres://fake/db", readonly=readonly)
    assert calls == [{"readonly": readonly}]
