"""
Comandi Telegram per la gestione dei monitoraggi.

  /monitora ORIGINE DESTINAZIONE GG-MM-AAAA [GG-MM-AAAA]
      Crea un nuovo monitoraggio manuale. Va sempre nel topic manuale, e ha
      sempre il monitoraggio "completo" attivo (ribassi + rincari) fin da subito.

  /monitora CHIAVE
      (un solo argomento, che corrisponde a una chiave tipo "PSACAG0491"
      già vista in un alert) "Promuove" un volo monitorato in automatico a
      monitoraggio completo: da questo momento segnala anche i rincari, e i
      suoi alert si spostano nel topic dei monitoraggi manuali.

  /elenco
      Elenca i monitoraggi manuali attivi, con la loro chiave e i
      pulsanti Modifica/Elimina per ciascuno.

  /elimina CHIAVE
      Elimina un monitoraggio manuale (con conferma): disattivazione,
      storico conservato per le statistiche. Un promosso torna
      automatico. Solo nel gruppo configurato.

  /modifica CHIAVE [GG-MM-AAAA [GG-MM-AAAA|senza-ritorno]]
                    [andata FASCIA] [ritorno FASCIA]
      Modifica date e/o fasce orarie di un monitoraggio manuale o
      promosso, stessa chiave e storico conservato. Cambio date =
      nuova baseline alert. Fasce come /automatiche (14:00-, -07:30,
      05:00-07:30, tutto). Solo nel gruppo configurato.

  /automatiche
      Mostra giorni e fasce orarie delle tratte automatiche (weekend a
      Pisa e a Cagliari). Con argomenti le modifica, es.
      /automatiche pisa ritorno lunedi 05:00-07:30
      /automatiche cagliari andata1 venerdi 17:00-
      /automatiche reset  (ripristina i default)
      Solo nel gruppo configurato (TELEGRAM_CHAT_ID).

  /soglie
      Mostra le soglie alert (calo, rincaro, calo forte cross-source,
      ripetizione deduplicazione, prezzo obiettivo) e salute
      provider (cicli senza successi prima dell'alert guasto, avviso
      quota SerpApi %). Con argomenti le modifica, es.
      /soglie calo 5
      /soglie ripetizione 2  (0 = deduplicazione spenta)
      /soglie obiettivo 50
      /soglie salute 2  (cicli guasto provider, 1-10)
      /soglie quota 80  (avviso quota SerpApi mensile %, 50-100)
      /soglie reset  (ripristina i default 5/5/20/2/50/2/80)
      Solo nel gruppo configurato (TELEGRAM_CHAT_ID).

  /statistiche
      Analisi storica dai prezzi rilevati: per rotta e fonte,
      rilevazioni, minimo, media e mesi di partenza piu'
      economici/cari. /statistiche CHIAVE limita a una ricerca,
      /statistiche ORIGINE DESTINAZIONE a una rotta.

  /stato
      Salute del bot: avvio processo, ultimo e prossimo ciclo di
      controllo, ricerche attive, ultimo controllo vero per fonte dal
      registro esiti check_event (riuscito/fallimento, conteggi 24h,
      fallimenti per tipo), stato provider ok/degradato/guasto/
      bloccato e ultimo prezzo rilevato, ricerche in errore
      consecutivo, quota SerpApi residua, ultimo alert. Solo nel
      gruppo configurato.

  Pulsante "⭐ Promuovi" negli alert automatici: promuove la ricerca a
  monitoraggio completo, come /monitora CHIAVE.

  Duplicati tra ricerche (decisione Alexander 2026-12-30): se
  /monitora o la selezione di un volo da /cerca cadono su rotta e
  giorni gia' coperti da un'automatica attiva, niente viene creato
  finche' Alexander non sceglie con i pulsanti tra promuovere
  l'automatica (fascia weekend, anche rincari) e creare una manuale
  separata (tutti gli orari da /monitora, fascia del volo scelto da
  /cerca). /modifica che sposta su date di una gemella e promozione
  con manuale gemella esistente avvisano senza bloccare; nessuna
  pulizia automatica dei duplicati esistenti e nessun gate alert
  tra ricerche gemelle.
"""
import asyncio
import logging
import re
import secrets
from datetime import datetime, timedelta, timezone

from telegram import (Update, ForceReply, InlineKeyboardButton,
                      InlineKeyboardMarkup, MessageEntity)
from telegram.ext import (Application, CommandHandler, CallbackQueryHandler,
                          ContextTypes, MessageHandler, filters)

from config import (
    AUTO_ROUTES, CHRONIC_FAILURE_THRESHOLD, SERPAPI_HOURLY_LIMIT,
    SERPAPI_MONTHLY_LIMIT,
    TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, TOPIC_MANUAL,
    SEARCH_MAX_OPTIONS, SEARCH_TIME_WINDOW_HOURS, WEEKENDS_HORIZON_TO_TRACK,
)
from auto_routes import (
    LEG_LABELS, SCHEMAS, LegConfig, config_sync_guard_async, format_config,
    load_config, parse_weekday, parse_window, reset_config,
    restore_configured_windows, save_leg, sync_auto_searches,
)
from alert_thresholds import (
    KEY_ALIASES, LABELS, format_thresholds, load_thresholds, parse_value,
    reset_thresholds, save_threshold,
)
from db import SessionLocal
from history import MIN_HISTORY_SAMPLES, route_statistics
import check_events
import health
from quota_manager import usage_from_session as _serpapi_usage
from models import (
    AlertDedupState, MonitoredSearch, MonitorType, build_flight_key,
    bump_dedup_reset_revision, bump_lifecycle_revision,
    lifecycle_revision_of,
)
from calibration import _find_red_period
from scrape_runner import ScrapeRunnerClosed, run_scrape
from scrapers.google_flights import ScraperError
from scrapers.ryanair import scrape_price as _ryanair_price
from scrapers.serpapi import search_options as _serpapi_options
from scrapers import FlightOption
from diagnostics import diagnostic_context, emit_exception, new_id

logger = logging.getLogger("flight_bot.bot")

FLIGHT_KEY_PATTERN = re.compile(r"^[A-Z]{6}\d{4,}$")  # es. PSACAG0491; id >9999: PSACAG10000

NOTE_MAX_LENGTH = 120


def _validate_note(text: str) -> str:
    """Nota libera del monitoraggio: testo breve su una riga."""
    cleaned = " ".join(text.split())
    if not cleaned:
        raise ValueError("La nota è vuota.")
    if len(cleaned) > NOTE_MAX_LENGTH:
        raise ValueError(
            f"Nota troppo lunga: massimo {NOTE_MAX_LENGTH} caratteri "
            f"(la tua ne ha {len(cleaned)}).")
    return cleaned


def _split_note_arg(args: list[str]) -> tuple[list[str], str | None]:
    """Separa un eventuale 'nota <testo...>' in coda agli argomenti."""
    lowered = [arg.lower() for arg in args]
    if "nota" not in lowered:
        return args, None
    index = lowered.index("nota")
    return args[:index], _validate_note(" ".join(args[index + 1:]))


# ---------------------------------------------------------------------------
# Duplicati tra ricerche diverse (Gap 3 audit deduplicazione,
# decisione Alexander 2026-12-30): scelta esplicita alla creazione
# quando esiste un'automatica attiva stessa rotta e stessi giorni di
# calendario. Nessun blocco silenzioso, nessuna fusione, nessuna
# pulizia automatica dei duplicati gia' esistenti, nessun gate a
# livello di alert tra ricerche gemelle (fasce/topic diversi possono
# essere voluti: la manuale senza fascia copre orari che
# l'automatica esclude, la /cerca segue un volo specifico).
# ---------------------------------------------------------------------------

_DUP_CHOICE_TIMEOUT = timedelta(minutes=15)


def _same_calendar_day(a, b) -> bool:
    """Stesso giorno di calendario (o entrambi assenti).

    Le righe automatiche legacy portano le 17:00 nelle date: un
    confronto esatto sui timestamp mancherebbe la gemella sullo
    stesso giorno (come in _modify_search, review PR #21).
    """
    return (a is None and b is None) or (
        a is not None and b is not None and a.date() == b.date())


def _find_twin(session, origin, destination, departure, return_date,
               monitor_type, exclude_id=None, active_only=True):
    """Ricerca gemella stessa rotta e stessi giorni di calendario.

    Tra piu' candidate preferisce un'automatica non ancora promossa
    (quella promuovibile) e poi la piu' vecchia.
    """
    candidates = session.query(MonitoredSearch).filter(
        MonitoredSearch.origin == origin,
        MonitoredSearch.destination == destination,
        MonitoredSearch.monitor_type == monitor_type,
    ).all()
    twins = [c for c in candidates
             if c.id != exclude_id
             and (c.active or not active_only)
             and _same_calendar_day(c.departure_date, departure)
             and _same_calendar_day(c.return_date, return_date)]
    if not twins:
        return None
    twins.sort(key=lambda c: (bool(c.full_monitoring), c.id))
    return twins[0]


def _manual_twin_warning(session, search) -> str:
    """Avviso (non blocco) se esiste una manuale gemella attiva."""
    twin = _find_twin(
        session, search.origin, search.destination,
        search.departure_date, search.return_date,
        MonitorType.MANUAL, exclude_id=search.id)
    if twin is None:
        return ""
    return (f"\n⚠️ Esiste già un monitoraggio manuale gemello attivo "
            f"({twin.flight_key}) stessa rotta e stesse date: "
            f"entrambi restano attivi e possono generare alert doppi "
            f"(stesso topic dei monitoraggi manuali). "
            f"Nessuna pulizia automatica: "
            f"se non lo vuoi, elimina uno dei due con /elimina.")


def _duplicate_twin_warning(summary: dict) -> str:
    """Avviso /modifica quando le nuove date cadono su una gemella."""
    twin_key = summary.get("duplicate_twin_key")
    if not twin_key:
        return ""
    kind = ("automatico" if summary.get("duplicate_twin_type")
            == MonitorType.AUTO_WEEKEND else "manuale")
    # Un promosso e una manuale condividono il topic manuale
    # (review CodeRabbit PR #23): niente promessa di topic diversi.
    # Niente affermazioni sulle fasce: possono coincidere (es.
    # promosso tutto il giorno e manuale tutto il giorno).
    topics = ("stesso topic"
              if summary.get("duplicate_twin_same_topic")
              else "topic diversi")
    return (f"\n⚠️ Avviso duplicato: esiste già un monitoraggio "
            f"{kind} gemello attivo ({twin_key}) stessa rotta e "
            f"stesse date: entrambi restano attivi e possono "
            f"generare alert doppi ({topics}). Nessuna "
            f"pulizia automatica: se non lo vuoi, elimina uno dei "
            f"due con /elimina.")


def _create_or_reactivate_manual(session, *, origin, destination,
                                 departure, return_date, windows,
                                 note=None, note_provided=False,
                                 chat_id=None):
    """Crea o riattiva la manuale stessa rotta/giorni (senza commit).

    Ritorna (esito, ricerca): "created", "reactivated",
    "already_active" (manuale gemella attiva: niente duplicato) o
    "reactivation_forbidden" (riattivazione fuori dal gruppo
    configurato, come prima: la creazione nuova resta libera).
    windows = (earliest_departure_hour, latest_departure_hour,
    earliest_return_hour, latest_return_hour); le fasce a minuto
    vengono azzerate, come nelle creazioni /monitora e /cerca.
    """
    active_twin = _find_twin(
        session, origin, destination, departure, return_date,
        MonitorType.MANUAL)
    if active_twin is not None:
        return "already_active", active_twin
    existing = _find_twin(
        session, origin, destination, departure, return_date,
        MonitorType.MANUAL, active_only=False)
    red_period = _find_red_period(departure)
    if existing is not None:
        # Riattivazione: nuova scrittura, quindi solo dal gruppo
        # configurato (review CodeRabbit PR #21). Stessa riga:
        # chiave, storico e gate giornaliero SerpApi conservati,
        # elimina+ricrea non aggira i limiti. Fasce sostituite da
        # quelle della nuova richiesta, mai ereditate in silenzio.
        if chat_id != TELEGRAM_CHAT_ID:
            return "reactivation_forbidden", existing
        existing.active = True
        existing.full_monitoring = True
        existing.telegram_topic_id = TOPIC_MANUAL
        existing.red_period_name = red_period.name if red_period else None
        (existing.earliest_departure_hour, existing.latest_departure_hour,
         existing.earliest_return_hour,
         existing.latest_return_hour) = windows
        existing.earliest_departure_minute = None
        existing.latest_departure_minute = None
        existing.earliest_return_minute = None
        existing.latest_return_minute = None
        bump_lifecycle_revision(existing)
        # Riattivazione = nuova vita: il livello gia' notificato
        # della vita precedente non deve frenare il primo alert
        # (deduplicazione, decisione Alexander 2026-12-30).
        bump_dedup_reset_revision(existing)
        session.query(AlertDedupState).filter_by(
            search_id=existing.id).delete()
        if note_provided:
            existing.note = note
        session.flush()
        return "reactivated", existing

    new_search = MonitoredSearch(
        origin=origin, destination=destination,
        departure_date=departure, return_date=return_date,
        monitor_type=MonitorType.MANUAL,
        telegram_topic_id=TOPIC_MANUAL,
        red_period_name=red_period.name if red_period else None,
        # i monitoraggi manuali segnalano sempre anche i rincari
        full_monitoring=True,
        earliest_departure_hour=windows[0],
        latest_departure_hour=windows[1],
        earliest_return_hour=windows[2],
        latest_return_hour=windows[3],
        note=note if note_provided else None,
    )
    session.add(new_search)
    session.flush()
    new_search.flight_key = build_flight_key(new_search)
    return "created", new_search


