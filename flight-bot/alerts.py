import asyncio
import html
import logging
from contextlib import asynccontextmanager
from datetime import datetime

from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.orm import Session
from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup

from alert_thresholds import load_thresholds
from config import TELEGRAM_CHAT_ID
from models import (
    ALERT_TYPE_CROSS_SOURCE,
    ALERT_TYPE_ORDINARY,
    ALERT_TYPE_TARGET,
    DEDUP_DIRECTION_DROP,
    DEDUP_DIRECTION_RISE,
    AlertDedupState,
    AlertSent,
    MonitoredSearch,
    MonitorType,
    PriceSnapshot,
    dedup_reset_revision_of,
)
from calibration import get_optimal_window
from baseline import get_baseline, PriceTier
from history import Convenience, search_history

# Tolleranza per i confronti di soglia inclusivi: un calo esatto del 20%
# (es. 50.25 -> 40.20) in virgola mobile può risultare -19.999999999999996.
# Con soglie configurabili minuscole la tolleranza va ridotta sotto la
# soglia stessa, altrimenti un confronto potrebbe scattare nella
# direzione sbagliata (osservazione CodeRabbit PR #18).
_THRESHOLD_EPSILON = 1e-9


def _epsilon(threshold_pct: float) -> float:
    return min(_THRESHOLD_EPSILON, threshold_pct / 2)


logger = logging.getLogger("flight_bot.alerts")

# Riarmo del livello gia' notificato (deduplicazione alert, decisione
# Alexander 2026-12-30): se dopo l'alert una rilevazione si allontana
# dal livello di almeno il 10% nella direzione opposta, il ciclo e'
# nuovo e il prossimo candidato nella direzione originale passa anche
# sopra (ribasso) o sotto (rincaro) il vecchio livello. Fisso in
# codice, non configurabile da /soglie: un solo knob nuovo
# (ripetizione). Nei dati reali il 15% sopprimeva cicli veri, il 5%
# quasi non frena nulla (audit 2026-12-30).
DEDUP_REARM_PCT = 10.0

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
        # Rilettura dopo l'acquisizione del lock (review CodeRabbit
        # PR #21): mentre si aspettava, /elimina o /modifica possono
        # aver committato; expire_on_commit=False lascerebbe la
        # valutazione sullo stato vecchio (attivita', date, baseline)
        # e un candidato precedente al reset potrebbe ancora
        # generare un alert obiettivo obsoleto.
        if search in session:
            session.expire(search)
        if getattr(search, "active", True) is False:
            return
        baseline_reset_at = getattr(search, "alert_baseline_reset_at", None)
        if (baseline_reset_at is not None
                and new_snapshot.scraped_at is not None
                and new_snapshot.scraped_at <= baseline_reset_at):
            return
        await _maybe_send_alert(
            session, bot, search, new_snapshot,
            dedup_reset_revision=dedup_reset_revision_of(search),
            baseline_reset_at=baseline_reset_at)


