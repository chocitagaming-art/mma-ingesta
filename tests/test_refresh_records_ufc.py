"""ufc.com as second source of the record refresh, and discrepancies in red.

THE BUG THIS FIXES (15-dic-2026). refresh_fighter_records only trusted ESPN. When
ESPN's overall had FEWER bouts than the stored record (or the same total with a
different split), it logged "skip (not greater)" at INFO and moved on. Nobody
reads INFO lines: Farman Hasanov (stored 6-0-0, ESPN 5-1-0, ufc.com 6-1-0) and
Andre Petroski (stored 13-7-0, ESPN 14-6-0, ufc.com 14-7-0) stayed wrong for over
a month, and Daniel Santos (espn_id of another person, ESPN 0-1-0) for weeks.

WHAT IS PROTECTED HERE:
- On that skip, ufc.com/athlete/<slug> (the source that rules) is read. If its
  page is this fighter's (hero name matches) and its record is a small,
  per-component non-decreasing bump over the stored one, it is written.
- ufc.com never lowers a record: its header can lag (Alex Pereira 13-4-0 with
  14-4-0 real).
- When neither source resolves it, the fighter is a DISCREPANCY: the rest of the
  run is applied and the process exits 1, so notify-on-failure opens an Issue.
- Known discrepancies (DISCREPANCIAS_CONOCIDAS, with their reason) do not open
  an Issue every night, but only while stored AND ESPN are exactly the anchored
  values.

No socket, no network: SQL goes to the fakedb recorder, ESPN and ufc.com are
injected functions.
"""

import re
import sys
from datetime import date

import pytest

from src.scrapers import refresh_fighter_records as rfr
from src.scrapers.enrich_photos_ufc import AthleteData, UfcUnavailable, resolve_athlete
from src.scrapers.record_correcciones import (
    DISCREPANCIAS_CONOCIDAS,
    DiscrepanciaConocida,
)

HASANOV = (101, "Farman Hasanov", "5101", 6, 0, 0)
PETROSKI = (102, "Andre Petroski", "5102", 13, 7, 0)
PEREIRA = (103, "Alex Pereira", "5103", 14, 4, 0)
SANTOS = (104, "Daniel Santos", "5104", 14, 3, 0)
STALE = (105, "Stale Fighter", "5105", 5, 2, 0)

ESPN = {
    "5101": (5, 1, 0),
    "5102": (14, 6, 0),
    "5103": (14, 4, 0),
    "5104": (0, 1, 0),   # the espn_id of another person
    "5105": (5, 3, 0),
}


# First completed bout of each target in our `fights`, and the ufc.com "Octagon
# Debut" that proves a page is his (review 15-dic: the hero name alone does not
# tell two namesakes apart). Real values, read on 15-dic-2026.
FIRST_FIGHT = {
    101: date(2026, 6, 27),   # Farman Hasanov
    102: date(2021, 8, 28),   # Andre Petroski
    103: date(2021, 11, 6),   # Alex Pereira
    104: date(2022, 4, 9),    # Daniel Santos
    105: date(2020, 1, 11),   # Stale Fighter
    9143: date(2026, 10, 3),  # Anthony Romero
}
DEBUT = {
    "Farman Hasanov": FIRST_FIGHT[101],
    "Andre Petroski": FIRST_FIGHT[102],
    "Alex Pereira": FIRST_FIGHT[103],
    "Daniel Santos": FIRST_FIGHT[104],
    "Stale Fighter": FIRST_FIGHT[105],
}
_HIS = object()


def _page(
    name: str, record: tuple[int, int, int] | None, debut=_HIS
) -> AthleteData:
    debut = DEBUT.get(name) if debut is _HIS else debut
    if record is None:
        return AthleteData(page_name=name, octagon_debut=debut)
    w, l, d = record
    return AthleteData(wins=w, losses=l, draws=d, page_name=name, octagon_debut=debut)


UFC = {
    "Farman Hasanov": _page("Farman Hasanov", (6, 1, 0)),
    "Andre Petroski": _page("Andre Petroski", (14, 7, 0)),
    "Alex Pereira": _page("Alex Pereira", (13, 4, 0)),   # header lags one fight
    "Daniel Santos": None,                               # ufc.com not available
    "Stale Fighter": _page("Stale Fighter", (5, 3, 0)),
}


