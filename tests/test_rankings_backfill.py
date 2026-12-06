from datetime import date

from src.scrapers.rankings_backfill import _ts_to_date


def test_ts_to_date_parses_wayback_timestamp():
    assert _ts_to_date("20240602183510") == date(2024, 6, 2)
    assert _ts_to_date("20231003125440") == date(2023, 10, 3)


class _CdxResponse:
    status_code = 200

    @staticmethod
    def json():
        return [["urlkey", "timestamp"], ["com,ufc)/rankings", "20240602183510"]]


def test_cdx_query_introduces_itself_as_the_bot(monkeypatch):
    """[d-ua] The Wayback CDX query used to go out with requests' default UA
    (python-requests/x) while fetch_wayback, same host, sent the bot one."""
    from src.scrapers import rankings_backfill
    from src.scrapers.identity import BOT_USER_AGENT

    sent = []

    def fake_get(url, params=None, headers=None, timeout=None):
        sent.append(headers or {})
        return _CdxResponse()

    monkeypatch.setattr(rankings_backfill.requests, "get", fake_get)
    stamps = rankings_backfill.monthly_snapshots(2024, 2024, retries=1)

    assert stamps == ["20240602183510"]
    assert sent[0].get("User-Agent") == BOT_USER_AGENT
