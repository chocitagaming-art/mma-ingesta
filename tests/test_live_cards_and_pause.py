"""[n-20] Judges' cards and the stopped bout, read from ESPN's scoreboard.

The boards are trimmed from the real capture of UFC 335 (12-dic-2026), named
by their UTC time: cards ESPN reorders two minutes later, and the two pauses of
Padilla-Hooper, which ended as a no contest. No network and no database here;
the SQL runs for real in test_live_cards_and_pause_pg.py.
"""

import copy
import json
import pathlib

import pytest

from src.scrapers import espn_live_results
from src.scrapers.espn_live_results import parse_scoreboard, process_events

BOARDS = json.loads(
    (
        pathlib.Path(__file__).parent / "fixtures" / "espn_scoreboard_ufc335_cards_and_pauses.json"
    ).read_text(encoding="utf-8")
)

# ESPN athlete id -> our fighters.id, and our fight per pair.
ESPN_TO_DB = {
    "5310567": 501, "5399264": 502,  # Conceição, Rojas
    "3163772": 601, "4354421": 602,  # Padilla, Hooper
}
FIGHT_BY_PAIR = {frozenset({501, 502}): 51, frozenset({601, 602}): 61}


def _competition(name, **status):
    competition = copy.deepcopy(BOARDS[name])
    competition["status"].update(status)
    return competition


def _events(competition):
    return parse_scoreboard(
        {
            "events": [
                {
                    "id": "600061401", "name": "UFC 335", "date": "2026-12-12T22:00Z",
                    "competitions": [competition],
                }
            ]
        }
    )


def _fight(competition):
    return _events(competition)[0].fights[0]


@pytest.fixture(autouse=True)
def _forget_pauses():
    espn_live_results.forget_pauses()
    yield
    espn_live_results.forget_pauses()


# ------------------------------------------------------------ parsing: cards


def test_cards_are_three_integers_per_fighter():
    fight = _fight(_competition("cards_22:36:13"))
    assert fight.judges == ((29, 29, 30), (27, 27, 27))
    assert all(type(card) is int for side in fight.judges for card in side)


def test_reordered_cards_keep_both_sides_of_the_same_reading():
    assert _fight(_competition("cards_22:38:15")).judges == ((30, 29, 29), (27, 27, 27))


def _cards(competition, side):
    return competition["competitors"][side]["linescores"][0]["linescores"]


def test_incomplete_or_odd_cards_are_no_cards():
    def board(change):
        competition = _competition("cards_22:36:13")
        change(competition)
        return _fight(competition).judges

    assert board(lambda c: _cards(c, 1).pop()) is None
    assert board(lambda c: _cards(c, 0).append({"value": 29.0})) is None
    assert board(lambda c: c["competitors"][1].pop("linescores")) is None
    assert board(lambda c: c["competitors"][1].update(linescores=[])) is None
    assert board(lambda c: c["competitors"][1].update(linescores=[None])) is None
    for value in (None, "29", 28.5, True, 0.0, float("nan")):
        assert board(lambda c: _cards(c, 0)[1].update(value=value)) is None, value


def test_cards_only_count_once_the_bout_is_completed():
    competition = _competition("cards_22:36:13")
    competition["status"]["type"].update(name="STATUS_IN_PROGRESS_2", state="in", completed=False)
    assert _fight(competition).judges is None


# ------------------------------------------------------------ parsing: pause


def test_pause_without_a_reason_yet():
    pause = _fight(_competition("pause_01:21:14")).pause
    assert (pause.detail_id, pause.reason) == ("27866", None)


def test_pause_wins_over_end_of_round():
    fight = _fight(_competition("pause_01:27:21"))
    assert fight.status_name == "STATUS_END_OF_ROUND"
    assert (fight.pause.detail_id, fight.pause.reason) == ("27869", "low_blow")


def test_pause_with_an_eye_poke():
    assert _fight(_competition("pause_02:55:47")).pause.reason == "eye_poke"


def test_the_reason_of_an_older_pause_is_not_borrowed():
    competition = _competition("pause_01:27:21")
    competition["details"].pop(0)  # the second pause, before its own reason
    pause = _fight(competition).pause
    assert (pause.detail_id, pause.reason) == ("27869", None)


def test_any_other_reason_keeps_its_slug():
    competition = _competition("pause_02:55:47")
    competition["details"][0]["type"] = {"id": "9", "text": "Pause Reason Generic"}
    assert _fight(competition).pause.reason == "generic"


def test_unpaused_is_not_paused():
    assert _fight(_competition("pause_01:23:16")).pause is None


def test_a_finished_bout_is_never_paused():
    assert _fight(_competition("pause_01:29:23")).pause is None
    # Same, with the pause still on top of the list.
    for status_type in (
        {"name": "STATUS_FINAL", "state": "post", "completed": True},
        {"name": "STATUS_END_OF_FIGHT", "state": "in", "completed": False},
    ):
        assert _fight(_competition("pause_01:27:21", type=status_type)).pause is None


