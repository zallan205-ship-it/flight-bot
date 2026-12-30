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
import auto_routes
import bot
import db
import scheduler
from models import (
    Base, MonitoredSearch, MonitorType, PriceSnapshot,
    SerpApiManualAttempt, build_flight_key, lifecycle_revision_of,
)

BASE_TIME = datetime(2026, 12, 29, 12, 0, 0)


class _FrozenDatetime(datetime):
    """Orologio congelato a BASE_TIME per auto_routes (settimo giro
    CodeRabbit PR #21): la corrispondenza sulla coppia esatta di date
    generata nell'orizzonte dipende da datetime.now(), quindi i test
    di de-promozione riuscita devono essere indipendenti dalla data
    reale. Costruzione datetime invariata."""

    @classmethod
    def now(cls, tz=None):
        return BASE_TIME


@pytest.fixture()
def frozen_auto_routes_clock(monkeypatch):
    monkeypatch.setattr(auto_routes, "datetime", _FrozenDatetime)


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
    context = SimpleNamespace(args=args or [], user_data={})
    return update, context


def make_callback(data, chat_id=1):
    query = SimpleNamespace(
        data=data, answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        message=SimpleNamespace(reply_text=AsyncMock()))
    update = SimpleNamespace(
        callback_query=query,
        effective_chat=SimpleNamespace(id=chat_id))
    return update, SimpleNamespace(args=[], user_data={}), query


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


def test_delete_promoted_returns_to_auto(session,
                                         frozen_auto_routes_clock):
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


def test_demotion_restores_configured_auto_windows(
        session, frozen_auto_routes_clock):
    """Quarto giro CodeRabbit: alla de-promozione la fascia esplicita
    del promosso non resta in vigore da automatico fino alla sync."""
    # Sabato 06/02/2027 -> domenica 07/02/2027 PSA->CAG: weekend
    # Cagliari andata2 (sabato tutto il giorno), ritorno domenica
    # dalle 12:00 di default.
    promoted = make_search(session, monitor_type=MonitorType.AUTO_WEEKEND,
                           full_monitoring=True, topic=13)
    changes = bot._parse_modifica_args(
        ["andata", "06:00-12:00", "ritorno", "06:00-09:00"])
    bot._modify_search(session, promoted, changes)
    session.commit()
    assert promoted.explicit_window_override is True
    assert (promoted.earliest_departure_minute,
            promoted.latest_departure_minute) == (360, 720)

    assert bot._delete_search(session, promoted) == "demoted"
    session.commit()
    assert promoted.full_monitoring is False
    assert promoted.explicit_window_override is False
    assert promoted.earliest_departure_minute is None
    assert promoted.latest_departure_minute is None
    assert promoted.earliest_return_minute == 720
    assert promoted.latest_return_minute is None
    assert promoted.earliest_departure_hour is None
    assert promoted.earliest_return_hour == 12


def test_demotion_outside_auto_config_deactivates(session):
    """Quinto giro CodeRabbit: promosso con date fuori configurazione
    automatica de-promosso: disattivato subito (come farebbe la
    sync), non attivo da automatico con la fascia del promosso."""
    # Lunedi 08/02/2027 -> martedi 09/02/2027: nessuna combinazione
    # automatica configurata corrisponde.
    promoted = make_search(session, monitor_type=MonitorType.AUTO_WEEKEND,
                           full_monitoring=True, topic=13,
                           departure_day=8, return_day=9)
    promoted.explicit_window_override = True
    promoted.earliest_departure_minute = 360
    promoted.latest_departure_minute = 720
    add_snapshot(session, promoted, "ryanair", 80.0, BASE_TIME)
    session.commit()

    assert bot._delete_search(session, promoted) == "demoted_deactivated"
    session.commit()
    assert promoted.full_monitoring is False
    assert promoted.explicit_window_override is False
    assert promoted.active is False
    # Storico conservato per le statistiche.
    assert session.query(PriceSnapshot).count() == 1


