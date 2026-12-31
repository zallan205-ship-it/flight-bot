"""Fonte Ryanair: calendario tariffe mensile (endpoint pubblico del sito).

Una richiesta restituisce la tariffa più bassa per ogni giorno del mese per
una tratta diretta. I risultati sono messi in cache in memoria per qualche
ora: il monitoraggio weekend copre 52 settimane con poche richieste.
Endpoint non ufficiale: può cambiare o essere bloccato; gli errori sono
sollevati come ScraperError, mai mascherati da "nessun volo".
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime

from primp import Client, PrimpError
from primp import TimeoutError as PrimpTimeoutError

from diagnostics import emit
from scrapers import ScrapedPrice
from scrapers.google_flights import ScraperError

logger = logging.getLogger(__name__)

FARES_URL = "https://www.ryanair.com/api/farfnd/v4/oneWayFares"
HTTP_TIMEOUT_SECONDS = 30
CACHE_TTL_SECONDS = 6 * 3600

_client = Client(impersonate="chrome_145", impersonate_os="macos", referer=True)
_cache: dict[tuple[str, str, str], tuple[float, dict[str, dict]]] = {}
_cache_lock = threading.Lock()


def _fetch_month(origin: str, destination: str, month: str) -> dict[str, dict]:
    """Tariffe giornaliere del mese (chiave: data ISO), con cache TTL."""
    key = (origin, destination, month)
    now = time.monotonic()
    with _cache_lock:
        cached = _cache.get(key)
        if cached and now - cached[0] < CACHE_TTL_SECONDS:
            return cached[1]

    url = f"{FARES_URL}/{origin}/{destination}/cheapestPerDay"
    try:
        response = _client.get(
            url,
            params={"outboundMonthOfDate": f"{month}-01", "currency": "EUR"},
            timeout=HTTP_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        payload = response.json()
    except PrimpError as exc:
        # Timeout (incluso DNS) riconosciuto prima degli altri errori di
        # trasporto, come nel percorso Google: kind="timeout".
        is_timeout = isinstance(exc, PrimpTimeoutError)
        status = getattr(exc, "status_code", None)
        raise ScraperError(
            f"Richiesta tariffe Ryanair fallita ({type(exc).__name__})",
            status_code=status if isinstance(status, int) else None,
            timed_out=is_timeout,
            kind="timeout" if is_timeout
            else "http" if isinstance(status, int)
            else "transport",
            source="ryanair",
        ) from exc
    except Exception as exc:
        raise ScraperError(
            f"Risposta tariffe Ryanair non interpretabile ({type(exc).__name__})",
            kind="parse", source="ryanair",
        ) from exc

    fares: dict[str, dict] = {}
    for fare in payload.get("outbound", {}).get("fares", []):
        if fare.get("price") and fare.get("departureDate"):
            fares[fare["day"]] = fare
    emit("ryanair_month_fetched", stage="scrape")
    with _cache_lock:
        _cache[key] = (now, fares)
    return fares


def _leg(origin: str, destination: str, date: datetime,
         earliest_hour: int | None, latest_hour: int | None,
         earliest_minute: int | None = None,
         latest_minute: int | None = None):
    """(prezzo, orario) del volo diretto più economico del giorno, o None.

    Le fasce a minuto (minuti da mezzanotte, estremi inclusi) sono quelle
    delle tratte automatiche configurabili: per ciascun lato, se presenti
    sostituiscono il filtro orario storico e sono applicate esattamente.
    """
    fares = _fetch_month(origin, destination, date.strftime("%Y-%m"))
    fare = fares.get(date.strftime("%Y-%m-%d"))
    if not fare:
        return None
    departure = datetime.fromisoformat(fare["departureDate"])
    departure_minute = departure.hour * 60 + departure.minute
    if earliest_minute is not None:
        if departure_minute < earliest_minute:
            return None
    elif earliest_hour is not None and departure.hour < earliest_hour:
        return None
    if latest_minute is not None:
        if departure_minute > latest_minute:
            return None
    elif latest_hour is not None and departure.hour > latest_hour:
        return None
    return float(fare["price"]["value"]), departure.strftime("%H:%M")


def scrape_price(origin: str, destination: str, departure_date: datetime,
                 return_date: datetime | None = None, *,
                 earliest_departure_hour: int | None = None,
                 latest_departure_hour: int | None = None,
                 earliest_return_hour: int | None = None,
                 latest_return_hour: int | None = None,
                 earliest_departure_minute: int | None = None,
                 latest_departure_minute: int | None = None,
                 earliest_return_minute: int | None = None,
                 latest_return_minute: int | None = None,
                 direct_only: bool = True) -> ScrapedPrice | None:
    """Prezzo Ryanair diretto andata (+ ritorno), stessa interfaccia Google.

    None significa: Ryanair non vende quella tratta/data (o il volo più
    economico è fuori dalla fascia oraria richiesta).
    """
    outbound = _leg(origin, destination, departure_date,
                    earliest_departure_hour, latest_departure_hour,
                    earliest_departure_minute, latest_departure_minute)
    if outbound is None:
        return None
    price, departure_time = outbound
    return_time = None
    if return_date is not None:
        inbound = _leg(destination, origin, return_date,
                       earliest_return_hour, latest_return_hour,
                       earliest_return_minute, latest_return_minute)
        if inbound is None:
            return None
        price += inbound[0]
        return_time = inbound[1]
    return ScrapedPrice(
        price_eur=round(price, 2),
        origin=origin,
        destination=destination,
        departure_date=departure_date,
        return_date=return_date,
        source="ryanair",
        departure_time=departure_time,
        return_time=return_time,
    )
