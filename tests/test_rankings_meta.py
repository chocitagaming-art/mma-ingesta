"""[R1] ufc.com/rankings has TWO tables, and each one is read by its NAME.

Measured 15-dic-2026: the page carries two blocks. «All Rankings» is the
classic media-panel ranking (13 divisions with P4P, "Last updated: Tuesday,
Dec. 08"); «All Meta Rankings» is the new math-model ranking, the one ufc.com
shows by default (11 divisions, no P4P, "Last updated: Saturday, Dec. 12").
The old parser saw 24 view-groupings, took them for "desktop + mobile
duplicates" and kept, per division, the block with MORE rows. Both have 15
today, so the media one won by being first; the day the Meta table has one row
more, it silently replaces the media ranking in `rankings` (champion, fighter
page, prediction model...). The rumour that started this: Diego Lopes nº1 of
the lightweight division. True in Meta, false in the media ranking.

The rule now: «All Rankings» -> `rankings`, as always; «All Meta Rankings» ->
its own table, `rankings_meta` (migration 040). Never "the one with more rows".
And a run whose content equals the last snapshot of the same table writes
nothing (the alarm clock will run this cron more often, D1).

Fixture: tests/fixtures/ufc_rankings_2026_12_15.html, the real page of today
with scripts/styles/images stripped (both blocks complete).

No network and no real DB here: the fetch and the repositories are faked.
"""

from __future__ import annotations

import json
import logging
import re
from collections import Counter
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
from bs4 import BeautifulSoup

from src.scrapers import rankings

RAIZ = Path(__file__).resolve().parents[1]
FIXTURE = RAIZ / "tests" / "fixtures" / "ufc_rankings_2026_12_15.html"
MIGRACION_040 = RAIZ / "db" / "migrations" / "040_rankings_meta.sql"

MIGRACION_041 = RAIZ / "db" / "migrations" / "041_rankings_ufc_updated_text.sql"

MEDIA_TITLE = "All Rankings"
META_TITLE = "All Meta Rankings"

# [dat-5] The media tab's footer in the fixture (ufc.com updated it on the 8th).
MEDIA_UPDATED = "Last updated: Tuesday, Dec. 08"
# What the fake insert records when the run did not pass any text at all (the
# legacy insert, for a database without migration 041).
NO_TEXT_ARG = object()

WEIGHT_SLUGS = {
    "flyweight", "bantamweight", "featherweight", "lightweight", "welterweight",
    "middleweight", "light_heavyweight", "heavyweight", "womens_strawweight",
    "womens_flyweight", "womens_bantamweight",
}


def _fixture_html() -> str:
    return FIXTURE.read_text(encoding="utf-8")


def _block(soup: BeautifulSoup, title: str):
    heading = soup.find("h2", string=lambda s: s and s.strip() == title)
    assert heading is not None, f"{title!r} not in the fixture"
    return heading.parent


def _division(divisions, slug):
    found = [d for d in divisions if d.slug == slug]
    assert len(found) == 1, f"{slug}: {len(found)} divisions"
    return found[0]


def _names(division) -> list[str]:
    return [e.fighter_name for e in division.entries]


# --------------------------------------------------------------------- parse


def test_the_fixture_really_has_both_tables():
    soup = BeautifulSoup(_fixture_html(), "lxml")
    media = _block(soup, MEDIA_TITLE).select("div.view-grouping")
    meta = _block(soup, META_TITLE).select("div.view-grouping")
    assert (len(media), len(meta)) == (13, 11)


def test_media_table_keeps_lopes_in_featherweight_and_out_of_lightweight():
    counts: Counter = Counter()
    divisions = rankings._parse_rankings(_fixture_html(), counts)

    assert {d.slug for d in divisions} == set(rankings.DIVISION_SLUGS.values())
    pluma = _division(divisions, "featherweight")
    ligero = _division(divisions, "lightweight")
    # Page rank "1" twice (a tie); the DOM row order puts him 2nd.
    assert _names(pluma)[1] == "Diego Lopes"
    assert "Diego Lopes" not in _names(ligero)
    assert ligero.champion_name == "Justin Gaethje"
    assert counts["unmapped_divisions"] == 0


def test_meta_table_puts_lopes_first_in_lightweight_as_new_entry():
    from src.scrapers.rankings import _parse_meta_rankings

    counts: Counter = Counter()
    divisions = _parse_meta_rankings(_fixture_html(), counts)

    ligero = _division(divisions, "lightweight")
    assert ligero.entries[0].fighter_name == "Diego Lopes"
    assert ligero.entries[0].rank_position == 1
    assert ligero.entries[0].rank_change == rankings.RANK_CHANGE_NEW  # "NR"
    assert ligero.champion_name == "Justin Gaethje"
    pluma = _division(divisions, "featherweight")
    assert pluma.entries[1].fighter_name == "Diego Lopes"
    assert pluma.entries[1].rank_position == 2


def test_meta_table_has_the_11_weight_divisions_and_no_p4p():
    from src.scrapers.rankings import _parse_meta_rankings

    counts: Counter = Counter()
    divisions = _parse_meta_rankings(_fixture_html(), counts)

    assert {d.slug for d in divisions} == WEIGHT_SLUGS
    assert all(len(d.entries) == 15 and d.champion_name for d in divisions)
    assert counts["unmapped_divisions"] == 0


