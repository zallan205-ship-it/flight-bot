"""Tratte automatiche configurabili (Fase 3): generazione, config su DB,
comando /automatiche, sincronizzazione ricerche, migrazione, fasce a minuto.

Tutto simulato: nessuna chiamata Ryanair/Google/SerpApi/Telegram.
Date di riferimento: mercoledi' 2026-12-16, venerdi' 18, sabato 19,
domenica 20, lunedi' 21 dicembre 2026.
"""
import asyncio
import os
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch

for _name, _value in {
    "TELEGRAM_BOT_TOKEN": "test-token-not-real",
    "TELEGRAM_CHAT_ID": "1",
    "TOPIC_PSA_CAG": "11",
    "TOPIC_CAG_PSA": "12",
    "TOPIC_MANUAL": "13",
    "DATABASE_URL": "sqlite://",
}.items():
    os.environ.setdefault(_name, _value)

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker

import auto_routes
import bot
import db
from auto_routes import (
    LegConfig, default_config, format_config, generate_combinations,
    load_config, parse_weekday, parse_window, reset_config, save_leg,
    sync_auto_searches,
)
from models import (
    AutoRouteConfig, Base, MonitoredSearch, MonitorType, PriceSnapshot,
)

NOW = datetime(2026, 12, 16, 10, 0)          # mercoledi'
TOPICS = {("PSA", "CAG"): 11, ("CAG", "PSA"): 12}


@pytest.fixture
def session(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'auto.db'}")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    with Session() as s:
        yield s
    engine.dispose()


# ---------------------------------------------------------------- generazione

def test_default_combinations_both_schemas():
    combinations = generate_combinations(default_config(), 2, now=NOW)
    assert len(combinations) == 6       # 3 a settimana
    by_shape = {}
    for c in combinations:
        by_shape.setdefault(
            (c.schema_key, c.origin, c.departure_date.weekday(),
             c.return_date.weekday()), []).append(c)

    # Weekend a Pisa: sabato CAG->PSA dalle 14:00, ritorno lunedi' 05:00-07:30
    pisa = by_shape[("pisa", "CAG", 5, 0)]
    assert [c.departure_date for c in pisa] == [
        datetime(2026, 12, 19), datetime(2026, 12, 26)]
    assert [c.return_date for c in pisa] == [
        datetime(2026, 12, 21), datetime(2026, 12, 28)]   # lunedi' dopo il sabato
    assert pisa[0].outbound.earliest_minute == 14 * 60
    assert pisa[0].outbound.latest_minute is None
    assert pisa[0].return_leg.earliest_minute == 5 * 60
    assert pisa[0].return_leg.latest_minute == 7 * 60 + 30

    # Weekend a Cagliari, andata 1: venerdi' dalle 17:00 -> domenica dalle 12:00
    ven = by_shape[("cagliari", "PSA", 4, 6)]
    assert ven[0].departure_date == datetime(2026, 12, 18)
    assert ven[0].return_date == datetime(2026, 12, 20)   # domenica dopo il venerdi'
    assert ven[0].outbound.earliest_minute == 17 * 60
    assert ven[0].return_leg.earliest_minute == 12 * 60

    # Weekend a Cagliari, andata 2: sabato tutto il giorno -> stessa domenica
    sab = by_shape[("cagliari", "PSA", 5, 6)]
    assert sab[0].departure_date == datetime(2026, 12, 19)
    assert sab[0].return_date == datetime(2026, 12, 20)
    assert sab[0].outbound.earliest_minute is None
    assert sab[0].outbound.latest_minute is None