@pytest.mark.parametrize(
    "text", ["Round Start", "Round End", "Fight Over", "Results", "Unofficial Winner Kotko"]
)
def test_whatever_closes_or_restarts_the_round_ends_the_pause(text):
    competition = _competition("pause_01:21:14")
    competition["details"].insert(0, {"id": "1", "type": {"id": "0", "text": text}})
    assert _fight(competition).pause is None


# ------------------------------------------------------------ what is written


def _responder(sealed=()):
    def responder(sql, params=None):
        flat = " ".join(sql.split())
        if "FROM fighters WHERE (source = 'espn'" in flat:
            db_id = ESPN_TO_DB.get(params["espn_id"])
            return [(db_id,)] if db_id else []
        if flat.startswith("SELECT id FROM events"):
            return [(5,)]
        if "FROM fights WHERE event_id" in flat:
            fight_id = FIGHT_BY_PAIR.get(frozenset({params[1], params[2]}))
            return [(fight_id,)] if fight_id else []
        if "FROM live_fight_stats" in flat:
            return [(fight_id,) for fight_id in sealed]
        if flat.startswith(("UPDATE", "INSERT")):
            return [(1,)]
        return []

    return responder


class _Session:
    """Answers every figures GET with `figures` (None = the GET fails)."""

    def __init__(self, figures=None):
        self.figures = figures
        self.requested = []

    def get(self, url, timeout=None, params=None):
        self.requested.append(url)
        session = self

        class Response:
            ok = session.figures is not None

            @staticmethod
            def json():
                stats = [{"name": k, "value": v} for k, v in session.figures.items()]
                return {"splits": {"categories": [{"stats": stats}]}}

        return Response()


def _pass(fakedb, competition, *, session=None, dry_run=False, **responder):
    conn = fakedb.Connection(_responder(**responder))
    session = session or _Session({"sigStrikesLanded": 9})
    counts = process_events(
        conn, _events(competition), promotion_id=1, dry_run=dry_run, stats_session=session
    )
    assert counts["event_errors"] == 0
    return conn, counts, session


def _live_row(conn):
    """The JSON the live row got in this pass."""
    (params,) = [
        params for cur in conn.cursors for sql, params in cur.executed
        if "INSERT INTO live_fight_stats " in " ".join(sql.split())
    ]
    return json.loads(params[6])


def _written_judges(conn):
    return [
        (params[1], json.loads(params[0])) for cur in conn.cursors
        for sql, params in cur.executed
        if "UPDATE live_fight_stats" in sql
    ]


def test_cards_are_keyed_by_our_fighter_ids_whatever_the_corner(fakedb):
    conn, counts, _ = _pass(fakedb, _competition("cards_22:36:13"))
    expected = {"501": [29, 29, 30], "502": [27, 27, 27]}
    assert _written_judges(conn) == [(51, expected)]
    assert counts["live_judges_written"] == 1

    swapped = _competition("cards_22:36:13")
    swapped["competitors"].reverse()
    conn, _, _ = _pass(fakedb, swapped)
    assert _written_judges(conn) == [(51, expected)]


def test_cards_reach_a_sealed_row_without_asking_espn_for_anything(fakedb):
    conn, counts, session = _pass(fakedb, _competition("cards_22:38:15"), sealed=(51,))
    assert counts["live_stats_skipped_final"] == 1 and counts["live_stats_written"] == 0
    assert _written_judges(conn) == [(51, {"501": [30, 29, 29], "502": [27, 27, 27]})]
    assert session.requested == []


def test_no_cards_no_write(fakedb):
    conn, counts, _ = _pass(fakedb, _competition("pause_01:29:23"))
    assert _written_judges(conn) == []
    assert counts["live_judges_written"] == 0


def test_dry_run_writes_no_cards(fakedb):
    for sealed in ((), (51,)):
        conn, _, _ = _pass(fakedb, _competition("cards_22:36:13"), dry_run=True, sealed=sealed)
        assert _written_judges(conn) == []


def _watching(fakedb, name="pause_01:21:14"):
    """The loop already saw the bout, running, before the pause."""
    running = _competition(name, displayClock="4:41")
    running["details"] = []
    _pass(fakedb, running)


def test_pause_travels_with_the_live_row(fakedb):
    _watching(fakedb)
    conn, _, _ = _pass(fakedb, _competition("pause_01:21:14"))
    row = _live_row(conn)
    assert row["pause"] == {"reason": None, "round": 2, "clock": "4:15"}
    assert row["601"] == row["602"] == {"ssl": 9}


def test_pause_is_written_even_if_the_figures_fail(fakedb):
    _watching(fakedb)
    conn, _, _ = _pass(fakedb, _competition("pause_01:27:21"), session=_Session(None))
    assert _live_row(conn) == {"pause": {"reason": "low_blow", "round": 2, "clock": "3:31"}}


