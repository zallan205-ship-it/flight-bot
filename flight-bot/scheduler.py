"""
Scheduler principale (APScheduler). Tre job:

1. discover_new_weekends (giornaliero): allinea i MonitoredSearch automatici
   (weekend a Pisa e a Cagliari, giorni/fasce configurabili da /automatiche,
   vedi auto_routes.py) all'orizzonte di tracking e pota il registro
   esiti check_event oltre la retention di 90 giorni.
   Questo è anche il punto in cui, appena una compagnia "rilascia" un volo per
   una nuova data (cioè appena Google Flights/eDreams iniziano a restituire un
   prezzo invece di "nessun volo trovato"), la ricerca passa da assente a
   monitorata: non serve un job separato, basta creare comunque la riga
   MonitoredSearch e lasciare che il primo scrape la trovi "vuota" finché il
   volo non è ancora pubblicato, poi valorizzata appena esce.
2. run_scraping_cycle (ogni SCRAPE_INTERVAL_MINUTES_*): per ogni ricerca attiva,
   interroga entrambi gli scraper, salva gli snapshot, valuta gli alert
   di prezzo e, a fine ciclo, lo stato di salute dei provider
   (notifiche guasto/ripristino/blocco/quota, provider_health.py).
3. weekly_recalibration (settimanale): richiama calibration.recalibrate.
"""
import asyncio
import logging
import random
from datetime import datetime, timedelta, timezone

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from telegram import Bot

from config import (
    AUTO_ROUTES, SERPAPI_MONTHLY_LIMIT, WEEKENDS_HORIZON_TO_TRACK,
    SCRAPE_FIRST_CYCLE_DELAY_MINUTES,
    SCRAPE_INTERVAL_MINUTES_AUTO,
    TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID,
)
from auto_routes import config_sync_guard, load_config, sync_auto_searches
from db import SessionLocal
from models import (MonitoredSearch, PriceSnapshot, MonitorType,
                    SerpApiManualAttempt)
from scrape_runner import run_scrape
from scrapers.google_flights import scrape_price as scrape_google, ScraperError
from scrapers.ryanair import scrape_price as scrape_ryanair
from scrapers.serpapi import scrape_price as scrape_serpapi
from alerts import maybe_send_alert
from calibration import recalibrate, _find_red_period
from diagnostics import diagnostic_context, emit, emit_exception, new_id
import check_events
import health
import provider_health
import quota_manager

logger = logging.getLogger("flight_bot.scheduler")


def discover_new_weekends():
    """Allinea le ricerche automatiche alla configurazione su DB.

    Crea le combinazioni mancanti (weekend a Pisa + weekend a Cagliari,
    52 settimane), riusa quelle esistenti con stessi giorni di calendario
    (storico e alert intatti) e disattiva le automatiche future non piu'
    in configurazione, promosse escluse. Vedi auto_routes.sync_auto_searches.
    """
    session = SessionLocal()
    try:
        # Stessa serializzazione di /automatiche: config caricata e commit
        # dentro la guardia, cosi' una modifica concorrente non viene
        # sovrascritta da una configurazione caricata prima.
        with config_sync_guard():
            stats = sync_auto_searches(
                session,
                load_config(session),
                WEEKENDS_HORIZON_TO_TRACK,
                {(route["origin"], route["destination"]): route["topic_id"]
                 for route in AUTO_ROUTES},
                red_period_finder=_find_red_period,
            )
            session.commit()
        # Retention registro esiti controlli (90 giorni, PR2 salute):
        # stesso job giornaliero delle 03:00, quindi anche all'avvio.
        # Best-effort isolato: un prune fallito non deve far fallire
        # la sincronizzazione delle ricerche automatiche.
        try:
            pruned = check_events.prune_check_events(session)
            session.commit()
            if pruned:
                logger.info(
                    "Registro esiti controlli: rimossi %d eventi oltre "
                    "la retention di %d giorni",
                    pruned, check_events.RETENTION_DAYS)
        except Exception:
            session.rollback()
            logger.exception(
                "Prune registro esiti controlli fallito: riprovo al "
                "prossimo job giornaliero")
        logger.info(
            "discover_new_weekends: sincronizzazione completata "
            "(create %d, riusate %d, disattivate %d)",
            stats["created"], stats["reused"], stats["deactivated"])
    finally:
        session.close()


