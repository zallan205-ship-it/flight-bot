"""
Soglie alert configurabili da Telegram (Fase 3, specifica Alexander
2026-12-19).

Default approvati da Alexander: calo 5%, rincaro 5%, calo forte
cross-source 20%, prezzo obiettivo 50 euro. Deduplicazione alert
(2026-12-30): ripetizione 2% (isteresi sul livello gia' notificato,
0 = gate disattivato). Salute provider (2026-12-31, PR3): alert
guasto dopo 2 cicli consecutivi senza successi (1-10) e avviso
quota SerpApi all'80% del tetto mensile interno (50-100%).
Le modifiche da /soglie sono persistenti su DB (tabella
`alert_config`, una riga per chiave modificata; le chiavi senza
riga usano i default qui sotto). Il reset cancella tutte le righe.
Rollback PR3: rimuovere le righe health_cycles/quota_warning_pct
da alert_config prima di tornare al codice precedente, che rifiuta
le chiavi sconosciute.

Questo modulo non importa config.py (niente variabili d'ambiente):
default e validazione sono puri e testabili senza rete.
"""
import math
from dataclasses import dataclass, replace

from models import AlertConfig

# Chiavi persistite e loro etichette per il comando /soglie.
KEY_DROP_PCT = "drop_pct"
KEY_RISE_PCT = "rise_pct"
KEY_CROSS_SOURCE_PCT = "cross_source_pct"
KEY_REPEAT_PCT = "repeat_pct"
KEY_TARGET_PRICE_EUR = "target_price_eur"
KEY_HEALTH_CYCLES = "health_cycles"
KEY_QUOTA_WARNING_PCT = "quota_warning_pct"

# Alias accettati da /soglie -> chiave canonica.
KEY_ALIASES = {
    "calo": KEY_DROP_PCT,
    "ribasso": KEY_DROP_PCT,
    "rincaro": KEY_RISE_PCT,
    "cross": KEY_CROSS_SOURCE_PCT,
    "cross-source": KEY_CROSS_SOURCE_PCT,
    "crosssource": KEY_CROSS_SOURCE_PCT,
    "forte": KEY_CROSS_SOURCE_PCT,
    "ripetizione": KEY_REPEAT_PCT,
    "dedup": KEY_REPEAT_PCT,
    "isteresi": KEY_REPEAT_PCT,
    "obiettivo": KEY_TARGET_PRICE_EUR,
    "target": KEY_TARGET_PRICE_EUR,
    "prezzo": KEY_TARGET_PRICE_EUR,
    "salute": KEY_HEALTH_CYCLES,
    "cicli": KEY_HEALTH_CYCLES,
    "guasto": KEY_HEALTH_CYCLES,
    "quota": KEY_QUOTA_WARNING_PCT,
    "quota-serpapi": KEY_QUOTA_WARNING_PCT,
    "avviso-quota": KEY_QUOTA_WARNING_PCT,
}

LABELS = {
    KEY_DROP_PCT: "Calo",
    KEY_RISE_PCT: "Rincaro (solo manuali/promossi)",
    KEY_CROSS_SOURCE_PCT: "Calo forte cross-source",
    KEY_REPEAT_PCT: "Ripetizione (isteresi deduplicazione, 0 = spenta)",
    KEY_TARGET_PRICE_EUR: "Prezzo obiettivo",
    KEY_HEALTH_CYCLES: "Cicli senza successi prima dell'alert guasto provider",
    KEY_QUOTA_WARNING_PCT: "Avviso quota SerpApi mensile",
}

# Intervalli validi. Le soglie percentuali includono 0 (qualsiasi
# variazione nella direzione giusta genera l'alert) e arrivano al 100%;
# il prezzo obiettivo deve invece essere strettamente positivo.
# Salute provider: cicli interi 1-10, avviso quota 50-100% (sotto il
# 50% avviserebbe troppo presto, sopra il 100% non avviserebbe mai).
_RANGES = {
    KEY_DROP_PCT: (0.0, 100.0, "%"),
    KEY_RISE_PCT: (0.0, 100.0, "%"),
    KEY_CROSS_SOURCE_PCT: (0.0, 100.0, "%"),
    KEY_REPEAT_PCT: (0.0, 100.0, "%"),
    KEY_TARGET_PRICE_EUR: (0.0, 100000.0, "€"),
    KEY_HEALTH_CYCLES: (1.0, 10.0, " cicli"),
    KEY_QUOTA_WARNING_PCT: (50.0, 100.0, "%"),
}