def test_a_meta_table_with_more_rows_than_the_media_one_never_enters_rankings():
    """The bug: same slug in both blocks, keep the one with more rows. Cut the
    MEDIA lightweight to 14 and the old parser takes the Meta one (15, with
    Lopes 1st) into `rankings`."""
    soup = BeautifulSoup(_fixture_html(), "lxml")
    media = _block(soup, MEDIA_TITLE)
    lightweight = next(
        g for g in media.select("div.view-grouping")
        if g.select_one("div.view-grouping-header").get_text(strip=True) == "Lightweight"
    )
    media_names = [
        td.get_text(strip=True) for td in lightweight.select("td.views-field-title")
    ]
    lightweight.select("table tbody tr")[-1].decompose()

    counts: Counter = Counter()
    divisions = rankings._parse_rankings(str(soup), counts)

    ligero = _division(divisions, "lightweight")
    assert _names(ligero) == media_names[:14]
    assert "Diego Lopes" not in _names(ligero)


def _both_blocks_in_one_container(soup: BeautifulSoup):
    """Markup variant: both tabs (headings included) inside ONE wrapper, so
    each heading's parent holds the 24 groupings."""
    media, meta = _block(soup, MEDIA_TITLE), _block(soup, META_TITLE)
    wrapper = soup.new_tag("div", attrs={"class": "tabs"})
    media.insert_before(wrapper)
    for child in list(media.children) + list(meta.children):
        wrapper.append(child.extract())
    media.decompose()
    meta.decompose()
    return wrapper


def _lightweight(container):
    return next(
        g for g in container.select("div.view-grouping")
        if g.select_one("div.view-grouping-header").get_text(strip=True) == "Lightweight"
        and g.select_one("td.views-field-weight-class-rank") is not None
    )


def test_both_blocks_in_one_container_still_keep_meta_out_of_rankings():
    """If ufc.com wraps both tabs in one element, «the heading's parent» holds
    both tables. The Meta groupings are told apart by their cells
    (views-field-meta-weight-class-rank) and never enter `rankings`, even
    when the Meta division has more rows."""
    soup = BeautifulSoup(_fixture_html(), "lxml")
    wrapper = _both_blocks_in_one_container(soup)
    lightweight = _lightweight(wrapper)
    media_names = [td.get_text(strip=True) for td in lightweight.select("td.views-field-title")]
    lightweight.select("table tbody tr")[-1].decompose()

    counts: Counter = Counter()
    divisions = rankings._parse_rankings(str(soup), counts)

    assert len(divisions) == 13
    assert _names(_division(divisions, "lightweight")) == media_names[:14]
    assert counts["duplicate_groupings"] == 0


def test_both_blocks_in_one_container_keep_media_out_of_rankings_meta():
    """The same wrapper, read for the Meta table: no media grouping (P4P
    included) gets in, even when the media division has more rows."""
    from src.scrapers.rankings import _parse_meta_rankings

    soup = BeautifulSoup(_fixture_html(), "lxml")
    wrapper = _both_blocks_in_one_container(soup)
    meta_lightweight = next(
        g for g in wrapper.select("div.view-grouping")
        if g.select_one("div.view-grouping-header").get_text(strip=True) == "Lightweight"
        and g.select_one("td.views-field-meta-weight-class-rank") is not None
    )
    meta_lightweight.select("table tbody tr")[-1].decompose()

    counts: Counter = Counter()
    divisions = _parse_meta_rankings(str(soup), counts)

    assert {d.slug for d in divisions} == WEIGHT_SLUGS
    ligero = _division(divisions, "lightweight")
    assert len(ligero.entries) == 14 and ligero.entries[0].fighter_name == "Diego Lopes"
    assert counts["duplicate_groupings"] == 0


# The three independent signals that tell a Meta grouping from a media one:
# its cells, the Drupal view it sits in (view-display-id-meta_rankings) and the
# titled heading it comes after. With both tabs in one wrapper, losing ANY TWO
# of them must still keep each table out of the other.
META_CELL = "views-field-meta-weight-class-rank"
MEDIA_CELL = "views-field-weight-class-rank"


def _rename_meta_cells(wrapper) -> None:
    for td in wrapper.select(f"td.{META_CELL}, td.{META_CELL}-change"):
        td["class"] = [c.replace(META_CELL, "views-field-renamed-rank") for c in td["class"]]


def _rename_media_cells(wrapper) -> None:
    for td in wrapper.select(f"td.{MEDIA_CELL}, td.{MEDIA_CELL}-change"):
        td["class"] = [c.replace(MEDIA_CELL, "views-field-renamed-rank") for c in td["class"]]


def _rename_meta_view(wrapper) -> None:
    for view in wrapper.select("div.view-display-id-meta_rankings"):
        view["class"] = [
            "view-display-id-block_2" if c == "view-display-id-meta_rankings" else c
            for c in view["class"]
        ]


def _rename_meta_heading(wrapper) -> None:
    heading = wrapper.find("h2", string=lambda s: s and s.strip() == META_TITLE)
    heading.string = "Rankings by the Numbers"


def _shared_wrapper_lightweights(soup):
    """(media lightweight, meta lightweight) inside one wrapper, told apart by
    document order: the media tab comes first."""
    wrapper = _both_blocks_in_one_container(soup)
    lightweights = [
        g for g in wrapper.select("div.view-grouping")
        if g.select_one("div.view-grouping-header").get_text(strip=True) == "Lightweight"
    ]
    assert len(lightweights) == 2
    return wrapper, lightweights[0], lightweights[1]