def test_demotion_nine_day_pair_deactivates(session):
    """Sesto giro CodeRabbit: sabato->lunedi' di nove giorni ha i
    giorni della settimana giusti ma non e' la coppia generata dalla
    configurazione automatica (ritorno due giorni dopo): de-promosso
    va disattivato subito, non dichiarato tornato automatico."""
    promoted = make_search(session, monitor_type=MonitorType.AUTO_WEEKEND,
                           full_monitoring=True, topic=13,
                           departure_day=6, return_day=15)
    promoted.origin, promoted.destination = "CAG", "PSA"
    session.commit()
    assert bot._delete_search(session, promoted) == "demoted_deactivated"
    session.commit()
    assert promoted.active is False
    assert promoted.full_monitoring is False


def test_delete_confirmation_discloses_possible_deactivation(session):
    """Sesto giro CodeRabbit: la conferma /elimina di un promosso deve
    dichiarare prima della conferma che date fuori configurazione
    automatica (o senza ritorno) portano alla disattivazione."""
    promoted = make_search(session, monitor_type=MonitorType.AUTO_WEEKEND,
                           full_monitoring=True, topic=13,
                           departure_day=6, return_day=None)
    text = bot._delete_confirmation_text(promoted)
    assert "disattivato" in text
    assert "fuori configurazione" in text


def test_wizard_prompt_mentions_requesting_user():
    """Quarto giro CodeRabbit: ForceReply selettivo raggiunge solo
    gli utenti menzionati (il prompt risponde a un menu del bot)."""
    user = SimpleNamespace(id=42, first_name="Alexander")
    sent = SimpleNamespace(message_id=777)
    query = SimpleNamespace(
        from_user=user,
        message=SimpleNamespace(reply_text=AsyncMock(return_value=sent)))
    state = {}
    asyncio.run(bot._wizard_prompt_text(
        query, state, "Rispondi con la nota:", "Nota"))
    kwargs = query.message.reply_text.await_args.kwargs
    text = query.message.reply_text.await_args.args[0]
    assert text.startswith("Alexander: ")
    (entity,) = kwargs["entities"]
    assert entity.type == "text_mention"
    assert entity.offset == 0
    assert entity.length == len("Alexander")
    assert entity.user is user
    assert kwargs["reply_markup"].selective is True
    assert state["prompt_message_id"] == 777


def test_wizard_prompt_mention_length_utf16():
    """Quinto giro CodeRabbit: Telegram misura le entity in unita'
    UTF-16; un nome con emoji (fuori BMP) deve dare length 3, non 2."""
    user = SimpleNamespace(id=42, first_name="A\U0001F600")
    sent = SimpleNamespace(message_id=778)
    query = SimpleNamespace(
        from_user=user,
        message=SimpleNamespace(reply_text=AsyncMock(return_value=sent)))
    asyncio.run(bot._wizard_prompt_text(
        query, {}, "Rispondi con la nota:", "Nota"))
    (entity,) = query.message.reply_text.await_args.kwargs["entities"]
    assert entity.length == 3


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
    assert callbacks == [f"delok|{search.id}|{lifecycle_revision_of(search)}",
                         f"delno|{search.id}"]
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

    update, context, query = make_callback(
        f"delok|{search.id}|{lifecycle_revision_of(search)}")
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


def test_modifica_button_opens_guided_menu(bot_session):
    search = make_search(bot_session)
    update, context, query = make_callback(f"mod|{search.id}")
    context.user_data = {}
    asyncio.run(bot.gestisci_pulsanti_elenco(update, context))
    sent = query.message.reply_text.await_args.args[0]
    assert "Cosa vuoi cambiare" in sent and search.flight_key in sent
    assert context.user_data["wizard"]["search_id"] == search.id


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
    assert summary == {"dates_changed": False, "windows_changed": True,
                       "note_changed": False,
                       "duplicate_twin_key": None,
                       "duplicate_twin_type": None,
                       "duplicate_twin_same_topic": False}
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


# ---------------------------------------------------------------- nota

def test_note_set_modify_remove_and_shown(session):
    search = make_search(session)
    changes = bot._parse_modifica_args(["nota", "weekend", "con", "lei"])
    bot._modify_search(session, search, changes)
    session.commit()
    assert search.note == "weekend con lei"
    assert "📝 weekend con lei" in bot._describe_search(search)
    changes = bot._parse_modifica_args(["nota", "rimuovi"])
    bot._modify_search(session, search, changes)
    session.commit()
    assert search.note is None
    with pytest.raises(ValueError):
        bot._parse_modifica_args(["nota", "x" * 200])


