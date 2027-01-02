"""Tests for the Alembic schema revisions."""

import asyncio
import logging
import re
import shutil
import sqlite3
import sys
import tempfile
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from mailbrief.storage.database import Database, sqlite_url
from mailbrief.storage.migrate import migrated_database, migration_config, upgrade_database


def test_packaged_migrations_work_away_from_checkout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle = tmp_path / "bundle"
    source = Path(__file__).resolve().parents[3] / "migrations"
    shutil.copytree(source, bundle / "migrations", ignore=shutil.ignore_patterns("__pycache__"))
    monkeypatch.setattr(sys, "_MEIPASS", str(bundle), raising=False)
    profile = tmp_path / "profile" / "mailbrief.sqlite3"
    upgrade_database(profile)
    upgrade_database(profile)
    assert "ai_consents" in table_names(profile)
    assert not list(bundle.glob("*.sqlite3"))


def table_names(database_path: Path) -> set[str]:
    """Read all SQLite table names from a migrated database."""
    with closing(sqlite3.connect(database_path)) as connection:
        rows = connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    return {str(row[0]) for row in rows}


def test_initial_migration_upgrades_and_downgrades(tmp_path: Path) -> None:
    repository_root = Path(__file__).resolve().parents[3]
    database_path = tmp_path / "migrated.sqlite3"
    config = Config(str(repository_root / "alembic.ini"))
    config.set_main_option("script_location", str(repository_root / "migrations"))
    config.set_main_option("sqlalchemy.url", sqlite_url(database_path))

    command.upgrade(config, "head")

    assert {
        "accounts",
        "messages",
        "analyses",
        "digests",
        "digest_items",
        "sync_runs",
        "inbox_scan_messages",
        "alembic_version",
    }.issubset(table_names(database_path))

    command.check(config)

    command.downgrade(config, "base")

    # SQLite never drops sqlite_sequence once an AUTOINCREMENT table has existed.
    assert table_names(database_path) - {"sqlite_sequence"} <= {"alembic_version"}


def test_m2_upgrade_preserves_existing_provider_rows(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[3]
    path = tmp_path / "upgrade.sqlite3"
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "migrations"))
    config.set_main_option("sqlalchemy.url", sqlite_url(path))
    command.upgrade(config, "20260831_0001")
    with closing(sqlite3.connect(path)) as connection:
        for provider in ("gmail", "microsoft"):
            cursor = connection.execute(
                "INSERT INTO accounts(provider,provider_account_id,email_address,created_at_utc) "
                "VALUES(?,?,?,?)",
                (provider, provider, "me@example.com", "2026-09-25 00:00:00"),
            )
            connection.execute(
                "INSERT INTO messages(account_id,provider_message_id,subject,sender_address,"
                "to_recipients_json,received_at_utc,is_read,importance,has_attachments,body_preview,"
                "web_link,rank_reasons_json,synced_at_utc) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    cursor.lastrowid,
                    "kept",
                    "Subject",
                    "sender@example.com",
                    "[]",
                    "2026-09-25 00:00:00",
                    0,
                    "normal",
                    0,
                    "",
                    "https://example.com",
                    "[]",
                    "2026-09-25 00:00:00",
                ),
            )
        connection.commit()
    upgrade_database(path)
    with closing(sqlite3.connect(path)) as connection:
        rows = connection.execute(
            "SELECT accounts.provider,messages.provider_message_id,messages.is_in_inbox "
            "FROM accounts JOIN messages ON accounts.id=messages.account_id "
            "ORDER BY accounts.provider"
        ).fetchall()
    assert rows == [("gmail", "kept", 1), ("microsoft", "kept", 1)]


def _alembic_config(path: Path) -> Config:
    root = Path(__file__).resolve().parents[3]
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "migrations"))
    config.set_main_option("sqlalchemy.url", sqlite_url(path))
    return config


def _account_columns(path: Path) -> set[str]:
    with closing(sqlite3.connect(path)) as connection:
        return {str(row[1]) for row in connection.execute("PRAGMA table_info(accounts)")}


def test_account_addresses_added_to_m2_databases(tmp_path: Path) -> None:
    path = tmp_path / "m2.sqlite3"
    command.upgrade(_alembic_config(path), "20260925_0002")
    assert "account_addresses" not in _account_columns(path)

    upgrade_database(path)

    assert "account_addresses" in _account_columns(path)


def test_account_addresses_migration_tolerates_existing_column(tmp_path: Path) -> None:
    path = tmp_path / "prefilled.sqlite3"
    command.upgrade(_alembic_config(path), "20260925_0002")
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("ALTER TABLE accounts ADD COLUMN account_addresses JSON")
        connection.commit()

    upgrade_database(path)

    assert "account_addresses" in _account_columns(path)
    with closing(sqlite3.connect(path)) as connection:
        version = connection.execute("SELECT version_num FROM alembic_version").fetchone()
    assert version == (ScriptDirectory.from_config(_alembic_config(path)).get_current_head(),)


_ANALYSIS_COLUMNS = (
    "id,message_id,input_hash,provider,model,prompt_version,schema_version,category,summary,"
    "action_required,action_text,deadline_text,deadline_at_utc,confidence,evidence,analyzed_at_utc"
)


def _analyses_sql(path: Path) -> str:
    with closing(sqlite3.connect(path)) as connection:
        row = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'analyses'"
        ).fetchone()
    return str(row[0])


def test_analysis_rebuild_keeps_rows_references_constraints_and_index(tmp_path: Path) -> None:
    path = tmp_path / "m3.sqlite3"
    config = _alembic_config(path)
    command.upgrade(config, "20260925_0003")
    with closing(sqlite3.connect(path)) as connection:
        account_id = connection.execute(
            "INSERT INTO accounts(provider,provider_account_id,email_address,created_at_utc) "
            "VALUES('gmail','account-1','me@example.com','2026-09-25 00:00:00')"
        ).lastrowid
        message_id = connection.execute(
            "INSERT INTO messages(account_id,provider_message_id,subject,sender_address,"
            "to_recipients_json,received_at_utc,is_read,importance,has_attachments,body_preview,"
            "web_link,rank_reasons_json,synced_at_utc) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                account_id,
                "message-1",
                "Subject",
                "sender@example.com",
                "[]",
                "2026-09-25 00:00:00",
                0,
                "normal",
                0,
                "",
                "https://example.com",
                "[]",
                "2026-09-25 00:00:00",
            ),
        ).lastrowid
        connection.execute(
            f"INSERT INTO analyses({_ANALYSIS_COLUMNS}) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                7,
                message_id,
                "hash-1",
                "openai",
                "model-1",
                "prompt-1",
                "1",
                "action",
                "Approve the proposal.",
                1,
                "Approve it.",
                "Friday",
                "2026-09-04 21:00:00.000000",
                0.75,
                "Please approve it by Friday.",
                "2026-09-25 00:00:00.000000",
            ),
        )
        digest_id = connection.execute(
            "INSERT INTO digests(account_id,local_date,timezone_name,status,generated_at_utc) "
            "VALUES(?,'2026-09-25','America/Toronto','complete','2026-09-25 00:00:00')",
            (account_id,),
        ).lastrowid
        connection.execute(
            "INSERT INTO digest_items(digest_id,message_id,analysis_id,position,section) "
            "VALUES(?,?,7,0,'actions')",
            (digest_id, message_id),
        )
        connection.commit()
        before = connection.execute(f"SELECT {_ANALYSIS_COLUMNS} FROM analyses").fetchall()

    upgrade_database(path)

    with closing(sqlite3.connect(path)) as connection:
        after = connection.execute(f"SELECT {_ANALYSIS_COLUMNS} FROM analyses").fetchall()
        precision = connection.execute("SELECT deadline_precision FROM analyses").fetchall()
        references = connection.execute("SELECT analysis_id FROM digest_items").fetchall()
        indexes = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'analyses'"
            )
        }
    table_sql = _analyses_sql(path)
    assert after == before
    assert precision == [("none",)]
    assert references == [(7,)]
    assert "ck_analyses_confidence_range CHECK (confidence >= 0 AND confidence <= 1)" in table_sql
    assert "ck_analyses_deadline_precision_known CHECK" in table_sql
    assert "uq_analyses_cache_identity UNIQUE" in table_sql
    assert "uq_analyses_cache_key" not in table_sql
    assert "REFERENCES messages (id) ON DELETE CASCADE" in table_sql
    assert "ix_analyses_message_id" in indexes

    command.downgrade(config, "20260925_0003")
    downgraded_sql = _analyses_sql(path)
    assert "uq_analyses_cache_key UNIQUE" in downgraded_sql
    assert "deadline_precision" not in downgraded_sql

    command.upgrade(config, "head")
    assert "uq_analyses_cache_identity UNIQUE" in _analyses_sql(path)


def test_pre_upgrade_backup_includes_wal_and_survives_failed_migration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "mailbrief.sqlite3"
    with closing(sqlite3.connect(path)) as source:
        source.execute("PRAGMA journal_mode=WAL")
        source.execute("CREATE TABLE saved (value TEXT)")
        source.execute("INSERT INTO saved VALUES ('synthetic metadata')")
        source.commit()

        def fail_upgrade(config: Config, target: str) -> None:
            with closing(sqlite3.connect(path)) as connection:
                connection.execute("CREATE TABLE IF NOT EXISTS partial_upgrade (value TEXT)")
                connection.commit()
            raise RuntimeError("Migration failed")

        monkeypatch.setattr(command, "upgrade", fail_upgrade)
        with pytest.raises(RuntimeError, match="Migration failed"):
            upgrade_database(path)
        (backup,) = tmp_path.glob("*.pre-upgrade-*.sqlite3")
        with closing(sqlite3.connect(backup)) as restored:
            assert restored.execute("SELECT value FROM saved").fetchone() == ("synthetic metadata",)
            assert "partial_upgrade" not in table_names(backup)
        original = backup.read_bytes()
        with pytest.raises(RuntimeError):
            upgrade_database(path)
        assert backup.read_bytes() == original
        assert len(list(tmp_path.glob("*.pre-upgrade-*.sqlite3"))) == 2


def test_current_and_unknown_schema_do_not_create_backup(tmp_path: Path) -> None:
    path = tmp_path / "mailbrief.sqlite3"
    upgrade_database(path)
    upgrade_database(path)
    assert not list(tmp_path.glob("*.pre-upgrade-*.sqlite3"))
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("UPDATE alembic_version SET version_num='future_version'")
        connection.commit()
    before = path.read_bytes()
    from alembic.util import CommandError

    with pytest.raises(CommandError):
        upgrade_database(path)
    assert path.read_bytes() == before
    assert not list(tmp_path.glob("*.pre-upgrade-*.sqlite3"))