@pytest.mark.parametrize(
    "lost_signals",
    [
        pytest.param((_rename_meta_cells,), id="meta-cells-renamed"),
        pytest.param((_rename_meta_cells, _rename_meta_view), id="cells-and-view-renamed"),
        pytest.param((_rename_meta_cells, _rename_meta_heading), id="cells-and-heading-renamed"),
    ],
)
def test_shared_wrapper_media_read_does_not_hang_on_the_meta_cell_class(lost_signals):
    """Codex, 15-dic: with both tabs under one parent, the media read only
    skipped groupings with the Meta CELL class. Rename it and a Meta lightweight
    with one row more than the media one replaced it in `rankings` (guard green)."""
    soup = BeautifulSoup(_fixture_html(), "lxml")
    wrapper, media_lw, _meta_lw = _shared_wrapper_lightweights(soup)
    media_names = [td.get_text(strip=True) for td in media_lw.select("td.views-field-title")]
    media_lw.select("table tbody tr")[-1].decompose()
    for lose in lost_signals:
        lose(wrapper)

    counts: Counter = Counter()
    divisions = rankings._parse_rankings(str(soup), counts)

    assert len(divisions) == 13
    assert _names(_division(divisions, "lightweight")) == media_names[:14]
    assert counts["duplicate_groupings"] == 0


@pytest.mark.parametrize(
    "lost_signals",
    [
        pytest.param((_rename_media_cells,), id="media-cells-renamed"),
        pytest.param((_rename_media_cells, _rename_meta_cells), id="all-cells-renamed"),
    ],
)
def test_shared_wrapper_meta_read_does_not_hang_on_the_media_cell_class(lost_signals):
    """The mirror image: rename the media cell class and the media groupings
    (P4P included) must still stay out of `rankings_meta`."""
    from src.scrapers.rankings import _parse_meta_rankings

    soup = BeautifulSoup(_fixture_html(), "lxml")
    wrapper, _media_lw, meta_lw = _shared_wrapper_lightweights(soup)
    meta_lw.select("table tbody tr")[-1].decompose()
    for lose in lost_signals:
        lose(wrapper)

    counts: Counter = Counter()
    divisions = _parse_meta_rankings(str(soup), counts)

    assert {d.slug for d in divisions} == WEIGHT_SLUGS
    ligero = _division(divisions, "lightweight")
    assert len(ligero.entries) == 14 and ligero.entries[0].fighter_name == "Diego Lopes"
    assert counts["duplicate_groupings"] == 0


def test_a_page_without_the_media_title_gives_no_media_divisions():
    """Strict on purpose: if «All Rankings» is renamed, nothing is read (the
    guard trips and the cron goes red) instead of guessing which block is which."""
    html = _fixture_html().replace(f">{MEDIA_TITLE}<", ">Some New Title<")
    counts: Counter = Counter()
    assert rankings._parse_rankings(html, counts) == []
    assert counts["media_block_missing"] == 1


def test_each_table_carries_its_own_last_updated_text():
    from src.scrapers.rankings import _parse_updated_text

    html = _fixture_html()
    assert _parse_updated_text(html, "media") == "Last updated: Tuesday, Dec. 08"
    assert _parse_updated_text(html, "meta") == "Last updated: Saturday, Dec. 12"
    assert _parse_updated_text("<html></html>", "meta") is None


def test_backfill_still_reads_an_old_page_without_titles():
    """rankings_backfill reads Wayback pages from before the Meta table, with
    no «All Rankings» heading. It asks for the untitled fallback explicitly."""
    soup = BeautifulSoup(_fixture_html(), "lxml")
    _block(soup, META_TITLE).decompose()
    _block(soup, MEDIA_TITLE).find("h2").decompose()
    counts: Counter = Counter()

    assert rankings._parse_rankings(str(soup), Counter()) == []
    divisions = rankings._parse_rankings(str(soup), counts, allow_untitled=True)
    assert len(divisions) == 13


def test_the_untitled_fallback_still_skips_a_meta_block():
    soup = BeautifulSoup(_fixture_html(), "lxml")
    _block(soup, MEDIA_TITLE).find("h2").decompose()
    counts: Counter = Counter()
    divisions = rankings._parse_rankings(str(soup), counts, allow_untitled=True)
    assert "Diego Lopes" not in _names(_division(divisions, "lightweight"))
    assert len(divisions) == 13


# ------------------------------------------------------------------- the run


