"""[i5] Which stored row each bout of a scraped ufc.com card belongs to.

Pure (no DB, no network): the event's rows and the whole card in, row ids out.
repositories.fights.reconcile_upcoming_card reads the rows and applies it.

THE RULE: a row that names a pair of fighters never passes to another pair,
because the frozen forecast, the preview and the live figures hang from its id.
ufc.com's data-fmid is a hint, not an identity: it drifts, it goes missing and
it survives a substitution. The identity is the (event, pair).

The whole card is resolved before anything is written, and the answer depends
only on the rows and the set of bouts, never on the order they are listed in.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

TBD = "TBD"


@dataclass(frozen=True)
class CardBout:
    """The identity of a bout, stored or scraped: its key and its corners."""

    key: str
    red_id: int | None
    blue_id: int | None
    red_name: str | None
    blue_name: str | None


@dataclass(frozen=True)
class StoredBout(CardBout):
    id: int = 0
    cancelled: bool = False
    # Has a winner or a method: its corners are frozen by upsert_upcoming_fight.
    decided: bool = False


Corner = tuple[int | None, str | None]


def _corners(bout: CardBout) -> tuple[Corner, Corner]:
    return (bout.red_id, bout.red_name), (bout.blue_id, bout.blue_name)


def _same_name(a: Corner, b: Corner) -> bool:
    return bool(a[1]) and bool(b[1]) and a[1] != TBD and a[1].lower() == b[1].lower()


def _same_corner(a: Corner, b: Corner) -> bool:
    """Provably the same fighter; the criterion of fights._same_corner_sql:
    two known ids must match, and the name speaks only when an id is missing."""
    if a[0] is not None and b[0] is not None:
        return a[0] == b[0]
    return _same_name(a, b)


def _is_open(corner: Corner) -> bool:
    """A corner that names nobody yet."""
    return corner[0] is None and corner[1] in (None, "", TBD)


def same_pair(a: CardBout, b: CardBout) -> bool:
    """Provably the same two fighters, in either corner order."""
    red, blue = _corners(a)
    return any(
        _same_corner(red, x) and _same_corner(blue, y)
        for x, y in (_corners(b), _corners(b)[::-1])
    )


def _same_pair_by_ids(a: CardBout, b: CardBout) -> bool:
    ids = {a.red_id, a.blue_id}
    return None not in ids and ids == {b.red_id, b.blue_id}


def _unambiguous(bout: CardBout, matches: Sequence[CardBout]) -> list[CardBout]:
    """The matches of `bout` that can be trusted.

    All of them when they agree with each other (twins of one pair). When they
    do not (two namesakes with different ids), only those proven by both ids;
    failing that, the one under the same key; failing that, none.
    """
    if all(same_pair(a, b) for i, a in enumerate(matches) for b in matches[i + 1 :]):
        return list(matches)
    by_ids = [m for m in matches if _same_pair_by_ids(bout, m)]
    return by_ids or [m for m in matches if m.key == bout.key]


def one_key_per_pair(bouts: Sequence[CardBout]) -> list[str]:
    """The key of each bout, the same one for all the listings of one pair.

    Nobody fights twice on a card, so a pair listed under two keys is one bout
    and must reach one row: every listing takes the lowest key. A listing that
    fits two different pairs (namesakes) joins neither, and keeps its own key.
    """
    groups = [[i for i, b in enumerate(bouts) if b is a or same_pair(a, b)] for a in bouts]
    return [
        min(bouts[i].key for i in group)
        if all(groups[i] == group for i in group)
        else bout.key
        for bout, group in zip(bouts, groups, strict=True)
    ]


def _same_key_keeps_row(row: StoredBout, bout: CardBout) -> bool:
    """Whether a row whose pair is NOT provably the incoming one still keeps
    the bout that comes under its own key, without changing pair:

    - undecided: the row never named a full pair (a TBD corner) and the card
      fills it in, so nothing hangs from its id yet;
    - decided: the card shares a fighter with it, or names nobody. Nobody
      fights twice on a card, so it is the same bout relisted (a respelling, a
      fighter the matcher reads differently) and the upsert freezes its corners.
    """
    stored, incoming = _corners(row), _corners(bout)
    if row.decided:
        return all(_is_open(c) for c in incoming) or any(
            _same_corner(s, c) or _same_name(s, c) for s in stored for c in incoming
        )
    if not any(_is_open(c) for c in stored):
        return False
    return any(
        all(_is_open(s) or _same_corner(s, c) for s, c in zip(stored, order, strict=True))
        for order in (incoming, incoming[::-1])
    )


def assign_rows(rows: Sequence[StoredBout], bouts: Sequence[CardBout]) -> dict[str, int]:
    """{bout key: row id} for the bouts that already have a row in the event.

    `rows` are the event's rows; `bouts` the whole card (a key listed twice is
    one bout). A bout missing from the answer needs a new row; a row missing
    from it is not on the card any more. Each row goes to one bout at most.

    A pair with several rows gets the one with a result, then the live one,
    then a cancelled one; on a tie, the one already under the incoming key.
    """
    card = list({bout.key: bout for bout in bouts}.values())
    trusted_rows = {b.key: _unambiguous(b, [r for r in rows if same_pair(r, b)]) for b in card}
    trusted_bouts = {r.id: _unambiguous(r, [b for b in card if same_pair(r, b)]) for r in rows}
    edges = sorted(
        (
            (not row.decided, row.cancelled, row.key != bout.key, row.id, bout.key)
            for bout in card
            for row in rows
            if row in trusted_rows[bout.key] and bout in trusted_bouts[row.id]
        ),
    )
    assigned: dict[str, int] = {}
    taken: set[int] = set()

    def take(key: str, row_id: int) -> None:
        if key not in assigned and row_id not in taken:
            assigned[key] = row_id
            taken.add(row_id)

    for *_rank, row_id, key in edges:
        take(key, row_id)
    # Only then the key on its own: a pair always finds its row first.
    by_key = {row.key: row for row in rows}
    for bout in card:
        holder = by_key.get(bout.key)
        if holder is not None and _same_key_keeps_row(holder, bout):
            take(bout.key, holder.id)
    return assigned
