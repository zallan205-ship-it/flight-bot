"""
Tratte automatiche configurabili (Fase 3, specifica Alexander 2026-12-19).

Due schemi fissi per direzione, con giorno della settimana e fascia oraria
di ogni tratta modificabili da Telegram e persistenti su DB
(tabella `auto_route_config`, una riga per tratta modificata; le tratte
senza riga usano i default qui sotto):

1. Weekend a Pisa: andata CAG -> PSA sabato dalle 14:00, ritorno
   PSA -> CAG lunedi' nella fascia 05:00-07:30 (volo delle 06:00).
2. Weekend a Cagliari: andata PSA -> CAG venerdi' dalle 17:00 OPPURE
   sabato tutto il giorno (due combinazioni alternative, una ricerca
   ciascuna), ritorno CAG -> PSA domenica dalle 12:00.

Le fasce sono a precisione di minuto (minuti da mezzanotte, estremi
inclusi, None = nessun limite su quel lato) e vengono copiate sulle
ricerche generate (`monitored_search.*_minute`), cosi' lo scraping le
applica esattamente anche se la configurazione cambia dopo.

Questo modulo non importa config.py (niente variabili d'ambiente):
topic Telegram e periodi rossi gli vengono passati da scheduler/bot.
"""
import asyncio
import threading
import unicodedata
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta

from models import AutoRouteConfig, MonitoredSearch, MonitorType, build_flight_key

# Serializza discovery giornaliera e modifiche /automatiche (edit/reset):
# senza, la discovery puo' caricare la vecchia configurazione e, dopo il
# commit di una modifica, riscrivere le fasce vecchie sulle ricerche.
# Va tenuto da prima di load_config fino al commit incluso.
_config_sync_lock = threading.Lock()


@contextmanager
def config_sync_guard():
    with _config_sync_lock:
        yield


@asynccontextmanager
async def config_sync_guard_async():
    """Come config_sync_guard, ma l'attesa non blocca l'event loop.

    Cancellazione durante l'attesa: il thread puo' acquisire il lock
    dopo che il task e' stato cancellato; senza protezione il lock
    resterebbe preso per sempre (nessun finally lo rilascia) e
    /automatiche e discovery resterebbero bloccati fino al riavvio.
    L'acquisizione e' quindi schermata e, se completa dopo la
    cancellazione, il lock viene rilasciato dalla callback.
    """
    acquire_task = asyncio.ensure_future(
        asyncio.to_thread(_config_sync_lock.acquire))
    try:
        await asyncio.shield(acquire_task)
    except asyncio.CancelledError:
        def _release_if_acquired(task):
            if (not task.cancelled() and task.exception() is None
                    and task.result()):
                _config_sync_lock.release()
        acquire_task.add_done_callback(_release_if_acquired)
        raise
    try:
        yield
    finally:
        _config_sync_lock.release()


WEEKDAY_NAMES = [
    "lunedì", "martedì", "mercoledì", "giovedì",
    "venerdì", "sabato", "domenica",
]


@dataclass(frozen=True)
class LegConfig:
    """Giorno e fascia oraria di una tratta automatica."""

    weekday: int                     # 0=lunedì ... 6=domenica
    earliest_minute: int | None = None   # minuti da mezzanotte, incluso
    latest_minute: int | None = None     # minuti da mezzanotte, incluso


@dataclass(frozen=True)
class Schema:
    key: str
    label: str
    origin: str
    destination: str
    outbound_legs: tuple[str, ...]   # chiavi tratta andata (alternative)
    return_leg: str = "ritorno"


SCHEMAS: dict[str, Schema] = {
    "pisa": Schema(
        key="pisa", label="Weekend a Pisa",
        origin="CAG", destination="PSA", outbound_legs=("andata",),
    ),
    "cagliari": Schema(
        key="cagliari", label="Weekend a Cagliari",
        origin="PSA", destination="CAG", outbound_legs=("andata1", "andata2"),
    ),
}

LEG_LABELS = {
    "andata": "andata",
    "andata1": "andata 1",
    "andata2": "andata 2",
    "ritorno": "ritorno",
}


def _minutes(hour: int, minute: int = 0) -> int:
    return hour * 60 + minute


