"""fights.scheduled_rounds: where it comes from and why it was wrong [n-6].

The case that opened it: Garry vs. Amosov (fight 21246, event 1105, 5-dic-2026)
was stored at 3 rounds and finished in R4 3:44. It was the co-main, NOT a title
fight, and ufc.com's card publishes no round count at all, so the upcoming
scraper's rule ("5 if bout_order == 1 or Title, else 3") could only guess 3.
The same rule has UFC 335's co-main (Pereira vs. Pavlovich, fight 19244) at 3
while ESPN's scoreboard says 5.

And the historical import was worse: ufcstats marks a title bout with a belt
ICON, not with text, so ``_infer_scheduled_rounds(weight text)`` never saw
"title" and wrote 3 for every bout. Measured 6-dic-2026: of 8.694 ufcstats
bouts, 3 are stored at 5; 385 ended past their stored rounds and 479 title
bouts sit at 3.

What these tests lock:
  1. the ufcstats event page: the belt icon means 5 rounds;
  2. the fight-details "Time format: 5 Rnd" wins over the event-page guess
     (helper shared by the importers);
  3. ESPN's scoreboard ``format.regulation.periods`` is parsed onto LiveFight;
  4. the daily ESPN pass writes it onto bouts WITHOUT a result, guarded;
  5. the ufc.com upsert no longer re-imposes its guess on every run;
  6. backfill_results corrects it from the ufcstats detail page it already has.

HTML/JSON inline + fakedb; no network, no real DB.
"""

from collections import Counter

from bs4 import BeautifulSoup

from src.scrapers.backfill_results import _Bout, _fill_event
from src.scrapers.config import Settings
from src.scrapers.espn_live_results import parse_scoreboard, regulation_periods
from src.scrapers.parsers.fights import parse_event_fights, scheduled_rounds_from_detail
from src.scrapers.repositories.fights import UpcomingFightRecord, upsert_upcoming_fight
from src.scrapers.scheduled_rounds_espn import sync_scheduled_rounds

SETTINGS = Settings(database_url="postgres://fake/db", anthropic_api_key=None)

BELT = "http://cdn.example/belt.png"
EVENT_URL = "http://ufcstats.com/event-details/e1"
FIGHT_URL = "http://ufcstats.com/fight-details/f1"
RED_HREF = "http://ufcstats.com/fighter-details/r1"
BLUE_HREF = "http://ufcstats.com/fighter-details/b1"


def _row(fight_url: str, weight_cell_html: str, end_round: int = 4) -> str:
    return f"""
<tr data-link="{fight_url}">
  <td><p>W</p><p>L</p></td>
  <td><p><a href="{RED_HREF}">Ian Machado Garry</a></p>
      <p><a href="{BLUE_HREF}">Yaroslav Amosov</a></p></td>
  <td><p>25</p><p>22</p></td>
  <td><p>2</p><p>0</p></td>
  <td><p>0</p><p>0</p></td>
  <td><p>0</p><p>0</p></td>
  <td>{weight_cell_html}</td>
  <td><p>SUB</p><p>Rear Naked Choke</p></td>
  <td><p>{end_round}</p></td>
  <td><p>3:44</p></td>
</tr>"""


def _event_html(weight_cell_html: str) -> str:
    return f"<html><body><table><tbody>{_row(FIGHT_URL, weight_cell_html)}</tbody></table></body></html>"


def _details_html(time_format: str | None) -> str:
    time_item = (
        f"""<i class="b-fight-details__text-item">
        <i class="b-fight-details__label">Time format:</i>
        {time_format}
      </i>"""
        if time_format is not None
        else ""
    )
    return f"""
<html><body>
<div class="b-fight-details__persons clearfix">
  <div class="b-fight-details__person">
    <i class="b-fight-details__person-status">W</i>
    <h3 class="b-fight-details__person-name"><a href="{RED_HREF}">Ian Machado Garry </a></h3>
  </div>
  <div class="b-fight-details__person">
    <i class="b-fight-details__person-status">L</i>
    <h3 class="b-fight-details__person-name"><a href="{BLUE_HREF}">Yaroslav Amosov </a></h3>
  </div>
</div>
<div class="b-fight-details__fight"><div class="b-fight-details__content">
  <p class="b-fight-details__text">
    <i class="b-fight-details__text-item_first">
      <i class="b-fight-details__label">Method:</i>
      <i style="font-style: normal"> Submission </i>
    </i>
    <i class="b-fight-details__text-item">
      <i class="b-fight-details__label">Round:</i>
      4
    </i>
    {time_item}
  </p>
</div></div>
</body></html>
"""


