from __future__ import annotations

import argparse
import json
import logging
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from difflib import get_close_matches
from email.utils import parsedate_to_datetime
from html import unescape
from urllib.parse import urlsplit

import feedparser
import requests
from anthropic import Anthropic

from .config import get_settings
from .db import connect
from .identity import BOT_USER_AGENT
from .logging_config import configure_logging
from .matching import IDENTITY_THRESHOLD, alnum_name as _normalize_name, ratio
from .repositories.fighters import FighterMatchRecord, get_all_fighters
from .repositories.news import NewsArticleRecord, get_existing_news_urls, upsert_news_article


LOGGER = logging.getLogger(__name__)
# Identity matching: tagging an article with the wrong fighter_id, so keep the
# strict cutoff. See src/scrapers/matching.py for the threshold policy.
FUZZY_MATCH_THRESHOLD = IDENTITY_THRESHOLD
MAX_SUMMARY_LENGTH = 4000
CATEGORIES = {
    "fight_announcement",
    "fight_result",
    "injury",
    "ranking_change",
    "interview",
    "transfer",
    "other",
}
# Spanish-language sources (match the Spanish UI). All three are read as the
# project's bot over plain requests — the owner's rule [d-ua]: never disguised
# as a browser. Measured 6-dic-2026 with MMAStatusBot/1.0: ESPN Deportes 200
# (34 items), Marca 200 (50), UFC Español 200 (30), and the article pages 200
# for og:image. If one blocks the bot again, see _BLOCK_STATUSES: it is
# skipped with a WARNING and counted, not impersonated. UFC Español is a
# Drupal RSS with Spanish day/month abbreviations in pubDate (see
# _spanish_rfc822_to_english) and NO images in the feed — its articles fall
# through to fetch_og_image.
# 🪤 Marca froze rss/mma.xml on 6-nov-2026 (it still serves the same 50 old
# items, so the 0-articles alarm never fires) and moved UFC to
# rss/combates-ufc.xml — same CDN, same /combates-ufc/ article URLs, so the
# URL dedup keeps working across the switch.
RSS_FEEDS = (
    ("ESPN Deportes", "https://espndeportes.espn.com/espn/rss/mma/news"),
    ("Marca", "https://e00-marca.uecdn.es/rss/combates-ufc.xml"),
    ("UFC Español", "https://www.ufcespanol.com/rss/news"),
)
# The bot's identity plus an RSS Accept (feedparser's own default UA is
# blocked outright, so the fetch is ours, not feedparser's).
_RSS_HEADERS = {
    "User-Agent": BOT_USER_AGENT,
    "Accept": "application/rss+xml, application/xml;q=0.9, */*;q=0.8",
}
# Answers that mean "this source refuses the bot", as opposed to "it is down"
# (5xx, timeouts). 202 is how ESPN Deportes blocked from 30-jun-2026: HTTP 202
# with an EMPTY body, which feedparser parses cleanly to 0 entries.
_BLOCK_STATUSES = frozenset({401, 403})
# 429 is "too many requests, come back later": a temporary rate limit, not a
# refusal of the bot. Same degradation (skip + WARNING, no disguise), but its
# own counter so the run summary does not report a throttle as a block.
_RATE_LIMIT_STATUS = 429


def _is_bot_block(response) -> bool:
    if response.status_code in _BLOCK_STATUSES:
        return True
    return response.status_code == 202 and not (response.content or b"").strip()


def _is_rate_limited(response) -> bool:
    return response.status_code == _RATE_LIMIT_STATUS


@dataclass(frozen=True)
class FeedArticle:
    source: str
    title: str
    summary: str | None
    url: str
    published_at: datetime | None
    image_url: str | None = None


@dataclass(frozen=True)
class ClassificationResult:
    fighters: list[str]
    category: str


