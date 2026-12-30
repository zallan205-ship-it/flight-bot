"""
Forza un ciclo di scraping adesso, invece di aspettare che scatti da solo
(ogni 180 minuti). Utile per verificare che tutto funzioni end-to-end senza
aspettare ore. Scrive nel database e può mandare alert su Telegram esattamente
come farebbe il ciclo automatico.

Di default testa solo i primi LIMITE monitoraggi attivi, non tutti i 156
automatici in una volta — tante richieste reali a Google tutte insieme, al primo vero test,
rischiano di farti rallentare/bloccare temporaneamente. Alza LIMITE (o mettilo
a None per "tutti") solo dopo aver verificato che i primi vanno bene.

Uso: python run_scrape_once.py
"""
import asyncio
from datetime import datetime

from db import SessionLocal, init_db
from models import MonitoredSearch, MonitorType
from scrapers.google_flights import scrape_price as scrape_google
from alerts import maybe_send_alert
from telegram import Bot
from config import TELEGRAM_BOT_TOKEN
from logging_setup import configure_logging

configure_logging()

LIMITE = 3  # numero di monitoraggi da testare. Metti a None per farli tutti.


def scrape_filters(search):
    """Filtri di scraping allineati al ciclo automatico (scheduler).

    Fasce orarie salvate sulla ricerca (per le automatiche quelle della
    configurazione /automatiche, a precisione di minuto); i soli voli
    diretti sono richiesti soltanto per le automatiche, come in
    scheduler.py.
    """
    return {
        "earliest_departure_hour": getattr(search, "earliest_departure_hour", None),
        "latest_departure_hour": getattr(search, "latest_departure_hour", None),
        "earliest_return_hour": getattr(search, "earliest_return_hour", None),
        "latest_return_hour": getattr(search, "latest_return_hour", None),
        "earliest_departure_minute": getattr(search, "earliest_departure_minute", None),
        "latest_departure_minute": getattr(search, "latest_departure_minute", None),
        "earliest_return_minute": getattr(search, "earliest_return_minute", None),
        "latest_return_minute": getattr(search, "latest_return_minute", None),
        "direct_only": search.monitor_type == MonitorType.AUTO_WEEKEND,
    }


def _lock_search_if_unchanged(session, search, fingerprint):
    """Blocca la riga e riverifica l'impronta prima del commit.

    Senza lock resta una finestra tra rilettura e commit in cui una
    /modifica o /elimina concorrente puo' committare e lo snapshot
    vecchio finisce sulla configurazione nuova (review CodeRabbit
    PR #21). SELECT ... FOR UPDATE (PostgreSQL in produzione; su
    SQLite e' un no-op) tiene la riga fino al commit/rollback della
    transazione. Ritorna la ricerca bloccata, o None se cambiata
    (transazione da annullare a cura del chiamante).
    """
    from scheduler import _search_fingerprint
    locked = (session.query(MonitoredSearch)
              .filter_by(id=search.id)
              .populate_existing()
              .with_for_update()
              .first())
    if locked is None or _search_fingerprint(locked) != fingerprint:
        return None
    return locked


async def main():
    # Come main.py: crea/migra lo schema (es. colonna alert_sent.alert_type)
    # prima di scrivere snapshot/alert, anche se il servizio non e' mai partito
    # con questa versione del codice.
    init_db()
    session = SessionLocal()
    bot = Bot(token=TELEGRAM_BOT_TOKEN)
    try:
        query = session.query(MonitoredSearch).filter_by(active=True)
        searches = query.limit(LIMITE).all() if LIMITE else query.all()

        print(f"Testo {len(searches)} monitoraggi...\n")

        for search in searches:
            # Rilettura da DB prima del controllo: senza refresh,
            # una disattivazione committata da un'altra sessione
            # durante lo scraping precedente non si vedrebbe (gli
            # oggetti caricati restano in cache se non c'e' stato un
            # rollback a scadere tutto) e lo snapshot finirebbe
            # nello storico di un monitoraggio eliminato (review
            # CodeRabbit PR #21). Il lock finale copre i cambi
            # durante lo scraping di questa ricerca.
            session.refresh(search)
            if not search.active:
                print(f"  Monitoraggio disattivato, salto: {search.flight_key}")
                continue
            days_before = (search.departure_date.date()
                           - datetime.now().date()).days
            print(f"- {search.flight_key}: {search.origin} -> {search.destination}, "
                  f"andata {search.departure_date:%d/%m/%Y}...")

            # Impronta prima dello scraping: se /modifica o /elimina
            # committano mentre lo scraper e' in volo, il risultato
            # vecchio va scartato, non salvato sulle nuove date
            # (review CodeRabbit PR #21, come nello scheduler).
            from scheduler import _search_fingerprint
            fingerprint = _search_fingerprint(search)
            try:
                result = scrape_google(
                    search.origin, search.destination,
                    search.departure_date, search.return_date,
                    **scrape_filters(search),
                )
            except Exception as e:
                print(f"  ERRORE: {e}")
                continue

            if result is None:
                print("  Nessun risultato (volo non ancora rilasciato, o nessun volo nella fascia oraria)")
                continue

            print(f"  Trovato: {result.price_eur}€ alle {result.departure_time}")
            search = _lock_search_if_unchanged(session, search, fingerprint)
            if search is None:
                session.rollback()
                print("  Risultato scartato: monitoraggio modificato o "
                      "eliminato durante lo scraping.")
                continue

            from models import PriceSnapshot
            snapshot = PriceSnapshot(
                search_id=search.id, source="google_flights",
                price_eur=result.price_eur, days_before_departure=days_before,
                departure_time=result.departure_time, return_time=result.return_time,
                search_departure_date=search.departure_date,
                search_return_date=search.return_date,
                search_red_period_name=search.red_period_name,
            )
            session.add(snapshot)
            session.commit()

            await maybe_send_alert(session, bot, search, snapshot)

        print("\nFatto. Controlla il database con la query SQL di prima per vedere le righe salvate.")
    finally:
        session.close()


if __name__ == "__main__":
    asyncio.run(main())