async def _maybe_send_alert(session: Session, bot: Bot, search: MonitoredSearch,
                            new_snapshot: PriceSnapshot,
                            dedup_reset_revision: int,
                            baseline_reset_at: datetime | None) -> None:
    """
    Da chiamare subito dopo aver salvato un nuovo PriceSnapshot.

    Confronto ordinario: SOLO con l'ultimo prezzo precedente della STESSA
    fonte (decisioni Alexander 2026-12-18). Fonti diverse possono prezzare
    in modo non confrontabile (tariffe, bagagli, arrotondamenti): confrontarle
    a ogni rilevazione genererebbe alert falsi. Se per questa fonte non esiste
    ancora un prezzo precedente, nessun alert ordinario: il primo prezzo di
    una fonte non genera alert.

    Ribassi: sempre segnalati (su qualunque monitoraggio), se il calo rispetto
    all'ultimo prezzo della stessa fonte è almeno la soglia di calo
    configurata (/soglie, default 5%).

    Rincari: segnalati SOLO se il monitoraggio è manuale, oppure se un volo
    automatico è stato "promosso" (search.full_monitoring). Sui weekend
    automatici non promossi, i rincari non generano mai un messaggio:
    con ~100 weekend monitorati in parallelo, le normali fluttuazioni di prezzo
    settimana su settimana diventerebbero rumore, non segnale utile.

    Eccezione cross-source: se la fonte del nuovo prezzo è diversa da quella
    dell'ultima rilevazione precedente e il calo è forte (almeno la soglia
    cross-source configurata, default 20%, rispetto all'ultima rilevazione,
    oppure nuovo minimo storico della ricerca), l'alert parte comunque
    dichiarando cambio fonte e confronto indicativo. Anti-spam: l'eccezione
    non si ripete per lo stesso livello di prezzo (vedi
    _last_cross_source_alert_price).

    Prezzo obiettivo (default 50 euro, /soglie obiettivo): se il nuovo
    prezzo è <= obiettivo, l'alert parte subito, anche al primo prezzo mai
    visto per la ricerca e qualunque sia la fonte. Ha priorità sugli altri
    alert per lo stesso snapshot (un solo messaggio, con confronto col
    prezzo precedente se esiste). Anti-spam per livello: non si ripete
    finché il prezzo resta sotto/sullo stesso livello già segnalato; nuovo
    alert solo se scende ulteriormente sotto l'ultimo livello segnalato,
    oppure se nel frattempo è risalito sopra l'obiettivo e ridiscende
    (vedi _target_alert_allowed). Se l'alert obiettivo è soppresso
    dall'anti-spam, la valutazione ordinaria/cross-source prosegue.

    Deduplicazione (decisione Alexander 2026-12-30): ordinario e
    cross-source condividono un livello gia' notificato per direzione
    (tabella alert_dedup_state). Un candidato passa solo se migliora
    il livello di almeno la percentuale di ripetizione (/soglie
    ripetizione, default 2%, 0 = gate spento) o se una rilevazione
    intermedia ha riarmato il livello (rimbalzo >= 10% oltre il
    livello, vedi _dedup_gate_allows). L'obiettivo bypassa il gate ma
    fissa il livello di ribasso. Il ramo cross-source "nuovo minimo
    storico" richiede la stessa materialita' della ripetizione
    rispetto al minimo precedente; il ramo calo forte e' invariato.
    """
    # Nuova baseline dopo cambio date (/modifica, decisione Alexander
    # 2026-12-29): solo le rilevazioni successive all'azzeramento sono
    # base di confronto. Quelle precedenti restano per le statistiche
    # complessive, ma un prezzo di un'altra data non deve generare
    # alert di ribasso/rincaro ne' fissare minimi storici confrontabili.
    baseline_reset_at = getattr(search, "alert_baseline_reset_at", None)
    previous_query = (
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
    )
    if baseline_reset_at is not None:
        previous_query = previous_query.where(
            PriceSnapshot.scraped_at > baseline_reset_at)
    previous_snapshots = session.execute(previous_query).scalars().all()

    thresholds = load_thresholds(session)

    # Prezzo obiettivo: priorità sugli altri alert per questo snapshot.
    if new_snapshot.price_eur <= thresholds.target_price_eur \
            and _target_alert_allowed(session, search, new_snapshot,
                                      thresholds.target_price_eur):
        last = previous_snapshots[0] if previous_snapshots else None
        previous_price = last.price_eur if last is not None else None
        change_pct = (
            (new_snapshot.price_eur - previous_price) / previous_price * 100
            if previous_price else None
        )
        await _send_alert(
            session, bot, search, new_snapshot, previous_price, change_pct,
            is_drop=True,
            previous_source=(
                last.source if last is not None
                and last.source != new_snapshot.source else None),
            alert_type=ALERT_TYPE_TARGET,
            target_price=thresholds.target_price_eur,
            dedup_reset_revision=dedup_reset_revision, baseline_reset_at=baseline_reset_at)
        return

    if not previous_snapshots:
        return  # primo prezzo mai visto: nessun confronto ordinario possibile

    full_monitoring = search.monitor_type == MonitorType.MANUAL or search.full_monitoring

    same_source = next(
        (s for s in previous_snapshots if s.source == new_snapshot.source), None
    )
    if same_source is not None and same_source.price_eur > 0:
        change_pct = (new_snapshot.price_eur - same_source.price_eur) / same_source.price_eur * 100
        if change_pct < 0 and change_pct <= -thresholds.drop_pct + _epsilon(thresholds.drop_pct):
            if _dedup_gate_allows(session, search, new_snapshot,
                                  DEDUP_DIRECTION_DROP,
                                  thresholds.repeat_pct):
                await _send_alert(session, bot, search, new_snapshot,
                                  same_source.price_eur, change_pct,
                                  is_drop=True,
                                  dedup_reset_revision=dedup_reset_revision, baseline_reset_at=baseline_reset_at)
            return
        if change_pct > 0 and change_pct >= thresholds.rise_pct - _epsilon(thresholds.rise_pct) and full_monitoring:
            if _dedup_gate_allows(session, search, new_snapshot,
                                  DEDUP_DIRECTION_RISE,
                                  thresholds.repeat_pct):
                await _send_alert(session, bot, search, new_snapshot,
                                  same_source.price_eur, change_pct,
                                  is_drop=False,
                                  dedup_reset_revision=dedup_reset_revision, baseline_reset_at=baseline_reset_at)
            return

    # Eccezione cross-source: solo ribassi forti da una fonte diversa
    # dall'ultima rilevazione precedente.
    last = previous_snapshots[0]
    if last.source == new_snapshot.source or last.price_eur <= 0:
        return

    change_pct = (new_snapshot.price_eur - last.price_eur) / last.price_eur * 100
    is_strong_drop = change_pct < 0 and change_pct <= -thresholds.cross_source_pct + _epsilon(thresholds.cross_source_pct)
    # Nuovo minimo storico solo se materiale: almeno la percentuale di
    # ripetizione sotto il minimo precedente, altrimenti un cambio
    # fonte da un centesimo genererebbe un alert quasi duplicato
    # (decisione Alexander 2026-12-30). Con ripetizione 0 resta il
    # minimo stretto di prima. Il ramo calo forte e' invariato.
    historic_min = min(s.price_eur for s in previous_snapshots)
    is_historic_low = (
        new_snapshot.price_eur < historic_min
        and _at_or_beyond(
            new_snapshot.price_eur,
            historic_min * (1 - thresholds.repeat_pct / 100),
            is_drop=True))
    if not (is_strong_drop or is_historic_low):
        return

    last_cross_price = _last_cross_source_alert_price(session, search)
    if last_cross_price is not None and last_cross_price <= new_snapshot.price_eur:
        return  # già segnalato un calo cross-source a un prezzo uguale o inferiore

    if not _dedup_gate_allows(session, search, new_snapshot,
                              DEDUP_DIRECTION_DROP, thresholds.repeat_pct):
        return

    await _send_alert(session, bot, search, new_snapshot, last.price_eur,
                      change_pct, is_drop=True, previous_source=last.source,
                      alert_type=ALERT_TYPE_CROSS_SOURCE,
                      dedup_reset_revision=dedup_reset_revision, baseline_reset_at=baseline_reset_at)