def test_today_occurrence_skipped_only_if_window_already_ended():
    saturday_afternoon = datetime(2026, 12, 19, 15, 0)
    combinations = generate_combinations(
        default_config(), 1, now=saturday_afternoon)
    departures = {(c.schema_key, c.departure_date) for c in combinations}
    # Pisa sabato dalle 14:00 (nessun limite finale): oggi resta inclusa.
    assert ("pisa", datetime(2026, 12, 19)) in departures
    # Cagliari andata1 venerdi': la prima occorrenza e' il venerdi' dopo.
    assert ("cagliari", datetime(2026, 12, 25)) in departures

    config = default_config()
    config["pisa"]["andata"] = LegConfig(
        weekday=5, earliest_minute=9 * 60, latest_minute=14 * 60)
    combinations = generate_combinations(config, 1, now=saturday_afternoon)
    pisa = [c for c in combinations if c.schema_key == "pisa"]
    assert pisa[0].departure_date == datetime(2026, 12, 26)  # fascia finita


def test_custom_weekdays_wrap_across_week():
    config = default_config()
    config["pisa"]["andata"] = LegConfig(weekday=6, earliest_minute=14 * 60)
    config["pisa"]["ritorno"] = LegConfig(weekday=2, earliest_minute=5 * 60)
    pisa = [c for c in generate_combinations(config, 1, now=NOW)
            if c.schema_key == "pisa"]
    assert pisa[0].departure_date == datetime(2026, 12, 20)   # domenica
    assert pisa[0].return_date == datetime(2026, 12, 23)      # mercoledi' dopo


# ---------------------------------------------------------------- parsing/validazione

@pytest.mark.parametrize("text,expected", [
    ("lunedì", 0), ("lunedi", 0), ("LUN", 0), ("venerdì", 4),
    ("sabato", 5), ("domenica", 6), ("martedi", 1),
])
def test_parse_weekday_italian(text, expected):
    assert parse_weekday(text) == expected


def test_parse_weekday_unknown_is_none():
    assert parse_weekday("funday") is None
    assert parse_weekday("14:00-") is None


@pytest.mark.parametrize("text,expected", [
    ("tutto", (None, None)),
    ("14:00-", (14 * 60, None)),
    ("-07:30", (None, 7 * 60 + 30)),
    ("05:00-07:30", (5 * 60, 7 * 60 + 30)),
    ("17-", (17 * 60, None)),
])
def test_parse_window_variants(text, expected):
    assert parse_window(text) == expected


@pytest.mark.parametrize("text", [
    "25:00-", "14:60-", "07:30-05:00", "abc", "-", "14", "14:00",
])
def test_parse_window_invalid(text):
    with pytest.raises(ValueError):
        parse_window(text)


def test_validate_rejects_return_same_day_as_outbound():
    config = default_config()
    config["pisa"]["ritorno"] = LegConfig(weekday=5)
    with pytest.raises(ValueError, match="stesso giorno"):
        generate_combinations(config, 1, now=NOW)


def test_validate_rejects_same_weekday_for_cagliari_outbounds():
    config = default_config()
    config["cagliari"]["andata2"] = LegConfig(weekday=4)
    with pytest.raises(ValueError, match="giorni diversi"):
        generate_combinations(config, 1, now=NOW)


def test_validate_rejects_inverted_or_out_of_range_window():
    config = default_config()
    config["pisa"]["andata"] = LegConfig(
        weekday=5, earliest_minute=20 * 60, latest_minute=14 * 60)
    with pytest.raises(ValueError, match="inizia dopo"):
        generate_combinations(config, 1, now=NOW)
    config["pisa"]["andata"] = LegConfig(weekday=7)
    with pytest.raises(ValueError, match="giorno"):
        generate_combinations(config, 1, now=NOW)


# ---------------------------------------------------------------- persistenza

def test_load_config_defaults_without_rows(session):
    assert load_config(session) == default_config()