def scrape_news(max_articles: int = 100) -> Counter:
    settings = get_settings()
    counts: Counter = Counter()
    classifier = NewsClassifier(settings.anthropic_api_key)
    with connect(settings.database_url) as connection:
        fighters = get_all_fighters(connection)
        exact_name_index = _build_exact_name_index(fighters)
        normalized_name_index = _build_normalized_name_index(fighters)
        existing_urls = get_existing_news_urls(connection)
        articles, fetched_by_source = fetch_feed_articles(
            max_articles=max_articles, counts=counts
        )
        counts["fetched"] = len(articles)
        for source, fetched in fetched_by_source.items():
            counts[f"fetched_{source}"] = fetched
        for article in articles:
            if article.url in existing_urls:
                counts["skipped_existing"] += 1
                continue
            classification = classifier.classify(article, fighters)
            fighter_id = _match_first_fighter_id(classification.fighters, exact_name_index, normalized_name_index)
            if fighter_id is not None:
                counts["linked"] += 1
            record = NewsArticleRecord(
                headline=article.title,
                summary=article.summary,
                source=article.source,
                url=article.url,
                published_at=article.published_at,
                fighter_id=fighter_id,
                category=classification.category,
                relevance=_calculate_relevance(classification.category, fighter_id),
                image_url=pick_image_url(
                    article.image_url,
                    article.url,
                    fetch_og=lambda page_url: fetch_og_image(page_url, counts=counts),
                ),
            )
            upsert_news_article(connection, record)
            connection.commit()
            existing_urls.add(article.url)
            counts["stored"] += 1
            counts[f"category_{classification.category}"] += 1
            if classifier.used_claude:
                counts["classified_claude"] += 1
            else:
                counts["classified_fallback"] += 1
    return counts


class NewsClassifier:
    def __init__(self, anthropic_api_key: str | None) -> None:
        self.client = Anthropic(api_key=anthropic_api_key) if anthropic_api_key else None
        self.used_claude = False

    def classify(self, article: FeedArticle, fighters: list[FighterMatchRecord]) -> ClassificationResult:
        self.used_claude = False
        if self.client is not None:
            try:
                result = self._classify_with_claude(article)
                self.used_claude = True
                return result
            except Exception as exc:
                LOGGER.warning("Claude classification failed for %s: %s", article.url, exc)
        return _classify_with_fallback(article, fighters)

    def _classify_with_claude(self, article: FeedArticle) -> ClassificationResult:
        prompt = (
            "You are classifying MMA news. Return JSON only with keys "
            "\"fighters\" and \"category\". Category must be one of "
            "[fight_announcement, fight_result, injury, ranking_change, interview, transfer, other]. "
            f"Title: {article.title}\n"
            f"Summary: {article.summary or ''}"
        )
        response = self.client.messages.create(
            # Haiku: clasificar (extraer nombres + categoria de un enum) es una
            # tarea simple de alto volumen; ~5x mas barato que Sonnet sin perder
            # calidad aqui, y con el fallback por palabras clave de red de seguridad.
            model="claude-haiku-4-5",
            max_tokens=200,
            # Sin `temperature`: el SDK 1.x de anthropic lo elimino y la llamada
            # revienta con TypeError. Ver el comentario largo en enrich_facts.py.
            messages=[{"role": "user", "content": prompt}],
        )
        text = "".join(block.text for block in response.content if getattr(block, "type", "") == "text").strip()
        payload = _extract_json_object(text)
        fighters = [str(name).strip() for name in payload.get("fighters", []) if str(name).strip()]
        category = str(payload.get("category", "other")).strip()
        if category not in CATEGORIES:
            category = "other"
        return ClassificationResult(fighters=fighters, category=category)


def _extract_json_object(text: str) -> dict:
    """Extract the first JSON object from a model response.

    Claude wraps its answer in markdown fences (```json ... ```) or adds prose
    around it, so a bare json.loads fails with "Expecting value: line 1 column 1"
    (every classification in CI hit this and degraded to the keyword fallback).
    Strip fences, take the first '{' .. last '}' range and parse that; anything
    unparseable raises ValueError so callers keep their existing fallback path.
    """
    cleaned = re.sub(r"```(?:json)?", "", text)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start == -1 or end <= start:
        raise ValueError(f"no JSON object found in model response: {text[:200]!r}")
    try:
        payload = json.loads(cleaned[start : end + 1])
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON object in model response: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("model response JSON is not an object")
    return payload


