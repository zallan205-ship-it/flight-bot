"""Test PR2 salute bot: registro esiti controlli check_event.

Tutto simulato, nessuna rete e nessuna chiamata reale ai provider:
provider mockati, DB SQLite temporaneo, Telegram mockato. Copre
collector con fallback (errore+successo, no-fare+consenso, SerpApi
quota/config con requests_sent=0), isolamento del fallimento di
scrittura, prune retention 90 giorni, aggregazioni /stato ultimo
controllo vero e statistiche fallimenti base.
"""
import asyncio
import os
import threading
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, Mock

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

for _name, _value in {
    "TELEGRAM_BOT_TOKEN": "test-token-not-real",
    "TELEGRAM_CHAT_ID": "1",
    "TOPIC_PSA_CAG": "11",
    "TOPIC_CAG_PSA": "12",
    "TOPIC_MANUAL": "13",
    "DATABASE_URL": "sqlite:///:memory:",
}.items():
    os.environ.setdefault(_name, _value)

import bot as bot_module  # noqa: E402
import check_events  # noqa: E402
import health  # noqa: E402
import scheduler  # noqa: E402
from models import (  # noqa: E402
    Base, CheckEvent, MonitoredSearch, MonitorType, PriceSnapshot,
)
from scrapers import FlightOption, ScrapedPrice  # noqa: E402
from scrapers.google_flights import ScraperError  # noqa: E402

DEP = datetime(2027, 2, 6)
RET = datetime(2027, 2, 7)
NOW_UTC = datetime(2026, 12, 31, 6, 0, 0)