# --- Retry degli errori tecnici TEMPORANEI dello scraper ----------------------------
# La decisione "questo errore va ritentato?" e' una policy applicativa: sta qui, non
# nello scraper (che si limita a sollevare ScraperError).
#
# I retry sono per CICLO, non per ricerca: il ciclo controlla TUTTE le ricerche, poi
# ritenta -- tutte insieme -- SOLO quelle fallite con un errore temporaneo, dopo una
# sola attesa. Un'interruzione generalizzata costa quindi al piu' due attese per ciclo
# (~60 s + ~180 s), non due attese per ogni ricerca (con 104 ricerche: ore).

# Attesa prima del 1° e del 2° passaggio di retry: al massimo 2 retry per ciclo.
SCRAPE_RETRY_BASE_DELAYS_SECONDS = (60, 180)
SCRAPE_RETRY_MAX_DELAY_SECONDS = 180     # tetto, jitter compreso
SCRAPE_RETRY_JITTER = 0.20               # ±20% sull'attesa base

# Fallimenti consecutivi PER RICERCA (chiave: MonitoredSearch.id). Un fallimento e'
# DEFINITIVO: la ricerca non e' riuscita in un ciclo nemmeno dopo i retry. Tre tentativi
# nello stesso ciclo valgono 1 fallimento. Si azzera con qualsiasi risposta valida, anche
# "nessun volo". Solo in memoria, per scelta: si azzera al riavvio del processo.
_consecutive_failures: dict[int, int] = {}

# /stato legge i contatori da qui (copia): senza registrazione direbbe
# "non noto" invece di spacciare uno zero per salute verificata.
health.register_failure_counts_provider(lambda: dict(_consecutive_failures))

# I contatori per ricerca restano SOLO per la visibilita' in /stato
# (ricerche croniche): dal 2026-12-31 (PR3 salute bot) non generano
# piu' l'alert amministrativo generico, sostituito dalle notifiche
# guasto/ripristino per provider (provider_health.py, valutate a
# fine ciclo dagli eventi check_event).


def _is_retryable(error: ScraperError) -> bool:
    """
    True solo per errori tecnici verosimilmente TEMPORANEI: timeout, HTTP 429, HTTP 5xx.
    Tutto il resto NON si ritenta: HTTP 403 e altri 4xx, FlightsNotFound (risposta di
    errore di Google), errori del parser, errori strutturali del consenso, errori di
    connessione/DNS non di timeout, errori senza informazioni.

    Usa solo gli attributi strutturati di ScraperError (`timed_out`, `status_code`):
    non guarda il testo del messaggio ne' i dettagli della libreria HTTP.

    Eccezione: gli errori SerpApi non si ritentano MAI (429/quota inclusi):
    ogni retry consumerebbe altra quota del piano gratuito e violerebbe
    il limite di 1 controllo al giorno per monitoraggio manuale.
    """
    if getattr(error, "source", None) == "serpapi":
        return False
    if error.timed_out:
        return True
    status = error.status_code
    return status is not None and (status == 429 or 500 <= status <= 599)


def _retry_delay(retry_index: int) -> float:
    """Attesa (secondi) prima del passaggio di retry `retry_index` (0 = primo): base ±jitter, con tetto."""
    base = SCRAPE_RETRY_BASE_DELAYS_SECONDS[retry_index]
    jittered = base * random.uniform(1 - SCRAPE_RETRY_JITTER, 1 + SCRAPE_RETRY_JITTER)
    return min(SCRAPE_RETRY_MAX_DELAY_SECONDS, jittered)


async def _sleep(seconds: float) -> None:
    """Attesa NON bloccante (cede l'event loop al bot). Punto unico da mockare nei test."""
    await asyncio.sleep(seconds)


def _record_failure(search_id: int) -> int:
    """Registra un fallimento DEFINITIVO della ricerca; ritorna il conteggio consecutivo."""
    _consecutive_failures[search_id] = _consecutive_failures.get(search_id, 0) + 1
    return _consecutive_failures[search_id]


def _record_success(search_id: int) -> None:
    """La ricerca e' tornata a rispondere (anche con 'nessun volo'): azzera il conteggio."""
    _consecutive_failures.pop(search_id, None)


def _forget_stale_failures(current_ids: set[int]) -> None:
    """Dimentica i contatori delle ricerche che non vengono piu' controllate (scadute, disattivate)."""
    for search_id in list(_consecutive_failures):
        if search_id not in current_ids:
            del _consecutive_failures[search_id]


