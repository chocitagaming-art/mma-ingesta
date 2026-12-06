"""UFCStats proof-of-work challenge (Issues #159, #160, #161, seen 6-dic-2026).

Around 27-nov-2026 (between the green smoke run of 25-nov and the red one
of 27-nov, Issue #157) ufcstats.com moved to https://www.ufcstats.com and changed the
way its "Checking your browser" page writes the target: from
``target=new Array(2+1).join('0')`` to a literal ``target="00"``. Our parser
only knew the old form, so every UFCStats fetch raised "Unable to parse
UFCStats anti-bot challenge." and event 1105 got no fight_stats, referees or
scorecards.

The challenge is a plain proof of work (find n so that sha256(nonce:n) starts
with the target zeros); it does not check identity and robots.txt says
``Allow: /``. We solve it with our own honest User-Agent, never a browser's.
Nothing here touches the network: the session is mocked.
"""

import hashlib
from unittest import mock

import pytest
import requests

from src.scrapers.config import Settings
from src.scrapers.http import UfcStatsClient

PROJECT_BOT_UA = "MMAStatusBot/1.0 (+https://mmastatus.app)"
PAGE_URL = "https://www.ufcstats.com:443/statistics/events/completed"

REAL_PAGE = "<html><body><table><tbody><tr><td>ok</td></tr></tbody></table></body></html>"


def _challenge_current(nonce="903c8ddb6da91e29", target="00"):
    # Trimmed copy of the page served on 6-dic-2026 (the sha256 body is cut).
    return (
        "<!doctype html><html><head><title>Loading…</title></head><body>"
        "<p>Checking your browser…</p><script>(function(){\n"
        "function sha256(msg){return '';}\n"
        f'var nonce="{nonce}",\n    target="{target}";\n'
        "var n=0;\n"
        "while(sha256(nonce+':'+n).slice(0,target.length)!==target){n++;}\n"
        "var xhr=new XMLHttpRequest();\n"
        "xhr.open('POST',\"/__c\",true);\n"
        "})();</script></body></html>"
    )


def _challenge_legacy(nonce="abc123", zeros=2):
    return (
        "<html><body><p>Checking your browser</p><script>"
        f'var nonce="{nonce}";'
        f"var target = new Array({zeros}+1).join('0');"
        "xhr.open('POST',\"/__c\",true);"
        "</script></body></html>"
    )


class FakeResponse:
    def __init__(self, status_code=200, text=REAL_PAGE, url=PAGE_URL):
        self.status_code = status_code
        self.text = text
        self.url = url
        self.headers = {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} Error", response=self)


def _client():
    settings = Settings(database_url="postgresql://test", anthropic_api_key=None, request_delay_seconds=0)
    client = UfcStatsClient(settings, sleep=mock.Mock())
    client._session = mock.Mock()
    client._session.post.return_value = FakeResponse(status_code=204, text="")
    return client


def _posted_solution(client):
    data = client._session.post.call_args.kwargs["data"]
    return data["nonce"], data["n"]


def test_solves_the_current_challenge_format():
    client = _client()
    client._session.get.side_effect = [
        FakeResponse(text=_challenge_current(nonce="903c8ddb6da91e29", target="00")),
        FakeResponse(),
    ]

    result = client.fetch("http://ufcstats.com/statistics/events/completed")

    assert "ok" in result.html
    nonce, n = _posted_solution(client)
    assert nonce == "903c8ddb6da91e29"
    assert hashlib.sha256(f"{nonce}:{n}".encode()).hexdigest().startswith("00")


def test_still_solves_the_legacy_challenge_format():
    client = _client()
    client._session.get.side_effect = [
        FakeResponse(text=_challenge_legacy(nonce="abc123", zeros=3)),
        FakeResponse(),
    ]

    client.fetch("http://ufcstats.com/statistics/events/completed")

    nonce, n = _posted_solution(client)
    assert nonce == "abc123"
    assert hashlib.sha256(f"{nonce}:{n}".encode()).hexdigest().startswith("000")


def test_challenge_post_goes_to_the_page_host_with_its_own_origin():
    # The site now answers from https://www.ufcstats.com; sending
    # Origin: http://ufcstats.com would be a cross-origin POST.
    client = _client()
    client._session.get.side_effect = [FakeResponse(text=_challenge_current()), FakeResponse()]

    client.fetch("http://ufcstats.com/statistics/events/completed")

    call = client._session.post.call_args
    assert call.args[0] == "https://www.ufcstats.com:443/__c"
    assert call.kwargs["headers"]["Origin"] == "https://www.ufcstats.com"
    assert call.kwargs["headers"]["Referer"] == PAGE_URL


def test_unparseable_challenge_raises_a_typed_error_with_a_clear_message():
    from src.scrapers.http import UfcStatsChallengeError

    client = _client()
    broken = "<p>Checking your browser</p><script>xhr.open('POST',\"/__c\",true);</script>"
    client._session.get.side_effect = [FakeResponse(text=broken)]

    with pytest.raises(UfcStatsChallengeError) as excinfo:
        client.fetch("http://ufcstats.com/statistics/events/completed")

    assert isinstance(excinfo.value, RuntimeError)  # old callers catch RuntimeError
    assert "src/scrapers/http.py" in str(excinfo.value)
    client._session.post.assert_not_called()


def test_absurd_difficulty_is_refused_instead_of_hanging():
    from src.scrapers.http import UfcStatsChallengeError

    client = _client()
    client._session.get.side_effect = [FakeResponse(text=_challenge_current(target="0" * 12))]

    with pytest.raises(UfcStatsChallengeError):
        client.fetch("http://ufcstats.com/statistics/events/completed")
    client._session.post.assert_not_called()


def test_default_user_agent_is_the_project_bot_identity():
    settings = Settings(database_url="postgresql://test", anthropic_api_key=None)
    assert settings.user_agent == PROJECT_BOT_UA

    client = UfcStatsClient(settings, sleep=mock.Mock())
    headers = client._session.headers
    assert headers["User-Agent"] == PROJECT_BOT_UA
    # A GET navigation carries no Origin; a fixed fake one was wrong anyway.
    assert "Origin" not in headers


def test_backfill_results_main_turns_a_blocked_ufcstats_into_a_clear_annotation(monkeypatch, capsys):
    # The consolidate-results run used to end in a bare traceback. It must stay
    # red (the data did not arrive) but say what happened in one line that
    # GitHub shows on the run page.
    from src.scrapers import backfill_results
    from src.scrapers.http import UfcStatsChallengeError

    def blocked(**_kwargs):
        raise UfcStatsChallengeError("Unable to parse UFCStats anti-bot challenge: format changed.")

    monkeypatch.setattr(backfill_results, "backfill", blocked)
    monkeypatch.setattr(backfill_results, "configure_logging", lambda: None)
    monkeypatch.setattr("sys.argv", ["backfill_results"])

    with pytest.raises(SystemExit) as excinfo:
        backfill_results.main()

    assert excinfo.value.code == 1
    out = capsys.readouterr().out
    assert "::error title=UFCStats bloqueado::" in out
    assert "format changed" in out
