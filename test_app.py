"""End-to-end tests for StaySync engine, SQLite persistence, HTTP API, and SSE stream."""

import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

# Isolate DB in a temp directory before importing app
_TMP_DIR = tempfile.TemporaryDirectory()
os.environ["DB_PATH"] = os.path.join(_TMP_DIR.name, "test_staysync.db")

import app as ss_app  # noqa: E402
from core import StaySyncStore  # noqa: E402


class StaySyncTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ss_app.create_server(host="127.0.0.1", port=0)
        cls.port = cls.server.server_address[1]
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        _TMP_DIR.cleanup()

    def setUp(self):
        self.post("/api/reset", {})

    def get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=5) as r:
            return r.status, r.headers, r.read().decode("utf-8")

    def post(self, path, body, headers=None):
        req_headers = {"Content-Type": "application/json"}
        if headers:
            req_headers.update(headers)
        req = urllib.request.Request(
            self.base + path,
            data=json.dumps(body).encode("utf-8"),
            headers=req_headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read().decode("utf-8"))

    def test_health_and_views(self):
        code, _, body = self.get("/health")
        self.assertEqual(code, 200)
        data = json.loads(body)
        self.assertEqual(data["status"], "ok")
        for view in ("/", "/traveler", "/hotel", "/integrations"):
            c, headers, html = self.get(view)
            self.assertEqual(c, 200)
            self.assertIn("text/html", headers.get("Content-Type", ""))
            self.assertIn("STAYSYNC", html)

    def test_delay_and_group_sync(self):
        code, data = self.post("/api/delay", {"minutes": 150})
        self.assertEqual(code, 200)
        self.assertEqual(data["delay"], 150)
        self.assertEqual(data["band"], 2)
        keys = {t["k"] for t in data["actions"]}
        self.assertTrue({"DESK", "KITCHEN", "ROOMS", "HKP", "STAFFING"}.issubset(keys))
        self.assertGreater(data["protected"], 0)

        code, shrunk = self.post("/api/group", {"size": 4})
        self.assertEqual(code, 200)
        self.assertEqual(shrunk["rooms"], 2)
        self.assertEqual(shrunk["inventory"]["rooms_freed"], 2)
        self.assertTrue(any(t["id"] == "GROUP_SHRINK" for t in shrunk["actions"]))

    def test_cancelled_flight_and_weather(self):
        code, data = self.post(
            "/api/disruption",
            {
                "mode": "flight",
                "ref": "AI-865",
                "status": "cancelled",
                "weather": "storm",
                "minutes": 480,
                "size": 10,
                "note": "Severe storm forced cancellation",
            },
        )
        self.assertEqual(code, 200)
        self.assertEqual(data["status"], "cancelled")
        self.assertEqual(data["mode"], "flight")
        self.assertGreaterEqual(data["p"], 0.86)
        self.assertEqual(data["rooms"], 5)
        self.assertEqual(data["kitchen"]["covers"], 0)
        keys = {t["k"] for t in data["actions"]}
        self.assertIn("REVENUE", keys)
        self.assertIn("CONCIERGE", keys)
        self.assertIn("INVENTORY", keys)

    def test_vote_consensus_and_hotel_ack_and_room_override(self):
        self.post("/api/scenario", {"id": "delayed_train"})
        _, sim = self.post("/api/simulate", {})
        self.assertIsNotNone(sim["win"])
        self.assertEqual(sim["consensus_plan"], sim["win"])

        _, acked = self.post("/api/ticket/ack", {"id": "ROOMS", "status": "done", "by": "Front Desk"})
        room_ticket = next(t for t in acked["actions"] if t["id"] == "ROOMS")
        self.assertEqual(room_ticket["ack_status"], "done")

        _, rupd = self.post("/api/room/update", {"room": "201", "status": "cleaning"})
        rm = next(r for r in rupd["rooms_grid"] if r["id"] == "201")
        self.assertEqual(rm["status"], "cleaning")

    def test_webhook_api_key_enforcement(self):
        os.environ["STAYSYNC_API_KEY"] = "secret-test-key"
        try:
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self.post("/api/disruption", {"minutes": 60})
            self.assertEqual(ctx.exception.code, 401)
            code, data = self.post("/api/disruption", {"minutes": 60}, headers={"X-API-Key": "secret-test-key"})
            self.assertEqual(code, 200)
            self.assertEqual(data["delay"], 60)
        finally:
            os.environ.pop("STAYSYNC_API_KEY", None)

    def test_sqlite_persistence_across_restart(self):
        db_file = os.path.join(_TMP_DIR.name, "persist_check.db")
        s1 = StaySyncStore(db_path=db_file)
        s1.apply_disruption({"mode": "train", "minutes": 210, "size": 12, "weather": "fog"})
        s2 = StaySyncStore(db_path=db_file)
        snap = s2.snapshot()
        self.assertEqual(snap["delay"], 210)
        self.assertEqual(snap["size"], 12)
        self.assertEqual(snap["weather"]["condition"], "fog")

    def test_sse_stream_initial_event(self):
        with urllib.request.urlopen(self.base + "/api/events", timeout=5) as r:
            self.assertIn("text/event-stream", r.headers.get("Content-Type", ""))
            first = r.readline().decode("utf-8").strip()
            second = r.readline().decode("utf-8").strip()
            self.assertEqual(first, "event: state")
            self.assertTrue(second.startswith("data: "))
            payload = json.loads(second[6:])
            self.assertIn("eta", payload)


if __name__ == "__main__":
    unittest.main()
