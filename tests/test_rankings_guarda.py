"""The rankings guard [b-guarda-rankings].

The weekly cron (refresh-rankings.yml, Wednesdays 14:00 UTC) DELETES the day's
snapshot and writes the new one. If a source half-fails (the Spanish
ufcespanol.com page gave 3 mapped divisions and 20 unmapped ones, measured
6-dic-2026), the page would be left with 3 divisions. The guard: fewer than
12 divisions, or ANY unmapped header, and nothing is deleted or written — a
WARNING, a counter in the summary, and a non-zero exit so the cron goes red.

[codex-c7] Divisions alone are not enough: a page with the 13 headers but
cropped tables (1 or 0 fighters each) used to pass and replace the good
snapshot (~206 rows) with 11-24 rows. The guard now also asks for
MIN_TOTAL_ROWS parsed rows (ranked + champions) and for at least
MIN_FULL_MENS_DIVISIONS of the 8 men's weight divisions with
MIN_RANKED_PER_DIVISION fighters or more (the women's rosters are thin and a
real page may list fewer; a cropped women's table falls to the row total).

No network, no real DB: the fetch is replaced and `connect` must never be
reached when the guard trips.
"""

from __future__ import annotations

import json
from collections import Counter
from contextlib import contextmanager
from datetime import date
from types import SimpleNamespace

import pytest

from src.scrapers import rankings
from src.scrapers.rankings import DIVISION_SLUGS


HEADERS = [
    "Men's Pound-for-Pound",
    "Women's Pound-for-Pound",
    "Flyweight",
    "Bantamweight",
    "Featherweight",
    "Lightweight",
    "Welterweight",
    "Middleweight",
    "Light Heavyweight",
    "Heavyweight",
    "Women's Strawweight",
    "Women's Flyweight",
    "Women's Bantamweight",
]
assert len(HEADERS) == len(DIVISION_SLUGS) == 13


# A normal ufc.com page: 15 ranked per division (P4P included) + 11 champions
# = 13 * 15 + 11 = 206 rows.
FULL_TABLE = 15


def _division_html(header: str, index: int, ranked: int = FULL_TABLE) -> str:
    champ = (
        '<div class="rankings--athlete--champion"><div class="info">'
        f"<h5><a>Champion {index}</a></h5></div></div>"
        if "pound" not in header.lower()
        else ""
    )
    rows = "".join(
        f'<tr><td class="views-field-title">Fighter {index}-{n}</td>'
        f'<td class="views-field-weight-class-rank">{n}</td></tr>'
        for n in range(1, ranked + 1)
    )
    return (
        '<div class="view-grouping">'
        f'<div class="view-grouping-header">{header}</div>'
        f"{champ}<table><tbody>{rows}</tbody></table></div>"
    )


def _page(headers: list[str], ranked: int = FULL_TABLE, ranked_by_header=None) -> str:
    ranked_by_header = ranked_by_header or {}
    body = "".join(
        _division_html(h, i, ranked_by_header.get(h, ranked)) for i, h in enumerate(headers)
    )
    # [R1] Under the «All Rankings» heading, as on ufc.com: the media ranking is
    # read only there. No Meta block here, so only `rankings` is in play.
    return (
        '<html><body><div class="block"><h2 class="heading-2">All Rankings</h2>'
        f"{body}</div></body></html>"
    )


class _Writes:
    """Records whether the run reached the database at all, and what it wrote."""

    def __init__(self) -> None:
        self.connected = False
        self.deleted = 0
        self.inserted = 0