def _responder(targets):
    def responder(sql, params=None):
        flat = " ".join(sql.split())
        if flat.startswith("SELECT") and "FROM fighters" in flat:
            return list(targets)
        if flat.startswith("SELECT") and "MIN(e.event_date)" in flat:
            return [(fid, FIRST_FIGHT[fid]) for fid in params[0] if fid in FIRST_FIGHT]
        if "UPDATE fighters" in flat:
            return [(1,)]
        return []

    return responder


def _updates(conn):
    return [
        params
        for cur in conn.cursors
        for sql, params in cur.executed
        if "UPDATE fighters" in sql
    ]


def _run(fakedb, targets, *, ufc=None, conocidas=(), dry_run=False, calls=None):
    ufc = UFC if ufc is None else ufc

    def fetch_ufc(name):
        if calls is not None:
            calls.append(name)
        return ufc.get(name)

    conn = fakedb.Connection(_responder(targets))
    counts = rfr.refresh_records(
        connection=conn,
        fetch_record=lambda espn_id: ESPN.get(espn_id),
        fetch_ufc=fetch_ufc,
        discrepancias_conocidas=list(conocidas),
        days=14, delay=0, dry_run=dry_run,
    )
    return conn, counts


# ------------------------------------------------- ufc.com resolves the skip


def test_hasanov_takes_the_ufc_record_when_espn_lost_a_win(fakedb):
    """ESPN 5-1-0, stored 6-0-0, ufc.com 6-1-0 -> writes 6-1-0."""
    conn, counts = _run(fakedb, [HASANOV])
    assert _updates(conn) == [(6, 1, 0, 101, 6, 1, 0, 6, 1, 0)]
    assert counts["updated"] == 1
    assert counts["ufc_written"] == 1
    assert counts["discrepancias"] == 0


def test_petroski_takes_the_ufc_record_when_espn_split_differs(fakedb):
    """ESPN 14-6-0, stored 13-7-0, ufc.com 14-7-0 -> writes 14-7-0."""
    conn, counts = _run(fakedb, [PETROSKI])
    assert _updates(conn) == [(14, 7, 0, 102, 14, 7, 0, 14, 7, 0)]
    assert counts["ufc_written"] == 1
    assert counts["discrepancias"] == 0


def test_the_next_night_ufc_confirms_the_stored_record_and_stays_quiet(fakedb):
    """After the write, ESPN still says 5-1-0 but ufc.com == stored: no Issue."""
    conn, counts = _run(fakedb, [(101, "Farman Hasanov", "5101", 6, 1, 0)])
    assert _updates(conn) == []
    assert counts["ufc_confirmed"] == 1
    assert counts["discrepancias"] == 0


# ------------------------------------------------------- never lower a record


def test_pereira_is_left_alone_and_ufc_com_is_not_even_asked(fakedb):
    """ufc.com 13-4-0 (lagging header), stored 14-4-0, ESPN 14-4-0 -> nothing."""
    calls: list[str] = []
    conn, counts = _run(fakedb, [PEREIRA], calls=calls)
    assert _updates(conn) == []
    assert counts["unchanged"] == 1
    assert counts["discrepancias"] == 0
    assert calls == []


def test_a_lagging_ufc_header_never_lowers_the_stored_record(fakedb):
    """ESPN and ufc.com both 13-4-0, stored 14-4-0 (e.g. an overturn, or both
    lagging): never written, and a person looks."""
    conn = fakedb.Connection(_responder([(103, "Alex Pereira", "5199", 14, 4, 0)]))
    counts = rfr.refresh_records(
        connection=conn,
        fetch_record=lambda espn_id: (13, 4, 0),
        fetch_ufc=lambda name: _page("Alex Pereira", (13, 4, 0)),
        discrepancias_conocidas=[],
        days=14, delay=0,
    )
    assert _updates(conn) == []
    assert counts["discrepancias"] == 1


@pytest.mark.parametrize(
    "page",
    [
        _page("Anthony Romero", (1, 0, 0)),     # homonym: unrelated shape
        _page("Farman Hasanov", (12, 1, 0)),    # jump too big (+7)
        _page("Somebody Else", (6, 1, 0)),      # the page is not his
        AthleteData(wins=6, losses=1, draws=0),  # no hero name: unproven page
        _page("Farman Hasanov", None),          # page without a record
    ],
)
def test_an_untrusted_ufc_page_is_never_written(fakedb, page):
    conn, counts = _run(fakedb, [HASANOV], ufc={"Farman Hasanov": page})
    assert _updates(conn) == []
    assert counts["ufc_written"] == 0
    assert counts["discrepancias"] == 1


