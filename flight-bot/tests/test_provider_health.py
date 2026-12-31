"""Test PR3 salute bot: notifiche guasto/ripristino per provider.

Tutto simulato: eventi check_event seminati su SQLite temporaneo,
nessuna chiamata reale Ryanair/Google/SerpApi/Telegram.
"""
import asyncio
import os
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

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
from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import sessionmaker

import db
import health
import provider_health
import scheduler
from alert_thresholds import (
    KEY_HEALTH_CYCLES, KEY_QUOTA_WARNING_PCT, load_thresholds,
    save_threshold,
)
from models import (
    Base, CheckEvent, MonitoredSearch, MonitorType, ProviderHealth,
)

BASE = datetime(2026, 12, 31, 12, 0, 0)  # UTC naive, come su DB
NOW_LOCAL = datetime(2026, 12, 31, 13, 0, 0)


@pytest.fixture()
def session(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'provider.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as s:
        yield s
    engine.dispose()


def make_search(session, day=6):
    search = MonitoredSearch(
        origin="PSA", destination="CAG",
        departure_date=datetime(2027, 2, day),
        return_date=datetime(2027, 2, day + 1),
        monitor_type=MonitorType.AUTO_WEEKEND, telegram_topic_id=11,
        active=True)
    session.add(search)
    session.commit()
    return search


def add_event(session, source, outcome, *, cycle="ciclo-1", kind=None,
              status=None, search_id=None, at=BASE,
              operation="scheduled"):
    event = CheckEvent(
        checked_at=at, source=source, operation=operation,
        search_id=search_id,
        cycle_id=cycle if operation == "scheduled" else None,
        outcome=outcome, kind=kind, status_code=status)
    session.add(event)
    session.commit()
    return event


def evaluate(session, *, cycle="ciclo-1", quota_used=6, quota_limit=200,
             now_local=NOW_LOCAL, mark_sent=True):
    """Valuta e simula l'invio riuscito delle notifiche ritornate."""
    notes = provider_health.evaluate(
        session, cycle_id=cycle, quota_used_month=quota_used,
        quota_month_limit=quota_limit, now_utc=BASE,
        now_local=now_local)
    if mark_sent:
        for source, text in notes:
            assert provider_health.mark_notification_sent(
                session, source, text, now_utc=BASE)
    return notes


def row(session, source):
    session.expire_all()
    return session.query(ProviderHealth).filter_by(source=source).one()


def texts(notes):
    return [text for _source, text in notes]


# ------------------------------------------------------- fonti a ciclo ----

class TestCycleSources:
    def test_fault_after_two_bad_cycles_once_then_recovery(self, session):
        s1, s2 = make_search(session, 6), make_search(session, 13)
        for search in (s1, s2):
            add_event(session, "ryanair", "error", cycle="c1",
                      kind="http", status=503, search_id=search.id,
                      at=BASE)
        assert evaluate(session, cycle="c1") == []
        state = row(session, "ryanair")
        assert (state.state, state.consecutive_failures) == ("degraded", 1)

        for search in (s1, s2):
            add_event(session, "ryanair", "error", cycle="c2",
                      kind="http", status=503, search_id=search.id,
                      at=BASE + timedelta(hours=3))
        notes = evaluate(session, cycle="c2")
        assert len(notes) == 1 and notes[0][0] == "ryanair"
        text = notes[0][1]
        assert "Guasto provider: Ryanair" in text
        assert "2 cicli consecutivi" in text
        assert "http HTTP 503" in text
        assert "Ricerche coinvolte nell'ultimo ciclo: 2" in text
        assert row(session, "ryanair").state == "down"

        # Terzo ciclo cattivo, kind diverso: nessuna ripetizione.
        add_event(session, "ryanair", "error", cycle="c3",
                  kind="timeout", search_id=s1.id,
                  at=BASE + timedelta(hours=6))
        assert evaluate(session, cycle="c3") == []
        assert row(session, "ryanair").consecutive_failures == 3

        # Primo ciclo con un successo (anche nessuna tariffa): ripristino.
        add_event(session, "ryanair", "no_fare", cycle="c4",
                  search_id=s1.id, at=BASE + timedelta(hours=9))
        notes = evaluate(session, cycle="c4")
        assert len(notes) == 1
        assert "Ryanair di nuovo raggiungibile" in notes[0][1]
        assert "nessuna tariffa" in notes[0][1]
        state = row(session, "ryanair")
        assert (state.state, state.consecutive_failures) == ("ok", 0)

    def test_partial_success_resets_streak_and_recovers(self, session):
        search = make_search(session)
        add_event(session, "google_flights", "error", cycle="c1",
                  kind="http", status=500, search_id=search.id)
        assert evaluate(session, cycle="c1") == []
        # Ciclo misto: un successo basta a non essere un guasto.
        add_event(session, "google_flights", "error", cycle="c2",
                  kind="http", status=500, search_id=search.id)
        add_event(session, "google_flights", "price", cycle="c2",
                  search_id=search.id)
        assert evaluate(session, cycle="c2") == []
        assert row(session, "google_flights").state == "ok"
        # Servono di nuovo 2 cicli cattivi pieni.
        add_event(session, "google_flights", "error", cycle="c3",
                  kind="http", status=500, search_id=search.id)
        assert evaluate(session, cycle="c3") == []
        add_event(session, "google_flights", "error", cycle="c4",
                  kind="http", status=500, search_id=search.id)
        notes = evaluate(session, cycle="c4")
        assert len(notes) == 1
        assert "Guasto provider: Google Flights" in notes[0][1]
        # Recupero parziale dal guasto: un successo notifica.
        add_event(session, "google_flights", "error", cycle="c5",
                  kind="http", status=500, search_id=search.id)
        add_event(session, "google_flights", "no_fare", cycle="c5",
                  search_id=search.id)
        notes = evaluate(session, cycle="c5")
        assert "Google Flights di nuovo raggiungibile" in notes[0][1]

    def test_same_cycle_evaluated_twice_counts_once(self, session):
        add_event(session, "ryanair", "error", cycle="c1", kind="http",
                  status=503)
        assert evaluate(session, cycle="c1") == []
        assert evaluate(session, cycle="c1") == []
        assert row(session, "ryanair").consecutive_failures == 1

    def test_missed_cycles_evaluated_in_order_once(self, session):
        assert evaluate(session, cycle="c0") == []  # semina le righe
        add_event(session, "ryanair", "error", cycle="c1", kind="http",
                  status=503, at=BASE)
        add_event(session, "ryanair", "error", cycle="c2", kind="http",
                  status=503, at=BASE + timedelta(hours=3))
        notes = evaluate(session, cycle="c2")
        assert len(notes) == 1
        assert row(session, "ryanair").consecutive_failures == 2

    def test_health_cycles_threshold_configurable(self, session):
        save_threshold(session, load_thresholds(session),
                       KEY_HEALTH_CYCLES, 3)
        session.commit()
        for cycle in ("c1", "c2"):
            add_event(session, "ryanair", "error", cycle=cycle,
                      kind="http", status=503)
            assert evaluate(session, cycle=cycle) == []
        add_event(session, "ryanair", "error", cycle="c3", kind="http",
                  status=503)
        notes = evaluate(session, cycle="c3")
        assert "3 cicli consecutivi" in notes[0][1]

    def test_health_cycles_one_alerts_at_first_bad_cycle(self, session):
        save_threshold(session, load_thresholds(session),
                       KEY_HEALTH_CYCLES, 1)
        session.commit()
        add_event(session, "ryanair", "error", cycle="c1", kind="http",
                  status=503)
        notes = evaluate(session, cycle="c1")
        assert len(notes) == 1
        assert "1 ciclo consecutivo" in notes[0][1]


# --------------------------------------------------------- Google bloccato ----

class TestGoogleBlocked:
    def test_blocked_entry_once_and_recovery(self, session):
        search = make_search(session)
        add_event(session, "google_flights", "blocked", cycle="c1",
                  kind="consent_required", search_id=search.id)
        notes = evaluate(session, cycle="c1")
        assert len(notes) == 1
        assert "Google Flights bloccato" in notes[0][1]
        assert "consent_required" in notes[0][1]
        assert "nessun alert ricorrente" in notes[0][1]
        assert row(session, "google_flights").state == "blocked"

        add_event(session, "google_flights", "blocked", cycle="c2",
                  kind="consent_required", search_id=search.id,
                  at=BASE + timedelta(hours=3))
        assert evaluate(session, cycle="c2") == []

        add_event(session, "google_flights", "price", cycle="c3",
                  search_id=search.id, at=BASE + timedelta(hours=6))
        notes = evaluate(session, cycle="c3")
        assert len(notes) == 1
        assert "Google Flights di nuovo raggiungibile" in notes[0][1]
        assert "Era bloccato dal" in notes[0][1]
        assert row(session, "google_flights").state == "ok"

    def test_known_block_seeded_without_entry_alert(self, session):
        # Blocco gia' nel registro prima del deploy di PR3: nessuna
        # notifica d'ingresso "nuova", stato seminato come bloccato.
        old = BASE - timedelta(days=13)
        add_event(session, "google_flights", "blocked", cycle="vecchio",
                  kind="consent_required", at=old)
        add_event(session, "google_flights", "blocked", cycle="c1",
                  kind="consent_required", at=BASE)
        assert evaluate(session, cycle="c1") == []
        state = row(session, "google_flights")
        assert state.state == "blocked"
        assert state.since == old
        # Il ripristino invece viene notificato.
        add_event(session, "google_flights", "no_fare", cycle="c2",
                  at=BASE + timedelta(hours=3))
        notes = evaluate(session, cycle="c2")
        assert "Google Flights di nuovo raggiungibile" in notes[0][1]

    def test_mixed_blocked_and_technical_counts_as_fault(self, session):
        for cycle in ("c1", "c2"):
            add_event(session, "google_flights", "blocked", cycle=cycle,
                      kind="consent_required")
            add_event(session, "google_flights", "error", cycle=cycle,
                      kind="http", status=500)
            notes = evaluate(session, cycle=cycle)
        assert len(notes) == 1
        assert "Guasto provider: Google Flights" in notes[0][1]
        assert row(session, "google_flights").state == "down"


# ---------------------------------------------------------------- SerpApi ----

class TestSerpApi:
    @pytest.mark.parametrize("kind", ["auth", "config"])
    def test_auth_config_immediate(self, session, kind):
        assert evaluate(session, cycle="c0") == []  # semina
        add_event(session, "serpapi", "error", cycle="c1", kind=kind,
                  status=401 if kind == "auth" else None)
        notes = evaluate(session, cycle="c1")
        assert len(notes) == 1
        assert "Guasto provider: SerpApi" in notes[0][1]
        assert "non si autoripara" in notes[0][1]
        assert row(session, "serpapi").state == "down"
        # Nessuna ripetizione al tentativo successivo.
        add_event(session, "serpapi", "error", cycle="c2", kind=kind,
                  status=401 if kind == "auth" else None)
        assert evaluate(session, cycle="c2") == []
        # Ripristino al primo successo.
        add_event(session, "serpapi", "price", cycle="c3")
        notes = evaluate(session, cycle="c3")
        assert "SerpApi di nuovo raggiungibile" in notes[0][1]

    def test_three_technical_attempts_quota_does_not_count(self, session):
        assert evaluate(session, cycle="c0") == []
        add_event(session, "serpapi", "error", cycle="c1", kind="http",
                  status=500)
        assert evaluate(session, cycle="c1") == []
        # Errore quota: ne' conta ne' azzera la serie tecnica.
        add_event(session, "serpapi", "error", cycle="c2", kind="quota")
        assert evaluate(session, cycle="c2") == []
        assert row(session, "serpapi").consecutive_failures == 1
        add_event(session, "serpapi", "error", cycle="c3",
                  kind="transport")
        assert evaluate(session, cycle="c3") == []
        add_event(session, "serpapi", "error", cycle="c4",
                  kind="timeout")
        notes = evaluate(session, cycle="c4")
        assert len(notes) == 1
        assert "3 tentativi definitivi falliti" in notes[0][1]
        assert "timeout" in notes[0][1]

    def test_manual_cerca_attempts_are_evaluated(self, session):
        assert evaluate(session, cycle="c0") == []
        add_event(session, "serpapi", "error", kind="auth", status=403,
                  operation="manual_cerca")
        notes = evaluate(session, cycle="c1")
        assert len(notes) == 1
        assert "Guasto provider: SerpApi" in notes[0][1]

    def test_quota_warning_once_then_exhausted(self, session):
        notes = evaluate(session, quota_used=159)
        assert notes == []
        notes = evaluate(session, quota_used=160)
        assert len(notes) == 1
        assert "Quota SerpApi in esaurimento" in notes[0][1]
        assert "160/200" in notes[0][1] and "80%" in notes[0][1]
        assert evaluate(session, quota_used=170) == []
        notes = evaluate(session, quota_used=200)
        assert len(notes) == 1
        assert "Quota SerpApi mensile esaurita" in notes[0][1]
        assert evaluate(session, quota_used=200) == []

    def test_quota_exhausted_first_sends_only_exhausted(self, session):
        notes = evaluate(session, quota_used=200)
        assert len(notes) == 1
        assert "esaurita" in notes[0][1]
        assert "in esaurimento" not in notes[0][1]

    def test_quota_new_month_warns_again_without_recovery(self, session):
        assert len(evaluate(session, quota_used=200)) == 1
        january = datetime(2027, 1, 15, 13, 0, 0)
        # Nuovo mese, uso basso: nessun messaggio di ripristino.
        assert evaluate(session, quota_used=10,
                        now_local=january) == []
        notes = evaluate(session, quota_used=165, now_local=january)
        assert len(notes) == 1
        assert "in esaurimento" in notes[0][1]

    def test_quota_threshold_configurable_and_limit_zero(self, session):
        save_threshold(session, load_thresholds(session),
                       KEY_QUOTA_WARNING_PCT, 50)
        session.commit()
        notes = evaluate(session, quota_used=100)
        assert "soglia di avviso 50%" in notes[0][1]
        assert evaluate(session, quota_used=200, quota_limit=0) == []


# ---------------------------------------------------- invio e persistenza ----

class TestPendingNotification:
    def _down_ryanair(self, session):
        for cycle in ("c1", "c2"):
            add_event(session, "ryanair", "error", cycle=cycle,
                      kind="http", status=503)
            notes = evaluate(session, cycle=cycle, mark_sent=False)
        assert len(notes) == 1
        return notes[0]

    def test_failed_send_retried_without_duplicating_state(self, session):
        source, text = self._down_ryanair(session)
        # Invio fallito: al ciclo dopo la stessa notifica ritorna,
        # la transizione non si ripete e il testo non si duplica.
        notes = evaluate(session, cycle="c3", mark_sent=False)
        assert notes == [(source, text)]
        assert row(session, "ryanair").consecutive_failures == 2
        # Invio riuscito: coda svuotata, last_alert_at registrato.
        assert provider_health.mark_notification_sent(
            session, source, text, now_utc=BASE)
        state = row(session, "ryanair")
        assert state.pending_notification is None
        assert state.last_alert_at == BASE
        assert evaluate(session, cycle="c4") == []

    def test_recovery_queued_after_pending_fault(self, session):
        source, fault_text = self._down_ryanair(session)
        add_event(session, "ryanair", "price", cycle="c3")
        notes = evaluate(session, cycle="c3", mark_sent=False)
        # Due messaggi separati, in ordine: guasto poi ripristino.
        assert len(notes) == 2
        assert notes[0] == (source, fault_text)
        assert "di nuovo raggiungibile" in notes[1][1]
        # Marcando inviato solo il guasto, il ripristino resta in
        # attesa come messaggio singolo.
        assert provider_health.mark_notification_sent(
            session, source, fault_text, now_utc=BASE)
        notes = evaluate(session, cycle="c4", mark_sent=False)
        assert len(notes) == 1
        assert "di nuovo raggiungibile" in notes[0][1]

    def test_mark_sent_unknown_text_is_noop(self, session):
        assert evaluate(session, cycle="c0") == []
        assert provider_health.mark_notification_sent(
            session, "ryanair", "testo mai accodato") is False


# ------------------------------------------------------------ soglie/stato ----

class TestThresholdsAndStato:
    @pytest.mark.parametrize("key,value", [
        (KEY_HEALTH_CYCLES, 0), (KEY_HEALTH_CYCLES, 11),
        (KEY_HEALTH_CYCLES, 2.5),
        (KEY_QUOTA_WARNING_PCT, 49), (KEY_QUOTA_WARNING_PCT, 101),
    ])
    def test_health_threshold_validation(self, session, key, value):
        with pytest.raises(ValueError):
            save_threshold(session, load_thresholds(session), key, value)
        session.rollback()

    def test_health_thresholds_roundtrip(self, session):
        thresholds = load_thresholds(session)
        assert thresholds.health_cycles == 2
        assert thresholds.quota_warning_pct == 80.0
        thresholds = save_threshold(
            session, thresholds, KEY_HEALTH_CYCLES, 4)
        thresholds = save_threshold(
            session, thresholds, KEY_QUOTA_WARNING_PCT, 90)
        session.commit()
        loaded = load_thresholds(session)
        assert loaded.health_cycles == 4
        assert isinstance(loaded.health_cycles, int)
        assert loaded.quota_warning_pct == 90.0

    def test_stato_shows_provider_state_and_pending(self, session):
        session.add(ProviderHealth(
            source="google_flights", state="blocked", since=BASE,
            consecutive_failures=0,
            pending_notification="in attesa"))
        session.commit()
        report = health.collect_health(
            session, now_utc=BASE, quota_usage={"month": 6, "hour": 0},
            quota_month_limit=200, quota_hour_limit=40)
        text = health.format_health(report, now_utc=BASE)
        assert "stato provider: bloccato (consenso)" in text
        assert "notifica in attesa di invio" in text
        assert "stato provider: non ancora valutato" in text

    def test_init_db_creates_provider_health_table(
            self, tmp_path, monkeypatch):
        engine = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
        monkeypatch.setattr(db, "engine", engine)
        db.init_db()
        db.init_db()  # idempotente
        assert "provider_health" in inspect(engine).get_table_names()
        engine.dispose()


# -------------------------------------------------------- scheduler wiring ----

class TestSchedulerWiring:
    def _bot(self):
        return MagicMock(send_message=AsyncMock())

    def test_update_sends_and_marks(self):
        bot = self._bot()
        with patch.object(scheduler, "SessionLocal",
                          return_value=MagicMock()), \
                patch.object(scheduler.provider_health, "evaluate",
                             return_value=[("ryanair", "testo")]), \
                patch.object(scheduler.provider_health,
                             "mark_notification_sent",
                             return_value=True) as mark:
            asyncio.run(scheduler._update_provider_health(bot, "c1"))
        bot.send_message.assert_awaited_once_with(
            chat_id=scheduler.TELEGRAM_CHAT_ID, text="testo")
        assert mark.call_count == 1
        assert mark.call_args.args[1:] == ("ryanair", "testo")

    def test_failed_send_does_not_mark(self):
        bot = MagicMock(send_message=AsyncMock(
            side_effect=RuntimeError("telegram giu'")))
        with patch.object(scheduler, "SessionLocal",
                          return_value=MagicMock()), \
                patch.object(scheduler.provider_health, "evaluate",
                             return_value=[("ryanair", "testo")]), \
                patch.object(scheduler.provider_health,
                             "mark_notification_sent") as mark:
            asyncio.run(scheduler._update_provider_health(bot, "c1"))
        mark.assert_not_called()

    def test_evaluation_failure_does_not_break_cycle(self):
        bot = self._bot()
        with patch.object(scheduler, "SessionLocal",
                          return_value=MagicMock()), \
                patch.object(scheduler.provider_health, "evaluate",
                             side_effect=RuntimeError("db giu'")):
            asyncio.run(scheduler._update_provider_health(bot, "c1"))
        bot.send_message.assert_not_awaited()


class TestReviewRegressions:
    def test_seed_pointer_does_not_skip_current_cycle(self, session):
        # Primo ciclo dopo il deploy: un evento manuale con id
        # maggiore non deve far saltare l'auth del ciclo corrente.
        add_event(session, "serpapi", "error", cycle="c1", kind="auth",
                  status=401)
        add_event(session, "serpapi", "error", kind="http", status=500,
                  operation="manual_cerca")
        notes = evaluate(session, cycle="c1")
        assert any("Guasto provider: SerpApi" in text
                   for _source, text in notes)
        assert row(session, "serpapi").state == "down"

    def test_blocked_error_success_still_notifies_recovery(self, session):
        add_event(session, "google_flights", "blocked", cycle="c1",
                  kind="consent_required")
        assert len(evaluate(session, cycle="c1")) == 1
        add_event(session, "google_flights", "error", cycle="c2",
                  kind="http", status=500)
        assert evaluate(session, cycle="c2") == []
        state = row(session, "google_flights")
        assert (state.state, state.consecutive_failures) == ("blocked", 1)
        add_event(session, "google_flights", "price", cycle="c3")
        notes = evaluate(session, cycle="c3")
        assert "Google Flights di nuovo raggiungibile" in notes[0][1]

    def test_blocked_error_blocked_no_duplicate_entry(self, session):
        add_event(session, "google_flights", "blocked", cycle="c1",
                  kind="consent_required")
        assert len(evaluate(session, cycle="c1")) == 1
        add_event(session, "google_flights", "error", cycle="c2",
                  kind="http", status=500)
        assert evaluate(session, cycle="c2") == []
        add_event(session, "google_flights", "blocked", cycle="c3",
                  kind="consent_required")
        assert evaluate(session, cycle="c3") == []
        state = row(session, "google_flights")
        assert (state.state, state.consecutive_failures) == ("blocked", 0)
        # Un singolo errore dopo il blocco non somma col precedente.
        add_event(session, "google_flights", "error", cycle="c4",
                  kind="http", status=500)
        assert evaluate(session, cycle="c4") == []
        assert row(session, "google_flights").state == "blocked"

    def test_failed_send_defers_same_provider_only(self):
        sent = []

        async def send(chat_id, text):
            if text == "guasto":
                raise RuntimeError("telegram giu'")
            sent.append(text)

        bot = MagicMock(send_message=AsyncMock(side_effect=send))
        notes = [("ryanair", "guasto"), ("ryanair", "ripristino"),
                 ("google_flights", "altro")]
        with patch.object(scheduler, "SessionLocal",
                          return_value=MagicMock()), \
                patch.object(scheduler.provider_health, "evaluate",
                             return_value=notes), \
                patch.object(scheduler.provider_health,
                             "mark_notification_sent",
                             return_value=True):
            asyncio.run(scheduler._update_provider_health(bot, "c1"))
        assert sent == ["altro"]

    def test_quota_lookup_and_evaluation_share_timestamp(self):
        with patch.object(scheduler, "SessionLocal",
                          return_value=MagicMock()), \
                patch.object(scheduler.quota_manager,
                             "usage_from_session",
                             return_value={"month": 7}) as usage, \
                patch.object(scheduler.provider_health, "evaluate",
                             return_value=[]) as evaluate_mock:
            scheduler._evaluate_provider_health_sync("c1")
        assert usage.call_args.kwargs["now"] is \
            evaluate_mock.call_args.kwargs["now_local"]
