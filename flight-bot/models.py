"""
Schema del database (PostgreSQL su un provider cloud, es. Supabase/Neon/Railway).

Tabelle:
- monitored_search: ogni combinazione tratta+data+ora sotto monitoraggio,
  sia auto (weekend PSA-CAG/CAG-PSA) sia manuale.
- price_snapshot: ogni prezzo rilevato dallo scraping, con fonte e timestamp.
  È la tabella che alimenta sia gli alert sia la calibrazione.
- red_period_calibration: risultato del ricalcolo automatico della finestra
  ottimale d'acquisto per rotta+periodo rosso, una volta che c'è abbastanza storico.
- alert_sent: log degli alert già inviati, per evitare duplicati sullo stesso ribasso.
- check_event: esito di ogni tentativo di provider (registro salute bot,
  retention 90 giorni), vedi check_events.py.
- provider_health: stato persistito ok/degradato/guasto/bloccato per
  provider e notifiche guasto/ripristino in attesa, vedi
  provider_health.py.
"""
from datetime import datetime
from enum import Enum as PyEnum

from sqlalchemy import (
    Column, Integer, String, Float, DateTime, Boolean, ForeignKey, Enum,
    Index, Text, UniqueConstraint
)
from sqlalchemy.orm import declarative_base, relationship

Base = declarative_base()


class MonitorType(PyEnum):
    AUTO_WEEKEND = "auto_weekend"
    MANUAL = "manual"


class MonitoredSearch(Base):
    __tablename__ = "monitored_search"

    id = Column(Integer, primary_key=True)
    # Chiave leggibile univoca, es. "PSACAG0491" (origine+destinazione+ID),
    # assegnata subito dopo l'inserimento (serve l'id, quindi non può essere
    # nota prima del primo salvataggio). Usata nei comandi /monitora <chiave>
    # e mostrata in ogni alert per poter identificare/promuovere un volo.
    flight_key = Column(String(32), unique=True, nullable=True)
    origin = Column(String(3), nullable=False)          # IATA, es. PSA
    destination = Column(String(3), nullable=False)      # IATA, es. CAG
    departure_date = Column(DateTime, nullable=False)    # data (+ora se rilevante) andata
    return_date = Column(DateTime, nullable=True)        # null = solo andata
    monitor_type = Column(Enum(MonitorType), nullable=False)
    telegram_topic_id = Column(Integer, nullable=False)
    active = Column(Boolean, default=True)
    # Se il volo rientra in un periodo rosso, salviamo quale (per calibrazione e alert).
    red_period_name = Column(String(64), nullable=True)
    # True per i monitoraggi manuali sempre, e per i voli AUTO_WEEKEND "promossi"
    # con /monitora <chiave>: abilita gli alert di RINCARO (non solo ribasso) e
    # sposta gli alert futuri sul topic dei monitoraggi manuali.
    full_monitoring = Column(Boolean, default=False)
    # Fascia oraria stretta, impostata solo per i monitoraggi nati da /cerca
    # (scelta di un volo specifico tra quelli mostrati coi bottoni): invece di
    # tracciare il prezzo più basso di tutta la giornata, si restringe alla
    # fascia attorno all'orario scelto. NULL = nessuna restrizione (comportamento
    # normale di un /monitora classico).
    earliest_departure_hour = Column(Integer, nullable=True)
    latest_departure_hour = Column(Integer, nullable=True)
    earliest_return_hour = Column(Integer, nullable=True)
    latest_return_hour = Column(Integer, nullable=True)
    # Fasce a precisione di minuto (minuti da mezzanotte, estremi inclusi),
    # copiate dalla configurazione delle tratte automatiche (auto_routes.py)
    # sulle ricerche AUTO_WEEKEND: es. ritorno lunedi' 05:00-07:30 non e'
    # esprimibile con le sole colonne orarie. NULL = nessun limite su quel
    # lato (o ricerca manuale, che usa le sole colonne orarie).
    earliest_departure_minute = Column(Integer, nullable=True)
    latest_departure_minute = Column(Integer, nullable=True)
    earliest_return_minute = Column(Integer, nullable=True)
    latest_return_minute = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    # Nuova baseline alert dopo un cambio date da /modifica (decisione
    # Alexander 2026-12-29): gli snapshot precedenti a questo istante
    # restano per le statistiche complessive, ma non sono piu' base di
    # confronto per gli alert (date diverse, prezzi non confrontabili).
    # NULL = nessuna baseline azzerata. Colonna additive idempotente
    # in db.init_db.
    alert_baseline_reset_at = Column(DateTime, nullable=True)
    # Nota libera opzionale di Alexander (es. "weekend con lei"),
    # mostrata in /elenco e negli alert. Colonna additive idempotente
    # in db.init_db (2026-12-29).
    note = Column(String(200), nullable=True)
    # Revisione del ciclo di vita (review CodeRabbit PR #21): cresce a
    # ogni elimina/de-promozione/riattivazione/modifica/promozione.
    # Sta nell'impronta dello scheduler (un risultato in volo prima
    # dell'evento viene scartato anche se la configurazione torna
    # identica, es. elimina+riattiva) e nella conferma di eliminazione
    # (una conferma vecchia non elimina la configurazione nuova).
    # NULL legacy = 0. Colonna additive idempotente in db.init_db.
    lifecycle_revision = Column(Integer, nullable=True, default=0)
    # Generazione dei soli reset di deduplicazione (review CodeRabbit
    # PR #22): cresce solo quando il livello gia' notificato viene
    # azzerato dalla riattivazione (/monitora, /cerca). Distingue quel
    # reset dalle modifiche che conservano lo stato (nota, fascia,
    # promozione/de-promozione), che avanzano lifecycle_revision ma
    # non devono far perdere il livello di un alert in invio. Il
    # cambio date e' coperto dal confronto su alert_baseline_reset_at.
    # NULL legacy = 0. Colonna additive idempotente in db.init_db;
    # in rollback puo' restare (il codice precedente la ignora).
    dedup_reset_revision = Column(Integer, nullable=True, default=0)
    # Fascia esplicita scelta con /modifica su un promosso: la sync
    # automatica non deve sovrascriverla con la fascia /automatiche
    # (review CodeRabbit PR #21). Azzerata alla de-promozione.
    # Colonna additive idempotente in db.init_db.
    explicit_window_override = Column(Boolean, nullable=True, default=False)

    price_snapshots = relationship("PriceSnapshot", back_populates="search")

    __table_args__ = (
        UniqueConstraint(
            "origin", "destination", "departure_date", "return_date", "monitor_type",
            name="uq_monitored_search_route_dates"
        ),
    )


