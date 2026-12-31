"""Registro persistente degli esiti dei controlli provider (PR2 salute bot).

Audit salute 2026-12-31: gli esiti dei controlli non erano persistiti da
nessuna parte, quindi "ultimo snapshot" veniva confuso con "ultimo
controllo riuscito" (un controllo senza tariffa, o con la fonte di
fallback bloccata dal consenso, non lascia snapshot). Qui ogni tentativo
di provider lascia una riga in `check_event`:

- outcome "price":   il provider ha risposto con un prezzo/opzioni;
- outcome "no_fare": il provider ha risposto validamente, nessuna
                     tariffa nelle fasce richieste;
- outcome "blocked": fonte nota come bloccata (consenso Google,
                     kind="consent_required"): non e' un errore tecnico;
- outcome "error":   errore tecnico (kind/status_code strutturati).

Una riga per TENTATIVO di provider, non per ricerca: l'errore Ryanair
mascherato dal fallback Google/SerpApi e il caso no-fare + consenso
bloccato diventano dati distinti invece di sparire nei log.

Raccolta: `collector()` apre un contesto (contextvar, come la
diagnostica esistente: il runner dello scraping copia il contesto nel
thread scraper, e la lista degli eventi e' condivisa col chiamante).
I wrapper in scheduler.py/bot.py registrano l'esito di ogni tentativo
con `record_attempt()`/`record_error()`; fuori da un collector la
registrazione e' un no-op (chiamate dirette agli scraper, test).
Il thread worker scrive gli eventi raccolti a fine tentativo con
`flush_current_events()` (cosi' sopravvivono alla cancellazione
del chiamante), in modo BEST-EFFORT isolato: se il registro
fallisce, scraping e alert proseguono e l'errore va nei log (mai
nascosto, mai bloccante).

Migrazione additive: tabella nuova creata da create_all in init_db,
nessuna tabella esistente alterata. Rollback = drop della tabella
`check_event` (il codice precedente non la conosce). Retention 90
giorni: `prune_check_events()` gira nel job giornaliero esistente
delle 03:00 (discover_new_weekends, quindi anche all'avvio).
"""
from __future__ import annotations

import contextvars
import logging
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from models import CheckEvent

logger = logging.getLogger("flight_bot.check_events")

# Esiti possibili di un tentativo di provider.
OUTCOME_PRICE = "price"
OUTCOME_NO_FARE = "no_fare"
OUTCOME_BLOCKED = "blocked"
OUTCOME_ERROR = "error"
OUTCOMES = (OUTCOME_PRICE, OUTCOME_NO_FARE, OUTCOME_BLOCKED, OUTCOME_ERROR)
# Esiti che contano come "controllo riuscito": la fonte ha risposto
# validamente, anche senza tariffa nelle fasce.
SUCCESS_OUTCOMES = (OUTCOME_PRICE, OUTCOME_NO_FARE)
# Esiti di fallimento: bloccato noto distinto da errore tecnico.
FAILURE_OUTCOMES = (OUTCOME_BLOCKED, OUTCOME_ERROR)

# Operazioni che generano tentativi: ciclo automatico dello scheduler
# oppure ricerca manuale /cerca (search_id NULL, nessun ciclo).
OPERATION_SCHEDULED = "scheduled"
OPERATION_MANUAL_CERCA = "manual_cerca"

RETENTION_DAYS = 90

# Deadline della scrittura su PostgreSQL (review PR #25): il flush gira
# sul worker scraper condiviso, quindi un lock sulla tabella non deve
# tenere in coda i controlli provider. SET LOCAL vale solo per la
# transazione del registro, che persist_events committa o rollbacka.
PERSIST_LOCK_TIMEOUT_MS = 2000
PERSIST_STATEMENT_TIMEOUT_MS = 5000


@dataclass
class CollectedEvent:
    """Un tentativo di provider raccolto, pronto da persistere."""

    checked_at: datetime  # UTC naive, come gli altri timestamp DB
    source: str
    operation: str
    search_id: int | None
    cycle_id: str | None
    outcome: str
    kind: str | None = None
    status_code: int | None = None