def _soup(html: str) -> BeautifulSoup:
    return BeautifulSoup(html, "lxml")


# ------------------------------------------------------- 1) ufcstats event page


def test_event_page_belt_icon_means_five_rounds():
    """The belt is an <img>; the cell text stays "Welterweight"."""
    (fight,) = parse_event_fights(_soup(_event_html(f'<img src="{BELT}"><p>Welterweight</p>')), SETTINGS)
    assert fight.is_title_fight is True
    assert fight.scheduled_rounds == 5


def test_event_page_plain_bout_still_guesses_three():
    (fight,) = parse_event_fights(_soup(_event_html("<p>Welterweight</p>")), SETTINGS)
    assert fight.is_title_fight is False
    assert fight.scheduled_rounds == 3


# -------------------------------------------------- 2) the fight's own detail page


def test_detail_time_format_beats_the_event_page_guess():
    assert scheduled_rounds_from_detail(_soup(_details_html("5 Rnd (5-5-5-5-5)")), 3) == 5
    assert scheduled_rounds_from_detail(_soup(_details_html("3 Rnd (5-5-5)")), 5) == 3


def test_detail_without_round_count_keeps_the_guess():
    assert scheduled_rounds_from_detail(_soup(_details_html(None)), 3) == 3
    assert scheduled_rounds_from_detail(_soup(_details_html("No Time Limit")), 3) == 3
    assert scheduled_rounds_from_detail(_soup(_details_html(None)), None) is None


# ------------------------------------------------------- 3) ESPN scoreboard parse


def _competitor(espn_id, name):
    return {"id": espn_id, "winner": False, "athlete": {"displayName": name}}


def _competition(comp_id, red, blue, periods, state="pre", completed=False):
    competition = {
        "id": comp_id,
        "competitors": [red, blue],
        "status": {"period": 0, "displayClock": "0:00", "type": {"state": state, "completed": completed}},
        "details": [],
    }
    if periods is not None:
        competition["format"] = {"regulation": {"periods": periods}}
    return competition


SCOREBOARD = {
    "events": [
        {
            "id": "600057000",
            "name": "UFC 335: Oliveira vs. Lopes",
            "date": "2026-12-13T03:00Z",
            "competitions": [
                _competition("1", _competitor("e1", "Charles Oliveira"), _competitor("e2", "Diego Lopes"), 5),
                _competition("2", _competitor("e3", "Sergei Pavlovich"), _competitor("e4", "Alex Pereira"), 5),
                _competition("3", _competitor("e5", "Brandon Moreno"), _competitor("e6", "Charles Johnson"), 3),
                # No format block at all: nothing to say, nothing written.
                _competition("4", _competitor("e7", "Kyler Phillips"), _competitor("e8", "Ethyn Ewing"), None),
                # Already fought: its rounds are ufcstats' business, not this pass's.
                _competition(
                    "5", _competitor("e9", "Chris Ewert"), _competitor("e10", "Damian Pinas"), 5,
                    state="post", completed=True,
                ),
            ],
        }
    ]
}


def test_scoreboard_parses_regulation_periods():
    (event,) = parse_scoreboard(SCOREBOARD)
    assert [f.scheduled_rounds for f in event.fights] == [5, 5, 3, None, 5]