def test_save_leg_persists_and_reset_restores_defaults(session):
    config = save_leg(session, load_config(session), "pisa", "ritorno",
                      LegConfig(weekday=0, earliest_minute=5 * 60,
                                latest_minute=8 * 60))
    session.commit()
    assert config["pisa"]["ritorno"].latest_minute == 8 * 60
    assert load_config(session)["pisa"]["ritorno"].latest_minute == 8 * 60
    assert session.query(AutoRouteConfig).count() == 1

    # Seconda modifica della stessa tratta: aggiorna, non duplica.
    save_leg(session, load_config(session), "pisa", "ritorno",
             LegConfig(weekday=1, earliest_minute=6 * 60))
    session.commit()
    assert session.query(AutoRouteConfig).count() == 1
    assert load_config(session)["pisa"]["ritorno"].weekday == 1

    assert reset_config(session) == default_config()
    session.commit()
    assert session.query(AutoRouteConfig).count() == 0
    assert load_config(session) == default_config()


def test_save_leg_invalid_config_is_not_persisted(session):
    with pytest.raises(ValueError, match="stesso giorno"):
        save_leg(session, load_config(session), "pisa", "ritorno",
                 LegConfig(weekday=5))
    session.rollback()
    assert session.query(AutoRouteConfig).count() == 0


def test_load_config_rejects_unknown_db_row(session):
    session.add(AutoRouteConfig(schema_key="roma", leg_key="andata", weekday=5))
    session.commit()
    with pytest.raises(ValueError, match="sconosciuti"):
        load_config(session)


def test_format_config_shows_defaults_and_windows():
    text = format_config(default_config())
    assert "Weekend a Pisa" in text
    assert "sabato, dalle 14:00 (default)" in text
    assert "lunedì, 05:00-07:30 (default)" in text
    assert "venerdì, dalle 17:00 (default)" in text
    assert "sabato, tutto il giorno (default)" in text
    assert "domenica, dalle 12:00 (default)" in text


# ---------------------------------------------------------------- sincronizzazione

def _auto(session):
    return session.query(MonitoredSearch).filter_by(
        monitor_type=MonitorType.AUTO_WEEKEND).all()


def test_sync_creates_searches_with_windows_topics_and_dedup(session):
    stats = sync_auto_searches(session, default_config(), 4, TOPICS, now=NOW)
    session.commit()
    assert stats == {"created": 12, "reused": 0, "deactivated": 0}
    searches = _auto(session)
    assert len(searches) == 12
    for s in searches:
        assert s.telegram_topic_id == TOPICS[(s.origin, s.destination)]
        assert s.active is True
        assert s.flight_key
    pisa = next(s for s in searches if s.origin == "CAG"
                and s.departure_date == datetime(2026, 12, 19))
    assert pisa.return_date == datetime(2026, 12, 21)
    assert pisa.earliest_departure_minute == 14 * 60
    assert pisa.earliest_return_minute == 5 * 60
    assert pisa.latest_return_minute == 7 * 60 + 30
    assert pisa.latest_return_hour == 7

    stats = sync_auto_searches(session, default_config(), 4, TOPICS, now=NOW)
    session.commit()
    assert stats == {"created": 0, "reused": 12, "deactivated": 0}
    assert len(_auto(session)) == 12


