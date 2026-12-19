"""Fonte SerpApi (motore Google Flights) per ricerche manuali.

Uso deciso da Alexander (2026-12-18):
- /cerca: fallback dopo Ryanair;
- monitoraggi manuali su tratte diverse da PSA<->CAG, max 1 controllo
  al giorno per ricerca (gate nello scheduler);
- MAI per i weekend automatici PSA<->CAG (Ryanair -> Google).

Andata/ritorno: la prima richiesta restituisce le andate con il prezzo
TOTALE round-trip; per i dettagli del ritorno serve una seconda
richiesta con `departure_token`. Alexander ha scelto di avere anche i
dettagli del ritorno: budget 2 ricerche di quota per andata/ritorno,
1 per sola andata. Ogni richiesta HTTP effettiva e' prenotata sul
contatore persistente (quota_manager) PRIMA dell'invio; le risposte in
cache (1h, chiave = tutti i parametri) non consumano quota.

Errori: None/[] solo per risposta valida senza voli. Tutto il resto e'
ScraperError con kind strutturato (config/auth/quota/http/timeout/
transport/parse/unexpected_response/internal) e source="serpapi": lo
scheduler
non ritenta mai gli errori SerpApi (niente retry indiscriminato su
429/quota, e un retry consumerebbe altra quota). La chiave non finisce
mai in messaggi, log o URL registrati.
"""
from __future__ import annotations

import functools
import logging
import math
import threading
import time
from dataclasses import dataclass
from datetime import datetime

from primp import Client, PrimpError
from primp import TimeoutError as PrimpTimeoutError

import config
import quota_manager
from diagnostics import emit
from scrapers import FlightOption, ScrapedPrice
from scrapers.google_flights import ScraperError

logger = logging.getLogger(__name__)

SEARCH_URL = "https://serpapi.com/search"
HTTP_TIMEOUT_SECONDS = 30
CACHE_TTL_SECONDS = 3600

_client = Client(impersonate="chrome_145", impersonate_os="macos", referer=True)
_cache: dict[tuple, tuple[float, dict]] = {}
_cache_lock = threading.Lock()
# Serializza le richieste identiche in corso: la seconda aspetta e poi
# trova la risposta in cache (0 quota) invece di duplicare la chiamata.
_fetch_lock = threading.Lock()
# Richieste HTTP effettivamente inviate dal thread corrente: permette allo
# scheduler di sapere se un errore e' avvenuto prima di qualsiasi invio
# (slot giornaliero da rilasciare) o dopo (tentativo consumato).
_request_state = threading.local()


def _requests_sent() -> int:
    return getattr(_request_state, "sent", 0)


def _track_requests_sent(func):
    """Annota su ScraperError quante richieste sono partite nella chiamata."""
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        start = _requests_sent()
        try:
            return func(*args, **kwargs)
        except ScraperError as error:
            error.requests_sent = _requests_sent() - start
            raise
    return wrapper


def _reset_cache() -> None:
    with _cache_lock:
        _cache.clear()


def _error(message: str, kind: str, status_code: int | None = None,
           timed_out: bool = False) -> ScraperError:
    return ScraperError(message, status_code=status_code, timed_out=timed_out,
                        kind=kind, source="serpapi")


@dataclass
class _Option:
    price_eur: float
    departure_time: str
    airlines: list[str]
    stops: int
    departure_token: str | None = None


def _params(origin: str, destination: str, departure_date: datetime,
            return_date: datetime | None, direct_only: bool,
            departure_token: str | None = None) -> dict:
    params = {
        "engine": "google_flights",
        "departure_id": origin,
        "arrival_id": destination,
        "outbound_date": departure_date.strftime("%Y-%m-%d"),
        "type": "1" if return_date else "2",  # 1=andata/ritorno, 2=sola andata
        "adults": "1",
        "currency": "EUR",
        "hl": "it",
    }
    if return_date:
        params["return_date"] = return_date.strftime("%Y-%m-%d")
    if direct_only:
        params["stops"] = "1"  # solo voli senza scali
    if departure_token:
        params["departure_token"] = departure_token
    return params


