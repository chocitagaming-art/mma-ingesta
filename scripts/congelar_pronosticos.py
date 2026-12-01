# -*- coding: utf-8 -*-
"""Congela los pronosticos de una velada en `fight_forecasts` (migracion 035).

POR QUE EXISTE. Para medir cuanto acertamos hace falta lo que dijimos ANTES de
la velada, guardado donde nadie lo pueda retocar despues. Hasta la 1099 eso
vivia en ficheros sueltos de docs/ARCHIVO/veladas, y de la 1100 no quedo nada:
reconstruir hoy el modelo con su fight_id daria un numero, pero no un
pronostico congelado. Este script guarda las tres fuentes por combate:

  ours   el «Pronostico MMA Status» (lo que produce el flujo del viernes)
  model  el modelo, calculado AQUI en local con predict() anclado al fight_id
  casas  la cuota que tiene la base en ese momento (fights.odds_red/odds_blue,
         el consenso de The Odds API), SIN margen: 1/cuota normalizado. Es lo
         que la web ensena como «Favorito de las casas».

SUBORDENES
  modelo  --evento N                 el modelo, combate a combate
  casas   --evento N                 las cuotas de la base, sin margen
  nuestro --evento N --desde F.json  lo del viernes: {"fights": [{fight_id,
                                     red_fighter_id, blue_fighter_id, p_red,
                                     reason, methods?}]}
  archivo --evento N ...             una velada pasada desde sus ficheros
  medir   --evento N                 aciertos y Brier de lo congelado

REGLAS (decididas por el dueno el 1-dic-2026)
  * INMUTABLE. Se inserta con ON CONFLICT DO NOTHING. Si ya hay una fila y es
    distinta, se AVISA y no se toca; solo --reemplazar la sobrescribe. Cuenta
    TODA la fila (esquinas, p, frase, detalle, origen y, si se pasa,
    --congelado-el): con --reemplazar se arregla una errata en la frase aunque
    la p sea la misma.
  * En seco por defecto: sin --aplicar solo lee (rol de solo lectura y
    transaccion READ ONLY) y ensena lo que haria. Con --aplicar escribe con
    DATABASE_URL_OWNER, y sin esa clave NO cae a DATABASE_URL: aborta.
  * Las canceladas no se congelan. Una velada con algun resultado ya escrito
    tampoco (modelo/casas/nuestro): eso ya no seria un pronostico.
  * Un «a la par» (p = 0,5) nunca suma como acierto. Un combate sin ganador
    (empate, sin resultado: 18253 M-DEC) no entra en n. Brier sobre los n.
  * Esquinas: se guardan las dos. Si la base trae la pareja al reves se usa
    1 - p; si en ese fight_id hay OTRA pareja se busca la nuestra en el mismo
    evento (los fight_id barajados de i5) y, si no esta, se descarta con aviso.

EL ARCHIVO (1089/1093/1099 y 1095/1096; la 1100 NO se carga: no hay pronostico)
  - 1089, 1093 y 1099: desde medicion_<N>.json, que es lo que ya se midio
    (nuestro, modelo y bet365 sin margen) + los ficheros del modelo de su
    carpeta modelo/ para las esquinas y el detalle.
  - 1095 y 1096: la version PUBLICADA (la de viernes-6nov en la 1095 y la final
    en la 1096, no la pre-revision): su linea «Cifras», card.json, odds.json
    (bet365 del VIERNES) y los ficheros del modelo. Los de prediccion-1095/
    modelo/ llevan los ids del 4-nov: se traducen con idmap_4nov_to_now.json y,
    ademas, cada fichero se comprueba por pareja y por probabilidad.
  --congelado-el es OBLIGATORIO en `archivo` (sin el, cada fila quedaria con la
  hora de la carga) y lleva zona horaria. Es el final de la captura de cuotas
  de ese dia (captured_at_local de su odds.json; la 1095, el de viernes-6nov):
    1089  2026-10-16T22:53:00+02:00  --momento viernes
    1093  2026-10-22T22:32:00+02:00  --momento jueves
    1095  2026-11-06T21:46:00+01:00  --momento viernes
    1096  2026-11-13T21:58:00+01:00  --momento viernes
    1099  2026-10-29T23:48:00+01:00  --momento jueves
  Las rutas se pasan como argumentos: este repo es publico y no lleva rutas
  privadas. Ejemplos (desde mma-ingesta, con D = la carpeta docs/ARCHIVO/veladas):

    python -m scripts.congelar_pronosticos archivo --evento 1099 \
        --medicion $D/prediccion-1099/medicion_1099.json \
        --modelo $D/prediccion-1099/modelo --momento jueves \
        --congelado-el 2026-10-29T23:48:00+01:00
    python -m scripts.congelar_pronosticos archivo --evento 1095 \
        --pagina $D/prediccion-1095/viernes-6nov/velada-cortes-acosta-walker.html \
        --card $D/prediccion-1095/viernes-6nov/card.json \
        --cuotas $D/prediccion-1095/viernes-6nov/odds.json \
        --modelo $D/prediccion-1095/modelo --modelo $D/prediccion-1095/viernes-6nov/modelo \
        --idmap $D/prediccion-1095/viernes-6nov/idmap_4nov_to_now.json \
        --momento viernes --congelado-el 2026-11-06T21:46:00+01:00

  Sin --aplicar, `archivo` ensena ademas la medida de lo que cargaria contra los
  ganadores de la base: asi se comprueba antes de escribir que reproduce lo ya
  medido (nuestro 7+9+9 = 25 de 39 en 1089/1093/1099).
"""

