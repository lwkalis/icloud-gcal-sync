import json
import unittest
import urllib.error
import urllib.request
from datetime import datetime
from unittest import mock

import sync


FRESH = {"running": False, "last_run": None, "last_finished": None, "last_result": None,
         "summary": None, "error": None, "failures": 0, "next_run": None}


def _snap(**changes):
    base = dict(FRESH)
    base.update(changes)
    return base


class StatusPageTests(unittest.TestCase):
    def test_html_escapes_error_text(self):
        page = sync.render_status_html(
            _snap(last_result="error", error="<script>alert(1)</script>"), datetime(2026, 1, 1, 9, 0))
        self.assertNotIn("<script>alert(1)</script>", page)
        self.assertIn("&lt;script&gt;", page)

    def test_html_shows_counts_and_no_secrets(self):
        page = sync.render_status_html(
            _snap(last_result="ok", summary={"in_icloud": 4, "added": 2, "updated": 0, "deleted": 1,
                                             "unchanged": 1, "adds_skipped": 0, "deletes_skipped": 0,
                                             "unreadable": 0, "errors": 0}),
            datetime(2026, 1, 1, 9, 0))
        self.assertIn("Added", page)
        self.assertIn("<td>2</td>", page)
        self.assertNotIn("@", page)  # no account names in the page

    def test_html_says_no_run_yet(self):
        page = sync.render_status_html(_snap(), datetime(2026, 1, 1, 9, 0))
        self.assertIn("no run yet", page)
        self.assertIn("No sync has finished yet", page)


class EventListTests(unittest.TestCase):
    def test_rows_sorted_and_all_day_handled(self):
        desired = {
            "b": {"summary": "Later", "start": {"dateTime": "2026-02-01T10:00:00-05:00"},
                  "end": {"dateTime": "2026-02-01T11:00:00-05:00"}},
            "a": {"summary": "Holiday", "start": {"date": "2026-01-05"}, "end": {"date": "2026-01-06"}},
        }
        rows = sync.event_rows(desired)
        self.assertEqual([r["summary"] for r in rows], ["Holiday", "Later"])
        self.assertEqual(rows[0]["start"], "2026-01-05")

    def test_titles_are_escaped_on_page(self):
        snap = _snap(events=[{"summary": "<b>Dentist</b>", "start": "2026-01-05T09:00", "end": "2026-01-05T10:00"}],
                     events_total=1)
        page = sync.render_status_html(snap, datetime(2026, 1, 1, 9, 0))
        self.assertIn("Copied events (1)", page)
        self.assertNotIn("<b>Dentist</b>", page)
        self.assertIn("&lt;b&gt;Dentist", page)

    def test_empty_list_message(self):
        page = sync.render_status_html(_snap(), datetime(2026, 1, 1, 9, 0))
        self.assertIn("None in the sync window", page)


class StatusServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = sync.start_status_server(0)  # any free port
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def _request(self, method, path):
        req = urllib.request.Request(self.base + path, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.headers, resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.headers, exc.read()

    def test_root_serves_html(self):
        status, headers, body = self._request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["Content-Type"])
        self.assertIn(b"icloud-gcal-sync", body)

    def test_json_endpoint_has_no_secrets(self):
        sync._set_status(running=False, last_result="ok")
        status, headers, body = self._request("GET", "/status.json")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["last_result"], "ok")
        self.assertNotIn("icloud_password", body.decode())

    def test_head_has_no_body(self):
        status, _, body = self._request("HEAD", "/")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"")

    def test_unknown_path_is_404(self):
        status, _, _ = self._request("GET", "/nope")
        self.assertEqual(status, 404)

    def test_writes_are_refused(self):
        for method in ("POST", "PUT", "DELETE", "PATCH"):
            status, _, _ = self._request(method, "/")
            self.assertEqual(status, 405, method)


class LoopStatusTests(unittest.TestCase):
    def test_failed_sync_is_recorded_and_loop_survives(self):
        with mock.patch.dict(sync.STATUS, FRESH):
            self._run_failed_sync()

    def _run_failed_sync(self):
        cfg = mock.Mock(tz=sync.ZoneInfo("UTC"), run_at="03:30")
        calls = []

        def fake_sync(_cfg):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("iCloud is down")
            raise SystemExit("stop the test")  # ends the loop

        with mock.patch.object(sync, "sync", side_effect=fake_sync), \
             mock.patch.object(sync, "STATUS_PORT", 0), \
             mock.patch.object(sync.time, "sleep", side_effect=SystemExit("stop")):
            with self.assertRaises(SystemExit):
                sync.loop(cfg)
        snap = sync.status_snapshot()
        self.assertEqual(snap["last_result"], "error")
        self.assertIn("iCloud is down", snap["error"])
        self.assertEqual(snap["failures"], 1)
        self.assertFalse(snap["running"])


if __name__ == "__main__":
    unittest.main()
