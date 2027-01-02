import base64
import gzip
import http.client
import json
import os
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
        # #1176: reader tokens — a name in a body is a string, not an identity.
        self.tokens = {"dova": "tok-dova-9f3c1a", "studi": "tok-studi-4b2e7d",
                       "munu": "tok-munu-7c9a01", "evans": "tok-evans-1d5b8e"}
        self.readers_file = Path(self.tmp.name) / "readers.json"
        self.readers_file.write_text(json.dumps({"readers": {n: {"token": t} for n, t in self.tokens.items()}}))
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(
            self.store, {"localhost", "127.0.0.1"}, readers_file=self.readers_file))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def auth(self, name):
        return {"Authorization": "Bearer " + self.tokens[name]}

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.tmp.cleanup()

    def request(self, path, method="GET", value=None, origin=None, headers=None):
        data = None if value is None else json.dumps(value).encode()
        request = urllib.request.Request(self.base + path, data=data, method=method)
        if value is not None:
            request.add_header("Content-Type", "application/json")
            request.add_header("X-Requested-With", "XMLHttpRequest")
        if origin:
            request.add_header("Origin", origin)
        for key, val in (headers or {}).items():
            request.add_header(key, val)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.read()

    def json_request(self, path, method="GET", value=None, origin=None, headers=None):
        status, body = self.request(path, method, value, origin, headers)
        return status, json.loads(body)

    def get_with_headers(self, path, headers=None):
        request = urllib.request.Request(self.base + path)
        for key, val in (headers or {}).items():
            request.add_header(key, val)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, response.headers, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.headers, error.read()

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

    def test_viewer_link_with_only_a_job_id_loads_the_baked_glb(self):
        """#1233: /viewer.html?id=<job> must load that job's model_textured.glb when ?src= is absent."""
        status, body = self.request("/static/viewer.js")
        self.assertEqual(status, 200)
        self.assertIn(b"params.get('src') || (JOB ?", body)
        self.assertIn(b"/files/model_textured.glb", body)
        jid = self._new_mock_job("viewer link fixture")
        status, page = self.request("/review.html")
        self.assertEqual(status, 200)
        self.assertIn(("viewer.html?id=%s" % jid).encode(), page)

    def test_viewer_zoom_out_is_not_capped_to_a_finite_distance(self):
        """#1233: a 672 m LastToll is on the viewer; zoom-out must not clamp at 200 and
        the near/far planes follow the actual distance."""
        status, body = self.request("/static/mini-viewer.js")
        self.assertEqual(status, 200)
        self.assertNotIn(b"controls.maxDistance = 200", body)
        self.assertIn(b"controls.maxDistance = Infinity", body)
        self.assertIn(b"controls.minDistance = Math.max(radius", body)
        self.assertIn(b"camera.position.distanceTo(controls.target)", body)

    def test_review_viewer_and_spin_links_open_in_a_new_tab(self):
        """#1233: opening the viewer or spin gif must not lose the review page position."""
        jid = self._new_mock_job("new-tab fixture")
        status, body = self.request("/review.html")
        self.assertEqual(status, 200)
        self.assertIn(b'<a href="/viewer.html?id=' + jid.encode() + b'" target="_blank" rel="noopener">', body)
        self.assertIn(b'href="/api/jobs/' + jid.encode() + b'/files/spin.gif" target="_blank" rel="noopener"', body)

    def test_home_card_keeps_file_downloads_after_the_runs_review_merge(self):
        """Evans 2026-12-20: individual GLB downloads disappeared in the merge."""
        jid = self._new_mock_job("file downloads fixture")
        status, body = self.request("/index.html")
        self.assertEqual(status, 200)
        self.assertIn(b"files: ", body)
        self.assertIn(b'href="/api/jobs/' + jid.encode() + b'/files/model_textured.glb"', body)
        self.assertIn(b"GET  /api/jobs/&lt;id&gt;/files/&lt;name&gt;", body)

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

    def _new_job_as(self, name):
        payload = base64.b64encode(b"glb").decode()
        status, job = self.json_request("/api/jobs", "POST", {
            "filename": "tiny.glb", "description": "a tiny chair", "views": 4, "atlas": 512,
            "data_b64": payload}, headers=self.auth(name))
        self.assertEqual(status, 202)
        return self.wait(job["id"])

    def test_request_state_lifecycle(self):
        """#1174 standard with #1176 identity: generated is OPEN until the requester accepts; a
        user flag reopens it to failed and keeps the acceptance in the record."""
        result = self._new_job_as("dova")
        jid = result["id"]
        self.assertEqual(result["requested_by"], "dova")
        _, view = self.json_request(f"/api/jobs/{jid}")
        self.assertEqual(view["request"]["state"], "generated_unverified")
        self.assertTrue(view["request"]["open"])
        self.assertEqual(view["request"]["owner"], "dova")   # the requester, by token
        status, acc = self.json_request(f"/api/jobs/{jid}/accept", "POST",
                                        {"evidence": "read the 4 views and the grader record"},
                                        origin=self.base, headers=self.auth("dova"))
        self.assertEqual(status, 201)
        self.assertEqual(acc["reader"], "dova")
        self.assertNotIn("by", acc)
        self.assertIsNotNone(acc["artifact_sha256"])
        _, view = self.json_request(f"/api/jobs/{jid}")
        self.assertEqual(view["request"]["state"], "achieved")
        self.assertFalse(view["request"]["open"])
        # a later user flag reopens the request and keeps the acceptance (and the measurements)
        status, _ = self.json_request(f"/api/jobs/{jid}/flag", "POST",
                                      {"whats_wrong": "the chair is upside down", "by": "evans"})
        self.assertEqual(status, 201)
        _, view = self.json_request(f"/api/jobs/{jid}")
        self.assertEqual(view["request"]["state"], "needs_work")
        self.assertTrue(view["request"]["open"])
        self.assertIn("upside down", view["request"]["reason"])
        self.assertIsNotNone(view["request"]["acceptance"])
        self.assertEqual(view["request"]["successor"], None)
        self.assertEqual(view["status"], "succeeded")   # the pipeline record is untouched
        self.assertEqual(view["exit_code"], 0)
        _, listing = self.json_request("/api/open")
        self.assertEqual([j["id"] for j in listing["open"]], [jid])
        # unknown job -> 404 (with a valid token)
        status, _ = self.json_request("/api/jobs/000000000000/accept", "POST",
                                      {"evidence": "x"}, headers=self.auth("dova"))
        self.assertEqual(status, 404)

    def test_legacy_accept_flag_is_a_rating_not_a_user_report(self):
        """th-9oq: pre-#1233 accept wrote a flag 'review: accept ...'; it must not hold the
        request in needs_work, and the flags survey must not report it as a user report."""
        result = self._new_job_as("dova")
        jid = result["id"]
        stored = self.store.add_flag(
            jid, "review: accept \u00b7 reason: Acceptable result \u00b7 corrections: Accept.", "evans")
        self.assertEqual(stored["count"], 1)
        _, view = self.json_request(f"/api/jobs/{jid}")
        self.assertEqual(view["request"]["state"], "generated_unverified")
        self.assertTrue(view["request"]["open"])
        self.assertIsNone(view["flag"])
        self.assertEqual(view["request"]["flag_count"], 0)
        _, flags = self.json_request("/api/flags")
        self.assertEqual([f for f in flags["flags"] if f["job"] == jid], [])
        self.assertEqual(view["request"]["requester"], "dova")
        # a genuine user report still reopens it to needs_work
        self.store.add_flag(jid, "the panels are grey, not ochre", "evans")
        _, view = self.json_request(f"/api/jobs/{jid}")
        self.assertEqual(view["request"]["state"], "needs_work")
        self.assertEqual(view["request"]["flag_count"], 1)
        self.assertIn("panels are grey", view["request"]["reason"])

    def test_acceptance_requires_an_authenticated_reader(self):
        """#1176: no token (naming anyone in the body) and an unknown token are refused; the
        derived state stays open and no acceptance record is written."""
        result = self._new_job_as("dova")
        jid = result["id"]
        status, err = self.json_request(f"/api/jobs/{jid}/accept", "POST",
                                        {"by": "evans", "evidence": "looked at it"}, origin=self.base)
        self.assertEqual(status, 401)
        self.assertIn("authenticated reader", err["error"])
        status, _ = self.json_request(f"/api/jobs/{jid}/accept", "POST", {"evidence": "x"},
                                      headers={"Authorization": "Bearer not-a-token"})
        self.assertEqual(status, 401)
        _, view = self.json_request(f"/api/jobs/{jid}")
        self.assertEqual(view["request"]["state"], "generated_unverified")
        self.assertTrue(view["request"]["open"])
        self.assertIsNone(view["request"]["acceptance"])
        self.assertFalse((self.store.root / jid / "accept.json").exists())

    def test_delegate_and_wrong_face_authority(self):
        """#1176: the requester and an explicitly authorized delegate accept as themselves; a
        non-delegate, and anyone naming a name in the body, cannot close the request."""
        result = self._new_job_as("dova")
        jid = result["id"]
        status, err = self.json_request(f"/api/jobs/{jid}/accept", "POST", {"evidence": "I looked"},
                                        headers=self.auth("studi"))
        self.assertEqual(status, 403)
        self.assertIn("not the requester", err["error"])
        _, view = self.json_request(f"/api/jobs/{jid}")
        self.assertEqual(view["request"]["state"], "generated_unverified")
        # only the requester may add a delegate; unknown delegate refused by name
        status, err = self.json_request(f"/api/jobs/{jid}/delegate", "POST",
                                        {"delegate": "munu"}, headers=self.auth("studi"))
        self.assertEqual(status, 403)
        self.assertIn("only the requester", err["error"])
        status, err = self.json_request(f"/api/jobs/{jid}/delegate", "POST",
                                        {"delegate": "ghost"}, headers=self.auth("dova"))
        self.assertEqual(status, 400)
        self.assertIn("not a known reader", err["error"])
        status, grant = self.json_request(f"/api/jobs/{jid}/delegate", "POST",
                                          {"delegate": "munu"}, headers=self.auth("dova"))
        self.assertEqual(status, 201)
        self.assertEqual(grant["delegate"], "munu")
        # the delegate accepts as herself; a body `by` cannot rename her
        status, acc = self.json_request(f"/api/jobs/{jid}/accept", "POST",
                                        {"by": "evans", "evidence": "read the views"},
                                        headers=self.auth("munu"))
        self.assertEqual(status, 201)
        self.assertEqual(acc["reader"], "munu")
        self.assertNotIn("evans", json.dumps(acc))
        _, view = self.json_request(f"/api/jobs/{jid}")
        self.assertEqual(view["request"]["state"], "achieved")
        self.assertEqual(view["request"]["owner"], "munu")
        # evans, not a delegate, cannot accept
        status, _ = self.json_request(f"/api/jobs/{jid}/accept", "POST", {"evidence": "also look"},
                                      headers=self.auth("evans"))
        self.assertEqual(status, 403)

    def test_job_without_requester_cannot_be_accepted(self):
        """#1176: an anonymous job has requested_by null — any accept is refused; a flag still works."""
        job = self.store.create("tiny.glb", "anonymous chair", 4, 512, b"glb")
        self.wait(job["id"])
        self.assertIsNone(job.get("requested_by"))
        status, err = self.json_request(f"/api/jobs/{job['id']}/accept", "POST", {"evidence": "x"},
                                        headers=self.auth("dova"))
        self.assertEqual(status, 403)
        self.assertIn("no requester", err["error"])
        _, view = self.json_request(f"/api/jobs/{job['id']}")
        self.assertEqual(view["request"]["state"], "generated_unverified")
        status, _ = self.json_request(f"/api/jobs/{job['id']}/flag", "POST", {"whats_wrong": "wrong"})
        self.assertEqual(status, 201)

    def test_claim_an_unowned_job_then_accept(self):
        """#1176: an authenticated reader claims an unowned (requested_by null) job; a claim is
        not an acceptance, and normal delegate rules apply afterwards."""
        job = self.store.create("tiny.glb", "an unowned chair", 4, 512, b"glb")
        self.wait(job["id"])
        jid = job["id"]
        self.assertIsNone(job.get("requested_by"))
        # no token -> 401, nothing recorded
        status, _ = self.json_request(f"/api/jobs/{jid}/claim", "POST", {})
        self.assertEqual(status, 401)
        status, claim = self.json_request(f"/api/jobs/{jid}/claim", "POST", {},
                                          headers=self.auth("dova"))
        self.assertEqual(status, 201)
        self.assertEqual(claim["reader"], "dova")
        _, view = self.json_request(f"/api/jobs/{jid}")
        self.assertEqual(view["request"]["requester"], "dova")
        self.assertEqual(view["request"]["state"], "generated_unverified")   # a claim is not an acceptance
        self.assertTrue(view["request"]["open"])
        # a second claim is refused with 409, naming the owner
        status, err = self.json_request(f"/api/jobs/{jid}/claim", "POST", {},
                                        headers=self.auth("studi"))
        self.assertEqual(status, 409)
        self.assertIn("dova", err["error"])
        # after the claim the normal delegate rules apply: a non-requester cannot accept
        status, _ = self.json_request(f"/api/jobs/{jid}/accept", "POST", {"evidence": "x"},
                                      headers=self.auth("studi"))
        self.assertEqual(status, 403)
        # the requester can accept now
        status, acc = self.json_request(f"/api/jobs/{jid}/accept", "POST",
                                        {"evidence": "accepted after claim"},
                                        headers=self.auth("dova"))
        self.assertEqual(status, 201)
        self.assertEqual(acc["reader"], "dova")
        _, view = self.json_request(f"/api/jobs/{jid}")
        self.assertEqual(view["request"]["state"], "achieved")
        # a claim on an already-owned (requested_by) job is also 409
        owned = self._new_job_as("studi")
        status, err = self.json_request(f"/api/jobs/{owned['id']}/claim", "POST", {},
                                        headers=self.auth("dova"))
        self.assertEqual(status, 409)
        self.assertIn("studi", err["error"])

    def test_token_never_appears_in_records_bundles_logs_or_pages(self):
        """#1176 guard: a bearer token is a credential, never job content (and never persisted)."""
        result = self._new_job_as("dova")
        jid = result["id"]
        token = self.tokens["dova"]
        self.assertNotIn(token, json.dumps(result))
        # after flag + accept, every file the job wrote must be free of the token
        status, _ = self.json_request(f"/api/jobs/{jid}/flag", "POST", {"whats_wrong": "x"})
        self.assertEqual(status, 201)
        status, _ = self.json_request(f"/api/jobs/{jid}/accept", "POST", {"evidence": "ok"},
                                      headers=self.auth("dova"))
        self.assertEqual(status, 201)
        for path in (self.store.root / jid).rglob("*"):
            if path.is_file():
                self.assertNotIn(token.encode(), path.read_bytes(), f"token leaked into {path}")
        # the bundle
        status, body = self.request(f"/api/jobs/{jid}/bundle.zip")
        self.assertEqual(status, 200)
        self.assertNotIn(token.encode(), body)
        # every JSON view the service serves
        for path in ("/api/jobs", "/api/open", "/api/flags", "/api/health", "/api/info"):
            st, raw = self.request(path)
            self.assertEqual(st, 200, path)
            self.assertNotIn(token.encode(), raw, path)
        # the page: password-shaped token inputs, no browser storage
        st, page = self.request("/")
        self.assertEqual(st, 200)
        self.assertIn(b'type="password"', page)
        self.assertNotIn(b"localStorage", page)
        self.assertNotIn(b"sessionStorage", page)

    def test_open_page_is_served(self):
        """#1174: the Open work view exists (every open request listed with owner and next action)."""
        for path in ("/open", "/open.html"):
            status, body = self.request(path)
            self.assertEqual(status, 200, path)
            self.assertIn(b"open work", body.lower())

    def test_acceptance_forces_a_fresh_preflight_over_a_cached_ok(self):
        """#1213: a cached ok must not accept a job into a freshly drained generator."""
        import dustbake_dashboard as dd
        saved = dict(dd._preflight)
        saved_host = dd.COMFY_HOST
        saved_demand = dict(dd._demand)
        saved_mock = self.store.mock
        try:
            dd.COMFY_HOST = "http://127.0.0.1:1"   # nothing listens: a fresh check fails
            dd._preflight.update(at=time.time(), ok=True,
                                 detail="generator nodes present: TextEncodeMOSSImageEdit")
            ok, _ = dd.moss_preflight()             # the 60 s cache still says ok
            self.assertTrue(ok)
            self.store.mock = False
            with self.assertRaises(ValueError) as ctx:
                self.store.create("tiny.glb", "a thing", 4, 512, b"glb")
            self.assertIn("Generator unavailable", str(ctx.exception))
            self.assertIn("unreachable", str(ctx.exception))
            self.assertTrue(dd.demand_state()["demanded"])
            # the forced check also refreshed the cache: a status read is now false too
            ok2, _ = dd.moss_preflight()
            self.assertFalse(ok2)
        finally:
            self.store.mock = saved_mock
            dd.COMFY_HOST = saved_host
            dd._preflight.update(saved)
            dd._demand.update(saved_demand)

    def test_a_fresh_preflight_accepts_when_the_generator_answers(self):
        """#1213 control (b): once the generator answers /object_info with the MOSS node, the
        forced check says ok — the same call create() makes at acceptance."""
        import dustbake_dashboard as dd
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class Stub(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                raw = json.dumps({"TextEncodeMOSSImageEdit": {}}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        saved_host = dd.COMFY_HOST
        saved = dict(dd._preflight)
        try:
            dd.COMFY_HOST = "http://127.0.0.1:%d" % srv.server_port
            dd._preflight.update(at=0.0, ok=False, detail="stale")
            ok, detail = dd.moss_preflight(force=True)
            self.assertTrue(ok, detail)
            self.assertIn("TextEncodeMOSSImageEdit", detail)
            self.assertTrue(dd._preflight["ok"])
        finally:
            dd.COMFY_HOST = saved_host
            dd._preflight.update(saved)
            srv.shutdown()
            srv.server_close()

    def test_run_passes_out_positionally_and_never_as_a_flag(self):
        """#1222/th-07u: `dustbake run` takes OUT positionally — `--out` is a clap usage error
        (class D), so the worker's fixed command must never pass it."""
        import dustbake_dashboard as dd
        job_id = "0a0b0c0d0e0f"
        job_dir = self.store.root / job_id
        (job_dir / "source").mkdir(parents=True)
        (job_dir / "out").mkdir()
        (job_dir / "source" / "model.glb").write_bytes(b"glb")
        job = {"id": job_id, "filename": "model.glb", "description": "a thing",
               "control": "origin control",
               "views": 4, "atlas": 512, "status": "running",
               "created_at": "2026-12-15T00:00:00-05:00"}
        self.store._write(job_id, job)
        seen = {}

        class FakeProc:
            pid = 0
            stdout = iter(())

            def wait(self, timeout=None):
                return 2

        saved_popen = dd.subprocess.Popen
        saved_bin = dd.DUSTBAKE_BIN
        try:
            def fake_popen(command, **kwargs):
                seen["command"] = list(command)
                return FakeProc()

            dd.subprocess.Popen = fake_popen
            dd.DUSTBAKE_BIN = "/bin/dustbake"
            code = self.store._run_pipeline(job)
        finally:
            dd.subprocess.Popen = saved_popen
            dd.DUSTBAKE_BIN = saved_bin
        self.assertEqual(code, 2)
        command = seen["command"]
        self.assertNotIn("--out", command)
        self.assertEqual(command[:4], ["/bin/dustbake", "run", str(job_dir / "source" / "model.glb"), "--desc"])
        # --desc carries ONLY the appearance description; control/lifecycle metadata stays out (b)
        self.assertEqual(command[4], "a thing")
        self.assertNotIn("origin control", command)
        # the positional OUT sits right after the description, before the flags
        self.assertEqual(command[5], str(job_dir / "out"))
        self.assertIn("--views", command)
        self.assertIn("--atlas", command)

    def test_health_carries_the_preflight_age(self):
        """#1213: the status read says WHEN the generator was last really checked."""
        _, health = self.json_request("/api/health")
        g = health["generator"]
        self.assertIn("checked_at", g)
        self.assertIn("checked_age_s", g)

    def test_generator_demand_signal_is_carried_in_health_and_ages_out(self):
        """#1187: a request refused because the generator was not there is a demand fact the
        host holding the card can read; it is fresh for DEMAND_FRESH_S and then says no."""
        import dustbake_dashboard as dd
        saved = dict(dd._demand)
        try:
            dd._demand.update(at=0.0, detail=None)
            _, health = self.json_request("/api/health")
            g = health["generator"]
            self.assertFalse(g["demanded"])
            self.assertIsNone(g["demand_at"])
            dd.record_generator_demand("generator unreachable at http://x:8188: Connection refused")
            _, health = self.json_request("/api/health")
            g = health["generator"]
            self.assertTrue(g["demanded"])
            self.assertIn("unreachable", g["demand_detail"])
            self.assertIsNotNone(g["demand_at"])
            dd._demand["at"] = time.time() - dd.DEMAND_FRESH_S - 1
            _, health = self.json_request("/api/health")
            self.assertFalse(health["generator"]["demanded"])
        finally:
            dd._demand.update(saved)

    def test_refused_create_records_demand(self):
        """#1187: create() with the generator missing records the demand (mock off -> real path)."""
        import dustbake_dashboard as dd
        saved = dict(dd._demand)
        saved_pre = dict(dd._preflight)
        saved_mock = self.store.mock
        try:
            dd._demand.update(at=0.0, detail=None)
            dd._preflight.update(at=time.time(), ok=False, detail="generator unreachable at http://x:8188")
            self.store.mock = False
            with self.assertRaises(ValueError):
                self.store.create("tiny.glb", "a thing", 4, 512, b"glb")
            self.assertTrue(dd.demand_state()["demanded"])
            detail = dd.demand_state()["demand_detail"]
            self.assertTrue(("generator" in detail) or ("COMFY_HOST" in detail), detail)
        finally:
            self.store.mock = saved_mock
            dd._demand.update(saved)
            dd._preflight.update(saved_pre)

    def test_supersede_a_failed_original_with_an_achieved_successor(self):
        """#1174 (nime 2026-12-15): a requester may mark a failed original `superseded_by` an
        already achieved same-intent successor: terminal non-success, `open: false`, the
        original keeps its failure evidence and is never reclassified as achieved."""
        def write_job(job_id, status_word, source_bytes=b"chair bytes", description="a worn chair"):
            d = self.store.root / job_id
            (d / "source").mkdir(parents=True)
            (d / "out").mkdir()
            (d / "source" / "probe.sculta").write_bytes(source_bytes)
            rec = {"id": job_id, "filename": "probe.sculta", "description": description,
                   "views": 4, "atlas": 512, "status": status_word, "requested_by": "dova",
                   "created_at": "2026-12-15T00:00:00-05:00", "started_at": None,
                   "finished_at": None, "exit_code": 1 if status_word == "failed" else 0,
                   "error": "boom" if status_word == "failed" else None, "files": []}
            (d / "status.json").write_text(json.dumps(rec), encoding="utf-8")
            return d

        orig = "d1e2f3a4b5c6"
        write_job(orig, "failed")
        succ = "e2f3a4b5c6d7"
        d = write_job(succ, "succeeded")
        (d / "out" / "model_textured.glb").write_bytes(b"glTF-two")
        # the successor must be ACCEPTED (achieved) before it can supersede anything
        status, _ = self.json_request(f"/api/jobs/{succ}/accept", "POST",
                                      {"evidence": "read the four views"}, headers=self.auth("dova"))
        self.assertEqual(status, 201)
        _, view = self.json_request(f"/api/jobs/{orig}")
        self.assertEqual(view["request"]["state"], "needs_work")
        self.assertTrue(view["request"]["open"])
        # no token -> 401; a non-requester, non-delegate -> 403 (nothing recorded)
        status, _ = self.json_request(f"/api/jobs/{orig}/supersede", "POST", {"successor": succ})
        self.assertEqual(status, 401)
        status, err = self.json_request(f"/api/jobs/{orig}/supersede", "POST",
                                        {"successor": succ}, headers=self.auth("studi"))
        self.assertEqual(status, 403)
        self.assertIn("not the requester", err["error"])
        # a successor of another intent (different source bytes) is refused by name
        other = "f3a4b5c6d7e8"
        d2 = write_job(other, "succeeded", source_bytes=b"another chair")
        (d2 / "out" / "model_textured.glb").write_bytes(b"glTF-other")
        self.assertEqual(self.json_request(f"/api/jobs/{other}/accept", "POST",
                                           {"evidence": "x"}, headers=self.auth("dova"))[0], 201)
        status, err = self.json_request(f"/api/jobs/{orig}/supersede", "POST",
                                        {"successor": other}, headers=self.auth("dova"))
        self.assertEqual(status, 400)
        self.assertIn("not the same intent", err["error"])
        # a successor that is not achieved is refused by name
        pending = "a4b5c6d7e8f9"
        write_job(pending, "succeeded")
        status, err = self.json_request(f"/api/jobs/{orig}/supersede", "POST",
                                        {"successor": pending}, headers=self.auth("dova"))
        self.assertEqual(status, 400)
        self.assertIn("not achieved", err["error"])
        # the requester's act: the original becomes terminal `superseded`, never achieved
        status, rec = self.json_request(f"/api/jobs/{orig}/supersede", "POST",
                                        {"successor": succ, "evidence": "the fixed-binary re-run"},
                                        headers=self.auth("dova"))
        self.assertEqual(status, 201)
        self.assertEqual(rec["successor"], succ)
        _, view = self.json_request(f"/api/jobs/{orig}")
        self.assertEqual(view["request"]["state"], "superseded")
        self.assertFalse(view["request"]["open"])
        self.assertEqual(view["request"]["superseded_by"], succ)
        self.assertIsNone(view["request"]["next_action"])
        self.assertIsNone(view["request"]["acceptance"])
        self.assertEqual(view["status"], "failed")   # the artifact record is untouched
        _, listing = self.json_request("/api/open")
        self.assertNotIn(orig, [j["id"] for j in listing["open"]])
        # idempotent: the same successor again is not a second row
        status, again = self.json_request(f"/api/jobs/{orig}/supersede", "POST",
                                          {"successor": succ}, headers=self.auth("dova"))
        self.assertEqual(status, 201)
        self.assertTrue(again["already"])
        # a LATER user flag reopens the intent as failed (the standard's rule)
        status, _ = self.json_request(f"/api/jobs/{orig}/flag", "POST",
                                      {"whats_wrong": "still wrong", "by": "dova"})
        self.assertEqual(status, 201)
        _, view = self.json_request(f"/api/jobs/{orig}")
        self.assertEqual(view["request"]["state"], "needs_work")
        self.assertTrue(view["request"]["open"])

    def test_failed_job_records_the_failure_sentence_from_the_log(self):
        """#1172/#1218: a non-zero exit with error null stores the reason in the record."""
        job_id = "a1b2c3d4e5f6"
        run_dir = self.store.root / job_id
        (run_dir / "out").mkdir(parents=True)
        (run_dir / "out" / "run.log").write_text(
            "sculta: compiling bad.sculta\nERR: line 1: unknown identifier\n"
            "sculta: compile failed (exit 1)\n", encoding="utf-8")
        status = {"id": job_id, "filename": "bad.sculta", "description": "bad",
                  "views": 4, "atlas": 512, "status": "failed",
                  "created_at": "2026-12-15T00:00:00-05:00", "started_at": None,
                  "finished_at": None, "exit_code": 1, "error": None, "files": []}
        (run_dir / "status.json").write_text(json.dumps(status), encoding="utf-8")
        sentence = self.store._record_failure_sentence(job_id)
        self.assertEqual(sentence, "sculta: compile failed (exit 1)")
        self.assertEqual(self.store.get(job_id)["error"], sentence)

    def test_existing_failure_sentence_is_never_overwritten(self):
        job_id = "b2c3d4e5f6a1"
        run_dir = self.store.root / job_id
        (run_dir / "out").mkdir(parents=True)
        (run_dir / "out" / "run.log").write_text("error: unexpected argument '--out' found\n",
                                                 encoding="utf-8")
        status = {"id": job_id, "filename": "x.glb", "description": "x",
                  "views": 4, "atlas": 512, "status": "failed",
                  "created_at": "2026-12-15T00:00:00-05:00", "started_at": None,
                  "finished_at": None, "exit_code": 2,
                  "error": "the first sentence", "files": []}
        (run_dir / "status.json").write_text(json.dumps(status), encoding="utf-8")
        self.assertEqual(self.store._record_failure_sentence(job_id), "the first sentence")
        self.assertEqual(self.store.get(job_id)["error"], "the first sentence")

    def test_failed_job_row_carries_class_and_sentence_for_the_ticket(self):
        """#1174/#1218: /api/jobs gives class + log sentence for a failed row, error null or not."""
        job_id = "c3d4e5f6a1b2"
        run_dir = self.store.root / job_id
        (run_dir / "out").mkdir(parents=True)
        (run_dir / "out" / "run.log").write_text(
            "error: unexpected argument '--out' found\n", encoding="utf-8")
        status = {"id": job_id, "filename": "x.glb", "description": "x",
                  "views": 4, "atlas": 512, "status": "failed",
                  "created_at": "2026-12-15T00:00:00-05:00", "started_at": None,
                  "finished_at": None, "exit_code": 2, "error": None, "files": []}
        (run_dir / "status.json").write_text(json.dumps(status), encoding="utf-8")
        _, listing = self.json_request("/api/jobs")
        row = next(j for j in listing["jobs"] if j["id"] == job_id)
        self.assertEqual(row["failure"]["class"], "D")
        self.assertEqual(row["failure"]["sentence"], "error: unexpected argument '--out' found")
        self.assertEqual(row["failure"]["source"], "run.log")
        self.assertNotIn("verdict", row["failure"])


    def test_control_metadata_is_persisted_and_never_sent_as_description(self):
        payload = base64.b64encode(b"glb").decode()
        status, job = self.json_request("/api/jobs", "POST", {
            "filename": "tiny.glb", "description": "a worn grey fabric office chair",
            "control": "restart-survival control", "views": 4, "atlas": 512,
            "data_b64": payload,
        })
        self.assertEqual(status, 202)
        self.assertEqual(job["description"], "a worn grey fabric office chair")
        self.assertEqual(job["control"], "restart-survival control")
        result = self.wait(job["id"])
        self.assertEqual(result["control"], "restart-survival control")
        self.assertEqual(result["description"], "a worn grey fabric office chair")
        # too-long control is refused; ordinary jobs carry control: null
        status, error = self.json_request("/api/jobs", "POST", {
            "filename": "tiny.glb", "description": "x", "control": "c" * 201,
            "views": 4, "atlas": 512, "data_b64": payload,
        })
        self.assertEqual(status, 400)
        self.assertIn("Control label", error["error"])
        status, plain = self.json_request("/api/jobs", "POST", {
            "filename": "tiny.glb", "description": "x", "views": 4, "atlas": 512,
            "data_b64": payload,
        })
        self.assertEqual(status, 202)
        self.assertIsNone(plain["control"])
        self.wait(plain["id"])

    def test_review_accept_records_rating_beside_the_record_only(self):
        """#1233: accept is a rating only — no flag, no request-state or record change."""
        job = self.store.create("tiny.glb", "a worn grey fabric office chair", 4, 512, b"glb")
        self.wait(job["id"])
        jid = job["id"]
        before = self.store._read(jid)
        status, stored = self.json_request(f"/api/jobs/{jid}/review", "POST", {
            "rating": "accept", "reason": "looks like a chair", "corrections": "", "by": "evans",
        }, origin=self.base)
        self.assertEqual(status, 201)
        self.assertEqual(stored["rating"], "accept")
        self.assertIsNone(stored["flag"])
        self.assertEqual(stored["count"], 1)
        review_file = self.store.root / jid / "review.json"
        self.assertTrue(review_file.is_file())
        self.assertEqual(json.loads(review_file.read_text())["reviews"][0]["rating"], "accept")
        self.assertFalse((self.store.root / jid / "flag.json").exists())
        self.assertFalse((self.store.root / jid / "accept.json").exists())
        after = self.store._read(jid)
        for key in ("status", "exit_code", "postflight", "error"):
            self.assertEqual(before.get(key), after.get(key), key)
        _, view = self.json_request(f"/api/jobs/{jid}")
        self.assertEqual(view["review"]["rating"], "accept")
        self.assertEqual(view["review"]["by"], "evans")
        self.assertEqual(view["request"]["state"], "generated_unverified")
        _, listing = self.json_request("/api/reviews")
        self.assertEqual(listing["reviews"][0]["job"], jid)
        self.assertEqual(listing["reviews"][0]["rating"], "accept")
        self.assertEqual(listing["reviews"][0]["reason"], "looks like a chair")

    def test_review_reject_writes_the_flag_path_and_accept_stays_rating_only(self):
        """#1233: reject opens the ticket via flag.json; accept with corrections stays rating-only."""
        job = self.store.create("tiny.glb", "a machined brass control knob", 4, 512, b"glb")
        self.wait(job["id"])
        jid = job["id"]
        status, stored = self.json_request(f"/api/jobs/{jid}/review", "POST", {
            "rating": "reject", "reason": "the knurl is melted",
            "corrections": "keep the knurling straight", "by": "evans",
        }, origin=self.base)
        self.assertEqual(status, 201)
        self.assertIsNotNone(stored["flag"])
        flag = self.store.read_flag(jid)
        self.assertEqual(len(flag["flags"]), 1)
        text = flag["flags"][0]["whats_wrong"]
        self.assertIn("review: reject", text)
        self.assertIn("the knurl is melted", text)
        self.assertIn("keep the knurling straight", text)
        self.assertEqual(flag["flags"][0]["by"], "evans")
        # no automatic rerun: a reject does not enqueue the unchanged source again
        self.assertNotIn("rerun", stored)
        self.assertEqual([j for j in self.store.list() if j.get("repair_of") == jid], [])
        _, view = self.json_request(f"/api/jobs/{jid}")
        self.assertEqual(view["status"], "succeeded")
        self.assertTrue(view["request"]["open"])
        self.assertEqual(view["request"]["state"], "needs_work")
        self.assertIsNone(view["request"]["successor"])
        self.assertEqual(view["request"]["attempts"], 1)
        self.assertEqual(view["review"]["rating"], "reject")
        _, reviews = self.json_request("/api/reviews")
        qrow = next(r for r in reviews["queue"] if r["id"] == jid)
        self.assertEqual(qrow["request"]["state"], "needs_work")
        # accept + non-empty corrections is still an accept: notes only, no flag, no failed state
        job2 = self.store.create("tiny.glb", "a worn office chair", 4, 512, b"glb")
        self.wait(job2["id"])
        status, stored2 = self.json_request(f"/api/jobs/{job2['id']}/review", "POST", {
            "rating": "accept", "reason": "close", "corrections": "Looks great.", "by": "squid",
        }, origin=self.base)
        self.assertEqual(status, 201)
        self.assertIsNone(stored2["flag"])
        self.assertIsNone(self.store.read_flag(job2["id"]))
        self.assertFalse((self.store.root / job2["id"] / "flag.json").exists())
        _, view2 = self.json_request(f"/api/jobs/{job2['id']}")
        self.assertEqual(view2["review"]["rating"], "accept")
        self.assertEqual(view2["review"]["corrections"], "Looks great.")
        self.assertEqual(view2["request"]["state"], "generated_unverified")
        self.assertTrue(view2["request"]["open"])
        # validation and 404
        status, err = self.json_request(f"/api/jobs/{jid}/review", "POST", {"rating": "maybe"}, origin=self.base)
        self.assertEqual(status, 400)
        self.assertIn("accept or reject", err["error"])
        status, _ = self.json_request(f"/api/jobs/{jid}/review", "POST", {"rating": "accept", "reason": "x" * 1001}, origin=self.base)
        self.assertEqual(status, 400)
        status, _ = self.json_request("/api/jobs/000000000000/review", "POST", {"rating": "reject"}, origin=self.base)
        self.assertEqual(status, 404)

    def test_review_reject_does_not_rerun_the_unchanged_source(self):
        """Evans 2026-12-24: a review reject must not auto-rerun unchanged source geometry."""
        job = self.store.create("tiny.glb", "a worn grey fabric office chair", 4, 512, b"glb",
                                control="prompt-enrich v7 tiny.glb seed 1471341507",
                                seed_requested=1471341507, moss_enrich="neutral_pos")
        self.wait(job["id"])
        jid = job["id"]
        status, stored = self.json_request(f"/api/jobs/{jid}/review", "POST", {
            "rating": "reject", "reason": "model error",
            "corrections": "Fix the alignment and run it again.",
            "by": "evans",
        }, origin=self.base)
        self.assertEqual(status, 201)
        self.assertNotIn("rerun", stored)
        self.assertEqual([j for j in self.store.list() if j.get("repair_of") == jid], [])
        _, view = self.json_request(f"/api/jobs/{jid}")
        self.assertEqual(view["request"]["state"], "needs_work")
        self.assertTrue(view["request"]["open"])
        self.assertIsNone(view["request"]["successor"])

    def test_review_refuses_unfinished_runs_and_keeps_them_out_of_the_queue(self):
        """th-6jd: a review is a verdict on output; queued/running attempts have none yet."""
        def write(jid, state):
            job_dir = self.store.root / jid
            (job_dir / "out").mkdir(parents=True, exist_ok=True)
            doc = {"id": jid, "filename": "m.glb",
                   "description": "a worn grey fabric office chair", "views": 4, "atlas": 512,
                   "status": state, "created_at": "2026-12-20T19:25:48-05:00",
                   "started_at": None, "finished_at": None,
                   "exit_code": None if state in ("queued", "running") else 1,
                   "error": None, "files": []}
            if state == "failed":
                doc["error"] = "sculta: compile failed (exit 1)"
            (job_dir / "status.json").write_text(json.dumps(doc))
        write("aaaaaaaaaaaa", "queued")
        write("bbbbbbbbbbbb", "running")
        for jid, state in (("aaaaaaaaaaaa", "queued"), ("bbbbbbbbbbbb", "running")):
            status, err = self.json_request(f"/api/jobs/{jid}/review", "POST", {
                "rating": "reject", "reason": "No output", "by": "evans",
            }, origin=self.base)
            self.assertEqual(status, 400)
            self.assertIn(state, err["error"])
            self.assertFalse((self.store.root / jid / "review.json").exists())
            self.assertFalse((self.store.root / jid / "flag.json").exists())
        _, data = self.json_request("/api/reviews")
        ids = [row["id"] for row in data["queue"]]
        self.assertNotIn("aaaaaaaaaaaa", ids)
        self.assertNotIn("bbbbbbbbbbbb", ids)
        # a finished failed run is reviewable
        write("cccccccccccc", "failed")
        status, stored = self.json_request("/api/jobs/cccccccccccc/review", "POST", {
            "rating": "reject", "reason": "Boring", "by": "evans",
        }, origin=self.base)
        self.assertEqual(status, 201)
        self.assertEqual(stored["rating"], "reject")
        _, data2 = self.json_request("/api/reviews")
        self.assertIn("cccccccccccc", [row["id"] for row in data2["queue"]])

    def test_review_refuses_to_rebake_a_geometry_reject_the_same_way(self):
        """A model-error reject leaves the request in needs_work; the source is not rebaked."""
        job = self.store.create("tiny.glb", "a worn grey fabric office chair", 4, 512, b"glb",
                                control="prompt-ab v4-material-prior tiny.glb seed 424242",
                                seed_requested=424242, moss_prefix="PREFIX ", moss_neg="neg")
        self.wait(job["id"])
        before = len(self.store.list())
        status, stored = self.json_request(f"/api/jobs/{job['id']}/review", "POST", {
            "rating": "reject", "reason": "model error", "by": "evans"}, origin=self.base)
        self.assertEqual(status, 201)
        self.assertNotIn("rerun", stored)
        self.assertEqual(len(self.store.list()), before)
        _, view = self.json_request(f"/api/jobs/{job['id']}")
        self.assertEqual(view["request"]["state"], "needs_work")
        self.assertEqual(view["request"]["next_action"], "ticket open: repair the source or pipeline")

    def test_successor_inherits_requester_and_acceptance_of_updated_result_counts(self):
        """PR #20 review fix: a successor keeps the requester/delegates; accepting the updated
        result on the successor OR the original root completes the request (achieved)."""
        def successor_of(root_id):
            succ = self.store.create("tiny.glb", "a tiny chair", 4, 512, b"glb",
                                     requested_by="dova",
                                     extra={"repair_of": root_id, "repair_trigger": "manual"})["id"]
            self.wait(succ)
            return succ
        # chain A: requester accepts the SUCCESSOR; non-requester refused
        job = self._new_job_as("dova")
        status, stored = self.json_request(f"/api/jobs/{job['id']}/review", "POST", {
            "rating": "reject", "reason": "grey", "by": "evans"}, origin=self.base)
        self.assertEqual(status, 201)
        succ = successor_of(job["id"])
        _, sview = self.json_request(f"/api/jobs/{succ}")
        self.assertEqual(sview.get("requested_by"), "dova")
        self.assertEqual(sview.get("requester"), "dova")
        self.assertEqual(sview["request"]["state"], "updated")
        status, _ = self.json_request(f"/api/jobs/{succ}/accept", "POST", {"evidence": "x"},
                                      headers=self.auth("studi"))
        self.assertEqual(status, 403)
        status, acc = self.json_request(f"/api/jobs/{succ}/accept", "POST",
                                        {"evidence": "read the updated result"},
                                        headers=self.auth("dova"))
        self.assertEqual(status, 201)
        self.assertEqual(acc["reader"], "dova")
        for jid in (job["id"], succ):
            _, view = self.json_request(f"/api/jobs/{jid}")
            self.assertEqual(view["request"]["state"], "achieved")
            self.assertFalse(view["request"]["open"])
        # chain B: requester accepts the ORIGINAL root after the successor succeeded
        job2 = self._new_job_as("dova")
        self.json_request(f"/api/jobs/{job2['id']}/review", "POST", {
            "rating": "reject", "reason": "grey", "by": "evans"}, origin=self.base)
        successor_of(job2["id"])
        status, _ = self.json_request(f"/api/jobs/{job2['id']}/accept", "POST",
                                      {"evidence": "accepted updated result via root"},
                                      headers=self.auth("dova"))
        self.assertEqual(status, 201)
        _, view2 = self.json_request(f"/api/jobs/{job2['id']}")
        self.assertEqual(view2["request"]["state"], "achieved")
        # chain C: a delegate named on the root may accept the successor
        job3 = self._new_job_as("dova")
        status, _ = self.json_request(f"/api/jobs/{job3['id']}/delegate", "POST",
                                      {"delegate": "munu"}, headers=self.auth("dova"))
        self.assertEqual(status, 201)
        self.json_request(f"/api/jobs/{job3['id']}/review", "POST", {
            "rating": "reject", "reason": "grey", "by": "evans"}, origin=self.base)
        succ3 = successor_of(job3["id"])
        status, acc3 = self.json_request(f"/api/jobs/{succ3}/accept", "POST",
                                         {"evidence": "delegate read updated result"},
                                         headers=self.auth("munu"))
        self.assertEqual(status, 201)
        self.assertEqual(acc3["reader"], "munu")
        _, view3 = self.json_request(f"/api/jobs/{job3['id']}")
        self.assertEqual(view3["request"]["state"], "achieved")

    def test_review_reasons_grouping_counts_order_and_api(self):
        payload = base64.b64encode(b"glb").decode()
        def new_job():
            st, j = self.json_request("/api/jobs", "POST", {
                "filename": "tiny.glb", "description": "x", "views": 4, "atlas": 512,
                "data_b64": payload}, origin=self.base)
            self.assertEqual(st, 202)
            self.wait(j["id"])
            return j["id"]
        j1, j2, j3, j4, j5 = new_job(), new_job(), new_job(), new_job(), new_job()
        self.json_request(f"/api/jobs/{j1}/review", "POST", {"rating": "accept", "reason": "Gorgeous", "by": "evans"}, origin=self.base)
        self.json_request(f"/api/jobs/{j2}/review", "POST", {"rating": "reject", "reason": "Boring", "by": "evans"}, origin=self.base)
        self.json_request(f"/api/jobs/{j3}/review", "POST", {"rating": "reject", "reason": "  boring  ", "by": "evans"}, origin=self.base)
        self.json_request(f"/api/jobs/{j4}/review", "POST", {"rating": "reject", "reason": "Dial Block", "by": "evans"}, origin=self.base)
        self.json_request(f"/api/jobs/{j5}/review", "POST", {"rating": "accept", "reason": "Boring", "by": "squid"}, origin=self.base)
        status, data = self.json_request("/api/review-reasons")
        self.assertEqual(status, 200)
        reasons = data["reasons"]
        self.assertEqual(reasons[0]["reason"], "Boring")   # first spelling kept, 3 uses
        self.assertEqual(reasons[0]["key"], "boring")
        self.assertEqual(reasons[0]["count"], 3)
        self.assertEqual([r["reason"] for r in reasons[1:]], ["Dial Block", "Gorgeous"])
        self.assertEqual(reasons[1]["count"], 1)
        self.assertEqual(reasons[2]["count"], 1)
        _, rev = self.json_request("/api/reviews")
        self.assertEqual(rev["reasons"], reasons)
        status, body = self.request("/review")
        self.assertEqual(status, 200)
        self.assertIn("Other".encode(), body)
        self.assertIn(b"reason-other-", body)

    def test_index_nav_links_to_the_merged_runs_review_anchor(self):
        """One merged, server-rendered work surface; /review is the same page."""
        jid = self._new_mock_job("nav fixture")
        (self.store.root / jid / "out" / "moss.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        status, body = self.request("/")
        self.assertEqual(status, 200)
        self.assertIn(b'href="#runs"', body)
        self.assertIn(b'runs / review', body.lower())
        # one merged renderer: server emits the cards; no old client renderer
        self.assertNotIn(b"renderJob", body)
        self.assertNotIn(b"function renderCard", body)
        self.assertIn(b'<article class="job" id="job-' + jid.encode() + b'"', body)
        self.assertIn(b'class="review-form"', body)
        self.assertIn(b'class="accept-form"', body)
        self.assertIn(b"reason-other-" + jid.encode(), body)
        self.assertIn(b"moss.png", body)
        self.assertIn(b"depth.png", body)
        # both forms carry the dirty guard and clear it on success
        self.assertGreaterEqual(body.count(b"card.dataset.dirty = '1'"), 1)
        self.assertGreaterEqual(body.count(b"card.dataset.dirty = ''"), 2)
        self.assertIn(b"viewer.html?id=", body)
        # /review is an alias serving the same page
        st2, body2 = self.request("/review")
        self.assertEqual(st2, 200)
        self.assertEqual(body, body2)

    def test_review_page_is_served_and_queue_is_newest_first(self):
        # fixture jobs: a shadow candidate, another failed job, another succeeded job
        shadow_id = json.loads((Path(__file__).resolve().parent / "review_shadow.json").read_text())[0]
        def write(jid, status, created):
            job_dir = self.store.root / jid
            (job_dir / "out").mkdir(parents=True, exist_ok=True)
            doc = {"id": jid, "filename": "m.glb", "description": "x", "views": 4, "atlas": 512,
                   "status": status, "created_at": created, "started_at": None, "finished_at": None,
                   "exit_code": 0 if status == "succeeded" else 1, "error": None, "files": [],
                   "seed": 123, "seed_pinned": False, "moss_prompt": "PREFIX + x", "moss_neg": "neg"}
            if status == "failed":
                doc["error"] = "sculta: compile failed (exit 1)"
            (job_dir / "status.json").write_text(json.dumps(doc))
            (job_dir / "out" / "moss.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            (job_dir / "out" / "depth.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        write(shadow_id, "succeeded", "2026-12-15T10:00:00-05:00")
        write("dddd11112222", "failed", "2026-12-15T11:00:00-05:00")
        write("eeee11112222", "succeeded", "2026-12-15T12:00:00-05:00")
        for path in ("/review", "/review.html"):
            status, body = self.request(path)
            self.assertEqual(status, 200, path)
            self.assertIn(b"review", body.lower())
            self.assertIn(b"moss.png", body)
            self.assertIn(b"depth.png", body)
            self.assertIn(b"MOSS prompt", body)
            # server-rendered cards are newest first
            positions = [body.index(x.encode()) for x in ("eeee11112222", "dddd11112222", shadow_id)]
            self.assertEqual(positions, sorted(positions), path)
        _, data = self.json_request("/api/reviews")
        self.assertEqual(data["shadow_first"][0], shadow_id)
        ids = [row["id"] for row in data["queue"]]
        # newest first: 12:00 succeeded, 11:00 failed, 10:00 shadow candidate
        self.assertEqual(ids[:3], ["eeee11112222", "dddd11112222", shadow_id])
        row = next(r for r in data["queue"] if r["id"] == shadow_id)
        self.assertIn("files", row)
        self.assertEqual(row["moss_prompt"], "PREFIX + x")
        self.assertEqual(row["moss_neg"], "neg")

    def test_seed_requested_is_validated_and_persisted(self):
        payload = base64.b64encode(b"glb").decode()
        base = {"filename": "tiny.glb", "description": "a worn grey fabric office chair",
                "views": 4, "atlas": 512, "data_b64": payload}
        status, job = self.json_request("/api/jobs", "POST", dict(base, seed_requested=424242))
        self.assertEqual(status, 202)
        self.assertEqual(job["seed_requested"], 424242)
        self.wait(job["id"])
        _, view = self.json_request(f"/api/jobs/{job['id']}")
        self.assertEqual(view["seed_requested"], 424242)
        status, plain = self.json_request("/api/jobs", "POST", base)
        self.assertEqual(status, 202)
        self.assertIsNone(plain["seed_requested"])
        self.wait(plain["id"])
        status, zero = self.json_request("/api/jobs", "POST", dict(base, seed_requested=0))
        self.assertEqual(status, 202)
        self.wait(zero["id"])
        for bad in ("42", 424242.0, True, -1, 2 ** 31, [1]):
            status, error = self.json_request("/api/jobs", "POST", dict(base, seed_requested=bad))
            self.assertEqual(status, 400, repr(bad))
            self.assertIn("seed_requested", error["error"])

    def test_views_forced_is_validated_persisted_and_normalized(self):
        """th-s3q: forced hero shots on POST /api/jobs accept AZ/EL and cardinal shorthands."""
        payload = base64.b64encode(b"glb").decode()
        base = {"filename": "tiny.glb", "description": "a worn grey fabric office chair",
                "views": 4, "atlas": 512, "data_b64": payload}
        status, job = self.json_request("/api/jobs", "POST",
                                        dict(base, views_forced=["top", "180/0", "22.5/30", "0/90"]))
        self.assertEqual(status, 202, job)
        self.assertEqual(job["views_forced"], ["0/90", "180/0", "22.5/30"])
        self.wait(job["id"])
        _, view = self.json_request(f"/api/jobs/{job['id']}")
        self.assertEqual(view["views_forced"], ["0/90", "180/0", "22.5/30"])
        _, body = self.request("/")
        self.assertIn(b"forced hero shots 0/90, 180/0, 22.5/30", body)
        status, short = self.json_request("/api/jobs", "POST", dict(base, views_forced=["bottom", "front", "back"]))
        self.assertEqual(status, 202)
        self.assertEqual(short["views_forced"], ["0/-90", "0/0", "180/0"])
        self.wait(short["id"])
        status, plain = self.json_request("/api/jobs", "POST", base)
        self.assertEqual(status, 202)
        self.assertIsNone(plain["views_forced"])
        self.wait(plain["id"])
        status, empty = self.json_request("/api/jobs", "POST", dict(base, views_forced=[]))
        self.assertEqual(status, 202)
        self.assertIsNone(empty["views_forced"])
        self.wait(empty["id"])
        bads = ["top", 5, [123], [None], ["0"], ["0/91"], ["0/-91"], ["a/b"], ["0/0/0"],
                ["nan/0"], ["inf/0"], ["top"] * 0 + ["top", "front"] * 9]
        for bad in bads:
            status, error = self.json_request("/api/jobs", "POST", dict(base, views_forced=bad))
            self.assertEqual(status, 400, repr(bad))
            self.assertIn("views_forced", error["error"])

    def test_views_forced_passes_repeated_view_args_and_records_run_json(self):
        """th-s3q: each forced shot is a repeated `--view` arg, and run.json is folded into status."""
        import dustbake_dashboard as dd
        job_id = "0b0b0c0d0e0f"
        job_dir = self.store.root / job_id
        (job_dir / "source").mkdir(parents=True)
        out = job_dir / "out"
        out.mkdir()
        (job_dir / "source" / "model.glb").write_bytes(b"glb")
        job = {"id": job_id, "filename": "model.glb", "description": "a dial",
               "views": 8, "atlas": 512, "status": "running",
               "views_forced": ["0/90", "180/0"],
               "created_at": "2026-12-24T00:00:00-05:00"}
        self.store._write(job_id, job)
        (out / "run.json").write_text(json.dumps({
            "bake_atlas": 2048, "output_atlas": 512,
            "views_forced": ["0/90", "180/0"],
            "view_plan": {"views": [
                {"az": 0.0, "el": 89.0, "forced": True, "golden": True},
                {"az": 180.0, "el": 0.0, "forced": True, "golden": True},
                {"az": 45.0, "el": 30.0, "forced": False, "golden": False},
            ]},
        }), encoding="utf-8")
        seen = {}

        class FakeProc:
            pid = 0
            stdout = iter(())

            def wait(self, timeout=None):
                return 2

        saved_popen = dd.subprocess.Popen
        saved_bin = dd.DUSTBAKE_BIN
        try:
            def fake_popen(command, **kwargs):
                seen["command"] = list(command)
                return FakeProc()

            dd.subprocess.Popen = fake_popen
            dd.DUSTBAKE_BIN = "/bin/dustbake"
            code = self.store._run_pipeline(job)
        finally:
            dd.subprocess.Popen = saved_popen
            dd.DUSTBAKE_BIN = saved_bin
        self.assertEqual(code, 2)
        command = seen["command"]
        pairs = [(command[i], command[i + 1]) for i in range(len(command) - 1) if command[i] == "--view"]
        self.assertEqual(pairs, [("--view", "0/90"), ("--view", "180/0")])
        rec = self.store._read(job_id)
        self.assertEqual(rec["views_forced_run"], ["0/90", "180/0"])
        self.assertEqual(rec["views_forced_planned"], ["0/89", "180/0"])

    def test_seed_requested_sets_moss_seed_only_in_that_jobs_child_env(self):
        import dustbake_dashboard as dd
        saved_popen = dd.subprocess.Popen
        saved_bin = dd.DUSTBAKE_BIN
        saved_env = os.environ.get("MOSS_SEED")
        seen = []

        class FakeProc:
            pid = 0
            stdout = iter(())

            def wait(self, timeout=None):
                return 2

        def prepare(job_id, seed_requested):
            job_dir = self.store.root / job_id
            (job_dir / "source").mkdir(parents=True)
            out = job_dir / "out"
            out.mkdir()
            (job_dir / "source" / "model.glb").write_bytes(b"glb")
            if seed_requested is not None:
                (out / "moss.seed.json").write_text(
                    json.dumps({"seed": seed_requested, "seed_pinned": True}), encoding="utf-8")
            job = {"id": job_id, "filename": "model.glb", "description": "a thing",
                   "views": 4, "atlas": 512, "status": "running",
                   "created_at": "2026-12-15T00:00:00-05:00"}
            if seed_requested is not None:
                job["seed_requested"] = seed_requested
            self.store._write(job_id, job)
            return job

        def fake_popen(command, **kwargs):
            seen.append(dict(kwargs.get("env") or {}))
            return FakeProc()

        try:
            os.environ["MOSS_SEED"] = "7"  # a stray service env must not leak to ordinary jobs
            dd.subprocess.Popen = fake_popen
            dd.DUSTBAKE_BIN = "/bin/dustbake"
            self.store._run_pipeline(prepare("aaaaaaaaaaaa", None))
            self.store._run_pipeline(prepare("bbbbbbbbbbbb", 424242))
            self.store._run_pipeline(prepare("cccccccccccc", 0))
        finally:
            dd.subprocess.Popen = saved_popen
            dd.DUSTBAKE_BIN = saved_bin
            if saved_env is None:
                os.environ.pop("MOSS_SEED", None)
            else:
                os.environ["MOSS_SEED"] = saved_env
        self.assertEqual(len(seen), 3)
        self.assertNotIn("MOSS_SEED", seen[0])
        self.assertEqual(seen[1].get("MOSS_SEED"), "424242")
        self.assertEqual(seen[2].get("MOSS_SEED"), "0")
        rec = self.store._read("bbbbbbbbbbbb")
        self.assertEqual(rec["seed"], 424242)
        self.assertIs(rec["seed_pinned"], True)

    def test_moss_seed_sidecar_is_persisted_in_the_job_record(self):
        """moss_one.py writes moss.seed.json beside moss.png; the worker persists seed + seed_pinned."""
        import dustbake_dashboard as dd
        job_id = "0a0b0c0d0e0f"
        job_dir = self.store.root / job_id
        (job_dir / "source").mkdir(parents=True)
        out = job_dir / "out"
        out.mkdir()
        (job_dir / "source" / "model.glb").write_bytes(b"glb")
        (out / "moss.seed.json").write_text(json.dumps({"seed": 123456789, "seed_pinned": True}),
                                            encoding="utf-8")
        job = {"id": job_id, "filename": "model.glb", "description": "a thing",
               "views": 4, "atlas": 512, "status": "running",
               "created_at": "2026-12-15T00:00:00-05:00"}
        self.store._write(job_id, job)

        class FakeProc:
            pid = 0
            stdout = iter(())

            def wait(self, timeout=None):
                return 2

        saved_popen = dd.subprocess.Popen
        saved_bin = dd.DUSTBAKE_BIN
        try:
            dd.subprocess.Popen = lambda command, **kwargs: FakeProc()
            dd.DUSTBAKE_BIN = "/bin/dustbake"
            code = self.store._run_pipeline(job)
        finally:
            dd.subprocess.Popen = saved_popen
            dd.DUSTBAKE_BIN = saved_bin
        self.assertEqual(code, 2)
        record = self.store._read(job_id)
        self.assertEqual(record["seed"], 123456789)
        self.assertIs(record["seed_pinned"], True)

    def test_moss_prompt_overrides_are_validated_persisted_and_child_env_scoped(self):
        import dustbake_dashboard as dd
        payload = base64.b64encode(b"glb").decode()
        base = {"filename": "tiny.glb", "description": "a worn grey fabric office chair",
                "views": 4, "atlas": 512, "data_b64": payload}
        prefix = "Unlit textured game asset, flat black background.\n\n"
        neg = ("photo, 3d render, dramatic lighting, text, watermark, blurry, noise, saturated, "
               "high contrast, wall, room, background scenery, floor, horizon, purple, magenta, colour cast, bluish tint")
        status, job = self.json_request("/api/jobs", "POST",
                                        dict(base, moss_prefix=prefix, moss_neg=neg), origin=self.base)
        self.assertEqual(status, 202)
        self.assertEqual(job["moss_prefix"], prefix)
        self.assertEqual(job["moss_neg_override"], neg)
        self.wait(job["id"])
        _, view = self.json_request(f"/api/jobs/{job['id']}")
        self.assertEqual(view["moss_prefix"], prefix)
        self.assertEqual(view["moss_neg_override"], neg)
        status, plain = self.json_request("/api/jobs", "POST", base, origin=self.base)
        self.assertEqual(status, 202)
        self.wait(plain["id"])
        for bad in ({"moss_prefix": 7}, {"moss_prefix": "x" * 501},
                    {"moss_neg": ""}, {"moss_neg": "   "}, {"moss_neg": "x" * 1001},
                    {"moss_neg": 5}):
            status, error = self.json_request("/api/jobs", "POST", dict(base, **bad), origin=self.base)
            self.assertEqual(status, 400, repr(bad))
        # prefix may be explicitly empty (no system prefix) and is kept verbatim
        status, empty_prefix = self.json_request("/api/jobs", "POST", dict(base, moss_prefix=""), origin=self.base)
        self.assertEqual(status, 202)
        self.assertEqual(empty_prefix["moss_prefix"], "")
        self.wait(empty_prefix["id"])

        saved_popen = dd.subprocess.Popen
        saved_bin = dd.DUSTBAKE_BIN
        saved_env = {k: os.environ.get(k) for k in ("MOSS_PREFIX", "MOSS_NEG")}
        seen = []

        class FakeProc:
            pid = 0
            stdout = iter(())

            def wait(self, timeout=None):
                return 2

        def prepare(job_id, **fields):
            job_dir = self.store.root / job_id
            (job_dir / "source").mkdir(parents=True)
            (job_dir / "out").mkdir()
            (job_dir / "source" / "model.glb").write_bytes(b"glb")
            doc = {"id": job_id, "filename": "model.glb", "description": "x",
                   "views": 4, "atlas": 512, "status": "running",
                   "created_at": "2026-12-15T00:00:00-05:00", **fields}
            self.store._write(job_id, doc)
            return doc

        try:
            os.environ["MOSS_PREFIX"] = "stray"
            os.environ["MOSS_NEG"] = "stray-neg"
            dd.subprocess.Popen = lambda command, **kwargs: (seen.append(dict(kwargs.get("env") or {})), FakeProc())[1]
            dd.DUSTBAKE_BIN = "/bin/dustbake"
            self.store._run_pipeline(prepare("aaaaaaaaaa01"))
            self.store._run_pipeline(prepare("aaaaaaaaaa02", moss_prefix=prefix, moss_neg_override=neg))
            self.store._run_pipeline(prepare("aaaaaaaaaa03", moss_prefix=""))
        finally:
            dd.subprocess.Popen = saved_popen
            dd.DUSTBAKE_BIN = saved_bin
            for k, v in saved_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        self.assertEqual(len(seen), 3)
        self.assertNotIn("MOSS_PREFIX", seen[0]); self.assertNotIn("MOSS_NEG", seen[0])
        self.assertEqual(seen[1].get("MOSS_PREFIX"), prefix)
        self.assertEqual(seen[1].get("MOSS_NEG"), neg)
        self.assertEqual(seen[2].get("MOSS_PREFIX"), "")
        self.assertNotIn("MOSS_NEG", seen[2])

    def test_moss_enrich_mode_validated_persisted_and_child_env_scoped(self):
        import dustbake_dashboard as dd
        payload = base64.b64encode(b"glb").decode()
        base = {"filename": "tiny.glb", "description": "a worn grey fabric office chair",
                "views": 4, "atlas": 512, "data_b64": payload}
        for bad in ("rich", 5, ["parts"]):
            status, error = self.json_request("/api/jobs", "POST", dict(base, moss_enrich=bad), origin=self.base)
            self.assertEqual(status, 400, repr(bad))
        status, job = self.json_request("/api/jobs", "POST", dict(base, moss_enrich="parts"), origin=self.base)
        self.assertEqual(status, 202)
        self.assertEqual(job["moss_enrich_override"], "parts")
        self.wait(job["id"])
        status, cam_job = self.json_request("/api/jobs", "POST", dict(base, moss_enrich="camera"), origin=self.base)
        self.assertEqual(status, 202)
        self.assertEqual(cam_job["moss_enrich_override"], "camera")
        self.wait(cam_job["id"])
        _, view = self.json_request(f"/api/jobs/{job['id']}")
        self.assertEqual(view["moss_enrich_override"], "parts")
        saved_popen = dd.subprocess.Popen; saved_bin = dd.DUSTBAKE_BIN
        saved_env = os.environ.get("MOSS_ENRICH")
        seen = []
        class FakeProc:
            pid = 0; stdout = iter(())
            def wait(self, timeout=None): return 2
        def prepare(job_id, **fields):
            job_dir = self.store.root / job_id
            (job_dir / "source").mkdir(parents=True); (job_dir / "out").mkdir()
            (job_dir / "source" / "model.glb").write_bytes(b"glb")
            doc = {"id": job_id, "filename": "model.glb", "description": "x",
                   "views": 4, "atlas": 512, "status": "running",
                   "created_at": "2026-12-15T00:00:00-05:00", **fields}
            self.store._write(job_id, doc); return doc
        try:
            os.environ["MOSS_ENRICH"] = "stray"
            dd.subprocess.Popen = lambda command, **kwargs: (seen.append(dict(kwargs.get("env") or {})), FakeProc())[1]
            dd.DUSTBAKE_BIN = "/bin/dustbake"
            self.store._run_pipeline(prepare("bbbbbbbbbb01"))
            self.store._run_pipeline(prepare("bbbbbbbbbb02", moss_enrich_override="clause"))
        finally:
            dd.subprocess.Popen = saved_popen; dd.DUSTBAKE_BIN = saved_bin
            if saved_env is None: os.environ.pop("MOSS_ENRICH", None)
            else: os.environ["MOSS_ENRICH"] = saved_env
        self.assertNotIn("MOSS_ENRICH", seen[0])
        self.assertEqual(seen[1].get("MOSS_ENRICH"), "clause")

    def test_moss_prompt_sidecar_is_persisted_in_the_job_record(self):
        """#1233 addendum: verbatim MOSS prompt, NEG, source and generator pointers land in status."""
        import dustbake_dashboard as dd
        job_id = "2a3b4c5d6e7f"
        job_dir = self.store.root / job_id
        (job_dir / "source").mkdir(parents=True)
        out = job_dir / "out"; out.mkdir()
        (job_dir / "source" / "model.glb").write_bytes(b"glb")
        (out / "moss.prompt.json").write_text(json.dumps({
            "prompt": "PREFIX + a worn grey fabric office chair",
            "neg": "photo, text, saturated",
            "seed": 424242, "seed_pinned": True, "source": "moss_one.py",
            "generator": {"workflow": "blender/tools/moss_depth.py", "unet": "u", "lora": "l", "clip": "c", "vae": "v"},
        }), encoding="utf-8")
        job = {"id": job_id, "filename": "model.glb", "description": "a worn grey fabric office chair",
               "views": 4, "atlas": 512, "status": "running",
               "created_at": "2026-12-15T00:00:00-05:00"}
        self.store._write(job_id, job)

        class FakeProc:
            pid = 0
            stdout = iter(())

            def wait(self, timeout=None):
                return 2

        saved_popen = dd.subprocess.Popen
        saved_bin = dd.DUSTBAKE_BIN
        try:
            dd.subprocess.Popen = lambda command, **kwargs: FakeProc()
            dd.DUSTBAKE_BIN = "/bin/dustbake"
            self.store._run_pipeline(job)
        finally:
            dd.subprocess.Popen = saved_popen
            dd.DUSTBAKE_BIN = saved_bin
        record = self.store._read(job_id)
        self.assertEqual(record["moss_prompt"], "PREFIX + a worn grey fabric office chair")
        self.assertEqual(record["moss_neg"], "photo, text, saturated")
        self.assertEqual(record["seed"], 424242)
        self.assertIs(record["seed_pinned"], True)
        self.assertEqual(record["moss_source"], "moss_one.py")
        self.assertEqual(record["moss_generator"]["workflow"], "blender/tools/moss_depth.py")

    def test_missing_moss_seed_sidecar_leaves_record_unchanged(self):
        import dustbake_dashboard as dd
        job_id = "1a2b3c4d5e6f"
        job_dir = self.store.root / job_id
        (job_dir / "source").mkdir(parents=True)
        (job_dir / "out").mkdir()
        (job_dir / "source" / "model.glb").write_bytes(b"glb")
        job = {"id": job_id, "filename": "model.glb", "description": "a thing",
               "views": 4, "atlas": 512, "status": "running",
               "created_at": "2026-12-15T00:00:00-05:00"}
        self.store._write(job_id, job)

        class FakeProc:
            pid = 0
            stdout = iter(())

            def wait(self, timeout=None):
                return 2

        saved_popen = dd.subprocess.Popen
        saved_bin = dd.DUSTBAKE_BIN
        try:
            dd.subprocess.Popen = lambda command, **kwargs: FakeProc()
            dd.DUSTBAKE_BIN = "/bin/dustbake"
            self.store._run_pipeline(job)
        finally:
            dd.subprocess.Popen = saved_popen
            dd.DUSTBAKE_BIN = saved_bin
        record = self.store._read(job_id)
        self.assertNotIn("seed", record)
        self.assertNotIn("seed_pinned", record)


    # --- polling performance (#perf 2026-12-22) ----------------------------------------------

    def _new_mock_job(self, description="x"):
        payload = base64.b64encode(b"glb").decode()
        st, job = self.json_request("/api/jobs", "POST", {
            "filename": "tiny.glb", "description": description, "views": 4, "atlas": 512,
            "data_b64": payload}, origin=self.base)
        self.assertEqual(st, 202)
        self.wait(job["id"])
        return job["id"]

    def test_polling_reuses_one_snapshot_and_mutations_invalidate_it(self):
        """Repeated /api/reviews polls must not re-decorate every job (single-flight snapshot);
        a store write and a direct status-file change must still show immediately."""
        ids = [self._new_mock_job("job %d" % i) for i in range(3)]
        calls = {"n": 0}
        original = self.store._decorate

        def counted(doc, rows=None, **kwargs):
            calls["n"] += 1
            return original(doc, rows=rows, **kwargs)

        self.store._decorate = counted
        try:
            for _ in range(5):
                status, data = self.json_request("/api/reviews")
                self.assertEqual(status, 200)
            self.assertEqual(calls["n"], 3, "five polls should build the snapshot once")
            # a review write invalidates the snapshot
            status, _ = self.json_request(
                f"/api/jobs/{ids[0]}/review", "POST",
                {"rating": "accept", "reason": "Great", "by": "evans"}, origin=self.base)
            self.assertEqual(status, 201)
            status, data = self.json_request("/api/reviews")
            self.assertEqual(status, 200)
            self.assertTrue(any(r["job"] == ids[0] for r in data["reviews"]))
            self.assertGreater(calls["n"], 3)
            # a status.json written outside the store (signature change) is seen at once too
            jid = "dddd11112222"
            job_dir = self.store.root / jid
            (job_dir / "out").mkdir(parents=True)
            (job_dir / "status.json").write_text(json.dumps({
                "id": jid, "filename": "m.glb", "description": "direct", "views": 4,
                "atlas": 512, "status": "succeeded", "created_at": "2026-12-22T10:00:00-05:00",
                "started_at": None, "finished_at": None, "exit_code": 0, "error": None,
                "files": []}))
            status, data = self.json_request("/api/reviews")
            self.assertEqual(status, 200)
            self.assertIn(jid, [row["id"] for row in data["queue"]])
        finally:
            self.store._decorate = original

    def test_reviews_page_takes_one_snapshot_and_one_signature_scan(self):
        """Regression for the 2026-12-22 live read-back: /api/reviews called snapshot_files()
        per queue row, and each call re-ran _status_signature() over all jobs under the lock
        (~1 s for 199 rows). One request must scan the signature once."""
        ids = [self._new_mock_job("poll %d" % i) for i in range(3)]
        calls = {"n": 0}
        original = self.store._status_signature

        def counted():
            calls["n"] += 1
            return original()

        self.store._status_signature = counted
        try:
            status, data = self.json_request("/api/reviews")
            self.assertEqual(status, 200)
            self.assertEqual(calls["n"], 1, "a warm-or-cold /api/reviews must scan the signature once")
            queue_ids = [row["id"] for row in data["queue"]]
            for jid in ids:
                self.assertIn(jid, queue_ids)
            self.assertTrue(all("files" in row for row in data["queue"]))
            calls["n"] = 0
            status, data2 = self.json_request("/api/reviews")
            self.assertEqual(status, 200)
            self.assertEqual(calls["n"], 1)
            self.assertEqual(data2, data)
        finally:
            self.store._status_signature = original


    def test_large_json_is_gzipped_only_when_the_client_accepts_it(self):
        self._new_mock_job("gzip body")
        request = urllib.request.Request(self.base + "/api/reviews")
        request.add_header("Accept-Encoding", "gzip")
        with urllib.request.urlopen(request, timeout=5) as response:
            self.assertEqual(response.headers.get("Content-Encoding"), "gzip")
            data = json.loads(gzip.decompress(response.read()))
        self.assertIn("queue", data)
        status, body = self.request("/api/reviews")
        self.assertEqual(status, 200)
        self.assertIsNone(urllib.request.urlopen(self.base + "/api/reviews", timeout=5).headers.get("Content-Encoding"))

    def test_index_polling_never_stacks_and_skips_hidden_tabs(self):
        """th-qdm: no 4 s poll and no client JSON renderer; one SSE stream pushes revisions."""
        status, body = self.request("/index.html")
        self.assertEqual(status, 200)
        self.assertIn(b"new EventSource('/api/events", body)
        self.assertIn(b"document.hidden", body)
        self.assertNotIn(b"setInterval", body)
        self.assertNotIn(b"/api/reviews", body.split(b"<script>", 1)[1])
        self.assertNotIn(b"jobsEl.replaceChildren", body)
        self.assertNotIn(b"renderCard", body)
        self.assertIn(b"fetch('/fragment/jobs'", body)

    # --- th-qdm: server-rendered snapshot + SSE revisions -------------------------------

    def test_server_rendered_page_contains_queue_cards_and_escapes_text(self):
        """(a) GET / returns the rendered rows for a fixture store; user text is escaped."""
        jid = self._new_mock_job('<b>chair</b> & "quotes"')
        status, headers, body = self.get_with_headers("/")
        self.assertEqual(status, 200)
        text = body.decode("utf-8")
        self.assertIn("text/html", headers.get("Content-Type", ""))
        self.assertIn('data-revision="', text)
        self.assertIn('id="summary"', text)
        self.assertIn("1 finished runs", text)
        self.assertIn('<article class="job" id="job-%s" data-job="%s">' % (jid, jid), text)
        self.assertIn("run: succeeded", text)
        self.assertIn("&amp; &quot;quotes&quot;", text)
        self.assertNotIn("<b>chair</b>", text)
        self.assertIn('id="worker">alive<', text)
        self.assertIn('id="mode">mock executor (no model)<', text)
        self.assertIn('class="review-form"', text)
        self.assertIn('class="accept-form"', text)

    def test_review_rating_select_starts_empty_not_accept(self):
        """Two model-error reviews were recorded as accept when the form defaulted to accept."""
        jid = self._new_mock_job("rating default fixture")
        status, body = self.request("/")
        self.assertEqual(status, 200)
        text = body.decode("utf-8")
        sel = ('<select id="rating-%s" name="rating"><option value="">Choose…</option>'
               '<option value="accept">accept</option><option value="reject">reject</option></select>' % jid)
        self.assertIn(sel, text)
        self.assertNotIn('<select id="rating-%s" name="rating"><option value="accept">accept</option>' % jid, text)
        self.assertIn("if (!sel.value) { msg.textContent = 'choose accept or reject'; return; }", text)

    def test_rendered_page_etag_304_and_gzip(self):
        """(b) ETag/304 with If-None-Match; a write bumps the ETag; gzip when accepted."""
        jid = self._new_mock_job("etag fixture")
        status, headers, body = self.get_with_headers("/")
        self.assertEqual(status, 200)
        etag = headers.get("ETag")
        self.assertRegex(etag or "", r'^"\d+"$')
        status304, _, empty = self.get_with_headers("/", {"If-None-Match": etag})
        self.assertEqual(status304, 304)
        self.assertEqual(empty, b"")
        status_gz, headers_gz, gz = self.get_with_headers("/", {"Accept-Encoding": "gzip"})
        self.assertEqual(status_gz, 200)
        self.assertEqual(headers_gz.get("Content-Encoding"), "gzip")
        self.assertEqual(gzip.decompress(gz), body)
        st, _ = self.json_request(f"/api/jobs/{jid}/review", "POST",
                                  {"rating": "accept", "reason": "ok", "by": "evans"}, origin=self.base)
        self.assertEqual(st, 201)
        status2, headers2, body2 = self.get_with_headers("/", {"If-None-Match": etag})
        self.assertEqual(status2, 200)
        self.assertNotEqual(headers2.get("ETag"), etag)
        self.assertIn(b"last review: accept by evans", body2)

    def test_unchanged_revision_serves_identical_bytes_without_rerender_or_sse_event(self):
        """(c) unchanged signature -> identical bytes, zero re-render, no SSE event."""
        import render
        self._new_mock_job("unchanged fixture")
        calls = {"n": 0}
        original = render.render_page
        def counted(snapshot):
            calls["n"] += 1
            return original(snapshot)
        render.render_page = counted
        try:
            st1, _, body1 = self.get_with_headers("/")
            st2, _, body2 = self.get_with_headers("/")
            st3, _, frag1 = self.get_with_headers("/fragment/jobs")
            st4, _, frag2 = self.get_with_headers("/fragment/jobs")
            self.assertEqual((st1, st2, st3, st4), (200, 200, 200, 200))
            self.assertEqual(body1, body2)
            self.assertEqual(frag1, frag2)
            self.assertEqual(calls["n"], 1, "unchanged revision must not re-render the page")
        finally:
            render.render_page = original
        rev = self.store.revision()
        self.assertEqual(self.store.wait_for_revision(rev, timeout=0.4), rev)
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=1.0)
        try:
            conn.request("GET", "/api/events?since=%d" % rev)
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            self.assertIn("text/event-stream", resp.getheader("Content-Type") or "")
            try:
                line = resp.fp.readline()
            except (TimeoutError, OSError):
                line = b""
            self.assertEqual(line, b"", "unchanged revision must not emit an SSE event")
        finally:
            conn.close()

    def test_a_write_bumps_revision_and_sse_emits_one_event(self):
        """(d) a write bumps the revision and the SSE stream emits exactly one event."""
        jid = self._new_mock_job("sse fixture")
        rev0 = self.store.revision()
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3.0)
        try:
            conn.request("GET", "/api/events?since=%d" % rev0)
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            status, _ = self.json_request(f"/api/jobs/{jid}/review", "POST",
                                          {"rating": "accept", "reason": "Fine", "by": "evans"},
                                          origin=self.base)
            self.assertEqual(status, 201)
            lines = []
            while True:
                line = resp.fp.readline()
                self.assertTrue(line, "SSE stream closed before the revision event")
                lines.append(line)
                if line in (b"\n", b"\r\n"):
                    break
            event_text = b"".join(lines)
            self.assertIn(b"event: revision", event_text)
            data_lines = [line for line in lines if line.startswith(b"data:")]
            self.assertEqual(len(data_lines), 1)
            rev1 = int(data_lines[0].split(b":", 1)[1].strip())
            self.assertGreater(rev1, rev0)
            if conn.sock:
                conn.sock.settimeout(0.8)
            try:
                extra = resp.fp.readline()
            except (TimeoutError, OSError):
                extra = b""
            self.assertEqual(extra, b"", "unchanged revision must not emit a second event")
        finally:
            conn.close()

    def test_concurrent_fragment_requests_share_one_render_and_skip_payload_build(self):
        """30 tabs waking on one SSE revision must not each rebuild the 200-job payload."""
        import render
        self._new_mock_job("single-flight fixture")
        render_calls = {"n": 0}
        view_calls = {"n": 0}
        original_render = render.render_page
        original_view = self.store.view_snapshot
        def counted_render(snapshot):
            render_calls["n"] += 1
            time.sleep(0.05)
            return original_render(snapshot)
        def counted_view(first_ids=None):
            view_calls["n"] += 1
            return original_view(first_ids)
        render.render_page = counted_render
        self.store.view_snapshot = counted_view
        results = []
        try:
            def fetch():
                status, headers, body = self.get_with_headers("/fragment/jobs", {"Accept-Encoding": "gzip"})
                results.append((status, headers.get("ETag"), gzip.decompress(body)))
            threads = [threading.Thread(target=fetch) for _ in range(10)]
            for t in threads: t.start()
            for t in threads: t.join(timeout=10)
            self.assertEqual(len(results), 10)
            self.assertTrue(all(r[0] == 200 for r in results))
            self.assertEqual(len({r[2] for r in results}), 1)
            self.assertEqual(render_calls["n"], 1, "one revision change must render once")
            self.assertEqual(view_calls["n"], 1, "cache hits must not rebuild the snapshot payload")
            for _ in range(5):
                st, h, body = self.get_with_headers("/fragment/jobs")
                self.assertEqual(st, 200)
            self.assertEqual(render_calls["n"], 1)
            self.assertEqual(view_calls["n"], 1)
        finally:
            render.render_page = original_render
            self.store.view_snapshot = original_view

    def test_revision_is_monotonic_across_store_writes_and_disk_changes(self):
        """Store revision = status signature + writes, monotonic."""
        rev0 = self.store.revision()
        self.assertEqual(self.store.revision(), rev0)
        job_dir = self.store.root / "ffff11112222"
        (job_dir / "out").mkdir(parents=True)
        (job_dir / "status.json").write_text(json.dumps({
            "id": "ffff11112222", "filename": "m.glb", "description": "direct", "views": 4,
            "atlas": 512, "status": "succeeded", "created_at": "2026-12-22T10:00:00-05:00",
            "started_at": None, "finished_at": None, "exit_code": 0, "error": None, "files": []}))
        rev1 = self.store.revision()
        self.assertGreater(rev1, rev0)
        self.store.add_review("ffff11112222", "accept", "ok", "", "evans")
        rev2 = self.store.revision()
        self.assertGreater(rev2, rev1)

    def test_fragment_route_etag_304(self):
        """(e) /fragment/jobs serves the rendered fragment with the page ETag/304 rule."""
        jid = self._new_mock_job("fragment fixture")
        status, headers, body = self.get_with_headers("/fragment/jobs")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers.get("Content-Type", ""))
        self.assertIn(b'<p class="muted" id="summary">', body)
        self.assertIn(b'<article class="job" id="job-' + jid.encode() + b'"', body)
        self.assertNotIn(b"<html", body.lower())
        self.assertNotIn(b"<!doctype", body.lower())
        etag = headers.get("ETag")
        self.assertTrue(etag)
        status304, _, empty = self.get_with_headers("/fragment/jobs", {"If-None-Match": etag})
        self.assertEqual(status304, 304)
        self.assertEqual(empty, b"")
        status_r, headers_r, body_r = self.get_with_headers("/fragment/review")
        self.assertEqual(status_r, 200)
        self.assertEqual(body_r, body)
        self.assertEqual(headers_r.get("ETag"), etag)

    def test_json_api_intact_and_browser_never_polls_json(self):
        """(f) /api/jobs POST and the JSON reads stay; the page script has no JSON poll."""
        payload = base64.b64encode(b"glb").decode()
        status, job = self.json_request("/api/jobs", "POST", {
            "filename": "tiny.glb", "description": "api intact", "views": 4, "atlas": 512,
            "data_b64": payload}, origin=self.base)
        self.assertEqual(status, 202)
        self.wait(job["id"])
        _, listing = self.json_request("/api/jobs")
        self.assertIn(job["id"], [row["id"] for row in listing["jobs"]])
        _, reviews = self.json_request("/api/reviews")
        self.assertTrue({"reviews", "reasons", "shadow_first", "queue"} <= set(reviews))
        _, health = self.json_request("/api/health")
        self.assertEqual(health["service"], "dustbake-dashboard")
        status, page = self.request("/index.html")
        self.assertEqual(status, 200)
        script = page.split(b"<script>", 1)[1]
        self.assertNotIn(b"/api/reviews", script)
        self.assertNotIn(b"/api/health", script)
        self.assertNotIn(b"setInterval", script)
        self.assertIn(b"new EventSource('/api/events", script)
        self.assertIn(b"fetch('/fragment/jobs'", script)
        st, fragment = self.request("/fragment/jobs")
        self.assertEqual(st, 200)
        self.assertIn(job["id"].encode(), fragment)

    def test_concurrent_preflight_checks_share_one_probe(self):
        import dustbake_dashboard as dd
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        hits = {"n": 0}

        class Stub(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                hits["n"] += 1
                time.sleep(0.05)
                raw = json.dumps({"TextEncodeMOSSImageEdit": {}}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        saved_host = dd.COMFY_HOST
        saved = dict(dd._preflight)
        try:
            dd.COMFY_HOST = "http://127.0.0.1:%d" % srv.server_port
            dd._preflight.update(at=0.0, ok=False, detail="stale")
            results = []

            def probe():
                results.append(dd.moss_preflight())

            workers = [threading.Thread(target=probe) for _ in range(6)]
            for w in workers:
                w.start()
            for w in workers:
                w.join()
            self.assertEqual(len(results), 6)
            self.assertTrue(all(ok for ok, _ in results), results)
            self.assertEqual(hits["n"], 1, "concurrent status polls must share one /object_info probe")
        finally:
            dd.COMFY_HOST = saved_host
            dd._preflight.update(saved)
            srv.shutdown()
            srv.server_close()

    def test_master_export_atlas_sizes_are_recorded_and_export_copies_downloadable(self):
        """th-bn4: the bake master is 2048 and the requested atlas is the export size.
        run.json carries both; status records them; atlas_<N>.png copies are output files."""
        import dustbake_dashboard as dd
        self.assertTrue(dd.is_output_name("atlas.png"))
        self.assertTrue(dd.is_output_name("atlas_512.png"))
        self.assertTrue(dd.is_output_name("atlas_1024.png"))
        self.assertFalse(dd.is_output_name("atlas_evil.png"))
        job = self.store.create("tiny.glb", "a tiny chair", 4, 512, b"glb")
        out = self.store.root / job["id"] / "out"
        (out / "run.json").write_text(json.dumps(
            {"bake_atlas": 2048, "output_atlas": 512, "atlas": str(out / "atlas.png")}),
            encoding="utf-8")
        self.store._record_atlas_sizes(job["id"], out)
        recorded = self.store._read(job["id"])
        self.assertEqual(recorded.get("bake_atlas"), 2048)
        self.assertEqual(recorded.get("output_atlas"), 512)
        # defaults: POST without an explicit atlas requests the 2048 master export
        status, body = self.json_request("/api/jobs", "POST", {
            "filename": "tiny.glb", "description": "a tiny chair", "views": 4,
            "data_b64": base64.b64encode(b"glb").decode()})
        self.assertEqual(status, 202, body)
        self.assertEqual(body["atlas"], 2048)


    # ---- job versions (V2, V3 ...): restarts are versions of the original request -----

    def test_post_job_with_version_of_links_next_version(self):
        root = self.store.create("tiny.glb", "a tiny chair", 4, 512, b"glb")
        self.wait(root["id"])
        status, v2 = self.json_request("/api/jobs", "POST", {
            "filename": "tiny.glb", "description": "a tiny chair v2", "views": 4, "atlas": 512,
            "data_b64": base64.b64encode(b"glb").decode(), "version_of": root["id"]},
            origin=self.base)
        self.assertEqual(status, 202, v2)
        self.assertEqual(v2.get("repair_of"), root["id"])
        self.wait(v2["id"])
        _, row2 = self.json_request(f"/api/jobs/{v2['id']}")
        self.assertEqual(row2["version"], 2)
        self.assertEqual(row2["versions_total"], 2)
        self.assertEqual(row2["version_root"], root["id"])
        self.assertEqual(row2["version_ids"], [root["id"], v2["id"]])
        self.assertEqual(row2["previous"], root["id"])
        self.assertEqual(row2["request"]["attempts"], 2)
        self.assertEqual(row2["request"]["versions"], 2)
        self.assertEqual(row2["request"]["latest_attempt"], v2["id"])
        _, row1 = self.json_request(f"/api/jobs/{root['id']}")
        self.assertEqual(row1["version"], 1)
        self.assertEqual(row1["versions_total"], 2)
        self.assertEqual(row1["successor"], v2["id"])
        self.assertIsNone(row1["previous"])

    def test_version_endpoint_clones_latest_and_chains_linearly(self):
        root = self.store.create("tiny.glb", "first prompt", 4, 512, b"glb", control="ctl-1",
                                 seed_requested=42, moss_neg="neg words", views_forced=["top"])
        self.wait(root["id"])
        status, v2 = self.json_request(f"/api/jobs/{root['id']}/version", "POST",
                                       {"description": "second prompt", "views": 8}, origin=self.base)
        self.assertEqual(status, 201, v2)
        self.assertEqual(v2["version"], 2)
        self.assertEqual(v2["versions_total"], 2)
        self.assertEqual(v2["description"], "second prompt")
        self.assertEqual(v2["views"], 8)
        self.assertEqual(v2["atlas"], 512)
        self.assertEqual(v2.get("control"), "ctl-1")
        self.assertEqual(v2.get("seed_requested"), 42)
        self.assertEqual(v2.get("moss_neg_override"), "neg words")
        self.assertEqual(v2.get("views_forced"), ["0/90"])
        self.assertEqual(v2.get("repair_of"), root["id"])
        self.assertEqual((self.store.root / v2["id"] / "source" / "tiny.glb").read_bytes(), b"glb")
        self.wait(v2["id"])
        # calling /version on the root (not the latest) still chains after V2 -> V3 and
        # inherits V2's overridden description
        status, v3 = self.json_request(f"/api/jobs/{root['id']}/version", "POST", {}, origin=self.base)
        self.assertEqual(status, 201, v3)
        self.assertEqual(v3["version"], 3)
        self.assertEqual(v3["versions_total"], 3)
        self.assertEqual(v3.get("repair_of"), v2["id"])
        self.assertEqual(v3["description"], "second prompt")
        self.assertEqual(v3["version_ids"], [root["id"], v2["id"], v3["id"]])
        # unknown id -> 404; malformed id does not match the route -> 404
        status, err = self.json_request("/api/jobs/ffffffffffff/version", "POST", {}, origin=self.base)
        self.assertEqual(status, 404)
        status, err = self.json_request("/api/jobs/not-a-jobid/version", "POST", {}, origin=self.base)
        self.assertEqual(status, 404)

    def test_version_endpoint_refuses_while_a_version_is_active(self):
        job = self.store.create("tiny.glb", "a tiny chair", 4, 512, b"glb")
        self.wait(job["id"])
        self.store._update(job["id"], status="queued")
        try:
            status, err = self.json_request(f"/api/jobs/{job['id']}/version", "POST", {}, origin=self.base)
            self.assertEqual(status, 400)
            self.assertIn("active version", err.get("error", ""))
        finally:
            self.store._update(job["id"], status="succeeded")

    def test_render_groups_versions_under_latest_with_v_badge(self):
        import render
        root = self.store.create("tiny.glb", "a tiny chair", 4, 512, b"glb")
        self.wait(root["id"])
        status, _ = self.json_request(f"/api/jobs/{root['id']}/review", "POST",
                                      {"rating": "reject", "reason": "Bad shot choice", "by": "evans"},
                                      origin=self.base)
        self.assertEqual(status, 201)
        status, v2 = self.json_request(f"/api/jobs/{root['id']}/version", "POST",
                                       {"description": "a tiny chair, improved"}, origin=self.base)
        self.assertEqual(status, 201)
        self.wait(v2["id"])
        snap = self.store.view_snapshot()
        html = render.render_jobs_fragment(snap)
        self.assertIn("badge version", html)
        self.assertIn("V2 <small>of 2</small>", html)
        self.assertIn("version V2 of 2", html)
        self.assertIn("versions-line", html)
        self.assertIn("Earlier versions (1)", html)
        self.assertIn("V1 reject", html)
        self.assertIn('href="#job-%s"' % root["id"], html)
        self.assertLess(html.index('id="job-%s"' % v2["id"]), html.index('id="job-%s"' % root["id"]),
                        "the latest version card renders before its earlier versions")
        # a single-version job keeps the old look (no V badge)
        solo = self.store.create("solo.glb", "a solo thing", 4, 512, b"glb")
        self.wait(solo["id"])
        snap2 = self.store.view_snapshot()
        html2 = render.render_jobs_fragment(snap2)
        card_start = html2.index('id="job-%s"' % solo["id"])
        card_end = html2.find('<article class="job"', card_start + 1)
        solo_html = html2[card_start: card_end if card_end >= 0 else None]
        self.assertNotIn("badge version", solo_html)


    def test_delete_finished_job_removes_run_dir_and_all_projections(self):
        job = self.store.create("probe.glb", "mistaken probe", 4, 512, b"glb")
        self.wait(job["id"])
        self.store._update(job["id"], status="failed", error="Not available.")
        _, open_before = self.json_request("/api/open")
        self.assertIn(job["id"], [row["id"] for row in open_before["open"]])
        _, reviews_before = self.json_request("/api/reviews")
        self.assertIn(job["id"], [row["id"] for row in reviews_before["queue"]])
        job_dir = self.store.root / job["id"]
        self.assertTrue(job_dir.is_dir())
        status, result = self.json_request(f"/api/jobs/{job['id']}", "DELETE")
        self.assertEqual(status, 200)
        self.assertEqual(result.get("id"), job["id"])
        self.assertTrue(result.get("deleted"))
        self.assertFalse(job_dir.exists(), "run directory must be removed")
        self.assertEqual(self.json_request(f"/api/jobs/{job['id']}")[0], 404)
        _, jobs = self.json_request("/api/jobs")
        self.assertNotIn(job["id"], [row["id"] for row in jobs["jobs"]])
        _, opened = self.json_request("/api/open")
        self.assertNotIn(job["id"], [row["id"] for row in opened["open"]])
        _, reviews = self.json_request("/api/reviews")
        self.assertNotIn(job["id"], [row["id"] for row in reviews["queue"]])

    def test_delete_refuses_active_job_with_409(self):
        jid = "aaaaaaaaaaaa"
        d = self.store.root / jid
        (d / "out").mkdir(parents=True)
        (d / "status.json").write_text(json.dumps({
            "id": jid, "filename": "active.glb", "description": "running",
            "status": "running", "created_at": "2026-12-30T12:00:00-05:00",
            "files": [], "requested_by": None,
        }))
        self.store.invalidate()
        status, err = self.json_request(f"/api/jobs/{jid}", "DELETE")
        self.assertEqual(status, 409)
        self.assertIn("running", err.get("error", ""))
        self.assertTrue(d.is_dir(), "an active run dir must not be deleted")
        status, err = self.json_request(f"/api/jobs/{jid}/withdraw", "POST", {})
        self.assertEqual(status, 409)
        self.assertTrue(d.is_dir())

    def test_withdraw_post_alias_and_origin_guard(self):
        job = self.store.create("probe2.glb", "mistaken probe", 4, 512, b"glb")
        self.wait(job["id"])
        status, _ = self.json_request(f"/api/jobs/{job['id']}/withdraw", "POST", {},
                                      origin="http://evil.example:18900")
        self.assertEqual(status, 403)
        self.assertTrue((self.store.root / job["id"]).is_dir())
        status, result = self.json_request(f"/api/jobs/{job['id']}/withdraw", "POST", {},
                                           origin=self.base)
        self.assertEqual(status, 200)
        self.assertTrue(result.get("deleted"))
        self.assertFalse((self.store.root / job["id"]).exists())
        status, _ = self.json_request("/api/jobs/000000000000", "DELETE")
        self.assertEqual(status, 404)

if __name__ == "__main__":
    unittest.main()