from __future__ import annotations

import argparse
import html as htmlmod
import json
import math
import os
import re
import sys
import unicodedata
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable

# Same guard as the other operator scripts: on Windows stdout is cp1252 and the
# fighter names carry accents (Kondratavičius, Milošević).
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

SOURCES = ("ours", "model", "casas")
SOURCE_LABEL = {"ours": "nuestro", "model": "modelo", "casas": "casas"}

# Order of the INSERT; the test checks every one exists in migration 035.
INSERT_COLUMNS = (
    "fight_id",
    "source",
    "red_fighter_id",
    "blue_fighter_id",
    "p_red",
    "reason",
    "detail",
    "frozen_at",
    "origin",
)

# Two stored probabilities closer than this are "the same row" (re-running the
# archive load must be a no-op, and NUMERIC round-trips can add noise).
SAME_P = 1e-9


# --------------------------------------------------------------------------- data
@dataclass
class Forecast:
    fight_id: int
    source: str
    red_fighter_id: int | None
    blue_fighter_id: int | None
    p_red: float
    reason: str | None
    detail: dict[str, Any]
    origin: str
    frozen_at: str | None = None
    # Only for archive rows with no fighter ids: matched by name tokens.
    red_name: str | None = None
    blue_name: str | None = None


@dataclass
class DbFight:
    id: int
    event_id: int
    red_id: int
    blue_id: int
    red_name: str
    blue_name: str
    status: str | None
    winner_id: int | None
    method: str | None
    odds_red: float | None
    odds_blue: float | None
    extra: dict[str, Any] = field(default_factory=dict)


FIGHTS_SQL = """
    SELECT f.id, f.event_id, f.fighter_red_id, f.fighter_blue_id,
           COALESCE(r.name, f.fighter_red_name), COALESCE(b.name, f.fighter_blue_name),
           f.status, f.winner_id, f.method, f.odds_red, f.odds_blue
    FROM fights f
    LEFT JOIN fighters r ON r.id = f.fighter_red_id
    LEFT JOIN fighters b ON b.id = f.fighter_blue_id
    WHERE f.event_id = %s
    ORDER BY f.bout_order NULLS LAST, f.id
"""


def _num(value) -> float | None:
    return None if value is None else float(value)


def fights_from_rows(rows: Iterable[tuple]) -> dict[int, DbFight]:
    out: dict[int, DbFight] = {}
    for (
        fid,
        event_id,
        red_id,
        blue_id,
        red,
        blue,
        status,
        winner,
        method,
        o_r,
        o_b,
    ) in rows:
        out[int(fid)] = DbFight(
            int(fid),
            event_id,
            red_id,
            blue_id,
            red,
            blue,
            status,
            winner,
            method,
            _num(o_r),
            _num(o_b),
        )
    return out


# --------------------------------------------------------------------------- pure helpers
def devig(odds_red, odds_blue) -> float | None:
    """Red's probability from decimal odds with the bookmaker margin removed."""
    if not odds_red or not odds_blue or odds_red <= 0 or odds_blue <= 0:
        return None
    a, b = 1 / float(odds_red), 1 / float(odds_blue)
    return a / (a + b)


def level(p_red: float) -> str:
    """Alta >= 65 % · Media 56-64 % · Pareja <= 55 %, on the favourite's side and
    on the WHOLE percentage the page shows (0.5591 is «56 %», so media)."""
    pct = math.floor(max(p_red, 1 - p_red) * 100 + 0.5 + 1e-9)
    if pct >= 65:
        return "alta"
    if pct >= 56:
        return "media"
    return "pareja"


def _tokens(name: str) -> set[str]:
    name = (name or "").replace("’", "").replace("'", "")
    name = (
        unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    )
    return set(re.sub(r"[^a-z ]", " ", name).split())


def side_of(name: str, red: str, blue: str) -> str | None:
    """'red' or 'blue' by the name tokens only ONE corner has (Yana Santos vs
    Luana Santos share 'santos'); None if it matches neither or both."""
    t, r, b = _tokens(name), _tokens(red), _tokens(blue)
    in_red, in_blue = bool(t & (r - b)), bool(t & (b - r))
    if in_red == in_blue:
        return None
    return "red" if in_red else "blue"


_PART = re.compile(
    r"([A-ZÀ-ÝČŠŽĆĐ][\w'’\-]*(?: [A-ZÀ-ÝČŠŽĆĐ][\w'’\-]*)*) (\d+(?:,\d+)?) %: "
    r"((?:(?:KO/TKO|sumisión|decisión) \d+(?:,\d+)? %(?:, )?){3})(?: \([^)]*\))?\."
)
_METHOD = re.compile(r"(KO/TKO|sumisión|decisión) (\d+(?:,\d+)?) %")


def _pct(text: str) -> float:
    return round(float(text.replace(",", ".")) / 100, 6)