@pytest.fixture
def run(monkeypatch):
    writes = _Writes()

    @contextmanager
    def fake_connect(_url):
        writes.connected = True
        yield SimpleNamespace(commit=lambda: None, rollback=lambda: None)

    def fake_delete(_conn, _promotion_id, _snapshot):
        writes.deleted += 1
        return 0

    def fake_insert(_conn, _record, **_text):
        writes.inserted += 1

    monkeypatch.setattr(
        rankings,
        "get_settings",
        lambda: SimpleNamespace(database_url="postgres://fake/db"),
    )
    monkeypatch.setattr(rankings, "connect", fake_connect)
    monkeypatch.setattr(rankings, "ensure_ufc_promotion", lambda _c: 1)
    monkeypatch.setattr(rankings, "get_ufc_promotion_id", lambda _c: 1)
    monkeypatch.setattr(rankings, "get_all_fighters", lambda _c: [])
    monkeypatch.setattr(rankings, "delete_rankings_for_snapshot", fake_delete)
    monkeypatch.setattr(rankings, "insert_ranking", fake_insert)
    # [R1] No previous snapshot: every passing page is written.
    monkeypatch.setattr(rankings, "latest_rankings_snapshot", lambda _c, _p, _d, **_kw: None)
    # [dat-5] Migration 041 applied (rankings.ufc_updated_text).
    monkeypatch.setattr(rankings, "rankings_have_updated_text", lambda _c: True)

    def _run(html: str, dry_run: bool = False) -> tuple[Counter, _Writes]:
        monkeypatch.setattr(
            rankings,
            "_fetch_rankings_html",
            lambda _s: (html, "https://www.ufc.com/rankings"),
        )
        counts = rankings.scrape_rankings(snapshot_date=date(2026, 12, 9), dry_run=dry_run)
        return counts, writes

    return _run


def test_three_divisions_write_nothing(run, caplog):
    counts, writes = run(_page(HEADERS[:3]))
    assert counts["guarda_rankings"] == 1
    assert counts["written"] == 0
    assert writes.connected is False, "the guard must stop BEFORE touching the DB"
    assert writes.deleted == 0 and writes.inserted == 0
    assert any(
        r.levelname == "WARNING" and "guarda" in r.getMessage().lower()
        for r in caplog.records
    )


def test_eleven_divisions_write_nothing(run):
    counts, writes = run(_page(HEADERS[:11]))
    assert counts["guarda_rankings"] == 1
    assert counts["divisions_parsed"] == 11
    assert writes.deleted == 0 and writes.inserted == 0


def test_twelve_divisions_pass_and_write(run):
    counts, writes = run(_page(HEADERS[:12]))
    assert counts["guarda_rankings"] == 0
    assert counts["divisions_parsed"] == 12
    assert writes.deleted == 1
    assert writes.inserted == counts["written"] > 0


def test_thirteen_divisions_pass_and_write(run):
    counts, writes = run(_page(HEADERS))
    assert counts["guarda_rankings"] == 0
    assert counts["divisions"] == 13
    assert writes.inserted == counts["written"] > 0


def test_one_unmapped_header_writes_nothing_even_with_all_divisions(run):
    """13 good divisions + 1 header nobody maps (a renamed or Spanish one):
    something changed on the page, so the snapshot is not replaced."""
    counts, writes = run(_page(HEADERS + ["Peso mosca"]))
    assert counts["unmapped_divisions"] == 1
    assert counts["guarda_rankings"] == 1
    assert writes.connected is False
    assert writes.deleted == 0 and writes.inserted == 0


def test_good_page_passes_with_its_206_rows(run):
    counts, writes = run(_page(HEADERS))
    assert counts["guarda_rankings"] == 0
    assert counts["rows_parsed"] == 13 * FULL_TABLE + 11 == 206
    assert counts["full_mens_divisions"] == 8
    assert writes.inserted == counts["written"] == 206


def test_twelve_divisions_with_a_thin_womens_table_still_pass(run):
    """The owner's rule (one division missing is still published) must survive
    the row guard, even with a women's table a bit short that week."""
    headers = [h for h in HEADERS if h != "Heavyweight"]
    counts, writes = run(_page(headers, ranked_by_header={"Women's Bantamweight": 12}))
    assert counts["guarda_rankings"] == 0
    assert counts["rows_parsed"] == 11 * FULL_TABLE + 12 + 10
    assert writes.inserted == counts["written"] > 0


