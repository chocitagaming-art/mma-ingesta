"""ufc.com renders each weight division's view-grouping TWICE (desktop + mobile
blocks with identical content). _parse_rankings must collapse those duplicates to one
division per slug, otherwise it emits duplicate (division, rank_position) rows — the
root cause of the doubled 2026-06-24 snapshot that violated rankings_slot_key.

[R1] Since 15-dic-2026 the media ranking is read ONLY under its «All Rankings»
heading (the second block on the page is the Meta ranking, see
test_rankings_meta.py), so these pages wrap their groupings in that block.
"""

from collections import Counter

from src.scrapers.rankings import _parse_rankings


def _media_page(*groupings: str) -> str:
    """A page with the groupings under the «All Rankings» heading, as ufc.com."""
    return (
        '<html><body><div class="block"><h2 class="heading-2">All Rankings</h2>'
        f'{"".join(groupings)}</div></body></html>'
    )


def _division_html(header: str, champion: str | None, fighters: list[str]) -> str:
    rows = "".join(
        f'<tr><td class="views-field-title">{n}</td>'
        f'<td class="views-field-weight-class-rank">{i + 1}</td></tr>'
        for i, n in enumerate(fighters)
    )
    champ_block = (
        '<div class="rankings--athlete--champion"><div class="info">'
        f'<h5><a>{champion}</a></h5></div></div>'
        if champion is not None
        else ""
    )
    return (
        '<div class="view-grouping">'
        f'<div class="view-grouping-header">{header}</div>'
        f'{champ_block}'
        f'<table><tbody>{rows}</tbody></table>'
        '</div>'
    )


def test_parse_rankings_collapses_duplicate_groupings():
    block = _division_html("Heavyweight", "Tom Aspinall", ["Fighter A", "Fighter B"])
    html = _media_page(block, block)  # division rendered twice
    counts: Counter = Counter()

    divisions = _parse_rankings(html, counts)

    assert len(divisions) == 1, "duplicate grouping must collapse to a single division"
    assert divisions[0].slug == "heavyweight"
    assert divisions[0].champion_name == "Tom Aspinall"
    assert [e.rank_position for e in divisions[0].entries] == [1, 2]
    assert counts["duplicate_groupings"] == 1


def test_parse_rankings_preserves_champion_across_asymmetric_renders():
    """If duplicate renders are asymmetric — the richer block (more entries) lacks the
    champion while the other has it — the collapse must keep BOTH the richer entries
    and the champion, never dropping rank 0."""
    richer_no_champ = _division_html("Heavyweight", None, ["A", "B", "C"])
    poorer_with_champ = _division_html("Heavyweight", "Tom Aspinall", ["A", "B"])
    html = _media_page(richer_no_champ, poorer_with_champ)
    counts: Counter = Counter()

    divisions = _parse_rankings(html, counts)

    assert len(divisions) == 1
    assert divisions[0].champion_name == "Tom Aspinall"
    assert [e.rank_position for e in divisions[0].entries] == [1, 2, 3]  # richer block kept
    assert counts["duplicate_groupings"] == 1


def test_parse_rankings_keeps_distinct_divisions():
    html = _media_page(
        _division_html("Heavyweight", "Tom Aspinall", ["A", "B"]),
        _division_html("Lightweight", "Islam Makhachev", ["C", "D", "E"]),
    )
    counts: Counter = Counter()

    divisions = _parse_rankings(html, counts)

    assert {d.slug for d in divisions} == {"heavyweight", "lightweight"}
    assert counts["duplicate_groupings"] == 0


# ------------------------------------- F7: slot-uniqueness guard (_build_records)

from datetime import date  # noqa: E402

import pytest  # noqa: E402

from src.scrapers.rankings import _assert_no_duplicate_rank_slots  # noqa: E402
from src.scrapers.repositories.rankings import RankingRecord  # noqa: E402


def _rec(division: str, rank_position: int, name: str) -> RankingRecord:
    return RankingRecord(
        fighter_id=None,
        promotion_id=1,
        division=division,
        rank_position=rank_position,
        snapshot_date=date(2026, 7, 1),
        is_champion=(rank_position == 0),
        fighter_name=name,
        rank_change=None,
    )


def test_assert_no_duplicate_rank_slots_passes_on_unique_slots():
    # Champion (0) + ranks are unique per division; two divisions can share a rank.
    _assert_no_duplicate_rank_slots(
        [
            _rec("lightweight", 0, "Champ"),
            _rec("lightweight", 1, "A"),
            _rec("lightweight", 2, "B"),
            _rec("welterweight", 1, "C"),
        ]
    )


def test_assert_no_duplicate_rank_slots_raises_on_collision():
    with pytest.raises(ValueError, match="Duplicate ranking slot"):
        _assert_no_duplicate_rank_slots(
            [
                _rec("lightweight", 1, "Alice"),
                _rec("lightweight", 1, "Bob"),  # same (division, rank_position)
            ]
        )


# ------------------------------------------------------------ fuente [d-ua]
#
# 🪤 ufcespanol.com respondía 403 al User-Agent de Chrome que se mandaba antes;
# al bot honesto (MMAStatusBot/1.0) le responde 200, con "view-grouping" y todo,
# medido el 6-dic-2026. Pero sus cabeceras vienen EN ESPAÑOL ("Peso mosca",
# "Ligero"...) y DIVISION_SLUGS solo conoce las inglesas: parseada en vivo, la
# página dio 3 divisiones (las dos P4P y una suelta) y 20 unmapped_divisions.
# Como era la PRIMERA fuente de la lista, el run habría borrado el snapshot del
# día y escrito solo esas 3. Fuera de la lista hasta que el parser hable español.


def test_rankings_only_read_the_english_ufc_com_page():
    from urllib.parse import urlsplit

    from src.scrapers.rankings import RANKINGS_SOURCES

    hosts = {urlsplit(url).netloc for pair in RANKINGS_SOURCES for url in pair}
    assert hosts == {"www.ufc.com"}


def test_spanish_headers_are_not_mapped_so_ufcespanol_must_stay_out():
    """The reason for the pin above: a Spanish header maps to nothing."""
    counts = Counter()
    html = _media_page(_division_html(
        "Peso mosca", "Alexandre Pantoja", ["Brandon Royval", "Manel Kape"]
    ))
    assert _parse_rankings(html, counts) == []
    assert counts["unmapped_divisions"] == 1
    assert counts["unmapped_divisions"] == 1
