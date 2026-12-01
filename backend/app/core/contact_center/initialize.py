import argparse
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import URL, inspect
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.auth import models as _auth_models  # noqa: F401
from app.core import crm_models as _crm_models  # noqa: F401
from app.core import operations_models as _operations_models  # noqa: F401
from app.core.contact_center.models import DepartmentRecord
from app.core.contact_center.schemas import SPECIALIZATION_DEPARTMENTS
from app.core.schemas import Specialization
from app.database import DATABASE_PATH, Base, enable_wal, engine


ALEMBIC_INI_PATH = Path(__file__).resolve().parents[3] / "alembic.ini"

MVP_DEPARTMENTS = {
    "technical_support": "Техническая поддержка",
    "billing": "Платежи и расчёты",
    "connection": "Новые подключения",
}


SPECIALIZATION_QUEUES = {
    SPECIALIZATION_DEPARTMENTS[Specialization.SALES]: "SALES · Продажи",
    SPECIALIZATION_DEPARTMENTS[Specialization.L1]: "L1 · Первая линия поддержки",
    SPECIALIZATION_DEPARTMENTS[Specialization.L2]: "L2 · Вторая линия поддержки",
}


LEGACY_COLUMNS = {
    "calls": {
        "caller_phone_digest": "VARCHAR",
        "asterisk_managed": "BOOLEAN NOT NULL DEFAULT 0",
    },
    "cc_workforce": {
        "notifications_enabled": "BOOLEAN NOT NULL DEFAULT 1",
        "sound_enabled": "BOOLEAN NOT NULL DEFAULT 1",
        "retry_available_at": "DATETIME",
    },
    "cc_live_queue": {
        "target_employee_id": "VARCHAR REFERENCES employees (id)",
        "waiting_ended_at": "DATETIME",
    },
}


def alembic_config(database_path: str | None = None) -> Config:
    cfg = Config(str(ALEMBIC_INI_PATH))
    target_path = database_path or DATABASE_PATH
    cfg.set_main_option(
        "sqlalchemy.url",
        URL.create("sqlite+pysqlite", database=target_path).render_as_string(hide_password=False),
    )
    return cfg


def missing_schema(inspector) -> list[str]:
    names = set(inspector.get_table_names())
    missing = []
    for table in Base.metadata.sorted_tables:
        if table.name not in names:
            missing.append(table.name)
            continue
        columns = {column["name"] for column in inspector.get_columns(table.name)}
        missing.extend(f"{table.name}.{column.name}" for column in table.columns if column.name not in columns)
        indexes = {index["name"] for index in inspector.get_indexes(table.name)}
        missing.extend(f"{table.name}.{index.name}" for index in table.indexes if index.name not in indexes)
    return sorted(missing)


def migration_status() -> dict[str, str | bool | None]:
    cfg = alembic_config()
    heads = ScriptDirectory.from_config(cfg).get_heads()
    expected_head = heads[0] if heads else None
    with engine.connect() as connection:
        current = MigrationContext.configure(connection).get_current_revision()
    return {
        "current": current,
        "head": expected_head,
        "up_to_date": current is not None and current == expected_head,
    }


def require_schema() -> None:
    missing = missing_schema(inspect(engine))
    if missing:
        raise RuntimeError(
            "Схема IRIS требует миграции: " + ", ".join(missing)
            + ". Запустите alembic -c backend/alembic.ini upgrade head или python -m app.core.contact_center.initialize."
        )


def add_default_departments(db: Session, *, specializations_only: bool = False) -> None:
    departments = SPECIALIZATION_QUEUES if specializations_only else {**MVP_DEPARTMENTS, **SPECIALIZATION_QUEUES}
    db.execute(insert(DepartmentRecord).values([
        {"code": code, "name": name} for code, name in departments.items()
    ]).on_conflict_do_nothing(index_elements=[DepartmentRecord.code]))


def _apply_legacy_columns_if_needed() -> bool:
    """Upgrade pre-Alembic databases in-place so they can be stamped at head."""
    with engine.begin() as connection:
        inspector = inspect(connection)
        names = set(inspector.get_table_names())
        if not names or "alembic_version" in names:
            return False
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        for table, additions in LEGACY_COLUMNS.items():
            if table not in names:
                continue
            columns = {column["name"] for column in inspector.get_columns(table)}
            for column, definition in additions.items():
                if column not in columns:
                    connection.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        Base.metadata.create_all(connection)
        for table in Base.metadata.sorted_tables:
            for index in table.indexes:
                index.create(connection, checkfirst=True)
        return True


def run_migrations(database_path: str | None = None) -> None:
    target_path = database_path or DATABASE_PATH
    if target_path != ":memory:":
        Path(target_path).parent.mkdir(parents=True, exist_ok=True)
    cfg = alembic_config(target_path)
    if target_path == ":memory:":
        with engine.begin() as connection:
            cfg.attributes["connection"] = connection
            command.upgrade(cfg, "head")
            with Session(bind=connection) as db:
                add_default_departments(db)
        return

    if database_path is None and _apply_legacy_columns_if_needed():
        command.stamp(cfg, "head")
    else:
        command.upgrade(cfg, "head")

    target_engine = engine
    if database_path is not None:
        from sqlalchemy import create_engine
        target_engine = create_engine(
            URL.create("sqlite+pysqlite", database=target_path),
            connect_args={"check_same_thread": False, "timeout": 5},
        )
    try:
        with target_engine.begin() as connection:
            if connection.exec_driver_sql("PRAGMA foreign_key_check").first() is not None:
                raise RuntimeError("Проверка внешних ключей SQLite обнаружила нарушения")
            with Session(bind=connection) as db:
                add_default_departments(db)
        if database_path is None:
            enable_wal()
        else:
            with target_engine.connect() as connection:
                connection.exec_driver_sql("PRAGMA journal_mode=WAL")
    finally:
        if database_path is not None:
            target_engine.dispose()


def initialize() -> None:
    run_migrations()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Применить миграции Alembic и подготовить схему IRIS в DATABASE_PATH")
    parser.parse_args()
    try:
        initialize()
    except (OSError, RuntimeError, SQLAlchemyError) as error:
        parser.exit(1, f"Не удалось подготовить базу: {error}\n")
