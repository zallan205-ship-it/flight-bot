"""Test PR1 salute bot: /stato onesto + primo ciclo a 5 minuti.

Tutto simulato, nessuna rete e nessuna chiamata reale ai provider:
DB SQLite temporaneo, update Telegram mockati, scheduler reale solo
per verificare la registrazione del job (nessun ciclo eseguito).
"""
import asyncio
import os
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

for _name, _value in {
    "TELEGRAM_BOT_TOKEN": "test-token-not-real",
    "TELEGRAM_CHAT_ID": "1",
    "TOPIC_PSA_CAG": "11",
    "TOPIC_CAG_PSA": "12",
    "TOPIC_MANUAL": "13",
    "DATABASE_URL": "sqlite://",
}.items():
    os.environ.setdefault(_name, _value)

import bot as bot_module  # noqa: E402
import health  # noqa: E402
import scheduler  # noqa: E402
from models import (  # noqa: E402
    AlertSent, Base, MonitoredSearch, MonitorType, PriceSnapshot,
    SerpApiQuotaUsage,
)
from quota_manager import usage_from_session  # noqa: E402

# "Adesso" di riferimento: 31/12/2026 06:00 UTC = 07:00 CET a Roma.
NOW_UTC = datetime(2026, 12, 31, 6, 0, 0)