def parse_cifras(text: str, red_name: str, blue_name: str) -> dict[str, Any]:
    """Read our published «Cifras» line: '<Name> 65 %: KO/TKO 43 %, decisión 21 %,
    sumisión 1 %. <Other> 35 %: …'. Either corner may come first. Raises
    ValueError if it does not hold exactly the two corners summing to 100 %."""
    plain = htmlmod.unescape(re.sub(r"<[^>]+>", "", text)).replace("\xa0", " ")
    plain = re.sub(r"\s+", " ", plain)
    parts = _PART.findall(plain)
    if len(parts) != 2:
        raise ValueError("no hay dos esquinas en la linea Cifras: %r" % plain[:160])
    methods: dict[str, dict[str, Any]] = {}
    for name, pct, rest in parts:
        side = side_of(name, red_name, blue_name)
        if side is None or side in methods:
            raise ValueError(
                "no se sabe de que esquina es %r (%s vs %s)"
                % (name, red_name, blue_name)
            )
        by_method = {
            (
                "ko"
                if lab.startswith("KO")
                else "sub"
                if lab.startswith("sum")
                else "dec"
            ): _pct(v)
            for lab, v in _METHOD.findall(rest)
        }
        if (
            set(by_method) != {"ko", "sub", "dec"}
            or abs(sum(by_method.values()) - _pct(pct)) > 0.006
        ):
            raise ValueError("los metodos de %r no suman su %%: %r" % (name, rest))
        methods[side] = dict(name=name, p=_pct(pct), **by_method)
    if abs(methods["red"]["p"] + methods["blue"]["p"] - 1) > 1e-6:
        raise ValueError("las dos esquinas no suman 100 %%: %r" % plain[:160])
    return {"p_red": methods["red"]["p"], "methods": methods}


def align(stored_red, stored_blue, p_red: float, db_red, db_blue) -> float | None:
    """p_red re-expressed for today's corners: same pair -> p, swapped -> 1 - p,
    any other pair -> None (it is not this fight any more)."""
    if (stored_red, stored_blue) == (db_red, db_blue):
        return p_red
    if (stored_red, stored_blue) == (db_blue, db_red):
        return 1 - p_red
    return None


def red_won(fight: DbFight) -> int | None:
    """1 / 0 by the winner; None for a draw, a no contest or no result yet."""
    if fight.winner_id is None:
        return None
    if fight.winner_id == fight.red_id:
        return 1
    if fight.winner_id == fight.blue_id:
        return 0
    return None


def score(pairs: Iterable[tuple[float, int | None]]) -> dict[str, Any]:
    """Hits, «a la par» and Brier over the fights WITH a winner, the way the
    archived medir_acierto.py did it: p = 0.5 is a tie and never a hit, but it
    counts in n and in the Brier (0.25)."""
    xs = [(float(p), y) for p, y in pairs if y is not None]
    hits = sum((p > 0.5) == bool(y) for p, y in xs if p != 0.5)
    ties = sum(1 for p, _ in xs if p == 0.5)
    brier = sum((p - y) ** 2 for p, y in xs) / len(xs) if xs else None
    return {"n": len(xs), "hits": hits, "ties": ties, "brier": brier}


def model_files_by_fight(
    files: Iterable[tuple[str, dict]], idmap: dict | None
) -> dict[int, list[dict]]:
    """Group saved model responses by TODAY's fight id. The id comes from the
    response's context.anchorFightId (or the file name), translated with idmap
    when the files were saved under older ids (1095: modelo_18697 -> 18696)."""
    idmap = {int(k): int(v) for k, v in (idmap or {}).items()}
    out: dict[int, list[dict]] = {}
    for name, data in files:
        anchor = (data.get("context") or {}).get("anchorFightId")
        if anchor is None:
            match = re.search(r"modelo_(\d+)", name)
            if not match:
                continue
            anchor = int(match.group(1))
        out.setdefault(idmap.get(int(anchor), int(anchor)), []).append(data)
    return out


def _model_detail(data: dict) -> dict[str, Any]:
    keys = (
        "topFeatures",
        "methodPrediction",
        "lowConfidence",
        "modelTrainedAt",
        "context",
    )
    return {k: data[k] for k in keys if k in data}


def _pick_model_file(
    candidates: dict[int, list[dict]],
    all_files: list[dict],
    fid: int,
    red_id,
    blue_id,
    p_hint: float | None,
) -> tuple[dict, float] | None:
    """The saved model response for this fight: same pair (either order) and,
    when we know the published number, the same probability. Prefer the file
    keyed to this fight; fall back to any file with that pair and number."""

    def fits(data: dict) -> float | None:
        fighters = data.get("fighters") or {}
        p = data.get("redProbability")
        if p is None:
            return None
        aligned = align(
            (fighters.get("red") or {}).get("id"),
            (fighters.get("blue") or {}).get("id"),
            float(p),
            red_id,
            blue_id,
        )
        if aligned is None:
            return None
        if p_hint is not None and abs(aligned - p_hint) > 6e-5:
            return None
        return aligned

    for pool in (candidates.get(fid, []), all_files):
        for data in pool:
            aligned = fits(data)
            if aligned is not None:
                return data, aligned
    return None


# --------------------------------------------------------------------------- building forecasts
def freeze_casas(
    fights: dict[int, DbFight], origin: str, frozen_at: str | None = None
) -> list[Forecast]:
    out = []
    for f in fights.values():
        if f.status == "cancelled":
            continue
        p = devig(f.odds_red, f.odds_blue)
        if p is None:
            continue
        margin = 1 / f.odds_red + 1 / f.odds_blue - 1
        detail = {
            "cuotas": {"red": f.odds_red, "blue": f.odds_blue},
            "fuente": "fights.odds_red/odds_blue (consenso de The Odds API)",
            "margen": round(margin, 6),
        }
        out.append(
            Forecast(
                f.id, "casas", f.red_id, f.blue_id, p, None, detail, origin, frozen_at
            )
        )
    return out


