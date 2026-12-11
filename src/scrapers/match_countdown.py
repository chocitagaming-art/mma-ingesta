"""Match each upcoming event to its official UFC "Countdown" (Full Episode) and
store the YouTube id and title (migration 038).

The Countdown is the first video of fight week: UFC uploads "UFC <N> Countdown -
Full Episode" to its official channel the Sunday before the card. MEASURED on
11-dic-2026 over the ~4,000 latest uploads of the channel (Jan-Dec 2026, the
playlistItems + videos.list API): 23 titles say "countdown", and

  - the 9 Full Episodes of the numbered cards 325-335 were ALL published
    exactly 6 days before the card, and last 23-49 minutes;
  - the same day, the same channel uploads PIECES of it ("UFC 335 Countdown -
    Oliveira vs Lopes", 14-28 min), and they come AHEAD of the Full Episode in
    the uploads list. A piece is a fine video, but the column is first-writer-
    wins: a piece written first would lock the Full Episode out for good. So
    only a Full Episode is written; with pieces only, the card stays NULL (the
    operator can set one with fijar_videos_evento --countdown);
  - UFC 329 (White House) only had a 61 s promo short and UFC 334 only a piece:
    both correctly get nothing;
  - the Korean re-uploads ("UFC 326 카운트다운 | ... #UFCCountdown") carry
    hashtags and no "countdown" word: out;
  - zero Fight Night Countdowns in the period.

NUMBERED CARDS ONLY (Codex review of 11-dic-2026). A Fight Night Countdown
would be titled "UFC Vegas Countdown", which does not say WHICH card: with two
APEX cards a week apart, an early upload for the second lands in the window of
the first; with two the same day, it fits both. Until a Fight Night can be
identified beyond doubt, the cron skips them (and says so in the log) and the
operator sets them with fijar_videos_evento --countdown. The city/brand path
of _belongs_to stays, but only to VETO: a video that fits a neighbor Fight
Night is no one's.

WHY THE API IS NOT OPTIONAL HERE. The RSS feed only carries the ~15 latest
uploads, and the channel uploads ~15 a day: a video published 6 days before the
card is long gone from the RSS by the time anyone looks (on 11-dic the UFC 335
Countdown of 6-dic was already out of it). With a YOUTUBE_API_KEY this pages the
uploads playlist (playlistItems, 1 quota unit per 50 videos) back to the oldest
window it needs. Without a key nothing is written (guard 6), so main() does not
even ask YouTube. Nor does it while no numbered card's window has opened yet.

MATCH GUARD (conservative, same spirit as match_faceoffs.match_event) — a video
is accepted only when ALL hold on the accent-stripped, casefolded title:
  0. the card is numbered ("UFC <N>" in its name);
  1. the word "countdown" AND "full episode";
  2. none of the excluded words: '#' (hashtag shorts), trailer, teaser, promo,
     shorts, preview, and the other sports of the same channel (boxing, zuffa,
     bjj);
  3. the word "ufc" with no hashtag glued to it (keeps Zuffa Boxing out);
  4. numbered card: its "ufc <N>" with a REAL separator ("#ufc335" and
     "UFC335" do not PROVE it: the hashtag gap that cost the 1090 its careo,
     see match_faceoffs._TITLE_NUM_TEMPLATE), and no other "ufc <M>" in ANY
     form: a glued "UFC336" still names another card and vetoes (ufc_numbers).
     Fight Night (veto only, see above): a place or brand token of the event,
     and NO "ufc <N>" at all, glued or not (that is another card's Countdown,
     even in the same city);
  5. published within [event_date - 9 d, event_date - 3 d]: measured 6 days
     before in 9 of 9, so 3 days of margin each side. NO WIDER: the window is
     7 days on purpose, so two cards a week apart (the APEX, Saturday after
     Saturday, both 'vegas') never share a day of it. The old [-14, +1] (15
     days) let card A's Countdown land on card B the day A stopped being a
     target (review of 11-dic);
  6. a VERIFIED duration (videos.list) of at least
     COUNTDOWN_MIN_DURATION_SECONDS (10 min; a Full Episode is never under 23).
     Unlike the careo, this guard is CLOSED: no duration, no write. A wrong
     video written first locks the right one out for good, and a Countdown
     that waits for the next run costs nothing. Durations are asked only for
     the Full Episodes that pass guards 0-5 for some card.
Two DISTINCT Full Episodes for one card -> none, with a WARNING. Cross-card,
in run(): a video that ALSO passes the guard of another card goes to neither,
and that other card counts even when it is no longer a target (already filled,
or past): get_neighbor_events reads every card whose window can overlap a
target's. A video another card already holds is not a candidate at all. And
the unique index of migration 039 makes it a database rule: a UniqueViolation
skips that card (rollback) and the run goes on.
Better to miss than to mis-attribute: an unmatched card stays NULL and retries
on the next run (refresh-countdown.yml, twice a day).

Usage:
    python -m src.scrapers.match_countdown            # dry-run: report, no writes
    python -m src.scrapers.match_countdown --apply    # persist matches
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
from collections import Counter
from datetime import date, timedelta

import psycopg2
import psycopg2.errors
import requests

from .config import get_settings
from .db import connect
from .logging_config import configure_logging
from .match_faceoffs import (
    _UPLOADS_MAX_PAGES,
    FeedVideo,
    TargetEvent,
    _merge_feeds,
    _name_tokens,
    _norm,
    _place_tokens,
    _title_has_place_token,
    fetch_channel_feed,
    fetch_channel_uploads,
    fetch_video_durations,
)
from .repositories.events import set_event_countdown_video
from .ufc_numbers import all_numbers, event_number, separated_numbers

LOGGER = logging.getLogger(__name__)

_COUNTDOWN_RE = re.compile(r"\bcountdown\b")
_FULL_EPISODE_RE = re.compile(r"\bfull\s+episode\b")
_EXCLUDE_RE = re.compile(
    r"#|\btrailers?\b|\bteasers?\b|\bpromos?\b|\bshorts?\b|\bpreview\b"
    r"|\bboxing\b|\bzuffa\b|\bbjj\b"
)
_UFC_WORD_RE = re.compile(r"(?<!#)\bufc\b")

# A Full Episode lasts 23-49 min (measured: 9 of 9, the shortest 1,421 s).
# NOT the careo's 75 s (MIN_DURATION_SECONDS, the web's Short threshold): a
# 90 s clip passed it, and once written it locks the real one out for good
# (Codex review of 11-dic). 10 min keeps more than 2x margin below the shortest.
COUNTDOWN_MIN_DURATION_SECONDS = 600

# The window, in days before the card: [event_date - 9, event_date - 3].
_DAYS_BEFORE = 9
_DAYS_BEFORE_MIN = 3
# Two cards whose windows can share a day are at most this far apart.
_NEIGHBOR_SPAN = _DAYS_BEFORE - _DAYS_BEFORE_MIN
# Target cards: from yesterday to two weeks ahead (get_target_events).
_TARGET_DAYS_PAST = 1
_TARGET_DAYS_AHEAD = 14

REPORT_KEYS = (
    "targets",
    "fight_night",
    "matched",
    "ambiguous",
    "no_match",
    "conflict",
    "written",
)


def _today() -> date:
    """Today, for the window check in main(). A function so tests can fix it
    (CURRENT_DATE in the queries is the database's; both are UTC in CI)."""
    return date.today()


def _is_numbered(event: TargetEvent) -> bool:
    return event_number(event.name) is not None


def _countdown_title(title_n: str) -> bool:
    """Has the word countdown and none of the excluded words."""
    return bool(_COUNTDOWN_RE.search(title_n)) and not _EXCLUDE_RE.search(title_n)


def countdown_candidate_ids(
    videos: list[FeedVideo] | None, events: list[TargetEvent]
) -> list[str]:
    """Ids worth a videos.list lookup: only the Full Episodes that pass guards
    1-5 of at least one of these (numbered) cards. Pieces, other cards'
    episodes and titles outside every window are never asked (Codex review of
    11-dic): one id per card, one batch, 1 unit."""
    ids = [
        video.video_id
        for video in videos or []
        if any(_full_episode_of(event, video) for event in events)
    ]
    return list(dict.fromkeys(ids))


def _belongs_to(event: TargetEvent, title_n: str) -> bool:
    """Guards 3 and 4 of the module docstring: is this title about THIS card.

    Numbered card N: "ufc N" with a real separator, and no OTHER number in
    any form ("UFC336" glued still names another card: veto). Fight Night: a
    place or brand token and no number at all, glued or not."""
    if not _UFC_WORD_RE.search(title_n):
        return False
    number = event_number(event.name)
    if number is not None:
        return number in separated_numbers(title_n) and all_numbers(title_n) == {
            number
        }
    if all_numbers(title_n):
        return False
    return _title_has_place_token(
        title_n, _place_tokens(event.location)
    ) or _title_has_place_token(title_n, _name_tokens(event.name))


def _in_window(event: TargetEvent, video: FeedVideo) -> bool:
    """Guard 5: published within [event_date - 9 d, event_date - 3 d]."""
    if event.event_date is None:
        return False
    lo = event.event_date - timedelta(days=_DAYS_BEFORE)
    hi = event.event_date - timedelta(days=_DAYS_BEFORE_MIN)
    return lo <= video.published <= hi


def _full_episode_of(event: TargetEvent, video: FeedVideo) -> bool:
    """Would this video be a Full Episode candidate of this card (guards 1-5;
    the duration is the video's own and does not depend on the card)."""
    if not _in_window(event, video):
        return False
    title_n = _norm(video.title)
    return (
        _countdown_title(title_n)
        and bool(_FULL_EPISODE_RE.search(title_n))
        and _belongs_to(event, title_n)
    )


def match_countdown(
    event: TargetEvent,
    videos: list[FeedVideo],
    durations: dict[str, int] | None = None,
) -> FeedVideo | None:
    """The card's official Countdown Full Episode, or None. See the module
    docstring for the guards; two distinct Full Episodes -> None.

    Numbered cards only (guard 0): a Fight Night gets None, always."""
    if event.event_date is None or not _is_numbered(event):
        return None

    candidates: dict[str, FeedVideo] = {}
    pieces = 0
    for video in videos:
        if video.video_id in candidates:
            continue
        if not _in_window(event, video):
            continue
        title_n = _norm(video.title)
        if not _countdown_title(title_n) or not _belongs_to(event, title_n):
            continue
        if not _FULL_EPISODE_RE.search(title_n):
            pieces += 1
            continue
        seconds = (durations or {}).get(video.video_id)
        if seconds is None:
            LOGGER.info(
                "Countdown %s %r sin duracion verificada: no se escribe "
                "(el automatico la exige).",
                video.video_id, video.title,
            )
            continue
        if seconds < COUNTDOWN_MIN_DURATION_SECONDS:
            LOGGER.info(
                "Countdown descartado %s %r: %ds < %ds (no es un episodio "
                "completo).",
                video.video_id, video.title, seconds,
                COUNTDOWN_MIN_DURATION_SECONDS,
            )
            continue
        candidates[video.video_id] = video

    if len(candidates) > 1:
        LOGGER.warning(
            "Countdown ambiguo para el evento %d %r: %d episodios completos (%s). "
            "No se escribe ninguno; se fija a mano con fijar_videos_evento "
            "--countdown.",
            event.id, event.name, len(candidates), ", ".join(candidates),
        )
        return None
    if not candidates and pieces:
        LOGGER.info(
            "Evento %d %r: %d pieza(s) del Countdown pero ningun Full Episode; "
            "no se escribe una pieza (bloquearia el completo).",
            event.id, event.name, pieces,
        )
    return next(iter(candidates.values()), None)


def get_target_events(connection) -> list[TargetEvent]:
    """Cards from yesterday to two weeks ahead whose Countdown is still NULL.

    No status filter: on the card's own day it may already say 'completed'
    and the Countdown is still the right video for its page (one set late
    by hand, say). Older cards are never chased."""
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT id, name, location, event_date
            FROM events
            WHERE event_date IS NOT NULL
              AND event_date BETWEEN CURRENT_DATE - 1 AND CURRENT_DATE + 14
              AND countdown_video_id IS NULL
            ORDER BY event_date ASC
            """
        )
        return [
            TargetEvent(int(r[0]), str(r[1]), r[2], r[3]) for r in cursor.fetchall()
        ]


def get_neighbor_events(connection) -> list[tuple[TargetEvent, str | None]]:
    """EVERY card whose window can share a day with a target's, with the
    Countdown it already holds: any status, filled or not. A card that is no
    longer a target (filled, or already past) still owns the videos of its
    own window, and nobody else may take them. The targets' range widened by
    _NEIGHBOR_SPAN each side (same idea as get_weighin_neighbor_events)."""
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT id, name, location, event_date, countdown_video_id
            FROM events
            WHERE event_date IS NOT NULL
              AND event_date BETWEEN CURRENT_DATE - %s AND CURRENT_DATE + %s
            ORDER BY event_date ASC
            """,
            (
                _TARGET_DAYS_PAST + _NEIGHBOR_SPAN,
                _TARGET_DAYS_AHEAD + _NEIGHBOR_SPAN,
            ),
        )
        return [
            (TargetEvent(int(r[0]), str(r[1]), r[2], r[3]), r[4])
            for r in cursor.fetchall()
        ]