@dataclass
class _Collector:
    operation: str
    search_id: int | None
    cycle_id: str | None
    events: list[CollectedEvent]


_current: contextvars.ContextVar[_Collector | None] = contextvars.ContextVar(
    "flight_bot_check_event_collector", default=None)


@contextmanager
def collector(*, operation: str, search_id: int | None = None,
              cycle_id: str | None = None):
    """Raccoglie gli esiti dei tentativi provider dentro il blocco.

    Il contextvar viaggia nel thread scraper tramite la copia di
    contesto del runner (diagnostics.context_snapshot): la lista
    `events` e' lo stesso oggetto, quindi al ritorno il chiamante vede
    gli esiti registrati nel thread. Collector annidati: il piu'
    interno vince e al termine si ripristina il precedente.
    """
    state = _Collector(operation=operation, search_id=search_id,
                       cycle_id=cycle_id, events=[])
    token = _current.set(state)
    try:
        yield state.events
    finally:
        _current.reset(token)


def _clean_kind(kind) -> str | None:
    if not isinstance(kind, str) or not kind:
        return None
    return kind[:64]


def _clean_status(status_code) -> int | None:
    if type(status_code) is int and 100 <= status_code <= 599:
        return status_code
    return None


def record_attempt(source: str, outcome: str, *, kind: str | None = None,
                   status_code: int | None = None,
                   checked_at: datetime | None = None) -> None:
    """Registra l'esito di un tentativo nel collector corrente.

    No-op fuori da un collector. Non solleva mai: il registro non deve
    poter rompere lo scraping che sta osservando.
    """
    try:
        state = _current.get()
        if state is None or outcome not in OUTCOMES:
            return
        if not isinstance(source, str) or not source:
            return
        state.events.append(CollectedEvent(
            checked_at=checked_at or datetime.now(
                timezone.utc).replace(tzinfo=None),
            source=source[:32],
            operation=state.operation,
            search_id=state.search_id,
            cycle_id=state.cycle_id,
            outcome=outcome,
            kind=_clean_kind(kind),
            status_code=_clean_status(status_code),
        ))
    except Exception:
        logger.exception("Registrazione esito controllo fallita "
                         "(source=%s, outcome=%s)", source, outcome)


def record_result(source: str, result) -> None:
    """Esito di un tentativo riuscito: prezzo/opzioni o nessuna tariffa.

    `result` None o lista vuota = risposta valida senza tariffa nelle
    fasce (no_fare); qualunque altro valore = prezzo/opzioni (price).
    """
    if result is None or (isinstance(result, (list, tuple))
                          and not result):
        record_attempt(source, OUTCOME_NO_FARE)
    else:
        record_attempt(source, OUTCOME_PRICE)


def record_error(source: str, error: BaseException) -> None:
    """Esito di un tentativo fallito, da ScraperError o eccezione ignota.

    Consenso Google (consent_required) = blocked, distinto dall'errore
    tecnico. Per eccezioni non strutturate kind="unknown": il tentativo
    e' comunque avvenuto e va contato, senza inventare una causa.
    """
    kind = _clean_kind(getattr(error, "kind", None)) or "unknown"
    if getattr(error, "consent_required", False) \
            or kind == "consent_required":
        record_attempt(source, OUTCOME_BLOCKED, kind="consent_required",
                       status_code=getattr(error, "status_code", None))
    else:
        record_attempt(source, OUTCOME_ERROR, kind=kind,
                       status_code=getattr(error, "status_code", None))


def recorded_attempt(source: str, func, *args, classify=None, **kwargs):
    """Chiama un provider registrando l'esito nel collector corrente.

    Una riga check_event per tentativo; l'eccezione originale si
    propaga invariata (policy retry/fallback dei chiamanti immutate).
    Fuori da un collector la registrazione e' un no-op. `classify`
    (opzionale) trasforma il risultato ai soli fini della
    classificazione price/no_fare: /cerca lo usa per applicare la
    fascia oraria richiesta prima di decidere l'esito (review PR #25),
    cosi' un volo fuori fascia conta no_fare, non price.
    """
    try:
        result = func(*args, **kwargs)
    except Exception as error:
        record_error(source, error)
        raise
    record_result(source, classify(result) if classify else result)
    return result


