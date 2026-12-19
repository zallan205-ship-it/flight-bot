import asyncio
from contextlib import asynccontextmanager
from datetime import datetime

from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.orm import Session
from telegram import Bot

from config import (
    CROSS_SOURCE_DROP_THRESHOLD_PCT,
    PRICE_DROP_THRESHOLD_PCT,
    PRICE_RISE_THRESHOLD_PCT,
    TELEGRAM_CHAT_ID,
)
from models import (
    ALERT_TYPE_CROSS_SOURCE,
    ALERT_TYPE_ORDINARY,
    AlertSent,
    MonitoredSearch,
    MonitorType,
    PriceSnapshot,
)
from calibration import get_optimal_window
from baseline import get_baseline, PriceTier

# Tolleranza per i confronti di soglia inclusivi: un calo esatto del 20%
# (es. 50.25 -> 40.20) in virgola mobile può risultare -19.999999999999996.
_THRESHOLD_EPSILON = 1e-9

SOURCE_LABELS = {
    "google_flights": "Google Flights",
    "ryanair": "Ryanair",
    "serpapi": "SerpApi",
}


def _source_label(source: str) -> str:
    return SOURCE_LABELS.get(source, source)


# Namespace (classid) dei lock advisory per-ricerca: la chiave completa è
# (namespace, search.id), così ricerche diverse non si bloccano a vicenda.
_ALERT_LOCK_NAMESPACE = 727272
_ALERT_LOCK_POLL_SECONDS = 0.1


@asynccontextmanager
async def _search_alert_lock(session: Session, search_id: int):
    """
    Serializza valutazione + invio alert per una ricerca tra processi.

    Senza lock, due valutazioni concorrenti sulla stessa ricerca possono
    entrambe superare il controllo anti-spam cross-source prima che una
    delle due registri l'AlertSent, inviando un duplicato (osservazione
    CodeRabbit sulla PR #15; soluzione scelta da Alexander 2026-12-19).

    Su PostgreSQL usa un lock advisory session-level tenuto su una
    connessione dedicata per tutta la valutazione: la connessione non
    torna nel pool finché il lock non è rilasciato, quindi il lock non
    resta appeso a una connessione riciclata. L'acquisizione è con
    pg_try_advisory_lock + polling async, per non bloccare l'event loop
    mentre un altro processo detiene il lock. L'unlock è garantito anche
    su eccezione (es. invio Telegram fallito: nessun AlertSent registrato,
    livello anti-spam non consumato).

    Fuori da PostgreSQL (SQLite nei test) è un no-op dichiarato: la
    serializzazione tra processi è garantita solo in produzione.
    """
    bind = session.get_bind()
    if bind.dialect.name != "postgresql":
        yield
        return

    connection = bind.connect()
    acquired = False
    try:
        while not acquired:
            acquired = bool(connection.execute(
                text("SELECT pg_try_advisory_lock(:namespace, :search_id)"),
                {"namespace": _ALERT_LOCK_NAMESPACE, "search_id": search_id},
            ).scalar())
            if not acquired:
                await asyncio.sleep(_ALERT_LOCK_POLL_SECONDS)
        # Il lock è session-level: sopravvive alla fine della transazione.
        # Chiuderla evita che la connessione resti idle-in-transaction
        # durante l'attesa dell'invio Telegram (timeout lato PostgreSQL
        # farebbe cadere la sessione e con essa il lock).
        connection.commit()
        yield
    finally:
        try:
            if acquired:
                unlocked = bool(connection.execute(
                    text("SELECT pg_advisory_unlock(:namespace, :search_id)"),
                    {"namespace": _ALERT_LOCK_NAMESPACE, "search_id": search_id},
                ).scalar())
                connection.commit()
                if not unlocked:
                    # Lock non rilasciato: la connessione non deve tornare
                    # nel pool con il lock attivo, o bloccherebbe le
                    # valutazioni successive per questa ricerca.
                    connection.invalidate()
        except Exception:
            connection.invalidate()
            raise
        finally:
            connection.close()


async def maybe_send_alert(session: Session, bot: Bot, search: MonitoredSearch,
                            new_snapshot: PriceSnapshot) -> None:
    async with _search_alert_lock(session, search.id):
        await _maybe_send_alert(session, bot, search, new_snapshot)