def run(
    connection,
    *,
    apply: bool,
    videos: list[FeedVideo],
    durations: dict[str, int] | None = None,
    events: list[TargetEvent] | None = None,
    neighbors: list[tuple[TargetEvent, str | None]] | None = None,
) -> Counter:
    """Match every target card and (with ``apply``) write, one commit each.

    Cross-card guards, on top of match_countdown (review of 11-dic: two APEX
    Fight Nights a week apart, and the Countdown of the first ended up on the
    second the day the first stopped being a target):
      - a video another card already holds is never a candidate;
      - a video that also passes the guard of ANOTHER known card (target or
        neighbor: filled, or past) is no one's.
    And the UPDATE itself refuses an id another row already holds."""
    counts: Counter = Counter()
    if events is None:
        events = get_target_events(connection)
    if neighbors is None:
        neighbors = get_neighbor_events(connection)
    counts["targets"] = len(events)

    claimed = {vid for _, vid in neighbors if vid}
    known = {ev.id: ev for ev, _ in neighbors}
    known.update({ev.id: ev for ev in events})
    pool = [v for v in videos if v.video_id not in claimed]

    for event in events:
        if not _is_numbered(event):
            counts["fight_night"] += 1
            LOGGER.info(
                "Evento %d %r: Fight Night. El automatico solo rellena las "
                "numeradas («UFC <N>»): «UFC Vegas Countdown» no dice de que "
                "velada es. Se fija a mano con fijar_videos_evento --countdown.",
                event.id, event.name,
            )
            continue
        others = [ev for ev in known.values() if ev.id != event.id]
        usable: list[FeedVideo] = []
        shared = 0
        for video in pool:
            if _full_episode_of(event, video):
                rivals = [o for o in others if _full_episode_of(o, video)]
                if rivals:
                    LOGGER.warning(
                        "Countdown %s %r casa tambien con %s; no se escribe "
                        "en el evento %d %r.",
                        video.video_id, video.title,
                        ", ".join(f"{o.id} {o.name!r}" for o in rivals),
                        event.id, event.name,
                    )
                    shared += 1
                    continue
            usable.append(video)
        video = match_countdown(event, usable, durations)
        if video is None and shared:
            counts["ambiguous"] += 1
            continue
        if video is None:
            counts["no_match"] += 1
            continue
        counts["matched"] += 1
        LOGGER.info(
            "Event %d %r -> countdown %s %r",
            event.id, event.name, video.video_id, video.title,
        )
        if not apply:
            continue
        try:
            written = set_event_countdown_video(
                connection, event.id, video.video_id, video.title
            )
        except psycopg2.errors.UniqueViolation:
            # Migration 039: another row committed this id in the meantime (two
            # writers past the NOT EXISTS at once, or the manual script). The
            # index says no; skip this card and keep the run going.
            connection.rollback()
            counts["conflict"] += 1
            LOGGER.warning(
                "Countdown %s ya esta en otra velada (indice unico de la 039): "
                "no se escribe en el evento %d %r.",
                video.video_id, event.id, event.name,
            )
            continue
        if written:
            connection.commit()
            counts["written"] += 1
    return counts