def test_regulation_periods_only_accepts_a_plausible_int():
    assert regulation_periods({"format": {"regulation": {"periods": 5}}}) == 5
    assert regulation_periods({"format": {"regulation": {"periods": 3}}}) == 3
    # 4 is real ESPN noise: event 1091 (26-sep-2026) sent periods=4 for two
    # plain 3-round prelims (fights 16351, 16352).
    for junk in (0, -1, 1, 2, 4, 6, "5", None, 5.0, True):
        assert regulation_periods({"format": {"regulation": {"periods": junk}}}) is None
    assert regulation_periods({}) is None
    assert regulation_periods({"format": None}) is None


# ------------------------------------------------------- 4) the daily ESPN pass

ESPN_TO_DB = {f"e{i}": 100 + i for i in range(1, 11)}
FIGHT_BY_PAIR = {
    frozenset({101, 102}): 19243,
    frozenset({103, 104}): 19244,
    frozenset({105, 106}): 19574,
    frozenset({107, 108}): 21456,
    frozenset({109, 110}): 21458,
}


def _responder(sql, params=None):
    flat = " ".join(sql.split())
    if flat.startswith("SELECT id, name, nickname"):  # get_all_fighters
        return []
    if "FROM fighters WHERE (source" in flat:  # get_fighter_id_by_espn_id
        db_id = ESPN_TO_DB.get(params["espn_id"])
        return [(db_id,)] if db_id else []
    if flat.startswith("SELECT id FROM events"):
        return [(1097,)]
    if "FROM fights WHERE event_id" in flat:  # find_fight_id_by_fighters
        fight_id = FIGHT_BY_PAIR.get(frozenset({params[1], params[2]}))
        return [(fight_id,)] if fight_id else []
    if flat.startswith("UPDATE fights SET scheduled_rounds"):
        # Only Pereira-Pavlovich (19244) is stored wrong: the guard makes the
        # other two UPDATEs touch no row.
        return [(1,)] if params[1] == 19244 else []
    return []


def _updates(conn):
    return [
        params
        for cursor in conn.cursors
        for sql, params in cursor.executed
        if " ".join(sql.split()).startswith("UPDATE fights SET scheduled_rounds")
    ]


def test_sync_writes_espn_rounds_on_bouts_without_result(fakedb):
    conn = fakedb.Connection(_responder)
    counts = sync_scheduled_rounds(conn, parse_scoreboard(SCOREBOARD), promotion_id=1, dry_run=False)
    # One guarded UPDATE per bout with a format and no result yet; never the
    # bout without a format block, never the finished one.
    assert sorted(_updates(conn)) == sorted([(5, 19243, 5), (5, 19244, 5), (3, 19574, 3)])
    assert counts["scheduled_rounds_changed"] == 1
    assert counts["scheduled_rounds_no_format"] == 1
    assert counts["scheduled_rounds_skipped_finished"] == 1
    assert conn.commits == 1


def test_sync_update_is_guarded(fakedb):
    conn = fakedb.Connection(_responder)
    sync_scheduled_rounds(conn, parse_scoreboard(SCOREBOARD), promotion_id=1, dry_run=False)
    (sql,) = {
        " ".join(sql.split())
        for cursor in conn.cursors
        for sql, _ in cursor.executed
        if " ".join(sql.split()).startswith("UPDATE fights SET scheduled_rounds")
    }
    # Never over a result (ufcstats owns a fought bout), never on a cancelled
    # row, and a no-op when the value is already right.
    assert "winner_id IS NULL" in sql
    assert "method IS NULL" in sql
    assert "status IS DISTINCT FROM 'cancelled'" in sql
    assert "scheduled_rounds IS DISTINCT FROM" in sql


def test_sync_dry_run_writes_nothing(fakedb):
    conn = fakedb.Connection(_responder)
    counts = sync_scheduled_rounds(conn, parse_scoreboard(SCOREBOARD), promotion_id=1, dry_run=True)
    assert _updates(conn) == []
    assert conn.commits == 0
    assert counts["scheduled_rounds_would_check"] == 3


# ------------------------------------------- 5) ufc.com upsert keeps a better value


