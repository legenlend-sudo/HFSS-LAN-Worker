"""Regression tests for HFSS-LAN-Worker 1.1.0 (stdlib unittest only)."""
from collections import namedtuple
import http.client
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest

from hfss_direct_worker import PROTOCOL, package_version
from hfss_direct_worker.client import WorkerClient, WorkerError
from hfss_direct_worker.launcher import _RotatingPipeWriter
from hfss_direct_worker.server import ServiceConfig, WorkerServer
from hfss_executor.core import DiskSpaceError, Worker, WorkerBusyError, _now

_Usage = namedtuple("usage", ["total", "used", "free"])
_GB = 1024 ** 3


def _fake_disk(free_gb, total_gb=500.0):
    free = int(free_gb * _GB)
    total = int(total_gb * _GB)
    used = max(0, total - free)
    return lambda _path: _Usage(total=total, used=used, free=free)


class WorkerV110CoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="hfss-worker-v110-test-")
        self.root = Path(self.tmp.name)
        self._workers = []

    def tearDown(self):
        for w in self._workers:
            try:
                w.close()
            except Exception:
                pass
        for attempt in range(10):
            try:
                self.tmp.cleanup()
                return
            except PermissionError:
                time.sleep(0.1 * (attempt + 1))

    def _make_worker(self, **kwargs):
        defaults = dict(
            worker_id="test-node",
            temp_dir=self.root / "aedt_temp",
            max_concurrent_jobs=1,
            min_free_gb=20.0,
            warn_free_gb=50.0,
            emergency_free_gb=5.0,
            unacked_ttl_hours=48.0,
            max_records=5,
            disk_usage_fn=_fake_disk(100.0),
            log=lambda _msg: None,
        )
        defaults.update(kwargs)
        worker = Worker(self.root / "worker", **defaults)
        self._workers.append(worker)
        return worker

    def _wait_terminal(self, worker, job_id, timeout=45.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            job = worker.job(job_id)
            if job["status"] in ("completed", "failed", "cancelled"):
                return job
            time.sleep(0.05)
        self.fail("job %s did not finish in %.1fs" % (job_id, timeout))

    def test_concurrency_gate_and_idempotent_replay(self):
        worker = self._make_worker(max_concurrent_jobs=1)
        gate_file = self.root / "release.flag"
        code = (
            "import os, time\n"
            "from pathlib import Path\n"
            "Path(os.environ['HFSS_WORKER_OUTPUT_DIR']).mkdir(parents=True, exist_ok=True)\n"
            "deadline = time.time() + 10\n"
            "while not Path(%r).exists() and time.time() < deadline:\n"
            "    time.sleep(0.05)\n"
        ) % str(gate_file)
        action1 = {
            "action": "raw_script",
            "target_worker_id": "test-node",
            "idempotency_key": "k-slot-1",
            "payload": {"code": code, "timeout_seconds": 30},
        }
        job1 = worker.submit(action1)
        try:
            # Idempotent replay of the running job must still succeed.
            replay = worker.submit(action1)
            self.assertEqual(replay["job_id"], job1["job_id"])

            # A second distinct job must be rejected with WorkerBusyError.
            action2 = {
                "action": "raw_script",
                "target_worker_id": "test-node",
                "idempotency_key": "k-slot-2",
                "payload": {"code": "print('hi')\n", "timeout_seconds": 15},
            }
            with self.assertRaises(WorkerBusyError) as ctx:
                worker.submit(action2)
            self.assertEqual(ctx.exception.active_jobs, 1)
            self.assertEqual(ctx.exception.max_concurrent_jobs, 1)

            # Health snapshot should show busy and accepting_jobs=False.
            snap = worker.health_snapshot(version="1.1.0")
            self.assertEqual(snap["status"], "busy")
            self.assertFalse(snap["accepting_jobs"])
            self.assertEqual(snap["capacity"]["active_jobs"], 1)
            self.assertEqual(snap["capacity"]["available_slots"], 0)
        finally:
            gate_file.write_text("go", encoding="utf-8")

        done1 = self._wait_terminal(worker, job1["job_id"])
        self.assertEqual(done1["status"], "completed", done1.get("error_message"))

        # After job1 finishes, action2 must now be accepted.
        job2 = worker.submit(action2)
        done2 = self._wait_terminal(worker, job2["job_id"])
        self.assertEqual(done2["status"], "completed", done2.get("error_message"))
        worker.close()

    def test_disk_guard_rejects_and_reports_health(self):
        worker = self._make_worker(min_free_gb=20.0, warn_free_gb=50.0, disk_usage_fn=_fake_disk(8.5))
        snap = worker.health_snapshot(version="1.1.0")
        self.assertEqual(snap["status"], "disk_low")
        self.assertFalse(snap["accepting_jobs"])
        self.assertEqual(snap["disk"]["worker_root"]["level"], "critical")
        self.assertTrue(any(w.startswith("disk_critical:") for w in snap["warnings"]))

        action = {
            "action": "raw_script",
            "target_worker_id": "test-node",
            "idempotency_key": "k-disk-low",
            "payload": {"code": "print(1)\n", "timeout_seconds": 15},
        }
        with self.assertRaises(DiskSpaceError) as ctx:
            worker.submit(action)
        self.assertEqual(ctx.exception.code, "disk_low")
        worker.close()

    def test_per_job_temp_isolation_and_auto_cleanup(self):
        worker = self._make_worker()
        code = (
            "import json, os\n"
            "from pathlib import Path\n"
            "out = Path(os.environ['HFSS_WORKER_OUTPUT_DIR'])\n"
            "tmp = Path(os.environ['HFSS_WORKER_TEMP_DIR'])\n"
            "assert os.environ['TEMP'] == str(tmp)\n"
            "assert os.environ['TMP'] == str(tmp)\n"
            "assert os.environ['ANSYS_TEMP_DIR'] == str(tmp)\n"
            "(tmp / 'scratch.bin').write_bytes(b'x' * 4096)\n"
            "(out / 'temp_path.json').write_text(json.dumps({'temp': str(tmp)}), encoding='utf-8')\n"
        )
        job = worker.submit({
            "action": "raw_script",
            "target_worker_id": "test-node",
            "idempotency_key": "k-temp-iso",
            "payload": {"code": code, "timeout_seconds": 20},
        })
        done = self._wait_terminal(worker, job["job_id"])
        self.assertEqual(done["status"], "completed", done.get("error_message"))
        recorded = json.loads((worker._job_dir(job["job_id"]) / "outputs" / "temp_path.json").read_text(encoding="utf-8"))
        job_temp_path = Path(recorded["temp"])
        # Give finally block a brief moment to remove the job temp folder.
        deadline = time.monotonic() + 3.0
        while job_temp_path.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertFalse(job_temp_path.exists(), "per-job isolated temp folder was not deleted after exit")
        worker.close()

    def test_pid_aware_aedt_temp_cleanup(self):
        worker = self._make_worker()
        alive_pjt = worker.temp_dir / ("hfss_testhost_%d.pjt" % os.getpid())
        dead_pjt = worker.temp_dir / "hfss_testhost_99999999.pjt"
        num_dir = worker.temp_dir / "01AD649217947157813"
        stray_tmp = worker.temp_dir / "orphan.TMP"
        for d in (alive_pjt, dead_pjt, num_dir):
            d.mkdir(parents=True, exist_ok=True)
            (d / "dummy.dat").write_bytes(b"0" * 2048)
        stray_tmp.write_bytes(b"1" * 1024)

        # Backdate all items by 3 hours: alive PID must STILL survive!
        old_ts = time.time() - 3 * 3600
        for p in (alive_pjt, dead_pjt, num_dir, stray_tmp):
            os.utime(p, (old_ts, old_ts))

        res = worker.cleanup_temp(aggressive=False)
        self.assertTrue(alive_pjt.exists(), "alive PID .pjt must never be deleted")
        self.assertFalse(dead_pjt.exists(), "dead PID .pjt should be removed")
        self.assertFalse(num_dir.exists(), "stale numeric scratch dir should be removed when idle")
        self.assertFalse(stray_tmp.exists(), "stale .TMP file should be removed when idle")
        self.assertGreaterEqual(res["removed"], 3)
        worker.close()

    def test_unacked_ttl_and_record_pruning(self):
        worker = self._make_worker(unacked_ttl_hours=0.0001, max_records=3)
        job_ids = []
        for idx in range(5):
            job = worker.submit({
                "action": "raw_script",
                "target_worker_id": "test-node",
                "idempotency_key": "k-ttl-%d" % idx,
                "payload": {"code": "print(%d)\n" % idx, "timeout_seconds": 15},
            })
            done = self._wait_terminal(worker, job["job_id"])
            self.assertEqual(done["status"], "completed")
            job_ids.append(job["job_id"])

        # Wait past 0.0001 hours (~0.36s) without calling acknowledge().
        time.sleep(0.5)
        cleaned = worker.sweep(lambda _s: False, limit=16)
        self.assertEqual(cleaned, 5)
        for jid in job_ids:
            self.assertFalse((worker.jobs_dir / jid).exists())

        pruned = worker._prune_records()
        self.assertEqual(pruned, 2)
        remaining = list(worker.records_dir.glob("*.json"))
        self.assertEqual(len(remaining), 3)
        worker.close()

    def test_rotating_pipe_writer(self):
        log_path = self.root / "worker.stderr.log"
        writer = _RotatingPipeWriter(log_path, max_bytes=65536, backups=2)
        chunk = b"A" * 16384
        for _ in range(12):
            writer.write(chunk)
        writer.close()
        self.assertTrue(log_path.exists())
        self.assertTrue((self.root / "worker.stderr.log.1").exists())
        self.assertTrue((self.root / "worker.stderr.log.2").exists())
        self.assertFalse((self.root / "worker.stderr.log.3").exists())
        self.assertLessEqual(log_path.stat().st_size, 65536)


class WorkerV110HttpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="hfss-worker-http-v110-")
        self.root = Path(self.tmp.name)
        self.token = "t" * 32
        self.config = ServiceConfig(
            worker_id="http-node",
            root=self.root / "worker",
            temp_dir=self.root / "aedt_temp",
            token=self.token,
            host="127.0.0.1",
            port=0,
            max_concurrent_jobs=1,
            min_free_gb=20.0,
            warn_free_gb=50.0,
            emergency_free_gb=5.0,
        )
        self.server = WorkerServer(self.config, log=lambda _msg: None)
        self.server.worker._disk_usage_fn = _fake_disk(120.0)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        self.client = WorkerClient("http://127.0.0.1:%d" % self.port, "http-node", self.token, timeout=5, retries=1)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)
        self.tmp.cleanup()

    def test_http_health_busy_503_and_disk_507(self):
        health = self.client.health()
        self.assertEqual(health["protocol"], PROTOCOL)
        self.assertEqual(health["worker_id"], "http-node")
        self.assertEqual(health["version"], package_version())
        self.assertEqual(health["status"], "ok")
        self.assertTrue(health["accepting_jobs"])

        # Trigger busy -> HTTP 503 + worker_busy
        gate = self.root / "http_release.flag"
        code = (
            "import time\nfrom pathlib import Path\n"
            "deadline = time.time() + 10\n"
            "while not Path(%r).exists() and time.time() < deadline:\n"
            "    time.sleep(0.05)\n"
        ) % str(gate)
        j1 = self.client.submit({
            "action": "raw_script",
            "target_worker_id": "http-node",
            "idempotency_key": "http-busy-1",
            "payload": {"code": code, "timeout_seconds": 30},
        })
        try:
            with self.assertRaises(WorkerError) as ctx:
                self.client.submit({
                    "action": "raw_script",
                    "target_worker_id": "http-node",
                    "idempotency_key": "http-busy-2",
                    "payload": {"code": "print(1)\n", "timeout_seconds": 15},
                })
            self.assertEqual(ctx.exception.status, http.client.SERVICE_UNAVAILABLE)
            self.assertIn("worker_busy", str(ctx.exception))
        finally:
            gate.write_text("ok", encoding="utf-8")

        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if self.client.job(j1["job_id"])["status"] in ("completed", "failed", "cancelled"):
                break
            time.sleep(0.05)
        self.client.acknowledge(j1["job_id"])

        # Trigger low disk -> HTTP 507 + disk_low
        self.server.worker._disk_usage_fn = _fake_disk(4.0)
        with self.assertRaises(WorkerError) as ctx:
            self.client.submit({
                "action": "raw_script",
                "target_worker_id": "http-node",
                "idempotency_key": "http-disk-507",
                "payload": {"code": "print(1)\n", "timeout_seconds": 15},
            })
        self.assertEqual(ctx.exception.status, http.client.INSUFFICIENT_STORAGE)
        self.assertIn("disk_full", str(ctx.exception))

        # Manual cleanup endpoint must return health telemetry
        cleaned = self.client.cleanup(aggressive=True)
        self.assertIn("health", cleaned)
        self.assertEqual(cleaned["health"]["status"], "disk_low")


if __name__ == "__main__":
    unittest.main(verbosity=2)
