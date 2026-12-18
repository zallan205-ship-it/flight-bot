"""Test dei filtri di run_scrape_once: devono coincidere col ciclo automatico.

Nessun filtro orario per nessun monitoraggio; soli voli diretti soltanto per
i weekend automatici (AUTO_WEEKEND), come in scheduler.py.
"""
import os
from types import SimpleNamespace

# config.py legge queste variabili all'IMPORT: valori finti, mai credenziali reali.
for _name, _value in {
    "TELEGRAM_BOT_TOKEN": "test-token-not-real",
    "TELEGRAM_CHAT_ID": "1",
    "TOPIC_PSA_CAG": "11",
    "TOPIC_CAG_PSA": "12",
    "TOPIC_MANUAL": "13",
    "DATABASE_URL": "sqlite://",
}.items():
    os.environ.setdefault(_name, _value)

import run_scrape_once  # noqa: E402
from models import MonitorType  # noqa: E402


def test_auto_weekend_filters_direct_only_no_time_filters():
    search = SimpleNamespace(monitor_type=MonitorType.AUTO_WEEKEND)

    assert run_scrape_once.scrape_filters(search) == {
        "earliest_departure_hour": None,
        "earliest_return_hour": None,
        "direct_only": True,
    }


def test_manual_filters_no_direct_only_no_time_filters():
    search = SimpleNamespace(monitor_type=MonitorType.MANUAL)

    assert run_scrape_once.scrape_filters(search) == {
        "earliest_departure_hour": None,
        "earliest_return_hour": None,
        "direct_only": False,
    }
