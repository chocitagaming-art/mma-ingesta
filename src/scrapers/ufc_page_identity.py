"""Whose ufc.com athlete page is this? The anti-homonym guard of the enrichers.

A page reached by a slug guessed from the name (or by any link) can belong to
somebody else, so nothing it says is stored until its hero name is checked
against our fighter. It lives here, and not in enrich_fullbody where it was
born, because enrich_photos_ufc needs it too and enrich_fullbody imports that
module: this one imports neither at run time.
"""

from __future__ import annotations

import re
import unicodedata
from html import unescape
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .enrich_photos_ufc import AthleteData


def _unique_nickname_sql(column: str) -> str:
    """SELECT-list expression for the guard's nickname: ``column`` itself, or
    NULL when another fighter carries the same nickname (lower-cased and
    trimmed: the same criterion as the exact-duplicate-name exclusion).

    A shared nickname cannot tell whose page this is ('The Sniper' belongs to 5
    fighters in the DB, 'The Great' to 4), so it never reaches the guard. Shared
    by the ufc.com enrichers. The subquery is uncorrelated, so Postgres
    evaluates it once (hashed SubPlan); ``count(nickname)`` leaves the NULL
    group out of the list.
    """
    return (
        f"CASE WHEN lower(btrim({column})) IN ("
        "SELECT lower(btrim(nickname)) FROM fighters"
        " GROUP BY 1 HAVING count(nickname) > 1"
        f") THEN NULL ELSE {column} END AS nickname"
    )


# Letras con trazo/barra que NFKD NO descompone: sin transliterar, 'Blachowicz'
# no casaba con 'Błachowicz' y el guard descartaba facts/fotos reales. Cubre
# ł/ø/đ/ħ (y mayúsculas); las demás con diacrítico ya las pliega NFKD.
_STROKE_TRANSLIT = str.maketrans(
    {"ł": "l", "Ł": "L", "ø": "o", "Ø": "O", "đ": "d", "Đ": "D", "ħ": "h", "Ħ": "H"}
)


def _normalized_name_tokens(name: str) -> list[str]:
    """Lowercase ASCII word tokens: transliterate stroke letters (ł/ø/đ/ħ) that
    NFKD does not decompose, then NFKD with accents stripped, casefolded,
    whitespace/punctuation collapsed ('José  Aldo Jr.' -> ['jose','aldo','jr']).
    HTML entities are decoded first: the hero name is read off the raw HTML
    ('O&#039;Malley', 'Jos&eacute;')."""
    decomposed = unicodedata.normalize("NFKD", unescape(name).translate(_STROKE_TRANSLIT))
    ascii_name = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.findall(r"[a-z0-9]+", ascii_name.casefold())


def _names_match(db_name: str, page_name: str) -> bool:
    """True when both names are the same person for guard purposes: identical
    after normalization, or every token of the shorter name appears in the
    longer one ('Jose Aldo' vs 'Jose Aldo Junior', 'Weili Zhang' vs
    'Zhang Weili'). Token containment is set-based, so word order never fails
    a legitimate match."""
    ours = _normalized_name_tokens(db_name)
    theirs = _normalized_name_tokens(page_name)
    if not ours or not theirs:
        return False
    if ours == theirs:
        return True
    shorter, longer = (ours, theirs) if len(ours) <= len(theirs) else (theirs, ours)
    return set(shorter) <= set(longer)


# Minimum words for a nickname to count as a page identity (see below).
_MIN_NICKNAME_WORDS = 2


def _nickname_word_count(nickname: str) -> int:
    """Whitespace-separated words that carry at least one name token. Counted on
    the stored nickname, NOT on the normalized tokens: 'D-Rod' normalizes to
    ['d', 'rod'] but is one word, and a punctuation-only chunk is no word."""
    return sum(1 for word in nickname.split() if _normalized_name_tokens(word))


def _hero_name_matches(db_name: str, nickname: str | None, page_name: str) -> bool:
    """True when the hero name a ufc.com page renders identifies this fighter.

    Shared by the ufc.com enrichers (photos, fullbody, athlete_stats, facts) so
    their guards cannot drift apart. Two ways in:

    1. By name: ``_names_match`` (exact or subset containment), unchanged.
    2. By nickname: ufc.com publishes some fighters under their nickname —
       fighters.id=9132 is 'Valesca Machado' in our DB, and her canonical page
       /athlete/valesca-machado renders 'Tina Black' in hero-profile__name.
       The nickname path is deliberately STRICTER than the name path:
         - equality of the normalized token lists (same
           ``_normalized_name_tokens``, same order), never containment. With
           containment a generic nickname would open the door to other people:
           'Black' would accept any '<X> Black' page and 'Tina Black Jr' a
           'Tina Black' one;
         - at least two words (``_nickname_word_count``). A one-word nickname
           ('Bones', 'D-Rod') has the same shape as a mononym hero name, so a
           single matching word is too weak to prove whose page this is;
         - the nickname must be ours alone. Two words are no uniqueness proof
           ('The Sniper' is carried by 5 fighters), so the target queries hand
           over NULL for a nickname another fighter shares
           (``_unique_nickname_sql``) and this path never sees it.
    """
    if _names_match(db_name, page_name):
        return True
    if not nickname:
        return False
    if _nickname_word_count(nickname) < _MIN_NICKNAME_WORDS:
        return False
    return _normalized_name_tokens(nickname) == _normalized_name_tokens(page_name)


def _accepted_by_nickname(db_name: str, page_name: str | None) -> bool:
    """For a page the guard ALREADY accepted: True when only the nickname path
    let it in (it renders a hero name that does not match the DB name). The
    backfills count and log these, since that path is looser than the name one."""
    return page_name is not None and not _names_match(db_name, page_name)


def _page_identity_verified(
    db_name: str, data: AthleteData, ufc_confirmed: bool, *, nickname: str | None
) -> bool:
    """Anti-homonym guard: the resolved page must belong to this DB fighter.

    When the page renders a hero name, it must match the DB name or be exactly
    the fighter's nickname (``_hero_name_matches``; all fighters, confirmed or
    not — the check is free and catches slug redirects). When the page has no
    hero name, only fighters already confirmed on ufc.com (their stored headshot
    came from there) are trusted; the nickname plays no part there.
    enrich_photos_ufc passes its own proof as ``ufc_confirmed``: the slug came
    from the event card and not from guessing.
    """
    if data.page_name is None:
        return ufc_confirmed
    return _hero_name_matches(db_name, nickname, data.page_name)
