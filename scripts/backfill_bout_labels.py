"""Fill UFCStats' bout label on the back catalogue's title / 5-round bouts [e-backfill].

backfill_results stores fights.bout_label (migration 036) as it passes over a
bout, and its daily cron now also comes back for a complete bout missing it,
inside its 60-day window [codex-c6]. The back catalogue stays NULL, and its
--historico mode must NOT ask for labels: with no window it would open every
fight page in the database (~8.800 requests). The owner chose to fill ONLY the
bouts where the label matters — title bouts and 5-round bouts, ~900 requests —
and this is the one explicit, bounded way to do it, by hand:

  - selects fights with bout_label NULL AND (is_title_fight OR scheduled_rounds
    = 5), not cancelled, already fought, newest first. A re-run therefore skips
    what is already filled: resumable, committed bout by bout;
  - a ufcstats-keyed bout costs ONE request: its source_id IS the fight-details
    link. A ufc.com-keyed bout goes through its event page (ufcstats index read
    once, emparejar_en_indice's same-date guard, backfill's _match_fight);
  - UfcStatsClient as always: MMAStatusBot user agent and its pause between
    requests; a challenge it cannot pass stops the run (exit 1);
  - is_title_fight may only RISE, and only for a UFC belt: the BMF and the
    tournament finals stay non-belts [e-title-fix, d-titulo, b-pre2001];
  - --dry-run opens a READ-ONLY session and writes nothing. It still reads the
    pages (that is how it knows the labels) and reports how many bouts the full
    selection holds, how many labels this batch would store and how many title
    flags it would raise, asked with a SELECT [codex-c8].

A page with no label, or a ufc.com bout that cannot be matched, stays NULL and
is selected again next run (counted as sin_rotulo / sin_emparejar). Newest
first, those stuck bouts would head every --limit batch and it would never move
on, so --after starts the next batch right after the last bout of this one
(keyset: event date + fight id), and the report prints it (siguiente_after).
Not an OFFSET: the daily cron may fill a stuck bout between batches, and an
offset would then skip one never tried. A last run with no --limit/--after
retries the stuck ones.

    python -m scripts.backfill_bout_labels --dry-run                          # rehearsal (20)
    python -m scripts.backfill_bout_labels --limit 300                        # one batch
    python -m scripts.backfill_bout_labels --limit 300 --after 2019-03-02:6418 # the next one
    python -m scripts.backfill_bout_labels                                    # the rest
"""

from __future__ import annotations

import argparse
import datetime
import json
import logging
import sys
from collections import Counter
from dataclasses import dataclass
from urllib.parse import urljoin

import psycopg2

from src.scrapers.backfill_results import (
    _get_bouts,
    _match_fight,
    cargar_indice_completo,
    emparejar_en_indice,
)
from src.scrapers.config import get_settings
from src.scrapers.http import UfcStatsChallengeError, UfcStatsClient
from src.scrapers.logging_config import configure_logging
from src.scrapers.parsers.fights import is_ufc_belt_label, parse_bout_label, parse_event_fights
from src.scrapers.repositories.fights import (
    fights_have_bout_label,
    raise_fight_title_flag,
    title_flag_would_rise,
    update_fight_bout_label,
)

LOGGER = logging.getLogger("backfill_bout_labels")

UFCSTATS_BASE_URL = "http://ufcstats.com"

# A bare --dry-run would select the whole scope (~900 bouts) and read every
# page just to rehearse: it gets this batch unless --limit says otherwise.
DRY_RUN_DEFAULT_LIMIT = 20

# The owner's scope [e-backfill]: only where the label tells something.
_WHERE = """
    fi.bout_label IS NULL
    AND (fi.is_title_fight IS TRUE OR fi.scheduled_rounds = 5)
    AND fi.status IS DISTINCT FROM 'cancelled'
    -- fought: same test as backfill_results' label branch [codex-c6]; a past
    -- event can still hold a bout never fought (scheduled, no method)
    AND fi.method IS NOT NULL
    AND e.event_date IS NOT NULL
    AND e.event_date < CURRENT_DATE
"""