def test_missing_division_plus_a_short_womens_table_still_pass(run):
    """[codex-c7, I1] No Heavyweight (the owner's one missing division) AND
    Women's Bantamweight with 9: 12 divisions, 184 rows. A real page can look
    like this (women's rosters are thin), so it is published, not blocked."""
    headers = [h for h in HEADERS if h != "Heavyweight"]
    counts, writes = run(_page(headers, ranked_by_header={"Women's Bantamweight": 9}))
    assert counts["rows_parsed"] == 2 * 15 + 9 * 15 + 9 + 10 == 184
    assert counts["full_mens_divisions"] == 7
    assert counts["guarda_rankings"] == 0
    assert writes.inserted == counts["written"] > 0


def test_two_womens_tables_cropped_to_two_write_nothing(run):
    """[codex-c7, I1 review] All 13 headers, but two women's tables cut to 2:
    180 rows reach MIN_TOTAL_ROWS and the 8 men's divisions are full, so only
    the per-division floor stops it."""
    thin = {"Women's Strawweight": 2, "Women's Flyweight": 2}
    counts, writes = run(_page(HEADERS, ranked_by_header=thin))
    assert counts["rows_parsed"] == 180 >= rankings.MIN_TOTAL_ROWS
    assert counts["full_mens_divisions"] == 8
    assert counts["thin_weight_divisions"] == 2
    assert counts["guarda_rankings"] == 1
    assert writes.connected is False


def test_two_womens_tables_cropped_to_five_write_nothing(run):
    """[codex-c7, Codex 2nd round] Two women's tables at 5: 186 rows and the 8
    men's divisions full. Below MIN_RANKED_FLOOR, both count as broken."""
    thin = {"Women's Strawweight": 5, "Women's Flyweight": 5}
    counts, writes = run(_page(HEADERS, ranked_by_header=thin))
    assert counts["rows_parsed"] == 186 >= rankings.MIN_TOTAL_ROWS
    assert counts["thin_weight_divisions"] == 2
    assert counts["guarda_rankings"] == 1
    assert writes.connected is False


def test_missing_division_plus_a_cropped_womens_table_write_nothing(run):
    """One division missing is the owner's allowance; a second broken one is
    one too many. Isolated: without the women's P4P table and with Women's
    Bantamweight at 7 there are still 183 rows and 8 full men's divisions, so
    only missing + thin > allowed stops it."""
    headers = [h for h in HEADERS if h != "Women's Pound-for-Pound"]
    counts, writes = run(_page(headers, ranked_by_header={"Women's Bantamweight": 7}))
    assert counts["divisions_parsed"] == 12
    assert counts["rows_parsed"] == 183 >= rankings.MIN_TOTAL_ROWS
    assert counts["full_mens_divisions"] == 8
    assert counts["thin_weight_divisions"] == 1
    assert counts["guarda_rankings"] == 1
    assert writes.connected is False


def test_one_empty_womens_table_is_the_one_allowed_gap(run):
    """A single women's table with nobody ranked counts as the one division the
    owner allows to be missing: published."""
    counts, writes = run(_page(HEADERS, ranked_by_header={"Women's Strawweight": 0}))
    assert counts["thin_weight_divisions"] == 1
    assert counts["guarda_rankings"] == 0
    assert writes.inserted == counts["written"] > 0


def test_every_table_at_ten_writes_nothing_by_the_row_total_alone(run):
    """[codex-c7, I3] 13 headers, 10 per weight division and 15 per P4P:
    11*10 + 2*15 + 11 champions = 151 rows. Every per-division check passes
    (all 8 men's divisions have 10), so only MIN_TOTAL_ROWS stops it."""
    p4p = {"Men's Pound-for-Pound": 15, "Women's Pound-for-Pound": 15}
    counts, writes = run(_page(HEADERS, ranked=10, ranked_by_header=p4p))
    assert counts["divisions_parsed"] == 13
    assert counts["unmapped_divisions"] == 0
    assert counts["full_mens_divisions"] == 8
    assert counts["rows_parsed"] == 151 < rankings.MIN_TOTAL_ROWS
    assert counts["guarda_rankings"] == 1
    assert writes.connected is False