class _Db:
    """What the run COMMITTED to each table, and the last snapshot each one has.

    Transactional like psycopg2: inserts and deletes stay pending until
    commit(); rollback() drops them, and so does leaving the connection
    without a commit (connect() closes it). `media` / `meta` hold only
    committed rows, so a lost commit shows up as missing rows.
    """

    def __init__(self) -> None:
        self.connected = False
        self.media: list = []
        # [dat-5] The «Last updated» text each committed media row was written
        # with, parallel to `media`; NO_TEXT_ARG when the insert did not pass
        # one (the legacy insert, without migration 041).
        self.media_texts: list = []
        self.media_text_column = True  # migration 041 applied
        self.latest_media_asked_with_text: bool | None = None
        self.meta: list = []
        self.media_deleted = 0
        self.meta_deleted = 0
        self.latest_media: list | None = None
        self.latest_meta: list | None = None
        self.meta_table_missing = False
        self.commits = 0
        self.rollbacks = 0
        self.discarded_on_close = 0
        self._reset_pending()

    def _reset_pending(self) -> None:
        self.pending = {
            "media": [], "media_texts": [], "meta": [], "media_deleted": 0, "meta_deleted": 0,
        }

    def _pending_count(self) -> int:
        return len(self.pending["media"]) + len(self.pending["meta"]) + \
            self.pending["media_deleted"] + self.pending["meta_deleted"]

    def commit(self) -> None:
        self.commits += 1
        self.media.extend(self.pending["media"])
        self.media_texts.extend(self.pending["media_texts"])
        self.meta.extend(self.pending["meta"])
        self.media_deleted += self.pending["media_deleted"]
        self.meta_deleted += self.pending["meta_deleted"]
        self._reset_pending()

    def rollback(self) -> None:
        self.rollbacks += 1
        self._reset_pending()

    def close(self) -> None:
        # psycopg2: closing with an open transaction throws it away.
        self.discarded_on_close += self._pending_count()
        self._reset_pending()


@pytest.fixture
def run(monkeypatch):
    db = _Db()

    @contextmanager
    def fake_connect(_url):
        db.connected = True
        try:
            yield SimpleNamespace(commit=db.commit, rollback=db.rollback)
        finally:
            db.close()

    def fake_insert(_conn, record, *, with_text=False, ufc_updated_text=None):
        if with_text and not db.media_text_column:
            # As Postgres would: the column of migration 041 is not there.
            raise RuntimeError('column "ufc_updated_text" of relation "rankings" does not exist')
        db.pending["media"].append(record)
        db.pending["media_texts"].append(ufc_updated_text if with_text else NO_TEXT_ARG)

    def fake_delete(_conn, _promotion_id, _snapshot):
        db.pending["media_deleted"] += 1
        return 0

    def fake_insert_meta(_conn, record, updated_text):
        if db.meta_table_missing:
            raise rankings.MetaTableMissing("relation \"rankings_meta\" does not exist")
        db.pending["meta"].append((record, updated_text))

    def fake_delete_meta(_conn, _snapshot):
        if db.meta_table_missing:
            raise rankings.MetaTableMissing("relation \"rankings_meta\" does not exist")
        db.pending["meta_deleted"] += 1
        return 0

    monkeypatch.setattr(
        rankings, "get_settings", lambda: SimpleNamespace(database_url="postgres://fake/db")
    )
    monkeypatch.setattr(rankings, "connect", fake_connect)
    monkeypatch.setattr(rankings, "ensure_ufc_promotion", lambda _c: 1)
    monkeypatch.setattr(rankings, "get_ufc_promotion_id", lambda _c: 1)
    monkeypatch.setattr(rankings, "get_all_fighters", lambda _c: [])
    monkeypatch.setattr(rankings, "delete_rankings_for_snapshot", fake_delete)
    monkeypatch.setattr(rankings, "insert_ranking", fake_insert)
    monkeypatch.setattr(rankings, "delete_rankings_meta_for_snapshot", fake_delete_meta)
    monkeypatch.setattr(rankings, "insert_ranking_meta", fake_insert_meta)
    def fake_latest_media(_c, _p, _d, *, with_text=False):
        # Rows are stored WITH the text (7-tuples, as after migration 041); the
        # legacy read returns the first six columns, as the real one does.
        db.latest_media_asked_with_text = with_text
        if with_text and not db.media_text_column:
            raise RuntimeError('column "ufc_updated_text" does not exist')
        if db.latest_media is None:
            return None
        return [tuple(row) if with_text else tuple(row)[:6] for row in db.latest_media]

    monkeypatch.setattr(rankings, "latest_rankings_snapshot", fake_latest_media)
    monkeypatch.setattr(rankings, "rankings_have_updated_text", lambda _c: db.media_text_column)

    def fake_latest_meta(_c, _d):
        if db.meta_table_missing:
            raise rankings.MetaTableMissing("relation \"rankings_meta\" does not exist")
        return db.latest_meta

    monkeypatch.setattr(rankings, "latest_rankings_meta_snapshot", fake_latest_meta)

    def _run(html: str, dry_run: bool = False) -> Counter:
        monkeypatch.setattr(
            rankings, "_fetch_rankings_html", lambda _s: (html, "https://www.ufc.com/rankings")
        )
        return rankings.scrape_rankings(snapshot_date=date(2026, 12, 15), dry_run=dry_run)

    return _run, db


def _media_rows(records, text: str | None = MEDIA_UPDATED) -> list[tuple]:
    """The rows latest_rankings_snapshot(with_text=True) returns, from what a
    run inserted, stored with ufc.com's «Last updated» `text` [dat-5]."""
    return [
        (r.division, r.rank_position, r.is_champion, r.fighter_name, r.fighter_id, r.rank_change,
         text)
        for r in records
    ]


def _meta_rows(pairs) -> list[tuple]:
    return [
        (r.division, r.rank_position, r.is_champion, r.fighter_name, r.fighter_id,
         r.rank_change, text)
        for r, text in pairs
    ]


def _exit_code(monkeypatch, counts: Counter):
    monkeypatch.setattr(rankings, "configure_logging", lambda: None)
    monkeypatch.setattr(rankings, "scrape_rankings", lambda **_kw: counts)
    monkeypatch.setattr("sys.argv", ["rankings"])
    try:
        rankings.main()
    except SystemExit as exc:
        return exc.code
    return 0


