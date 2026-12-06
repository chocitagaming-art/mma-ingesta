"""The owner's rule for every request the ingest makes [d-ua].

docs/CLAUDE.md §6: whoever asks introduces itself as
``MMAStatusBot/1.0 (+https://mmastatus.app)`` and NOTHING ELSE, and nobody
pretends to be a browser — no Chrome User-Agent, no ``sec-ch-ua`` client
hints, no curl_cffi TLS-fingerprint impersonation.

Measured live on 6-dic-2026, one request per source with the honest UA: the
three news feeds (ESPN Deportes, Marca, UFC Español), the UFC Español and Marca
article pages (og:image), ufc.com and ufcespanol.com rankings, ufc.com events,
athlete pages, photo PNGs, search and event pages, web.archive.org, and
YouTube's RSS and oembed all answer 200. The one exception is ESPN's
``site.api.espn.com`` scoreboard, which 403s ANY custom UA (MMAStatusBot
included), so the ESPN sessions keep sending the HTTP client's own default UA —
honest too, it just isn't ours (see test_espn_user_agent.py).

The static check reads the AST, so comments and docstrings that tell the story
of the old browser disguise do not trip it; only code that would SEND one does.
"""

from __future__ import annotations

import ast
import importlib.util
from pathlib import Path

import pytest

from src.scrapers.identity import BOT_USER_AGENT


REPO = Path(__file__).resolve().parent.parent
SCANNED = sorted(
    [*(REPO / "src").rglob("*.py"), *(REPO / "scripts").rglob("*.py")]
)

# Fragments that only a browser disguise puts in a string the code sends.
BROWSER_MARKERS = (
    "mozilla/",
    "applewebkit",
    "chrome/",
    "safari/",
    "sec-ch-ua",
    "sec-fetch-",
)

# The only values a "User-Agent" header may take in code: the shared constant,
# or Settings.user_agent (which defaults to that same constant).
ALLOWED_UA_VALUES = {
    "BOT_USER_AGENT",
    "settings.user_agent",
    "self._settings.user_agent",
}

HTTP_VERBS = {"get", "post", "put", "patch", "delete", "head", "request"}

# Direct ``requests.<verb>(URL, ...)`` calls allowed to go out WITHOUT
# ``headers=``: only the keyed APIs, which identify us by our API key (The
# Odds API and the YouTube Data API). Everything else must send the bot UA.
# ESPN does not appear here because it goes through a Session (espn.py).
KEYED_API_CALLS = {
    ("src/scrapers/odds.py", "ODDS_API_URL"),
    ("src/scrapers/match_faceoffs.py", "PLAYLIST_ITEMS_ENDPOINT"),
    ("src/scrapers/match_faceoffs.py", "VIDEOS_ENDPOINT"),
    ("src/scrapers/youtube_search.py", "SEARCH_ENDPOINT"),
}


def _where(path: Path) -> str:
    if path.is_relative_to(REPO):
        return path.relative_to(REPO).as_posix()
    return path.name


def _docstring_nodes(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    owners = (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    for node in ast.walk(tree):
        if isinstance(node, owners):
            body = getattr(node, "body", [])
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
            ):
                ids.add(id(body[0].value))
    return ids


def _is_user_agent(value: object) -> bool:
    return str(value).lower() == "user-agent"


def _violations(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    docstrings = _docstring_nodes(tree)
    found: list[str] = []
    where = _where(path)

    for node in ast.walk(tree):
        # 1. Browser fingerprints inside any string the code uses.
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in docstrings
        ):
            lowered = node.value.lower()
            for marker in BROWSER_MARKERS:
                if marker in lowered:
                    found.append(
                        f"{where}:{node.lineno}: cadena con {marker!r}: "
                        f"{node.value[:60]!r}"
                    )
        # 2. TLS impersonation: the curl_cffi package or any impersonate= kwarg.
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] == "curl_cffi":
                    found.append(f"{where}:{node.lineno}: import curl_cffi")
        if (
            isinstance(node, ast.ImportFrom)
            and (node.module or "").split(".")[0] == "curl_cffi"
        ):
            found.append(f"{where}:{node.lineno}: from curl_cffi import ...")
        if isinstance(node, ast.keyword) and node.arg == "impersonate":
            found.append(f"{where}:{node.value.lineno}: impersonate=")
        # 3. A User-Agent header built from anything but the shared identity.
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if (
                    isinstance(key, ast.Constant)
                    and _is_user_agent(key.value)
                    and ast.unparse(value) not in ALLOWED_UA_VALUES
                ):
                    found.append(
                        f"{where}:{key.lineno}: User-Agent = "
                        f"{ast.unparse(value)[:60]}"
                    )
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Subscript)
                    and isinstance(target.slice, ast.Constant)
                    and _is_user_agent(target.slice.value)
                    and ast.unparse(node.value) not in ALLOWED_UA_VALUES
                ):
                    found.append(
                        f"{where}:{node.lineno}: [User-Agent] = "
                        f"{ast.unparse(node.value)[:60]}"
                    )
    return found