def _classify_api_error(message: str, status_code: int | None) -> str:
    text = message.lower()
    if status_code in (401, 403) or "api key" in text or "invalid key" in text:
        return "auth"
    if status_code == 429 or "quota" in text or "run out" in text \
            or "searches" in text and "limit" in text:
        return "quota"
    return "http" if status_code else "unexpected_response"


def _fetch(params: dict) -> dict:
    """GET SerpApi con cache 1h e prenotazione quota. Solleva ScraperError."""
    if not config.SERPAPI_KEY:
        raise _error(
            "SERPAPI_KEY non configurata: fonte SerpApi disabilitata, "
            "nessuna chiamata effettuata.", kind="config")

    cache_key = tuple(sorted(params.items()))
    now = time.monotonic()
    with _cache_lock:
        cached = _cache.get(cache_key)
        if cached and now - cached[0] < CACHE_TTL_SECONDS:
            emit("serpapi_cache_hit", stage="scrape")
            return cached[1]

    with _fetch_lock:
        # Ricontrolla: una richiesta identica in corso puo' averla riempita.
        now = time.monotonic()
        with _cache_lock:
            cached = _cache.get(cache_key)
            if cached and now - cached[0] < CACHE_TTL_SECONDS:
                emit("serpapi_cache_hit", stage="scrape")
                return cached[1]

        try:
            quota_manager.reserve_request()
        except quota_manager.QuotaExceeded as exc:
            emit("serpapi_quota_exceeded", stage="scrape")
            raise _error(str(exc), kind="quota") from None
        except Exception as exc:
            # DB quota irraggiungibile: nessuna richiesta inviata, errore
            # tipizzato senza dettagli interni verso log/Telegram.
            emit("serpapi_quota_store_error", stage="scrape")
            raise _error(
                "Contatore quota SerpApi non raggiungibile "
                f"({type(exc).__name__}): nessuna chiamata effettuata.",
                kind="internal") from None

        emit("serpapi_request", stage="scrape")
        _request_state.sent = _requests_sent() + 1
        try:
            response = _client.get(
                SEARCH_URL,
                params={**params, "api_key": config.SERPAPI_KEY},
                timeout=HTTP_TIMEOUT_SECONDS,
            )
        except PrimpError as exc:
            is_timeout = isinstance(exc, PrimpTimeoutError)
            raise _error(
                f"Richiesta SerpApi fallita ({type(exc).__name__})",
                kind="timeout" if is_timeout else "transport",
                timed_out=is_timeout,
                # from None: la catena originale puo' contenere l'URL con
                # la chiave SerpApi e non deve finire nei log.
            ) from None

        status = getattr(response, "status_code", None)
        if isinstance(status, int) and not 200 <= status < 300:
            # Stato prima del body: un 429 con body "nessun risultato" o
            # non JSON resta un errore, mai un vuoto da mettere in cache.
            raise _error(
                f"SerpApi ha risposto con errore HTTP {status}",
                kind=_classify_api_error("", status), status_code=status)
        try:
            payload = response.json()
        except Exception as exc:
            raise _error(
                f"Risposta SerpApi non JSON ({type(exc).__name__})",
                kind="parse",
                status_code=status if isinstance(status, int) else None,
            ) from None
        if not isinstance(payload, dict):
            raise _error("Risposta SerpApi inattesa (non un oggetto JSON)",
                         kind="unexpected_response",
                         status_code=status if isinstance(status, int) else None)

        api_error = payload.get("error")
        if api_error:
            message = str(api_error)
            if "hasn't returned any results" in message \
                    or "has not returned any results" in message:
                payload = {"best_flights": [], "other_flights": []}
            else:
                # Il messaggio del provider non contiene la chiave; lo
                # classifichiamo senza registrarlo per intero nei log.
                raise _error(
                    "SerpApi ha risposto con un errore",
                    kind=_classify_api_error(
                        message, status if isinstance(status, int) else None),
                    status_code=status if isinstance(status, int) else None,
                )
        # Solo risposte validate in cache: un payload malformato non deve
        # avvelenare la cache per un'ora. Il filtro orari resta locale.
        _parse_options(payload)
        with _cache_lock:
            _cache[cache_key] = (time.monotonic(), payload)
        return payload