def test_a_ufc_fetch_error_is_a_discrepancy_not_a_crash(fakedb):
    def boom(name):
        raise RuntimeError("ufc.com down")

    conn = fakedb.Connection(_responder([HASANOV, STALE]))
    counts = rfr.refresh_records(
        connection=conn,
        fetch_record=lambda espn_id: ESPN.get(espn_id),
        fetch_ufc=boom,
        discrepancias_conocidas=[],
        days=14, delay=0,
    )
    assert counts["discrepancias"] == 1
    assert _updates(conn) == [(5, 3, 0, 105, 5, 3, 0, 5, 3, 0)]


# ---------------------------------------------- discrepancies go red, at the end


def test_espn_id_of_another_person_is_a_discrepancy_after_applying_the_rest(fakedb):
    """ESPN 0-1-0, stored 14-3-0, ufc.com not available -> discrepancy; the stale
    fighter of the same run is still written."""
    conn, counts = _run(fakedb, [SANTOS, STALE])
    assert counts["discrepancias"] == 1
    assert counts["not_greater_skipped"] == 1
    assert _updates(conn) == [(5, 3, 0, 105, 5, 3, 0, 5, 3, 0)]
    assert conn.commits == 1


def test_dry_run_still_reports_the_discrepancy_and_writes_nothing(fakedb):
    conn, counts = _run(fakedb, [SANTOS, HASANOV], dry_run=True)
    assert counts["discrepancias"] == 1
    assert counts["ufc_written"] == 1
    assert fakedb.mutating_statements(conn) == []


def test_the_new_counters_are_always_in_the_summary(fakedb):
    conn, counts = _run(fakedb, [])
    for key in ("ufc_written", "ufc_confirmed", "discrepancias", "discrepancias_conocidas"):
        assert counts[key] == 0


# ---------------------------------------------------- known discrepancies


def _known(**overrides) -> DiscrepanciaConocida:
    base = dict(
        fighter_id=104,
        guardado=(14, 3, 0),
        espn=(0, 1, 0),
        motivo="test",
        fuente="https://example.test/athlete",
        desde=date(2026, 12, 15),
    )
    base.update(overrides)
    return DiscrepanciaConocida(**base)


def test_a_known_discrepancy_does_not_go_red(fakedb):
    conn, counts = _run(fakedb, [SANTOS], conocidas=[_known()])
    assert counts["discrepancias"] == 0
    assert counts["discrepancias_conocidas"] == 1
    assert _updates(conn) == []


@pytest.mark.parametrize(
    "known",
    [
        _known(guardado=(13, 3, 0)),   # the stored record moved
        _known(espn=(0, 2, 0)),        # ESPN moved
        _known(fighter_id=999),        # another fighter
    ],
)
def test_a_known_discrepancy_only_hides_its_exact_anchor(fakedb, known):
    conn, counts = _run(fakedb, [SANTOS], conocidas=[known])
    assert counts["discrepancias"] == 1
    assert counts["discrepancias_conocidas"] == 0


def test_a_known_discrepancy_still_lets_ufc_com_fix_it(fakedb):
    """The list only silences the alarm; if ufc.com resolves it, it is written."""
    known = _known(fighter_id=101, guardado=(6, 0, 0), espn=(5, 1, 0))
    conn, counts = _run(fakedb, [HASANOV], conocidas=[known])
    assert _updates(conn) == [(6, 1, 0, 101, 6, 1, 0, 6, 1, 0)]
    assert counts["discrepancias_conocidas"] == 0


def test_the_repo_known_discrepancies_are_well_formed():
    seen: set[int] = set()
    for k in DISCREPANCIAS_CONOCIDAS:
        assert k.motivo.strip(), f"{k.fighter_id}: every entry explains why"
        assert k.fuente.startswith("http"), f"{k.fighter_id}: needs a citable source"
        for rec in (k.guardado, k.espn):
            assert len(rec) == 3 and all(isinstance(n, int) and n >= 0 for n in rec)
        assert k.guardado != k.espn, f"{k.fighter_id}: not a discrepancy"
        assert k.desde <= date.today()
        assert k.fighter_id not in seen, f"{k.fighter_id}: duplicated"
        seen.add(k.fighter_id)


