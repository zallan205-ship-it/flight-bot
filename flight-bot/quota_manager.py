"""Quota interna SerpApi: contatore persistente e prenotazione atomica.

Ogni richiesta HTTP effettiva verso SerpApi viene PRENOTATA prima
dell'invio: se il tetto mensile o orario interno e' raggiunto, la
prenotazione fallisce e nessuna chiamata parte. Il conteggio e' prudente:
una richiesta prenotata resta conteggiata anche se poi fallisce (il
provider dichiara di conteggiare solo le ricerche riuscite, ma il tetto
interno deve proteggere anche da retry e malfunzionamenti).

Finestre: mese solare e ora solare locali. La finestra di reset
effettiva del piano gratuito SerpApi va confermata in dashboard: se
differisce, cambiano solo le chiavi di periodo qui sotto.
"""
from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy.exc import IntegrityError

from config import SERPAPI_HOURLY_LIMIT, SERPAPI_MONTHLY_LIMIT
from models import SerpApiQuotaUsage

logger = logging.getLogger(__name__)


class QuotaExceeded(RuntimeError):
    """Tetto interno SerpApi raggiunto (mese o ora): nessuna chiamata."""


def _period_keys(now: datetime) -> tuple[str, str]:
    return now.strftime("%Y-%m"), now.strftime("%Y-%m-%dT%H")


def _reserve_one(session, period_key: str, limit: int) -> bool:
    """Incrementa il contatore del periodo solo se sotto il tetto.

    UPDATE condizionato: atomico anche con piu' processi/thread. Se la
    riga non esiste la crea; in caso di creazione concorrente riprova
    l'UPDATE una volta.
    """
    if limit <= 0:
        return False
    for _ in range(3):
        updated = (
            session.query(SerpApiQuotaUsage)
            .filter(
                SerpApiQuotaUsage.period_key == period_key,
                SerpApiQuotaUsage.request_count < limit,
            )
            .update(
                {SerpApiQuotaUsage.request_count:
                 SerpApiQuotaUsage.request_count + 1},
                synchronize_session=False,
            )
        )
        if updated:
            return True
        row = (
            session.query(SerpApiQuotaUsage.request_count)
            .filter_by(period_key=period_key)
            .first()
        )
        if row is not None:
            if row[0] >= limit:
                return False  # riga presente e gia' al tetto
            # Riga appena creata/committata da un'altra prenotazione con
            # capacita' residua: l'UPDATE l'aveva mancata, riprova.
            continue
        try:
            with session.begin_nested():
                session.add(SerpApiQuotaUsage(period_key=period_key,
                                              request_count=1))
                session.flush()
            return True
        except IntegrityError:
            continue  # creata da un altro thread: riprova l'UPDATE
    return False


def reserve_request(session_factory=None, now: datetime | None = None,
                    monthly_limit: int | None = None,
                    hourly_limit: int | None = None) -> None:
    """Prenota 1 richiesta SerpApi o solleva QuotaExceeded.

    Mese e ora sono prenotati nella stessa transazione: se uno dei due
    tetti e' raggiunto, nessuno dei due contatori viene incrementato.
    """
    if session_factory is None:
        from db import SessionLocal
        session_factory = SessionLocal
    now = now or datetime.now()
    monthly_limit = SERPAPI_MONTHLY_LIMIT if monthly_limit is None else monthly_limit
    hourly_limit = SERPAPI_HOURLY_LIMIT if hourly_limit is None else hourly_limit
    month_key, hour_key = _period_keys(now)

    session = session_factory()
    try:
        # Ordine fisso (mese, poi ora) per evitare deadlock tra prenotazioni.
        if not _reserve_one(session, month_key, monthly_limit):
            session.rollback()
            raise QuotaExceeded(
                f"Tetto interno SerpApi mensile raggiunto ({monthly_limit})")
        if not _reserve_one(session, hour_key, hourly_limit):
            session.rollback()
            raise QuotaExceeded(
                f"Tetto interno SerpApi orario raggiunto ({hourly_limit})")
        session.commit()
    finally:
        session.close()


def usage_from_session(session, now: datetime | None = None) -> dict[str, int]:
    """Conteggi correnti {mese, ora} su una sessione esistente (/stato).

    Non chiude la sessione: e' del chiamante. Le chiavi di periodo sono
    ora locale del server, le stesse usate da reserve_request.
    """
    now = now or datetime.now()
    month_key, hour_key = _period_keys(now)
    rows = {
        row.period_key: row.request_count
        for row in session.query(SerpApiQuotaUsage)
        .filter(SerpApiQuotaUsage.period_key.in_([month_key, hour_key]))
        .all()
    }
    return {"month": rows.get(month_key, 0), "hour": rows.get(hour_key, 0)}


def usage(session_factory=None, now: datetime | None = None) -> dict[str, int]:
    """Conteggi correnti {mese, ora} per diagnostica/test."""
    if session_factory is None:
        from db import SessionLocal
        session_factory = SessionLocal
    session = session_factory()
    try:
        return usage_from_session(session, now=now)
    finally:
        session.close()
