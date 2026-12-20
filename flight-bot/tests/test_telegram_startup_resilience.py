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
    application.post_init = AsyncMock()
    application.start = AsyncMock()
    application.stop = AsyncMock()
    application.shutdown = AsyncMock()
    application.updater.start_polling = AsyncMock()
    application.updater.stop = AsyncMock()
    application.updater.running = False
    application._initialized = True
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
            with pytest.raises(expected) as excinfo:
                asyncio.run(main.main())
        return shutdown_runner, excinfo

    def test_cleanup_runs_when_initialize_never_succeeds(self):
        application = _application(TimedOut())
        sched = MagicMock()

        shutdown_runner, _ = self._run_main(application, sched, expected=TimedOut)

        # Mai avviati: niente stop di polling/application...
        application.updater.stop.assert_not_awaited()
        application.stop.assert_not_awaited()
        # ...ma shutdown application, scheduler e scrape runner si'.
        application.shutdown.assert_awaited_once()
        sched.shutdown.assert_called_once()
        shutdown_runner.assert_called_once()

    def test_cleanup_runs_when_start_fails_after_initialize(self):
        application = _application()
        start_error = RuntimeError("start fallito")
        application.start = AsyncMock(side_effect=start_error)
        sched = MagicMock()

        shutdown_runner, excinfo = self._run_main(application, sched, expected=RuntimeError)
        assert excinfo.value is start_error

        application.updater.stop.assert_not_awaited()
        application.stop.assert_not_awaited()  # start non riuscito: non e' running
        application.shutdown.assert_awaited_once()
        sched.shutdown.assert_called_once()
        shutdown_runner.assert_called_once()

    def test_cleanup_runs_when_polling_fails_after_start(self):
        application = _application()
        polling_error = RuntimeError("polling fallito")
        application.updater.start_polling = AsyncMock(side_effect=polling_error)
        sched = MagicMock()

        shutdown_runner, excinfo = self._run_main(application, sched, expected=RuntimeError)
        assert excinfo.value is polling_error

        application.updater.stop.assert_not_awaited()  # polling mai partito
        application.stop.assert_awaited_once()        # application era running
        application.shutdown.assert_awaited_once()
        sched.shutdown.assert_called_once()
        shutdown_runner.assert_called_once()

    def test_one_cleanup_failure_does_not_skip_the_rest(self):
        token_error = InvalidToken("token rifiutato")
        application = _application(token_error)
        application.shutdown = AsyncMock(side_effect=RuntimeError("shutdown fallito"))
        sched = MagicMock()

        # L'errore di avvio resta quello propagato anche se il cleanup
        # fallisce: non viene mascherato dal RuntimeError di shutdown.
        shutdown_runner, excinfo = self._run_main(application, sched, expected=InvalidToken)
        assert excinfo.value is token_error

        sched.shutdown.assert_called_once()
        shutdown_runner.assert_called_once()


    def test_cleanup_stops_updater_left_running_by_interrupted_polling(self):
        # start_polling interrotto (es. cancellazione) puo' lasciare
        # updater.running True senza che polling_started venga impostato:
        # il cleanup deve fermare l'updater comunque, altrimenti
        # application.shutdown solleva "Updater is still running".
        application = _application()
        polling_error = RuntimeError("polling interrotto")

        async def interrupted_polling():
            application.updater.running = True
            raise polling_error

        application.updater.start_polling = AsyncMock(side_effect=interrupted_polling)
        sched = MagicMock()

        shutdown_runner, excinfo = self._run_main(application, sched, expected=RuntimeError)
        assert excinfo.value is polling_error

        application.updater.stop.assert_awaited_once()
        application.stop.assert_awaited_once()
        application.shutdown.assert_awaited_once()
        shutdown_runner.assert_called_once()

    def test_cancellation_during_cleanup_does_not_skip_remaining_steps(self):
        # SIGINT mentre il cleanup attende application.stop: gli altri
        # passi (shutdown, scrape runner) devono comunque eseguirsi e la
        # cancellazione deve propagarsi alla fine.
        application = _application()
        application.updater.start_polling = AsyncMock(
            side_effect=RuntimeError("polling fallito"))
        application.stop = AsyncMock(side_effect=asyncio.CancelledError())
        sched = MagicMock()

        shutdown_runner, _ = self._run_main(
            application, sched, expected=asyncio.CancelledError)

        application.shutdown.assert_awaited_once()
        sched.shutdown.assert_called_once()
        shutdown_runner.assert_called_once()

    def test_shutdown_closes_request_clients_when_initialize_failed(self):
        # initialize fallita in get_me: application non inizializzata e
        # application.shutdown() ritorna subito senza chiudere i client
        # HTTP delle request del bot: vanno chiusi direttamente.
        application = _application()
        application._initialized = False
        application.bot._initialized = False
        requests = [MagicMock(), MagicMock()]
        for request in requests:
            request.shutdown = AsyncMock()
        application.bot._request = requests

        asyncio.run(main._shutdown_application(application))

        application.shutdown.assert_awaited_once()
        for request in requests:
            request.shutdown.assert_awaited_once()


    def test_shutdown_closes_second_request_client_if_first_fails(self):
        application = _application()
        application._initialized = False
        application.bot._initialized = False
        first, second = MagicMock(), MagicMock()
        first.shutdown = AsyncMock(side_effect=RuntimeError("chiusura fallita"))
        second.shutdown = AsyncMock()
        application.bot._request = [first, second]

        with pytest.raises(RuntimeError, match="chiusura fallita"):
            asyncio.run(main._shutdown_application(application))

        second.shutdown.assert_awaited_once()
