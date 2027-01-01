"""End-to-end lifecycle tests against realistic Arabic mockup data and stub Supabase."""

from __future__ import annotations

import hashlib
import http.server
import json
import os
import re
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import sys as _sys
from pathlib import Path as _Path
_SCRIPTS = str(_Path(__file__).resolve().parent.parent / "scripts")
if _SCRIPTS not in _sys.path:
    _sys.path.insert(0, _SCRIPTS)
import local_server

REPO_ROOT = Path(__file__).resolve().parent.parent


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def build_mockup_dataset() -> dict[str, list[dict[str, Any]]]:
    """Build realistic Arabic mockup rows for all 11 System Tables."""
    return {
        "students": [
            {
                "code": "STU-1001",
                "nid": "31501011700011",
                "name": "يوسف أحمد محمود",
                "grade": "الأول",
                "class": "1/1",
                "status": "مقيد",
                "gender": "ذكر",
                "religion": "مسلم",
                "absences": {"W1": 0},
                # Ephemeral fields that must be sanitized away on local writes/sync.
                "internal_key": "TEMP_KEY_1",
                "age_year": 7,
                "age_month": 2,
                "age_day": 14,
                "is_class_transferred": False,
            },
            {
                "code": "STU-1002",
                "nid": "31502021700022",
                "name": "مريم حسن علي",
                "grade": "الأول",
                "class": "1/2",
                "status": "مقيد",
                "gender": "أنثى",
                "religion": "مسلم",
                "absences": {"W1": 1},
            },
            {
                "code": "STU-DELETE-ME",
                "nid": "31503031700033",
                "name": "طالب تجريبي للحذف",
                "grade": "الثاني",
                "class": "2/1",
                "status": "مقيد",
                "gender": "ذكر",
                "religion": "مسلم",
            },
        ],
        "teachers": [
            {
                "nid": "28001011700011",
                "name": "أ/ محمود سعيد",
                "subject": "اللغة العربية",
                "status": "على رأس العمل",
                "is_frozen": 0,
                "photo": "https://xgsyktjoerrymqoutqcb.supabase.co/storage/v1/object/public/uploads/teachers/t1.png",
            }
        ],
        "contract_teachers": [
            {
                "id": 77,
                "nid": "29501011700099",
                "name": "أ/ سارة خالد",
                "subject": "الرياضيات",
                "is_frozen": 0,
            }
        ],
        "system_roles": [
            {
                "role_key": "super_admin",
                "role_name": "المدير العام",
                "password_hash": _sha256_hex("2026"),
                "redirect_url": "admin-roles.html",
            }
        ],
        "system_capsules": [
            {
                "id": "school_info",
                "updatedat": "2027-01-01T08:00:00Z",
                "data": {"school_name": "مدرسة الشهيد أشرف حبيب الابتدائية", "year": "2026/2027"},
            },
            {
                "id": "control_master_grade_الأول",
                "updatedat": "2027-01-01T08:00:00Z",
                "data": {"committees": [{"id": 1, "name": "لجنة 1", "students": ["STU-1001", "STU-1002"]}]},
            },
        ],
        "supervision": [
            {"id": "sup-sun-lower", "day": "الأحد", "stage": "lower", "data": {"gate": "أ/ محمود سعيد"}}
        ],
        "daily_logs": [
            {"id": "log-1", "log_type": "broadcast", "updated_at": "2027-01-01T08:00:00Z", "data": {"msg": "اختبار"}}
        ],
        "teacher_requests": [
            {
                "id": "req-cloud-99",
                "teacher_nid": "28001011700011",
                "status": "جديد",
                "created_at": "2027-01-01T08:05:00Z",
                "message": "طلب إجازة أونلاين لم يُعدل محلياً",
            }
        ],
        "primary_registration": [
            {"id": "reg-1", "c1": "أحمد", "c2": "محمد", "c3": "علي", "created_at": "2027-01-01T07:00:00Z"},
            {"id": "reg-2", "c1": "ليلى", "c2": "سالم", "c3": "حسن", "created_at": "2027-01-01T07:30:00Z"},
        ],
        "reserve_exclusions": [{"id": 1, "data": ["28001011700011"]}],
        "school_map": [{"id": "main_layout", "map_data": {"floors": 2, "rooms": 12}}],
    }