def test_backup_failure_prevents_upgrade(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import Mock

    path = tmp_path / "mailbrief.sqlite3"
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("CREATE TABLE saved (value TEXT)")
    upgrade = Mock()
    monkeypatch.setattr(command, "upgrade", upgrade)
    monkeypatch.setattr(tempfile, "NamedTemporaryFile", Mock(side_effect=OSError("Disk full")))
    with pytest.raises(OSError):
        upgrade_database(path)
    upgrade.assert_not_called()


def _version(path: Path) -> list[str]:
    with closing(sqlite3.connect(path)) as connection:
        rows = connection.execute("SELECT version_num FROM alembic_version").fetchall()
    return [str(row[0]) for row in rows]


@pytest.mark.parametrize(
    "revision",
    [
        "20260925_0002",  # adds columns
        "20260925_0004",  # rebuilds a table through a temporary one
        "20261104_0029",  # one of the two revisions that add the same note column
    ],
)
def test_an_upgrade_that_stops_inside_a_revision_leaves_nothing_and_can_be_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, revision: str
) -> None:
    from alembic.runtime.migration import HeadMaintainer, RevisionStep, StampStep

    from mailbrief.storage.recovery import validate_snapshot

    path = tmp_path / "mailbrief.sqlite3"
    before = tmp_path / "before.sqlite3"
    scripts = ScriptDirectory.from_config(migration_config(path))
    parent = scripts.get_revision(revision).down_revision
    assert isinstance(parent, str)
    command.upgrade(migration_config(before), parent)
    record = HeadMaintainer.update_to_step

    def stop_before_recording(maintainer: HeadMaintainer, step: RevisionStep | StampStep) -> None:
        if revision in step.to_revisions:
            raise RuntimeError("stopped")
        record(maintainer, step)

    with monkeypatch.context() as patched:
        patched.setattr(HeadMaintainer, "update_to_step", stop_before_recording)
        with pytest.raises(RuntimeError, match="stopped"):
            command.upgrade(migration_config(path), revision)
    # Every revision before it is kept; of the one that stopped, nothing is.
    assert _version(path) == [parent]
    assert _schema(path) == _schema(before)
    assert table_names(path) == table_names(before)
    upgrade_database(path)
    assert validate_snapshot(path, current_schema=True) == tuple(scripts.get_heads())


_ACTION_TABLES = {
    "actions",
    "action_suggestions",
    "action_steps",
    "action_sources",
    "suggestion_decisions",
}
_OLD_ROWS = ("accounts", "messages", "analyses", "digests", "digest_items")


def _seed_before_actions(path: Path) -> None:
    """One account, message, analysis, digest and digest item at revision 0004."""
    with closing(sqlite3.connect(path)) as connection:
        account_id = connection.execute(
            "INSERT INTO accounts(provider,provider_account_id,email_address,created_at_utc,"
            "account_addresses) VALUES('gmail','account-1','me@example.com',"
            "'2026-09-25 00:00:00','[\"me@example.com\"]')"
        ).lastrowid
        message_id = connection.execute(
            "INSERT INTO messages(account_id,provider_message_id,subject,sender_address,"
            "to_recipients_json,received_at_utc,is_read,importance,has_attachments,body_preview,"
            "web_link,rank_reasons_json,synced_at_utc) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                account_id,
                "message-1",
                "Subject",
                "sender@example.com",
                "[]",
                "2026-09-25 00:00:00",
                0,
                "normal",
                0,
                "",
                "https://example.com",
                "[]",
                "2026-09-25 00:00:00",
            ),
        ).lastrowid
        connection.execute(
            f"INSERT INTO analyses({_ANALYSIS_COLUMNS},deadline_precision,deadline_date,"
            "deadline_timezone) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                7,
                message_id,
                "hash-1",
                "groq",
                "model-1",
                "prompt-1",
                "5",
                "action",
                "Approve the proposal.",
                1,
                "Approve it.",
                "Friday",
                None,
                0.75,
                "Please approve it by Friday.",
                "2026-09-25 00:00:00.000000",
                "date",
                "2026-09-04",
                "America/Toronto",
            ),
        )
        digest_id = connection.execute(
            "INSERT INTO digests(account_id,local_date,timezone_name,status,generated_at_utc,"
            "sync_complete,shortlisted_count,analyzed_count,reused_count,failed_count,"
            "skipped_count) VALUES(?,'2026-09-25','America/Toronto','complete',"
            "'2026-09-25 00:00:00',1,1,1,0,0,0)",
            (account_id,),
        ).lastrowid
        connection.execute(
            "INSERT INTO digest_items(digest_id,message_id,analysis_id,position,section) "
            "VALUES(?,?,7,0,'actions')",
            (digest_id, message_id),
        )
        connection.commit()


def _rows(path: Path, tables: Sequence[str]) -> dict[str, list[tuple[object, ...]]]:
    with closing(sqlite3.connect(path)) as connection:
        return {
            table: connection.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
            for table in tables
        }


def _earlier_columns(
    rows: dict[str, list[tuple[object, ...]]], earlier: dict[str, list[tuple[object, ...]]]
) -> dict[str, list[tuple[object, ...]]]:
    """``rows`` cut to the columns ``earlier`` had: later revisions append columns."""
    widths = {table: len(found[0]) for table, found in earlier.items() if found}
    return {
        table: [row[: widths.get(table, len(row))] for row in found]
        for table, found in rows.items()
    }


def _foreign_keys(path: Path, table: str) -> set[tuple[str, str, str, str]]:
    """(target table, column, target column, on_delete) for each foreign key."""
    with closing(sqlite3.connect(path)) as connection:
        return {
            (str(row[2]), str(row[3]), str(row[4]), str(row[6]))
            for row in connection.execute(f"PRAGMA foreign_key_list('{table}')")
        }


def _use_action_tables(path: Path) -> None:
    """Insert one row into each action table, relying on the server defaults."""
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        action_id = connection.execute(
            "INSERT INTO actions(public_id,title,ownership,status,created_at_utc,updated_at_utc) "
            "VALUES('0c5e2c1d-6b8e-4f55-9d0e-2a7f3b9c1e44','Approve it','mine','open',"
            "'2026-09-27 00:00:00','2026-09-27 00:00:00')"
        ).lastrowid
        connection.execute(
            "INSERT INTO action_suggestions(analysis_id,position,title,ownership,steps_json,"
            "fingerprint) VALUES(7,0,'Approve it','mine','[]',?)",
            ("a" * 64,),
        )
        connection.execute(
            "INSERT INTO action_steps(action_id,position,text) VALUES(?,0,'Read it')",
            (action_id,),
        )
        connection.execute(
            "INSERT INTO action_sources(action_id,message_id,provider_message_id,subject,"
            "sender_address,web_link,received_at_utc) VALUES(?,1,'message-1','Subject',"
            "'sender@example.com','https://example.com','2026-09-25 00:00:00')",
            (action_id,),
        )
        connection.execute(
            "INSERT INTO suggestion_decisions(message_id,fingerprint,decision,action_id,"
            "decided_at_utc) VALUES(1,?,'accepted',?,'2026-09-27 00:00:00')",
            ("a" * 64, action_id),
        )
        defaults = connection.execute(
            "SELECT actions.deadline_precision,actions.notes,actions.revision,action_steps.done "
            "FROM actions JOIN action_steps ON action_steps.action_id=actions.id"
        ).fetchone()
        for rejected in (
            "UPDATE actions SET status='archived'",
            "UPDATE actions SET revision=0",
            "UPDATE action_suggestions SET ownership='theirs'",
            "UPDATE suggestion_decisions SET decision='maybe'",
        ):
            with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
                connection.execute(rejected)
        connection.commit()
    assert defaults == ("none", "", 1, 0)


def test_action_tables_upgrade_and_downgrade_keep_existing_rows(tmp_path: Path) -> None:
    path = tmp_path / "m4.sqlite3"
    config = _alembic_config(path)
    command.upgrade(config, "20260925_0004")
    _seed_before_actions(path)
    before = _rows(path, _OLD_ROWS)

    command.upgrade(config, "20260927_0005")

    assert table_names(path) >= _ACTION_TABLES
    assert _rows(path, _OLD_ROWS) == before
    assert _foreign_keys(path, "actions") == set()
    assert _foreign_keys(path, "action_suggestions") == {
        ("analyses", "analysis_id", "id", "CASCADE")
    }
    assert _foreign_keys(path, "action_steps") == {("actions", "action_id", "id", "CASCADE")}
    assert _foreign_keys(path, "action_sources") == {
        ("actions", "action_id", "id", "CASCADE"),
        ("messages", "message_id", "id", "SET NULL"),
    }
    assert _foreign_keys(path, "suggestion_decisions") == {
        ("messages", "message_id", "id", "CASCADE"),
        ("actions", "action_id", "id", "SET NULL"),
    }
    _use_action_tables(path)

    command.downgrade(config, "20260925_0004")

    assert not _ACTION_TABLES & table_names(path)
    assert _rows(path, _OLD_ROWS) == before


def _schema(path: Path) -> dict[str, dict[str, object]]:
    """Each table's columns, keys, indexes, CHECK and constraint names, and AUTOINCREMENT."""
    shape: dict[str, dict[str, object]] = {}
    with closing(sqlite3.connect(path)) as connection:
        tables = [
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name NOT LIKE 'sqlite_%' AND name != 'alembic_version'"
            )
        ]
        for table in tables:
            unique: set[frozenset[str]] = set()
            indexes: set[tuple[str, tuple[str, ...]]] = set()
            for index in connection.execute(f"PRAGMA index_list('{table}')").fetchall():
                columns = tuple(
                    str(row[2]) for row in connection.execute(f"PRAGMA index_info('{index[1]}')")
                )
                if index[3] == "u":
                    unique.add(frozenset(columns))
                elif index[3] == "c":
                    indexes.add((str(index[1]), columns))
            (sql,) = connection.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
            ).fetchone()
            shape[table] = {
                # Name, type, NOT NULL, server default and primary key position.
                "columns": {
                    tuple(row[1:]) for row in connection.execute(f"PRAGMA table_info('{table}')")
                },
                "foreign_keys": _foreign_keys(path, table),
                "unique": unique,
                "indexes": indexes,
                "checks": set(re.findall(r"CONSTRAINT (ck_\w+) CHECK", str(sql))),
                "constraints": set(re.findall(r"CONSTRAINT (\w+)", str(sql))),
                "autoincrement": "AUTOINCREMENT" in str(sql),
            }
    return shape


async def _create_schema(path: Path) -> None:
    database = Database.from_path(path)
    try:
        await database.create_schema_for_tests()
    finally:
        await database.dispose()


