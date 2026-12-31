import asyncio
import logging

from telegram.error import NetworkError

from db import init_db
from scheduler import start_scheduler, discover_new_weekends, deactivate_expired_searches
from bot import build_application
from scrape_runner import shutdown_scrape_runner
from logging_setup import configure_logging
import health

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

    Include la chiamata esplicita a post_init (registrazione del menu
    comandi "/"): la sequenza manuale initialize/start/start_polling
    NON lo chiama — python-telegram-bot lo invoca solo da
    run_polling/run_webhook — e senza, il menu Telegram resta quello
    vecchio (bug segnalato da Alexander il 2026-12-19: suggeriti solo
    i vecchi comandi). initialize() e' idempotente in PTB, quindi un
    retry dopo un post_init fallito per rete non reinizializza nulla.

    Rilancia l'ultimo errore se i tentativi si esauriscono, e subito
    (senza retry) per gli errori non transitori. Nei log va solo il tipo
    di errore, mai il messaggio: alcuni messaggi Telegram possono
    contenere il token.
    """
    delay = TELEGRAM_INIT_BACKOFF_BASE_SECONDS
    for attempt in range(1, TELEGRAM_INIT_MAX_ATTEMPTS + 1):
        try:
            await application.initialize()
            if application.post_init is not None:
                await application.post_init(application)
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


async def _shutdown_application(application):
    """application.shutdown(), piu' chiusura client se init mai riuscita.

    Se initialize() fallisce in get_me, PTB lascia aperti i client HTTP
    delle request ma application.shutdown() ritorna subito perche'
    l'application non risulta inizializzata: chiudiamo allora le request
    del bot direttamente (attributi privati PTB 21.4, accesso protetto).
    """
    was_initialized = getattr(application, "_initialized", None)
    await application.shutdown()
    if was_initialized:
        return
    bot = getattr(application, "bot", None)
    if bot is None:
        return
    if getattr(bot, "_initialized", None):
        # Bot inizializzato ma application no (es. updater.initialize
        # fallita): bot.shutdown() chiude le request.
        await bot.shutdown()
        return
    # Ogni client chiuso indipendentemente: un errore o una cancellazione
    # sul primo non deve lasciare aperto il secondo.
    errors = []
    for request in getattr(bot, "_request", None) or ():
        try:
            await request.shutdown()
        except BaseException as exc:
            errors.append(exc)
    if errors:
        for exc in errors:
            if isinstance(exc, asyncio.CancelledError):
                raise exc
        raise errors[0]


async def _cleanup(scheduler, application, polling_started, application_started):
    """Arresto ordinato anche con inizializzazione parziale.

    Ordine: prima lo scheduler (non partono piu' ricerche), poi Telegram,
    per ultimo lo scrape runner. Ogni passo e' isolato: se uno solleva, gli
    altri vengono comunque eseguiti e il primo errore viene rilanciato alla
    fine, non nascosto. Anche una cancellazione (SIGINT) durante un passo
    non salta i passi restanti: viene conservata e rilanciata alla fine.
    Le coroutine dei passi vengono create solo quando il passo esegue,
    cosi' una cancellazione non lascia coroutine mai attese.
    """
    first_error = None
    cancellation = None

    def _record(exc):
        nonlocal first_error, cancellation
        if isinstance(exc, asyncio.CancelledError):
            if cancellation is None:
                cancellation = exc
        elif first_error is None:
            first_error = exc

    if scheduler is not None:
        try:
            scheduler.shutdown()
        except BaseException as exc:
            logger.warning("Cleanup scheduler.shutdown fallito (%s), continuo",
                           type(exc).__name__)
            _record(exc)
    steps = []
    # updater.running e' la verita': se start_polling() viene interrotto
    # da una cancellazione, l'updater puo' risultare running anche se
    # start_polling non e' mai ritornata (polling_started resta False).
    updater_running = bool(
        application is not None
        and getattr(getattr(application, "updater", None), "running", False))
    if application is not None and (polling_started or updater_running):
        steps.append(("updater.stop", lambda: application.updater.stop()))
    if application is not None and application_started:
        steps.append(("application.stop", lambda: application.stop()))
    if application is not None:
        steps.append(("application.shutdown",
                      lambda: _shutdown_application(application)))
    try:
        for name, make_coro in steps:
            try:
                await make_coro()
            except BaseException as exc:
                logger.warning("Cleanup %s fallito (%s), continuo",
                               name, type(exc).__name__)
                _record(exc)
    finally:
        # Per ultimo, e anche se un arresto sopra solleva o viene
        # cancellato. Le chiamate ancora in coda vengono annullate;
        # quella in corso termina da sola (al massimo il timeout HTTP)
        # e l'interprete la attende all'uscita.
        try:
            shutdown_scrape_runner()
        except BaseException as exc:
            logger.warning("Cleanup shutdown_scrape_runner fallito (%s)",
                           type(exc).__name__)
            _record(exc)
    if cancellation is not None:
        raise cancellation
    if first_error is not None:
        raise first_error


async def main():
    health.mark_process_started()
    scheduler = None
    application = None
    polling_started = False
    application_started = False
    primary_error = None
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
    except BaseException as exc:
        primary_error = exc
    try:
        await _cleanup(scheduler, application, polling_started, application_started)
    except BaseException as cleanup_error:
        if primary_error is None:
            raise
        if isinstance(cleanup_error, asyncio.CancelledError) and not isinstance(
                primary_error, asyncio.CancelledError):
            # SIGINT durante il cleanup: la cancellazione vince.
            raise
        if isinstance(primary_error, asyncio.CancelledError) and not isinstance(
                cleanup_error, asyncio.CancelledError):
            # Arresto normale (cancellazione) ma cleanup fallito: l'errore
            # di cleanup deve emergere, non sembrare un arresto pulito.
            raise
        # L'errore di avvio resta quello propagato: quello di cleanup e'
        # gia' stato loggato da _cleanup, non deve mascherare la causa.
        logger.warning("Cleanup fallito (%s) dopo errore di avvio (%s)",
                       type(cleanup_error).__name__,
                       type(primary_error).__name__)
    if primary_error is not None:
        raise primary_error


if __name__ == "__main__":
    asyncio.run(main())