def candidates_sql(limit: int | None, after: tuple[str, int] | None = None) -> tuple[str, list]:
    """The batch, newest first. ``after`` = (event date ISO, fight id) of the
    last bout of the previous batch: this one starts right after it in the same
    ORDER BY (keyset), whatever was filled in between."""
    params: list = []
    keyset = ""
    if after is not None:
        keyset = "AND (e.event_date < %s OR (e.event_date = %s AND fi.id > %s))"
        params += [after[0], after[0], after[1]]
    sql = f"""
        SELECT fi.id, fi.event_id, e.name, e.event_date, fi.source, fi.source_id,
               COALESCE(red.name, fi.fighter_red_name) AS red_name_c,
               COALESCE(blue.name, fi.fighter_blue_name) AS blue_name_c
        FROM fights fi
        JOIN events e ON e.id = fi.event_id
        LEFT JOIN fighters red ON red.id = fi.fighter_red_id
        LEFT JOIN fighters blue ON blue.id = fi.fighter_blue_id
        WHERE {_WHERE} {keyset}
        ORDER BY e.event_date DESC, fi.id
    """
    if limit is not None:
        sql += " LIMIT %s"
        params.append(limit)
    return sql, params


def count_sql() -> tuple[str, list]:
    return (
        f"SELECT COUNT(*) FROM fights fi JOIN events e ON e.id = fi.event_id WHERE {_WHERE}",
        [],
    )


@dataclass(frozen=True)
class Candidate:
    fight_id: int
    event_id: int
    event_name: str
    event_date: object
    source: str | None
    source_id: str | None
    red_name: str
    blue_name: str

    def direct_url(self) -> str | None:
        """The fight-details URL when the row already carries it (ufcstats-keyed)."""
        if self.source == "ufcstats" and self.source_id and "/fight-details/" in self.source_id:
            return urljoin(UFCSTATS_BASE_URL, self.source_id)
        return None


class _CountingClient:
    """Counts every request made through the real client (index pages included)."""

    def __init__(self, client, counts: Counter):
        self._client = client
        self._counts = counts

    def fetch(self, url):
        self._counts["peticiones"] += 1
        return self._client.fetch(url)


def _select(connection, sql: str, params: list) -> list:
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        return cursor.fetchall()


def _label_one(connection, fight_id: int, who: str, soup, counts: Counter, dry_run: bool) -> None:
    label = parse_bout_label(soup)
    if label is None:
        counts["sin_rotulo"] += 1
        LOGGER.warning("  %s (fight %s): the page has no label", who, fight_id)
        return
    belt = is_ufc_belt_label(label)
    if dry_run:
        counts["rotulos_a_guardar"] += 1
        if belt and title_flag_would_rise(connection, fight_id):
            counts["titulos_a_subir"] += 1
            LOGGER.info("  %s (fight %s) -> %r: would raise the title flag", who, fight_id, label)
        return
    if update_fight_bout_label(connection, fight_id, label):
        counts["rotulos_guardados"] += 1
    if belt and raise_fight_title_flag(connection, fight_id):
        counts["titulos_subidos"] += 1
        LOGGER.info("  %s (fight %s) -> %r: title flag raised", who, fight_id, label)


def _end_transaction(connection, dry_run: bool) -> None:
    """Close the transaction after every bout: commit what was written (a cut
    run keeps it), or, on a dry-run, end the read-only one. Never left open
    across the pauses between requests: Neon kills a session idle in a
    transaction for 5 minutes."""
    if dry_run:
        connection.rollback()
    else:
        connection.commit()


def _label_and_close(connection, fight_id: int, who: str, soup, counts: Counter, dry_run: bool) -> None:
    """Label one bout and close its transaction; only then does it count. If
    the title UPDATE or the COMMIT fails, the bout is rolled back by the caller
    and the report must not say its label was stored."""
    pending: Counter = Counter()
    _label_one(connection, fight_id, who, soup, pending, dry_run)
    _end_transaction(connection, dry_run)
    counts.update(pending)


