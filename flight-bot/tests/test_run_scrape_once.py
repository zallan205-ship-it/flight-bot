"""Test dei filtri di run_scrape_once: devono coincidere col ciclo automatico.

Fasce orarie salvate sulla ricerca (automatiche: configurazione
/automatiche a precisione di minuto); soli voli diretti soltanto per le
automatiche (AUTO_WEEKEND), come in scheduler.py.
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


def test_auto_weekend_filters_use_stored_windows_direct_only():
    search = SimpleNamespace(
        monitor_type=MonitorType.AUTO_WEEKEND,
        earliest_departure_hour=14, latest_departure_hour=None,
        earliest_return_hour=5, latest_return_hour=7,
        earliest_departure_minute=14 * 60, latest_departure_minute=None,
        earliest_return_minute=5 * 60, latest_return_minute=7 * 60 + 30)

    assert run_scrape_once.scrape_filters(search) == {
        "earliest_departure_hour": 14,
        "latest_departure_hour": None,
        "earliest_return_hour": 5,
        "latest_return_hour": 7,
        "earliest_departure_minute": 14 * 60,
        "latest_departure_minute": None,
        "earliest_return_minute": 5 * 60,
        "latest_return_minute": 7 * 60 + 30,
        "direct_only": True,
    }


def test_manual_filters_use_stored_hour_windows_no_direct_only():
    search = SimpleNamespace(
        monitor_type=MonitorType.MANUAL,
        earliest_departure_hour=17, latest_departure_hour=19,
        earliest_return_hour=None, latest_return_hour=None)

    filters = run_scrape_once.scrape_filters(search)
    assert filters["earliest_departure_hour"] == 17
    assert filters["latest_departure_hour"] == 19
    assert filters["earliest_departure_minute"] is None
    assert filters["direct_only"] is False


def test_main_initializes_schema_before_opening_session(monkeypatch):
    """Regressione review PR #15: lo standalone scrive alert_sent (con
    alert_type) e deve migrare lo schema prima, come main.py, anche se il
    servizio non e' mai partito con questa versione."""
    import asyncio

    calls = []

    class _Query:
        def filter_by(self, **_kwargs):
            return self

        def limit(self, _n):
            return self

        def all(self):
            return []

    class _Session:
        def query(self, _model):
            return _Query()

        def close(self):
            calls.append("close")

    monkeypatch.setattr(run_scrape_once, "init_db", lambda: calls.append("init_db"))
    monkeypatch.setattr(
        run_scrape_once, "SessionLocal",
        lambda: calls.append("session") or _Session(),
    )
    monkeypatch.setattr(run_scrape_once, "Bot", lambda token: object())

    asyncio.run(run_scrape_once.main())

    assert calls == ["init_db", "session", "close"]
