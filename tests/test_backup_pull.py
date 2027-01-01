import http.server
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


def _build_full_dataset(student_count: int = 2350) -> dict[str, list[dict]]:
    return {
        "students": [
            {
                "code": f"S{i:05d}",
                "nid": f"3000101{i:07d}",
                "name": f"طالب رقم {i}",
                "grade": "الصف الأول",
                "class": f"1/{(i % 5) + 1}",
                "extra_future_col": i * 2,
            }
            for i in range(1, student_count + 1)
        ],
        "teachers": [
            {
                "nid": "28501011234567",
                "code": "T001",
                "name": "أحمد محمد",
                "subject": "لغة عربية",
                "emp_status": "على رأس العمل",
            }
        ],
        "contract_teachers": [
            {
                "nid": "29502021234567",
                "name": "سارة علي",
                "subject": "رياضيات",
                "status": "نشط",
            }
        ],
        "system_roles": [
            {
                "role_key": "super_admin",
                "role_name": "مدير النظام",
                "password_hash": "abc123hash",
            }
        ],
        "system_capsules": [
            {"id": "school_info", "data": {"name": "مدرسة الشهيد أشرف حبيب"}, "updated_at": "2026-12-30T10:00:00Z"}
        ],
        "supervision": [
            {"id": "sup_1", "day": "الأحد", "stage": "عليا", "teacher": "أحمد محمد"}
        ],
        "daily_logs": [
            {"id": "usage_stats", "log_type": "system", "data": {"hits": 12}, "updated_at": "2026-12-30T11:00:00Z"}
        ],
        "teacher_requests": [
            {
                "id": "req_1",
                "teacher_nid": "28501011234567",
                "status": "جديد",
                "message": "طلب إجازة",
                "created_at": "2026-12-30T12:00:00Z",
            }
        ],
        "primary_registration": [
            {"id": "preg_1", "c1": "محمد حسن", "created_at": "2026-12-30T08:00:00Z"}
        ],
        "reserve_exclusions": [
            {"id": 1, "data": ["28501011234567"]}
        ],
        "school_map": [
            {"id": "main_layout", "map_data": [{"room": "فصل 1/1"}]}
        ],
    }


class StubSupabaseState:
    def __init__(self, tables: dict[str, list[dict]]):
        self.tables = tables
        self.fail_on_table: str | None = None
        self.requests_log: list[dict] = []


def _make_stub_handler(state: StubSupabaseState):
    class StubSupabaseHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_GET(self):
            parts = self.path.split("?", 1)
            path = parts[0]
            range_header = self.headers.get("Range", "")
            state.requests_log.append(
                {
                    "path": path,
                    "range": range_header,
                    "apikey": self.headers.get("apikey"),
                    "authorization": self.headers.get("Authorization"),
                }
            )
            if not path.startswith("/rest/v1/"):
                self.send_response(404)
                self.end_headers()
                return

            table_name = path[len("/rest/v1/"):]
            if state.fail_on_table == table_name:
                body = json.dumps({"message": "Simulated upstream failure"}).encode("utf-8")
                self.send_response(500)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)
                return

            rows = state.tables.get(table_name)
            if rows is None:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                return

            start, end = 0, len(rows) - 1
            if range_header and "-" in range_header:
                raw_start, raw_end = range_header.split("-", 1)
                start = int(raw_start)
                end = int(raw_end) if raw_end.isdigit() else len(rows) - 1
            # Simulate PostgREST max-rows cap of 1000 per request
            end = min(end, start + 999)
            sliced = rows[start : end + 1]
            actual_end = start + len(sliced) - 1 if sliced else start
            body = json.dumps(sliced, ensure_ascii=False).encode("utf-8")

            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Range", f"{start}-{actual_end}/{len(rows)}")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

    return StubSupabaseHandler


