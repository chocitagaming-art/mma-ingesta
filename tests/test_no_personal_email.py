"""[i0] No personal mailbox may live in shipped code or workflows.

The repo is public and scrapers send headers to third-party sites: a personal
address in src/ or .github/ ends up in a User-Agent or in a public file.
"""

import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_SCANNED = ("src", ".github")
_PERSONAL_MAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@gmail\.com", re.IGNORECASE)
_TEXT_SUFFIXES = {".py", ".yml", ".yaml", ".json", ".md", ".toml", ".txt", ".cfg", ".ini", ".sh", ".sql"}


def _files():
    for top in _SCANNED:
        base = _ROOT / top
        if not base.exists():
            continue
        for path in base.rglob("*"):
            if path.is_file() and path.suffix.lower() in _TEXT_SUFFIXES and "__pycache__" not in path.parts:
                yield path


def test_scanned_tree_is_not_empty():
    assert any(True for _ in _files())


def test_no_gmail_address_in_src_or_workflows():
    hits = []
    for path in _files():
        text = path.read_text(encoding="utf-8", errors="ignore")
        for lineno, line in enumerate(text.splitlines(), 1):
            if _PERSONAL_MAIL_RE.search(line):
                hits.append(f"{path.relative_to(_ROOT)}:{lineno}")
    assert hits == [], f"personal email found in: {hits}"