def test_head_schema_matches_the_orm(tmp_path: Path) -> None:
    migrated = tmp_path / "migrated.sqlite3"
    created = tmp_path / "created.sqlite3"
    command.upgrade(_alembic_config(migrated), "head")
    asyncio.run(_create_schema(created))

    migrated_schema, created_schema = _schema(migrated), _schema(created)

    assert set(migrated_schema) >= _ACTION_TABLES
    assert set(migrated_schema) == set(created_schema)
    for table in sorted(created_schema):
        assert migrated_schema[table] == created_schema[table], table
    assert created_schema["actions"]["checks"] == {
        "ck_actions_status_known",
        "ck_actions_capture_origin_known",
        "ck_actions_ownership_known",
        "ck_actions_deadline_precision_known",
        "ck_actions_revision_positive",
        "ck_actions_estimate_minutes_range",
        "ck_actions_priority_known",
        "ck_actions_deadline_origin_known",
        "ck_actions_deadline_origin_set",
        "ck_actions_stated_deadline_precision_known",
        "ck_actions_person_length",
        "ck_actions_person_key_set",
        "ck_actions_waiting_since_set",
    }
    assert created_schema["action_tags"]["constraints"] == {
        "pk_action_tags",
        "uq_action_tags_name",
        "ck_action_tags_name_length",
        "fk_action_tags_action_id_actions",
    }
    assert created_schema["action_suggestions"]["unique"] == {
        frozenset({"analysis_id", "position"}),
        frozenset({"analysis_id", "fingerprint"}),
    }
    assert created_schema["action_suggestions"]["autoincrement"] is True
    assert created_schema["suggestion_decisions"]["unique"] == {
        frozenset({"provider", "provider_account_id", "provider_message_id", "fingerprint"})
    }
    assert created_schema["suggestion_decisions"]["constraints"] == {
        "pk_suggestion_decisions",
        "ck_suggestion_decisions_decision_known",
        "fk_suggestion_decisions_action_id_actions",
        "uq_suggestion_decisions_identity",
    }
    assert set(migrated_schema) >= _DRAFT_TABLES
    assert created_schema["drafts"]["constraints"] == {
        "pk_drafts",
        "uq_drafts_public_id",
        "ck_drafts_kind_known",
        "ck_drafts_capture_origin_known",
        "ck_drafts_revision_positive",
        "fk_drafts_action_id_actions",
        "fk_drafts_project_public_id_projects",
        "ck_drafts_project_only_for_notes",
    }
    assert created_schema["draft_versions"]["constraints"] == {
        "pk_draft_versions",
        "uq_draft_versions_number",
        "ck_draft_versions_number_positive",
        "ck_draft_versions_origin_known",
        "fk_draft_versions_draft_id_drafts",
    }
    assert created_schema["draft_sources"]["constraints"] == {
        "pk_draft_sources",
        "uq_draft_sources_message",
        "fk_draft_sources_draft_id_drafts",
        "fk_draft_sources_message_id_messages",
    }
    assert created_schema["owner_consents"]["constraints"] == {
        "pk_owner_consents",
        "uq_owner_consents_scope",
    }
    assert created_schema["draft_generations"]["constraints"] == {
        "pk_draft_generations",
        "uq_draft_generations_version",
        "ck_draft_generations_tone_known",
        "ck_draft_generations_length_known",
        "fk_draft_generations_version_id_draft_versions",
    }
    assert created_schema["drafts"]["indexes"] == {
        ("ix_drafts_updated_at_utc", ("updated_at_utc",)),
        ("ix_drafts_action_id", ("action_id",)),
        ("ix_drafts_project_public_id", ("project_public_id",)),
    }


def test_alembic_ini_keeps_existing_loggers_enabled(tmp_path: Path) -> None:
    """env.py reads alembic.ini's logging setup without disabling the app's loggers.

    Before the fix, a migration test that ran first silenced every existing logger, so
    later log-capture tests failed depending on test order.
    """
    existing = logging.getLogger("mailbrief.services.analysis")

    command.upgrade(_alembic_config(tmp_path / "logging.sqlite3"), "head")

    assert not existing.disabled


_DECIDED = ("2026-09-27 10:00:00.000000", "2026-09-27 11:00:00.000000")


def _seed_decisions(path: Path) -> int:
    """At revision 0005: suggestions 4 and 9, one accepted with its action, one dismissed."""
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        action_id = connection.execute(
            "INSERT INTO actions(public_id,title,ownership,status,created_at_utc,updated_at_utc) "
            "VALUES('0c5e2c1d-6b8e-4f55-9d0e-2a7f3b9c1e44','Approve it','mine','open',"
            "'2026-09-27 00:00:00','2026-09-27 00:00:00')"
        ).lastrowid
        assert action_id is not None
        connection.executemany(
            "INSERT INTO action_suggestions(id,analysis_id,position,title,ownership,steps_json,"
            "fingerprint) VALUES(?,7,?,?,'mine','[]',?)",
            [(4, 0, "Approve it", "a" * 64), (9, 1, "Book a room", "b" * 64)],
        )
        connection.executemany(
            "INSERT INTO suggestion_decisions(id,message_id,fingerprint,decision,action_id,"
            "decided_at_utc) VALUES(?,1,?,?,?,?)",
            [
                (3, "a" * 64, "accepted", action_id, _DECIDED[0]),
                (8, "b" * 64, "dismissed", None, _DECIDED[1]),
            ],
        )
        connection.commit()
    return action_id


def _query(path: Path, sql: str) -> list[tuple[object, ...]]:
    with closing(sqlite3.connect(path)) as connection:
        return connection.execute(sql).fetchall()


def _identity_decisions(path: Path) -> list[tuple[object, ...]]:
    return _query(
        path,
        "SELECT id,provider,provider_account_id,provider_message_id,fingerprint,decision,"
        "action_id,decided_at_utc FROM suggestion_decisions ORDER BY id",
    )


def test_stable_decisions_keep_every_decision_and_never_reuse_suggestion_ids(
    tmp_path: Path,
) -> None:
    path = tmp_path / "m6.sqlite3"
    config = _alembic_config(path)
    command.upgrade(config, "20260925_0004")
    _seed_before_actions(path)
    command.upgrade(config, "20260927_0005")
    action_id = _seed_decisions(path)
    kept = (*_OLD_ROWS, "actions")
    before = _rows(path, kept)
    identified = [
        (3, "gmail", "account-1", "message-1", "a" * 64, "accepted", action_id, _DECIDED[0]),
        (8, "gmail", "account-1", "message-1", "b" * 64, "dismissed", None, _DECIDED[1]),
    ]

    upgrade_database(path)

    assert len(list(tmp_path.glob("*.pre-upgrade-*.sqlite3"))) == 1
    assert _identity_decisions(path) == identified
    assert _query(path, "SELECT id FROM action_suggestions ORDER BY id") == [(4,), (9,)]
    assert _query(path, "PRAGMA foreign_key_check") == []
    assert _earlier_columns(_rows(path, kept), before) == before
    assert _foreign_keys(path, "suggestion_decisions") == {
        ("actions", "action_id", "id", "SET NULL")
    }
    assert _foreign_keys(path, "action_suggestions") == {
        ("analyses", "analysis_id", "id", "CASCADE")
    }
    assert _query(path, "SELECT seq FROM sqlite_sequence WHERE name='action_suggestions'") == [(9,)]
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("DELETE FROM action_suggestions WHERE id = 9")
        reused = connection.execute(
            "INSERT INTO action_suggestions(analysis_id,position,title,ownership,steps_json,"
            "fingerprint) VALUES(7,1,'Call Sam','mine','[]',?)",
            ("c" * 64,),
        ).lastrowid
        # Decisions whose message or account is no longer stored.
        connection.executemany(
            "INSERT INTO suggestion_decisions(provider,provider_account_id,provider_message_id,"
            "fingerprint,decision,decided_at_utc) VALUES('gmail',?,?,?,'dismissed',?)",
            [
                ("account-1", "message-gone", "d" * 64, _DECIDED[1]),
                ("account-gone", "message-1", "e" * 64, _DECIDED[1]),
            ],
        )
        connection.commit()
    assert reused == 10

    command.downgrade(config, "20260927_0005")

    assert _query(
        path,
        "SELECT id,message_id,fingerprint,decision,action_id,decided_at_utc "
        "FROM suggestion_decisions ORDER BY id",
    ) == [
        (3, 1, "a" * 64, "accepted", action_id, _DECIDED[0]),
        (8, 1, "b" * 64, "dismissed", None, _DECIDED[1]),
    ]
    assert _query(path, "PRAGMA foreign_key_check") == []
    fresh = tmp_path / "fresh-0005.sqlite3"
    command.upgrade(_alembic_config(fresh), "20260927_0005")
    assert _schema(path) == _schema(fresh)

    command.upgrade(config, "head")

    assert _identity_decisions(path) == identified
    assert _query(path, "SELECT id FROM action_suggestions ORDER BY id") == [(4,), (10,)]


_DRAFT_TABLES = {"drafts", "draft_versions", "draft_sources"}
_DRAFT_ID = "5b1d7c2e-3f4a-4b6c-8d9e-0a1b2c3d4e5f"


def _use_draft_tables(path: Path, action_id: int) -> None:
    """At revision 0007: one reply draft linked to the action and message, with a version."""
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        draft_id = connection.execute(
            "INSERT INTO drafts(public_id,kind,action_id,action_title,created_at_utc,"
            "updated_at_utc) VALUES(?,'reply',?,'Approve it','2026-09-28 00:00:00',"
            "'2026-09-28 00:00:00')",
            (_DRAFT_ID, action_id),
        ).lastrowid
        connection.execute(
            "INSERT INTO draft_versions(draft_id,number,origin,created_at_utc) "
            "VALUES(?,1,'created','2026-09-28 00:00:00')",
            (draft_id,),
        )
        connection.execute(
            "INSERT INTO draft_sources(draft_id,message_id,provider_message_id,subject,"
            "sender_address,web_link,received_at_utc) VALUES(?,1,'message-1','Subject',"
            "'sender@example.com','https://example.com','2026-09-25 00:00:00')",
            (draft_id,),
        )
        defaults = connection.execute(
            "SELECT title,to_text,cc_text,body,revision,deleted_at_utc FROM drafts"
        ).fetchone()
        version = connection.execute(
            "SELECT title,to_text,cc_text,body FROM draft_versions"
        ).fetchone()
        for rejected in (
            "UPDATE drafts SET kind='letter'",
            "UPDATE drafts SET revision=0",
            "UPDATE draft_versions SET number=0",
            "UPDATE draft_versions SET origin='imported'",
        ):
            with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
                connection.execute(rejected)
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE constraint failed"):
            connection.execute(
                "INSERT INTO draft_versions(draft_id,number,origin,created_at_utc) "
                "VALUES(?,1,'edited','2026-09-28 00:00:00')",
                (draft_id,),
            )
        # Deleting the action and the message leaves the draft and its snapshots.
        connection.execute("DELETE FROM suggestion_decisions")
        connection.execute("DELETE FROM actions WHERE id = ?", (action_id,))
        connection.execute("DELETE FROM digest_items")
        connection.execute("DELETE FROM analyses")
        connection.execute("DELETE FROM messages")
        connection.commit()
    assert defaults == ("", "", "", "", 1, None)
    assert version == ("", "", "", "")


