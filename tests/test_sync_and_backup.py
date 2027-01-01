import http.server
import json
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import sys as _sys
from pathlib import Path as _Path
_SCRIPTS = str(_Path(__file__).resolve().parent.parent / "scripts")
if _SCRIPTS not in _sys.path:
    _sys.path.insert(0, _SCRIPTS)
import local_server


class StubCloudState:
    def __init__(self):
        self.lock = threading.Lock()
        self.tables: dict[str, dict[str, dict]] = {
            "students": {
                "CLOUD_ONLY": {"code": "CLOUD_ONLY", "name": "طالب سحابي", "grade": "الأول"},
                "S1": {"code": "S1", "name": "الاسم القديم", "grade": "الأول"},
                "DEL_ME": {"code": "DEL_ME", "name": "سيُحذف", "grade": "الثاني"},
            },
            "teacher_requests": {
                "PORTAL_REQ_1": {
                    "id": "PORTAL_REQ_1",
                    "teacher_nid": "28501",
                    "message": "طلب من البوابة الخارجية",
                }
            },
        }
        self.fail_upsert_pks: dict[str, str] = {}
        self.fail_delete_pks: dict[str, str] = {}
        self.upsert_batch_sizes: list[int] = []
        self.delete_requests: list[str] = []


def _pk_for_table(table_name: str) -> str:
    return local_server.DEFAULT_SYSTEM_TABLES.get(table_name, {}).get("pk", "id")


def _make_cloud_handler(state: StubCloudState):
    class StubCloudHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def _send(self, code: int, payload=None):
            raw = b"" if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.close_connection = True
            self.send_response(code)
            if payload is not None:
                self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Connection", "close")
            self.end_headers()
            if raw:
                self.wfile.write(raw)

        def do_HEAD(self):
            self._send(200)

        def do_POST(self):
            parsed = urllib.parse.urlparse(self.path)
            if not parsed.path.startswith("/rest/v1/"):
                self._send(404, {"message": "Not found"})
                return
            table = parsed.path[len("/rest/v1/"):]
            pk = _pk_for_table(table)
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            rows = body if isinstance(body, list) else [body]

            with state.lock:
                state.upsert_batch_sizes.append(len(rows))
                for row in rows:
                    key = str(row.get(pk, ""))
                    if key in state.fail_upsert_pks:
                        self._send(400, {"code": "23514", "message": state.fail_upsert_pks[key]})
                        return
                tbl_map = state.tables.setdefault(table, {})
                for row in rows:
                    tbl_map[str(row[pk])] = row
            self._send(201)

        def do_DELETE(self):
            parsed = urllib.parse.urlparse(self.path)
            if not parsed.path.startswith("/rest/v1/"):
                self._send(404, {"message": "Not found"})
                return
            table = parsed.path[len("/rest/v1/"):]
            pk = _pk_for_table(table)
            qs = urllib.parse.parse_qs(parsed.query)
            raw_filter = qs.get(pk, [""])[0]
            key = raw_filter[3:] if raw_filter.startswith("eq.") else raw_filter

            with state.lock:
                state.delete_requests.append(f"{table}:{key}")
                if key in state.fail_delete_pks:
                    self._send(409, {"code": "23503", "message": state.fail_delete_pks[key]})
                    return
                state.tables.get(table, {}).pop(key, None)
            self._send(204)

    return StubCloudHandler