def freeze_model(
    fights: dict[int, DbFight],
    predictor: Callable[[int, int, int], dict],
    trained_at: str | None,
    origin: str,
    frozen_at: str | None = None,
) -> list[Forecast]:
    out = []
    for f in fights.values():
        if f.status == "cancelled":
            continue
        result = predictor(f.red_id, f.blue_id, f.id)
        detail = _model_detail(result)
        detail["modelTrainedAt"] = result.get("modelTrainedAt") or trained_at
        out.append(
            Forecast(
                f.id,
                "model",
                f.red_id,
                f.blue_id,
                float(result["redProbability"]),
                None,
                detail,
                origin,
                frozen_at,
            )
        )
    return out


def freeze_ours(
    payload: Any, origin: str, frozen_at: str | None = None
) -> list[Forecast]:
    rows = payload.get("fights") if isinstance(payload, dict) else payload
    out = []
    for row in rows or []:
        p = float(row["p_red"])
        if not 0 <= p <= 1:
            raise ValueError(
                "p_red fuera de 0..1 en el combate %s: %s" % (row.get("fight_id"), p)
            )
        detail = {"methods": row["methods"]} if row.get("methods") else {}
        out.append(
            Forecast(
                int(row["fight_id"]),
                "ours",
                int(row["red_fighter_id"]),
                int(row["blue_fighter_id"]),
                p,
                row.get("reason"),
                detail,
                origin,
                frozen_at,
            )
        )
    return out


def load_medicion(
    medicion: dict,
    model_files: list[tuple[str, dict]],
    origin: str,
    moment: str,
    frozen_at: str | None = None,
) -> list[Forecast]:
    """1089/1093/1099: what was already measured, fight by fight. The corners come
    from the saved model response when there is one (it carries the ids)."""
    by_fight = model_files_by_fight(model_files, None)
    out: list[Forecast] = []
    for row in medicion["rows"]:
        fid = int(row["id"])
        data = (
            next(
                (
                    d
                    for d in by_fight.get(fid, [])
                    if d.get("redProbability") is not None
                    and abs(float(d["redProbability"]) - float(row["model"])) < 1e-6
                ),
                None,
            )
            if row.get("model") is not None
            else None
        )
        red_id = blue_id = None
        if data is not None:
            red_id, blue_id = (
                data["fighters"]["red"]["id"],
                data["fighters"]["blue"]["id"],
            )
        common = dict(red_name=row.get("red"), blue_name=row.get("blue"))
        if row.get("ours") is not None:
            detail = {"methods": row["ours_methods"]} if row.get("ours_methods") else {}
            out.append(
                Forecast(
                    fid,
                    "ours",
                    red_id,
                    blue_id,
                    float(row["ours"]),
                    None,
                    detail,
                    origin,
                    frozen_at,
                    **common,
                )
            )
        if row.get("model") is not None:
            detail = _model_detail(data) if data is not None else {}
            if data is None and "model_low_confidence" in row:
                detail["lowConfidence"] = row["model_low_confidence"]
            out.append(
                Forecast(
                    fid,
                    "model",
                    red_id,
                    blue_id,
                    float(row["model"]),
                    None,
                    detail,
                    origin,
                    frozen_at,
                    **common,
                )
            )
        if row.get("bet365") is not None:
            detail = {
                "fuente": "bet365",
                "momento": moment,
                "nota": "medido en su dia, sin margen",
            }
            if row.get("bet365_odds"):
                detail["cuotas"] = row["bet365_odds"]
            out.append(
                Forecast(
                    fid,
                    "casas",
                    red_id,
                    blue_id,
                    float(row["bet365"]),
                    None,
                    detail,
                    origin,
                    frozen_at,
                    **common,
                )
            )
    return out


_ARTICLE = re.compile(r'<article[^>]*data-fight-id="(\d+)"(.*?)</article>', re.S)
_CIFRAS = re.compile(r"<dt>Cifras</dt>\s*<dd>(.*?)</dd>", re.S)
_PICK = re.compile(r'<span class="pick-name">(.*?)</span>', re.S)


def _bet365_winner(odds_fight: dict, red: str, blue: str) -> dict[str, float] | None:
    win: dict[str, float] = {}
    for sel in odds_fight.get("bet365") or []:
        if sel.get("market") != "Ganador del combate":
            continue
        side = side_of(sel.get("selection", ""), red, blue)
        if side is not None:
            win[side] = float(sel["odds"])
    return win if set(win) == {"red", "blue"} else None


