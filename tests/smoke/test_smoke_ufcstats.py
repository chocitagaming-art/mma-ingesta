"""Smoke: ufcstats.com completed-events index + event fight card still parse.

Protects the daily import (main.py / backfills): ufcstats is the authoritative
results source. ALWAYS fetched through UfcStatsClient — it solves the site's
proof-of-work anti-bot challenge; a plain requests.get would only test the
challenge page.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from src.scrapers.backfill_results import _winner_name_from_soup
from src.scrapers.http import UfcStatsClient
from src.scrapers.main import EVENTS_URL as COMPLETED_INDEX_URL
from src.scrapers.parsers.events import parse_events_index
from src.scrapers.parsers.fights import (
    FIGHT_ROW_SELECTOR,
    fight_row_detail_url,
    parse_event_fights,
    parse_fight_stats,
    parse_fight_stats_rounds,
)
from src.scrapers.recover_winners_eventpage import _extract_row_result


pytestmark = pytest.mark.smoke

# The completed index serves 25 events per page (observed 2026-07); it can
# never shrink below a page of history.
MIN_INDEX_EVENTS = 10
# Modern UFC cards have 10+ fights (12 observed on the most recent event);
# even short historical cards carry more than 5.
MIN_EVENT_FIGHTS = 5


@pytest.fixture(scope="module")
def ufcstats_client(smoke_settings) -> UfcStatsClient:
    return UfcStatsClient(smoke_settings)


@pytest.fixture(scope="module")
def index_records(ufcstats_client, smoke_settings, retry_fetch):
    # attempts=1: UfcStatsClient already retries transients AND loops the
    # anti-bot challenge internally; nesting the outer retry would multiply
    # into dozens of requests against a source that is actively blocking.
    page = retry_fetch(
        f"GET {COMPLETED_INDEX_URL}",
        lambda: ufcstats_client.fetch(COMPLETED_INDEX_URL),
        attempts=1,
    )
    return page, parse_events_index(page.soup, smoke_settings)


def test_events_index_parses(index_records):
    page, records = index_records
    assert len(records) >= MIN_INDEX_EVENTS, (
        f"PARSER BREAK: the completed index arrived ({len(page.html)} chars, challenge "
        f"solved) but parse_events_index extracted only {len(records)} events "
        f"(threshold {MIN_INDEX_EVENTS}) — the index table markup likely changed"
    )
    complete = [r for r in records if r.event.name and r.event.event_date]
    assert len(complete) >= MIN_INDEX_EVENTS, (
        f"PARSER BREAK: {len(records)} index rows parsed but only {len(complete)} "
        f"have both name and date (threshold {MIN_INDEX_EVENTS}) — the date span "
        f"(span.b-statistics__date) or link markup likely changed"
    )


def latest_fought_event(records, today: date):
    """The newest index row whose card is surely over, or None.

    Neither today's nor yesterday's: Friday's run can arrive on Saturday, before
    the card (Issue #162), and at 01:00Z on Sunday Saturday's is being fought.
    """
    return next(
        (
            r for r in records
            if r.event.event_date is not None
            and r.event.event_date < today - timedelta(days=1)
        ),
        None,
    )


@pytest.fixture(scope="module")
def recent_event(index_records, ufcstats_client, retry_fetch):
    _, records = index_records
    recent = latest_fought_event(records, date.today())
    if recent is None:
        pytest.skip(
            "index parsed no completed event; test_events_index_parses reports it"
        )
    detail = retry_fetch(
        f"GET {recent.detail_url}",
        lambda: ufcstats_client.fetch(recent.detail_url),
        attempts=1,  # see index_records: the client already retries internally
    )
    return recent, detail


def test_event_fights_parse(recent_event, smoke_settings):
    recent, detail = recent_event
    fights = parse_event_fights(detail.soup, smoke_settings)
    assert len(fights) >= MIN_EVENT_FIGHTS, (
        f"PARSER BREAK: event page {recent.detail_url} ({recent.event.name!r}) arrived "
        f"({len(detail.html)} chars) but parse_event_fights extracted only "
        f"{len(fights)} fights (threshold {MIN_EVENT_FIGHTS}) — the card rows "
        f"(tr[data-href] / tr[data-link]) markup likely changed"
    )
    with_ids = [f for f in fights if f.red_source_id and f.blue_source_id]
    assert len(with_ids) >= MIN_EVENT_FIGHTS, (
        f"PARSER BREAK: {len(fights)} fights parsed but only {len(with_ids)} have "
        f"both corner source_ids (threshold {MIN_EVENT_FIGHTS}) — the "
        f"/fighter-details/ links inside the card rows likely changed"
    )


def test_fight_details_parse(
    recent_event, ufcstats_client, smoke_settings, retry_fetch
):
    """The headliner's fight-details page: totals, per-round rows and winner.

    Added for Issue #157: the 2026-11 redesign also moved the "Round N"
    markers (thead -> tbody) and only this page shows it; the event-card
    smoke above stayed blind to it.
    """
    recent, detail = recent_event
    fights = parse_event_fights(detail.soup, smoke_settings)
    if not fights:
        pytest.skip("no card parsed; test_event_fights_parse reports it")
    headliner = fights[0]
    page = retry_fetch(
        f"GET {headliner.detail_url}",
        lambda: ufcstats_client.fetch(headliner.detail_url),
        attempts=1,
    )
    totals = parse_fight_stats(page.soup)
    assert len(totals) == 2 and all(t.fighter_source_id for t in totals), (
        f"PARSER BREAK: fight page {headliner.detail_url} arrived ({len(page.html)} "
        f"chars) but parse_fight_stats found {len(totals)} fighters — the stats "
        f"table (table.b-fight-details__table, header 'KD') markup likely changed"
    )
    rounds = parse_fight_stats_rounds(page.soup)
    assert len(rounds) >= 2, (
        f"PARSER BREAK: fight page {headliner.detail_url} ({headliner.end_round} "
        f"rounds on the card) but parse_fight_stats_rounds extracted {len(rounds)} "
        f"rows — the 'Round N' markers (b-fight-details__table-row_type_head) "
        f"likely changed"
    )
    if headliner.end_round:
        assert max(r.round for r in rounds) == headliner.end_round, (
            f"PARSER BREAK: per-round rows reach round {max(r.round for r in rounds)} "
            f"but the card says the fight ended in round {headliner.end_round}"
        )
    # The winner: backfill_results writes winner_id from _winner_name_from_soup.
    # Only demanded when the event card flags a winner ("win"), so a draw or a
    # no-contest headliner does not turn the smoke red.
    row = next(
        (
            r
            for r in detail.soup.select(FIGHT_ROW_SELECTOR)
            if fight_row_detail_url(r) == headliner.detail_url
        ),
        None,
    )
    assert row is not None, (
        f"PARSER BREAK: the headliner {headliner.detail_url} has no matching card row"
    )
    _, _, card_status = _extract_row_result(row)
    if card_status == "decided":
        winner = _winner_name_from_soup(page.soup)
        assert winner in {headliner.red_name, headliner.blue_name}, (
            f"PARSER BREAK: the card flags a winner for {headliner.detail_url} but "
            f"_winner_name_from_soup read {winner!r} (fighters: "
            f"{headliner.red_name!r}, {headliner.blue_name!r}) — the W/L status "
            f"(.b-fight-details__person-status) or the name links "
            f"(.b-fight-details__person-name) likely changed"
        )
