"""[u-ua] Every scraper that introduces itself as a bot uses ONE identity.

The owner's rule (docs/CLAUDE.md §6): when a site asks robots to identify
themselves, the signature is exactly `MMAStatusBot/1.0 (+https://mmastatus.app)`.
STATE flagged `wiki_bonuses.py` still sending `mma-ingesta/1.0 (+https://ufcstats.com)`
to Wikipedia, and four more places carried the old `mma-ingesta/1.0` identity.

Real-browser User-Agents (`Mozilla/5.0 (Windows NT ...) Chrome/...`) are NOT bot
identities: ufc.com and the RSS feeds block anything else, they are deliberate
(see rankings.BROWSER_HEADERS, news._RSS_HEADERS) and this test leaves them alone.
ESPN sessions send no User-Agent of their own at all (test_espn_user_agent.py).
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

OFFICIAL = "MMAStatusBot/1.0 (+https://mmastatus.app)"

_ROOT = Path(__file__).resolve().parents[1]
_SCANNED = ("src", "scripts")

# What a self-declared bot identity looks like: the old project name, the
# `compatible;` bot convention, or a `(+https://…)` contact link.
_BOT_IDENTITY_RE = re.compile(r"mma-ingesta/|compatible;|\(\+https?://", re.IGNORECASE)


def _docstring_nodes(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            for stmt in node.body:
                if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
                    ids.add(id(stmt.value))
    return ids


def _bot_identity_literals() -> list[str]:
    hits: list[str] = []
    for top in _SCANNED:
        for path in sorted((_ROOT / top).rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            skip = _docstring_nodes(tree)
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Constant)
                    and isinstance(node.value, str)
                    and id(node) not in skip
                    and _BOT_IDENTITY_RE.search(node.value)
                    and node.value != OFFICIAL
                ):
                    hits.append(f"{path.relative_to(_ROOT)}:{node.lineno}: {node.value!r}")
    return hits


def test_shared_constant_is_exactly_the_official_identity():
    from src.scrapers.identity import BOT_USER_AGENT

    assert BOT_USER_AGENT == OFFICIAL


def test_settings_default_user_agent_is_the_official_identity():
    # UfcStatsClient and wiki_bonuses read settings.user_agent.
    from src.scrapers.config import Settings

    assert Settings(database_url="x", anthropic_api_key=None).user_agent == OFFICIAL


def test_no_other_bot_identity_in_src_or_scripts():
    hits = _bot_identity_literals()
    assert hits == [], (
        "A scraper introduces itself with a bot User-Agent that is not the official "
        "one. Use src.scrapers.identity.BOT_USER_AGENT instead:\n" + "\n".join(hits)
    )


def test_scan_really_reads_files():
    # Guard against a scan that passes because it found nothing to read.
    assert any((_ROOT / "src").rglob("*.py"))
    assert any((_ROOT / "scripts").rglob("*.py"))