def _headerless_requests_calls(path: Path) -> list[str]:
    """``requests.get(URL, ...)`` & co. sent without ``headers=``: they go out
    as ``python-requests/x`` instead of the bot, unless they hit a keyed API."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    where = _where(path)
    found: list[str] = []
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "requests"
            and node.func.attr in HTTP_VERBS
        ):
            continue
        if any(keyword.arg == "headers" for keyword in node.keywords):
            continue
        target = ast.unparse(node.args[0]) if node.args else "?"
        if (where, target) in KEYED_API_CALLS:
            continue
        found.append(
            f"{where}:{node.lineno}: requests.{node.func.attr}({target}) "
            "sin headers"
        )
    return found


def test_the_identity_is_the_owners_exact_string():
    assert BOT_USER_AGENT == "MMAStatusBot/1.0 (+https://mmastatus.app)"


def test_no_module_disguises_itself_as_a_browser_or_builds_another_ua():
    culprits = [line for path in SCANNED for line in _violations(path)]
    assert not culprits, (
        "Regla del dueño: User-Agent MMAStatusBot/1.0 (+https://mmastatus.app) "
        "y nada de suplantar navegadores. Usa "
        "src.scrapers.identity.BOT_USER_AGENT.\n" + "\n".join(culprits)
    )


def test_no_direct_request_goes_out_without_the_bot_headers():
    """The Wayback CDX query slipped through as python-requests/x because the
    checks above only look at UAs that ARE set. This one looks at the calls
    that set none."""
    culprits = [
        line for path in SCANNED for line in _headerless_requests_calls(path)
    ]
    assert not culprits, (
        "Regla del dueño: toda petición se presenta como MMAStatusBot. Pasa "
        "headers con BOT_USER_AGENT (o el juego de cabeceras del módulo).\n"
        + "\n".join(culprits)
    )


def test_the_checker_catches_what_it_must(tmp_path):
    """The AST check would be worthless if it passed everything: feed it the
    shapes the repo used to have and make sure each one is caught."""
    sample = tmp_path / "sample.py"
    sample.write_text(
        '"""Docstring may say Mozilla/5.0 freely."""\n'
        "from curl_cffi import requests as cr\n"
        'H = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0) Chrome/124"}\n'
        'G = {"User-Agent": "mma-ingesta/1.0 (+https://ufcstats.com)"}\n'
        'S = {"sec-ch-ua": "x"}\n'
        'cr.get("u", impersonate="chrome")\n'
        'h = {}\nh["User-Agent"] = "other"\n',
        encoding="utf-8",
    )
    found = "\n".join(_violations(sample))
    assert "import ..." in found
    assert "impersonate=" in found
    assert "'mozilla/'" in found
    assert "'sec-ch-ua'" in found
    assert "User-Agent = 'mma-ingesta" in found
    assert "[User-Agent] = 'other'" in found
    assert "Docstring" not in found


def test_the_headerless_checker_catches_what_it_must(tmp_path):
    sample = tmp_path / "sample.py"
    sample.write_text(
        "import requests\n"
        "requests.get(CDX_URL, params={}, timeout=5)\n"
        "requests.post(URL)\n"
        "requests.get(PAGE, headers=PAGE_HEADERS)\n"
        "session.get(OTHER)\n",
        encoding="utf-8",
    )
    found = "\n".join(_headerless_requests_calls(sample))
    assert "requests.get(CDX_URL) sin headers" in found
    assert "requests.post(URL) sin headers" in found
    assert "PAGE" not in found
    assert "OTHER" not in found


def test_scraper_requirements_no_longer_carry_curl_cffi():
    text = (REPO / "requirements-scrapers.txt").read_text(encoding="utf-8")
    lines = [
        line.strip()
        for line in text.lower().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert not [
        line for line in lines if line.startswith(("curl_cffi", "curl-cffi"))
    ]


def test_http_browser_module_is_gone():
    assert importlib.util.find_spec("src.scrapers.http_browser") is None


@pytest.mark.parametrize(
    ("module", "attribute"),
    [
        ("src.scrapers.news", "_RSS_HEADERS"),
        ("src.scrapers.news", "_OG_HEADERS"),
        ("src.scrapers.rankings", "PAGE_HEADERS"),
        ("src.scrapers.enrich_photos_ufc", "_HEADERS"),
        ("src.scrapers.measure_photo_cutout", "_HEADERS"),
        ("src.scrapers.match_faceoffs", "_HEADERS"),
        ("src.scrapers.backfill_event_images_wiki", "WIKI_HEADERS"),
    ],
)
def test_every_header_set_introduces_itself_as_the_bot(module, attribute):
    headers = getattr(importlib.import_module(module), attribute)
    assert headers["User-Agent"] == BOT_USER_AGENT


def test_fijar_videos_script_introduces_itself_as_the_bot():
    from scripts import fijar_videos_evento

    assert fijar_videos_evento._HEADERS["User-Agent"] == BOT_USER_AGENT


def test_ufc_page_sessions_use_the_shared_bot_headers():
    """upcoming_events, weigh_ins, the poster backfill and the Wayback backfill
    all read ufc.com with the rankings header set: it must be the bot one."""
    from src.scrapers import (
        backfill_event_images,
        rankings,
        rankings_backfill,
        upcoming_events,
        weigh_ins,
    )

    modules = (backfill_event_images, rankings_backfill, upcoming_events, weigh_ins)
    for module in modules:
        assert module.PAGE_HEADERS is rankings.PAGE_HEADERS
    poster_session = backfill_event_images.new_session()
    assert poster_session.headers["User-Agent"] == BOT_USER_AGENT
    assert upcoming_events._new_session().headers["User-Agent"] == BOT_USER_AGENT
