"""Salute del bot per il comando /stato (top 2, decisione 2026-12-31).

PR1 mostrava onestamente solo i dati esistenti (ultimo PREZZO per
fonte, non ultimo controllo). PR2 aggiunge il registro esiti
check_event (check_events.py): /stato mostra ora, per fonte,

- l'ultimo controllo VERO: ultimo tentativo riuscito (prezzo o
  nessuna tariffa nelle fasce), ultimo fallimento (bloccato noto o
  errore tecnico, con kind/status), conteggi esiti ultime 24 ore e
  fallimenti 24h per tipo. Il registro parte dal deploy di PR2: i
  controlli precedenti non sono ricostruibili e il messaggio lo dice,
  invece di far sembrare fermo un bot che sta lavorando (audit salute
  2026-12-31: 68 ricerche attive mai con snapshot, 0 fallimenti
  definitivi, Google bloccato dal consenso dal 18/12);
- l'ultimo prezzo rilevato (price_snapshot) e i prezzi 24h, come in
  PR1: prezzo e controllo restano due dati distinti;
- stato provider persistito ok/degradato/guasto/bloccato (PR3,
  provider_health.py), con notifica in attesa se l'invio e' fallito;
- conteggi ricerche attive (automatiche / promosse / manuali) da DB;
- ricerche in errore consecutivo dai contatori in memoria dello
  scheduler (azzerati a ogni riavvio, dichiarato nel messaggio);
- quota SerpApi interna usata/residua (mese e ora);
- ultimo alert inviato;
- avvio del processo, ultimo ciclo e prossimo ciclo, da stato in
  memoria registrato da main.py/scheduler.py in questo processo.

Fusi orari: price_snapshot.scraped_at e alert_sent.sent_at sono UTC
naive (default datetime.utcnow nei modelli); le chiavi quota SerpApi
sono ora locale del server (quota_manager). Qui i timestamp DB vengono
convertiti in Europe/Rome per la visualizzazione, con conversione
esplicita e testata (incluso il cambio ora legale). Lo stato in memoria
(avvio/cicli) e' invece aware e viene convertito allo stesso modo.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import case, func
from sqlalchemy.orm import Session

import check_events
from models import (
    AlertSent, CheckEvent, MonitoredSearch, MonitorType, PriceSnapshot,
    ProviderHealth,
)

ROME = ZoneInfo("Europe/Rome")

# Fonti note, in ordine di visualizzazione. Eventuali fonti presenti su
# DB ma non in elenco vengono mostrate dopo, col loro nome grezzo: un
# dato nuovo non deve sparire da /stato in silenzio.
KNOWN_SOURCES = ("ryanair", "google_flights", "serpapi")
SOURCE_LABELS = {
    "ryanair": "Ryanair",
    "google_flights": "Google Flights",
    "serpapi": "SerpApi",
}

# Soglia cronica per-ricerca: solo per etichettare in /stato quante
# ricerche l'hanno raggiunta (nessun messaggio: le notifiche sono
# per provider, PR3). Il chiamante passa il valore da config.py
# (unica fonte); il default qui serve ai test puri e non deve
# divergere da config.CHRONIC_FAILURE_THRESHOLD.
DEFAULT_CHRONIC_THRESHOLD = 3


# ---------------------------------------------------------------------------
# Stato in memoria del processo (registrato da main.py e scheduler.py).
# Se una voce non e' stata registrata in questo processo, /stato dice
# "non noto" invece di inventare uno zero: distinguere "nessun errore"
# da "contatori non disponibili" e' il punto del comando.
# ---------------------------------------------------------------------------

_lock = threading.Lock()
_started_at: datetime | None = None
_last_cycle_started_at: datetime | None = None
_last_cycle_finished_at: datetime | None = None
_scraping_job = None  # job APScheduler: next_run_time e' la verita'
_failure_counts_provider = None


def mark_process_started(now: datetime | None = None) -> None:
    """Registra l'avvio del processo (chiamata da main.main)."""
    global _started_at
    with _lock:
        _started_at = now or datetime.now(timezone.utc)