# Default approvati da Alexander il 2026-12-19. Fasce dichiarate:
# lunedi' 05:00-07:30 attorno al volo delle 06:00; venerdi' dalle 17:00;
# sabato tutto il giorno; domenica dalle 12:00; sabato CAG->PSA dalle 14:00.
DEFAULT_CONFIG: dict[str, dict[str, LegConfig]] = {
    "pisa": {
        "andata": LegConfig(weekday=5, earliest_minute=_minutes(14)),
        "ritorno": LegConfig(weekday=0, earliest_minute=_minutes(5),
                             latest_minute=_minutes(7, 30)),
    },
    "cagliari": {
        "andata1": LegConfig(weekday=4, earliest_minute=_minutes(17)),
        "andata2": LegConfig(weekday=5),
        "ritorno": LegConfig(weekday=6, earliest_minute=_minutes(12)),
    },
}


def default_config() -> dict[str, dict[str, LegConfig]]:
    return {schema: dict(legs) for schema, legs in DEFAULT_CONFIG.items()}


# ---------------------------------------------------------------- validazione

def validate_config(config: dict[str, dict[str, LegConfig]]) -> None:
    """Solleva ValueError (messaggio in italiano) se la config non e' valida."""
    for schema_key, schema in SCHEMAS.items():
        legs = config.get(schema_key)
        if legs is None:
            raise ValueError(f"Configurazione mancante per lo schema '{schema_key}'.")
        expected = set(schema.outbound_legs) | {schema.return_leg}
        if set(legs) != expected:
            raise ValueError(
                f"Tratte non valide per lo schema '{schema_key}': "
                f"attese {sorted(expected)}, trovate {sorted(legs)}.")
        for leg_key, leg in legs.items():
            label = f"{schema.label}, {LEG_LABELS[leg_key]}"
            if not isinstance(leg.weekday, int) or not 0 <= leg.weekday <= 6:
                raise ValueError(f"{label}: giorno della settimana non valido.")
            for value in (leg.earliest_minute, leg.latest_minute):
                if value is not None and not 0 <= value <= 23 * 60 + 59:
                    raise ValueError(f"{label}: orario fuori dall'intervallo 00:00-23:59.")
            if (leg.earliest_minute is not None and leg.latest_minute is not None
                    and leg.earliest_minute > leg.latest_minute):
                raise ValueError(
                    f"{label}: la fascia inizia dopo la sua fine "
                    f"({format_window(leg)}).")
        return_weekday = legs[schema.return_leg].weekday
        outbound_weekdays = []
        for leg_key in schema.outbound_legs:
            outbound_weekday = legs[leg_key].weekday
            outbound_weekdays.append(outbound_weekday)
            if outbound_weekday == return_weekday:
                raise ValueError(
                    f"{schema.label}: il ritorno non può cadere lo stesso "
                    f"giorno dell'{LEG_LABELS[leg_key]} "
                    f"({WEEKDAY_NAMES[return_weekday]}); scegli un giorno "
                    "successivo entro la settimana.")
        if len(set(outbound_weekdays)) != len(outbound_weekdays):
            raise ValueError(
                f"{schema.label}: le andate alternative devono cadere in "
                "giorni diversi, altrimenti genererebbero la stessa ricerca.")


# ---------------------------------------------------------------- persistenza

def load_config(session) -> dict[str, dict[str, LegConfig]]:
    """Configurazione effettiva: default sovrascritti dalle righe su DB."""
    config = default_config()
    for row in session.query(AutoRouteConfig).all():
        schema = SCHEMAS.get(row.schema_key)
        if schema is None or row.leg_key not in config.get(row.schema_key, {}):
            raise ValueError(
                "Configurazione automatiche non valida su DB: "
                f"schema/tratta sconosciuti ({row.schema_key}/{row.leg_key}).")
        config[row.schema_key][row.leg_key] = LegConfig(
            weekday=row.weekday,
            earliest_minute=row.earliest_minute,
            latest_minute=row.latest_minute,
        )
    validate_config(config)
    return config