def test_draft_tables_upgrade_and_downgrade_keep_existing_rows(tmp_path: Path) -> None:
    path = tmp_path / "m6.sqlite3"
    config = _alembic_config(path)
    command.upgrade(config, "20260925_0004")
    _seed_before_actions(path)
    command.upgrade(config, "20260927_0005")
    action_id = _seed_decisions(path)
    command.upgrade(config, "20260928_0006")
    kept = (*_OLD_ROWS, "actions", "action_suggestions", "suggestion_decisions")
    before = _rows(path, kept)

    command.upgrade(config, "20260928_0007")

    assert table_names(path) >= _DRAFT_TABLES
    assert _rows(path, kept) == before
    assert _foreign_keys(path, "drafts") == {("actions", "action_id", "id", "SET NULL")}
    assert _foreign_keys(path, "draft_versions") == {("drafts", "draft_id", "id", "CASCADE")}
    assert _foreign_keys(path, "draft_sources") == {
        ("drafts", "draft_id", "id", "CASCADE"),
        ("messages", "message_id", "id", "SET NULL"),
    }
    _use_draft_tables(path, action_id)
    assert _query(path, "SELECT public_id,action_id,action_title FROM drafts") == [
        (_DRAFT_ID, None, "Approve it")
    ]
    assert _query(path, "SELECT message_id,subject FROM draft_sources") == [(None, "Subject")]
    assert _query(path, "SELECT count(*) FROM draft_versions") == [(1,)]
    assert _query(path, "PRAGMA foreign_key_check") == []
    after_use = _rows(path, ("accounts", "digests", "action_suggestions"))

    command.downgrade(config, "20260928_0006")

    assert not _DRAFT_TABLES & table_names(path)
    assert _rows(path, ("accounts", "digests", "action_suggestions")) == after_use
    fresh = tmp_path / "fresh-0006.sqlite3"
    command.upgrade(_alembic_config(fresh), "20260928_0006")
    assert _schema(path) == _schema(fresh)

    command.upgrade(config, "head")

    assert table_names(path) >= _DRAFT_TABLES
    assert _query(path, "SELECT count(*) FROM drafts") == [(0,)]


_DRAFTING_TABLES = {"owner_consents", "draft_generations"}


def test_drafting_tables_upgrade_and_downgrade_keep_drafts(tmp_path: Path) -> None:
    path = tmp_path / "m7.sqlite3"
    config = _alembic_config(path)
    command.upgrade(config, "20260925_0004")
    _seed_before_actions(path)
    command.upgrade(config, "20260927_0005")
    action_id = _seed_decisions(path)
    command.upgrade(config, "20260928_0007")
    with closing(sqlite3.connect(path)) as connection:
        draft_id = connection.execute(
            "INSERT INTO drafts(public_id,kind,body,action_id,created_at_utc,updated_at_utc) "
            "VALUES(?,'note','Mine',?,'2026-09-28 00:00:00','2026-09-28 00:00:00')",
            (_DRAFT_ID, action_id),
        ).lastrowid
        connection.execute(
            "INSERT INTO draft_versions(draft_id,number,origin,body,created_at_utc) "
            "VALUES(?,1,'created','Mine','2026-09-28 00:00:00')",
            (draft_id,),
        )
        connection.commit()
    kept = ("drafts", "draft_versions", "actions")
    before = _rows(path, kept)

    command.upgrade(config, "20260928_0008")

    assert table_names(path) >= _DRAFTING_TABLES
    assert _rows(path, kept) == before
    assert _foreign_keys(path, "owner_consents") == set()
    assert _foreign_keys(path, "draft_generations") == {
        ("draft_versions", "version_id", "id", "CASCADE")
    }
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        version_id = connection.execute(
            "INSERT INTO draft_versions(draft_id,number,origin,body,created_at_utc) "
            "VALUES(?,2,'generated','Theirs','2026-09-28 00:01:00')",
            (draft_id,),
        ).lastrowid
        connection.execute(
            "INSERT INTO draft_generations(version_id,provider,model,prompt_version,tone,length,"
            "parts_json,missing_context_json,created_at_utc) VALUES(?,'groq','m','p','warm',"
            "'short','[]','[]','2026-09-28 00:01:00')",
            (version_id,),
        )
        connection.execute(
            "INSERT INTO owner_consents(provider,scope,disclosure_version,granted_at_utc) "
            "VALUES('groq','drafting','1','2026-09-28 00:00:00')"
        )
        instructions = connection.execute("SELECT instructions FROM draft_generations").fetchone()
        for rejected in (
            "UPDATE draft_generations SET tone='angry'",
            "UPDATE draft_generations SET length='epic'",
        ):
            with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
                connection.execute(rejected)
        for duplicate in (
            "INSERT INTO owner_consents(provider,scope,disclosure_version,granted_at_utc) "
            "VALUES('groq','drafting','1','2026-09-29 00:00:00')",
            "INSERT INTO draft_generations(version_id,provider,model,prompt_version,tone,length,"
            f"parts_json,missing_context_json,created_at_utc) VALUES({version_id},'groq','m','p',"
            "'warm','short','[]','[]','2026-09-28 00:01:00')",
        ):
            with pytest.raises(sqlite3.IntegrityError, match="UNIQUE constraint failed"):
                connection.execute(duplicate)
        connection.execute("DELETE FROM draft_versions WHERE id = ?", (version_id,))
        remaining = connection.execute("SELECT count(*) FROM draft_generations").fetchone()
        connection.commit()
    assert instructions == ("",)
    assert remaining == (0,)  # Pruning a version removes its record.
    assert _query(path, "PRAGMA foreign_key_check") == []

    command.downgrade(config, "20260928_0007")

    assert not _DRAFTING_TABLES & table_names(path)
    assert _rows(path, kept) == before
    fresh = tmp_path / "fresh-0007.sqlite3"
    command.upgrade(_alembic_config(fresh), "20260928_0007")
    assert _schema(path) == _schema(fresh)
    command.upgrade(config, "head")
    assert table_names(path) >= _DRAFTING_TABLES


def test_owner_preferences_table_upgrades_empty_and_downgrades(tmp_path: Path) -> None:
    path = tmp_path / "m8.sqlite3"
    config = _alembic_config(path)
    command.upgrade(config, "20260925_0004")
    _seed_before_actions(path)
    command.upgrade(config, "20260927_0005")
    _seed_decisions(path)
    command.upgrade(config, "20260928_0008")
    kept = ("accounts", "messages", "actions", "suggestion_decisions")
    before = _rows(path, kept)

    command.upgrade(config, "20260929_0009")

    assert "owner_preferences" in table_names(path)
    assert _rows(path, kept) == before
    assert _schema(path)["owner_preferences"]["constraints"] == {
        "pk_owner_preferences",
        "ck_owner_preferences_single_row",
        "ck_owner_preferences_shortlist_limit_range",
        "ck_owner_preferences_draft_tone_known",
        "ck_owner_preferences_draft_length_known",
        "ck_owner_preferences_ai_batch_size_range",
        "ck_owner_preferences_ai_body_character_limit_range",
        "ck_owner_preferences_ai_max_output_tokens_range",
        "ck_owner_preferences_ai_max_requests_per_run_range",
        "ck_owner_preferences_ai_timeout_seconds_range",
        "ck_owner_preferences_revision_positive",
    }
    assert _query(path, "SELECT count(*) FROM owner_preferences") == [(0,)]
    with closing(sqlite3.connect(path)) as connection:
        connection.execute(
            "INSERT INTO owner_preferences(id,excluded_senders_json,updated_at_utc) "
            "VALUES(1,'[]','2026-09-29 00:00:00')"
        )
        defaults = connection.execute(
            "SELECT shortlist_limit,draft_tone,draft_length,revision,ai_batch_size "
            "FROM owner_preferences"
        ).fetchone()
        for rejected in (
            "INSERT INTO owner_preferences(id,excluded_senders_json,updated_at_utc) "
            "VALUES(2,'[]','2026-09-29 00:00:00')",
            "UPDATE owner_preferences SET shortlist_limit=0",
            "UPDATE owner_preferences SET shortlist_limit=11",
            "UPDATE owner_preferences SET draft_tone='angry'",
            "UPDATE owner_preferences SET draft_length='epic'",
            "UPDATE owner_preferences SET ai_batch_size=11",
            "UPDATE owner_preferences SET ai_body_character_limit=0",
            "UPDATE owner_preferences SET ai_max_output_tokens=255",
            "UPDATE owner_preferences SET ai_max_requests_per_run=1001",
            "UPDATE owner_preferences SET ai_timeout_seconds=9.5",
            "UPDATE owner_preferences SET revision=0",
        ):
            with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
                connection.execute(rejected)
        connection.commit()
    assert defaults == (10, "neutral", "medium", 1, None)

    command.downgrade(config, "20260928_0008")

    assert "owner_preferences" not in table_names(path)
    assert _rows(path, kept) == before
    fresh = tmp_path / "fresh-0008.sqlite3"
    command.upgrade(_alembic_config(fresh), "20260928_0008")
    assert _schema(path) == _schema(fresh)
    command.upgrade(config, "head")
    assert _query(path, "SELECT count(*) FROM owner_preferences") == [(0,)]


def test_thread_tracking_backfills_sources_and_downgrades_keeping_rows(tmp_path: Path) -> None:
    path = tmp_path / "m8-threads.sqlite3"
    config = _alembic_config(path)
    command.upgrade(config, "20260925_0004")
    _seed_before_actions(path)
    command.upgrade(config, "20260927_0005")
    action_id = _seed_decisions(path)
    command.upgrade(config, "20260929_0009")
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("UPDATE messages SET conversation_id = 'thread-1'")
        connection.executemany(
            "INSERT INTO action_sources(action_id,message_id,provider_message_id,subject,"
            "sender_address,web_link,received_at_utc) VALUES(?,?,?,'Subject',"
            "'sender@example.com','https://example.com','2026-09-25 00:00:00')",
            [(action_id, 1, "message-1"), (action_id, None, "message-gone")],
        )
        connection.commit()
    kept = ("accounts", "messages", "actions", "action_sources")
    before = _rows(path, kept)

    command.upgrade(config, "20260930_0010")

    assert _query(
        path,
        "SELECT provider_message_id,provider,provider_account_id,provider_thread_id "
        "FROM action_sources ORDER BY id",
    ) == [
        ("message-1", "gmail", "account-1", "thread-1"),
        ("message-gone", None, None, None),  # Its email had left local mail: untracked.
    ]
    assert _query(path, "SELECT is_sent FROM messages") == [(0,)]
    assert _query(path, "SELECT thread_seen_until_utc FROM actions") == [(None,)]
    assert ("ix_messages_account_conversation", ("account_id", "conversation_id")) in _schema(path)[
        "messages"
    ]["indexes"]  # type: ignore[operator]
    assert _earlier_columns(_rows(path, kept), before) == before

    command.downgrade(config, "20260929_0009")

    assert _rows(path, kept) == before
    fresh = tmp_path / "fresh-0009.sqlite3"
    command.upgrade(_alembic_config(fresh), "20260929_0009")
    assert _schema(path) == _schema(fresh)
    command.upgrade(config, "head")
    assert _query(path, "SELECT provider FROM action_sources WHERE message_id IS NOT NULL") == [
        ("gmail",)
    ]