async def _send_provider_notification(bot: Bot, source: str,
                                      text: str) -> bool:
    """Invia una notifica salute provider (best effort).

    Ritorna True se inviata. Un errore nell'invio non interrompe il
    ciclo: la notifica resta in attesa su DB e si ritenta al ciclo
    successivo, senza duplicare la transizione. Nessun
    message_thread_id: nei gruppi con topic il messaggio va nel
    topic generale, come il vecchio alert amministrativo.
    """
    try:
        await bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=text)
    except Exception:
        logger.exception(
            "Invio notifica salute provider fallito (source=%s): "
            "resta in attesa e riprovo al prossimo ciclo", source)
        return False
    return True


def _evaluate_provider_health_sync(cycle_id: str):
    """Valutazione salute provider su sessione propria (thread worker)."""
    session = SessionLocal()
    try:
        # Un solo istante locale per conteggio e marcatori quota:
        # a cavallo di mese non devono descrivere mesi diversi.
        now_local = datetime.now()
        quota_used = quota_manager.usage_from_session(
            session, now=now_local)["month"]
        return provider_health.evaluate(
            session, cycle_id=cycle_id, quota_used_month=quota_used,
            quota_month_limit=SERPAPI_MONTHLY_LIMIT,
            now_local=now_local)
    finally:
        session.close()


def _mark_provider_notification_sent_sync(source: str, text: str) -> bool:
    session = SessionLocal()
    try:
        return provider_health.mark_notification_sent(
            session, source, text)
    finally:
        session.close()


async def _update_provider_health(bot: Bot, cycle_id: str) -> None:
    """A fine ciclo: valuta lo stato provider e invia le notifiche.

    Valutazione e marcatura su DB fuori dall'event loop con sessioni
    proprie; l'invio Telegram avviene senza connessioni trattenute
    (lo stato e la coda sono gia' committati). Un fallimento della
    valutazione non rompe il ciclo: si logga e si riprova al ciclo
    successivo, i puntatori non sono avanzati.
    """
    try:
        notifications = await asyncio.to_thread(
            _evaluate_provider_health_sync, cycle_id)
    except Exception:
        logger.exception(
            "Valutazione salute provider fallita: ciclo completato, "
            "riprovo al prossimo ciclo")
        return
    deferred: set[str] = set()
    for source, text in notifications:
        if source in deferred:
            continue  # ordine per provider: niente sorpassi
        if not await _send_provider_notification(bot, source, text):
            deferred.add(source)
            continue
        try:
            await asyncio.to_thread(
                _mark_provider_notification_sent_sync, source, text)
        except Exception:
            deferred.add(source)
            logger.exception(
                "Marcatura notifica salute provider inviata fallita "
                "(source=%s): potrebbe ripetersi al prossimo ciclo",
                source)


def _release_connection(session) -> None:
    """
    Chiude la transazione aperta, cosi' la connessione torna al pool PRIMA di un'operazione
    lenta (scraping bloccante, attesa dei retry, notifiche provider). Senza
    modifiche pendenti e' un commit "a vuoto" (con expire_on_commit=False gli oggetti
    caricati restano utilizzabili); senza transazione in corso non acquisisce nulla.
    """
    session.commit()


def _recover_session(session) -> None:
    """
    Dopo un errore nel salvataggio di UNA ricerca: se la transazione e' stata invalidata
    (es. commit fallito) serve un rollback, altrimenti ogni operazione successiva solleva
    PendingRollbackError e fa fallire a cascata tutte le ricerche seguenti. Se la sessione
    e' ancora attiva (es. errore di Telegram dopo il commit) non si tocca nulla: un rollback
    farebbe scadere gli oggetti e li costringerebbe a rileggere dal DB.
    """
    try:
        if not session.is_active:
            session.rollback()
    except Exception:
        logger.exception("Rollback della sessione dopo un errore di salvataggio fallito")


def _scrape_serpapi_recorded(*args, **kwargs):
    return check_events.recorded_attempt(
        "serpapi", scrape_serpapi, *args, **kwargs)


def _scrape_and_flush_events(use_serpapi, *args, **kwargs):
    """Tentativo provider + flush registro, tutto nel thread worker.

    La flush sta qui e non nel chiamante async (review PR #25): se
    _run_pass viene cancellato mentre il provider e' in corso, il
    worker termina comunque e registra l'esito raccolto.
    """
    try:
        func = _scrape_serpapi_recorded if use_serpapi else _scrape_with_fallback
        return func(*args, **kwargs)
    finally:
        check_events.flush_current_events(SessionLocal)


