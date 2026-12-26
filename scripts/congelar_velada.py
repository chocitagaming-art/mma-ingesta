# -*- coding: utf-8 -*-
"""Congela SOLO los pronosticos de la velada de esta semana (sola-7).

POR QUE EXISTE. Congelar dependia de que alguien abriera una sesion el viernes:
la velada que se olvida se pierde para medir al modelo, y no se puede rehacer.
Este script lo lanza .github/workflows/freeze-forecasts.yml, a la hora que manda
el despertador (Cloudflare):

  viernes 20:00Z  tras el pesaje, con las cuotas refrescadas a las 19:00Z
  sabado  10:00Z  segunda pasada, solo para lo que falte (cuotas a las 09:00Z)
  domingo         repaso con el cron de GitHub: no congela, solo avisa de huecos

Encuentra la velada por si mismo (las que empiezan en las proximas 48 h; si no
hay, sale en verde sin hacer nada) y guarda en fight_forecasts el modelo
(`model`) y las cuotas sin margen (`casas`), con las mismas funciones que
scripts/congelar_pronosticos.py. Ese script sigue siendo la reserva manual.

REGLAS
  * INMUTABLE. ON CONFLICT DO NOTHING y sin opcion de reemplazar: lo congelado,
    incluido lo que se congelo a mano, no se toca ni se vuelve a calcular.
  * NUNCA una velada empezada: ni con algun resultado, ni pasada su primera hora
    conocida (event_start, la misma regla que las previas). Se comprueba al leer
    y OTRA VEZ en el INSERT, porque calcular tarda.
  * Un combate que no se puede congelar (rival sin confirmar, sin cuota) no frena
    a los demas.
  * ROJO (y notify-on-failure abre su Issue) si falla el modelo en algun combate,
    si lo congelado es de OTRA pareja, o si falta algo y ya no queda otra pasada
    antes de que empiece. El viernes, lo que falta solo se apunta. El veredicto sale
    de releer la base DESPUES de escribir, y mira tambien las veladas empezadas en
    las ultimas 36 h: si una se perdio, avisa (ya no se puede congelar). Para eso
    esta la pasada del domingo: caza el combate que entro el sabado a ultima hora.
  * Una velada que empieza un viernes antes de las 20:00Z (una desde 2025, la Road
    to UFC del 28-ago-2026) no tiene pasada previa: da la alarma, y va a mano.

USO
  python -m scripts.congelar_velada              # en seco
  python -m scripts.congelar_velada --aplicar    # escribe con DATABASE_URL_OWNER
  python -m scripts.congelar_velada --horas 600  # ensayo con una velada lejana
                                                 # (con --aplicar, 48 como maximo)
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable

from scripts import calcular_previas as cprev
from scripts import congelar_pronosticos as cp

# Module attributes so the tests can swap them.
_dsn = cp._dsn
_connect = cp._connect
_table_exists = cp._table_exists
_existing = cp._existing
_local_predictor = cp._local_predictor

DEFAULT_HOURS = 48
# A card that started this recently is still checked (never written).
STARTED_LOOKBACK = timedelta(hours=36)
# The despertador's slots, (weekday, hour UTC). tests/test_congelar_velada.py
# ties them to despertador/worker.js.
PASSES = ((4, 20), (5, 10))
SOURCES = ("model", "casas")

# LEFT JOIN: an event with an empty card must be noticed, not skipped.
CARDS_SQL = """
    SELECT e.id, e.name, e.event_date, e.start_time, e.prelims_time, e.early_prelims_time,
           f.id, f.fighter_red_id, f.fighter_blue_id,
           COALESCE(r.name, f.fighter_red_name), COALESCE(b.name, f.fighter_blue_name),
           f.status, f.winner_id, f.method, f.odds_red, f.odds_blue
    FROM events e
    LEFT JOIN fights f ON f.event_id = e.id
    LEFT JOIN fighters r ON r.id = f.fighter_red_id
    LEFT JOIN fighters b ON b.id = f.fighter_blue_id
    WHERE COALESCE(e.event_date, e.start_time::date) BETWEEN %s AND %s
    ORDER BY e.event_date NULLS LAST, e.id, f.bout_order NULLS LAST, f.id
