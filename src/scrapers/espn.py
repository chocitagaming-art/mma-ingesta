from __future__ import annotations

import argparse
import json
import logging
import re
import time
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime
from difflib import get_close_matches
from typing import Any, Callable

import requests

from .config import get_settings
from .db import connect
from .logging_config import configure_logging
# El índice "normalizado" del matcher usa la forma que PLIEGA acentos
# (fold = strip_accents + normalize_name): ESPN escribe "Adrian Yañez" /
# "Viviane Araújo" y la BD guarda la forma plana. Sin plegar, un solo acento
# (ñ, á) baja el ratio de un apellido corto por debajo del 0.92 y la pelea
# quedaba SIN emparejar — el caso real de UFC 329 (fight 12845, 13/14).
from .matching import IDENTITY_THRESHOLD, fold as _normalize_name, ratio
from .models import FighterRecord
from .repositories.fighters import FighterMatchRecord, get_all_fighters, update_fighter_enrichment, upsert_fighter


LOGGER = logging.getLogger(__name__)
ESPN_SOURCE = "espn"
ESPN_ATHLETES_URL = "https://sports.core.api.espn.com/v2/sports/mma/leagues/ufc/athletes"
ESPN_REQUEST_DELAY_SECONDS = 0.3
ESPN_PAGE_SIZE = 100
# Identity matching: a false positive welds the wrong fighter's data, so keep the
# strict cutoff. See src/scrapers/matching.py for the threshold policy.
FUZZY_MATCH_THRESHOLD = IDENTITY_THRESHOLD


def build_espn_session() -> requests.Session:
    """Sesión para las APIs de ESPN. NO manda User-Agent propio, y eso es el punto.

    El 8-ago-2026 `site.api.espn.com` empezó a responder 403 a CUALQUIER
    User-Agent propio. El bucle del directo lleva ese host, así que la velada de
    esa noche se estaba perdiendo entera: 12 runs seguidos de `live-results` en
    rojo desde la 01:50Z, y `live-event-loop.yml` corre el MISMO módulo.

    Medido, no supuesto — alternando UA contra el mismo endpoint con 3 s de
    pausa, para descartar rate-limiting:

        mma-ingesta/1.0 (+https://espn.com)  -> 403   403
        MMAStatusBot/1.0 (+https://mmastatus.app) -> 403  (6-dic-2026)
        python-requests/2.34.2               -> 200   200
        sin cabecera User-Agent              -> 200

    No es la IP de GitHub (falla igual desde una IP doméstica) y no es el
    fingerprint TLS/JA3 (`curl` con su UA por defecto pasa y con uno propio no:
    mismo cliente, mismo JA3, distinto resultado). Es el header, y sólo el
    header. Por eso aquí NO se pone un UA de navegador: también da 403 —
    lo que ESPN acepta es el UA del cliente HTTP, no uno inventado.

    Vive en UNA función porque el fallo venía de tener SEIS copias del mismo
    `headers.update`: al bloquearse el host había que acordarse de las seis.
    Los otros dos hosts (`sports.core.api`, `site.web.api`) responden 200 con y
    sin UA — medido el mismo día—, así que unificar no les cambia nada hoy y
    les cubre el día que ESPN extienda el bloqueo.

    Por eso ESPN es la ÚNICA excepción a la regla del dueño [d-ua] de
    presentarse como MMAStatusBot: el scoreboard le da 403 (medido el
    6-dic-2026, el mismo día que el resto de fuentes le daba 200). Mandar el
    UA del propio cliente HTTP no suplanta a nadie; solo no es el nuestro.
    """
    session = requests.Session()
    session.headers.update({"Accept": "application/json"})
    return session


@dataclass(frozen=True)
class EspnAthlete:
    athlete_id: str
    full_name: str
    nickname: str | None
    nationality: str | None
    birth_date: date | None
    height_cm: float | None
    reach_cm: float | None
    weight_grams: int | None
    stance: str | None
    headshot_url: str | None