_PROPOSAL = (
    "INSERT INTO action_proposals(action_id,message_id,kind,evidence,provider,"
    "provider_account_id,provider_message_id,subject,sender_address,web_link,received_at_utc,"
    "created_at_utc) VALUES(?,1,?,'Moved to Monday','gmail','account-1','message-1',"
    "'Re: budget','sam@example.com','https://mail.google.com/x','2026-09-30 12:00:00',"
    "'2026-09-30 12:00:00')"
)


def test_follow_up_proposals_upgrade_and_downgrade_keeping_rows(tmp_path: Path) -> None:
    path = tmp_path / "m8-proposals.sqlite3"
    config = _alembic_config(path)
    command.upgrade(config, "20260925_0004")
    _seed_before_actions(path)
    command.upgrade(config, "20260927_0005")
    action_id = _seed_decisions(path)
    command.upgrade(config, "20260930_0010")
    kept = (*_OLD_ROWS, "actions", "action_suggestions", "suggestion_decisions")
    before = _rows(path, kept)

    command.upgrade(config, "20260930_0011")

    # Existing analyses read "no follow-up"; every other row is kept.
    assert _query(path, "SELECT follow_up_kind, follow_up_evidence FROM analyses") == [
        ("none", None)
    ]
    assert _earlier_columns(_rows(path, kept), before) == before
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute(_PROPOSAL, (action_id, "cancelled"))
        connection.execute(_PROPOSAL, (action_id, "delivered"))
        for kind in ("cancelled", "none"):  # One per action, email and kind; never "none".
            with pytest.raises(sqlite3.IntegrityError):
                connection.execute(_PROPOSAL, (action_id, kind))
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("UPDATE analyses SET follow_up_kind = 'postponed'")
        connection.commit()
    assert _query(path, "SELECT state, source_added, deadline_precision FROM action_proposals") == [
        ("pending", 0, "none"),
        ("pending", 0, "none"),
    ]
    assert _schema(path)["action_proposals"]["autoincrement"] is True

    command.downgrade(config, "20260930_0010")

    assert "action_proposals" not in table_names(path)
    assert _rows(path, kept) == before
    fresh = tmp_path / "fresh-0010.sqlite3"
    command.upgrade(_alembic_config(fresh), "20260930_0010")
    assert _schema(path) == _schema(fresh)
    command.upgrade(config, "head")
    assert _query(path, "SELECT count(*) FROM action_proposals") == [(0,)]


_CONSENT = (
    "INSERT INTO ai_consents(account_id,provider,disclosure_version,granted_at_utc,"
    "revoked_at_utc) VALUES(1,'groq',?,'2026-09-25 00:00:00',?)"
)


def test_daily_operation_columns_upgrade_with_defaults_and_downgrade_keeping_rows(
    tmp_path: Path,
) -> None:
    path = tmp_path / "m8-daily.sqlite3"
    config = _alembic_config(path)
    command.upgrade(config, "20260925_0004")
    _seed_before_actions(path)
    command.upgrade(config, "20260929_0009")
    with closing(sqlite3.connect(path)) as connection:
        connection.execute(
            "INSERT INTO owner_preferences(id,excluded_senders_json,updated_at_utc) "
            "VALUES(1,'[\"@example.org\"]','2026-09-29 00:00:00')"
        )
        connection.execute(_CONSENT, ("2", None))  # An active consent...
        connection.execute(_CONSENT, ("1", "2026-09-26 00:00:00"))  # ...and a revoked one.
        connection.commit()
    command.upgrade(config, "20260930_0011")
    kept = (*_OLD_ROWS, "ai_consents", "owner_preferences")
    before = _rows(path, kept)

    command.upgrade(config, "20260930_0012")

    # Every existing row keeps its values and reads the new defaults: no refresh, no
    # automatic-analysis permission, nothing deferred or declined.
    assert _earlier_columns(_rows(path, kept), before) == before
    assert _query(
        path, "SELECT refresh_on_launch,refresh_interval_minutes,revision FROM owner_preferences"
    ) == [(0, None, 1)]
    assert _query(
        path, "SELECT auto_send_limit,auto_send_granted_at_utc FROM ai_consents ORDER BY id"
    ) == [(0, None), (0, None)]
    assert _query(path, "SELECT deferred_count FROM digests") == [(0,)]
    assert _query(path, "SELECT review_declined_at_utc FROM messages") == [(None,)]
    schema = _schema(path)
    assert {
        "ck_owner_preferences_refresh_interval_known",
        "ck_owner_preferences_shortlist_limit_range",  # The rebuild kept the old CHECKs.
        "ck_owner_preferences_revision_positive",
    } <= schema["owner_preferences"]["checks"]  # type: ignore[operator]
    assert schema["ai_consents"]["constraints"] == {
        "pk_ai_consents",
        "uq_ai_consents_scope",
        "fk_ai_consents_account_id_accounts",
        "ck_ai_consents_auto_send_limit_range",
    }
    assert _foreign_keys(path, "ai_consents") == {("accounts", "account_id", "id", "CASCADE")}
    with closing(sqlite3.connect(path)) as connection:
        for minutes in ("NULL", "60", "120", "240"):
            connection.execute(f"UPDATE owner_preferences SET refresh_interval_minutes={minutes}")
        for limit in (0, 1, 10):
            connection.execute(f"UPDATE ai_consents SET auto_send_limit={limit}")
        for rejected in (
            "UPDATE owner_preferences SET refresh_interval_minutes=0",
            "UPDATE owner_preferences SET refresh_interval_minutes=30",
            "UPDATE owner_preferences SET refresh_interval_minutes=90",
            "UPDATE owner_preferences SET refresh_interval_minutes=-60",
            "UPDATE ai_consents SET auto_send_limit=-1",
            "UPDATE ai_consents SET auto_send_limit=11",
            "UPDATE owner_preferences SET refresh_on_launch=NULL",
            "UPDATE ai_consents SET auto_send_limit=NULL",
            "UPDATE digests SET deferred_count=NULL",
        ):
            with pytest.raises(sqlite3.IntegrityError):
                connection.execute(rejected)
        connection.execute(
            "UPDATE owner_preferences SET refresh_on_launch=1, refresh_interval_minutes=60"
        )
        connection.execute(
            "UPDATE ai_consents SET auto_send_limit=3, "
            "auto_send_granted_at_utc='2026-09-30 10:00:00'"
        )
        connection.execute("UPDATE digests SET deferred_count=2")
        connection.execute("UPDATE messages SET review_declined_at_utc='2026-09-30 11:00:00'")
        connection.commit()

    command.downgrade(config, "20260930_0011")

    # Everything the revision added is gone, and nothing else, rows included.
    assert _rows(path, kept) == before
    fresh = tmp_path / "fresh-0011.sqlite3"
    command.upgrade(_alembic_config(fresh), "20260930_0011")
    assert _schema(path) == _schema(fresh)
    command.upgrade(config, "head")
    assert _query(path, "SELECT auto_send_limit FROM ai_consents ORDER BY id") == [(0,), (0,)]


def test_the_m8_chain_round_trips_with_m7_data(tmp_path: Path) -> None:
    """From 0008 to head, back to 0008 and up again: every M7 row survives each way."""
    path = tmp_path / "m8-chain.sqlite3"
    config = _alembic_config(path)
    command.upgrade(config, "20260925_0004")
    _seed_before_actions(path)  # An account, a message, an analysis and a brief.
    command.upgrade(config, "20260927_0005")
    action_id = _seed_decisions(path)  # An accepted action and its decisions.
    command.upgrade(config, "20260928_0008")
    with closing(sqlite3.connect(path)) as connection:
        connection.execute(
            "INSERT INTO action_sources(action_id,message_id,provider_message_id,subject,"
            "sender_address,web_link,received_at_utc) VALUES(?,1,'message-1','Subject',"
            "'sender@example.com','https://example.com','2026-09-25 00:00:00')",
            (action_id,),
        )
        connection.execute(
            "INSERT INTO drafts(public_id,kind,body,action_id,created_at_utc,updated_at_utc) "
            "VALUES(?,'note','Mine',?,'2026-09-28 00:00:00','2026-09-28 00:00:00')",
            (_DRAFT_ID, action_id),
        )
        connection.execute(_CONSENT, ("1", None))
        connection.execute(
            "INSERT INTO owner_consents(provider,scope,disclosure_version,granted_at_utc) "
            "VALUES('groq','drafting','1','2026-09-28 00:00:00')"
        )
        connection.commit()
    kept = (
        *_OLD_ROWS,
        "actions",
        "action_sources",
        "action_suggestions",
        "suggestion_decisions",
        "drafts",
        "ai_consents",
        "owner_consents",
    )
    before = _rows(path, kept)
    fresh_0008 = tmp_path / "fresh-0008.sqlite3"
    command.upgrade(_alembic_config(fresh_0008), "20260928_0008")

    for _ in range(2):  # Up to head and down again, twice: nothing wears away.
        command.upgrade(config, "head")
        assert _earlier_columns(_rows(path, kept), before) == before
        assert _query(path, "PRAGMA foreign_key_check") == []
        assert ScriptDirectory.from_config(config).get_heads() == ["20270102_0050"]
        assert _query(path, "SELECT version_num FROM alembic_version") == [("20270102_0050",)]

        command.downgrade(config, "20260928_0008")
        assert _rows(path, kept) == before
        assert _schema(path) == _schema(fresh_0008)

    command.upgrade(config, "head")
    assert _query(path, "SELECT auto_send_limit FROM ai_consents") == [(0,)]
    assert _query(path, "SELECT count(*) FROM action_sources WHERE provider = 'gmail'") == [(1,)]
    assert _query(
        path,
        "SELECT proposal_generation, latest_analysis_id, selection_revision, "
        "follow_up_ambiguous FROM messages",
    ) == [(None, None, 0, 0)]


_TIMED_EVENT = (
    "INSERT INTO calendar_events(public_id,title,all_day,starts_at_utc,ends_at_utc,time_zone,"
    "created_at_utc,updated_at_utc) VALUES(?,'Dentist',0,'2026-10-12 13:00:00.000000',"
    "'2026-10-12 14:00:00.000000','America/Toronto','2026-10-11 12:00:00.000000',"
    "'2026-10-11 12:00:00.000000')"
)
_ALL_DAY_EVENT = (
    "INSERT INTO calendar_events(public_id,title,all_day,start_date,last_date,time_zone,"
    "created_at_utc,updated_at_utc) VALUES(?,'Conference',1,'2026-10-14','2026-10-16',"
    "'America/Toronto','2026-10-11 12:00:00.000000','2026-10-11 12:00:00.000000')"
)


