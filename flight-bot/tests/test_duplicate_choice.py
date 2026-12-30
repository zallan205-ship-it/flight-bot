"""Scelta esplicita sui duplicati tra ricerche (PR2, 2026-12-30).

Audit deduplicazione Gap 3, decisione Alexander: alla creazione
(/monitora, selezione /cerca) con automatica gemella attiva stessa
rotta e stessi giorni di calendario, scelta con pulsanti tra
promuovere l'automatica e creare una manuale separata; avvisi non
bloccanti in /modifica e in promozione; nessuna pulizia automatica
dei duplicati esistenti, nessun gate alert tra gemelle.

Tutto simulato: nessuna chiamata Ryanair/Google/SerpApi/Telegram.
"""
import asyncio
import os
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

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
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import auto_routes
import bot
from models import Base, MonitoredSearch, MonitorType, build_flight_key

DEP = datetime(2027, 2, 6)          # sabato
RET = datetime(2027, 2, 7)          # domenica
MONITORA_ARGS = ["PSA", "CAG", "06-02-2027", "07-02-2027"]
SEL_DATA = "sel|PSA|CAG|20270206|18:00|20270207|19:00"


@pytest.fixture()
def session(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'dup.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as s:
        yield s
    engine.dispose()


class _SessionProxy:
    def __init__(self, session):
        self._session = session

    def __getattr__(self, name):
        return getattr(self._session, name)

    def close(self):
        pass


@pytest.fixture()
def bot_session(session, monkeypatch):
    monkeypatch.setattr(bot, "SessionLocal", lambda: _SessionProxy(session))
    return session


def make_search(session, monitor_type=MonitorType.AUTO_WEEKEND,
                full_monitoring=False, departure=DEP, return_date=RET,
                active=True, topic=11):
    search = MonitoredSearch(
        origin="PSA", destination="CAG", departure_date=departure,
        return_date=return_date, monitor_type=monitor_type,
        telegram_topic_id=topic, full_monitoring=full_monitoring,
        active=active)
    session.add(search)
    session.flush()
    search.flight_key = build_flight_key(search)
    session.commit()
    return search


def make_update(args=None, chat_id=1):
    message = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(
        message=message, effective_chat=SimpleNamespace(id=chat_id))
    context = SimpleNamespace(args=args or [], user_data={})
    return update, context


def make_callback(data, context, chat_id=1):
    query = SimpleNamespace(
        data=data, answer=AsyncMock(), edit_message_text=AsyncMock(),
        edit_message_reply_markup=AsyncMock(),
        message=SimpleNamespace(reply_text=AsyncMock()))
    update = SimpleNamespace(
        callback_query=query,
        effective_chat=SimpleNamespace(id=chat_id))
    return update, query


def reply_call(update):
    call = update.message.reply_text.await_args
    return call.args[0], call.kwargs.get("reply_markup")


def button_data(keyboard, label_part):
    for row in keyboard.inline_keyboard:
        for button in row:
            if label_part in button.text:
                return button.callback_data
    raise AssertionError(f"pulsante {label_part!r} non trovato")


def manuals(session):
    return session.query(MonitoredSearch).filter_by(
        monitor_type=MonitorType.MANUAL).all()


def ask_monitora(bot_session, args=MONITORA_ARGS, chat_id=1):
    update, context = make_update(args, chat_id=chat_id)
    asyncio.run(bot.monitora(update, context))
    return update, context


def ask_selezione(bot_session, chat_id=1):
    context = SimpleNamespace(args=[], user_data={})
    update, query = make_callback(SEL_DATA, context, chat_id=chat_id)
    asyncio.run(bot.gestisci_selezione(update, context))
    return context, query


# ---------------------------------------------------------- /monitora

def test_monitora_with_auto_twin_asks_and_creates_nothing(bot_session):
    # Gemella legacy con le 17:00 nelle date: conta il giorno.
    auto = make_search(bot_session,
                       departure=datetime(2027, 2, 6, 17, 0),
                       return_date=datetime(2027, 2, 7, 17, 0))
    update, context = ask_monitora(bot_session)
    text, keyboard = reply_call(update)
    assert auto.flight_key in text
    assert "Nessun monitoraggio creato" in text
    assert "fascia weekend" in text
    button_data(keyboard, "Promuovi automatica")
    button_data(keyboard, "Crea manuale separata (tutti gli orari)")
    assert manuals(bot_session) == []
    assert auto.full_monitoring is False


def test_monitora_choice_promote(bot_session):
    auto = make_search(bot_session)
    update, context = ask_monitora(
        bot_session, MONITORA_ARGS + ["nota", "weekend", "con", "lei"])
    _text, keyboard = reply_call(update)
    data = button_data(keyboard, "Promuovi automatica")
    cb_update, query = make_callback(data, context)
    asyncio.run(bot.gestisci_scelta_duplicato(cb_update, context))
    bot_session.refresh(auto)
    assert auto.full_monitoring is True
    assert auto.telegram_topic_id == bot.TOPIC_MANUAL
    assert auto.note == "weekend con lei"
    assert manuals(bot_session) == []
    edited = query.edit_message_text.await_args.args[0]
    assert "promosso a monitoraggio completo" in edited
    assert "fascia weekend resta" in edited
    assert "Nessuna manuale separata" in edited


def test_monitora_choice_separate_keeps_both(bot_session):
    auto = make_search(bot_session)
    update, context = ask_monitora(bot_session)
    _text, keyboard = reply_call(update)
    data = button_data(keyboard, "Crea manuale separata")
    cb_update, query = make_callback(data, context)
    asyncio.run(bot.gestisci_scelta_duplicato(cb_update, context))
    created = manuals(bot_session)
    assert len(created) == 1
    assert created[0].active is True
    assert created[0].earliest_departure_hour is None  # tutti gli orari
    bot_session.refresh(auto)
    assert auto.active is True and auto.full_monitoring is False
    edited = query.edit_message_text.await_args.args[0]
    assert "manuale separato" in edited
    assert "possibili alert doppi" in edited


def test_monitora_choice_cancel_creates_nothing(bot_session):
    auto = make_search(bot_session)
    update, context = ask_monitora(bot_session)
    _text, keyboard = reply_call(update)
    data = button_data(keyboard, "Annulla")
    cb_update, query = make_callback(data, context)
    asyncio.run(bot.gestisci_scelta_duplicato(cb_update, context))
    assert manuals(bot_session) == []
    bot_session.refresh(auto)
    assert auto.full_monitoring is False


def test_monitora_inactive_auto_does_not_trigger_choice(bot_session):
    make_search(bot_session, active=False)
    update, _context = ask_monitora(bot_session)
    text, keyboard = reply_call(update)
    assert "Monitoraggio attivato" in text
    assert keyboard is None
    assert len(manuals(bot_session)) == 1


def test_monitora_different_dates_no_choice(bot_session):
    make_search(bot_session, departure=datetime(2027, 2, 13),
                return_date=datetime(2027, 2, 14))
    update, _context = ask_monitora(bot_session)
    text, keyboard = reply_call(update)
    assert "Monitoraggio attivato" in text
    assert keyboard is None


def test_monitora_oneway_vs_roundtrip_auto_no_choice(bot_session):
    make_search(bot_session)  # automatica con ritorno
    update, _context = ask_monitora(
        bot_session, ["PSA", "CAG", "06-02-2027"])
    text, keyboard = reply_call(update)
    assert "Monitoraggio attivato" in text
    assert keyboard is None


def test_monitora_promoted_twin_offers_keep_or_separate(bot_session):
    auto = make_search(bot_session, full_monitoring=True, topic=13)
    update, context = ask_monitora(bot_session)
    text, keyboard = reply_call(update)
    assert "automatico promosso" in text
    assert manuals(bot_session) == []
    data = button_data(keyboard, "Tieni automatica già promossa")
    cb_update, query = make_callback(data, context)
    asyncio.run(bot.gestisci_scelta_duplicato(cb_update, context))
    assert manuals(bot_session) == []
    edited = query.edit_message_text.await_args.args[0]
    assert "già in monitoraggio completo" in edited


def test_monitora_separate_reactivates_deleted_manual(bot_session):
    make_search(bot_session)
    deleted = make_search(bot_session, monitor_type=MonitorType.MANUAL,
                          full_monitoring=True, active=False, topic=13)
    update, context = ask_monitora(bot_session)
    text, keyboard = reply_call(update)
    assert deleted.flight_key in text  # riattivazione dichiarata
    data = button_data(keyboard, "Crea manuale separata")
    cb_update, query = make_callback(data, context)
    asyncio.run(bot.gestisci_scelta_duplicato(cb_update, context))
    bot_session.refresh(deleted)
    assert deleted.active is True
    assert len(manuals(bot_session)) == 1  # stessa riga, niente duplicato
    assert "riattivato" in query.edit_message_text.await_args.args[0]


# ------------------------------------------------------------- /cerca

def test_cerca_selection_with_auto_twin_asks(bot_session):
    auto = make_search(bot_session)
    _context, query = ask_selezione(bot_session)
    call = query.edit_message_text.await_args
    text, keyboard = call.args[0], call.kwargs.get("reply_markup")
    assert auto.flight_key in text
    assert "fascia del volo scelto" in text
    assert "fascia weekend" in text
    button_data(keyboard, "Promuovi automatica")
    button_data(keyboard, "Crea manuale separata (fascia del volo scelto)")
    assert manuals(bot_session) == []


def test_cerca_choice_promote_keeps_weekend_window(bot_session):
    auto = make_search(bot_session)
    auto.earliest_departure_minute = 840
    bot_session.commit()
    context, query = ask_selezione(bot_session)
    keyboard = query.edit_message_text.await_args.kwargs["reply_markup"]
    data = button_data(keyboard, "Promuovi automatica")
    cb_update, cb_query = make_callback(data, context)
    asyncio.run(bot.gestisci_scelta_duplicato(cb_update, context))
    bot_session.refresh(auto)
    assert auto.full_monitoring is True
    assert auto.earliest_departure_minute == 840  # fascia weekend intatta
    assert auto.earliest_departure_hour is None   # non quella del volo
    assert manuals(bot_session) == []
    edited = cb_query.edit_message_text.await_args.args[0]
    assert "fascia del volo scelto non viene applicata" in edited


def test_cerca_choice_separate_uses_flight_window(bot_session):
    make_search(bot_session)
    context, query = ask_selezione(bot_session)
    keyboard = query.edit_message_text.await_args.kwargs["reply_markup"]
    data = button_data(keyboard, "Crea manuale separata")
    cb_update, cb_query = make_callback(data, context)
    asyncio.run(bot.gestisci_scelta_duplicato(cb_update, context))
    created = manuals(bot_session)
    assert len(created) == 1
    window = bot.SEARCH_TIME_WINDOW_HOURS
    assert created[0].earliest_departure_hour == 18 - window
    assert created[0].latest_departure_hour == min(23, 18 + window)
    assert created[0].earliest_return_hour == 19 - window
    edited = cb_query.edit_message_text.await_args.args[0]
    assert "fascia del volo scelto" in edited
    assert "possibili alert doppi" in edited


def test_cerca_inactive_auto_no_choice(bot_session):
    make_search(bot_session, active=False)
    _context, query = ask_selezione(bot_session)
    text = query.edit_message_text.await_args.args[0]
    assert "Monitoraggio attivato" in text
    assert len(manuals(bot_session)) == 1


# ------------------------------------------- callback vecchia / corse

def test_stale_callback_token_does_nothing(bot_session):
    auto = make_search(bot_session)
    update, context = ask_monitora(bot_session)
    _text, keyboard = reply_call(update)
    data = button_data(keyboard, "Promuovi automatica")
    # Nuova scelta dello stesso utente: il pulsante vecchio e' stale.
    update2, _ = make_update(MONITORA_ARGS)
    context.args = MONITORA_ARGS
    asyncio.run(bot.monitora(update2, context))
    cb_update, query = make_callback(data, context)
    asyncio.run(bot.gestisci_scelta_duplicato(cb_update, context))
    bot_session.refresh(auto)
    assert auto.full_monitoring is False
    assert manuals(bot_session) == []
    assert query.answer.await_args.kwargs.get("show_alert") is True


def test_expired_choice_does_nothing(bot_session):
    auto = make_search(bot_session)
    update, context = ask_monitora(bot_session)
    _text, keyboard = reply_call(update)
    data = button_data(keyboard, "Crea manuale separata")
    context.user_data["dup_choice"]["started_at"] = (
        datetime.now() - timedelta(minutes=16))
    cb_update, _query = make_callback(data, context)
    asyncio.run(bot.gestisci_scelta_duplicato(cb_update, context))
    assert manuals(bot_session) == []
    bot_session.refresh(auto)
    assert auto.full_monitoring is False


def test_promote_after_twin_deactivated_creates_nothing(bot_session):
    auto = make_search(bot_session)
    update, context = ask_monitora(bot_session)
    _text, keyboard = reply_call(update)
    data = button_data(keyboard, "Promuovi automatica")
    auto.active = False  # gemella sparita nel frattempo
    bot_session.commit()
    cb_update, query = make_callback(data, context)
    asyncio.run(bot.gestisci_scelta_duplicato(cb_update, context))
    bot_session.refresh(auto)
    assert auto.full_monitoring is False
    assert manuals(bot_session) == []
    assert "non è più attiva" in query.edit_message_text.await_args.args[0]


def test_separate_after_twin_deactivated_still_creates(bot_session):
    auto = make_search(bot_session)
    update, context = ask_monitora(bot_session)
    _text, keyboard = reply_call(update)
    data = button_data(keyboard, "Crea manuale separata")
    auto.active = False
    bot_session.commit()
    cb_update, query = make_callback(data, context)
    asyncio.run(bot.gestisci_scelta_duplicato(cb_update, context))
    assert len(manuals(bot_session)) == 1
    edited = query.edit_message_text.await_args.args[0]
    assert "possibili alert doppi" not in edited


def test_promote_after_manual_appeared_does_not_duplicate(bot_session):
    auto = make_search(bot_session)
    update, context = ask_monitora(bot_session)
    _text, keyboard = reply_call(update)
    data = button_data(keyboard, "Promuovi automatica")
    make_search(bot_session, monitor_type=MonitorType.MANUAL,
                full_monitoring=True, topic=13)
    cb_update, query = make_callback(data, context)
    asyncio.run(bot.gestisci_scelta_duplicato(cb_update, context))
    bot_session.refresh(auto)
    assert auto.full_monitoring is False
    assert "manuale gemella" in query.edit_message_text.await_args.args[0]


def test_double_tap_separate_creates_once(bot_session):
    make_search(bot_session)
    update, context = ask_monitora(bot_session)
    _text, keyboard = reply_call(update)
    data = button_data(keyboard, "Crea manuale separata")
    for _ in range(2):
        cb_update, _query = make_callback(data, context)
        asyncio.run(bot.gestisci_scelta_duplicato(cb_update, context))
    assert len(manuals(bot_session)) == 1


def test_promote_outside_group_refused_but_separate_kept(bot_session):
    auto = make_search(bot_session)
    update, context = ask_monitora(bot_session, chat_id=999)
    _text, keyboard = reply_call(update)
    promote = button_data(keyboard, "Promuovi automatica")
    cb_update, query = make_callback(promote, context, chat_id=999)
    asyncio.run(bot.gestisci_scelta_duplicato(cb_update, context))
    bot_session.refresh(auto)
    assert auto.full_monitoring is False
    # La scelta resta valida: la separata (creazione libera) funziona.
    separate = button_data(keyboard, "Crea manuale separata")
    cb_update, _query = make_callback(separate, context, chat_id=999)
    asyncio.run(bot.gestisci_scelta_duplicato(cb_update, context))
    assert len(manuals(bot_session)) == 1


# ------------------------------------------------- avvisi non bloccanti

def test_modifica_onto_auto_twin_warns_without_blocking(bot_session):
    auto = make_search(bot_session)
    manual = make_search(
        bot_session, monitor_type=MonitorType.MANUAL,
        full_monitoring=True, departure=datetime(2027, 3, 6),
        return_date=datetime(2027, 3, 7), topic=13)
    update, context = make_update(
        [manual.flight_key, "06-02-2027", "07-02-2027"])
    asyncio.run(bot.modifica(update, context))
    text, _keyboard = reply_call(update)
    assert "Modificato" in text
    assert "Avviso duplicato" in text
    assert auto.flight_key in text
    bot_session.refresh(manual)
    assert manual.departure_date.date() == DEP.date()  # applicata


def test_modifica_without_twin_no_warning(bot_session):
    manual = make_search(
        bot_session, monitor_type=MonitorType.MANUAL,
        full_monitoring=True, departure=datetime(2027, 3, 6),
        return_date=datetime(2027, 3, 7), topic=13)
    update, context = make_update(
        [manual.flight_key, "13-03-2027", "14-03-2027"])
    asyncio.run(bot.modifica(update, context))
    text, _keyboard = reply_call(update)
    assert "Modificato" in text
    assert "Avviso duplicato" not in text


def test_modifica_note_only_no_twin_warning(bot_session):
    # Gemella gia' esistente ma date non spostate: niente avviso
    # ripetuto a ogni modifica di nota/fascia.
    make_search(bot_session)
    manual = make_search(bot_session, monitor_type=MonitorType.MANUAL,
                         full_monitoring=True, topic=13)
    update, context = make_update(
        [manual.flight_key, "nota", "weekend"])
    asyncio.run(bot.modifica(update, context))
    text, _keyboard = reply_call(update)
    assert "Modificato" in text
    assert "Avviso duplicato" not in text


def test_promotion_with_manual_twin_warns(bot_session):
    manual = make_search(bot_session, monitor_type=MonitorType.MANUAL,
                         full_monitoring=True, topic=13)
    auto = make_search(bot_session)
    update, context = make_update([auto.flight_key])
    asyncio.run(bot.monitora(update, context))
    text, _keyboard = reply_call(update)
    assert "promosso a monitoraggio completo" in text
    assert manual.flight_key in text
    assert "alert doppi" in text
    bot_session.refresh(auto)
    assert auto.full_monitoring is True  # promossa comunque
    bot_session.refresh(manual)
    assert manual.active is True  # nessuna pulizia automatica


def test_promote_button_with_manual_twin_warns(bot_session):
    manual = make_search(bot_session, monitor_type=MonitorType.MANUAL,
                         full_monitoring=True, topic=13)
    auto = make_search(bot_session)
    context = SimpleNamespace(args=[], user_data={})
    update, query = make_callback(f"promote|{auto.id}", context)
    asyncio.run(bot.gestisci_promozione(update, context))
    bot_session.refresh(auto)
    assert auto.full_monitoring is True
    reply = query.message.reply_text.await_args.args[0]
    assert manual.flight_key in reply
    assert "alert doppi" in reply


def test_promotion_without_manual_twin_no_warning(bot_session):
    auto = make_search(bot_session)
    update, context = make_update([auto.flight_key])
    asyncio.run(bot.monitora(update, context))
    text, _keyboard = reply_call(update)
    assert "promosso a monitoraggio completo" in text
    assert "alert doppi" not in text


def test_existing_duplicate_groups_untouched(bot_session):
    # I gruppi duplicati esistenti restano come sono: elencarli o
    # promuovere altro non li pulisce in automatico.
    auto = make_search(bot_session)
    manual = make_search(bot_session, monitor_type=MonitorType.MANUAL,
                         full_monitoring=True, topic=13)
    update, context = make_update([])
    asyncio.run(bot.elenco(update, context))
    bot_session.refresh(auto)
    bot_session.refresh(manual)
    assert auto.active is True and auto.full_monitoring is False
    assert manual.active is True


# ------------------------------------- review CodeRabbit PR #23

def test_keep_promoted_saves_note_and_custom_band_text(bot_session):
    auto = make_search(bot_session, full_monitoring=True, topic=13)
    auto.explicit_window_override = True
    bot_session.commit()
    update, context = ask_monitora(
        bot_session, MONITORA_ARGS + ["nota", "weekend", "con", "lei"])
    text, keyboard = reply_call(update)
    assert "fascia oraria attuale" in text
    assert "fascia weekend" not in text
    assert "stesso topic" in text
    assert "due topic" not in text
    data = button_data(keyboard, "Tieni automatica già promossa")
    cb_update, query = make_callback(data, context)
    asyncio.run(bot.gestisci_scelta_duplicato(cb_update, context))
    bot_session.refresh(auto)
    assert auto.note == "weekend con lei"  # nota non persa
    assert manuals(bot_session) == []
    edited = query.edit_message_text.await_args.args[0]
    assert "fascia oraria attuale" in edited
    assert "weekend con lei" in edited


class _FrozenDatetime(datetime):
    """Orologio congelato prima delle date di test per auto_routes:
    la de-promozione ripristina la configurazione automatica usando
    datetime.now(), quindi il test non deve dipendere dalla data
    reale (review CodeRabbit PR #23)."""

    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 12, 30, 12, 0, 0)


