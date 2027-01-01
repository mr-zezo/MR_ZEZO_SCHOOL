"""Standalone mockup-data sandbox for trying MR_ZEZO_SCHOOL Local Mode safely.

Runs an in-memory stub Supabase server on 127.0.0.1:3098 plus local_server.py
on 127.0.0.1:3000 using an isolated temporary folder for SQLite, backups, and
logs — never touching real Supabase or ./data/.

Usage:
    python3 demo_mockup.py
    python3 demo_mockup.py --port 3000 --cloud-port 3098 --no-browser
    python3 demo_mockup.py --offline   # simulate offline portal notices
"""

from __future__ import annotations

import argparse
import hashlib
import http.server
import json
import sys
import tempfile
import threading
import time
import urllib.parse
import webbrowser
from pathlib import Path
from typing import Any

import local_server

REPO_ROOT = Path(__file__).resolve().parent.parent


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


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


def build_mockup_dataset() -> dict[str, list[dict[str, Any]]]:
    """Rich realistic Arabic mockup data covering all 11 System Tables."""
    return {
        "students": [
            {
                "code": "STU-1001",
                "nid": "31601011700011",
                "name": "يوسف أحمد محمود حسن",
                "grade": "الأول",
                "class": "1/1",
                "status": "مقيد",
                "gender": "ذكر",
                "religion": "مسلم",
                "absences": {"W1": 0, "W2": 1},
                "internal_key": "TEMP_KEY_1",
                "age_year": 7,
                "age_month": 3,
                "age_day": 10,
                "is_class_transferred": False,
            },
            {
                "code": "STU-1002",
                "nid": "31602021700022",
                "name": "مريم حسن علي إبراهيم",
                "grade": "الأول",
                "class": "1/1",
                "status": "مقيد",
                "gender": "أنثى",
                "religion": "مسلم",
                "absences": {"W1": 0, "W2": 0},
            },
            {
                "code": "STU-1003",
                "nid": "31503031700033",
                "name": "عمر خالد سعيد محمد",
                "grade": "الثاني",
                "class": "2/1",
                "status": "مقيد",
                "gender": "ذكر",
                "religion": "مسلم",
                "absences": {"W1": 2, "W2": 0},
            },
            {
                "code": "STU-1004",
                "nid": "31404041700044",
                "name": "ليلى طارق عادل فتحي",
                "grade": "الثالث",
                "class": "3/1",
                "status": "مقيد",
                "gender": "أنثى",
                "religion": "مسلم",
            },
        ],
        "teachers": [
            {
                "nid": "28001011700011",
                "code": "T-101",
                "name": "أ/ محمود سعيد عبد الله",
                "subject": "اللغة العربية",
                "status": "على رأس العمل",
                "emp_status": "مثبت",
                "cadre_job": "معلم أول",
                "quota": 18,
                "is_frozen": 0,
                "schedule": {},
                "photo": "https://xgsyktjoerrymqoutqcb.supabase.co/storage/v1/object/public/uploads/teachers/mock-avatar.png",
            },
            {
                "nid": "28505051700055",
                "code": "T-102",
                "name": "أ/ هبة إبراهيم يوسف",
                "subject": "الرياضيات",
                "status": "على رأس العمل",
                "emp_status": "مثبت",
                "cadre_job": "معلم",
                "quota": 20,
                "is_frozen": 0,
                "schedule": {},
            },
        ],
        "contract_teachers": [
            {
                "id": 77,
                "nid": "29501011700099",
                "name": "أ/ سارة خالد مصطفى",
                "subject": "اللغة الإنجليزية",
                "status": "تعاقد",
                "quota": 16,
                "is_frozen": 0,
                "schedule": {},
            }
        ],
        "system_roles": [
            {
                "role_key": "super_admin",
                "role_name": "المدير العام (تجربة)",
                "password_hash": _sha256("2026"),
                "redirect_url": "admin-roles.html",
            },
            {
                "role_key": "student_affairs",
                "role_name": "شئون التلاميذ (تجربة)",
                "password_hash": _sha256("2026"),
                "redirect_url": "stu.html",
            },
        ],
        "system_capsules": [
            {
                "id": "school_info",
                "updatedat": "2027-01-01T08:00:00Z",
                "data": {
                    "school_name": "مدرسة الشهيد أشرف حبيب الابتدائية (بيئة تجريبية)",
                    "year": "2026/2027",
                },
            },
            {
                "id": "control_master_grade_الأول",
                "updatedat": "2027-01-01T08:00:00Z",
                "data": {
                    "committees": [
                        {"id": 1, "name": "لجنة 1 (تجريبية)", "students": ["STU-1001", "STU-1002"]}
                    ]
                },
            },
        ],
        "supervision": [
            {
                "id": "sup-sun-lower",
                "day": "الأحد",
                "stage": "lower",
                "data": {"gate": "أ/ محمود سعيد عبد الله"},
            }
        ],
        "daily_logs": [
            {
                "id": "admin_broadcast_messages_v1",
                "log_type": "broadcast",
                "updated_at": "2027-01-01T08:00:00Z",
                "data": {"messages": [{"text": "رسالة تجريبية في بيئة الاختبار"}]},
            }
        ],
        "teacher_requests": [
            {
                "id": "req-cloud-99",
                "teacher_nid": "28001011700011",
                "status": "جديد",
                "created_at": "2027-01-01T08:05:00Z",
                "message": "طلب تجريبي مضاف أونلاين (يجب أن يظل سليماً بعد المزامنة)",
            }
        ],
        "primary_registration": [
            {
                "id": "reg-1",
                "c1": "أحمد",
                "c2": "محمد",
                "c3": "علي",
                "c4": "سالم",
                "c5": "إبراهيم",
                "created_at": "2027-01-01T07:00:00Z",
            },
            {
                "id": "reg-2",
                "c1": "نور",
                "c2": "خالد",
                "c3": "حسن",
                "c4": "عمر",
                "c5": "طه",
                "created_at": "2027-01-01T07:30:00Z",
            },
        ],
        "reserve_exclusions": [{"id": 1, "data": ["28001011700011"]}],
        "school_map": [{"id": "main_layout", "map_data": {"floors": 2, "rooms": 12}}],
    }