class TestSyncAndBackupApi(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.tmpdir.name)

        self.cloud_state = StubCloudState()
        self.cloud_server = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), _make_cloud_handler(self.cloud_state)
        )
        c_host, c_port = self.cloud_server.server_address
        self.cloud_url = f"http://{c_host}:{c_port}"
        self.cloud_thread = threading.Thread(target=self.cloud_server.serve_forever, daemon=True)
        self.cloud_thread.start()

        (self.base_dir / "config.json").write_text(
            json.dumps(
                {
                    "host": "127.0.0.1",
                    "port": 0,
                    "supabase_url": self.cloud_url,
                    "supabase_anon_key": "sync-test-key",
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
        self.cloud_server.shutdown()
        self.cloud_server.server_close()
        self.cloud_thread.join(timeout=3)
        self.tmpdir.cleanup()

    def _req(self, method: str, path: str, payload=None, headers=None):
        url = f"http://{self.host}:{self.port}{path}"
        hdrs = dict(headers or {})
        data = None
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json; charset=utf-8")
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw.strip() else None)
        except urllib.error.HTTPError as err:
            raw = err.read().decode("utf-8")
            return err.code, (json.loads(raw) if raw.strip() else None)

    def _queue_snapshot(self):
        conn = sqlite3.connect(str(self.base_dir / "data" / "zezo_local.db"))
        try:
            return conn.execute(
                "SELECT seq, table_name, record_pk, operation, status, error_message FROM _sync_queue ORDER BY seq ASC;"
            ).fetchall()
        finally:
            conn.close()

    def test_compaction_status_and_delta_sync_last_write_wins_no_ghost_deletes(self):
        # 1) S1: UPSERT -> UPSERT (must collapse to single UPSERT with latest name)
        self._req(
            "POST",
            "/rest/v1/students?on_conflict=code",
            {"code": "S1", "name": "مسودة", "internal_key": "TEMP"},
            headers={"Prefer": "resolution=merge-duplicates"},
        )
        self._req(
            "PATCH",
            "/rest/v1/students?code=eq.S1",
            {"name": "الاسم النهائي"},
        )
        # 2) TMP: UPSERT -> DELETE (must collapse to single DELETE)
        self._req("POST", "/rest/v1/students", {"code": "TMP", "name": "مؤقت"})
        self._req("DELETE", "/rest/v1/students?code=eq.TMP")
        # 3) REBORN: DELETE -> UPSERT (must collapse to single UPSERT)
        self._req("POST", "/rest/v1/students", {"code": "REBORN", "name": "نسخة 1"})
        self._req("DELETE", "/rest/v1/students?code=eq.REBORN")
        self._req("POST", "/rest/v1/students", {"code": "REBORN", "name": "نسخة 2"})
        # 4) DEL_ME: explicit delete of record that exists on cloud
        self._req("POST", "/rest/v1/students", {"code": "DEL_ME", "name": "سيُحذف"})
        self._req("DELETE", "/rest/v1/students?code=eq.DEL_ME")

        status, summary = self._req("GET", "/api/sync/status")
        self.assertEqual(status, 200, summary)
        self.assertEqual(summary["failed_total"], 0)
        # Compacted students preview: S1 (U), REBORN (U), TMP (D), DEL_ME (D)
        self.assertEqual(summary["by_table"]["students"]["upserts"], 2)
        self.assertEqual(summary["by_table"]["students"]["deletes"], 2)

        status, push = self._req("POST", "/api/sync/push", {"retry_failed_only": False})
        self.assertEqual(status, 200, push)
        self.assertTrue(push["ok"])
        self.assertEqual(push["synced"], 4)
        self.assertEqual(push["failed"], 0)
        self.assertTrue(push["backup_file"].startswith("pre_sync_"))

        # Verify Last-Write-Wins delta isolation: untouched cloud rows survive!
        self.assertIn("CLOUD_ONLY", self.cloud_state.tables["students"])
        self.assertIn("PORTAL_REQ_1", self.cloud_state.tables["teacher_requests"])
        # Verify updates landed and ephemeral fields stripped
        self.assertEqual(self.cloud_state.tables["students"]["S1"]["name"], "الاسم النهائي")
        self.assertNotIn("internal_key", self.cloud_state.tables["students"]["S1"])
        self.assertEqual(self.cloud_state.tables["students"]["REBORN"]["name"], "نسخة 2")
        # Verify explicit DELETE prevented Ghost Delete
        self.assertNotIn("DEL_ME", self.cloud_state.tables["students"])
        self.assertIn("students:DEL_ME", self.cloud_state.delete_requests)

        # All queue rows marked synced
        q = self._queue_snapshot()
        self.assertTrue(all(row[4] == "synced" for row in q))

    def test_push_returns_503_when_offline_without_creating_backup(self):
        self._req("POST", "/rest/v1/students", {"code": "OFF1", "name": "أوفلاين"})
        self.server.online_checker = lambda: False

        status, body = self._req("POST", "/api/sync/push", {"retry_failed_only": False})
        self.assertEqual(status, 503)
        self.assertFalse(body["ok"])
        self.assertEqual(list((self.base_dir / "Backup").glob("pre_sync_*.db")), [])
        self.assertEqual(self._queue_snapshot()[0][4], "pending")

    def test_push_batches_upserts_by_100(self):
        rows = [{"code": f"B{i:03d}", "name": f"طالب {i}"} for i in range(1, 206)]
        self._req("POST", "/rest/v1/students", rows)
        status, body = self._req("POST", "/api/sync/push", {"retry_failed_only": False})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["synced"], 205)
        self.assertEqual(self.cloud_state.upsert_batch_sizes, [100, 100, 5])

    def test_partial_failure_returns_207_and_retry_failed_only_recovers(self):
        self._req(
            "POST",
            "/rest/v1/students",
            [
                {"code": "GOOD1", "name": "سليم"},
                {"code": "BAD1", "name": "مرفوض"},
            ],
        )
        self.cloud_state.fail_upsert_pks["BAD1"] = "constraint check failed on BAD1"

        status, body = self._req("POST", "/api/sync/push", {"retry_failed_only": False})
        self.assertEqual(status, 207, body)
        self.assertFalse(body["ok"])
        self.assertEqual(body["synced"], 1)
        self.assertEqual(body["failed"], 1)
        self.assertIn("GOOD1", self.cloud_state.tables["students"])
        self.assertNotIn("BAD1", self.cloud_state.tables["students"])

        # /api/sync/status exposes failed error details
        _, st = self._req("GET", "/api/sync/status")
        self.assertEqual(st["failed_total"], 1)
        self.assertEqual(st["failed_items"][0]["record_key"], "BAD1")
        self.assertIn("constraint check failed on BAD1", st["failed_items"][0]["error_msg"])

        # Fix upstream error and add a new pending row (should NOT be pushed when retry_failed_only=True)
        self.cloud_state.fail_upsert_pks.clear()
        self._req("POST", "/rest/v1/students", {"code": "NEW_PENDING", "name": "معلق جديد"})

        status, retry_body = self._req("POST", "/api/sync/push", {"retry_failed_only": True})
        self.assertEqual(status, 200, retry_body)
        self.assertEqual(retry_body["synced"], 1)
        self.assertEqual(retry_body["failed"], 0)
        self.assertIn("BAD1", self.cloud_state.tables["students"])
        self.assertNotIn("NEW_PENDING", self.cloud_state.tables["students"])

    def test_json_export_import_round_trip_covers_all_11_tables(self):
        self._req("POST", "/rest/v1/students", {"code": "J1", "name": "طالب JSON", "internal_key": "DROP"})
        self._req("POST", "/rest/v1/primary_registration", {"id": "PR1", "c1": "مستجد"})
        self._req("POST", "/rest/v1/reserve_exclusions", {"id": 1, "data": ["T1"]})
        self._req("POST", "/rest/v1/school_map", {"id": "main_layout", "map_data": [{"r": "1"}]})

        status, exported = self._req("POST", "/api/backup/export-json", {})
        self.assertEqual(status, 200, exported)
        self.assertTrue(exported["ok"])
        backup_obj = exported["backup"]
        self.assertEqual(backup_obj["app"], "MR_ZEZO_SCHOOL")
        self.assertEqual(backup_obj["version"], "2026_2027")
        self.assertEqual(backup_obj["source"], "local")
        self.assertEqual(len(backup_obj["tables"]), 11)
        self.assertIn("primary_registration", backup_obj["tables"])
        self.assertIn("reserve_exclusions", backup_obj["tables"])
        self.assertIn("school_map", backup_obj["tables"])
        self.assertTrue((self.base_dir / "Backup" / exported["filename"]).is_file())

        # Modify local DB then import exported JSON back
        self._req("DELETE", "/rest/v1/students?code=eq.J1")
        _, before_import = self._req("GET", "/rest/v1/students?select=code")
        self.assertEqual(before_import, [])

        status, imp = self._req("POST", "/api/backup/import-json", backup_obj)
        self.assertEqual(status, 200, imp)
        self.assertTrue(imp["ok"])
        self.assertTrue(imp["backup_file"].startswith("pre_restore_"))

        _, after_import = self._req("GET", "/rest/v1/students?select=code,name")
        self.assertEqual(after_import, [{"code": "J1", "name": "طالب JSON"}])

    def test_backup_list_and_db_restore_with_path_traversal_guard(self):
        self._req("POST", "/rest/v1/students", {"code": "V1", "name": "إصدار 1"})
        # Export JSON so list includes both json and db
        self._req("POST", "/api/backup/export-json", {})
        # Trigger pre_sync backup capturing V1
        status, push = self._req("POST", "/api/sync/push", {"retry_failed_only": False})
        self.assertEqual(status, 200, push)
        v1_backup = push["backup_file"]

        # Mutate local DB to V2
        self._req("POST", "/rest/v1/students", {"code": "V2", "name": "إصدار 2"})

        status, listing = self._req("GET", "/api/backup/list")
        self.assertEqual(status, 200, listing)
        names = [f["name"] for f in listing["files"]]
        self.assertIn(v1_backup, names)
        types = {f["type"] for f in listing["files"]}
        self.assertEqual(types, {"db", "json"})

        # Path traversal must be rejected
        for bad_name in ("../data/zezo_local.db", "sub/evil.db", "manual.json", "missing.db"):
            st, _ = self._req("POST", "/api/backup/restore", {"filename": bad_name})
            self.assertIn(st, (400, 404), f"Expected 400/404 for {bad_name}")

        # Restore V1 snapshot cleanly
        status, restored = self._req("POST", "/api/backup/restore", {"filename": v1_backup})
        self.assertEqual(status, 200, restored)
        self.assertTrue(restored["ok"])
        self.assertTrue(restored["safety_backup"].startswith("pre_restore_"))

        _, rows = self._req("GET", "/rest/v1/students?select=code&order=code.asc")
        self.assertEqual(rows, [{"code": "V1"}])


if __name__ == "__main__":
    unittest.main()