def test_note_at_creation_and_in_alert(bot_session):
    update, context = make_update(
        ["PSA", "CAG", "06-02-2027", "07-02-2027", "nota", "per", "lei"])
    asyncio.run(bot.monitora(update, context))
    search = bot_session.query(MonitoredSearch).one()
    assert search.note == "per lei"
    assert "📝 per lei" in reply_text(update)
    snap = add_snapshot(bot_session, search, "ryanair", 40.0, BASE_TIME)
    bot_mock = run_alert(bot_session, search, snap)
    assert "📝 per lei" in bot_mock.send_message.await_args.kwargs["text"]


def test_init_db_adds_note_column(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'legacy2.db'}")
    with engine.begin() as connection:
        connection.execute(text(
            "CREATE TABLE monitored_search (id INTEGER PRIMARY KEY)"))
    monkeypatch.setattr(db, "engine", engine)
    db.init_db()
    columns = {c["name"] for c in inspect(engine).get_columns(
        "monitored_search")}
    assert "note" in columns and "alert_baseline_reset_at" in columns
    engine.dispose()


# ---------------------------------------------------------------- guidate

def wizard_context():
    return SimpleNamespace(args=[], user_data={})


def wiz(context, data):
    """Callback guidato con il token della sessione corrente."""
    return f"{data}|~{context.user_data['wizard']['token']}"


def test_cerca_wizard_full_flow(bot_session, monkeypatch):
    executed = {}

    async def fake_execute(reply_text, origin, dest, dep, ret, fascia=None):
        executed.update(origin=origin, dest=dest, dep=dep, ret=ret,
                        fascia=fascia)

    monkeypatch.setattr(bot, "_execute_cerca", fake_execute)
    context = wizard_context()
    update, _ = make_update([])
    asyncio.run(bot.cerca(update, context))
    assert context.user_data["wizard"]["step"] == "origin"

    future = datetime.now() + timedelta(days=30)
    dep = future.date()
    ret = dep + timedelta(days=2)
    for data in (f"wiz|origin|PSA", f"wiz|dest|CAG",
                 f"wiz|cal|dep|{dep.isoformat()}",
                 f"wiz|cal|ret|{ret.isoformat()}",
                 "wiz|fascia|cerca|mattina", "wiz|confirm"):
        update, _ctx, query = make_callback(wiz(context, data))
        asyncio.run(bot.gestisci_guidata(update, context))
    assert executed["origin"] == "PSA" and executed["dest"] == "CAG"
    assert executed["dep"].date() == dep
    assert executed["ret"].date() == ret
    assert executed["fascia"] == (360, 720)
    assert "wizard" not in context.user_data
    # Doppio tocco su conferma: sessione chiusa, nessuna riesecuzione.
    executed.clear()
    update, _ctx, query = make_callback("wiz|confirm")
    asyncio.run(bot.gestisci_guidata(update, context))
    assert executed == {}
    assert "scaduta" in query.answer.await_args.args[0]


def test_cerca_wizard_text_iata_and_oneway(bot_session, monkeypatch):
    executed = {}

    async def fake_execute(reply_text, origin, dest, dep, ret, fascia=None):
        executed.update(origin=origin, dest=dest, ret=ret)

    monkeypatch.setattr(bot, "_execute_cerca", fake_execute)
    context = wizard_context()
    update, _ = make_update([])
    asyncio.run(bot.cerca(update, context))
    update, _ctx, _q = make_callback(wiz(context, "wiz|altro|origin"))
    asyncio.run(bot.gestisci_guidata(update, context))
    text_update = SimpleNamespace(
        message=SimpleNamespace(
            text="fco", reply_text=AsyncMock(),
            reply_to_message=SimpleNamespace(
                message_id=context.user_data["wizard"]["prompt_message_id"])),
        effective_chat=SimpleNamespace(id=1))
    asyncio.run(bot.gestisci_testo_guidato(text_update, context))
    assert context.user_data["wizard"]["origin"] == "FCO"
    future = (datetime.now() + timedelta(days=10)).date()
    for data in ("wiz|dest|CAG", f"wiz|cal|dep|{future.isoformat()}",
                 "wiz|oneway", "wiz|fascia|cerca|tutto", "wiz|confirm"):
        update, _ctx, query = make_callback(wiz(context, data))
        asyncio.run(bot.gestisci_guidata(update, context))
    assert executed == {"origin": "FCO", "dest": "CAG", "ret": None}