def test_anthony_romero_homonym_on_ufc_com_is_a_known_discrepancy(fakedb):
    """ufc.com/athlete/anthony-romero is a namesake (1-0-0); ours is 7-3-0 and
    ESPN 7-2-0. Measured on 15-dic-2026; it must not open an Issue every night."""
    romero = (9143, "Anthony Romero", "5143", 7, 3, 0)
    conn = fakedb.Connection(_responder([romero]))
    counts = rfr.refresh_records(
        connection=conn,
        fetch_record=lambda espn_id: (7, 2, 0),
        fetch_ufc=lambda name: _page("Anthony Romero", (1, 0, 0)),
        days=14, delay=0,   # no `discrepancias_conocidas`: the repo list
    )
    assert _updates(conn) == []
    assert counts["discrepancias"] == 0
    assert counts["discrepancias_conocidas"] == 1


# ------------------------------------------------------------------- exit code


def _main_with(monkeypatch, counts):
    monkeypatch.setattr(rfr, "refresh_records", lambda **kwargs: dict(counts))
    monkeypatch.setattr(sys, "argv", ["refresh_fighter_records", "--days", "14"])
    rfr.main()


def test_main_fails_red_on_a_discrepancy(monkeypatch, capsys):
    with pytest.raises(SystemExit) as exc:
        _main_with(monkeypatch, {"updated": 3, "discrepancias": 1})
    assert exc.value.code == 1
    assert '"discrepancias": 1' in capsys.readouterr().out


def test_main_stays_green_with_only_known_discrepancies(monkeypatch):
    _main_with(monkeypatch, {"updated": 3, "discrepancias": 0, "discrepancias_conocidas": 2})


def test_the_cron_job_really_fails_and_is_watched():
    """The red has to reach notify-on-failure: the cron step must not swallow
    the exit code, and the workflow name must be in the watched list."""
    from pathlib import Path

    import yaml

    root = Path(__file__).resolve().parent.parent / ".github" / "workflows"
    wf = yaml.safe_load((root / "refresh-records.yml").read_text(encoding="utf-8"))
    steps = wf["jobs"]["refresh"]["steps"]
    (step,) = [s for s in steps if "refresh_fighter_records" in str(s.get("run", ""))]
    assert not step.get("continue-on-error")
    assert not wf["jobs"]["refresh"].get("continue-on-error")
    # No pipe and no `|| true` in the shell (a `| tee` returns the last command's
    # code); the `||` inside the ${{ }} expression is GitHub's, not the shell's.
    shell = re.sub(r"\$\{\{.*?\}\}", "", step["run"])
    assert "|" not in shell
    notify = yaml.safe_load((root / "notify-on-failure.yml").read_text(encoding="utf-8"))
    on = notify.get("on") or notify.get(True)
    assert wf["name"] in on["workflow_run"]["workflows"]


# ------------------------------- review 15-dic: a bad espn_id must keep shouting


def test_ufc_confirming_the_record_does_not_hide_an_espn_id_of_another_person(fakedb):
    """Santos already at 15-3-0 (ufc.com wrote it, or C1 ran without the espn_id),
    ESPN by id still 0-1-0: 17 bouts behind cannot be ESPN lagging, it is the
    espn_id of another person. ufc.com confirming the record must not silence it."""
    conn, counts = _run(
        fakedb,
        [(104, "Daniel Santos", "5104", 15, 3, 0)],
        ufc={"Daniel Santos": _page("Daniel Santos", (15, 3, 0))},
    )
    assert _updates(conn) == []
    assert counts["ufc_confirmed"] == 0
    assert counts["discrepancias"] == 1


def test_a_known_espn_id_problem_can_still_be_silenced_by_its_anchor(fakedb):
    conn, counts = _run(
        fakedb,
        [(104, "Daniel Santos", "5104", 15, 3, 0)],
        ufc={"Daniel Santos": _page("Daniel Santos", (15, 3, 0))},
        conocidas=[_known(guardado=(15, 3, 0))],
    )
    assert counts["discrepancias"] == 0
    assert counts["discrepancias_conocidas"] == 1


# ------------------------- review 15-dic: a ufc.com outage is not a discrepancy


HASANOV_FIXED = (101, "Farman Hasanov", "5101", 6, 1, 0)   # ESPN still 5-1-0