def _scrape_with_fallback(origin, destination, departure_date, return_date, **kwargs):
    """Ryanair diretta prima (calendario mensile, poche richieste); se la
    tratta/data non e' venduta da Ryanair o la fonte fallisce, Google Flights.
    L'errore Ryanair non viene mascherato: viene loggato e solo allora si
    prova la fonte generale.

    Caso speciale (decisione Alexander 2026-12-20, fix B): Ryanair risponde
    validamente "nessuna tariffa nelle fasce" (None) e il fallback Google e'
    bloccato dal consenso (consent_required, cooldown incluso). Non e' un
    fallimento tecnico della ricerca: la fonte primaria ha risposto, la
    secondaria e' nota come bloccata. Si registra l'evento diagnostico e si
    ritorna None ("nessun volo"), cosi' il contatore dei fallimenti
    consecutivi non cresce e nessun fallimento tecnico viene contato
    per la ricerca (lo stato bloccato Google e' valutato a parte da
    provider_health.py). Errori veri
    (timeout, HTTP, parse, transport, anche di Google, o errore tecnico
    Ryanair seguito da consenso Google) restano ScraperError e contano come
    fallimenti tecnici.
    """
    ryanair_no_fare = False
    try:
        result = check_events.recorded_attempt(
            "ryanair", scrape_ryanair,
            origin, destination, departure_date, return_date, **kwargs)
        ryanair_no_fare = result is None
    except ScraperError:
        logger.warning("Fonte Ryanair non disponibile per %s->%s, provo Google Flights",
                       origin, destination, exc_info=True)
        result = None
    if result is not None:
        return result
    try:
        return check_events.recorded_attempt(
            "google_flights", scrape_google,
            origin, destination, departure_date, return_date, **kwargs)
    except ScraperError as error:
        if ryanair_no_fare and (error.consent_required
                                or error.kind == "consent_required"):
            emit("no_fare_source_blocked", stage="scrape")
            logger.info(
                "Nessuna tariffa Ryanair nelle fasce per %s->%s (partenza %s, "
                "ritorno %s) e Google Flights bloccato da consenso: non e' "
                "un fallimento tecnico, nessun prezzo aggiornato",
                origin, destination, departure_date, return_date)
            return None
        raise


def _is_psa_cag(origin: str, destination: str) -> bool:
    return {origin, destination} == {"PSA", "CAG"}


def _uses_serpapi(search: MonitoredSearch) -> bool:
    """Selezione fonte decisa da Alexander (2026-12-18).

    - Weekend automatici PSA<->CAG: Ryanair -> Google, MAI SerpApi.
    - Monitoraggi manuali PSA<->CAG: Ryanair -> Google come gli
      automatici (SerpApi su questa tratta solo da /cerca).
    - Monitoraggi manuali altre tratte: SerpApi, max 1 controllo/giorno.
    """
    return (search.monitor_type == MonitorType.MANUAL
            and not _is_psa_cag(search.origin, search.destination))


# Ultimo claim giornaliero per ricerca: (istante claim, valore precedente).
# Serve a rilasciare lo slot se SerpApi non invia nessuna richiesta
# (chiave assente, tetto quota, DB quota irraggiungibile): in quel caso
# il controllo di oggi non e' avvenuto e va riprovato piu' tardi.
_serpapi_claims: dict[int, tuple[datetime, datetime | None]] = {}


def _claim_serpapi_daily_attempt(search_id: int,
                                 now: datetime | None = None) -> bool:
    """True se il controllo SerpApi di oggi puo' partire (e lo registra).

    Stato persistente su DB: conta i tentativi inviati, anche falliti,
    e sopravvive ai riavvii. Giorno = giorno solare locale. Il claim e'
    un UPDATE condizionato (o INSERT se la riga manca): due claim
    concorrenti non possono entrambi vincere lo slot di oggi.
    """
    now = now or datetime.now()
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    session = SessionLocal()
    try:
        attempt = session.query(SerpApiManualAttempt).filter_by(
            search_id=search_id).first()
        previous = attempt.last_attempt_at if attempt is not None else None
        if previous is not None and previous >= day_start:
            return False
        if attempt is None:
            from sqlalchemy.exc import IntegrityError
            try:
                with session.begin_nested():
                    session.add(SerpApiManualAttempt(
                        search_id=search_id, last_attempt_at=now))
                    session.flush()
            except IntegrityError:
                return False  # creato da un altro claim concorrente
        else:
            updated = (
                session.query(SerpApiManualAttempt)
                .filter(
                    SerpApiManualAttempt.search_id == search_id,
                    SerpApiManualAttempt.last_attempt_at < day_start,
                )
                .update({SerpApiManualAttempt.last_attempt_at: now},
                        synchronize_session=False)
            )
            if not updated:
                session.rollback()
                return False
        session.commit()
        _serpapi_claims[search_id] = (now, previous)
        return True
    finally:
        session.close()