def test_wizard_cancel_expired_and_wrong_chat(bot_session):
    context = wizard_context()
    update, _ = make_update([])
    asyncio.run(bot.cerca(update, context))
    update, _ctx, query = make_callback("wiz|origin|PSA", chat_id=999)
    asyncio.run(bot.gestisci_guidata(update, context))
    assert context.user_data["wizard"]["step"] == "origin"
    update, _ctx, query = make_callback(wiz(context, "wiz|cancel"))
    asyncio.run(bot.gestisci_guidata(update, context))
    assert "wizard" not in context.user_data
    # Sessione scaduta.
    state = bot._wizard_start(context, "cerca")
    state["step"] = "origin"
    state["started_at"] = datetime.now() - timedelta(minutes=30)
    update, _ctx, query = make_callback("wiz|origin|PSA")
    asyncio.run(bot.gestisci_guidata(update, context))
    assert "scaduta" in query.answer.await_args.args[0]


def test_calendar_past_days_not_selectable():
    from datetime import date
    keyboard = bot._calendar_keyboard(2027, 2, date(2027, 2, 10), "dep")
    callbacks = [b.callback_data for row in keyboard.inline_keyboard
                 for b in row]
    assert "wiz|cal|dep|2027-02-09" not in callbacks
    assert "wiz|cal|dep|2027-02-10" in callbacks
    assert any(c.startswith("wiz|nav|dep|2027-03") for c in callbacks)


def test_modifica_wizard_dates_and_note(bot_session):
    search = make_search(bot_session)
    context = wizard_context()
    update, _ = make_update([])
    asyncio.run(bot.modifica(update, context))
    assert context.user_data["wizard"]["step"] == "modsel"
    future = (datetime.now() + timedelta(days=40)).date()
    ret = future + timedelta(days=3)
    for data in (f"wiz|modsel|{search.id}",
                 f"wiz|modmenu|date|{search.id}",
                 f"wiz|cal|moddep|{future.isoformat()}",
                 f"wiz|cal|modret|{ret.isoformat()}"):
        update, _ctx, query = make_callback(wiz(context, data))
        asyncio.run(bot.gestisci_guidata(update, context))
    assert search.departure_date.date() == future
    assert search.return_date.date() == ret
    assert search.alert_baseline_reset_at is not None
    assert "wizard" not in context.user_data

    # Nota via guidata.
    update, _ = make_update([])
    asyncio.run(bot.modifica(update, context))
    for data in (f"wiz|modsel|{search.id}",
                 f"wiz|modmenu|nota|{search.id}"):
        update, _ctx, query = make_callback(wiz(context, data))
        asyncio.run(bot.gestisci_guidata(update, context))
    text_update = SimpleNamespace(
        message=SimpleNamespace(
            text="anniversario", reply_text=AsyncMock(),
            reply_to_message=SimpleNamespace(
                message_id=context.user_data["wizard"]["prompt_message_id"])),
        effective_chat=SimpleNamespace(id=1))
    asyncio.run(bot.gestisci_testo_guidato(text_update, context))
    assert search.note == "anniversario"


# ------------------------------------------------- review CodeRabbit PR #21

def test_stale_delete_confirmation_after_modify_rejected(bot_session):
    search = make_search(bot_session)
    stale_revision = lifecycle_revision_of(search)
    changes = bot._parse_modifica_args(["20-02-2027", "22-02-2027"])
    bot._modify_search(bot_session, search, changes)
    bot_session.commit()
    update, context, query = make_callback(
        f"delok|{search.id}|{stale_revision}")
    asyncio.run(bot.gestisci_pulsanti_elenco(update, context))
    assert search.active is True  # conferma vecchia: niente eliminato
    assert "cambiato dopo questa conferma" in query.answer.await_args.args[0]
    # Conferma sulla revisione attuale: funziona.
    update, context, query = make_callback(
        f"delok|{search.id}|{lifecycle_revision_of(search)}")
    asyncio.run(bot.gestisci_pulsanti_elenco(update, context))
    assert search.active is False