def _fetch_and_label(connection, http, fight_id: int, who: str, url: str, counts: Counter, dry_run: bool) -> None:
    """One bout, on its own: a bad page or a failed write is rolled back and
    counted, and the batch goes on. Only a UFCStats challenge stops the run."""
    try:
        _label_and_close(connection, fight_id, who, http.fetch(url).soup, counts, dry_run)
    except UfcStatsChallengeError:
        _safe_rollback(connection)
        raise
    except Exception as exc:  # noqa: BLE001 - one bad page never stops the batch
        _safe_rollback(connection)
        counts["errores"] += 1
        LOGGER.exception("Fight %s failed: %s", fight_id, exc)


def _safe_rollback(connection) -> None:
    try:
        connection.rollback()
    except psycopg2.Error as exc:  # pragma: no cover - best effort
        LOGGER.warning("Rollback failed (%s)", exc)


def run(
    connection, client, settings, dry_run: bool, limit: int | None,
    after: tuple[str, int] | None = None,
) -> Counter:
    counts: Counter = Counter()
    if not fights_have_bout_label(connection):
        counts["sin_columna"] = 1
        LOGGER.error("fights.bout_label does not exist: apply migration 036 first")
        return counts
    counts["candidatos_total"] = int(_select(connection, *count_sql())[0][0])
    candidates = [
        Candidate(*row) for row in _select(connection, *candidates_sql(limit, after))
    ]
    counts["combates_en_tanda"] = len(candidates)
    connection.rollback()  # only reads so far: no transaction across the requests
    LOGGER.info(
        "Bouts still without label (title or 5 rounds): %d; this batch: %d",
        counts["candidatos_total"], len(candidates),
    )
    http = _CountingClient(client, counts)

    by_event: dict[tuple, list[Candidate]] = {}
    for cand in candidates:
        url = cand.direct_url()
        if url is None:
            by_event.setdefault((cand.event_id, cand.event_name, cand.event_date), []).append(cand)
            continue
        who = f"{cand.red_name} vs {cand.blue_name}"
        _fetch_and_label(connection, http, cand.fight_id, who, url, counts, dry_run)

    if not by_event:
        return _tally_batch(counts, candidates)
    # ufc.com-keyed bouts carry no ufcstats link: their event page is needed,
    # found on the completed index read ONCE down to the oldest one.
    index = cargar_indice_completo(http, settings, min(key[2] for key in by_event))
    for (event_id, name, event_date), cands in by_event.items():
        detail_url = emparejar_en_indice(name, event_date, index)
        if detail_url is None:
            counts["sin_emparejar"] += len(cands)
            LOGGER.info("No ufcstats event for %r (%s)", name, event_date)
            continue
        try:
            fights = parse_event_fights(http.fetch(detail_url).soup, settings)
            wanted = {c.fight_id for c in cands}
            matched = []
            for bout in (b for b in _get_bouts(connection, event_id) if b.id in wanted):
                fight = _match_fight(bout, fights)
                if fight is None:
                    counts["sin_emparejar"] += 1
                    LOGGER.info("  no ufcstats fight for %s vs %s", bout.red_name, bout.blue_name)
                    continue
                matched.append((bout, fight))
        except UfcStatsChallengeError:
            _safe_rollback(connection)
            raise
        except Exception as exc:  # noqa: BLE001 - keep going to the next event
            _safe_rollback(connection)
            counts["errores"] += 1
            LOGGER.exception("Event %r failed: %s", name, exc)
            continue
        # One bout failing never drops the rest of its event.
        for bout, fight in matched:
            who = f"{bout.red_name} vs {bout.blue_name}"
            _fetch_and_label(connection, http, bout.id, who, fight.detail_url, counts, dry_run)
    return _tally_batch(counts, candidates)