def _release_serpapi_daily_attempt(search_id: int) -> None:
    """Rilascia lo slot di oggi: nessuna richiesta SerpApi e' partita.

    Ripristina il valore precedente al claim (o cancella la riga se il
    claim l'aveva creata), solo se la riga porta ancora il nostro claim.
    """
    claim = _serpapi_claims.pop(search_id, None)
    if claim is None:
        return
    claimed_at, previous = claim
    session = SessionLocal()
    try:
        attempt = session.query(SerpApiManualAttempt).filter_by(
            search_id=search_id).first()
        if attempt is None or attempt.last_attempt_at != claimed_at:
            return
        if previous is None:
            session.delete(attempt)
        else:
            attempt.last_attempt_at = previous
        session.commit()
    finally:
        session.close()


def _search_fingerprint(search: MonitoredSearch) -> tuple:
    """Identita' dei filtri con cui una richiesta viene lanciata.

    Se /automatiche cambia fasce (o disattiva) la ricerca mentre lo
    scraper e' in volo, il risultato appartiene alla vecchia fascia e
    va scartato: _store_result confronta questa impronta con lo stato
    committato prima di salvare/alertare. Lo stesso vale per
    /elimina e /modifica (date, fasce, baseline) sui manuali/promossi.
    """
    fields = (
        "active", "origin", "destination", "departure_date", "return_date",
        "monitor_type", "earliest_departure_hour", "latest_departure_hour",
        "earliest_return_hour", "latest_return_hour",
        "earliest_departure_minute", "latest_departure_minute",
        "earliest_return_minute", "latest_return_minute",
        "alert_baseline_reset_at",
        # Promozione/de-promozione e revisione ciclo di vita: un
        # risultato partito prima di elimina/de-promozione/riattiva
        # va scartato anche se la configurazione torna identica
        # (review CodeRabbit PR #21).
        "full_monitoring", "lifecycle_revision",
    )
    return tuple(getattr(search, field, None) for field in fields)


def _refresh_search(session, search: MonitoredSearch) -> None:
    """Rilegge la ricerca dal DB (expire_on_commit=False la lascerebbe
    con le fasce vecchie dopo una modifica /automatiche concorrente)."""
    try:
        session.expire(search)
    except Exception:
        pass


async def _scrape_search(session, search: MonitoredSearch):
    """
    UNA chiamata allo scraper per la ricerca (puo' sollevare ScraperError).

    Nel thread dello scraper passano SOLO la funzione e valori semplici (stringhe, date,
    numeri): la lettura degli attributi della ricerca e il rilascio della connessione DB
    avvengono prima, sul thread dell'event loop.
    """
    # Fasce orarie salvate sulla ricerca: per le automatiche sono quelle
    # della configurazione /automatiche (a precisione di minuto, copiate
    # in fase di sincronizzazione), per le manuali da /cerca quelle orarie
    # attorno al volo scelto. Le automatiche considerano solo voli diretti.
    earliest_departure_hour = search.earliest_departure_hour
    latest_departure_hour = search.latest_departure_hour
    earliest_return_hour = search.earliest_return_hour
    latest_return_hour = search.latest_return_hour
    earliest_departure_minute = getattr(search, "earliest_departure_minute", None)
    latest_departure_minute = getattr(search, "latest_departure_minute", None)
    earliest_return_minute = getattr(search, "earliest_return_minute", None)
    latest_return_minute = getattr(search, "latest_return_minute", None)
    direct_only = search.monitor_type == MonitorType.AUTO_WEEKEND

    # Legge ORA i dati della ricerca (potrebbe servire una rilettura dal DB se l'oggetto e'
    # scaduto) e SUBITO DOPO rilascia la connessione: la chiamata che segue e' sincrona e
    # puo' durare decine di secondi, non deve tenere occupata una connessione DB.
    origin, destination = search.origin, search.destination
    departure_date, return_date = search.departure_date, search.return_date
    use_serpapi = _uses_serpapi(search)
    _release_connection(session)

    # La chiamata e' sincrona e bloccante (rete): fuori dall'event loop, una alla volta.
    return await run_scrape(
        _scrape_and_flush_events, use_serpapi,
        origin, destination,
        departure_date, return_date,
        earliest_departure_hour=earliest_departure_hour,
        latest_departure_hour=latest_departure_hour,
        earliest_return_hour=earliest_return_hour,
        latest_return_hour=latest_return_hour,
        earliest_departure_minute=earliest_departure_minute,
        latest_departure_minute=latest_departure_minute,
        earliest_return_minute=earliest_return_minute,
        latest_return_minute=latest_return_minute,
        direct_only=direct_only,
    )