def test_sync_reuses_legacy_search_and_deactivates_obsolete(session):
    # Vecchio schema sabato->domenica 17:00, entrambe le direzioni.
    legacy_kept = MonitoredSearch(
        origin="PSA", destination="CAG",
        departure_date=datetime(2026, 12, 19, 17),
        return_date=datetime(2026, 12, 20, 17),
        monitor_type=MonitorType.AUTO_WEEKEND, telegram_topic_id=11,
        flight_key="PSACAG0001")
    legacy_obsolete = MonitoredSearch(
        origin="CAG", destination="PSA",
        departure_date=datetime(2026, 12, 19, 17),
        return_date=datetime(2026, 12, 20, 17),
        monitor_type=MonitorType.AUTO_WEEKEND, telegram_topic_id=12,
        flight_key="CAGPSA0002")
    promoted_obsolete = MonitoredSearch(
        origin="CAG", destination="PSA",
        departure_date=datetime(2026, 12, 26, 17),
        return_date=datetime(2026, 12, 27, 17),
        monitor_type=MonitorType.AUTO_WEEKEND, telegram_topic_id=13,
        flight_key="CAGPSA0003", full_monitoring=True)
    manual = MonitoredSearch(
        origin="PSA", destination="CAG",
        departure_date=datetime(2026, 12, 19), return_date=datetime(2026, 12, 20),
        monitor_type=MonitorType.MANUAL, telegram_topic_id=13,
        flight_key="PSACAG0004", full_monitoring=True)
    session.add_all([legacy_kept, legacy_obsolete, promoted_obsolete, manual])
    session.flush()
    session.add(PriceSnapshot(
        search_id=legacy_kept.id, source="ryanair", price_eur=49.98,
        days_before_departure=3))
    session.commit()
    kept_id = legacy_kept.id

    stats = sync_auto_searches(session, default_config(), 4, TOPICS, now=NOW)
    session.commit()

    # La PSA->CAG sab->dom esistente e' riusata (stesso id, storico intatto),
    # con le nuove fasce: andata tutto il giorno, ritorno domenica dalle 12.
    kept = session.get(MonitoredSearch, kept_id)
    assert kept.active is True
    assert kept.flight_key == "PSACAG0001"
    assert kept.earliest_departure_minute is None
    assert kept.earliest_return_minute == 12 * 60
    assert session.query(PriceSnapshot).filter_by(search_id=kept_id).count() == 1
    assert stats["reused"] == 1

    # La CAG->PSA sab->dom non e' piu' in configurazione: disattivata,
    # ma la promossa resta attiva sul topic manuale; la manuale intatta.
    assert session.get(MonitoredSearch, legacy_obsolete.id).active is False
    promoted = session.get(MonitoredSearch, promoted_obsolete.id)
    assert promoted.active is True
    assert promoted.telegram_topic_id == 13
    assert session.get(MonitoredSearch, manual.id).active is True
    assert stats["deactivated"] == 1
    # Nessuna duplicata per la combinazione riusata.
    same = [s for s in _auto(session)
            if s.origin == "PSA" and s.departure_date.date().isoformat() == "2026-12-19"
            and s.return_date.date().isoformat() == "2026-12-20"]
    assert len(same) == 1


def test_sync_after_config_change_deactivates_old_combination(session):
    sync_auto_searches(session, default_config(), 2, TOPICS, now=NOW)
    session.commit()
    config = save_leg(session, load_config(session), "pisa", "ritorno",
                      LegConfig(weekday=6, earliest_minute=18 * 60))
    stats = sync_auto_searches(session, config, 2, TOPICS, now=NOW)
    session.commit()
    # Ritorno Pisa ora domenica: 2 nuove sab->dom CAG->PSA, 2 sab->lun spente.
    assert stats["created"] == 2
    assert stats["deactivated"] == 2
    active_pisa = [s for s in _auto(session)
                   if s.origin == "CAG" and s.active
                   and s.departure_date.weekday() == 5]
    assert {s.return_date.weekday() for s in active_pisa} == {6}


# ---------------------------------------------------------------- comando Telegram

class _FakeMessage:
    def __init__(self):
        self.replies = []

    async def reply_text(self, text, **kwargs):
        self.replies.append(text)


def _run_command(session, args, chat_id=1):
    message = _FakeMessage()
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id), message=message)
    context = SimpleNamespace(args=args)
    Session = sessionmaker(bind=session.get_bind(), expire_on_commit=False)
    with patch.object(bot, "SessionLocal", Session):
        asyncio.run(bot.automatiche(update, context))
    return message.replies


def test_command_shows_current_config(session):
    replies = _run_command(session, [])
    assert "Weekend a Pisa" in replies[0]
    assert "lunedì, 05:00-07:30" in replies[0]
    assert "/automatiche reset" in replies[0]


