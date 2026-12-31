"""Notifiche guasto/ripristino per provider (PR3 salute bot).

Decisione Alexander 2026-12-31 (audit salute bot): sostituisce
l'alert amministrativo generico per-ricerca (un messaggio dopo ~9
ore, senza fonte/causa, nessun ripristino, soppressione globale che
nascondeva recuperi parziali) con una macchina a stati persistita
per provider, valutata a fine ciclo dagli eventi `check_event`
(PR2). Regole:

- Ryanair/Google Flights (fonti a ciclo): guasto = N cicli
  consecutivi (default 2, `/soglie salute`, 1-10) con tentativi > 0,
  ZERO successi (prezzo o nessuna tariffa) e almeno un errore
  tecnico. Una sola notifica all'ingresso (fonte, kind/status
  ultimo errore, da quando, ricerche coinvolte), nessuna ripetizione
  finche' non recupera, anche se il kind cambia. Ripristino = primo
  ciclo con un successo: un messaggio. Un ciclo con qualche successo
  e qualche errore non e' un guasto (azzera la serie): il recupero
  parziale non resta nascosto.
- Google bloccato dal consenso (`blocked`/`consent_required`):
  stato noto distinto dal guasto, una notifica all'ingresso e una
  all'uscita, mai ricorrente. Al primo avvio con questa versione lo
  stato viene seminato dal registro esistente: un blocco gia' noto
  da settimane non genera un alert "nuovo" al deploy, ma il
  ripristino verra' notificato.
- SerpApi (tentativi radi): errore `auth`/`config` = notifica
  immediata alla prima valutazione (non si autoripara); altri errori
  tecnici = 3 tentativi definitivi consecutivi senza successi.
  Gli errori `quota` non contano come guasto: hanno gli avvisi
  dedicati. Quota mensile interna: avviso alla soglia configurata
  (`/soglie quota`, default 80%) una volta al mese, avviso a
  esaurimento, nessun avviso per il tetto orario (transitorio) e
  nessun messaggio di ripristino al nuovo mese.
- Invio Telegram fallito: la notifica resta in attesa su DB
  (`pending_notification`) e si ritenta al ciclo successivo, senza
  duplicare la transizione di stato (at-least-once: se l'invio
  riesce ma la marcatura fallisce, il messaggio puo' ripetersi una
  volta; mai perso in silenzio).

I contatori per-ricerca dello scheduler restano solo per la
visibilita' in `/stato` (ricerche croniche), senza piu' messaggi.

Migrazione additive: tabella nuova `provider_health` creata da
create_all. Rollback: drop della tabella E rimozione delle righe
`health_cycles`/`quota_warning_pct` da `alert_config` (il codice
precedente rifiuta le chiavi sconosciute).
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, text

import check_events
from alert_thresholds import load_thresholds
from models import (
    PROVIDER_STATE_BLOCKED, PROVIDER_STATE_DEGRADED, PROVIDER_STATE_DOWN,
    PROVIDER_STATE_OK, CheckEvent, ProviderHealth,
)

logger = logging.getLogger("flight_bot.provider_health")

ROME = ZoneInfo("Europe/Rome")

# Fonti valutate a ciclo (tentativi in ogni ciclo schedulato) e fonte
# a tentativi radi. L'ordine e' quello di invio delle notifiche.
CYCLE_SOURCES = ("ryanair", "google_flights")
SPARSE_SOURCE = "serpapi"
SOURCES = CYCLE_SOURCES + (SPARSE_SOURCE,)

SOURCE_LABELS = {
    "ryanair": "Ryanair",
    "google_flights": "Google Flights",
    "serpapi": "SerpApi",
}

# Tentativi definitivi SerpApi senza successi prima del guasto
# (auth/config esclusi: immediati). Fisso da audit: piu' manopole =
# piu' modi di silenziarsi un guasto vero.
SERPAPI_FAILURE_ATTEMPTS = 3
SERPAPI_IMMEDIATE_KINDS = ("auth", "config")
SERPAPI_QUOTA_KIND = "quota"

_KIND_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
# Chiave lock consultivo PostgreSQL: serializza valutazione e
# marcatura invio tra processi (lo scheduler e' uno, ma un secondo
# processo non deve duplicare transizioni). Su SQLite non serve.
_EVALUATION_LOCK_KEY = 727273


def _now_utc() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _format_moment(value: datetime) -> str:
    """Timestamp DB (UTC naive) -> Europe/Rome per i messaggi."""
    return value.replace(tzinfo=timezone.utc).astimezone(
        ROME).strftime("%d/%m/%Y %H:%M %Z")


def _clean_kind(kind) -> str:
    if isinstance(kind, str) and _KIND_PATTERN.match(kind):
        return kind
    return "unknown"


def _error_detail(kind, status_code) -> str:
    detail = _clean_kind(kind)
    if type(status_code) is int and 100 <= status_code <= 599:
        detail += f" HTTP {status_code}"
    return detail


def _plural(count: int, singular: str, plural: str) -> str:
    return f"{count} {singular if count == 1 else plural}"


def _pending_messages(row: ProviderHealth) -> list[str]:
    """Notifiche in attesa: lista JSON su DB, un messaggio per invio.

    Separati e non un unico testo concatenato: un invio Telegram
    fallito a lungo non deve far crescere un messaggio oltre il
    limite Telegram rendendolo non inviabile per sempre. Un valore
    non JSON (mai scritto da questa versione) vale come singolo
    messaggio, per robustezza.
    """
    raw = row.pending_notification
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return [raw]
    if isinstance(parsed, list) and all(
            isinstance(item, str) for item in parsed):
        return parsed
    return [raw]


def _store_pending(row: ProviderHealth, messages: list[str]) -> None:
    row.pending_notification = (
        json.dumps(messages, ensure_ascii=False) if messages else None)


def _queue(row: ProviderHealth, message: str) -> None:
    """Accoda una notifica in attesa di invio (mai persa in silenzio)."""
    _store_pending(row, _pending_messages(row) + [message])


def _lock_evaluation(session) -> None:
    bind = session.get_bind()
    if getattr(getattr(bind, "dialect", None), "name", None) \
            == "postgresql":
        session.execute(
            text("SELECT pg_advisory_xact_lock(:key)"),
            {"key": _EVALUATION_LOCK_KEY})


def _seed_row(session, source: str, *, cycle_id: str | None,
              now_utc: datetime) -> ProviderHealth:
    """Crea la riga di stato seminata dal registro esistente.

    Il puntatore parte dall'ultimo evento gia' presente, esclusi
    quelli del ciclo corrente (che vanno valutati ora): gli eventi
    storici non generano alert al deploy. Eccezione Google: se
    l'ultimo evento e' un blocco consenso, lo stato nasce `blocked`
    gia' noto (nessuna notifica d'ingresso per un blocco vecchio),
    con `since` dal primo blocco dopo l'ultimo successo registrato.
    """
    query = session.query(func.max(CheckEvent.id)).filter(
        CheckEvent.source == source)
    if cycle_id is not None:
        query = query.filter(or_(
            CheckEvent.operation
            != check_events.OPERATION_SCHEDULED,
            CheckEvent.cycle_id.is_(None),
            CheckEvent.cycle_id != cycle_id))
    pointer = query.scalar() or 0
    if cycle_id is not None:
        # Un evento manuale puo' avere id maggiore di quelli del
        # ciclo corrente: il puntatore non deve saltarli.
        first_current = session.query(func.min(CheckEvent.id)).filter(
            CheckEvent.source == source,
            CheckEvent.operation
            == check_events.OPERATION_SCHEDULED,
            CheckEvent.cycle_id == cycle_id).scalar()
        if first_current is not None:
            pointer = min(pointer, first_current - 1)
    row = ProviderHealth(
        source=source, state=PROVIDER_STATE_OK, since=now_utc,
        consecutive_failures=0, last_evaluated_event_id=pointer)
    if source == "google_flights" and pointer:
        latest = session.query(CheckEvent).filter(
            CheckEvent.source == source,
            CheckEvent.id <= pointer,
        ).order_by(CheckEvent.id.desc()).first()
        if latest is not None and latest.outcome \
                == check_events.OUTCOME_BLOCKED:
            last_success = session.query(
                func.max(CheckEvent.id)).filter(
                CheckEvent.source == source,
                CheckEvent.id <= pointer,
                CheckEvent.outcome.in_(
                    check_events.SUCCESS_OUTCOMES)).scalar() or 0
            first_blocked = session.query(CheckEvent).filter(
                CheckEvent.source == source,
                CheckEvent.id > last_success,
                CheckEvent.id <= pointer,
                CheckEvent.outcome == check_events.OUTCOME_BLOCKED,
            ).order_by(CheckEvent.id).first()
            row.state = PROVIDER_STATE_BLOCKED
            row.since = (first_blocked.checked_at if first_blocked
                         else latest.checked_at)
            row.streak_started_at = row.since
            row.last_kind = _clean_kind(latest.kind)
            row.last_status_code = latest.status_code
    session.add(row)
    session.flush()
    return row


def _ensure_rows(session, *, cycle_id: str | None,
                 now_utc: datetime) -> dict[str, ProviderHealth]:
    rows = {row.source: row for row in session.query(ProviderHealth)
            .filter(ProviderHealth.source.in_(SOURCES)).all()}
    for source in SOURCES:
        if source not in rows:
            rows[source] = _seed_row(
                session, source, cycle_id=cycle_id, now_utc=now_utc)
    return rows


def _recover(row: ProviderHealth, *, success_at: datetime,
             outcome: str) -> None:
    """Successo: torna ok; notifica solo da guasto/bloccato."""
    previous_state, previous_since = row.state, row.since
    row.state = PROVIDER_STATE_OK
    row.since = success_at
    row.consecutive_failures = 0
    row.streak_started_at = None
    row.last_kind = None
    row.last_status_code = None
    if previous_state in (PROVIDER_STATE_DOWN, PROVIDER_STATE_BLOCKED):
        label = SOURCE_LABELS.get(row.source, row.source)
        outcome_text = ("prezzo rilevato"
                        if outcome == check_events.OUTCOME_PRICE
                        else "nessuna tariffa nelle fasce")
        since_text = (f" Era {'bloccato' if previous_state == PROVIDER_STATE_BLOCKED else 'in guasto'} "
                      f"dal {_format_moment(previous_since)}."
                      if previous_since is not None else "")
        _queue(row, (
            f"✅ {label} di nuovo raggiungibile\n\n"
            f"Controllo riuscito il {_format_moment(success_at)} "
            f"({outcome_text}).{since_text}"))


def _evaluate_cycle_source(session, row: ProviderHealth, *,
                           health_cycles: int) -> None:
    """Valuta i cicli schedulati non ancora valutati di una fonte."""
    events = session.query(CheckEvent).filter(
        CheckEvent.source == row.source,
        CheckEvent.operation == check_events.OPERATION_SCHEDULED,
        CheckEvent.cycle_id.isnot(None),
        CheckEvent.id > row.last_evaluated_event_id,
    ).order_by(CheckEvent.id).all()
    cycles: dict[str, list[CheckEvent]] = {}
    for event in events:
        cycles.setdefault(event.cycle_id, []).append(event)

    for cycle_events in cycles.values():
        row.last_evaluated_event_id = max(
            event.id for event in cycle_events)
        successes = [event for event in cycle_events
                     if event.outcome in check_events.SUCCESS_OUTCOMES]
        errors = [event for event in cycle_events
                  if event.outcome == check_events.OUTCOME_ERROR]
        blocked = [event for event in cycle_events
                   if event.outcome == check_events.OUTCOME_BLOCKED]
        first_at = min(event.checked_at for event in cycle_events)
        label = SOURCE_LABELS.get(row.source, row.source)

        if successes:
            latest = max(successes, key=lambda event: event.id)
            _recover(row, success_at=latest.checked_at,
                     outcome=latest.outcome)
            continue

        if blocked and not errors:
            latest = max(blocked, key=lambda event: event.id)
            row.last_kind = _clean_kind(latest.kind)
            row.last_status_code = latest.status_code
            # Un ciclo solo-bloccato non e' un errore tecnico:
            # azzera la serie anche se gia' blocked, altrimenti
            # errori separati da blocchi si sommerebbero.
            row.consecutive_failures = 0
            if row.state != PROVIDER_STATE_BLOCKED:
                row.state = PROVIDER_STATE_BLOCKED
                row.since = first_at
                row.streak_started_at = first_at
                searches = {event.search_id for event in blocked
                            if event.search_id is not None}
                _queue(row, (
                    f"⚠️ {label} bloccato\n\n"
                    f"{label} non e' disponibile: blocco noto "
                    f"({_error_detail(latest.kind, latest.status_code)}), "
                    f"dal {_format_moment(first_at)}. Ricerche "
                    f"coinvolte in questo ciclo: {len(searches)} "
                    f"({_plural(len(blocked), 'tentativo', 'tentativi')}).\n"
                    "Ti avviso una sola volta ora e quando si "
                    "sblocca: nessun alert ricorrente. Le altre "
                    "fonti restano attive secondo le loro tratte. "
                    "Dettagli in /stato."))
            else:
                row.streak_started_at = row.since
            continue

        if not errors:
            continue  # nessun tentativo utile: lo stato non cambia

        # Ciclo cattivo: tentativi > 0, zero successi, almeno un
        # errore tecnico (anche con qualche bloccato).
        latest_error = max(errors, key=lambda event: event.id)
        if row.consecutive_failures == 0 \
                or row.streak_started_at is None:
            row.streak_started_at = first_at
        row.consecutive_failures += 1
        row.last_kind = _clean_kind(latest_error.kind)
        row.last_status_code = latest_error.status_code
        if row.state == PROVIDER_STATE_DOWN:
            continue  # gia' notificato: niente ripetizioni
        if row.consecutive_failures >= health_cycles:
            row.state = PROVIDER_STATE_DOWN
            row.since = row.streak_started_at
            searches = {event.search_id for event in errors
                        if event.search_id is not None}
            _queue(row, (
                f"⚠️ Guasto provider: {label}\n\n"
                f"Nessun controllo riuscito da "
                f"{_plural(row.consecutive_failures, 'ciclo consecutivo', 'cicli consecutivi')} "
                f"(dal {_format_moment(row.streak_started_at)}). "
                f"Ultimo errore: "
                f"{_error_detail(latest_error.kind, latest_error.status_code)}. "
                f"Ricerche coinvolte nell'ultimo ciclo: "
                f"{len(searches)} "
                f"({_plural(len(errors), 'tentativo', 'tentativi')} "
                f"in errore).\n"
                "Il monitoraggio continua automaticamente; ti "
                "avviso al ripristino. Dettagli in /stato."))
        elif row.state == PROVIDER_STATE_BLOCKED:
            # Sotto soglia il blocco consenso gia' annunciato
            # resta lo stato: degradarlo farebbe perdere la
            # notifica di sblocco e duplicare quella d'ingresso.
            pass
        else:
            row.state = PROVIDER_STATE_DEGRADED
            row.since = row.streak_started_at


def _evaluate_serpapi_events(session, row: ProviderHealth) -> None:
    """Valuta i tentativi SerpApi non ancora valutati, in ordine."""
    events = session.query(CheckEvent).filter(
        CheckEvent.source == SPARSE_SOURCE,
        CheckEvent.id > row.last_evaluated_event_id,
    ).order_by(CheckEvent.id).all()
    label = SOURCE_LABELS[SPARSE_SOURCE]
    for event in events:
        row.last_evaluated_event_id = event.id
        if event.outcome in check_events.SUCCESS_OUTCOMES:
            _recover(row, success_at=event.checked_at,
                     outcome=event.outcome)
            continue
        kind = _clean_kind(event.kind)
        if kind == SERPAPI_QUOTA_KIND:
            # Quota: avvisi dedicati sotto; non e' un guasto e non
            # azzera ne' allunga la serie di errori tecnici.
            continue
        if row.consecutive_failures == 0 \
                or row.streak_started_at is None:
            row.streak_started_at = event.checked_at
        row.consecutive_failures += 1
        row.last_kind = kind
        row.last_status_code = event.status_code
        if row.state == PROVIDER_STATE_DOWN:
            continue  # gia' notificato: niente ripetizioni
        immediate = kind in SERPAPI_IMMEDIATE_KINDS
        if immediate or row.consecutive_failures \
                >= SERPAPI_FAILURE_ATTEMPTS:
            row.state = PROVIDER_STATE_DOWN
            row.since = row.streak_started_at
            if immediate:
                detail = (
                    f"Errore {_error_detail(kind, event.status_code)}: "
                    "non si autoripara, controlla chiave e "
                    "configurazione SerpApi (il valore non viene "
                    "mai mostrato).")
            else:
                detail = (
                    f"{_plural(row.consecutive_failures, 'tentativo definitivo fallito', 'tentativi definitivi falliti')} "
                    f"consecutivi senza successi, dal "
                    f"{_format_moment(row.streak_started_at)}. "
                    f"Ultimo errore: "
                    f"{_error_detail(kind, event.status_code)}.")
            _queue(row, (
                f"⚠️ Guasto provider: {label}\n\n{detail}\n"
                "Il monitoraggio continua automaticamente; ti "
                "avviso al ripristino. Dettagli in /stato."))
        else:
            row.state = PROVIDER_STATE_DEGRADED
            row.since = row.streak_started_at


def _evaluate_quota(row: ProviderHealth, *, used_month: int,
                    month_limit: int, warning_pct: float,
                    now_local: datetime) -> None:
    """Avvisi quota mensile SerpApi: soglia ed esaurimento, 1/mese."""
    if month_limit <= 0:
        return  # tetto disabilitato da configurazione: nessun avviso
    month_key = now_local.strftime("%Y-%m")
    if used_month >= month_limit:
        if row.quota_exhausted_month != month_key:
            row.quota_exhausted_month = month_key
            row.quota_warning_month = month_key
            _queue(row, (
                "⚠️ Quota SerpApi mensile esaurita\n\n"
                f"Usate {used_month}/{month_limit} richieste del "
                "tetto interno mensile. I controlli SerpApi restano "
                "fermi fino al nuovo mese (o finche' non alzi il "
                "tetto interno); nessun messaggio di ripristino "
                "automatico. Dettagli in /stato."))
        return
    if used_month * 100 >= month_limit * warning_pct \
            and row.quota_warning_month != month_key:
        row.quota_warning_month = month_key
        remaining = month_limit - used_month
        _queue(row, (
            "⚠️ Quota SerpApi in esaurimento\n\n"
            f"Usate {used_month}/{month_limit} richieste del tetto "
            f"interno mensile ({used_month * 100 / month_limit:g}%), "
            f"soglia di avviso {warning_pct:g}%. Residue: "
            f"{remaining}. Nessun altro avviso questo mese, salvo "
            "esaurimento. Dettagli in /stato."))


def evaluate(session, *, cycle_id: str | None = None,
             quota_used_month: int, quota_month_limit: int,
             now_utc: datetime | None = None,
             now_local: datetime | None = None,
             ) -> list[tuple[str, str]]:
    """Valuta lo stato provider e ritorna le notifiche da inviare.

    Sessione dedicata senza modifiche pendenti estranee: questa
    funzione committa stato e notifiche in attesa PRIMA dell'invio
    Telegram (che fa il chiamante, senza connessioni trattenute),
    cosi' un invio fallito si ritenta al ciclo dopo dalla coda
    persistita. In caso di errore rollback e rilancio: il chiamante
    logga e riprova al ciclo successivo (i puntatori non avanzano,
    nessun ciclo valutato a meta').
    """
    now_utc = now_utc or _now_utc()
    now_local = now_local or datetime.now()
    try:
        _lock_evaluation(session)
        thresholds = load_thresholds(session)
        rows = _ensure_rows(session, cycle_id=cycle_id, now_utc=now_utc)
        for source in CYCLE_SOURCES:
            _evaluate_cycle_source(
                session, rows[source],
                health_cycles=int(thresholds.health_cycles))
        _evaluate_serpapi_events(session, rows[SPARSE_SOURCE])
        _evaluate_quota(
            rows[SPARSE_SOURCE], used_month=quota_used_month,
            month_limit=quota_month_limit,
            warning_pct=float(thresholds.quota_warning_pct),
            now_local=now_local)
        for row in rows.values():
            row.updated_at = now_utc
        session.commit()
    except Exception:
        session.rollback()
        raise
    return [(source, message)
            for source in SOURCES
            for message in _pending_messages(rows[source])]


def mark_notification_sent(session, source: str, text: str, *,
                           now_utc: datetime | None = None) -> bool:
    """Marca inviata una notifica in attesa. True se rimossa dalla coda.

    Se nel frattempo una nuova transizione ha accodato altri
    messaggi, si rimuove solo quello inviato e il resto resta in
    attesa. Se il testo non e' in coda (gia' marcato da un altro
    processo) ritorna False senza toccare nulla.
    """
    now_utc = now_utc or _now_utc()
    try:
        _lock_evaluation(session)
        row = session.query(ProviderHealth).filter_by(
            source=source).first()
        if row is None:
            session.rollback()
            return False
        messages = _pending_messages(row)
        if text not in messages:
            session.rollback()
            return False
        messages.remove(text)
        _store_pending(row, messages)
        row.last_alert_at = now_utc
        row.updated_at = now_utc
        session.commit()
        return True
    except Exception:
        session.rollback()
        raise
