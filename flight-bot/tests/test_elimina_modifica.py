""" /elimina e /modifica monitoraggi manuali/promossi (2026-12-29).

Tutto simulato: nessuna chiamata Ryanair/Google/SerpApi/Telegram.
Decisioni Alexander: pulsanti in /elenco per ogni tratta, promossi
che tornano automatici, storico conservato, nuova baseline alert
dopo cambio date.
"""
import asyncio
import os
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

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

import alerts
import bot
import db
import scheduler
from models import (
    Base, MonitoredSearch, MonitorType, PriceSnapshot,
    SerpApiManualAttempt, build_flight_key,
)

BASE_TIME = datetime(2026, 12, 29, 12, 0, 0)


@pytest.fixture()
def session(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'elimina.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as s:
        yield s
    engine.dispose()


@pytest.fixture()
def bot_session(session, monkeypatch):
    """I comandi bot usano SessionLocal: puntarlo alla sessione di test."""
    monkeypatch.setattr(bot, "SessionLocal", lambda: _SessionProxy(session))
    return session


class _SessionProxy:
    """Wrapper che non chiude la sessione di test a fine comando."""

    def __init__(self, session):
        self._session = session

    def __getattr__(self, name):
        return getattr(self._session, name)

    def close(self):
        pass


def make_search(session, monitor_type=MonitorType.MANUAL,
                full_monitoring=False, departure_day=6, return_day=7,
                active=True, topic=13):
    search = MonitoredSearch(
        origin="PSA", destination="CAG",
        departure_date=datetime(2027, 2, departure_day),
        return_date=(datetime(2027, 2, return_day)
                     if return_day else None),
        monitor_type=monitor_type, telegram_topic_id=topic,
        full_monitoring=full_monitoring, active=active,
    )
    session.add(search)
    session.flush()
    search.flight_key = build_flight_key(search)
    session.commit()
    return search


def add_snapshot(session, search, source, price, when):
    snap = PriceSnapshot(
        search_id=search.id, source=source, price_eur=price,
        days_before_departure=50, scraped_at=when)
    session.add(snap)
    session.commit()
    return snap


def make_update(args=None, chat_id=1):
    message = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(
        message=message,
        effective_chat=SimpleNamespace(id=chat_id))
    context = SimpleNamespace(args=args or [])
    return update, context


def make_callback(data, chat_id=1):
    query = SimpleNamespace(
        data=data, answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        message=SimpleNamespace(reply_text=AsyncMock()))
    update = SimpleNamespace(
        callback_query=query,
        effective_chat=SimpleNamespace(id=chat_id))
    return update, SimpleNamespace(args=[]), query


def reply_text(update):
    return update.message.reply_text.await_args.args[0]


# ---------------------------------------------------------------- elimina

def test_delete_manual_soft_delete_keeps_history(session):
    search = make_search(session)
    add_snapshot(session, search, "ryanair", 80.0, BASE_TIME)
    assert bot._delete_search(session, search) == "deleted"
    session.commit()
    assert search.active is False
    # Storico conservato per le statistiche.
    assert session.query(PriceSnapshot).count() == 1
    assert session.query(MonitoredSearch).count() == 1


def test_delete_promoted_returns_to_auto(session):
    search = make_search(session, monitor_type=MonitorType.AUTO_WEEKEND,
                         full_monitoring=True, topic=13)
    add_snapshot(session, search, "ryanair", 80.0, BASE_TIME)
    assert bot._delete_search(session, search) == "demoted"
    session.commit()
    assert search.active is True              # resta automatico
    assert search.full_monitoring is False
    assert search.telegram_topic_id == 11     # topic rotta PSA->CAG
    assert session.query(MonitoredSearch).count() == 1  # niente duplicati
    assert session.query(PriceSnapshot).count() == 1


def test_delete_auto_not_promoted_refused(session):
    search = make_search(session, monitor_type=MonitorType.AUTO_WEEKEND)
    assert bot._delete_search(session, search) == "auto"
    assert search.active is True


def test_delete_inactive(session):
    search = make_search(session, active=False)
    assert bot._delete_search(session, search) == "inactive"


def test_elimina_command_asks_confirmation(bot_session):
    search = make_search(bot_session)
    update, context = make_update([search.flight_key])
    asyncio.run(bot.elimina(update, context))
    assert "Eliminare" in reply_text(update)
    keyboard = update.message.reply_text.await_args.kwargs["reply_markup"]
    callbacks = [b.callback_data for row in keyboard.inline_keyboard
                 for b in row]
    assert callbacks == [f"delok|{search.id}", f"delno|{search.id}"]
    assert search.active is True  # niente eliminazione senza conferma


def test_elimina_command_unknown_and_wrong_chat(bot_session):
    update, context = make_update(["PSACAG9999"])
    asyncio.run(bot.elimina(update, context))
    assert "Nessun volo trovato" in reply_text(update)

    search = make_search(bot_session)
    update, context = make_update([search.flight_key], chat_id=999)
    asyncio.run(bot.elimina(update, context))
    assert "gruppo configurato" in reply_text(update)
    assert search.active is True


def test_callback_confirm_and_cancel(bot_session):
    search = make_search(bot_session)
    update, context, query = make_callback(f"delno|{search.id}")
    asyncio.run(bot.gestisci_pulsanti_elenco(update, context))
    assert search.active is True

    update, context, query = make_callback(f"delok|{search.id}")
    asyncio.run(bot.gestisci_pulsanti_elenco(update, context))
    assert search.active is False
    assert "eliminato" in query.edit_message_text.await_args.args[0]


def test_callback_old_button_after_delete_and_wrong_chat(bot_session):
    search = make_search(bot_session)
    bot._delete_search(bot_session, search)
    bot_session.commit()
    update, context, query = make_callback(f"delok|{search.id}")
    asyncio.run(bot.gestisci_pulsanti_elenco(update, context))
    query.answer.assert_awaited()
    assert "non è più attivo" in query.answer.await_args.args[0]

    other = make_search(bot_session, departure_day=13, return_day=14)
    update, context, query = make_callback(f"delok|{other.id}", chat_id=999)
    asyncio.run(bot.gestisci_pulsanti_elenco(update, context))
    assert other.active is True
    assert "gruppo configurato" in query.answer.await_args.args[0]


def test_elenco_has_buttons_per_search(bot_session):
    manual = make_search(bot_session)
    promoted = make_search(bot_session, monitor_type=MonitorType.AUTO_WEEKEND,
                           full_monitoring=True, departure_day=13,
                           return_day=14)
    update, context = make_update()
    asyncio.run(bot.elenco(update, context))
    keyboard = update.message.reply_text.await_args.kwargs["reply_markup"]
    callbacks = [b.callback_data for row in keyboard.inline_keyboard
                 for b in row]
    assert callbacks == [f"mod|{manual.id}", f"del|{manual.id}",
                         f"mod|{promoted.id}", f"del|{promoted.id}"]
    assert "(promosso)" in reply_text(update)


def test_modifica_button_sends_usage(bot_session):
    search = make_search(bot_session)
    update, context, query = make_callback(f"mod|{search.id}")
    asyncio.run(bot.gestisci_pulsanti_elenco(update, context))
    sent = query.message.reply_text.await_args.args[0]
    assert "/modifica" in sent and search.flight_key in sent


# ---------------------------------------------------------------- modifica

def test_parse_modifica_args():
    changes = bot._parse_modifica_args(
        ["20-02-2027", "22-02-2027", "andata", "06:00-12:00",
         "ritorno", "17:00-"])
    assert changes["dates"] == [datetime(2027, 2, 20), datetime(2027, 2, 22)]
    assert changes["windows"] == {"andata": (360, 720),
                                  "ritorno": (1020, None)}
    assert bot._parse_modifica_args(["20-02-2027", "senza-ritorno"])[
        "clear_return"] is True
    for bad in (["20/02/2027"], ["andata"], ["andata", "25:00-26:00"],
                ["22-02-2027", "20-02-2027"], ["boh"],
                ["20-02-2027", "22-02-2027", "senza-ritorno"]):
        with pytest.raises(ValueError):
            bot._parse_modifica_args(bad)


def test_modify_dates_new_baseline_keeps_history(session):
    search = make_search(session)
    add_snapshot(session, search, "ryanair", 45.0, BASE_TIME)
    changes = bot._parse_modifica_args(["20-02-2027", "22-02-2027"])
    summary = bot._modify_search(session, search, changes, now=BASE_TIME)
    session.commit()
    assert summary["dates_changed"] is True
    assert search.departure_date == datetime(2027, 2, 20)
    assert search.return_date == datetime(2027, 2, 22)
    assert search.alert_baseline_reset_at == BASE_TIME
    assert session.query(PriceSnapshot).count() == 1  # storico conservato


def test_modify_window_only_keeps_baseline(session):
    search = make_search(session)
    changes = bot._parse_modifica_args(["andata", "06:00-12:00"])
    summary = bot._modify_search(session, search, changes, now=BASE_TIME)
    session.commit()
    assert summary == {"dates_changed": False, "windows_changed": True}
    assert search.alert_baseline_reset_at is None  # continuità
    assert search.earliest_departure_minute == 360
    assert search.latest_departure_minute == 720
    assert search.earliest_departure_hour == 6
    assert search.latest_departure_hour == 12


def test_modify_duplicate_blocked(session):
    first = make_search(session)
    second = make_search(session, departure_day=13, return_day=14)
    changes = bot._parse_modifica_args(["06-02-2027", "07-02-2027"])
    with pytest.raises(ValueError, match="duplicati"):
        bot._modify_search(session, second, changes)
    session.rollback()
    assert second.departure_date == datetime(2027, 2, 13)
    assert first.active and second.active


def test_modify_does_not_reset_serpapi_gate(session):
    search = make_search(session)
    attempt_at = BASE_TIME
    session.add(SerpApiManualAttempt(search_id=search.id,
                                     last_attempt_at=attempt_at))
    session.commit()
    changes = bot._parse_modifica_args(["20-02-2027", "22-02-2027"])
    bot._modify_search(session, search, changes, now=BASE_TIME)
    session.commit()
    attempt = session.query(SerpApiManualAttempt).one()
    assert attempt.search_id == search.id
    assert attempt.last_attempt_at == attempt_at  # gate non azzerato


def test_modifica_command_end_to_end(bot_session):
    search = make_search(bot_session)
    update, context = make_update(
        [search.flight_key, "20-02-2027", "22-02-2027"])
    asyncio.run(bot.modifica(update, context))
    assert "Modificato" in reply_text(update)
    assert "Nuova baseline" in reply_text(update)
    assert search.departure_date == datetime(2027, 2, 20)

    update, context = make_update(["PSACAG9999", "20-02-2027"])
    asyncio.run(bot.modifica(update, context))
    assert "Nessun volo trovato" in reply_text(update)


def test_recreate_deleted_reactivates_same_row(bot_session):
    search = make_search(bot_session)
    add_snapshot(bot_session, search, "serpapi", 90.0, BASE_TIME)
    bot_session.add(SerpApiManualAttempt(search_id=search.id,
                                         last_attempt_at=BASE_TIME))
    bot._delete_search(bot_session, search)
    bot_session.commit()

    update, context = make_update(["PSA", "CAG", "06-02-2027", "07-02-2027"])
    asyncio.run(bot.monitora(update, context))
    assert "riattivato" in reply_text(update)
    assert search.active is True
    assert bot_session.query(MonitoredSearch).count() == 1
    assert bot_session.query(PriceSnapshot).count() == 1
    # Gate SerpApi dello stesso giorno non aggirato da elimina+ricrea.
    assert bot_session.query(SerpApiManualAttempt).one(
    ).last_attempt_at == BASE_TIME


# ---------------------------------------------------------------- baseline alert

def run_alert(session, search, snap):
    bot_mock = AsyncMock()
    asyncio.run(alerts.maybe_send_alert(session, bot_mock, search, snap))
    return bot_mock


def test_no_variation_alert_across_date_change(session):
    search = make_search(session)
    add_snapshot(session, search, "ryanair", 45.0, BASE_TIME)
    changes = bot._parse_modifica_args(["20-02-2027", "22-02-2027"])
    bot._modify_search(session, search, changes,
                       now=BASE_TIME + timedelta(hours=1))
    session.commit()
    # Primo prezzo nuove date molto più alto: nessuna baseline, no alert.
    new = add_snapshot(session, search, "ryanair", 78.0,
                       BASE_TIME + timedelta(hours=2))
    assert run_alert(session, search, new).send_message.await_count == 0
    # Secondo prezzo: confronto con la nuova baseline (78 -> 60 calo).
    newer = add_snapshot(session, search, "ryanair", 60.0,
                         BASE_TIME + timedelta(hours=3))
    assert run_alert(session, search, newer).send_message.await_count == 1


def test_target_alert_reevaluated_after_date_change(session):
    search = make_search(session)
    old = add_snapshot(session, search, "ryanair", 40.0, BASE_TIME)
    assert run_alert(session, search, old).send_message.await_count == 1
    changes = bot._parse_modifica_args(["20-02-2027", "22-02-2027"])
    bot._modify_search(session, search, changes,
                       now=BASE_TIME + timedelta(hours=1))
    session.commit()
    # 45 <= obiettivo 50: nuovo viaggio, alert obiettivo rivalutato
    # (non soppresso dal livello 40 delle vecchie date).
    new = add_snapshot(session, search, "ryanair", 45.0,
                       BASE_TIME + timedelta(hours=2))
    bot_mock = run_alert(session, search, new)
    assert bot_mock.send_message.await_count == 1
    assert "obiettivo" in bot_mock.send_message.await_args.kwargs["text"]


def test_window_change_keeps_alert_continuity(session):
    search = make_search(session)
    add_snapshot(session, search, "ryanair", 100.0, BASE_TIME)
    changes = bot._parse_modifica_args(["andata", "06:00-12:00"])
    bot._modify_search(session, search, changes,
                       now=BASE_TIME + timedelta(hours=1))
    session.commit()
    new = add_snapshot(session, search, "ryanair", 90.0,
                       BASE_TIME + timedelta(hours=2))
    assert run_alert(session, search, new).send_message.await_count == 1


# ---------------------------------------------------------------- concorrenza

def test_stale_result_discarded_after_delete_or_modify(session):
    search = make_search(session)
    fingerprint = scheduler._search_fingerprint(search)
    result = SimpleNamespace(source="ryanair", price_eur=50.0,
                             departure_time="10:00", return_time=None)
    # Elimina durante lo scraping: risultato scartato.
    bot._delete_search(session, search)
    session.commit()
    asyncio.run(scheduler._store_result(
        session, AsyncMock(), search, result,
        expected_fingerprint=fingerprint))
    assert session.query(PriceSnapshot).count() == 0

    other = make_search(session, departure_day=13, return_day=14)
    fingerprint = scheduler._search_fingerprint(other)
    changes = bot._parse_modifica_args(["20-02-2027", "22-02-2027"])
    bot._modify_search(session, other, changes)
    session.commit()
    asyncio.run(scheduler._store_result(
        session, AsyncMock(), other, result,
        expected_fingerprint=fingerprint))
    assert session.query(PriceSnapshot).count() == 0


def test_init_db_adds_baseline_column_idempotent(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
    with engine.begin() as connection:
        connection.execute(text(
            "CREATE TABLE monitored_search (id INTEGER PRIMARY KEY)"))
    monkeypatch.setattr(db, "engine", engine)
    db.init_db()
    db.init_db()  # idempotente
    columns = {c["name"] for c in inspect(engine).get_columns(
        "monitored_search")}
    assert "alert_baseline_reset_at" in columns
    engine.dispose()