def fetch_feed_articles(
    max_articles: int, counts: Counter | None = None
) -> tuple[list[FeedArticle], dict[str, int]]:
    """Fetch every configured feed; return (articles, parsed count per source).

    The per-source counts are pre-dedup/pre-truncation so the run summary shows
    what each feed actually served — a single feed silently dropping to 0 was
    invisible when only the global total was reported.

    A feed that refuses the bot (see _is_bot_block) is skipped with a WARNING
    and ``counts["blocked_<source>"]`` — never retried disguised as a browser.
    A 429 is skipped the same way but counted as ``rate_limited_<source>``.
    """
    articles: list[FeedArticle] = []
    fetched_by_source: dict[str, int] = {source: 0 for source, _ in RSS_FEEDS}
    blocked_sources: list[str] = []
    rate_limited_sources: list[str] = []
    per_feed_limit = max(25, max_articles // len(RSS_FEEDS) + 5)
    for source, url in RSS_FEEDS:
        try:
            response = requests.get(url, headers=_RSS_HEADERS, timeout=20)
            if _is_rate_limited(response):
                LOGGER.warning(
                    "Fuente %s limita las peticiones (HTTP %s): se sigue sin "
                    "ella en esta pasada",
                    source,
                    response.status_code,
                )
                rate_limited_sources.append(source)
                if counts is not None:
                    counts[f"rate_limited_{source}"] += 1
                continue
            if _is_bot_block(response):
                LOGGER.warning(
                    "Fuente %s bloquea al bot (HTTP %s): se sigue sin ella, "
                    "sin suplantar un navegador",
                    source,
                    response.status_code,
                )
                blocked_sources.append(source)
                if counts is not None:
                    counts[f"blocked_{source}"] += 1
                continue
            response.raise_for_status()
        except requests.RequestException as exc:
            # One blocked/down feed must not kill the others; the zero-articles
            # guard below still fails the run if EVERY feed comes back empty.
            LOGGER.warning("Feed fetch failed for %s: %s", source, exc)
            continue
        parsed = feedparser.parse(response.content)
        if getattr(parsed, "bozo", False):
            LOGGER.warning("Feed parse issue for %s: %s", source, getattr(parsed, "bozo_exception", "unknown"))
        for entry in parsed.entries[:per_feed_limit]:
            article = _entry_to_article(source, entry)
            if article is not None:
                articles.append(article)
                fetched_by_source[source] += 1
    for source, fetched in fetched_by_source.items():
        if fetched == 0:
            # GitHub Actions annotation: shows up in the run UI/summary without
            # failing the job, so a single dead feed is visible immediately
            # instead of hiding behind the healthy feeds' green total.
            print(f"::warning::Fuente {source} devolvió 0 artículos")
    if not articles:
        # A block page / empty body parses "cleanly" to 0 entries; without this
        # guard the workflow ends GREEN with "fetched": 0 and nobody notices.
        # The run summary never prints when this raises, so the error itself
        # names the feeds that refused the bot (the [d-ua] degradation).
        reasons = []
        if blocked_sources:
            reasons.append("bloquean al bot: " + ", ".join(blocked_sources))
        if rate_limited_sources:
            reasons.append(
                "limitan las peticiones (HTTP 429): "
                + ", ".join(rate_limited_sources)
            )
        if reasons:
            raise RuntimeError(
                "0 articles parsed from RSS feeds - " + "; ".join(reasons)
            )
        raise RuntimeError("0 articles parsed from RSS feeds - upstream blocked or format changed")
    articles.sort(key=lambda item: item.published_at or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    deduped: list[FeedArticle] = []
    seen_urls: set[str] = set()
    for article in articles:
        if article.url in seen_urls:
            continue
        seen_urls.add(article.url)
        deduped.append(article)
        if len(deduped) >= max_articles:
            break
    return deduped, fetched_by_source


def _entry_to_article(source: str, entry) -> FeedArticle | None:
    title = _clean_text(getattr(entry, "title", None))
    url = _clean_text(getattr(entry, "link", None))
    if not title or not url:
        return None
    summary = _clean_summary(getattr(entry, "summary", None) or getattr(entry, "description", None))
    published_at = _parse_published_at(
        getattr(entry, "published", None)
        or getattr(entry, "updated", None)
        or getattr(entry, "pubDate", None)
    )
    return FeedArticle(
        source=source,
        title=title,
        summary=summary,
        url=url,
        published_at=published_at,
        image_url=_extract_image_url(entry),
    )


IMAGE_EXT_RE = re.compile(r"\.(?:jpe?g|png|webp|gif|avif)(?:\?|$)", re.IGNORECASE)
IMG_TAG_RE = re.compile(r"""<img[^>]+src=["']([^"']+)["']""", re.IGNORECASE)


def _is_http_url(url: object) -> bool:
    return isinstance(url, str) and url.startswith(("http://", "https://"))


def _looks_like_image(url: object) -> bool:
    return isinstance(url, str) and IMAGE_EXT_RE.search(url) is not None


def _clean_image_url(raw: object) -> str | None:
    """Decode HTML entities (e.g. ``&amp;`` in og:image query params) and keep
    only absolute http(s) URLs. Browsers don't decode entities inside an <img>
    src that arrives as an attribute string, so an un-decoded URL would 404."""
    if not isinstance(raw, str):
        return None
    cleaned = unescape(raw).strip()
    return cleaned if _is_http_url(cleaned) else None


def _extract_image_url(entry) -> str | None:
    """Best-effort image extraction from an RSS entry across the common feed shapes."""
    candidates: list[tuple[object, object]] = []
    for media in getattr(entry, "media_content", None) or []:
        if isinstance(media, dict):
            candidates.append((media.get("url"), media.get("type")))
    for thumb in getattr(entry, "media_thumbnail", None) or []:
        if isinstance(thumb, dict):
            candidates.append((thumb.get("url"), "image/"))
    for link in getattr(entry, "links", None) or []:
        if isinstance(link, dict):
            candidates.append((link.get("href"), link.get("type")))
    for enclosure in getattr(entry, "enclosures", None) or []:
        if isinstance(enclosure, dict):
            candidates.append((enclosure.get("href") or enclosure.get("url"), enclosure.get("type")))
    for url, mime in candidates:
        if not _is_http_url(url):
            continue
        if (isinstance(mime, str) and mime.startswith("image/")) or _looks_like_image(url):
            return _clean_image_url(url)
    # Fallback: first <img> in the content/summary HTML.
    html = ""
    content = getattr(entry, "content", None)
    if isinstance(content, (list, tuple)) and content and isinstance(content[0], dict):
        html = content[0].get("value", "") or ""
    if not html:
        html = getattr(entry, "summary", None) or getattr(entry, "description", None) or ""
    match = IMG_TAG_RE.search(html)
    if match:
        return _clean_image_url(match.group(1))
    return None


OG_IMAGE_RES = (
    re.compile(
        r"""<meta[^>]+(?:property|name)=["'](?:og:image(?::url)?|twitter:image(?::src)?)["'][^>]*\scontent=["']([^"']+)["']""",
        re.IGNORECASE,
    ),
    re.compile(
        r"""<meta[^>]+content=["']([^"']+)["'][^>]*(?:property|name)=["'](?:og:image(?::url)?|twitter:image(?::src)?)["']""",
        re.IGNORECASE,
    ),
)
_OG_HEADERS = {"User-Agent": BOT_USER_AGENT}


def pick_image_url(
    feed_image: str | None,
    url: str,
    fetch_og: Callable[[str], str | None] = None,  # type: ignore[assignment]
) -> str | None:
    """La imagen de una noticia: primero la que declara la PAGINA, luego la del feed.

    🪤 EL ORDEN ES EL ARREGLO, y viene de un caso real. El 15-ago-2026 la
    portada publicaba "Asi fue el ultimo e intenso cara a cara entre Makhachev y
    Garry antes del UFC 330" ilustrada con UNA FOTO DE UN PARTIDO DE FUTBOL. No
    era cosa nuestra: el <media:content> del propio feed de Marca apuntaba a
    /imagenes/2018/05/27/15274426266232.jpg, de ocho anos antes, mientras la
    pagina del articulo declaraba la buena en su og:image.

    Aqui se hacia ``article.image_url or fetch_og_image(article.url)``, o sea el
    feed mandaba y la pagina solo se consultaba si el feed venia vacio. Se
    invierte: el og:image es lo que el MEDIO declara como imagen DE ESE
    articulo, y el feed queda de reserva para cuando la pagina no trae ninguna.

    Medido sobre las 25 ultimas noticias de Marca: en 19 las dos apuntan a la
    misma foto (distinto CDN, misma fecha en la ruta), en 6 difieren y en 1 la
    del feed era de otro deporte. Invertir el orden no cambia nada en el caso
    normal y arregla el raro.

    Coste: una peticion HTTP por noticia NUEVA (las ya guardadas se saltan antes
    de llegar aqui), unas 15 por pasada.

    ``fetch_og`` se inyecta para poder probar esto sin red. Si revienta, la
    noticia entra igual con la imagen del feed: perder una foto es malo, perder
    la noticia entera es peor.
    """
    if fetch_og is None:
        fetch_og = fetch_og_image
    try:
        de_la_pagina = fetch_og(url)
    except Exception as exc:  # noqa: BLE001 - una foto no puede tumbar una noticia
        LOGGER.debug("og:image fallo para %s: %s", url, exc)
        de_la_pagina = None
    return de_la_pagina or feed_image


def fetch_og_image(
    url: str, timeout: int = 10, counts: Counter | None = None
) -> str | None:
    """Fetch an article page and return its og:image / twitter:image, if any.

    UFC Español's feed carries no images, so EVERY image for that source comes
    from this fetch. If the page refuses the bot the article keeps the feed's
    image (or none): WARNING + ``counts["og_image_blocked"]``, no disguise.
    """
    if not _is_http_url(url):
        return None
    try:
        response = requests.get(url, headers=_OG_HEADERS, timeout=timeout)
        if _is_rate_limited(response):
            LOGGER.warning(
                "og:image: %s limita las peticiones (HTTP %s): la noticia "
                "entra sin la foto de la página",
                urlsplit(url).hostname,
                response.status_code,
            )
            if counts is not None:
                counts["og_image_rate_limited"] += 1
            return None
        if _is_bot_block(response):
            LOGGER.warning(
                "og:image: %s bloquea al bot (HTTP %s): la noticia entra "
                "sin la foto de la página",
                # hostname, not netloc: netloc keeps any user:password@ the
                # feed's link carried, and this log is public.
                urlsplit(url).hostname,
                response.status_code,
            )
            if counts is not None:
                counts["og_image_blocked"] += 1
            return None
        response.raise_for_status()
        html = response.text[:300_000]
    except Exception as exc:  # noqa: BLE001 - network/parse issues are non-fatal
        LOGGER.debug("og:image fetch failed for %s: %s", url, exc)
        return None
    for pattern in OG_IMAGE_RES:
        match = pattern.search(html)
        if match:
            cleaned = _clean_image_url(match.group(1))
            if cleaned:
                return cleaned
    return None


# Spanish RFC-822 abbreviations (UFC Español pubDate: "Dom, 19 Jul 2026 ...").
# Days: with AND without accent (feeds are inconsistent about "Mié"/"Sáb").
# Months: only the four whose abbreviation differs from English (Ene/Abr/Ago/
# Dic) — the rest (incl. "Mar" = marzo) already match the English form.
_SPANISH_DAYS = {
    "lun": "Mon",
    "mar": "Tue",
    "mié": "Wed",
    "mie": "Wed",
    "jue": "Thu",
    "vie": "Fri",
    "sáb": "Sat",
    "sab": "Sat",
    "dom": "Sun",
}
_SPANISH_MONTHS = {"ene": "Jan", "abr": "Apr", "ago": "Aug", "dic": "Dec"}
# Position-aware on purpose: "Mar" is Tuesday BEFORE the comma but March
# between day-number and year ("Mar, 03 Mar 2026") — a blind replace of every
# "Mar" would corrupt the month. [^\W\d_] = any unicode letter (covers á/é).
_DAY_PREFIX_RE = re.compile(r"^\s*([^\W\d_]+)\s*,")
_MONTH_TOKEN_RE = re.compile(r"(\d{1,2}\s+)([^\W\d_]+)(\s+\d{2,4})")


def _spanish_rfc822_to_english(value: str) -> str:
    """Map Spanish day/month abbreviations to English so RFC-822 parsing works."""
    value = _DAY_PREFIX_RE.sub(
        lambda m: _SPANISH_DAYS.get(m.group(1).casefold(), m.group(1)) + ",",
        value,
        count=1,
    )
    return _MONTH_TOKEN_RE.sub(
        lambda m: m.group(1) + _SPANISH_MONTHS.get(m.group(2).casefold(), m.group(2)) + m.group(3),
        value,
        count=1,
    )


def _parse_published_at(value: str | None) -> datetime | None:
    if not value:
        return None
    for candidate in (value, _spanish_rfc822_to_english(value)):
        try:
            parsed = parsedate_to_datetime(candidate)
        except Exception:
            continue
        if parsed is None:  # older Pythons return None instead of raising
            continue
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed
    # Unparseable even after translation: keep the article, drop only the date
    # (published_at is nullable; sorting falls back to datetime.min).
    return None


def _classify_with_fallback(article: FeedArticle, fighters: list[FighterMatchRecord]) -> ClassificationResult:
    text = f"{article.title} {article.summary or ''}"
    lowered = text.casefold()
    fighters_found = _extract_fighter_names_from_text(text, fighters)
    if any(token in lowered for token in (" vs ", "versus", "bout", "booked", "set to face", "fight announced")):
        category = "fight_announcement"
    elif any(token in lowered for token in ("defeats", "defeat", "stops", "submits", "knocks out", "wins", "result")):
        category = "fight_result"
    elif any(token in lowered for token in ("injury", "injured", "out of", "withdraws", "withdrawn")):
        category = "injury"
    elif any(token in lowered for token in ("rankings", "ranking", "moves up", "drops to", "pound-for-pound")):
        category = "ranking_change"
    elif any(token in lowered for token in ("signs", "signed", "joins", "leaves", "released", "free agent")):
        category = "transfer"
    elif any(token in lowered for token in ("says", "interview", "talks", "speaks", "reacts", "media")):
        category = "interview"
    else:
        category = "other"
    return ClassificationResult(fighters=fighters_found, category=category)


def _extract_fighter_names_from_text(text: str, fighters: list[FighterMatchRecord]) -> list[str]:
    normalized_text = _normalize_name(text)
    matches: list[str] = []
    for fighter in fighters:
        normalized_name = _normalize_name(fighter.name)
        if normalized_name and normalized_name in normalized_text:
            matches.append(fighter.name)
            if len(matches) >= 4:
                break
    return matches


def _build_name_index(
    fighters: list[FighterMatchRecord],
    key_func: Callable[[str], str],
) -> dict[str, FighterMatchRecord | None]:
    """Index fighters by ``key_func(name)``, tombstoning homonym collisions.

    A plain dict keyed by name silently lets one of two distinct fighters who
    share a name overwrite the other (issue #6), so an article gets tagged with
    the wrong fighter_id. Ambiguous keys are stored as ``None`` and fall through
    to "no match". Mirrors the policy in src/scrapers/espn.py.
    """
    index: dict[str, FighterMatchRecord | None] = {}
    for fighter in fighters:
        if not fighter.name:
            continue
        key = key_func(fighter.name)
        if not key:
            continue
        if key in index:
            existing = index[key]
            if existing is not None and existing.id != fighter.id:
                index[key] = None  # burn the homonym key
            continue
        index[key] = fighter
    return index


def _build_exact_name_index(fighters: list[FighterMatchRecord]) -> dict[str, FighterMatchRecord | None]:
    return _build_name_index(fighters, str.casefold)


def _build_normalized_name_index(fighters: list[FighterMatchRecord]) -> dict[str, FighterMatchRecord | None]:
    return _build_name_index(fighters, _normalize_name)


def _match_first_fighter_id(
    fighter_names: list[str],
    exact_name_index: dict[str, FighterMatchRecord | None],
    normalized_name_index: dict[str, FighterMatchRecord | None],
) -> int | None:
    for fighter_name in fighter_names:
        matched = _match_fighter(fighter_name, exact_name_index, normalized_name_index)
        if matched is not None:
            return matched.id
    return None


def _match_fighter(
    full_name: str,
    exact_name_index: dict[str, FighterMatchRecord | None],
    normalized_name_index: dict[str, FighterMatchRecord | None],
) -> FighterMatchRecord | None:
    exact_match = exact_name_index.get(full_name.casefold())
    if exact_match is not None:
        return exact_match
    normalized_name = _normalize_name(full_name)
    normalized_match = normalized_name_index.get(normalized_name)
    if normalized_match is not None:
        return normalized_match
    live_keys = [key for key, value in normalized_name_index.items() if value is not None]
    candidates = get_close_matches(normalized_name, live_keys, n=1, cutoff=FUZZY_MATCH_THRESHOLD)
    if not candidates:
        return None
    candidate_name = candidates[0]
    similarity = ratio(normalized_name, candidate_name)
    if similarity < FUZZY_MATCH_THRESHOLD:
        return None
    return normalized_name_index[candidate_name]


def _clean_text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


# Marca closes every <description> with "&nbsp;<a href=...> Leer </a>"; once
# the tags are gone only a trailing "Leer" (or "Leer más") is left. [i4]
TRAILING_READ_MORE_RE = re.compile(r"\s*\bLeer(?:\s+más)?\s*$")


def _clean_summary(value: object) -> str | None:
    """Feed HTML -> plain text: no tags, entities decoded, no trailing "Leer"."""
    text = _clean_text(value)
    if not text:
        return None
    text = re.sub(r"<[^>]+>", " ", text)
    # Two passes: Marca sometimes double-escapes ("&amp;nbsp;").
    text = unescape(unescape(text))
    # Escaped markup ("&lt;a href=...&gt;") only becomes a tag after unescape.
    text = re.sub(r"<[^>]+>", " ", text)
    text = " ".join(text.split())
    text = TRAILING_READ_MORE_RE.sub("", text).strip()
    return text[:MAX_SUMMARY_LENGTH] or None


def _calculate_relevance(category: str, fighter_id: int | None) -> int:
    base = 80 if fighter_id is not None else 50
    if category in {"fight_announcement", "fight_result", "injury"}:
        return min(100, base + 15)
    if category in {"ranking_change", "transfer", "interview"}:
        return min(100, base + 5)
    return base


def _build_summary(counts: Counter) -> str:
    return json.dumps(
        {
            "fetched": counts["fetched"],
            # Per-feed breakdown so ONE dead feed is visible in the run log even
            # while the healthy feeds keep the global total looking fine.
            "fetched_by_source": {
                key.removeprefix("fetched_"): count
                for key, count in counts.items()
                if key.startswith("fetched_")
            },
            # Sources that refused the bot this run [d-ua]: the owner's rule is
            # to report them, never to come back disguised as a browser.
            "blocked_by_source": {
                key.removeprefix("blocked_"): count
                for key, count in counts.items()
                if key.startswith("blocked_") and count
            },
            "og_image_blocked": counts["og_image_blocked"],
            # 429s: a temporary throttle, reported apart from the blocks.
            "rate_limited_by_source": {
                key.removeprefix("rate_limited_"): count
                for key, count in counts.items()
                if key.startswith("rate_limited_") and count
            },
            "og_image_rate_limited": counts["og_image_rate_limited"],
            "stored": counts["stored"],
            "skipped_existing": counts["skipped_existing"],
            "classified_claude": counts["classified_claude"],
            "classified_fallback": counts["classified_fallback"],
            "linked": counts["linked"],
        },
        indent=2,
        sort_keys=True,
        ensure_ascii=False,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Scrape MMA news from RSS feeds.")
    parser.add_argument("--max-articles", type=int, default=100, help="Maximum number of articles to ingest.")
    args = parser.parse_args()
    configure_logging()
    counts = scrape_news(max_articles=args.max_articles)
    print(_build_summary(counts))


if __name__ == "__main__":
    main()