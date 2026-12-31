"""
Scraper per Google Flights basato su `fast-flights` (https://github.com/AWeirdDev/fast-flights,
pacchetto PyPI `fast-flights`).

A differenza di un approccio con Playwright + selettori CSS, questa libreria non
fa scraping del DOM visibile: replica la richiesta HTTP che Google Flights usa
internamente e legge i dati grezzi (JSON) che Google incorpora in un tag
<script> della pagina di risultati.

--- SCOPERTA IMPORTANTE (dopo test reali) sulla struttura andata+ritorno ---
Una query "round-trip" combinata restituisce, per ogni itinerario, un prezzo
totale ma la lista dei segmenti di volo (`flights`) contiene SOLO le tappe
dell'andata — il ritorno non è rappresentato affatto in quella struttura.
Verificato con dati reali: un volo diretto andata+ritorno risultava avere
`len(flights) == 1`, non 2 come inizialmente presunto (e documentato come
assunzione non verificata nella versione precedente di questo file). Questo
significa che da una query round-trip combinata non si può in generale
recuperare né l'orario di ritorno né distinguere in modo affidabile "diretto"
da "con scalo" per la tappa di ritorno.

Soluzione adottata: andata e ritorno vengono interrogate come DUE ricerche
"one-way" separate e indipendenti. Il prezzo totale riportato è la somma delle
due tariffe one-way più economiche (che rispettano gli eventuali filtri di
orario/scali). Per compagnie low-cost a tariffazione indipendente per tratta
(il caso osservato: Ryanair su tutte le rotte testate), questo prezzo coincide
con quello reale o gli è molto vicino. Per compagnie con veri sconti
andata+ritorno "impacchettati", il totale calcolato così potrebbe risultare
leggermente più alto del prezzo combinato reale di Google — un compromesso
consapevole in cambio di dati corretti e completi per entrambe le tratte
(orario reale, distinzione diretto/scalo affidabile per ciascuna tappa).

Filtro orario: `FlightQuery` supporta nativamente `earliest_departure_hour` e
`latest_departure_hour`, inclusi nella richiesta a Google stesso (non è un
filtro fatto in locale sui risultati).

Muro di consenso cookie UE: per i visitatori dall'Unione Europea, la prima
richiesta a Google Flights viene rediretta a una pagina di consenso
(consent.google.com) invece dei risultati. La soluzione funzionante,
verificata con un test reale: individuare il modulo "Accetta" nella pagina di
consenso e inviarlo via POST, come farebbe un browser al click dell'utente.
Il cookie ottenuto viene poi riusato per tutte le richieste successive nello
stesso processo (client HTTP condiviso a livello di modulo).
"""
from dataclasses import dataclass
from datetime import datetime
import hashlib
import logging
import os
from pathlib import Path
import secrets
import stat
import threading
import time
from urllib.parse import urlsplit

from primp import Client, PrimpError
from primp import TimeoutError as PrimpTimeoutError
from selectolax.lexbor import LexborHTMLParser
from fast_flights import FlightQuery, Passengers, create_filter
from fast_flights.parser import parse
from fast_flights.exceptions import FlightsNotFound

from . import ScrapedPrice, FlightOption
from diagnostics import current_fields, diagnostic_context, emit, emit_exception

GOOGLE_FLIGHTS_URL = "https://www.google.com/travel/flights"

# Limite di tempo per OGNI richiesta HTTP (GET dei risultati, POST del consenso).
# primp lo applica all'intera richiesta, corpo della risposta compreso; allo
# scadere solleva primp.TimeoutError, che _request() converte in ScraperError.
# Senza questo limite una richiesta rimasta appesa bloccherebbe senza fine il
# chiamante (bot o scheduler).
HTTP_TIMEOUT_SECONDS = 30
CAPTURE_MAX_BYTES = 5 * 1024 * 1024

# Cooldown dopo un consent_required: finché Google richiede una scelta di
# consenso, ogni ricerca del ciclo rifarebbe la stessa richiesta scaricando
# la pagina di consenso (~885 KB) senza possibilità di successo. Per questo
# periodo le chiamate sollevano subito ScraperError consent_required senza
# richiesta HTTP; scaduto il cooldown si riprova normalmente (il consenso
# potrebbe nel frattempo essere stato risolto o Google aver cambiato rotta).
CONSENT_COOLDOWN_SECONDS = 6 * 3600
_consent_cooldown_until = 0.0  # time.monotonic() di scadenza, 0 = nessun cooldown
_consent_cooldown_lock = threading.Lock()


