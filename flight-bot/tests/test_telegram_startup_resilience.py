"""
Resilienza avvio Telegram (main.py): retry con backoff solo per errori
transitori di rete durante application.initialize(), nessun retry per
errori di autenticazione/configurazione, cleanup completo anche con
inizializzazione parziale. Tutto simulato, nessuna rete.
"""
import asyncio
import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telegram.error import InvalidToken, NetworkError, TimedOut

for _name, _value in {
    "TELEGRAM_BOT_TOKEN": "test-token-not-real",
    "TELEGRAM_CHAT_ID": "1",
    "TOPIC_PSA_CAG": "11",
    "TOPIC_CAG_PSA": "12",
    "TOPIC_MANUAL": "13",
    "DATABASE_URL": "sqlite://",
}.items():
    os.environ.setdefault(_name, _value)

import main  # noqa: E402


def _application(initialize_side_effect=None):
    application = MagicMock()
    application.initialize = AsyncMock(side_effect=initialize_side_effect)
    application.start = AsyncMock()
    application.stop = AsyncMock()
    application.shutdown = AsyncMock()
    application.updater.start_polling = AsyncMock()
    application.updater.stop = AsyncMock()
    return application


class TestInitializeWithRetry:

    def test_timeout_then_success_retries_with_backoff(self):
        application = _application([TimedOut(), TimedOut(), None])
        sleeps = []

        async def fake_sleep(delay):
            sleeps.append(delay)

        asyncio.run(main._initialize_telegram_with_retry(application, sleep=fake_sleep))

        assert application.initialize.await_count == 3
        assert sleeps == [2.0, 4.0]

    def test_persistent_timeout_exhausts_attempts_and_raises(self):
        application = _application(TimedOut())
        sleeps = []

        async def fake_sleep(delay):
            sleeps.append(delay)

        with pytest.raises(TimedOut):
            asyncio.run(main._initialize_telegram_with_retry(application, sleep=fake_sleep))

        assert application.initialize.await_count == main.TELEGRAM_INIT_MAX_ATTEMPTS
        assert sleeps == [2.0, 4.0, 8.0, 16.0]

    def test_network_error_is_transient(self):
        application = _application([NetworkError("rete giu'"), None])

        asyncio.run(main._initialize_telegram_with_retry(
            application, sleep=AsyncMock()))

        assert application.initialize.await_count == 2

    def test_invalid_token_is_not_retried(self):
        application = _application(InvalidToken("token rifiutato"))
        sleep = AsyncMock()

        with pytest.raises(InvalidToken):
            asyncio.run(main._initialize_telegram_with_retry(application, sleep=sleep))

        assert application.initialize.await_count == 1
        sleep.assert_not_awaited()

    def test_unexpected_error_is_not_retried(self):
        application = _application(RuntimeError("bug"))
        sleep = AsyncMock()

        with pytest.raises(RuntimeError):
            asyncio.run(main._initialize_telegram_with_retry(application, sleep=sleep))

        assert application.initialize.await_count == 1
        sleep.assert_not_awaited()


class TestMainCleanupOnPartialStartup:

    def _run_main(self, application, sched, expected=RuntimeError):
        with patch.object(main, "init_db"), \
             patch.object(main, "discover_new_weekends"), \
             patch.object(main, "deactivate_expired_searches"), \
             patch.object(main, "start_scheduler", return_value=sched), \
             patch.object(main, "build_application", return_value=application), \
             patch.object(main, "shutdown_scrape_runner") as shutdown_runner, \
             patch.object(main.asyncio, "sleep", new=AsyncMock()):
            with pytest.raises(expected):
                asyncio.run(main.main())
        return shutdown_runner

    def test_cleanup_runs_when_initialize_never_succeeds(self):
        application = _application(TimedOut())
        sched = MagicMock()

        shutdown_runner = self._run_main(application, sched, expected=(TimedOut, InvalidToken, RuntimeError))

        # Mai avviati: niente stop di polling/application...
        application.updater.stop.assert_not_awaited()
        application.stop.assert_not_awaited()
        # ...ma shutdown application, scheduler e scrape runner si'.
        application.shutdown.assert_awaited_once()
        sched.shutdown.assert_called_once()
        shutdown_runner.assert_called_once()

    def test_cleanup_runs_when_start_fails_after_initialize(self):
        application = _application()
        application.start = AsyncMock(side_effect=RuntimeError("start fallito"))
        sched = MagicMock()

        shutdown_runner = self._run_main(application, sched, expected=(TimedOut, InvalidToken, RuntimeError))

        application.updater.stop.assert_not_awaited()
        application.stop.assert_not_awaited()  # start non riuscito: non e' running
        application.shutdown.assert_awaited_once()
        sched.shutdown.assert_called_once()
        shutdown_runner.assert_called_once()

    def test_cleanup_runs_when_polling_fails_after_start(self):
        application = _application()
        application.updater.start_polling = AsyncMock(
            side_effect=RuntimeError("polling fallito"))
        sched = MagicMock()

        shutdown_runner = self._run_main(application, sched, expected=(TimedOut, InvalidToken, RuntimeError))

        application.updater.stop.assert_not_awaited()  # polling mai partito
        application.stop.assert_awaited_once()        # application era running
        application.shutdown.assert_awaited_once()
        sched.shutdown.assert_called_once()
        shutdown_runner.assert_called_once()

    def test_one_cleanup_failure_does_not_skip_the_rest(self):
        application = _application(InvalidToken("token rifiutato"))
        application.shutdown = AsyncMock(side_effect=RuntimeError("shutdown fallito"))
        sched = MagicMock()

        shutdown_runner = self._run_main(application, sched, expected=(TimedOut, InvalidToken, RuntimeError))

        sched.shutdown.assert_called_once()
        shutdown_runner.assert_called_once()