def test_command_changes_weekday_and_window_and_syncs(session):
    replies = _run_command(
        session, ["pisa", "ritorno", "lunedì", "05:00-08:00"])
    assert "aggiornata" in replies[0]
    assert "05:00-08:00" in replies[0]
    assert load_config(session)["pisa"]["ritorno"].latest_minute == 8 * 60
    # Ricerche riallineate subito (52 settimane x 3 combinazioni).
    assert len(_auto(session)) == 52 * 3
    pisa = next(s for s in _auto(session) if s.origin == "CAG")
    assert pisa.latest_return_minute == 8 * 60


def test_command_changes_only_window_keeps_weekday(session):
    replies = _run_command(session, ["cagliari", "andata1", "18:30-"])
    assert "aggiornata" in replies[0]
    leg = load_config(session)["cagliari"]["andata1"]
    assert leg.weekday == 4
    assert leg.earliest_minute == 18 * 60 + 30


def test_command_reset_restores_defaults(session):
    _run_command(session, ["pisa", "andata", "sabato", "15:00-"])
    assert load_config(session)["pisa"]["andata"].earliest_minute == 15 * 60
    replies = _run_command(session, ["reset"])
    assert "ripristinata ai default" in replies[0]
    assert load_config(session) == default_config()


@pytest.mark.parametrize("args,fragment", [
    (["roma", "andata", "sabato"], "Schema non valido"),
    (["cagliari", "andata", "sabato"], "andata1"),
    (["pisa", "andata2", "sabato"], "Tratta non valida"),
    (["pisa", "ritorno", "25:00-"], "Orario non valido"),
    (["pisa", "ritorno", "sabato"], "stesso giorno"),
    (["pisa", "ritorno", "lunedi", "martedi"], "due giorni"),
    (["pisa"], "Servono schema"),
])
def test_command_validation_errors(session, args, fragment):
    replies = _run_command(session, args)
    assert fragment in replies[0]
    assert load_config(session) == default_config()   # nulla salvato


def test_command_only_in_configured_chat(session):
    replies = _run_command(session, [], chat_id=999)
    assert "solo nel gruppo configurato" in replies[0]
    replies = _run_command(
        session, ["pisa", "andata", "sabato", "15:00-"], chat_id=999)
    assert "solo nel gruppo configurato" in replies[0]
    assert load_config(session) == default_config()


# ---------------------------------------------------------------- migrazione

