import asyncio
import logging

from telegram.error import NetworkError

from db import init_db
from scheduler import start_scheduler, discover_new_weekends, deactivate_expired_searches
from bot import build_application
from scrape_runner import shutdown_scrape_runner
from logging_setup import configure_logging

configure_logging()
logger = logging.getLogger(__name__)

# Resilienza avvio Telegram: al boot del Raspberry la rete puo' non essere
# ancora pronta e get_me (dentro application.initialize) va in timeout.
# Riproviamo SOLO gli errori transitori di rete, con backoff esponenziale:
# 5 tentativi, attese 2/4/8/16s tra l'uno e l'altro. Errori di
# autenticazione/configurazione (es. InvalidToken) non vengono riprovati:
# falliscono subito, cosi' systemd segnala il problema invece di mascherarlo.
TELEGRAM_INIT_MAX_ATTEMPTS = 5
TELEGRAM_INIT_BACKOFF_BASE_SECONDS = 2.0
TELEGRAM_INIT_BACKOFF_MAX_SECONDS = 30.0


def _is_transient_startup_error(exc: BaseException) -> bool:
    # NetworkError include TimedOut. InvalidToken e gli altri TelegramError
    # di configurazione NON sono NetworkError: niente retry per loro.
    return isinstance(exc, (NetworkError, ConnectionError, TimeoutError))


async def _initialize_telegram_with_retry(application, sleep=None):
    if sleep is None:
        sleep = asyncio.sleep
    """application.initialize() con retry limitato sugli errori transitori.

    Rilancia l'ultimo errore se i tentativi si esauriscono, e subito
    (senza retry) per gli errori non transitori. Nei log va solo il tipo
    di errore, mai il messaggio: alcuni messaggi Telegram possono
    contenere il token.
    """
    delay = TELEGRAM_INIT_BACKOFF_BASE_SECONDS
    for attempt in range(1, TELEGRAM_INIT_MAX_ATTEMPTS + 1):
        try:
            await application.initialize()
        except Exception as exc:
            if not _is_transient_startup_error(exc):
                logger.error(
                    "Avvio Telegram fallito (errore non transitorio %s, nessun retry)",
                    type(exc).__name__)
                raise
            if attempt == TELEGRAM_INIT_MAX_ATTEMPTS:
                logger.error(
                    "Avvio Telegram fallito dopo %d tentativi (ultimo errore %s)",
                    attempt, type(exc).__name__)
                raise
            logger.warning(
                "Inizializzazione Telegram fallita (tentativo %d/%d, %s): riprovo tra %.0fs",
                attempt, TELEGRAM_INIT_MAX_ATTEMPTS, type(exc).__name__, delay)
            await sleep(delay)
            delay = min(delay * 2, TELEGRAM_INIT_BACKOFF_MAX_SECONDS)
        else:
            if attempt > 1:
                logger.info("Telegram inizializzato al tentativo %d", attempt)
            return


async def _cleanup(scheduler, application, polling_started, application_started):
    """Arresto ordinato anche con inizializzazione parziale.

    Ordine: prima lo scheduler (non partono piu' ricerche), poi Telegram,
    per ultimo lo scrape runner. Ogni passo e' isolato: se uno solleva, gli
    altri vengono comunque eseguiti e il primo errore viene rilanciato alla
    fine, non nascosto.
    """
    first_error = None
    if scheduler is not None:
        try:
            scheduler.shutdown()
        except Exception as exc:
            logger.warning("Cleanup scheduler.shutdown fallito (%s), continuo",
                           type(exc).__name__)
            first_error = exc
    steps = []
    if application is not None and polling_started:
        steps.append(("updater.stop", application.updater.stop()))
    if application is not None and application_started:
        steps.append(("application.stop", application.stop()))
    if application is not None:
        # Sicuro anche se initialize() non e' mai riuscita: PTB ritorna
        # subito se l'application non risulta inizializzata.
        steps.append(("application.shutdown", application.shutdown()))
    for name, coro in steps:
        try:
            await coro
        except Exception as exc:
            logger.warning("Cleanup %s fallito (%s), continuo", name, type(exc).__name__)
            if first_error is None:
                first_error = exc
    # Per ultimo, e anche se un arresto sopra solleva. Le chiamate ancora in
    # coda vengono annullate; quella in corso termina da sola (al massimo il
    # timeout HTTP) e l'interprete la attende all'uscita.
    shutdown_scrape_runner()
    if first_error is not None:
        raise first_error


async def main():
    scheduler = None
    application = None
    polling_started = False
    application_started = False
    try:
        init_db()
        discover_new_weekends()  # popola subito i weekend, non aspettare il cron delle 03:00
        deactivate_expired_searches()

        scheduler = start_scheduler()

        application = build_application()
        await _initialize_telegram_with_retry(application)
        await application.start()
        application_started = True
        await application.updater.start_polling()
        polling_started = True
        logger.info("Flight Bot operativo: polling Telegram avviato")

        await asyncio.Event().wait()  # tiene vivo il processo
    finally:
        await _cleanup(scheduler, application, polling_started, application_started)


if __name__ == "__main__":
    asyncio.run(main())
