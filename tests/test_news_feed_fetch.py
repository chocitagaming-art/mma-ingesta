"""RSS fetching for the news scraper.

Since 2026-06-30 the ESPN Deportes feed answered non-browser TLS fingerprints
with an empty/block body that feedparser parses to bozo=False + 0 entries, so
the run stayed GREEN with "fetched": 0, and ufcespanol.com's WAF 403'd plain
requests. For five months that was dodged by impersonating Chrome (curl_cffi).
The owner's rule [d-ua] forbids it: every fetch now introduces itself as
MMAStatusBot/1.0 (+https://mmastatus.app) over plain requests (measured on
6-dic-2026: all three feeds answer 200 to it). If a source ever blocks the bot
again, the scraper does NOT go back to disguising itself: it logs a WARNING,
counts ``blocked_<source>`` and carries on with the other feeds.

Every run reports a per-source breakdown with a ::warning:: annotation for any
feed at 0 articles, and a run where EVERY feed yields zero articles must still
fail loudly instead of silently succeeding. Everything is mocked: no network.
"""

from datetime import datetime, timezone
from collections import Counter
import json
import logging

import pytest
import requests

from src.scrapers import news
from src.scrapers.identity import BOT_USER_AGENT


VALID_RSS = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>ESPN Deportes - MMA</title>
    <item>
      <title>Islam Makhachev defiende el titulo</title>
      <link>https://espndeportes.espn.com/mma/nota/_/id/1</link>
      <description>Resumen uno</description>
      <pubDate>Wed, 01 Jul 2026 12:00:00 GMT</pubDate>
    </item>
    <item>
      <title>Alex Pereira anuncia su regreso</title>
      <link>https://espndeportes.espn.com/mma/nota/_/id/2</link>
      <description>Resumen dos</description>
      <pubDate>Tue, 30 Jun 2026 12:00:00 GMT</pubDate>
    </item>
  </channel>
</rss>
"""

# UFC Español-style feed (Drupal): Spanish day/month abbreviations in pubDate,
# single-digit hour, and NO image elements anywhere (og:image covers that in
# production). The third item carries an unparseable date on purpose: the
# article must survive with published_at=None.
UFC_ESPANOL_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>UFC Espanol</title>
    <item>
      <title>Topuria defiende el cinturon en Madrid</title>
      <link>https://www.ufcespanol.com/news/topuria-madrid</link>
      <description>Resumen con acento: pelea confirmada</description>
      <pubDate>Dom, 19 Jul 2026 5:44:56 GMT</pubDate>
    </item>
    <item>
      <title>Brandon Moreno busca el titulo mosca</title>
      <link>https://www.ufcespanol.com/news/moreno-titulo</link>
      <description>Resumen dos</description>
      <pubDate>Sáb, 18 Ene 2026 10:00:00 GMT</pubDate>
    </item>
    <item>
      <title>Noticia con fecha rota</title>
      <link>https://www.ufcespanol.com/news/fecha-rota</link>
      <description>Resumen tres</description>
      <pubDate>esto no es una fecha</pubDate>
    </item>
  </channel>
</rss>
""".encode("utf-8")

# What a bot-block page looks like: HTML, HTTP 200, zero RSS entries.
BLOCK_HTML = b"<html><head><title>Access Denied</title></head><body>blocked</body></html>"


class FakeResponse:
    def __init__(self, status_code=200, content=b""):
        self.status_code = status_code
        self.content = content
        self.text = content.decode("utf-8", errors="replace")

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} Error", response=self)


def test_fetch_introduces_itself_as_the_bot_and_returns_articles(monkeypatch):
    calls = []

    def fake_get(url, headers=None, timeout=None):
        calls.append({"url": url, "headers": headers, "timeout": timeout})
        return FakeResponse(200, VALID_RSS)

    monkeypatch.setattr(news.requests, "get", fake_get)

    articles, fetched_by_source = news.fetch_feed_articles(max_articles=10)

    assert len(articles) == 2  # same payload for every feed -> deduped by URL
    assert articles[0].title == "Islam Makhachev defiende el titulo"
    assert articles[0].url == "https://espndeportes.espn.com/mma/nota/_/id/1"
    # One explicit fetch per configured feed, as the bot, never as a browser.
    assert len(calls) == len(news.RSS_FEEDS)
    for call in calls:
        assert call["headers"]["User-Agent"] == BOT_USER_AGENT
        assert "application/rss+xml" in call["headers"]["Accept"]
        assert call["timeout"] == 20
    # Pre-dedup counts: every feed answered with the same 2 items.
    assert fetched_by_source == {source: 2 for source, _ in news.RSS_FEEDS}