async def _store_result(session, bot: Bot, search: MonitoredSearch, result,
                        expected_fingerprint=None) -> None:
    """Risposta valida: salva lo snapshot e invia l'eventuale alert di prezzo.

    Se nel frattempo /automatiche ha cambiato fasce o disattivato la
    ricerca, il risultato e' di una fascia superata: si scarta senza
    snapshot ne' alert (lo storico gia' salvato resta).
    """
    if expected_fingerprint is not None:
        _refresh_search(session, search)
        if _search_fingerprint(search) != expected_fingerprint:
            logger.info(
                "Risultato scartato per search_id=%s: fasce cambiate o "
                "ricerca disattivata durante lo scraping", search.id)
            return
    if result is None:
        # Volo non ancora "rilasciato" dalla compagnia, o nessun risultato
        # nella fascia oraria richiesta.
        return

    snapshot = PriceSnapshot(
        search_id=search.id,
        source=result.source,
        price_eur=result.price_eur,
        # Per giorno di calendario: le date di andata sono a mezzanotte,
        # un volo di oggi e' a 0 giorni, non -1.
        days_before_departure=(
            search.departure_date.date() - datetime.now().date()).days,
        departure_time=result.departure_time,
        return_time=result.return_time,
        # Metadati immutabili: statistiche/baseline/calibrazione
        # attribuiscono lo snapshot a queste date/periodo anche se
        # /modifica sposta poi il monitoraggio (Major PR #21).
        search_departure_date=search.departure_date,
        search_return_date=search.return_date,
        search_red_period_name=getattr(search, "red_period_name", None),
    )
    session.add(snapshot)
    session.commit()

    await maybe_send_alert(session, bot, search, snapshot)


def _log_definitive_failure(search: MonitoredSearch, error: ScraperError) -> None:
    """Fallimento DEFINITIVO del controllo: dettaglio completo nei log e +1 al contatore."""
    logger.error(
        "Errore tecnico dello scraper per search_id=%s (%s, %s -> %s, "
        "partenza %s, ritorno %s)",
        search.id, search.flight_key, search.origin, search.destination,
        search.departure_date, search.return_date,
        exc_info=error,     # traceback con la causa originale
    )
    _record_failure(search.id)



async def _persist_check_events(events) -> None:
    """Scrive gli esiti raccolti nel registro, best-effort fuori dal loop.

    Sessione propria creata nel thread worker (mai la sessione
    condivisa dello scheduler, che resta all'event loop): una
    scrittura lenta del registro non deve bloccare Telegram e le
    altre coroutine (review PR #25). Un fallimento del registro
    (loggato da check_events.persist_events) non cambia scraping,
    snapshot o alert.
    """
    if not events:
        return
    collected = list(events)

    def _write():
        session = SessionLocal()
        try:
            check_events.persist_events(session, collected)
        finally:
            session.close()

    try:
        await asyncio.to_thread(_write)
    except Exception:
        logger.exception(
            "Scrittura registro esiti controlli fallita: scraping e "
            "alert proseguono senza registro per questo tentativo")