def _upcoming(**overrides) -> UpcomingFightRecord:
    data = dict(
        event_id=1097, fighter_red_id=103, fighter_blue_id=104,
        fighter_red_name="Alex Pereira", fighter_blue_name="Sergei Pavlovich",
        weight_class="Heavyweight", scheduled_rounds=3, bout_order=2,
        card_segment="main", source="ufc.com", source_id="13310", is_title_fight=False,
    )
    data.update(overrides)
    return UpcomingFightRecord(**data)


def _upsert_sql(fakedb) -> str:
    conn = fakedb.Connection(lambda sql, params=None: [(19244,)])
    upsert_upcoming_fight(conn, _upcoming())
    ((sql, _params),) = conn.cursors[0].executed
    return " ".join(sql.split())


def test_upcoming_upsert_no_longer_blindly_rewrites_scheduled_rounds(fakedb):
    """Until 6-dic the conflict branch wrote ``EXCLUDED.scheduled_rounds`` on every
    run, so ufc.com's 3-round guess re-stomped the 5 that ESPN (or a manual fix)
    had put there, every morning, and even on bouts already fought."""
    sql = _upsert_sql(fakedb)
    assert "scheduled_rounds = EXCLUDED.scheduled_rounds," not in sql
    clause = sql.split("scheduled_rounds = CASE", 1)[1].split("END", 1)[0]
    # A fought bout keeps what it has.
    assert "fights.winner_id IS NOT NULL OR fights.method IS NOT NULL" in clause
    # The guess only decides when the slot itself changed (or nothing is stored).
    assert "EXCLUDED.bout_order IS DISTINCT FROM fights.bout_order" in clause
    assert "fights.scheduled_rounds IS NULL" in clause


def test_upcoming_upsert_rounds_clause_adds_no_placeholder(fakedb):
    """The positional contract other suites rely on (13 params, title flag last)
    holds: the rounds CASE reads EXCLUDED/fights only, and a title only re-opens
    the guess when it is NEW (a NULL argument arrives as FALSE: never fakes it)."""
    conn = fakedb.Connection(lambda sql, params=None: [(19244,)])
    upsert_upcoming_fight(conn, _upcoming(is_title_fight=True))
    ((sql, params),) = conn.cursors[0].executed
    flat = " ".join(sql.split())
    clause = flat.split("scheduled_rounds = CASE", 1)[1].split("END", 1)[0]
    assert "%s" not in clause
    assert "(EXCLUDED.is_title_fight AND NOT fights.is_title_fight)" in clause
    assert flat.count("%s") == len(params) == 13


def _rounds_case(fakedb) -> str:
    """The real CASE expression, cut out of the SQL upsert_upcoming_fight sends."""
    return "CASE" + _upsert_sql(fakedb).split("scheduled_rounds = CASE", 1)[1].split("END", 1)[0] + "END"


def _eval_rounds_case(case_sql: str, stored: dict, excluded: dict):
    """Evaluate it with DATA: an in-memory SQLite stands in for Postgres (same
    CASE / IS DISTINCT FROM / boolean semantics for these columns). A typo or a
    wrong WHEN order would break every upcoming upsert (write_errors alarm),
    and matching SQL text alone cannot see that."""
    import sqlite3

    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE fights (winner_id, method, scheduled_rounds, bout_order, is_title_fight)")
    db.execute("CREATE TABLE excl (scheduled_rounds, bout_order, is_title_fight)")
    row = dict(winner_id=None, method=None, scheduled_rounds=3, bout_order=2, is_title_fight=False)
    row.update(stored)
    db.execute(
        "INSERT INTO fights VALUES (?, ?, ?, ?, ?)",
        (row["winner_id"], row["method"], row["scheduled_rounds"], row["bout_order"], row["is_title_fight"]),
    )
    new = dict(scheduled_rounds=3, bout_order=2, is_title_fight=False)
    new.update(excluded)
    db.execute("INSERT INTO excl VALUES (?, ?, ?)", (new["scheduled_rounds"], new["bout_order"], new["is_title_fight"]))
    ((value,),) = db.execute(f"SELECT {case_sql} FROM fights, excl AS EXCLUDED").fetchall()
    return value


