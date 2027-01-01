import json
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

import sys as _sys
from pathlib import Path as _Path
_SCRIPTS = str(_Path(__file__).resolve().parent.parent / "scripts")
if _SCRIPTS not in _sys.path:
    _sys.path.insert(0, _SCRIPTS)
import local_server


class TestLocalServerCore(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.tmpdir.name)
        self.server = local_server.create_server(
            base_dir=self.base_dir,
            port=0,
            online_checker=lambda: False,
        )
        self.host, self.port = self.server.server_address
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self.tmpdir.cleanup()

    def _get_json(self, path):
        url = f"http://{self.host}:{self.port}{path}"
        with urllib.request.urlopen(url, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_binds_to_loopback_only_and_health_reports_empty_db(self):
        self.assertEqual(self.host, "127.0.0.1")

        status, body = self._get_json("/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["mode"], "local")
        self.assertTrue(body["db_ready"])
        self.assertEqual(body["roles_count"], 0)
        self.assertEqual(body["pending_sync"], 0)
        self.assertEqual(body["failed_sync"], 0)
        self.assertIsNone(body["last_pull_at"])
        self.assertFalse(body["online_reachable"])

        expected_db = (self.base_dir / "data" / "zezo_local.db").resolve()
        self.assertEqual(Path(body["db_path"]).resolve(), expected_db)
        self.assertTrue(expected_db.exists())
        self.assertTrue((self.base_dir / "Backup").is_dir())
        self.assertTrue((self.base_dir / "logs" / "server.log").exists())

    def test_sqlite_schema_contains_all_11_system_tables_and_internal_tables_with_pragmas(self):
        db_path = self.base_dir / "data" / "zezo_local.db"
        conn = sqlite3.connect(str(db_path))
        try:
            journal_mode = conn.execute("PRAGMA journal_mode;").fetchone()[0].lower()
            synchronous = conn.execute("PRAGMA synchronous;").fetchone()[0]
            encoding = conn.execute("PRAGMA encoding;").fetchone()[0].upper()
            foreign_keys = conn.execute("PRAGMA foreign_keys;").fetchone()[0]
            busy_timeout = conn.execute("PRAGMA busy_timeout;").fetchone()[0]

            # Note: journal_mode & encoding persist on the DB file; synchronous, foreign_keys, busy_timeout
            # are per-connection, so verify them through the server's live connection as well.
            self.assertEqual(journal_mode, "wal")
            self.assertEqual(encoding, "UTF-8")
            self.assertIsNotNone(synchronous)
            self.assertIsNotNone(foreign_keys)
            self.assertIsNotNone(busy_timeout)

            live_pragmas = self.server.db.get_pragmas() if hasattr(self.server.db, "get_pragmas") else None
            self.assertIsNotNone(live_pragmas, "Expected LocalDatabase.get_pragmas() to expose active connection PRAGMAs")
            self.assertEqual(live_pragmas["journal_mode"].lower(), "wal")
            self.assertEqual(live_pragmas["synchronous"], 1)  # NORMAL
            self.assertEqual(live_pragmas["encoding"].upper(), "UTF-8")
            self.assertEqual(live_pragmas["foreign_keys"], 0)  # OFF
            self.assertEqual(live_pragmas["busy_timeout"], 5000)

            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table';"
                ).fetchall()
            }
            expected_pks = {
                "students": "code",
                "teachers": "nid",
                "contract_teachers": "nid",
                "system_roles": "role_key",
                "system_capsules": "id",
                "supervision": "id",
                "daily_logs": "id",
                "teacher_requests": "id",
                "primary_registration": "id",
                "reserve_exclusions": "id",
                "school_map": "id",
            }
            for table_name, pk_col in expected_pks.items():
                self.assertIn(table_name, tables)
                col_info = conn.execute(f'PRAGMA table_info("{table_name}");').fetchall()
                col_names = {c[1] for c in col_info}
                pk_cols = [c[1] for c in col_info if c[5] == 1]
                self.assertIn("_raw_json", col_names)
                self.assertEqual(pk_cols, [pk_col], f"Wrong PK for {table_name}")

            for internal_table in ("_sync_queue", "_sync_meta", "_backup_history"):
                self.assertIn(internal_table, tables)
        finally:
            conn.close()

    def test_health_reflects_roles_sync_counts_last_pull_and_online_status(self):
        db_path = self.base_dir / "data" / "zezo_local.db"
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute(
                'INSERT INTO system_roles (role_key, role_name, _raw_json, _updated_at) VALUES (?, ?, ?, ?)',
                ("super_admin", "مدير النظام", '{"role_key":"super_admin"}', "2026-12-31T10:00:00Z"),
            )
            conn.execute(
                "INSERT INTO _sync_queue (table_name, record_pk, operation, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                ("students", "101", "UPSERT", "pending", "2026-12-31T10:01:00Z", "2026-12-31T10:01:00Z"),
            )
            conn.execute(
                "INSERT INTO _sync_queue (table_name, record_pk, operation, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                ("students", "102", "DELETE", "pending", "2026-12-31T10:02:00Z", "2026-12-31T10:02:00Z"),
            )
            conn.execute(
                "INSERT INTO _sync_queue (table_name, record_pk, operation, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                ("teachers", "2990101", "UPSERT", "failed", "2026-12-31T10:03:00Z", "2026-12-31T10:03:00Z"),
            )
            conn.execute(
                "INSERT INTO _sync_meta (key, value, updated_at) VALUES (?, ?, ?)",
                ("last_pull_at", "2026-12-31T09:00:00Z", "2026-12-31T09:00:00Z"),
            )
            conn.commit()
        finally:
            conn.close()

        self.server.online_checker = lambda: True
        status, body = self._get_json("/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(body["roles_count"], 1)
        self.assertEqual(body["pending_sync"], 2)
        self.assertEqual(body["failed_sync"], 1)
        self.assertEqual(body["last_pull_at"], "2026-12-31T09:00:00Z")
        self.assertTrue(body["online_reachable"])

    def test_refuses_non_loopback_host_in_config(self):
        cfg_file = self.base_dir / "config.json"
        cfg_file.write_text(json.dumps({"host": "0.0.0.0", "port": 3000}), encoding="utf-8")
        with self.assertRaises(ValueError):
            local_server.load_config(self.base_dir, cfg_file)

    def test_static_server_blocks_runtime_and_config_paths(self):
        (self.base_dir / "config.json").write_text('{"secret":"nope"}', encoding="utf-8")
        nested_dir = self.base_dir / "nested"
        nested_dir.mkdir(exist_ok=True)
        (nested_dir / "school.db").write_bytes(b"sqlite")
        self.server.config["db_path_resolved"] = (nested_dir / "school.db").resolve()
        for blocked in (
            "/data/zezo_local.db",
            "/DATA/zezo_local.db",
            "/logs/server.log",
            "/config.json",
            "/./config.json",
            "/Config.JSON",
            "/local_server.py",
            "/./local_server.py",
            "/./config.example.json",
            "/nested/school.db",
        ):
            url = f"http://{self.host}:{self.port}{blocked}"
            with self.assertRaises(urllib.error.HTTPError, msg=f"Should block {blocked}") as ctx:
                urllib.request.urlopen(url, timeout=5)
            self.assertEqual(ctx.exception.code, 403, f"Expected 403 for {blocked}")

    def test_rotating_logger_scrubs_credentials(self):
        log_path = self.base_dir / "logs" / "scrub_test.log"
        logger = local_server.setup_logger(log_path, logger_name="test_scrub", max_bytes=400, backup_count=12)
        try:
            logger.info('payload={"plain_password":"SUPER_SECRET_PLAIN","password":"MY_PASS_123","user":"admin"}')
            logger.info('numeric={"password": 123456, "plain_password": 999988, "user":"admin"}')
            logger.info('unquoted_key password="QUOTED SECRET PASS" plain_password=\'SINGLE QUOTED SECRET\'')
            logger.info("dict_args %s", {"plain_password": "DICT_PLAIN_SECRET", "apikey": "KEY_XYZ_999"})
            logger.info("headers Authorization: Bearer JWT_SECRET_TOKEN apikey: ANOTHER_KEY_888")
            logger.info("query /rest/v1/system_roles?apikey=QUERY_KEY_777&password=QUERY_PASS_666")
            # Emit extra lines to trigger log rotation
            for i in range(10):
                logger.info("rotation filler line %d plain_password=ROTATED_SECRET_%d", i, i)
            for handler in logger.handlers:
                handler.flush()
        finally:
            for handler in list(logger.handlers):
                logger.removeHandler(handler)
                handler.close()

        log_files = sorted(log_path.parent.glob("scrub_test.log*"))
        self.assertGreaterEqual(len(log_files), 2, "Expected RotatingFileHandler to rotate log files")
        combined = "\n".join(p.read_text(encoding="utf-8") for p in log_files)
        for secret in (
            "SUPER_SECRET_PLAIN",
            "MY_PASS_123",
            "123456",
            "999988",
            "QUOTED SECRET PASS",
            "SINGLE QUOTED SECRET",
            "DICT_PLAIN_SECRET",
            "KEY_XYZ_999",
            "JWT_SECRET_TOKEN",
            "ANOTHER_KEY_888",
            "QUERY_KEY_777",
            "QUERY_PASS_666",
            "ROTATED_SECRET_0",
        ):
            self.assertNotIn(secret, combined, f"Secret leaked into log: {secret}")
        self.assertIn("[REDACTED]", combined)

    def test_health_skip_online_avoids_calling_online_checker(self):
        called = False

        def exploding_checker():
            nonlocal called
            called = True
            raise AssertionError("online_checker must not be invoked when skip_online=1")

        self.server.online_checker = exploding_checker
        status, body = self._get_json("/api/health?skip_online=1")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertFalse(body["online_reachable"])
        self.assertFalse(called)

    def test_relative_paths_follow_custom_config(self):
        custom_dir = self.base_dir / "custom_install"
        custom_dir.mkdir()
        (custom_dir / "config.json").write_text(
            json.dumps(
                {
                    "port": 3123,
                    "db_path": "nested/school.db",
                    "backup_dir": "nested/backups",
                    "log_path": "nested/logs/app.log",
                }
            ),
            encoding="utf-8",
        )
        cfg = local_server.load_config(custom_dir)
        self.assertEqual(cfg["port"], 3123)
        self.assertEqual(cfg["db_path_resolved"], (custom_dir / "nested" / "school.db").resolve())
        self.assertEqual(cfg["backup_dir_resolved"], (custom_dir / "nested" / "backups").resolve())
        self.assertEqual(cfg["log_path_resolved"], (custom_dir / "nested" / "logs" / "app.log").resolve())


if __name__ == "__main__":
    unittest.main()