def load_published(
    page: str,
    card: dict,
    odds: dict,
    model_files: list[tuple[str, dict]],
    idmap: dict | None,
    origin: str,
    moment: str,
    frozen_at: str | None = None,
) -> list[Forecast]:
    """1095/1096: the PUBLISHED page («Cifras» of each <article data-fight-id>),
    card.json (corners and model) and odds.json (bet365 winner market)."""
    articles = {int(fid): body for fid, body in _ARTICLE.findall(page)}
    odds_by_fight = {int(o["fight_id"]): o for o in odds.get("fights", [])}
    candidates = model_files_by_fight(model_files, idmap)
    all_files = [d for _n, d in model_files]
    out: list[Forecast] = []
    for fight in card["fights"]:
        fid = int(fight["fight_id"])
        red_id, blue_id = fight["red"]["id"], fight["blue"]["id"]
        red, blue = fight["red"]["name"], fight["blue"]["name"]
        body = articles.get(fid)
        if body is not None:
            cifras = _CIFRAS.findall(body)
            if len(cifras) == 1:
                parsed = parse_cifras(cifras[0], red, blue)
                detail: dict[str, Any] = {"methods": parsed["methods"]}
                pick = _PICK.findall(body)
                if pick:
                    detail["pick"] = (
                        htmlmod.unescape(re.sub(r"<[^>]+>", "", pick[0]))
                        .replace("\xa0", " ")
                        .strip()
                    )
                out.append(
                    Forecast(
                        fid,
                        "ours",
                        red_id,
                        blue_id,
                        parsed["p_red"],
                        None,
                        detail,
                        origin,
                        frozen_at,
                    )
                )
        model = fight.get("model") or {}
        if model.get("red") is not None:
            hint = float(model["red"])
            found = _pick_model_file(candidates, all_files, fid, red_id, blue_id, hint)
            if found is not None:
                data, p = found
                detail = _model_detail(data)
                saved_anchor = (detail.get("context") or {}).get("anchorFightId")
                if saved_anchor is not None and saved_anchor != fid:
                    # Saved under an older id (1095, 4-nov): keep both, today's first.
                    detail["context"] = dict(
                        detail["context"],
                        anchorFightId=fid,
                        anchorFightIdAlGuardar=saved_anchor,
                    )
            else:
                p = hint
                detail = {
                    k: model[k] for k in ("topFeatures", "lowConfidence") if k in model
                }
            out.append(
                Forecast(
                    fid, "model", red_id, blue_id, p, None, detail, origin, frozen_at
                )
            )
        o = odds_by_fight.get(fid)
        win = _bet365_winner(o, red, blue) if o else None
        if win:
            detail = {
                "fuente": "bet365",
                "momento": moment,
                "cuotas": win,
                "nota": "sin margen",
            }
            out.append(
                Forecast(
                    fid,
                    "casas",
                    red_id,
                    blue_id,
                    devig(win["red"], win["blue"]),
                    None,
                    detail,
                    origin,
                    frozen_at,
                )
            )
    return out


# --------------------------------------------------------------------------- reconciling with the DB
def _stored_pair_matches(fc: Forecast, f: DbFight) -> float | None:
    if fc.red_fighter_id is not None and fc.blue_fighter_id is not None:
        return align(
            fc.red_fighter_id, fc.blue_fighter_id, fc.p_red, f.red_id, f.blue_id
        )
    if fc.red_name and fc.blue_name:
        r, b = (
            side_of(fc.red_name, f.red_name, f.blue_name),
            side_of(fc.blue_name, f.red_name, f.blue_name),
        )
        if (r, b) == ("red", "blue"):
            return fc.p_red
        if (r, b) == ("blue", "red"):
            return 1 - fc.p_red
    return None


def reconcile(
    forecasts: list[Forecast], fights: dict[int, DbFight]
) -> tuple[list[Forecast], list[str]]:
    """Fit every forecast to TODAY's fights: corners from the DB, p flipped if
    the pair comes reversed, moved to its current id if the ids were shuffled
    inside the event, dropped (with a warning) if cancelled or not found."""
    kept: list[Forecast] = []
    warnings: list[str] = []
    for fc in forecasts:
        label = "%s %s" % (fc.fight_id, SOURCE_LABEL.get(fc.source, fc.source))
        target = fights.get(fc.fight_id)
        p = _stored_pair_matches(fc, target) if target else None
        if p is None:
            moved = [
                (f, q)
                for f in fights.values()
                if (q := _stored_pair_matches(fc, f)) is not None
            ]
            if len(moved) == 1:
                target, p = moved[0]
                warnings.append(
                    "%s: pareja barajada, la de hoy esta en el combate %s"
                    % (label, target.id)
                )
            else:
                why = (
                    "no existe en el evento"
                    if fc.fight_id not in fights
                    else "pareja ajena"
                )
                warnings.append("%s: %s, se descarta" % (label, why))
                continue
        if target.status == "cancelled":
            warnings.append("%s: cancelada, se descarta" % label)
            continue
        kept.append(
            replace(
                fc,
                fight_id=target.id,
                red_fighter_id=target.red_id,
                blue_fighter_id=target.blue_id,
                p_red=p,
                red_name=None,
                blue_name=None,
            )
        )
    seen: set[tuple[int, str]] = set()
    unique: list[Forecast] = []
    for fc in kept:
        key = (fc.fight_id, fc.source)
        if key in seen:
            warnings.append("%s %s: repetido, se queda el primero" % key)
            continue
        seen.add(key)
        unique.append(fc)
    return unique, warnings


def measure(
    forecasts: list[Forecast], fights: dict[int, DbFight]
) -> dict[str, dict[str, Any]]:
    out = {}
    for source in SOURCES:
        pairs = [
            (fc.p_red, red_won(fights[fc.fight_id]))
            for fc in forecasts
            if fc.source == source and fc.fight_id in fights
        ]
        if pairs:
            out[source] = score(pairs)
    return out