def test_reactivation_group_only_and_windows_cleared(bot_session):
    search = make_search(bot_session)
    search.earliest_departure_hour = 6
    search.latest_departure_hour = 12
    search.earliest_departure_minute = 360
    search.latest_departure_minute = 720
    bot._delete_search(bot_session, search)
    bot_session.commit()

    # Fuori dal gruppo configurato: la riattivazione non scrive nulla.
    update, context = make_update(
        ["PSA", "CAG", "06-02-2027", "07-02-2027"], chat_id=999)
    asyncio.run(bot.monitora(update, context))
    assert search.active is False
    assert "gruppo configurato" in reply_text(update)

    # Nel gruppo: riattivato senza le fasce ereditate (/monitora
    # crea senza filtri orari).
    update, context = make_update(["PSA", "CAG", "06-02-2027", "07-02-2027"])
    asyncio.run(bot.monitora(update, context))
    assert search.active is True
    assert search.earliest_departure_hour is None
    assert search.latest_departure_hour is None
    assert search.earliest_departure_minute is None
    assert search.latest_departure_minute is None


def test_fingerprint_invalidated_by_demotion_and_reactivation(session):
    promoted = make_search(session, monitor_type=MonitorType.AUTO_WEEKEND,
                           full_monitoring=True)
    fingerprint = scheduler._search_fingerprint(promoted)
    bot._delete_search(session, promoted)  # de-promozione
    session.commit()
    assert scheduler._search_fingerprint(promoted) != fingerprint

    manual = make_search(session, departure_day=13, return_day=14)
    fingerprint = scheduler._search_fingerprint(manual)
    bot._delete_search(session, manual)
    session.commit()
    manual.active = True  # riattivazione stessa configurazione
    from models import bump_lifecycle_revision
    bump_lifecycle_revision(manual)
    session.commit()
    result = SimpleNamespace(source="ryanair", price_eur=50.0,
                             departure_time="10:00", return_time=None)
    asyncio.run(scheduler._store_result(
        session, AsyncMock(), manual, result,
        expected_fingerprint=fingerprint))
    # Risultato partito prima dell'eliminazione: scartato.
    assert session.query(PriceSnapshot).count() == 0


def test_modify_duplicate_legacy_calendar_day(session):
    # Automatico legacy con le 17:00 nelle date, stesso giorno.
    legacy = MonitoredSearch(
        origin="PSA", destination="CAG",
        departure_date=datetime(2027, 2, 6, 17),
        return_date=datetime(2027, 2, 7, 17),
        monitor_type=MonitorType.AUTO_WEEKEND, telegram_topic_id=11,
        full_monitoring=True)
    session.add(legacy)
    session.flush()
    legacy.flight_key = build_flight_key(legacy)
    session.commit()
    other = make_search(session, monitor_type=MonitorType.AUTO_WEEKEND,
                        full_monitoring=True, departure_day=13,
                        return_day=14)
    changes = bot._parse_modifica_args(["06-02-2027", "07-02-2027"])
    with pytest.raises(ValueError, match="duplicati"):
        bot._modify_search(session, other, changes)
    session.rollback()

    # Stesso giorno di calendario della propria data legacy: nessuna
    # modifica di data, nessuna baseline azzerata, timestamp conservato.
    changes = bot._parse_modifica_args(["06-02-2027", "07-02-2027"])
    summary = bot._modify_search(session, legacy, changes, now=BASE_TIME)
    session.commit()
    assert summary["dates_changed"] is False
    assert legacy.departure_date == datetime(2027, 2, 6, 17)
    assert legacy.alert_baseline_reset_at is None


def test_promoted_explicit_window_survives_auto_sync(session):
    from auto_routes import default_config, sync_auto_searches
    # Sabato 02/01/2027 -> domenica 03/01/2027 PSA->CAG (weekend
    # Cagliari, andata sabato tutto il giorno di default).
    promoted = MonitoredSearch(
        origin="PSA", destination="CAG",
        departure_date=datetime(2027, 1, 2),
        return_date=datetime(2027, 1, 3),
        monitor_type=MonitorType.AUTO_WEEKEND, telegram_topic_id=13,
        full_monitoring=True)
    session.add(promoted)
    session.flush()
    promoted.flight_key = build_flight_key(promoted)
    session.commit()
    changes = bot._parse_modifica_args(["andata", "06:00-12:00"])
    bot._modify_search(session, promoted, changes)
    session.commit()
    assert promoted.explicit_window_override is True

    sync_auto_searches(session, default_config(), 2,
                       {("PSA", "CAG"): 11, ("CAG", "PSA"): 12},
                       now=datetime(2026, 12, 29))
    session.commit()
    # La sync non sovrascrive la fascia esplicita del promosso.
    assert promoted.earliest_departure_minute == 360
    assert promoted.latest_departure_minute == 720
    assert promoted.full_monitoring is True