async def _maybe_send_alert(session: Session, bot: Bot, search: MonitoredSearch,
                            new_snapshot: PriceSnapshot) -> None:
    """
    Da chiamare subito dopo aver salvato un nuovo PriceSnapshot.

    Confronto ordinario: SOLO con l'ultimo prezzo precedente della STESSA
    fonte (decisioni Alexander 2026-12-18). Fonti diverse possono prezzare
    in modo non confrontabile (tariffe, bagagli, arrotondamenti): confrontarle
    a ogni rilevazione genererebbe alert falsi. Se per questa fonte non esiste
    ancora un prezzo precedente, nessun alert ordinario: il primo prezzo di
    una fonte non genera alert.

    Ribassi: sempre segnalati (su qualunque monitoraggio), se il calo rispetto
    all'ultimo prezzo della stessa fonte è almeno PRICE_DROP_THRESHOLD_PCT.

    Rincari: segnalati SOLO se il monitoraggio è manuale, oppure se un volo
    automatico è stato "promosso" con /monitora <chiave> (search.full_monitoring).
    Sui weekend automatici non promossi, i rincari non generano mai un messaggio:
    con ~100 weekend monitorati in parallelo, le normali fluttuazioni di prezzo
    settimana su settimana diventerebbero rumore, non segnale utile.

    Eccezione cross-source: se la fonte del nuovo prezzo è diversa da quella
    dell'ultima rilevazione precedente e il calo è forte (almeno
    CROSS_SOURCE_DROP_THRESHOLD_PCT rispetto all'ultima rilevazione, oppure
    nuovo minimo storico della ricerca), l'alert parte comunque dichiarando
    cambio fonte e confronto indicativo. Anti-spam: l'eccezione non si ripete
    per lo stesso livello di prezzo (vedi _last_cross_source_alert_price).
    """
    previous_snapshots = session.execute(
        select(PriceSnapshot)
        .where(
            PriceSnapshot.search_id == search.id,
            PriceSnapshot.id != new_snapshot.id,
            # Solo rilevazioni precedenti alla nuova: una scrittura concorrente
            # successiva non deve diventare la base di confronto.
            or_(
                PriceSnapshot.scraped_at < new_snapshot.scraped_at,
                and_(
                    PriceSnapshot.scraped_at == new_snapshot.scraped_at,
                    PriceSnapshot.id < new_snapshot.id,
                ),
            ),
        )
        .order_by(PriceSnapshot.scraped_at.desc(), PriceSnapshot.id.desc())
    ).scalars().all()

    if not previous_snapshots:
        return  # primo prezzo mai visto per questa ricerca: nessun confronto possibile

    full_monitoring = search.monitor_type == MonitorType.MANUAL or search.full_monitoring

    same_source = next(
        (s for s in previous_snapshots if s.source == new_snapshot.source), None
    )
    if same_source is not None and same_source.price_eur > 0:
        change_pct = (new_snapshot.price_eur - same_source.price_eur) / same_source.price_eur * 100
        if change_pct <= -PRICE_DROP_THRESHOLD_PCT + _THRESHOLD_EPSILON:
            await _send_alert(session, bot, search, new_snapshot,
                              same_source.price_eur, change_pct, is_drop=True)
            return
        if change_pct >= PRICE_RISE_THRESHOLD_PCT - _THRESHOLD_EPSILON and full_monitoring:
            await _send_alert(session, bot, search, new_snapshot,
                              same_source.price_eur, change_pct, is_drop=False)
            return

    # Eccezione cross-source: solo ribassi forti da una fonte diversa
    # dall'ultima rilevazione precedente.
    last = previous_snapshots[0]
    if last.source == new_snapshot.source or last.price_eur <= 0:
        return

    change_pct = (new_snapshot.price_eur - last.price_eur) / last.price_eur * 100
    is_strong_drop = change_pct <= -CROSS_SOURCE_DROP_THRESHOLD_PCT + _THRESHOLD_EPSILON
    is_historic_low = new_snapshot.price_eur < min(s.price_eur for s in previous_snapshots)
    if not (is_strong_drop or is_historic_low):
        return

    last_cross_price = _last_cross_source_alert_price(session, search)
    if last_cross_price is not None and last_cross_price <= new_snapshot.price_eur:
        return  # già segnalato un calo cross-source a un prezzo uguale o inferiore

    await _send_alert(session, bot, search, new_snapshot, last.price_eur,
                      change_pct, is_drop=True, previous_source=last.source,
                      alert_type=ALERT_TYPE_CROSS_SOURCE)


def _last_cross_source_alert_price(session: Session, search: MonitoredSearch) -> float | None:
    """
    Livello anti-spam cross-source per questa ricerca, o None.

    Si basa solo sugli alert registrati come cross_source al momento
    dell'invio (AlertSent.alert_type): nessuna ricostruzione a posteriori
    dagli snapshot, che un rincaro ordinario o una scrittura committata in
    ritardo potevano alterare. Le righe legacy con alert_type NULL non
    fissano il livello. In sequenza gli alert cross-source sono
    strettamente decrescenti, quindi il minimo coincide con l'ultimo
    livello segnalato; considerare anche alert registrati da altri
    processi sopprime correttamente una valutazione ritardata.
    """
    return session.execute(
        select(func.min(PriceSnapshot.price_eur))
        .join(AlertSent, AlertSent.price_snapshot_id == PriceSnapshot.id)
        .where(
            AlertSent.search_id == search.id,
            AlertSent.alert_type == ALERT_TYPE_CROSS_SOURCE,
        )
    ).scalar_one_or_none()


