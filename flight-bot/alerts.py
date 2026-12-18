from datetime import datetime

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session
from telegram import Bot

from config import (
    CROSS_SOURCE_DROP_THRESHOLD_PCT,
    PRICE_DROP_THRESHOLD_PCT,
    PRICE_RISE_THRESHOLD_PCT,
    TELEGRAM_CHAT_ID,
)
from models import MonitoredSearch, PriceSnapshot, AlertSent, MonitorType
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


async def maybe_send_alert(session: Session, bot: Bot, search: MonitoredSearch,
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
                      change_pct, is_drop=True, previous_source=last.source)


def _last_cross_source_alert_price(session: Session, search: MonitoredSearch) -> float | None:
    """
    Livello anti-spam cross-source per questa ricerca, o None.

    AlertSent non registra il tipo di alert, quindi il percorso viene
    ricostruito dai dati esistenti, senza nuove colonne. Un alert conta come
    cross-source solo se, per il suo snapshot:
    - la rilevazione precedente era di una fonte diversa;
    - non scattava già l'alert ordinario di ribasso stessa fonte (che ha
      precedenza sull'eccezione);
    - era soddisfatta la condizione cross-source (calo forte rispetto alla
      rilevazione precedente oppure nuovo minimo storico): così anche righe
      AlertSent precedenti a questa regola non fissano il livello se non
      avrebbero qualificato l'eccezione.

    Un rincaro stessa fonte non esclude l'alert: se la condizione
    cross-source era soddisfatta, il livello resta valido anche se la
    ricerca viene promossa in seguito (la classificazione non deve dipendere
    dallo stato attuale di full_monitoring).

    Si considerano tutti gli snapshot committati, anche successivi a quello
    in valutazione (scritture concorrenti di altri processi), e si restituisce
    il prezzo più basso tra gli alert cross-source qualificati: in sequenza
    gli alert cross-source sono strettamente decrescenti, quindi il minimo
    coincide con l'ultimo livello segnalato.
    """
    alerts = session.execute(
        select(AlertSent).where(AlertSent.search_id == search.id)
    ).scalars().all()
    if not alerts:
        return None

    snapshots = session.execute(
        select(PriceSnapshot)
        .where(PriceSnapshot.search_id == search.id)
        .order_by(PriceSnapshot.scraped_at.asc(), PriceSnapshot.id.asc())
    ).scalars().all()
    by_id = {s.id: s for s in snapshots}
    position = {s.id: i for i, s in enumerate(snapshots)}

    levels = []
    for alert in alerts:
        snapshot = by_id.get(alert.price_snapshot_id)
        if snapshot is None:
            continue
        idx = position[snapshot.id]
        if idx == 0:
            continue
        previous = snapshots[idx - 1]
        if previous.source == snapshot.source or previous.price_eur <= 0:
            continue
        # Precedenza ordinaria di ribasso stessa fonte.
        same_source = next(
            (s for s in reversed(snapshots[:idx]) if s.source == snapshot.source),
            None,
        )
        if same_source is not None and same_source.price_eur > 0:
            change_pct = (
                (snapshot.price_eur - same_source.price_eur)
                / same_source.price_eur * 100
            )
            if change_pct <= -PRICE_DROP_THRESHOLD_PCT + _THRESHOLD_EPSILON:
                continue
        # Condizione cross-source al momento di quello snapshot.
        change_pct = (snapshot.price_eur - previous.price_eur) / previous.price_eur * 100
        is_strong_drop = change_pct <= -CROSS_SOURCE_DROP_THRESHOLD_PCT + _THRESHOLD_EPSILON
        is_historic_low = snapshot.price_eur < min(
            s.price_eur for s in snapshots[:idx]
        )
        if is_strong_drop or is_historic_low:
            levels.append(snapshot.price_eur)
    return min(levels) if levels else None


async def _send_alert(session: Session, bot: Bot, search: MonitoredSearch,
                       snapshot: PriceSnapshot, previous_price: float,
                       change_pct: float, is_drop: bool,
                       previous_source: str | None = None) -> None:
    message = _build_alert_message(session, search, snapshot, previous_price,
                                   change_pct, is_drop, previous_source)

    await bot.send_message(
        chat_id=TELEGRAM_CHAT_ID,
        message_thread_id=search.telegram_topic_id,
        text=message,
        parse_mode="HTML",
    )

    session.add(AlertSent(search_id=search.id, price_snapshot_id=snapshot.id))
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