@pytest.mark.parametrize(
    ("status", "body"),
    # 429 is NOT here: it is a rate limit, see test_a_429_is_a_rate_limit_not_a_bot_block.
    [(403, b"Forbidden"), (401, b""), (202, b"")],
    ids=["403", "401", "202-empty"],
)
def test_a_source_that_blocks_the_bot_degrades_with_warning_and_counter(
    monkeypatch, caplog, capsys, status, body
):
    """The rule's other half: blocked -> WARNING + blocked_<source>, never a
    browser disguise. 202 with an empty body is how ESPN Deportes blocked."""

    def fake_get(url, headers=None, timeout=None):
        if "espndeportes" in url:
            return FakeResponse(status, body)
        return FakeResponse(200, VALID_RSS)

    monkeypatch.setattr(news.requests, "get", fake_get)
    counts = Counter()

    with caplog.at_level(logging.WARNING, logger=news.LOGGER.name):
        articles, fetched_by_source = news.fetch_feed_articles(
            max_articles=10, counts=counts
        )

    assert len(articles) == 2
    assert fetched_by_source["ESPN Deportes"] == 0
    assert counts["blocked_ESPN Deportes"] == 1
    assert counts["blocked_Marca"] == 0
    warnings = [
        r.getMessage() for r in caplog.records if r.levelno == logging.WARNING
    ]
    assert any(
        "ESPN Deportes" in m and "bloquea al bot" in m and str(status) in m
        for m in warnings
    ), warnings
    out = capsys.readouterr().out
    assert "::warning::Fuente ESPN Deportes devolvió 0 artículos" in out


def test_a_server_error_is_not_counted_as_a_block(monkeypatch):
    """A 500 is the source being down, not the source refusing the bot."""

    def fake_get(url, headers=None, timeout=None):
        if "espndeportes" in url:
            return FakeResponse(500)
        return FakeResponse(200, VALID_RSS)

    monkeypatch.setattr(news.requests, "get", fake_get)
    counts = Counter()
    news.fetch_feed_articles(max_articles=10, counts=counts)
    assert counts["blocked_ESPN Deportes"] == 0


def test_summary_reports_blocked_sources_and_blocked_og_images():
    counts = Counter(
        {
            "fetched": 2,
            "fetched_Marca": 2,
            "blocked_ESPN Deportes": 1,
            "og_image_blocked": 3,
        }
    )
    summary = json.loads(news._build_summary(counts))
    assert summary["blocked_by_source"] == {"ESPN Deportes": 1}
    assert summary["og_image_blocked"] == 3
    # A blocked source must not leak into the per-source fetched breakdown.
    assert summary["fetched_by_source"] == {"Marca": 2}


def test_og_image_fetch_introduces_itself_as_the_bot(monkeypatch):
    seen = {}

    def fake_get(url, headers=None, timeout=None):
        seen["headers"] = headers
        return FakeResponse(
            200, b'<meta property="og:image" content="https://img/x.jpg">'
        )

    monkeypatch.setattr(news.requests, "get", fake_get)
    image = news.fetch_og_image("https://www.ufcespanol.com/news/x")
    assert image == "https://img/x.jpg"
    assert seen["headers"]["User-Agent"] == BOT_USER_AGENT


def test_og_image_blocked_degrades_with_warning_and_counter(monkeypatch, caplog):
    monkeypatch.setattr(
        news.requests,
        "get",
        lambda url, headers=None, timeout=None: FakeResponse(403, b"no"),
    )
    counts = Counter()
    with caplog.at_level(logging.WARNING, logger=news.LOGGER.name):
        image = news.fetch_og_image(
            "https://www.ufcespanol.com/news/x", counts=counts
        )
    assert image is None
    assert counts["og_image_blocked"] == 1
    messages = [r.getMessage() for r in caplog.records]
    assert any("www.ufcespanol.com" in m and "403" in m for m in messages)


