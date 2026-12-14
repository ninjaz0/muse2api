"""Offline regression tests for generation after the upstream rejects a session."""
import asyncio
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
HOME = tempfile.TemporaryDirectory()
os.environ.update(MUSE2API_HOME=HOME.name, MUSE2API_PROFILE_ROOT=HOME.name,
                  MUSE2API_KEY="test-only", MUSE2API_AUTO_UPDATE="0")
import app
from test_media_delete import Client


class SessionDispatchTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = app.Store(SimpleNamespace(
            accounts_file=str(Path(directory.name) / "accounts.json"),
            tasks_file=str(Path(directory.name) / "tasks.json"),
        ))
        for mock in (patch.object(app, "store", store),
                     patch.object(app, "ACCOUNT_POOL", app.AccountPoolManager(store)),
                     patch.object(app.engine, "start"),
                     patch.object(app.engine, "close_current_page"),
                     patch.object(app, "_sync_cookies")):
            mock.start()
            self.addCleanup(mock.stop)

    def generation(self, path="/v1/videos"):
        client = Client(app.app, {"authorization": "Bearer test-only"})
        body = {"prompt": "An orange paper boat on a lake"}
        if path == "/v1/videos":
            body.update(model="muse-video", duration=5, aspect_ratio="16:9", images=[])
        response = asyncio.run(client.post(path, body))
        self.assertIn(response.status_code, (200, 202))
        receipt = response.json()
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            task = asyncio.run(client.get(path + "/" + receipt["id"])).json()
            if task["status"] in ("failed", "completed"):
                return task
            time.sleep(0.01)
        self.fail(f"{path} did not reach a terminal state")

    def test_rejected_sessions_leave_the_pool_until_reauthorized(self):
        first, second = [app.store.add_account({"hatch_sess": value})
                         for value in ("first", "second")]
        self.assertEqual(app.readyz()["accounts"], 2)
        with patch("requests.get", return_value=SimpleNamespace(status_code=401)) as session, \
             patch.object(app.engine, "generate") as generate:
            failed = self.generation()
            self.assertEqual(failed["status"], "failed")
            self.assertEqual(failed["attempt"], 2)
            self.assertIn("/api/session HTTP 401", failed["error"])
            self.assertEqual(app.readyz()["status"], "no_account")
            self.assertEqual(app.readyz()["accounts"], 0)
            self.assertEqual(failed["error_code"], "account_auth_failed")
            for path in ("/v1/videos", "/v1/images/tasks"):
                self.assertEqual(self.generation(path)["error_code"], "account_auth_failed")
            self.assertEqual(session.call_count, 2)
            generate.assert_not_called()
        self.assertFalse(app.ACCOUNT_POOL.busy_accounts)
        app.update_cookies(second["id"], {"cookies": {"hatch_sess": "replacement"}})
        self.assertEqual(app.readyz()["accounts"], 1)
        with patch.object(app, "_renew_and_persist", return_value=None), \
             patch.object(app.engine, "generate", return_value={
                 "filename": "boat.mp4", "size": 100, "kind": "video"}):
            completed = self.generation()
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(completed["account"], second["id"])
        self.assertIs(first["ok"], False)

    def test_unrelated_generation_failure_is_not_an_authentication_error(self):
        app.store.add_account({"hatch_sess": "new"})
        with patch.object(app, "_renew_and_persist", return_value=None), \
             patch.object(app.engine, "reset_thread"), \
             patch.object(app.engine, "generate", side_effect=app.MuseModelRefusalError("refusal")):
            failed = self.generation()
        self.assertEqual(failed["error"], "refusal")
        self.assertNotIn("error_code", failed)
        self.assertEqual(app.readyz()["accounts"], 1)

    def test_busy_valid_account_does_not_make_a_rejected_account_eligible(self):
        bad = app.store.add_account({"hatch_sess": "rejected"})
        app.store.mark(bad["id"], False)
        good = app.store.add_account({"hatch_sess": "available"})
        pool = app.ACCOUNT_POOL
        self.assertEqual(pool.acquire()["id"], good["id"])
        self.addCleanup(pool.release, good["id"])
        with self.assertRaises(app.MuseGenerationError):
            pool.acquire(timeout=0.02)
        with self.assertRaises(app.MuseAuthError):
            pool.acquire(account_id=bad["id"], timeout=0.02)
        self.assertEqual(bad["use_count"], 0)

    def test_capacity_preserves_unknown_and_recovered_accounts(self):
        app.store.add_account({})
        disabled = app.store.add_account({"hatch_sess": "disabled"})
        app.store.update_account(disabled["id"], enabled=False)
        candidate = app.store.add_account({"hatch_sess": "new"})
        app.store.touch_keepalive(candidate["id"], None, "HTTP 503")
        self.assertEqual(app.readyz()["accounts"], 1)
        app.store.touch_keepalive(candidate["id"], False, "HTTP 401")
        app.store.touch_keepalive(candidate["id"], None, "timeout")
        self.assertIsNone(app.store.pick_account())
        self.assertEqual(app.readyz()["accounts"], 0)
        app.store.touch_keepalive(candidate["id"], True)
        self.assertEqual(app.readyz()["status"], "ready")
        self.assertEqual(app.readyz()["accounts"], 1)
        self.assertEqual(app.store.pick_account()["id"], candidate["id"])


if __name__ == "__main__":
    unittest.main()