class PriceSnapshot(Base):
    __tablename__ = "price_snapshot"

    id = Column(Integer, primary_key=True)
    search_id = Column(Integer, ForeignKey("monitored_search.id"), nullable=False)
    source = Column(String(32), nullable=False, default="google_flights")
    price_eur = Column(Float, nullable=False)
    days_before_departure = Column(Integer, nullable=False)  # calcolato al momento dello snapshot
    departure_time = Column(String(5), nullable=True)  # es. "19:35", orario reale rilevato
    return_time = Column(String(5), nullable=True)      # es. "20:10", solo se andata+ritorno
    scraped_at = Column(DateTime, default=datetime.utcnow)
    # Metadati immutabili della configurazione al momento della
    # rilevazione (review CodeRabbit PR #21, Major): se /modifica
    # sposta le date, gli snapshot vecchi restano attribuiti alle
    # loro date/periodo rosso originali in statistiche, baseline e
    # calibrazione, invece di essere rietichettati con le nuove.
    # NULL = snapshot legacy precedente alle colonne: i consumatori
    # ricadono sui valori correnti della ricerca (init_db li
    # riempie dai valori correnti, corretti finche' /modifica non
    # e' mai stato usato). Colonne additive idempotenti in db.
    search_departure_date = Column(DateTime, nullable=True)
    search_return_date = Column(DateTime, nullable=True)
    search_red_period_name = Column(String(64), nullable=True)

    search = relationship("MonitoredSearch", back_populates="price_snapshots")


class RedPeriodCalibration(Base):
    __tablename__ = "red_period_calibration"

    id = Column(Integer, primary_key=True)
    red_period_name = Column(String(64), nullable=False)
    origin = Column(String(3), nullable=False)
    destination = Column(String(3), nullable=False)
    days_before_min = Column(Integer, nullable=False)
    days_before_max = Column(Integer, nullable=False)
    sample_count = Column(Integer, nullable=False)
    last_calibrated_at = Column(DateTime, default=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint(
            "red_period_name", "origin", "destination",
            name="uq_calibration_period_route"
        ),
    )


