"""Test Fase 4: analisi storica, /statistiche, menu comandi Telegram.

Tutto simulato, nessuna rete: DB SQLite temporaneo, bot mockato.
"""
import asyncio
import os
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from telegram.error import TimedOut
from telegram.ext import CommandHandler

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
import bot as bot_module  # noqa: E402
import history  # noqa: E402
import main  # noqa: E402
from history import Convenience, classify, route_statistics, search_history  # noqa: E402
from models import Base, MonitoredSearch, MonitorType, PriceSnapshot  # noqa: E402

BASE_TIME = datetime(2026, 12, 19, 12, 0, 0)


@pytest.fixture()
def session(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'history.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as s:
        yield s


def make_search(session, origin="PSA", destination="CAG",
                departure=datetime(2027, 2, 6), flight_key=None):
    search = MonitoredSearch(
        origin=origin, destination=destination,
        departure_date=departure,
        return_date=departure + timedelta(days=1),
        monitor_type=MonitorType.MANUAL, telegram_topic_id=13,
        full_monitoring=True, flight_key=flight_key,
    )
    session.add(search)
    session.commit()
    return search


def add_snapshot(session, search, source, price, hours_ago):
    snap = PriceSnapshot(
        search_id=search.id, source=source, price_eur=price,
        days_before_departure=50,
        scraped_at=BASE_TIME - timedelta(hours=hours_ago),
    )
    session.add(snap)
    session.commit()
    return snap


def seed_history(session, search, prices, source="ryanair"):
    """Rilevazioni precedenti, dalla piu' vecchia alla piu' recente."""
    for index, price in enumerate(prices):
        add_snapshot(session, search, source, price,
                     hours_ago=len(prices) - index)


# ---------------------------------------------------------- classificazione ----

class TestClassify:
    def test_new_low_is_convenient(self):
        distance, verdict = classify(45.0, 50.0)
        assert distance == pytest.approx(-10.0)
        assert verdict is Convenience.CONVENIENT

    def test_exactly_plus_10_is_convenient(self):
        distance, verdict = classify(55.0, 50.0)
        assert distance == pytest.approx(10.0)
        assert verdict is Convenience.CONVENIENT

    def test_between_10_and_25_is_normal(self):
        _, verdict = classify(60.0, 50.0)
        assert verdict is Convenience.NORMAL

    def test_exactly_plus_25_is_normal(self):
        _, verdict = classify(62.5, 50.0)
        assert verdict is Convenience.NORMAL

    def test_above_25_is_expensive(self):
        _, verdict = classify(70.0, 50.0)
        assert verdict is Convenience.EXPENSIVE


# ---------------------------------------------------------- storico ricerca ----

class TestSearchHistory:
    def test_insufficient_below_five_samples(self, session):
        search = make_search(session)
        seed_history(session, search, [50.0, 55.0, 60.0, 52.0])
        snap = add_snapshot(session, search, "ryanair", 48.0, hours_ago=0)
        result = search_history(session, search, snap)
        assert result.sample_count == 4
        assert result.convenience is Convenience.INSUFFICIENT
        assert result.min_price is None

    def test_minimum_distance_and_verdict(self, session):
        search = make_search(session)
        seed_history(session, search, [60.0, 55.0, 50.0, 58.0, 62.0])
        snap = add_snapshot(session, search, "ryanair", 54.0, hours_ago=0)
        result = search_history(session, search, snap)
        assert result.sample_count == 5
        assert result.min_price == 50.0
        assert result.distance_pct == pytest.approx(8.0)
        assert result.convenience is Convenience.CONVENIENT
        assert not result.is_new_low

    def test_new_low_declared(self, session):
        search = make_search(session)
        seed_history(session, search, [60.0, 55.0, 50.0, 58.0, 62.0])
        snap = add_snapshot(session, search, "ryanair", 45.0, hours_ago=0)
        result = search_history(session, search, snap)
        assert result.is_new_low
        assert result.convenience is Convenience.CONVENIENT

    def test_other_source_does_not_count(self, session):
        search = make_search(session)
        seed_history(session, search, [30.0] * 6, source="google_flights")
        seed_history(session, search, [60.0, 55.0, 50.0, 58.0, 62.0])
        snap = add_snapshot(session, search, "ryanair", 54.0, hours_ago=0)
        result = search_history(session, search, snap)
        assert result.sample_count == 5
        assert result.min_price == 50.0  # non i 30 euro dell'altra fonte

    def test_later_snapshot_does_not_enter_minimum(self, session):
        search = make_search(session)
        seed_history(session, search, [60.0, 55.0, 50.0, 58.0, 62.0])
        snap = add_snapshot(session, search, "ryanair", 54.0, hours_ago=0)
        add_snapshot(session, search, "ryanair", 20.0, hours_ago=-1)
        result = search_history(session, search, snap)
        assert result.min_price == 50.0


# ---------------------------------------------------------- riga negli alert ----

def run_alert(session, search, snap):
    bot = AsyncMock()
    asyncio.run(alerts.maybe_send_alert(session, bot, search, snap))
    return bot


class TestAlertHistoryNote:
    def test_history_line_when_reliable(self, session):
        search = make_search(session)
        seed_history(session, search, [100.0, 95.0, 90.0, 98.0, 92.0])
        snap = add_snapshot(session, search, "ryanair", 85.0, hours_ago=0)
        text = run_alert(session, search, snap).send_message.await_args.kwargs["text"]
        assert "Storico questa ricerca (Ryanair, 5 rilevazioni)" in text
        assert "minimo 90€" in text
        assert "conveniente" in text
        assert "nuovo minimo per questa ricerca" in text

    def test_expensive_verdict_in_alert(self, session):
        search = make_search(session)
        seed_history(session, search, [50.0, 52.0, 55.0, 51.0, 53.0])
        # Rincaro manuale sopra l'obiettivo: alert ordinario + storico.
        add_snapshot(session, search, "ryanair", 60.0, hours_ago=1)
        snap = add_snapshot(session, search, "ryanair", 70.0, hours_ago=0)
        text = run_alert(session, search, snap).send_message.await_args.kwargs["text"]
        assert "Rincaro" in text
        assert "minimo 50€" in text
        assert "caro" in text

    def test_no_history_line_when_insufficient(self, session):
        search = make_search(session)
        add_snapshot(session, search, "ryanair", 100.0, hours_ago=3)
        snap = add_snapshot(session, search, "ryanair", 90.0, hours_ago=0)
        text = run_alert(session, search, snap).send_message.await_args.kwargs["text"]
        assert "Storico questa ricerca" not in text


# ---------------------------------------------------------- statistiche ----

class TestRouteStatistics:
    def _seed_two_months(self, session):
        feb = make_search(session, departure=datetime(2027, 2, 6))
        seed_history(session, feb, [40.0, 45.0, 50.0])
        aug = make_search(session, departure=datetime(2027, 8, 7))
        seed_history(session, aug, [90.0, 100.0, 110.0])
        return feb, aug

    def test_min_avg_and_months(self, session):
        self._seed_two_months(session)
        stats = route_statistics(session, origin="PSA", destination="CAG")
        assert len(stats) == 1
        item = stats[0]
        assert item.sample_count == 6
        assert item.min_price == 40.0
        assert item.avg_price == pytest.approx(72.5)
        assert item.sufficient
        assert item.cheapest_month.label == "febbraio 2027"
        assert item.cheapest_month.sample_count == 3
        assert item.priciest_month.label == "agosto 2027"

    def test_sources_kept_separate(self, session):
        search = make_search(session)
        seed_history(session, search, [50.0] * 5, source="ryanair")
        seed_history(session, search, [30.0] * 5, source="google_flights")
        stats = route_statistics(session)
        assert {(s.origin, s.source) for s in stats} == {
            ("PSA", "ryanair"), ("PSA", "google_flights")}

    def test_filter_by_search(self, session):
        feb, _ = self._seed_two_months(session)
        stats = route_statistics(session, search_id=feb.id)
        assert len(stats) == 1
        assert stats[0].sample_count == 3
        assert not stats[0].sufficient

    def test_no_data_no_stats(self, session):
        assert route_statistics(session) == []


def _update_and_context(args):
    update = SimpleNamespace(
        message=SimpleNamespace(reply_text=AsyncMock()),
        effective_chat=SimpleNamespace(id=1),
    )
    return update, SimpleNamespace(args=args)


class TestStatisticheCommand:
    @pytest.fixture(autouse=True)
    def _bind_session(self, session, monkeypatch):
        monkeypatch.setattr(bot_module, "SessionLocal", lambda: session)

    def _run(self, args):
        update, context = _update_and_context(args)
        asyncio.run(bot_module.statistiche(update, context))
        return update.message.reply_text.await_args.args[0]

    def test_all_routes(self, session):
        search = make_search(session, departure=datetime(2027, 2, 6))
        seed_history(session, search, [40.0, 45.0, 50.0, 42.0, 48.0])
        text = self._run([])
        assert "PSA → CAG · Ryanair" in text
        assert "5 rilevazioni, minimo 40€" in text
        assert "febbraio 2027" in text

    def test_insufficient_declared(self, session):
        search = make_search(session)
        seed_history(session, search, [40.0, 45.0])
        text = self._run(["PSA", "CAG"])
        assert "Storico ancora insufficiente" in text

    def test_by_flight_key(self, session):
        search = make_search(session, flight_key="PSACAG0001")
        seed_history(session, search, [40.0, 45.0, 50.0, 42.0, 48.0])
        text = self._run(["PSACAG0001"])
        assert "Statistiche storiche PSACAG0001" in text

    def test_by_flight_key_with_more_than_four_digits(self, session):
        # build_flight_key usa {id:04d}: sopra 9999 la chiave ha 5+ cifre
        # (es. PSACAG10000) e deve restare accettata come argomento.
        search = make_search(session, flight_key="PSACAG10000")
        seed_history(session, search, [40.0, 45.0, 50.0, 42.0, 48.0])
        text = self._run(["PSACAG10000"])
        assert "Statistiche storiche PSACAG10000" in text

    def test_unknown_key(self, session):
        text = self._run(["PSACAG9999"])
        assert "Nessun volo trovato" in text

    def test_no_data(self, session):
        text = self._run(["PSA", "CAG"])
        assert "Nessuna rilevazione storica" in text

    def test_usage_on_bad_args(self, session):
        text = self._run(["una", "parola", "di", "troppo"])
        assert text.startswith("Uso:")


# ---------------------------------------------------------- menu comandi ----

class TestCommandMenu:
    @pytest.fixture(autouse=True)
    def _no_proxy_env(self, monkeypatch):
        # Costruire l'Application crea i client HTTP: le variabili proxy
        # dell'ambiente di sviluppo non devono influenzare il test.
        for name in ("http_proxy", "https_proxy", "all_proxy", "no_proxy",
                     "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
            monkeypatch.delenv(name, raising=False)

    def test_bot_commands_cover_every_handler(self):
        application = bot_module.build_application()
        handled = set()
        for handlers in application.handlers.values():
            for handler in handlers:
                if isinstance(handler, CommandHandler):
                    handled.update(handler.commands)
        menu = {name for name, _ in bot_module.BOT_COMMANDS}
        assert handled == menu
        assert menu == {"monitora", "cerca", "elenco", "elimina",
                        "modifica", "automatiche", "soglie",
                        "statistiche", "stato"}

    def test_descriptions_in_italian_and_present(self):
        for name, description in bot_module.BOT_COMMANDS:
            assert name.islower() and name.isalpha()
            assert len(description) > 10

    def test_register_bot_commands_sends_full_menu(self):
        application = MagicMock()
        application.bot.set_my_commands = AsyncMock()
        asyncio.run(bot_module.register_bot_commands(application))
        sent = application.bot.set_my_commands.await_args.args[0]
        assert sent == list(bot_module.BOT_COMMANDS)

    def test_post_init_is_register_bot_commands(self):
        application = bot_module.build_application()
        assert application.post_init is bot_module.register_bot_commands


class TestStartupRegistersMenu:
    def _application(self, post_init_side_effect=None):
        application = MagicMock()
        application.initialize = AsyncMock()
        application.post_init = AsyncMock(side_effect=post_init_side_effect)
        return application

    def test_manual_startup_calls_post_init(self):
        # La sequenza manuale non chiama post_init da sola: deve farlo
        # _initialize_telegram_with_retry, altrimenti il menu "/" resta
        # quello vecchio (bug segnalato da Alexander).
        application = self._application()
        asyncio.run(main._initialize_telegram_with_retry(
            application, sleep=AsyncMock()))
        application.initialize.assert_awaited_once()
        application.post_init.assert_awaited_once_with(application)

    def test_transient_post_init_failure_retries(self):
        application = self._application([TimedOut(), None])
        sleeps = []

        async def fake_sleep(delay):
            sleeps.append(delay)

        asyncio.run(main._initialize_telegram_with_retry(
            application, sleep=fake_sleep))
        assert application.post_init.await_count == 2
        assert sleeps == [2.0]

    def test_no_post_init_is_fine(self):
        application = self._application()
        application.post_init = None
        asyncio.run(main._initialize_telegram_with_retry(
            application, sleep=AsyncMock()))
        application.initialize.assert_awaited_once()
