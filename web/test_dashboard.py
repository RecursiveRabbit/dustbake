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
        }, origin="http://localhost")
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


if __name__ == "__main__":
    unittest.main()