def test_the_whole_night_of_the_no_contest(fakedb):
    _watching(fakedb)
    written = []
    for name in ("pause_01:21:14", "pause_01:23:16", "pause_01:27:21", "pause_01:29:23"):
        conn, _, _ = _pass(fakedb, _competition(name), session=_Session(None))
        written.append(_live_row(conn))
    assert written == [
        {"pause": {"reason": None, "round": 2, "clock": "4:15"}},
        {"pause": None},  # resumed: written, to erase the previous one
        {"pause": {"reason": "low_blow", "round": 2, "clock": "3:31"}},
        {"pause": None},  # final, no winner
    ]


def _follow(fakedb, passes, name="pause_01:21:14"):
    out = []
    for status in passes:
        conn, _, _ = _pass(fakedb, _competition(name, **status))
        out.append(_live_row(conn).get("pause", "keep"))
    return out


def _pauses(fakedb, passes, name="pause_01:21:14"):
    _watching(fakedb)
    return _follow(fakedb, passes, name)


def test_a_scoreboard_clock_that_arrives_late_is_not_a_restart(fakedb):
    # Real: at 01:21:14 the scoreboard had the pause with 4:15 while the core
    # API already said 3:31, which is where the clock stood until the restart.
    pauses = _pauses(fakedb, [{"displayClock": c} for c in ("4:15", "3:31", "3:31", "3:31")])
    assert [p and p["clock"] for p in pauses] == ["4:15", "3:31", "3:31", "3:31"]


def test_the_late_clock_may_still_be_in_the_round_before(fakedb):
    late = {"displayClock": "0:05", "period": 1}
    pauses = _pauses(fakedb, [late, {"displayClock": "4:40"}, {"displayClock": "4:40"}])
    assert [p and (p["round"], p["clock"]) for p in pauses] == [(1, "0:05"), (2, "4:40"), (2, "4:40")]


def test_a_forgotten_unpause_stays_forgotten(fakedb):
    # The clock runs with the pause still on top: ESPN never sent the unpause.
    # Once it has run more than any delay, not even a clock that steps back to
    # 3:16 brings that pause back.
    pauses = _pauses(
        fakedb, [{"displayClock": c} for c in ("4:15", "3:50", "3:50", "3:12", "3:16", "0:20")]
    )
    assert [bool(p) for p in pauses] == [True, True, True, False, False, False]


def test_a_clock_that_drops_twice_is_running(fakedb):
    # Codex, 13-dic: within the 60 s of delay the notice stayed while the fight went on.
    pauses = _pauses(
        fakedb, [{"displayClock": c} for c in ("4:15", "3:31", "3:30", "3:29", "3:29")]
    )
    assert [bool(p) for p in pauses] == [True, True, False, False, False]


def test_a_new_pause_after_a_forgotten_unpause_counts(fakedb):
    forgotten = _pauses(fakedb, [{"displayClock": "4:40"}, {"displayClock": "3:35"}])
    assert forgotten[1] is None
    (pause,) = _follow(fakedb, [{}], "pause_01:27:21")
    assert pause == {"reason": "low_blow", "round": 2, "clock": "3:31"}


def test_the_next_round_ends_a_forgotten_pause(fakedb):
    pauses = _pauses(
        fakedb, [{"displayClock": "4:15"}, {"displayClock": "5:00", "period": 3}]
    )
    assert pauses[1] is None


def test_espn_settling_its_frozen_clock_is_not_a_restart(fakedb):
    pauses = _pauses(fakedb, [{"displayClock": c} for c in ("4:17", "4:15", "4:16", "4:15")])
    assert [p["clock"] for p in pauses] == ["4:17", "4:15", "4:16", "4:15"]


def test_the_cron_never_judges_a_pause(fakedb):
    """Each run is a new process: neither with the mark nor without it."""
    for name in ("pause_01:21:14", "pause_01:23:16", "pause_01:27:21"):
        espn_live_results.forget_pauses()
        assert _follow(fakedb, [{}], name) == ["keep"], name
    # Over is over, whoever reads it.
    espn_live_results.forget_pauses()
    assert _follow(fakedb, [{}], "pause_01:29:23") == [None]


def test_the_relief_of_the_loop_shows_a_pause_that_stands_still(fakedb):
    still = _follow(fakedb, [{"displayClock": c} for c in ("3:31", "3:31", "3:31")])
    assert [p and (p if p == "keep" else p["clock"]) for p in still] == ["keep", "3:31", "3:31"]
    espn_live_results.forget_pauses()
    running = _follow(fakedb, [{"displayClock": c} for c in ("3:31", "3:12", "3:12")])
    assert running == ["keep", None, None]


def test_a_pause_without_a_usable_clock_or_round_is_not_written(fakedb):
    for status in ({"displayClock": "-"}, {"displayClock": None}, {"period": 0}, {"period": None}):
        assert _pauses(fakedb, [status]) == [None], status

