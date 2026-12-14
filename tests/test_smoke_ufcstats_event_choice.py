"""Which card the ufcstats smoke opens (Issue #162).

Friday's smoke run arrived on Saturday 12-dic-2026 at 02:35Z and picked UFC 335,
dated that same day and not fought yet: zero stats rows, and a false alarm. The
smoke itself needs the network, so its choice is checked here, offline.
"""

from datetime import date
from types import SimpleNamespace

from tests.smoke.test_smoke_ufcstats import latest_fought_event


def _row(event_date):
    return SimpleNamespace(event=SimpleNamespace(event_date=event_date))


UFC_335 = _row(date(2026, 12, 12))
PREVIOUS = _row(date(2026, 12, 5))
INDEX = [UFC_335, PREVIOUS]


def test_elige_la_anterior_si_la_velada_es_hoy():
    assert latest_fought_event(INDEX, date(2026, 12, 12)) is PREVIOUS


def test_elige_la_anterior_en_plena_madrugada():
    """Sunday 01:00Z: Saturday's card is still being fought."""
    assert latest_fought_event(INDEX, date(2026, 12, 13)) is PREVIOUS


def test_el_lunes_ya_elige_la_del_sabado():
    assert latest_fought_event(INDEX, date(2026, 12, 14)) is UFC_335


def test_sin_ninguna_peleada_no_elige_nada():
    assert latest_fought_event([UFC_335, _row(None)], date(2026, 12, 12)) is None