def _run_flaky(fakedb, targets, answers):
    """fetch_ufc answers in order: an exception instance is raised, else returned."""
    calls: list[str] = []
    queue = list(answers)

    def fetch_ufc(name):
        calls.append(name)
        answer = queue.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    conn = fakedb.Connection(_responder(targets))
    counts = rfr.refresh_records(
        connection=conn,
        fetch_record=lambda espn_id: ESPN.get(espn_id),
        fetch_ufc=fetch_ufc,
        discrepancias_conocidas=[],
        days=14, delay=0,
    )
    return conn, counts, calls


def test_a_ufc_outage_is_retried_once_and_the_retry_settles_it(fakedb):
    conn, counts, calls = _run_flaky(
        fakedb, [HASANOV],
        [UfcUnavailable("timeout"), _page("Farman Hasanov", (6, 1, 0))],
    )
    assert calls == ["Farman Hasanov", "Farman Hasanov"]
    assert _updates(conn) == [(6, 1, 0, 101, 6, 1, 0, 6, 1, 0)]
    assert counts["discrepancias"] == 0
    assert counts["ufc_unavailable"] == 0


def test_a_persistent_ufc_outage_is_a_warning_not_a_discrepancy(fakedb, caplog):
    """Hasanov already fixed, ESPN still behind: ufc.com must confirm him every
    night. If it cannot be reached (timeout, 429, 5xx) twice, that night says
    nothing about the record: a WARNING and a counter, no Issue."""
    with caplog.at_level("WARNING"):
        conn, counts, calls = _run_flaky(
            fakedb, [HASANOV_FIXED, STALE],
            [UfcUnavailable("HTTP 503"), UfcUnavailable("HTTP 503")],
        )
    assert len(calls) == 2
    assert counts["discrepancias"] == 0
    assert counts["ufc_unavailable"] == 1
    assert _updates(conn) == [(5, 3, 0, 105, 5, 3, 0, 5, 3, 0)]
    assert "ufc.com unreachable" in caplog.text


def test_a_missing_ufc_page_is_still_a_discrepancy_and_not_retried(fakedb):
    """None = ufc.com answered and has no page for him (404 or /search): that is
    a real answer, so it stays red and is asked only once."""
    conn, counts, calls = _run_flaky(fakedb, [HASANOV_FIXED], [None])
    assert len(calls) == 1
    assert counts["discrepancias"] == 1
    assert counts["ufc_unavailable"] == 0


def test_the_production_wiring_tells_an_outage_from_a_missing_page(fakedb, monkeypatch):
    """refresh_records without injected fetchers reads ufc.com through
    resolve_athlete(strict=True), so a transport failure arrives as
    UfcUnavailable and not as a silent None."""
    seen: list[dict] = []

    def fake_resolve(session, name, slug=None, *, strict=False):
        seen.append({"name": name, "strict": strict})
        if strict:
            raise UfcUnavailable("HTTP 429")
        return None

    monkeypatch.setattr(rfr, "get_settings", lambda: None)
    monkeypatch.setattr(rfr, "_build_session", lambda settings: object())
    monkeypatch.setattr(rfr, "_fetch_espn_record", lambda session, espn_id: ESPN.get(espn_id))
    monkeypatch.setattr(rfr, "resolve_athlete", fake_resolve)
    conn = fakedb.Connection(_responder([HASANOV_FIXED]))
    counts = rfr.refresh_records(
        connection=conn, discrepancias_conocidas=[], days=14, delay=0,
    )
    assert seen and all(call["strict"] for call in seen)
    assert counts["ufc_unavailable"] == 1
    assert counts["discrepancias"] == 0


class _Resp:
    def __init__(self, status, url="https://www.ufc.com/athlete/farman-hasanov", text=""):
        self.status_code = status
        self.ok = 200 <= status < 300
        self.url = url
        self.text = text
        self.headers = {}


class _Sess:
    def __init__(self, answer):
        self.answer = answer

    def get(self, url, headers=None, timeout=None):
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer


@pytest.mark.parametrize(
    "answer",
    [ConnectionError("reset"), TimeoutError("timed out"), _Resp(429), _Resp(503), _Resp(403)],
)
def test_resolve_athlete_strict_raises_on_a_transport_failure(answer):
    with pytest.raises(UfcUnavailable):
        resolve_athlete(_Sess(answer), "Farman Hasanov", strict=True)
    # Default behaviour, used by the photo/bio enrichers, is unchanged.
    assert resolve_athlete(_Sess(answer), "Farman Hasanov") is None