# Tipi di alert registrati in AlertSent.alert_type. Le righe precedenti
# all'introduzione della colonna hanno alert_type NULL (legacy): non
# fissano il livello anti-spam cross-source, perche' il loro percorso non
# e' noto con certezza (decisione Alexander 2026-12-18, Opzione A).
ALERT_TYPE_ORDINARY = "ordinary"
ALERT_TYPE_CROSS_SOURCE = "cross_source"
# Prezzo obiettivo raggiunto (Fase 3): livello anti-spam dedicato, vedi
# alerts._target_alert_allowed.
ALERT_TYPE_TARGET = "target"


class AlertSent(Base):
    __tablename__ = "alert_sent"

    id = Column(Integer, primary_key=True)
    search_id = Column(Integer, ForeignKey("monitored_search.id"), nullable=False)
    price_snapshot_id = Column(Integer, ForeignKey("price_snapshot.id"), nullable=False)
    sent_at = Column(DateTime, default=datetime.utcnow)
    # Percorso che ha generato l'alert (ordinary/cross_source), registrato
    # al momento dell'invio: l'anti-spam cross-source si basa su questo
    # dato, non su una ricostruzione a posteriori dagli snapshot.
    # NULL = riga legacy precedente alla colonna.
    alert_type = Column(String(16), nullable=True)


# Direzioni del livello gia' notificato (deduplicazione alert,
# decisione Alexander 2026-12-30): ribasso e rincaro hanno livelli
# indipendenti, cosi' un alert di rincaro non frena un ribasso e
# viceversa.
DEDUP_DIRECTION_DROP = "drop"
DEDUP_DIRECTION_RISE = "rise"


class AlertDedupState(Base):
    """Ultimo livello di prezzo gia' notificato, per ricerca e direzione.

    Deduplicazione alert (PR1, decisione Alexander 2026-12-30): un
    nuovo alert ordinario o cross-source nella stessa direzione parte
    solo se il prezzo migliora il livello gia' segnalato di almeno la
    percentuale di ripetizione (/soglie ripetizione, default 2%), o se
    nel frattempo una rilevazione ha riarmato il livello (rimbalzo di
    almeno il 10% oltre il livello). L'alert obiettivo bypassa il gate
    ma fissa il livello di ribasso. Vedi alerts._dedup_gate_allows.

    Tabella nuova creata da create_all: migrazione additive, nessuna
    tabella esistente alterata. Rollback: drop della tabella E
    rimozione della riga 'repeat_pct' da alert_config (il codice
    precedente rifiuta le chiavi sconosciute e ogni valutazione alert
    fallirebbe; review CodeRabbit PR #22). Non usare /soglie reset
    per il rollback: cancellerebbe anche le altre soglie personalizzate.
    baseline_reset_at e' la baseline con cui il livello e' stato
    fissato: se la ricerca ha azzerato la baseline (/modifica con
    cambio date) il livello viene ignorato. La riattivazione dopo
    elimina (/monitora, /cerca) cancella le righe.
    """
    __tablename__ = "alert_dedup_state"

    id = Column(Integer, primary_key=True)
    search_id = Column(Integer, ForeignKey("monitored_search.id"),
                       nullable=False)
    direction = Column(String(8), nullable=False)
    level_price = Column(Float, nullable=False)
    price_snapshot_id = Column(Integer, ForeignKey("price_snapshot.id"),
                               nullable=False)
    baseline_reset_at = Column(DateTime, nullable=True)
    updated_at = Column(DateTime, default=datetime.utcnow,
                        onupdate=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint(
            "search_id", "direction",
            name="uq_alert_dedup_state_search_direction"
        ),
    )


class SerpApiQuotaUsage(Base):
    """Contatore persistente richieste SerpApi per finestra (mese/ora).

    Una riga per period_key ("2026-12" per il mese solare, "2026-12-18T15"
    per l'ora): la prenotazione aggiorna la riga solo se sotto il tetto,
    cosi' il conteggio sopravvive ai riavvii e non supera mai il limite
    interno. La finestra mensile e' il mese solare: assunzione da
    confermare con la finestra di reset effettiva del piano SerpApi.
    """
    __tablename__ = "serpapi_quota_usage"

    id = Column(Integer, primary_key=True)
    period_key = Column(String(16), unique=True, nullable=False)
    request_count = Column(Integer, nullable=False, default=0)


