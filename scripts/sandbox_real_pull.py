"""Real-Pull / Simulated-Push Sandbox for MR_ZEZO_SCHOOL.

Lets you safely test the REAL production Supabase data locally:
  - Pull (GET): forwards READ-ONLY GET requests to the real Supabase project
    and mirrors the pulled snapshot in memory as a simulated cloud.
  - Push / Delta Sync (POST / DELETE): NEVER touches real Supabase! Applies
    changes strictly to the in-memory simulated cloud and records a full
    conflict & sanitizer report at http://127.0.0.1:3098/__sandbox/report.

Zero write methods (POST/PATCH/PUT/DELETE) are ever forwarded to real Supabase.

Usage:
    python sandbox_real_pull.py
    python sandbox_real_pull.py --port 3000 --proxy-port 3098 --no-browser
"""

from __future__ import annotations

import argparse
import html as html_lib
import http.server
import json
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import local_server

REPO_ROOT = Path(__file__).resolve().parent.parent

STUDENT_EPHEMERAL_FIELDS = (
    "internal_key",
    "age_day",
    "age_month",
    "age_year",
    "is_class_transferred",
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class SandboxCloudState:
    """In-memory mirror of real pulled data + intercepted write/conflict log."""

    def __init__(self, real_supabase_url: str, real_anon_key: str, table_pks: dict[str, str]) -> None:
        self.real_supabase_url = real_supabase_url.rstrip("/")
        self.real_anon_key = real_anon_key
        self.table_pks = dict(table_pks)
        self.lock = threading.Lock()
        # Initial read-only snapshot from real Supabase (immutable baseline per PK).
        self.baseline: dict[str, dict[str, dict[str, Any]]] = {}
        # Simulated cloud state (baseline + intercepted upserts/deletes + simulated external edits).
        self.cloud: dict[str, dict[str, dict[str, Any]]] = {}
        # Simulated external online edits (e.g. from teacher-portal/parent-services while offline).
        self.external_edits: list[dict[str, Any]] = []
        # Every intercepted write from Delta Sync Push.
        self.push_log: list[dict[str, Any]] = []
        self.sanitizer_warnings: list[dict[str, Any]] = []
        self.conflicts: list[dict[str, Any]] = []
        self.pull_count = 0
        self.last_pull_at: str | None = None

    def record_pulled_rows(self, table: str, rows: list[dict[str, Any]]) -> None:
        pk_col = self.table_pks.get(table, "id")
        with self.lock:
            base_tbl = self.baseline.setdefault(table, {})
            cloud_tbl = self.cloud.setdefault(table, {})
            for row in rows:
                if not isinstance(row, dict) or pk_col not in row:
                    continue
                pk = str(row[pk_col])
                base_tbl[pk] = dict(row)
                cloud_tbl.setdefault(pk, dict(row))
            self.last_pull_at = _utc_now()

    def apply_simulated_upsert(self, table: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        pk_col = self.table_pks.get(table, "id")
        with self.lock:
            cloud_tbl = self.cloud.setdefault(table, {})
            base_tbl = self.baseline.setdefault(table, {})
            ext_keys = {(e["table"], e["pk"]) for e in self.external_edits}
            for row in rows:
                pk = str(row.get(pk_col, ""))
                # Sanitizer leak check (should never happen).
                if table == "students":
                    leaked = [f for f in STUDENT_EPHEMERAL_FIELDS if f in row]
                    if leaked:
                        self.sanitizer_warnings.append({
                            "time": _utc_now(),
                            "table": table,
                            "pk": pk,
                            "issue": f"حقول مؤقتة متسربة: {', '.join(leaked)}",
                        })
                elif table == "contract_teachers":
                    val = row.get("id")
                    if isinstance(val, (int, float)) and not isinstance(val, bool):
                        self.sanitizer_warnings.append({
                            "time": _utc_now(),
                            "table": table,
                            "pk": pk,
                            "issue": f"تسرب حقل id الرقمي ({val})",
                        })

                existed_in_base = pk in base_tbl
                existed_in_cloud = pk in cloud_tbl
                if (table, pk) in ext_keys:
                    self.conflicts.append({
                        "time": _utc_now(),
                        "table": table,
                        "pk": pk,
                        "operation": "UPSERT",
                        "note": "تعارض مع تعديل خارجي محاكى (تطبيق Last-Write-Wins: النسخة المحلية تفوز)",
                    })
                action = "UPDATE" if (existed_in_base or existed_in_cloud) else "INSERT"
                cloud_tbl[pk] = dict(row)
                self.push_log.append({
                    "time": _utc_now(),
                    "table": table,
                    "pk": pk,
                    "operation": "UPSERT",
                    "action": action,
                })
        return rows

    def apply_simulated_delete(self, table: str, pk: str) -> None:
        with self.lock:
            cloud_tbl = self.cloud.setdefault(table, {})
            existed = pk in cloud_tbl
            ext_keys = {(e["table"], e["pk"]) for e in self.external_edits}
            if (table, pk) in ext_keys:
                self.conflicts.append({
                    "time": _utc_now(),
                    "table": table,
                    "pk": pk,
                    "operation": "DELETE",
                    "note": "حذف محلي لسجل عُدّل خارجياً (تطبيق Last-Write-Wins)",
                })
            cloud_tbl.pop(pk, None)
            self.push_log.append({
                "time": _utc_now(),
                "table": table,
                "pk": pk,
                "operation": "DELETE",
                "action": "DELETED" if existed else "ALREADY_ABSENT",
            })

    def inject_external_teacher_request(self) -> dict[str, Any]:
        req_id = f"sim-ext-{int(time.time() * 1000)}"
        row = {
            "id": req_id,
            "teacher_nid": "00000000000000",
            "status": "جديد",
            "created_at": _utc_now(),
            "message": "طلب معلم محاكى أُضيف أونلاين أثناء عملك أوفلاين",
        }
        with self.lock:
            self.cloud.setdefault("teacher_requests", {})[req_id] = row
            self.external_edits.append({
                "time": _utc_now(),
                "table": "teacher_requests",
                "pk": req_id,
                "note": "طلب خارجي محاكى أُضيف للسحابة أثناء العمل المحلي",
            })
        return row

    def build_report(self) -> dict[str, Any]:
        with self.lock:
            per_table = {}
            for tbl in sorted(set(self.table_pks) | set(self.baseline) | set(self.cloud)):
                base_rows = len(self.baseline.get(tbl, {}))
                cloud_rows = len(self.cloud.get(tbl, {}))
                upserts = sum(1 for e in self.push_log if e["table"] == tbl and e["operation"] == "UPSERT")
                deletes = sum(1 for e in self.push_log if e["table"] == tbl and e["operation"] == "DELETE")
                per_table[tbl] = {
                    "pulled_from_real": base_rows,
                    "simulated_cloud_now": cloud_rows,
                    "simulated_upserts": upserts,
                    "simulated_deletes": deletes,
                }
            ext_survived = [
                e for e in self.external_edits if e["pk"] in self.cloud.get(e["table"], {})
            ]
            return {
                "mode": "REAL_PULL_SIMULATED_PUSH",
                "real_supabase_writes": 0,
                "real_supabase_url": self.real_supabase_url,
                "last_pull_at": self.last_pull_at,
                "total_intercepted_writes": len(self.push_log),
                "total_upserts": sum(1 for e in self.push_log if e["operation"] == "UPSERT"),
                "total_deletes": sum(1 for e in self.push_log if e["operation"] == "DELETE"),
                "conflicts_count": len(self.conflicts),
                "sanitizer_warnings_count": len(self.sanitizer_warnings),
                "external_edits_count": len(self.external_edits),
                "external_edits_survived": len(ext_survived),
                "tables": per_table,
                "conflicts": list(self.conflicts),
                "sanitizer_warnings": list(self.sanitizer_warnings),
                "recent_push_log": list(self.push_log[-100:]),
            }


def render_report_html(report: dict[str, Any]) -> bytes:
    rows_html = ""
    for tbl, info in report["tables"].items():
        rows_html += (
            f"<tr>"
            f"<td dir='ltr'><code>{html_lib.escape(tbl)}</code></td>"
            f"<td>{info['pulled_from_real']}</td>"
            f"<td>{info['simulated_upserts']}</td>"
            f"<td>{info['simulated_deletes']}</td>"
            f"<td>{info['simulated_cloud_now']}</td>"
            f"</tr>"
        )
    warn_html = (
        "<p class='ok'>لا توجد أي تحذيرات في تنقية الحقول (Sanitizer OK).</p>"
        if not report["sanitizer_warnings"]
        else "<ul>" + "".join(
            f"<li class='bad'><code>{html_lib.escape(w['table'])}/{html_lib.escape(w['pk'])}</code>: {html_lib.escape(w['issue'])}</li>"
            for w in report["sanitizer_warnings"]
        ) + "</ul>"
    )
    conflict_html = (
        "<p class='ok'>لا توجد تعارضات مسجلة حتى الآن.</p>"
        if not report["conflicts"]
        else "<ul>" + "".join(
            f"<li><code>{html_lib.escape(c['table'])}/{html_lib.escape(c['pk'])}</code> ({html_lib.escape(c['operation'])}): {html_lib.escape(c['note'])}</li>"
            for c in report["conflicts"]
        ) + "</ul>"
    )
    log_html = (
        "<p>لم يتم تنفيذ أي عملية مزامنة (Push) إلى السحابة المحاكاة بعد.</p>"
        if not report["recent_push_log"]
        else "<table><tr><th>الوقت</th><th>الجدول</th><th>المفتاح</th><th>العملية</th><th>النتيجة</th></tr>"
        + "".join(
            f"<tr><td dir='ltr'>{html_lib.escape(e['time'][:19])}</td>"
            f"<td dir='ltr'><code>{html_lib.escape(e['table'])}</code></td>"
            f"<td dir='ltr'><code>{html_lib.escape(e['pk'])}</code></td>"
            f"<td>{html_lib.escape(e['operation'])}</td>"
            f"<td>{html_lib.escape(e['action'])}</td></tr>"
            for e in reversed(report["recent_push_log"])
        )
        + "</table>"
    )
    doc = f"""<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
<meta charset="UTF-8">
<title>تقرير محاكاة المزامنة — MR_ZEZO_SCHOOL</title>
<style>
  body {{ font-family: Cairo, Tahoma, Arial, sans-serif; background: #f8fafc; color: #0f172a; margin: 0; padding: 24px; }}
  .wrap {{ max-width: 1000px; margin: 0 auto; }}
  .hero {{ background: #0f172a; color: #fff; padding: 20px 24px; border-radius: 14px; border-right: 6px solid #22c55e; margin-bottom: 20px; }}
  .hero h1 {{ margin: 0 0 8px; font-size: 22px; }}
  .hero p {{ margin: 0; color: #cbd5e1; font-size: 14px; }}
  .cards {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 12px; margin-bottom: 20px; }}
  .card {{ background: #fff; border: 1px solid #cbd5e1; border-radius: 12px; padding: 14px; text-align: center; }}
  .card b {{ display: block; font-size: 26px; color: #1d4ed8; }}
  .card.safe b {{ color: #16a34a; }}
  .card.warn b {{ color: #dc2626; }}
  .box {{ background: #fff; border: 1px solid #cbd5e1; border-radius: 12px; padding: 18px; margin-bottom: 18px; }}
  .box h2 {{ margin: 0 0 12px; font-size: 17px; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 14px; }}
  th, td {{ border: 1px solid #e2e8f0; padding: 8px 10px; text-align: center; }}
  th {{ background: #f1f5f9; }}
  .ok {{ color: #15803d; font-weight: 700; }}
  .bad {{ color: #b91c1c; font-weight: 700; }}
  .actions {{ display: flex; gap: 10px; flex-wrap: wrap; margin-bottom: 18px; }}
  button, a.btn {{ background: #1d4ed8; color: #fff; border: none; border-radius: 8px; padding: 9px 16px; cursor: pointer; text-decoration: none; font-weight: 700; font-size: 14px; }}
  button.alt {{ background: #0f766e; }}
</style>
</head>
<body>
<div class="wrap">
  <div class="hero">
    <h1>تقرير السحابة المحاكاة (قراءة حقيقية — كتابة وهمية)</h1>
    <p>أي عملية سحب (Pull) تقرأ من Supabase الحقيقي للقراءة فقط. وأي عملية مزامنة (Push) تُنفّذ هنا في الذاكرة فقط — <b>صفر تعديلات على السحابة الحقيقية</b>.</p>
  </div>
  <div class="actions">
    <a class="btn" href="/__sandbox/report">تحديث التقرير</a>
    <a class="btn" href="/__sandbox/report.json">عرض JSON</a>
    <form method="POST" action="/__sandbox/simulate-external" style="margin:0;">
      <button type="submit" class="alt">محاكاة طلب معلم خارجي أُضيف أونلاين</button>
    </form>
  </div>
  <div class="cards">
    <div class="card safe"><b>{report['real_supabase_writes']}</b>كتابة على السحابة الحقيقية</div>
    <div class="card"><b>{report['total_upserts']}</b>UPSERT مُحاكى</div>
    <div class="card"><b>{report['total_deletes']}</b>DELETE مُحاكى</div>
    <div class="card {'warn' if report['conflicts_count'] else ''}"><b>{report['conflicts_count']}</b>تعارضات مرصودة</div>
    <div class="card {'warn' if report['sanitizer_warnings_count'] else 'safe'}"><b>{report['sanitizer_warnings_count']}</b>تحذيرات تنقية</div>
    <div class="card safe"><b>{report['external_edits_survived']}/{report['external_edits_count']}</b>طلبات خارجية سليمة</div>
  </div>
  <div class="box">
    <h2>ملخص الجداول الـ 11</h2>
    <table>
      <tr><th>الجدول</th><th>مسحوب من الحقيقي</th><th>UPSERT محاكى</th><th>DELETE محاكى</th><th>في السحابة المحاكاة الآن</th></tr>
      {rows_html}
    </table>
  </div>
  <div class="box">
    <h2>فحص تنقية الحقول (Sanitizer)</h2>
    {warn_html}
  </div>
  <div class="box">
    <h2>التعارضات المرصودة</h2>
    {conflict_html}
  </div>
  <div class="box">
    <h2>سجل آخر عمليات المزامنة المُلتقطة</h2>
    {log_html}
  </div>
</div>
</body>
</html>"""
    return doc.encode("utf-8")


def make_proxy_handler(state: SandboxCloudState):
    class SandboxProxyHandler(http.server.BaseHTTPRequestHandler):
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

        def _send_html(self, status: int, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _proxy_readonly_get(self, path_and_query: str, *, is_table_rest: bool = False) -> None:
            upstream_url = f"{state.real_supabase_url}{path_and_query}"
            headers = {
                "apikey": state.real_anon_key,
                "Authorization": f"Bearer {state.real_anon_key}",
            }
            for fwd in ("Range", "Accept"):
                val = self.headers.get(fwd)
                if val:
                    headers[fwd] = val
            req = urllib.request.Request(upstream_url, method="GET", headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    data = resp.read()
                    if is_table_rest:
                        parsed = urllib.parse.urlparse(path_and_query)
                        tbl = parsed.path[len("/rest/v1/") :]
                        try:
                            rows = json.loads(data.decode("utf-8"))
                            if isinstance(rows, list):
                                state.record_pulled_rows(tbl, rows)
                        except (ValueError, UnicodeDecodeError):
                            pass
                    self.send_response(resp.status)
                    ctype = resp.headers.get("Content-Type", "application/octet-stream")
                    self.send_header("Content-Type", ctype)
                    cr = resp.headers.get("Content-Range")
                    if cr:
                        self.send_header("Content-Range", cr)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
            except urllib.error.HTTPError as exc:
                err_data = exc.read()
                self.send_response(exc.code)
                self.send_header("Content-Type", exc.headers.get("Content-Type", "application/json"))
                self.send_header("Content-Length", str(len(err_data)))
                self.end_headers()
                self.wfile.write(err_data)
            except Exception as exc:
                self._send_json(502, {"error": f"Read-only proxy failed: {exc}"})

        def do_HEAD(self) -> None:  # noqa: N802
            # Always reply 200 locally so health/push reachability checks reach our simulator.
            self.send_response(200)
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/__sandbox/report":
                self._send_html(200, render_report_html(state.build_report()))
                return
            if parsed.path == "/__sandbox/report.json":
                self._send_json(200, state.build_report())
                return
            if parsed.path.startswith("/rest/v1/"):
                self._proxy_readonly_get(self.path, is_table_rest=True)
                return
            if parsed.path.startswith("/storage/v1/object/public/"):
                self._proxy_readonly_get(self.path, is_table_rest=False)
                return
            self._send_json(200, {"ok": True, "sandbox": "read_only_pull_simulated_push"})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/__sandbox/simulate-external":
                state.inject_external_teacher_request()
                self.send_response(303)
                self.send_header("Location", "/__sandbox/report")
                self.end_headers()
                return
            if not parsed.path.startswith("/rest/v1/"):
                self._send_json(404, {"error": "Unknown sandbox endpoint"})
                return
            tbl = parsed.path[len("/rest/v1/") :]
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8") if length > 0 else "[]"
            payload = json.loads(raw)
            rows = payload if isinstance(payload, list) else [payload]
            applied = state.apply_simulated_upsert(tbl, rows)
            self._send_json(201, applied)

        def do_PATCH(self) -> None:  # noqa: N802
            self._send_json(405, {"error": "PATCH is blocked in sandbox (never forwarded to real Supabase)"})

        def do_PUT(self) -> None:  # noqa: N802
            self._send_json(405, {"error": "PUT is blocked in sandbox (never forwarded to real Supabase)"})

        def do_DELETE(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            if not parsed.path.startswith("/rest/v1/"):
                self._send_json(404, {"error": "Unknown sandbox endpoint"})
                return
            tbl = parsed.path[len("/rest/v1/") :]
            pk_col = state.table_pks.get(tbl, "id")
            params = urllib.parse.parse_qs(parsed.query)
            expr = params.get(pk_col, [""])[0]
            if expr.startswith("eq."):
                state.apply_simulated_delete(tbl, expr[3:])
            self.send_response(204)
            self.end_headers()

    return SandboxProxyHandler


def main() -> int:
    parser = argparse.ArgumentParser(
        description="MR_ZEZO_SCHOOL sandbox: REAL read-only Pull from Supabase + SIMULATED Push/Delta Sync."
    )
    parser.add_argument("--port", type=int, default=3000)
    parser.add_argument("--proxy-port", type=int, default=3098)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()

    base_cfg = local_server.load_config(REPO_ROOT)
    real_url = str(base_cfg.get("supabase_url", local_server.DEFAULT_SUPABASE_URL)).strip()
    real_key = local_server.resolve_supabase_anon_key(base_cfg, REPO_ROOT)
    if not real_url or not real_key:
        print("تعذر العثور على رابط أو مفتاح Supabase في config.json أو zezo-db.js.")
        return 1

    system_tables = base_cfg.get("system_tables", local_server.DEFAULT_SYSTEM_TABLES)
    table_pks = {tbl_name: str(meta["pk"]) for tbl_name, meta in system_tables.items()}
    state = SandboxCloudState(real_url, real_key, table_pks)

    with tempfile.TemporaryDirectory(prefix="zezo_real_sandbox_") as tmp:
        tmp_path = Path(tmp)
        proxy = http.server.ThreadingHTTPServer(
            ("127.0.0.1", args.proxy_port),
            make_proxy_handler(state),
        )
        threading.Thread(target=proxy.serve_forever, daemon=True).start()

        cfg = dict(base_cfg)
        cfg.update({
            "host": "127.0.0.1",
            "port": args.port,
            "supabase_url": f"http://127.0.0.1:{args.proxy_port}",
            "supabase_anon_key": "sandbox-local-proxy-key",
            "db_path": str(tmp_path / "data" / "zezo_local.db"),
            "backup_dir": str(tmp_path / "Backup"),
            "log_path": str(tmp_path / "logs" / "server.log"),
        })
        cfg_path = tmp_path / "config.json"
        cfg_path.write_text(json.dumps({k: v for k, v in cfg.items() if not k.endswith("_resolved")}, ensure_ascii=False, default=str), encoding="utf-8")

        srv = local_server.create_server(
            base_dir=REPO_ROOT,
            config_path=cfg_path,
            port=args.port,
            online_checker=lambda: True,
        )

        app_url = f"http://localhost:{args.port}/index.html"
        report_url = f"http://127.0.0.1:{args.proxy_port}/__sandbox/report"
        print("=" * 70)
        print("MR_ZEZO_SCHOOL — تجربة حقيقية آمنة (سحب حقيقي + مزامنة محاكاة)")
        print("=" * 70)
        print(f"التطبيق المحلي:     {app_url}")
        print(f"تقرير المحاكاة:     {report_url}")
        print(f"مصدر السحب (GET):   {real_url} (للقراءة فقط!)")
        print(f"وجهة المزامنة:      سحابة وهمية في الذاكرة (0 كتابة على الحقيقي!)")
        print("-" * 70)
        print("تحذير مهم: اختبر المزامنة عبر زر (مزامنة التغييرات الآن) داخل")
        print("admin-roles.html فقط — ولا تضغط (استعادة طوارئ للسحابة) أثناء التجربة.")
        print("إيقاف التجربة: Ctrl+C")
        print("=" * 70)

        if not args.no_browser:
            threading.Timer(0.6, lambda: webbrowser.open(app_url)).start()

        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            print("\nتم إيقاف بيئة المحاكاة.")
        finally:
            srv.server_close()
            proxy.shutdown()
            proxy.server_close()
            time.sleep(0.05)
    return 0


if __name__ == "__main__":
    sys.exit(main())
