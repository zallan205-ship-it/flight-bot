"""Soglie configurabili, prezzo obiettivo, pulsante Promuovi (Fase 3).

Tutto simulato: nessuna chiamata Ryanair/Google/SerpApi/Telegram.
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
from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import sessionmaker

import alerts
import bot
import db
from alert_thresholds import (
    DEFAULT_THRESHOLDS, KEY_CROSS_SOURCE_PCT, KEY_DROP_PCT, KEY_REPEAT_PCT,
    KEY_RISE_PCT, KEY_TARGET_PRICE_EUR, Thresholds,
    format_thresholds, load_thresholds, parse_value, reset_thresholds,
    save_threshold,
)
from models import (
    ALERT_TYPE_ORDINARY, ALERT_TYPE_TARGET, DEDUP_DIRECTION_DROP,
    AlertConfig, AlertDedupState, AlertSent, Base,
    MonitoredSearch, MonitorType, PriceSnapshot,
)

BASE_TIME = datetime(2026, 12, 19, 12, 0, 0)


@pytest.fixture()
def session(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'soglie.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as s:
        yield s
    engine.dispose()


def make_search(session, monitor_type=MonitorType.MANUAL, full_monitoring=False,
                departure_day=6, active=True):
    search = MonitoredSearch(
        origin="PSA", destination="CAG",
        departure_date=datetime(2027, 2, departure_day),
        return_date=datetime(2027, 2, 7),
        monitor_type=monitor_type, telegram_topic_id=13,
        full_monitoring=full_monitoring, active=active,
    )
    session.add(search)
    session.commit()
    return search


def add_snapshot(session, search, source, price, hours_ago):
    snap = PriceSnapshot(
        search_id=search.id, source=source, price_eur=price,
        days_before_departure=50,
        scraped_at=BASE_TIME - timedelta(hours=hours_ago))
    session.add(snap)
    session.commit()
    return snap


def run_alert(session, search, snap):
    bot_mock = AsyncMock()
    asyncio.run(alerts.maybe_send_alert(session, bot_mock, search, snap))
    return bot_mock


def sent_kwargs(bot_mock):
    assert bot_mock.send_message.await_count == 1
    return bot_mock.send_message.await_args.kwargs


# ------------------------------------------------------------------ config

def test_defaults_are_alexander_values(session):
    thresholds = load_thresholds(session)
    assert thresholds == Thresholds(drop_pct=5.0, rise_pct=5.0,
                                    cross_source_pct=20.0,
                                    repeat_pct=2.0,
                                    target_price_eur=50.0,
                                    health_cycles=2,
                                    quota_warning_pct=80.0)
    assert "obiettivo" in format_thresholds(thresholds).lower()
    assert "Ripetizione" in format_thresholds(thresholds)
    assert "2%" in format_thresholds(thresholds)
    assert "2 cicli" in format_thresholds(thresholds)
    assert "80%" in format_thresholds(thresholds)


def test_save_and_reset_thresholds(session):
    thresholds = save_threshold(session, load_thresholds(session),
                                KEY_DROP_PCT, 7.5)
    session.commit()
    assert thresholds.drop_pct == 7.5
    assert load_thresholds(session).drop_pct == 7.5
    # Le altre chiavi restano ai default.
    assert load_thresholds(session).target_price_eur == 50.0

    save_threshold(session, load_thresholds(session), KEY_DROP_PCT, 3.0)
    session.commit()
    assert session.query(AlertConfig).count() == 1   # update, non duplicato
    assert load_thresholds(session).drop_pct == 3.0

    assert reset_thresholds(session) == DEFAULT_THRESHOLDS
    session.commit()
    assert session.query(AlertConfig).count() == 0
    assert load_thresholds(session) == DEFAULT_THRESHOLDS


@pytest.mark.parametrize("token,expected", [
    ("5", 5.0), ("5%", 5.0), ("7,5", 7.5), ("50€", 50.0),
    ("45eur", 45.0), (" 10 ", 10.0),
])
def test_parse_value(token, expected):
    assert parse_value(token) == expected


@pytest.mark.parametrize("token", ["abc", "", "nan", "inf", "5x"])
def test_parse_value_invalid(token):
    with pytest.raises(ValueError):
        parse_value(token)


@pytest.mark.parametrize("key,value", [
    (KEY_DROP_PCT, -1), (KEY_DROP_PCT, 101),
    (KEY_TARGET_PRICE_EUR, 0), (KEY_TARGET_PRICE_EUR, -50),
    ("sconosciuta", 5),
])
def test_save_threshold_validation(session, key, value):
    with pytest.raises(ValueError):
        save_threshold(session, load_thresholds(session), key, value)
    session.rollback()
    assert session.query(AlertConfig).count() == 0


@pytest.mark.parametrize("key", [KEY_DROP_PCT, KEY_RISE_PCT,
                                 KEY_CROSS_SOURCE_PCT, KEY_REPEAT_PCT])
def test_zero_percentage_threshold_is_valid(session, key):
    # Spec 0-100 inclusivo: 0% = alert a qualsiasi variazione nella
    # direzione giusta; solo il prezzo obiettivo deve essere > 0.
    updated = save_threshold(session, load_thresholds(session), key, 0)
    session.commit()
    assert updated.value_for(key) == 0
    assert load_thresholds(session).value_for(key) == 0


def test_load_thresholds_rejects_invalid_db_row(session):
    session.add(AlertConfig(key=KEY_DROP_PCT, value=500.0))
    session.commit()
    with pytest.raises(ValueError):
        load_thresholds(session)


def test_init_db_creates_alert_config_table(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
    monkeypatch.setattr(db, "engine", engine)
    db.init_db()
    db.init_db()  # idempotente
    assert "alert_config" in inspect(engine).get_table_names()


# ------------------------------------------------------- soglie negli alert

def test_configured_drop_threshold_applies(session):
    save_threshold(session, load_thresholds(session), KEY_DROP_PCT, 10.0)
    session.commit()
    search = make_search(session)
    add_snapshot(session, search, "ryanair", 100.0, hours_ago=6)
    small = add_snapshot(session, search, "ryanair", 93.0, hours_ago=3)
    run_alert(session, search, small).send_message.assert_not_awaited()
    big = add_snapshot(session, search, "ryanair", 80.0, hours_ago=0)
    assert "Ribasso" in sent_kwargs(run_alert(session, search, big))["text"]


def test_configured_rise_and_cross_thresholds_apply(session):
    thresholds = load_thresholds(session)
    thresholds = save_threshold(session, thresholds, "rise_pct", 20.0)
    thresholds = save_threshold(session, thresholds, "cross_source_pct", 10.0)
    session.commit()

    manual = make_search(session)
    add_snapshot(session, manual, "ryanair", 100.0, hours_ago=3)
    rise = add_snapshot(session, manual, "ryanair", 110.0, hours_ago=0)
    run_alert(session, manual, rise).send_message.assert_not_awaited()

    auto = make_search(session, MonitorType.AUTO_WEEKEND, departure_day=13)
    add_snapshot(session, auto, "ryanair", 100.0, hours_ago=3)
    cross = add_snapshot(session, auto, "serpapi", 88.0, hours_ago=0)
    text = sent_kwargs(run_alert(session, auto, cross))["text"]
    assert "Cambio fonte" in text


# ---------------------------------------------------------- prezzo obiettivo

def test_target_alert_first_price_ever(session):
    search = make_search(session)
    snap = add_snapshot(session, search, "ryanair", 45.0, hours_ago=0)
    text = sent_kwargs(run_alert(session, search, snap))["text"]
    assert "Prezzo obiettivo raggiunto" in text
    assert "obiettivo 50€" in text
    assert [a.alert_type for a in session.query(AlertSent)] == [ALERT_TYPE_TARGET]


def test_target_alert_on_crossing_with_previous_price(session):
    search = make_search(session)
    add_snapshot(session, search, "ryanair", 80.0, hours_ago=3)
    snap = add_snapshot(session, search, "ryanair", 50.0, hours_ago=0)
    text = sent_kwargs(run_alert(session, search, snap))["text"]
    assert "Prezzo obiettivo raggiunto" in text
    assert "era 80€" in text


def test_target_anti_spam_same_or_higher_level(session):
    search = make_search(session)
    first = add_snapshot(session, search, "ryanair", 48.0, hours_ago=6)
    sent_kwargs(run_alert(session, search, first))
    # Resta sotto obiettivo senza scendere ulteriormente: nessun alert
    # (e nessun alert ordinario: variazione stessa fonte trascurabile).
    again = add_snapshot(session, search, "ryanair", 49.0, hours_ago=0)
    run_alert(session, search, again).send_message.assert_not_awaited()
    assert session.query(AlertSent).count() == 1


def test_target_anti_spam_allows_further_drop(session):
    search = make_search(session)
    first = add_snapshot(session, search, "ryanair", 48.0, hours_ago=6)
    sent_kwargs(run_alert(session, search, first))
    lower = add_snapshot(session, search, "ryanair", 47.0, hours_ago=0)
    text = sent_kwargs(run_alert(session, search, lower))["text"]
    assert "Prezzo obiettivo raggiunto" in text
    assert session.query(AlertSent).count() == 2


def test_target_rearms_after_rising_above_target(session):
    search = make_search(session)
    first = add_snapshot(session, search, "ryanair", 40.0, hours_ago=9)
    sent_kwargs(run_alert(session, search, first))
    add_snapshot(session, search, "ryanair", 60.0, hours_ago=6)
    # Ridiscesa sotto obiettivo a 45, sopra il livello gia' segnalato
    # (40): nuovo alert perche' nel frattempo e' risalito sopra 50.
    again = add_snapshot(session, search, "ryanair", 45.0, hours_ago=0)
    text = sent_kwargs(run_alert(session, search, again))["text"]
    assert "Prezzo obiettivo raggiunto" in text
    assert session.query(AlertSent).count() == 2


def test_target_suppressed_falls_through_to_ordinary(session):
    # Obiettivo gia' segnalato a 40; prezzo risale a 49 e poi scende a
    # 45 (-8% stessa fonte): obiettivo soppresso, alert ordinario si'.
    search = make_search(session)
    first = add_snapshot(session, search, "ryanair", 40.0, hours_ago=9)
    sent_kwargs(run_alert(session, search, first))
    add_snapshot(session, search, "ryanair", 49.0, hours_ago=6)
    snap = add_snapshot(session, search, "ryanair", 45.0, hours_ago=0)
    text = sent_kwargs(run_alert(session, search, snap))["text"]
    assert "Ribasso rilevato" in text
    types = [a.alert_type for a in
             session.query(AlertSent).order_by(AlertSent.id)]
    assert types == [ALERT_TYPE_TARGET, ALERT_TYPE_ORDINARY]


def test_configured_target_price_applies(session):
    save_threshold(session, load_thresholds(session),
                   KEY_TARGET_PRICE_EUR, 30.0)
    session.commit()
    search = make_search(session)
    snap = add_snapshot(session, search, "ryanair", 45.0, hours_ago=0)
    run_alert(session, search, snap).send_message.assert_not_awaited()


# --------------------------------------------------------- pulsante Promuovi

def test_promote_button_on_auto_alert_only(session):
    auto = make_search(session, MonitorType.AUTO_WEEKEND)
    add_snapshot(session, auto, "ryanair", 100.0, hours_ago=3)
    snap = add_snapshot(session, auto, "ryanair", 90.0, hours_ago=0)
    markup = sent_kwargs(run_alert(session, auto, snap))["reply_markup"]
    button = markup.inline_keyboard[0][0]
    assert "Promuovi" in button.text
    assert button.callback_data == f"promote|{auto.id}"

    manual = make_search(session, departure_day=13)
    add_snapshot(session, manual, "ryanair", 100.0, hours_ago=3)
    snap = add_snapshot(session, manual, "ryanair", 90.0, hours_ago=0)
    assert sent_kwargs(run_alert(session, manual, snap))["reply_markup"] is None

    promoted = make_search(session, MonitorType.AUTO_WEEKEND,
                           full_monitoring=True, departure_day=20)
    add_snapshot(session, promoted, "ryanair", 100.0, hours_ago=3)
    snap = add_snapshot(session, promoted, "ryanair", 90.0, hours_ago=0)
    assert sent_kwargs(run_alert(session, promoted, snap))["reply_markup"] is None


class _FakeMessage:
    def __init__(self):
        self.replies = []

    async def reply_text(self, text, **kwargs):
        self.replies.append(text)


class _FakeQuery:
    def __init__(self, data):
        self.data = data
        self.message = _FakeMessage()
        self.answers = []
        self.markup_edits = []

    async def answer(self, text=None, show_alert=False):
        self.answers.append((text, show_alert))

    async def edit_message_reply_markup(self, reply_markup=None):
        self.markup_edits.append(reply_markup)

    async def edit_message_text(self, text, **kwargs):
        self.message.replies.append(text)


def _run_promote(session, search_id, chat_id=1):
    query = _FakeQuery(f"promote|{search_id}")
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id), callback_query=query)
    Session = sessionmaker(bind=session.get_bind(), expire_on_commit=False)
    with patch.object(bot, "SessionLocal", Session):
        asyncio.run(bot.gestisci_promozione(update, SimpleNamespace()))
    return query


def test_promote_callback_promotes_search(session):
    auto = make_search(session, MonitorType.AUTO_WEEKEND)
    auto.flight_key = "PSACAG0001"
    session.commit()
    query = _run_promote(session, auto.id)
    session.refresh(auto)
    assert auto.full_monitoring is True
    assert auto.telegram_topic_id == bot.TOPIC_MANUAL
    assert "promosso" in query.answers[0][0]
    assert query.markup_edits == [None]
    assert "promosso a monitoraggio completo" in query.message.replies[0]


def test_promote_callback_already_promoted_and_inactive(session):
    promoted = make_search(session, MonitorType.AUTO_WEEKEND,
                           full_monitoring=True)
    query = _run_promote(session, promoted.id)
    assert "già in monitoraggio completo" in query.answers[0][0]
    assert query.message.replies == []

    inactive = make_search(session, MonitorType.AUTO_WEEKEND,
                           departure_day=13, active=False)
    query = _run_promote(session, inactive.id)
    assert "non è più attivo" in query.answers[0][0]
    session.refresh(inactive)
    assert inactive.full_monitoring is False


def test_promote_callback_unknown_and_wrong_chat(session):
    query = _run_promote(session, 9999)
    assert "non trovata" in query.answers[0][0]

    auto = make_search(session, MonitorType.AUTO_WEEKEND)
    query = _run_promote(session, auto.id, chat_id=999)
    assert "solo nel gruppo configurato" in query.answers[0][0]
    session.refresh(auto)
    assert auto.full_monitoring is False


# ------------------------------------------------------------------ /soglie

def _run_soglie(session, args, chat_id=1):
    message = _FakeMessage()
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id), message=message)
    context = SimpleNamespace(args=args)
    Session = sessionmaker(bind=session.get_bind(), expire_on_commit=False)
    with patch.object(bot, "SessionLocal", Session):
        asyncio.run(bot.soglie(update, context))
    return message.replies


def test_soglie_command_show_change_reset(session):
    replies = _run_soglie(session, [])
    assert "Calo: 5%" in replies[0]
    assert "Prezzo obiettivo: 50€" in replies[0]
    assert "/soglie reset" in replies[0]

    replies = _run_soglie(session, ["calo", "7,5"])
    assert "aggiornata" in replies[0]
    assert load_thresholds(session).drop_pct == 7.5

    replies = _run_soglie(session, ["obiettivo", "45€"])
    assert load_thresholds(session).target_price_eur == 45.0

    replies = _run_soglie(session, ["salute", "3"])
    assert load_thresholds(session).health_cycles == 3
    assert "/soglie salute 2" in _run_soglie(session, [])[0]

    replies = _run_soglie(session, ["quota", "90"])
    assert load_thresholds(session).quota_warning_pct == 90.0
    assert "/soglie quota 80" in _run_soglie(session, [])[0]

    replies = _run_soglie(session, ["reset"])
    assert "ripristinate ai default" in replies[0]
    assert load_thresholds(session) == DEFAULT_THRESHOLDS


@pytest.mark.parametrize("args,fragment", [
    (["calo"], "Servono nome"),
    (["calo", "5", "extra"], "Servono nome"),
    (["vento", "5"], "Soglia non valida"),
    (["calo", "abc"], "Valore non valido"),
    (["calo", "-1"], "almeno"),
    (["obiettivo", "0"], "maggiore di"),
    (["obiettivo", "-10"], "maggiore di"),
    (["cross", "150"], "al massimo"),
])
def test_soglie_command_validation(session, args, fragment):
    replies = _run_soglie(session, args)
    assert fragment in replies[0]
    assert load_thresholds(session) == DEFAULT_THRESHOLDS


def test_soglie_command_only_in_configured_chat(session):
    replies = _run_soglie(session, ["calo", "9"], chat_id=999)
    assert "solo nel gruppo configurato" in replies[0]
    assert load_thresholds(session) == DEFAULT_THRESHOLDS


# ------------------------------------------------- regressioni CodeRabbit

def test_tiny_threshold_does_not_trigger_on_wrong_direction(session):
    # Soglia minuscola: la tolleranza non deve far scattare un alert di
    # calo su un prezzo invariato o in rincaro.
    save_threshold(session, load_thresholds(session), KEY_DROP_PCT, 1e-12)
    session.commit()
    search = make_search(session)
    add_snapshot(session, search, "ryanair", 100.0, hours_ago=6)
    flat = add_snapshot(session, search, "ryanair", 100.0, hours_ago=3)
    run_alert(session, search, flat).send_message.assert_not_awaited()
    up = add_snapshot(session, search, "ryanair", 100.01, hours_ago=0)
    run_alert(session, search, up).send_message.assert_not_awaited()


def test_target_anchor_ordered_by_snapshot_time_not_alert_id(session):
    # Alert obiettivo registrato in ritardo su snapshot precedente: non
    # deve diventare l'ancora anti-spam al posto di quello piu' recente.
    search = make_search(session)
    recent = add_snapshot(session, search, "ryanair", 45.0, hours_ago=3)
    sent_kwargs(run_alert(session, search, recent))
    delayed = add_snapshot(session, search, "ryanair", 40.0, hours_ago=6)
    session.add(AlertSent(search_id=search.id,
                          price_snapshot_id=delayed.id,
                          alert_type=ALERT_TYPE_TARGET))
    session.commit()
    # Ancora corretta = snapshot recente a 45: 44 e' un ulteriore calo
    # rispetto all'ancora e genera un nuovo alert obiettivo.
    snap = add_snapshot(session, search, "ryanair", 44.0, hours_ago=0)
    text = sent_kwargs(run_alert(session, search, snap))["text"]
    assert "Prezzo obiettivo raggiunto" in text


def test_soglie_reset_clears_invalid_db_row(session):
    session.add(AlertConfig(key=KEY_DROP_PCT, value=500.0))
    session.commit()
    replies = _run_soglie(session, [])
    assert "al massimo 100%" in replies[0]
    assert "/soglie reset" in replies[0]
    replies = _run_soglie(session, ["reset"])
    assert "ripristinate ai default" in replies[0]
    assert load_thresholds(session) == DEFAULT_THRESHOLDS


# ------------------------------------------- /soglie ripetizione (dedup)

def test_soglie_ripetizione_show_change_alias_reset(session):
    replies = _run_soglie(session, [])
    assert "Ripetizione" in replies[0]
    assert "/soglie ripetizione 2" in replies[0]

    replies = _run_soglie(session, ["ripetizione", "0"])
    assert "aggiornata" in replies[0]
    assert load_thresholds(session).repeat_pct == 0

    for alias in ("dedup", "isteresi"):
        replies = _run_soglie(session, [alias, "3,5"])
        assert "aggiornata" in replies[0]
        assert load_thresholds(session).repeat_pct == 3.5

    replies = _run_soglie(session, ["reset"])
    assert "ripristinate ai default" in replies[0]
    assert load_thresholds(session) == DEFAULT_THRESHOLDS
    assert load_thresholds(session).repeat_pct == 2.0


@pytest.mark.parametrize("args,fragment", [
    (["ripetizione", "-1"], "almeno"),
    (["ripetizione", "101"], "al massimo"),
    (["ripetizione", "abc"], "Valore non valido"),
])
def test_soglie_ripetizione_validation(session, args, fragment):
    replies = _run_soglie(session, args)
    assert fragment in replies[0]
    assert load_thresholds(session) == DEFAULT_THRESHOLDS


def _seed_dedup_state(session, search):
    snap = add_snapshot(session, search, "ryanair", 94.0, hours_ago=6)
    session.add(AlertDedupState(
        search_id=search.id, direction=DEDUP_DIRECTION_DROP,
        level_price=94.0, price_snapshot_id=snap.id))
    session.commit()


def test_reactivation_via_monitora_clears_dedup_state(session):
    # Riattivazione dopo elimina: il livello della vita precedente
    # non deve frenare il primo alert (decisione 2026-12-30).
    search = make_search(session, active=False)
    _seed_dedup_state(session, search)
    message = _FakeMessage()
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=1), message=message)
    context = SimpleNamespace(
        args=["PSA", "CAG", "06-02-2027", "07-02-2027"])
    Session = sessionmaker(bind=session.get_bind(), expire_on_commit=False)
    with patch.object(bot, "SessionLocal", Session):
        asyncio.run(bot.monitora(update, context))
    session.refresh(search)
    assert search.active is True
    assert "riattivato" in message.replies[0]
    assert session.query(AlertDedupState).count() == 0
    assert search.dedup_reset_revision == 1


def test_reactivation_via_cerca_clears_dedup_state(session):
    search = make_search(session, active=False)
    _seed_dedup_state(session, search)
    query = _FakeQuery("sel|PSA|CAG|20270206|10:00|20270207|11:00")
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=1), callback_query=query)
    Session = sessionmaker(bind=session.get_bind(), expire_on_commit=False)
    with patch.object(bot, "SessionLocal", Session):
        asyncio.run(bot.gestisci_selezione(update, SimpleNamespace()))
    session.refresh(search)
    assert search.active is True
    assert "riattivato" in query.message.replies[0]
    assert session.query(AlertDedupState).count() == 0
    assert search.dedup_reset_revision == 1