def _consent_cooldown_active() -> bool:
    with _consent_cooldown_lock:
        return time.monotonic() < _consent_cooldown_until


def _start_consent_cooldown() -> None:
    global _consent_cooldown_until
    with _consent_cooldown_lock:
        _consent_cooldown_until = time.monotonic() + CONSENT_COOLDOWN_SECONDS


def _reset_consent_cooldown() -> None:
    """Azzera il cooldown (usato dai test per non filtrare stato tra casi)."""
    global _consent_cooldown_until
    with _consent_cooldown_lock:
        _consent_cooldown_until = 0.0


def _capture_search_script(html: str) -> None:
    """Capture script.ds:1 once per leg for the selected scheduled search."""
    configured_id = os.environ.get("FLIGHTBOT_CAPTURE_SEARCH_ID")
    if not configured_id:
        return
    fields = current_fields()
    leg = fields.get("leg")
    if fields.get("operation") != "scheduled_search" or leg not in {"outbound", "return"}:
        return
    emit("capture_requested")
    if not configured_id.isdecimal() or configured_id != str(fields.get("search_id", "")):
        emit("capture_skipped_search_id", capture_status="skipped")
        return
    try:
        parser = LexborHTMLParser(html)
        script = parser.css_first(r"script.ds\:1")
        if script is None:
            emit("capture_script_missing", capture_status="missing")
            return
        content = script.text()
        encoded = content.encode("utf-8")
        if len(encoded) > CAPTURE_MAX_BYTES:
            emit("capture_too_large", capture_status="too_large")
            return
        directory = Path(os.environ.get(
            "FLIGHTBOT_CAPTURE_DIR",
            str(Path.home() / ".local" / "state" / "flight-bot" / "captures"),
        )).absolute()
        # Traverse using directory descriptors so symlinks are rejected and
        # later path replacements cannot redirect the write.
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        current_fd = os.open(directory.anchor, flags)
        try:
            for name in directory.parts[1:]:
                try:
                    next_fd = os.open(name, flags, dir_fd=current_fd)
                except FileNotFoundError:
                    try:
                        os.mkdir(name, mode=0o700, dir_fd=current_fd)
                    except FileExistsError:
                        pass
                    next_fd = os.open(name, flags, dir_fd=current_fd)
                os.close(current_fd)
                current_fd = next_fd
            directory_info = os.fstat(current_fd)
            if (not stat.S_ISDIR(directory_info.st_mode)
                    or directory_info.st_uid != os.getuid()
                    or stat.S_IMODE(directory_info.st_mode) != 0o700):
                raise PermissionError("capture directory is not private")
            filename = f"google-flights-{fields['search_id']}-{leg}.json"
            temporary = f".capture-{secrets.token_hex(16)}.tmp"
            fd = None
            temporary_created = False
            try:
                # Create privately under the already-verified directory. The
                # final name remains absent until the complete file is closed.
                fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                             getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=current_fd)
                temporary_created = True
                try:
                    output = os.fdopen(fd, "wb")
                except Exception:
                    os.close(fd)
                    fd = None
                    raise
                fd = None  # fdopen owns the descriptor from here on.
                with output:
                    output.write(encoded)
                try:
                    # A hard link publishes atomically and fails if filename
                    # already exists; unlike rename/replace it cannot clobber.
                    os.link(temporary, filename, src_dir_fd=current_fd,
                            dst_dir_fd=current_fd, follow_symlinks=False)
                except FileExistsError:
                    emit("capture_already_exists", capture_status="already_exists")
                    try:
                        os.unlink(temporary, dir_fd=current_fd)
                    except OSError:
                        emit("capture_cleanup_error", capture_status="cleanup_error")
                    return
                emit("capture_saved", capture_status="saved")
                try:
                    os.unlink(temporary, dir_fd=current_fd)
                except OSError:
                    # Publication succeeded: a stale temporary is a cleanup
                    # issue, not a failed capture. Keep the diagnostic generic
                    # so neither paths nor exception text reach the logs.
                    emit("capture_cleanup_error", capture_status="cleanup_error")
            except Exception:
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                if temporary_created:
                    try:
                        os.unlink(temporary, dir_fd=current_fd)
                    except OSError:
                        emit("capture_cleanup_error", capture_status="cleanup_error")
                raise
        finally:
            os.close(current_fd)
    except Exception as exc:
        # Diagnostic capture must never change the scrape result or leak the
        # response body through exception text/logging.
        emit_exception("capture_write_error", exc, capture_status="write_error")

