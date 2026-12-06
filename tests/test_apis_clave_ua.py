"""The keyed APIs introduce themselves as the bot too [b-apis-clave].

The Odds API (odds.py) and the YouTube Data API (match_faceoffs.py,
youtube_search.py) used to go out as ``python-requests/x``: honest, but not
ours. The owner chose (7-dic-2026) that they say MMAStatusBot like every other
request. No live call is made here (each one spends API quota): requests.get is
replaced and only the headers it would have sent are checked.
"""

from __future__ import annotations

import pytest

from src.scrapers import match_faceoffs, odds, youtube_search
from src.scrapers.identity import BOT_USER_AGENT


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self):
        return self._payload


@pytest.fixture
def captured(monkeypatch):
    calls: list[dict] = []

    def fake_get(url, **kwargs):
        calls.append({"url": url, **kwargs})
        return _FakeResponse([] if "the-odds-api" in url else {"items": []})

    monkeypatch.setattr("requests.get", fake_get)
    return calls


def _ua(call: dict) -> str | None:
    return (call.get("headers") or {}).get("User-Agent")


def test_the_odds_api_says_mmastatusbot(captured):
    odds.fetch_odds("fake-key")
    assert len(captured) == 1
    assert captured[0]["url"] == odds.ODDS_API_URL
    assert _ua(captured[0]) == BOT_USER_AGENT


def test_youtube_playlist_items_says_mmastatusbot(captured):
    match_faceoffs._requests_playlist_fetcher()({"key": "fake-key"})
    assert captured[0]["url"] == match_faceoffs.PLAYLIST_ITEMS_ENDPOINT
    assert _ua(captured[0]) == BOT_USER_AGENT


def test_youtube_videos_says_mmastatusbot(captured):
    match_faceoffs._requests_videos_fetcher()({"key": "fake-key"})
    assert captured[0]["url"] == match_faceoffs.VIDEOS_ENDPOINT
    assert _ua(captured[0]) == BOT_USER_AGENT


def test_youtube_search_says_mmastatusbot(captured):
    youtube_search.search_videos("UFC 335 faceoff", "fake-key")
    assert captured[0]["url"] == youtube_search.SEARCH_ENDPOINT
    assert _ua(captured[0]) == BOT_USER_AGENT


def test_the_api_key_still_travels_as_a_param_not_as_identity(captured):
    """Adding the UA must not move or drop the key: it stays in params."""
    odds.fetch_odds("fake-key")
    assert captured[0]["params"]["apiKey"] == "fake-key"
    assert "fake-key" not in str(captured[0].get("headers"))