def _auto_band_phrase(auto) -> str:
    """Fascia reale dell'automatica gemella, per i testi di scelta.

    Un promosso puo' avere una fascia personalizzata con /modifica
    (explicit_window_override, review CodeRabbit PR #23): descriverla
    come fascia weekend sarebbe falso, e tenerlo non la ripristina.
    """
    if auto.full_monitoring and getattr(
            auto, "explicit_window_override", False):
        return "fascia oraria attuale (personalizzata, resta invariata)"
    return "fascia weekend"


def _dup_choice_keyboard(context, kind, auto, separate_label, **extra):
    """Registra la scelta pendente e ritorna la tastiera.

    Stato in context.user_data con token e scadenza, come le
    procedure guidate: un pulsante vecchio, di un altro utente o di
    una scelta precedente non agisce. La nota di /monitora resta
    nello stato (non entra nel callback_data, limite 64 byte).
    """
    token = secrets.token_hex(4)
    pending = {
        "token": token, "kind": kind, "auto_id": auto.id,
        # Revisione al momento della scelta: se l'automatica cambia
        # nel frattempo (es. de-promossa con /elimina), il pulsante
        # promuovi/tieni vecchio non deve agire (review PR #23).
        "auto_lifecycle_revision": lifecycle_revision_of(auto),
        "origin": auto.origin, "destination": auto.destination,
        "started_at": datetime.now(), **extra,
    }
    user_data = getattr(context, "user_data", None)
    if user_data is None:
        user_data = {}
        context.user_data = user_data
    user_data["dup_choice"] = pending
    if auto.full_monitoring:
        promote_label = "⭐ Tieni automatica già promossa"
    else:
        promote_label = "⭐ Promuovi automatica (fascia weekend, anche rincari)"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(promote_label,
                              callback_data=f"dup|promote|{token}")],
        [InlineKeyboardButton(separate_label,
                              callback_data=f"dup|separate|{token}")],
        [InlineKeyboardButton("↩️ Annulla",
                              callback_data=f"dup|cancel|{token}")],
    ])


def _dup_choice_text(kind, auto, origin, destination, departure,
                     return_date, inactive_manual=None):
    dates = f"andata {departure:%d/%m/%Y}"
    if return_date:
        dates += f", ritorno {return_date:%d/%m/%Y}"
    band = _auto_band_phrase(auto)
    # Promosso e manuale condividono il topic manuale (PR #23).
    topics = ("due ricerche nello stesso topic dei monitoraggi "
              "manuali" if auto.full_monitoring
              else "due ricerche e due topic")
    if auto.full_monitoring:
        head = (f"⚠️ Esiste già un monitoraggio automatico promosso "
                f"({auto.flight_key}) per {origin} → {destination}, "
                f"{dates}: è già in monitoraggio completo (ribassi + "
                f"rincari, {band}).")
        promote_line = ("• Tieni automatica già promossa: nessuna "
                        "nuova ricerca.")
    else:
        head = (f"⚠️ Esiste già un monitoraggio automatico "
                f"({auto.flight_key}) per {origin} → {destination}, "
                f"{dates} ({band}, solo ribassi finché non "
                f"viene promosso).")
        promote_line = ("• Promuovi automatica: stessa riga e "
                        "storico, da ora anche rincari e topic "
                        f"manuale; la {band} resta.")
    if kind == "cerca":
        separate_line = ("• Crea manuale separata: segue la fascia "
                         "del volo scelto, mentre l'automatica "
                         f"segue la {band}; {topics}, "
                         "possibili alert doppi.")
    else:
        separate_line = ("• Crea manuale separata: tutti gli orari, "
                         f"mentre l'automatica segue la {band}; "
                         f"{topics}, possibili alert doppi.")
    text = (f"{head}\nNessun monitoraggio creato: scegli tu.\n"
            f"{promote_line}\n{separate_line}")
    if inactive_manual is not None:
        text += (f"\nLa manuale separata riattiverebbe la chiave "
                 f"{inactive_manual.flight_key} eliminata in "
                 f"precedenza (storico conservato).")
    return text


def _departure_in_window(departure_time, fascia) -> bool:
    """True se l'orario HH:MM cade nella fascia (minuti, inclusi)."""
    if fascia is None:
        return True
    earliest, latest = fascia
    try:
        hour, minute = (int(part) for part in departure_time.split(":"))
    except (ValueError, AttributeError):
        return False
    moment = hour * 60 + minute
    return ((earliest is None or moment >= earliest)
            and (latest is None or moment <= latest))


def search_options(origin, destination, departure_date, return_date=None,
                   max_results=6, fascia=None):
    """Opzioni /cerca: Ryanair prima, fallback SerpApi (decisione Alexander).

    Vale per ogni tratta, PSA<->CAG inclusa: se Ryanair vende il volo
    diretto si mostra quello (una opzione, la piu' economica del giorno);
    se Ryanair non lo vende o la fonte fallisce (errore loggato, mai
    mascherato) si passa a SerpApi, che copre anche le altre compagnie.
    Google Flights non e' piu' usato da /cerca: resta fallback degli
    automatici PSA<->CAG nello scheduler.
    """
    try:
        result = check_events.recorded_attempt(
            "ryanair", _ryanair_price, origin, destination,
            departure_date, return_date, direct_only=True,
            classify=lambda r: r if r is not None and _departure_in_window(
                r.departure_time, fascia) else None)
    except ScraperError:
        logger.warning(
            "/cerca: fonte Ryanair non disponibile per %s->%s, provo SerpApi",
            origin, destination, exc_info=True)
        result = None
    if result is not None and _departure_in_window(
            result.departure_time, fascia):
        return [FlightOption(
            price_eur=result.price_eur,
            departure_time=result.departure_time,
            return_time=result.return_time,
            airlines=["Ryanair"],
        )]
    # Ryanair fuori fascia (o assente): la fascia va applicata prima
    # di scegliere la fonte, altrimenti un volo Ryanair mattutino
    # bloccherebbe il fallback SerpApi con opzioni serali valide
    # (review CodeRabbit PR #21). Filtro prima del limite risultati.
    options = check_events.recorded_attempt(
        "serpapi", _serpapi_options,
        origin, destination, departure_date, return_date,
        max_results=max_results if fascia is None else max_results * 4,
        classify=lambda opts: [o for o in opts
                               if _departure_in_window(
                                   o.departure_time, fascia)])
    return [o for o in options
            if _departure_in_window(o.departure_time, fascia)][:max_results]


def _search_options_and_flush_events(*args, **kwargs):
    """search_options + flush registro, tutto nel thread worker.

    Come nello scheduler (review PR #25): se _execute_cerca viene
    cancellato mentre il provider e' in corso, il worker termina
    comunque e registra l'esito raccolto.
    """
    try:
        return search_options(*args, **kwargs)
    finally:
        check_events.flush_current_events(SessionLocal)


