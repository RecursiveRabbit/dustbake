import base64
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from dustbake_dashboard import JobStore, make_handler


class DashboardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = JobStore(Path(self.tmp.name), mock=True)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.store, {"localhost", "127.0.0.1"}))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.tmp.cleanup()

    def request(self, path, method="GET", value=None, origin=None):
        data = None if value is None else json.dumps(value).encode()
        request = urllib.request.Request(self.base + path, data=data, method=method)
        if value is not None:
            request.add_header("Content-Type", "application/json")
            request.add_header("X-Requested-With", "XMLHttpRequest")
        if origin:
            request.add_header("Origin", origin)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.read()

    def json_request(self, path, method="GET", value=None, origin=None):
        status, body = self.request(path, method, value, origin)
        return status, json.loads(body)

    def wait(self, job_id, wanted="succeeded"):
        for _ in range(100):
            _, job = self.json_request(f"/api/jobs/{job_id}")
            if job["status"] == wanted:
                return job
            if job["status"] == "failed":
                self.fail(f"job failed: {job.get('error')}")
            time.sleep(0.03)
        self.fail("job did not finish")

    def test_origin_with_port_is_same_origin(self):
        """A browser Origin carries the port; refusing it was the NetworkError (#1158).

        The Origin is compared with the request's own Host header, which carries the same port,
        so a page served from this service can post to it; a foreign origin is still refused.
        """
        body = {"filename": "page.glb", "description": "origin check", "views": 4,
                "atlas": 512, "data_b64": base64.b64encode(b"glb").decode()}
        status, _ = self.json_request("/api/jobs", "POST", body, origin=self.base)
        self.assertEqual(status, 202, "a same-origin POST from a browser was refused")
        status, payload = self.json_request("/api/jobs", "POST", body, origin="http://evil.example:18900")
        self.assertEqual(status, 403)
        self.assertEqual(payload.get("error"), "origin not allowed")

    def test_mock_job_and_safe_download(self):
        job = self.store.create("tiny.glb", "a tiny chair", 4, 512, b"glb")
        result = self.wait(job["id"])
        self.assertEqual(result["exit_code"], 0)
        self.assertIn("atlas.png", result["files"])
        self.assertIn("model_textured.glb", result["files"])
        status, payload = self.request(f"/api/jobs/{job['id']}/files/model_textured.glb")
        self.assertEqual((status, payload), (200, b"glb"))
        status, _ = self.request(f"/api/jobs/{job['id']}/files/not-a-file")
        self.assertEqual(status, 404)
        status, _ = self.request("/api/jobs/000000000000")
        self.assertEqual(status, 404)
        status, _ = self.request(f"/api/jobs/{job['id']}/files/..%2Fstatus.json")
        self.assertEqual(status, 404)

    def test_post_list_and_health(self):
        payload = base64.b64encode(b"glb").decode()
        status, job = self.json_request("/api/jobs", "POST", {
            "filename": "tiny.glb", "description": "worn red leather", "views": 4, "atlas": 512,
            "data_b64": payload,
        }, origin=f"http://localhost:{self.server.server_port}")
        self.assertEqual(status, 202)
        result = self.wait(job["id"])
        _, listing = self.json_request("/api/jobs")
        self.assertEqual(len(listing["jobs"]), 1)
        self.assertEqual(listing["jobs"][0]["id"], result["id"])
        _, health = self.json_request("/api/health")
        self.assertTrue(health["mock"])
        self.assertTrue(health["worker_alive"])
        self.assertEqual(health["jobs"]["succeeded"], 1)

    def test_validation_and_origin_refusal(self):
        status, error = self.json_request("/api/jobs", "POST", {
            "filename": "bad.exe", "description": "not a model", "views": 4, "atlas": 512,
            "data_b64": "Z2xi",
        })
        self.assertEqual(status, 400)
        self.assertIn("Only .glb, .sculta or .blend", error["error"])
        status, _ = self.json_request("/api/jobs", "POST", {
            "filename": "tiny.glb", "description": "x", "views": 4, "atlas": 512, "data_b64": "Z2xi",
        }, origin="https://attacker.invalid")
        self.assertEqual(status, 403)

    def test_bad_views_and_empty_model(self):
        with self.assertRaises(ValueError):
            self.store.create("tiny.glb", "x", 3, 512, b"glb")
        with self.assertRaises(ValueError):
            self.store.create("tiny.glb", "x", 4, 512, b"")

    # --- the viewer (ticket #1141) ------------------------------------------------

    def test_viewer_page_and_vendored_assets_are_served_from_this_host(self):
        """The viewer must not need a CDN, so three.js is served by this process."""
        for path, kind in (
            ("/viewer.html", "text/html"),
            ("/viewer", "text/html"),
            ("/static/viewer.js", "text/javascript"),
            ("/static/viewer.css", "text/css"),
            ("/static/vendor/three/build/three.module.js", "text/javascript"),
            ("/static/vendor/three/examples/jsm/loaders/GLTFLoader.js", "text/javascript"),
        ):
            status, body = self.request(path)
            self.assertEqual(status, 200, path)
            self.assertTrue(body, path)

    def test_static_route_refuses_traversal_and_unknown_types(self):
        for path in (
            "/static/../dustbake_dashboard.py",
            "/static/%2e%2e/dustbake_dashboard.py",
            "/static/nope.txt",
            "/static/",
            "/static/vendor/three",
        ):
            status, _ = self.request(path)
            self.assertEqual(status, 404, path)

    def test_csp_must_allow_blob_or_embedded_textures_never_decode(self):
        """Regression for the measured fault: a GLB with embedded textures is fetched as a
        blob: URL by GLTFLoader, so a CSP without blob: in connect-src renders the asset
        untextured with no other symptom."""
        status, _ = self.request("/viewer.html")
        self.assertEqual(status, 200)
        with urllib.request.urlopen(self.base + "/viewer.html", timeout=5) as response:
            csp = response.headers.get("Content-Security-Policy", "")
        self.assertIn("connect-src", csp)
        connect = [part for part in csp.split(";") if part.strip().startswith("connect-src")][0]
        self.assertIn("blob:", connect, "connect-src must permit blob: or GLB textures silently fail")
        self.assertIn("blob:", csp.split("img-src")[1].split(";")[0])
        self.assertNotIn("unsafe-eval", csp)

    def test_per_camera_renders_are_served_and_other_names_are_not(self):
        job_dir = self.store.root / "aaaa11112222"
        (job_dir / "out").mkdir(parents=True)
        (job_dir / "status.json").write_text(json.dumps({
            "id": "aaaa11112222", "filename": "m.glb", "description": "x", "views": 4,
            "atlas": 512, "status": "succeeded", "created_at": "2026-12-13T00:00:00Z",
            "started_at": None, "finished_at": None, "exit_code": 0, "error": None, "files": [],
        }))
        (job_dir / "out" / "view_045.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        (job_dir / "out" / "contact_sheet.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        (job_dir / "out" / "secret.txt").write_bytes(b"nope")

        status, body = self.request("/api/jobs/aaaa11112222/files")
        self.assertEqual(status, 200)
        names = json.loads(body)["files"]
        self.assertIn("view_045.png", names)
        self.assertIn("contact_sheet.png", names)
        self.assertNotIn("secret.txt", names)

        self.assertEqual(self.request("/api/jobs/aaaa11112222/files/view_045.png")[0], 200)
        # a per-camera name that does not exist, and a name shaped like a traversal
        self.assertEqual(self.request("/api/jobs/aaaa11112222/files/view_999.png")[0], 404)
        self.assertEqual(self.request("/api/jobs/aaaa11112222/files/..%2fstatus.json")[0], 404)

    def test_head_answers_like_get_without_a_body(self):
        """HEAD must answer what GET answers and send no body (fixed 2026-12-13, dova).

        It was 501 until this change; the guard test that said so was flipped, not deleted.
        """
        get_status, page = self.request("/viewer.html", method="GET")
        head_status, head_body = self.request("/viewer.html", method="HEAD")
        self.assertEqual(get_status, 200)
        self.assertEqual(head_status, 200)
        self.assertEqual(head_body, b"")
        self.assertIn(b"<html", page.lower())
    def test_flag_records_the_users_verdict_beside_the_job(self):
        """#1173: a flag is the user's verdict, stored per job and beside the record, never in it."""
        job = self.store.create("tiny.glb", "a tiny chair", 4, 512, b"glb")
        self.wait(job["id"])
        status, stored = self.json_request(f"/api/jobs/{job['id']}/flag", "POST",
                                           {"whats_wrong": "the arms are wrong", "by": "dova"},
                                           origin=self.base)
        self.assertEqual(status, 201)
        self.assertEqual(stored["whats_wrong"], "the arms are wrong")
        self.assertEqual(stored["by"], "dova")
        self.assertEqual(stored["count"], 1)
        # the measured record is untouched: status, exit_code, files stay
        _, after = self.json_request(f"/api/jobs/{job['id']}")
        self.assertEqual(after["status"], "succeeded")
        self.assertEqual(after["exit_code"], 0)
        self.assertEqual(after["flag"]["whats_wrong"], "the arms are wrong")
        self.assertEqual(after["flag"]["count"], 1)
        # every flag across jobs is one request away (the survey's read)
        status, listing = self.json_request("/api/flags")
        self.assertEqual(status, 200)
        self.assertEqual(len(listing["flags"]), 1)
        self.assertEqual(listing["flags"][0]["job"], job["id"])
        self.assertEqual(listing["flags"][0]["whats_wrong"], "the arms are wrong")
        # a second flag appends (nothing overwritten)
        status, again = self.json_request(f"/api/jobs/{job['id']}/flag", "POST",
                                          {"whats_wrong": "still wrong"})
        self.assertEqual(status, 201)
        self.assertEqual(again["count"], 2)
        self.assertIsNone(again["by"])
        # an empty what's-wrong is refused by name; unknown job -> 404; foreign origin refused
        status, err = self.json_request(f"/api/jobs/{job['id']}/flag", "POST", {"whats_wrong": "   "})
        self.assertEqual(status, 400)
        self.assertIn("whats_wrong", err["error"])
        status, _ = self.json_request("/api/jobs/000000000000/flag", "POST", {"whats_wrong": "x"})
        self.assertEqual(status, 404)
        status, _ = self.json_request(f"/api/jobs/{job['id']}/flag", "POST", {"whats_wrong": "x"},
                                      origin="https://attacker.invalid")
        self.assertEqual(status, 403)

    def test_renders_page_is_served(self):
        """#1173: the page of successful renders exists and is HTML from this host."""
        for path in ("/renders", "/renders.html"):
            status, body = self.request(path)
            self.assertEqual(status, 200, path)
            self.assertIn(b"successful renders", body.lower())
            self.assertIn(b"<html", body.lower())

    def test_request_state_lifecycle(self):
        """#1174 standard: generated is OPEN until a named acceptance makes it achieved; a user
        flag reopens it to failed and keeps the acceptance in the record."""
        job = self.store.create("tiny.glb", "a tiny chair", 4, 512, b"glb")
        self.wait(job["id"])
        _, view = self.json_request(f"/api/jobs/{job['id']}")
        self.assertEqual(view["request"]["state"], "generated_unverified")
        self.assertTrue(view["request"]["open"])
        self.assertEqual(view["request"]["owner"], "requester")
        # only a named acceptance (reader + evidence) makes it achieved
        status, err = self.json_request(f"/api/jobs/{job['id']}/accept", "POST",
                                        {"by": "", "evidence": "read the views"})
        self.assertEqual(status, 400)
        self.assertIn("reader", err["error"])
        status, acc = self.json_request(f"/api/jobs/{job['id']}/accept", "POST",
                                        {"by": "studi", "evidence": "read the 4 views and the grader record"},
                                        origin=self.base)
        self.assertEqual(status, 201)
        self.assertEqual(acc["by"], "studi")
        self.assertIsNotNone(acc["artifact_sha256"])
        _, view = self.json_request(f"/api/jobs/{job['id']}")
        self.assertEqual(view["request"]["state"], "achieved")
        self.assertFalse(view["request"]["open"])
        # a later user flag reopens the request and keeps the acceptance (and the measurements)
        status, _ = self.json_request(f"/api/jobs/{job['id']}/flag", "POST",
                                      {"whats_wrong": "the chair is upside down", "by": "evans"})
        self.assertEqual(status, 201)
        _, view = self.json_request(f"/api/jobs/{job['id']}")
        self.assertEqual(view["request"]["state"], "failed")
        self.assertTrue(view["request"]["open"])
        self.assertIn("upside down", view["request"]["reason"])
        self.assertIsNotNone(view["request"]["acceptance"])
        self.assertEqual(view["status"], "succeeded")   # the pipeline record is untouched
        self.assertEqual(view["exit_code"], 0)
        _, listing = self.json_request("/api/open")
        self.assertEqual([j["id"] for j in listing["open"]], [job["id"]])
        # unknown job -> 404
        status, _ = self.json_request("/api/jobs/000000000000/accept", "POST",
                                      {"by": "x", "evidence": "y"})
        self.assertEqual(status, 404)

    def test_open_page_is_served(self):
        """#1174: the Open work view exists (every open request listed with owner and next action)."""
        for path in ("/open", "/open.html"):
            status, body = self.request(path)
            self.assertEqual(status, 200, path)
            self.assertIn(b"open work", body.lower())



if __name__ == "__main__":
    unittest.main()