def test_calendar_events_upgrade_keeps_rows_checks_shapes_and_downgrades(
    tmp_path: Path,
) -> None:
    """0013 adds the owner's events without touching earlier rows. Its CHECK keeps timed
    and all-day events apart, and downgrading drops only the new table."""
    path = tmp_path / "calendar.sqlite3"
    config = _alembic_config(path)
    command.upgrade(config, "20260925_0004")
    _seed_before_actions(path)
    command.upgrade(config, "20260930_0012")
    before = _rows(path, _OLD_ROWS)

    command.upgrade(config, "20261011_0013")

    assert "calendar_events" in table_names(path)
    assert _rows(path, _OLD_ROWS) == before
    constraints = _schema(path)["calendar_events"]["constraints"]
    assert isinstance(constraints, set)
    assert constraints >= {
        "pk_calendar_events",
        "ck_calendar_events_timing_shape",
        "ck_calendar_events_revision_positive",
    }
    with closing(sqlite3.connect(path)) as connection:
        connection.execute(_TIMED_EVENT, ("5b1d7c2e-3f4a-4b6c-8d9e-0a1b2c3d4e01",))
        connection.execute(_ALL_DAY_EVENT, ("5b1d7c2e-3f4a-4b6c-8d9e-0a1b2c3d4e02",))
        connection.commit()
        assert connection.execute(
            "SELECT notes, revision, deleted_at_utc FROM calendar_events ORDER BY id"
        ).fetchall() == [("", 1, None), ("", 1, None)]
        broken = (
            # A timed event that ends before it starts.
            _TIMED_EVENT.replace("14:00:00", "12:00:00"),
            # An all-day event whose last day is before its first.
            _ALL_DAY_EVENT.replace("'2026-10-16'", "'2026-10-13'"),
            # An all-day event that also has times.
            _ALL_DAY_EVENT.replace("start_date,", "starts_at_utc,start_date,").replace(
                "VALUES(?,'Conference',1,", "VALUES(?,'Conference',1,'2026-10-14 00:00:00',"
            ),
        )
        for number, statement in enumerate(broken):
            with pytest.raises(sqlite3.IntegrityError):
                connection.execute(statement, (f"5b1d7c2e-3f4a-4b6c-8d9e-0a1b2c3d4f0{number}",))
        with pytest.raises(sqlite3.IntegrityError):  # Public IDs are unique.
            connection.execute(_TIMED_EVENT, ("5b1d7c2e-3f4a-4b6c-8d9e-0a1b2c3d4e01",))

    command.downgrade(config, "20260930_0012")

    assert "calendar_events" not in table_names(path)
    assert _rows(path, _OLD_ROWS) == before


def test_p1_backfills_only_known_legacy_activity(tmp_path: Path) -> None:
    path = tmp_path / "p1-upgrade.sqlite3"
    config = _alembic_config(path)
    command.upgrade(config, "20260930_0012")
    with closing(sqlite3.connect(path)) as connection:
        for identifier, status, completed in (
            (1, "open", None),
            (2, "completed", "2026-10-10 14:00:00.000000"),
        ):
            connection.execute(
                "INSERT INTO actions(id,public_id,title,ownership,status,created_at_utc,"
                "updated_at_utc,completed_at_utc,revision) VALUES(?,?,?,'mine',?,?,?, ?,5)",
                (
                    identifier,
                    f"{identifier:08d}-1111-4111-8111-111111111111",
                    "Legacy task",
                    status,
                    "2026-10-09 12:00:00.000000",
                    "2026-10-10 15:00:00.000000",
                    completed,
                ),
            )
        connection.commit()
    before = _rows(path, ("actions",))
    command.upgrade(config, "head")
    assert _earlier_columns(_rows(path, ("actions",)), before) == before
    assert _query(
        path, "SELECT action_id,revision,kind,legacy FROM action_activity ORDER BY id"
    ) == [(1, 1, "created", 1), (2, 1, "created", 1), (2, 5, "completed", 1)]
    assert _query(path, "SELECT occurred_at_utc FROM action_activity WHERE kind='completed'") == [
        ("2026-10-10 14:00:00.000000",)
    ]


def test_google_calendar_cache_upgrades_cascades_and_downgrades(tmp_path: Path) -> None:
    """0014 adds the Google calendar cache beside the owner's events; deleting a calendar
    takes its events, and downgrading drops only the cache."""
    path = tmp_path / "google.sqlite3"
    config = _alembic_config(path)
    command.upgrade(config, "20261011_0013")
    with closing(sqlite3.connect(path)) as connection:
        connection.execute(_TIMED_EVENT, ("5b1d7c2e-3f4a-4b6c-8d9e-0a1b2c3d4e01",))
        connection.commit()
    owned = _rows(path, ("calendar_events",))

    command.upgrade(config, "20261012_0014")

    assert {"google_calendars", "google_events"} <= table_names(path)
    assert _rows(path, ("calendar_events",)) == owned
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        # Only what the page shows is kept: no location, free/busy flag or shown flag.
        for table, absent in (
            ("google_events", {"location", "busy"}),
            ("google_calendars", {"shown"}),
        ):
            columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
            assert not absent & columns
        connection.execute(
            "INSERT INTO google_calendars(calendar_id,name,is_primary,updated_at_utc)"
            " VALUES('owner@example.com','Owner',1,'2026-10-12 12:00:00.000000')"
        )
        insert = (
            "INSERT INTO google_events(calendar_row_id,event_id,title,all_day,starts_at_utc,"
            "ends_at_utc,fetched_at_utc) VALUES(1,?,'Standup',0,?,?,"
            "'2026-10-12 12:00:00.000000')"
        )
        start = "2026-10-12 13:00:00.000000"
        connection.execute(insert, ("e1", start, "2026-10-12 13:30:00.000000"))
        connection.execute(insert, ("e2", start, start))  # Google allows zero-length events.
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(insert, ("e3", start, "2026-10-12 12:00:00.000000"))
        with pytest.raises(sqlite3.IntegrityError):  # One event ID per calendar.
            connection.execute(insert, ("e1", start, start))
        connection.execute("DELETE FROM google_calendars")
        assert connection.execute("SELECT count(*) FROM google_events").fetchone() == (0,)
        connection.commit()

    command.downgrade(config, "20261011_0013")

    assert not {"google_calendars", "google_events"} & table_names(path)
    assert _rows(path, ("calendar_events",)) == owned


def test_inbox_checkpoint_upgrade_preserves_project_schema(tmp_path: Path) -> None:
    path = tmp_path / "checkpoint-upgrade.sqlite3"
    config = _alembic_config(path)
    command.upgrade(config, "20261014_0016")
    before = _schema(path)
    command.upgrade(config, "head")
    assert "inbox_scan_messages" in table_names(path)
    assert _query(path, "SELECT version_num FROM alembic_version") == [("20270102_0050",)]
    assert len(_query(path, "PRAGMA foreign_key_list(inbox_scan_messages)")) == 2
    command.check(config)
    command.downgrade(config, "20261014_0016")
    assert _schema(path) == before


def test_ranking_signals_upgrade_keeps_every_row_and_downgrades_cleanly(tmp_path: Path) -> None:
    """0018 (ADR 0020) adds Gmail's category, star and bulk flags and the owner's wanted mark
    to messages, and important senders to the preferences, keeping existing rows."""
    path = tmp_path / "signals.sqlite3"
    config = _alembic_config(path)
    command.upgrade(config, "20260925_0004")
    _seed_before_actions(path)
    command.upgrade(config, "20261012_0017")
    with closing(sqlite3.connect(path)) as connection:
        connection.execute(
            "INSERT INTO owner_preferences(id,excluded_senders_json,updated_at_utc) "
            "VALUES(1,'[\"@news.example.com\"]','2026-10-12 00:00:00')"
        )
        connection.commit()
    kept = (*_OLD_ROWS, "owner_preferences")
    before = _rows(path, kept)
    fresh = tmp_path / "fresh-0017.sqlite3"
    command.upgrade(_alembic_config(fresh), "20261012_0017")

    command.upgrade(config, "20261013_0018")

    assert _earlier_columns(_rows(path, kept), before) == before
    assert _query(
        path, "SELECT category, is_starred, is_bulk, review_wanted_at_utc FROM messages"
    ) == [(None, 0, 0, None)]
    assert _query(
        path, "SELECT excluded_senders_json, important_senders_json FROM owner_preferences"
    ) == [('["@news.example.com"]', "[]")]

    command.downgrade(config, "20261012_0017")

    assert _rows(path, kept) == before
    assert _schema(path) == _schema(fresh)


def test_task_estimates_upgrade_keeps_every_row_and_downgrades_cleanly(tmp_path: Path) -> None:
    """0019 adds the owner's estimate to actions, NULL for existing tasks, bounded 1–6,000."""
    path = tmp_path / "estimates.sqlite3"
    config = _alembic_config(path)
    command.upgrade(config, "20261013_0018")
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        action_id = connection.execute(
            "INSERT INTO actions(public_id,title,ownership,status,effort,created_at_utc,"
            "updated_at_utc) VALUES('0c5e2c1d-6b8e-4f55-9d0e-2a7f3b9c1e44','Plan it','mine',"
            "'open','hours','2026-10-13 00:00:00','2026-10-13 00:00:00')"
        ).lastrowid
        connection.execute(
            "INSERT INTO action_steps(action_id,position,text) VALUES(?,0,'Start')", (action_id,)
        )
        connection.commit()
    kept = ("actions", "action_steps")
    before = _rows(path, kept)
    fresh = tmp_path / "fresh-0018.sqlite3"
    command.upgrade(_alembic_config(fresh), "20261013_0018")

    command.upgrade(config, "20261014_0019")

    assert _earlier_columns(_rows(path, kept), before) == before
    # An existing task has no estimate, whatever its effort: effort is never converted.
    assert _query(path, "SELECT effort, estimate_minutes FROM actions") == [("hours", None)]
    with closing(sqlite3.connect(path)) as connection:
        for minutes in (1, 6000):
            connection.execute("UPDATE actions SET estimate_minutes=?", (minutes,))
        for minutes in (0, 6001):
            with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
                connection.execute("UPDATE actions SET estimate_minutes=?", (minutes,))
        connection.commit()
    command.upgrade(config, "head")  # The ORM is at head, so check the schema there.
    command.check(config)

    command.downgrade(config, "20261013_0018")

    assert _rows(path, kept) == before
    assert _schema(path) == _schema(fresh)