def test_todays_page_writes_media_to_rankings_and_meta_to_rankings_meta(run):
    go, db = run
    counts = go(_fixture_html())

    assert counts["guarda_rankings"] == 0
    assert counts["written"] == len(db.media) == 13 * 15 + 11 == 206
    assert counts["meta_written"] == len(db.meta) == 11 * 15 + 11 == 176
    media_lw = [r.fighter_name for r in db.media if r.division == "lightweight"]
    meta_lw = [r for r, _t in db.meta if r.division == "lightweight" and r.rank_position == 1]
    assert "Diego Lopes" not in media_lw
    assert meta_lw[0].fighter_name == "Diego Lopes"
    assert {t for _r, t in db.meta} == {"Last updated: Saturday, Dec. 12"}
    assert not any(r.division.endswith("pound_for_pound") for r, _t in db.meta)


def _rename_media_heading(wrapper) -> None:
    heading = wrapper.find("h2", string=lambda s: s and s.strip() == MEDIA_TITLE)
    heading.string = "Rankings by the Panel"


def test_shared_wrapper_media_title_and_cells_renamed_keep_media_out_of_rankings_meta(run):
    """Codex, 15-dic (2.ª ronda): both tabs in one wrapper, and ufc.com renames
    the «All Rankings» title AND the media cell class. The Meta read only
    skipped groupings with a media signal, so with both gone the media ones
    (P4P included) got in, and the media lightweight (first seen, same 15 rows)
    replaced Lopes with Topuria in `rankings_meta`, guard green. A grouping now
    needs a POSITIVE Meta signal, and P4P never enters the Meta table."""
    soup = BeautifulSoup(_fixture_html(), "lxml")
    wrapper, _media_lw, _meta_lw = _shared_wrapper_lightweights(soup)
    _rename_media_heading(wrapper)
    _rename_media_cells(wrapper)
    go, db = run

    counts = go(str(soup))

    assert counts["guarda_rankings"] == 1 and db.media == []  # no «All Rankings»: red
    assert counts["meta_written"] == len(db.meta) == 176
    assert {r.division for r, _t in db.meta} == WEIGHT_SLUGS
    meta_lw = [r for r, _t in db.meta if r.division == "lightweight" and r.rank_position == 1]
    assert meta_lw[0].fighter_name == "Diego Lopes"
    assert counts["meta_duplicate_groupings"] == 0


def test_p4p_never_enters_the_meta_table():
    """Even a P4P grouping with every Meta signal is not a Meta division."""
    from src.scrapers.rankings import _parse_meta_rankings

    soup = BeautifulSoup(_fixture_html(), "lxml")
    media, meta = _block(soup, MEDIA_TITLE), _block(soup, META_TITLE)
    p4p = next(
        g for g in media.select("div.view-grouping")
        if "pound-for-pound" in g.select_one("div.view-grouping-header").get_text().lower()
    )
    for td in p4p.select(f"td.{MEDIA_CELL}, td.{MEDIA_CELL}-change"):
        td["class"] = [c.replace(MEDIA_CELL, META_CELL) for c in td["class"]]
    meta.select_one("div.view-grouping").insert_before(p4p.extract())

    counts: Counter = Counter()
    divisions = _parse_meta_rankings(str(soup), counts)

    assert {d.slug for d in divisions} == WEIGHT_SLUGS


def test_both_titles_before_both_tables_writes_no_media_and_the_right_meta(run, monkeypatch):
    """Codex, 15-dic (2.ª ronda): if ufc.com puts both titles (as tabs) before
    both tables, every grouping comes «after» «All Meta Rankings» and the media
    read gets 0 divisions. That must be a RED cron that writes nothing to
    `rankings`, never a wrong media snapshot; the Meta table, told apart by its
    cells, is still written right."""
    soup = BeautifulSoup(_fixture_html(), "lxml")
    wrapper = _both_blocks_in_one_container(soup)
    meta_heading = wrapper.find("h2", string=lambda s: s and s.strip() == META_TITLE)
    media_heading = wrapper.find("h2", string=lambda s: s and s.strip() == MEDIA_TITLE)
    media_heading.insert_after(meta_heading.extract())
    go, db = run

    counts = go(str(soup))

    assert counts["divisions_parsed"] == 0
    assert counts["guarda_rankings"] == 1 and counts["written"] == 0 and db.media == []
    assert counts["meta_written"] == len(db.meta) == 176
    meta_lw = [r for r, _t in db.meta if r.division == "lightweight" and r.rank_position == 1]
    assert meta_lw[0].fighter_name == "Diego Lopes"
    assert _exit_code(monkeypatch, counts) not in (0, None)


def test_without_the_meta_block_media_is_still_written_and_the_log_warns(
    run, monkeypatch, caplog
):
    soup = BeautifulSoup(_fixture_html(), "lxml")
    _block(soup, META_TITLE).decompose()
    go, db = run
    caplog.set_level(logging.WARNING)

    counts = go(str(soup))

    assert counts["written"] == len(db.media) == 206
    assert counts["meta_written"] == 0 and db.meta == [] and db.meta_deleted == 0
    assert counts["meta_sin_bloque"] == 1
    assert any(
        r.levelname == "WARNING" and "meta" in r.getMessage().lower() for r in caplog.records
    )
    # A missing Meta tab is news, not a broken parser: the cron stays green.
    assert _exit_code(monkeypatch, counts) in (0, None)