@pytest.mark.parametrize(
    "answer",
    [_Resp(404), _Resp(200, url="https://www.ufc.com/search?query=farman")],
)
def test_resolve_athlete_strict_keeps_a_missing_page_as_none(answer):
    assert resolve_athlete(_Sess(answer), "Farman Hasanov", strict=True) is None


# ---------------- review Codex 15-dic (1): a namesake with a compatible record


ROMERO = (9143, "Anthony Romero", "5143", 7, 3, 0)


def _run_romero(fakedb, page):
    conn = fakedb.Connection(_responder([ROMERO]))
    counts = rfr.refresh_records(
        connection=conn,
        fetch_record=lambda espn_id: (7, 2, 0),
        fetch_ufc=lambda name: page,
        discrepancias_conocidas=[],
        days=14, delay=0,
    )
    return conn, counts


def test_a_namesake_page_with_a_compatible_record_is_never_written(fakedb):
    """Stored 7-3-0, ESPN 7-2-0, and ufc.com/athlete/anthony-romero is ANOTHER
    Anthony Romero whose record happens to be 8-3-0: same hero name, a +1
    non-decreasing bump. The hero name cannot tell them apart; his Octagon Debut
    (not our first bout, 3-oct-2026) does."""
    page = _page("Anthony Romero", (8, 3, 0), debut=date(2019, 3, 2))
    conn, counts = _run_romero(fakedb, page)
    assert _updates(conn) == []
    assert counts["ufc_written"] == 0
    assert counts["discrepancias"] == 1


def test_a_page_without_octagon_debut_proves_nothing(fakedb):
    """The real namesake page of 15-dic-2026 shows no debut: no proof, no write."""
    page = _page("Anthony Romero", (8, 3, 0), debut=None)
    conn, counts = _run_romero(fakedb, page)
    assert _updates(conn) == []
    assert counts["discrepancias"] == 1


def test_a_fighter_without_completed_bouts_cannot_be_proven(fakedb):
    """No first bout in `fights` to compare against: nothing written."""
    stranger = (777, "Farman Hasanov", "5101", 6, 0, 0)   # not in FIRST_FIGHT
    conn, counts = _run(fakedb, [stranger])
    assert _updates(conn) == []
    assert counts["discrepancias"] == 1


@pytest.mark.parametrize("days_off", [-2, -1, 1, 2])
def test_a_debut_one_or_two_days_off_our_date_is_still_his(fakedb, days_off):
    """ufc.com's debut runs 1-2 days off ours on 222 fighters (time zones)."""
    from datetime import timedelta

    page = _page("Farman Hasanov", (6, 1, 0), debut=FIRST_FIGHT[101] + timedelta(days=days_off))
    conn, counts = _run(fakedb, [HASANOV], ufc={"Farman Hasanov": page})
    assert _updates(conn) == [(6, 1, 0, 101, 6, 1, 0, 6, 1, 0)]


def test_a_debut_three_days_off_is_not_his(fakedb):
    from datetime import timedelta

    page = _page("Farman Hasanov", (6, 1, 0), debut=FIRST_FIGHT[101] + timedelta(days=3))
    conn, counts = _run(fakedb, [HASANOV], ufc={"Farman Hasanov": page})
    assert _updates(conn) == []
    assert counts["discrepancias"] == 1


def test_the_first_fight_query_reads_completed_bouts_of_the_targets(fakedb):
    conn = fakedb.Connection(lambda sql, params=None: [(101, date(2026, 6, 27))])
    got = rfr._first_fight_dates(conn, [101, 102])
    assert got == {101: date(2026, 6, 27)}
    sql, params = conn.cursors[0].executed[0]
    flat = " ".join(sql.split())
    assert "MIN(e.event_date)" in flat
    assert "NOT (fi.winner_id IS NULL AND fi.method IS NULL)" in flat
    assert params == ([101, 102],)


def test_no_targets_no_first_fight_query(fakedb):
    conn = fakedb.Connection(lambda sql, params=None: [])
    assert rfr._first_fight_dates(conn, []) == {}
    assert conn.cursors == []


# ---------------- review Codex 15-dic (2): no component of the record ever drops