def save_leg(session, config, schema_key: str, leg_key: str,
             leg: LegConfig) -> dict[str, dict[str, LegConfig]]:
    """Valida la config risultante e persiste una tratta (flush, no commit)."""
    new_config = {schema: dict(legs) for schema, legs in config.items()}
    new_config[schema_key][leg_key] = leg
    validate_config(new_config)
    row = session.query(AutoRouteConfig).filter_by(
        schema_key=schema_key, leg_key=leg_key).first()
    if row is None:
        row = AutoRouteConfig(schema_key=schema_key, leg_key=leg_key)
        session.add(row)
    row.weekday = leg.weekday
    row.earliest_minute = leg.earliest_minute
    row.latest_minute = leg.latest_minute
    session.flush()
    return new_config


def reset_config(session) -> dict[str, dict[str, LegConfig]]:
    """Cancella le modifiche su DB: tornano i default (flush, no commit)."""
    session.query(AutoRouteConfig).delete()
    session.flush()
    return default_config()


# ---------------------------------------------------------------- parsing/testo

def _normalize(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.strip().lower())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


_WEEKDAY_ALIASES = {
    _normalize(name): index for index, name in enumerate(WEEKDAY_NAMES)
}
_WEEKDAY_ALIASES.update({
    "lun": 0, "mar": 1, "mer": 2, "gio": 3, "ven": 4, "sab": 5, "dom": 6,
})


def parse_weekday(text: str) -> int | None:
    """Giorno della settimana da nome italiano (accenti opzionali), o None."""
    return _WEEKDAY_ALIASES.get(_normalize(text))


def _parse_clock(text: str) -> int:
    parts = text.split(":")
    if len(parts) == 1 and parts[0].isdigit():
        hour, minute = int(parts[0]), 0
    elif len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
        hour, minute = int(parts[0]), int(parts[1])
    else:
        raise ValueError(f"Orario non valido: '{text}'. Usa il formato HH:MM.")
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"Orario non valido: '{text}'. Usa il formato HH:MM (00:00-23:59).")
    return hour * 60 + minute


def parse_window(text: str) -> tuple[int | None, int | None]:
    """Fascia oraria da testo: 'tutto', '14:00-', '-07:30', '05:00-07:30'.

    Solleva ValueError con messaggio in italiano se non e' valida.
    """
    cleaned = text.strip().lower().replace("–", "-").replace("—", "-")
    if cleaned in ("tutto", "tuttogiorno", "qualsiasi", "qualsiasiorario"):
        return None, None
    if "-" not in cleaned:
        raise ValueError(
            f"Fascia oraria non valida: '{text}'. Esempi: 14:00- (dalle 14:00), "
            "-07:30 (entro le 07:30), 05:00-07:30, tutto (nessun limite).")
    start_text, _, end_text = cleaned.partition("-")
    if not start_text and not end_text:
        raise ValueError(
            f"Fascia oraria non valida: '{text}'. Esempi: 14:00-, -07:30, "
            "05:00-07:30, tutto.")
    earliest = _parse_clock(start_text) if start_text else None
    latest = _parse_clock(end_text) if end_text else None
    if earliest is not None and latest is not None and earliest > latest:
        raise ValueError(
            f"Fascia oraria non valida: '{text}' inizia dopo la sua fine.")
    return earliest, latest


def _format_clock(minute: int) -> str:
    return f"{minute // 60:02d}:{minute % 60:02d}"


def format_window(leg: LegConfig) -> str:
    if leg.earliest_minute is None and leg.latest_minute is None:
        return "tutto il giorno"
    if leg.latest_minute is None:
        return f"dalle {_format_clock(leg.earliest_minute)}"
    if leg.earliest_minute is None:
        return f"entro le {_format_clock(leg.latest_minute)}"
    return (f"{_format_clock(leg.earliest_minute)}-"
            f"{_format_clock(leg.latest_minute)}")


def format_config(config: dict[str, dict[str, LegConfig]]) -> str:
    lines = ["Tratte automatiche attuali:"]
    for schema_key, schema in SCHEMAS.items():
        lines.append(f"\n{schema.label} ({schema.origin} → {schema.destination}):")
        for leg_key in (*schema.outbound_legs, schema.return_leg):
            leg = config[schema_key][leg_key]
            marker = " (default)" if leg == DEFAULT_CONFIG[schema_key][leg_key] else ""
            route = (f"{schema.origin} → {schema.destination}"
                     if leg_key in schema.outbound_legs
                     else f"{schema.destination} → {schema.origin}")
            lines.append(
                f"- {LEG_LABELS[leg_key]} {route}: "
                f"{WEEKDAY_NAMES[leg.weekday]}, {format_window(leg)}{marker}")
    return "\n".join(lines)