def _at_or_beyond(price: float, bound: float, is_drop: bool) -> bool:
    """price ha raggiunto/superato bound nella direzione dell'alert.

    Tolleranza relativa 1e-9 per i confini esatti in virgola mobile
    (es. livello 94 con ripetizione 2%: bound 92.12).
    """
    tolerance = abs(bound) * 1e-9
    if is_drop:
        return price <= bound + tolerance
    return price >= bound - tolerance


def _dedup_state(session: Session, search: MonitoredSearch,
                 direction: str):
    """(stato, snapshot che ha fissato il livello) o None."""
    return session.execute(
        select(AlertDedupState, PriceSnapshot)
        .join(PriceSnapshot,
              AlertDedupState.price_snapshot_id == PriceSnapshot.id)
        .where(
            AlertDedupState.search_id == search.id,
            AlertDedupState.direction == direction,
        )
    ).first()


def _dedup_gate_allows(session: Session, search: MonitoredSearch,
                       new_snapshot: PriceSnapshot, direction: str,
                       repeat_pct: float) -> bool:
    """
    Gate di deduplicazione sul livello gia' notificato (2026-12-30).

    Passa se: ripetizione 0 (gate spento, comportamento precedente),
    nessun livello per questa direzione, livello fissato in un'era di
    baseline precedente (cambio date: azzerato), prezzo migliorato di
    almeno repeat_pct oltre il livello, oppure riarmo: tra lo
    snapshot che ha fissato il livello e il candidato esiste una
    rilevazione (qualsiasi fonte) allontanatasi dal livello di almeno
    DEDUP_REARM_PCT nella direzione opposta (ciclo nuovo, il livello
    si aggiornera' al nuovo prezzo anche se peggiore del vecchio).
    Altrimenti sopprime e logga a livello info (nessun Telegram).
    Gli alert precedenti all'introduzione dello stato non fissano il
    livello: al primo candidato dopo il deploy il gate e' aperto.
    """
    if repeat_pct <= 0:
        return True
    found = _dedup_state(session, search, direction)
    if found is None:
        return True
    state, level_snapshot = found
    baseline_reset_at = getattr(search, "alert_baseline_reset_at", None)
    if state.baseline_reset_at != baseline_reset_at:
        return True
    level = state.level_price
    if level <= 0:
        return True
    is_drop = direction == DEDUP_DIRECTION_DROP
    if is_drop:
        material_bound = level * (1 - repeat_pct / 100)
        rearm_bound = level * (1 + DEDUP_REARM_PCT / 100)
        rearmed_price = PriceSnapshot.price_eur >= rearm_bound \
            - abs(rearm_bound) * 1e-9
    else:
        material_bound = level * (1 + repeat_pct / 100)
        rearm_bound = level * (1 - DEDUP_REARM_PCT / 100)
        rearmed_price = PriceSnapshot.price_eur <= rearm_bound \
            + abs(rearm_bound) * 1e-9
    if _at_or_beyond(new_snapshot.price_eur, material_bound, is_drop):
        return True
    rearmed = session.execute(
        select(PriceSnapshot.id)
        .where(
            PriceSnapshot.search_id == search.id,
            rearmed_price,
            or_(
                PriceSnapshot.scraped_at > level_snapshot.scraped_at,
                and_(
                    PriceSnapshot.scraped_at == level_snapshot.scraped_at,
                    PriceSnapshot.id > level_snapshot.id,
                ),
            ),
            or_(
                PriceSnapshot.scraped_at < new_snapshot.scraped_at,
                and_(
                    PriceSnapshot.scraped_at == new_snapshot.scraped_at,
                    PriceSnapshot.id < new_snapshot.id,
                ),
            ),
        )
        .limit(1)
    ).first()
    if rearmed is not None:
        return True
    logger.info(
        "Alert soppresso da deduplicazione: search_id=%s direzione=%s "
        "prezzo=%.2f livello_gia_notificato=%.2f ripetizione=%.2f%%",
        search.id, direction, new_snapshot.price_eur, level, repeat_pct)
    return False


