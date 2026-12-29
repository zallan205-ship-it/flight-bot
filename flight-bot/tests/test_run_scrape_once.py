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


def _scrape_db(tmp_path):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from models import Base, MonitoredSearch, build_flight_key
    from datetime import datetime
    engine = create_engine(f"sqlite:///{tmp_path / 'scrape.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    session = factory()
    search = MonitoredSearch(
        origin="PSA", destination="CAG",
        departure_date=datetime(2027, 2, 6),
        return_date=datetime(2027, 2, 7),
        monitor_type=MonitorType.MANUAL, telegram_topic_id=13,
        full_monitoring=True, active=True)
    session.add(search)
    session.flush()
    search.flight_key = build_flight_key(search)
    session.commit()
    return engine, factory, session, search


def test_lock_search_if_unchanged_discards_stale_result(tmp_path):
    """Terzo giro CodeRabbit: lock riga + impronta prima del commit;
    una modifica committata da altra sessione fa scartare il risultato."""
    from scheduler import _search_fingerprint
    from models import bump_lifecycle_revision
    engine, factory, session, search = _scrape_db(tmp_path)
    fingerprint = _search_fingerprint(search)
    # Invariato: riga bloccata e restituita.
    locked = run_scrape_once._lock_search_if_unchanged(
        session, search, fingerprint)
    assert locked is not None and locked.id == search.id
    session.rollback()
    # Elimina committata da un'altra sessione durante lo scraping.
    other = factory()
    from models import MonitoredSearch
    row = other.query(MonitoredSearch).filter_by(id=search.id).first()
    row.active = False
    bump_lifecycle_revision(row)
    other.commit()
    other.close()
    assert run_scrape_once._lock_search_if_unchanged(
        session, search, fingerprint) is None
    session.rollback()
    session.close()
    engine.dispose()


def test_main_discards_snapshot_when_modified_during_scrape(
        tmp_path, monkeypatch):
    """Scarto dedicato in run_scrape_once: niente snapshot ne' alert
    se il monitoraggio cambia mentre lo scraper e' in volo."""
    import asyncio
    from models import MonitoredSearch, PriceSnapshot, bump_lifecycle_revision
    engine, factory, session, search = _scrape_db(tmp_path)
    session.close()
    alerts_sent = []

    def fake_scrape(*_args, **_kwargs):
        other = factory()
        row = other.query(MonitoredSearch).filter_by(id=search.id).first()
        row.active = False
        bump_lifecycle_revision(row)
        other.commit()
        other.close()
        return SimpleNamespace(price_eur=50.0, departure_time=None,
                               return_time=None)

    async def fake_alert(*_args, **_kwargs):
        alerts_sent.append(True)

    monkeypatch.setattr(run_scrape_once, "init_db", lambda: None)
    monkeypatch.setattr(run_scrape_once, "SessionLocal", factory)
    monkeypatch.setattr(run_scrape_once, "Bot", lambda token: object())
    monkeypatch.setattr(run_scrape_once, "scrape_google", fake_scrape)
    monkeypatch.setattr(run_scrape_once, "maybe_send_alert", fake_alert)
    asyncio.run(run_scrape_once.main())
    check = factory()
    assert check.query(PriceSnapshot).count() == 0
    assert alerts_sent == []
    check.close()
    engine.dispose()


def test_main_skips_search_deactivated_before_its_turn(
        tmp_path, monkeypatch):
    """Quarto giro CodeRabbit: il rollback di un risultato scartato
    scade gli oggetti caricati; una ricerca disattivata nel frattempo
    va saltata prima dello scraping, senza snapshot nello storico."""
    import asyncio
    from datetime import datetime
    from models import (MonitoredSearch, PriceSnapshot,
                        bump_lifecycle_revision, build_flight_key)
    engine, factory, session, search = _scrape_db(tmp_path)
    second = MonitoredSearch(
        origin="CAG", destination="PSA",
        departure_date=datetime(2027, 2, 13),
        return_date=datetime(2027, 2, 14),
        monitor_type=MonitorType.MANUAL, telegram_topic_id=13,
        full_monitoring=True, active=True)
    session.add(second)
    session.flush()
    second.flight_key = build_flight_key(second)
    session.commit()
    session.close()
    scrape_calls = []

    def fake_scrape(*_args, **_kwargs):
        scrape_calls.append(True)
        other = factory()
        for row in other.query(MonitoredSearch).all():
            row.active = False
            bump_lifecycle_revision(row)
        other.commit()
        other.close()
        return SimpleNamespace(price_eur=50.0, departure_time=None,
                               return_time=None)

    async def fake_alert(*_args, **_kwargs):
        raise AssertionError("nessun alert atteso")

    monkeypatch.setattr(run_scrape_once, "init_db", lambda: None)
    monkeypatch.setattr(run_scrape_once, "SessionLocal", factory)
    monkeypatch.setattr(run_scrape_once, "Bot", lambda token: object())
    monkeypatch.setattr(run_scrape_once, "scrape_google", fake_scrape)
    monkeypatch.setattr(run_scrape_once, "maybe_send_alert", fake_alert)
    asyncio.run(run_scrape_once.main())
    # Prima ricerca scartata (modificata in volo), seconda saltata
    # senza nemmeno scrapare.
    assert len(scrape_calls) == 1
    check = factory()
    assert check.query(PriceSnapshot).count() == 0
    check.close()
    engine.dispose()


def test_main_refreshes_search_deactivated_without_rollback(
        tmp_path, monkeypatch):
    """Quinto giro CodeRabbit: disattivazione da altra sessione senza
    rollback intermedio: il refresh prima del controllo active deve
    far saltare la seconda ricerca senza scrapparla."""
    import asyncio
    from datetime import datetime
    from models import (
        MonitoredSearch, PriceSnapshot, bump_lifecycle_revision,
        build_flight_key)
    engine, factory, session, search = _scrape_db(tmp_path)
    second = MonitoredSearch(
        origin="CAG", destination="PSA",
        departure_date=datetime(2027, 2, 13),
        return_date=datetime(2027, 2, 14),
        monitor_type=MonitorType.MANUAL, telegram_topic_id=13,
        full_monitoring=True, active=True)
    session.add(second)
    session.flush()
    second.flight_key = build_flight_key(second)
    session.commit()
    session.close()
    scrape_calls = []

    def fake_scrape(*_args, **_kwargs):
        scrape_calls.append(True)
        other = factory()
        row = other.query(MonitoredSearch).filter_by(
            id=second.id).first()
        row.active = False
        bump_lifecycle_revision(row)
        other.commit()
        other.close()
        return None  # nessun risultato: nessun rollback

    async def fake_alert(*_args, **_kwargs):
        raise AssertionError("nessun alert atteso")

    monkeypatch.setattr(run_scrape_once, "init_db", lambda: None)
    monkeypatch.setattr(run_scrape_once, "SessionLocal", factory)
    monkeypatch.setattr(run_scrape_once, "Bot", lambda token: object())
    monkeypatch.setattr(run_scrape_once, "scrape_google", fake_scrape)
    monkeypatch.setattr(run_scrape_once, "maybe_send_alert", fake_alert)
    asyncio.run(run_scrape_once.main())
    assert len(scrape_calls) == 1
    check = factory()
    assert check.query(PriceSnapshot).count() == 0
    check.close()
    engine.dispose()