# Un solo client, riusato tra le chiamate: dopo il primo superamento del muro
# di consenso, il cookie ottenuto resta valido per tutte le richieste
# successive nello stesso processo (cookie_store=True), evitando di rifare
# l'intero handshake di consenso a ogni singolo volo controllato.
_client = Client(
    impersonate="chrome_145",
    impersonate_os="macos",
    referer=True,
    cookie_store=True,
)


class ScraperError(RuntimeError):
    """
    Errore TECNICO durante il recupero o l'analisi di una pagina Google Flights
    (rete, risposta HTTP 4xx/5xx, consenso, pagina non interpretabile, risposta
    di errore di Google segnalata da fast-flights con FlightsNotFound).

    NON significa "nessun volo trovato": una risposta VALIDA senza voli resta
    [] / None secondo il contratto di search_leg / scrape_price /
    search_options. Estende RuntimeError perche' il codice di consenso
    sollevava gia' RuntimeError. L'eccezione originale e' sempre disponibile
    in `__cause__`.

    Due attributi opzionali dicono, senza che il chiamante debba conoscere i
    dettagli di primp, SE l'errore e' di tipo temporaneo:
      status_code : status HTTP della risposta (int), se l'errore e' HTTP 4xx/5xx
      timed_out   : True se la richiesta e' scaduta (timeout)
    Valgono None / False in tutti gli altri casi (parser, consenso strutturale,
    FlightsNotFound, errori di connessione...).

    `kind` classifica l'errore in modo strutturato, per log e policy senza
    leggere il messaggio: "consent_required", "http", "timeout", "transport",
    "parse", "unexpected_response", "flights_not_found", "unknown". Se non
    passato viene dedotto da consent_required / timed_out / status_code.
    """

    def __init__(self, message: str = "", *, status_code: int | None = None,
                 timed_out: bool = False, consent_required: bool = False,
                 kind: str | None = None, source: str | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.timed_out = timed_out
        # True quando Google richiede una scelta di consenso: non è un
        # errore temporaneo e non va ritentato né aggirato automaticamente.
        self.consent_required = consent_required
        if kind is None:
            if consent_required:
                kind = "consent_required"
            elif timed_out:
                kind = "timeout"
            elif status_code is not None:
                kind = "http"
            else:
                kind = "unknown"
        self.kind = kind
        # Fonte che ha sollevato l'errore ("google_flights", "ryanair"
        # o "serpapi", impostata da ogni provider): la policy retry
        # dello scheduler la usa per non ritentare mai richieste che
        # consumano quota, il registro esiti (check_events) per
        # attribuire il tentativo alla fonte giusta.
        self.source = source


def _request(method: str, url: str, **kwargs):
    """
    GET/POST con il client condiviso. Un errore di rete (timeout, connessione,
    DNS...) o una risposta HTTP 4xx/5xx solleva ScraperError e non arriva mai
    al parser: primp, di suo, restituisce le risposte 429/503 come se fossero
    normali, quindi lo status va controllato esplicitamente.
    Ogni richiesta ha un limite di HTTP_TIMEOUT_SECONDS secondi.
    """
    try:
        response = getattr(_client, method)(url, timeout=HTTP_TIMEOUT_SECONDS, **kwargs)
    except PrimpError as exc:
        emit_exception("http_transport_error", exc, stage="http_" + method.lower())
        raise ScraperError(
            f"Richiesta {method.upper()} a Google fallita ({type(exc).__name__})",
            timed_out=isinstance(exc, PrimpTimeoutError),    # include DNSTimeoutError
            kind="timeout" if isinstance(exc, PrimpTimeoutError) else "transport",
            source="google_flights",
        ) from exc
    try:
        response.raise_for_status()
    except PrimpError as exc:
        status = getattr(response, "status_code", None)
        emit_exception("http_status_error", exc, stage="http_" + method.lower(),
                       status_code=status if isinstance(status, int) else None)
        raise ScraperError(
            f"Google ha risposto con errore HTTP "
            f"{getattr(response, 'status_code', '?')} alla richiesta {method.upper()}",
            status_code=status if isinstance(status, int) else None,
            kind="http", source="google_flights",
        ) from exc
    try:
        final_host = urlsplit(getattr(response, "url", "")).hostname
        consent_redirect = final_host == "consent.google.com"
        emit("http_response", stage="http_" + method.lower(),
             status_code=getattr(response, "status_code", None)
             if type(getattr(response, "status_code", None)) is int else None,
             consent_redirect=consent_redirect)
    except Exception:
        pass
    return response


@dataclass
class LegOption:
    """Una singola opzione per UNA tratta (sola andata o solo ritorno)."""
    price_eur: float
    time: str
    airlines: list[str]
    stops: int  # 0 = diretto


def _response_text(response) -> str:
    """
    Legge il corpo della risposta. primp lo legge in modo pigro: un TIMEOUT puo' scattare
    proprio qui, dopo che _request() e' gia' tornata. Senza questa normalizzazione
    uscirebbe come errore grezzo e search_leg lo avvolgerebbe in un ScraperError generico
    (timed_out=False), quindi non ritentabile.

    Solo i timeout vengono normalizzati. Gli altri errori di lettura (es. DecodeError per
    un corpo troncato) NON si toccano: la loro classificazione resta quella di prima.
    """
    try:
        body = response.text
    except PrimpTimeoutError as exc:             # include DNSTimeoutError
        emit_exception("response_read_error", exc, stage="response_read")
        raise ScraperError(
            f"Lettura della risposta di Google fallita ({type(exc).__name__})",
            timed_out=True,
            kind="timeout", source="google_flights",
        ) from exc
    except Exception as exc:
        emit_exception("response_read_error", exc, stage="response_read")
        raise
    try:
        encoded = body.encode("utf-8", errors="replace")
        emit("response_read", stage="response_read", response_bytes=len(encoded),
             body_sha256=hashlib.sha256(encoded).hexdigest(),
             has_expected_marker='class="ds:1"' in body or "AF_initDataCallback" in body)
        if not body:
            emit("response_anomaly", level=logging.WARNING, stage="response_read",
                 has_expected_marker=False)
    except Exception:
        pass
    return body



def _fetch_html(query) -> str:
    if _consent_cooldown_active():
        emit("consent_cooldown", level=logging.WARNING, stage="consent_detect")
        raise ScraperError(
            "Google richiede una scelta di consenso (cooldown attivo): "
            "ricerca interrotta senza richiesta HTTP.",
            consent_required=True, source="google_flights",
        )
    response = _request("get", GOOGLE_FLIGHTS_URL, params=query.params())

    if urlsplit(response.url).hostname == "consent.google.com":
        # Pagina di consenso (oggi JS-driven, senza form HTML): la scelta
        # spetta all'utente, non va simulata né aggirata. Leggiamo il body
        # solo per la diagnostica strutturata, poi fermiamo la ricerca
        # senza POST, senza retry e senza produrre prezzi falsi.
        emit("consent_redirect", stage="consent_detect")
        # Cooldown armato PRIMA di leggere il body: se la lettura va in
        # timeout, il cooldown resta comunque attivo e la prossima
        # ricerca non riscarica la pagina di consenso.
        _start_consent_cooldown()
        _response_text(response)
        emit("consent_required", level=logging.WARNING, stage="consent_detect")
        raise ScraperError(
            "Google richiede una scelta di consenso: ricerca interrotta "
            "senza inviare alcuna accettazione automatica.",
            consent_required=True, source="google_flights",
        )

    return _response_text(response)


def _format_time(time_tuple: tuple[int, int] | None) -> str | None:
    if time_tuple is None:
        return None
    hour, minute = time_tuple
    return f"{hour:02d}:{minute:02d}"


def _build_one_way_query(origin: str, destination: str, date: datetime,
                          earliest_hour: int | None = None,
                          latest_hour: int | None = None):
    flight = FlightQuery(
        date=date.strftime("%Y-%m-%d"),
        from_airport=origin, to_airport=destination,
        earliest_departure_hour=earliest_hour,
        latest_departure_hour=latest_hour,
    )
    return create_filter(
        flights=[flight],
        trip="one-way",
        seat="economy",
        passengers=Passengers(adults=1),
        language="it",
        currency="EUR",
    )


def search_leg(origin: str, destination: str, date: datetime,
               earliest_hour: int | None = None,
               latest_hour: int | None = None,
               direct_only: bool = False,
               max_results: int | None = None,
               earliest_minute: int | None = None,
               latest_minute: int | None = None) -> list[LegOption]:
    """
    Cerca le opzioni per UNA sola tratta (sola andata), ordinate per prezzo
    crescente. È la funzione di base su cui si appoggiano sia scrape_price()
    (che prende solo la più economica) sia search_options() per /cerca (che
    ne mostra diverse per costruire le combinazioni andata×ritorno).

    Le fasce a minuto (minuti da mezzanotte, estremi inclusi, tratte
    automatiche configurabili) sono applicate esattamente sulle opzioni:
    la query a Google conosce solo le ore, quindi viene allargata all'ora
    contenente il limite e il taglio preciso avviene qui sotto.

    Risposta valida senza voli -> []. Errore tecnico (rete, HTTP, consenso,
    parsing, risposta di errore di Google = FlightsNotFound) -> ScraperError:
    i due casi non vanno mai confusi.
    """
    # Per ciascun lato, il limite a minuto (se presente) sostituisce
    # quello orario: la query chiede l'ora che lo contiene.
    query_earliest_hour = (earliest_minute // 60
                           if earliest_minute is not None else earliest_hour)
    # Limite superiore allargato di un'ora: non e' verificato se Google
    # tratti latest_departure_hour=7 come entro le 07:00 o le 07:59, e
    # con 07:00 i voli 07:15/07:30 (fascia default lunedi') sparirebbero
    # prima del post-filtro locale, che resta il taglio esatto. Per una
    # fascia che finisce nell'ultima ora (23:xx) non c'e' un'ora oltre
    # da chiedere: il limite superiore va omesso dalla query, sempre
    # con post-filtro locale esatto.
    if latest_minute is None:
        query_latest_hour = latest_hour
    elif latest_minute // 60 >= 23:
        query_latest_hour = None
    else:
        query_latest_hour = latest_minute // 60 + 1
    query = _build_one_way_query(origin, destination, date,
                                 query_earliest_hour, query_latest_hour)

    has_marker = None
    try:
        html = _fetch_html(query)
        _capture_search_script(html)
        has_marker = 'class="ds:1"' in html or "AF_initDataCallback" in html
        if not has_marker:
            emit("parse_anomaly", level=logging.WARNING, stage="parse",
                 has_expected_marker=False)
        emit("parse_started", stage="parse")
        result = parse(html)
        emit("parse_completed", stage="parse", has_expected_marker=has_marker)
        if not result and not has_marker:
            # Una risposta valida senza voli contiene comunque lo script
            # ds:1 / AF_initDataCallback (verificato nei fixture): una
            # pagina senza marker e senza risultati non è "nessun volo",
            # è una risposta inattesa (blocco, captcha, cambio formato).
            raise ScraperError(
                "Risposta di Google Flights senza i marker attesi e senza "
                "risultati: non è una risposta valida senza voli",
                kind="unexpected_response", source="google_flights",
            )
    except FlightsNotFound as exc:
        emit_exception("parse_anomaly", exc, stage="parse")
        # fast-flights solleva FlightsNotFound quando Google risponde con un
        # payload di errore ("errorHasStatus: true"), NON quando la ricerca e'
        # valida ma senza voli: in quel caso parse() restituisce una lista
        # vuota. Quindi qui e' un errore tecnico, mai un [] silenzioso. Non
        # distinguiamo (ancora) rate limit, anti-bot, query invalida ecc.
        raise ScraperError(
            "Google Flights ha risposto con un errore (FlightsNotFound / "
            f"errorHasStatus: {exc}); non e' una risposta valida senza voli",
            kind="flights_not_found", source="google_flights",
        ) from exc
    except ScraperError:
        raise
    except Exception as exc:
        emit_exception("unexpected_scraper_exception", exc, stage="parse_or_fetch")
        # Pagina senza marker che il parser non riesce nemmeno a leggere:
        # è una risposta inattesa, non un errore di parsing di una pagina
        # valida. Entrambi i kind restano non ritentabili.
        raise ScraperError(
            f"Analisi della pagina Google Flights fallita ({type(exc).__name__})",
            kind="unexpected_response" if has_marker is False else "parse",
            source="google_flights",
        ) from exc

    opzioni = []
    for f in result:
        stops = len(f.flights) - 1
        if direct_only and stops != 0:
            continue
        if not f.flights:
            continue
        departure_time = f.flights[0].departure.time
        if departure_time is not None:
            departure_minute = departure_time[0] * 60 + departure_time[1]
            if (earliest_minute is not None
                    and departure_minute < earliest_minute):
                continue
            if latest_minute is not None and departure_minute > latest_minute:
                continue
        elif earliest_minute is not None or latest_minute is not None:
            # Senza orario non si puo' verificare la fascia a minuto:
            # l'opzione non viene accettata come se fosse dentro.
            continue
        opzioni.append(LegOption(
            price_eur=float(f.price),
            time=_format_time(f.flights[0].departure.time),
            airlines=f.airlines,
            stops=stops,
        ))

    opzioni.sort(key=lambda o: o.price_eur)
    return opzioni[:max_results] if max_results else opzioni


def scrape_price(origin: str, destination: str, departure_date: datetime,
                  return_date: datetime | None = None,
                  earliest_departure_hour: int | None = None,
                  latest_departure_hour: int | None = None,
                  earliest_return_hour: int | None = None,
                  latest_return_hour: int | None = None,
                  earliest_departure_minute: int | None = None,
                  latest_departure_minute: int | None = None,
                  earliest_return_minute: int | None = None,
                  latest_return_minute: int | None = None,
                  direct_only: bool = False) -> ScrapedPrice | None:
    """
    Prezzo più economico per la combinazione andata(+ritorno) richiesta.
    Andata e ritorno sono cercate come tratte indipendenti (vedi nota in cima
    al file) e il prezzo totale è la somma delle due tariffe più economiche
    che rispettano i filtri richiesti.

    None = risposta valida senza risultati. Un errore tecnico (compresa una
    risposta di errore di Google, FlightsNotFound) solleva ScraperError su
    qualunque tratta, andata o ritorno: non viene mai convertito in None ne'
    in un prezzo parziale (vedi search_leg).
    """
    with diagnostic_context(leg="outbound"):
        andata = search_leg(origin, destination, departure_date,
                             earliest_departure_hour, latest_departure_hour, direct_only,
                             earliest_minute=earliest_departure_minute,
                             latest_minute=latest_departure_minute)
    if not andata:
        return None
    piu_economica_andata = andata[0]

    return_time = None
    prezzo_totale = piu_economica_andata.price_eur

    if return_date:
        with diagnostic_context(leg="return"):
            ritorno = search_leg(destination, origin, return_date,
                                  earliest_return_hour, latest_return_hour, direct_only,
                                  earliest_minute=earliest_return_minute,
                                  latest_minute=latest_return_minute)
        if not ritorno:
            return None
        piu_economico_ritorno = ritorno[0]
        prezzo_totale += piu_economico_ritorno.price_eur
        return_time = piu_economico_ritorno.time

    return ScrapedPrice(
        price_eur=prezzo_totale,
        origin=origin,
        destination=destination,
        departure_date=departure_date,
        return_date=return_date,
        source="google_flights",
        departure_time=piu_economica_andata.time,
        return_time=return_time,
    )


# Alias per uniformità di nome (nessuna delle operazioni qui sopra è
# realmente asincrona: fast-flights e il client HTTP sottostante sono sincroni).
scrape_price_sync = scrape_price


def search_options(origin: str, destination: str, departure_date: datetime,
                    return_date: datetime | None = None,
                    max_results: int = 6, max_per_leg: int = 4) -> list[FlightOption]:
    """
    Usata da /cerca: ritorna fino a `max_results` opzioni SENZA SCALI, ordinate
    per prezzo crescente. Se c'è anche il ritorno, prende fino a `max_per_leg`
    opzioni per ciascuna tratta e ne calcola TUTTE le combinazioni (fino a
    max_per_leg²), non solo l'abbinamento più economico — così puoi scegliere
    anche una combinazione che non è la più conveniente in assoluto, se ti fa
    comodo un orario diverso.

    [] = risposta valida senza opzioni. Un errore tecnico (compresa una
    risposta di errore di Google, FlightsNotFound) solleva ScraperError su
    qualunque tratta, andata o ritorno: non viene mai convertito in [] (vedi
    search_leg).
    """
    with diagnostic_context(leg="outbound"):
        andata = search_leg(origin, destination, departure_date, direct_only=True,
                             max_results=max_per_leg)
    if not andata:
        return []

    if not return_date:
        return [
            FlightOption(price_eur=o.price_eur, departure_time=o.time,
                         return_time=None, airlines=o.airlines)
            for o in andata[:max_results]
        ]

    with diagnostic_context(leg="return"):
        ritorno = search_leg(destination, origin, return_date, direct_only=True,
                              max_results=max_per_leg)
    if not ritorno:
        return []

    combinazioni = []
    for o in andata:
        for r in ritorno:
            combinazioni.append(FlightOption(
                price_eur=o.price_eur + r.price_eur,
                departure_time=o.time,
                return_time=r.time,
                airlines=sorted(set(o.airlines) | set(r.airlines)),
            ))

    combinazioni.sort(key=lambda c: c.price_eur)
    return combinazioni[:max_results]