def test_espn_with_more_bouts_but_one_win_less_is_not_written(fakedb):
    """Stored 6-0-0, ESPN by id 5-2-0: total 7 > 6, but a real win would go.
    ESPN cannot write it; ufc.com has no page -> discrepancy, nothing written."""
    conn = fakedb.Connection(_responder([HASANOV]))
    counts = rfr.refresh_records(
        connection=conn,
        fetch_record=lambda espn_id: (5, 2, 0),
        fetch_ufc=lambda name: None,
        discrepancias_conocidas=[],
        days=14, delay=0,
    )
    assert _updates(conn) == []
    assert counts["discrepancias"] == 1


def test_espn_with_a_lower_component_lets_ufc_com_settle_it(fakedb):
    conn = fakedb.Connection(_responder([HASANOV]))
    counts = rfr.refresh_records(
        connection=conn,
        fetch_record=lambda espn_id: (5, 2, 0),
        fetch_ufc=lambda name: _page("Farman Hasanov", (6, 2, 0)),
        discrepancias_conocidas=[],
        days=14, delay=0,
    )
    assert _updates(conn) == [(6, 2, 0, 101, 6, 2, 0, 6, 2, 0)]
    assert counts["ufc_written"] == 1


# ---------------- review Codex 15-dic (3): an outage must not close a real Issue


def test_an_outage_does_not_silence_a_contradiction(fakedb):
    """Stored 6-0-0, ESPN 5-1-0: ESPN has a loss we do not. That night 404 (no
    page) is red; if the next night ufc.com is down, it must stay red, or the
    green run closes the Issue and the next 404 opens a new one."""
    conn, counts, calls = _run_flaky(
        fakedb, [HASANOV], [UfcUnavailable("HTTP 503"), UfcUnavailable("HTTP 503")],
    )
    assert len(calls) == 2
    assert _updates(conn) == []
    assert counts["ufc_unavailable"] == 1
    assert counts["discrepancias"] == 1


def test_an_outage_does_not_silence_an_espn_id_of_another_person(fakedb):
    conn, counts, _ = _run_flaky(
        fakedb, [(104, "Daniel Santos", "5104", 15, 3, 0)],
        [UfcUnavailable("HTTP 503"), UfcUnavailable("HTTP 503")],
    )
    assert counts["discrepancias"] == 1


def test_an_outage_still_honours_a_known_discrepancy(fakedb):
    calls: list[str] = []
    answers = [UfcUnavailable("HTTP 503"), UfcUnavailable("HTTP 503")]

    def fetch_ufc(name):
        calls.append(name)
        raise answers.pop(0)

    conn = fakedb.Connection(_responder([SANTOS]))
    counts = rfr.refresh_records(
        connection=conn,
        fetch_record=lambda espn_id: ESPN.get(espn_id),
        fetch_ufc=fetch_ufc,
        discrepancias_conocidas=[_known()],
        days=14, delay=0,
    )
    assert counts["discrepancias"] == 0
    assert counts["discrepancias_conocidas"] == 1


# ------- review Codex 15-dic (2.ª ronda): ufc.com confirming does not hide ESPN


def _run_espn(fakedb, espn, *, conocidas=()):
    """Hasanov stored 6-0-0, ufc.com 6-0-0 (confirms), ESPN by id `espn`."""
    conn = fakedb.Connection(_responder([HASANOV]))
    counts = rfr.refresh_records(
        connection=conn,
        fetch_record=lambda espn_id: espn,
        fetch_ufc=lambda name: _page("Farman Hasanov", (6, 0, 0)),
        discrepancias_conocidas=list(conocidas),
        days=14, delay=0,
    )
    return conn, counts


@pytest.mark.parametrize("espn", [(5, 2, 0), (5, 1, 0)])
def test_ufc_confirming_does_not_silence_espn_contradicting_the_record(fakedb, espn):
    """Stored 6-0-0 == ufc.com, ESPN 5-2-0 (MORE bouts: "behind" is -1) or 5-1-0
    (same total): ESPN has losses we lack. That is not ESPN lagging, it
    contradicts the record -> red, never a quiet ufc_confirmed."""
    conn, counts = _run_espn(fakedb, espn)
    assert _updates(conn) == []
    assert counts["ufc_confirmed"] == 0
    assert counts["discrepancias"] == 1


def test_a_known_espn_contradiction_confirmed_by_ufc_com_stays_quiet(fakedb):
    conn, counts = _run_espn(
        fakedb, (5, 2, 0),
        conocidas=[_known(fighter_id=101, guardado=(6, 0, 0), espn=(5, 2, 0))],
    )
    assert counts["discrepancias"] == 0
    assert counts["discrepancias_conocidas"] == 1