def test_priorities_and_tags_upgrade_keeps_every_row_and_downgrades_cleanly(
    tmp_path: Path,
) -> None:
    """0020 adds the owner's priority to actions (NULL for existing tasks) and their tags,
    which go with their task."""
    path = tmp_path / "priorities.sqlite3"
    config = _alembic_config(path)
    command.upgrade(config, "20261014_0019")
    with closing(sqlite3.connect(path)) as connection:
        action_id = connection.execute(
            "INSERT INTO actions(public_id,title,ownership,status,effort,estimate_minutes,"
            "created_at_utc,updated_at_utc) VALUES('5b1d0d0e-3f4c-4a3e-8f5e-0c6b8f7a2d10',"
            "'Renew passport','mine','open','hours',90,'2026-10-14 00:00:00',"
            "'2026-10-14 00:00:00')"
        ).lastrowid
        connection.execute(
            "INSERT INTO action_steps(action_id,position,text) VALUES(?,0,'Photos')", (action_id,)
        )
        connection.commit()
    kept = ("actions", "action_steps")
    before = _rows(path, kept)
    fresh = tmp_path / "fresh-0019.sqlite3"
    command.upgrade(_alembic_config(fresh), "20261014_0019")

    command.upgrade(config, "20261014_0020")

    assert _earlier_columns(_rows(path, kept), before) == before
    assert _query(path, "SELECT priority FROM actions") == [(None,)]
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        for priority in ("high", "medium", "low", None):
            connection.execute("UPDATE actions SET priority=?", (priority,))
        with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
            connection.execute("UPDATE actions SET priority='urgent'")
        connection.execute(
            "INSERT INTO action_tags(action_id,name,name_key) VALUES(?,'Home','home')",
            (action_id,),
        )
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE constraint failed"):
            connection.execute(
                "INSERT INTO action_tags(action_id,name,name_key) VALUES(?,'HOME','home')",
                (action_id,),
            )
        for name in ("", "x" * 41):
            with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
                connection.execute(
                    "INSERT INTO action_tags(action_id,name,name_key) VALUES(?,?,?)",
                    (action_id, name, name),
                )
        connection.commit()
    assert _query(path, "SELECT name FROM action_tags") == [("Home",)]
    command.upgrade(config, "head")  # The ORM is at head, so check the schema there.
    command.check(config)

    command.downgrade(config, "20261014_0019")

    assert _rows(path, kept) == before
    assert _schema(path) == _schema(fresh)


def test_tags_go_with_their_task(tmp_path: Path) -> None:
    path = tmp_path / "tag-cascade.sqlite3"
    command.upgrade(_alembic_config(path), "head")
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        action_id = connection.execute(
            "INSERT INTO actions(public_id,title,ownership,status,created_at_utc,"
            "updated_at_utc) VALUES('7a0e8b9c-1d2e-4f30-9a4b-5c6d7e8f9a0b','Call','mine',"
            "'open','2026-10-14 00:00:00','2026-10-14 00:00:00')"
        ).lastrowid
        connection.execute(
            "INSERT INTO action_tags(action_id,name,name_key) VALUES(?,'Phone','phone')",
            (action_id,),
        )
        connection.execute("DELETE FROM actions WHERE id=?", (action_id,))
        connection.commit()
    assert _query(path, "SELECT count(*) FROM action_tags") == [(0,)]


_SERIES_INSERT = (
    "INSERT INTO action_series(public_id,frequency,weekday_mask,month_day,title,ownership,"
    "notes,steps_json,tags_json,created_at_utc,updated_at_utc,revision)"
    " VALUES(?,?,?,?,'Water plants','mine','','[]','[]','2026-10-15 00:00:00',"
    "'2026-10-15 00:00:00',1)"
)


def test_recurring_tasks_upgrade_keeps_every_row_and_downgrades_cleanly(tmp_path: Path) -> None:
    """0021 adds the series table and each task's occurrence columns (NULL for existing
    tasks), allows a skipped status, and downgrades a skipped occurrence to completed."""
    path = tmp_path / "recurring.sqlite3"
    config = _alembic_config(path)
    command.upgrade(config, "20261014_0020")
    with closing(sqlite3.connect(path)) as connection:
        action_id = connection.execute(
            "INSERT INTO actions(public_id,title,ownership,status,priority,"
            "created_at_utc,updated_at_utc) VALUES('5b1d0d0e-3f4c-4a3e-8f5e-0c6b8f7a2d11',"
            "'Renew passport','mine','open','high','2026-10-15 00:00:00',"
            "'2026-10-15 00:00:00')"
        ).lastrowid
        connection.execute(
            "INSERT INTO action_tags(action_id,name,name_key) VALUES(?,'Home','home')",
            (action_id,),
        )
        connection.commit()
    kept = ("actions", "action_tags")
    before = _rows(path, kept)
    fresh = tmp_path / "fresh-0020.sqlite3"
    command.upgrade(_alembic_config(fresh), "20261014_0020")

    command.upgrade(config, "20261015_0021")

    assert _earlier_columns(_rows(path, kept), before) == before
    assert _query(path, "SELECT series_id, occurrence_date, follows_action_id FROM actions") == [
        (None, None, None)
    ]
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        series_id = connection.execute(
            _SERIES_INSERT, ("6c2e1e1f-4a5d-4b4f-9a6f-1d7c9a8b3e21", "weekly", 5, None)
        ).lastrowid
        for frequency, mask, day in (
            ("weekly", 0, None),
            ("weekly", 128, None),
            ("daily", 1, None),
            ("monthly_day", 0, None),
            ("monthly_day", 0, 32),
            ("monthly_last", 0, 3),
            ("yearly", 0, None),
        ):
            with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
                connection.execute(
                    _SERIES_INSERT, ("6c2e1e1f-4a5d-4b4f-9a6f-1d7c9a8b3e22", frequency, mask, day)
                )
        connection.execute(
            "UPDATE actions SET series_id=?, occurrence_date='2026-10-15', status='skipped'",
            (series_id,),
        )
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE constraint failed"):
            connection.execute(
                "INSERT INTO actions(public_id,title,ownership,status,created_at_utc,"
                "updated_at_utc,series_id,occurrence_date) VALUES("
                "'5b1d0d0e-3f4c-4a3e-8f5e-0c6b8f7a2d12','Again','mine','open',"
                "'2026-10-15 00:00:00','2026-10-15 00:00:00',?,'2026-10-15')",
                (series_id,),
            )
        with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
            connection.execute("UPDATE actions SET status='archived'")
        connection.commit()
    command.upgrade(config, "head")  # Alembic check requires the current head, now 0024.
    command.check(config)

    command.downgrade(config, "20261014_0020")

    assert _query(path, "SELECT status, completed_at_utc FROM actions") == [
        ("completed", "2026-10-15 00:00:00")
    ]
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("UPDATE actions SET status='open', completed_at_utc=NULL")
        connection.commit()
    assert _rows(path, kept) == before
    assert _schema(path) == _schema(fresh)


def test_an_occurrence_outlives_the_one_it_follows(tmp_path: Path) -> None:
    path = tmp_path / "follows.sqlite3"
    command.upgrade(_alembic_config(path), "head")
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        series_id = connection.execute(
            _SERIES_INSERT, ("6c2e1e1f-4a5d-4b4f-9a6f-1d7c9a8b3e23", "daily", 0, None)
        ).lastrowid
        insert = (
            "INSERT INTO actions(public_id,title,ownership,status,created_at_utc,updated_at_utc,"
            "series_id,occurrence_date,follows_action_id) VALUES(?,'Water plants','mine','open',"
            "'2026-10-15 00:00:00','2026-10-15 00:00:00',?,?,?)"
        )
        first = connection.execute(
            insert, ("7a0e8b9c-1d2e-4f30-9a4b-5c6d7e8f9a01", series_id, "2026-10-15", None)
        ).lastrowid
        connection.execute(
            insert, ("7a0e8b9c-1d2e-4f30-9a4b-5c6d7e8f9a02", series_id, "2026-10-16", first)
        )
        connection.execute("DELETE FROM actions WHERE id=?", (first,))
        connection.commit()
    assert _query(path, "SELECT occurrence_date, follows_action_id FROM actions") == [
        ("2026-10-16", None)
    ]


async def test_migrated_database_creates_upgrades_and_always_disposes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "new" / "mailbrief.sqlite3"
    disposed: list[Database] = []
    real_dispose = Database.dispose

    async def dispose(self: Database) -> None:
        disposed.append(self)
        await real_dispose(self)

    monkeypatch.setattr(Database, "dispose", dispose)
    async with migrated_database(path):
        assert "alembic_version" in table_names(path)
    with pytest.raises(LookupError):
        async with migrated_database(path):
            raise LookupError
    assert len(disposed) == 2  # Once after the block ends, once after it fails.


async def test_migrated_database_skips_an_upgrade_already_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    upgraded: list[Path] = []
    monkeypatch.setattr("mailbrief.storage.migrate.upgrade_database", upgraded.append)
    path = tmp_path / "mailbrief.sqlite3"
    async with migrated_database(path, upgrade=False):
        pass
    assert upgraded == []
    async with migrated_database(path):
        pass
    assert upgraded == [path]


_DEADLINE_INSERT = (
    "INSERT INTO actions(public_id,title,ownership,status,created_at_utc,updated_at_utc,"
    "deadline_text,deadline_precision,deadline_date,deadline_timezone)"
    " VALUES(?,?,'mine','open','2026-10-15 00:00:00','2026-10-15 00:00:00',?,?,?,?)"
)


def test_owner_deadlines_mark_every_existing_deadline_as_the_email_s(tmp_path: Path) -> None:
    path = tmp_path / "deadlines.sqlite3"
    config = _alembic_config(path)
    command.upgrade(config, "20261016_0022")
    with closing(sqlite3.connect(path)) as connection:
        for number, (text, precision, day) in enumerate(
            (
                ("by Friday", "date", "2026-10-02"),
                ("soon", "unresolved", None),
                (None, "none", None),
            )
        ):
            connection.execute(
                _DEADLINE_INSERT,
                (
                    f"5b1d0d0e-3f4c-4a3e-8f5e-0c6b8f7a2d2{number}",
                    f"Task {number}",
                    text,
                    precision,
                    day,
                    None if day is None else "America/Toronto",
                ),
            )
        connection.commit()
    kept = ("actions",)
    before = _rows(path, kept)
    fresh = tmp_path / "fresh-0022.sqlite3"
    command.upgrade(_alembic_config(fresh), "20261016_0022")

    command.upgrade(config, "20261020_0023")

    assert _earlier_columns(_rows(path, kept), before) == before
    assert _query(
        path, "SELECT deadline_origin, stated_deadline_precision FROM actions ORDER BY id"
    ) == [("email", "none"), ("email", "none"), (None, "none")]
    with closing(sqlite3.connect(path)) as connection:
        for statement in (
            "UPDATE actions SET deadline_origin='ai' WHERE id=1",
            "UPDATE actions SET deadline_origin=NULL WHERE id=1",
            "UPDATE actions SET deadline_origin='owner' WHERE id=3",
            "UPDATE actions SET stated_deadline_precision='soon' WHERE id=1",
        ):
            with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
                connection.execute(statement)
        # The owner moved the first task's deadline to Monday, as the app stores it.
        connection.execute(
            "UPDATE actions SET deadline_origin='owner', deadline_text=NULL,"
            " deadline_date='2026-10-05', stated_deadline_text='by Friday',"
            " stated_deadline_precision='date', stated_deadline_date='2026-10-02',"
            " stated_deadline_timezone='America/Toronto' WHERE id=1"
        )
        # And gave the third, which had none, a time: 17:00 in Toronto.
        connection.execute(
            "UPDATE actions SET deadline_origin='owner', deadline_precision='datetime',"
            " deadline_date='2026-10-16', deadline_at_utc='2026-10-16 21:00:00.000000',"
            " deadline_timezone='America/Toronto' WHERE id=3"
        )
        connection.commit()
    command.upgrade(config, "head")  # Alembic check requires the current head, now 0024.
    command.check(config)

    command.downgrade(config, "20261016_0022")

    # Older versions read the owner's deadline as an ordinary dated one, its date as its text,
    # or for a time, its UTC time.
    assert _query(
        path, "SELECT deadline_text, deadline_precision, deadline_date FROM actions WHERE id=1"
    ) == [("2026-10-05", "date", "2026-10-05")]
    assert _query(path, "SELECT deadline_text, deadline_precision FROM actions WHERE id=3") == [
        ("2026-10-16 21:00 UTC", "datetime")
    ]
    assert len(_query(path, "SELECT id FROM actions")) == 3
    assert _schema(path) == _schema(fresh)