def process_started_at() -> datetime | None:
    with _lock:
        return _started_at


def mark_cycle_started(now: datetime | None = None) -> None:
    global _last_cycle_started_at, _last_cycle_finished_at
    with _lock:
        _last_cycle_started_at = now or datetime.now(timezone.utc)
        _last_cycle_finished_at = None


def mark_cycle_finished(now: datetime | None = None) -> None:
    global _last_cycle_finished_at
    with _lock:
        _last_cycle_finished_at = now or datetime.now(timezone.utc)


def last_cycle() -> tuple[datetime | None, datetime | None]:
    """(inizio, fine) dell'ultimo ciclo; fine None = in corso o mai."""
    with _lock:
        return _last_cycle_started_at, _last_cycle_finished_at


def register_scraping_job(job) -> None:
    """Registra il job di scraping: il prossimo ciclo si legge da li'."""
    global _scraping_job
    with _lock:
        _scraping_job = job


def next_cycle_at() -> datetime | None:
    with _lock:
        job = _scraping_job
    if job is None:
        return None
    return getattr(job, "next_run_time", None)


def register_failure_counts_provider(provider) -> None:
    """Lo scheduler registra come leggere i suoi contatori in memoria."""
    global _failure_counts_provider
    with _lock:
        _failure_counts_provider = provider


def failure_counts() -> dict[int, int] | None:
    """Copia dei contatori, o None se lo scheduler non e' in processo."""
    with _lock:
        provider = _failure_counts_provider
    if provider is None:
        return None
    return dict(provider())


def _reset_state(*, clear_providers: bool = False) -> None:
    """Azzera lo stato in memoria (solo test: isolamento tra casi).

    Di default conserva il provider dei contatori: lo registra
    scheduler.py all'import, e un reset tra test non deve far dire a
    /stato "non noto" per il resto della suite.
    """
    global _started_at, _last_cycle_started_at, _last_cycle_finished_at
    global _scraping_job, _failure_counts_provider
    with _lock:
        _started_at = None
        _last_cycle_started_at = None
        _last_cycle_finished_at = None
        _scraping_job = None
        if clear_providers:
            _failure_counts_provider = None


# ---------------------------------------------------------------------------
# Aggregazioni da DB (sola lettura).
# ---------------------------------------------------------------------------

# Etichette esiti registro controlli per /stato.
OUTCOME_LABELS = {
    check_events.OUTCOME_PRICE: "prezzo",
    check_events.OUTCOME_NO_FARE: "nessuna tariffa",
    check_events.OUTCOME_BLOCKED: "bloccato",
    check_events.OUTCOME_ERROR: "errore",
}


@dataclass
class SourceHealth:
    source: str
    last_price_at: datetime | None  # UTC naive, come su DB
    prices_last_24h: int
    searches_last_24h: int
    # Registro esiti check_event (PR2): timestamp UTC naive.
    last_check_at: datetime | None = None
    last_success_at: datetime | None = None
    last_success_outcome: str | None = None
    last_failure_at: datetime | None = None
    last_failure_outcome: str | None = None
    last_failure_kind: str | None = None
    last_failure_status: int | None = None
    checks_last_24h: dict[str, int] = field(default_factory=dict)
    # (kind, outcome, conteggio) fallimenti 24h, piu' frequenti prima.
    failures_last_24h_by_kind: list[tuple[str, str, int]] = field(
        default_factory=list)
    # Stato provider persistito (PR3): None = non ancora valutato.
    provider_state: str | None = None
    provider_since: datetime | None = None  # UTC naive
    provider_consecutive_failures: int = 0
    provider_pending_notification: bool = False


@dataclass
class HealthReport:
    active_total: int
    active_automatic: int
    active_promoted: int
    active_manual: int
    sources: list[SourceHealth]
    last_alert_at: datetime | None  # UTC naive, come su DB
    alerts_last_7d: int
    quota_month_used: int
    quota_month_limit: int
    quota_hour_used: int
    quota_hour_limit: int
    started_at: datetime | None = None
    last_cycle_started_at: datetime | None = None
    last_cycle_finished_at: datetime | None = None
    next_cycle_at: datetime | None = None
    failure_counts: dict[int, int] | None = None
    chronic_threshold: int = DEFAULT_CHRONIC_THRESHOLD
    # Evento piu' vecchio conservato nel registro esiti (retention
    # 90 giorni: NON e' la data di avvio del registro; None = vuoto).
    check_register_since: datetime | None = None