class SerpApiManualAttempt(Base):
    """Ultimo tentativo SerpApi per monitoraggio manuale (max 1/giorno).

    Tabella separata (creata da create_all) invece di una colonna nuova su
    monitored_search: nessuna migrazione ALTER necessaria in produzione.
    Conta i tentativi inviati, anche falliti.
    """
    __tablename__ = "serpapi_manual_attempt"

    id = Column(Integer, primary_key=True)
    search_id = Column(Integer, ForeignKey("monitored_search.id"),
                       unique=True, nullable=False)
    last_attempt_at = Column(DateTime, nullable=False)


def build_flight_key(search: MonitoredSearch) -> str:
    """
    Genera la chiave leggibile univoca per un MonitoredSearch, es. "PSACAG0491".
    Richiede che `search.id` sia già stato assegnato dal DB (quindi va chiamata
    dopo un session.flush() o session.commit(), mai su un oggetto non ancora salvato).
    """
    if search.id is None:
        raise ValueError("build_flight_key richiede un MonitoredSearch già salvato (con id)")
    return f"{search.origin}{search.destination}{search.id:04d}"


def lifecycle_revision_of(search: MonitoredSearch) -> int:
    """Revisione ciclo di vita, 0 per le righe legacy senza colonna."""
    return getattr(search, "lifecycle_revision", None) or 0


def bump_lifecycle_revision(search: MonitoredSearch) -> int:
    """Avanza la revisione: invalida risultati in volo e conferme."""
    search.lifecycle_revision = lifecycle_revision_of(search) + 1
    return search.lifecycle_revision


def dedup_reset_revision_of(search: MonitoredSearch) -> int:
    """Generazione reset deduplicazione, 0 per le righe legacy."""
    return getattr(search, "dedup_reset_revision", None) or 0


def bump_dedup_reset_revision(search: MonitoredSearch) -> int:
    """Segna un azzeramento del livello gia' notificato.

    Da chiamare solo dove le righe AlertDedupState vengono cancellate
    (riattivazione /monitora e /cerca), nella stessa transazione: un
    alert in invio dalla vita precedente, al ritorno da Telegram,
    vede la generazione cambiata e non riscrive il vecchio livello.
    """
    search.dedup_reset_revision = dedup_reset_revision_of(search) + 1
    return search.dedup_reset_revision


class AutoRouteConfig(Base):
    """Configurazione persistente delle tratte automatiche (Fase 3).

    Una riga per tratta modificata da Telegram (/automatiche): schema
    (pisa/cagliari), tratta (andata/andata1/andata2/ritorno), giorno
    della settimana (0=lunedi') e fascia oraria in minuti da mezzanotte
    (NULL = nessun limite). Le tratte senza riga usano i default in
    auto_routes.py; il reset cancella tutte le righe. Tabella nuova
    creata da create_all: migrazione additive, nessuna tabella esistente
    alterata (le colonne *_minute su monitored_search sono aggiunte in
    modo idempotente da db.init_db).
    """
    __tablename__ = "auto_route_config"

    id = Column(Integer, primary_key=True)
    schema_key = Column(String(16), nullable=False)
    leg_key = Column(String(16), nullable=False)
    weekday = Column(Integer, nullable=False)
    earliest_minute = Column(Integer, nullable=True)
    latest_minute = Column(Integer, nullable=True)
    updated_at = Column(DateTime, default=datetime.utcnow,
                        onupdate=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint(
            "schema_key", "leg_key", name="uq_auto_route_config_schema_leg"
        ),
    )


class AlertConfig(Base):
    """Soglie alert configurabili da Telegram (Fase 3).

    Una riga per chiave modificata da /soglie (drop_pct, rise_pct,
    cross_source_pct, repeat_pct, target_price_eur, health_cycles,
    quota_warning_pct); le chiavi senza riga usano i
    default in alert_thresholds.py, il reset cancella tutte le righe.
    Tabella nuova creata da create_all: migrazione additive, nessuna
    tabella esistente alterata.
    """
    __tablename__ = "alert_config"

    id = Column(Integer, primary_key=True)
    key = Column(String(32), unique=True, nullable=False)
    value = Column(Float, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow,
                        onupdate=datetime.utcnow)