def test_upcoming_upsert_rounds_case_keeps_the_better_value(fakedb):
    case_sql = _rounds_case(fakedb)
    # ESPN (or a hand fix) put 5; same slot, the morning guess says 3: keep 5.
    assert _eval_rounds_case(case_sql, {"scheduled_rounds": 5}, {"scheduled_rounds": 3}) == 5
    # Nothing stored yet: the guess is all there is.
    assert _eval_rounds_case(case_sql, {"scheduled_rounds": None}, {"scheduled_rounds": 3}) == 3
    # The bout moved slot (co-main became a prelim): the old value is stale.
    assert _eval_rounds_case(case_sql, {"scheduled_rounds": 5}, {"scheduled_rounds": 3, "bout_order": 5}) == 3
    # It just became a title bout: 5.
    assert _eval_rounds_case(case_sql, {}, {"scheduled_rounds": 5, "is_title_fight": True}) == 5
    # Already a title bout: the flag does NOT re-open the guess every morning.
    assert _eval_rounds_case(
        case_sql, {"scheduled_rounds": 3, "is_title_fight": True}, {"scheduled_rounds": 5, "is_title_fight": True}
    ) == 3


def test_upcoming_upsert_rounds_case_never_touches_a_fought_bout(fakedb):
    case_sql = _rounds_case(fakedb)
    # This WHEN must win over the slot/title ones: ufcstats owns a fought bout.
    assert _eval_rounds_case(
        case_sql, {"winner_id": 201, "scheduled_rounds": 3}, {"scheduled_rounds": 5, "bout_order": 1}
    ) == 3
    assert _eval_rounds_case(
        case_sql, {"method": "Decision", "scheduled_rounds": 5}, {"scheduled_rounds": 3, "is_title_fight": True}
    ) == 5
    # ... unless nothing was ever stored.
    assert _eval_rounds_case(case_sql, {"winner_id": 201, "scheduled_rounds": None}, {"scheduled_rounds": 3}) == 3


# ---------------------------------------------- 6) backfill_results corrects it


class _FakeClient:
    def __init__(self, pages):
        self.pages = pages
        self.fetched = []

    def fetch(self, url):
        self.fetched.append(url)
        from types import SimpleNamespace

        return SimpleNamespace(soup=_soup(self.pages[url]))


def _bout() -> _Bout:
    return _Bout(21246, 201, 202, "Ian Machado Garry", "Yaroslav Amosov", method="Submission")


def _rounds_updates(conn):
    return [
        params
        for cursor in conn.cursors
        for sql, params in cursor.executed
        if "SET scheduled_rounds" in sql
    ]


def test_fill_event_corrects_scheduled_rounds_from_time_format(fakedb):
    conn = fakedb.Connection(lambda sql, params=None: [(1,)])
    client = _FakeClient({
        EVENT_URL: _event_html("<p>Welterweight</p>"),
        FIGHT_URL: _details_html("5 Rnd (5-5-5-5-5)"),
    })
    counts: Counter = Counter()
    _fill_event(conn, client, SETTINGS, 1105, [_bout()], EVENT_URL, counts, False)
    assert _rounds_updates(conn) == [(5, 21246, 5)]
    assert counts["scheduled_rounds_fixed"] == 1


def test_fill_event_without_time_format_leaves_rounds_alone(fakedb):
    conn = fakedb.Connection(lambda sql, params=None: [(1,)])
    client = _FakeClient({
        EVENT_URL: _event_html("<p>Welterweight</p>"),
        FIGHT_URL: _details_html(None),
    })
    counts: Counter = Counter()
    _fill_event(conn, client, SETTINGS, 1105, [_bout()], EVENT_URL, counts, False)
    assert _rounds_updates(conn) == []
    assert counts["scheduled_rounds_fixed"] == 0


def test_fill_event_dry_run_does_not_write_rounds(fakedb):
    conn = fakedb.Connection(lambda sql, params=None: [(1,)])
    client = _FakeClient({
        EVENT_URL: _event_html("<p>Welterweight</p>"),
        FIGHT_URL: _details_html("5 Rnd (5-5-5-5-5)"),
    })
    counts: Counter = Counter()
    _fill_event(conn, client, SETTINGS, 1105, [_bout()], EVENT_URL, counts, True)
    assert _rounds_updates(conn) == []


