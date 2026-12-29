"""Database engine, session factory and schema bootstrap."""
from __future__ import annotations

from collections.abc import Iterator

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .config import settings


class Base(DeclarativeBase):
    """Declarative base shared by every model."""


def _make_engine():
    url = settings.database_url
    kwargs: dict = {"echo": settings.db_echo, "pool_pre_ping": True, "future": True}
    if url.startswith("sqlite"):
        # FastAPI runs sync endpoints in a threadpool; SQLite needs this relaxed.
        kwargs["connect_args"] = {"check_same_thread": False}
        kwargs.pop("pool_pre_ping")
    return create_engine(url, **kwargs)


engine = _make_engine()
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, class_=Session)


if engine.dialect.name == "sqlite":

    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_conn, _record):  # pragma: no cover - driver hook
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA journal_mode=WAL")
        cur.close()


def get_db() -> Iterator[Session]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _sql_default(column) -> str | None:
    """A SQL literal for the column's default, when one can be stated safely."""
    server_default = getattr(column, "server_default", None)
    if server_default is not None and getattr(server_default, "arg", None) is not None:
        return str(server_default.arg)
    default = getattr(column, "default", None)
    arg = getattr(default, "arg", None)
    if callable(arg) or arg is None:
        return None
    if isinstance(arg, bool):
        return "1" if arg else "0"
    if isinstance(arg, (int, float)):
        return str(arg)
    if isinstance(arg, str):
        return "'" + arg.replace("'", "''") + "'"
    return None

def _columns_on(conn, table_name: str, dialect_name: str) -> set[str]:
    """Column names as this exact connection sees them.

    Asking the inspector instead means the check and the ALTER can land on
    different pooled connections, which under SQLite's WAL mode lets the two
    disagree — the visible symptom is "duplicate column name" on a column the
    check just reported missing.
    """
    if dialect_name == "sqlite":
        rows = conn.execute(text(f'PRAGMA table_info("{table_name}")')).all()
        return {row[1] for row in rows}
    rows = conn.execute(
        text("SELECT column_name FROM information_schema.columns WHERE table_name = :t"),
        {"t": table_name},
    ).all()
    return {row[0] for row in rows}


def sync_schema(target=None) -> list[str]:
    """Add columns that exist in the models but not yet in the database.

    `create_all` only creates missing *tables*; it never alters an existing one, so
    without this a new column leaves every deployed database intact-but-broken and
    the app fails at query time. This is a stopgap for additive changes only —
    drops, type changes and backfills still need a real migration tool.

    A NOT NULL column is added only when the model gives it a scalar default, which
    is emitted as a SQL DEFAULT so existing rows get a value. Anything else is
    skipped and logged rather than guessed at.
    """
    from sqlalchemy import inspect

    from . import models  # noqa: F401  (register mappers)

    eng = target if target is not None else engine
    added: list[str] = []
    skipped: list[str] = []
    existing_tables = set(inspect(eng).get_table_names())

    with eng.begin() as conn:
        for table in Base.metadata.sorted_tables:
            if table.name not in existing_tables:
                continue
            have = _columns_on(conn, table.name, eng.dialect.name)
            for column in table.columns:
                if column.name in have:
                    continue
                col_type = column.type.compile(dialect=eng.dialect)
                default_sql = _sql_default(column)
                if not column.nullable and default_sql is None:
                    skipped.append(f"{table.name}.{column.name}")
                    continue
                ddl = f'ALTER TABLE "{table.name}" ADD COLUMN "{column.name}" {col_type}'
                if default_sql is not None:
                    ddl += f" DEFAULT {default_sql}"
                try:
                    conn.execute(text(ddl))
                except Exception as exc:  # noqa: BLE001 - another worker may have won the race
                    if "duplicate column" in str(exc).lower():
                        continue
                    raise
                added.append(f"{table.name}.{column.name}")
    if skipped:
        import logging

        logging.getLogger("patchforge").warning(
            "schema: cannot add NOT NULL columns without a default: %s", ", ".join(skipped)
        )
    return added


def init_db() -> None:
    from . import models  # noqa: F401  (register mappers)

    Base.metadata.create_all(bind=engine)
    added = sync_schema()
    if added:
        import logging

        logging.getLogger("patchforge").info("schema: added %s", ", ".join(added))