@pytest.mark.parametrize("body", [b"", BLOCK_HTML], ids=["empty-body", "block-html"])
def test_zero_articles_across_all_feeds_raises(monkeypatch, body):
    monkeypatch.setattr(
        news.requests,
        "get",
        lambda url, headers=None, timeout=None: FakeResponse(200, body),
    )
    with pytest.raises(RuntimeError, match="0 articles parsed from RSS feeds"):
        news.fetch_feed_articles(max_articles=10)


def test_one_feed_down_does_not_kill_the_rest(monkeypatch, capsys):
    # ESPN blocked with a 403 while the others still answer: the run must
    # survive on the healthy feeds (per-feed tolerance + global zero guard),
    # and the dead feed must be visible as a GitHub Actions ::warning::.
    def fake_get(url, headers=None, timeout=None):
        if "espn" in url:
            return FakeResponse(403)
        return FakeResponse(200, VALID_RSS)

    monkeypatch.setattr(news.requests, "get", fake_get)

    articles, fetched_by_source = news.fetch_feed_articles(max_articles=10)

    assert len(articles) == 2
    assert fetched_by_source == {"ESPN Deportes": 0, "Marca": 2, "UFC Español": 2}
    out = capsys.readouterr().out
    assert "::warning::Fuente ESPN Deportes devolvió 0 artículos" in out
    assert "Marca devolvió" not in out
    assert "UFC Español devolvió" not in out


def test_all_feeds_failing_raises_after_warning_each_source(monkeypatch, capsys):
    monkeypatch.setattr(
        news.requests,
        "get",
        lambda url, headers=None, timeout=None: FakeResponse(403),
    )
    with pytest.raises(RuntimeError, match="0 articles parsed from RSS feeds"):
        news.fetch_feed_articles(max_articles=10)
    out = capsys.readouterr().out
    for source, _ in news.RSS_FEEDS:
        assert f"::warning::Fuente {source} devolvió 0 artículos" in out


def test_all_feeds_blocked_names_the_blocked_sources_in_the_error(monkeypatch):
    """If EVERY feed blocks the bot (the real risk from GitHub Actions IPs),
    the run stays red, but the error must say it was a block to the bot and
    which sources: main() never gets to print the summary in that case."""
    monkeypatch.setattr(
        news.requests,
        "get",
        lambda url, headers=None, timeout=None: FakeResponse(403),
    )
    with pytest.raises(RuntimeError) as excinfo:
        news.fetch_feed_articles(max_articles=10, counts=Counter())
    message = str(excinfo.value)
    assert message.startswith("0 articles parsed from RSS feeds")
    assert "bloquean al bot" in message
    for source, _ in news.RSS_FEEDS:
        assert source in message


def test_only_the_feeds_that_blocked_are_named_in_the_error(monkeypatch):
    def fake_get(url, headers=None, timeout=None):
        if "espn" in url:
            return FakeResponse(403)
        return FakeResponse(200, b"")

    monkeypatch.setattr(news.requests, "get", fake_get)
    with pytest.raises(RuntimeError) as excinfo:
        news.fetch_feed_articles(max_articles=10)
    message = str(excinfo.value)
    assert "bloquean al bot: ESPN Deportes" in message
    assert "Marca" not in message
    assert "UFC Español" not in message


