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


class TestRestShim(unittest.TestCase):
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

    def _req(self, method: str, path: str, *, payload=None, headers: dict | None = None):
        url = f"http://{self.host}:{self.port}{path}"
        hdrs = dict(headers or {})
        data = None
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json; charset=utf-8")
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                raw = resp.read().decode("utf-8")
                parsed = json.loads(raw) if raw.strip() else None
                return resp.status, parsed, dict(resp.headers.items())
        except urllib.error.HTTPError as err:
            raw = err.read().decode("utf-8")
            parsed = json.loads(raw) if raw.strip() else None
            return err.code, parsed, dict(err.headers.items())

    def _queue_rows(self):
        conn = sqlite3.connect(str(self.base_dir / "data" / "zezo_local.db"))
        try:
            return conn.execute(
                "SELECT table_name, record_pk, operation, payload_json, status FROM _sync_queue ORDER BY seq ASC;"
            ).fetchall()
        finally:
            conn.close()

    def test_unknown_table_returns_404_postgrest_error(self):
        status, body, _ = self._req("GET", "/rest/v1/does_not_exist?select=*")
        self.assertEqual(status, 404)
        self.assertIn("message", body)
        self.assertIn("code", body)

    def test_options_cors_exposes_content_range(self):
        status, _, headers = self._req("OPTIONS", "/rest/v1/students")
        self.assertEqual(status, 204)
        exposed = headers.get("Access-Control-Expose-Headers", "")
        self.assertIn("Content-Range", exposed)

    def test_post_sanitizer_strips_student_ephemeral_and_contract_teacher_numeric_id(self):
        status, body, _ = self._req(
            "POST",
            "/rest/v1/students",
            payload=[
                {
                    "code": "S100",
                    "nid": "30001010000100",
                    "name": "أحمد طارق",
                    "grade": "الصف الأول",
                    "class": "1/1",
                    "internal_key": "TEMP_99",
                    "age_day": 5,
                    "age_month": 3,
                    "age_year": 7,
                    "is_class_transferred": True,
                }
            ],
            headers={"Prefer": "return=representation"},
        )
        self.assertEqual(status, 201, body)
        self.assertEqual(len(body), 1)
        self.assertNotIn("internal_key", body[0])
        for real_col in ("age_day", "age_month", "age_year", "is_class_transferred"):
            self.assertIn(real_col, body[0])

        status, ct_body, _ = self._req(
            "POST",
            "/rest/v1/contract_teachers",
            payload={
                "id": 42,
                "nid": "29502021234567",
                "name": "سارة علي",
                "subject": "رياضيات",
                "status": "نشط",
            },
            headers={"Prefer": "return=representation"},
        )
        self.assertEqual(status, 201, ct_body)
        self.assertNotIn("id", ct_body[0])

        queue = self._queue_rows()
        self.assertEqual(len(queue), 2)
        self.assertEqual(queue[0][0], "students")
        self.assertEqual(queue[0][1], "S100")
        self.assertEqual(queue[0][2], "UPSERT")
        self.assertEqual(queue[0][4], "pending")
        s_queued = json.loads(queue[0][3])
        self.assertNotIn("internal_key", s_queued)
        self.assertEqual(s_queued["age_day"], 5)

        self.assertEqual(queue[1][0], "contract_teachers")
        self.assertEqual(queue[1][1], "29502021234567")
        ct_queued = json.loads(queue[1][3])
        self.assertNotIn("id", ct_queued)

    def test_duplicate_insert_returns_409_and_merge_duplicates_upserts(self):
        self._req(
            "POST",
            "/rest/v1/system_capsules",
            payload={"id": "school_info", "data": {"name": "المدرسة"}, "updated_at": "2026-12-01"},
        )
        status, err_body, _ = self._req(
            "POST",
            "/rest/v1/system_capsules",
            payload={"id": "school_info", "data": {"name": "مكرر"}},
        )
        self.assertEqual(status, 409)
        self.assertEqual(err_body["code"], "23505")

        status, merged, _ = self._req(
            "POST",
            "/rest/v1/system_capsules?on_conflict=id",
            payload={"id": "school_info", "data": {"name": "مدرسة محدثة"}},
            headers={"Prefer": "resolution=merge-duplicates,return=representation"},
        )
        self.assertEqual(status, 200, merged)
        self.assertEqual(merged[0]["data"]["name"], "مدرسة محدثة")
        self.assertEqual(merged[0]["updated_at"], "2026-12-01")

    def test_batch_insert_rolls_back_atomically_on_error(self):
        # Missing code and nid on second student row should abort entire batch
        status, _, _ = self._req(
            "POST",
            "/rest/v1/students",
            payload=[
                {"code": "VALID1", "name": "طالب سليم"},
                {"name": "طالب بلا كود"},
            ],
        )
        self.assertEqual(status, 400)
        status, rows, _ = self._req("GET", "/rest/v1/students?select=code")
        self.assertEqual(status, 200)
        self.assertEqual(rows, [])
        self.assertEqual(self._queue_rows(), [])

    def test_pk_normalization_and_local_id_synthesis(self):
        # reserve_exclusions keeps integer id=1
        status, rx, _ = self._req(
            "POST",
            "/rest/v1/reserve_exclusions?on_conflict=id",
            payload={"id": 1, "data": ["T1"]},
            headers={"Prefer": "resolution=merge-duplicates,return=representation"},
        )
        self.assertEqual(status, 200, rx)
        self.assertIs(type(rx[0]["id"]), int)
        self.assertEqual(rx[0]["id"], 1)

        status, fetched, _ = self._req("GET", "/rest/v1/reserve_exclusions?select=*&id=eq.1")
        self.assertEqual(status, 200)
        self.assertEqual(len(fetched), 1)
        self.assertIs(type(fetched[0]["id"]), int)
        self.assertEqual(fetched[0]["id"], 1)

        # primary_registration & teacher_requests synthesize unique local IDs
        status, preg, _ = self._req(
            "POST",
            "/rest/v1/primary_registration",
            payload=[{"c1": "طالب مستجد"}, {"c1": "طالب مستجد 2"}],
            headers={"Prefer": "return=representation"},
        )
        self.assertEqual(status, 201, preg)
        self.assertTrue(preg[0]["id"])
        self.assertNotEqual(preg[0]["id"], preg[1]["id"])

        # students missing code falls back to NID_<nid>
        status, stu, _ = self._req(
            "POST",
            "/rest/v1/students",
            payload={"nid": "30101011234567", "name": "طالب"},
            headers={"Prefer": "return=representation"},
        )
        self.assertEqual(status, 201, stu)
        self.assertEqual(stu[0]["code"], "NID_30101011234567")

    def test_query_operators_projection_count_order_range_and_single(self):
        # Seed students
        self._req(
            "POST",
            "/rest/v1/students",
            payload=[
                {"code": "S1", "name": "أ", "grade": "KG 1", "class": "K1", "transfer_type": None},
                {"code": "S2", "name": "ب", "grade": "الأول", "class": "1/1", "transfer_type": "منقول"},
                {"code": "S3", "name": "ج", "grade": "الأول", "class": "1/2", "transfer_type": "محول من"},
                {"code": "S4", "name": "د", "grade": "الثاني", "class": "2/1", "transfer_type": None},
            ],
        )

        # HEAD with Prefer: count=exact (even selecting nonexistent 'id' column like admin-roles.html)
        status, body, headers = self._req(
            "HEAD",
            "/rest/v1/students?select=id",
            headers={"Prefer": "count=exact"},
        )
        self.assertEqual(status, 200)
        self.assertIsNone(body)
        self.assertEqual(headers.get("Content-Range"), "0-3/4")

        # Empty table HEAD returns */0
        status, _, headers = self._req(
            "HEAD",
            "/rest/v1/teachers?select=id",
            headers={"Prefer": "count=exact"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Range"), "*/0")

        # not.in with quoted values containing spaces
        q_not_in = urllib.parse.urlencode(
            {"select": "code, grade", "grade": 'not.in.("KG1", "KG2", "KG 1", "KG 2")', "order": "code.asc"}
        )
        status, rows, _ = self._req("GET", f"/rest/v1/students?{q_not_in}")
        self.assertEqual(status, 200)
        self.assertEqual([r["code"] for r in rows], ["S2", "S3", "S4"])

        # not.eq + is.null
        q_not_eq = urllib.parse.urlencode({"select": "code", "transfer_type": "not.eq.محول من"})
        status, rows, _ = self._req("GET", f"/rest/v1/students?{q_not_eq}")
        self.assertEqual([r["code"] for r in rows], ["S2"])

        q_is_null = urllib.parse.urlencode({"select": "code", "transfer_type": "is.null", "order": "code.desc"})
        status, rows, _ = self._req("GET", f"/rest/v1/students?{q_is_null}")
        self.assertEqual([r["code"] for r in rows], ["S4", "S1"])

        # in.(...) + neq
        q_in = urllib.parse.urlencode({"select": "code", "code": "in.(S1,S2,S4)", "grade": "neq.الثاني", "order": "code.asc"})
        status, rows, _ = self._req("GET", f"/rest/v1/students?{q_in}")
        self.assertEqual([r["code"] for r in rows], ["S1", "S2"])

        # Range header + count=exact
        status, rows, headers = self._req(
            "GET",
            "/rest/v1/students?select=code&order=code.asc",
            headers={"Range": "items=1-2", "Prefer": "count=exact"},
        )
        self.assertIn(status, (200, 206))
        self.assertEqual([r["code"] for r in rows], ["S2", "S3"])
        self.assertEqual(headers.get("Content-Range"), "1-2/4")

        # Accept: application/vnd.pgrst.object+json (single / 406 PGRST116)
        status, obj, _ = self._req(
            "GET",
            "/rest/v1/students?select=code,name&code=eq.S2",
            headers={"Accept": "application/vnd.pgrst.object+json"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(obj, {"code": "S2", "name": "ب"})

        status, err_obj, _ = self._req(
            "GET",
            "/rest/v1/students?select=code&code=eq.MISSING",
            headers={"Accept": "application/vnd.pgrst.object+json"},
        )
        self.assertEqual(status, 406)
        self.assertEqual(err_obj["code"], "PGRST116")

        # or=(...) condition like tea-contract-card.html
        self._req(
            "POST",
            "/rest/v1/teachers",
            payload=[
                {"nid": "28501", "name": "أحمد محمد", "device_id": "DEV-1"},
                {"nid": "28502", "name": "منى علي", "device_id": None},
            ],
        )
        q_or = urllib.parse.urlencode({"select": "nid", "or": "(nid.eq.99999,name.eq.أحمد محمد)"})
        status, rows, _ = self._req("GET", f"/rest/v1/teachers?{q_or}")
        self.assertEqual(status, 200)
        self.assertEqual(rows, [{"nid": "28501"}])

    def test_patch_and_bulk_delete_record_per_pk_in_sync_queue(self):
        # PATCH teachers device_id reset like teacher-admin.html
        self._req(
            "POST",
            "/rest/v1/teachers",
            payload=[
                {"nid": "T1", "name": "م1", "device_id": "D1"},
                {"nid": "T2", "name": "م2", "device_id": None},
            ],
        )
        status, updated, _ = self._req(
            "PATCH",
            "/rest/v1/teachers?device_id=not.is.null",
            payload={"device_id": None},
            headers={"Prefer": "return=representation"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(updated), 1)
        self.assertEqual(updated[0]["nid"], "T1")
        self.assertIsNone(updated[0]["device_id"])

        # Seed primary_registration (2 with c1, 1 with c1=None)
        status, inserted, _ = self._req(
            "POST",
            "/rest/v1/primary_registration",
            payload=[
                {"id": "P1", "c1": "طالب 1"},
                {"id": "P2", "c1": "طالب 2"},
                {"id": "P3", "c1": None},
            ],
            headers={"Prefer": "return=representation"},
        )
        self.assertEqual(status, 201)

        # Clear queue so we inspect bulk delete entries clearly
        conn = sqlite3.connect(str(self.base_dir / "data" / "zezo_local.db"))
        try:
            conn.execute("DELETE FROM _sync_queue;")
            conn.commit()
        finally:
            conn.close()

        # Bulk delete like add.html: .delete().not('c1', 'is', null)
        status, deleted, _ = self._req(
            "DELETE",
            "/rest/v1/primary_registration?c1=not.is.null",
            headers={"Prefer": "return=representation"},
        )
        self.assertEqual(status, 200)
        self.assertEqual({r["id"] for r in deleted}, {"P1", "P2"})

        # Only P3 remains
        _, remaining, _ = self._req("GET", "/rest/v1/primary_registration?select=id")
        self.assertEqual(remaining, [{"id": "P3"}])

        # Sync queue must have ONE DELETE entry per matched PK (P1 and P2)
        queue = self._queue_rows()
        self.assertEqual(len(queue), 2)
        self.assertEqual({(q[0], q[1], q[2], q[3], q[4]) for q in queue}, {
            ("primary_registration", "P1", "DELETE", None, "pending"),
            ("primary_registration", "P2", "DELETE", None, "pending"),
        })

        # Delete matching 0 rows queues nothing
        status, _, _ = self._req("DELETE", "/rest/v1/primary_registration?id=eq.NO_MATCH")
        self.assertIn(status, (200, 204))
        self.assertEqual(len(self._queue_rows()), 2)

    def test_patch_changing_primary_key_deletes_old_row_and_queues_delete(self):
        self._req("POST", "/rest/v1/students", payload={"code": "OLD_CODE", "name": "طالب"})
        conn = sqlite3.connect(str(self.base_dir / "data" / "zezo_local.db"))
        try:
            conn.execute("DELETE FROM _sync_queue;")
            conn.commit()
        finally:
            conn.close()

        status, updated, _ = self._req(
            "PATCH",
            "/rest/v1/students?code=eq.OLD_CODE",
            payload={"code": "NEW_CODE"},
            headers={"Prefer": "return=representation"},
        )
        self.assertEqual(status, 200, updated)
        self.assertEqual(updated[0]["code"], "NEW_CODE")

        _, rows, _ = self._req("GET", "/rest/v1/students?select=code&order=code.asc")
        self.assertEqual(rows, [{"code": "NEW_CODE"}])

        queue = self._queue_rows()
        self.assertEqual(
            {(q[0], q[1], q[2]) for q in queue},
            {
                ("students", "OLD_CODE", "DELETE"),
                ("students", "NEW_CODE", "UPSERT"),
            },
        )

    def test_post_rejects_non_pk_on_conflict(self):
        status, body, _ = self._req(
            "POST",
            "/rest/v1/students?on_conflict=nid",
            payload={"code": "S999", "nid": "30001"},
            headers={"Prefer": "resolution=merge-duplicates"},
        )
        self.assertEqual(status, 400, body)
        self.assertIn("message", body)


if __name__ == "__main__":
    unittest.main()
