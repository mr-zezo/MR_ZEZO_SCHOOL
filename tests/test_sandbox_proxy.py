"""Unit tests for sandbox_real_pull.py read-only Pull / simulated Push proxy."""

from __future__ import annotations

import http.server
import json
import threading
import unittest
import urllib.error
import urllib.request
from typing import Any

import sys as _sys
from pathlib import Path as _Path
_SCRIPTS = str(_Path(__file__).resolve().parent.parent / "scripts")
if _SCRIPTS not in _sys.path:
    _sys.path.insert(0, _SCRIPTS)
import sandbox_real_pull


class TestSandboxProxy(unittest.TestCase):
    def setUp(self) -> None:
        self.upstream_methods: list[tuple[str, str]] = []
        self.upstream_data = {
            "students": [{"code": "S1", "name": "أحمد"}],
            "contract_teachers": [{"nid": "29901011700011", "name": "سارة"}],
            "teacher_requests": [{"id": "req-1", "status": "جديد"}],
        }
        outer = self

        class FakeRealSupabase(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                outer.upstream_methods.append(("GET", self.path))
                tbl = self.path.split("?", 1)[0][len("/rest/v1/") :]
                rows = outer.upstream_data.get(tbl, [])
                raw = json.dumps(rows, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Range", f"0-{len(rows)-1}/{len(rows)}" if rows else "*/0")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self) -> None:  # noqa: N802
                outer.upstream_methods.append(("POST", self.path))
                self.send_response(500)
                self.end_headers()

            def do_DELETE(self) -> None:  # noqa: N802
                outer.upstream_methods.append(("DELETE", self.path))
                self.send_response(500)
                self.end_headers()

            def do_PATCH(self) -> None:  # noqa: N802
                outer.upstream_methods.append(("PATCH", self.path))
                self.send_response(500)
                self.end_headers()

        self.upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeRealSupabase)
        self.upstream_url = f"http://127.0.0.1:{self.upstream.server_address[1]}"
        threading.Thread(target=self.upstream.serve_forever, daemon=True).start()

        self.state = sandbox_real_pull.SandboxCloudState(
            self.upstream_url,
            "fake-anon-key",
            {"students": "code", "contract_teachers": "nid", "teacher_requests": "id"},
        )
        self.proxy = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0),
            sandbox_real_pull.make_proxy_handler(self.state),
        )
        self.proxy_url = f"http://127.0.0.1:{self.proxy.server_address[1]}"
        threading.Thread(target=self.proxy.serve_forever, daemon=True).start()

    def tearDown(self) -> None:
        self.proxy.shutdown()
        self.proxy.server_close()
        self.upstream.shutdown()
        self.upstream.server_close()

    def _req(self, path: str, method: str = "GET", body: Any = None) -> tuple[int, str]:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            f"{self.proxy_url}{path}",
            data=data,
            method=method,
            headers={"Content-Type": "application/json"} if data is not None else {},
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8")

    def test_pull_is_readonly_and_writes_never_touch_real_upstream(self) -> None:
        # 1. GET forwards read-only to upstream and populates baseline.
        st, raw = self._req("/rest/v1/students?select=*")
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw)[0]["code"], "S1")

        # 2. Simulate external cloud teacher_request added while offline.
        ext_row = self.state.inject_external_teacher_request()

        # 3. POST upsert (with leaked ephemeral field to test sanitizer warning).
        st, _ = self._req(
            "/rest/v1/students?on_conflict=code",
            method="POST",
            body=[{"code": "S1", "name": "أحمد معدل", "internal_key": "LEAK"}],
        )
        self.assertEqual(st, 201)

        # 4. POST upsert touching the simulated external edit -> conflict detected.
        st, _ = self._req(
            "/rest/v1/teacher_requests?on_conflict=id",
            method="POST",
            body=[{"id": ext_row["id"], "status": "منجز"}],
        )
        self.assertEqual(st, 201)

        # 5. DELETE intercepted cleanly.
        st, _ = self._req("/rest/v1/students?code=eq.S1", method="DELETE")
        self.assertEqual(st, 204)

        # 6. PATCH/PUT blocked.
        st_patch, _ = self._req("/rest/v1/students?code=eq.S1", method="PATCH", body={"name": "x"})
        st_put, _ = self._req("/rest/v1/students?code=eq.S1", method="PUT", body={"name": "x"})
        self.assertEqual(st_patch, 405)
        self.assertEqual(st_put, 405)

        # Guarantee: ONLY GET ever reached upstream!
        self.assertTrue(all(m == "GET" for m, _ in self.upstream_methods), self.upstream_methods)

        # Report reflects simulated counts, sanitizer warning, conflict, and surviving external row.
        st, rep_raw = self._req("/__sandbox/report.json")
        self.assertEqual(st, 200)
        rep = json.loads(rep_raw)
        self.assertEqual(rep["real_supabase_writes"], 0)
        self.assertEqual(rep["total_upserts"], 2)
        self.assertEqual(rep["total_deletes"], 1)
        self.assertEqual(rep["sanitizer_warnings_count"], 1)
        self.assertEqual(rep["conflicts_count"], 1)
        self.assertEqual(rep["external_edits_survived"], 1)

        st_html, html_raw = self._req("/__sandbox/report")
        self.assertEqual(st_html, 200)
        self.assertIn("صفر تعديلات على السحابة الحقيقية", html_raw)


if __name__ == "__main__":
    unittest.main()
