import http.server
import json
import re
import shutil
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

REPO_ROOT = Path(__file__).resolve().parent.parent
EXTERNAL_PORTALS = (
    "teacher-portal.html",
    "parent-services.html",
    "complaint-form.html",
    "complaint-admin.html",
)
FORBIDDEN_EXTERNAL_RE = re.compile(
    r"(?:cdn\.jsdelivr\.net|cdnjs\.cloudflare\.com|cdn\.tailwindcss\.com|"
    r"fonts\.googleapis\.com|fonts\.gstatic\.com|cdn-icons-png\.flaticon\.com|"
    r"/storage/v1/object/public/templates/|/storage/v1/object/public/TEAMEZAN/)",
    re.IGNORECASE,
)


def _minimal_valid_template_bytes(filename: str) -> bytes:
    if filename.lower().endswith(".pdf"):
        return b"%PDF-1.4\n%stub-updated-pdf\n%%EOF\n"
    return b"PK\x03\x04stub-updated-zip-payload-" + filename.encode("utf-8")


class TestAssetRewriting(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.tmpdir.name)
        # Copy repo HTML files + vendor/ into isolated temp base_dir so tests never write data/ or logs/ into repo root.
        for html_file in REPO_ROOT.glob("*.html"):
            shutil.copy2(html_file, self.base_dir / html_file.name)
        shutil.copytree(REPO_ROOT / "vendor", self.base_dir / "vendor")

        self.storage_requests: list[str] = []
        self.corrupt_template: str | None = None
        self.fail_template: str | None = None
        test_self = self

        class StubUpstreamHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path.startswith("/rest/v1/"):
                    body = b"[]"
                    self.close_connection = True
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Range", "*/0")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(body)
                    return

                if parsed.path.startswith("/storage/v1/object/public/"):
                    rel = urllib.parse.unquote(parsed.path[len("/storage/v1/object/public/"):])
                    test_self.storage_requests.append(rel)
                    filename = rel.split("/", 1)[1] if "/" in rel else rel
                    if test_self.fail_template == filename:
                        self.close_connection = True
                        self.send_response(500)
                        self.send_header("Content-Length", "0")
                        self.send_header("Connection", "close")
                        self.end_headers()
                        return
                    if test_self.corrupt_template == filename:
                        body = b"<html>502 Bad Gateway</html>"
                    else:
                        body = _minimal_valid_template_bytes(filename)
                    self.close_connection = True
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(body)
                    return

                self.close_connection = True
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()

        self.stub_server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), StubUpstreamHandler)
        s_host, s_port = self.stub_server.server_address
        self.stub_url = f"http://{s_host}:{s_port}"
        self.stub_thread = threading.Thread(target=self.stub_server.serve_forever, daemon=True)
        self.stub_thread.start()

        (self.base_dir / "config.json").write_text(
            json.dumps(
                {
                    "host": "127.0.0.1",
                    "port": 0,
                    "supabase_url": self.stub_url,
                    "supabase_anon_key": "asset-test-key",
                }
            ),
            encoding="utf-8",
        )
        self.server = local_server.create_server(
            base_dir=self.base_dir,
            port=0,
            online_checker=lambda: False,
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

    def _get(self, path: str):
        url = f"http://{self.host}:{self.port}{path}"
        try:
            with urllib.request.urlopen(url, timeout=10) as resp:
                return resp.status, resp.read(), dict(resp.headers.items())
        except urllib.error.HTTPError as err:
            return err.code, err.read(), dict(err.headers.items())

    def _post_json(self, path: str, payload: dict):
        url = f"http://{self.host}:{self.port}{path}"
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url, data=data, headers={"Content-Type": "application/json"}, method="POST"
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_all_36_in_scope_html_pages_have_zero_external_cdn_or_template_urls(self):
        in_scope = sorted(
            p.name for p in self.base_dir.glob("*.html") if p.name not in EXTERNAL_PORTALS
        )
        self.assertEqual(len(in_scope), 36)

        for filename in in_scope:
            status, raw, headers = self._get(f"/{filename}")
            self.assertEqual(status, 200, filename)
            self.assertIn("text/html", headers.get("Content-Type", ""))
            html = raw.decode("utf-8")
            matches = FORBIDDEN_EXTERNAL_RE.findall(html)
            self.assertEqual(matches, [], f"{filename} still has external URLs: {matches}")

            # Verify no ?nocache= left on rewritten /vendor/ template URLs
            if filename in ("tea-contract-card.html", "tea-incentives.html"):
                self.assertNotIn("?nocache=", html, f"{filename} still has ?nocache=")

            # Confirm uploads URLs are NOT rewritten to /vendor/
            self.assertNotIn("/vendor/uploads/", html)

        # Verify source HTML on disk remains untouched (still GitHub Pages compatible)
        disk_index = (self.base_dir / "index.html").read_text(encoding="utf-8")
        self.assertIn("cdn.jsdelivr.net", disk_index)

    def test_vendor_static_serving_content_types_decoding_and_query_stripping(self):
        checks = [
            ("/vendor/supabase.min.js", "javascript"),
            ("/vendor/fonts/cairo.css", "text/css"),
            ("/vendor/fonts/cairo-arabic-400.woff2", "font/woff2"),
            ("/vendor/fontawesome/webfonts/fa-solid-900.ttf", "font/ttf"),
            ("/vendor/default-avatar.png", "image/png"),
            ("/vendor/templates/TAP%20a.xlsx", "spreadsheetml.sheet"),
            ("/vendor/templates/stcv3.xlsm?nocache=123456", "macroEnabled"),
            ("/vendor/TEAMEZAN/ADD%20DATA%20AGR.pdf", "application/pdf"),
        ]
        for path, expected_ctype in checks:
            status, body, headers = self._get(path)
            self.assertEqual(status, 200, f"Failed {path}")
            self.assertGreater(len(body), 100, f"Empty body for {path}")
            self.assertIn(expected_ctype.lower(), headers.get("Content-Type", "").lower(), path)

        status, _, _ = self._get("/vendor/../config.json")
        self.assertEqual(status, 403)

    def test_external_portals_show_online_only_notice_when_offline_and_serve_when_online(self):
        self.server.online_checker = lambda: False
        for portal in EXTERNAL_PORTALS:
            status, raw, headers = self._get(f"/{portal}")
            self.assertEqual(status, 200, portal)
            html = raw.decode("utf-8")
            self.assertIn('dir="rtl"', html)
            self.assertIn("الإنترنت", html)
            self.assertIn("index.html", html)

        self.server.online_checker = lambda: True
        status, raw, _ = self._get("/teacher-portal.html")
        self.assertEqual(status, 200)
        original = (self.base_dir / "teacher-portal.html").read_text(encoding="utf-8")
        self.assertEqual(raw.decode("utf-8"), original)

    def test_pull_refresh_templates_updates_atomically_and_protects_existing_on_failure(self):
        # Default refresh_templates=False makes zero storage requests
        status, body = self._post_json("/api/backup/pull", {"force_overwrite": False})
        self.assertEqual(status, 200, body)
        self.assertEqual(self.storage_requests, [])

        # Save original TAP a.xlsx and GHONE.xlsm bytes
        orig_tap_a = (self.base_dir / "vendor" / "templates" / "TAP a.xlsx").read_bytes()
        orig_ghone = (self.base_dir / "vendor" / "templates" / "GHONE.xlsm").read_bytes()

        # Simulate one HTTP 500 failure and one corrupt HTML response
        self.fail_template = "TAP a.xlsx"
        status, body = self._post_json(
            "/api/backup/pull", {"force_overwrite": False, "refresh_templates": True}
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["templates_refreshed"], 10)
        self.assertEqual(body["templates_total"], 11)
        self.assertEqual(len(body["template_errors"]), 1)
        # Failed template left completely untouched!
        self.assertEqual(
            (self.base_dir / "vendor" / "templates" / "TAP a.xlsx").read_bytes(), orig_tap_a
        )
        # Healthy template updated atomically!
        self.assertEqual(
            (self.base_dir / "vendor" / "templates" / "GHONE.xlsm").read_bytes(),
            _minimal_valid_template_bytes("GHONE.xlsm"),
        )
        self.assertNotEqual(
            (self.base_dir / "vendor" / "templates" / "GHONE.xlsm").read_bytes(), orig_ghone
        )

        # Corrupt magic bytes also rejected without overwriting existing valid file
        self.fail_template = None
        self.corrupt_template = "ADD DATA AGR.pdf"
        prev_pdf = (self.base_dir / "vendor" / "TEAMEZAN" / "ADD DATA AGR.pdf").read_bytes()
        status, body2 = self._post_json(
            "/api/backup/pull", {"force_overwrite": False, "refresh_templates": True}
        )
        self.assertEqual(status, 200, body2)
        self.assertEqual(body2["templates_refreshed"], 10)
        self.assertEqual(
            (self.base_dir / "vendor" / "TEAMEZAN" / "ADD DATA AGR.pdf").read_bytes(), prev_pdf
        )


if __name__ == "__main__":
    unittest.main()
