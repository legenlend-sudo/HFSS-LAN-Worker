# -*- coding: utf-8 -*-
"""Shared HFSS worker execution core, independent of the bridge.

This worker owns execution, recovery, artifacts and their complete removal.
It has no bridge or network dependency. Local and HTTP adapters invoke this
same implementation. Jobs run with the same
``HFSS_WORKER_*`` contract as a remote worker; the producer wrapper writes
``result_status.json`` and the existing collector delivers it unchanged.

The executor is deliberately file-backed so the scheduler and the collector
(separate processes) can share job state, and so a scheduler restart can still
observe a running child by PID and reconcile it from ``outputs`` when it exits.
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import math
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import storage as store

LOCAL_WORKER = "local"
LOCAL_JOB_PREFIX = "local-"
LOCAL_STOP_PREFIX = "local-stop-"
TERMINAL = {"completed", "failed", "cancelled"}
STILL_ACTIVE = 259
_SAFE_SUFFIX = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*$")
_AEDT_PJT_RE = re.compile(r"^hfss_.*_(\d+)\.pjt$", re.IGNORECASE)
_AEDT_NUMERIC_RE = re.compile(r"^[0-9A-F]{8,}\d+$", re.IGNORECASE)
_GB = 1024 ** 3
_MB = 1024 ** 2


class WorkerBusyError(RuntimeError):
    """Raised when the worker has reached its configured concurrency limit."""

    def __init__(self, active_jobs, max_concurrent_jobs, active_job_ids=()):
        self.active_jobs = int(active_jobs)
        self.max_concurrent_jobs = int(max_concurrent_jobs)
        self.active_job_ids = list(active_job_ids)
        super().__init__(
            "worker concurrency limit reached (%d/%d active)"
            % (self.active_jobs, self.max_concurrent_jobs)
        )


class DiskSpaceError(RuntimeError):
    """Raised when disk free space is below the worker acceptance threshold."""

    def __init__(self, code, path, free_bytes, required_bytes):
        self.code = code
        self.path = str(path)
        self.free_bytes = int(free_bytes)
        self.required_bytes = int(required_bytes)
        super().__init__(
            "insufficient disk space on %s: %.2f GB free, %.2f GB required (%s)"
            % (self.path, self.free_bytes / _GB, self.required_bytes / _GB, self.code)
        )


def _handle_remove_readonly(func, path, _exc):
    try:
        os.chmod(path, stat.S_IWRITE)
    except OSError:
        pass
    func(path)


def _rmtree_robust(path, *, retries=4):
    path = Path(path)
    if not path.exists():
        return
    last_error = None
    for attempt in range(max(1, int(retries))):
        try:
            if sys.version_info >= (3, 12):
                shutil.rmtree(path, onexc=_handle_remove_readonly)
            else:
                shutil.rmtree(path, onerror=_handle_remove_readonly)
            return
        except FileNotFoundError:
            return
        except OSError as error:
            last_error = error
            if attempt + 1 < retries and (
                isinstance(error, PermissionError)
                or getattr(error, "winerror", None) in (5, 32, 33, 145)
            ):
                time.sleep(0.1 * (attempt + 1))
                continue
            raise
    if last_error:
        raise last_error


def _dir_size_bytes(path, *, max_entries=50000):
    root = Path(path)
    if not root.exists():
        return 0
    total = 0
    seen = 0
    stack = [root]
    while stack and seen < max_entries:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    seen += 1
                    if seen > max_entries:
                        break
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def _disk_usage_for(path, usage_fn=shutil.disk_usage):
    target = Path(path)
    probe = target
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    usage = usage_fn(probe)
    total = int(usage.total)
    free = int(usage.free)
    used_pct = round(100.0 * (total - free) / total, 1) if total > 0 else 0.0
    return {
        "path": str(target),
        "drive": target.anchor or str(probe),
        "free_bytes": free,
        "total_bytes": total,
        "free_gb": round(free / _GB, 2),
        "total_gb": round(total / _GB, 2),
        "used_percent": used_pct,
    }


def _parse_iso_ts(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return None


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _sha256(path):
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            hasher.update(block)
    return hasher.hexdigest()


def _pid_alive(pid):
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        kernel32.GetExitCodeProcess.restype = ctypes.c_int
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel32.OpenProcess(0x1000, 0, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _kill_tree(pid):
    if not pid:
        return []
    if os.name == "nt":
        try:
            result = subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)],
                                    capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as error:
            return [str(error)]
        if result.returncode == 0:
            return []
        return [(result.stderr or result.stdout or "").strip()[:400] or "taskkill failed"]
    try:
        os.killpg(os.getpgid(int(pid)), signal.SIGKILL)
    except ProcessLookupError:
        return []
    except OSError as error:
        try:
            os.kill(int(pid), signal.SIGKILL)
        except OSError:
            return [str(error)]
    return []


def _pid_identity(pid):
    """Process creation identity, so a recovered PID cannot target a new process."""
    if not pid:
        return None
    if os.name == "nt":
        kernel = ctypes.windll.kernel32
        kernel.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel.OpenProcess.restype = ctypes.c_void_p
        kernel.GetProcessTimes.argtypes = [ctypes.c_void_p, *([ctypes.POINTER(ctypes.c_uint64)] * 4)]
        kernel.GetProcessTimes.restype = ctypes.c_int
        kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel.OpenProcess(0x1000, 0, int(pid))
        if not handle:
            return None
        try:
            times = [ctypes.c_uint64() for _ in range(4)]
            if kernel.GetProcessTimes(handle, *(ctypes.byref(value) for value in times)):
                return str(times[0].value)
        finally:
            kernel.CloseHandle(handle)
        return None
    try:
        # Linux field 22, following the parenthesized process name.
        fields = Path('/proc/%d/stat' % pid).read_text().rsplit(')', 1)[1].split()
        return fields[19]
    except (OSError, IndexError, ValueError):
        return None


def _process_matches(status):
    expected = status.get("pid_identity")
    if expected is None:
        return True  # legacy local state remains readable
    actual = _pid_identity(status.get("pid"))
    return actual == expected if actual is not None else None


def _status_alive(status):
    return bool(_pid_alive(status.get("pid")) and _process_matches(status) is not False)


def _kill_status(status):
    if not _status_alive(status):
        return []
    if _process_matches(status) is None:
        return ["cannot confirm process creation identity; termination deferred"]
    return _kill_tree(status.get("pid"))


class Worker:
    """Machine-local worker with its own independent artifact lifecycle."""

    def __init__(self, root, *, worker_id="local", job_prefix=None, python=None, env=None, log=print,
                 max_concurrent_jobs=1, temp_dir=None, min_free_gb=20.0, warn_free_gb=50.0,
                 emergency_free_gb=5.0, unacked_ttl_hours=48.0, max_records=2000,
                 temp_cleanup_age_minutes=60.0, disk_usage_fn=None):
        if not isinstance(worker_id, str) or not _SAFE_SUFFIX.fullmatch(worker_id):
            raise ValueError("invalid worker_id")
        if isinstance(max_concurrent_jobs, bool) or not isinstance(max_concurrent_jobs, int) or max_concurrent_jobs < 1:
            raise ValueError("max_concurrent_jobs must be a positive integer")
        for label, value in (
            ("min_free_gb", min_free_gb),
            ("warn_free_gb", warn_free_gb),
            ("emergency_free_gb", emergency_free_gb),
            ("unacked_ttl_hours", unacked_ttl_hours),
            ("temp_cleanup_age_minutes", temp_cleanup_age_minutes),
        ):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                raise ValueError("%s must be a non-negative finite number" % label)
        if isinstance(max_records, bool) or not isinstance(max_records, int) or max_records < 0:
            raise ValueError("max_records must be a non-negative integer")
        self.worker_id = worker_id
        self.job_prefix = job_prefix or ("local-" if worker_id == "local" else "direct-")
        if not _SAFE_SUFFIX.fullmatch(self.job_prefix) or not self.job_prefix.endswith("-"):
            raise ValueError("invalid job prefix")
        self.stop_prefix = self.job_prefix + "stop-"
        self.env = dict(env or {})
        if any(not isinstance(k, str) or not isinstance(v, str) for k, v in self.env.items()):
            raise ValueError("worker env must contain strings")
        self.root = Path(root).resolve()
        self.temp_dir = Path(temp_dir).resolve() if temp_dir else (self.root.parent / "aedt_temp").resolve()
        self.max_concurrent_jobs = int(max_concurrent_jobs)
        self.min_free_gb = float(min_free_gb)
        self.warn_free_gb = max(float(warn_free_gb), self.min_free_gb)
        self.emergency_free_gb = min(float(emergency_free_gb), self.min_free_gb)
        self.unacked_ttl_hours = float(unacked_ttl_hours)
        self.max_records = int(max_records)
        self.temp_cleanup_age_minutes = float(temp_cleanup_age_minutes)
        self._disk_usage_fn = disk_usage_fn or shutil.disk_usage
        self.jobs_dir = self.root / "jobs"
        self.stops_dir = self.root / "stops"
        self.records_dir = self.root / "records"
        self.released_dir = self.root / "released"
        self.index_path = self.root / "index.json"
        self.python = python or sys.executable
        self.log = log
        self._lock = threading.RLock()
        self._stop_lock = threading.Lock()
        self._procs = {}
        self._cleaner = None
        self._cleanup_lock = threading.Lock()
        self._sweep_lock = threading.Lock()
        self._candidates = None
        self._recover_candidates = None
        self._last_temp_cleanup = 0.0
        self._last_size_scan = 0.0
        self._last_record_prune = 0.0
        self._temp_stats = {
            "last_cleanup_at": None,
            "removed_total": 0,
            "freed_bytes_total": 0,
        }
        self._storage_cache = {
            "jobs_dir_bytes": 0,
            "temp_dir_bytes": 0,
            "updated_at": None,
        }
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.stops_dir.mkdir(parents=True, exist_ok=True)
        self.records_dir.mkdir(parents=True, exist_ok=True)
        self.released_dir.mkdir(parents=True, exist_ok=True)
        self.temp_dir.mkdir(parents=True, exist_ok=True)
        identity_path = self.root / "identity.json"
        identity = {"worker_id": self.worker_id, "job_prefix": self.job_prefix}
        previous = store.read_json(identity_path, None)
        if previous is not None and previous != identity:
            raise ValueError("worker root belongs to a different worker identity")
        if previous is None:
            store.write_json(identity_path, identity)

    # ------------------------------------------------------------------ paths
    def _job_dir(self, job_id):
        if not isinstance(job_id, str) or not job_id.startswith(self.job_prefix):
            raise ValueError("not a local job: %r" % (job_id,))
        if job_id.startswith(self.stop_prefix):
            raise ValueError("not a local script job: %r" % (job_id,))
        suffix = job_id[len(self.job_prefix):]
        if not _SAFE_SUFFIX.fullmatch(suffix or ""):
            raise ValueError("unsafe local job id: %r" % (job_id,))
        return self.jobs_dir / job_id

    def _stop_path(self, job_id):
        if not isinstance(job_id, str) or not job_id.startswith(self.stop_prefix):
            raise ValueError("not a local stop job: %r" % (job_id,))
        suffix = job_id[len(self.stop_prefix):]
        if not _SAFE_SUFFIX.fullmatch(suffix or ""):
            raise ValueError("unsafe local stop id: %r" % (job_id,))
        return self.stops_dir / (job_id + ".json")

    def _load_index(self):
        value = store.read_json(self.index_path, {})
        if not isinstance(value, dict):
            raise store.StoreError("worker index must be an object")
        value.setdefault("keys", {})
        value.setdefault("jobs", {})
        if not isinstance(value["keys"], dict) or not isinstance(value["jobs"], dict):
            raise store.StoreError("invalid worker index")
        return value

    def _save_index(self, value):
        store.write_json(self.index_path, value)

    def _index_get(self, key):
        if not isinstance(key, str) or not key:
            return None
        return self._load_index().get("keys", {}).get(key)

    def _index_add(self, key, job_id, action=None):
        with self._lock:
            index = self._load_index()
            if isinstance(key, str) and key:
                index["keys"][key] = job_id
            index["jobs"][job_id] = {"created_at": _now(), "key": key if isinstance(key, str) else None}
            if action is not None:
                index["jobs"][job_id]["request_sha256"] = self._request_hash(action)
            self._save_index(index)

    @staticmethod
    def _request_hash(action):
        return hashlib.sha256(json.dumps(action, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()

    def _existing(self, action):
        key = action.get("idempotency_key")
        index = self._load_index()
        job_id = index["keys"].get(key) if isinstance(key, str) and key else None
        if job_id:
            fingerprint = index["jobs"].get(job_id, {}).get("request_sha256")
            if fingerprint and fingerprint != self._request_hash(action):
                raise ValueError("idempotency_key already belongs to another request")
            return self.job(job_id)
        return None

    def _read_status(self, job_id):
        try:
            self._job_dir(job_id)  # validate before looking up the compact record
            value = store.read_json(self.records_dir / (job_id + ".json"), None)
            if value is None:
                value = store.read_json(self._job_dir(job_id) / "status.json", None)
        except (store.StoreError, ValueError):
            return None
        return value if isinstance(value, dict) else None

    def _write_status(self, job_id, status):
        if (self.records_dir / (job_id + ".json")).exists():
            return  # a retired job must never recreate its work directory
        path = self._job_dir(job_id) / "status.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        status.setdefault("job_id", job_id)
        store.write_json(path, status)

    # ------------------------------------------------------- worker lifecycle
    def acknowledge(self, job_id):
        """Durably release artifacts after the consumer has committed delivery."""
        if job_id.startswith(self.stop_prefix):
            self._stop_path(job_id)
        else:
            self._job_dir(job_id)
        work_path = self._stop_path(job_id) if job_id.startswith(self.stop_prefix) else self._job_dir(job_id)
        if not work_path.exists() and (self.records_dir / (job_id + ".json")).is_file():
            return  # repeated acknowledgement must not accumulate empty markers
        marker = self.released_dir / (job_id + ".json")
        self._plain_owned(marker, self.released_dir)
        store.write_json(marker, {"job_id": job_id})

    def maintain(self, policy_factory, *, wait=False):
        """Run a bounded batch on a worker thread, never on the bridge lock path.

        The consumer supplies a recovery policy; the worker knows nothing about
        its journals. A failed deletion remains acknowledged and is retried.
        """
        with self._cleanup_lock:
            if self._cleaner is None or not self._cleaner.is_alive():
                self._cleaner = threading.Thread(
                    target=self._maintain, args=(policy_factory,),
                    name="local-artifact-cleaner", daemon=True)
                self._cleaner.start()
            cleaner = self._cleaner
        if wait:
            cleaner.join()

    def _disk_level(self, free_gb):
        if self.emergency_free_gb > 0 and free_gb < self.emergency_free_gb:
            return "emergency"
        if self.min_free_gb > 0 and free_gb < self.min_free_gb:
            return "critical"
        if self.warn_free_gb > 0 and free_gb < self.warn_free_gb:
            return "warn"
        return "ok"

    def disk_status(self):
        root_info = _disk_usage_for(self.root, self._disk_usage_fn)
        root_info["level"] = self._disk_level(root_info["free_gb"])
        if self.temp_dir.anchor.lower() == self.root.anchor.lower() and self.temp_dir.anchor:
            temp_info = dict(root_info, path=str(self.temp_dir))
        else:
            temp_info = _disk_usage_for(self.temp_dir, self._disk_usage_fn)
            temp_info["level"] = self._disk_level(temp_info["free_gb"])
        return {
            "worker_root": root_info,
            "aedt_temp": temp_info,
            "thresholds_gb": {
                "warn": self.warn_free_gb,
                "min_accept": self.min_free_gb,
                "emergency": self.emergency_free_gb,
            },
        }

    def _active_job_ids(self):
        with self._lock:
            active = set(self._procs.keys())
            try:
                entries = list(os.scandir(self.jobs_dir))
            except OSError:
                entries = []
            for entry in entries:
                job_id = entry.name
                if job_id in active:
                    continue
                status = self._read_status(job_id)
                if not status or status.get("status") in TERMINAL:
                    continue
                status = self._reconcile(job_id, status)
                if status and status.get("status") not in TERMINAL:
                    active.add(job_id)
            return sorted(active)

    def _check_disk_space(self):
        if self.min_free_gb <= 0:
            return None
        required = int(self.min_free_gb * _GB)
        report = self.disk_status()
        worst = min(
            (report["worker_root"], report["aedt_temp"]),
            key=lambda item: item["free_bytes"],
        )
        if worst["free_bytes"] >= required:
            return None
        return worst, required

    def _ensure_disk_space_for_submit(self, *, allow_reclaim=True):
        deficit = self._check_disk_space()
        if deficit is None:
            return
        worst, required = deficit
        if allow_reclaim:
            # Run reclamation outside self._lock to preserve strict lock order (_sweep_lock -> _lock).
            try:
                self.cleanup_temp(aggressive=True)
                emergency = worst["level"] == "emergency"
                self.sweep(lambda _status: False, limit=32, emergency=emergency)
            except Exception as error:
                self.log("[worker] pre-submit reclamation deferred: %s" % error)
            deficit = self._check_disk_space()
            if deficit is None:
                return
            worst, required = deficit
        code = "disk_full" if worst["level"] == "emergency" else "disk_low"
        raise DiskSpaceError(code, worst["path"], worst["free_bytes"], required)

    def cleanup_temp(self, *, aggressive=False):
        """Remove dead AEDT temp directories and finished per-job temp folders."""
        if not self.temp_dir.exists() or self.temp_dir.is_symlink():
            return {"removed": 0, "freed_bytes": 0}
        now = time.time()
        active = set(self._active_job_ids())
        removed = 0
        freed = 0
        try:
            entries = list(os.scandir(self.temp_dir))
        except OSError:
            return {"removed": 0, "freed_bytes": 0}
        for entry in entries:
            path = Path(entry.path)
            name = entry.name
            try:
                if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
                    continue
                if path.resolve().parent != self.temp_dir:
                    continue
                st = entry.stat(follow_symlinks=False)
                age_sec = max(0.0, now - st.st_mtime)
                should_delete = False
                if entry.is_dir(follow_symlinks=False) and name.startswith("job_"):
                    jid = name[4:]
                    if jid not in active:
                        status = self._read_status(jid)
                        if status is None or (status.get("status") in TERMINAL and not _status_alive(status)):
                            should_delete = True
                elif entry.is_dir(follow_symlinks=False) and _AEDT_PJT_RE.match(name):
                    pid = int(_AEDT_PJT_RE.match(name).group(1))
                    if not _pid_alive(pid) and (aggressive or age_sec >= 30.0):
                        should_delete = True
                elif entry.is_dir(follow_symlinks=False) and _AEDT_NUMERIC_RE.match(name):
                    if not active and (aggressive or age_sec >= 300.0):
                        should_delete = True
                    elif aggressive and age_sec >= self.temp_cleanup_age_minutes * 60.0:
                        should_delete = True
                elif entry.is_file(follow_symlinks=False) and path.suffix.lower() in (".cfg", ".tmp"):
                    if not active and (aggressive or age_sec >= 300.0):
                        should_delete = True
                    elif age_sec >= self.temp_cleanup_age_minutes * 60.0:
                        should_delete = True
                elif entry.is_dir(follow_symlinks=False) and name in ("Maxwell", "TwBError"):
                    if not active and (aggressive or age_sec >= 300.0):
                        if not any(path.rglob("*")):
                            should_delete = True
                if not should_delete:
                    continue
                size = _dir_size_bytes(path) if entry.is_dir(follow_symlinks=False) else st.st_size
                if entry.is_dir(follow_symlinks=False):
                    _rmtree_robust(path)
                else:
                    path.unlink(missing_ok=True)
                removed += 1
                freed += size
            except OSError as error:
                self.log("[worker] temp cleanup retry %s: %s" % (name, error))
        self._last_temp_cleanup = time.monotonic()
        self._temp_stats["last_cleanup_at"] = _now()
        self._temp_stats["removed_total"] += removed
        self._temp_stats["freed_bytes_total"] += freed
        if removed:
            self.log("[worker] cleaned %d AEDT/job temp item(s), freed %.1f MB"
                     % (removed, freed / _MB))
        return {"removed": removed, "freed_bytes": freed}

    def _prune_records(self, *, max_delete=64):
        if self.max_records <= 0:
            return 0
        try:
            files = [entry for entry in os.scandir(self.records_dir)
                     if entry.name.endswith(".json") and entry.is_file(follow_symlinks=False)]
        except OSError:
            return 0
        excess = len(files) - self.max_records
        if excess <= 0:
            return 0
        files.sort(key=lambda item: item.stat(follow_symlinks=False).st_mtime)
        victims = files[:min(excess, max_delete)]
        pruned_ids = set()
        for entry in victims:
            job_id = entry.name[:-5]
            try:
                Path(entry.path).unlink(missing_ok=True)
                pruned_ids.add(job_id)
            except OSError:
                continue
        if pruned_ids:
            with self._lock:
                index = self._load_index()
                jobs_map = index.get("jobs", {})
                keys_map = index.get("keys", {})
                for job_id in pruned_ids:
                    meta = jobs_map.pop(job_id, None)
                    key = meta.get("key") if isinstance(meta, dict) else None
                    if key and keys_map.get(key) == job_id:
                        keys_map.pop(key, None)
                self._save_index(index)
            self.log("[worker] pruned %d old retired record(s)" % len(pruned_ids))
        return len(pruned_ids)

    def _refresh_storage_cache(self):
        self._storage_cache = {
            "jobs_dir_bytes": _dir_size_bytes(self.jobs_dir),
            "temp_dir_bytes": _dir_size_bytes(self.temp_dir),
            "updated_at": _now(),
        }
        self._last_size_scan = time.monotonic()

    def health_snapshot(self, *, version=None):
        active = self._active_job_ids()
        disk = self.disk_status()
        jobs_count = 0
        unacked_terminal = 0
        try:
            for entry in os.scandir(self.jobs_dir):
                jobs_count += 1
                status = self._read_status(entry.name)
                if status and status.get("status") in TERMINAL:
                    unacked_terminal += 1
        except OSError:
            pass
        records_count = 0
        try:
            records_count = sum(1 for entry in os.scandir(self.records_dir) if entry.name.endswith(".json"))
        except OSError:
            pass
        warnings = []
        worst_level = "ok"
        order = {"ok": 0, "warn": 1, "critical": 2, "emergency": 3}
        for label in ("worker_root", "aedt_temp"):
            info = disk[label]
            level = info["level"]
            if order[level] > order[worst_level]:
                worst_level = level
            if level != "ok":
                warnings.append("disk_%s:%s=%.2fGB" % (level, info["drive"], info["free_gb"]))
        if unacked_terminal >= 5:
            warnings.append("unacked_terminal_backlog:%d" % unacked_terminal)
        disk_ok = worst_level in ("ok", "warn")
        available_slots = max(0, self.max_concurrent_jobs - len(active))
        accepting = bool(disk_ok and available_slots > 0)
        if worst_level in ("critical", "emergency"):
            overall = "disk_low"
        elif available_slots == 0:
            overall = "busy"
        elif warnings:
            overall = "warn"
        else:
            overall = "ok"
        return {
            "worker_id": self.worker_id,
            "version": version or "unknown",
            "status": overall,
            "accepting_jobs": accepting,
            "capacity": {
                "active_jobs": len(active),
                "max_concurrent_jobs": self.max_concurrent_jobs,
                "available_slots": available_slots,
            },
            "disk": disk,
            "storage": {
                "jobs_dir_count": jobs_count,
                "unacked_terminal_jobs": unacked_terminal,
                "jobs_dir_mb": round(self._storage_cache["jobs_dir_bytes"] / _MB, 2),
                "temp_dir_mb": round(self._storage_cache["temp_dir_bytes"] / _MB, 2),
                "records_count": records_count,
                "unacked_ttl_hours": self.unacked_ttl_hours,
                "last_temp_cleanup_at": self._temp_stats["last_cleanup_at"],
                "total_temp_removed": self._temp_stats["removed_total"],
                "total_temp_freed_mb": round(self._temp_stats["freed_bytes_total"] / _MB, 2),
            },
            "warnings": warnings,
        }

    def _maintain(self, policy_factory):
        try:
            # This lock belongs only to local cleaners, never to the bridge.
            with store.FileLock(self.root / ".cleanup.lock"):
                disk = self.disk_status()
                emergency = any(disk[k]["level"] == "emergency" for k in ("worker_root", "aedt_temp"))
                self.sweep(policy_factory(), emergency=emergency)
                now = time.monotonic()
                if emergency or (now - self._last_temp_cleanup) >= 30.0:
                    self.cleanup_temp(aggressive=emergency)
                if (now - self._last_record_prune) >= 60.0:
                    self._prune_records()
                    self._last_record_prune = now
                if emergency or (now - self._last_size_scan) >= 15.0:
                    self._refresh_storage_cache()
        except Exception as error:
            self.log("[worker] cleanup deferred: %s" % error)

    def close(self):
        """Close maintenance resources without cancelling persisted executions."""
        cleaner = self._cleaner
        if cleaner:
            cleaner.join(5)
        for name in ("_candidates", "_recover_candidates"):
            iterator = getattr(self, name)
            if iterator:
                iterator.close()
                setattr(self, name, None)

    def _cleanup_candidates(self):
        # Enumerate immediate entries only; never pre-scan results or inbox.
        with os.scandir(self.jobs_dir) as entries:
            for entry in entries:
                yield entry.name, False
        with os.scandir(self.stops_dir) as entries:
            for entry in entries:
                if entry.name.endswith(".json"):
                    yield entry.name[:-5], True

    def _plain_owned(self, path, parent):
        expected = self.root / parent.name / path.name
        if (parent.resolve() != self.root / parent.name or path.is_symlink()
                or (hasattr(path, "is_junction") and path.is_junction())
                or path.resolve() != expected):
            raise ValueError("refusing cleanup outside local worker: %s" % path)
        return path

    def _read_stop(self, job_id):
        path = self._stop_path(job_id)
        value = store.read_json(self.records_dir / (job_id + ".json"), None)
        return value if value is not None else store.read_json(path, None)

    def sweep(self, can_release, *, limit=16, emergency=False):
        """Bounded recovery/deletion batch; all recursive work stays here."""
        with self._sweep_lock:
            return self._sweep_locked(can_release, limit=limit, emergency=emergency)

    def _sweep_locked(self, can_release, *, limit=16, emergency=False):
        if self._candidates is None:
            self._candidates = self._cleanup_candidates()
        removed = 0
        now = time.time()
        for _ in range(limit):
            try:
                job_id, is_stop = next(self._candidates)
            except StopIteration:
                self._candidates = None
                break
            try:
                path = self._stop_path(job_id) if is_stop else self._job_dir(job_id)
                self._plain_owned(path, self.stops_dir if is_stop else self.jobs_dir)
                status = self._read_stop(job_id) if is_stop else self._read_status(job_id)
                if not status or status.get("status") not in TERMINAL:
                    continue
                released = self.released_dir / (job_id + ".json")
                target = self._read_status(status.get("target_job_id")) if is_stop else None
                retired_target = target and target.get("released_at")
                expired_unacked = False
                if not released.exists() and not retired_target and not can_release(status):
                    finished_ts = _parse_iso_ts(status.get("finished_at"))
                    if finished_ts is not None:
                        age_hours = max(0.0, (now - finished_ts) / 3600.0)
                        if self.unacked_ttl_hours > 0 and age_hours >= self.unacked_ttl_hours:
                            expired_unacked = True
                        elif emergency and age_hours >= (10.0 / 60.0):
                            expired_unacked = True
                    if not expired_unacked:
                        continue
                process_status = (target or {}) if is_stop else status
                if _status_alive(process_status):
                    continue
                with self._lock:
                    proc = self._procs.get(job_id)
                    if proc is not None:
                        continue  # runner may still have logs open
                self.acknowledge(job_id)
                # Keep only a small idempotency/terminal record, never code,
                # request payloads, logs, outputs or solver files.
                compact = {k: status[k] for k in (
                    "job_id", "idempotency_key", "status", "started_at", "finished_at",
                    "error_message", "target_job_id", "native_status", "stop_requested") if k in status}
                compact["released_at"] = status.get("released_at") or _now()
                if expired_unacked:
                    compact["expired_unacked"] = True
                    self.log("[worker] retiring unacknowledged terminal job %s (ttl=%.1fh, emergency=%s)"
                             % (job_id, self.unacked_ttl_hours, emergency))
                record_path = self.records_dir / (job_id + ".json")
                self._plain_owned(record_path, self.records_dir)
                store.write_json(record_path, compact)
                if is_stop:
                    path.unlink(missing_ok=True)
                elif path.exists():
                    # Verified absolute immediate child of our jobs directory.
                    _rmtree_robust(path)
                released.unlink(missing_ok=True)
                removed += 1
            except (OSError, ValueError, store.StoreError) as error:
                self.log("[worker] cleanup retry %s: %s" % (job_id, error))
        if removed:
            self.log("[worker] cleaned %d consumed job directories/stop records" % removed)
        return removed

    # --------------------------------------------------------------- job shape
    def _job_dict(self, status):
        status.setdefault("job_id", "local-unknown")
        job_dir = self._job_dir(status["job_id"])
        return {
            "job_id": status["job_id"],
            "idempotency_key": status.get("idempotency_key"),
            "status": status.get("status") or "submitted",
            "assigned_worker_id": self.worker_id,
            "started_at": status.get("started_at"),
            "finished_at": status.get("finished_at"),
            "error_message": status.get("error_message"),
            "description": status.get("description"),
            "source_request": status.get("action"),
            "metrics": {"run_dir": str(job_dir), "local": self.worker_id == "local",
                        "artifacts_released": bool(status.get("released_at"))},
        }

    def _stop_job_dict(self, stop):
        return {
            "job_id": stop["job_id"],
            "status": stop.get("status") or "completed",
            "assigned_worker_id": self.worker_id,
            "started_at": stop.get("started_at"),
            "finished_at": stop.get("finished_at"),
            "error_message": stop.get("error_message"),
            "description": stop.get("description"),
        }

    def _reconcile(self, job_id, status):
        if not status or status.get("status") in TERMINAL:
            return status
        pid = status.get("pid")
        result_path = self._job_dir(job_id) / "outputs" / "result_status.json"
        if status.get("stop_requested"):
            if _status_alive(status):
                _kill_status(status)  # finish an interrupted stop after a service restart
            if not _status_alive(status):
                status.update(status="cancelled", finished_at=status.get("finished_at") or _now(),
                              error_message="stopped by run_stop")
                self._write_status(job_id, status)
            return status
        if _status_alive(status) and status.get("started_at"):
            started = datetime.fromisoformat(status["started_at"])
            if time.time() - started.timestamp() > status.get("timeout_seconds", 86400):
                warnings = _kill_status(status)
                status.update(status="failed", finished_at=_now(),
                              error_message="worker script exceeded timeout after recovery", warnings=warnings)
                self._write_status(job_id, status)
                return status
        if pid and job_id not in self._procs and not _status_alive(status):
            if result_path.is_file():
                status.update(status="completed", finished_at=status.get("finished_at") or _now(),
                              error_message=None)
            else:
                status.update(status="failed", finished_at=status.get("finished_at") or _now(),
                              error_message="local process exited without result_status.json")
            self._write_status(job_id, status)
        elif pid and status.get("status") == "queued":
            status.update(status="running", started_at=status.get("started_at") or _now())
            self._write_status(job_id, status)
        elif not pid and status.get("status") == "queued":
            submitted = status.get("submitted_at")
            if isinstance(submitted, (int, float)) and time.time() - submitted > 30:
                status.update(status="failed", finished_at=_now(),
                              error_message="local job did not start within 30 seconds")
                self._write_status(job_id, status)
        return status

    def recover(self, *, limit=16):
        """Reconcile a bounded set of persisted jobs, including recovered timeouts."""
        if self._recover_candidates is None:
            self._recover_candidates = (entry.name for entry in os.scandir(self.jobs_dir))
        for _ in range(limit):
            try:
                job_id = next(self._recover_candidates)
            except StopIteration:
                self._recover_candidates = None
                break
            try:
                self.job(job_id)
            except (OSError, ValueError, store.StoreError) as error:
                self.log("[worker] recovery deferred %s: %s" % (job_id, error))

    # ------------------------------------------------------------------ submit
    def submit(self, action):
        target = action.get("target_worker_id")
        if target != self.worker_id:
            raise ValueError("not a local action")
        name = str(action.get("action") or "")
        if name == "raw_script":
            return self._submit_script(action)
        if name == "run_stop":
            return self._submit_stop(action)
        raise ValueError("local slot only supports raw_script and run_stop, not %r" % name)

    def _submit_script(self, action):
        payload = action.get("payload")
        if not isinstance(payload, dict):
            raise ValueError("local raw_script payload must be an object")
        code = payload.get("code")
        if not isinstance(code, str) or not code.strip():
            raise ValueError("local raw_script requires payload.code")
        env = payload.get("env", {})
        if not isinstance(env, dict) or any(not isinstance(k, str) or not isinstance(v, str)
                                            for k, v in env.items()):
            raise ValueError("payload.env must be a mapping of strings")
        timeout = payload.get("timeout_seconds", 900)
        if isinstance(timeout, bool) or not isinstance(timeout, int) or not 1 <= timeout <= 86400:
            raise ValueError("local timeout_seconds must be 1..86400")
        key = action.get("idempotency_key")
        with self._lock:
            existing = self._existing(action)
            if existing:
                return existing
        try:
            compile(code, "raw_script.py", "exec")
        except (SyntaxError, ValueError) as error:
            raise ValueError("worker raw_script failed to compile: %s" % error) from error
        self._ensure_disk_space_for_submit(allow_reclaim=True)
        with self._lock:
            existing = self._existing(action)
            if existing:
                return existing
            self._ensure_disk_space_for_submit(allow_reclaim=False)
            active = self._active_job_ids()
            if len(active) >= self.max_concurrent_jobs:
                raise WorkerBusyError(len(active), self.max_concurrent_jobs, active)
            job_id = self.job_prefix + uuid.uuid4().hex
            job_dir = self._job_dir(job_id)
            (job_dir / "outputs").mkdir(parents=True, exist_ok=True)
            store.write_json(job_dir / "request.json", action)
            (job_dir / "raw_script.py").write_text(code, encoding="utf-8")
            status = {
                "job_id": job_id, "idempotency_key": key if isinstance(key, str) else None,
                "status": "queued", "submitted_at": time.time(), "started_at": None,
                "finished_at": None, "pid": None, "timeout_seconds": timeout,
                "error_message": None, "description": action.get("description"),
                "action": action, "stop_requested": False,
            }
            self._write_status(job_id, status)
            self._index_add(key, job_id, action)
        thread = threading.Thread(target=self._run_script,
                                  args=(job_id, action, timeout), daemon=True,
                                  name="local-" + job_id[6:14])
        thread.start()
        return self._job_dict(status)

    def _run_script(self, job_id, action, timeout):
        job_dir = self._job_dir(job_id)
        outputs = job_dir / "outputs"
        script = job_dir / "raw_script.py"
        job_temp = self.temp_dir / ("job_" + job_id)
        job_temp.mkdir(parents=True, exist_ok=True)
        payload = action.get("payload") if isinstance(action.get("payload"), dict) else {}
        env = dict(os.environ)
        env.update({str(key): str(value) for key, value in (payload.get("env") or {}).items()})
        env.update(self.env)
        env.update({
            "HFSS_WORKER_JOB_ID": job_id,
            "HFSS_WORKER_RUN_DIR": str(job_dir),
            "HFSS_WORKER_OUTPUT_DIR": str(outputs),
            "HFSS_WORKER_TEMP_DIR": str(job_temp),
            "HFSS_WORKER_MANIFEST": str(job_dir / "artifacts.json"),
            "TEMP": str(job_temp),
            "TMP": str(job_temp),
            "ANSYS_TEMP_DIR": str(job_temp),
            "PYTHONUNBUFFERED": "1",
            "PYTHONIOENCODING": "utf-8",
        })
        stdout_path = job_dir / "stdout.log"
        stderr_path = job_dir / "stderr.log"
        kwargs = {"stdin": subprocess.DEVNULL, "cwd": str(job_dir), "env": env}
        if os.name == "nt":
            kwargs["creationflags"] = 0x08000000 | 0x00000200  # NO_WINDOW | NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        process = None
        try:
            with stdout_path.open("wb") as stdout, stderr_path.open("wb") as stderr:
                # Publish the child PID under the same worker lock used by
                # stop requests. A cancelled queued job must never start later.
                with self._lock:
                    status = self._read_status(job_id) or {}
                    if status.get("stop_requested") or status.get("status") == "cancelled":
                        status.update(status="cancelled", finished_at=status.get("finished_at") or _now(),
                                      error_message="stopped before process start")
                        self._write_status(job_id, status)
                        return
                    process = subprocess.Popen([self.python, str(script)],
                                               stdout=stdout, stderr=stderr, **kwargs)
                    status.update(status="running", started_at=_now(), pid=process.pid,
                                  pid_identity=_pid_identity(process.pid),
                                  error_message=None, last_updated_at=_now())
                    self._write_status(job_id, status)
                    self._procs[job_id] = process
                try:
                    process.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    warnings = _kill_tree(process.pid)
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass
                    with self._lock:
                        status = self._read_status(job_id) or status
                        if not status.get("stop_requested"):
                            status.update(status="failed", finished_at=_now(),
                                          error_message="local script exceeded timeout_seconds=%d" % timeout,
                                          warnings=warnings, return_code=process.returncode)
                            self._write_status(job_id, status)
                else:
                    with self._lock:
                        status = self._read_status(job_id) or status
                        if status.get("stop_requested"):
                            status.update(status="cancelled", finished_at=_now(),
                                          error_message="stopped by run_stop",
                                          return_code=process.returncode)
                        else:
                            code = process.returncode
                            status.update(
                                status="completed" if code == 0 else "failed",
                                finished_at=_now(),
                                error_message=None if code == 0 else
                                "local script exited with return code %s" % code,
                                return_code=code)
                        self._write_status(job_id, status)
        except Exception as error:
            with self._lock:
                status = self._read_status(job_id) or {}
                prefix = "worker disk full during execution: " if store.is_disk_full(error) else "local process failed to start: "
                status.update(status="failed", finished_at=_now(),
                              error_message=prefix + str(error))
                try:
                    self._write_status(job_id, status)
                except OSError as write_error:
                    self.log("[worker] failed to record status for %s: %s" % (job_id, write_error))
        finally:
            with self._lock:
                self._procs.pop(job_id, None)
            try:
                _rmtree_robust(job_temp)
            except OSError as cleanup_error:
                self.log("[worker] deferred job temp cleanup %s: %s" % (job_id, cleanup_error))

    def _submit_stop(self, action):
        with self._stop_lock:
            existing = self._existing(action)
            if existing:
                return existing
            return self._execute_stop(action)

    def _execute_stop(self, action):
        payload = action.get("payload")
        target = payload.get("job_id") if isinstance(payload, dict) else None
        if not isinstance(target, str) or not target.startswith(self.job_prefix):
            raise ValueError("local run_stop requires a local job_id")
        status = self._read_status(target)
        if status is None:
            raise ValueError("local target job not found: %s" % target)
        warnings = []
        native = "completed"
        if status.get("status") not in TERMINAL:
            with self._lock:
                status = self._read_status(target) or status
                status["stop_requested"] = True
                self._write_status(target, status)
            pid = status.get("pid")
            if pid:
                warnings = _kill_status(status)
                deadline = time.time() + 5
                while time.time() < deadline and _status_alive(status):
                    time.sleep(.1)
            with self._lock:
                status = self._read_status(target) or status
                alive = _status_alive(status)
                if alive:
                    status.update(warnings=warnings, error_message="stop requested; process still alive")
                    self._write_status(target, status)
                    native = "stopping"
                elif status.get("status") not in TERMINAL:
                    status.update(status="cancelled", finished_at=_now(),
                                  error_message="stopped by run_stop", warnings=warnings)
                    self._write_status(target, status)
                    native = "stopped"
                else:
                    native = "stopped" if status.get("status") == "cancelled" else status.get("status")
        else:
            native = "stopped" if status.get("status") == "cancelled" else str(status.get("status"))
        stop_id = self.stop_prefix + uuid.uuid4().hex
        stop = {
            "job_id": stop_id,
            "idempotency_key": action.get("idempotency_key"),
            "status": "failed" if native == "stopping" else "completed",
            "assigned_worker_id": self.worker_id,
            "started_at": _now(),
            "finished_at": _now(),
            "target_job_id": target,
            "native_status": native,
            "stop_requested": native == "stopped",
            "warnings": warnings,
            "error_message": "process stop has not been confirmed" if native == "stopping" else None,
        }
        store.write_json(self._stop_path(stop_id), stop)
        self._index_add(action.get("idempotency_key"), stop_id, action)
        return self._stop_job_dict(stop)

    # ------------------------------------------------------------------- query
    def job(self, job_id):
        if isinstance(job_id, str) and job_id.startswith(self.stop_prefix):
            try:
                value = self._read_stop(job_id)
            except (store.StoreError, ValueError):
                value = None
            if not isinstance(value, dict):
                raise ValueError("local stop job not found: %s" % job_id)
            return self._stop_job_dict(value)
        if isinstance(job_id, str) and job_id.startswith(self.job_prefix):
            with self._lock:
                status = self._read_status(job_id)
                if status is None:
                    raise ValueError("local job not found: %s" % job_id)
                status = self._reconcile(job_id, status)
                return self._job_dict(status)
        raise ValueError("not a local job")

    def find_by_key(self, description, key):
        with self._lock:
            existing = self._index_get(key)
        if existing:
            return self.job(existing)
        return None

    def result(self, job_id):
        if isinstance(job_id, str) and job_id.startswith(self.stop_prefix):
            try:
                value = self._read_stop(job_id)
            except (store.StoreError, ValueError):
                value = None
            if not isinstance(value, dict):
                raise ValueError("local stop job not found: %s" % job_id)
            return {"result": {"job_id": value.get("target_job_id"),
                               "status": value.get("native_status") or "failed",
                               "stop_requested": bool(value.get("stop_requested"))}}
        if isinstance(job_id, str) and job_id.startswith(self.job_prefix):
            return {"result": self.job(job_id)}
        raise ValueError("not a local job")

    def cancel(self, job_id):
        if isinstance(job_id, str) and job_id.startswith(self.job_prefix):
            with self._lock:
                status = self._read_status(job_id)
                if status is None:
                    raise ValueError("local job not found: %s" % job_id)
                if status.get("status") not in TERMINAL:
                    status["stop_requested"] = True
                    self._write_status(job_id, status)
                    pid = status.get("pid")
                    if pid:
                        _kill_status(status)
                        deadline = time.time() + 5
                        while time.time() < deadline and _status_alive(status):
                            time.sleep(.1)
                    status = self._read_status(job_id) or status
                    if status.get("status") not in TERMINAL and not _status_alive(status):
                        status.update(status="cancelled", finished_at=_now(),
                                      error_message="cancelled by bridge")
                        self._write_status(job_id, status)
                return {"job": self._job_dict(status)}
        raise ValueError("not a local job")

    # --------------------------------------------------------------- artifacts
    def _artifact(self, job_id, path, *, rel, kind):
        return {
            "artifact_id": "artifact-" + hashlib.sha256(rel.encode("utf-8")).hexdigest()[:24],
            "artifact_type": kind,
            "metadata": {
                "file_name": path.name,
                "label": rel,
                "size_bytes": path.stat().st_size,
                "sha256": _sha256(path),
                "worker_local_path": str(path),
                "local": self.worker_id == "local",
            },
        }

    def _artifact_sources(self, job_id):
        job_dir = self._job_dir(job_id)
        self._plain_owned(job_dir, self.jobs_dir)
        outputs = job_dir / "outputs"
        if outputs.is_dir():
            for path in sorted(outputs.rglob("*")):
                if path.is_file():
                    yield path, path.relative_to(outputs).as_posix(), "output"
        for name, kind in (("stdout.log", "stdout"), ("stderr.log", "stderr"),
                           ("request.json", "request_snapshot"),
                           ("raw_script.py", "raw_script"), ("result.json", "result_json")):
            path = job_dir / name
            if path.is_file():
                yield path, name, kind

    def _checked_source(self, job_id, source):
        base = self._job_dir(job_id)
        self._plain_owned(base, self.jobs_dir)
        resolved = Path(source).resolve(strict=True)
        if base not in resolved.parents or not resolved.is_file():
            raise ValueError("artifact is outside its worker job directory")
        return resolved

    def artifact_path(self, job_id, artifact_id):
        """Resolve a server-issued ID without hashing every other artifact again."""
        for path, rel, kind in self._artifact_sources(job_id):
            identity = "artifact-" + hashlib.sha256(rel.encode("utf-8")).hexdigest()[:24]
            if identity == artifact_id:
                return self._checked_source(job_id, path)
        raise FileNotFoundError("artifact not found")

    def artifacts(self, job_id):
        if job_id.startswith(self.stop_prefix):
            return []
        return [self._artifact(job_id, self._checked_source(job_id, path), rel=rel, kind=kind)
                for path, rel, kind in self._artifact_sources(job_id)]

    def download(self, job_id, artifact, target, *, max_bytes=None):
        if not (isinstance(job_id, str) and job_id.startswith(self.job_prefix)):
            raise ValueError("not a local job")
        if job_id.startswith(self.stop_prefix):
            raise ValueError("local stop jobs have no artifacts")
        metadata = artifact.get("metadata") or {}
        source = Path(str(metadata.get("worker_local_path") or ""))
        base = self._job_dir(job_id).resolve()
        try:
            resolved = source.resolve(strict=True)
        except OSError as error:
            raise FileNotFoundError("local artifact missing: %s" % source) from error
        if base not in resolved.parents:
            raise ValueError("local artifact is outside its run dir: %s" % source)
        size = resolved.stat().st_size
        if max_bytes is not None and size > int(max_bytes):
            raise ValueError("local artifact exceeds download limit: %s" % resolved.name)
        target = Path(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_name(target.name + ".part")
        try:
            shutil.copyfile(resolved, temp)
            os.replace(temp, target)
        finally:
            try:
                temp.unlink()
            except FileNotFoundError:
                pass
        return size