# --------------------------------------------------------------------------- SQL
def build_insert(fc: Forecast, replace: bool) -> tuple[str, tuple]:
    cols = ", ".join(INSERT_COLUMNS)
    values = "%s, %s, %s, %s, %s, %s, %s::jsonb, COALESCE(%s::timestamptz, NOW()), %s"
    if replace:
        updated = [c for c in INSERT_COLUMNS if c not in ("fight_id", "source")]
        tail = "DO UPDATE SET " + ", ".join(
            "%s = EXCLUDED.%s" % (c, c) for c in updated
        )
    else:
        tail = "DO NOTHING"
    sql = (
        "INSERT INTO fight_forecasts (%s) VALUES (%s) ON CONFLICT (fight_id, source) %s"
        % (cols, values, tail)
    )
    params = (
        fc.fight_id,
        fc.source,
        fc.red_fighter_id,
        fc.blue_fighter_id,
        fc.p_red,
        fc.reason,
        json.dumps(
            fc.detail, ensure_ascii=False, default=_json_default, sort_keys=True
        ),
        fc.frozen_at,
        fc.origin,
    )
    return sql, params


def _json_default(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return str(value)


def _canonical_detail(detail: Any) -> str:
    """The detail as canonical JSON text, so key order or a jsonb that comes back
    as text does not count as a change."""
    if isinstance(detail, str):
        detail = json.loads(detail)
    return json.dumps(
        detail or {}, ensure_ascii=False, default=_json_default, sort_keys=True
    )


def _instant(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value


def row_differences(fc: Forecast, old: tuple) -> list[str]:
    """The columns where `fc` differs from the stored row. old = (red, blue,
    p_red, reason, detail, frozen_at, origin), as _existing() returns it.
    frozen_at only counts when it was given: without --congelado-el the row
    would get NOW(), and re-running the same load must stay a no-op."""
    red, blue, p_red, reason, detail, frozen_at, origin = old
    diffs = []
    if (red, blue) != (fc.red_fighter_id, fc.blue_fighter_id):
        diffs.append("esquinas")
    if abs(float(p_red) - fc.p_red) >= SAME_P:
        diffs.append("p %.4f -> %.4f" % (float(p_red), fc.p_red))
    if (reason or None) != (fc.reason or None):
        diffs.append("frase")
    if _canonical_detail(detail) != _canonical_detail(fc.detail):
        diffs.append("detalle")
    if fc.frozen_at is not None and _instant(frozen_at) != _instant(fc.frozen_at):
        diffs.append("congelado_el")
    if origin != fc.origin:
        diffs.append("origen")
    return diffs


def plan_writes(
    forecasts: list[Forecast],
    existing: dict[tuple[int, str], tuple],
    replace_rows: bool,
) -> tuple[list[Forecast], list[str]]:
    """Which rows to send. existing = {(fight_id, source): (red, blue, p_red,
    reason, detail, frozen_at, origin)}. EVERY column counts: with
    --reemplazar a typo in the reason can be fixed even if p is the same."""
    to_write, notes = [], []
    for fc in forecasts:
        key = (fc.fight_id, fc.source)
        label = "%s %s" % (fc.fight_id, SOURCE_LABEL[fc.source])
        old = existing.get(key)
        if old is None:
            to_write.append(fc)
            notes.append("%s: nuevo" % label)
            continue
        diffs = row_differences(fc, old)
        if not diffs:
            notes.append("%s: igual que lo congelado, no se toca" % label)
        elif replace_rows:
            to_write.append(fc)
            notes.append("%s: DISTINTO, se reemplaza (%s)" % (label, "; ".join(diffs)))
        else:
            notes.append(
                "%s: DISTINTO de lo congelado (%s); NO se toca (usa --reemplazar)"
                % (label, "; ".join(diffs))
            )
    return to_write, notes


# --------------------------------------------------------------------------- DB plumbing
def _env_file_value(key: str) -> str | None:
    path = os.path.join(RAIZ, ".env")
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as fh:
        for line in fh.read().splitlines():
            if line.startswith(key + "="):
                return line.split("=", 1)[1].strip().strip('"') or None
    return None


def _dsn(owner: bool) -> str:
    """Read-only URL (DATABASE_URL) to look, the owner's (DATABASE_URL_OWNER) to
    write. The environment wins over .env. Writing NEVER falls back to the
    read-only key: an old .env without the owner key aborts instead."""
    key = "DATABASE_URL_OWNER" if owner else "DATABASE_URL"
    value = os.environ.get(key, "").strip() or _env_file_value(key)
    if not value:
        if owner:
            raise SystemExit(
                "--aplicar necesita DATABASE_URL_OWNER (en el entorno o en .env). No se ha escrito nada."
            )
        raise SystemExit("No hay DATABASE_URL (en el entorno o en .env).")
    return value


def _connect(dsn: str, readonly: bool):
    import psycopg2  # inside: importing this module must not require the DB

    if readonly:
        return psycopg2.connect(dsn, options="-c default_transaction_read_only=on")
    return psycopg2.connect(dsn)


def _table_exists(cur) -> bool:
    cur.execute("SELECT to_regclass('public.fight_forecasts')")
    row = cur.fetchone()
    return bool(row and row[0])


def _existing(cur, fight_ids: list[int]) -> dict[tuple[int, str], tuple]:
    if not fight_ids:
        return {}
    cur.execute(
        "SELECT fight_id, source, red_fighter_id, blue_fighter_id, p_red, reason,"
        " detail, frozen_at, origin FROM fight_forecasts WHERE fight_id = ANY(%s)",
        (fight_ids,),
    )
    return {
        (int(r[0]), r[1]): (r[2], r[3], float(r[4])) + tuple(r[5:9])
        for r in cur.fetchall()
    }


def _stored_for_event(cur, event_id: int) -> list[Forecast]:
    cur.execute(
        """
        SELECT ff.fight_id, ff.source, ff.red_fighter_id, ff.blue_fighter_id, ff.p_red, ff.origin
        FROM fight_forecasts ff JOIN fights f ON f.id = ff.fight_id
        WHERE f.event_id = %s
        ORDER BY ff.fight_id, ff.source
        """,
        (event_id,),
    )
    return [
        Forecast(int(r[0]), r[1], r[2], r[3], float(r[4]), None, {}, r[5])
        for r in cur.fetchall()
    ]


def _local_predictor():
    """predict() in-process, with the data loaded ONCE, as the service does."""
    from src.prediction import api
    from src.prediction.features import build_fighter_history_dataframe
    from src.prediction.features.db import load_base_dataframe, load_rankings_dataframe
    from src.scrapers.config import get_settings

    url = get_settings().database_url
    bundle = api._load_model_bundle()
    fights_df = load_base_dataframe(url)
    rankings_df = load_rankings_dataframe(url)
    history_df = build_fighter_history_dataframe(fights_df)
    preufc = (
        api.load_preufc_history(url)
        if api.needs_preufc_history(bundle["feature_columns"])
        else None
    )

    def predictor(red: int, blue: int, fight_id: int) -> dict:
        return api.predict(
            red,
            blue,
            bundle=bundle,
            fights_df=fights_df,
            rankings_df=rankings_df,
            history_df=history_df,
            fight_id=fight_id,
            preufc_history=preufc,
        )

    return predictor, api.model_trained_at(bundle)


def _read_json(path: str) -> Any:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _model_files(dirs: list[str] | None) -> list[tuple[str, dict]]:
    out = []
    for d in dirs or []:
        for p in sorted(Path(d).glob("modelo_*.json")):
            out.append((p.name, _read_json(str(p))))
    return out


# --------------------------------------------------------------------------- report
def _fmt_score(s: dict[str, Any]) -> str:
    brier = "-" if s["brier"] is None else "%.4f" % s["brier"]
    return "%d de %d (%d a la par) · Brier %s" % (s["hits"], s["n"], s["ties"], brier)


def _print_plan(forecasts: list[Forecast], fights: dict[int, DbFight]) -> None:
    print()
    print("PRONOSTICOS (p del rojo)")
    for fc in forecasts:
        f = fights.get(fc.fight_id)
        pair = "%s vs %s" % (f.red_name, f.blue_name) if f else ""
        print(
            "  %6d %-8s %.4f %-7s %s"
            % (fc.fight_id, SOURCE_LABEL[fc.source], fc.p_red, level(fc.p_red), pair)
        )


def _print_measure(forecasts: list[Forecast], fights: dict[int, DbFight]) -> None:
    result = measure(forecasts, fights)
    if not any(s["n"] for s in result.values()):
        return
    print()
    print("MEDIDA contra los ganadores de la base")
    for source in SOURCES:
        if source in result:
            print("  %-8s %s" % (SOURCE_LABEL[source], _fmt_score(result[source])))


# --------------------------------------------------------------------------- CLI
def _iso_with_tz(value: str) -> str:
    """argparse type for --congelado-el: ISO 8601 WITH its offset. A naive hour
    would be read in the session's time zone, one more hour of doubt."""
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            "%r no es una fecha ISO 8601 con zona horaria "
            "(p. ej. 2026-10-29T23:48:00+01:00)" % value
        ) from None
    if moment.tzinfo is None:
        raise argparse.ArgumentTypeError(
            "%r no lleva zona horaria (p. ej. +01:00)" % value
        )
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="congelar_pronosticos",
        description="Congela los pronosticos de una velada en fight_forecasts. En seco salvo --aplicar.",
    )
    sub = parser.add_subparsers(dest="orden", required=True)

    def common(
        p: argparse.ArgumentParser, writes: bool = True, frozen_required: bool = False
    ) -> None:
        p.add_argument("--evento", type=int, required=True)
        if writes:
            p.add_argument(
                "--aplicar",
                action="store_true",
                help="escribe de verdad (DATABASE_URL_OWNER)",
            )
            p.add_argument(
                "--reemplazar",
                action="store_true",
                help="sobrescribe lo ya congelado si difiere",
            )
            p.add_argument("--origen", default="viernes")
            p.add_argument(
                "--congelado-el",
                dest="congelado_el",
                type=_iso_with_tz,
                required=frozen_required,
                default=None,
                help="ISO 8601 con zona horaria; "
                + (
                    "la hora de la captura de cuotas"
                    if frozen_required
                    else "por defecto, ahora"
                ),
            )

    common(
        sub.add_parser("modelo", help="el modelo, combate a combate (predict local)")
    )
    common(sub.add_parser("casas", help="las cuotas de la base, sin margen"))
    nuestro = sub.add_parser("nuestro", help="el Pronostico MMA Status del viernes")
    common(nuestro)
    nuestro.add_argument(
        "--desde", required=True, help="JSON con fight_id, esquinas, p_red y reason"
    )
    archivo = sub.add_parser("archivo", help="una velada pasada desde sus ficheros")
    common(archivo, frozen_required=True)
    archivo.add_argument("--medicion", help="medicion_<N>.json (1089/1093/1099)")
    archivo.add_argument(
        "--pagina", help="la pagina PUBLICADA de la velada (1095/1096)"
    )
    archivo.add_argument("--card", help="card.json (1095/1096)")
    archivo.add_argument("--cuotas", help="odds.json (1095/1096)")
    archivo.add_argument(
        "--modelo", action="append", help="carpeta con modelo_*.json (repetible)"
    )
    archivo.add_argument("--idmap", help="idmap_4nov_to_now.json (1095)")
    archivo.add_argument(
        "--momento", required=True, help="cuando se tomaron las casas: jueves o viernes"
    )
    common(
        sub.add_parser("medir", help="aciertos y Brier de lo congelado"), writes=False
    )
    return parser


