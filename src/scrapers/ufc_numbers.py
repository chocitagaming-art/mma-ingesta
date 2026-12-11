"""The "UFC <N>" numbers of a card and of a video title.

Shared by the Countdown cron (match_countdown) and the manual script
(scripts/fijar_videos_evento.py --countdown). Only ``re``: the manual script
must import without requests or psycopg2.

Two readings of a TITLE, on purpose (Codex review of 11-dic-2026):
  - ``separated_numbers``: "UFC 335", with a real separator and no '#' glued
    to it. Only these can PROVE a title is about card N: "#ufc331" is the
    hashtag gap that cost the 1090 its careo (match_faceoffs).
  - ``all_numbers``: those plus the glued ones ("UFC335", "#ufc336"). They
    prove nothing, but they do name ANOTHER card: they are enough to VETO.
    "UFC 335 Countdown - Full Episode | UFC336" is no one's.
"""

from __future__ import annotations

import re

_SEPARATED_RE = re.compile(r"(?<!#)\bufc\s+(\d{2,4})\b", re.IGNORECASE)
# Glued or hashtagged too: no letter or digit right before "ufc", and the
# number ends where the digits end.
_ANY_RE = re.compile(r"(?<![a-z0-9])ufc\s*(\d{2,4})(?!\d)", re.IGNORECASE)
# The event NAME comes from our own scraper: "UFC 335: ...", "Crypto.com UFC
# 331: ...", "Polymarket UFC 334: ...". A Fight Night has no number.
_EVENT_NUM_RE = re.compile(r"\bufc\s*(\d{2,4})\b", re.IGNORECASE)


def separated_numbers(title: str | None) -> set[str]:
    """The "UFC <N>" of a title written with a real separator."""
    return set(_SEPARATED_RE.findall(title or ""))


def all_numbers(title: str | None) -> set[str]:
    """Every "UFC <N>" of a title, glued and hashtagged ones included."""
    return set(_ANY_RE.findall(title or "")) | separated_numbers(title)


def event_number(name: str | None) -> str | None:
    """The N of a numbered card ("UFC 335: ..."), None for a Fight Night."""
    found = _EVENT_NUM_RE.search(name or "")
    return found.group(1) if found else None


def other_numbers(event_name: str | None, title: str | None) -> set[str]:
    """Numbers in the title that are NOT the card's own (any form). Empty for
    a Fight Night: without a number of its own there is nothing to compare."""
    number = event_number(event_name)
    if number is None:
        return set()
    return all_numbers(title) - {number}
