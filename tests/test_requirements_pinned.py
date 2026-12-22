"""Toda dependencia que instalan los workflows va fijada con `==` [i3].

POR QUE. El directo del sabado (live-event-loop, live-sentinel, live-watchdog,
capture-live-samples, consolidate-results...) hace `pip install -r
requirements-scrapers.txt` en una maquina limpia cada vez. Con nombres sueltos
(`anthropic`, `requests`...) instala LA ULTIMA de PyPI esa misma noche: una
version nueva que cambie una API rompe la velada sin que ningun commit nuestro
lo explique, y con el CI en verde porque el CI instalo otra el martes.

Estas pruebas fallan si:
  1. algun requirements*.txt tiene una dependencia sin `==` (se permiten
     comentarios, lineas vacias y `-r`/`-c`);
  2. el mismo paquete aparece fijado a versiones distintas en dos ficheros
     (el CI los instala juntos y pip se negaria);
  3. algun workflow hace `pip install paquete` suelto sin `==`.
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REQ_FILES = sorted(ROOT.glob("requirements*.txt"))
WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yml"))

# nombre[extras]==version  (PEP 508 simplificado, sin marcadores)
PINNED = re.compile(
    r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)(\[[A-Za-z0-9,._-]+\])?==(?P<ver>[A-Za-z0-9.+!_-]+)$"
)


def _canon(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _requirement_lines(path: Path) -> list[tuple[int, str]]:
    out = []
    for n, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.split(" #", 1)[0].strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith(("-r ", "-c ", "--requirement", "--constraint")):
            continue
        out.append((n, line))
    return out


def _unpinned(path: Path) -> list[str]:
    return [
        f"{path.name}:{n}: {line}"
        for n, line in _requirement_lines(path)
        if not PINNED.match(line)
    ]


def _workflow_loose_installs(path: Path) -> list[str]:
    bad = []
    for n, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if line.startswith("#"):
            continue
        m = re.search(r"\bpip install\b(.*)$", line)
        if not m:
            continue
        tokens = shlex.split(m.group(1).split(" #", 1)[0])
        skip_next = False
        for tok in tokens:
            if skip_next:
                skip_next = False
                continue
            if tok in ("-r", "-c", "--requirement", "--constraint"):
                skip_next = True
                continue
            if tok.startswith("-"):
                continue
            if not PINNED.match(tok):
                bad.append(f"{path.name}:{n}: {tok}")
    return bad


# --- el detector en si -------------------------------------------------------


def test_detector_flags_unpinned_lines(tmp_path):
    f = tmp_path / "requirements-x.txt"
    f.write_text(
        "# comentario\n\n-r requirements.txt\nrequests==2.34.2\nanthropic\n"
        "uvicorn[standard]==0.47.0\nlxml>=6\npillow==12.2.0  # canal alfa\n",
        encoding="utf-8",
    )
    assert _unpinned(f) == [
        "requirements-x.txt:5: anthropic",
        "requirements-x.txt:7: lxml>=6",
    ]


def test_detector_flags_loose_pip_install_in_workflow(tmp_path):
    f = tmp_path / "w.yml"
    f.write_text(
        "      # `pip install requests` en un comentario no cuenta\n"
        "      - run: pip install -r requirements-scrapers.txt -r requirements-dev.txt\n"
        "      - run: pip install psycopg2-binary==2.9.12 requests\n"
        "          python -m pip install --upgrade pip\n",
        encoding="utf-8",
    )
    assert _workflow_loose_installs(f) == ["w.yml:3: requests", "w.yml:4: pip"]


# --- el repo de verdad ---------------------------------------------------------


def test_requirement_files_exist():
    names = {p.name for p in REQ_FILES}
    assert {
        "requirements.txt",
        "requirements-scrapers.txt",
        "requirements-dev.txt",
        "requirements-service.txt",
    } <= names


def test_every_requirement_is_pinned():
    bad = [b for p in REQ_FILES for b in _unpinned(p)]
    assert bad == [], (
        "dependencias sin == (fijarlas a la version de .venv):\n" + "\n".join(bad)
    )


def test_same_package_same_version_across_files():
    seen: dict[str, tuple[str, str]] = {}
    clashes = []
    for p in REQ_FILES:
        for _, line in _requirement_lines(p):
            m = PINNED.match(line)
            if not m:
                continue
            key = _canon(m["name"])
            if key in seen and seen[key][0] != m["ver"]:
                clashes.append(
                    f"{key}: {seen[key][1]}=={seen[key][0]} vs {p.name}=={m['ver']}"
                )
            seen.setdefault(key, (m["ver"], p.name))
    assert clashes == [], "\n".join(clashes)


def test_workflow_pins_match_requirements():
    """Una subida de seguridad en requirements no puede dejar atras la version
    que un workflow instala por su cuenta (seg-3: Pillow en seed-hall-of-fame)."""
    pins = {
        _canon(m["name"]): m["ver"]
        for p in REQ_FILES
        for _, line in _requirement_lines(p)
        if (m := PINNED.match(line))
    }
    compared, clashes = 0, []
    for w in WORKFLOWS:
        for n, raw in enumerate(w.read_text(encoding="utf-8").splitlines(), 1):
            line = raw.strip()
            if line.startswith("#") or "pip install" not in line:
                continue
            for tok in line.split(" #", 1)[0].replace('"', " ").replace("'", " ").split():
                m = PINNED.match(tok)
                if not m or _canon(m["name"]) not in pins:
                    continue
                compared += 1
                want = pins[_canon(m["name"])]
                if m["ver"] != want:
                    clashes.append(f"{w.name}:{n}: {tok}, y en requirements es {want}")
    assert compared, "no se ha comparado nada: ¿ya ningun workflow instala paquetes sueltos?"
    assert clashes == [], "\n".join(clashes)


def test_no_loose_pip_install_in_workflows():
    assert WORKFLOWS, "no se encontraron workflows"
    bad = [b for w in WORKFLOWS for b in _workflow_loose_installs(w)]
    assert bad == [], "pip install sin == en workflows:\n" + "\n".join(bad)