def _tally_batch(counts: Counter, candidates: list[Candidate]) -> Counter:
    """What this batch left NULL (siguen_sin_rotulo) is still at the top of
    the selection: the next batch starts after this one's last bout
    (siguiente_after, keyset), so it never re-asks those pages and never skips
    one that was not tried, even if the cron filled some in between. A last run
    with no --limit/--after retries them."""
    counts["siguen_sin_rotulo"] = counts["combates_en_tanda"] - counts["rotulos_guardados"]
    if candidates:
        last = candidates[-1]
        counts["siguiente_after"] = f"{last.event_date}:{last.fight_id}"
    return counts


def parse_after(text: str) -> tuple[str, int]:
    """--after 'YYYY-MM-DD:ID' -> ('YYYY-MM-DD', ID), validated."""
    day, _, fight_id = text.rpartition(":")
    try:
        return datetime.date.fromisoformat(day).isoformat(), int(fight_id)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected YYYY-MM-DD:ID, got {text!r}") from exc


def _open_connection(dsn: str, readonly: bool):
    """A dry-run session is READ-ONLY: Postgres itself rejects any write."""
    connection = psycopg2.connect(dsn)
    connection.set_session(readonly=readonly)
    return connection


KEYS = [
    "candidatos_total", "combates_en_tanda", "peticiones",
    "rotulos_a_guardar", "titulos_a_subir",
    "rotulos_guardados", "titulos_subidos",
    "sin_rotulo", "sin_emparejar", "errores", "sin_columna",
    "siguen_sin_rotulo", "siguiente_after",
]


def main() -> None:
    configure_logging()
    parser = argparse.ArgumentParser(
        description="Fill fights.bout_label from UFCStats on title / 5-round bouts only."
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Read-only session: read the pages, write nothing, report what it would do.",
    )
    parser.add_argument(
        "--limit", type=int, default=None,
        help=(
            "At most this many bouts this run (newest first). Re-runs resume. "
            f"A --dry-run without it reads {DRY_RUN_DEFAULT_LIMIT}."
        ),
    )
    parser.add_argument(
        "--after", type=parse_after, default=None, metavar="YYYY-MM-DD:ID",
        help="Start right after this bout (the previous batch's siguiente_after).",
    )
    args = parser.parse_args()
    if args.dry_run and args.limit is None:
        args.limit = DRY_RUN_DEFAULT_LIMIT
        print(f"Ensayo sin --limit: solo los {DRY_RUN_DEFAULT_LIMIT} primeros (pon --limit para mas).")
    settings = get_settings()
    connection = _open_connection(settings.database_url, readonly=args.dry_run)
    try:
        counts = run(
            connection, UfcStatsClient(settings), settings,
            dry_run=args.dry_run, limit=args.limit, after=args.after,
        )
    except UfcStatsChallengeError as exc:
        LOGGER.error("UFCStats blocked the run: %s", exc)
        print(f"UFCStats ha bloqueado la pasada; lo hecho hasta aqui queda guardado. {exc}")
        sys.exit(1)
    finally:
        connection.close()
    print(json.dumps({k: counts.get(k, 0) for k in KEYS}, indent=2))
    if args.dry_run:
        print("Ensayo: no se ha escrito nada. Sin --dry-run guarda los rotulos.")
    elif args.limit is not None and counts.get("siguiente_after"):
        print(
            f"{counts.get('siguen_sin_rotulo', 0)} combates de esta tanda siguen sin rotulo. "
            f"Siguiente tanda: --limit {args.limit} --after {counts['siguiente_after']}"
        )
    if counts.get("sin_columna"):
        sys.exit(1)
    if counts.get("errores"):
        # Not green: what failed stays NULL and is selected again next run.
        print(f"{counts['errores']} errores: mira el log. Lo que fallo sigue sin rotulo.")
        sys.exit(1)


if __name__ == "__main__":
    main()