async def monitora(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        args, note = _split_note_arg(context.args or [])
    except ValueError as error:
        await update.message.reply_text(f"⚠️ {error}")
        return

    if len(args) == 1 and FLIGHT_KEY_PATTERN.match(args[0].upper()):
        await _promuovi_volo(update, args[0].upper())
        return

    if len(args) < 3:
        await update.message.reply_text(
            "Uso:\n"
            "/monitora ORIGINE DESTINAZIONE GG-MM-AAAA [GG-MM-AAAA ritorno] [nota testo]\n"
            "oppure /monitora CHIAVE (per promuovere un volo già monitorato, es. /monitora PSACAG0491)"
        )
        return

    origin, destination = args[0].upper(), args[1].upper()
    try:
        departure = datetime.strptime(args[2], "%d-%m-%Y")
    except ValueError:
        await update.message.reply_text("Data di partenza non valida, formato GG-MM-AAAA.")
        return

    return_date = None
    if len(args) >= 4:
        try:
            return_date = datetime.strptime(args[3], "%d-%m-%Y")
        except ValueError:
            await update.message.reply_text("Data di ritorno non valida, formato GG-MM-AAAA.")
            return

    chat = update.effective_chat
    session = SessionLocal()
    try:
        active_manual = _find_twin(
            session, origin, destination, departure, return_date,
            MonitorType.MANUAL)
        if active_manual is not None:
            await update.message.reply_text(
                f"Questo volo è già sotto monitoraggio manuale "
                f"(chiave {active_manual.flight_key}).")
            return
        auto_twin = _find_twin(
            session, origin, destination, departure, return_date,
            MonitorType.AUTO_WEEKEND)
        if auto_twin is not None:
            # Scelta esplicita (decisione Alexander 2026-12-30):
            # nessuna creazione/riattivazione finche' non sceglie
            # tra promuovere l'automatica e manuale separata.
            inactive_manual = _find_twin(
                session, origin, destination, departure, return_date,
                MonitorType.MANUAL, active_only=False)
            keyboard = _dup_choice_keyboard(
                context, "monitora", auto_twin,
                "Crea manuale separata (tutti gli orari)",
                departure=departure, return_date=return_date,
                note=note)
            text = _dup_choice_text(
                "monitora", auto_twin, origin, destination, departure,
                return_date, inactive_manual=inactive_manual)
            await update.message.reply_text(text, reply_markup=keyboard)
            return

        outcome, search = _create_or_reactivate_manual(
            session, origin=origin, destination=destination,
            departure=departure, return_date=return_date,
            windows=(None, None, None, None),
            note=note, note_provided=note is not None,
            chat_id=chat.id if chat is not None else None)
        if outcome == "reactivation_forbidden":
            await update.message.reply_text(
                "La riattivazione di un monitoraggio eliminato è "
                "disponibile solo nel gruppo configurato del bot.")
            return
        if outcome == "already_active":  # corsa con altra creazione
            await update.message.reply_text(
                f"Questo volo è già sotto monitoraggio manuale "
                f"(chiave {search.flight_key}).")
            return
        red_period = _find_red_period(departure)
        session.commit()
        flight_key = search.flight_key
    finally:
        session.close()

    if outcome == "reactivated":
        msg = (f"Monitoraggio riattivato ({flight_key}): "
               f"{origin} → {destination}, andata {departure:%d/%m/%Y}")
        if return_date:
            msg += f", ritorno {return_date:%d/%m/%Y}"
        msg += "\nStorico precedente conservato."
        await update.message.reply_text(msg)
        return

    msg = f"Monitoraggio attivato ({flight_key}): {origin} → {destination}, andata {departure:%d/%m/%Y}"
    if return_date:
        msg += f", ritorno {return_date:%d/%m/%Y}"
    msg += "\nMonitora tutti gli orari disponibili in quelle date (nessun filtro orario, a differenza dei weekend automatici)."
    if note:
        msg += f"\n📝 {note}"
    if red_period:
        msg += f"\nRientra nel periodo rosso: {red_period.name}."
    await update.message.reply_text(msg)


def _promote_search(session, search: MonitoredSearch) -> str:
    """Promuove una ricerca a monitoraggio completo (senza commit).

    Ritorna "promoted", "already" (già completo) o "inactive"
    (scaduta/disattivata). Stessa riga: niente duplicati, storico e
    fonte conservati, alert futuri nel topic manuale, rincari attivi.
    """
    if not search.active:
        return "inactive"
    if search.full_monitoring:
        return "already"
    search.full_monitoring = True
    search.telegram_topic_id = TOPIC_MANUAL
    search.explicit_window_override = False
    bump_lifecycle_revision(search)
    session.flush()
    return "promoted"


async def _promuovi_volo(update: Update, flight_key: str):
    session = SessionLocal()
    try:
        search = session.query(MonitoredSearch).filter_by(flight_key=flight_key).first()
        if search is None:
            await update.message.reply_text(f"Nessun volo trovato con chiave {flight_key}.")
            return

        # Avviso non bloccante: promuovere con una manuale gemella
        # attiva crea due monitoraggi completi stesse date
        # (decisione Alexander 2026-12-30, nessuna pulizia automatica).
        twin_warning = _manual_twin_warning(session, search)
        outcome = _promote_search(session, search)
        if outcome == "already":
            await update.message.reply_text(
                f"{flight_key} è già in monitoraggio completo (ribassi + rincari, topic monitoraggi manuali)."
                + twin_warning
            )
            return
        if outcome == "inactive":
            await update.message.reply_text(
                f"{flight_key} non è più attivo (scaduto o disattivato): non può essere promosso."
            )
            return
        session.commit()
    finally:
        session.close()

    await update.message.reply_text(
        f"{flight_key} promosso a monitoraggio completo: da ora segnala anche i rincari, "
        f"e i suoi alert usciranno nel topic dei monitoraggi manuali invece che in quello di rotta."
        + twin_warning
    )


async def gestisci_promozione(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Callback del pulsante "⭐ Promuovi" negli alert automatici."""
    query = update.callback_query
    chat = update.effective_chat
    if chat is None or chat.id != TELEGRAM_CHAT_ID:
        await query.answer(
            "Promozione disponibile solo nel gruppo configurato del bot.",
            show_alert=True)
        return

    try:
        search_id = int(query.data.split("|", 1)[1])
    except (IndexError, ValueError):
        await query.answer("Errore nel leggere la promozione.", show_alert=True)
        return

    session = SessionLocal()
    try:
        search = session.query(MonitoredSearch).filter_by(id=search_id).first()
        if search is None:
            await query.answer("Ricerca non trovata.", show_alert=True)
            return
        flight_key = search.flight_key or f"#{search.id}"
        twin_warning = _manual_twin_warning(session, search)
        outcome = _promote_search(session, search)
        if outcome == "promoted":
            session.commit()
    finally:
        session.close()

    if outcome == "already":
        await query.answer(f"{flight_key} è già in monitoraggio completo.")
        return
    if outcome == "inactive":
        await query.answer(
            f"{flight_key} non è più attivo (scaduto o disattivato).",
            show_alert=True)
        return

    await query.answer(f"{flight_key} promosso a monitoraggio completo ⭐")
    # Via il pulsante dal messaggio di alert: la promozione è fatta.
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except Exception:
        logger.warning("Rimozione pulsante Promuovi fallita", exc_info=True)
    if query.message is not None:
        await query.message.reply_text(
            f"⭐ {flight_key} promosso a monitoraggio completo: da ora "
            f"segnala anche i rincari, e i suoi alert usciranno nel topic "
            f"dei monitoraggi manuali." + twin_warning)


async def elenco(update: Update, context: ContextTypes.DEFAULT_TYPE):
    session = SessionLocal()
    try:
        searches = session.query(MonitoredSearch).filter_by(
            monitor_type=MonitorType.MANUAL, active=True
        ).all()
        promoted = session.query(MonitoredSearch).filter_by(
            monitor_type=MonitorType.AUTO_WEEKEND, full_monitoring=True, active=True
        ).all()
    finally:
        session.close()

    all_searches = searches + promoted
    if not all_searches:
        await update.message.reply_text("Nessun monitoraggio completo attivo al momento.")
        return

    lines = ["Monitoraggi completi attivi (chiave · rotta · date):"]
    bottoni = []
    for s in all_searches:
        line = f"- {s.flight_key} · {s.origin} → {s.destination}, andata {s.departure_date:%d/%m/%Y}"
        if s.return_date:
            line += f", ritorno {s.return_date:%d/%m/%Y}"
        if s.monitor_type == MonitorType.AUTO_WEEKEND:
            line += " (promosso)"
        if getattr(s, "note", None):
            line += f"\n  📝 {s.note}"
        lines.append(line)
        bottoni.append([
            InlineKeyboardButton(f"✏️ Modifica {s.flight_key}",
                                 callback_data=f"mod|{s.id}"),
            InlineKeyboardButton(f"🗑 Elimina {s.flight_key}",
                                 callback_data=f"del|{s.id}"),
        ])
    await update.message.reply_text(
        "\n".join(lines), reply_markup=InlineKeyboardMarkup(bottoni))


async def cerca(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args or []
    if not args:
        # Toccare /cerca nel menu "/" lo invia senza argomenti: parte
        # la procedura guidata a pulsanti (Telegram non permette di
        # pre-compilare il testo dal menu).
        await _start_cerca_wizard(update, context)
        return
    if len(args) < 3:
        await update.message.reply_text(
            "Uso: /cerca ORIGINE DESTINAZIONE GG-MM-AAAA [GG-MM-AAAA ritorno]\n"
            "Oppure /cerca senza argomenti per la procedura guidata."
        )
        return

    origin, destination = args[0].upper(), args[1].upper()
    try:
        departure = datetime.strptime(args[2], "%d-%m-%Y")
    except ValueError:
        await update.message.reply_text("Data di partenza non valida, formato GG-MM-AAAA.")
        return

    return_date = None
    if len(args) >= 4:
        try:
            return_date = datetime.strptime(args[3], "%d-%m-%Y")
        except ValueError:
            await update.message.reply_text("Data di ritorno non valida, formato GG-MM-AAAA.")
            return

    await _execute_cerca(update.message.reply_text, origin, destination,
                         departure, return_date)


async def _persist_cerca_events(events) -> None:
    """Scrive gli esiti /cerca nel registro, best-effort fuori dal loop.

    Sessione propria creata nel thread worker; un fallimento del
    registro (loggato da check_events.persist_events) non cambia la
    risposta all'utente. Nessun evento raccolto (es. search_options
    sostituita nei test, runner chiuso prima di partire) = nessuna
    scrittura.
    """
    if not events:
        return

    def _write():
        session = SessionLocal()
        try:
            check_events.persist_events(session, events)
        finally:
            session.close()

    try:
        await asyncio.to_thread(_write)
    except Exception:
        logger.exception(
            "Scrittura registro esiti /cerca fallita: risposta "
            "all'utente invariata")


async def _execute_cerca(reply_text, origin, destination, departure,
                         return_date, fascia=None):
    """Ricerca /cerca condivisa tra forma testuale e guidata."""
    await reply_text("Cerco voli senza scali, un momento...")

    correlation_id = new_id()
    collected_events = []
    try:
        # Chiamata sincrona e bloccante (rete): fuori dall'event loop, una alla volta.
        # Collector registro esiti: operation manual_cerca, nessun
        # search_id/ciclo; gli eventi si scrivono best-effort sotto.
        with diagnostic_context(operation="manual_search", correlation_id=correlation_id,
                                search_id=None, attempt=1), \
                check_events.collector(
                    operation=check_events.OPERATION_MANUAL_CERCA) \
                as collected_events:
            opzioni = await run_scrape(_search_options_and_flush_events, origin, destination, departure, return_date,
                                       max_results=SEARCH_MAX_OPTIONS,
                                       fascia=fascia)
    except ScraperError:
        # Errore tecnico dello scraper (rete, HTTP, consenso, parsing, risposta di
        # errore di Google): NON e' "nessun volo". Il dettaglio tecnico (traceback
        # con causa originale) resta nei log; all'utente va solo un messaggio
        # generico, senza nomi di eccezioni ne' dettagli interni.
        logger.exception(
            "/cerca: errore tecnico dello scraper (%s -> %s, partenza %s, ritorno %s)",
            origin, destination, departure, return_date,
        )
        await _persist_cerca_events(collected_events)
        await reply_text(
            "Non sono riuscito a recuperare i voli in questo momento. Riprova più tardi."
        )
        return
    except ScrapeRunnerClosed:
        # Il runner dello scraping e' chiuso: l'applicazione si sta arrestando. Non e' un errore
        # dello scraper ne' un bug: messaggio dedicato, senza dettagli interni all'utente.
        logger.warning(
            "/cerca rifiutato: il runner dello scraping e' chiuso (%s -> %s, partenza %s)",
            origin, destination, departure,
        )
        await reply_text(
            "Il servizio di ricerca non è momentaneamente disponibile. Riprova tra poco."
        )
        return
    except Exception as e:
        emit_exception("unexpected_manual_search_exception", e, stage="scrape",
                       operation="manual_search", correlation_id=correlation_id,
                       search_id=None, attempt=1)
        await _persist_cerca_events(collected_events)
        await reply_text(f"Errore durante la ricerca: {e}")
        return

    await _persist_cerca_events(collected_events)
    if not opzioni:
        await reply_text(
            "Nessun volo senza scali trovato per questa data (o il volo non è ancora "
            "disponibile). Puoi comunque usare /monitora per tenerla d'occhio senza "
            "vedere subito i prezzi."
        )
        return

    bottoni = []
    for o in opzioni:
        dep_key = departure.strftime("%Y%m%d")
        if o.return_time:
            etichetta = f"{o.departure_time} → {o.return_time} · {o.price_eur:.0f}€"
            ret_key = return_date.strftime("%Y%m%d")
            callback = f"sel|{origin}|{destination}|{dep_key}|{o.departure_time}|{ret_key}|{o.return_time}"
        else:
            etichetta = f"{o.departure_time} · {o.price_eur:.0f}€"
            callback = f"sel|{origin}|{destination}|{dep_key}|{o.departure_time}|-|-"
        bottoni.append([InlineKeyboardButton(etichetta, callback_data=callback)])

    tratta = f"{origin} → {destination}"
    data_testo = f"{departure:%d/%m/%Y}"
    if return_date:
        data_testo += f" - {return_date:%d/%m/%Y}"

    await reply_text(
        f"Voli senza scali {tratta}, {data_testo} — scegline uno da monitorare:",
        reply_markup=InlineKeyboardMarkup(bottoni),
    )


async def gestisci_selezione(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()  # toglie la "clessidra" di caricamento sul bottone

    try:
        _, origin, destination, dep_str, dep_time, ret_str, ret_time = query.data.split("|")
    except ValueError:
        await query.edit_message_text("Errore nel leggere la selezione, riprova con /cerca.")
        return

    departure = datetime.strptime(dep_str, "%Y%m%d")
    return_date = datetime.strptime(ret_str, "%Y%m%d") if ret_str != "-" else None

    dep_hour = int(dep_time.split(":")[0])
    earliest_departure_hour = max(0, dep_hour - SEARCH_TIME_WINDOW_HOURS)
    latest_departure_hour = min(23, dep_hour + SEARCH_TIME_WINDOW_HOURS)

    earliest_return_hour = None
    latest_return_hour = None
    if return_date and ret_time != "-":
        ret_hour = int(ret_time.split(":")[0])
        earliest_return_hour = max(0, ret_hour - SEARCH_TIME_WINDOW_HOURS)
        latest_return_hour = min(23, ret_hour + SEARCH_TIME_WINDOW_HOURS)
    windows = (earliest_departure_hour, latest_departure_hour,
               earliest_return_hour, latest_return_hour)

    chat = update.effective_chat
    session = SessionLocal()
    try:
        active_manual = _find_twin(
            session, origin, destination, departure, return_date,
            MonitorType.MANUAL)
        if active_manual is not None:
            await query.edit_message_text(
                f"Questo volo era già monitorato (chiave {active_manual.flight_key})."
            )
            return
        auto_twin = _find_twin(
            session, origin, destination, departure, return_date,
            MonitorType.AUTO_WEEKEND)
        if auto_twin is not None:
            # Scelta esplicita come /monitora (decisione Alexander
            # 2026-12-30): la manuale segue la fascia del volo
            # scelto, l'automatica la fascia weekend. Nessuna
            # creazione finche' non sceglie.
            inactive_manual = _find_twin(
                session, origin, destination, departure, return_date,
                MonitorType.MANUAL, active_only=False)
            keyboard = _dup_choice_keyboard(
                context, "cerca", auto_twin,
                "Crea manuale separata (fascia del volo scelto)",
                departure=departure, return_date=return_date,
                dep_time=dep_time, ret_time=ret_time, windows=windows)
            text = _dup_choice_text(
                "cerca", auto_twin, origin, destination, departure,
                return_date, inactive_manual=inactive_manual)
            await query.edit_message_text(text, reply_markup=keyboard)
            return

        outcome, search = _create_or_reactivate_manual(
            session, origin=origin, destination=destination,
            departure=departure, return_date=return_date,
            windows=windows,
            chat_id=chat.id if chat is not None else None)
        if outcome == "reactivation_forbidden":
            # Riattivazione solo dal gruppo configurato, come
            # /monitora: la selezione /cerca fuori gruppo non deve
            # riattivare la riga condivisa (Major CodeRabbit PR #21).
            await query.edit_message_text(
                "La riattivazione di un monitoraggio eliminato è "
                "disponibile solo nel gruppo configurato del bot.")
            return
        if outcome == "already_active":
            await query.edit_message_text(
                f"Questo volo era già monitorato (chiave {search.flight_key}).")
            return
        session.commit()
        flight_key = search.flight_key
    finally:
        session.close()

    if outcome == "reactivated":
        await query.edit_message_text(
            f"Monitoraggio riattivato ({flight_key}): "
            f"{origin} → {destination}, andata {departure:%d/%m/%Y} "
            f"circa {dep_time}. Storico precedente conservato.")
        return

    msg = (
        f"Monitoraggio attivato ({flight_key}): {origin} → {destination}, "
        f"andata {departure:%d/%m/%Y} circa {dep_time}"
    )
    if return_date:
        msg += f", ritorno {return_date:%d/%m/%Y} circa {ret_time}"
    msg += (
        f"\nTraccerà il prezzo più basso nella fascia "
        f"{earliest_departure_hour:02d}:00-{latest_departure_hour:02d}:00"
    )
    if earliest_return_hour is not None:
        msg += f" (andata) e {earliest_return_hour:02d}:00-{latest_return_hour:02d}:00 (ritorno)"
    msg += "."

    await query.edit_message_text(msg)


async def gestisci_scelta_duplicato(update: Update,
                                    context: ContextTypes.DEFAULT_TYPE):
    """Callback scelta promuovi/crea separata su duplicato automatico.

    Riverifica tutto al click: pulsante vecchio o di un'altra
    sessione, gemella eliminata/disattivata/promossa nel frattempo o
    manuale comparsa nel frattempo non devono agire alla cieca.
    Promuovere resta solo nel gruppo configurato (come il pulsante
    Promuovi); creare la manuale separata segue le regole di
    creazione/riattivazione di /monitora e /cerca.
    """
    query = update.callback_query
    try:
        _, action, token = (query.data or "").split("|")
    except ValueError:
        await query.answer("Errore nel leggere la scelta.", show_alert=True)
        return
    user_data = getattr(context, "user_data", None) or {}
    pending = user_data.get("dup_choice")
    if (pending is None or pending.get("token") != token
            or datetime.now() - pending["started_at"]
            > _DUP_CHOICE_TIMEOUT):
        if pending is not None and pending.get("token") == token:
            user_data.pop("dup_choice", None)
        await query.answer(
            "Scelta scaduta o pulsante vecchio: niente creato, "
            "ripeti il comando.", show_alert=True)
        return
    # Consuma subito la scelta: un doppio tocco non crea/promuove
    # due volte. I rifiuti che lasciano alternative valide la
    # ripristinano sotto, tenendo i pulsanti.
    user_data.pop("dup_choice", None)

    if action == "cancel":
        await query.answer("Scelta annullata.")
        await query.edit_message_text(
            "↩️ Scelta annullata: nessun monitoraggio creato o promosso.")
        return
    if action not in ("promote", "separate"):
        await query.answer("Pulsante non riconosciuto.", show_alert=True)
        return

    chat = update.effective_chat
    chat_id = chat.id if chat is not None else None
    origin, destination = pending["origin"], pending["destination"]
    departure, return_date = pending["departure"], pending["return_date"]

    if action == "promote" and chat_id != TELEGRAM_CHAT_ID:
        user_data["dup_choice"] = pending
        await query.answer(
            "Promozione disponibile solo nel gruppo configurato del "
            "bot: puoi comunque creare la manuale separata o "
            "annullare.", show_alert=True)
        return

    session = SessionLocal()
    try:
        auto = session.query(MonitoredSearch).filter_by(
            id=pending["auto_id"]).first()
        auto_still_twin = (
            auto is not None and auto.active
            and auto.monitor_type == MonitorType.AUTO_WEEKEND
            and auto.origin == origin
            and auto.destination == destination
            and _same_calendar_day(auto.departure_date, departure)
            and _same_calendar_day(auto.return_date, return_date))

        if action == "promote":
            if (auto is not None and pending.get(
                    "auto_lifecycle_revision") is not None
                    and pending["auto_lifecycle_revision"]
                    != lifecycle_revision_of(auto)):
                # Cambiata dopo la scelta (es. de-promossa con
                # /elimina): un pulsante vecchio non deve
                # ri-promuoverla annullando l'ultima azione.
                await query.answer("Automatica cambiata nel frattempo.",
                                   show_alert=True)
                await query.edit_message_text(
                    "L'automatica gemella è cambiata dopo questa "
                    "scelta (modificata, promossa o de-promossa): "
                    "niente promosso e niente creato. Ripeti il "
                    "comando se vuoi creare il monitoraggio.")
                return
            if not auto_still_twin:
                await query.answer("Automatica gemella non più attiva.",
                                   show_alert=True)
                await query.edit_message_text(
                    "L'automatica gemella non è più attiva o è "
                    "cambiata: niente promosso e niente creato. "
                    "Ripeti il comando se vuoi creare il monitoraggio.")
                return
            if auto.full_monitoring:
                # La nota di /monitora non va persa in silenzio
                # (review CodeRabbit PR #23): si salva come nel
                # percorso di promozione normale.
                note = pending.get("note")
                if note:
                    auto.note = note
                    bump_lifecycle_revision(auto)
                    session.commit()
                await query.answer("Già in monitoraggio completo.")
                text = (f"⭐ {auto.flight_key} è già in monitoraggio "
                        f"completo (ribassi + rincari, "
                        f"{_auto_band_phrase(auto)}): "
                        f"nessuna manuale separata creata.")
                if note:
                    text += f"\n📝 {note}"
                await query.edit_message_text(text)
                return
            active_manual = _find_twin(
                session, origin, destination, departure, return_date,
                MonitorType.MANUAL)
            if active_manual is not None:
                await query.answer("Manuale gemella già attiva.",
                                   show_alert=True)
                await query.edit_message_text(
                    f"Nel frattempo è comparsa una manuale gemella "
                    f"attiva ({active_manual.flight_key}): niente "
                    f"promosso, per non duplicare il monitoraggio "
                    f"completo.")
                return
            outcome = _promote_search(session, auto)
            if outcome != "promoted":  # riverifica difensiva
                await query.answer(
                    "Automatica non più promuovibile.", show_alert=True)
                await query.edit_message_text(
                    "L'automatica gemella non è più promuovibile: "
                    "niente promosso e niente creato.")
                return
            note = pending.get("note")
            if note:
                auto.note = note
            session.commit()
            flight_key = auto.flight_key
            await query.answer(f"{flight_key} promosso ⭐")
            text = (f"⭐ {flight_key} promosso a monitoraggio "
                    f"completo: da ora segnala anche i rincari, e i "
                    f"suoi alert usciranno nel topic dei monitoraggi "
                    f"manuali. La fascia weekend resta")
            if pending["kind"] == "cerca":
                text += (" (la fascia del volo scelto non viene "
                         "applicata)")
            text += ". Nessuna manuale separata creata."
            if note:
                text += f"\n📝 {note}"
            await query.edit_message_text(text)
            return

        # action == "separate": la gemella puo' anche essere
        # sparita nel frattempo, la manuale scelta si crea comunque.
        if pending["kind"] == "cerca":
            windows = pending["windows"]
            note, note_provided = None, False
        else:
            windows = (None, None, None, None)
            note = pending.get("note")
            note_provided = note is not None
        outcome, search = _create_or_reactivate_manual(
            session, origin=origin, destination=destination,
            departure=departure, return_date=return_date,
            windows=windows, note=note, note_provided=note_provided,
            chat_id=chat_id)
        if outcome == "reactivation_forbidden":
            user_data["dup_choice"] = pending
            await query.answer(
                "La riattivazione della manuale eliminata è "
                "disponibile solo nel gruppo configurato: puoi "
                "promuovere l'automatica lì o annullare.",
                show_alert=True)
            return
        if outcome == "already_active":
            await query.answer("Manuale gemella già attiva.",
                               show_alert=True)
            await query.edit_message_text(
                f"Questo volo era già monitorato "
                f"(chiave {search.flight_key}): niente creato.")
            return
        session.commit()
        flight_key = search.flight_key
        twin_still_active = auto_still_twin
        auto_key = auto.flight_key if auto is not None else None
        auto_band = _auto_band_phrase(auto) if auto is not None else None
        auto_promoted = bool(auto is not None and auto.full_monitoring)
    finally:
        session.close()

    await query.answer("Manuale separata creata ✅"
                       if outcome == "created"
                       else "Manuale separata riattivata ✅")
    verb = "attivato" if outcome == "created" else "riattivato"
    text = (f"Monitoraggio manuale separato {verb} ({flight_key}): "
            f"{origin} → {destination}, andata {departure:%d/%m/%Y}")
    if return_date:
        text += f", ritorno {return_date:%d/%m/%Y}"
    if pending["kind"] == "cerca":
        windows = pending["windows"]
        text += (f"\nSegue la fascia del volo scelto "
                 f"({windows[0]:02d}:00-{windows[1]:02d}:00 andata")
        if windows[2] is not None:
            text += f", {windows[2]:02d}:00-{windows[3]:02d}:00 ritorno"
        text += ")."
    else:
        text += "\nMonitora tutti gli orari disponibili in quelle date."
    if outcome == "reactivated":
        text += "\nStorico precedente conservato."
    if pending.get("note"):
        text += f"\n📝 {pending['note']}"
    if twin_still_active:
        topics = ("due ricerche nello stesso topic dei monitoraggi "
                  "manuali" if auto_promoted
                  else "due ricerche e due topic")
        text += (f"\n⚠️ L'automatica gemella ({auto_key}) resta "
                 f"attiva con la {auto_band}: {topics}, "
                 f"possibili alert doppi.")
    await query.edit_message_text(text)


ELIMINA_USAGE = "Uso: /elimina CHIAVE (es. /elimina PSACAG0491, la chiave è in /elenco)"

MODIFICA_USAGE = (
    "Uso:\n"
    "/modifica CHIAVE GG-MM-AAAA [GG-MM-AAAA ritorno]\n"
    "/modifica CHIAVE GG-MM-AAAA senza-ritorno\n"
    "/modifica CHIAVE andata 06:00-12:00 ritorno 17:00-\n"
    "/modifica CHIAVE andata tutto (nessun limite orario)\n"
    "/modifica CHIAVE nota testo libero (nota rimuovi la cancella)\n"
    "Date e fasce si possono combinare. Esempio:\n"
    "/modifica PSACAG0491 20-02-2027 22-02-2027 andata 06:00-12:00\n"
    "Cambiando le date parte una nuova baseline per gli alert: lo "
    "storico precedente resta per le statistiche, ma i prezzi delle "
    "vecchie date non generano confronti."
)


def _is_manageable(search: MonitoredSearch) -> bool:
    """Manuale o promosso: i soli monitoraggi modificabili/eliminabili.

    Gli automatici non promossi si gestiscono con /automatiche.
    """
    return (search.monitor_type == MonitorType.MANUAL
            or search.full_monitoring)


def _describe_search(search: MonitoredSearch) -> str:
    text = (f"{search.flight_key} · {search.origin} → {search.destination}, "
            f"andata {search.departure_date:%d/%m/%Y}")
    if search.return_date:
        text += f", ritorno {search.return_date:%d/%m/%Y}"
    if search.monitor_type == MonitorType.AUTO_WEEKEND:
        text += " (promosso da automatico)"
    if getattr(search, "note", None):
        text += f"\n📝 {search.note}"
    return text


def _delete_search(session, search: MonitoredSearch) -> str:
    """Elimina un monitoraggio (senza commit): soft delete.

    Ritorna "deleted" (manuale disattivato, storico conservato),
    "demoted" (promosso tornato automatico: promozione rimossa, topic
    di rotta ripristinato, stessa riga e storico),
    "demoted_deactivated" (promosso fuori dalla configurazione
    automatica: disattivato subito, come farebbe la sync, storico
    conservato), "inactive" (già eliminato/scaduto) o "auto"
    (automatico non promosso: si gestisce con /automatiche).
    """
    if not search.active:
        return "inactive"
    if search.monitor_type == MonitorType.AUTO_WEEKEND:
        if not search.full_monitoring:
            return "auto"
        search.full_monitoring = False
        search.explicit_window_override = False
        # Fasce automatiche configurate subito, non alla prossima
        # sync: la fascia esplicita del promosso non deve restare in
        # vigore da automatico (review CodeRabbit PR #21).
        restored = restore_configured_windows(
            session, search, WEEKENDS_HORIZON_TO_TRACK)
        if not restored:
            # Date fuori configurazione automatica (es. modificate da
            # promosso): la sync disattiverebbe la riga come non
            # desiderata; farlo subito evita che resti attiva da
            # automatico con la fascia esplicita del promosso
            # (review CodeRabbit PR #21). Storico conservato.
            search.active = False
        bump_lifecycle_revision(search)
        for route in AUTO_ROUTES:
            if (route["origin"], route["destination"]) == \
                    (search.origin, search.destination):
                search.telegram_topic_id = route["topic_id"]
                break
        session.flush()
        return "demoted" if restored else "demoted_deactivated"
    search.active = False
    bump_lifecycle_revision(search)
    session.flush()
    return "deleted"


def _parse_modifica_args(tokens: list[str]) -> dict:
    """Argomenti di /modifica dopo la chiave.

    Date GG-MM-AAAA in ordine (andata, ritorno), "senza-ritorno" per
    togliere il ritorno, "andata FASCIA" / "ritorno FASCIA" con le
    fasce di /automatiche (14:00-, -07:30, 05:00-07:30, tutto).
    Solleva ValueError con messaggio in italiano.
    """
    dates: list[datetime] = []
    windows: dict[str, tuple] = {}
    clear_return = False
    note = None
    note_changed = False
    index = 0
    while index < len(tokens):
        token = tokens[index].strip().lower()
        if token == "nota":
            # La nota consuma tutto il resto: "nota rimuovi" la cancella.
            rest = " ".join(tokens[index + 1:]).strip()
            if rest.lower() in ("rimuovi", "cancella", "-"):
                note = None
            else:
                note = _validate_note(rest)
            note_changed = True
            index = len(tokens)
            continue
        if token in ("senza-ritorno", "senza_ritorno", "solo-andata"):
            if clear_return:
                raise ValueError("Hai indicato due volte senza-ritorno.")
            clear_return = True
            index += 1
            continue
        if token in ("andata", "ritorno"):
            if token in windows:
                raise ValueError(f"Hai indicato due fasce per {token}: indicane una sola.")
            if index + 1 >= len(tokens):
                raise ValueError(f"Manca la fascia oraria dopo '{token}'.")
            windows[token] = parse_window(tokens[index + 1])
            index += 2
            continue
        try:
            parsed = datetime.strptime(token, "%d-%m-%Y")
        except ValueError:
            raise ValueError(
                f"Argomento non valido: '{tokens[index]}'. Date in "
                f"formato GG-MM-AAAA, fasce come 'andata 06:00-12:00'.")
        if len(dates) >= 2:
            raise ValueError("Hai indicato più di due date: andata e ritorno.")
        dates.append(parsed)
        index += 1
    if clear_return and len(dates) >= 2:
        raise ValueError(
            "Non puoi indicare sia la data di ritorno sia senza-ritorno.")
    if len(dates) == 2 and dates[1] < dates[0]:
        raise ValueError("La data di ritorno è prima dell'andata.")
    if not dates and not clear_return and not windows and not note_changed:
        raise ValueError("Nessuna modifica indicata.")
    return {"dates": dates, "windows": windows,
            "clear_return": clear_return,
            "note": note, "note_changed": note_changed}


def _apply_window(search: MonitoredSearch, leg: str, window: tuple) -> None:
    """Fascia a minuto + colonne orarie allineate, come le automatiche."""
    earliest, latest = window
    leg = {"andata": "departure", "ritorno": "return"}[leg]
    setattr(search, f"earliest_{leg}_minute", earliest)
    setattr(search, f"latest_{leg}_minute", latest)
    setattr(search, f"earliest_{leg}_hour",
            earliest // 60 if earliest is not None else None)
    setattr(search, f"latest_{leg}_hour",
            latest // 60 if latest is not None else None)


def _modify_search(session, search: MonitoredSearch, changes: dict,
                   now: datetime | None = None) -> dict:
    """Applica le modifiche (senza commit). Ritorna un riepilogo.

    Solleva ValueError (messaggio in italiano) per duplicati e date
    incoerenti, senza applicare nulla. Cambio date = nuova baseline
    alert (alert_baseline_reset_at); cambio sola fascia = continuità
    di confronto, come per le automatiche. Il gate giornaliero
    SerpApi è legato alla riga (search_id) e non viene toccato.
    """
    now = now or datetime.utcnow()
    dates = changes["dates"]
    new_departure = dates[0] if dates else search.departure_date
    if changes["clear_return"]:
        new_return = None
    elif len(dates) >= 2:
        new_return = dates[1]
    else:
        new_return = search.return_date
    if new_return is not None and new_return.date() < new_departure.date():
        raise ValueError(
            "La data di ritorno attuale è prima della nuova andata: "
            "indica anche la nuova data di ritorno o senza-ritorno.")
    # Identita' per giorno di calendario, come la sync automatica:
    # le righe automatiche legacy portano le 17:00 nelle date, e un
    # confronto esatto sui timestamp mancherebbe il duplicato sullo
    # stesso giorno (review CodeRabbit PR #21). Stesso giorno =
    # nessuna modifica di data: si conserva il timestamp esistente
    # e non si azzera la baseline per un non-cambiamento.
    def _same_day(a, b):
        return (a is None and b is None) or (
            a is not None and b is not None and a.date() == b.date())

    departure_changed = not _same_day(new_departure, search.departure_date)
    return_changed = not _same_day(new_return, search.return_date)
    dates_changed = departure_changed or return_changed
    if not departure_changed:
        new_departure = search.departure_date
    if not return_changed:
        new_return = search.return_date
    if dates_changed:
        candidates = session.query(MonitoredSearch).filter(
            MonitoredSearch.id != search.id,
            MonitoredSearch.origin == search.origin,
            MonitoredSearch.destination == search.destination,
            MonitoredSearch.monitor_type == search.monitor_type,
        ).all()
        duplicate = next(
            (c for c in candidates
             if _same_day(c.departure_date, new_departure)
             and _same_day(c.return_date, new_return)), None)
        if duplicate is not None:
            state = "attivo" if duplicate.active else "non attivo"
            raise ValueError(
                f"Esiste già un monitoraggio {state} identico "
                f"({duplicate.flight_key}): modifica non applicata, "
                f"niente duplicati.")
    search.departure_date = new_departure
    search.return_date = new_return
    for leg, window in changes["windows"].items():
        _apply_window(search, leg, window)
    if changes["windows"] and search.monitor_type == MonitorType.AUTO_WEEKEND:
        # Fascia esplicita su un promosso: la sync automatica non la
        # deve sovrascrivere (review CodeRabbit PR #21).
        search.explicit_window_override = True
    if dates_changed:
        red_period = _find_red_period(new_departure)
        search.red_period_name = red_period.name if red_period else None
        search.alert_baseline_reset_at = now
    if changes.get("note_changed"):
        search.note = changes.get("note")
    bump_lifecycle_revision(search)
    session.flush()
    # Avviso non bloccante (decisione Alexander 2026-12-30): se le
    # nuove date cadono su una gemella attiva dell'altro tipo
    # (manuale spostata su un'automatica o promosso spostato su una
    # manuale), la modifica si applica ma il messaggio di conferma
    # segnala il duplicato. Nessuna pulizia automatica.
    duplicate_twin = None
    if dates_changed:
        other_type = (MonitorType.MANUAL
                      if search.monitor_type == MonitorType.AUTO_WEEKEND
                      else MonitorType.AUTO_WEEKEND)
        duplicate_twin = _find_twin(
            session, search.origin, search.destination,
            search.departure_date, search.return_date, other_type,
            exclude_id=search.id)
    return {"dates_changed": dates_changed,
            "windows_changed": bool(changes["windows"]),
            "note_changed": bool(changes.get("note_changed")),
            "duplicate_twin_key": (duplicate_twin.flight_key
                                   if duplicate_twin else None),
            "duplicate_twin_type": (duplicate_twin.monitor_type
                                    if duplicate_twin else None),
            "duplicate_twin_same_topic": bool(
                duplicate_twin is not None
                and duplicate_twin.telegram_topic_id is not None
                and duplicate_twin.telegram_topic_id
                == search.telegram_topic_id)}


def _confirmation_keyboard(search: MonitoredSearch) -> InlineKeyboardMarkup:
    # Conferma legata alla revisione (review CodeRabbit PR #21): se
    # nel frattempo il monitoraggio viene modificato, eliminato e
    # riattivato o de-promosso, la revisione avanza e questa
    # conferma vecchia non elimina la configurazione nuova.
    revision = lifecycle_revision_of(search)
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(
            "✅ Sì, elimina",
            callback_data=f"delok|{search.id}|{revision}"),
        InlineKeyboardButton("↩️ Annulla",
                             callback_data=f"delno|{search.id}"),
    ]])


def _delete_confirmation_text(search: MonitoredSearch) -> str:
    if search.monitor_type == MonitorType.AUTO_WEEKEND:
        effect = ("È un promosso: se le date sono nella "
                  "configurazione automatica tornerà monitoraggio "
                  "automatico (niente più rincari, alert nel topic "
                  "di rotta); se le date sono fuori configurazione "
                  "(modificate o senza ritorno) verrà disattivato: "
                  "niente più controlli né alert. "
                  "Storico conservato in entrambi i casi.")
    else:
        effect = ("Il monitoraggio verrà disattivato: niente più "
                  "controlli né alert. Storico conservato per le "
                  "statistiche; ricreandolo con /monitora si riattiva "
                  "la stessa chiave.")
    return f"Eliminare {_describe_search(search)}?\n{effect}"


async def elimina(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Chiede conferma per eliminare un monitoraggio manuale/promosso."""
    chat = update.effective_chat
    if chat is None or chat.id != TELEGRAM_CHAT_ID:
        await update.message.reply_text(
            "Questo comando è disponibile solo nel gruppo configurato del bot.")
        return
    args = context.args or []
    if len(args) != 1 or not FLIGHT_KEY_PATTERN.match(args[0].upper()):
        await update.message.reply_text(ELIMINA_USAGE)
        return
    flight_key = args[0].upper()
    session = SessionLocal()
    try:
        search = session.query(MonitoredSearch).filter_by(
            flight_key=flight_key).first()
        if search is None:
            await update.message.reply_text(
                f"Nessun volo trovato con chiave {flight_key}.")
            return
        if not search.active:
            await update.message.reply_text(
                f"{flight_key} non è più attivo (già eliminato o scaduto).")
            return
        if not _is_manageable(search):
            await update.message.reply_text(
                f"{flight_key} è un monitoraggio automatico: si gestisce "
                f"con /automatiche, non si elimina singolarmente.")
            return
        text = _delete_confirmation_text(search)
        keyboard = _confirmation_keyboard(search)
    finally:
        session.close()
    await update.message.reply_text(text, reply_markup=keyboard)


async def modifica(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Modifica date/fasce di un monitoraggio manuale o promosso."""
    chat = update.effective_chat
    if chat is None or chat.id != TELEGRAM_CHAT_ID:
        await update.message.reply_text(
            "Questo comando è disponibile solo nel gruppo configurato del bot.")
        return
    args = context.args or []
    if not args:
        await _start_modifica_wizard(update, context)
        return
    if len(args) < 2 or not FLIGHT_KEY_PATTERN.match(args[0].upper()):
        await update.message.reply_text(MODIFICA_USAGE)
        return
    flight_key = args[0].upper()
    try:
        changes = _parse_modifica_args(args[1:])
    except ValueError as error:
        await update.message.reply_text(f"⚠️ {error}\n\n{MODIFICA_USAGE}")
        return
    session = SessionLocal()
    try:
        search = session.query(MonitoredSearch).filter_by(
            flight_key=flight_key).first()
        if search is None:
            await update.message.reply_text(
                f"Nessun volo trovato con chiave {flight_key}.")
            return
        if not search.active:
            await update.message.reply_text(
                f"{flight_key} non è più attivo (eliminato o scaduto): "
                f"non può essere modificato.")
            return
        if not _is_manageable(search):
            await update.message.reply_text(
                f"{flight_key} è un monitoraggio automatico: giorni e "
                f"fasce si cambiano con /automatiche.")
            return
        try:
            summary = _modify_search(session, search, changes)
        except ValueError as error:
            session.rollback()
            await update.message.reply_text(f"⚠️ {error}")
            return
        session.commit()
        text = f"✅ Modificato: {_describe_search(search)}"
        if summary["dates_changed"]:
            text += ("\nNuova baseline per gli alert dalle nuove date; "
                     "storico precedente conservato per le statistiche.")
        text += _duplicate_twin_warning(summary)
    except Exception:
        session.rollback()
        logger.exception("Comando /modifica fallito")
        await update.message.reply_text(
            "Non sono riuscito a modificare il monitoraggio. Riprova più tardi.")
        return
    finally:
        session.close()
    await update.message.reply_text(text)


async def gestisci_pulsanti_elenco(update: Update,
                                   context: ContextTypes.DEFAULT_TYPE):
    """Callback pulsanti Modifica/Elimina di /elenco e conferma elimina.

    Solo gruppo configurato; ogni callback riverifica esistenza e
    stato: un vecchio pulsante su un monitoraggio già eliminato,
    de-promosso o modificato non deve agire alla cieca.
    """
    query = update.callback_query
    chat = update.effective_chat
    if chat is None or chat.id != TELEGRAM_CHAT_ID:
        await query.answer(
            "Disponibile solo nel gruppo configurato del bot.",
            show_alert=True)
        return
    try:
        parts = query.data.split("|")
        action = parts[0]
        search_id = int(parts[1])
        confirmation_revision = int(parts[2]) if len(parts) > 2 else None
    except (ValueError, AttributeError, IndexError):
        await query.answer("Errore nel leggere il pulsante.", show_alert=True)
        return

    if action == "delno":
        await query.answer("Eliminazione annullata.")
        try:
            await query.edit_message_text("↩️ Eliminazione annullata.")
        except Exception:
            logger.warning("Edit annullamento elimina fallito", exc_info=True)
        return

    session = SessionLocal()
    try:
        search = session.query(MonitoredSearch).filter_by(id=search_id).first()
        if search is None:
            await query.answer("Monitoraggio non trovato.", show_alert=True)
            return
        flight_key = search.flight_key or f"#{search.id}"
        if not search.active:
            await query.answer(
                f"{flight_key} non è più attivo (eliminato o scaduto).",
                show_alert=True)
            return
        if not _is_manageable(search):
            await query.answer(
                f"{flight_key} è tornato automatico: si gestisce con "
                f"/automatiche.", show_alert=True)
            return

        if action == "mod":
            state = _wizard_start(
                context, "modifica", search_id=search.id,
                lifecycle_revision=lifecycle_revision_of(search))
            state["step"] = "modmenu"
            await query.answer()
            if query.message is not None:
                await query.message.reply_text(
                    f"✏️ {_describe_search(search)}\n\nCosa vuoi cambiare?",
                    reply_markup=_modifica_menu_keyboard(search.id, token=state["token"]))
            return
        if action == "del":
            await query.answer()
            if query.message is not None:
                await query.message.reply_text(
                    _delete_confirmation_text(search),
                    reply_markup=_confirmation_keyboard(search))
            return
        if action == "delok":
            if confirmation_revision != lifecycle_revision_of(search):
                await query.answer(
                    f"{flight_key} è cambiato dopo questa conferma: "
                    "niente eliminato, richiedi di nuovo l'eliminazione "
                    "per confermare la configurazione attuale.",
                    show_alert=True)
                return
            outcome = _delete_search(session, search)
            if outcome in ("deleted", "demoted", "demoted_deactivated"):
                session.commit()
            described = _describe_search(search)
    finally:
        session.close()

    if action != "delok":
        await query.answer("Pulsante non riconosciuto.", show_alert=True)
        return
    if outcome == "demoted":
        text = (f"🗑 {described}: promozione rimossa, tornato "
                f"monitoraggio automatico. Storico conservato.")
    elif outcome == "demoted_deactivated":
        text = (f"🗑 {described}: promozione rimossa, ma le date non "
                f"sono nella configurazione automatica: monitoraggio "
                f"disattivato. Storico conservato per le statistiche.")
    elif outcome == "deleted":
        text = (f"🗑 {described}: monitoraggio eliminato. "
                f"Storico conservato per le statistiche.")
    else:
        text = f"{flight_key} non è più attivo: niente da eliminare."
    # Ack breve: la descrizione completa (con nota) puo' superare il
    # limite Telegram per answerCallbackQuery (200 caratteri) e
    # bloccare l'edit di conferma dopo l'eliminazione gia' committata.
    await query.answer("Fatto 🗑" if outcome in (
        "deleted", "demoted", "demoted_deactivated")
                       else "Niente da eliminare.")
    try:
        await query.edit_message_text(text)
    except Exception:
        logger.warning("Edit conferma elimina fallito", exc_info=True)



# ---------------------------------------------------------------------------
# Procedure guidate a pulsanti (/cerca e /modifica senza argomenti).
#
# Toccare un comando nel menu "/" di Telegram lo invia subito, senza
# possibilità di pre-compilare il testo: la guidata a pulsanti inline
# è la soluzione. Stato in context.user_data (per utente), con scadenza:
# pulsanti vecchi o di un'altra sessione non agiscono (controllo step).
# ---------------------------------------------------------------------------

import calendar as _calendar
import secrets as _secrets
from datetime import date as _date, timedelta as _timedelta

_WIZARD_TIMEOUT = _timedelta(minutes=15)
_MONTH_NAMES = ("gennaio", "febbraio", "marzo", "aprile", "maggio",
                "giugno", "luglio", "agosto", "settembre", "ottobre",
                "novembre", "dicembre")
_FASCIA_PRESETS = (
    ("tutto", "Tutto il giorno", None),
    ("mattina", "Mattina 06:00-12:00", (360, 720)),
    ("pomeriggio", "Pomeriggio 12:00-18:00", (720, 1080)),
    ("sera", "Sera 18:00-23:59", (1080, 1439)),
)
_FREQUENT_AIRPORTS = (("PSA", "Pisa (PSA)"), ("CAG", "Cagliari (CAG)"))


def _wizard_state(context) -> dict | None:
    state = context.user_data.get("wizard")
    if state is None:
        return None
    if datetime.now() - state["started_at"] > _WIZARD_TIMEOUT:
        context.user_data.pop("wizard", None)
        return None
    return state


def _wizard_start(context, kind: str, **extra) -> dict:
    # Token di sessione: ogni pulsante guidato lo porta in coda al
    # callback e il gestore rifiuta pulsanti di sessioni precedenti
    # (un vecchio pulsante non deve agire sul monitoraggio della
    # sessione nuova allo stesso passo). Review CodeRabbit PR #21.
    state = {"kind": kind, "step": None, "started_at": datetime.now(),
             "token": _secrets.token_hex(4), **extra}
    context.user_data["wizard"] = state
    return state


def _wizard_clear(context) -> None:
    context.user_data.pop("wizard", None)


def _wiz_suffix(token) -> str:
    return f"|~{token}" if token else ""


def _cancel_button(token=None) -> list:
    return [InlineKeyboardButton(
        "↩️ Annulla", callback_data=f"wiz|cancel{_wiz_suffix(token)}")]


def _calendar_keyboard(year: int, month: int, min_date: _date,
                       step: str, token=None) -> InlineKeyboardMarkup:
    suffix = _wiz_suffix(token)
    """Calendario inline: giorni passati non selezionabili, nav mesi."""
    rows = [[InlineKeyboardButton(
        f"{_MONTH_NAMES[month - 1]} {year}", callback_data=f"wiz|noop{suffix}")]]
    rows.append([InlineKeyboardButton(day, callback_data=f"wiz|noop{suffix}")
                 for day in ("Lu", "Ma", "Me", "Gi", "Ve", "Sa", "Do")])
    for week in _calendar.monthcalendar(year, month):
        row = []
        for day in week:
            if day == 0:
                row.append(InlineKeyboardButton(" ", callback_data=f"wiz|noop{suffix}"))
                continue
            current = _date(year, month, day)
            if current < min_date:
                row.append(InlineKeyboardButton(
                    "·", callback_data=f"wiz|noop{suffix}"))
            else:
                row.append(InlineKeyboardButton(
                    str(day),
                    callback_data=f"wiz|cal|{step}|{current.isoformat()}{suffix}"))
        rows.append(row)
    prev_year, prev_month = (year - 1, 12) if month == 1 else (year, month - 1)
    next_year, next_month = (year + 1, 1) if month == 12 else (year, month + 1)
    nav = []
    if (prev_year, prev_month) >= (min_date.year, min_date.month):
        nav.append(InlineKeyboardButton(
            "◀", callback_data=f"wiz|nav|{step}|{prev_year}-{prev_month:02d}{suffix}"))
    nav.append(InlineKeyboardButton(
        "▶", callback_data=f"wiz|nav|{step}|{next_year}-{next_month:02d}{suffix}"))
    rows.append(nav)
    if step in ("ret", "modret"):
        rows.append([InlineKeyboardButton(
            "Solo andata", callback_data=f"wiz|oneway{suffix}")])
    rows.append(_cancel_button(token))
    return InlineKeyboardMarkup(rows)


def _airport_keyboard(step: str, exclude: str | None = None, token=None):
    suffix = _wiz_suffix(token)
    rows = [[InlineKeyboardButton(
        label, callback_data=f"wiz|{step}|{code}{suffix}")]
            for code, label in _FREQUENT_AIRPORTS if code != exclude]
    rows.append([InlineKeyboardButton(
        "Altro aeroporto (scrivi il codice IATA)",
        callback_data=f"wiz|altro|{step}{suffix}")])
    rows.append(_cancel_button(token))
    return InlineKeyboardMarkup(rows)


def _fascia_keyboard(step: str, token=None) -> InlineKeyboardMarkup:
    suffix = _wiz_suffix(token)
    rows = [[InlineKeyboardButton(
        label, callback_data=f"wiz|fascia|{step}|{code}{suffix}")]
            for code, label, _window in _FASCIA_PRESETS]
    rows.append(_cancel_button(token))
    return InlineKeyboardMarkup(rows)


def _fascia_by_code(code: str):
    for preset_code, label, window in _FASCIA_PRESETS:
        if preset_code == code:
            return label, window
    return None, None


async def _start_cerca_wizard(update, context):
    chat = update.effective_chat
    if chat is None or chat.id != TELEGRAM_CHAT_ID:
        await update.message.reply_text(
            "Questo comando è disponibile solo nel gruppo configurato del bot.")
        return
    state = _wizard_start(context, "cerca")
    state["step"] = "origin"
    await update.message.reply_text(
        "🔎 Ricerca guidata — da dove parti?",
        reply_markup=_airport_keyboard("origin", token=state["token"]))


async def _start_modifica_wizard(update, context):
    chat = update.effective_chat
    if chat is None or chat.id != TELEGRAM_CHAT_ID:
        await update.message.reply_text(
            "Questo comando è disponibile solo nel gruppo configurato del bot.")
        return
    session = SessionLocal()
    try:
        searches = session.query(MonitoredSearch).filter_by(
            monitor_type=MonitorType.MANUAL, active=True).all()
        searches += session.query(MonitoredSearch).filter_by(
            monitor_type=MonitorType.AUTO_WEEKEND, full_monitoring=True,
            active=True).all()
        described = [(s.id, _describe_search(s).split("\n")[0])
                     for s in searches]
    finally:
        session.close()
    if not described:
        await update.message.reply_text(
            "Nessun monitoraggio manuale o promosso attivo da modificare.")
        return
    state = _wizard_start(context, "modifica")
    state["step"] = "modsel"
    rows = [[InlineKeyboardButton(label, callback_data=f"wiz|modsel|{sid}|~{state['token']}")]
            for sid, label in described]
    rows.append(_cancel_button(state["token"]))
    await update.message.reply_text(
        "✏️ Modifica guidata — quale monitoraggio?",
        reply_markup=InlineKeyboardMarkup(rows))


def _modifica_menu_keyboard(search_id: int, token=None) -> InlineKeyboardMarkup:
    suffix = _wiz_suffix(token)
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(
            "📅 Cambia date",
            callback_data=f"wiz|modmenu|date|{search_id}{suffix}")],
        [InlineKeyboardButton(
            "🕐 Fascia andata",
            callback_data=f"wiz|modmenu|fascia_andata|{search_id}{suffix}"),
         InlineKeyboardButton(
            "🕐 Fascia ritorno",
            callback_data=f"wiz|modmenu|fascia_ritorno|{search_id}{suffix}")],
        [InlineKeyboardButton(
            "📝 Nota",
            callback_data=f"wiz|modmenu|nota|{search_id}{suffix}"),
         InlineKeyboardButton(
            "🗑 Rimuovi nota",
            callback_data=f"wiz|modmenu|nota_rimuovi|{search_id}{suffix}")],
        _cancel_button(token),
    ])


async def _wizard_edit(query, text, keyboard=None):
    try:
        await query.edit_message_text(text, reply_markup=keyboard)
    except Exception:
        logger.warning("Edit messaggio guidata fallito", exc_info=True)
        if query.message is not None:
            await query.message.reply_text(text, reply_markup=keyboard)


async def _wizard_prompt_text(query, state, text, placeholder):
    """Prompt di testo libero con ForceReply selettivo.

    La risposta deve essere una reply a QUESTO messaggio: il gestore
    rifiuta testi liberi o risposte a prompt vecchi, e con la
    privacy mode attiva nei gruppi Telegram consegna al bot le
    risposte ai suoi messaggi (review CodeRabbit PR #21).
    """
    # ForceReply selettivo raggiunge solo gli utenti menzionati o
    # l'autore del messaggio a cui si risponde: il prompt risponde a
    # un menu del bot, quindi senza menzione chi ha premuto il
    # pulsante non riceverebbe l'interfaccia di risposta (review
    # CodeRabbit PR #21).
    user = getattr(query, "from_user", None)
    entities = None
    if user is not None:
        mention = getattr(user, "first_name", None) or "Tu"
        # Telegram misura offset/length delle entity in unita' di
        # codice UTF-16: un nome con caratteri fuori BMP (emoji)
        # con len() Python darebbe un confine entity invalido
        # (review CodeRabbit PR #21).
        entities = [MessageEntity(
            type=MessageEntity.TEXT_MENTION, offset=0,
            length=len(mention.encode("utf-16-le")) // 2, user=user)]
        text = f"{mention}: {text}"
    sent = await query.message.reply_text(
        text, entities=entities, reply_markup=ForceReply(
            selective=True, input_field_placeholder=placeholder))
    state["prompt_message_id"] = getattr(sent, "message_id", None)


async def _wizard_apply_modifica(query, context, state, changes):
    """Applica una modifica guidata e chiude la sessione."""
    session = SessionLocal()
    try:
        search = session.query(MonitoredSearch).filter_by(
            id=state["search_id"]).first()
        if search is None or not search.active or not _is_manageable(search):
            _wizard_clear(context)
            await query.answer(
                "Monitoraggio non più modificabile.", show_alert=True)
            return
        if state.get("lifecycle_revision") is not None and \
                state["lifecycle_revision"] != lifecycle_revision_of(search):
            # Guidata aperta prima di elimina+riattiva (o altra
            # modifica): la revisione e' avanzata, questa sessione
            # vecchia non deve applicare nulla sulla configurazione
            # nuova (review CodeRabbit PR #21).
            _wizard_clear(context)
            await query.answer(
                "Monitoraggio cambiato dopo l'apertura della guidata: "
                "niente applicato, riparti con /modifica.",
                show_alert=True)
            return
        try:
            summary = _modify_search(session, search, changes)
        except ValueError as error:
            session.rollback()
            await query.answer(str(error), show_alert=True)
            return
        session.commit()
        text = f"✅ Modificato: {_describe_search(search)}"
        if summary["dates_changed"]:
            text += ("\nNuova baseline per gli alert dalle nuove date; "
                     "storico precedente conservato per le statistiche.")
        text += _duplicate_twin_warning(summary)
    finally:
        session.close()
    _wizard_clear(context)
    await query.answer("Modifica applicata ✅")
    await _wizard_edit(query, text)


async def gestisci_guidata(update: Update,
                           context: ContextTypes.DEFAULT_TYPE):
    """Callback delle procedure guidate /cerca e /modifica."""
    query = update.callback_query
    chat = update.effective_chat
    if chat is None or chat.id != TELEGRAM_CHAT_ID:
        await query.answer(
            "Disponibile solo nel gruppo configurato del bot.",
            show_alert=True)
        return
    parts = (query.data or "").split("|")
    # Token di sessione in coda: pulsanti di una sessione precedente
    # (o senza token) non agiscono sulla sessione corrente.
    callback_token = None
    if parts and parts[-1].startswith("~"):
        callback_token = parts.pop()[1:]
    action = parts[1] if len(parts) > 1 else ""
    if action == "noop":
        await query.answer()
        return
    state = _wizard_state(context)
    if state is not None and callback_token != state.get("token"):
        await query.answer(
            "Pulsante di una sessione precedente: usa l'ultimo "
            "messaggio della procedura.", show_alert=True)
        return
    if action == "cancel":
        _wizard_clear(context)
        await query.answer("Procedura annullata.")
        await _wizard_edit(query, "↩️ Procedura annullata.")
        return
    if state is None:
        await query.answer(
            "Sessione guidata scaduta: riparti con /cerca o /modifica.",
            show_alert=True)
        return

    today = _date.today()

    # --- /cerca guidata -------------------------------------------------
    if state["kind"] == "cerca":
        if action in ("origin", "dest") and state["step"] == action:
            code = parts[2]
            state[action] = code
            if action == "origin":
                state["step"] = "dest"
                await query.answer()
                await _wizard_edit(
                    query, f"🔎 Da {code} — dove vai?",
                    _airport_keyboard("dest", exclude=code, token=state["token"]))
            else:
                state["step"] = "dep"
                await query.answer()
                await _wizard_edit(
                    query,
                    f"🔎 {state['origin']} → {code} — data di andata?",
                    _calendar_keyboard(today.year, today.month, today,
                                       "dep", token=state["token"]))
            return
        if action == "altro" and state["step"] == parts[2]:
            state["step"] = f"{parts[2]}_text"
            await query.answer()
            await _wizard_prompt_text(
                query, state,
                "Rispondi a questo messaggio con il codice IATA "
                "dell'aeroporto (3 lettere, es. FCO):", "FCO")
            return
        if action == "nav" and state["step"] == parts[2]:
            year, month = (int(x) for x in parts[3].split("-"))
            min_date = (state.get("dep_date") or today) \
                if parts[2] == "ret" else today
            await query.answer()
            label = "data di andata" if parts[2] == "dep" else "data di ritorno"
            await _wizard_edit(
                query,
                f"🔎 {state['origin']} → {state['dest']} — {label}?",
                _calendar_keyboard(year, month, min_date, parts[2], token=state["token"]))
            return
        if action == "cal" and state["step"] == parts[2]:
            chosen = _date.fromisoformat(parts[3])
            if parts[2] == "dep":
                if chosen < today:
                    await query.answer("Data passata.", show_alert=True)
                    return
                state["dep_date"] = chosen
                state["step"] = "ret"
                await query.answer()
                await _wizard_edit(
                    query,
                    f"🔎 Andata {chosen:%d/%m/%Y} — data di ritorno?",
                    _calendar_keyboard(chosen.year, chosen.month, chosen,
                                       "ret", token=state["token"]))
            else:
                if chosen < state["dep_date"]:
                    await query.answer(
                        "Il ritorno non può essere prima dell'andata.",
                        show_alert=True)
                    return
                state["ret_date"] = chosen
                state["step"] = "fascia"
                await query.answer()
                await _wizard_edit(
                    query, "🔎 Fascia oraria di partenza preferita?",
                    _fascia_keyboard("cerca", token=state["token"]))
            return
        if action == "oneway" and state["step"] == "ret":
            state["ret_date"] = None
            state["step"] = "fascia"
            await query.answer()
            await _wizard_edit(
                query, "🔎 Fascia oraria di partenza preferita?",
                _fascia_keyboard("cerca", token=state["token"]))
            return
        if action == "fascia" and state["step"] == "fascia" \
                and parts[2] == "cerca":
            label, window = _fascia_by_code(parts[3])
            state["fascia_label"], state["fascia"] = label, window
            state["step"] = "confirm"
            dep, ret = state["dep_date"], state.get("ret_date")
            text = (f"🔎 Riepilogo ricerca\n"
                    f"{state['origin']} → {state['dest']}\n"
                    f"Andata: {dep:%d/%m/%Y}\n"
                    f"Ritorno: {ret:%d/%m/%Y}\n" if ret else
                    f"🔎 Riepilogo ricerca\n"
                    f"{state['origin']} → {state['dest']}\n"
                    f"Andata: {dep:%d/%m/%Y} (solo andata)\n")
            text += f"Fascia partenza: {label}\n\nConfermi la ricerca?"
            await query.answer()
            await _wizard_edit(query, text, InlineKeyboardMarkup([
                [InlineKeyboardButton("🔎 Cerca",
                                      callback_data=f"wiz|confirm|~{state['token']}")],
                _cancel_button(state["token"]),
            ]))
            return
        if action == "confirm" and state["step"] == "confirm":
            origin, dest = state["origin"], state["dest"]
            dep = datetime(state["dep_date"].year, state["dep_date"].month,
                           state["dep_date"].day)
            ret = state.get("ret_date")
            ret_dt = (datetime(ret.year, ret.month, ret.day)
                      if ret else None)
            fascia = state.get("fascia")
            _wizard_clear(context)  # doppi tocchi: sessione chiusa subito
            await query.answer("Ricerca avviata 🔎")
            await _wizard_edit(
                query,
                f"🔎 Ricerca {origin} → {dest} {dep:%d/%m/%Y} avviata.")
            if query.message is not None:
                await _execute_cerca(query.message.reply_text, origin,
                                     dest, dep, ret_dt, fascia=fascia)
            return

    # --- /modifica guidata ----------------------------------------------
    if state["kind"] == "modifica":
        if action == "modsel" and state["step"] == "modsel":
            search_id = int(parts[2])
            session = SessionLocal()
            try:
                search = session.query(MonitoredSearch).filter_by(
                    id=search_id).first()
                described = (_describe_search(search)
                             if search is not None else None)
                manageable = (search is not None and search.active
                              and _is_manageable(search))
                revision = (lifecycle_revision_of(search)
                            if search is not None else None)
            finally:
                session.close()
            if not manageable:
                await query.answer(
                    "Monitoraggio non più modificabile.", show_alert=True)
                return
            state["search_id"] = search_id
            state["lifecycle_revision"] = revision
            state["step"] = "modmenu"
            await query.answer()
            await _wizard_edit(
                query, f"✏️ {described}\n\nCosa vuoi cambiare?",
                _modifica_menu_keyboard(search_id, token=state["token"]))
            return
        if action == "modmenu" and state["step"] == "modmenu":
            choice, search_id = parts[2], int(parts[3])
            if search_id != state.get("search_id"):
                await query.answer("Pulsante vecchio.", show_alert=True)
                return
            if choice == "date":
                state["step"] = "moddep"
                await query.answer()
                await _wizard_edit(
                    query, "📅 Nuova data di andata?",
                    _calendar_keyboard(today.year, today.month, today,
                                       "moddep", token=state["token"]))
                return
            if choice in ("fascia_andata", "fascia_ritorno"):
                state["step"] = choice
                await query.answer()
                leg = "andata" if choice == "fascia_andata" else "ritorno"
                await _wizard_edit(
                    query, f"🕐 Nuova fascia {leg}?",
                    _fascia_keyboard(choice, token=state["token"]))
                return
            if choice == "nota":
                state["step"] = "nota_text"
                await query.answer()
                await _wizard_prompt_text(
                    query, state,
                    f"Rispondi a questo messaggio con la nota "
                    f"(massimo {NOTE_MAX_LENGTH} caratteri):", "Nota")
                return
            if choice == "nota_rimuovi":
                await _wizard_apply_modifica(query, context, state, {
                    "dates": [], "windows": {}, "clear_return": False,
                    "note": None, "note_changed": True})
                return
        if action == "nav" and state["step"] == parts[2] \
                and parts[2] in ("moddep", "modret"):
            year, month = (int(x) for x in parts[3].split("-"))
            min_date = (state.get("mod_dep_date") or today) \
                if parts[2] == "modret" else today
            await query.answer()
            label = "andata" if parts[2] == "moddep" else "ritorno"
            await _wizard_edit(
                query, f"📅 Nuova data di {label}?",
                _calendar_keyboard(year, month, min_date, parts[2], token=state["token"]))
            return
        if action == "cal" and state["step"] == parts[2] \
                and parts[2] in ("moddep", "modret"):
            chosen = _date.fromisoformat(parts[3])
            if parts[2] == "moddep":
                if chosen < today:
                    await query.answer("Data passata.", show_alert=True)
                    return
                state["mod_dep_date"] = chosen
                state["step"] = "modret"
                await query.answer()
                await _wizard_edit(
                    query,
                    f"📅 Andata {chosen:%d/%m/%Y} — nuova data di ritorno?",
                    _calendar_keyboard(chosen.year, chosen.month, chosen,
                                       "modret", token=state["token"]))
                return
            if chosen < state["mod_dep_date"]:
                await query.answer(
                    "Il ritorno non può essere prima dell'andata.",
                    show_alert=True)
                return
            dep = state["mod_dep_date"]
            await _wizard_apply_modifica(query, context, state, {
                "dates": [datetime(dep.year, dep.month, dep.day),
                          datetime(chosen.year, chosen.month, chosen.day)],
                "windows": {}, "clear_return": False,
                "note": None, "note_changed": False})
            return
        if action == "oneway" and state["step"] == "modret":
            dep = state["mod_dep_date"]
            await _wizard_apply_modifica(query, context, state, {
                "dates": [datetime(dep.year, dep.month, dep.day)],
                "windows": {}, "clear_return": True,
                "note": None, "note_changed": False})
            return
        if action == "fascia" and state["step"] == parts[2] \
                and parts[2] in ("fascia_andata", "fascia_ritorno"):
            _label, window = _fascia_by_code(parts[3])
            leg = "andata" if parts[2] == "fascia_andata" else "ritorno"
            await _wizard_apply_modifica(query, context, state, {
                "dates": [], "windows": {leg: window or (None, None)},
                "clear_return": False,
                "note": None, "note_changed": False})
            return

    await query.answer(
        "Pulsante vecchio o passo già completato: usa l'ultimo messaggio "
        "della procedura.", show_alert=True)


async def gestisci_testo_guidato(update: Update,
                                 context: ContextTypes.DEFAULT_TYPE):
    """Testo libero durante una guidata (codice IATA, nota).

    Fuori da una sessione guidata in attesa di testo, ignora tutto:
    gli altri handler e i messaggi normali non sono toccati. Accetta
    solo risposte (reply) al prompt corrente della sessione: testi
    liberi e risposte a prompt vecchi sono ignorati.
    """
    state = _wizard_state(context)
    if state is None or update.message is None:
        return
    chat = update.effective_chat
    if chat is None or chat.id != TELEGRAM_CHAT_ID:
        return
    step = state.get("step")
    if step in ("origin_text", "dest_text", "nota_text"):
        reply_to = getattr(update.message, "reply_to_message", None)
        if reply_to is None or getattr(reply_to, "message_id", None) \
                != state.get("prompt_message_id"):
            return
    text = (update.message.text or "").strip()
    today = _date.today()

    if step in ("origin_text", "dest_text"):
        code = text.upper()
        if len(code) != 3 or not code.isalpha():
            sent = await update.message.reply_text(
                "Codice IATA non valido: servono 3 lettere, es. FCO. "
                "Rispondi a questo messaggio per riprovare.",
                reply_markup=ForceReply(
                    selective=True, input_field_placeholder="FCO"))
            state["prompt_message_id"] = getattr(sent, "message_id", None)
            return
        field = "origin" if step == "origin_text" else "dest"
        if field == "dest" and code == state.get("origin"):
            sent = await update.message.reply_text(
                "Origine e destinazione coincidono: rispondi a questo "
                "messaggio con un altro codice.",
                reply_markup=ForceReply(
                    selective=True, input_field_placeholder="FCO"))
            state["prompt_message_id"] = getattr(sent, "message_id", None)
            return
        state[field] = code
        if field == "origin":
            state["step"] = "dest"
            await update.message.reply_text(
                f"🔎 Da {code} — dove vai?",
                reply_markup=_airport_keyboard("dest", exclude=code, token=state["token"]))
        else:
            state["step"] = "dep"
            await update.message.reply_text(
                f"🔎 {state['origin']} → {code} — data di andata?",
                reply_markup=_calendar_keyboard(
                    today.year, today.month, today, "dep",
                    token=state["token"]))
        return

    if step == "nota_text":
        try:
            note = _validate_note(text)
        except ValueError as error:
            sent = await update.message.reply_text(
                f"⚠️ {error} Rispondi a questo messaggio per riprovare.",
                reply_markup=ForceReply(
                    selective=True, input_field_placeholder="Nota"))
            state["prompt_message_id"] = getattr(sent, "message_id", None)
            return
        session = SessionLocal()
        try:
            search = session.query(MonitoredSearch).filter_by(
                id=state["search_id"]).first()
            if search is None or not search.active \
                    or not _is_manageable(search):
                _wizard_clear(context)
                await update.message.reply_text(
                    "Monitoraggio non più modificabile.")
                return
            if state.get("lifecycle_revision") is not None and \
                    state["lifecycle_revision"] != \
                    lifecycle_revision_of(search):
                _wizard_clear(context)
                await update.message.reply_text(
                    "Monitoraggio cambiato dopo l'apertura della "
                    "guidata: niente applicato, riparti con /modifica.")
                return
            _modify_search(session, search, {
                "dates": [], "windows": {}, "clear_return": False,
                "note": note, "note_changed": True})
            session.commit()
            described = _describe_search(search)
        finally:
            session.close()
        _wizard_clear(context)
        await update.message.reply_text(f"✅ Nota salvata: {described}")
        return


AUTOMATICHE_USAGE = (
    "Uso:\n"
    "/automatiche — mostra la configurazione attuale\n"
    "/automatiche pisa andata sabato 14:00-\n"
    "/automatiche pisa ritorno lunedi 05:00-07:30\n"
    "/automatiche cagliari andata1 venerdi 17:00-\n"
    "/automatiche cagliari andata2 sabato tutto\n"
    "/automatiche cagliari ritorno domenica 12:00-\n"
    "/automatiche reset — ripristina i default\n"
    "Puoi cambiare solo il giorno o solo la fascia "
    "(es. /automatiche pisa ritorno 05:00-07:30). "
    "Fasce: 14:00- dalle 14:00, -07:30 entro le 07:30, "
    "05:00-07:30, tutto nessun limite."
)


def _sync_after_config_change(session, config):
    return sync_auto_searches(
        session, config, WEEKENDS_HORIZON_TO_TRACK,
        {(route["origin"], route["destination"]): route["topic_id"]
         for route in AUTO_ROUTES},
        red_period_finder=_find_red_period,
    )


async def automatiche(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Mostra/modifica giorni e fasce delle tratte automatiche.

    Solo nel gruppo configurato: e' l'unico riferimento di autorizzazione
    esistente (nessun elenco utenti nel bot). Le modifiche sono salvate
    su DB e le ricerche automatiche vengono riallineate subito, nella
    stessa transazione: se la sincronizzazione fallisce, non resta una
    configurazione salvata a meta'.
    """
    chat = update.effective_chat
    if chat is None or chat.id != TELEGRAM_CHAT_ID:
        await update.message.reply_text(
            "Questo comando è disponibile solo nel gruppo configurato del bot.")
        return

    args = [arg.strip().lower() for arg in (context.args or [])]
    # Serializza con la discovery giornaliera: config caricata, sync e
    # commit dentro la stessa guardia (vedi auto_routes.config_sync_guard).
    async with config_sync_guard_async():
        await _automatiche_locked(update, args)


async def _automatiche_locked(update: Update, args: list[str]):
    session = SessionLocal()
    try:
        try:
            config = load_config(session)
        except ValueError as error:
            logger.exception("Configurazione automatiche non valida su DB")
            await update.message.reply_text(f"⚠️ {error}")
            return

        if not args:
            await update.message.reply_text(
                f"{format_config(config)}\n\n{AUTOMATICHE_USAGE}")
            return

        if args in (["reset"], ["ripristina"], ["default"]):
            config = reset_config(session)
            stats = _sync_after_config_change(session, config)
            session.commit()
            await update.message.reply_text(
                "Configurazione automatiche ripristinata ai default.\n\n"
                f"{format_config(config)}\n\n"
                f"Ricerche riallineate: {stats['created']} create, "
                f"{stats['reused']} riusate, {stats['deactivated']} disattivate.")
            return

        if len(args) < 3:
            await update.message.reply_text(
                "⚠️ Servono schema, tratta e almeno un giorno o una fascia.\n\n"
                f"{AUTOMATICHE_USAGE}")
            return

        schema_key, leg_key = args[0], args[1].replace("-", "").replace("_", "")
        schema = SCHEMAS.get(schema_key)
        if schema is None:
            await update.message.reply_text(
                f"⚠️ Schema non valido: '{args[0]}'. Usa 'pisa' o 'cagliari'.\n\n"
                f"{AUTOMATICHE_USAGE}")
            return
        valid_legs = (*schema.outbound_legs, schema.return_leg)
        if leg_key not in valid_legs:
            choices = ", ".join(valid_legs)
            hint = (" Per Cagliari specifica andata1 (venerdì sera) o "
                    "andata2 (sabato)." if leg_key == "andata"
                    and schema_key == "cagliari" else "")
            await update.message.reply_text(
                f"⚠️ Tratta non valida per {schema.label}: '{args[1]}'. "
                f"Usa: {choices}.{hint}\n\n{AUTOMATICHE_USAGE}")
            return

        current = config[schema_key][leg_key]
        weekday = current.weekday
        earliest, latest = current.earliest_minute, current.latest_minute
        seen_weekday = seen_window = False
        for token in args[2:]:
            parsed_weekday = parse_weekday(token)
            if parsed_weekday is not None:
                if seen_weekday:
                    await update.message.reply_text(
                        "⚠️ Hai indicato due giorni: indicane uno solo.\n\n"
                        f"{AUTOMATICHE_USAGE}")
                    return
                weekday = parsed_weekday
                seen_weekday = True
                continue
            try:
                earliest, latest = parse_window(token)
            except ValueError as error:
                await update.message.reply_text(
                    f"⚠️ {error}\n\n{AUTOMATICHE_USAGE}")
                return
            if seen_window:
                await update.message.reply_text(
                    "⚠️ Hai indicato due fasce orarie: indicane una sola.\n\n"
                    f"{AUTOMATICHE_USAGE}")
                return
            seen_window = True

        try:
            config = save_leg(
                session, config, schema_key, leg_key,
                LegConfig(weekday=weekday, earliest_minute=earliest,
                          latest_minute=latest))
        except ValueError as error:
            session.rollback()
            await update.message.reply_text(f"⚠️ {error}\n\n{AUTOMATICHE_USAGE}")
            return

        stats = _sync_after_config_change(session, config)
        session.commit()
        await update.message.reply_text(
            f"✅ {schema.label}, {LEG_LABELS[leg_key]} aggiornata.\n\n"
            f"{format_config(config)}\n\n"
            f"Ricerche riallineate: {stats['created']} create, "
            f"{stats['reused']} riusate, {stats['deactivated']} disattivate.")
    except Exception:
        session.rollback()
        logger.exception("Comando /automatiche fallito")
        await update.message.reply_text(
            "Non sono riuscito ad aggiornare le tratte automatiche. "
            "Riprova più tardi.")
    finally:
        session.close()


SOGLIE_USAGE = (
    "Uso:\n"
    "/soglie — mostra le soglie attuali\n"
    "/soglie calo 5 — soglia ribasso % (default 5)\n"
    "/soglie rincaro 5 — soglia rincaro % solo manuali/promossi (default 5)\n"
    "/soglie cross 20 — calo forte da altra fonte % (default 20)\n"
    "/soglie ripetizione 2 — isteresi deduplicazione %: nuovo alert solo "
    "se il prezzo migliora il livello già notificato di almeno questa "
    "percentuale, o dopo un rimbalzo del 10% (default 2, 0 = spenta)\n"
    "/soglie obiettivo 50 — alert immediato a prezzo <= obiettivo € (default 50)\n"
    "/soglie salute 2 — cicli consecutivi senza successi prima "
    "dell'alert guasto Ryanair/Google (default 2, da 1 a 10; "
    "SerpApi: 3 tentativi fissi, auth/config immediati)\n"
    "/soglie quota 80 — avviso quota SerpApi mensile a questa % del "
    "tetto interno (default 80, da 50 a 100)\n"
    "/soglie reset — ripristina i default\n"
    "Valori con virgola ammessi, es. /soglie calo 7,5"
)


async def soglie(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Mostra/modifica le soglie alert persistenti su DB.

    Solo nel gruppo configurato, come /automatiche: e' l'unico
    riferimento di autorizzazione esistente.
    """
    chat = update.effective_chat
    if chat is None or chat.id != TELEGRAM_CHAT_ID:
        await update.message.reply_text(
            "Questo comando è disponibile solo nel gruppo configurato del bot.")
        return

    args = [arg.strip().lower() for arg in (context.args or [])]
    session = SessionLocal()
    try:
        # Reset prima del caricamento: una riga non valida su DB (solo
        # da modifica manuale) blocca gli alert, e il reset deve poterla
        # cancellare per ripristinare i default (CodeRabbit PR #18).
        if args in (["reset"], ["ripristina"], ["default"]):
            thresholds = reset_thresholds(session)
            session.commit()
            await update.message.reply_text(
                "Soglie ripristinate ai default.\n\n"
                f"{format_thresholds(thresholds)}")
            return

        try:
            thresholds = load_thresholds(session)
        except ValueError as error:
            logger.exception("Configurazione soglie non valida su DB")
            await update.message.reply_text(
                f"⚠️ {error}\nUsa /soglie reset per ripristinare i default.")
            return

        if not args:
            await update.message.reply_text(
                f"{format_thresholds(thresholds)}\n\n{SOGLIE_USAGE}")
            return

        if len(args) != 2:
            await update.message.reply_text(
                "⚠️ Servono nome della soglia e valore.\n\n"
                f"{SOGLIE_USAGE}")
            return

        key = KEY_ALIASES.get(args[0].replace("_", "-"))
        if key is None:
            await update.message.reply_text(
                f"⚠️ Soglia non valida: '{args[0]}'. "
                f"Usa: calo, rincaro, cross, ripetizione, obiettivo, "
                f"salute, quota.\n\n{SOGLIE_USAGE}")
            return

        try:
            value = parse_value(args[1])
            thresholds = save_threshold(session, thresholds, key, value)
        except ValueError as error:
            session.rollback()
            await update.message.reply_text(f"⚠️ {error}\n\n{SOGLIE_USAGE}")
            return

        session.commit()
        await update.message.reply_text(
            f"✅ {LABELS[key]} aggiornata.\n\n{format_thresholds(thresholds)}")
    except Exception:
        session.rollback()
        logger.exception("Comando /soglie fallito")
        await update.message.reply_text(
            "Non sono riuscito ad aggiornare le soglie. Riprova più tardi.")
    finally:
        session.close()


STATISTICHE_USAGE = (
    "Uso:\n"
    "/statistiche — tutte le rotte con rilevazioni\n"
    "/statistiche CHIAVE — una ricerca (es. /statistiche PSACAG0491)\n"
    "/statistiche ORIGINE DESTINAZIONE — una rotta (es. /statistiche PSA CAG)"
)

_SOURCE_LABELS = {
    "google_flights": "Google Flights",
    "ryanair": "Ryanair",
    "serpapi": "SerpApi",
}


def _format_route_stats(stats) -> str:
    source = _SOURCE_LABELS.get(stats.source, stats.source)
    lines = [
        f"{stats.origin} → {stats.destination} · {source}: "
        f"{stats.sample_count} rilevazioni, minimo {stats.min_price:.0f}€, "
        f"media {stats.avg_price:.0f}€"
    ]
    if not stats.sufficient:
        lines.append(
            f"  Storico ancora insufficiente per un giudizio "
            f"(servono almeno {MIN_HISTORY_SAMPLES} rilevazioni).")
        return "\n".join(lines)
    cheap = stats.cheapest_month
    pricey = stats.priciest_month
    lines.append(
        f"  Mese di partenza più economico: {cheap.label} "
        f"(media {cheap.avg_price:.0f}€, minimo {cheap.min_price:.0f}€, "
        f"{cheap.sample_count} rilevazioni)")
    if (pricey.year, pricey.month) != (cheap.year, cheap.month):
        lines.append(
            f"  Mese di partenza più caro: {pricey.label} "
            f"(media {pricey.avg_price:.0f}€, minimo {pricey.min_price:.0f}€, "
            f"{pricey.sample_count} rilevazioni)")
    return "\n".join(lines)


async def statistiche(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Analisi storica dai prezzi rilevati (Fase 4), sola lettura."""
    args = [arg.strip().upper() for arg in (context.args or [])]
    session = SessionLocal()
    try:
        if not args:
            stats = route_statistics(session)
            title = "📊 Statistiche storiche per rotta e fonte"
        elif len(args) == 1 and FLIGHT_KEY_PATTERN.match(args[0]):
            search = session.query(MonitoredSearch).filter_by(
                flight_key=args[0]).first()
            if search is None:
                await update.message.reply_text(
                    f"Nessun volo trovato con chiave {args[0]}.")
                return
            stats = route_statistics(session, search_id=search.id)
            title = f"📊 Statistiche storiche {args[0]}"
        elif len(args) == 2 and all(len(arg) == 3 and arg.isalpha()
                                    for arg in args):
            stats = route_statistics(session, origin=args[0],
                                     destination=args[1])
            title = f"📊 Statistiche storiche {args[0]} → {args[1]}"
        else:
            await update.message.reply_text(STATISTICHE_USAGE)
            return
    except Exception:
        session.rollback()
        logger.exception("Comando /statistiche fallito")
        await update.message.reply_text(
            "Non sono riuscito a leggere le statistiche. Riprova più tardi.")
        return
    finally:
        session.close()

    if not stats:
        await update.message.reply_text(
            "Nessuna rilevazione storica disponibile per questa richiesta: "
            "lo storico si costruisce con i controlli del bot.")
        return

    # Tetto righe: con molte rotte/fonti il messaggio deve restare
    # leggibile (e sotto il limite Telegram); il resto si chiede
    # filtrando per rotta o chiave.
    shown = stats[:10]
    text = title + "\n\n" + "\n\n".join(
        _format_route_stats(item) for item in shown)
    if len(stats) > len(shown):
        text += (f"\n\n…e altre {len(stats) - len(shown)} combinazioni "
                 f"rotta/fonte: filtra con /statistiche ORIGINE DESTINAZIONE.")
    await update.message.reply_text(text)


async def stato(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Salute del bot (PR1+PR2 salute, 2026-12-31).

    Solo nel gruppo configurato, come /automatiche e /soglie. Sola
    lettura: ultimo controllo vero per fonte dal registro esiti
    check_event (retention 90 giorni), stato provider persistito e
    ultimo prezzo, contatori
    errori in memoria, quota SerpApi, ultimo alert, avvio e cicli
    dal processo corrente.
    """
    chat = update.effective_chat
    if chat is None or chat.id != TELEGRAM_CHAT_ID:
        await update.message.reply_text(
            "Questo comando è disponibile solo nel gruppo configurato del bot.")
        return
    if context.args:
        await update.message.reply_text("Uso: /stato (senza argomenti)")
        return
    # Stato in memoria letto qui, sull'event loop; le letture DB
    # sincrone vanno in un thread worker con sessione propria, per non
    # bloccare polling e altre coroutine (review PR #24).
    last_started, last_finished = health.last_cycle()
    state = (
        health.process_started_at(), last_started, last_finished,
        health.next_cycle_at(), health.failure_counts(),
    )
    try:
        text = await asyncio.to_thread(_stato_text, *state)
    except Exception:
        logger.exception("Comando /stato fallito")
        await update.message.reply_text(
            "Non sono riuscito a leggere lo stato del bot. Riprova più tardi.")
        return
    await update.message.reply_text(text)


def _stato_text(started_at, last_started, last_finished, next_cycle,
                failures) -> str:
    """Letture DB di /stato (thread worker, sessione propria)."""
    session = SessionLocal()
    try:
        now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
        report = health.collect_health(
            session,
            now_utc=now_utc,
            quota_usage=_serpapi_usage(session),
            quota_month_limit=SERPAPI_MONTHLY_LIMIT,
            quota_hour_limit=SERPAPI_HOURLY_LIMIT,
            started_at=started_at,
            last_cycle_started_at=last_started,
            last_cycle_finished_at=last_finished,
            next_cycle=next_cycle,
            failures=failures,
            chronic_threshold=CHRONIC_FAILURE_THRESHOLD,
        )
        return health.format_health(report, now_utc=now_utc)
    finally:
        session.close()


# Tutti i comandi del bot, unica fonte per handler e menu Telegram:
# digitando "/" devono comparire TUTTI i suggerimenti, vecchi e nuovi
# (richiesta Alexander 2026-12-19). Aggiungere un comando qui e nel
# dizionario degli handler sotto; un test verifica che le due liste
# coincidano e che la registrazione le copra tutte.
BOT_COMMANDS = (
    ("monitora", "Nuovo monitoraggio manuale, o /monitora CHIAVE per promuoverne uno"),
    ("cerca", "Cerca voli: senza argomenti procedura guidata a pulsanti"),
    ("elenco", "Elenca i monitoraggi manuali/promossi attivi"),
    ("elimina", "Elimina un monitoraggio manuale o promosso: /elimina CHIAVE"),
    ("modifica", "Modifica monitoraggio: senza argomenti guidata a pulsanti"),
    ("automatiche", "Mostra/modifica giorni e fasce delle tratte automatiche"),
    ("soglie", "Mostra/modifica soglie alert e prezzo obiettivo"),
    ("statistiche", "Statistiche storiche: minimo, media, mesi più economici/cari"),
    ("stato", "Salute del bot: cicli, ultimo controllo per fonte, errori, quota SerpApi"),
)

_COMMAND_HANDLERS = {
    "monitora": monitora,
    "cerca": cerca,
    "elenco": elenco,
    "elimina": elimina,
    "modifica": modifica,
    "automatiche": automatiche,
    "soglie": soglie,
    "statistiche": statistiche,
    "stato": stato,
}


async def register_bot_commands(application: Application):
    """Registra TUTTI i comandi nel menu "/" di Telegram.

    Va chiamata esplicitamente all'avvio: la sequenza manuale in
    main.py (initialize/start/start_polling) NON chiama post_init,
    che python-telegram-bot invoca solo da run_polling/run_webhook.
    Senza questa chiamata il menu resta quello vecchio registrato
    in passato (bug segnalato da Alexander: solo i vecchi comandi).
    """
    await application.bot.set_my_commands(list(BOT_COMMANDS))


def build_application() -> Application:
    application = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    for name, _description in BOT_COMMANDS:
        application.add_handler(CommandHandler(name, _COMMAND_HANDLERS[name]))
    application.add_handler(CallbackQueryHandler(gestisci_selezione, pattern=r"^sel\|"))
    application.add_handler(CallbackQueryHandler(gestisci_promozione, pattern=r"^promote\|"))
    application.add_handler(CallbackQueryHandler(
        gestisci_scelta_duplicato, pattern=r"^dup\|"))
    application.add_handler(CallbackQueryHandler(
        gestisci_pulsanti_elenco, pattern=r"^(mod|del|delok|delno)\|"))
    application.add_handler(CallbackQueryHandler(
        gestisci_guidata, pattern=r"^wiz\|"))
    # Testo libero solo per le guidate in attesa (IATA/nota): fuori
    # sessione il handler ignora tutto.
    application.add_handler(MessageHandler(
        filters.TEXT & ~filters.COMMAND, gestisci_testo_guidato))

    # post_init resta agganciato per run_polling/run_webhook, ma la
    # sequenza manuale di main.py lo chiama esplicitamente (vedi
    # register_bot_commands e main._initialize_telegram_with_retry).
    application.post_init = register_bot_commands
    return application
