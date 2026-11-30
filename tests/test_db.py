import sqlite3

import pytest


def test_wal_and_migrations(store):
    assert store.journal_mode().lower() == "wal"
    assert store.schema_version() >= 1
    # idempotent
    assert store.migrate() == store.schema_version()


def test_history_is_append_only(store):
    store.conn.execute("INSERT INTO event_history (event_id, observed_at, field_name, parser_version) "
                       "VALUES ('X','2026-01-01T00:00:00Z','f','1')")
    store.conn.commit()
    with pytest.raises(sqlite3.IntegrityError):
        store.conn.execute("UPDATE event_history SET new_value='y'")
    with pytest.raises(sqlite3.IntegrityError):
        store.conn.execute("DELETE FROM event_history")


def test_budget(store):
    assert store.budget_use("bls_api", "2026-11-30", 2)
    assert store.budget_use("bls_api", "2026-11-30", 2)
    assert not store.budget_use("bls_api", "2026-11-30", 2)