# ---------------------------------------------------------------- generazione

@dataclass(frozen=True)
class Combination:
    schema_key: str
    origin: str
    destination: str
    departure_date: datetime     # mezzanotte del giorno di andata
    return_date: datetime        # mezzanotte del giorno di ritorno
    outbound: LegConfig
    return_leg: LegConfig


def generate_combinations(config, horizon_weeks: int,
                          now: datetime | None = None) -> list[Combination]:
    """Le combinazioni automatiche delle prossime `horizon_weeks` settimane.

    Una combinazione per schema e per andata alternativa (Cagliari ne ha
    due: venerdi' sera e sabato). Il ritorno e' il primo giorno con il
    giorno della settimana configurato strettamente dopo l'andata (offset
    1-6 giorni: sabato -> lunedi' successivo, venerdi' -> domenica).
    L'occorrenza di oggi e' inclusa solo se la fascia di andata non e'
    gia' terminata.
    """
    validate_config(config)
    now = now or datetime.now()
    today = now.date()
    now_minute = now.hour * 60 + now.minute
    combinations = []
    for schema_key, schema in SCHEMAS.items():
        return_leg = config[schema_key][schema.return_leg]
        for leg_key in schema.outbound_legs:
            outbound = config[schema_key][leg_key]
            offset = (return_leg.weekday - outbound.weekday) % 7
            days_until = (outbound.weekday - today.weekday()) % 7
            first = today + timedelta(days=days_until)
            if (first == today and outbound.latest_minute is not None
                    and now_minute > outbound.latest_minute):
                first += timedelta(weeks=1)
            for week in range(horizon_weeks):
                departure_day = first + timedelta(weeks=week)
                return_day = departure_day + timedelta(days=offset)
                combinations.append(Combination(
                    schema_key=schema_key,
                    origin=schema.origin,
                    destination=schema.destination,
                    departure_date=datetime(
                        departure_day.year, departure_day.month, departure_day.day),
                    return_date=datetime(
                        return_day.year, return_day.month, return_day.day),
                    outbound=outbound,
                    return_leg=return_leg,
                ))
    combinations.sort(key=lambda c: (c.departure_date, c.origin, c.return_date))
    identities = {(c.origin, c.destination, c.departure_date, c.return_date)
                  for c in combinations}
    if len(identities) != len(combinations):
        raise ValueError(
            "La configurazione genera ricerche automatiche duplicate.")
    return combinations


def _apply_windows(search: MonitoredSearch, combination: Combination) -> None:
    outbound, return_leg = combination.outbound, combination.return_leg
    search.earliest_departure_minute = outbound.earliest_minute
    search.latest_departure_minute = outbound.latest_minute
    search.earliest_return_minute = return_leg.earliest_minute
    search.latest_return_minute = return_leg.latest_minute
    # Colonne orarie storiche allineate (ora contenente il limite): le
    # fasce a minuto restano la fonte esatta per lo scraping automatico.
    search.earliest_departure_hour = (
        outbound.earliest_minute // 60
        if outbound.earliest_minute is not None else None)
    search.latest_departure_hour = (
        outbound.latest_minute // 60
        if outbound.latest_minute is not None else None)
    search.earliest_return_hour = (
        return_leg.earliest_minute // 60
        if return_leg.earliest_minute is not None else None)
    search.latest_return_hour = (
        return_leg.latest_minute // 60
        if return_leg.latest_minute is not None else None)


