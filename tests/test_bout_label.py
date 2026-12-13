"""UFCStats' bout label, stored as it is [b-rotulo-titulo].

Every UFCStats fight-details page heads the bout with its own label:
"Light Heavyweight Bout", "UFC Heavyweight Title Bout", "Ultimate Fighter 33
Welterweight Tournament Title Bout", "Road to UFC Season 4 Flyweight Tournament
Title Bout". Until now nobody read it, and the web had to GUESS what was a belt
from the 5 rounds (4 bouts had to be fixed by hand on 6-dic-2026).

backfill_results already opens that page once per bout after the velada (for
the result, the stats and the rounds), so the label costs zero extra requests:
  - it goes to fights.bout_label (migration 036) — skipped and counted, never
    a crash, while the column does not exist yet;
  - and it may RAISE fights.is_title_fight for a UFC belt, with or without the
    column, but never lower it [e-title-fix].

HTML inline + the real 2026-12 fixture + fakedb; no network, no real DB.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest
from bs4 import BeautifulSoup

from src.scrapers.backfill_results import _Bout, _fill_event
from src.scrapers.config import Settings
from src.scrapers.parsers.fights import is_title_label, parse_bout_label
from src.scrapers.repositories.fights import (
    fights_have_bout_label,
    update_fight_bout_label,
)

FIXTURES = Path(__file__).parent / "fixtures"
SETTINGS = Settings(database_url="postgres://fake/db", anthropic_api_key=None)

EVENT_URL = "http://ufcstats.com/event-details/e1"
FIGHT_URL = "http://ufcstats.com/fight-details/f1"
RED_HREF = "http://ufcstats.com/fighter-details/r1"
BLUE_HREF = "http://ufcstats.com/fighter-details/b1"


def _soup(html: str) -> BeautifulSoup:
    return BeautifulSoup(html, "lxml")


def _head(label_inner_html: str) -> str:
    """The fight head exactly as UFCStats renders it: icons first, then text."""
    return (
        '<div class="b-fight-details__fight"><div class="b-fight-details__fight-head">'
        f'<i class="b-fight-details__fight-title">{label_inner_html}</i>'
        "</div></div>"
    )


# ------------------------------------------------------------------ 1) parser


def test_parses_the_label_of_the_real_2026_12_page():
    html = (FIXTURES / "ufcstats_fight_2026_12_satybaldiev_gnizditskiy.html").read_text(
        encoding="utf-8"
    )
    assert parse_bout_label(_soup(html)) == "Light Heavyweight Bout"


def test_parses_a_title_label_and_ignores_the_belt_icon():
    html = _head(
        '\n  <img src="http://1e49bc5171d173577ecd-1323f4090557a33db01577564f60846c'
        '.r80.cf1.rackcdn.com/belt.png">\n  \n  UFC Heavyweight Title Bout\n'
    )
    assert parse_bout_label(_soup(html)) == "UFC Heavyweight Title Bout"


@pytest.mark.parametrize(
    "label",
    [
        "Ultimate Fighter 33 Welterweight Tournament Title Bout",
        "Road to UFC Season 4 Flyweight Tournament Title Bout",
        "UFC Interim Lightweight Title Bout",
        "Women's Strawweight Bout",
        "Catch Weight Bout",
    ],
)
def test_keeps_the_label_verbatim(label):
    html = _head(f'<img src="http://x/perf.png">\n   {label}  ')
    assert parse_bout_label(_soup(html)) == label


def test_no_head_or_empty_head_is_none_not_an_empty_string():
    assert parse_bout_label(_soup("<html><body></body></html>")) is None
    assert parse_bout_label(_soup(_head('<img src="http://x/belt.png">  '))) is None


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("UFC Heavyweight Title Bout", True),
        ("UFC Interim Lightweight Title Bout", True),
        ("Ultimate Fighter 33 Welterweight Tournament Title Bout", True),
        ("Road to UFC Season 4 Flyweight Tournament Title Bout", True),
        ("Light Heavyweight Bout", False),
        ("Catch Weight Bout", False),
        (None, None),
    ],
)
def test_is_title_label(label, expected):
    assert is_title_label(label) is expected


# ------------------------------------------------------------- 2) repository


def test_update_bout_label_is_guarded(fakedb):
    conn = fakedb.Connection(lambda sql, params=None: [(1,)])
    assert update_fight_bout_label(conn, 21246, "UFC Heavyweight Title Bout") is True
    ((sql, params),) = conn.cursors[0].executed
    flat = " ".join(sql.split())
    assert "SET bout_label = %s" in flat
    assert "bout_label IS DISTINCT FROM %s" in flat
    assert params == ("UFC Heavyweight Title Bout", 21246, "UFC Heavyweight Title Bout")


def test_column_check_reads_information_schema(fakedb):
    present = fakedb.Connection(lambda sql, params=None: [(1,)])
    absent = fakedb.Connection(lambda sql, params=None: [])
    assert fights_have_bout_label(present) is True
    assert fights_have_bout_label(absent) is False
    sql, params = absent.cursors[0].executed[0]
    assert "information_schema.columns" in sql
    assert params == ("fights", "bout_label")


# ------------------------------------------------- 3) backfill_results wiring


def _event_html() -> str:
    return f"""<html><body><table><tbody>