class CheckEvent(Base):
    """Esito di UN tentativo di provider (registro salute bot, PR2).

    Una riga per tentativo, non per ricerca: outcome price/no_fare/
    blocked/error, con kind/status_code strutturati per blocked/error
    (vedi check_events.py per raccolta e classificazione). operation:
    "scheduled" (ciclo automatico, search_id e cycle_id valorizzati) o
    "manual_cerca" (/cerca, search_id e cycle_id NULL). checked_at e'
    UTC naive, come price_snapshot.scraped_at.

    Tabella nuova creata da create_all: migrazione additive, nessuna
    tabella esistente alterata. Rollback: drop della tabella (il
    codice precedente non la conosce, nessun dato esistente perso).
    Retention 90 giorni con prune nel job giornaliero delle 03:00.
    Volume atteso ~2.500 righe/giorno, ~225k a regime.
    """
    __tablename__ = "check_event"

    id = Column(Integer, primary_key=True)
    checked_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    source = Column(String(32), nullable=False)
    operation = Column(String(16), nullable=False)
    search_id = Column(Integer, ForeignKey("monitored_search.id"),
                       nullable=True)
    cycle_id = Column(String(32), nullable=True)
    outcome = Column(String(16), nullable=False)
    kind = Column(String(64), nullable=True)
    status_code = Column(Integer, nullable=True)

    __table_args__ = (
        Index("ix_check_event_source_checked_at", "source", "checked_at"),
        Index("ix_check_event_search_checked_at", "search_id", "checked_at"),
        Index("ix_check_event_checked_at", "checked_at"),
    )


# Stati provider persistiti (PR3 salute bot, decisione Alexander
# 2026-12-31): degraded = serie negativa sotto soglia, down = guasto
# notificato, blocked = blocco noto (consenso Google), distinto dal
# guasto tecnico.
PROVIDER_STATE_OK = "ok"
PROVIDER_STATE_DEGRADED = "degraded"
PROVIDER_STATE_DOWN = "down"
PROVIDER_STATE_BLOCKED = "blocked"
PROVIDER_STATES = (
    PROVIDER_STATE_OK, PROVIDER_STATE_DEGRADED,
    PROVIDER_STATE_DOWN, PROVIDER_STATE_BLOCKED,
)


class ProviderHealth(Base):
    """Stato di salute persistito per provider (PR3 salute bot).

    Una riga per fonte (ryanair/google_flights/serpapi), valutata a
    fine ciclo dagli eventi check_event (vedi provider_health.py):
    stato ok/degraded/down/blocked, da quando, serie negativa in
    corso (cicli senza successi per Ryanair/Google, tentativi
    definitivi falliti per SerpApi), ultimo errore strutturato,
    puntatore agli eventi gia' valutati (niente doppi conteggi) e
    notifica in attesa di invio Telegram (un invio fallito si
    ritenta al ciclo dopo senza duplicare la transizione).
    quota_warning_month/quota_exhausted_month ricordano per quale
    mese solare gli avvisi quota SerpApi sono gia' partiti.

    Tabella nuova creata da create_all: migrazione additive, nessuna
    tabella esistente alterata. Rollback: drop della tabella E
    rimozione delle righe 'health_cycles'/'quota_warning_pct' da
    alert_config (il codice precedente rifiuta le chiavi sconosciute
    e ogni valutazione alert fallirebbe). Non usare /soglie reset
    per il rollback: cancellerebbe anche le altre soglie.
    """
    __tablename__ = "provider_health"

    source = Column(String(32), primary_key=True)
    state = Column(String(16), nullable=False, default=PROVIDER_STATE_OK)
    since = Column(DateTime, nullable=True)  # UTC naive, come check_event
    consecutive_failures = Column(Integer, nullable=False, default=0)
    streak_started_at = Column(DateTime, nullable=True)  # UTC naive
    last_kind = Column(String(64), nullable=True)
    last_status_code = Column(Integer, nullable=True)
    last_evaluated_event_id = Column(Integer, nullable=False, default=0)
    last_alert_at = Column(DateTime, nullable=True)  # UTC naive
    pending_notification = Column(Text, nullable=True)
    quota_warning_month = Column(String(7), nullable=True)
    quota_exhausted_month = Column(String(7), nullable=True)
    updated_at = Column(DateTime, default=datetime.utcnow,
                        onupdate=datetime.utcnow)
