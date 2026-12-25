"""enrich_photos_ufc must never store the page of a DIFFERENT athlete [i1].

THE BUG. Roberto Soldic (fighters.id 9137) ended up with the portrait, full
body, gym and birthplace of Khaos Williams, his opponent that Saturday: the
pass wrote whatever page it reached. The siblings (enrich_fullbody,
enrich_facts, enrich_athlete_stats) already compared the hero name.

The other half is not rejecting the right page: ufc.com calls some fighters by
another name, and there the event card is the proof, but only while its corner
still holds the same person.

Offline: pages in the shape ufc.com serves, a fake session and the fakedb.
"""

from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from src.scrapers import enrich_photos_ufc as photos
from src.scrapers.enrich_fullbody import _hero_name_matches

EVENT = "ufc-332"
FMID = "13200"


def _athlete_page(hero_name: str | None) -> str:
    hero = f'<h1 class="hero-profile__name">{hero_name}</h1>' if hero_name else ""
    return f"""
    <html><head>
      <meta property="og:image" content="https://www.ufc.com/images/PORTRAIT.png">
    </head><body>
      <img class="hero-profile__image"
           src="/images/styles/athlete_bio_full_body/s3/BODY_L.png">
      {hero}
      <p class="hero-profile__division-body">15-4-0 (W-L-D)</p>
      <div class="c-bio__field"><div class="c-bio__label">Trains at</div>
        <div class="c-bio__text">Murcielago MMA</div></div>
      <div class="c-bio__field"><div class="c-bio__label">Place of Birth</div>
        <div class="c-bio__text">Detroit, United States</div></div>
    </body></html>
    """


def _card(red: tuple[str, str], blue: tuple[str, str]) -> str:
    corners = "".join(
        f'<div class="c-listing-fight__corner-name c-listing-fight__corner-name--{side}">'
        f'<a href="https://www.ufc.com/athlete/{slug}">{name}</a></div>'
        for side, (slug, name) in (("red", red), ("blue", blue))
    )
    return f'<div class="c-listing-fight" data-fmid="{FMID}">{corners}</div>'


@pytest.fixture
def run(monkeypatch, fakedb):
    """run(row, pages, scope) -> (counts, connection, requested paths).

    ``row`` is what the target query returns; ``pages`` maps a ufc.com path to
    its HTML and anything else answers 404."""

    def _run(row, pages, scope="upcoming", dry_run=False, redirects=None):
        requested: list[str] = []

        class Session:
            def get(self, url, headers=None, timeout=None):
                path = url.removeprefix("https://www.ufc.com/")
                requested.append(path)
                path = (redirects or {}).get(path, path)
                url = f"https://www.ufc.com/{path}"
                html = pages.get(path)
                return SimpleNamespace(
                    text=html or "", ok=html is not None,
                    status_code=200 if html is not None else 404, url=url,
                )

        def responder(sql, params=None):
            return [row] if sql.lstrip().startswith("SELECT") else [(1,)]

        conn = fakedb.Connection(responder)
        monkeypatch.setattr(photos.requests, "Session", Session)
        monkeypatch.setattr(photos, "connect", lambda _url: nullcontext(conn))
        monkeypatch.setattr(photos, "get_settings", lambda: SimpleNamespace(database_url=""))
        monkeypatch.setattr(photos.time, "sleep", lambda _s: None)
        return photos.enrich(scope=scope, dry_run=dry_run), conn, requested

    return _run


# Rows as the two target queries return them.
def _upcoming(name, card_name=None, nickname=None):
    return (9137, name, EVENT, FMID, "red", card_name or name, nickname)


def _all(name, nickname=None):
    return (9137, name, nickname)


def _assert_nothing_written(fakedb, counts, conn):
    assert fakedb.mutating_statements(conn) == []
    assert conn.commits == 0
    assert counts["name_mismatch"] == 1
    assert counts["resolved"] == counts["updated"] == counts["record_filled"] == 0


KHAOS_PAGE = _athlete_page("Khaos Williams")


# ------------------------------------------------------- another athlete's page