@pytest.mark.parametrize("ranked", [1, 0])
def test_cropped_tables_write_nothing_even_with_all_divisions(run, ranked, caplog):
    """13 well-mapped headers, but each table cut down to `ranked` fighters."""
    counts, writes = run(_page(HEADERS, ranked=ranked))
    assert counts["divisions_parsed"] == 13
    assert counts["guarda_rankings"] == 1
    assert counts["written"] == 0
    assert writes.connected is False, "the guard must stop BEFORE touching the DB"
    assert writes.deleted == 0 and writes.inserted == 0
    assert any(
        r.levelname == "WARNING" and "filas" in r.getMessage().lower()
        for r in caplog.records
    )


def test_two_thin_mens_divisions_write_nothing_even_above_the_row_minimum(run):
    """Total rows still above MIN_TOTAL_ROWS (11*15 + 2*5 + 11 = 186), but two
    men's tables cut to 5: only 6 of the 8 men's divisions are full."""
    thin = {"Flyweight": 5, "Bantamweight": 5}
    counts, writes = run(_page(HEADERS, ranked_by_header=thin))
    assert counts["rows_parsed"] == 186 >= rankings.MIN_TOTAL_ROWS
    assert counts["full_mens_divisions"] == 6
    assert counts["guarda_rankings"] == 1
    assert writes.connected is False


def test_the_guard_also_holds_on_dry_run(run):
    counts, writes = run(_page(HEADERS[:3]), dry_run=True)
    assert counts["guarda_rankings"] == 1
    assert writes.connected is False


def test_summary_carries_the_guard_counter():
    counts = Counter({"guarda_rankings": 1, "divisions_parsed": 3})
    summary = json.loads(rankings._build_summary(counts))
    assert summary["guarda_rankings"] == 1
    assert summary["divisions_parsed"] == 3


def test_summary_and_exit_message_carry_the_parsed_rows(monkeypatch, capsys):
    """If the guard trips on rows, the cron log must say so, not only divisions."""
    monkeypatch.setattr(rankings, "configure_logging", lambda: None)
    monkeypatch.setattr(
        rankings,
        "scrape_rankings",
        lambda **_kw: Counter(
            {"guarda_rankings": 1, "divisions_parsed": 13, "rows_parsed": 24,
             "full_mens_divisions": 0}
        ),
    )
    monkeypatch.setattr("sys.argv", ["rankings"])
    with pytest.raises(SystemExit) as exc:
        rankings.main()
    assert "24 filas" in str(exc.value.code)
    summary = json.loads(capsys.readouterr().out)
    assert summary["rows_parsed"] == 24
    assert summary["full_mens_divisions"] == 0


def test_main_exits_with_error_when_the_guard_trips(monkeypatch, capsys):
    monkeypatch.setattr(rankings, "configure_logging", lambda: None)
    monkeypatch.setattr(
        rankings,
        "scrape_rankings",
        lambda **_kw: Counter({"guarda_rankings": 1, "divisions_parsed": 3}),
    )
    monkeypatch.setattr("sys.argv", ["rankings"])
    with pytest.raises(SystemExit) as exc:
        rankings.main()
    assert exc.value.code not in (0, None)
    # The summary is still printed, so the cron log shows WHY it went red.
    assert '"guarda_rankings": 1' in capsys.readouterr().out


def test_main_exits_clean_when_the_guard_passes(monkeypatch):
    monkeypatch.setattr(rankings, "configure_logging", lambda: None)
    monkeypatch.setattr(
        rankings,
        "scrape_rankings",
        lambda **_kw: Counter({"guarda_rankings": 0, "divisions": 13, "written": 200}),
    )
    monkeypatch.setattr("sys.argv", ["rankings"])
    rankings.main()  # no SystemExit