def test_ufcespanol_feed_parses_spanish_dates_and_has_no_feed_images(monkeypatch):
    def fake_get(url, headers=None, timeout=None):
        if "ufcespanol" in url:
            return FakeResponse(200, UFC_ESPANOL_RSS)
        return FakeResponse(403)

    monkeypatch.setattr(news.requests, "get", fake_get)

    articles, fetched_by_source = news.fetch_feed_articles(max_articles=10)

    assert fetched_by_source == {"ESPN Deportes": 0, "Marca": 0, "UFC Español": 3}
    assert [a.source for a in articles] == ["UFC Español"] * 3
    by_url = {a.url: a for a in articles}
    topuria = by_url["https://www.ufcespanol.com/news/topuria-madrid"]
    assert topuria.published_at == datetime(2026, 7, 19, 5, 44, 56, tzinfo=timezone.utc)
    moreno = by_url["https://www.ufcespanol.com/news/moreno-titulo"]
    assert moreno.published_at == datetime(2026, 1, 18, 10, 0, 0, tzinfo=timezone.utc)
    # Broken date: the ARTICLE stays, only the date is dropped.
    broken = by_url["https://www.ufcespanol.com/news/fecha-rota"]
    assert broken.published_at is None
    # The feed ships no images; production falls back to fetch_og_image.
    assert all(a.image_url is None for a in articles)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # Real shape observed in the feed: Spanish day, single-digit hour.
        ("Dom, 19 Jul 2026 5:44:56 GMT", datetime(2026, 7, 19, 5, 44, 56, tzinfo=timezone.utc)),
        # Accented and unaccented day forms.
        ("Sáb, 18 Ene 2026 10:00:00 GMT", datetime(2026, 1, 18, 10, 0, 0, tzinfo=timezone.utc)),
        ("Sab, 18 Ene 2026 10:00:00 GMT", datetime(2026, 1, 18, 10, 0, 0, tzinfo=timezone.utc)),
        ("Mié, 15 Abr 2026 08:30:00 GMT", datetime(2026, 4, 15, 8, 30, 0, tzinfo=timezone.utc)),
        ("Mie, 15 Abr 2026 08:30:00 GMT", datetime(2026, 4, 15, 8, 30, 0, tzinfo=timezone.utc)),
        # "Mar" is Tuesday before the comma but March in the month slot: the
        # translation must convert the day WITHOUT corrupting the month.
        ("Mar, 03 Mar 2026 12:00:00 GMT", datetime(2026, 3, 3, 12, 0, 0, tzinfo=timezone.utc)),
        ("Lun, 10 Ago 2026 23:59:59 GMT", datetime(2026, 8, 10, 23, 59, 59, tzinfo=timezone.utc)),
        ("Vie, 25 Dic 2026 07:00:00 GMT", datetime(2026, 12, 25, 7, 0, 0, tzinfo=timezone.utc)),
        ("Jue, 12 Nov 2026 18:15:00 GMT", datetime(2026, 11, 12, 18, 15, 0, tzinfo=timezone.utc)),
        # English dates (ESPN/Marca) must keep parsing unchanged.
        ("Wed, 01 Jul 2026 12:00:00 GMT", datetime(2026, 7, 1, 12, 0, 0, tzinfo=timezone.utc)),
    ],
)
def test_parse_published_at_spanish_and_english(raw, expected):
    assert news._parse_published_at(raw) == expected


@pytest.mark.parametrize("raw", [None, "", "esto no es una fecha", "Xyz, 99 Foo 20xx"])
def test_parse_published_at_tolerant_fallback(raw):
    # Unparseable -> None (article kept, published_at nullable), never raises.
    assert news._parse_published_at(raw) is None


def test_build_summary_includes_per_source_breakdown():
    counts = Counter(
        {
            "fetched": 41,
            "fetched_ESPN Deportes": 38,
            "fetched_Marca": 3,
            "fetched_UFC Español": 0,
            "stored": 5,
        }
    )
    summary = json.loads(news._build_summary(counts))
    assert summary["fetched_by_source"] == {
        "ESPN Deportes": 38,
        "Marca": 3,
        "UFC Español": 0,
    }
    assert summary["fetched"] == 41


# ---------------------------------------------------------------- imagenes
#
# 🪤 EL RSS DE MARCA MIENTE A VECES. El 15-ago-2026 la portada publicaba una
# noticia titulada "Asi fue el ultimo e intenso cara a cara entre Makhachev y
# Garry antes del UFC 330" ILUSTRADA CON UNA FOTO DE UN PARTIDO DE FUTBOL. La
# foto no era un error nuestro: el propio <media:content> del feed de Marca
# apuntaba a /imagenes/2018/05/27/15274426266232.jpg, una imagen de hace ocho
# anos. La pagina del articulo declaraba la correcta en su og:image.
#
# El scraper hacia `article.image_url or fetch_og_image(article.url)`: se
# quedaba con la del feed y NUNCA llegaba a mirar la buena. Ahora es al reves.
# El og:image es lo que el medio declara como imagen DE ESE articulo; el feed es
# la reserva para cuando la pagina no lo trae.


