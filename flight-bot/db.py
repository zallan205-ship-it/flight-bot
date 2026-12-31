from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker

from config import DATABASE_URL
from models import Base

engine = create_engine(DATABASE_URL, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)

# Colonne aggiunte dopo la prima creazione delle tabelle, in modo
# idempotente (migrazione additive approvata da Alexander: eccezione
# SerpApi 2026-12-18, alert_type 2026-12-18, fasce a minuto delle
# tratte automatiche 2026-12-19, baseline alert 2026-12-29). Nessuna tabella o colonna esistente
# viene alterata o rimossa; rollback = drop delle colonne/tabella nuove.
# Compatibile PostgreSQL e SQLite.
_ADDITIVE_COLUMNS = [
    ("alert_sent", "alert_type", "VARCHAR(16)"),
    ("monitored_search", "earliest_departure_minute", "INTEGER"),
    ("monitored_search", "latest_departure_minute", "INTEGER"),
    ("monitored_search", "earliest_return_minute", "INTEGER"),
    ("monitored_search", "latest_return_minute", "INTEGER"),
    ("monitored_search", "alert_baseline_reset_at", "TIMESTAMP"),
    ("monitored_search", "note", "VARCHAR(200)"),
    ("monitored_search", "lifecycle_revision", "INTEGER"),
    ("monitored_search", "dedup_reset_revision", "INTEGER"),
    ("monitored_search", "explicit_window_override", "BOOLEAN"),
    ("price_snapshot", "search_departure_date", "TIMESTAMP"),
    ("price_snapshot", "search_return_date", "TIMESTAMP"),
    ("price_snapshot", "search_red_period_name", "VARCHAR(64)"),
]


def init_db():
    """Crea le tabelle se non esistono già. Da chiamare una volta al primo avvio.

    Oltre a create_all (che crea anche le tabelle additive nuove,
    es. auto_route_config, check_event e provider_health), aggiunge in modo
    idempotente le colonne
    elencate in _ADDITIVE_COLUMNS se le tabelle esistono gia' senza.
    """
    Base.metadata.create_all(engine)
    _ensure_additive_columns(engine)
    _backfill_snapshot_metadata(engine)


def _backfill_snapshot_metadata(bind):
    """Riempie i metadati snapshot legacy dai valori correnti.

    Solo righe con search_departure_date NULL (precedenti alle
    colonne): gli snapshot nuovi portano sempre la data di andata,
    quindi un ritorno/periodo NULL catturato esplicitamente non
    viene mai sovrascritto a un riavvio successivo. Corretto finche'
    /modifica non ha spostato date prima dell'introduzione delle
    colonne (la funzionalita' nasce con la stessa PR). Idempotente.
    """
    inspector = inspect(bind)
    tables = set(inspector.get_table_names())
    if not {"price_snapshot", "monitored_search"} <= tables:
        return
    columns = {c["name"] for c in inspector.get_columns("price_snapshot")}
    if "search_departure_date" not in columns:
        return
    search_columns = {c["name"]
                      for c in inspector.get_columns("monitored_search")}
    if not {"departure_date", "return_date", "red_period_name"} \
            <= search_columns:
        return
    statement = (
        "UPDATE price_snapshot SET "
        "search_departure_date = (SELECT departure_date FROM "
        "monitored_search WHERE monitored_search.id = "
        "price_snapshot.search_id), "
        "search_return_date = (SELECT return_date FROM "
        "monitored_search WHERE monitored_search.id = "
        "price_snapshot.search_id), "
        "search_red_period_name = (SELECT red_period_name FROM "
        "monitored_search WHERE monitored_search.id = "
        "price_snapshot.search_id) "
        "WHERE search_departure_date IS NULL"
    )
    with bind.begin() as connection:
        connection.execute(text(statement))


def _ensure_additive_columns(bind):
    inspector = inspect(bind)
    tables = set(inspector.get_table_names())
    for table, column, column_type in _ADDITIVE_COLUMNS:
        if table not in tables:
            continue
        columns = {c["name"] for c in inspector.get_columns(table)}
        if column in columns:
            continue
        if bind.dialect.name == "postgresql":
            statement = (
                f"ALTER TABLE {table} "
                f"ADD COLUMN IF NOT EXISTS {column} {column_type}"
            )
        else:
            statement = f"ALTER TABLE {table} ADD COLUMN {column} {column_type}"
        with bind.begin() as connection:
            connection.execute(text(statement))