# ------------------------------- 7) the two ufcstats importers use the detail page
# Both already fetch the fight-details page; until n-6 neither read its
# "Time format", so a non-title 5-round main event was stored at 3.


def _stub_importer(monkeypatch, module, stored: list):
    """Everything around the rounds logic, stubbed: one event, one bout."""
    from datetime import date
    from types import SimpleNamespace

    record = SimpleNamespace(
        event=SimpleNamespace(event_date=date(2026, 12, 5), name="UFC Fight Night"),
        detail_url=EVENT_URL,
    )
    def resolve(conn, cache, src, sid):
        # ufcstats source ids are URL paths ("/fighter-details/r1").
        return {"r1": 201, "b1": 202}.get((sid or "").rsplit("/", 1)[-1])

    def fake_upsert_fight(connection, fight):
        stored.append(fight)
        return 21246

    monkeypatch.setattr(module, "parse_events_index", lambda soup, settings: [record])
    monkeypatch.setattr(module, "find_existing_event_id", lambda connection, event: None)
    monkeypatch.setattr(module, "upsert_event", lambda connection, event: 1105)
    monkeypatch.setattr(module, "_ensure_fighter_present", lambda *a, **k: None)
    monkeypatch.setattr(module, "_resolve_fighter_id", resolve)
    monkeypatch.setattr(module, "upsert_fight", fake_upsert_fight)
    monkeypatch.setattr(module, "parse_fight_stats", lambda soup: [])


class _IndexClient(_FakeClient):
    def fetch(self, url):
        if "statistics/events/completed" in url:
            self.fetched.append(url)
            from types import SimpleNamespace

            return SimpleNamespace(soup=_soup("<html></html>"))
        return super().fetch(url)

    def fetch_all_pages(self, url):
        yield self.fetch(url)


def test_import_recent_events_stores_the_time_format_rounds(fakedb, monkeypatch):
    from src.scrapers import import_recent_events as module

    stored: list = []
    _stub_importer(monkeypatch, module, stored)
    client = _IndexClient({
        # No belt: the event page alone would guess 3.
        EVENT_URL: _event_html("<p>Welterweight</p>"),
        FIGHT_URL: _details_html("5 Rnd (5-5-5-5-5)"),
    })
    conn = fakedb.Connection(lambda sql, params=None: [])
    counts = module.import_recent_events(conn, client, SETTINGS, pages=1)
    assert counts["event_errors"] == 0
    (fight,) = stored
    assert fight.scheduled_rounds == 5


def test_scrape_events_corrects_rounds_from_the_time_format(fakedb, monkeypatch):
    from src.scrapers import main as module

    stored: list = []
    _stub_importer(monkeypatch, module, stored)
    client = _IndexClient({
        EVENT_URL: _event_html("<p>Welterweight</p>"),
        FIGHT_URL: _details_html("5 Rnd (5-5-5-5-5)"),
    })
    conn = fakedb.Connection(lambda sql, params=None: [(21246,)])
    counts = module.scrape_events(conn, client, SETTINGS, Counter())
    assert counts["event_errors"] == 0
    assert counts["fight_stats_errors"] == 0
    # Stored first with the event-page guess, then corrected by its own page.
    (fight,) = stored
    assert fight.scheduled_rounds == 3
    assert _rounds_updates(conn) == [(5, 21246, 5)]


def test_scrape_events_without_time_format_leaves_rounds_alone(fakedb, monkeypatch):
    from src.scrapers import main as module

    stored: list = []
    _stub_importer(monkeypatch, module, stored)
    client = _IndexClient({
        EVENT_URL: _event_html("<p>Welterweight</p>"),
        FIGHT_URL: _details_html(None),
    })
    conn = fakedb.Connection(lambda sql, params=None: [(21246,)])
    counts = module.scrape_events(conn, client, SETTINGS, Counter())
    assert counts["fight_stats_errors"] == 0
    assert _rounds_updates(conn) == []