def test_la_imagen_sale_del_og_image_y_no_de_la_del_feed(monkeypatch):
    """El caso real de Marca: el feed trae una foto de 2018, la pagina la buena."""
    del monkeypatch  # la funcion bajo prueba no toca red: se le inyecta el fetcher
    DEL_FEED = "https://objetos.estaticos-marca.com/assets/multimedia/imagenes/2018/05/27/15274426266232.jpg"
    DE_LA_PAGINA = "https://objetos-xlk.estaticos-marca.com/files/article_main_microformat/uploads/2026/08/15/6a800c1f79554.jpeg"

    elegida = news.pick_image_url(
        feed_image=DEL_FEED,
        url="https://www.marca.com/combates-ufc/2026/08/15/x.html",
        fetch_og=lambda _url: DE_LA_PAGINA,
    )
    assert elegida == DE_LA_PAGINA


def test_si_la_pagina_no_declara_imagen_se_usa_la_del_feed():
    """La reserva. Sin esto, quitar la preferencia dejaria noticias sin foto."""
    DEL_FEED = "https://ejemplo/foto.jpg"
    assert news.pick_image_url(feed_image=DEL_FEED, url="https://x/y", fetch_og=lambda _u: None) == DEL_FEED


def test_sin_ninguna_de_las_dos_no_se_inventa_nada():
    assert news.pick_image_url(feed_image=None, url="https://x/y", fetch_og=lambda _u: None) is None


def test_si_el_feed_no_trae_imagen_igual_se_pide_la_pagina():
    """Es lo que ya pasaba con UFC Espanol, cuyo feed no lleva imagenes."""
    assert (
        news.pick_image_url(feed_image=None, url="https://x/y", fetch_og=lambda _u: "https://ok/f.jpg")
        == "https://ok/f.jpg"
    )


def test_un_og_image_roto_no_tumba_la_noticia():
    """fetch_og_image ya traga sus excepciones, pero si alguna se escapa la
    noticia tiene que entrar igual con la imagen del feed en vez de perderse."""
    def revienta(_url):
        raise RuntimeError("WAF 403")

    assert news.pick_image_url(feed_image="https://ejemplo/foto.jpg", url="https://x/y", fetch_og=revienta) == "https://ejemplo/foto.jpg"


def test_marca_reads_the_live_ufc_feed_not_the_frozen_mma_one():
    # 6-nov-2026: Marca stopped updating rss/mma.xml (lastBuildDate frozen at
    # Fri, 06 Nov 2026 16:25 +0100) and moved its UFC coverage to
    # rss/combates-ufc.xml, the feed marca.com/combates-ufc.html now declares.
    # The run stayed GREEN — the frozen feed still served 38 old articles — and
    # 23 Marca stories went missing, the Nurmagomedov–Dvalishvili altercation
    # of 11-nov among them. Pinned so nobody "restores" the dead URL.
    marca = dict(news.RSS_FEEDS)["Marca"]
    assert marca == "https://e00-marca.uecdn.es/rss/combates-ufc.xml"


# ------------------------------------------------- codex review (7-dic-2026)


def test_og_image_block_warning_never_logs_url_credentials(monkeypatch, caplog):
    """The WARNING names the host only: netloc would carry user:password if a
    feed ever published a link with userinfo, and the run log is public."""
    monkeypatch.setattr(
        news.requests,
        "get",
        lambda url, headers=None, timeout=None: FakeResponse(403, b"no"),
    )
    with caplog.at_level(logging.WARNING, logger=news.LOGGER.name):
        news.fetch_og_image(
            "https://someuser:s3cr3t@www.ufcespanol.com:8443/news/x",
            counts=Counter(),
        )
    messages = [r.getMessage() for r in caplog.records]
    assert any("www.ufcespanol.com" in m for m in messages), messages
    assert not any("s3cr3t" in m or "someuser" in m for m in messages), messages


