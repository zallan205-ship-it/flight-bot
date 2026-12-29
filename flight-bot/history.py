"""
Analisi storica dei prezzi (Fase 4).

Due livelli, entrambi basati sugli snapshot gia' salvati (nessuna nuova
tabella):

- storico della singola ricerca, stessa fonte: minimo storico e
  classificazione di convenienza del prezzo attuale rispetto a quel
  minimo. Stessa fonte per coerenza con gli alert stessa fonte: fonti
  diverse possono prezzare in modo non confrontabile. La
  classificazione richiede almeno MIN_HISTORY_SAMPLES rilevazioni
  precedenti; sotto quella soglia lo storico e' dichiarato
  insufficiente invece di produrre un giudizio inaffidabile.
- statistiche aggregate per rotta e fonte (comando /statistiche):
  rilevazioni, minimo, media e mesi di partenza piu' economici/cari
  (per prezzo medio del mese, con il numero di rilevazioni a fianco:
  un mese con una sola rilevazione non viene spacciato per tendenza).

Fasce di convenienza (distanza dal minimo storico della ricerca):
  entro +10%  -> conveniente (incluso un nuovo minimo)
  +10%..+25%  -> normale
  oltre +25%  -> caro
"""
from collections import defaultdict
from dataclasses import dataclass
from enum import Enum

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from models import MonitoredSearch, PriceSnapshot

MIN_HISTORY_SAMPLES = 5
CONVENIENT_MAX_PCT = 10.0
NORMAL_MAX_PCT = 25.0

# Tolleranza per i confini inclusivi in virgola mobile (+10% esatto).
_EPSILON = 1e-9

MONTH_NAMES_IT = (
    "gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno",
    "luglio", "agosto", "settembre", "ottobre", "novembre", "dicembre",
)


class Convenience(Enum):
    INSUFFICIENT = "insufficiente"
    CONVENIENT = "conveniente"
    NORMAL = "normale"
    EXPENSIVE = "caro"


@dataclass
class SearchHistory:
    sample_count: int
    min_price: float | None = None
    distance_pct: float | None = None  # (prezzo - minimo) / minimo * 100
    convenience: Convenience = Convenience.INSUFFICIENT

    @property
    def is_new_low(self) -> bool:
        return self.distance_pct is not None and self.distance_pct < 0


def classify(price: float, min_price: float) -> tuple[float, Convenience]:
    """Distanza % dal minimo e fascia di convenienza (confini inclusi)."""
    distance_pct = (price - min_price) / min_price * 100
    if distance_pct <= CONVENIENT_MAX_PCT + _EPSILON:
        return distance_pct, Convenience.CONVENIENT
    if distance_pct <= NORMAL_MAX_PCT + _EPSILON:
        return distance_pct, Convenience.NORMAL
    return distance_pct, Convenience.EXPENSIVE


def search_history(session: Session, search: MonitoredSearch,
                   snapshot: PriceSnapshot) -> SearchHistory:
    """
    Storico della ricerca dalla stessa fonte dello snapshot, solo
    rilevazioni precedenti (una scrittura concorrente successiva non
    deve entrare nel minimo). Lo snapshot stesso e' escluso: se e' un
    nuovo minimo, la distanza negativa lo dichiara.
    """
    query = select(PriceSnapshot.price_eur).where(
            PriceSnapshot.search_id == search.id,
            PriceSnapshot.source == snapshot.source,
            PriceSnapshot.price_eur > 0,
            or_(
                PriceSnapshot.scraped_at < snapshot.scraped_at,
                and_(
                    PriceSnapshot.scraped_at == snapshot.scraped_at,
                    PriceSnapshot.id < snapshot.id,
                ),
            ),
        )
    # Era di baseline corrente: dopo un cambio date (/modifica) il
    # minimo delle vecchie date non classifica il prezzo nuovo. Le
    # statistiche complessive (route_statistics) restano su tutto lo
    # storico conservato.
    baseline_reset_at = getattr(search, "alert_baseline_reset_at", None)
    if baseline_reset_at is not None:
        query = query.where(PriceSnapshot.scraped_at > baseline_reset_at)
    prices = session.execute(query).scalars().all()

    if len(prices) < MIN_HISTORY_SAMPLES:
        return SearchHistory(sample_count=len(prices))

    min_price = min(prices)
    distance_pct, convenience = classify(snapshot.price_eur, min_price)
    return SearchHistory(
        sample_count=len(prices),
        min_price=min_price,
        distance_pct=distance_pct,
        convenience=convenience,
    )


@dataclass
class MonthStat:
    year: int
    month: int
    sample_count: int
    avg_price: float
    min_price: float

    @property
    def label(self) -> str:
        return f"{MONTH_NAMES_IT[self.month - 1]} {self.year}"


@dataclass
class RouteStats:
    origin: str
    destination: str
    source: str
    sample_count: int
    min_price: float | None = None
    avg_price: float | None = None
    cheapest_month: MonthStat | None = None
    priciest_month: MonthStat | None = None

    @property
    def sufficient(self) -> bool:
        return self.sample_count >= MIN_HISTORY_SAMPLES


def route_statistics(session: Session, origin: str | None = None,
                     destination: str | None = None,
                     search_id: int | None = None) -> list[RouteStats]:
    """
    Statistiche per rotta+fonte dagli snapshot salvati.

    Senza filtri: tutte le rotte con almeno una rilevazione. Con
    origin/destination: solo quella rotta. Con search_id: solo quella
    ricerca (per /statistiche CHIAVE), sempre separate per fonte.
    I mesi sono i mesi di partenza dei voli monitorati; il confronto
    tra mesi usa il prezzo medio, mai il singolo minimo, e riporta le
    rilevazioni di ciascun mese.
    """
    query = (
        select(
            MonitoredSearch.origin,
            MonitoredSearch.destination,
            PriceSnapshot.source,
            # Data di partenza originale dello snapshot: dopo un
            # /modifica che sposta le date, i prezzi vecchi restano
            # nel loro mese, non in quello nuovo (Major PR #21).
            func.coalesce(PriceSnapshot.search_departure_date,
                          MonitoredSearch.departure_date),
            PriceSnapshot.price_eur,
        )
        .join(MonitoredSearch, PriceSnapshot.search_id == MonitoredSearch.id)
        .where(PriceSnapshot.price_eur > 0)
    )
    if origin is not None:
        query = query.where(MonitoredSearch.origin == origin)
    if destination is not None:
        query = query.where(MonitoredSearch.destination == destination)
    if search_id is not None:
        query = query.where(PriceSnapshot.search_id == search_id)

    grouped: dict[tuple[str, str, str], list[tuple]] = defaultdict(list)
    for orig, dest, source, departure, price in session.execute(query):
        grouped[(orig, dest, source)].append((departure, price))

    stats = []
    for (orig, dest, source), rows in sorted(grouped.items()):
        prices = [price for _, price in rows]
        by_month: dict[tuple[int, int], list[float]] = defaultdict(list)
        for departure, price in rows:
            by_month[(departure.year, departure.month)].append(price)
        months = [
            MonthStat(year=year, month=month, sample_count=len(month_prices),
                      avg_price=sum(month_prices) / len(month_prices),
                      min_price=min(month_prices))
            for (year, month), month_prices in sorted(by_month.items())
        ]
        stats.append(RouteStats(
            origin=orig,
            destination=dest,
            source=source,
            sample_count=len(prices),
            min_price=min(prices),
            avg_price=sum(prices) / len(prices),
            cheapest_month=min(months, key=lambda m: m.avg_price),
            priciest_month=max(months, key=lambda m: m.avg_price),
        ))
    return stats