def scrape_and_enrich(max_pages: int | None = None) -> Counter:
    settings = get_settings()
    counts: Counter = Counter()
    session = build_espn_session()
    with connect(settings.database_url) as connection:
        fighters = get_all_fighters(connection)
        exact_name_index = _build_exact_name_index(fighters)
        normalized_name_index = _build_normalized_name_index(fighters)
        total_pages = _get_total_pages(session)
        if max_pages is not None:
            total_pages = min(total_pages, max_pages)
        LOGGER.info("Fetching ESPN UFC athletes across %s pages", total_pages)
        for page_number in range(1, total_pages + 1):
            athlete_refs = _fetch_athlete_refs(session, page_number)
            counts["pages"] += 1
            counts["athlete_refs"] += len(athlete_refs)
            for athlete_ref in athlete_refs:
                try:
                    athlete = _fetch_athlete(session, athlete_ref)
                    counts["athletes_fetched"] += 1
                    matched_fighter = _match_fighter(athlete.full_name, exact_name_index, normalized_name_index)
                    if matched_fighter is None:
                        fighter_id = upsert_fighter(connection, _to_fighter_record(athlete))
                        connection.commit()
                        counts["inserted"] += 1
                        new_match = FighterMatchRecord(
                            id=fighter_id,
                            name=athlete.full_name,
                            nickname=athlete.nickname,
                            nationality=athlete.nationality,
                            birth_date=athlete.birth_date,
                            height_cm=athlete.height_cm,
                            reach_cm=athlete.reach_cm,
                            weight_grams=athlete.weight_grams,
                            stance=athlete.stance,
                        )
                        _index_fighter(new_match, exact_name_index, normalized_name_index)
                    else:
                        counts["matched"] += 1
                        updated = update_fighter_enrichment(
                            connection,
                            matched_fighter.id,
                            nickname=athlete.nickname,
                            headshot_url=athlete.headshot_url,
                            nationality=athlete.nationality,
                            birth_date=athlete.birth_date,
                            height_cm=athlete.height_cm,
                            reach_cm=athlete.reach_cm,
                            weight_grams=athlete.weight_grams,
                            stance=athlete.stance,
                        )
                        connection.commit()
                        if updated:
                            counts["updated"] += 1
                    if _is_missing_core_data(athlete):
                        counts["espn_missing_core_data"] += 1
                    time.sleep(ESPN_REQUEST_DELAY_SECONDS)
                except Exception as exc:
                    connection.rollback()
                    counts["errors"] += 1
                    LOGGER.exception("Failed to process ESPN athlete ref %s: %s", athlete_ref, exc)
        counts["still_missing_data"] = _count_fighters_still_missing(connection)
    return counts


def _get_total_pages(session: requests.Session) -> int:
    payload = _get_json(session, ESPN_ATHLETES_URL, {"limit": ESPN_PAGE_SIZE, "page": 1})
    total_count = int(payload["count"])
    return (total_count + ESPN_PAGE_SIZE - 1) // ESPN_PAGE_SIZE


def _fetch_athlete_refs(session: requests.Session, page_number: int) -> list[str]:
    payload = _get_json(session, ESPN_ATHLETES_URL, {"limit": ESPN_PAGE_SIZE, "page": page_number})
    return [item["$ref"] for item in payload.get("items", []) if item.get("$ref")]


def _fetch_athlete(session: requests.Session, athlete_ref: str) -> EspnAthlete:
    payload = _get_json(session, athlete_ref)
    return EspnAthlete(
        athlete_id=str(payload["id"]),
        full_name=(payload.get("fullName") or payload.get("displayName") or "").strip(),
        nickname=_clean_text(payload.get("nickname")),
        nationality=_clean_text(payload.get("citizenship")),
        birth_date=_parse_birth_date(payload.get("dateOfBirth")),
        height_cm=_inches_to_cm(payload.get("height")),
        reach_cm=_inches_to_cm(payload.get("reach")),
        weight_grams=_pounds_to_grams(payload.get("weight")),
        stance=_nested_text(payload.get("stance")),
        headshot_url=_extract_headshot_url(payload),
    )


