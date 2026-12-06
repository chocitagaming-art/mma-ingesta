"""UFCStats proof-of-work anti-bot challenge (Issue #157).

Around 2026-11-27 ufcstats.com changed its challenge page: the difficulty is no
longer written as ``target=new Array(N+1).join('0')`` but as a literal string,
``target="00"``. The solver only knew the old form, so every UFCStats fetch
raised "Unable to parse UFCStats anti-bot challenge." — the smoke workflow went
red and refresh-upcoming's backfill_results step failed with it.

The fixture ``ufcstats_challenge_2026_12.html`` is the real page served on
2026-12-06 (http://ufcstats.com now redirects to https://www.ufcstats.com).
Nothing here touches the network: the session is mocked.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from unittest import mock

import pytest

from src.scrapers.config import Settings
from src.scrapers.http import UfcStatsClient


FIXTURE = Path(__file__).parent / "fixtures" / "ufcstats_challenge_2026_12.html"
WWW_URL = "https://www.ufcstats.com/statistics/events/completed"

OLD_FORMAT_PAGE = """<html><body><p>Checking your browser…</p><script>
var nonce="abc123", target=new Array(2+1).join('0');
xhr.open('POST',"/__c",true);
</script></body></html>"""


class FakeResponse:
    def __init__(self, text, url=WWW_URL, status_code=200):
        self.text = text
        self.url = url
        self.status_code = status_code
        self.headers = {}

    def raise_for_status(self):
        return None


def _client():
    settings = Settings(
        database_url="postgresql://test",
        anthropic_api_key=None,
        request_delay_seconds=0,
    )
    client = UfcStatsClient(settings, sleep=lambda _s: None)
    client._session = mock.Mock()
    return client


def _real_page() -> str:
    return FIXTURE.read_text(encoding="utf-8")


def test_real_2026_12_page_is_recognised_as_a_challenge():
    assert _client()._looks_like_challenge(_real_page())


def test_solves_the_literal_target_format_and_posts_a_valid_proof():
    client = _client()
    client._session.post.return_value = FakeResponse("ok")

    client._solve_challenge(WWW_URL, _real_page())

    args, kwargs = client._session.post.call_args
    assert args[0] == "https://www.ufcstats.com/__c"
    data = kwargs["data"]
    assert data["nonce"] == "c5914f8f2c0db3aa"
    digest = hashlib.sha256(f"{data['nonce']}:{data['n']}".encode()).hexdigest()
    assert digest.startswith("00")
    # The proof is the FIRST n that works, as the page's own loop finds it.
    for smaller in range(int(data["n"])):
        proof = hashlib.sha256(f"{data['nonce']}:{smaller}".encode()).hexdigest()
        assert not proof.startswith("00")


def test_origin_and_referer_follow_the_page_host():
    client = _client()
    client._session.post.return_value = FakeResponse("ok")

    client._solve_challenge(WWW_URL, _real_page())

    headers = client._session.post.call_args.kwargs["headers"]
    assert headers["Origin"] == "https://www.ufcstats.com"
    assert headers["Referer"] == WWW_URL


def test_old_array_join_format_still_solves():
    client = _client()
    client._session.post.return_value = FakeResponse("ok")

    client._solve_challenge("http://ufcstats.com/x", OLD_FORMAT_PAGE)

    data = client._session.post.call_args.kwargs["data"]
    assert data["nonce"] == "abc123"
    assert hashlib.sha256(f"abc123:{data['n']}".encode()).hexdigest().startswith("00")


def test_unparseable_challenge_still_raises():
    page = "Checking your browser xhr.open('POST',\"/__c\" but no nonce here"
    with pytest.raises(RuntimeError, match="Unable to parse UFCStats anti-bot"):
        _client()._solve_challenge(WWW_URL, page)


def test_fetch_gets_through_the_new_challenge_to_the_real_page():
    client = _client()
    real = "<html><body><table class='b-statistics__table'></table>REAL</body></html>"
    client._session.get.side_effect = [FakeResponse(_real_page()), FakeResponse(real)]
    client._session.post.return_value = FakeResponse("ok")

    result = client.fetch("http://ufcstats.com/statistics/events/completed")

    assert "REAL" in result.html
    assert client._session.post.call_count == 1