def _report(counts: Counter, apply: bool) -> None:
    print(json.dumps({k: counts.get(k, 0) for k in REPORT_KEYS}, indent=2))
    if not apply:
        print("Dry-run: nothing written. Re-run with --apply to persist.")


def main(argv: list[str] | None = None) -> None:
    configure_logging()
    parser = argparse.ArgumentParser(
        description="Match the official UFC Countdown (Full Episode) to events."
    )
    parser.add_argument(
        "--apply", action="store_true", help="Persist matches (default: dry-run)."
    )
    parser.add_argument(
        "--max-pages", type=int, default=_UPLOADS_MAX_PAGES, dest="max_pages",
        help=f"Cap on uploads pages (50 videos, 1 quota unit each). "
        f"Default {_UPLOADS_MAX_PAGES}.",
    )
    args = parser.parse_args(argv)

    settings = get_settings()
    with connect(settings.database_url) as connection:
        events = get_target_events(connection)
        neighbors = get_neighbor_events(connection) if events else []
        # Close the read transaction BEFORE the network: a connection left idle
        # in a transaction is what Neon kills.
        connection.rollback()
        if not events:
            LOGGER.info("Ninguna velada sin Countdown en los proximos 14 dias.")
            _report(Counter(targets=0), args.apply)
            return

        # Not a single call to YouTube that cannot pay off (Codex review of
        # 11-dic). The cron only fills numbered cards, and only once the window
        # of one of them has opened: before event_date - 9 there can be no
        # candidate. run() still sees every target, so the Fight Nights get
        # their "a mano" line in the log and their count in the report.
        today = _today()
        numbered = [e for e in events if _is_numbered(e)]
        open_now = [
            e for e in numbered
            if e.event_date - timedelta(days=_DAYS_BEFORE) <= today
        ]
        api_key = os.getenv("YOUTUBE_API_KEY", "").strip()
        reason = None
        if not numbered:
            reason = (
                "ninguna numerada entre los objetivos (las Fight Nights van a mano)"
            )
        elif not open_now:
            first = min(e.event_date for e in numbered) - timedelta(days=_DAYS_BEFORE)
            reason = f"ninguna ventana abierta todavia (la primera abre el {first})"
        elif not api_key:
            reason = (
                "sin YOUTUBE_API_KEY no hay duracion verificada, y sin ella el "
                "automatico no escribe"
            )
            LOGGER.warning("Countdown: %s.", reason)
        if reason is not None:
            LOGGER.info("Countdown: sin llamadas a YouTube: %s.", reason)
            counts = run(
                connection, apply=args.apply, videos=[], durations={},
                events=events, neighbors=neighbors,
            )
            _report(counts, args.apply)
            return

        feed = fetch_channel_feed(requests.Session())
        api_feed: list[FeedVideo] | None = None
        oldest = min(e.event_date for e in open_now)
        cutoff = oldest - timedelta(days=_DAYS_BEFORE + 1)
        try:
            api_feed = fetch_channel_uploads(
                api_key, published_after=cutoff, max_pages=args.max_pages
            )
            LOGGER.info(
                "API: %d subidas, pedido desde %s, alcanzado %s.",
                len(api_feed), cutoff,
                min((v.published for v in api_feed), default=None),
            )
        except Exception as exc:  # noqa: BLE001 - fall back to the RSS
            LOGGER.warning(
                "La API de YouTube fallo (%s); sigo solo con el RSS.", exc
            )
            api_feed = None

        videos = _merge_feeds(feed, api_feed)
        if not videos:
            raise SystemExit(
                "Ni RSS ni API han devuelto videos: aborto sin escribir."
            )

        candidate_ids = countdown_candidate_ids(videos, open_now)
        durations = (
            fetch_video_durations(api_key, candidate_ids) if candidate_ids else {}
        )

        counts = run(
            connection, apply=args.apply, videos=videos,
            durations=durations, events=events, neighbors=neighbors,
        )
    _report(counts, args.apply)


if __name__ == "__main__":
    main()