@pytest.fixture()
def session(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'health.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as s:
        yield s
    engine.dispose()


def make_search(session, monitor_type=MonitorType.AUTO_WEEKEND,
                full=False, active=True, departure=datetime(2027, 2, 6)):
    search = MonitoredSearch(
        origin="PSA", destination="CAG", departure_date=departure,
        return_date=departure + timedelta(days=1),
        monitor_type=monitor_type, telegram_topic_id=11,
        full_monitoring=full, active=active,
    )
    session.add(search)
    session.commit()
    return search


def add_snapshot(session, search, source, scraped_at, price=50.0):
    snap = PriceSnapshot(
        search_id=search.id, source=source, price_eur=price,
        days_before_departure=50, scraped_at=scraped_at)
    session.add(snap)
    session.commit()
    return snap


def collect(session, **overrides):
    kwargs = dict(
        now_utc=NOW_UTC,
        quota_usage={"month": 6, "hour": 0},
        quota_month_limit=200, quota_hour_limit=40,
    )
    kwargs.update(overrides)
    return health.collect_health(session, **kwargs)


# ---------------------------------------------------------- aggregazioni ----

class TestCollectHealth:
    def test_active_counts_split_automatic_promoted_manual(self, session):
        make_search(session)
        make_search(session, departure=datetime(2027, 2, 13))
        make_search(session, full=True, departure=datetime(2027, 2, 20))
        make_search(session, monitor_type=MonitorType.MANUAL, full=True)
        make_search(session, active=False, departure=datetime(2027, 2, 27))
        report = collect(session)
        assert report.active_total == 4
        assert report.active_automatic == 2
        assert report.active_promoted == 1
        assert report.active_manual == 1

    def test_last_price_and_24h_per_source(self, session):
        auto = make_search(session)
        other = make_search(session, departure=datetime(2027, 2, 13))
        add_snapshot(session, auto, "ryanair", NOW_UTC - timedelta(hours=2))
        add_snapshot(session, auto, "ryanair", NOW_UTC - timedelta(hours=5))
        add_snapshot(session, other, "ryanair", NOW_UTC - timedelta(hours=30))
        add_snapshot(session, auto, "google_flights",
                     datetime(2026, 12, 18, 5, 45))
        report = collect(session)
        by_source = {s.source: s for s in report.sources}
        assert by_source["ryanair"].last_price_at == NOW_UTC - timedelta(hours=2)
        assert by_source["ryanair"].prices_last_24h == 2
        assert by_source["ryanair"].searches_last_24h == 1
        assert by_source["google_flights"].prices_last_24h == 0
        assert by_source["serpapi"].last_price_at is None
        assert by_source["serpapi"].prices_last_24h == 0

    def test_unknown_source_is_shown_not_dropped(self, session):
        auto = make_search(session)
        add_snapshot(session, auto, "nuova_fonte", NOW_UTC)
        report = collect(session)
        assert [s.source for s in report.sources] == [
            "ryanair", "google_flights", "serpapi", "nuova_fonte"]

    def test_last_alert_and_7d_count(self, session):
        auto = make_search(session)
        snap = add_snapshot(session, auto, "ryanair", NOW_UTC)
        session.add_all([
            AlertSent(search_id=auto.id, price_snapshot_id=snap.id,
                      sent_at=NOW_UTC - timedelta(days=1)),
            AlertSent(search_id=auto.id, price_snapshot_id=snap.id,
                      sent_at=NOW_UTC - timedelta(days=30)),
        ])
        session.commit()
        report = collect(session)
        assert report.last_alert_at == NOW_UTC - timedelta(days=1)
        assert report.alerts_last_7d == 1


# ---------------------------------------------------------- formattazione ----

class TestFormatHealth:
    def _seeded_text(self, session, **overrides):
        auto = make_search(session)
        make_search(session, full=True, departure=datetime(2027, 2, 13))
        make_search(session, monitor_type=MonitorType.MANUAL, full=True)
        add_snapshot(session, auto, "ryanair", NOW_UTC - timedelta(hours=2))
        add_snapshot(session, auto, "google_flights",
                     datetime(2026, 12, 18, 5, 45))
        report = collect(session, **overrides)
        return health.format_health(report, now_utc=NOW_UTC)

    def test_honest_labels_and_rome_conversion(self, session):
        text = self._seeded_text(session)
        assert "Ricerche attive: 3 (1 automatica, 1 promossa, 1 manuale)" in text
        # 04:00 UTC -> 05:00 CET; Google 18/12 05:45 UTC -> 06:45 CET.
        assert "ultimo prezzo: 31/12/2026 05:00 CET (2 h fa)" in text
        assert "ultimo prezzo: 18/12/2026 06:45 CET (13 giorni fa)" in text
        assert "SerpApi: nessun controllo registrato" in text
        assert "ultimo prezzo: nessun prezzo mai rilevato" in text
        # Registro esiti vuoto: dichiarato, non uno zero finto (PR2).
        assert "registro esiti controlli e' ancora vuoto" in text
        assert "non sono ricostruibili" in text
        assert "Quota SerpApi interna: mese 6/200 usate, 194 residue" in text
        assert "ora 0/40 usate, 40 residue" in text
        assert "Ultimo alert inviato: nessuno" in text

    def test_dst_conversion_summer(self, session):
        auto = make_search(session)
        # 01/07/2026 04:00 UTC = 06:00 CEST a Roma.
        add_snapshot(session, auto, "ryanair", datetime(2026, 7, 1, 4, 0))
        report = collect(session, now_utc=datetime(2026, 7, 1, 6, 0))
        text = health.format_health(
            report, now_utc=datetime(2026, 7, 1, 6, 0))
        assert "ultimo prezzo: 01/07/2026 06:00 CEST (2 h fa)" in text

    def test_quota_zero_and_exhausted(self, session):
        text = self._seeded_text(
            session, quota_usage={"month": 200, "hour": 41})
        assert "mese 200/200 usate, 0 residue" in text
        assert "ora 41/40 usate, 0 residue" in text
        report = collect(session, quota_usage={"month": 0, "hour": 0})
        text = health.format_health(report, now_utc=NOW_UTC)
        assert "mese 0/200 usate, 200 residue" in text

    def test_failure_counts_shown_with_chronic(self, session):
        text = self._seeded_text(session, failures={1: 4, 2: 1, 3: 0})
        assert "Ricerche in errore consecutivo: 2" in text
        assert "massimo 4 cicli consecutivi" in text
        assert "1 con almeno 3 fallimenti consecutivi" in text
        assert "azzerati a ogni riavvio" in text

    def test_no_failures_is_explicit_zero(self, session):
        text = self._seeded_text(session, failures={})
        assert "Ricerche in errore consecutivo: nessuna" in text

    def test_unknown_state_is_not_a_fake_zero(self, session):
        text = self._seeded_text(session, failures=None)
        assert "Avvio processo: non noto" in text
        assert "Ultimo ciclo di controllo: nessuno da questo avvio" in text
        assert "Prossimo ciclo di controllo: non noto" in text
        assert "Ricerche in errore consecutivo: non noto" in text

    def test_process_and_cycle_times(self, session):
        started = datetime(2026, 12, 30, 19, 54, tzinfo=timezone.utc)
        cycle_start = datetime(2026, 12, 31, 2, 54, tzinfo=timezone.utc)
        cycle_end = datetime(2026, 12, 31, 3, 10, tzinfo=timezone.utc)
        next_cycle = datetime(2026, 12, 31, 5, 59, tzinfo=timezone.utc)
        text = self._seeded_text(
            session, started_at=started,
            last_cycle_started_at=cycle_start,
            last_cycle_finished_at=cycle_end, next_cycle=next_cycle)
        assert "Avvio processo: 30/12/2026 20:54 CET" in text
        assert "Ultimo ciclo di controllo: iniziato 31/12/2026 03:54 CET" in text
        assert "terminato 31/12/2026 04:10 CET" in text
        assert "Prossimo ciclo di controllo: 31/12/2026 06:59 CET" in text


# ---------------------------------------------------------- stato processo ----

class TestProcessState:
    def test_started_and_cycle_marks(self):
        assert health.process_started_at() is None
        started = datetime(2026, 12, 31, 5, 0, tzinfo=timezone.utc)
        health.mark_process_started(started)
        assert health.process_started_at() == started
        health.mark_cycle_started(started)
        assert health.last_cycle() == (started, None)
        finished = started + timedelta(minutes=20)
        health.mark_cycle_finished(finished)
        assert health.last_cycle() == (started, finished)
        # Un nuovo ciclo azzera la fine precedente: "in corso".
        health.mark_cycle_started(finished)
        assert health.last_cycle() == (finished, None)

    def test_next_cycle_reads_registered_job(self):
        assert health.next_cycle_at() is None
        when = datetime(2026, 12, 31, 6, 5, tzinfo=timezone.utc)
        health.register_scraping_job(SimpleNamespace(next_run_time=when))
        assert health.next_cycle_at() == when

    def test_failure_counts_from_scheduler_provider(self):
        scheduler._consecutive_failures[7] = 2
        try:
            counts = health.failure_counts()
        finally:
            scheduler._consecutive_failures.pop(7, None)
        assert counts == {7: 2}
        # Copia: modificare il risultato non tocca i contatori veri.
        counts[7] = 99
        assert scheduler._consecutive_failures.get(7) is None

    def test_failure_counts_unknown_without_provider(self):
        health._reset_state(clear_providers=True)
        try:
            assert health.failure_counts() is None
        finally:
            # Ripristina la registrazione dello scheduler per la suite.
            health.register_failure_counts_provider(
                lambda: dict(scheduler._consecutive_failures))


# ---------------------------------------------------------- primo ciclo ----

class TestFirstCycle:
    def test_first_cycle_five_minutes_after_start(self):
        async def scenario():
            before = datetime.now(timezone.utc)
            sched = scheduler.start_scheduler()
            try:
                jobs = {job.func.__name__: job for job in sched.get_jobs()}
                job = jobs["run_scraping_cycle"]
                return before, job.next_run_time, job.trigger.interval
            finally:
                sched.shutdown(wait=False)

        before, next_run, interval = asyncio.run(scenario())
        delay = (next_run - before).total_seconds()
        assert 4 * 60 < delay <= 5 * 60 + 5
        assert interval == timedelta(minutes=180)
        # /stato legge lo stesso job registrato.
        assert health.next_cycle_at() == next_run


# ---------------------------------------------------------- quota ----

class TestQuotaUsageFromSession:
    def test_reads_current_periods_without_closing(self, session):
        now_local = datetime(2026, 12, 31, 7, 30)
        session.add_all([
            SerpApiQuotaUsage(period_key="2026-12", request_count=6),
            SerpApiQuotaUsage(period_key="2026-12-31T07", request_count=2),
            SerpApiQuotaUsage(period_key="2026-11", request_count=99),
        ])
        session.commit()
        assert usage_from_session(session, now=now_local) == {
            "month": 6, "hour": 2}
        # Sessione ancora utilizzabile dal chiamante.
        assert session.query(SerpApiQuotaUsage).count() == 3

    def test_missing_rows_are_zero(self, session):
        assert usage_from_session(
            session, now=datetime(2026, 12, 31, 7, 30)) == {
            "month": 0, "hour": 0}


# ---------------------------------------------------------- comando /stato ----

def _update(chat_id=1):
    update = SimpleNamespace()
    update.effective_chat = SimpleNamespace(id=chat_id)
    update.message = SimpleNamespace(reply_text=AsyncMock())
    return update


def _run_stato(session_factory, chat_id=1, args=None):
    update = _update(chat_id)
    context = SimpleNamespace(args=args or [])
    with patch.object(bot_module, "SessionLocal", session_factory):
        asyncio.run(bot_module.stato(update, context))
    return update.message.reply_text.await_args.args[0]


@pytest.fixture()
def session_factory(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'stato.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    yield factory
    engine.dispose()


class TestStatoCommand:
    def test_stato_in_menu_and_handlers(self):
        assert "stato" in {name for name, _ in bot_module.BOT_COMMANDS}
        assert bot_module._COMMAND_HANDLERS["stato"] is bot_module.stato

    def test_wrong_chat_is_refused(self, session_factory):
        text = _run_stato(session_factory, chat_id=999)
        assert "solo nel gruppo configurato" in text

    def test_args_show_usage(self, session_factory):
        text = _run_stato(session_factory, args=["extra"])
        assert text.startswith("Uso: /stato")

    def test_stato_reports_seeded_data(self, session_factory):
        with session_factory() as s:
            auto = make_search(s)
            add_snapshot(s, auto, "ryanair",
                         datetime.now(timezone.utc).replace(tzinfo=None))
        health.mark_process_started()
        text = _run_stato(session_factory)
        assert text.startswith("🩺 Stato del bot")
        assert "Ricerche attive: 1 (1 automatica, 0 promosse, 0 manuali)" in text
        assert "Ryanair:" in text
        assert "Quota SerpApi interna: mese 0/200 usate, 200 residue" in text
        assert "Ricerche in errore consecutivo: nessuna" in text


class TestReviewFixes:
    """Regressioni review CodeRabbit PR #24."""

    def test_cycle_finish_marker_even_if_session_creation_fails(self):
        with patch.object(scheduler, "SessionLocal",
                          side_effect=RuntimeError("db giu")):
            with pytest.raises(RuntimeError):
                asyncio.run(scheduler.run_scraping_cycle())
        started, finished = health.last_cycle()
        assert started is not None
        assert finished is not None and finished >= started

    def test_cycle_finish_marker_even_if_bot_creation_fails(self, session_factory):
        with patch.object(scheduler, "SessionLocal", session_factory), \
                patch.object(scheduler, "Bot",
                             side_effect=RuntimeError("token")):
            with pytest.raises(RuntimeError):
                asyncio.run(scheduler.run_scraping_cycle())
        started, finished = health.last_cycle()
        assert started is not None and finished is not None

    def test_stato_db_reads_run_off_event_loop(self, session_factory):
        seen = {}
        main_thread = threading.get_ident()

        def recording_factory():
            seen["thread"] = threading.get_ident()
            return session_factory()

        text = _run_stato(recording_factory)
        assert text.startswith("🩺 Stato del bot")
        assert seen["thread"] != main_thread

    def test_stato_db_failure_is_generic_error(self):
        def broken_factory():
            raise RuntimeError("db giu")

        text = _run_stato(broken_factory)
        assert "Non sono riuscito a leggere lo stato" in text
