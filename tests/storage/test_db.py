"""SQLite schema, connections, transactions, and migrations.

Merged from `test_db.py`, `test_migrations.py`.
"""

from __future__ import annotations

import os
import sqlite3
import stat
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from quartz.storage import (
    Migration,
    MigrationError,
    QuartzDB,
    StorageError,
    apply_migrations,
    default_db_path,
)
from quartz.storage.migrations import CURRENT_SCHEMA_VERSION

# --- from test_db.py ---

class TestDefaultDbPath:
    def test_defaults_to_home_quartz_db(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.delenv("QUARTZ_DB_PATH", raising=False)
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
        assert default_db_path() == (tmp_path / ".quartz" / "quartz.db").resolve()

    def test_honors_env_override_and_strips_whitespace(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        custom = tmp_path / "custom" / "state.db"
        monkeypatch.setenv("QUARTZ_DB_PATH", f"  {custom}  ")
        assert default_db_path() == custom.resolve()

    def test_blank_env_override_falls_back_to_default(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("QUARTZ_DB_PATH", "   ")
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
        assert default_db_path() == (tmp_path / ".quartz" / "quartz.db").resolve()


class TestQuartzDbLifecycle:
    def test_fresh_db_creates_file_wal_pragmas_permissions_and_schema(self, tmp_path: Path) -> None:
        db_path = tmp_path / "nested" / "quartz.db"
        with QuartzDB(db_path) as db:
            assert db_path.is_file()
            assert stat.S_IMODE(db_path.stat().st_mode) == 0o600
            assert stat.S_IMODE(db_path.parent.stat().st_mode) == 0o700

            conn = db.read_connection()
            journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            foreign_keys = conn.execute("PRAGMA foreign_keys").fetchone()[0]
            busy_timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
            assert str(journal_mode).lower() == "wal"
            assert foreign_keys == 1
            assert busy_timeout >= 5000

            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
                ).fetchall()
            }
            expected_tables = {
                "schema_migrations",
                "meta",
                "sessions_index",
                "sessions_fts",
                "usage_events",
            }
            assert expected_tables.issubset(tables)
            # Legacy web push & dead tables are dropped by v10/v11.
            assert {
                "push_subscriptions",
                "push_config",
                "sidebar_state",
                "attached_files",
                "audit_log",
            }.isdisjoint(tables)
            assert db.schema_version >= 11
            assert db.health_check() is True

    def test_fts5_search_works_on_sessions_fts(self, tmp_path: Path) -> None:
        db_path = tmp_path / "quartz.db"
        with QuartzDB(db_path) as db:
            with db.write_transaction() as conn:
                conn.execute(
                    "INSERT INTO sessions_fts (session_id, title, content) VALUES (?, ?, ?)",
                    ("sess-1", "SQLite Migration", "Migrate bots and sidebar to WAL mode"),
                )
                conn.execute(
                    "INSERT INTO sessions_fts (session_id, title, content) VALUES (?, ?, ?)",
                    ("sess-2", "Frontend Tiling", "Dynamic four pane window layout"),
                )

            rows = db.read_connection().execute(
                "SELECT session_id FROM sessions_fts WHERE sessions_fts MATCH ?",
                ("WAL",),
            ).fetchall()
            assert [row["session_id"] for row in rows] == ["sess-1"]

    def test_write_transaction_commits_and_rolls_back_on_error(self, tmp_path: Path) -> None:
        db_path = tmp_path / "quartz.db"
        with QuartzDB(db_path) as db:
            with db.write_transaction() as conn:
                conn.execute(
                    "INSERT INTO meta (key, value, updated_at) VALUES (?, ?, ?)",
                    ("k1", "v1", 1.0),
                )

            with pytest.raises(RuntimeError, match="boom"), db.write_transaction() as conn:
                conn.execute(
                    "INSERT INTO meta (key, value, updated_at) VALUES (?, ?, ?)",
                    ("k2", "v2", 2.0),
                )
                raise RuntimeError("boom")

            rows = db.read_connection().execute("SELECT key, value FROM meta ORDER BY key").fetchall()
            assert [(r["key"], r["value"]) for r in rows] == [("k1", "v1")]

    def test_nested_write_transaction_uses_savepoints(self, tmp_path: Path) -> None:
        db_path = tmp_path / "quartz.db"
        with QuartzDB(db_path) as db:
            with db.write_transaction() as outer:
                outer.execute(
                    "INSERT INTO meta (key, value, updated_at) VALUES (?, ?, ?)",
                    ("outer", "ok", 1.0),
                )
                with pytest.raises(ValueError, match="inner fail"), db.write_transaction() as inner:
                    inner.execute(
                        "INSERT INTO meta (key, value, updated_at) VALUES (?, ?, ?)",
                        ("inner_bad", "no", 2.0),
                    )
                    raise ValueError("inner fail")
                with db.write_transaction() as inner_ok:
                    inner_ok.execute(
                        "INSERT INTO meta (key, value, updated_at) VALUES (?, ?, ?)",
                        ("inner_good", "yes", 3.0),
                    )

            rows = db.read_connection().execute("SELECT key, value FROM meta ORDER BY key").fetchall()
            assert [(r["key"], r["value"]) for r in rows] == [
                ("inner_good", "yes"),
                ("outer", "ok"),
            ]

    def test_corrupt_file_raises_storage_error(self, tmp_path: Path) -> None:
        db_path = tmp_path / "corrupt.db"
        db_path.write_bytes(b"definitely not a valid sqlite database header")
        with pytest.raises(StorageError, match=r"corrupt\.db"):
            QuartzDB(db_path)

    def test_operations_on_closed_db_raise_storage_error(self, tmp_path: Path) -> None:
        db = QuartzDB(tmp_path / "quartz.db")
        db.close()
        # Closing twice is idempotent
        db.close()
        with pytest.raises(StorageError, match="closed"):
            db.read_connection()
        with pytest.raises(StorageError, match="closed"), db.write_transaction():
            pass
        assert db.health_check() is False

    def test_wal_checkpoint_returns_frame_tuple(self, tmp_path: Path) -> None:
        with QuartzDB(tmp_path / "chk.db") as db:
            with db.write_transaction() as conn:
                conn.execute("INSERT INTO meta (key, value, updated_at) VALUES ('a', 'b', 1.0)")
            busy, log_frames, checkpointed = db.wal_checkpoint("TRUNCATE")
            assert busy == 0
            assert log_frames >= 0
            assert checkpointed >= 0


class TestQuartzDbConcurrency:
    def test_multithreaded_atomic_increments_zero_lost_updates(self, tmp_path: Path) -> None:
        db_path = tmp_path / "concurrent.db"
        num_threads = 8
        increments_per_thread = 25

        with QuartzDB(db_path) as db:
            with db.write_transaction() as conn:
                conn.execute(
                    "INSERT INTO meta (key, value, updated_at) VALUES ('counter', '0', 0.0)"
                )

            errors: list[BaseException] = []
            barrier = threading.Barrier(num_threads)

            def worker() -> None:
                try:
                    barrier.wait()
                    for _ in range(increments_per_thread):
                        with db.write_transaction() as conn:
                            cur = int(
                                conn.execute("SELECT value FROM meta WHERE key = 'counter'").fetchone()[0]
                            )
                            conn.execute(
                                "UPDATE meta SET value = ?, updated_at = updated_at + 1 WHERE key = 'counter'",
                                (str(cur + 1),),
                            )
                except BaseException as exc:  # pragma: no cover - surfaced by assertion
                    errors.append(exc)

            threads = [threading.Thread(target=worker) for _ in range(num_threads)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=30.0)
                assert not t.is_alive()

            assert errors == []
            final = int(
                db.read_connection().execute("SELECT value FROM meta WHERE key = 'counter'").fetchone()[0]
            )
            assert final == num_threads * increments_per_thread

    def test_multiprocess_wal_writers_zero_lost_updates(self, tmp_path: Path) -> None:
        db_path = tmp_path / "multiproc.db"
        with QuartzDB(db_path) as db, db.write_transaction() as conn:
            conn.execute(
                "INSERT INTO meta (key, value, updated_at) VALUES ('mp_counter', '0', 0.0)"
            )

        script = "\n".join(
            [
                "from pathlib import Path",
                "import sys",
                "from quartz.storage import QuartzDB",
                "p = Path(sys.argv[1])",
                "n = int(sys.argv[2])",
                "with QuartzDB(p) as db:",
                "    for _ in range(n):",
                "        with db.write_transaction() as c:",
                "            cur = int(c.execute(\"SELECT value FROM meta WHERE key='mp_counter'\").fetchone()[0])",
                "            c.execute(\"UPDATE meta SET value=? WHERE key='mp_counter'\", (str(cur + 1),))",
            ]
        )
        env = os.environ.copy()
        src_root = str(Path(__file__).resolve().parents[2] / "src")
        env["PYTHONPATH"] = f"{src_root}{os.pathsep}{env.get('PYTHONPATH', '')}"

        procs = [
            subprocess.Popen(
                [sys.executable, "-c", script, str(db_path), "20"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
            for _ in range(3)
        ]
        for proc in procs:
            out, err = proc.communicate(timeout=30.0)
            assert proc.returncode == 0, f"worker failed: {out} {err}"

        with QuartzDB(db_path) as db:
            final = int(
                db.read_connection()
                .execute("SELECT value FROM meta WHERE key = 'mp_counter'")
                .fetchone()[0]
            )
            assert final == 60

    def test_dead_worker_thread_connections_reaped_and_cross_thread_close_succeeds(
        self, tmp_path: Path
    ) -> None:
        db = QuartzDB(tmp_path / "threads.db")
        worker_conns: list[object] = []

        def _worker() -> None:
            conn = db.read_connection()
            assert conn.execute("SELECT 1").fetchone()[0] == 1
            worker_conns.append(conn)

        threads = [threading.Thread(target=_worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)

        # Once worker threads exit, active_connection_count reaps them leaving only main thread's conn.
        assert db.active_connection_count() == 1

        # Also verify close() cleanly closes a connection created on another still-alive thread.
        ready = threading.Event()
        release = threading.Event()
        other_conn_holder: list[object] = []

        def _live_worker() -> None:
            other_conn_holder.append(db.read_connection())
            ready.set()
            release.wait(timeout=5.0)

        live_thread = threading.Thread(target=_live_worker)
        live_thread.start()
        assert ready.wait(timeout=5.0)
        assert db.active_connection_count() == 2

        db.close()
        release.set()
        live_thread.join(timeout=5.0)
        assert db.closed is True
        # The other thread's sqlite3.Connection must actually be closed (executing raises ProgrammingError).
        with pytest.raises(sqlite3.ProgrammingError):
            other_conn_holder[0].execute("SELECT 1")  # type: ignore[attr-defined]

    def test_write_transaction_rolls_back_on_commit_error(self, tmp_path: Path) -> None:
        db = QuartzDB(tmp_path / "commit_err.db")
        try:
            with db.write_transaction() as conn:
                conn.execute("PRAGMA defer_foreign_keys = ON")
                conn.execute("CREATE TABLE parent (id INTEGER PRIMARY KEY)")
                conn.execute("CREATE TABLE child (id INTEGER PRIMARY KEY, pid INTEGER REFERENCES parent(id) DEFERRABLE INITIALLY DEFERRED)")

            # Violate deferred FK so INSERT succeeds and COMMIT raises IntegrityError.
            with pytest.raises(sqlite3.IntegrityError), db.write_transaction() as conn:
                conn.execute("INSERT INTO child (id, pid) VALUES (1, 999)")

            # Connection must not be left in an open transaction.
            assert db.read_connection().in_transaction is False
            with db.write_transaction() as conn:
                conn.execute("INSERT INTO parent (id) VALUES (1)")
            assert db.read_connection().execute("SELECT COUNT(*) FROM parent").fetchone()[0] == 1
        finally:
            db.close()


# --- from test_migrations.py ---

class TestMigrations:
    def test_reopening_db_is_idempotent_and_preserves_data(self, tmp_path: Path) -> None:
        db_path = tmp_path / "quartz.db"
        with QuartzDB(db_path) as db:
            initial_version = db.schema_version
            with db.write_transaction() as conn:
                conn.execute(
                    "INSERT INTO meta (key, value, updated_at) VALUES (?, ?, ?)",
                    ("keep", "me", 1.0),
                )

        with QuartzDB(db_path) as db2:
            assert db2.schema_version == initial_version
            assert initial_version >= 5
            cols = {
                str(r[1])
                for r in db2.read_connection().execute("PRAGMA table_info(sessions_index)").fetchall()
            }
            assert {"message_count", "last_user_preview", "content_chars", "inode"}.issubset(cols)
            indexes = {
                r[0]
                for r in db2.read_connection()
                .execute("SELECT name FROM sqlite_master WHERE type='index'")
                .fetchall()
            }
            assert "idx_usage_events_session_ts" in indexes
            row = db2.read_connection().execute("SELECT value FROM meta WHERE key = 'keep'").fetchone()
            assert row is not None
            assert row["value"] == "me"

    def test_custom_incremental_migrations_run_once_in_order(self, tmp_path: Path) -> None:
        db_path = tmp_path / "custom.db"
        calls: list[int] = []

        def m1(conn: sqlite3.Connection) -> None:
            calls.append(1)
            conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT NOT NULL)")

        def m2(conn: sqlite3.Connection) -> None:
            calls.append(2)
            conn.execute("ALTER TABLE items ADD COLUMN tag TEXT NOT NULL DEFAULT ''")

        v1 = (Migration(1, "create_items", m1),)
        with QuartzDB(db_path, migrations=v1) as db:
            assert db.schema_version == 1
            assert calls == [1]

        v2 = (Migration(1, "create_items", m1), Migration(2, "add_tag", m2))
        with QuartzDB(db_path, migrations=v2) as db:
            assert db.schema_version == 2
            assert calls == [1, 2]
            with db.write_transaction() as conn:
                conn.execute("INSERT INTO items (id, name, tag) VALUES (1, 'a', 't')")
            row = db.read_connection().execute("SELECT name, tag FROM items WHERE id = 1").fetchone()
            assert (row["name"], row["tag"]) == ("a", "t")

        # Reopening at v2 must not re-run either migration
        with QuartzDB(db_path, migrations=v2) as db:
            assert db.schema_version == 2
            assert calls == [1, 2]

    def test_failed_migration_rolls_back_completely(self, tmp_path: Path) -> None:
        db_path = tmp_path / "rollback.db"

        def m1(conn: sqlite3.Connection) -> None:
            conn.execute("CREATE TABLE t1 (id INTEGER PRIMARY KEY)")

        def m2_broken(conn: sqlite3.Connection) -> None:
            conn.execute("CREATE TABLE t2 (id INTEGER PRIMARY KEY)")
            conn.execute("INSERT INTO t1 (id) VALUES (1)")
            raise RuntimeError("migration exploded")

        migs = (Migration(1, "init", m1), Migration(2, "broken", m2_broken))
        with pytest.raises(MigrationError, match="broken"):
            QuartzDB(db_path, migrations=migs)

        # Verify v1 remained intact and v2 was completely rolled back
        with QuartzDB(db_path, migrations=(Migration(1, "init", m1),)) as db:
            assert db.schema_version == 1
            tables = {
                r[0]
                for r in db.read_connection()
                .execute("SELECT name FROM sqlite_master WHERE type='table'")
                .fetchall()
            }
            assert "t1" in tables
            assert "t2" not in tables
            assert db.read_connection().execute("SELECT COUNT(*) FROM t1").fetchone()[0] == 0

    def test_v11_drops_legacy_tables_left_by_older_schema(self, tmp_path: Path) -> None:
        db_path = tmp_path / "quartz.db"
        # Seed a simulated pre-v11 database containing legacy tables.
        conn = sqlite3.connect(db_path)
        try:
            conn.executescript(
                """
                CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at REAL NOT NULL);
                INSERT INTO schema_migrations (version, name, applied_at) VALUES (9, 'legacy_v9', 1.0);
                CREATE TABLE push_subscriptions (endpoint TEXT PRIMARY KEY);
                CREATE TABLE push_config (singleton INTEGER PRIMARY KEY);
                CREATE TABLE sidebar_state (singleton INTEGER PRIMARY KEY);
                CREATE TABLE attached_files (file_id TEXT PRIMARY KEY);
                CREATE TABLE audit_log (id INTEGER PRIMARY KEY);
                CREATE TABLE bots (id TEXT PRIMARY KEY);
                """
            )
            conn.commit()
        finally:
            conn.close()

        with QuartzDB(db_path) as db:
            assert db.schema_version == CURRENT_SCHEMA_VERSION
            tables = {
                r[0]
                for r in db.read_connection().execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            assert {
                "push_subscriptions",
                "push_config",
                "sidebar_state",
                "attached_files",
                "audit_log",
                "bots",
            }.isdisjoint(tables)

    def test_newer_database_schema_version_fails_closed(self, tmp_path: Path) -> None:
        db_path = tmp_path / "future.db"
        v2 = (
            Migration(1, "init", "CREATE TABLE t1 (id INTEGER PRIMARY KEY);"),
            Migration(2, "v2", "CREATE TABLE t2 (id INTEGER PRIMARY KEY);"),
        )
        with QuartzDB(db_path, migrations=v2) as db:
            assert db.schema_version == 2

        v1_only = (Migration(1, "init", "CREATE TABLE t1 (id INTEGER PRIMARY KEY);"),)
        with pytest.raises(MigrationError, match="newer"):
            QuartzDB(db_path, migrations=v1_only)

    def test_non_monotonic_migration_versions_rejected(self, tmp_path: Path) -> None:
        bad = (
            Migration(2, "two", "CREATE TABLE t2 (id INTEGER PRIMARY KEY);"),
            Migration(1, "one", "CREATE TABLE t1 (id INTEGER PRIMARY KEY);"),
        )
        with pytest.raises(MigrationError, match="strictly increasing"):
            QuartzDB(tmp_path / "bad.db", migrations=bad)

    def test_failed_sql_script_migration_rolls_back_earlier_statements(self, tmp_path: Path) -> None:
        db_path = tmp_path / "sql_rollback.db"
        bad_sql = """
            CREATE TABLE partial_tbl (id INTEGER PRIMARY KEY);
            INSERT INTO partial_tbl (id) VALUES (1);
            SELECT * FROM definitely_missing_table;
        """
        with pytest.raises(MigrationError, match="bad_sql"):
            QuartzDB(db_path, migrations=(Migration(1, "bad_sql", bad_sql),))

        with QuartzDB(db_path, migrations=()) as db:
            assert db.schema_version == 0
            tables = {
                r[0]
                for r in db.read_connection()
                .execute("SELECT name FROM sqlite_master WHERE type='table'")
                .fetchall()
            }
            assert "partial_tbl" not in tables

    def test_apply_migrations_twice_is_noop_and_preserves_data_and_version(
        self, tmp_path: Path
    ) -> None:
        db_path = tmp_path / "idempotent.db"
        with QuartzDB(db_path) as db:
            with db.write_transaction() as conn:
                conn.execute(
                    "INSERT INTO meta (key, value, updated_at) VALUES (?, ?, ?)",
                    ("persist_key", "persist_val", 42.0),
                )
            conn = db.read_connection()
            before_rows = conn.execute(
                "SELECT version, name, applied_at FROM schema_migrations ORDER BY version"
            ).fetchall()

            # Calling apply_migrations again on the same connection is a no-op.
            second_version = apply_migrations(conn)
            assert second_version == CURRENT_SCHEMA_VERSION
            assert db.schema_version == CURRENT_SCHEMA_VERSION

            after_rows = conn.execute(
                "SELECT version, name, applied_at FROM schema_migrations ORDER BY version"
            ).fetchall()
            assert [tuple(r) for r in after_rows] == [tuple(r) for r in before_rows]

            row = conn.execute("SELECT value FROM meta WHERE key = 'persist_key'").fetchone()
            assert row is not None
            assert row["value"] == "persist_val"

    def test_session_index_queries_use_expected_indexes(self, tmp_path: Path) -> None:
        db_path = tmp_path / "plans.db"
        with QuartzDB(db_path) as db:
            conn = db.read_connection()

            def _plan(sql: str, params: tuple[object, ...] = ()) -> list[str]:
                return [
                    str(r[3])
                    for r in conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
                ]

            dirty_plan = _plan(
                "SELECT session_id FROM sessions_index WHERE content_chars = ?",
                (-1,),
            )
            assert any(
                "USING COVERING INDEX idx_sessions_content_chars" in line for line in dirty_plan
            ), dirty_plan

            list_all_plan = _plan(
                "SELECT session_id, cwd, origin, name, title, updated_at "
                "FROM sessions_index WHERE has_messages = 1 AND cwd != '' "
                "ORDER BY updated_at DESC, session_id DESC LIMIT ?",
                (51,),
            )
            assert any(
                "USING INDEX idx_sessions_has_msg_updated" in line for line in list_all_plan
            ), list_all_plan
            assert not any("TEMP B-TREE" in line for line in list_all_plan), list_all_plan

            list_cwd_plan = _plan(
                "SELECT session_id, name, title, last_user_preview, message_count, updated_at "
                "FROM sessions_index WHERE has_messages = 1 AND cwd = ? "
                "ORDER BY updated_at DESC, session_id DESC",
                ("/tmp",),
            )
            assert any(
                "USING INDEX idx_sessions_has_msg_cwd_updated" in line for line in list_cwd_plan
            ), list_cwd_plan
            assert not any("TEMP B-TREE" in line for line in list_cwd_plan), list_cwd_plan

            resolve_plan = _plan(
                "SELECT session_id FROM sessions_index "
                "WHERE has_messages = 1 AND cwd = ? AND name = ? "
                "ORDER BY updated_at DESC, session_id DESC LIMIT 1",
                ("/tmp", "my-session"),
            )
            assert any(
                "USING COVERING INDEX idx_sessions_has_msg_cwd_name_updated" in line
                for line in resolve_plan
            ), resolve_plan
            assert not any("TEMP B-TREE" in line for line in resolve_plan), resolve_plan