def _build(args, fights: dict[int, DbFight]) -> list[Forecast]:
    frozen_at = args.congelado_el
    if args.orden == "casas":
        return freeze_casas(fights, args.origen, frozen_at)
    if args.orden == "nuestro":
        return freeze_ours(_read_json(args.desde), args.origen, frozen_at)
    if args.orden == "modelo":
        predictor, trained_at = _local_predictor()
        return freeze_model(fights, predictor, trained_at, args.origen, frozen_at)
    origin = (
        args.origen
        if args.origen != "viernes"
        else "archivo:prediccion-%d" % args.evento
    )
    if args.medicion:
        medicion = _read_json(args.medicion)
        if medicion.get("event_id") not in (None, args.evento):
            raise SystemExit(
                "medicion de la velada %s, no de la %s"
                % (medicion.get("event_id"), args.evento)
            )
        return load_medicion(
            medicion, _model_files(args.modelo), origin, args.momento, frozen_at
        )
    if not (args.pagina and args.card and args.cuotas):
        raise SystemExit(
            "archivo necesita --medicion, o bien --pagina, --card y --cuotas"
        )
    card = _read_json(args.card)
    if card.get("event_id") not in (None, args.evento):
        raise SystemExit(
            "card.json de la velada %s, no de la %s"
            % (card.get("event_id"), args.evento)
        )
    with open(args.pagina, encoding="utf-8") as fh:
        page = fh.read()
    idmap = _read_json(args.idmap) if args.idmap else None
    return load_published(
        page,
        card,
        _read_json(args.cuotas),
        _model_files(args.modelo),
        idmap,
        origin,
        args.momento,
        frozen_at,
    )