async def _run_pass(session, bot: Bot, searches: list[MonitoredSearch], *, cycle_id=None,
                    correlation_ids=None, attempt=1):
    """
    Un passaggio: UNA chiamata allo scraper per ciascuna ricerca. Isola gli errori:
    una ricerca che fallisce non ferma le altre.
      - risposta valida (anche "nessun volo"): azzera il contatore, salva e avvisa;
      - ScraperError NON ritentabile: fallimento definitivo subito;
      - ScraperError ritentabile: non ancora un fallimento, ritorna (ricerca, errore);
      - qualunque altra eccezione: bug, si logga e si salta (non conta, non si ritenta).
    Anche il salvataggio/alert di UNA ricerca e' isolato: un errore li' (DB, Telegram) si
    logga con la ricerca interessata e non interrompe le altre ne' i retry in corso.
    """
    retryable: list[tuple[MonitoredSearch, ScraperError]] = []
    for search in searches:
        context = diagnostic_context(
            operation="scheduled_search", cycle_id=cycle_id,
            correlation_id=(correlation_ids or {}).get(search.id),
            search_id=search.id, attempt=attempt,
        )
        # Collector registro esiti: il contextvar viaggia nel thread
        # scraper con la copia di contesto del runner; gli eventi
        # raccolti si scrivono best-effort a fine tentativo, fuori
        # dall'event loop con sessione worker propria.
        events_collector = check_events.collector(
            operation=check_events.OPERATION_SCHEDULED,
            search_id=search.id, cycle_id=cycle_id)
        with context, events_collector as collected_events:
            try:
                # Riletta ora: /automatiche puo' averla disattivata (o
                # cambiato fascia) dopo la selezione delle attive a
                # inizio ciclo. Una ricerca disattivata non va
                # controllata (e non deve consumare lo slot SerpApi).
                _refresh_search(session, search)
                if getattr(search, "active", True) is False:
                    logger.info(
                        "Ricerca search_id=%s disattivata: salto il "
                        "controllo", search.id)
                    continue
                if _uses_serpapi(search):
                    try:
                        claimed = _claim_serpapi_daily_attempt(search.id)
                    except Exception:
                        # Claim fallito (DB): isola il fallimento a questa
                        # ricerca, le altre proseguono nel ciclo.
                        logger.exception(
                            "Claim giornaliero SerpApi fallito per "
                            "search_id=%s: salto questo controllo",
                            search.id)
                        continue
                    if not claimed:
                        # Gia' controllata oggi via SerpApi: salto senza
                        # errore e senza azzerare la serie di fallimenti
                        # (non e' un controllo).
                        logger.info(
                            "Monitoraggio manuale %s gia' controllato oggi "
                            "via SerpApi: salto", search.flight_key)
                        continue
                fingerprint = _search_fingerprint(search)
                result = await _scrape_search(session, search)
            except ScraperError as error:
                if getattr(error, "requests_sent", None) == 0:
                    # Nessuna richiesta SerpApi partita (config/quota/DB
                    # quota): lo slot giornaliero non e' consumato.
                    try:
                        _release_serpapi_daily_attempt(search.id)
                    except Exception:
                        logger.exception(
                            "Rilascio slot giornaliero SerpApi fallito per "
                            "search_id=%s", search.id)
                # Errore tecnico dello scraper: NON e' "nessun volo". Nessuno snapshot e
                # nessun alert di prezzo per questa ricerca.
                if _is_retryable(error):
                    retryable.append((search, error))
                else:
                    _log_definitive_failure(search, error)
                # Registro esiti per ultimo: anche se la scrittura
                # fallisce (rollback, oggetti scaduti) non deve
                # impedire log, contatori e ricerche seguenti.
                await _persist_check_events(collected_events)
                continue
            except Exception as error:
                emit_exception("unexpected_scheduler_exception", error, stage="scrape")
                logger.exception("Scraping fallito per search_id=%s", search.id)
                await _persist_check_events(collected_events)
                continue

        _record_success(search.id)   # risposta valida (anche "nessun volo"): azzera la serie
        # Letti ORA, finche' l'oggetto e' caricato: dopo un commit fallito SQLAlchemy fa scadere
        # tutti gli oggetti e rileggerli su una sessione inattiva solleverebbe PendingRollbackError
        # proprio nel gestore che deve isolare l'errore.
        label = (search.id, search.flight_key, search.origin, search.destination)
        await _persist_check_events(collected_events)
        with diagnostic_context(
            operation="scheduled_search", cycle_id=cycle_id,
            correlation_id=(correlation_ids or {}).get(search.id),
            search_id=search.id, attempt=attempt,
        ):
            try:
                await _store_result(session, bot, search, result,
                                    expected_fingerprint=fingerprint)
            except Exception as error:
                emit_exception("unexpected_scheduler_exception", error, stage="store_or_alert")
                logger.exception(
                    "Salvataggio del risultato o alert di prezzo fallito per search_id=%s "
                    "(%s, %s -> %s)", *label,
                )
                _recover_session(session)
    return retryable


async def run_scraping_cycle():
    # Il marcatore di fine deve partire anche se la costruzione di
    # sessione/Bot fallisce prima del try interno: altrimenti /stato
    # mostrerebbe un ciclo "in corso" per sempre (review PR #24).
    health.mark_cycle_started()
    try:
        await _run_scraping_cycle_body()
    finally:
        health.mark_cycle_finished()