def _record_dedup_level(session: Session, search: MonitoredSearch,
                        snapshot: PriceSnapshot, is_drop: bool,
                        baseline_reset_at: datetime | None = None) -> None:
    """Fissa il livello gia' notificato (senza commit: lo fa _send_alert).

    Una valutazione ritardata su uno snapshot precedente a quello che
    ha fissato il livello corrente non fa regredire l'ancora, a meno
    che il suo prezzo non sia piu' estremo nella direzione dell'alert
    (livello migliore: si conserva quello).
    """
    direction = DEDUP_DIRECTION_DROP if is_drop else DEDUP_DIRECTION_RISE
    # Baseline catturata a inizio valutazione, non riletta dalla riga:
    # se /modifica ha cambiato le date durante l'invio, _send_alert
    # salta gia' la scrittura; qui il livello resta comunque ancorato
    # all'era in cui l'alert e' stato valutato.
    found = _dedup_state(session, search, direction)
    if found is None:
        session.add(AlertDedupState(
            search_id=search.id, direction=direction,
            level_price=snapshot.price_eur,
            price_snapshot_id=snapshot.id,
            baseline_reset_at=baseline_reset_at))
        return
    state, level_snapshot = found
    if state.baseline_reset_at == baseline_reset_at \
            and snapshot.scraped_at is not None \
            and level_snapshot.scraped_at is not None \
            and (level_snapshot.scraped_at, level_snapshot.id) \
            > (snapshot.scraped_at, snapshot.id):
        more_extreme = snapshot.price_eur < state.level_price if is_drop \
            else snapshot.price_eur > state.level_price
        if not more_extreme:
            return
    state.level_price = snapshot.price_eur
    state.price_snapshot_id = snapshot.id
    state.baseline_reset_at = baseline_reset_at