def make_stub_handler(store: dict[str, dict[str, dict[str, Any]]], lock: threading.Lock):
    class StubHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, status: int, body: Any, extra_headers: dict[str, str] | None = None) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def do_HEAD(self) -> None:  # noqa: N802
            self.send_response(200)
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            if not parsed.path.startswith("/rest/v1/"):
                self._send_json(200, {"ok": True, "stub": True})
                return
            tbl = parsed.path[len("/rest/v1/") :]
            with lock:
                rows = list(store.get(tbl, {}).values())
            range_hdr = self.headers.get("Range")
            if range_hdr and "-" in range_hdr:
                span = range_hdr.split("=", 1)[-1].strip()
                s_str, e_str = span.split("-", 1)
                start, end = int(s_str), int(e_str)
            else:
                start, end = 0, max(len(rows) - 1, 0)
            sliced = rows[start : end + 1]
            cr = f"{start}-{start + len(sliced) - 1}/{len(rows)}" if sliced else f"*/{len(rows)}"
            self._send_json(200, sliced, {"Content-Range": cr})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            tbl = parsed.path[len("/rest/v1/") :]
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            rows = payload if isinstance(payload, list) else [payload]
            pk = TABLE_PKS[tbl]
            with lock:
                bucket = store.setdefault(tbl, {})
                for row in rows:
                    bucket[str(row[pk])] = dict(row)
            self._send_json(201, rows)

        def do_DELETE(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            tbl = parsed.path[len("/rest/v1/") :]
            params = urllib.parse.parse_qs(parsed.query)
            pk = TABLE_PKS[tbl]
            expr = params.get(pk, [""])[0]
            if expr.startswith("eq."):
                key_val = expr[3:]
                with lock:
                    store.get(tbl, {}).pop(key_val, None)
            self.send_response(204)
            self.end_headers()

    return StubHandler


def main() -> int:
    parser = argparse.ArgumentParser(description="Run MR_ZEZO_SCHOOL offline mode on safe mockup data.")
    parser.add_argument("--port", type=int, default=3000)
    parser.add_argument("--cloud-port", type=int, default=3098)
    parser.add_argument("--offline", action="store_true", help="Simulate unreachable internet/cloud")
    parser.add_argument("--no-browser", action="store_true", help="Do not auto-open browser")
    args = parser.parse_args()

    lock = threading.Lock()
    store = {
        tbl: {str(row[TABLE_PKS[tbl]]): dict(row) for row in rows}
        for tbl, rows in build_mockup_dataset().items()
    }

    with tempfile.TemporaryDirectory(prefix="zezo_mockup_") as tmp:
        tmp_path = Path(tmp)
        stub = http.server.ThreadingHTTPServer(("127.0.0.1", args.cloud_port), make_stub_handler(store, lock))
        stub_thread = threading.Thread(target=stub.serve_forever, daemon=True)
        stub_thread.start()

        cfg = {
            "host": "127.0.0.1",
            "port": args.port,
            "supabase_url": f"http://127.0.0.1:{args.cloud_port}",
            "supabase_anon_key": "mockup-anon-key",
            "db_path": str(tmp_path / "data" / "zezo_local.db"),
            "backup_dir": str(tmp_path / "Backup"),
            "log_path": str(tmp_path / "logs" / "server.log"),
            "backup_retention": 20,
            "online_check_timeout": 1.0,
            "system_tables": local_server.DEFAULT_SYSTEM_TABLES,
        }
        cfg_path = tmp_path / "config.json"
        cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        srv = local_server.create_server(
            base_dir=REPO_ROOT,
            config_path=cfg_path,
            port=args.port,
            online_checker=(lambda: False) if args.offline else (lambda: True),
        )
        url = f"http://127.0.0.1:{args.port}/index.html"
        print("=" * 64)
        print("MR_ZEZO_SCHOOL — بيئة تجربة وهمية معزولة (Mockup Sandbox)")
        print("=" * 64)
        print(f"التطبيق المحلي:   {url}")
        print(f"السحابة الوهمية:  http://127.0.0.1:{args.cloud_port}")
        print(f"مجلد البيانات:    {tmp_path}")
        print("بيانات الدخول:    super_admin  |  كلمة المرور: 2026")
        print("أول خطوة:         اضغط (سحب أول نسخة من السحابة) على صفحة الدخول")
        print("إيقاف التجربة:    Ctrl+C (يحذف البيانات المؤقتة تلقائياً)")
        print("=" * 64)

        if not args.no_browser:
            threading.Timer(0.6, lambda: webbrowser.open(url)).start()

        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            print("\nتم إيقاف بيئة التجربة الوهمية.")
        finally:
            srv.server_close()
            stub.shutdown()
            stub.server_close()
            time.sleep(0.05)
    return 0


if __name__ == "__main__":
    sys.exit(main())
