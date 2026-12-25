"""[i5] The key of an upcoming bout that ufc.com lists WITHOUT a data-fmid.

The old fallback was '<slug>#<order>': the key named a SLOT, not a bout. When
the card was reordered (or a bout dropped), each '#N' row silently took another
pairing, and with it that bout's odds, prediction and link (event 1107, 6 of 7
bouts without fmid). The key is now the PAIR: '<slug>#<a>|<b>', names folded
(lowercase, no accents, single spaces) and sorted, so it survives reordering
and corner swaps. A TBD corner is no identity: the bout is keyed by its known
fighter ('<slug>#<a>|tbd'), and TBD vs. TBD by '<slug>#tbd|tbd#<order>', never
by a bare '#<order>' (that is what the legacy rows are keyed by).

DB-less (runs in CI); the reconciliation against Postgres is in
test_upcoming_fmid_dedup.py.
"""

from bs4 import BeautifulSoup

from src.scrapers.upcoming_events import _parse_bouts

SLUG = "ufc-335"


def _card(*bouts: tuple[str, str, str]) -> BeautifulSoup:
    """ufc.com event page with one .c-listing-fight per (fmid, red, blue);
    an empty fmid omits the attribute, as ufc.com does."""
    html = "".join(
        f"""
        <div class="c-listing-fight"{f' data-fmid="{fmid}"' if fmid else ''}>
          <div class="c-listing-fight__corner-name--red">{red}</div>
          <div class="c-listing-fight__corner-name--blue">{blue}</div>
        </div>
        """
        for fmid, red, blue in bouts
    )
    return BeautifulSoup(f"<html><body>{html}</body></html>", "html.parser")


def _keys(*bouts: tuple[str, str, str]) -> list[str]:
    return [b.fmid for b in _parse_bouts(_card(*bouts), SLUG)]


def test_parse_bouts_without_fmid_keys_by_pair():
    (key,) = _keys(("", "Roque Conceição", "Nilson Rojas"))
    assert key == "ufc-335#nilson rojas|roque conceicao"


def test_parse_bouts_with_fmid_keeps_the_fmid():
    assert _keys(("13289", "Roque Conceição", "Nilson Rojas")) == ["13289"]


def test_pair_key_ignores_corner_order_accents_case_and_spacing():
    a = _keys(("", "Roque Conceição", "Nilson Rojas"))
    b = _keys(("", "nilson  ROJAS", "Roque Conceicao"))
    assert a == b


def test_reordered_card_without_fmid_keeps_each_pair_key():
    first = _keys(("", "Ana Uno", "Bea Dos"), ("", "Cris Tres", "Dani Cuatro"))
    second = _keys(("", "Cris Tres", "Dani Cuatro"), ("", "Ana Uno", "Bea Dos"))
    assert first == list(reversed(second))
    assert "#1" not in first[0] and "#2" not in first[1]


def test_tbd_bout_never_gets_a_legacy_slot_key():
    # Codex 9-dic: '<slug>#<order>' is what every legacy row without fmid is
    # keyed by, so a TBD bout keyed like that took the row of whatever bout
    # sat in that slot before (with its odds and prediction). A TBD bout is
    # keyed by its known fighter; TBD vs. TBD by the slot, but in its own
    # namespace.
    keys = _keys(
        ("", "Ana Uno", "Bea Dos"), ("", "Cris Tres", "TBD"), ("", "", "Eva Cinco"),
        ("", "TBD", "TBD"),
    )
    assert keys[0] == "ufc-335#ana uno|bea dos"
    assert keys[1] == "ufc-335#cris tres|tbd"   # an explicit "TBD" corner
    assert keys[2] == "ufc-335#eva cinco|tbd"   # a missing corner is "TBD" too
    assert keys[3] == "ufc-335#tbd|tbd#4"
    assert not any(k.removeprefix(f"{SLUG}#").isdigit() for k in keys)


def test_tbd_vs_tbd_bouts_never_share_a_key():
    keys = _keys(("", "TBD", "TBD"), ("", "TBD", "TBD"))
    assert keys == ["ufc-335#tbd|tbd#1", "ufc-335#tbd|tbd#2"]


def test_same_pair_twice_on_a_card_never_shares_a_key():
    # Never seen on ufc.com, but two bouts under one key would upsert onto the
    # same row: the second one adds its slot (never a bare legacy '#N').
    keys = _keys(("", "Ana Uno", "Bea Dos"), ("", "Bea Dos", "Ana Uno"))
    assert keys == ["ufc-335#ana uno|bea dos", "ufc-335#ana uno|bea dos#2"]