@pytest.fixture()
def frozen_auto_routes_clock(monkeypatch):
    monkeypatch.setattr(auto_routes, "datetime", _FrozenDatetime)


def test_keep_promoted_after_demotion_does_not_repromote(
        bot_session, frozen_auto_routes_clock):
    auto = make_search(bot_session, full_monitoring=True, topic=13)
    update, context = ask_monitora(bot_session)
    _text, keyboard = reply_call(update)
    data = button_data(keyboard, "Tieni automatica già promossa")
    # De-promozione con /elimina nel frattempo: resta automatica
    # attiva non promossa; il pulsante vecchio non la ri-promuove.
    assert bot._delete_search(bot_session, auto) in (
        "demoted", "demoted_deactivated")
    bot_session.commit()
    bot_session.refresh(auto)
    assert auto.active is True and auto.full_monitoring is False
    cb_update, query = make_callback(data, context)
    asyncio.run(bot.gestisci_scelta_duplicato(cb_update, context))
    bot_session.refresh(auto)
    assert auto.full_monitoring is False
    assert manuals(bot_session) == []
    assert "cambiata" in query.edit_message_text.await_args.args[0]


def test_separate_from_promoted_twin_same_topic_wording(bot_session):
    auto = make_search(bot_session, full_monitoring=True, topic=13)
    auto.explicit_window_override = True
    bot_session.commit()
    update, context = ask_monitora(bot_session)
    _text, keyboard = reply_call(update)
    data = button_data(keyboard, "Crea manuale separata")
    cb_update, query = make_callback(data, context)
    asyncio.run(bot.gestisci_scelta_duplicato(cb_update, context))
    assert len(manuals(bot_session)) == 1
    edited = query.edit_message_text.await_args.args[0]
    assert "stesso topic" in edited
    assert "due topic" not in edited
    assert "fascia oraria attuale" in edited
    assert "fascia weekend" not in edited


def test_modifica_onto_promoted_twin_same_topic_wording(bot_session):
    auto = make_search(bot_session, full_monitoring=True, topic=13)
    manual = make_search(
        bot_session, monitor_type=MonitorType.MANUAL,
        full_monitoring=True, departure=datetime(2027, 3, 6),
        return_date=datetime(2027, 3, 7), topic=13)
    update, context = make_update(
        [manual.flight_key, "06-02-2027", "07-02-2027"])
    asyncio.run(bot.modifica(update, context))
    text, _keyboard = reply_call(update)
    assert "Avviso duplicato" in text
    assert auto.flight_key in text
    assert "stesso topic" in text
    assert "topic diversi" not in text
    # Le fasce possono coincidere: l'avviso non le dichiara diverse.
    assert "fasce diverse" not in text


def test_promotion_twin_warning_same_topic_wording(bot_session):
    make_search(bot_session, monitor_type=MonitorType.MANUAL,
                full_monitoring=True, topic=13)
    auto = make_search(bot_session)
    update, context = make_update([auto.flight_key])
    asyncio.run(bot.monitora(update, context))
    text, _keyboard = reply_call(update)
    assert "stesso topic" in text
    assert "topic diversi" not in text
    assert "fasce diverse" not in text