async def _run_scraping_cycle_body():
    cycle_id = new_id()
    correlation_ids = {}
    session = SessionLocal()
    bot = Bot(token=TELEGRAM_BOT_TOKEN)
    try:
        active_searches = session.query(MonitoredSearch).filter_by(active=True).all()
        # Chiude subito la transazione di lettura: la connessione torna al pool e non
        # resta "idle in transaction" durante lo scraping e le attese dei retry.
        # (expire_on_commit=False: gli oggetti caricati restano utilizzabili.)
        _release_connection(session)

        # Voli in giorni passati: da disattivare (pulizia periodica separata),
        # non si controllano. Confronto per giorno di calendario: le date di
        # andata sono a mezzanotte, quella di oggi va ancora controllata.
        today = datetime.now().date()
        to_check = [s for s in active_searches if s.departure_date.date() >= today]
        correlation_ids = {s.id: new_id() for s in to_check}
        searches_by_id = {s.id: s for s in to_check}      # ids letti ora, a oggetti ancora caricati
        _forget_stale_failures(set(searches_by_id))

        # Primo passaggio su TUTTE le ricerche, poi al massimo 2 passaggi di retry sulle
        # sole ricerche fallite con un errore temporaneo (mai su quelle riuscite).
        retryable = await _run_pass(session, bot, to_check, cycle_id=cycle_id,
                                     correlation_ids=correlation_ids, attempt=1)
        for retry_index in range(len(SCRAPE_RETRY_BASE_DELAYS_SECONDS)):
            if not retryable:
                break
            delay = _retry_delay(retry_index)
            logger.warning(
                "%d ricerche su %d con errore tecnico temporaneo: retry %d/%d tra %.0fs",
                len(retryable), len(to_check), retry_index + 1,
                len(SCRAPE_RETRY_BASE_DELAYS_SECONDS), delay,
            )
            _release_connection(session)          # nessuna transazione aperta durante l'attesa
            await _sleep(delay)
            retryable = await _run_pass(session, bot, [s for s, _ in retryable],
                                         cycle_id=cycle_id, correlation_ids=correlation_ids,
                                         attempt=retry_index + 2)

        # Retry esauriti: fallimento definitivo (+1 al contatore, una volta per ciclo).
        for search, error in retryable:
            _log_definitive_failure(search, error)

        # Notifiche salute provider a fine ciclo (sostituiscono
        # l'alert amministrativo generico): connessione rilasciata
        # prima, valutazione/invio senza trattenerla.
        _release_connection(session)
        await _update_provider_health(bot, cycle_id)
    finally:
        session.close()


def deactivate_expired_searches():
    """
    Disattiva (active=False) i monitoraggi il cui volo è ormai nel passato.
    Non li cancella dal DB: restano come storico utile per le baseline
    (baseline.py, calibration.py) anche dopo essere scaduti.
    """
    session = SessionLocal()
    try:
        # Per giorno di calendario: le date di andata sono a mezzanotte,
        # un volo di oggi non e' ancora scaduto.
        today_start = datetime.now().replace(
            hour=0, minute=0, second=0, microsecond=0)
        expired = session.query(MonitoredSearch).filter(
            MonitoredSearch.active == True,  # noqa: E712
            MonitoredSearch.departure_date < today_start,
        ).all()
        for search in expired:
            search.active = False
        session.commit()
        if expired:
            logger.info("Disattivati %d monitoraggi scaduti", len(expired))
    finally:
        session.close()


def weekly_recalibration():
    session = SessionLocal()
    try:
        recalibrate(session)
        logger.info("Ricalibrazione periodi rossi completata")
    finally:
        session.close()


def start_scheduler() -> AsyncIOScheduler:
    scheduler = AsyncIOScheduler()
    scheduler.add_job(discover_new_weekends, "cron", hour=3, minute=0)
    scheduler.add_job(deactivate_expired_searches, "cron", hour=3, minute=30)
    # Primo ciclo SCRAPE_FIRST_CYCLE_DELAY_MINUTES dopo l'avvio invece
    # che dopo l'intero intervallo: niente finestra cieca post-deploy
    # (decisione Alexander 2026-12-31). I cicli seguenti restano ogni
    # SCRAPE_INTERVAL_MINUTES_AUTO, ancorati a questo primo orario.
    first_cycle = datetime.now(timezone.utc) + timedelta(
        minutes=SCRAPE_FIRST_CYCLE_DELAY_MINUTES)
    job = scheduler.add_job(
        run_scraping_cycle, "interval",
        minutes=SCRAPE_INTERVAL_MINUTES_AUTO, next_run_time=first_cycle)
    health.register_scraping_job(job)
    scheduler.add_job(weekly_recalibration, "cron", day_of_week="mon", hour=4, minute=0)
    scheduler.start()
    return scheduler
