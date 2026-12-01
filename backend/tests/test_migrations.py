from pathlib import Path
import tempfile
from unittest import TestCase

from alembic import command
from sqlalchemy import create_engine, inspect

from app.core.contact_center.initialize import alembic_config, missing_schema, run_migrations
from app.database import Base


class MigrationTest(TestCase):
    def test_alembic_upgrade_creates_full_schema_on_fresh_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "fresh.sqlite3")
            run_migrations(db_path)

            engine = create_engine(f"sqlite+pysqlite:///{db_path}")
            self.addCleanup(engine.dispose)
            inspector = inspect(engine)
            self.assertIn("alembic_version", inspector.get_table_names())
            self.assertEqual(missing_schema(inspector), [])

    def test_alembic_downgrade_and_reupgrade_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "roundtrip.sqlite3")
            cfg = alembic_config(db_path)
            command.upgrade(cfg, "head")
            command.downgrade(cfg, "base")

            engine = create_engine(f"sqlite+pysqlite:///{db_path}")
            self.addCleanup(engine.dispose)
            self.assertEqual(
                [name for name in inspect(engine).get_table_names() if name != "alembic_version"],
                [],
            )

            command.upgrade(cfg, "head")
            self.assertEqual(missing_schema(inspect(engine)), [])