def persist_events(session, events: list[CollectedEvent]) -> bool:
    """Scrive gli eventi raccolti, best-effort isolato. True se scritti.

    Precondizione: la sessione non ha modifiche pendenti estranee al
    registro (lo scheduler chiama dopo lo scraping e prima di salvare
    snapshot/alert; /cerca usa una sessione propria). Il salvataggio
    avviene in un savepoint: se l'inserimento fallisce, si torna al
    savepoint e la transazione del chiamante resta utilizzabile; se
    fallisce il commit, rollback completo. In ogni caso l'errore va
    nei log e NON si propaga: scraping e alert proseguono.
    """
    if not events:
        return True
    try:
        bind = session.get_bind()
        if getattr(getattr(bind, "dialect", None), "name", None) \
                == "postgresql":
            session.execute(text(
                f"SET LOCAL lock_timeout = "
                f"'{PERSIST_LOCK_TIMEOUT_MS}ms'"))
            session.execute(text(
                f"SET LOCAL statement_timeout = "
                f"'{PERSIST_STATEMENT_TIMEOUT_MS}ms'"))
        with session.begin_nested():
            session.add_all([
                CheckEvent(
                    checked_at=event.checked_at,
                    source=event.source,
                    operation=event.operation,
                    search_id=event.search_id,
                    cycle_id=event.cycle_id,
                    outcome=event.outcome,
                    kind=event.kind,
                    status_code=event.status_code,
                )
                for event in events
            ])
            session.flush()
        session.commit()
    except Exception:
        logger.exception(
            "Scrittura registro esiti controlli fallita (%d eventi): "
            "scraping e alert proseguono senza registro per questo "
            "tentativo", len(events))
        try:
            session.rollback()
        except Exception:
            logger.exception(
                "Rollback dopo fallimento scrittura registro esiti "
                "fallito a sua volta")
        return False
    return True


def flush_current_events(session_factory) -> bool:
    """Persiste gli eventi del collector corrente, best-effort.

    Chiamata dal thread worker subito dopo il tentativo provider
    (review PR #25): se la coroutine che attende viene cancellata
    mentre il provider e' in corso, il worker termina comunque e
    questa flush registra l'esito; un finally nel chiamante
    cancellato girerebbe troppo presto. Gli eventi scritti vengono
    rimossi dal collector, cosi' la persistenza del chiamante non li
    duplica. Sessione propria creata qui, nel worker. Non solleva
    mai: risultato ed eccezione del provider restano invariati.
    """
    try:
        state = _current.get()
        if state is None or not state.events:
            return True
        collected = list(state.events)
        del state.events[:]
    except Exception:
        logger.exception(
            "Flush registro esiti controlli fallita: scraping e "
            "alert proseguono senza registro per questo tentativo")
        return False
    try:
        session = session_factory()
    except Exception:
        logger.exception(
            "Flush registro esiti controlli fallita: scraping e "
            "alert proseguono senza registro per questo tentativo")
        return False
    try:
        return persist_events(session, collected)
    finally:
        try:
            session.close()
        except Exception:
            logger.exception(
                "Chiusura sessione flush registro esiti fallita")


def prune_check_events(session, *, now_utc: datetime | None = None,
                       retention_days: int = RETENTION_DAYS) -> int:
    """Cancella gli eventi piu' vecchi della retention. Ritorna quanti.

    Confine: si cancella checked_at < now - retention; un evento
    esattamente al confine resta. Il chiamante fa commit/rollback:
    qui si esegue solo la DELETE nella transazione corrente.
    """
    now = now_utc or datetime.now(timezone.utc).replace(tzinfo=None)
    cutoff = now - timedelta(days=retention_days)
    deleted = session.query(CheckEvent).filter(
        CheckEvent.checked_at < cutoff).delete(synchronize_session=False)
    return deleted or 0