class TestBackupPull(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.tmpdir.name)

        self.stub_state = StubSupabaseState(_build_full_dataset(student_count=2350))
        self.stub_server = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), _make_stub_handler(self.stub_state)
        )
        stub_host, stub_port = self.stub_server.server_address
        self.stub_url = f"http://{stub_host}:{stub_port}"
        self.stub_thread = threading.Thread(target=self.stub_server.serve_forever, daemon=True)
        self.stub_thread.start()

        (self.base_dir / "config.json").write_text(
            json.dumps(
                {
                    "host": "127.0.0.1",
                    "port": 0,
                    "supabase_url": self.stub_url,
                    "supabase_anon_key": "test-anon-key-123",
                    "backup_retention": 20,
                }
            ),
            encoding="utf-8",
        )

        self.server = local_server.create_server(
            base_dir=self.base_dir,
            port=0,
            online_checker=lambda: True,
        )
        self.host, self.port = self.server.server_address
        self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.server_thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.server_thread.join(timeout=3)
        self.stub_server.shutdown()
        self.stub_server.server_close()
        self.stub_thread.join(timeout=3)
        self.tmpdir.cleanup()

    def _post_json(self, path: str, payload: dict | None = None):
        url = f"http://{self.host}:{self.port}{path}"
        data = json.dumps(payload or {}).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def _db_conn(self) -> sqlite3.Connection:
        return sqlite3.connect(str(self.base_dir / "data" / "zezo_local.db"))

    def test_pull_paginates_beyond_1000_rows_and_populates_all_11_tables(self):
        status, body = self._post_json(
            "/api/backup/pull", {"force_overwrite": False, "refresh_templates": False}
        )
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["tables"]["students"], 2350)
        self.assertEqual(body["total_rows"], 2350 + 10)
        self.assertIsNotNone(body["pulled_at"])
        self.assertTrue(body["backup_file"].startswith("pre_pull_"))
        self.assertTrue(body["backup_file"].endswith(".db"))

        # Verify Range pagination headers on students
        student_reqs = [r for r in self.stub_state.requests_log if r["path"] == "/rest/v1/students"]
        self.assertEqual([r["range"] for r in student_reqs], ["0-999", "1000-1999", "2000-2999"])
        self.assertEqual(student_reqs[0]["apikey"], "test-anon-key-123")
        self.assertEqual(student_reqs[0]["authorization"], "Bearer test-anon-key-123")

        conn = self._db_conn()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM students;").fetchone()[0], 2350)
            s_row = conn.execute(
                "SELECT name, _raw_json FROM students WHERE code = 'S02350';"
            ).fetchone()
            self.assertEqual(s_row[0], "طالب رقم 2350")
            self.assertEqual(json.loads(s_row[1])["extra_future_col"], 4700)

            # Integer PK in reserve_exclusions normalized to TEXT '1' while preserving int in _raw_json
            r_row = conn.execute(
                "SELECT id, _raw_json FROM reserve_exclusions WHERE id = '1';"
            ).fetchone()
            self.assertIsNotNone(r_row)
            self.assertEqual(json.loads(r_row[1])["id"], 1)

            # Metadata updated
            meta = dict(conn.execute("SELECT key, value FROM _sync_meta;").fetchall())
            self.assertEqual(meta["last_pull_at"], body["pulled_at"])
            self.assertEqual(json.loads(meta["row_counts"])["students"], 2350)

            # Backup history recorded
            bh = conn.execute(
                "SELECT filename, trigger_type, total_rows, created_at FROM _backup_history;"
            ).fetchall()
            self.assertEqual(len(bh), 1)
            self.assertEqual(bh[0][0], body["backup_file"])
            self.assertEqual(bh[0][1], "MANUAL_PULL")
            self.assertEqual(bh[0][2], 0)
            self.assertTrue(bool(bh[0][3]))
        finally:
            conn.close()

        # Credentials never leaked into server.log
        log_text = (self.base_dir / "logs" / "server.log").read_text(encoding="utf-8")
        self.assertNotIn("test-anon-key-123", log_text)

    def test_pull_returns_409_when_pending_or_failed_sync_exists_and_leaves_db_untouched(self):
        for queue_status in ("pending", "failed"):
            with self.subTest(queue_status=queue_status):
                conn = self._db_conn()
                try:
                    conn.execute("DELETE FROM _sync_queue;")
                    conn.execute("DELETE FROM students;")
                    conn.execute(
                        'INSERT INTO students (code, name, _raw_json) VALUES (?, ?, ?)',
                        ("LOCAL1", "طالب محلي", '{"code":"LOCAL1","name":"طالب محلي"}'),
                    )
                    conn.execute(
                        "INSERT INTO _sync_queue (table_name, record_pk, operation, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                        ("students", "LOCAL1", "UPSERT", queue_status, "2026-12-31T08:00:00Z", "2026-12-31T08:00:00Z"),
                    )
                    conn.commit()
                finally:
                    conn.close()

                status, body = self._post_json("/api/backup/pull", {"force_overwrite": False})
                self.assertEqual(status, 409)
                self.assertFalse(body["ok"])
                expected_key = "pending_sync" if queue_status == "pending" else "failed_sync"
                self.assertEqual(body[expected_key], 1)

                # Local data & backup directory remain untouched
                conn = self._db_conn()
                try:
                    codes = [r[0] for r in conn.execute("SELECT code FROM students;").fetchall()]
                    self.assertEqual(codes, ["LOCAL1"])
                finally:
                    conn.close()
                self.assertEqual(list((self.base_dir / "Backup").glob("pre_pull_*.db")), [])

    def test_force_overwrite_creates_backup_of_old_rows_and_clears_queue(self):
        conn = self._db_conn()
        try:
            conn.execute(
                'INSERT INTO students (code, name, _raw_json) VALUES (?, ?, ?)',
                ("OLD1", "طالب قديم", '{"code":"OLD1","name":"طالب قديم"}'),
            )
            conn.execute(
                "INSERT INTO _sync_queue (table_name, record_pk, operation, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                ("students", "OLD1", "UPSERT", "pending", "2026-12-31T08:00:00Z", "2026-12-31T08:00:00Z"),
            )
            conn.commit()
        finally:
            conn.close()

        status, body = self._post_json("/api/backup/pull", {"force_overwrite": True})
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])

        # Safety backup preserves OLD1 before replacement
        backup_path = self.base_dir / "Backup" / body["backup_file"]
        self.assertTrue(backup_path.is_file())
        bconn = sqlite3.connect(str(backup_path))
        try:
            backup_codes = [r[0] for r in bconn.execute("SELECT code FROM students;").fetchall()]
            self.assertEqual(backup_codes, ["OLD1"])
        finally:
            bconn.close()

        # Live DB replaced and queue cleared
        conn = self._db_conn()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM students WHERE code='OLD1';").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM students;").fetchone()[0], 2350)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM _sync_queue;").fetchone()[0], 0)
        finally:
            conn.close()

    def test_mid_pull_upstream_failure_leaves_existing_db_completely_intact(self):
        conn = self._db_conn()
        try:
            conn.execute(
                'INSERT INTO students (code, name, _raw_json) VALUES (?, ?, ?)',
                ("KEEP1", "باقٍ", '{"code":"KEEP1","name":"باقٍ"}'),
            )
            conn.execute(
                "INSERT INTO _sync_meta (key, value, updated_at) VALUES (?, ?, ?)",
                ("last_pull_at", "2026-12-30T00:00:00Z", "2026-12-30T00:00:00Z"),
            )
            conn.commit()
        finally:
            conn.close()

        self.stub_state.fail_on_table = "teachers"
        status, body = self._post_json("/api/backup/pull", {"force_overwrite": False})
        self.assertEqual(status, 502)
        self.assertFalse(body["ok"])

        conn = self._db_conn()
        try:
            codes = [r[0] for r in conn.execute("SELECT code FROM students;").fetchall()]
            self.assertEqual(codes, ["KEEP1"])
            meta = conn.execute("SELECT value FROM _sync_meta WHERE key='last_pull_at';").fetchone()[0]
            self.assertEqual(meta, "2026-12-30T00:00:00Z")
        finally:
            conn.close()
        self.assertEqual(list((self.base_dir / "Backup").glob("pre_pull_*.db")), [])

    def test_retention_prunes_automatic_backups_to_20_and_preserves_manual_json(self):
        backup_dir = self.base_dir / "Backup"
        backup_dir.mkdir(exist_ok=True)
        # Seed 22 automatic safety backups across all three prefixes + 2 manual JSON exports
        prefixes = ["pre_pull", "pre_sync", "pre_restore"]
        for i in range(1, 23):
            prefix = prefixes[(i - 1) % len(prefixes)]
            (backup_dir / f"{prefix}_20260101_0000{i:02d}_000000.db").write_bytes(b"sqlite")
        manual_files = [
            backup_dir / "manual_export_2025.json",
            backup_dir / "MR_ZEZO_SCHOOL_backup.json",
        ]
        for mf in manual_files:
            mf.write_text('{"manual": true}', encoding="utf-8")

        status, body = self._post_json("/api/backup/pull", {"force_overwrite": False})
        self.assertEqual(status, 200, body)

        remaining_auto = sorted(
            p.name
            for p in backup_dir.iterdir()
            if p.suffix == ".db" and p.name.startswith(("pre_pull_", "pre_sync_", "pre_restore_"))
        )
        self.assertEqual(len(remaining_auto), 20)
        # Oldest 3 (01, 02, 03) should have been pruned; newest pull file must stay
        self.assertNotIn("pre_pull_20260101_000001_000000.db", remaining_auto)
        self.assertNotIn("pre_sync_20260101_000002_000000.db", remaining_auto)
        self.assertNotIn("pre_restore_20260101_000003_000000.db", remaining_auto)
        self.assertIn(body["backup_file"], remaining_auto)

        for mf in manual_files:
            self.assertTrue(mf.is_file(), f"Manual JSON export was deleted: {mf.name}")


if __name__ == "__main__":
    unittest.main()