def _add_snapshot_with_metadata(session, search, price, when):
    snap = PriceSnapshot(
        search_id=search.id, source="ryanair", price_eur=price,
        days_before_departure=50, scraped_at=when,
        search_departure_date=search.departure_date,
        search_return_date=search.return_date,
        search_red_period_name=search.red_period_name)
    session.add(snap)
    session.commit()
    return snap


def test_snapshot_metadata_preserved_after_date_change(session):
    from baseline import get_baseline
    from history import route_statistics
    search = make_search(session)  # febbraio 2027, nessun periodo rosso
    for i in range(5):
        _add_snapshot_with_metadata(
            session, search, 80.0 + i, BASE_TIME + timedelta(hours=i))
    # Sposta a Ferragosto: gli snapshot di febbraio non devono
    # seguirlo nelle statistiche ne' nella baseline Ferragosto.
    changes = bot._parse_modifica_args(["10-08-2027", "12-08-2027"])
    bot._modify_search(session, search, changes,
                       now=BASE_TIME + timedelta(days=1))
    session.commit()
    assert search.red_period_name == "Ferragosto"

    stats = route_statistics(session, origin="PSA", destination="CAG")
    assert len(stats) == 1
    assert stats[0].cheapest_month.month == 2  # febbraio, non agosto
    assert stats[0].priciest_month.month == 2

    red = get_baseline(session, "PSA", "CAG", 70.0, "Ferragosto")
    assert red.sample_count == 0  # niente prezzi di febbraio a Ferragosto
    normal = get_baseline(session, "PSA", "CAG", 70.0, None)
    assert normal.sample_count == 5


def test_alert_skips_candidate_before_baseline_reset(session):
    search = make_search(session)
    candidate = add_snapshot(session, search, "ryanair", 40.0, BASE_TIME)
    # /modifica committata mentre la valutazione aspettava il lock:
    # il candidato (prezzo obiettivo) e' precedente al reset.
    changes = bot._parse_modifica_args(["20-02-2027", "22-02-2027"])
    bot._modify_search(session, search, changes,
                       now=BASE_TIME + timedelta(hours=1))
    session.commit()
    assert run_alert(session, search, candidate
                     ).send_message.await_count == 0

    # Ricerca eliminata nel frattempo: nessun alert.
    other = make_search(session, departure_day=13, return_day=14)
    candidate = add_snapshot(session, other, "ryanair", 40.0, BASE_TIME)
    bot._delete_search(session, other)
    session.commit()
    assert run_alert(session, other, candidate
                     ).send_message.await_count == 0


