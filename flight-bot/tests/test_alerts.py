"""Test alert stessa fonte + eccezione cross-source. Tutto simulato, nessuna rete."""
import asyncio
import os
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine, inspect, text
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

import alerts  # noqa: E402
import db  # noqa: E402
from models import (  # noqa: E402
    ALERT_TYPE_CROSS_SOURCE,
    ALERT_TYPE_ORDINARY,
    AlertSent,
    Base,
    MonitoredSearch,
    MonitorType,
    PriceSnapshot,
)

BASE_TIME = datetime(2026, 12, 18, 12, 0, 0)


@pytest.fixture()
def session(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'alerts.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as s:
        yield s


def make_search(session, monitor_type=MonitorType.MANUAL, full_monitoring=False,
                departure_day=6):
    search = MonitoredSearch(
        origin="PSA",
        destination="CAG",
        departure_date=datetime(2027, 2, departure_day),
        return_date=datetime(2027, 2, 7),
        monitor_type=monitor_type,
        telegram_topic_id=13,
        full_monitoring=full_monitoring,
    )
    session.add(search)
    session.commit()
    return search


def add_snapshot(session, search, source, price, hours_ago):
    snap = PriceSnapshot(
        search_id=search.id,
        source=source,
        price_eur=price,
        days_before_departure=50,
        scraped_at=BASE_TIME - timedelta(hours=hours_ago),
    )
    session.add(snap)
    session.commit()
    return snap


def run_alert(session, search, snap):
    bot = AsyncMock()
    asyncio.run(alerts.maybe_send_alert(session, bot, search, snap))
    return bot


def sent_text(bot):
    assert bot.send_message.await_count == 1
    return bot.send_message.await_args.kwargs["text"]


def test_first_price_ever_no_alert(session):
    # Sopra il prezzo obiettivo (50 euro): nessun confronto ordinario
    # possibile e nessun alert obiettivo.
    search = make_search(session)
    snap = add_snapshot(session, search, "ryanair", 60.0, hours_ago=0)
    bot = run_alert(session, search, snap)
    bot.send_message.assert_not_awaited()


def test_same_source_drop_alerts_and_shows_source(session):
    search = make_search(session)
    add_snapshot(session, search, "ryanair", 100.0, hours_ago=3)
    snap = add_snapshot(session, search, "ryanair", 90.0, hours_ago=0)
    text = sent_text(run_alert(session, search, snap))
    assert "Ribasso" in text
    assert "Fonte: Ryanair" in text
    assert "Cambio fonte" not in text
    assert session.query(AlertSent).count() == 1


def test_same_source_small_drop_no_alert(session):
    search = make_search(session)
    add_snapshot(session, search, "ryanair", 100.0, hours_ago=3)
    snap = add_snapshot(session, search, "ryanair", 97.0, hours_ago=0)
    run_alert(session, search, snap).send_message.assert_not_awaited()


def test_same_source_rise_alerts_only_manual_or_promoted(session):
    manual = make_search(session, MonitorType.MANUAL)
    add_snapshot(session, manual, "ryanair", 100.0, hours_ago=3)
    snap = add_snapshot(session, manual, "ryanair", 110.0, hours_ago=0)
    assert "Rincaro" in sent_text(run_alert(session, manual, snap))

    auto = make_search(session, MonitorType.AUTO_WEEKEND)
    add_snapshot(session, auto, "ryanair", 100.0, hours_ago=3)
    snap = add_snapshot(session, auto, "ryanair", 110.0, hours_ago=0)
    run_alert(session, auto, snap).send_message.assert_not_awaited()

    promoted = make_search(session, MonitorType.AUTO_WEEKEND, full_monitoring=True,
                           departure_day=13)
    add_snapshot(session, promoted, "ryanair", 100.0, hours_ago=3)
    snap = add_snapshot(session, promoted, "ryanair", 110.0, hours_ago=0)
    assert "Rincaro" in sent_text(run_alert(session, promoted, snap))


def test_comparison_uses_same_source_not_last_any_source(session):
    # Ultima rilevazione Google a 80, ma ultimo Ryanair a 100: il nuovo
    # Ryanair a 94 e' -6% sulla stessa fonte (alert), anche se e' sopra
    # l'ultimo prezzo Google.
    search = make_search(session)
    add_snapshot(session, search, "ryanair", 100.0, hours_ago=6)
    add_snapshot(session, search, "google_flights", 80.0, hours_ago=3)
    snap = add_snapshot(session, search, "ryanair", 94.0, hours_ago=0)
    text = sent_text(run_alert(session, search, snap))
    assert "era 100€" in text
    assert "Fonte: Ryanair" in text


def test_first_occurrence_of_source_moderate_drop_no_alert(session):
    # Prima volta che SerpApi prezza questa ricerca: -10% rispetto all'ultima
    # rilevazione non basta per l'eccezione cross-source, non e' il minimo
    # storico (85 gia' visto) e non c'e' confronto stessa fonte.
    search = make_search(session)
    add_snapshot(session, search, "ryanair", 85.0, hours_ago=6)
    add_snapshot(session, search, "google_flights", 100.0, hours_ago=3)
    snap = add_snapshot(session, search, "serpapi", 90.0, hours_ago=0)
    run_alert(session, search, snap).send_message.assert_not_awaited()


def test_cross_source_strong_drop_alerts_with_source_change_declared(session):
    search = make_search(session)
    add_snapshot(session, search, "ryanair", 100.0, hours_ago=3)
    snap = add_snapshot(session, search, "serpapi", 75.0, hours_ago=0)
    text = sent_text(run_alert(session, search, snap))
    assert "Fonte: SerpApi" in text
    assert "Cambio fonte" in text
    assert "precedente da Ryanair" in text
    assert "indicativo" in text


def test_cross_source_historic_low_alerts_even_below_20_pct(session):
    # Minimo storico della ricerca da altra fonte: -3% sull'ultima
    # rilevazione, ma mai visto cosi' basso.
    search = make_search(session)
    add_snapshot(session, search, "ryanair", 120.0, hours_ago=9)
    add_snapshot(session, search, "google_flights", 100.0, hours_ago=6)
    add_snapshot(session, search, "ryanair", 99.0, hours_ago=3)
    snap = add_snapshot(session, search, "serpapi", 96.0, hours_ago=0)
    text = sent_text(run_alert(session, search, snap))
    assert "Cambio fonte" in text
    assert "Fonte: SerpApi" in text


def test_cross_source_equal_to_historic_low_no_alert(session):
    # Uguale al minimo storico non e' un nuovo minimo, e -1% non e' calo forte.
    search = make_search(session)
    add_snapshot(session, search, "google_flights", 96.0, hours_ago=6)
    add_snapshot(session, search, "ryanair", 97.0, hours_ago=3)
    snap = add_snapshot(session, search, "serpapi", 96.0, hours_ago=0)
    run_alert(session, search, snap).send_message.assert_not_awaited()


def test_cross_source_anti_spam_same_price_level(session):
    search = make_search(session)
    add_snapshot(session, search, "ryanair", 100.0, hours_ago=9)
    first = add_snapshot(session, search, "serpapi", 75.0, hours_ago=6)
    sent_text(run_alert(session, search, first))

    # Ryanair torna a 100, poi SerpApi di nuovo a 75: stesso livello gia'
    # segnalato cross-source, niente secondo alert.
    add_snapshot(session, search, "ryanair", 100.0, hours_ago=3)
    again = add_snapshot(session, search, "serpapi", 75.0, hours_ago=0)
    run_alert(session, search, again).send_message.assert_not_awaited()
    assert session.query(AlertSent).count() == 1


def test_cross_source_anti_spam_allows_lower_price(session):
    search = make_search(session)
    add_snapshot(session, search, "ryanair", 100.0, hours_ago=9)
    first = add_snapshot(session, search, "serpapi", 75.0, hours_ago=6)
    sent_text(run_alert(session, search, first))

    add_snapshot(session, search, "ryanair", 100.0, hours_ago=3)
    # 72: -4% sulla stessa fonte (niente alert ordinario), ma sotto il
    # livello cross-source gia' segnalato (75), quindi l'eccezione riparte.
    lower = add_snapshot(session, search, "serpapi", 72.0, hours_ago=0)
    text = sent_text(run_alert(session, search, lower))
    assert "Cambio fonte" in text
    assert session.query(AlertSent).count() == 2


def test_ordinary_alert_does_not_block_cross_source_exception(session):
    # Un alert ordinario stessa fonte non conta come alert cross-source
    # per l'anti-spam.
    search = make_search(session)
    add_snapshot(session, search, "ryanair", 100.0, hours_ago=9)
    drop = add_snapshot(session, search, "ryanair", 90.0, hours_ago=6)
    sent_text(run_alert(session, search, drop))

    snap = add_snapshot(session, search, "serpapi", 70.0, hours_ago=0)
    text = sent_text(run_alert(session, search, snap))
    assert "Cambio fonte" in text


def test_cross_source_level_ignores_ordinary_alert_after_source_change(session):
    # Sequenza con fonti alternate: l'alert ordinario Ryanair a 80 segue una
    # rilevazione Google, ma non deve fissare il livello cross-source (85),
    # altrimenti sopprimerebbe il successivo alert Google a 82.
    search = make_search(session, MonitorType.AUTO_WEEKEND)
    add_snapshot(session, search, "ryanair", 100.0, hours_ago=15)
    cross = add_snapshot(session, search, "google_flights", 85.0, hours_ago=12)
    sent_text(run_alert(session, search, cross))

    ordinary = add_snapshot(session, search, "ryanair", 80.0, hours_ago=9)
    text = sent_text(run_alert(session, search, ordinary))
    assert "Cambio fonte" not in text

    add_snapshot(session, search, "ryanair", 110.0, hours_ago=6)
    snap = add_snapshot(session, search, "google_flights", 82.0, hours_ago=0)
    text = sent_text(run_alert(session, search, snap))
    assert "Cambio fonte" in text
    assert session.query(AlertSent).count() == 3


def test_snapshot_after_new_one_is_not_used_as_baseline(session):
    # Una rilevazione successiva alla nuova (scrittura concorrente) non deve
    # diventare la base di confronto: 97 vs precedente Ryanair 100 e' -3%.
    search = make_search(session)
    add_snapshot(session, search, "ryanair", 100.0, hours_ago=3)
    snap = add_snapshot(session, search, "ryanair", 97.0, hours_ago=0)
    add_snapshot(session, search, "ryanair", 120.0, hours_ago=-1)
    run_alert(session, search, snap).send_message.assert_not_awaited()


def test_cross_source_exact_20_pct_drop_at_float_boundary(session):
    # 50.25 -> 40.20 e' esattamente -20%, ma in virgola mobile risulta
    # -19.999999999999996: deve comunque qualificare l'eccezione.
    search = make_search(session, MonitorType.AUTO_WEEKEND)
    add_snapshot(session, search, "serpapi", 39.0, hours_ago=6)
    add_snapshot(session, search, "ryanair", 50.25, hours_ago=3)
    snap = add_snapshot(session, search, "serpapi", 40.20, hours_ago=0)
    text = sent_text(run_alert(session, search, snap))
    assert "Cambio fonte" in text


def test_cross_source_suppression_uses_later_concurrent_alert(session):
    # Un altro processo ha gia' segnalato cross-source a 78 con uno snapshot
    # successivo: la valutazione ritardata dello snapshot a 80 deve essere
    # soppressa, anche se la sua base di confronto resta quella precedente.
    search = make_search(session, MonitorType.AUTO_WEEKEND)
    add_snapshot(session, search, "ryanair", 100.0, hours_ago=9)
    delayed = add_snapshot(session, search, "google_flights", 80.0, hours_ago=6)
    add_snapshot(session, search, "ryanair", 100.0, hours_ago=3)
    later = add_snapshot(session, search, "google_flights", 78.0, hours_ago=0)
    sent_text(run_alert(session, search, later))

    run_alert(session, search, delayed).send_message.assert_not_awaited()
    assert session.query(AlertSent).count() == 1


def test_cross_source_level_survives_promotion(session):
    # Alert cross-source a 80 prima della promozione: dopo la promozione non
    # deve essere riclassificato come rincaro ordinario stessa fonte.
    search = make_search(session, MonitorType.AUTO_WEEKEND)
    add_snapshot(session, search, "ryanair", 70.0, hours_ago=15)
    add_snapshot(session, search, "google_flights", 120.0, hours_ago=12)
    cross = add_snapshot(session, search, "ryanair", 80.0, hours_ago=9)
    sent_text(run_alert(session, search, cross))

    search.full_monitoring = True
    session.commit()
    ordinary = add_snapshot(session, search, "google_flights", 110.0, hours_ago=6)
    sent_text(run_alert(session, search, ordinary))

    snap = add_snapshot(session, search, "ryanair", 82.0, hours_ago=0)
    run_alert(session, search, snap).send_message.assert_not_awaited()
    assert session.query(AlertSent).count() == 2


def test_legacy_alert_without_cross_source_eligibility_does_not_suppress(session):
    # AlertSent legacy (alert_type NULL) per G94: le righe senza tipo
    # registrato non fissano il livello anti-spam cross-source.
    search = make_search(session, MonitorType.AUTO_WEEKEND)
    add_snapshot(session, search, "ryanair", 80.0, hours_ago=15)
    add_snapshot(session, search, "ryanair", 100.0, hours_ago=12)
    legacy = add_snapshot(session, search, "google_flights", 94.0, hours_ago=9)
    session.add(AlertSent(search_id=search.id, price_snapshot_id=legacy.id))
    session.commit()
    add_snapshot(session, search, "ryanair", 130.0, hours_ago=6)
    snap = add_snapshot(session, search, "google_flights", 100.0, hours_ago=0)
    text = sent_text(run_alert(session, search, snap))
    assert "Cambio fonte" in text
    assert session.query(AlertSent).count() == 2


def test_alert_type_recorded_at_send_time(session):
    search = make_search(session)
    add_snapshot(session, search, "ryanair", 100.0, hours_ago=6)
    drop = add_snapshot(session, search, "ryanair", 90.0, hours_ago=3)
    sent_text(run_alert(session, search, drop))
    cross = add_snapshot(session, search, "serpapi", 70.0, hours_ago=0)
    sent_text(run_alert(session, search, cross))
    types = [a.alert_type for a in session.query(AlertSent).order_by(AlertSent.id)]
    assert types == [ALERT_TYPE_ORDINARY, ALERT_TYPE_CROSS_SOURCE]


def test_ordinary_rise_does_not_suppress_later_cross_source_alert(session):
    # Caso CodeRabbit: Ryanair 70 -> Google 120 -> Ryanair 80 (rincaro
    # ordinario manuale) -> Google 110 -> Ryanair 82. Il rincaro ordinario
    # a 80 non deve fissare il livello cross-source e sopprimere l'alert
    # cross-source a 82 (-25% rispetto all'ultima rilevazione Google).
    search = make_search(session, MonitorType.MANUAL)
    add_snapshot(session, search, "ryanair", 70.0, hours_ago=12)
    add_snapshot(session, search, "google_flights", 120.0, hours_ago=9)
    rise = add_snapshot(session, search, "ryanair", 80.0, hours_ago=6)
    text = sent_text(run_alert(session, search, rise))
    assert "Rincaro" in text
    add_snapshot(session, search, "google_flights", 110.0, hours_ago=3)
    snap = add_snapshot(session, search, "ryanair", 82.0, hours_ago=0)
    text = sent_text(run_alert(session, search, snap))
    assert "Cambio fonte" in text
    types = [a.alert_type for a in session.query(AlertSent).order_by(AlertSent.id)]
    assert types == [ALERT_TYPE_ORDINARY, ALERT_TYPE_CROSS_SOURCE]


def test_late_committed_earlier_row_does_not_lose_cross_source_level(session):
    # Caso CodeRabbit: una riga con scraped_at precedente committata in
    # ritardo non deve alterare il livello anti-spam registrato.
    search = make_search(session, MonitorType.AUTO_WEEKEND)
    add_snapshot(session, search, "ryanair", 100.0, hours_ago=12)
    cross = add_snapshot(session, search, "google_flights", 80.0, hours_ago=9)
    sent_text(run_alert(session, search, cross))
    # Scrittura tardiva con timestamp precedente all'alert cross-source.
    add_snapshot(session, search, "ryanair", 90.0, hours_ago=10)
    add_snapshot(session, search, "ryanair", 110.0, hours_ago=6)
    snap = add_snapshot(session, search, "google_flights", 82.0, hours_ago=0)
    run_alert(session, search, snap).send_message.assert_not_awaited()
    assert session.query(AlertSent).count() == 1


def test_legacy_null_alert_type_does_not_suppress_cross_source(session):
    # Anche una riga legacy che sembrerebbe cross-source (Google 75 dopo
    # Ryanair 100) non fissa il livello: alert_type NULL, percorso ignoto.
    search = make_search(session, MonitorType.AUTO_WEEKEND)
    add_snapshot(session, search, "ryanair", 100.0, hours_ago=12)
    legacy = add_snapshot(session, search, "google_flights", 75.0, hours_ago=9)
    session.add(AlertSent(search_id=search.id, price_snapshot_id=legacy.id))
    session.commit()
    add_snapshot(session, search, "ryanair", 100.0, hours_ago=6)
    snap = add_snapshot(session, search, "google_flights", 75.0, hours_ago=0)
    text = sent_text(run_alert(session, search, snap))
    assert "Cambio fonte" in text
    assert session.query(AlertSent).count() == 2


def test_init_db_adds_alert_type_column_to_existing_table(tmp_path, monkeypatch):
    # Tabella alert_sent preesistente senza alert_type (schema produzione):
    # init_db aggiunge la colonna in modo idempotente, righe preservate.
    engine = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
    with engine.begin() as connection:
        connection.execute(text(
            "CREATE TABLE alert_sent ("
            "id INTEGER PRIMARY KEY, search_id INTEGER NOT NULL, "
            "price_snapshot_id INTEGER NOT NULL, sent_at DATETIME)"
        ))
        connection.execute(text(
            "INSERT INTO alert_sent (id, search_id, price_snapshot_id) "
            "VALUES (1, 1, 1)"
        ))
    monkeypatch.setattr(db, "engine", engine)
    db.init_db()
    db.init_db()  # idempotente: seconda chiamata senza errori
    columns = {c["name"] for c in inspect(engine).get_columns("alert_sent")}
    assert "alert_type" in columns
    with engine.connect() as connection:
        row = connection.execute(
            text("SELECT alert_type FROM alert_sent WHERE id = 1")
        ).one()
    assert row[0] is None


class _FakeResult:
    def __init__(self, value):
        self._value = value

    def scalar(self):
        return self._value


class _FakeConnection:
    """Connessione PostgreSQL simulata per il lock advisory."""

    def __init__(self, try_results, unlock_result=True, unlock_raises=False):
        self._try_results = list(try_results)
        self._unlock_result = unlock_result
        self._unlock_raises = unlock_raises
        self.statements = []
        self.closed = False
        self.invalidated = False
        self.commits = 0

    def execute(self, statement, params=None):
        sql = str(statement)
        self.statements.append((sql, params))
        if "pg_try_advisory_lock" in sql:
            return _FakeResult(self._try_results.pop(0))
        if "pg_advisory_unlock" in sql and self._unlock_raises:
            raise RuntimeError("unlock fallito")
        if "pg_advisory_unlock" in sql:
            return _FakeResult(self._unlock_result)
        return _FakeResult(True)

    def commit(self):
        self.commits += 1

    def invalidate(self):
        self.invalidated = True

    def close(self):
        self.closed = True


class _FakeBind:
    def __init__(self, dialect_name, connection=None):
        self.dialect = type("Dialect", (), {"name": dialect_name})()
        self._connection = connection

    def connect(self):
        return self._connection


class _FakeSession:
    def __init__(self, bind):
        self._bind = bind

    def get_bind(self):
        return self._bind


def test_search_alert_lock_waits_until_free_and_unlocks(monkeypatch):
    # Lock occupato da un altro processo per due tentativi, poi libero:
    # la valutazione aspetta (polling) e alla fine rilascia il lock.
    monkeypatch.setattr(alerts, "_ALERT_LOCK_POLL_SECONDS", 0)
    connection = _FakeConnection(try_results=[False, False, True])
    fake_session = _FakeSession(_FakeBind("postgresql", connection))

    async def scenario():
        async with alerts._search_alert_lock(fake_session, search_id=42):
            pass

    asyncio.run(scenario())
    sqls = [sql for sql, _ in connection.statements]
    assert sqls.count("SELECT pg_try_advisory_lock(:namespace, :search_id)") == 3
    assert sqls[-1] == "SELECT pg_advisory_unlock(:namespace, :search_id)"
    assert all(params == {"namespace": alerts._ALERT_LOCK_NAMESPACE,
                          "search_id": 42}
               for _, params in connection.statements)
    assert connection.closed


def test_search_alert_lock_unlocks_on_exception(monkeypatch):
    # Invio fallito dentro il lock: unlock garantito, connessione chiusa,
    # nessun livello anti-spam consumato (nessun AlertSent registrato).
    monkeypatch.setattr(alerts, "_ALERT_LOCK_POLL_SECONDS", 0)
    connection = _FakeConnection(try_results=[True])
    fake_session = _FakeSession(_FakeBind("postgresql", connection))

    async def scenario():
        async with alerts._search_alert_lock(fake_session, search_id=7):
            raise RuntimeError("invio fallito")

    with pytest.raises(RuntimeError):
        asyncio.run(scenario())
    assert connection.statements[-1][0] == \
        "SELECT pg_advisory_unlock(:namespace, :search_id)"
    assert connection.closed


def test_search_alert_lock_noop_outside_postgresql():
    # SQLite (test): no-op dichiarato, nessuna connessione aperta.
    fake_session = _FakeSession(_FakeBind("sqlite", connection=None))

    async def scenario():
        async with alerts._search_alert_lock(fake_session, search_id=1):
            return "ok"

    assert asyncio.run(scenario()) == "ok"


def test_search_alert_lock_invalidates_connection_when_unlock_fails(monkeypatch):
    # Unlock che ritorna False: la connessione non deve tornare nel pool
    # con il lock attivo.
    monkeypatch.setattr(alerts, "_ALERT_LOCK_POLL_SECONDS", 0)
    connection = _FakeConnection(try_results=[True], unlock_result=False)
    fake_session = _FakeSession(_FakeBind("postgresql", connection))

    async def scenario():
        async with alerts._search_alert_lock(fake_session, search_id=3):
            pass

    asyncio.run(scenario())
    assert connection.invalidated
    assert connection.closed


def test_search_alert_lock_invalidates_connection_when_unlock_raises(monkeypatch):
    monkeypatch.setattr(alerts, "_ALERT_LOCK_POLL_SECONDS", 0)
    connection = _FakeConnection(try_results=[True], unlock_raises=True)
    fake_session = _FakeSession(_FakeBind("postgresql", connection))

    async def scenario():
        async with alerts._search_alert_lock(fake_session, search_id=3):
            pass

    with pytest.raises(RuntimeError, match="unlock fallito"):
        asyncio.run(scenario())
    assert connection.invalidated
    assert connection.closed