def _parse_options(payload: dict) -> list[_Option]:
    """Opzioni da best_flights+other_flights, ordinate per prezzo.

    Item senza prezzo o senza segmenti/orario vengono scartati; se la
    risposta dichiara risultati ma nessuno e' interpretabile e' un
    errore di parsing, non "nessun volo".
    """
    raw_items = []
    for key in ("best_flights", "other_flights"):
        if key not in payload:
            continue
        value = payload[key]
        if not isinstance(value, list):
            raise _error(
                f"Risposta SerpApi con {key} non lista",
                kind="unexpected_response")
        raw_items.extend(value)
    if not raw_items:
        if "best_flights" not in payload and "other_flights" not in payload:
            raise _error(
                "Risposta SerpApi senza best_flights/other_flights",
                kind="unexpected_response")
        return []

    options: list[_Option] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        price = item.get("price")
        segments = item.get("flights")
        if isinstance(price, bool) or not isinstance(price, (int, float)) \
                or not isinstance(segments, list) or not segments:
            continue
        try:
            price_eur = float(price)
        except OverflowError:
            continue
        if not math.isfinite(price_eur):
            continue
        first = segments[0] if isinstance(segments[0], dict) else {}
        departure = first.get("departure_airport")
        if not isinstance(departure, dict):
            continue
        time_text = str(departure.get("time") or "")
        # Formato atteso "2026-12-25 09:30".
        try:
            departure_time = datetime.strptime(
                time_text, "%Y-%m-%d %H:%M").strftime("%H:%M")
        except ValueError:
            continue
        airlines = sorted({
            str(seg.get("airline")) for seg in segments
            if isinstance(seg, dict) and seg.get("airline")
        })
        token = item.get("departure_token")
        options.append(_Option(
            price_eur=price_eur,
            departure_time=departure_time,
            airlines=airlines,
            stops=len(segments) - 1,
            departure_token=token if isinstance(token, str) and token else None,
        ))
    if not options:
        raise _error(
            "Risultati SerpApi presenti ma nessuno interpretabile",
            kind="parse")
    options.sort(key=lambda o: o.price_eur)
    return options


def _filter(options: list[_Option], direct_only: bool,
            earliest_hour: int | None, latest_hour: int | None,
            earliest_minute: int | None = None,
            latest_minute: int | None = None) -> list[_Option]:
    # Per ciascun lato, il limite a minuto (tratte automatiche) sostituisce
    # quello orario, come nelle altre fonti.
    result = []
    for option in options:
        if direct_only and option.stops != 0:
            continue
        hour = int(option.departure_time[:2])
        minute = hour * 60 + int(option.departure_time[3:5])
        if earliest_minute is not None:
            if minute < earliest_minute:
                continue
        elif earliest_hour is not None and hour < earliest_hour:
            continue
        if latest_minute is not None:
            if minute > latest_minute:
                continue
        elif latest_hour is not None and hour > latest_hour:
            continue
        result.append(option)
    return result