def test_waiting_people_backfill_waits_from_creation_and_downgrade_keeps_tasks(
    tmp_path: Path,
) -> None:
    """0024 (B08) adds who a task waits on or is for, and since when a waiting one waits:
    from its creation for existing ones, as earlier versions showed it."""
    path = tmp_path / "waiting.sqlite3"
    config = _alembic_config(path)
    command.upgrade(config, "20261020_0023")
    with closing(sqlite3.connect(path)) as connection:
        for number, (ownership, created) in enumerate(
            (("mine", "2026-10-15 09:00:00"), ("waiting_for", "2026-10-12 08:30:00"))
        ):
            connection.execute(
                "INSERT INTO actions(public_id,title,ownership,status,created_at_utc,"
                "updated_at_utc) VALUES(?,?,?,'open',?,?)",
                (f"5b1d0d0e-3f4c-4a3e-8f5e-0c6b8f7a2d3{number}", f"Task {number}", ownership)
                + (created, created),
            )
        connection.execute(
            _SERIES_INSERT, ("6c2e1e1f-4a5d-4b4f-9a6f-1d7c9a8b3e31", "daily", 0, None)
        )
        connection.commit()
    kept = ("actions", "action_series")
    before = _rows(path, kept)
    fresh = tmp_path / "fresh-0023.sqlite3"
    command.upgrade(_alembic_config(fresh), "20261020_0023")

    command.upgrade(config, "20261023_0024")

    assert _earlier_columns(_rows(path, kept), before) == before
    assert _query(
        path, "SELECT ownership, person, person_key, waiting_since_utc FROM actions ORDER BY id"
    ) == [("mine", None, None, None), ("waiting_for", None, None, "2026-10-12 08:30:00")]
    indexes = _schema(path)["actions"]["indexes"]
    assert isinstance(indexes, set) and ("ix_actions_person_key", ("person_key",)) in indexes
    with closing(sqlite3.connect(path)) as connection:
        for statement in (
            "UPDATE actions SET person='Alex' WHERE id=2",  # No key.
            "UPDATE actions SET person_key='alex' WHERE id=2",  # No name.
            f"UPDATE actions SET person='{'a' * 121}', person_key='{'a' * 121}' WHERE id=2",
            "UPDATE actions SET person='', person_key='' WHERE id=2",
            "UPDATE actions SET waiting_since_utc=NULL WHERE id=2",
            "UPDATE actions SET waiting_since_utc='2026-10-15 09:00:00' WHERE id=1",
            "UPDATE actions SET ownership='waiting_for' WHERE id=1",
            f"UPDATE action_series SET person='{'a' * 121}'",
        ):
            with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
                connection.execute(statement)
        connection.execute("UPDATE actions SET person='Alex', person_key='alex' WHERE id=2")
        connection.execute("UPDATE action_series SET person='Sam'")
        connection.commit()
    command.upgrade(config, "head")  # Alembic check requires the current head.
    command.check(config)

    command.downgrade(config, "20261020_0023")

    assert _rows(path, kept) == before
    assert _schema(path) == _schema(fresh)


def test_owner_records_have_no_account_key_and_receipts_no_key_to_what_they_made(
    tmp_path: Path,
) -> None:
    """Owner records survive account deletion, and retry receipts survive the removal of the
    record they created, so neither may hold a key to an account or to that record."""
    path = tmp_path / "head.sqlite3"
    upgrade_database(path)
    receipts = ("task_commands", "note_commands", "metric_commands", "dashboard_commands")
    for table in receipts:
        assert _foreign_keys(path, table) == set(), table
    assert _foreign_keys(path, "life_areas") == set()
    assert _foreign_keys(path, "projects") == {
        ("life_areas", "area_public_id", "public_id", "SET NULL")
    }
    assert _foreign_keys(path, "drafts") == {
        ("actions", "action_id", "id", "SET NULL"),
        ("projects", "project_public_id", "public_id", "SET NULL"),
    }
    assert _foreign_keys(path, "work_blocks") == {("actions", "action_id", "id", "CASCADE")}
    with closing(sqlite3.connect(path)) as connection:
        # Activity keeps project and area IDs as snapshots, with no key to either.
        activity = {
            str(row[2]) for row in connection.execute("PRAGMA foreign_key_list('action_activity')")
        }
    assert activity == {"actions"}


@pytest.mark.parametrize("checkpoint", ["20261231_0042", "20261231_0043"], ids=["GA", "GB"])
def test_pre_plural_backup_survives_upgrade_and_restore(tmp_path: Path, checkpoint: str) -> None:
    """Check the actual pre-event schema before exercising today's upgrade and restore."""
    from mailbrief.storage.backup import create_backup
    from mailbrief.storage.recovery import inspect_backup, restore_backup

    path = tmp_path / "original.sqlite3"
    config = _alembic_config(path)
    command.upgrade(config, "20261114_0040")
    _seed_before_actions(path)
    before = _rows(path, _OLD_ROWS)
    command.upgrade(config, checkpoint)
    columns = {row[1] for row in _query(path, "PRAGMA table_info(analyses)")}
    assert "events_json" not in columns
    has_proof = checkpoint == "20261231_0043"
    assert ("verification" in columns) == has_proof
    with closing(sqlite3.connect(path)) as connection:
        connection.execute(
            "INSERT INTO ai_consents(account_id,provider,disclosure_version,granted_at_utc,"
            "auto_send_limit,auto_send_granted_at_utc) VALUES"
            "(1,'groq','1','2026-09-25 00:00:00',3,'2026-09-25 00:00:00')"
        )
        if has_proof:
            connection.execute("UPDATE analyses SET verification=?", ("a" * 64,))
        connection.commit()
    archive = tmp_path / "checkpoint.zip"
    create_backup(path, archive)
    assert inspect_backup(archive).schema_revisions == (checkpoint,)
    command.upgrade(config, "head")
    restored = tmp_path / "restored.sqlite3"
    restore_backup(archive, restored)
    head = ScriptDirectory.from_config(config).get_current_head()
    for copy in (path, restored):
        assert _query(copy, "SELECT version_num FROM alembic_version") == [(head,)]
        assert _query(copy, "PRAGMA foreign_key_check") == []
        assert _earlier_columns(_rows(copy, _OLD_ROWS), before) == before
        assert _query(copy, "SELECT events_json FROM analyses") == [(None,)]
    assert _query(path, "SELECT grant_epoch,auto_send_limit FROM ai_consents") == [(1, 3)]
    assert _query(path, "SELECT verification FROM analyses") == [("a" * 64 if has_proof else None,)]
    assert _query(restored, "SELECT grant_epoch,auto_send_limit FROM ai_consents") == [(2, 0)]
    assert _query(restored, "SELECT verification FROM analyses") == [(None,)]


def test_populated_0040_keeps_digest_and_decisions_without_new_authority(tmp_path: Path) -> None:
    from datetime import date

    from mailbrief.services.proposals import ProposalService
    from mailbrief.storage.repositories import DigestRepository

    path = tmp_path / "before-recovery.sqlite3"
    config = _alembic_config(path)
    command.upgrade(config, "20261114_0040")
    _seed_before_actions(path)
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute(
            "INSERT INTO ai_consents(account_id,provider,disclosure_version,granted_at_utc) "
            "VALUES(1,'groq','1','2026-09-25 00:00:00')"
        )
        connection.execute(
            "INSERT INTO actions(public_id,title,ownership,status,created_at_utc,updated_at_utc) "
            "VALUES('0c5e2c1d-6b8e-4f55-9d0e-2a7f3b9c1e44','Approve it','mine','open',"
            "'2026-09-27 00:00:00','2026-09-27 00:00:00')"
        )
        connection.execute(
            "INSERT INTO action_sources(action_id,message_id,provider_message_id,subject,"
            "sender_address,web_link,received_at_utc,provider,provider_account_id,"
            "provider_thread_id) "
            "VALUES(1,1,'message-1','Subject','sender@example.com','https://example.com',"
            "'2026-09-25 00:00:00','gmail','account-1','thread-1')"
        )
        connection.executemany(_PROPOSAL, [(1, "cancelled"), (1, "delivered")])
        connection.execute("UPDATE action_proposals SET provider_thread_id='thread-1'")
        connection.execute(
            "UPDATE action_proposals SET state='dismissed', "
            "decided_at_utc='2026-09-30 13:00:00' WHERE id=2"
        )
        connection.commit()
    kept = (*_OLD_ROWS, "ai_consents", "actions", "action_sources", "action_proposals")
    before = _rows(path, kept)
    counts = {name: len(rows) for name, rows in before.items()}
    assert counts == {**dict.fromkeys(kept, 1), "action_proposals": 2}

    command.upgrade(config, "head")
    after = _rows(path, kept)
    assert {name: len(rows) for name, rows in after.items()} == counts
    assert _earlier_columns(after, before) == before
    assert _query(path, "SELECT grant_epoch,auto_send_limit FROM ai_consents") == [(1, 0)]
    assert _query(path, "SELECT deadline_confirmed_at_utc FROM action_sources") == [(None,)]
    assert _query(path, "SELECT repeat_keys FROM action_proposals") == [(None,), (None,)]
    assert _query(path, "SELECT generation,derivation_state FROM digests") == [(None, None)]
    assert _query(path, "SELECT basis_revision,state FROM action_proposals ORDER BY id") == [
        (None, "pending"),
        (None, "dismissed"),
    ]
    assert _query(path, "PRAGMA foreign_key_check") == []

    async def read() -> None:
        database = Database.from_path(path)
        try:
            async with database.session() as session:
                digest = await DigestRepository(session).get_for_account_date(
                    "me@example.com", date(2026, 9, 25)
                )
                assert digest is not None and digest.coverage is not None
                assert digest.coverage.analyzed == 1
                assert [(item.message_key, item.summary) for item in digest.items] == [
                    ("message-1", "Approve the proposal.")
                ]
                assert not await ProposalService(session).pending()
        finally:
            await database.dispose()

    asyncio.run(read())