"""


# --------------------------------------------------------------------------- data
@dataclass
class Card:
    event_id: int
    name: str
    start: datetime | None
    fights: dict[int, cp.DbFight] = field(default_factory=dict)

    @property
    def alive(self) -> list[cp.DbFight]:
        return [f for f in self.fights.values() if f.status != "cancelled"]

    @property
    def has_result(self) -> bool:
        return any(f.winner_id or f.method for f in self.alive)


def _start(event_date, start_time, prelims_time, early_prelims_time) -> datetime | None:
    """event_start() of the previews, fed with an event's times alone."""
    return cprev.event_start(
        cprev.Candidate(
            fight_id=0,
            event_id=0,
            red_id=None,
            blue_id=None,
            red_name=None,
            blue_name=None,
            status=None,
            winner_id=None,
            method=None,
            event_date=event_date,
            start_time=start_time,
            prelims_time=prelims_time,
            early_prelims_time=early_prelims_time,
            preview_computed_at=None,
        )
    )


def cards_from_rows(rows: Iterable[tuple]) -> list[Card]:
    cards: dict[int, Card] = {}
    for r in rows:
        event_id = int(r[0])
        if event_id not in cards:
            cards[event_id] = Card(event_id, r[1] or "", _start(*r[2:6]))
        if r[6] is None:
            continue
        cards[event_id].fights[int(r[6])] = cp.DbFight(
            int(r[6]),
            event_id,
            r[7],
            r[8],
            r[9] or "?",
            r[10] or "?",
            r[11],
            r[12],
            r[13],
            cp._num(r[14]),
            cp._num(r[15]),
        )
    return list(cards.values())


# --------------------------------------------------------------------------- pure helpers
def upcoming_cards(cards: list[Card], now: datetime, hours: int) -> list[Card]:
    """Cards that have NOT started and start within `hours`. A card whose
    fights are all cancelled is not one; an empty card is (it is a problem)."""
    return [
        c
        for c in cards
        if c.start is not None
        and now < c.start <= now + timedelta(hours=hours)
        and not c.has_result
        and (c.alive or not c.fights)
    ]


def to_check(cards: list[Card], now: datetime, hours: int) -> list[Card]:
    """Every card we answer for, started ones included: a pass that arrives late
    (or a card with a result ahead of its time) must not go green over a loss."""
    return [
        c
        for c in cards
        if c.start is not None
        and now - STARTED_LOOKBACK < c.start <= now + timedelta(hours=hours)
        and (c.alive or not c.fights)
    ]


def next_pass(now: datetime) -> datetime:
    """The next automatic pass strictly after `now` (UTC)."""
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    days = [midnight + timedelta(days=d) for d in range(8)]
    slots = [
        day + timedelta(hours=hour)
        for day in days
        for weekday, hour in PASSES
        if day.weekday() == weekday
    ]
    return min(s for s in slots if s > now)


def is_last_chance(card: Card, now: datetime) -> bool:
    return card.start is not None and card.start <= next_pass(now)


def _label(f: cp.DbFight, source: str) -> str:
    return "%s %s (%s vs %s)" % (
        f.id,
        cp.SOURCE_LABEL[source],
        f.red_name,
        f.blue_name,
    )


def _has_pair(f: cp.DbFight) -> bool:
    return f.red_id is not None and f.blue_id is not None and f.red_id != f.blue_id


def plan_card(
    card: Card,
    existing: dict[tuple[int, str], tuple],
    get_predictor: Callable[[], tuple[Callable[[int, int, int], dict], str | None]],
    origin: str,
) -> tuple[list[cp.Forecast], dict[tuple[int, str], str]]:
    """(the rows to insert, why the model failed, by fight and source). What is
    already frozen is not computed again, whatever it says."""
    rows: list[cp.Forecast] = []
    errors: dict[tuple[int, str], str] = {}
    for f in card.alive:
        if not _has_pair(f):
            continue
        if (f.id, "model") not in existing:
            try:
                predictor, trained_at = get_predictor()
                row = cp.freeze_model({f.id: f}, predictor, trained_at, origin)[0]
                if cprev._valid_probability(row.p_red) is None:
                    raise ValueError("probabilidad imposible: %r" % row.p_red)
                rows.append(row)
            except Exception as exc:  # noqa: BLE001 - one fight must not stop the rest
                errors[(f.id, "model")] = "%s: %s" % (type(exc).__name__, exc)
        if (f.id, "casas") not in existing:
            # Nothing for a fight without usable odds.
            rows.extend(cp.freeze_casas({f.id: f}, origin))
    return rows, errors