@pytest.mark.parametrize("dry_run", [False, True])
def test_soldic_never_gets_the_page_of_khaos_williams(run, fakedb, caplog, dry_run):
    # His own slug answers with somebody else's page (redirect, reused slug...).
    counts, conn, _ = run(
        _all("Roberto Soldić"), {"athlete/roberto-soldic": KHAOS_PAGE}, "all", dry_run
    )
    _assert_nothing_written(fakedb, counts, conn)
    assert "Khaos Williams" in caplog.text and "Soldić" in caplog.text


def test_swapped_corners_on_the_card_fall_back_to_his_own_page(run, fakedb):
    # Our row still has him in red, the card already shows him in blue: the red
    # slug is his opponent's. It is not even requested.
    card = _card(("khaos-williams", "Khaos Williams"), ("roberto-soldic", "Roberto Soldić"))
    counts, _, requested = run(
        _upcoming("Roberto Soldić"),
        {
            f"event/{EVENT}": card,
            "athlete/khaos-williams": KHAOS_PAGE,
            "athlete/roberto-soldic": _athlete_page("Roberto Soldić"),
        },
    )
    assert requested == [f"event/{EVENT}", "athlete/roberto-soldic"]
    assert counts["updated"] == 1


def test_a_substitute_under_the_same_fmid_is_not_him(run, fakedb):
    card = _card(("john-doe", "John Doe"), ("khaos-williams", "Khaos Williams"))
    counts, conn, requested = run(
        _upcoming("Roberto Soldić"),
        {f"event/{EVENT}": card, "athlete/john-doe": _athlete_page("John Doe")},
    )
    assert "athlete/john-doe" not in requested
    assert counts["unresolved"] == 1
    assert fakedb.mutating_statements(conn) == []


def test_the_card_linking_his_opponents_page_is_rejected(run, fakedb):
    # The corner reads "Roberto Soldić" but its link leads to the opponent.
    card = _card(("khaos-williams", "Roberto Soldić"), ("khaos-williams", "Khaos Williams"))
    counts, conn, _ = run(
        _upcoming("Roberto Soldić"),
        {f"event/{EVENT}": card, "athlete/khaos-williams": KHAOS_PAGE},
    )
    _assert_nothing_written(fakedb, counts, conn)


@pytest.mark.parametrize(
    ("rival", "slug", "hero"),
    [
        ("Khaos Williams", "khaos-williams", None),
        # The opponent's page may show him under another name.
        ("Valesca Machado", "valesca-machado", "Tina Black"),
    ],
)
def test_both_corners_linking_the_same_page_prove_nothing(run, fakedb, rival, slug, hero):
    card = _card((slug, "Roberto Soldić"), (slug, rival))
    counts, conn, _ = run(
        _upcoming("Roberto Soldić"),
        {f"event/{EVENT}": card, f"athlete/{slug}": _athlete_page(hero)},
    )
    _assert_nothing_written(fakedb, counts, conn)


def test_his_own_name_still_counts_when_the_opponents_link_is_the_wrong_one(run):
    card = _card(("roberto-soldic", "Roberto Soldić"), ("roberto-soldic", "Khaos Williams"))
    counts, _, _ = run(
        _upcoming("Roberto Soldić"),
        {f"event/{EVENT}": card, "athlete/roberto-soldic": _athlete_page("Roberto Soldić")},
    )
    assert counts["updated"] == 1


def test_a_card_slug_without_the_stored_card_name_is_not_a_proof(run, fakedb):
    # Nothing to tell whether the corner is still his: only the name decides.
    card = _card(("khaos-williams", "Khaos Williams"), ("x", "X"))
    row = (9137, "Roberto Soldić", EVENT, FMID, "red", None, None)
    counts, conn, _ = run(
        row, {f"event/{EVENT}": card, "athlete/khaos-williams": KHAOS_PAGE}
    )
    _assert_nothing_written(fakedb, counts, conn)


def test_a_nameless_page_on_a_guessed_slug_is_not_a_proof(run, fakedb):
    counts, conn, _ = run(
        _all("Roberto Soldić"), {"athlete/roberto-soldic": _athlete_page(None)}, "all"
    )
    _assert_nothing_written(fakedb, counts, conn)


# ------------------------------------------------------ his page, another name