TABLE_PKS: dict[str, str] = {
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


class MockSupabaseState:
    def __init__(self, dataset: dict[str, list[dict[str, Any]]]) -> None:
        self.lock = threading.Lock()
        self.tables: dict[str, dict[str, dict[str, Any]]] = {}
        self.received_upserts: list[tuple[str, list[dict[str, Any]]]] = []
        self.received_deletes: list[tuple[str, str, str]] = []
        for tbl, rows in dataset.items():
            pk = TABLE_PKS[tbl]
            self.tables[tbl] = {str(r[pk]): dict(r) for r in rows}


def make_stub_handler(state: MockSupabaseState):
    class StubHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, status: int, body: Any, headers: dict[str, str] | None = None) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            if not parsed.path.startswith("/rest/v1/"):
                self._send_json(200, {"ok": True})
                return
            tbl = parsed.path[len("/rest/v1/") :]
            with state.lock:
                rows = list(state.tables.get(tbl, {}).values())
            range_hdr = self.headers.get("Range")
            if range_hdr and "=" in range_hdr:
                span = range_hdr.split("=", 1)[1].strip()
                start_s, end_s = span.split("-", 1)
                start, end = int(start_s), int(end_s)
            elif range_hdr and "-" in range_hdr:
                start_s, end_s = range_hdr.split("-", 1)
                start, end = int(start_s), int(end_s)
            else:
                start, end = 0, max(len(rows) - 1, 0)
            sliced = rows[start : end + 1]
            cr = f"{start}-{start + len(sliced) - 1}/{len(rows)}" if sliced else f"*/{len(rows)}"
            self._send_json(200, sliced, {"Content-Range": cr})

        def do_HEAD(self) -> None:  # noqa: N802
            self.send_response(200)
            self.end_headers()

        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            tbl = parsed.path[len("/rest/v1/") :]
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            rows = payload if isinstance(payload, list) else [payload]
            pk = TABLE_PKS[tbl]
            with state.lock:
                state.received_upserts.append((tbl, rows))
                bucket = state.tables.setdefault(tbl, {})
                for row in rows:
                    bucket[str(row[pk])] = dict(row)
            self._send_json(201, rows)

        def do_DELETE(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            tbl = parsed.path[len("/rest/v1/") :]
            params = urllib.parse.parse_qs(parsed.query)
            pk = TABLE_PKS[tbl]
            raw_filter = params.get(pk, [""])[0]
            if raw_filter.startswith("eq."):
                key_val = raw_filter[3:]
                with state.lock:
                    state.received_deletes.append((tbl, pk, key_val))
                    state.tables.get(tbl, {}).pop(key_val, None)
            self.send_response(204)
            self.end_headers()

    return StubHandler


def _http_json(
    url: str,
    method: str = "GET",
    body: Any = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, Any, dict[str, str]]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req_headers = dict(headers or {})
    if data is not None:
        req_headers.setdefault("Content-Type", "application/json; charset=utf-8")
    req = urllib.request.Request(url, data=data, method=method, headers=req_headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8") if resp.status != 204 else ""
            parsed = json.loads(raw) if raw else None
            return resp.status, parsed, dict(resp.headers.items())
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            parsed = json.loads(raw) if raw else None
        except json.JSONDecodeError:
            parsed = raw
        return exc.code, parsed, dict(exc.headers.items())


def _http_raw(url: str) -> tuple[int, str, str]:
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            return resp.status, resp.headers.get("Content-Type", ""), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers.get("Content-Type", ""), exc.read().decode("utf-8", errors="replace")


class E2EMockupLifecycleTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory(prefix="zezo_e2e_mockup_")
        self.tmp_path = Path(self.tmpdir.name)
        self.state = MockSupabaseState(build_mockup_dataset())
        self.stub = http.server.ThreadingHTTPServer(("127.0.0.1", 0), make_stub_handler(self.state))
        self.stub_port = self.stub.server_address[1]
        self.stub_thread = threading.Thread(target=self.stub.serve_forever, daemon=True)
        self.stub_thread.start()

        self.online_flag = True
        self.db_path = self.tmp_path / "data" / "zezo_local.db"
        self.backup_dir = self.tmp_path / "Backup"
        self.log_path = self.tmp_path / "logs" / "server.log"

    def tearDown(self) -> None:
        self.stub.shutdown()
        self.stub.server_close()
        self.tmpdir.cleanup()

    def _start_local_server(self) -> tuple[Any, threading.Thread, str]:
        cfg = {
            "host": "127.0.0.1",
            "port": 0,
            "supabase_url": f"http://127.0.0.1:{self.stub_port}",
            "supabase_anon_key": "mockup-anon-key",
            "db_path": str(self.db_path),
            "backup_dir": str(self.backup_dir),
            "log_path": str(self.log_path),
            "backup_retention": 20,
            "online_check_timeout": 1.0,
            "system_tables": local_server.DEFAULT_SYSTEM_TABLES,
        }
        cfg_path = self.tmp_path / "config.json"
        cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        srv = local_server.create_server(
            base_dir=REPO_ROOT,
            config_path=cfg_path,
            port=0,
            online_checker=lambda: self.online_flag,
        )
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        return srv, thread, base

    def test_full_offline_and_delta_sync_lifecycle(self) -> None:
        srv, _, base = self._start_local_server()
        try:
            # 1. Empty DB health + favicon returns 200 (no 404 console error).
            status, health, _ = _http_json(f"{base}/api/health")
            self.assertEqual(status, 200)
            self.assertEqual(health["roles_count"], 0)
            self.assertIsNone(health["last_pull_at"])

            fav_status, fav_ctype, _ = _http_raw(f"{base}/favicon.ico")
            self.assertEqual(fav_status, 200)
            self.assertIn("image/png", fav_ctype)

            # 2. First-run Pull of all 11 mockup tables.
            status, pulled, _ = _http_json(
                f"{base}/api/backup/pull",
                method="POST",
                body={"force_overwrite": False, "refresh_templates": False},
            )
            self.assertEqual(status, 200)
            self.assertTrue(pulled["ok"])
            self.assertEqual(len(pulled["tables"]), 11)
            self.assertTrue(pulled["backup_file"].startswith("pre_pull_"))

            # 3. Verify rewritten priority HTML pages contain zero external CDN/template URLs.
            forbidden = re.compile(
                r"cdn\.jsdelivr\.net|cdnjs\.cloudflare\.com|cdn\.tailwindcss\.com|"
                r"fonts\.googleapis\.com|fonts\.gstatic\.com|cdn-icons-png\.flaticon\.com|"
                r"/storage/v1/object/public/(?:templates|TEAMEZAN)/"
            )
            for page in (
                "index.html",
                "admin-roles.html",
                "control-index.html",
                "control-master.html",
                "control-calling.html",
                "stu-data.html",
                "tea-contract-card.html",
                "add.html",
            ):
                p_status, _, html = _http_raw(f"{base}/{page}")
                self.assertEqual(p_status, 200, page)
                self.assertIsNone(forbidden.search(html), f"External URL left in rewritten {page}")

            # 4. Simulate going completely offline!
            self.online_flag = False

            # External portal shows Arabic online-only notice when offline.
            ep_status, _, ep_html = _http_raw(f"{base}/teacher-portal.html")
            self.assertEqual(ep_status, 200)
            self.assertIn("تتطلب الاتصال بالإنترنت", ep_html)

            # Offline SHA-256 login lookup matches super_admin password "2026".
            status, roles, _ = _http_json(f"{base}/rest/v1/system_roles?role_key=eq.super_admin")
            self.assertEqual(status, 200)
            self.assertEqual(roles[0]["password_hash"], _sha256_hex("2026"))

            # 5. Control Capsule edit (repeated twice to test compaction later).
            for label in ("لجنة 1 - تعديل أول", "لجنة 1 - تعديل نهائي"):
                status, _, _ = _http_json(
                    f"{base}/rest/v1/system_capsules?on_conflict=id",
                    method="POST",
                    body=[
                        {
                            "id": "control_master_grade_الأول",
                            "updatedat": "2027-01-01T09:00:00Z",
                            "data": {"committees": [{"id": 1, "name": label}]},
                        }
                    ],
                    headers={"Prefer": "resolution=merge-duplicates,return=representation"},
                )
                self.assertIn(status, (200, 201))

            # 6. Student edit with ephemeral fields + contract teacher with numeric id.
            status, _, _ = _http_json(
                f"{base}/rest/v1/students?on_conflict=code",
                method="POST",
                body=[
                    {
                        "code": "STU-1001",
                        "nid": "31501011700011",
                        "name": "يوسف أحمد محمود المعدل",
                        "grade": "الأول",
                        "class": "1/1",
                        "status": "مقيد",
                        "internal_key": "SHOULD_BE_STRIPPED",
                        "age_day": 14,
                        "age_month": 2,
                        "age_year": 7,
                        "is_class_transferred": True,
                    }
                ],
                headers={"Prefer": "resolution=merge-duplicates,return=representation"},
            )
            self.assertIn(status, (200, 201))

            status, _, _ = _http_json(
                f"{base}/rest/v1/contract_teachers?on_conflict=nid",
                method="POST",
                body=[
                    {
                        "id": 999,
                        "nid": "29501011700099",
                        "name": "أ/ سارة خالد المعدلة",
                        "subject": "الرياضيات",
                    }
                ],
                headers={"Prefer": "resolution=merge-duplicates,return=representation"},
            )
            self.assertIn(status, (200, 201))

            # Verify sanitization directly in _sync_queue.
            with sqlite3.connect(self.db_path) as conn:
                stu_q = conn.execute(
                    "SELECT payload_json FROM _sync_queue WHERE table_name='students' AND record_pk='STU-1001' ORDER BY seq DESC LIMIT 1"
                ).fetchone()
                stu_payload = json.loads(stu_q[0])
                self.assertNotIn("internal_key", stu_payload)
                for real_col in ("age_day", "age_month", "age_year", "is_class_transferred"):
                    self.assertIn(real_col, stu_payload)

                ct_q = conn.execute(
                    "SELECT payload_json FROM _sync_queue WHERE table_name='contract_teachers' AND record_pk='29501011700099' ORDER BY seq DESC LIMIT 1"
                ).fetchone()
                ct_payload = json.loads(ct_q[0])
                self.assertNotIn("id", ct_payload)

            # 7. Delete a student + auto-id insert & bulk delete on primary_registration.
            status, _, _ = _http_json(f"{base}/rest/v1/students?code=eq.STU-DELETE-ME", method="DELETE")
            self.assertIn(status, (200, 204))

            status, inserted_reg, _ = _http_json(
                f"{base}/rest/v1/primary_registration",
                method="POST",
                body=[{"c1": "عمر", "c2": "خالد"}],
                headers={"Prefer": "return=representation"},
            )
            self.assertEqual(status, 201)
            self.assertTrue(bool(inserted_reg[0]["id"]))

            # Bulk delete wipes all 3 primary_registration rows (reg-1, reg-2, new auto-id).
            status, _, _ = _http_json(f"{base}/rest/v1/primary_registration?c1=not.is.null", method="DELETE")
            self.assertIn(status, (200, 204))

            # 8. Confirm Pull is blocked with 409 while unsynced changes exist.
            status, conflict, _ = _http_json(f"{base}/api/backup/pull", method="POST", body={"force_overwrite": False})
            self.assertEqual(status, 409)
            self.assertGreater(conflict["pending_sync"], 0)

            # 9. Restart server and verify edited Control Capsule persisted on disk.
        finally:
            srv.shutdown()
            srv.server_close()

        srv2, _, base2 = self._start_local_server()
        try:
            status, caps, _ = _http_json(
                f"{base2}/rest/v1/system_capsules?id=eq.{urllib.parse.quote('control_master_grade_الأول', safe='')}"
            )
            self.assertEqual(status, 200)
            self.assertEqual(caps[0]["data"]["committees"][0]["name"], "لجنة 1 - تعديل نهائي")

            # Verify compacted sync status preview.
            status, sync_status, _ = _http_json(f"{base2}/api/sync/status")
            self.assertEqual(status, 200)
            self.assertEqual(sync_status["by_table"]["system_capsules"]["upserts"], 1)
            self.assertEqual(sync_status["by_table"]["students"]["upserts"], 1)
            self.assertEqual(sync_status["by_table"]["students"]["deletes"], 1)
            self.assertEqual(sync_status["by_table"]["primary_registration"]["deletes"], 3)

            # 10. Come back online and run full Delta Sync!
            self.online_flag = True
            status, push_res, _ = _http_json(f"{base2}/api/sync/push", method="POST", body={"retry_failed_only": False})
            self.assertEqual(status, 200)
            self.assertTrue(push_res["ok"])
            self.assertEqual(push_res["failed"], 0)
            self.assertTrue(push_res["backup_file"].startswith("pre_sync_"))

            # Verify cloud state: no Ghost Deletes, sanitized payloads, untouched cloud request survives!
            with self.state.lock:
                self.assertNotIn("STU-DELETE-ME", self.state.tables["students"])
                self.assertEqual(self.state.tables["students"]["STU-1001"]["name"], "يوسف أحمد محمود المعدل")
                self.assertNotIn("internal_key", self.state.tables["students"]["STU-1001"])
                self.assertNotIn("id", self.state.tables["contract_teachers"]["29501011700099"])
                self.assertEqual(len(self.state.tables["primary_registration"]), 0)
                self.assertIn("req-cloud-99", self.state.tables["teacher_requests"])

            # Verify pending_sync reset to 0.
            status, health_after, _ = _http_json(f"{base2}/api/health")
            self.assertEqual(status, 200)
            self.assertEqual(health_after["pending_sync"], 0)

            # 11. Export 11-table JSON backup + test .db rollback restore.
            status, exported, _ = _http_json(f"{base2}/api/backup/export-json", method="POST", body={})
            self.assertEqual(status, 200)
            self.assertEqual(len(exported["backup"]["tables"]), 11)

            status, restored, _ = _http_json(
                f"{base2}/api/backup/restore",
                method="POST",
                body={"filename": pulled["backup_file"]},
            )
            self.assertEqual(status, 200)
            self.assertTrue(restored["safety_backup"].startswith("pre_restore_"))

            # After restoring pre_pull (empty DB), roles_count should revert to 0.
            status, health_restored, _ = _http_json(f"{base2}/api/health")
            self.assertEqual(status, 200)
            self.assertEqual(health_restored["roles_count"], 0)
        finally:
            srv2.shutdown()
            srv2.server_close()


if __name__ == "__main__":
    unittest.main()
