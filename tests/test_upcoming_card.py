"""[i5] upcoming_card.assign_rows: the promises that must hold for ANY card.

The named cases live in test_upcoming_fmid_dedup.py, against the real SQL. Here
thousands of small random cards (few fighters, few keys, missing ids, TBD,
namesakes, cancelled and decided rows) check what no list of cases can:

  - the answer does not depend on the order of the card nor of the rows;
  - a row goes to one bout at most;
  - an undecided row that names a pair never gets a different one.
"""

import random

import pytest

from src.scrapers.upcoming_card import CardBout, StoredBout, assign_rows, same_pair

NAMES = {1: "Ana", 2: "Bea", 3: "Cris", 4: "Ana"}  # 1 and 4 are namesakes
KEYS = ["100", "200", "300", "400"]


def _corners(rng):
    red, blue = rng.sample([*NAMES, None], 2)
    corners = []
    for fighter in (red, blue):
        known = fighter is not None and rng.random() < 0.7
        corners.append((fighter if known else None, NAMES.get(fighter, "TBD")))
    (red_id, red_name), (blue_id, blue_name) = corners
    return {"red_id": red_id, "red_name": red_name, "blue_id": blue_id, "blue_name": blue_name}


def _random_case(rng):
    rows = [
        StoredBout(key=key, id=10 + n, cancelled=rng.random() < 0.4,
                   decided=rng.random() < 0.15, **_corners(rng))
        for n, key in enumerate(rng.sample([*KEYS, "old1", "old2"], rng.randint(1, 4)))
    ]
    card = [CardBout(key=k, **_corners(rng)) for k in rng.sample(KEYS, rng.randint(1, 4))]
    return rows, card


@pytest.mark.parametrize("seed", range(20))
def test_invariants_on_random_cards(seed):
    rng = random.Random(seed)
    for _ in range(200):
        rows, card = _random_case(rng)
        assigned = assign_rows(rows, card)
        for _shuffle in range(3):
            assert assign_rows(
                rng.sample(rows, len(rows)), rng.sample(card, len(card))
            ) == assigned, (rows, card)
        assert len(set(assigned.values())) == len(assigned)
        by_id, by_key = {r.id: r for r in rows}, {b.key: b for b in card}
        for key, row_id in assigned.items():
            row, bout = by_id[row_id], by_key[key]
            names_a_pair = "TBD" not in (row.red_name, row.blue_name)
            if names_a_pair and not row.decided:
                assert same_pair(row, bout), (row, bout)


def _row(row_id, key, red, blue, **flags):
    return StoredBout(key=key, id=row_id, red_id=red, blue_id=blue,
                      red_name=NAMES.get(red), blue_name=NAMES.get(blue), **flags)


def test_the_row_with_a_result_wins_over_a_live_twin():
    rows = [_row(1, "100", 1, 2), _row(2, "200", 2, 1, decided=True)]
    assert assign_rows(rows, [CardBout("100", 1, 2, "Ana", "Bea")]) == {"100": 2}


def test_two_bouts_that_could_both_be_one_row_leave_it_alone():
    # "Ana" without an id could be either namesake; the card has both.
    row = StoredBout(key="old", id=1, red_id=None, blue_id=2, red_name="Ana", blue_name="Bea")
    card = [CardBout("100", 1, 2, "Ana", "Bea"), CardBout("200", 4, 2, "Ana", "Bea")]
    assert assign_rows([row], card) == {}