@pytest.fixture()
def session(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'check.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as s:
        yield s
    engine.dispose()


@pytest.fixture()
def session_factory(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'check-factory.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    yield factory
    engine.dispose()


def make_search(session, origin="PSA", destination="CAG",
                monitor_type=MonitorType.AUTO_WEEKEND, departure=DEP):
    search = MonitoredSearch(
        origin=origin, destination=destination, departure_date=departure,
        return_date=RET, monitor_type=monitor_type, telegram_topic_id=11,
        full_monitoring=monitor_type == MonitorType.MANUAL, active=True)
    session.add(search)
    session.commit()
    return search


def price(source="ryanair", value=49.0):
    return ScrapedPrice(
        price_eur=value, origin="PSA", destination="CAG",
        departure_date=DEP, return_date=RET, source=source,
        departure_time="15:40", return_time="06:05")


def outcomes(events):
    return [(e.source, e.outcome, e.kind, e.status_code) for e in events]


def stored(session):
    return [(e.source, e.outcome, e.kind, e.operation, e.search_id,
             e.cycle_id)
            for e in session.query(CheckEvent)
            .order_by(CheckEvent.id).all()]


# ------------------------------------------------------------ collector ----

class TestCollectorFallback:
    def _fallback(self, monkeypatch, ryanair, google):
        monkeypatch.setattr(scheduler, "scrape_ryanair", ryanair)
        monkeypatch.setattr(scheduler, "scrape_google", google)
        with check_events.collector(
                operation=check_events.OPERATION_SCHEDULED,
                search_id=7, cycle_id="a" * 32) as events:
            result = scheduler._scrape_with_fallback(
                "PSA", "CAG", DEP, RET)
        return result, events

    def test_ryanair_error_masked_by_google_price(self, monkeypatch):
        error = ScraperError("x", kind="http", status_code=503,
                             source="ryanair")
        result, events = self._fallback(
            monkeypatch, Mock(side_effect=error),
            Mock(return_value=price("google_flights")))
        assert result.source == "google_flights"
        assert outcomes(events) == [
            ("ryanair", "error", "http", 503),
            ("google_flights", "price", None, None),
        ]
        assert all(e.operation == "scheduled" and e.search_id == 7
                   and e.cycle_id == "a" * 32 for e in events)

    def test_no_fare_plus_consent_blocked_is_not_error(self, monkeypatch):
        consent = ScraperError("x", consent_required=True,
                               source="google_flights")
        result, events = self._fallback(
            monkeypatch, Mock(return_value=None),
            Mock(side_effect=consent))
        # Fix B invariato: nessun fallimento tecnico della ricerca.
        assert result is None
        assert outcomes(events) == [
            ("ryanair", "no_fare", None, None),
            ("google_flights", "blocked", "consent_required", None),
        ]

    def test_ryanair_price_skips_google(self, monkeypatch):
        google = Mock(side_effect=AssertionError("google vietato"))
        result, events = self._fallback(
            monkeypatch, Mock(return_value=price()), google)
        assert result.price_eur == 49.0
        assert outcomes(events) == [("ryanair", "price", None, None)]
        google.assert_not_called()

    def test_ryanair_error_plus_google_consent_raises(self, monkeypatch):
        monkeypatch.setattr(
            scheduler, "scrape_ryanair",
            Mock(side_effect=ScraperError(
                "x", kind="timeout", timed_out=True, source="ryanair")))
        monkeypatch.setattr(
            scheduler, "scrape_google",
            Mock(side_effect=ScraperError(
                "x", consent_required=True, source="google_flights")))
        with check_events.collector(
                operation=check_events.OPERATION_SCHEDULED) as events:
            with pytest.raises(ScraperError):
                scheduler._scrape_with_fallback("PSA", "CAG", DEP, RET)
        assert outcomes(events) == [
            ("ryanair", "error", "timeout", None),
            ("google_flights", "blocked", "consent_required", None),
        ]

    def test_no_collector_is_noop_and_never_raises(self):
        # Chiamata diretta fuori collector: nessun effetto, nessun errore.
        check_events.record_attempt("ryanair", "price")
        check_events.record_error("ryanair", RuntimeError("x"))
        with check_events.collector(
                operation=check_events.OPERATION_SCHEDULED) as events:
            check_events.record_attempt("ryanair", "esito-ignoto")
            check_events.record_attempt("", "price")
        assert events == []

    def test_unexpected_exception_recorded_as_unknown(self):
        with check_events.collector(
                operation=check_events.OPERATION_SCHEDULED) as events:
            with pytest.raises(ValueError):
                check_events.recorded_attempt(
                    "serpapi", Mock(side_effect=ValueError("bug")))
        assert outcomes(events) == [
            ("serpapi", "error", "unknown", None)]


class TestCercaCollector:
    def test_ryanair_error_then_serpapi_options(self, monkeypatch):
        monkeypatch.setattr(
            bot_module, "_ryanair_price",
            Mock(side_effect=ScraperError(
                "x", kind="transport", source="ryanair")))
        option = FlightOption(price_eur=60.0, departure_time="10:00",
                              return_time="12:00", airlines=["X"])
        monkeypatch.setattr(bot_module, "_serpapi_options",
                            Mock(return_value=[option]))
        with check_events.collector(
                operation=check_events.OPERATION_MANUAL_CERCA) as events:
            options = bot_module.search_options("PSA", "CAG", DEP, RET)
        assert options == [option]
        assert outcomes(events) == [
            ("ryanair", "error", "transport", None),
            ("serpapi", "price", None, None),
        ]
        assert all(e.operation == "manual_cerca" and e.search_id is None
                   and e.cycle_id is None for e in events)

    def test_no_fare_then_serpapi_empty(self, monkeypatch):
        monkeypatch.setattr(bot_module, "_ryanair_price",
                            Mock(return_value=None))
        monkeypatch.setattr(bot_module, "_serpapi_options",
                            Mock(return_value=[]))
        with check_events.collector(
                operation=check_events.OPERATION_MANUAL_CERCA) as events:
            assert bot_module.search_options("PSA", "CAG", DEP, RET) == []
        assert outcomes(events) == [
            ("ryanair", "no_fare", None, None),
            ("serpapi", "no_fare", None, None),
        ]

    def test_out_of_window_flights_are_no_fare_not_price(
            self, monkeypatch):
        # Review PR #25: la classificazione avviene DOPO la fascia.
        # Voli esistenti ma fuori fascia = no_fare per entrambi i
        # provider, nessuna opzione restituita.
        monkeypatch.setattr(bot_module, "_ryanair_price",
                            Mock(return_value=price()))
        option = FlightOption(price_eur=60.0, departure_time="11:00",
                              return_time="12:00", airlines=["X"])
        monkeypatch.setattr(bot_module, "_serpapi_options",
                            Mock(return_value=[option]))
        with check_events.collector(
                operation=check_events.OPERATION_MANUAL_CERCA) as events:
            options = bot_module.search_options(
                "PSA", "CAG", DEP, RET, fascia=(18 * 60, 23 * 60 + 59))
        assert options == []
        assert outcomes(events) == [
            ("ryanair", "no_fare", None, None),
            ("serpapi", "no_fare", None, None),
        ]

    def test_serpapi_quota_error_recorded(self, monkeypatch):
        monkeypatch.setattr(bot_module, "_ryanair_price",
                            Mock(return_value=None))
        error = ScraperError("x", kind="quota", source="serpapi")
        error.requests_sent = 0
        monkeypatch.setattr(bot_module, "_serpapi_options",
                            Mock(side_effect=error))
        with check_events.collector(
                operation=check_events.OPERATION_MANUAL_CERCA) as events:
            with pytest.raises(ScraperError):
                bot_module.search_options("PSA", "CAG", DEP, RET)
        assert outcomes(events)[-1] == ("serpapi", "error", "quota", None)


# --------------------------------------------------------- persistenza ----

class TestPersistEvents:
    def test_persist_writes_rows(self, session):
        search = make_search(session)
        with check_events.collector(
                operation=check_events.OPERATION_SCHEDULED,
                search_id=search.id, cycle_id="b" * 32) as events:
            check_events.record_attempt("ryanair", "no_fare")
            check_events.record_attempt(
                "google_flights", "blocked", kind="consent_required")
        assert check_events.persist_events(session, events) is True
        assert stored(session) == [
            ("ryanair", "no_fare", None, "scheduled", search.id, "b" * 32),
            ("google_flights", "blocked", "consent_required",
             "scheduled", search.id, "b" * 32),
        ]

    def test_persist_failure_is_isolated(self, session):
        search = make_search(session)
        # Tabella assente (es. rollback parziale): scrittura fallisce,
        # sessione resta utilizzabile, nessun errore propagato.
        session.execute(text("DROP TABLE check_event"))
        session.commit()
        with check_events.collector(
                operation=check_events.OPERATION_SCHEDULED,
                search_id=search.id) as events:
            check_events.record_attempt("ryanair", "price")
        assert check_events.persist_events(session, events) is False
        assert session.query(MonitoredSearch).count() == 1

    def test_persist_empty_is_noop(self, session):
        assert check_events.persist_events(session, []) is True
        assert session.query(CheckEvent).count() == 0

    @pytest.mark.parametrize("dialect,expected", [
        ("postgresql", [
            "SET LOCAL lock_timeout = '2000ms'",
            "SET LOCAL statement_timeout = '5000ms'",
        ]),
        ("sqlite", []),
    ])
    def test_persist_postgres_deadlines_only(self, dialect, expected):
        # Review PR #25: una scrittura lenta non deve tenere occupato
        # il worker scraper; deadline solo PostgreSQL (SQLite le
        # rifiuterebbe), impostate prima dell'inserimento.
        fake = MagicMock()
        fake.get_bind.return_value.dialect.name = dialect
        event = check_events.CollectedEvent(
            checked_at=NOW_UTC, source="ryanair",
            operation=check_events.OPERATION_SCHEDULED,
            search_id=1, cycle_id=None, outcome="price")
        assert check_events.persist_events(fake, [event]) is True
        statements = [str(call.args[0])
                      for call in fake.execute.call_args_list]
        assert statements == expected
        fake.add_all.assert_called_once()
        fake.commit.assert_called_once_with()


class TestSchedulerIntegration:
    def test_run_pass_persists_events_and_snapshot(
            self, session_factory, monkeypatch):
        # La scrittura del registro avviene fuori dal loop con
        # sessione worker propria (review PR #25).
        monkeypatch.setattr(scheduler, "SessionLocal", session_factory)
        session = session_factory()
        search = make_search(session)
        monkeypatch.setattr(scheduler, "scrape_ryanair",
                            Mock(return_value=None))
        monkeypatch.setattr(
            scheduler, "scrape_google",
            Mock(side_effect=ScraperError(
                "x", consent_required=True, source="google_flights")))
        retryable = asyncio.run(scheduler._run_pass(
            session, MagicMock(), [search], cycle_id="c" * 32))
        assert retryable == []
        assert stored(session) == [
            ("ryanair", "no_fare", None, "scheduled", search.id, "c" * 32),
            ("google_flights", "blocked", "consent_required",
             "scheduled", search.id, "c" * 32),
        ]
        # Nessun fallimento consecutivo: fix B invariato.
        assert scheduler._consecutive_failures == {}

    def test_run_pass_serpapi_quota_no_request_sent(
            self, session_factory, monkeypatch):
        monkeypatch.setattr(scheduler, "SessionLocal", session_factory)
        session = session_factory()
        search = make_search(session, destination="FCO",
                             monitor_type=MonitorType.MANUAL)
        monkeypatch.setattr(scheduler, "_claim_serpapi_daily_attempt",
                            lambda *a, **k: True)
        releases = []
        monkeypatch.setattr(
            scheduler, "_release_serpapi_daily_attempt",
            lambda search_id: releases.append(search_id))
        error = ScraperError("x", kind="config", source="serpapi")
        error.requests_sent = 0
        monkeypatch.setattr(scheduler, "scrape_serpapi",
                            Mock(side_effect=error))
        asyncio.run(scheduler._run_pass(
            session, MagicMock(), [search], cycle_id="d" * 32))
        # Slot giornaliero rilasciato come prima; tentativo registrato.
        assert releases == [search.id]
        assert stored(session) == [
            ("serpapi", "error", "config", "scheduled", search.id,
             "d" * 32)]

    def test_write_failure_does_not_block_snapshot(
            self, session_factory, monkeypatch):
        monkeypatch.setattr(scheduler, "SessionLocal", session_factory)
        session = session_factory()
        search = make_search(session)
        session.execute(text("DROP TABLE check_event"))
        session.commit()
        monkeypatch.setattr(scheduler, "scrape_ryanair",
                            Mock(return_value=price()))
        monkeypatch.setattr(
            scheduler, "maybe_send_alert",
            Mock(side_effect=lambda *a, **k: asyncio.sleep(0)))
        retryable = asyncio.run(scheduler._run_pass(
            session, MagicMock(), [search], cycle_id="e" * 32))
        assert retryable == []
        # Snapshot salvato nonostante il registro rotto.
        assert session.query(PriceSnapshot).count() == 1

    def test_cancelled_run_pass_still_persists_event(
            self, session_factory, monkeypatch):
        # Review PR #25: cancellazione del chiamante mentre il
        # provider e' in corso non deve perdere l'esito raccolto:
        # la flush sta nel thread worker.
        monkeypatch.setattr(scheduler, "SessionLocal", session_factory)
        session = session_factory()
        search = make_search(session)
        started = threading.Event()
        release = threading.Event()

        def blocking_ryanair(*args, **kwargs):
            started.set()
            assert release.wait(timeout=10)
            return price()

        monkeypatch.setattr(scheduler, "scrape_ryanair", blocking_ryanair)

        async def scenario():
            task = asyncio.create_task(scheduler._run_pass(
                session, MagicMock(), [search], cycle_id="f" * 32))
            assert await asyncio.to_thread(started.wait, 10)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            release.set()
            # Sentinella sullo stesso runner seriale: quando gira, il
            # worker precedente (provider + flush) ha finito.
            await scheduler.run_scrape(lambda: None)
            with session_factory() as s:
                return stored(s)

        assert asyncio.run(scenario()) == [
            ("ryanair", "price", None, "scheduled", search.id, "f" * 32)]


class TestCercaIntegration:
    def _run_cerca(self, monkeypatch, session_factory):
        replies = []

        async def reply_text(text, **kwargs):
            replies.append(text)

        monkeypatch.setattr(bot_module, "SessionLocal", session_factory)
        asyncio.run(bot_module._execute_cerca(
            reply_text, "PSA", "CAG", DEP, RET))
        return replies

    def test_cerca_persists_manual_events(
            self, monkeypatch, session_factory):
        monkeypatch.setattr(bot_module, "_ryanair_price",
                            Mock(return_value=price()))
        replies = self._run_cerca(monkeypatch, session_factory)
        assert any("Voli senza scali" in r for r in replies)
        with session_factory() as s:
            assert stored(s) == [
                ("ryanair", "price", None, "manual_cerca", None, None)]

    def test_cerca_error_persists_and_replies_generic(
            self, monkeypatch, session_factory):
        monkeypatch.setattr(bot_module, "_ryanair_price",
                            Mock(return_value=None))
        monkeypatch.setattr(
            bot_module, "_serpapi_options",
            Mock(side_effect=ScraperError(
                "x", kind="auth", status_code=401, source="serpapi")))
        replies = self._run_cerca(monkeypatch, session_factory)
        assert any("Non sono riuscito" in r for r in replies)
        with session_factory() as s:
            rows = stored(s)
        assert rows == [
            ("ryanair", "no_fare", None, "manual_cerca", None, None),
            ("serpapi", "error", "auth", "manual_cerca", None, None),
        ]

    def test_cancelled_cerca_still_persists_event(
            self, monkeypatch, session_factory):
        # Come lo scheduler: flush nel worker, esito conservato
        # anche se _execute_cerca viene cancellato in attesa.
        monkeypatch.setattr(bot_module, "SessionLocal", session_factory)
        started = threading.Event()
        release = threading.Event()

        def blocking_ryanair(*args, **kwargs):
            started.set()
            assert release.wait(timeout=10)
            return price()

        monkeypatch.setattr(bot_module, "_ryanair_price", blocking_ryanair)

        async def reply_text(text, **kwargs):
            return None

        async def scenario():
            task = asyncio.create_task(bot_module._execute_cerca(
                reply_text, "PSA", "CAG", DEP, RET))
            assert await asyncio.to_thread(started.wait, 10)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            release.set()
            # Sentinella sullo stesso runner seriale: quando gira, il
            # worker precedente (provider + flush) ha finito.
            await scheduler.run_scrape(lambda: None)
            with session_factory() as s:
                return stored(s)

        assert asyncio.run(scenario()) == [
            ("ryanair", "price", None, "manual_cerca", None, None)]


# -------------------------------------------------------------- prune ----

class TestPrune:
    def _add(self, session, checked_at, source="ryanair"):
        session.add(CheckEvent(
            checked_at=checked_at, source=source,
            operation="scheduled", outcome="price"))

    def test_prune_retention_boundary(self, session):
        self._add(session, NOW_UTC - timedelta(days=91))
        self._add(session, NOW_UTC - timedelta(days=90, seconds=1))
        self._add(session, NOW_UTC - timedelta(days=90))  # confine: resta
        self._add(session, NOW_UTC - timedelta(days=1))
        session.commit()
        deleted = check_events.prune_check_events(session, now_utc=NOW_UTC)
        session.commit()
        assert deleted == 2
        assert session.query(CheckEvent).count() == 2

    def test_discover_prunes_and_isolates_failure(
            self, session_factory, monkeypatch):
        with session_factory() as s:
            self._add(s, datetime.now(timezone.utc).replace(tzinfo=None)
                      - timedelta(days=100))
            self._add(s, datetime.now(timezone.utc).replace(tzinfo=None))
            s.commit()
        monkeypatch.setattr(scheduler, "SessionLocal", session_factory)
        monkeypatch.setattr(scheduler, "load_config", lambda s: object())
        monkeypatch.setattr(
            scheduler, "sync_auto_searches",
            lambda *a, **k: {"created": 0, "reused": 0, "deactivated": 0})
        scheduler.discover_new_weekends()
        with session_factory() as s:
            assert s.query(CheckEvent).count() == 1
            # Prune rotto (tabella assente): discover non fallisce.
            s.execute(text("DROP TABLE check_event"))
            s.commit()
        scheduler.discover_new_weekends()


# ---------------------------------------------------- source su errori ----

class TestErrorSource:
    def test_google_consent_error_has_source(self):
        from scrapers import google_flights
        google_flights._start_consent_cooldown()
        try:
            with pytest.raises(ScraperError) as exc:
                google_flights._fetch_html(Mock())
        finally:
            google_flights._reset_consent_cooldown()
        assert exc.value.source == "google_flights"
        assert exc.value.kind == "consent_required"

    def test_ryanair_parse_error_has_source(self, monkeypatch):
        from scrapers import ryanair
        ryanair._cache.clear()
        response = Mock()
        response.json.side_effect = ValueError("json rotto")
        client = Mock()
        client.get.return_value = response
        monkeypatch.setattr(ryanair, "_client", client)
        with pytest.raises(ScraperError) as exc:
            ryanair.scrape_price("PSA", "CAG", DEP)
        assert exc.value.source == "ryanair"
        assert exc.value.kind == "parse"


# ------------------------------------------------------------ /stato ----

class TestHealthCheckEvents:
    def _seed(self, session):
        search = make_search(session)
        rows = [
            # Ryanair: successo recente no_fare, errore http ieri.
            ("ryanair", "price", None, None, NOW_UTC - timedelta(hours=5)),
            ("ryanair", "no_fare", None, None, NOW_UTC - timedelta(hours=2)),
            ("ryanair", "error", "http", 503, NOW_UTC - timedelta(hours=3)),
            ("ryanair", "error", "http", 503, NOW_UTC - timedelta(hours=4)),
            ("ryanair", "error", "timeout", None,
             NOW_UTC - timedelta(days=3)),
            # Google: solo bloccato da consenso, nessun successo.
            ("google_flights", "blocked", "consent_required", None,
             NOW_UTC - timedelta(hours=2)),
            ("google_flights", "blocked", "consent_required", None,
             NOW_UTC - timedelta(hours=5)),
            # Fonte ignota solo nel registro: non deve sparire.
            ("nuova_fonte", "price", None, None, NOW_UTC),
        ]
        session.add_all([
            CheckEvent(source=source, outcome=outcome, kind=kind,
                       status_code=status, checked_at=when,
                       operation="scheduled", search_id=search.id)
            for source, outcome, kind, status, when in rows])
        session.commit()
        return search

    def _collect(self, session):
        return health.collect_health(
            session, now_utc=NOW_UTC,
            quota_usage={"month": 6, "hour": 0},
            quota_month_limit=200, quota_hour_limit=40)

    def test_aggregations_last_check_and_failures(self, session):
        self._seed(session)
        report = self._collect(session)
        by_source = {s.source: s for s in report.sources}
        ryanair = by_source["ryanair"]
        assert ryanair.last_success_at == NOW_UTC - timedelta(hours=2)
        assert ryanair.last_success_outcome == "no_fare"
        assert ryanair.last_failure_at == NOW_UTC - timedelta(hours=3)
        assert ryanair.last_failure_kind == "http"
        assert ryanair.last_failure_status == 503
        assert ryanair.checks_last_24h == {
            "price": 1, "no_fare": 1, "error": 2}
        assert ryanair.failures_last_24h_by_kind == [
            ("http", "error", 2)]
        google = by_source["google_flights"]
        assert google.last_success_at is None
        assert google.last_failure_outcome == "blocked"
        assert google.checks_last_24h == {"blocked": 2}
        assert by_source["serpapi"].last_check_at is None
        assert report.sources[-1].source == "nuova_fonte"
        assert report.check_register_since == NOW_UTC - timedelta(days=3)

    def test_format_shows_true_last_check(self, session):
        self._seed(session)
        text = health.format_health(self._collect(session), now_utc=NOW_UTC)
        assert "Controlli per fonte" in text
        assert "retention 90 giorni" in text
        # 04:00 UTC -> 05:00 CET, esito nessuna tariffa.
        assert ("Ryanair: ultimo controllo riuscito 31/12/2026 05:00 CET "
                "(2 h fa, nessuna tariffa)") in text
        assert "ultime 24h: 4 controlli (1 prezzi, 1 senza tariffa, " \
               "0 bloccati, 2 errori)" in text
        assert "ultimo fallimento: errore" in text
        assert "http HTTP 503" in text
        assert "fallimenti ultime 24h per tipo: http (errore)×2" in text
        assert "Google Flights: ultimo controllo riuscito: nessuno" in text
        assert "ultimo fallimento: bloccato" in text
        assert "consent_required" in text
        assert "SerpApi: nessun controllo registrato" in text
        assert "eventi sono conservati dal" in text