async def _send_alert(session: Session, bot: Bot, search: MonitoredSearch,
                       snapshot: PriceSnapshot, previous_price: float,
                       change_pct: float, is_drop: bool,
                       previous_source: str | None = None,
                       alert_type: str = ALERT_TYPE_ORDINARY) -> None:
    message = _build_alert_message(session, search, snapshot, previous_price,
                                   change_pct, is_drop, previous_source)

    await bot.send_message(
        chat_id=TELEGRAM_CHAT_ID,
        message_thread_id=search.telegram_topic_id,
        text=message,
        parse_mode="HTML",
    )

    session.add(AlertSent(search_id=search.id, price_snapshot_id=snapshot.id,
                          alert_type=alert_type))
    session.commit()


def _build_alert_message(session: Session, search: MonitoredSearch, snapshot: PriceSnapshot,
                          previous_price: float, change_pct: float, is_drop: bool,
                          previous_source: str | None = None) -> str:
    dep = search.departure_date.strftime("%d/%m/%Y")
    dep_time = f" {snapshot.departure_time}" if snapshot.departure_time else ""
    ret = search.return_date.strftime("%d/%m/%Y") if search.return_date else None
    ret_time = f" {snapshot.return_time}" if snapshot.return_time else ""

    label = "Ribasso rilevato" if is_drop else "Rincaro rilevato"
    key_suffix = f" — {search.flight_key}" if search.flight_key else ""

    lines = [
        f"<b>{label}: {search.origin} → {search.destination}{key_suffix}</b>",
        f"Andata: {dep}{dep_time}" + (f" · Ritorno: {ret}{ret_time}" if ret else ""),
        f"Nuovo prezzo: <b>{snapshot.price_eur:.0f}€</b> "
        f"(era {previous_price:.0f}€, {change_pct:+.0f}%)",
        f"Fonte: {_source_label(snapshot.source)}",
    ]

    if previous_source is not None:
        lines.append(
            f"⚠️ Cambio fonte: prezzo da {_source_label(snapshot.source)}, "
            f"precedente da {_source_label(previous_source)} — confronto "
            f"indicativo tra fonti diverse."
        )

    lines.append(_baseline_note(session, search, snapshot))

    if search.red_period_name:
        lines.append(_best_moment_note(session, search, snapshot))

    return "\n".join(lines)


def _baseline_note(session: Session, search: MonitoredSearch, snapshot: PriceSnapshot) -> str:
    baseline = get_baseline(
        session, search.origin, search.destination, snapshot.price_eur, search.red_period_name
    )

    if baseline.tier == PriceTier.INSUFFICIENT_DATA:
        return f"📊 Storico ancora insufficiente su questa rotta per un confronto ({baseline.sample_count} rilevazioni)"

    if baseline.is_red_period:
        intro = f"📊 Rispetto ai {baseline.red_period_name} passati su questa rotta"
        min_label = f"minimo mai visto in un {baseline.red_period_name}"
    else:
        intro = "📊 Rispetto agli ultimi 12 mesi in periodo normale su questa rotta"
        min_label = "minimo mai visto"

    stats = (
        f"{intro} ({baseline.sample_count} rilevazioni): media {baseline.avg_price:.0f}€, "
        f"{min_label} {baseline.min_price:.0f}€ → "
    )

    verdicts = {
        PriceTier.RECORD_LOW: "🔥 <b>nuovo minimo storico mai registrato su questa rotta</b>",
        PriceTier.GOOD_PRICE: "<b>tra i migliori prezzi mai rilevati</b>",
        PriceTier.IN_LINE: "in linea con la media, non un affare storico",
        PriceTier.ABOVE_AVERAGE: "sopra la media, valuta se prenotare comunque se ti serve",
    }
    return stats + verdicts[baseline.tier]


def _best_moment_note(session: Session, search: MonitoredSearch, snapshot: PriceSnapshot) -> str:
    """
    Nota facoltativa aggiunta all'alert quando il volo cade in un periodo rosso
    e lo snapshot attuale rientra nella finestra ottimale d'acquisto calcolata
    (calibrata se disponibile, altrimenti default).
    """
    days_min, days_max, is_calibrated = get_optimal_window(
        session, search.red_period_name, search.origin, search.destination
    )

    if days_min <= snapshot.days_before_departure <= days_max:
        basis = "su dati storici di questa rotta" if is_calibrated else "stima iniziale, non ancora calibrata sui tuoi dati"
        return (
            f"📌 Periodo rosso: <b>{search.red_period_name}</b>. Questo prezzo cade nella finestra "
            f"ottimale d'acquisto ({days_min}-{days_max} giorni prima, {basis}): "
            f"potrebbe essere il momento migliore per comprare."
        )
    return f"📌 Periodo rosso: {search.red_period_name}."
