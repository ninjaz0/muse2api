"""Offline scheduling, budget, persistence and provenance regressions."""
import json
import asyncio
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
HOME = tempfile.TemporaryDirectory(prefix='muse-scheduler-test-')
os.environ.update(MUSE2API_HOME=HOME.name, MUSE2API_PROFILE_ROOT=HOME.name,
                  MUSE2API_KEY='scheduler-test', MUSE2API_AUTO_UPDATE='0')
import app
from config import Config
from generation_timing import QueuePolicy, QueueSettings, TaskTiming
from test_media_delete import Client, admin_headers



class GenerationQueueTests(unittest.TestCase):
    def setUp(self):
        app.store.accounts=[];app.store.tasks={}
        self.accounts=[app.store.add_account({"hatch_sess":n},n) for n in ["a","b","c"]]
        policy=QueuePolicy(str(Path(HOME.name)/"queue-test.json"));policy.save(QueueSettings())
        self.patches=[patch.object(app,"QUEUE_POLICY",policy),patch.object(app,"GEN_LOCK",app.ConcurrencyLock(2)),
          patch.object(app,"ACCOUNT_POOL",app.AccountPoolManager(app.store)),patch.object(app,"_renew_and_persist",return_value=None),
          patch.object(app,"_sync_cookies"),patch.object(app.engine,"start"),patch.object(app.engine,"close_current_page"),patch.object(app.engine,"reset_thread")]
        for p in self.patches:p.start()
        self.addCleanup(lambda:[p.stop() for p in reversed(self.patches)])

    def test_queue_wait_does_not_consume_generation_budget(self):
        clock=[0.0];seen={};real_pool=app.ACCOUNT_POOL
        class QueuedLock:
            def acquire(self,timeout):clock[0]+=515;return True
            def release(self):seen['released']=True
        def lease(**kwargs):clock[0]+=20;return real_pool.acquire(**kwargs)
        def generate(*args,**kwargs):seen['timeout']=kwargs['timeout'];return {'filename':'x.mp4'}
        queues=[]
        with patch.object(app,'time',SimpleNamespace(monotonic=lambda:clock[0],time=time.time)), \
             patch.object(app,'GEN_LOCK',QueuedLock()),patch.object(real_pool,'acquire',wraps=real_pool.acquire) as acquire, \
             patch.object(app.engine,'generate',side_effect=generate):
            original=acquire._mock_wraps
            def delayed(**kwargs):clock[0]+=20;return original(**kwargs)
            acquire.side_effect=delayed
            app._run_generation('x','video',600,on_queue=queues.append)
        self.assertEqual(seen['timeout'],600)
        self.assertEqual(queues[-1],535)
        self.assertTrue(seen['released']);self.assertFalse(real_pool.busy_accounts)

    def test_retry_account_wait_does_not_consume_generation_budget(self):
        clock=[0.0];timeouts=[];real_acquire=app.ACCOUNT_POOL.acquire
        def lease(**kwargs):clock[0]+=50 if not timeouts else 90;return real_acquire(**kwargs)
        def generate(*args,**kwargs):
            timeouts.append(kwargs['timeout'])
            if len(timeouts)==1:clock[0]+=30;raise app.MuseAuthError('expired login')
            return {'filename':'x.mp4'}
        with patch.object(app,'time',SimpleNamespace(monotonic=lambda:clock[0],time=time.time)), \
             patch.object(app.ACCOUNT_POOL,'acquire',side_effect=lease),patch.object(app.engine,'generate',side_effect=generate):
            app._run_generation('x','video',600)
        self.assertEqual(timeouts,[600,570])

    def test_original_timeout_is_not_overwritten(self):
        clock=[0.0];calls=[]
        def generate(*args,**kwargs):clock[0]+=605;calls.append(1);raise app.MuseGenerationError('original upstream timeout')
        with patch.object(app,'time',SimpleNamespace(monotonic=lambda:clock[0],time=time.time)),patch.object(app.engine,'generate',side_effect=generate):
            with self.assertRaisesRegex(app.MuseGenerationError,'original upstream timeout'):
                app._run_generation('x','video',600)
        self.assertEqual(calls,[1]);self.assertFalse(app.GEN_LOCK.locked());self.assertFalse(app.ACCOUNT_POOL.busy_accounts)

    def test_queue_failure_never_generates(self):
        with patch.object(app.GEN_LOCK,'acquire',return_value=False),patch.object(app.engine,'generate') as generate:
            with self.assertRaisesRegex(app.MuseGenerationError,'排队时限'):app._run_generation('x','video',1)
        generate.assert_not_called()

    def test_failed_job_keeps_account_and_durations(self):
        with patch.object(app.engine,'generate',side_effect=app.MuseModelRefusalError('只有文字，无媒体')):
            result=asyncio.run(app.create_video(app.VideoRequest(prompt='x')))
            until=time.monotonic()+2
            while app.store.get_task(result['id'])['status'] in ['queued','processing'] and time.monotonic()<until:time.sleep(.01)
        task=app.store.get_task(result['id'])
        self.assertEqual(task['status'],'failed');self.assertIn(task['account'],[a['id'] for a in self.accounts])
        self.assertIn('只有文字',task['last_error']);self.assertEqual(task['attempt'],1)
        self.assertGreaterEqual(task['total_elapsed'],task['elapsed']);self.assertIn('queue_elapsed',task)

    def test_shared_queue_capacity_and_account_isolation(self):
        client = Client(app.app, {"authorization": "Bearer scheduler-test"})
        def snapshot():
            response = asyncio.run(client.get("/v1/queue"))
            self.assertEqual(response.status_code, 200)
            return response.json()

        def submit(path, prompt):
            response = asyncio.run(client.post(path, {"prompt": prompt}))
            self.assertIn(response.status_code, (200, 202), response.body)
            return response.json()["id"]

        self.assertEqual(asyncio.run(Client(app.app).get("/v1/queue")).status_code, 401)
        self.assertEqual(snapshot(), {"capacity": 2, "maintenance": 0, "tasks": []})
        with app.GEN_LOCK:
            self.assertEqual(snapshot()["maintenance"], 1)
        self.assertEqual(app.readyz()["accounts"], 3)
        release = threading.Event()
        started = {kind: threading.Event() for kind in ("video", "image")}
        calls = []

        def generate(*args, expect, account_id, **kwargs):
            calls.append((expect, account_id))
            started[expect].set()
            if not release.wait(5):
                raise AssertionError("test did not release generation")
            return {"filename": "clip.mp4" if expect == "video" else "still.png",
                    "size": 32, "kind": expect}

        with patch.object(app.engine, "generate", side_effect=generate):
            try:
                video = submit("/v1/videos", "synthetic rotating cube")
                image = submit("/v1/images/tasks", "synthetic still triangle")
                for event in started.values():
                    self.assertTrue(event.wait(2))
                queued = submit("/v1/videos", "synthetic bouncing sphere")
                self.assertEqual(len(calls), 2)
                self.assertNotEqual(calls[0][1], calls[1][1])
                self.assertEqual(app.store.get_task(queued)["status"], "queued")
                state = snapshot()
                self.assertEqual((state["capacity"], state["maintenance"]), (2, 0))
                self.assertCountEqual(state["tasks"], [{"id": video, "kind": "video"},
                                                      {"id": image, "kind": "image"},
                                                      {"id": queued, "kind": "video"}])
                wrong = asyncio.run(client.get("/v1/videos/" + image))
                self.assertEqual(wrong.status_code, 404)
            finally:
                release.set()
            deadline = time.monotonic() + 4
            while snapshot()["tasks"] and time.monotonic() < deadline:
                time.sleep(0.01)
        for tid in (video, image, queued):
            task = app.store.get_task(tid)
            self.assertEqual(task["status"], "completed", task)
            self.assertEqual(task["kind"], task["result"]["kind"])
        self.assertEqual(len(calls), 3)
        self.assertEqual(len({a for _, a in calls}), 3)
        self.assertFalse(app.ACCOUNT_POOL.busy_accounts)
        self.assertEqual(snapshot(), {"capacity": 2, "maintenance": 0, "tasks": []})
        for account in self.accounts[:2]:
            app.store.mark(account["id"], False)
        self.assertEqual(snapshot()["capacity"], 1)
        app.store.mark(self.accounts[2]["id"], False)
        self.assertEqual(snapshot()["capacity"], 0)

    def test_terminal_media_errors_release_capacity_without_duplicate_submission(self):
        for error, code in ((app.MuseMediaFailureError, "media_generation_failed"),
                            (app.MuseMediaDeliveryError, "media_delivery_failed"),
                            (app.MuseMediaTimeoutError, "media_result_timeout")):
            with patch.object(app.engine, "generate", side_effect=error("synthetic")) as generate:
                receipt = asyncio.run(app.create_video(app.VideoRequest(prompt="synthetic")))
                deadline = time.monotonic() + 3
                while app.generation_queue()["tasks"] and time.monotonic() < deadline:
                    time.sleep(0.01)
                task = app.store.get_task(receipt["id"])
                self.assertEqual(task["status"], "failed")
                self.assertEqual(task["error_code"], code)
                generate.assert_called_once()
                self.assertFalse(app.ACCOUNT_POOL.busy_accounts)
                self.assertFalse(app.GEN_LOCK.locked())

    def test_auto_capacity_tracks_account_lifecycle_and_numeric_overrides(self):
        with patch.dict(os.environ, MUSE2API_CONCURRENCY="auto"):
            lock = app.ConcurrencyLock(Config().max_concurrency)
        client = Client(app.app, {"authorization": "Bearer scheduler-test"})
        admin = Client(app.app, asyncio.run(admin_headers(app, HOME.name)))

        def check(expected):
            queue = asyncio.run(client.get("/v1/queue")).json()
            self.assertEqual(queue["capacity"], expected)
            status = asyncio.run(admin.get("/admin/status")).json()
            self.assertEqual(status["config"]["concurrency"]["capacity"], expected)

        with patch.object(app, "GEN_LOCK", lock):
            check(3)
            a, b, c = (x["id"] for x in self.accounts)
            app.store.update_account(a, enabled=False)
            app.store.mark(b, False)
            check(1)
            app.store.update_account(c, cookies={})
            check(0)
            self.assertEqual(app.readyz()["status"], "no_account")
            # Operators must still be able to test and restore the last session.
            with lock.maintenance():
                app.store.touch_keepalive(b, True)
            check(1)
            app.store.update_account(a, enabled=True)
            app.store.delete_account(c)
            check(2)
            for i in range(15):
                app.store.add_account({"hatch_sess": f"synthetic-{i}"})
            self.assertEqual(app.readyz()["accounts"], 17)
            check(16)
        with patch.dict(os.environ, MUSE2API_CONCURRENCY="2"), \
             patch.object(app, "GEN_LOCK", app.ConcurrencyLock(Config().max_concurrency)):
            check(2)

    def test_auto_can_restore_rejected_account_while_every_eligible_account_is_busy(self):
        active, rejected, disabled = (a["id"] for a in self.accounts)
        app.store.mark(rejected, False)
        app.store.update_account(disabled, enabled=False)
        task = app.store.create_task("video", "synthetic")
        lock = app.ConcurrencyLock()
        during = []

        async def restore():
            self.assertTrue(lock.acquire(blocking=False, task_id=task["id"]))
            app.ACCOUNT_POOL.acquire(account_id=active, timeout=0.1)
            try:
                self.assertFalse(lock.acquire(blocking=False))
                with self.assertRaises(app.HTTPException) as busy:
                    await asyncio.wait_for(app.test_account(active), timeout=2)
                self.assertEqual(busy.exception.status_code, 409)
                result = await asyncio.wait_for(app.test_account(rejected), timeout=2)
                self.assertTrue(result["ok"])
                self.assertEqual(during, [{"capacity": 1, "maintenance": 1,
                                           "tasks": [{"id": task["id"], "kind": "video"}]}])
                self.assertEqual(app.ACCOUNT_POOL.busy_accounts, {active})
                self.assertEqual(app.generation_queue()["maintenance"], 0)
                self.assertEqual(app.generation_queue()["capacity"], 2)
                self.assertTrue(lock.acquire(blocking=False))
                lock.release()
            finally:
                app.ACCOUNT_POOL.release(active)
                lock.release(task_id=task["id"])

        with patch.object(app, "GEN_LOCK", lock), \
             patch.object(app.engine, "refresh", side_effect=lambda *a, **kw: during.append(app.generation_queue())), \
             patch.object(app.engine, "quota", return_value={"found": True}):
            asyncio.run(restore())
        self.assertFalse(lock.locked())
        self.assertFalse(app.ACCOUNT_POOL.busy_accounts)

    def test_account_probes_respect_auto_and_manual_browser_ceilings(self):
        for limit, ceiling in ((None, 16), (1, 1)):
            with self.subTest(limit=limit):
                lock = app.ConcurrencyLock(limit)
                self.assertTrue(lock.acquire(blocking=False))
                for _ in range(ceiling - 1):
                    self.assertTrue(lock.acquire(blocking=False, maintenance=True))
                self.assertFalse(lock.acquire(blocking=False, maintenance=True))
                self.assertFalse(lock.acquire(blocking=False))
                for _ in range(ceiling):
                    lock.release()
                self.assertFalse(lock.locked())

    def test_auto_grows_with_waiting_jobs_and_drains_after_shrink(self):
        with patch.dict(os.environ, MUSE2API_CONCURRENCY="auto"):
            lock = app.ConcurrencyLock(Config().max_concurrency)
        client = Client(app.app, {"authorization": "Bearer scheduler-test"})
        release = {n: threading.Event() for n in range(6)}
        started = {n: threading.Event() for n in range(6)}
        leases = {}
        jobs = []

        def submit(n):
            path = "/v1/videos" if n % 2 else "/v1/images/tasks"
            result = asyncio.run(client.post(path, {"prompt": f"fixture-{n}-shape"}))
            self.assertIn(result.status_code, (200, 202), result.body)
            jobs.append(result.json()["id"])

        def generate(cookies, prompt, *, expect, account_id, **kw):
            n = next(i for i in release if f"fixture-{i}-shape" in prompt)
            leases[n] = account_id
            started[n].set()
            if not release[n].wait(12):
                raise AssertionError("fixture timed out")
            return {"filename": "clip.mp4" if expect=="video" else "still.png",
                    "size": 32, "kind": expect}

        def wait_done(indices):
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline:
                if all(app.store.get_task(jobs[i])["status"]=="completed" for i in indices):
                    return
                time.sleep(0.01)
            self.fail("generation did not finish")

        with patch.object(app, "GEN_LOCK", lock), patch.object(app.engine, "generate", side_effect=generate):
            try:
                for i in range(3):
                    submit(i)
                    self.assertTrue(started[i].wait(3))
                for i in (3, 4):
                    submit(i)
                    self.assertFalse(started[i].wait(0.1))
                    app.store.add_account({"hatch_sess": f"extra-{i}"})
                    self.assertTrue(started[i].wait(3))
                self.assertEqual(len(set(leases.values())), 5)
                self.assertEqual(app.generation_queue()["capacity"], 5)
                # Disable two busy accounts. Finishing a healthy job frees its
                # account, but total occupancy must first drain below three.
                app.store.update_account(leases[0], enabled=False)
                app.store.mark(leases[1], False)
                self.assertEqual(app.generation_queue()["capacity"], 3)
                submit(5)
                for i in (2, 3):
                    release[i].set()
                    wait_done([i])
                    self.assertFalse(started[5].wait(0.15))
                release[4].set()
                self.assertTrue(started[5].wait(3))
                self.assertNotIn(leases[5], (leases[0], leases[1]))
            finally:
                for event in release.values():
                    event.set()
                wait_done(range(len(jobs)))
            self.assertEqual(len(leases), 6)
            self.assertFalse(lock.locked())
            self.assertFalse(app.ACCOUNT_POOL.busy_accounts)

    def test_account_wait_does_not_count_a_slot_twice(self):
        task = app.store.create_task("video", "synthetic")
        lock = app.GEN_LOCK
        lock.acquire(task_id=task["id"])
        try:
            self.assertEqual(app.generation_queue()["maintenance"], 0)
            with lock:
                self.assertEqual(app.generation_queue()["maintenance"], 1)
                app.store.update_task(task["id"], status="processing")
                self.assertEqual(app.generation_queue()["maintenance"], 1)
        finally:
            lock.release(task_id=task["id"])

    def test_browser_cleanup_precedes_account_reuse_even_after_a_retry(self):
        closed = []
        def cleanup():
            closed.append(set(app.ACCOUNT_POOL.busy_accounts))
            raise RuntimeError("synthetic cleanup failure")
        ids = [a["id"] for a in self.accounts]
        with patch.object(app.engine, "close_current_page", side_effect=cleanup), \
             patch.object(app.engine, "generate", side_effect=[
                 app.MuseAuthError("expired"), {"filename": "fixture.png"}]) as generate:
            result, aid = app._run_generation("synthetic", "image", 30)
        self.assertEqual(result["filename"], "fixture.png")
        self.assertEqual(aid, ids[1])
        self.assertEqual(closed, [{ids[0]}, {ids[1]}])
        self.assertEqual(generate.call_count, 2)
        self.assertFalse(app.GEN_LOCK.locked())
        self.assertFalse(app.ACCOUNT_POOL.busy_accounts)

if __name__=="__main__":unittest.main(verbosity=2)