def test_same_content_as_the_last_snapshot_writes_nothing(run, caplog):
    go, db = run
    go(_fixture_html())
    db.latest_media, db.latest_meta = _media_rows(db.media), _meta_rows(db.meta)
    db.media, db.meta, db.media_deleted, db.meta_deleted = [], [], 0, 0
    caplog.set_level(logging.INFO)

    counts = go(_fixture_html())

    assert (db.media, db.meta, db.media_deleted, db.meta_deleted) == ([], [], 0, 0)
    assert counts["written"] == 0 and counts["meta_written"] == 0
    assert counts["sin_cambios"] == 1 and counts["meta_sin_cambios"] == 1
    assert any("sin cambios" in r.getMessage().lower() for r in caplog.records)


def test_a_single_change_in_one_table_rewrites_only_that_table(run):
    go, db = run
    go(_fixture_html())
    media_rows = _media_rows(db.media)
    db.latest_media = media_rows
    # The last Meta snapshot had another name at lightweight #1.
    db.latest_meta = [
        (row[0], row[1], row[2], "Someone Else" if row[:2] == ("lightweight", 1) else row[3],
         *row[4:])
        for row in _meta_rows(db.meta)
    ]
    db.media, db.meta, db.media_deleted, db.meta_deleted = [], [], 0, 0

    counts = go(_fixture_html())

    assert db.media == [] and counts["sin_cambios"] == 1
    assert counts["meta_written"] == len(db.meta) == 176 and db.meta_deleted == 1


def test_a_new_updated_text_alone_is_a_new_meta_snapshot(run):
    go, db = run
    go(_fixture_html())
    db.latest_meta = [(*row[:6], "Last updated: Saturday, Dec. 05") for row in _meta_rows(db.meta)]
    db.meta = []
    counts = go(_fixture_html())
    assert counts["meta_written"] == 176


def test_a_cropped_meta_table_writes_no_meta_and_the_cron_goes_red(run, monkeypatch):
    soup = BeautifulSoup(_fixture_html(), "lxml")
    for grouping in _block(soup, META_TITLE).select("div.view-grouping"):
        for row in grouping.select("table tbody tr")[2:]:
            row.decompose()
    go, db = run

    counts = go(str(soup))

    assert counts["written"] == 206, "the media table does not depend on the Meta one"
    assert counts["guarda_rankings_meta"] == 1
    assert db.meta == [] and db.meta_deleted == 0
    assert _exit_code(monkeypatch, counts) not in (0, None)


def test_without_migration_040_media_is_kept_and_the_cron_goes_red(run, monkeypatch):
    go, db = run
    db.meta_table_missing = True

    counts = go(_fixture_html())

    assert counts["written"] == len(db.media) == 206
    assert counts["meta_tabla_ausente"] == 1 and counts["meta_written"] == 0
    assert _exit_code(monkeypatch, counts) not in (0, None)


def test_without_migration_040_the_media_rows_are_committed_before_the_meta_rollback(run):
    """The Meta rollback (040 missing) must not take the media snapshot with
    it: the media rows are COMMITTED before the Meta table is touched."""
    go, db = run
    db.meta_table_missing = True

    counts = go(_fixture_html())

    assert len(db.media) == 206 and db.media_deleted == 1, "media rows lost"
    assert db.rollbacks >= 1 and db.meta == []
    assert db.discarded_on_close == 0
    assert counts["written"] == 206


def test_an_unchanged_meta_table_does_not_leave_the_new_media_rows_uncommitted(run):
    """Meta «sin cambios» means nobody commits after it: the media rows of a
    new snapshot must already be committed when the connection closes."""
    go, db = run
    go(_fixture_html())
    db.latest_meta = _meta_rows(db.meta)
    # The last media snapshot had another name at lightweight #1.
    db.latest_media = [
        (*row[:3], "Someone Else" if row[:2] == ("lightweight", 1) else row[3], *row[4:])
        for row in _media_rows(db.media)
    ]
    db.media, db.meta, db.media_deleted, db.meta_deleted = [], [], 0, 0

    counts = go(_fixture_html())

    assert counts["meta_sin_cambios"] == 1 and db.meta == []
    assert counts["written"] == len(db.media) == 206, "media rows lost on close"
    assert db.discarded_on_close == 0


@pytest.fixture
def promotion_spy(monkeypatch):
    """Records every upsert of the UFC promotion (a WRITE: INSERT .. ON CONFLICT
    DO UPDATE) and lets the test say whether the row already exists."""
    state = SimpleNamespace(upserts=0, existing_id=1)

    def fake_ensure(_conn):
        state.upserts += 1
        return 1

    monkeypatch.setattr(rankings, "ensure_ufc_promotion", fake_ensure)
    monkeypatch.setattr(rankings, "get_ufc_promotion_id", lambda _c: state.existing_id)
    return state


def test_a_dry_run_writes_nothing_not_even_the_promotion(run, promotion_spy):
    """Codex, 15-dic: --dry-run upserted and COMMITTED the promotions row
    before looking at dry_run."""
    go, db = run
    counts = go(_fixture_html(), dry_run=True)

    assert promotion_spy.upserts == 0
    assert db.commits == 0
    assert counts["written"] == 0 and counts["meta_written"] == 0