def gaps(
    card: Card,
    existing: dict[tuple[int, str], tuple],
    failed: dict[tuple[int, str], str],
) -> list[tuple[str, bool]]:
    """What the card has NOT frozen: (reason, broken). Broken is red at once;
    the rest is tolerated while another pass is left."""
    if not card.fights:
        return [("la cartelera esta vacia", False)]
    out: list[tuple[str, bool]] = []
    for f in card.alive:
        for source in SOURCES:
            label = _label(f, source)
            old = existing.get((f.id, source))
            if old is not None:
                if {old[0], old[1]} != {f.red_id, f.blue_id}:
                    out.append(("%s: lo congelado es de OTRA pareja" % label, True))
            elif not _has_pair(f):
                out.append(("%s: rival sin confirmar" % label, False))
            elif (f.id, source) in failed:
                out.append(("%s: %s" % (label, failed[(f.id, source)]), True))
            elif source == "casas" and cp.devig(f.odds_red, f.odds_blue) is None:
                out.append(("%s: sin cuota en la base" % label, False))
            else:
                out.append(("%s: cambio mientras se calculaba" % label, False))
    return out


# --------------------------------------------------------------------------- SQL
def build_guarded_insert(fc: cp.Forecast) -> tuple[str, tuple]:
    """INSERT only if NOW the fight still has the same pair and is alive, and
    its card has neither a result nor started. Never overwrites. RETURNING
    tells whether it was written.

    🪤 clock_timestamp(), not NOW(): NOW() is frozen at the start of the
    transaction, so the last rows could be written after the card began."""
    plain, values = cp.build_insert(fc, replace=False)
    placeholders = plain[plain.index("VALUES (") + len("VALUES (") : plain.rindex(") ON CONFLICT")]
    sql = (
        "INSERT INTO fight_forecasts (%s) SELECT %s"
        " WHERE EXISTS (SELECT 1 FROM fights f JOIN events e ON e.id = f.event_id"
        " WHERE f.id = %%s AND f.fighter_red_id = %%s AND f.fighter_blue_id = %%s"
        " AND f.status IS DISTINCT FROM 'cancelled'"
        " AND NOT %s AND %s > clock_timestamp())"
        " ON CONFLICT (fight_id, source) DO NOTHING RETURNING fight_id"
        % (
            ", ".join(cp.INSERT_COLUMNS),
            placeholders.replace("NOW()", "clock_timestamp()"),
            cprev._EVENT_HAS_RESULT,
            cprev._event_start_sql(),
        )
    )
    return sql, values + (fc.fight_id, fc.red_fighter_id, fc.blue_fighter_id)