def collect_health(session: Session, *, now_utc: datetime,
                   quota_usage: dict[str, int],
                   quota_month_limit: int, quota_hour_limit: int,
                   started_at: datetime | None = None,
                   last_cycle_started_at: datetime | None = None,
                   last_cycle_finished_at: datetime | None = None,
                   next_cycle: datetime | None = None,
                   failures: dict[int, int] | None = None,
                   chronic_threshold: int = DEFAULT_CHRONIC_THRESHOLD,
                   ) -> HealthReport:
    """Aggregazioni /stato. now_utc e' UTC naive, come i timestamp DB."""
    # Promossa = automatica con monitoraggio completo; manuale = nata
    # manuale (sempre completa). Le inattive storiche non contano.
    promoted = case(
        ((MonitoredSearch.monitor_type == MonitorType.AUTO_WEEKEND)
         & (MonitoredSearch.full_monitoring.is_(True)), 1), else_=0)
    manual = case(
        (MonitoredSearch.monitor_type == MonitorType.MANUAL, 1), else_=0)
    total, promoted_count, manual_count = session.query(
        func.count(MonitoredSearch.id),
        func.coalesce(func.sum(promoted), 0),
        func.coalesce(func.sum(manual), 0),
    ).filter(MonitoredSearch.active.is_(True)).one()

    cutoff_24h = now_utc - timedelta(hours=24)
    last_by_source = dict(session.query(
        PriceSnapshot.source, func.max(PriceSnapshot.scraped_at),
    ).group_by(PriceSnapshot.source).all())
    recent_by_source = {
        source: (count, searches)
        for source, count, searches in session.query(
            PriceSnapshot.source,
            func.count(PriceSnapshot.id),
            func.count(func.distinct(PriceSnapshot.search_id)),
        ).filter(PriceSnapshot.scraped_at >= cutoff_24h)
        .group_by(PriceSnapshot.source).all()
    }
    # Registro esiti (PR2): ultimo controllo per fonte/esito, conteggi
    # 24h per esito, fallimenti 24h per tipo, dettaglio ultimo
    # successo/fallimento (kind/status dell'evento piu' recente).
    last_check_by_source = dict(session.query(
        CheckEvent.source, func.max(CheckEvent.checked_at),
    ).group_by(CheckEvent.source).all())
    checks_24h: dict[str, dict[str, int]] = {}
    for source, outcome, count in session.query(
            CheckEvent.source, CheckEvent.outcome,
            func.count(CheckEvent.id),
    ).filter(CheckEvent.checked_at >= cutoff_24h) \
            .group_by(CheckEvent.source, CheckEvent.outcome).all():
        checks_24h.setdefault(source, {})[outcome] = count
    failures_by_kind: dict[str, list[tuple[str, str, int]]] = {}
    for source, kind, outcome, count in session.query(
            CheckEvent.source, CheckEvent.kind, CheckEvent.outcome,
            func.count(CheckEvent.id),
    ).filter(
            CheckEvent.checked_at >= cutoff_24h,
            CheckEvent.outcome.in_(check_events.FAILURE_OUTCOMES),
    ).group_by(CheckEvent.source, CheckEvent.kind,
               CheckEvent.outcome).all():
        failures_by_kind.setdefault(source, []).append(
            (kind or "unknown", outcome, count))
    for entries in failures_by_kind.values():
        entries.sort(key=lambda item: (-item[2], item[0], item[1]))
    check_register_since = session.query(
        func.min(CheckEvent.checked_at)).scalar()

    def _latest_event(source, outcomes):
        return session.query(CheckEvent).filter(
            CheckEvent.source == source,
            CheckEvent.outcome.in_(outcomes),
        ).order_by(CheckEvent.checked_at.desc(),
                   CheckEvent.id.desc()).first()

    provider_rows = {row.source: row for row in
                     session.query(ProviderHealth).all()}
    ordered = list(KNOWN_SOURCES) + sorted(
        (set(last_by_source) | set(last_check_by_source)
         | set(provider_rows))
        - set(KNOWN_SOURCES))
    sources = []
    for source in ordered:
        success = _latest_event(source, check_events.SUCCESS_OUTCOMES)
        failure = _latest_event(source, check_events.FAILURE_OUTCOMES)
        sources.append(SourceHealth(
            source=source,
            last_price_at=last_by_source.get(source),
            prices_last_24h=recent_by_source.get(source, (0, 0))[0],
            searches_last_24h=recent_by_source.get(source, (0, 0))[1],
            last_check_at=last_check_by_source.get(source),
            last_success_at=success.checked_at if success else None,
            last_success_outcome=success.outcome if success else None,
            last_failure_at=failure.checked_at if failure else None,
            last_failure_outcome=failure.outcome if failure else None,
            last_failure_kind=failure.kind if failure else None,
            last_failure_status=(
                failure.status_code if failure else None),
            checks_last_24h=checks_24h.get(source, {}),
            failures_last_24h_by_kind=failures_by_kind.get(source, []),
            provider_state=(provider_rows[source].state
                            if source in provider_rows else None),
            provider_since=(provider_rows[source].since
                            if source in provider_rows else None),
            provider_consecutive_failures=(
                provider_rows[source].consecutive_failures
                if source in provider_rows else 0),
            provider_pending_notification=bool(
                provider_rows[source].pending_notification
                not in (None, "", "[]")
                if source in provider_rows else False),
        ))

    last_alert_at = session.query(func.max(AlertSent.sent_at)).scalar()
    alerts_last_7d = session.query(func.count(AlertSent.id)).filter(
        AlertSent.sent_at >= now_utc - timedelta(days=7)).scalar()

    return HealthReport(
        active_total=total,
        active_automatic=total - promoted_count - manual_count,
        active_promoted=promoted_count,
        active_manual=manual_count,
        sources=sources,
        last_alert_at=last_alert_at,
        alerts_last_7d=alerts_last_7d,
        quota_month_used=quota_usage.get("month", 0),
        quota_month_limit=quota_month_limit,
        quota_hour_used=quota_usage.get("hour", 0),
        quota_hour_limit=quota_hour_limit,
        started_at=started_at,
        last_cycle_started_at=last_cycle_started_at,
        last_cycle_finished_at=last_cycle_finished_at,
        next_cycle_at=next_cycle,
        failure_counts=failures,
        chronic_threshold=chronic_threshold,
        check_register_since=check_register_since,
    )