def _get_json(session: requests.Session, url: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    response = session.get(url, params=params, timeout=30)
    response.raise_for_status()
    return response.json()


def _build_name_index(
    fighters: list[FighterMatchRecord],
    key_func: Callable[[str], str],
) -> dict[str, FighterMatchRecord | None]:
    """Index fighters by ``key_func(name)``, neutralising homonym collisions.

    When two *distinct* fighters produce the same key (homonyms), a plain dict
    comprehension silently keeps whichever one is processed last and welds ESPN
    data onto the wrong fighter. Instead we mark the colliding key as ambiguous
    by storing ``None`` (a tombstone) so the name falls through to "no match".

    The tombstone is kept in the dict on purpose: a later live insertion via
    :func:`_add_to_index` checks ``key in index`` and refuses to resurrect an
    ambiguous key (popping it would let it be re-added by a homonym).
    """
    index: dict[str, FighterMatchRecord | None] = {}
    for fighter in fighters:
        if not fighter.name:
            continue
        key = key_func(fighter.name)
        if not key:
            continue
        if key in index:
            existing = index[key]
            if existing is None:
                continue  # already burned as ambiguous
            if existing.id != fighter.id:
                index[key] = None  # burn the homonym key
                LOGGER.warning(
                    "Ambiguous fighter name key %r maps to multiple fighters; skipping match",
                    key,
                )
            # same fighter id -> already indexed, nothing to do
        else:
            index[key] = fighter
    return index


def _build_exact_name_index(fighters: list[FighterMatchRecord]) -> dict[str, FighterMatchRecord | None]:
    return _build_name_index(fighters, str.casefold)


def _build_normalized_name_index(fighters: list[FighterMatchRecord]) -> dict[str, FighterMatchRecord | None]:
    return _build_name_index(fighters, _normalize_name)


def _add_to_index(
    index: dict[str, FighterMatchRecord | None],
    key: str,
    fighter: FighterMatchRecord,
) -> None:
    if not key:
        return
    if key in index:
        existing = index[key]
        if existing is None:
            # Key already burned as ambiguous (here or in the static index): do
            # NOT resurrect it, or the homonym would resolve to this writer.
            return
        if existing.id != fighter.id:
            # A freshly inserted fighter collides with an existing name: burn the
            # key so the homonym resolves to neither one instead of the last writer.
            index[key] = None
        # same fighter id -> already indexed, nothing to do
        return
    index[key] = fighter


def _index_fighter(
    fighter: FighterMatchRecord,
    exact_name_index: dict[str, FighterMatchRecord | None],
    normalized_name_index: dict[str, FighterMatchRecord | None],
) -> None:
    _add_to_index(exact_name_index, fighter.name.casefold(), fighter)
    _add_to_index(normalized_name_index, _normalize_name(fighter.name), fighter)


def _match_fighter(
    full_name: str,
    exact_name_index: dict[str, FighterMatchRecord | None],
    normalized_name_index: dict[str, FighterMatchRecord | None],
) -> FighterMatchRecord | None:
    exact_match = exact_name_index.get(full_name.casefold())
    if exact_match is not None:
        return exact_match
    normalized_name = _normalize_name(full_name)
    normalized_match = normalized_name_index.get(normalized_name)
    if normalized_match is not None:
        return normalized_match
    # Sólo claves vivas (no quemadas como ambiguas) para el fuzzy.
    live_keys = [k for k, v in normalized_name_index.items() if v is not None]
    candidates = get_close_matches(normalized_name, live_keys, n=1, cutoff=FUZZY_MATCH_THRESHOLD)
    if not candidates:
        return None
    candidate_name = candidates[0]
    similarity = ratio(normalized_name, candidate_name)
    if similarity < FUZZY_MATCH_THRESHOLD:
        return None
    return normalized_name_index[candidate_name]


def _parse_birth_date(value: str | None) -> date | None:
    if not value:
        return None
    normalized = value.replace("Z", "+00:00")
    return datetime.fromisoformat(normalized).date()


def _inches_to_cm(value: Any) -> float | None:
    """ESPN sends 0 when it does not KNOW the measurement: that is a hole, not a datum.

    A stored 0.0 reaches the model as a real reach -- `reach_cm_diff` is the 2nd of the
    20 FEATURE_COLUMNS and `features/metrics.py::diff()` only nulls on None/NaN, so a
    0.0 sails through and injects a ~180 cm difference that never happened. Worse, it
    sticks: `update_fighter_enrichment` writes `reach_cm = COALESCE(reach_cm, %s)`, and
    0.0 is not NULL, so no later pass ever overwrites it. Cleaned by hand on 2026-08-22
    (33 reach_cm + 2 height_cm set to NULL)."""
    if value in (None, ""):
        return None
    inches = float(value)
    if inches <= 0:
        return None
    return round(inches * 2.54, 2)


def _pounds_to_grams(value: Any) -> int | None:
    """Same hole as _inches_to_cm: 0 lb is not a weight, it is "no data"."""
    if value in (None, ""):
        return None
    pounds = float(value)
    if pounds <= 0:
        return None
    return int(round(pounds * 453.592))


def _nested_text(value: Any) -> str | None:
    if isinstance(value, dict):
        return _clean_text(value.get("text"))
    return None


_NOPHOTO_RE = re.compile(r"nophoto|silhouette|no-photo", re.IGNORECASE)

# 🪤 A STANCE SHOT IS NOT A HEADSHOT, AND THIS COST US A BROKEN CARD.
# For MMA, `images[]` holds ONLY standing full-body poses, tagged rel
# "leftStance"/"rightStance" and served from /players/stance/{left,right}/.
# Sampled 2026-08-28 across six athletes: every single entry was a stance, none
# was ever a portrait. So falling back to images[0] does not find "another
# headshot" — it stores a 623x1818 full-length figure in the face column, which
# the site then squeezes into a 48px round frame.
# That is exactly what happened to Hector Santiago (fighters.id 9123) on
# 2026-08-27: ESPN had not published his `headshot` yet, the fallback grabbed
# his rightStance, and he was heading into the 29-ago card with a warped
# portrait. ESPN published the real headshot the next day, but nothing would
# have replaced it: every enrichment pass fills gaps with COALESCE and this
# column was no longer empty.
# Match on rel (the semantic field) and keep the path check as a belt-and-braces
# guard for payloads that omit rel.
_STANCE_RE = re.compile(r"stance", re.IGNORECASE)


def _is_stance_image(image: dict[str, Any]) -> bool:
    """True when this `images[]` entry is a standing pose, not a portrait."""
    rels = image.get("rel")
    if isinstance(rels, list) and any(_STANCE_RE.search(str(r)) for r in rels):
        return True
    return bool(_STANCE_RE.search(str(image.get("href") or "")))


def _extract_headshot_url(payload: dict[str, Any]) -> str | None:
    url: str | None = None
    headshot = payload.get("headshot")
    if isinstance(headshot, dict):
        url = _clean_text(headshot.get("href"))
    if url is None:
        images = payload.get("images")
        if isinstance(images, list):
            for image in images:
                if isinstance(image, dict) and not _is_stance_image(image):
                    url = _clean_text(image.get("href"))
                    if url:
                        break
    # ESPN serves a generic "nophoto" silhouette when a real headshot is missing.
    if url and _NOPHOTO_RE.search(url):
        return None
    return url


def _clean_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _to_fighter_record(athlete: EspnAthlete) -> FighterRecord:
    return FighterRecord(
        name=athlete.full_name,
        nickname=athlete.nickname,
        headshot_url=athlete.headshot_url,
        nationality=athlete.nationality,
        birth_date=athlete.birth_date,
        height_cm=athlete.height_cm,
        reach_cm=athlete.reach_cm,
        stance=athlete.stance,
        weight_grams=athlete.weight_grams,
        wins=0,
        losses=0,
        draws=0,
        source=ESPN_SOURCE,
        source_id=athlete.athlete_id,
    )


def _is_missing_core_data(athlete: EspnAthlete) -> bool:
    return any(
        value is None
        for value in (
            athlete.nationality,
            athlete.birth_date,
            athlete.height_cm,
            athlete.reach_cm,
            athlete.weight_grams,
        )
    )


def _count_fighters_still_missing(connection) -> int:
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT COUNT(*)
            FROM fighters
            WHERE NULLIF(nationality, '') IS NULL
               OR birth_date IS NULL
               OR height_cm IS NULL
               OR reach_cm IS NULL
               OR weight_grams IS NULL
            """
        )
        row = cursor.fetchone()
        return int(row[0]) if row else 0


def _build_summary(counts: Counter) -> str:
    return json.dumps(
        {
            "pages": counts["pages"],
            "athlete_refs": counts["athlete_refs"],
            "athletes_fetched": counts["athletes_fetched"],
            "matched": counts["matched"],
            "updated": counts["updated"],
            "inserted": counts["inserted"],
            "still_missing_data": counts["still_missing_data"],
            "errors": counts["errors"],
            "espn_missing_core_data": counts["espn_missing_core_data"],
        },
        indent=2,
        sort_keys=True,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Enrich fighters from ESPN UFC athlete data.")
    parser.add_argument("--max-pages", type=int, default=None, help="Limit ESPN pagination for testing.")
    args = parser.parse_args()
    configure_logging()
    counts = scrape_and_enrich(max_pages=args.max_pages)
    print(_build_summary(counts))


if __name__ == "__main__":
    main()