def read_state(
    dsn: str, now: datetime, hours: int
) -> tuple[list[Card] | None, dict[tuple[int, str], tuple]]:
    """(the cards around now, what they have frozen); None without the table."""
    conn = _connect(dsn, readonly=True)
    try:
        cur = conn.cursor()
        if not _table_exists(cur):
            return None, {}
        cur.execute(CARDS_SQL, cprev.date_range(now, hours // 24 + 1))
        cards = cards_from_rows(cur.fetchall())
        return cards, _existing(cur, sorted(i for c in cards for i in c.fights))
    finally:
        conn.close()


def write(dsn: str, forecasts: list[cp.Forecast]) -> int:
    """Rows written: the guard or a conflict may leave some out."""
    conn = _connect(dsn, readonly=False)
    written = 0
    try:
        cur = conn.cursor()
        for fc in forecasts:
            cur.execute(*build_guarded_insert(fc))
            written += cur.fetchone() is not None
        # 🪤 Explicit commit: psycopg2 does not autocommit (see fijar_videos_evento).
        conn.commit()
    finally:
        conn.close()
    return written


# --------------------------------------------------------------------------- CLI
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="congelar_velada",
        description="Congela el modelo y las casas de la velada de esta semana. En seco salvo --aplicar.",
    )
    parser.add_argument(
        "--horas",
        type=int,
        default=DEFAULT_HOURS,
        help="velada que empieza en las proximas N horas (%d)" % DEFAULT_HOURS,
    )
    parser.add_argument(
        "--aplicar",
        action="store_true",
        help="escribe de verdad con DATABASE_URL_OWNER (entorno o .env)",
    )
    return parser


def main(argv=None, now: datetime | None = None) -> int:
    args = build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    if args.aplicar and args.horas > DEFAULT_HOURS:
        # A forecast frozen weeks ahead could never be corrected.
        raise SystemExit("Con --aplicar, --horas no puede pasar de %d." % DEFAULT_HOURS)
    fixed_clock = now is not None
    now = cprev._aware(now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    # Both URLs are checked before any connection is opened.
    dsn = _dsn(owner=False)
    write_dsn = _dsn(owner=True) if args.aplicar else None
    if write_dsn is not None:
        why = cprev.same_database(dsn, write_dsn)
        if why:
            print("ABORTA: las dos URLs no apuntan a la misma base (%s)." % why)
            return 1

    cards, existing = read_state(dsn, now, args.horas)
    if cards is None:
        print("ABORTA: falta la tabla fight_forecasts (migracion 035).")
        return 1
    pending = upcoming_cards(cards, now, args.horas)
    print(
        "CONGELAR · %s · proximas %d h"
        % (now.strftime("%Y-%m-%d %H:%M UTC"), args.horas)
    )
    if not pending:
        print("No hay velada por empezar.")

    loaded: list[Any] = []

    def get_predictor():
        # Loading takes a minute: once, and only if some fight needs it. A load
        # that fails is not retried fight by fight.
        if not loaded:
            try:
                loaded.append(_local_predictor())
            except Exception as exc:  # noqa: BLE001 - the odds are still frozen
                loaded.append(exc)
        if isinstance(loaded[0], Exception):
            raise loaded[0]
        return loaded[0]

    origin = "sabado" if now.weekday() == 5 else "viernes"
    failed: dict[tuple[int, str], str] = {}
    for card in pending:
        rows, errors = plan_card(card, existing, get_predictor, origin)
        failed.update(errors)
        print()
        print(
            "VELADA %s · %s · empieza %s · %d combates vivos"
            % (
                card.event_id,
                card.name,
                card.start.strftime("%Y-%m-%d %H:%M UTC"),
                len(card.alive),
            )
        )
        cp._print_plan(rows, card.fights)
        if not args.aplicar:
            print("SIMULACION. Nada escrito (se escribirian %d)." % len(rows))
            existing.update(
                {
                    (r.fight_id, r.source): (r.red_fighter_id, r.blue_fighter_id)
                    for r in rows
                }
            )
        elif rows:
            print("ESCRITO: %d filas en fight_forecasts." % write(write_dsn, rows))

    # The verdict comes from the DB as it is NOW, not from what we meant to
    # write: a fight added, cancelled or frozen by hand meanwhile counts right.
    if args.aplicar and pending:
        # Computing takes minutes: «is another pass left?» is asked with the time
        # it is now, not the one it was when the run began.
        now = now if fixed_clock else datetime.now(timezone.utc)
        cards, existing = read_state(dsn, now, args.horas)
    red = False
    for card in to_check(cards or [], now, args.horas):
        found = gaps(card, existing, failed)
        if not found:
            print("COMPLETA: la velada %s." % card.event_id)
            continue
        started = card.start <= now or card.has_result
        last = started or is_last_chance(card, now)
        print()
        print(
            "VELADA %s: %d sin congelar%s"
            % (card.event_id, len(found), " y YA HA EMPEZADO" if started else "")
        )
        for line, _broken in found:
            print("  falta %s" % line)
        if not last:
            print(
                "  Se reintenta el %s."
                % next_pass(now).strftime("%Y-%m-%d %H:%M UTC")
            )
        red = red or last or any(broken for _line, broken in found)
    if red:
        print()
        print(
            "ROJO: hay pronosticos sin congelar. Si la velada no ha empezado, a mano: "
            "scripts/congelar_pronosticos.py."
        )
    return 1 if red else 0


if __name__ == "__main__":
    raise SystemExit(main())