# ---------------------------------------------------------------------------
# Formattazione (pura: report + adesso -> testo Telegram).
# ---------------------------------------------------------------------------

def _to_rome(value: datetime) -> datetime:
    """Timestamp DB (UTC naive) o aware -> Europe/Rome."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(ROME)


def _format_moment(value: datetime) -> str:
    return _to_rome(value).strftime("%d/%m/%Y %H:%M %Z")


def _age_text(value: datetime, now_utc: datetime) -> str:
    """Eta' compatta: minuti/ore/giorni, mai negativa (orologi storti)."""
    moment = value
    if moment.tzinfo is not None:
        moment = moment.astimezone(timezone.utc).replace(tzinfo=None)
    seconds = max(0.0, (now_utc - moment).total_seconds())
    if seconds < 90:
        return "ora"
    minutes = int(seconds // 60)
    if minutes < 90:
        return f"{minutes} min fa"
    hours = int(seconds // 3600)
    if hours < 48:
        return f"{hours} h fa"
    days = int(seconds // 86400)
    return f"{days} giorni fa" if days != 1 else "1 giorno fa"


def _plural(count: int, singular: str, plural: str) -> str:
    return f"{count} {singular if count == 1 else plural}"


PROVIDER_STATE_LABELS = {
    "ok": "ok",
    "degraded": "degradato",
    "down": "guasto",
    "blocked": "bloccato (consenso)",
}


def _provider_state_text(source: SourceHealth, now_utc: datetime) -> str:
    """Riga stato provider persistito (PR3) per /stato."""
    if source.provider_state is None:
        return ("stato provider: non ancora valutato "
                "(prima valutazione a fine ciclo)")
    label = PROVIDER_STATE_LABELS.get(
        source.provider_state, source.provider_state)
    text = f"stato provider: {label}"
    if source.provider_since is not None:
        text += (f" dal {_format_moment(source.provider_since)} "
                 f"({_age_text(source.provider_since, now_utc)})")
    if source.provider_consecutive_failures:
        unit = ("tentativi definitivi falliti"
                if source.source == "serpapi"
                else "cicli senza successi")
        text += (f", {source.provider_consecutive_failures} {unit} "
                 "consecutivi")
    if source.provider_pending_notification:
        text += ", notifica in attesa di invio"
    return text


def format_health(report: HealthReport, *, now_utc: datetime) -> str:
    lines = ["🩺 Stato del bot", ""]

    if report.started_at is not None:
        lines.append(
            f"Avvio processo: {_format_moment(report.started_at)} "
            f"({_age_text(report.started_at, now_utc)})")
    else:
        lines.append("Avvio processo: non noto in questo processo")

    if report.last_cycle_started_at is not None:
        if report.last_cycle_finished_at is not None:
            lines.append(
                f"Ultimo ciclo di controllo: iniziato "
                f"{_format_moment(report.last_cycle_started_at)} "
                f"({_age_text(report.last_cycle_started_at, now_utc)}), "
                f"terminato {_format_moment(report.last_cycle_finished_at)}")
        else:
            lines.append(
                f"Ciclo di controllo in corso, iniziato "
                f"{_format_moment(report.last_cycle_started_at)} "
                f"({_age_text(report.last_cycle_started_at, now_utc)})")
    else:
        lines.append("Ultimo ciclo di controllo: nessuno da questo avvio")

    if report.next_cycle_at is not None:
        lines.append(
            f"Prossimo ciclo di controllo: "
            f"{_format_moment(report.next_cycle_at)}")
    else:
        lines.append(
            "Prossimo ciclo di controllo: non noto "
            "(scheduler non registrato in questo processo)")

    lines.append(
        f"Ricerche attive: {report.active_total} "
        f"({_plural(report.active_automatic, 'automatica', 'automatiche')}, "
        f"{_plural(report.active_promoted, 'promossa', 'promosse')}, "
        f"{_plural(report.active_manual, 'manuale', 'manuali')})")
    lines.append("")

    lines.append(
        "Controlli per fonte (registro esiti tentativi provider, "
        f"retention {check_events.RETENTION_DAYS} giorni):")
    for source in report.sources:
        label = SOURCE_LABELS.get(source.source, source.source)
        if source.last_check_at is None:
            lines.append(
                f"• {label}: nessun controllo registrato")
        else:
            if source.last_success_at is None:
                success_text = "ultimo controllo riuscito: nessuno"
            else:
                outcome = OUTCOME_LABELS.get(
                    source.last_success_outcome,
                    source.last_success_outcome)
                success_text = (
                    f"ultimo controllo riuscito "
                    f"{_format_moment(source.last_success_at)} "
                    f"({_age_text(source.last_success_at, now_utc)}, "
                    f"{outcome})")
            counts = source.checks_last_24h
            total_24h = sum(counts.values())
            lines.append(
                f"• {label}: {success_text} · ultime 24h: "
                f"{_plural(total_24h, 'controllo', 'controlli')} "
                f"({counts.get(check_events.OUTCOME_PRICE, 0)} prezzi, "
                f"{counts.get(check_events.OUTCOME_NO_FARE, 0)} senza "
                f"tariffa, "
                f"{counts.get(check_events.OUTCOME_BLOCKED, 0)} "
                f"bloccati, "
                f"{counts.get(check_events.OUTCOME_ERROR, 0)} errori)")
            if source.last_failure_at is None:
                lines.append("  ultimo fallimento: nessuno registrato")
            else:
                failure_label = OUTCOME_LABELS.get(
                    source.last_failure_outcome,
                    source.last_failure_outcome)
                detail = source.last_failure_kind or "unknown"
                if source.last_failure_status is not None:
                    detail += f" HTTP {source.last_failure_status}"
                lines.append(
                    f"  ultimo fallimento: {failure_label} "
                    f"{_format_moment(source.last_failure_at)} "
                    f"({_age_text(source.last_failure_at, now_utc)}, "
                    f"{detail})")
            if source.failures_last_24h_by_kind:
                shown = source.failures_last_24h_by_kind[:4]
                parts = [
                    f"{kind} ({OUTCOME_LABELS.get(outcome, outcome)})"
                    f"×{count}"
                    for kind, outcome, count in shown]
                if len(source.failures_last_24h_by_kind) > len(shown):
                    parts.append(
                        f"altri "
                        f"{len(source.failures_last_24h_by_kind) - len(shown)} "
                        f"tipi")
                lines.append(
                    "  fallimenti ultime 24h per tipo: "
                    + ", ".join(parts))
        lines.append("  " + _provider_state_text(source, now_utc))
        if source.last_price_at is None:
            lines.append("  ultimo prezzo: nessun prezzo mai rilevato")
        else:
            lines.append(
                f"  ultimo prezzo: {_format_moment(source.last_price_at)} "
                f"({_age_text(source.last_price_at, now_utc)}) · "
                f"{_plural(source.prices_last_24h, 'prezzo', 'prezzi')} "
                f"nelle ultime 24h su "
                f"{_plural(source.searches_last_24h, 'ricerca', 'ricerche')}")
    lines.append("")

    if report.failure_counts is None:
        lines.append(
            "Ricerche in errore consecutivo: non noto "
            "(contatori dello scheduler non disponibili in questo processo)")
    else:
        failing = {sid: n for sid, n in report.failure_counts.items() if n > 0}
        if not failing:
            lines.append(
                "Ricerche in errore consecutivo: nessuna "
                "(contatori in memoria, azzerati a ogni riavvio)")
        else:
            chronic = sum(
                1 for n in failing.values()
                if n >= report.chronic_threshold)
            lines.append(
                f"Ricerche in errore consecutivo: {len(failing)} "
                f"(massimo {max(failing.values())} cicli consecutivi, "
                f"{chronic} con almeno {report.chronic_threshold} "
                f"fallimenti consecutivi; contatori in memoria, "
                f"azzerati a ogni riavvio)")

    month_left = max(report.quota_month_limit - report.quota_month_used, 0)
    hour_left = max(report.quota_hour_limit - report.quota_hour_used, 0)
    lines.append(
        f"Quota SerpApi interna: mese {report.quota_month_used}/"
        f"{report.quota_month_limit} usate, {month_left} residue · "
        f"ora {report.quota_hour_used}/{report.quota_hour_limit} usate, "
        f"{hour_left} residue")

    if report.last_alert_at is None:
        lines.append("Ultimo alert inviato: nessuno")
    else:
        lines.append(
            f"Ultimo alert inviato: {_format_moment(report.last_alert_at)} "
            f"({_age_text(report.last_alert_at, now_utc)}) · "
            f"{_plural(report.alerts_last_7d, 'alert', 'alert')} "
            f"negli ultimi 7 giorni")

    lines.append("")
    if report.check_register_since is None:
        lines.append(
            "Nota: il registro esiti controlli e' ancora vuoto "
            "(parte dal deploy di questa versione): i controlli "
            "precedenti non sono ricostruibili dagli snapshot prezzo.")
    else:
        lines.append(
            "Nota: nel registro esiti controlli gli eventi sono "
            "conservati dal "
            f"{_format_moment(report.check_register_since)} "
            "(retention 90 giorni): i controlli precedenti non "
            "sono ricostruibili dagli snapshot prezzo.")
    return "\n".join(lines)