def test_a_429_is_a_rate_limit_not_a_bot_block(monkeypatch, caplog, capsys):
    """429 is "too many requests, try later", not "this source refuses the
    bot": it gets its own counter and its own wording in the WARNING."""

    def fake_get(url, headers=None, timeout=None):
        if "espndeportes" in url:
            return FakeResponse(429, b"slow down")
        return FakeResponse(200, VALID_RSS)

    monkeypatch.setattr(news.requests, "get", fake_get)
    counts = Counter()
    with caplog.at_level(logging.WARNING, logger=news.LOGGER.name):
        articles, fetched_by_source = news.fetch_feed_articles(
            max_articles=10, counts=counts
        )

    assert len(articles) == 2
    assert fetched_by_source["ESPN Deportes"] == 0
    assert counts["rate_limited_ESPN Deportes"] == 1
    assert counts["blocked_ESPN Deportes"] == 0
    warnings = [
        r.getMessage() for r in caplog.records if r.levelno == logging.WARNING
    ]
    assert any(
        "ESPN Deportes" in m and "429" in m and "limita" in m for m in warnings
    ), warnings
    assert not any("bloquea al bot" in m for m in warnings), warnings
    out = capsys.readouterr().out
    assert "::warning::Fuente ESPN Deportes devolvió 0 artículos" in out


def test_summary_reports_rate_limits_apart_from_blocks():
    counts = Counter(
        {
            "fetched": 2,
            "fetched_Marca": 2,
            "blocked_ESPN Deportes": 1,
            "rate_limited_UFC Español": 1,
            "og_image_blocked": 3,
            "og_image_rate_limited": 2,
        }
    )
    summary = json.loads(news._build_summary(counts))
    assert summary["blocked_by_source"] == {"ESPN Deportes": 1}
    assert summary["rate_limited_by_source"] == {"UFC Español": 1}
    assert summary["og_image_blocked"] == 3
    assert summary["og_image_rate_limited"] == 2
    assert summary["fetched_by_source"] == {"Marca": 2}


def test_all_feeds_rate_limited_says_so_in_the_error(monkeypatch):
    monkeypatch.setattr(
        news.requests,
        "get",
        lambda url, headers=None, timeout=None: FakeResponse(429, b"slow down"),
    )
    with pytest.raises(RuntimeError) as excinfo:
        news.fetch_feed_articles(max_articles=10, counts=Counter())
    message = str(excinfo.value)
    assert message.startswith("0 articles parsed from RSS feeds")
    assert "bloquean al bot" not in message
    assert "HTTP 429" in message
    for source, _ in news.RSS_FEEDS:
        assert source in message


def test_mixed_blocks_and_rate_limits_are_named_apart_in_the_error(monkeypatch):
    def fake_get(url, headers=None, timeout=None):
        if "espn" in url:
            return FakeResponse(403)
        if "marca" in url:
            return FakeResponse(429)
        return FakeResponse(202, b"")

    monkeypatch.setattr(news.requests, "get", fake_get)
    with pytest.raises(RuntimeError) as excinfo:
        news.fetch_feed_articles(max_articles=10)
    message = str(excinfo.value)
    assert "bloquean al bot: ESPN Deportes, UFC Español" in message
    assert "HTTP 429): Marca" in message


def test_og_image_rate_limited_has_its_own_counter(monkeypatch, caplog):
    monkeypatch.setattr(
        news.requests,
        "get",
        lambda url, headers=None, timeout=None: FakeResponse(429, b"later"),
    )
    counts = Counter()
    with caplog.at_level(logging.WARNING, logger=news.LOGGER.name):
        image = news.fetch_og_image(
            "https://www.ufcespanol.com/news/x", counts=counts
        )
    assert image is None
    assert counts["og_image_rate_limited"] == 1
    assert counts["og_image_blocked"] == 0
    messages = [r.getMessage() for r in caplog.records]
    assert any("www.ufcespanol.com" in m and "429" in m for m in messages)
    assert not any("bloquea al bot" in m for m in messages)