def test_a_dry_run_without_the_promotion_row_still_writes_nothing(run, promotion_spy):
    go, db = run
    promotion_spy.existing_id = None
    counts = go(_fixture_html(), dry_run=True)

    assert promotion_spy.upserts == 0
    assert db.commits == 0
    assert counts["total_rows"] == 206 and counts["meta_total_rows"] == 176


def test_sin_cambios_in_both_tables_writes_nothing_not_even_the_promotion(run, promotion_spy):
    go, db = run
    go(_fixture_html())
    db.latest_media, db.latest_meta = _media_rows(db.media), _meta_rows(db.meta)
    promotion_spy.upserts, db.commits = 0, 0

    counts = go(_fixture_html())

    assert counts["sin_cambios"] == 1 and counts["meta_sin_cambios"] == 1
    assert promotion_spy.upserts == 0
    assert db.commits == 0


def test_a_real_run_on_an_empty_database_still_creates_the_promotion(run, promotion_spy):
    go, db = run
    promotion_spy.existing_id = None
    counts = go(_fixture_html())

    assert promotion_spy.upserts == 1
    assert counts["written"] == 206 and counts["meta_written"] == 176


def test_the_media_guard_still_stops_before_the_database(run):
    """A broken media table and no Meta one: nothing to write, no connection."""
    go, db = run
    html = "<html><body><div class='block'><h2>All Rankings</h2></div></body></html>"
    counts = go(html)
    assert counts["guarda_rankings"] == 1
    assert db.connected is False


def test_summary_reports_the_meta_counters():
    counts = Counter({"meta_written": 176, "meta_sin_bloque": 0, "sin_cambios": 1})
    summary = json.loads(rankings._build_summary(counts))
    for key in ("meta_written", "meta_sin_cambios", "meta_sin_bloque",
                "guarda_rankings_meta", "meta_tabla_ausente", "sin_cambios",
                "meta_divisions_parsed", "meta_rows_parsed"):
        assert key in summary


# ------------------------------------------- [dat-5] the date of the media tab
#
# The web said «actualizados el 10 dic» for the journalists' ranking (the day we
# collected it) while ufc.com says «Last updated: Tuesday, Dec. 08». The Meta
# table already keeps its footer (rankings_meta.ufc_updated_text, dat-1); the
# media one now goes to rankings.ufc_updated_text (migration 041), and is part
# of what «sin cambios» compares, as in the Meta table.
#
# Decided: an old snapshot stored with NULL text (all of them before 041) and
# the same ranking counts as a change ONCE: that run writes today's snapshot
# with the text, so the web can show ufc.com's date from then on; the next run
# compares text against text and writes nothing. Filling the text into the old
# snapshot instead was ruled out: a text newer than that snapshot's date
# («Dec. 15» on a snapshot of the 10th) is read by the web as LAST year.


def _without_media_footer(html: str) -> str:
    soup = BeautifulSoup(html, "lxml")
    soup.select_one("p.list-denotions__updated--media").decompose()
    return str(soup)


def test_the_media_rows_carry_ufc_com_last_updated_text(run):
    go, db = run
    counts = go(_fixture_html())

    assert counts["written"] == len(db.media) == 206
    assert set(db.media_texts) == {MEDIA_UPDATED}
    assert counts["updated_text"] == MEDIA_UPDATED
    assert db.latest_media_asked_with_text is True


def test_same_ranking_and_same_text_writes_nothing(run):
    go, db = run
    go(_fixture_html())
    db.latest_media = _media_rows(db.media)
    db.media, db.media_texts, db.media_deleted = [], [], 0

    counts = go(_fixture_html())

    assert counts["sin_cambios"] == 1 and counts["written"] == 0
    assert db.media == [] and db.media_deleted == 0


def test_an_old_snapshot_without_text_is_rewritten_once_with_it_and_then_left_alone(run):
    go, db = run
    go(_fixture_html())
    # The snapshot as it is in production before migration 041: same ranking, NULL text.
    db.latest_media = _media_rows(db.media, text=None)
    db.media, db.media_texts, db.media_deleted = [], [], 0

    first = go(_fixture_html())

    assert first["written"] == 206 and first.get("sin_cambios", 0) == 0
    assert set(db.media_texts) == {MEDIA_UPDATED}
    # The next run finds that snapshot, text and all: nothing to write. Not forever.
    db.latest_media = _media_rows(db.media, text=db.media_texts[0])
    db.media, db.media_texts, db.media_deleted = [], [], 0

    second = go(_fixture_html())

    assert second["sin_cambios"] == 1 and second["written"] == 0 and db.media == []


def test_a_new_media_updated_text_alone_is_a_new_snapshot(run):
    """As in the Meta table: ufc.com re-dating the same ranking is news."""
    go, db = run
    go(_fixture_html())
    db.latest_media = _media_rows(db.media, text="Last updated: Tuesday, Dec. 01")
    db.media, db.media_texts = [], []

    counts = go(_fixture_html())

    assert counts["written"] == 206 and set(db.media_texts) == {MEDIA_UPDATED}


def test_a_page_without_the_media_footer_does_not_rewrite_an_unchanged_ranking(run):
    """The footer vanishing is not news: writing today's snapshot with NULL
    would make the web say «actualizados» today. The stored date stays."""
    go, db = run
    go(_fixture_html())
    db.latest_media = _media_rows(db.media)
    db.media, db.media_texts, db.media_deleted = [], [], 0

    counts = go(_without_media_footer(_fixture_html()))

    assert counts["sin_cambios"] == 1 and db.media == [] and db.media_deleted == 0


