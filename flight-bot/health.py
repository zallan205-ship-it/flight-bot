"""Salute del bot per il comando /stato (PR1 top 2, decisione 2026-12-31).

Nessuna nuova tabella e nessuna migrazione: /stato riassume onestamente
solo i dati che esistono gia':

- conteggi ricerche attive (automatiche / promosse / manuali) da DB;
- per fonte, l'ultimo PREZZO rilevato (price_snapshot) e quanti prezzi
  nelle ultime 24 ore. Non e' l'ultimo controllo riuscito: un controllo
  senza tariffa nelle fasce (o con la fonte di fallback bloccata) non
  lascia snapshot, e gli esiti dei controlli non sono ancora persistiti.
  Il messaggio lo dice esplicitamente, per non far sembrare fermo un bot
  che sta lavorando (audit salute 2026-12-31: 68 ricerche attive mai con
  snapshot, 0 fallimenti definitivi);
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
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import case, func
from sqlalchemy.orm import Session

from models import AlertSent, MonitoredSearch, MonitorType, PriceSnapshot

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

# Soglia dell'alert amministrativo esistente: solo per etichettare in
# /stato quante ricerche l'hanno raggiunta. Il chiamante passa il valore
# da config.py (unica fonte); il default qui serve ai test puri e non
# deve divergere da config.ADMIN_ALERT_FAILURE_THRESHOLD.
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
# Aggregazioni da DB (sola lettura, nessuna migrazione).
# ---------------------------------------------------------------------------

@dataclass
class SourceHealth:
    source: str
    last_price_at: datetime | None  # UTC naive, come su DB
    prices_last_24h: int
    searches_last_24h: int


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
    ordered = list(KNOWN_SOURCES) + sorted(
        set(last_by_source) - set(KNOWN_SOURCES))
    sources = [
        SourceHealth(
            source=source,
            last_price_at=last_by_source.get(source),
            prices_last_24h=recent_by_source.get(source, (0, 0))[0],
            searches_last_24h=recent_by_source.get(source, (0, 0))[1],
        )
        for source in ordered
    ]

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
        "Ultimo prezzo rilevato per fonte (non e' l'ultimo controllo: "
        "un controllo senza tariffa nelle fasce non lascia un prezzo):")
    for source in report.sources:
        label = SOURCE_LABELS.get(source.source, source.source)
        if source.last_price_at is None:
            lines.append(f"• {label}: nessun prezzo mai rilevato")
        else:
            lines.append(
                f"• {label}: {_format_moment(source.last_price_at)} "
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
                f"{chronic} oltre la soglia di alert "
                f"{report.chronic_threshold}; contatori in memoria, "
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
    lines.append(
        "Nota: gli esiti dei singoli controlli (nessuna tariffa, fonte "
        "bloccata, errore tecnico) non sono ancora registrati, quindi "
        "questo stato mostra prezzi, quota e contatori esistenti, non "
        "l'ultimo controllo riuscito per fonte.")
    return "\n".join(lines)