@pytest.mark.parametrize(
    ("db_name", "slug", "hero"),
    [
        ("Sean O'Malley", "sean-omalley", "Sean O&#039;Malley"),
        ("José Aldo", "jose-aldo", "Jose Aldo"),
        ("Jose Aldo", "jose-aldo", "Jos&eacute; Aldo Junior"),
        ("Khalil Rountree", "khalil-rountree", "Khalil Rountree Jr."),
        ("Jan Blachowicz", "jan-blachowicz", "Jan Błachowicz"),
        ("Ce Liu", "ce-liu", "Liu Ce"),
    ],
)
def test_the_same_person_spelled_differently_is_written(run, db_name, slug, hero):
    counts, _, _ = run(_all(db_name), {f"athlete/{slug}": _athlete_page(hero)}, "all")
    assert (counts["updated"], counts["record_filled"]) == (1, 1)
    assert counts["name_mismatch"] == 0


@pytest.mark.parametrize(
    ("db_name", "slug", "card_name", "hero", "card_match"),
    [
        ("Ce Liu", "liu-ce", "Liu Ce", "Liu Ce", 0),
        ("Cameron Nelson", "cam-nelson", "Cam Nelson", "Cam Nelson", 1),
        # Not a single word in common: only the card can prove it.
        ("Xiao Long", "shiyao-ron", "Xiao Long", "Shiyao Ron", 1),
        # A page without a hero name, reached by the card's own link.
        ("Cameron Nelson", "cam-nelson", "Cam Nelson", None, 1),
    ],
)
def test_the_card_slug_proves_the_page(run, db_name, slug, card_name, hero, card_match):
    card = _card((slug, card_name), ("ding-meng", "Ding Meng"))
    counts, _, _ = run(
        _upcoming(db_name, card_name=card_name),
        {f"event/{EVENT}": card, f"athlete/{slug}": _athlete_page(hero)},
    )
    assert counts["updated"] == 1
    assert counts["name_mismatch"] == 0
    assert counts["card_match"] == card_match


def test_a_page_under_his_nickname_is_written_and_counted(run):
    counts, _, _ = run(
        _all("Valesca Machado", "Tina Black"),
        {"athlete/valesca-machado": _athlete_page("Tina Black")},
        "all",
    )
    assert (counts["updated"], counts["nickname_match"]) == (1, 1)


@pytest.mark.parametrize(
    ("query", "columns"),
    [
        (photos._get_upcoming_gap_fighters, ["AS corner", "AS card_name", "AS nickname"]),
        (photos._get_all_gap_fighters, ["id, name", "AS nickname"]),
    ],
)
def test_the_target_queries_bring_what_the_guard_needs(fakedb, query, columns):
    # In the order the rows are unpacked; a shared nickname arrives as NULL.
    conn = fakedb.Connection(lambda sql, params=None: [])
    assert query(conn) == []
    sql = conn.cursors[0].executed[0][0]
    positions = [sql.index(column) for column in columns]
    assert positions == sorted(positions)
    assert "HAVING count(nickname) > 1" in sql


def test_hero_name_entities_are_decoded_for_every_enricher():
    assert _hero_name_matches("José Aldo", None, "Jos&eacute; Aldo")
    # The nickname path compares for equality, so a stray "039" would break it.
    assert _hero_name_matches("Valesca Machado", "D'Black Tina", "D&#039;Black Tina")


@pytest.mark.parametrize("hero", ["Jon Jones", None], ids=["third-person", "nameless"])
def test_a_card_link_redirected_to_another_page_is_not_a_proof(run, fakedb, hero):
    counts, conn, _ = run(
        _upcoming("Roberto Soldić"),
        {
            f"event/{EVENT}": _card(
                ("roberto-soldic", "Roberto Soldić"), ("khaos-williams", "Khaos Williams")
            ),
            "athlete/jon-jones": _athlete_page(hero),
        },
        redirects={"athlete/roberto-soldic": "athlete/jon-jones"},
    )
    _assert_nothing_written(fakedb, counts, conn)


@pytest.mark.parametrize("ours, hero", [("Bruno Silva", "Silva"), ("Silva", "Bruno Silva")])
def test_one_lone_shared_word_identifies_nobody(ours, hero):
    assert not _hero_name_matches(ours, None, hero)


def test_a_single_word_name_still_matches_itself():
    assert _hero_name_matches("Aoriqileng", None, "AORIQILENG")