def _target_alert_allowed(session: Session, search: MonitoredSearch,
                          new_snapshot: PriceSnapshot,
                          target_price: float) -> bool:
    """
    Anti-spam per livello dell'alert prezzo obiettivo.

    Basato sugli alert registrati come target al momento dell'invio,
    sotto lo stesso lock advisory per-ricerca degli altri alert:
    - nessun alert obiettivo precedente: consentito (anche al primo
      prezzo mai visto, se già <= obiettivo);
    - nuovo prezzo strettamente sotto l'ultimo livello segnalato:
      consentito (è sceso ulteriormente);
    - altrimenti consentito solo se, dopo l'ultimo alert obiettivo,
      una rilevazione è risalita sopra l'obiettivo (riarmo): la
      ridiscesa sotto obiettivo è un nuovo evento, anche a un prezzo
      più alto dell'ultimo livello segnalato.
    Le rilevazioni successive alla nuova (scritture concorrenti) non
    contano per il riarmo.
    """
    # Solo alert obiettivo dell'era di baseline corrente: dopo un
    # cambio date il prezzo obiettivo va rivalutato per il nuovo
    # viaggio, non soppresso dal livello segnalato per le vecchie date.
    baseline_reset_at = getattr(search, "alert_baseline_reset_at", None)
    last_query = (
        select(AlertSent, PriceSnapshot)
        .join(PriceSnapshot, AlertSent.price_snapshot_id == PriceSnapshot.id)
        .where(
            AlertSent.search_id == search.id,
            AlertSent.alert_type == ALERT_TYPE_TARGET,
        )
        # Ancora = alert obiettivo con snapshot piu' recente, non id
        # AlertSent maggiore: una valutazione ritardata puo' registrare
        # dopo un alert su snapshot precedente (CodeRabbit PR #18).
        .order_by(PriceSnapshot.scraped_at.desc(), PriceSnapshot.id.desc())
        .limit(1)
    )
    if baseline_reset_at is not None:
        last_query = last_query.where(
            PriceSnapshot.scraped_at > baseline_reset_at)
    last = session.execute(last_query).first()
    if last is None:
        return True
    _, last_snapshot = last
    if new_snapshot.price_eur < last_snapshot.price_eur:
        return True
    rearmed = session.execute(
        select(PriceSnapshot.id)
        .where(
            PriceSnapshot.search_id == search.id,
            PriceSnapshot.price_eur > target_price,
            or_(
                PriceSnapshot.scraped_at > last_snapshot.scraped_at,
                and_(
                    PriceSnapshot.scraped_at == last_snapshot.scraped_at,
                    PriceSnapshot.id > last_snapshot.id,
                ),
            ),
            or_(
                PriceSnapshot.scraped_at < new_snapshot.scraped_at,
                and_(
                    PriceSnapshot.scraped_at == new_snapshot.scraped_at,
                    PriceSnapshot.id < new_snapshot.id,
                ),
            ),
        )
        .limit(1)
    ).first()
    return rearmed is not None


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
    query = (
        select(func.min(PriceSnapshot.price_eur))
        .join(AlertSent, AlertSent.price_snapshot_id == PriceSnapshot.id)
        .where(
            AlertSent.search_id == search.id,
            AlertSent.alert_type == ALERT_TYPE_CROSS_SOURCE,
        )
    )
    # Era di baseline corrente, come per gli altri confronti: un
    # livello segnalato per le vecchie date non sopprime la nuova.
    baseline_reset_at = getattr(search, "alert_baseline_reset_at", None)
    if baseline_reset_at is not None:
        query = query.where(
            PriceSnapshot.scraped_at > baseline_reset_at)
    return session.execute(query).scalar_one_or_none()


