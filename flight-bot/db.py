from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker

from config import DATABASE_URL
from models import Base

engine = create_engine(DATABASE_URL, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def init_db():
    """Crea le tabelle se non esistono già. Da chiamare una volta al primo avvio.

    Migrazione additive approvata da Alexander (2026-12-18, in linea con
    l'eccezione SerpApi): la colonna alert_sent.alert_type viene aggiunta
    in modo idempotente se la tabella esiste gia' senza. Nessuna tabella o
    colonna esistente viene alterata o rimossa; rollback = drop della
    colonna. Compatibile PostgreSQL e SQLite.
    """
    Base.metadata.create_all(engine)
    _ensure_alert_type_column(engine)


def _ensure_alert_type_column(bind):
    inspector = inspect(bind)
    if "alert_sent" not in inspector.get_table_names():
        return
    columns = {c["name"] for c in inspector.get_columns("alert_sent")}
    if "alert_type" in columns:
        return
    if bind.dialect.name == "postgresql":
        statement = (
            "ALTER TABLE alert_sent "
            "ADD COLUMN IF NOT EXISTS alert_type VARCHAR(16)"
        )
    else:
        statement = "ALTER TABLE alert_sent ADD COLUMN alert_type VARCHAR(16)"
    with bind.begin() as connection:
        connection.execute(text(statement))