def test_init_db_adds_minute_columns_and_config_table(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
    with engine.begin() as connection:
        connection.execute(text(
            "CREATE TABLE monitored_search ("
            "id INTEGER PRIMARY KEY, origin VARCHAR(3), destination VARCHAR(3))"))
        connection.execute(text(
            "INSERT INTO monitored_search (id, origin, destination) "
            "VALUES (1, 'PSA', 'CAG')"))
    monkeypatch.setattr(db, "engine", engine)
    db.init_db()
    db.init_db()      # idempotente
    columns = {c["name"] for c in inspect(engine).get_columns("monitored_search")}
    assert {"earliest_departure_minute", "latest_departure_minute",
            "earliest_return_minute", "latest_return_minute"} <= columns
    assert "auto_route_config" in inspect(engine).get_table_names()
    with engine.connect() as connection:
        row = connection.execute(text(
            "SELECT origin, earliest_departure_minute "
            "FROM monitored_search WHERE id = 1")).one()
    assert row == ("PSA", None)     # riga preservata, fascia assente


# ---------------------------------------------------------------- fasce a minuto nelle fonti

def test_ryanair_minute_window_is_exact():
    import scrapers.ryanair as ryanair
    month = {"outbound": {"fares": [
        {"day": "2026-12-21", "departureDate": "2026-12-21T07:45:00",
         "price": {"value": 19.99}},
    ]}}
    response = Mock()
    response.json.return_value = month
    client = Mock()
    client.get.return_value = response
    ryanair._cache.clear()
    with patch.object(ryanair, "_client", client):
        # 07:45 fuori dalla fascia 05:00-07:30: nessun prezzo Ryanair.
        assert ryanair.scrape_price(
            "PSA", "CAG", datetime(2026, 12, 21),
            earliest_departure_minute=5 * 60,
            latest_departure_minute=7 * 60 + 30) is None
        # Con limite 08:00 il volo rientra.
        result = ryanair.scrape_price(
            "PSA", "CAG", datetime(2026, 12, 21),
            earliest_departure_minute=5 * 60,
            latest_departure_minute=8 * 60)
    assert result.price_eur == 19.99
    assert result.departure_time == "07:45"
    ryanair._cache.clear()


def test_google_minute_window_post_filters_options():
    import scrapers.google_flights as google

    def flight(price, hour, minute):
        segment = SimpleNamespace(departure=SimpleNamespace(time=(hour, minute)))
        return SimpleNamespace(price=str(price), airlines=["Ryanair"],
                               flights=[segment])

    html = "<html>AF_initDataCallback</html>"
    with patch.object(google, "_fetch_html", return_value=html), \
            patch.object(google, "parse", return_value=[
                flight(30, 7, 45), flight(40, 6, 0), flight(20, 4, 30)]), \
            patch.object(google, "_build_one_way_query",
                         return_value="query") as build:
        options = google.search_leg(
            "PSA", "CAG", datetime(2026, 12, 21), direct_only=True,
            earliest_minute=5 * 60, latest_minute=7 * 60 + 30)
    assert [(o.price_eur, o.time) for o in options] == [(40.0, "06:00")]
    # Query allargata: ora contenente il limite inferiore (5) e un'ora
    # oltre quella del limite superiore (7 -> 8), perche' la semantica
    # Google di latest_departure_hour non e' verificata; il taglio
    # esatto 05:00-07:30 resta il post-filtro locale qui sopra.
    assert build.call_args.args[3:] == (5, 8)


def test_serpapi_minute_window_filter():
    import scrapers.serpapi as serpapi
    options = [
        serpapi._Option(price_eur=30.0, departure_time="07:45",
                        airlines=["Ryanair"], stops=0),
        serpapi._Option(price_eur=40.0, departure_time="06:00",
                        airlines=["Ryanair"], stops=0),
    ]
    filtered = serpapi._filter(options, True, None, None,
                               earliest_minute=5 * 60,
                               latest_minute=7 * 60 + 30)
    assert [o.departure_time for o in filtered] == ["06:00"]


# ------------------------------------------------- review CodeRabbit PR #17

def test_config_sync_guard_serializes_discovery_and_edits():
    import threading
    acquired = []
    with auto_routes.config_sync_guard():
        def try_acquire():
            with auto_routes.config_sync_guard():
                acquired.append(True)
        thread = threading.Thread(target=try_acquire)
        thread.start()
        thread.join(timeout=0.3)
        assert acquired == []          # discovery/modifica in corso: attende
    thread.join(timeout=2)
    assert acquired == [True]


def test_store_result_discards_superseded_window(session):
    import scheduler
    search = MonitoredSearch(
        flight_key="PSA-CAG-2026-12-21-2026-12-28", origin="PSA",
        destination="CAG", departure_date=datetime(2026, 12, 21),
        return_date=datetime(2026, 12, 28), monitor_type=MonitorType.AUTO_WEEKEND,
        active=True, telegram_topic_id=11,
        latest_departure_minute=8 * 60)
    session.add(search)
    session.commit()
    fingerprint = scheduler._search_fingerprint(search)
    # /automatiche restringe la fascia mentre lo scraper e' in volo.
    search.latest_departure_minute = 7 * 60 + 30
    session.commit()
    result = SimpleNamespace(source="ryanair", price_eur=19.99,
                             departure_time="07:45", return_time="06:00")
    asyncio.run(scheduler._store_result(
        session, Mock(), search, result, expected_fingerprint=fingerprint))
    assert session.query(PriceSnapshot).count() == 0

    # Fascia invariata: il risultato viene salvato.
    fingerprint = scheduler._search_fingerprint(search)
    with patch.object(scheduler, "maybe_send_alert",
                      new=Mock(side_effect=lambda *a, **k: asyncio.sleep(0))):
        asyncio.run(scheduler._store_result(
            session, Mock(), search, result,
            expected_fingerprint=fingerprint))
    assert session.query(PriceSnapshot).count() == 1


def test_run_pass_skips_search_deactivated_before_its_turn(session):
    import scheduler
    search = MonitoredSearch(
        flight_key="CAGPSA0001", origin="CAG", destination="PSA",
        departure_date=datetime(2026, 12, 19),
        return_date=datetime(2026, 12, 21),
        monitor_type=MonitorType.AUTO_WEEKEND,
        active=False, telegram_topic_id=12)
    session.add(search)
    session.commit()
    scrape = Mock(side_effect=AssertionError("scrape vietato"))
    with patch.object(scheduler, "_scrape_search", scrape):
        retryable = asyncio.run(scheduler._run_pass(session, Mock(), [search]))
    assert retryable == []
    scrape.assert_not_called()


def test_config_sync_guard_async_cancellation_does_not_orphan_lock(monkeypatch):
    import threading

    class FakeLock:
        """Acquisizione bloccante controllata dal test (niente attese reali)."""

        def __init__(self):
            self.acquire_started = threading.Event()
            self.allow_acquire = threading.Event()
            self.released = threading.Event()
            self.releases = 0

        def acquire(self):
            self.acquire_started.set()
            self.allow_acquire.wait(timeout=5)
            return True

        def release(self):
            self.releases += 1
            self.released.set()

    fake = FakeLock()
    monkeypatch.setattr(auto_routes, "_config_sync_lock", fake)

    async def scenario():
        entered = []

        async def waiter():
            async with auto_routes.config_sync_guard_async():
                entered.append(True)

        task = asyncio.create_task(waiter())
        assert await asyncio.wait_for(
            asyncio.to_thread(fake.acquire_started.wait, 5), timeout=6)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # Il thread acquisisce DOPO la cancellazione: il lock deve
        # essere rilasciato dalla callback, non restare orfano.
        fake.allow_acquire.set()
        assert await asyncio.wait_for(
            asyncio.to_thread(fake.released.wait, 5), timeout=6), \
            "lock rimasto acquisito dopo cancellazione"
        assert fake.releases == 1
        assert entered == []

    asyncio.run(scenario())


def test_google_minute_window_ending_in_last_hour_omits_query_upper_bound():
    import scrapers.google_flights as google

    def flight(price, hour, minute):
        segment = SimpleNamespace(departure=SimpleNamespace(time=(hour, minute)))
        return SimpleNamespace(price=str(price), airlines=["Ryanair"],
                               flights=[segment])

    html = "<html>AF_initDataCallback</html>"
    with patch.object(google, "_fetch_html", return_value=html), \
            patch.object(google, "parse", return_value=[
                flight(30, 23, 45), flight(40, 23, 15)]), \
            patch.object(google, "_build_one_way_query",
                         return_value="query") as build:
        options = google.search_leg(
            "PSA", "CAG", datetime(2026, 12, 21), direct_only=True,
            earliest_minute=23 * 60, latest_minute=23 * 60 + 30)
    assert [(o.price_eur, o.time) for o in options] == [(40.0, "23:15")]
    # Nessun limite superiore nella query (23 potrebbe significare
    # entro le 23:00): il taglio esatto resta il post-filtro locale.
    assert build.call_args.args[3:] == (23, None)
