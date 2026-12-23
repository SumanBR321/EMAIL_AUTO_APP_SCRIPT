"""Copy everything to a new, empty database: python -m app.copy_database

Put the new address in .env as NEW_DATABASE_URL first. The current database is only read, never changed.
Stop the app before running this, so nothing is added halfway through.
"""
import sys

from dotenv import dotenv_values
from sqlalchemy import create_engine, func, insert, select, text
from sqlalchemy.engine import Engine, make_url

from app import database
from app.database import Base


def count_rows(engine: Engine) -> dict:
    with engine.connect() as conn:
        return {t.name: conn.execute(select(func.count()).select_from(t)).scalar() for t in Base.metadata.sorted_tables}


def copy_all(source: Engine, target: Engine) -> dict:
    """Copy every table in one transaction, so a failure leaves the new database empty."""
    Base.metadata.create_all(target)
    if any(count_rows(target).values()):
        raise RuntimeError("The new database already has data in it, so nothing was copied.")
    schema = (target.get_execution_options().get("schema_translate_map") or {}).get(None) or "public"
    if target.dialect.name == "postgresql":
        # Close the tables to Supabase's public API before any data goes in.
        with target.begin() as new:
            for table in Base.metadata.sorted_tables:
                new.execute(text(f'ALTER TABLE "{schema}".{table.name} ENABLE ROW LEVEL SECURITY'))
    with source.connect() as old, target.begin() as new:
        for table in Base.metadata.sorted_tables:
            for rows in old.execution_options(yield_per=1000).execute(select(table)).mappings().partitions():
                new.execute(insert(table), [dict(row) for row in rows])
            key = list(table.primary_key)[0]
            if target.dialect.name == "postgresql" and key.autoincrement is True:
                # Rows were copied with their ids, so tell Postgres where to carry on counting.
                last = new.execute(select(func.max(key))).scalar()
                if last:
                    new.execute(text("SELECT setval(pg_get_serial_sequence(:t, :c), :n)"), {"t": f"{schema}.{table.name}", "c": key.name, "n": last})
    before, after = count_rows(source), count_rows(target)
    if before != after:
        raise RuntimeError(f"The row counts don't match. Old: {before}. New: {after}.")
    return after


def main() -> None:
    address = (dotenv_values(".env").get("NEW_DATABASE_URL") or "").strip()
    if not address:
        sys.exit("Add NEW_DATABASE_URL to .env first.")
    old, new = database.engine.url, make_url(address)
    if (old.host, old.username, old.database) == (new.host, new.username, new.database):
        sys.exit("NEW_DATABASE_URL is the same database as DATABASE_URL.")
    options = {"prepare_threshold": None} if new.get_dialect().driver == "psycopg" else {}
    if new.get_backend_name() == "postgresql" and "sslmode" not in new.query:
        options["sslmode"] = "require"
    target = create_engine(new, connect_args=options)
    for table, rows in copy_all(database.engine, target).items():
        print(f"{table:22} {rows} copied")
    print("Everything matches. Now make NEW_DATABASE_URL the DATABASE_URL in .env and restart the app.")


if __name__ == "__main__":
    main()