def test_backfill_snapshot_metadata_idempotent(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'backfill.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as s:
        search = make_search(s)
        snap = add_snapshot(s, search, "ryanair", 80.0, BASE_TIME)
        assert snap.search_departure_date is None
        search_id, snap_id = search.id, snap.id
    db._backfill_snapshot_metadata(engine)
    with factory() as s:
        snap = s.get(PriceSnapshot, snap_id)
        assert snap.search_departure_date == datetime(2027, 2, 6)
        assert snap.search_return_date == datetime(2027, 2, 7)
        # Sposta la ricerca: un secondo backfill non tocca lo
        # snapshot gia' riempito.
        search = s.get(MonitoredSearch, search_id)
        search.departure_date = datetime(2027, 8, 10)
        search.return_date = None
        search.red_period_name = "Ferragosto"
        s.commit()
    db._backfill_snapshot_metadata(engine)
    with factory() as s:
        snap = s.get(PriceSnapshot, snap_id)
        assert snap.search_departure_date == datetime(2027, 2, 6)
        assert snap.search_return_date == datetime(2027, 2, 7)
        assert snap.search_red_period_name is None
    engine.dispose()


# ------------------------------------------- review CodeRabbit PR #21, giro 2

def test_selection_reactivation_group_only(bot_session):
    search = make_search(bot_session)
    bot._delete_search(bot_session, search)
    bot_session.commit()
    data = "sel|PSA|CAG|20270206|10:00|20270207|11:00"
    update, context, query = make_callback(data, chat_id=999)
    asyncio.run(bot.gestisci_selezione(update, context))
    assert search.active is False
    assert "gruppo configurato" in query.edit_message_text.await_args.args[0]
    update, context, query = make_callback(data)
    asyncio.run(bot.gestisci_selezione(update, context))
    assert search.active is True


def test_search_options_window_applied_before_provider(monkeypatch):
    from scrapers import FlightOption
    monkeypatch.setattr(bot, "_ryanair_price", lambda *a, **k: SimpleNamespace(
        price_eur=50.0, departure_time="09:00", return_time=None))
    monkeypatch.setattr(bot, "_serpapi_options", lambda *a, **k: [
        FlightOption(price_eur=70.0, departure_time="19:00",
                     return_time=None, airlines=["Altra"])])
    # Ryanair mattutino fuori fascia serale: fallback SerpApi usato.
    options = bot.search_options(
        "PSA", "CAG", datetime(2027, 2, 6), fascia=(1080, 1439))
    assert [o.departure_time for o in options] == ["19:00"]
    # Senza fascia: Ryanair resta la prima scelta.
    options = bot.search_options("PSA", "CAG", datetime(2027, 2, 6))
    assert [o.departure_time for o in options] == ["09:00"]


def test_wizard_stale_session_button_rejected(bot_session):
    context = wizard_context()
    update, _ = make_update([])
    asyncio.run(bot.cerca(update, context))
    old_token = context.user_data["wizard"]["token"]
    # Nuova sessione: il pulsante della precedente non agisce.
    update, _ = make_update([])
    asyncio.run(bot.cerca(update, context))
    assert context.user_data["wizard"]["token"] != old_token
    update, _ctx, query = make_callback(f"wiz|origin|PSA|~{old_token}")
    asyncio.run(bot.gestisci_guidata(update, context))
    assert context.user_data["wizard"]["step"] == "origin"
    assert "sessione precedente" in query.answer.await_args.args[0]
    # Anche un annulla vecchio non chiude la sessione nuova.
    update, _ctx, query = make_callback(f"wiz|cancel|~{old_token}")
    asyncio.run(bot.gestisci_guidata(update, context))
    assert "wizard" in context.user_data


def test_delete_callback_ack_short_with_long_note(bot_session):
    search = make_search(bot_session)
    search.note = "x" * 120
    bot_session.commit()
    update, context, query = make_callback(
        f"delok|{search.id}|{lifecycle_revision_of(search)}")
    asyncio.run(bot.gestisci_pulsanti_elenco(update, context))
    assert search.active is False
    assert len(query.answer.await_args.args[0]) <= 200
    assert "x" * 120 in query.edit_message_text.await_args.args[0]


def test_modify_legacy_same_day_return_stays_editable(session):
    legacy = MonitoredSearch(
        origin="PSA", destination="CAG",
        departure_date=datetime(2027, 2, 6, 17),
        return_date=datetime(2027, 2, 7, 17),
        monitor_type=MonitorType.AUTO_WEEKEND, telegram_topic_id=11,
        full_monitoring=True)
    session.add(legacy)
    session.flush()
    legacy.flight_key = build_flight_key(legacy)
    session.commit()
    changes = bot._parse_modifica_args(["06-02-2027", "06-02-2027"])
    bot._modify_search(session, legacy, changes)
    session.commit()
    # Modifica successiva (solo nota) non deve fallire sull'ordinamento.
    changes = bot._parse_modifica_args(["nota", "ok"])
    bot._modify_search(session, legacy, changes)
    session.commit()
    assert legacy.note == "ok"


def test_calibration_identity_includes_return_date(session):
    from calibration import recalibrate
    from models import RedPeriodCalibration
    # 7 configurazioni Ferragosto + 1 con stesso andata, ritorno
    # diverso: 8 campioni solo se il ritorno distingue il viaggio.
    for i in range(7):
        search = MonitoredSearch(
            origin="PSA", destination="CAG",
            departure_date=datetime(2027, 8, 1 + i),
            return_date=datetime(2027, 8, 3 + i),
            monitor_type=MonitorType.MANUAL, telegram_topic_id=13,
            red_period_name="Ferragosto")
        session.add(search)
        session.flush()
        search.flight_key = build_flight_key(search)
        _add_snapshot_with_metadata(session, search, 100.0, BASE_TIME)
    search = session.query(MonitoredSearch).first()
    snap = PriceSnapshot(
        search_id=search.id, source="ryanair", price_eur=90.0,
        days_before_departure=60, scraped_at=BASE_TIME,
        search_departure_date=search.departure_date,
        search_return_date=datetime(2027, 8, 10),
        search_red_period_name="Ferragosto")
    session.add(snap)
    session.commit()
    recalibrate(session)
    calibration = session.query(RedPeriodCalibration).one()
    assert calibration.sample_count == 8


def test_alert_reread_after_concurrent_modify_other_session(session):
    # Copre davvero la rilettura: la modifica committata da un'altra
    # sessione non e' visibile all'oggetto in questa sessione finche'
    # maybe_send_alert non lo rilegge dopo il lock.
    search = make_search(session)
    candidate = add_snapshot(session, search, "ryanair", 40.0, BASE_TIME)
    factory = sessionmaker(bind=session.get_bind(),
                           expire_on_commit=False)
    with factory() as other:
        other_search = other.get(MonitoredSearch, search.id)
        changes = bot._parse_modifica_args(["20-02-2027", "22-02-2027"])
        bot._modify_search(other, other_search, changes,
                           now=BASE_TIME + timedelta(hours=1))
        other.commit()
    assert search.alert_baseline_reset_at is None  # copia stale
    assert run_alert(session, search, candidate
                     ).send_message.await_count == 0


def test_wizard_stale_revision_after_delete_reactivate_rejected(bot_session):
    """Terzo giro CodeRabbit: guidata aperta prima di elimina+riattiva
    non applica la fascia sulla configurazione nuova."""
    search = make_search(bot_session)
    context = wizard_context()
    update, _ = make_update([])
    asyncio.run(bot.modifica(update, context))
    update, _ctx, _q = make_callback(wiz(context, f"wiz|modsel|{search.id}"))
    asyncio.run(bot.gestisci_guidata(update, context))
    assert context.user_data["wizard"]["lifecycle_revision"] == \
        lifecycle_revision_of(search)
    # Elimina + riattiva nel frattempo: revisione avanzata due volte.
    bot._delete_search(bot_session, search)
    bot_session.commit()
    search.active = True
    from models import bump_lifecycle_revision
    bump_lifecycle_revision(search)
    bot_session.commit()
    for data in (f"wiz|modmenu|fascia_andata|{search.id}",
                 "wiz|fascia|fascia_andata|mattina"):
        update, _ctx, query = make_callback(wiz(context, data))
        asyncio.run(bot.gestisci_guidata(update, context))
    assert search.earliest_departure_minute is None  # niente applicato
    assert "wizard" not in context.user_data
    assert "cambiato dopo" in query.answer.await_args.args[0]


def test_wizard_text_requires_reply_to_current_prompt(bot_session):
    """Terzo giro CodeRabbit: testo libero o risposta a prompt vecchio
    ignorati; solo la reply al prompt corrente vale."""
    context = wizard_context()
    update, _ = make_update([])
    asyncio.run(bot.cerca(update, context))
    update, _ctx, _q = make_callback(wiz(context, "wiz|altro|origin"))
    asyncio.run(bot.gestisci_guidata(update, context))
    assert context.user_data["wizard"]["step"] == "origin_text"
    for reply_to in (None, SimpleNamespace(message_id="prompt-vecchio")):
        text_update = SimpleNamespace(
            message=SimpleNamespace(text="FCO", reply_text=AsyncMock(),
                                    reply_to_message=reply_to),
            effective_chat=SimpleNamespace(id=1))
        asyncio.run(bot.gestisci_testo_guidato(text_update, context))
        assert context.user_data["wizard"]["step"] == "origin_text"
        assert "origin" not in context.user_data["wizard"]
    text_update = SimpleNamespace(
        message=SimpleNamespace(
            text="FCO", reply_text=AsyncMock(),
            reply_to_message=SimpleNamespace(
                message_id=context.user_data["wizard"]["prompt_message_id"])),
        effective_chat=SimpleNamespace(id=1))
    asyncio.run(bot.gestisci_testo_guidato(text_update, context))
    assert context.user_data["wizard"]["origin"] == "FCO"