<tr data-link="{FIGHT_URL}">
  <td><p>W</p><p>L</p></td>
  <td><p><a href="{RED_HREF}">Ciryl Gane</a></p>
      <p><a href="{BLUE_HREF}">Josh Hokit</a></p></td>
  <td><p>25</p><p>22</p></td><td><p>2</p><p>0</p></td>
  <td><p>0</p><p>0</p></td><td><p>0</p><p>0</p></td>
  <td><img src="http://x/belt.png"><p>Heavyweight</p></td>
  <td><p>KO/TKO</p><p>Punches</p></td><td><p>2</p></td><td><p>3:44</p></td>
</tr></tbody></table></body></html>"""


def _details_html(label_inner: str) -> str:
    return f"""<html><body>
<div class="b-fight-details__persons clearfix">
  <div class="b-fight-details__person">
    <i class="b-fight-details__person-status">W</i>
    <h3 class="b-fight-details__person-name"><a href="{RED_HREF}">Ciryl Gane </a></h3>
  </div>
  <div class="b-fight-details__person">
    <i class="b-fight-details__person-status">L</i>
    <h3 class="b-fight-details__person-name"><a href="{BLUE_HREF}">Josh Hokit </a></h3>
  </div>
</div>
{_head(label_inner)}
</body></html>"""


class _FakeClient:
    def __init__(self, pages):
        self.pages = pages
        self.fetched: list[str] = []

    def fetch(self, url):
        self.fetched.append(url)
        return SimpleNamespace(soup=_soup(self.pages[url]))


def _bout() -> _Bout:
    # Result already filled (ESPN-free, real ufcstats method): only the rounds,
    # the label and the title flag can still be written on this pass.
    return _Bout(19300, 201, 202, "Ciryl Gane", "Josh Hokit", method="KO/TKO")


def _responder(column_exists: bool):
    def respond(sql, params=None):
        if "information_schema.columns" in sql:
            return [(1,)] if column_exists else []
        return [(1,)]

    return respond


def _writes(conn, marker: str):
    return [
        params
        for cursor in conn.cursors
        for sql, params in cursor.executed
        if marker in " ".join(sql.split())
    ]


def _run(fakedb, column_exists: bool, label_inner: str, dry_run: bool = False):
    conn = fakedb.Connection(_responder(column_exists))
    client = _FakeClient({EVENT_URL: _event_html(), FIGHT_URL: _details_html(label_inner)})
    counts: Counter = Counter()
    _fill_event(conn, client, SETTINGS, 1096, [_bout()], EVENT_URL, counts, dry_run)
    return conn, client, counts


def test_fill_event_stores_the_label_with_no_extra_request(fakedb):
    conn, client, counts = _run(fakedb, True, '<img src="http://x/belt.png"> UFC Heavyweight Title Bout')
    assert _writes(conn, "SET bout_label") == [
        ("UFC Heavyweight Title Bout", 19300, "UFC Heavyweight Title Bout")
    ]
    assert counts["bout_labels_written"] == 1
    # The same two pages as before: event + fight details. Nothing new fetched.
    assert client.fetched == [EVENT_URL, FIGHT_URL]


def test_fill_event_sets_the_title_flag_from_the_label(fakedb):
    conn, _client, counts = _run(fakedb, True, " UFC Heavyweight Title Bout")
    assert _writes(conn, "SET is_title_fight = TRUE") == [(19300,)]
    assert counts["title_flags_from_ufcstats"] == 1


# ------------------- [e-title-fix] UFCStats may PUT a title, never TAKE it away
#
# The owner's call (Ronda 3): ufc.com > UFCStats in the project's order of
# authority, so a true that ufc.com set is never lowered by a UFCStats label.
# The label can only raise false/NULL to true, and only for a UFC belt: the
# BMF and the tournament finals (TUF, Road to UFC) stay non-belts [b-pre2001,
# d-titulo].


def test_fill_event_never_lowers_a_title_flag(fakedb):
    """A plain 'Heavyweight Bout' over a ufc.com true: the flag is left alone."""
    conn, _client, counts = _run(fakedb, True, " Heavyweight Bout")
    assert _writes(conn, "is_title_fight") == []
    assert counts["title_flags_from_ufcstats"] == 0


@pytest.mark.parametrize(
    "label",
    [
        "Ultimate Fighter 33 Welterweight Tournament Title Bout",
        "Road to UFC Season 4 Flyweight Tournament Title Bout",
    ],
)
def test_fill_event_tournament_final_does_not_raise_the_flag(fakedb, label):
    conn, _client, counts = _run(fakedb, True, f'<img src="http://x/belt.png"> {label}')
    assert _writes(conn, "SET bout_label") == [(label, 19300, label)]
    assert _writes(conn, "is_title_fight") == []
    assert counts["title_flags_from_ufcstats"] == 0


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("UFC Heavyweight Title Bout", True),
        ("UFC Interim Lightweight Title Bout", True),
        ("UFC Women's Strawweight Title Bout", True),
        ("Ultimate Fighter 33 Welterweight Tournament Title Bout", False),
        ("Road to UFC Season 4 Flyweight Tournament Title Bout", False),
        ("UFC BMF Title Bout", False),
        ("Light Heavyweight Bout", False),
        (None, False),
        # Same rule as the web's cinturonPorRotuloSql: "UFC ... Title Bout" only.
        ("ufc heavyweight title bout", True),
        ("Strikeforce Light Heavyweight Title Bout", False),
        ("Pride Title Bout", False),
        ("UFC Heavyweight Title Bout Rematch", False),
        ("UFC Flyweight Tournaments Title Bout", False),
    ],
)
def test_is_ufc_belt_label(label, expected):
    from src.scrapers.parsers.fights import is_ufc_belt_label

    assert is_ufc_belt_label(label) is expected


def test_raise_title_flag_only_ever_sets_true(fakedb):
    from src.scrapers.repositories import fights as repo

    assert not hasattr(repo, "update_fight_title_flag"), "a writer that can lower the flag must not exist"
    conn = fakedb.Connection(lambda sql, params=None: [(1,)])
    assert repo.raise_fight_title_flag(conn, 21246) is True
    ((sql, params),) = conn.cursors[0].executed
    flat = " ".join(sql.split())
    assert "SET is_title_fight = TRUE" in flat
    assert "is_title_fight IS NOT TRUE" in flat
    assert params == (21246,)
    untouched = fakedb.Connection(lambda sql, params=None: [])
    assert repo.raise_fight_title_flag(untouched, 21246) is False


def test_fill_event_without_the_column_skips_the_label_but_not_the_flag(fakedb):
    """Migration 036 not applied yet: no UPDATE that would abort the whole
    transaction; counted instead, and the title flag still lands."""
    conn, _client, counts = _run(fakedb, False, " UFC Heavyweight Title Bout")
    assert _writes(conn, "SET bout_label") == []
    assert counts["bout_label_sin_columna"] == 1
    assert _writes(conn, "SET is_title_fight = TRUE") == [(19300,)]


def test_fill_event_without_a_label_touches_neither(fakedb):
    conn, _client, _counts = _run(fakedb, True, "")
    assert _writes(conn, "SET bout_label") == []
    assert _writes(conn, "SET is_title_fight") == []


def test_fill_event_dry_run_writes_nothing(fakedb):
    conn, _client, _counts = _run(fakedb, True, " UFC Heavyweight Title Bout", dry_run=True)
    assert _writes(conn, "SET bout_label") == []
    assert _writes(conn, "SET is_title_fight") == []


# ------------------------------------- 4) the BMF is not a division belt [b-rotulo-titulo]
#
# UFCStats labels the BMF "UFC BMF Title Bout" and gives it the belt icon
# (read live 7-dic-2026: UFC 244 Masvidal-Diaz, UFC 291 Poirier-Gaethje 2,
# UFC 300 Holloway-Gaethje, UFC 318 Holloway-Poirier 3, and UFC 335
# Oliveira-Lopes before the velada). The 4 fought ones are stored with
# is_title_fight = false and none of the 481 ufcstats titles is a BMF, so the
# flag keeps that meaning until the owner decides otherwise; the literal label
# still goes to fights.bout_label.


@pytest.mark.parametrize(
    "label",
    ["UFC BMF Title Bout", "ufc bmf title bout", "UFC Lightweight BMF Title Bout"],
)
def test_bmf_label_is_not_a_title(label):
    assert is_title_label(label) is False


def test_fill_event_bmf_keeps_the_label_but_not_the_flag(fakedb):
    conn, _client, counts = _run(fakedb, True, '<img src="http://x/belt.png"> UFC BMF Title Bout')
    assert _writes(conn, "SET bout_label") == [
        ("UFC BMF Title Bout", 19300, "UFC BMF Title Bout")
    ]
    # [e-title-fix]: not a belt, and the flag is never lowered either.
    assert _writes(conn, "is_title_fight") == []
    assert counts["bout_labels_written"] == 1


# ------------------------------------------- 5) the counters reach the summary


def test_main_summary_prints_the_bout_label_counters(monkeypatch, capsys):
    import json
    import sys as _sys

    import src.scrapers.backfill_results as br

    fake = Counter(
        {"bouts_filled": 11, "bout_labels_written": 9, "bout_label_sin_columna": 2,
         "title_flags_from_ufcstats": 1}
    )
    monkeypatch.setattr(br, "backfill", lambda **_kw: fake)
    monkeypatch.setattr(_sys, "argv", ["backfill_results"])
    br.main()
    out = json.loads(capsys.readouterr().out)
    assert out["bout_labels_written"] == 9
    assert out["bout_label_sin_columna"] == 2
    assert out["title_flags_from_ufcstats"] == 1
    assert out["bouts_filled"] == 11


# ----------------------------- [codex-c8] the dry-run shows the flag it would raise
#
# Until now `_fill_bout_label` returned early on --dry-run, so the rehearsal
# always said "0 titles" even when the real run would change some. The dry-run
# now ASKS (one read-only SELECT) and counts + logs, with the same raise-only
# rule as the real run [e-title-fix].


def _dry_responder(flag_would_rise: bool):
    def respond(sql, params=None):
        if "information_schema.columns" in sql:
            return [(1,)]
        if "SELECT 1 FROM fights" in " ".join(sql.split()):
            return [(1,)] if flag_would_rise else []
        return [(1,)]

    return respond


def _run_dry(fakedb, label_inner: str, flag_would_rise: bool):
    conn = fakedb.Connection(_dry_responder(flag_would_rise))
    client = _FakeClient({EVENT_URL: _event_html(), FIGHT_URL: _details_html(label_inner)})
    counts: Counter = Counter()
    _fill_event(conn, client, SETTINGS, 1096, [_bout()], EVENT_URL, counts, True)
    return conn, counts


def test_dry_run_counts_and_logs_the_title_flag_it_would_raise(fakedb, caplog):
    caplog.set_level("INFO", logger="src.scrapers.backfill_results")
    conn, counts = _run_dry(fakedb, " UFC Heavyweight Title Bout", flag_would_rise=True)
    assert counts["title_flags_from_ufcstats"] == 1
    assert fakedb.mutating_statements(conn) == []
    assert "UFC Heavyweight Title Bout" in caplog.text
    assert "dry-run" in caplog.text


def test_dry_run_does_not_count_a_flag_already_true(fakedb):
    conn, counts = _run_dry(fakedb, " UFC Heavyweight Title Bout", flag_would_rise=False)
    assert counts["title_flags_from_ufcstats"] == 0
    assert fakedb.mutating_statements(conn) == []


@pytest.mark.parametrize(
    "label", [" UFC BMF Title Bout", " Heavyweight Bout", " Ultimate Fighter 33 Welterweight Tournament Title Bout"]
)
def test_dry_run_never_counts_a_lowering_or_a_non_belt(fakedb, label):
    conn, counts = _run_dry(fakedb, label, flag_would_rise=True)
    assert counts["title_flags_from_ufcstats"] == 0
    assert fakedb.mutating_statements(conn) == []


def test_title_flag_would_rise_is_read_only(fakedb):
    from src.scrapers.repositories.fights import title_flag_would_rise

    conn = fakedb.Connection(lambda sql, params=None: [(1,)])
    assert title_flag_would_rise(conn, 21246) is True
    ((sql, params),) = conn.cursors[0].executed
    flat = " ".join(sql.split())
    assert flat.startswith("SELECT 1 FROM fights")
    assert "is_title_fight IS NOT TRUE" in flat
    assert params == (21246,)
    assert fakedb.mutating_statements(conn) == []
    assert title_flag_would_rise(fakedb.Connection(lambda sql, params=None: []), 21246) is False


# ------------------------- [codex-c6] a COMPLETE bout also gets its label stored
#
# The label used to ride only on a pass made for something else (result,
# stats, referee), so a bout already complete kept bout_label NULL forever.
# The daily cron (60-day window, ufc.com events) now also comes back for a
# missing label, once the column exists. Two traps it must NOT fall into:
#   (a) --historico never asks for labels: with no window it would open every
#       fight page of the back catalogue (~8.800 requests). The back catalogue
#       has its own bounded, explicit tool [e-backfill];
#   (b) no mass change of is_title_fight: a visit can only RAISE a UFC belt
#       [e-title-fix], and only inside the 60-day window.


def _flat_sql(**kw) -> str:
    from src.scrapers.backfill_results import events_needing_results_sql

    sql, _params = events_needing_results_sql(**kw)
    return " ".join(sql.split())


def test_events_sql_asks_for_labels_only_in_cron_mode_with_the_column():
    assert "fi.bout_label IS NULL" in _flat_sql(with_label=True)
    assert "fi.bout_label" not in _flat_sql()
    # Trap (a): the back catalogue never re-qualifies for a label.
    assert "fi.bout_label" not in _flat_sql(historico=True, with_label=True)


def _complete_bout(bout_label=None) -> _Bout:
    return _Bout(
        19300, 201, 202, "Ciryl Gane", "Josh Hokit", method="KO/TKO - Punches",
        has_stats=True, has_round_stats=True, referee="Herb Dean", bout_label=bout_label,
    )


def _run_complete(fakedb, bout, label_reason: bool):
    conn = fakedb.Connection(_responder(True))
    client = _FakeClient(
        {EVENT_URL: _event_html(), FIGHT_URL: _details_html(" UFC Heavyweight Title Bout")}
    )
    counts: Counter = Counter()
    _fill_event(
        conn, client, SETTINGS, 1096, [bout], EVENT_URL, counts, False, label_reason=label_reason
    )
    return conn, client, counts


def test_fill_event_stores_the_label_of_a_complete_bout(fakedb):
    conn, client, counts = _run_complete(fakedb, _complete_bout(), label_reason=True)
    assert client.fetched == [EVENT_URL, FIGHT_URL]
    assert _writes(conn, "SET bout_label") == [
        ("UFC Heavyweight Title Bout", 19300, "UFC Heavyweight Title Bout")
    ]
    assert counts["bout_labels_written"] == 1
    # Nothing else of a complete bout is rewritten on that visit.
    assert _writes(conn, "SET winner_id") == []
    assert _writes(conn, "fight_stats") == []


def test_fill_event_skips_a_complete_bout_that_already_has_its_label(fakedb):
    conn, client, _counts = _run_complete(
        fakedb, _complete_bout("UFC Heavyweight Title Bout"), label_reason=True
    )
    assert client.fetched == [EVENT_URL]
    assert fakedb.mutating_statements(conn) == []


def test_fill_event_without_the_label_reason_skips_a_complete_bout(fakedb):
    """historico, or a database without migration 036: as before."""
    conn, client, _counts = _run_complete(fakedb, _complete_bout(), label_reason=False)
    assert client.fetched == [EVENT_URL]
    assert fakedb.mutating_statements(conn) == []


def _bout_row(*extra):
    return (
        11, 201, 202, "Ciryl Gane", "Josh Hokit", "KO/TKO - Punches",
        True, True, "Herb Dean", False, None, None, None, None, None, None, 201, *extra,
    )


def test_get_bouts_reads_the_label_only_when_asked(fakedb):
    from src.scrapers.backfill_results import _get_bouts

    with_col = fakedb.Connection(lambda sql, params=None: [_bout_row("Heavyweight Bout")])
    assert _get_bouts(with_col, 5, True)[0].bout_label == "Heavyweight Bout"
    assert "fi.bout_label" in with_col.cursors[0].executed[0][0]

    without = fakedb.Connection(lambda sql, params=None: [_bout_row()])
    assert _get_bouts(without, 5)[0].bout_label is None
    assert "fi.bout_label" not in without.cursors[0].executed[0][0]


def _spy_backfill(monkeypatch, column_exists: bool):
    import contextlib

    import src.scrapers.backfill_results as br

    seen: dict = {}

    @contextlib.contextmanager
    def fake_connect(_url):
        yield object()

    def fake_events(_conn, _limit, **kw):
        seen.update(kw)
        return []

    monkeypatch.setattr(br, "get_settings", lambda: SETTINGS)
    monkeypatch.setattr(br, "connect", fake_connect)
    monkeypatch.setattr(br, "fights_have_bout_label", lambda _c: column_exists)
    monkeypatch.setattr(br, "_get_events_needing_results", fake_events)
    return br, seen


@pytest.mark.parametrize(
    ("historico", "column_exists", "expected"),
    [(False, True, True), (False, False, False), (True, True, False)],
)
def test_backfill_asks_for_labels_only_in_cron_mode_with_the_column(
    monkeypatch, historico, column_exists, expected
):
    br, seen = _spy_backfill(monkeypatch, column_exists)
    br.backfill(dry_run=True, historico=historico)
    assert seen["with_label"] is expected


def _spy_backfill_loop(monkeypatch, column_exists: bool):
    """Runs backfill() through ONE matched event and spies what reaches the
    two calls that carry the label: _get_bouts and _fill_event [codex-c6]."""
    import contextlib

    import src.scrapers.backfill_results as br

    seen: dict = {"get_bouts": [], "fill_event": []}

    @contextlib.contextmanager
    def fake_connect(_url):
        yield object()

    class FakeClient:
        def __init__(self, _settings):
            pass

        def fetch(self, _url):
            return SimpleNamespace(soup=None)

    def fake_get_bouts(_conn, event_id, *args):
        seen["get_bouts"].append((event_id, *args))
        return []

    def fake_fill_event(*_args, **kw):
        seen["fill_event"].append(kw)

    monkeypatch.setattr(br, "get_settings", lambda: SETTINGS)
    monkeypatch.setattr(br, "connect", fake_connect)
    monkeypatch.setattr(br, "fights_have_bout_label", lambda _c: column_exists)
    monkeypatch.setattr(
        br, "_get_events_needing_results",
        lambda _c, _l, **_kw: [(5, "UFC 335", "2026-12-12")],
    )
    monkeypatch.setattr(br, "UfcStatsClient", FakeClient)
    monkeypatch.setattr(br, "parse_events_index", lambda _soup, _s: [])
    monkeypatch.setattr(br, "cargar_indice_completo", lambda *_a, **_kw: [])
    monkeypatch.setattr(br, "_match_event", lambda *_a: EVENT_URL)
    monkeypatch.setattr(br, "emparejar_en_indice", lambda *_a: EVENT_URL)
    monkeypatch.setattr(br, "reconectar_si_hace_falta", lambda c, _abrir: c)
    monkeypatch.setattr(br, "_get_bouts", fake_get_bouts)
    monkeypatch.setattr(br, "_fill_event", fake_fill_event)
    return br, seen


@pytest.mark.parametrize(
    ("historico", "column_exists", "expected"),
    [(False, True, True), (False, False, False), (True, True, False)],
)
def test_backfill_passes_the_label_to_get_bouts_and_fill_event(
    monkeypatch, historico, column_exists, expected
):
    """Cron mode with the column: _get_bouts reads the label AND _fill_event
    gets label_reason=True. Otherwise neither. Without this wiring the cron
    would pick the event for its missing label and then skip every complete
    bout, so the label is never stored and the event comes back every day."""
    br, seen = _spy_backfill_loop(monkeypatch, column_exists)
    br.backfill(dry_run=True, historico=historico)
    assert seen["get_bouts"] == ([(5, True)] if expected else [(5,)])
    assert len(seen["fill_event"]) == 1
    assert seen["fill_event"][0]["label_reason"] is expected
    # Without the date a stale no-contest winner would never be cleared [n-17].
    assert seen["fill_event"][0]["event_date"] == "2026-12-12"