def _round_trip(origin, destination, departure_date, return_date,
                direct_only, earliest_departure_hour, latest_departure_hour,
                earliest_return_hour, latest_return_hour,
                earliest_departure_minute=None, latest_departure_minute=None,
                earliest_return_minute=None, latest_return_minute=None):
    """(andata scelta, opzioni ritorno) o None se nessun volo valido.

    Prima richiesta: andate con prezzo totale. Seconda richiesta con il
    departure_token dell'andata piu' economica che rispetta i filtri:
    opzioni di ritorno con prezzo totale e orario di ritorno.
    """
    payload = _fetch(_params(origin, destination, departure_date,
                             return_date, direct_only))
    outbound = _filter(_parse_options(payload), direct_only,
                       earliest_departure_hour, latest_departure_hour,
                       earliest_departure_minute, latest_departure_minute)
    if not outbound:
        return None
    chosen = outbound[0]
    if not chosen.departure_token:
        raise _error(
            "Risposta SerpApi andata/ritorno senza departure_token: "
            "dettagli del ritorno non recuperabili",
            kind="unexpected_response")
    return_payload = _fetch(_params(
        origin, destination, departure_date, return_date, direct_only,
        departure_token=chosen.departure_token))
    returns = _filter(_parse_options(return_payload), direct_only,
                      earliest_return_hour, latest_return_hour,
                      earliest_return_minute, latest_return_minute)
    if not returns:
        return None
    return chosen, returns


@_track_requests_sent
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
                 direct_only: bool = False) -> ScrapedPrice | None:
    """Prezzo SerpApi piu' economico, stessa interfaccia Google/Ryanair.

    None = risposta valida senza voli (o fuori fascia oraria).
    Andata/ritorno consuma 2 ricerche (dettagli ritorno inclusi).
    """
    if return_date is None:
        payload = _fetch(_params(origin, destination, departure_date,
                                 None, direct_only))
        options = _filter(_parse_options(payload), direct_only,
                          earliest_departure_hour, latest_departure_hour,
                          earliest_departure_minute, latest_departure_minute)
        if not options:
            return None
        best = options[0]
        return ScrapedPrice(
            price_eur=round(best.price_eur, 2), origin=origin,
            destination=destination, departure_date=departure_date,
            return_date=None, source="serpapi",
            departure_time=best.departure_time, return_time=None)

    result = _round_trip(origin, destination, departure_date, return_date,
                         direct_only, earliest_departure_hour,
                         latest_departure_hour, earliest_return_hour,
                         latest_return_hour, earliest_departure_minute,
                         latest_departure_minute, earliest_return_minute,
                         latest_return_minute)
    if result is None:
        return None
    outbound, returns = result
    best_return = returns[0]
    return ScrapedPrice(
        price_eur=round(best_return.price_eur, 2), origin=origin,
        destination=destination, departure_date=departure_date,
        return_date=return_date, source="serpapi",
        departure_time=outbound.departure_time,
        return_time=best_return.departure_time)


@_track_requests_sent
def search_options(origin: str, destination: str, departure_date: datetime,
                   return_date: datetime | None = None,
                   max_results: int = 6) -> list[FlightOption]:
    """Opzioni senza scali per /cerca, stessa interfaccia Google.

    Sola andata: opzioni dalla prima (unica) richiesta. Andata/ritorno:
    2 richieste totali — andata piu' economica e le sue opzioni di
    ritorno — per non consumare una ricerca per ogni combinazione.
    """
    if return_date is None:
        payload = _fetch(_params(origin, destination, departure_date,
                                 None, direct_only=True))
        options = _filter(_parse_options(payload), True, None, None)
        return [
            FlightOption(price_eur=round(o.price_eur, 2),
                         departure_time=o.departure_time, return_time=None,
                         airlines=o.airlines)
            for o in options[:max_results]
        ]

    result = _round_trip(origin, destination, departure_date, return_date,
                         True, None, None, None, None)
    if result is None:
        return []
    outbound, returns = result
    return [
        FlightOption(
            price_eur=round(r.price_eur, 2),
            departure_time=outbound.departure_time,
            return_time=r.departure_time,
            airlines=sorted(set(outbound.airlines) | set(r.airlines)),
        )
        for r in returns[:max_results]
    ]