def main(argv=None) -> int:
    args = build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    applying = getattr(args, "aplicar", False)
    # The owner's URL is checked BEFORE any connection is opened.
    write_dsn = _dsn(owner=True) if applying else None

    conn = _connect(_dsn(owner=False), readonly=True)
    try:
        cur = conn.cursor()
        cur.execute(FIGHTS_SQL, (args.evento,))
        fights = fights_from_rows(cur.fetchall())
        if not fights:
            print("ABORTA: la velada %s no tiene combates en la base." % args.evento)
            return 1
        table = _table_exists(cur)

        if args.orden == "medir":
            if not table:
                print("La tabla fight_forecasts no existe: aplica la migracion 035.")
                return 1
            stored, warnings = reconcile(_stored_for_event(cur, args.evento), fights)
            for w in warnings:
                print("  aviso: %s" % w)
            print("VELADA %s: %d pronosticos congelados" % (args.evento, len(stored)))
            _print_measure(stored, fights)
            return 0

        if args.orden != "archivo":
            started = [
                f.id
                for f in fights.values()
                if f.status != "cancelled" and (f.winner_id or f.method)
            ]
            if started:
                print(
                    "ABORTA: la velada %s ya ha empezado (resultado en %s). Eso ya no seria un pronostico."
                    % (args.evento, ", ".join(map(str, started)))
                )
                return 1

        forecasts, warnings = reconcile(_build(args, fights), fights)
        print(
            "VELADA %s · %s · %d combates en la base"
            % (args.evento, args.orden, len(fights))
        )
        for w in warnings:
            print("  aviso: %s" % w)
        if args.orden == "casas":
            sin_cuota = [
                str(f.id)
                for f in fights.values()
                if f.status != "cancelled" and devig(f.odds_red, f.odds_blue) is None
            ]
            if sin_cuota:
                print(
                    "  sin cuota en la base (no se congelan): %s" % ", ".join(sin_cuota)
                )
        _print_plan(forecasts, fights)
        if args.orden == "archivo":
            _print_measure(forecasts, fights)

        existing = (
            _existing(cur, sorted({fc.fight_id for fc in forecasts})) if table else {}
        )
        to_write, notes = plan_writes(forecasts, existing, args.reemplazar)
        print()
        nuevos = sum(1 for n in notes if n.endswith(": nuevo"))
        iguales = sum(1 for n in notes if "igual que lo congelado" in n)
        print("CAMBIOS: %d nuevos · %d iguales (no se tocan)" % (nuevos, iguales))
        for n in notes:
            if "DISTINTO" in n:
                print("  " + n)
        if not table:
            print(
                "  (la tabla fight_forecasts aun no existe: migracion 035 sin aplicar)"
            )
    finally:
        conn.close()

    if not applying:
        print()
        print("SIMULACION. Nada escrito. Repite con --aplicar para congelarlo.")
        return 0
    if not table:
        print()
        print(
            "ABORTA: falta la tabla fight_forecasts. Aplica antes db/migrations/035_fight_forecasts.sql."
        )
        return 1
    if not to_write:
        print()
        print("Nada que escribir.")
        return 0

    wconn = _connect(write_dsn, readonly=False)
    try:
        wcur = wconn.cursor()
        for fc in to_write:
            wcur.execute(*build_insert(fc, args.reemplazar))
        # 🪤 Explicit commit: psycopg2 does not autocommit (see fijar_videos_evento).
        wconn.commit()
    finally:
        wconn.close()
    print()
    print("ESCRITO: %d filas en fight_forecasts." % len(to_write))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