def restore_configured_windows(session, search: MonitoredSearch) -> bool:
    """Ripristina le fasce automatiche configurate su una ricerca.

    Alla de-promozione di un promosso con fascia esplicita (/modifica)
    azzerare solo explicit_window_override lascerebbe in vigore la
    fascia del promosso fino alla sync successiva (review CodeRabbit
    PR #21): qui la combinazione configurata corrispondente a rotta e
    giorni di andata/ritorno viene riapplicata subito. Ritorna False
    se nessuna combinazione configurata corrisponde (date modificate
    fuori configurazione: la sync la disattivera' come non desiderata).
    """
    if search.return_date is None:
        return False
    config = load_config(session)
    for schema_key, schema in SCHEMAS.items():
        if (schema.origin, schema.destination) != \
                (search.origin, search.destination):
            continue
        return_leg = config[schema_key][schema.return_leg]
        if return_leg.weekday != search.return_date.weekday():
            continue
        for leg_key in schema.outbound_legs:
            outbound = config[schema_key][leg_key]
            if outbound.weekday != search.departure_date.weekday():
                continue
            _apply_windows(search, Combination(
                schema_key=schema_key, origin=schema.origin,
                destination=schema.destination,
                departure_date=search.departure_date,
                return_date=search.return_date,
                outbound=outbound, return_leg=return_leg))
            return True
    return False


def sync_auto_searches(session, config, horizon_weeks: int, topic_by_route,
                       now: datetime | None = None,
                       red_period_finder=None) -> dict[str, int]:
    """Allinea le ricerche AUTO_WEEKEND alla configurazione (flush, no commit).

    - Crea le combinazioni mancanti; riusa quelle esistenti con stessa
      rotta e stessi giorni di calendario (anche se create dal vecchio
      schema sabato->domenica con orario 17:00 nelle date), aggiornando
      fasce orarie e topic senza toccare storico, alert o promozione:
      una ricerca promossa resta promossa, sul topic manuale.
    - Disattiva le automatiche future non piu' in configurazione (mai le
      promosse, mai le manuali, mai quelle passate: restano come storico).
    Ritorna i conteggi created/reused/deactivated.
    """
    now = now or datetime.now()
    combinations = generate_combinations(config, horizon_weeks, now=now)
    desired = {
        (c.origin, c.destination,
         c.departure_date.date(), c.return_date.date()): c
        for c in combinations
    }

    existing = session.query(MonitoredSearch).filter_by(
        monitor_type=MonitorType.AUTO_WEEKEND).all()
    # Una sola ricerca per identita' (rotta + giorni): a parita' si tiene
    # la promossa, altrimenti la piu' vecchia; le altre eventuali dupliche
    # storiche vengono disattivate sotto se future e non promosse.
    by_identity: dict[tuple, MonitoredSearch] = {}
    for search in sorted(existing, key=lambda s: s.id):
        identity = (search.origin, search.destination,
                    search.departure_date.date(),
                    search.return_date.date() if search.return_date else None)
        current = by_identity.get(identity)
        if current is None or (search.full_monitoring
                               and not current.full_monitoring):
            by_identity[identity] = search

    stats = {"created": 0, "reused": 0, "deactivated": 0}
    for identity, combination in desired.items():
        red_period = (red_period_finder(combination.departure_date)
                      if red_period_finder else None)
        search = by_identity.get(identity)
        if search is None:
            search = MonitoredSearch(
                origin=combination.origin,
                destination=combination.destination,
                departure_date=combination.departure_date,
                return_date=combination.return_date,
                monitor_type=MonitorType.AUTO_WEEKEND,
                telegram_topic_id=topic_by_route[
                    (combination.origin, combination.destination)],
                red_period_name=red_period.name if red_period else None,
            )
            session.add(search)
            session.flush()  # assegna l'id per la chiave leggibile
            search.flight_key = build_flight_key(search)
            stats["created"] += 1
        else:
            stats["reused"] += 1
            search.red_period_name = red_period.name if red_period else None
            if not search.full_monitoring:
                search.telegram_topic_id = topic_by_route[
                    (combination.origin, combination.destination)]
        # Fascia esplicita di un promosso (/modifica): la sync non la
        # sovrascrive con quella automatica (review CodeRabbit PR
        # #21). Senza override, comportamento invariato.
        if not (search.full_monitoring
                and getattr(search, "explicit_window_override", False)):
            _apply_windows(search, combination)
        search.active = True

    today = now.date()
    for search in existing:
        identity = (search.origin, search.destination,
                    search.departure_date.date(),
                    search.return_date.date() if search.return_date else None)
        is_desired = identity in desired and by_identity.get(identity) is search
        if (not is_desired and search.active and not search.full_monitoring
                and search.departure_date.date() >= today):
            search.active = False
            stats["deactivated"] += 1
    session.flush()
    return stats