def _promote_markup(search: MonitoredSearch) -> InlineKeyboardMarkup | None:
    """Pulsante "Promuovi" negli alert delle ricerche automatiche.

    Solo per AUTO_WEEKEND attive non ancora promosse: la callback
    (bot.gestisci_promozione) promuove la stessa ricerca a monitoraggio
    completo, come /monitora CHIAVE. Per manuali/promossi il pulsante
    non serve e non viene mostrato.
    """
    if search.monitor_type != MonitorType.AUTO_WEEKEND \
            or search.full_monitoring or not search.active:
        return None
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("⭐ Promuovi",
                             callback_data=f"promote|{search.id}")
    ]])


async def _send_alert(session: Session, bot: Bot, search: MonitoredSearch,
                       snapshot: PriceSnapshot, previous_price: float | None,
                       change_pct: float | None, is_drop: bool,
                       previous_source: str | None = None,
                       alert_type: str = ALERT_TYPE_ORDINARY,
                       target_price: float | None = None,
                       dedup_reset_revision: int | None = None,
                       baseline_reset_at: datetime | None = None) -> None:
    message = _build_alert_message(session, search, snapshot, previous_price,
                                   change_pct, is_drop, previous_source,
                                   target_price)

    await bot.send_message(
        chat_id=TELEGRAM_CHAT_ID,
        message_thread_id=search.telegram_topic_id,
        text=message,
        parse_mode="HTML",
        reply_markup=_promote_markup(search),
    )

    # Riverifica dei soli reset di deduplicazione nella stessa
    # transazione della scrittura del livello (review CodeRabbit
    # PR #22): mentre si attendeva Telegram, /elimina + riattivazione
    # (/monitora o /cerca) possono aver azzerato il livello, oppure
    # /modifica con cambio date puo' aver azzerato la baseline. Il
    # SELECT ... FOR UPDATE sulla riga della ricerca serializza con
    # quegli handler (che aggiornano la stessa riga): o il reset ha
    # gia' committato e generazione/baseline diverse fanno saltare la
    # scrittura del livello della vita precedente, o attende questo
    # commit e poi cancella/ignora il livello appena scritto. Le
    # modifiche che conservano lo stato (nota, fascia, promozione/
    # de-promozione) avanzano solo lifecycle_revision e NON fanno
    # perdere il livello. L'AlertSent si registra comunque: il
    # messaggio e' stato inviato davvero.
    dedup_reset = False
    if dedup_reset_revision is None:
        baseline_reset_at = getattr(search, "alert_baseline_reset_at", None)
    else:
        current = session.execute(
            select(MonitoredSearch)
            .where(MonitoredSearch.id == search.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        dedup_reset = (
            current is None
            or dedup_reset_revision_of(current) != dedup_reset_revision
            or getattr(current, "alert_baseline_reset_at", None)
            != baseline_reset_at)
        if dedup_reset:
            logger.info(
                "Livello deduplicazione non fissato: reset durante "
                "l'invio (search_id=%s)", search.id)

    session.add(AlertSent(search_id=search.id, price_snapshot_id=snapshot.id,
                          alert_type=alert_type))
    # Livello gia' notificato aggiornato nella stessa transazione
    # dell'AlertSent, sotto il lock advisory per-ricerca: se l'invio
    # Telegram sopra fallisce, nessuna delle due righe viene scritta
    # e il livello non viene consumato. Vale anche per l'obiettivo
    # (bypassa il gate ma fissa il livello) e con ripetizione 0 (il
    # livello resta allineato all'ultimo alert se il gate viene
    # riacceso). Resta il caveat noto: invio riuscito ma commit
    # fallito puo' produrre un duplicato.
    if not dedup_reset:
        _record_dedup_level(session, search, snapshot, is_drop,
                            baseline_reset_at=baseline_reset_at)
    session.commit()


def _build_alert_message(session: Session, search: MonitoredSearch, snapshot: PriceSnapshot,
                          previous_price: float | None, change_pct: float | None,
                          is_drop: bool, previous_source: str | None = None,
                          target_price: float | None = None) -> str:
    dep = search.departure_date.strftime("%d/%m/%Y")
    dep_time = f" {snapshot.departure_time}" if snapshot.departure_time else ""
    ret = search.return_date.strftime("%d/%m/%Y") if search.return_date else None
    ret_time = f" {snapshot.return_time}" if snapshot.return_time else ""

    if target_price is not None:
        label = "🎯 Prezzo obiettivo raggiunto"
    else:
        label = "Ribasso rilevato" if is_drop else "Rincaro rilevato"
    key_suffix = f" — {search.flight_key}" if search.flight_key else ""

    price_line = f"Nuovo prezzo: <b>{snapshot.price_eur:.0f}€</b>"
    if target_price is not None:
        price_line += f" (obiettivo {target_price:g}€)"
    if previous_price is not None and change_pct is not None:
        price_line += f" (era {previous_price:.0f}€, {change_pct:+.0f}%)"

    lines = [
        f"<b>{label}: {search.origin} → {search.destination}{key_suffix}</b>",
        f"Andata: {dep}{dep_time}" + (f" · Ritorno: {ret}{ret_time}" if ret else ""),
        price_line,
        f"Fonte: {_source_label(snapshot.source)}",
    ]

    note = getattr(search, "note", None)
    if note:
        lines.append(f"📝 {html.escape(note)}")

    if previous_source is not None:
        lines.append(
            f"⚠️ Cambio fonte: prezzo da {_source_label(snapshot.source)}, "
            f"precedente da {_source_label(previous_source)} — confronto "
            f"indicativo tra fonti diverse."
        )

    history_note = _history_note(session, search, snapshot)
    if history_note is not None:
        lines.append(history_note)

    lines.append(_baseline_note(session, search, snapshot))

    if search.red_period_name:
        lines.append(_best_moment_note(session, search, snapshot))

    return "\n".join(lines)


def _history_note(session: Session, search: MonitoredSearch,
                  snapshot: PriceSnapshot) -> str | None:
    """
    Riga storica della singola ricerca, stessa fonte (Fase 4): minimo
    storico, distanza del prezzo attuale e fascia di convenienza
    (entro +10% conveniente, +10-25% normale, oltre caro).

    Solo quando affidabile (>= 5 rilevazioni precedenti della stessa
    fonte): con storico insufficiente la riga non compare, per non
    aggiungere rumore a ogni alert (la baseline di rotta sotto gia'
    dichiara l'insufficienza quando serve).
    """
    history = search_history(session, search, snapshot)
    if history.convenience is Convenience.INSUFFICIENT:
        return None

    verdicts = {
        Convenience.CONVENIENT: "<b>conveniente</b>",
        Convenience.NORMAL: "normale",
        Convenience.EXPENSIVE: "<b>caro</b>",
    }
    note = (
        f"📈 Storico questa ricerca ({_source_label(snapshot.source)}, "
        f"{history.sample_count} rilevazioni): minimo "
        f"{history.min_price:.0f}€, attuale {history.distance_pct:+.0f}% "
        f"→ {verdicts[history.convenience]}"
    )
    if history.is_new_low:
        note += " (nuovo minimo per questa ricerca)"
    return note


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