def test_a_page_without_the_media_footer_and_a_new_ranking_is_written_with_null_text(run):
    go, db = run
    go(_fixture_html())
    db.latest_media = [
        (*row[:3], "Someone Else" if row[:2] == ("lightweight", 1) else row[3], *row[4:])
        for row in _media_rows(db.media)
    ]
    db.media, db.media_texts = [], []

    counts = go(_without_media_footer(_fixture_html()))

    assert counts["written"] == 206 and set(db.media_texts) == {None}
    assert counts["updated_text"] == ""


def test_without_migration_041_media_is_written_without_the_text_and_the_cron_goes_red(
    run, monkeypatch
):
    """The ingest deployed before the migration: the journalists' ranking is
    still written (legacy insert, no text column named) and the cron goes red
    so someone applies 041."""
    go, db = run
    db.media_text_column = False

    counts = go(_fixture_html())

    assert counts["written"] == len(db.media) == 206
    assert set(db.media_texts) == {NO_TEXT_ARG}
    assert db.latest_media_asked_with_text is False
    assert counts["texto_sin_columna"] == 1
    assert _exit_code(monkeypatch, counts) not in (0, None)


def test_without_migration_041_an_unchanged_ranking_is_still_sin_cambios(run):
    """No spurious snapshot every run while 041 is missing: the comparison
    is the old one, without the text."""
    go, db = run
    db.media_text_column = False
    go(_fixture_html())
    db.latest_media = _media_rows(db.media, text=None)
    db.media, db.media_texts, db.media_deleted = [], [], 0

    counts = go(_fixture_html())

    assert counts["sin_cambios"] == 1 and db.media == [] and db.media_deleted == 0


def test_without_migration_041_the_red_message_only_says_written_when_it_was(run, monkeypatch):
    """[dat-5, review] The red exit must not claim «se escribio» when nothing
    was written (ranking unchanged): whoever reads the alarm gets the truth."""
    go, db = run
    db.media_text_column = False
    written = go(_fixture_html())
    db.latest_media = _media_rows(db.media, text=None)
    db.media, db.media_texts, db.media_deleted = [], [], 0
    unchanged = go(_fixture_html())
    # _exit_code patches scrape_rankings, so both runs go before it.
    assert "si se escribio" in str(_exit_code(monkeypatch, written))
    message = str(_exit_code(monkeypatch, unchanged))

    assert unchanged["written"] == 0
    assert "041" in message and "si se escribio" not in message
    assert "sin cambios" in message


def test_with_migration_041_the_cron_stays_green(run, monkeypatch):
    go, _db = run
    counts = go(_fixture_html())
    assert counts.get("texto_sin_columna", 0) == 0
    assert _exit_code(monkeypatch, counts) in (0, None)


def test_summary_reports_the_media_text_counters():
    summary = json.loads(rankings._build_summary(Counter({"updated_text": MEDIA_UPDATED})))
    assert summary["updated_text"] == MEDIA_UPDATED
    assert "texto_sin_columna" in summary


# ----------------------------------------------------------------- migration


def _sin_comentarios(sql: str) -> str:
    sql = re.sub(r"--[^\n]*", "", sql)
    return " ".join(sql.split()).lower()


def test_migration_040_only_creates_rankings_meta():
    plano = _sin_comentarios(MIGRACION_040.read_text(encoding="utf-8"))
    assert plano.startswith("begin;") and plano.endswith("commit;")
    assert "set local lock_timeout" in plano
    assert "create table if not exists rankings_meta" in plano
    assert "create index if not exists" in plano
    assert "grant select on table rankings_meta to mma_app_readonly" in plano
    # Additive: nothing else is altered, dropped or rewritten.
    for forbidden in ("drop ", "alter table", "insert into", "update ", "delete from", "truncate"):
        assert forbidden not in plano, forbidden
    assert "mma_prediction_ro" not in plano


def test_migration_040_has_the_columns_the_scraper_writes():
    plano = _sin_comentarios(MIGRACION_040.read_text(encoding="utf-8"))
    for column in rankings.META_COLUMNS:
        assert column in plano, column
    assert "unique (division, rank_position, snapshot_date)" in plano
    assert "references fighters(id) on delete set null" in plano


def test_migration_041_only_adds_the_media_text_column_to_rankings():
    """[dat-5] Additive, idempotent, one transaction, and readable by the web."""
    plano = _sin_comentarios(MIGRACION_041.read_text(encoding="utf-8"))
    assert plano.startswith("begin;") and plano.endswith("commit;")
    assert "set local lock_timeout" in plano
    assert "alter table rankings add column if not exists ufc_updated_text text;" in plano
    assert "grant select on table rankings to mma_app_readonly" in plano
    assert plano.count("alter table") == 1
    for forbidden in ("drop ", "insert into", "update ", "delete from", "truncate",
                      "not null", "default", "rankings_meta"):
        assert forbidden not in plano, forbidden
    # Nothing new for the model's role: it already reads `rankings` by a table grant.
    assert "mma_prediction_ro" not in plano


def test_migration_041_number_is_not_repeated():
    # Only that 041 is unique: a later 042 must not turn this red.
    numbers = [
        int(path.name[:3]) for path in (RAIZ / "db" / "migrations").glob("[0-9][0-9][0-9]_*.sql")
    ]
    assert numbers.count(41) == 1