@dataclass(frozen=True)
class Thresholds:
    """Soglie alert effettive."""

    drop_pct: float = 5.0
    rise_pct: float = 5.0
    cross_source_pct: float = 20.0
    repeat_pct: float = 2.0
    target_price_eur: float = 50.0
    health_cycles: int = 2
    quota_warning_pct: float = 80.0

    def value_for(self, key: str) -> float:
        return getattr(self, key)

    def with_value(self, key: str, value: float) -> "Thresholds":
        return replace(self, **{key: value})


DEFAULT_THRESHOLDS = Thresholds()


def validate_value(key: str, value: float) -> None:
    """Solleva ValueError (messaggio in italiano) se il valore non e' valido."""
    if key not in _RANGES:
        raise ValueError(f"Soglia non valida: '{key}'.")
    if not isinstance(value, (int, float)) or isinstance(value, bool) \
            or not math.isfinite(value):
        raise ValueError(f"{LABELS[key]}: valore non valido.")
    low, high, unit = _RANGES[key]
    # Solo il prezzo obiettivo esclude lo zero; le percentuali lo includono.
    below_low = value <= low if key == KEY_TARGET_PRICE_EUR else value < low
    if below_low or value > high:
        bound = "maggiore di" if key == KEY_TARGET_PRICE_EUR else "almeno"
        raise ValueError(
            f"{LABELS[key]}: deve essere {bound} {low:g}{unit} "
            f"e al massimo {high:g}{unit}.")
    if key == KEY_HEALTH_CYCLES and float(value) != int(value):
        raise ValueError(
            f"{LABELS[key]}: deve essere un numero intero di cicli "
            f"(da {low:g} a {high:g}).")


def validate_thresholds(thresholds: Thresholds) -> None:
    for key in _RANGES:
        validate_value(key, thresholds.value_for(key))


def parse_value(token: str) -> float:
    """Parsa un numero da comando Telegram (virgola decimale ammessa).

    Accetta suffissi % ed euro: "5", "5%", "7,5", "50€", "50eur".
    Solleva ValueError con messaggio in italiano.
    """
    text = token.strip().lower()
    for suffix in ("%", "€", "eur", "euro"):
        if text.endswith(suffix):
            text = text[: -len(suffix)].strip()
            break
    try:
        value = float(text.replace(",", "."))
    except ValueError:
        raise ValueError(f"Valore non valido: '{token}'. Esempi: 5, 7,5%, 50€.")
    if not math.isfinite(value):
        raise ValueError(f"Valore non valido: '{token}'.")
    return value


def load_thresholds(session) -> Thresholds:
    """Soglie effettive: default sovrascritti dalle righe su DB.

    Una riga con chiave sconosciuta o valore fuori intervallo e' un
    errore di configurazione esplicito (ValueError), mai ignorata in
    silenzio: gli alert devono usare soglie note.
    """
    thresholds = DEFAULT_THRESHOLDS
    for row in session.query(AlertConfig).all():
        if row.key not in _RANGES:
            raise ValueError(
                f"Configurazione soglie non valida su DB: chiave '{row.key}'.")
        validate_value(row.key, row.value)
        value = (int(row.value) if row.key == KEY_HEALTH_CYCLES
                 else float(row.value))
        thresholds = thresholds.with_value(row.key, value)
    return thresholds


def save_threshold(session, thresholds: Thresholds, key: str,
                   value: float) -> Thresholds:
    """Salva una soglia (senza commit: lo fa il chiamante)."""
    validate_value(key, value)
    stored = int(value) if key == KEY_HEALTH_CYCLES else value
    row = session.query(AlertConfig).filter_by(key=key).first()
    if row is None:
        session.add(AlertConfig(key=key, value=stored))
    else:
        row.value = stored
    session.flush()
    return thresholds.with_value(key, stored)


def reset_thresholds(session) -> Thresholds:
    """Cancella le righe salvate (senza commit: lo fa il chiamante)."""
    session.query(AlertConfig).delete()
    session.flush()
    return DEFAULT_THRESHOLDS


def _format_value(key: str, value: float) -> str:
    unit = _RANGES[key][2]
    return f"{value:g}{unit}"


def format_thresholds(thresholds: Thresholds) -> str:
    lines = ["🎯 Soglie alert attuali:"]
    for key in (KEY_DROP_PCT, KEY_RISE_PCT, KEY_CROSS_SOURCE_PCT,
                KEY_REPEAT_PCT, KEY_TARGET_PRICE_EUR,
                KEY_HEALTH_CYCLES, KEY_QUOTA_WARNING_PCT):
        suffix = ""
        if thresholds.value_for(key) != DEFAULT_THRESHOLDS.value_for(key):
            suffix = (f" (default "
                      f"{_format_value(key, DEFAULT_THRESHOLDS.value_for(key))})")
        lines.append(
            f"- {LABELS[key]}: {_format_value(key, thresholds.value_for(key))}"
            f"{suffix}")
    return "\n".join(lines)
