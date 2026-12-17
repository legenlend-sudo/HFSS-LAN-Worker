"""Authenticated direct-worker HTTP service, independent of the bridge."""
from dataclasses import dataclass, field
import hmac
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import sys
import threading
from urllib.parse import parse_qs, unquote, urlsplit

from . import PROTOCOL, package_version
from hfss_executor.core import DiskSpaceError, TERMINAL, Worker, WorkerBusyError
from hfss_executor.storage import DiskFullError, FileLock, StoreError, is_disk_full, read_json


@dataclass
class ServiceConfig:
    worker_id: str
    root: Path
    token: str = field(repr=False)
    host: str = "127.0.0.1"
    port: int = 8791
    python: str = sys.executable
    env: dict = field(default_factory=dict)
    cleanup_interval_seconds: float = 2.0
    max_request_bytes: int = 8 * 1024 * 1024
    max_concurrent_jobs: int = 1
    min_free_gb: float = 20.0
    warn_free_gb: float = 50.0
    emergency_free_gb: float = 5.0
    unacked_ttl_hours: float = 48.0
    max_records: int = 2000
    temp_dir: Path | None = None
    temp_cleanup_age_minutes: float = 60.0

    def __post_init__(self):
        self.root = Path(self.root).resolve()
        if self.temp_dir is not None:
            self.temp_dir = Path(self.temp_dir).resolve()
        if not isinstance(self.token, str) or len(self.token) < 24 or self.token != self.token.strip():
            raise ValueError("worker token must contain at least 24 characters")
        if not isinstance(self.host, str) or not self.host:
            raise ValueError("invalid worker host")
        if not isinstance(self.port, int) or not 0 <= self.port <= 65535:
            raise ValueError("invalid worker port")
        if not math.isfinite(self.cleanup_interval_seconds) or self.cleanup_interval_seconds <= 0:
            raise ValueError("cleanup interval must be positive")
        if self.max_request_bytes <= 0:
            raise ValueError("max_request_bytes must be positive")
        if isinstance(self.max_concurrent_jobs, bool) or not isinstance(self.max_concurrent_jobs, int) or self.max_concurrent_jobs < 1:
            raise ValueError("max_concurrent_jobs must be a positive integer")

    @classmethod
    def load(cls, path):
        path = Path(path).resolve()
        data = read_json(path, None)
        if not isinstance(data, dict):
            raise ValueError("worker configuration must be an object")
        token = data.pop("token", None)
        token_env = data.pop("token_env", None)
        token_file = data.pop("token_file", None)
        if sum(value is not None for value in (token, token_env, token_file)) != 1:
            raise ValueError("configure exactly one of token, token_env or token_file")
        if token_env is not None:
            token = os.environ.get(token_env, "")
        elif token_file is not None:
            token = (path.parent / token_file).read_text(encoding="utf-8-sig").strip()
        root = data.pop("root", "state")
        temp_dir = data.pop("temp_dir", None)
        if isinstance(temp_dir, str) and temp_dir.strip():
            raw_temp = Path(temp_dir)
            resolved_temp = raw_temp if raw_temp.is_absolute() else (path.parent / raw_temp)
        else:
            resolved_temp = None
        return cls(root=path.parent / root, temp_dir=resolved_temp, token=token, **data)


class ProtocolError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class WorkerServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, config, *, log=print):
        self.config, self.log = config, log
        self.version = package_version()
        self._stop = threading.Event()
        self._maintenance = None
        self._ownership = FileLock(config.root / ".service.lock")
        self._ownership.__enter__()
        try:
            self.worker = Worker(
                config.root,
                worker_id=config.worker_id,
                python=config.python,
                env=config.env,
                log=log,
                max_concurrent_jobs=config.max_concurrent_jobs,
                temp_dir=config.temp_dir,
                min_free_gb=config.min_free_gb,
                warn_free_gb=config.warn_free_gb,
                emergency_free_gb=config.emergency_free_gb,
                unacked_ttl_hours=config.unacked_ttl_hours,
                max_records=config.max_records,
                temp_cleanup_age_minutes=config.temp_cleanup_age_minutes,
            )
            super().__init__((config.host, config.port), WorkerHandler)
        except BaseException:
            self._ownership.__exit__(None, None, None)
            raise

    def start_maintenance(self):
        if self._maintenance is None:
            self._maintenance = threading.Thread(target=self._maintain, daemon=True,
                                                 name="worker-maintenance")
            self._maintenance.start()

    def _maintain(self):
        while not self._stop.is_set():
            try:
                self.worker.recover()
                # A standalone worker has no bridge journals. It retires only
                # jobs explicitly acknowledged by its consumer.
                self.worker.maintain(lambda: lambda status: False)
            except Exception as error:
                self.log("[worker] maintenance deferred: %s" % error)
            self._stop.wait(self.config.cleanup_interval_seconds)

    def server_close(self):
        self._stop.set()
        if self._maintenance:
            self._maintenance.join(5)
        self.worker.close()
        try:
            super().server_close()
        finally:
            self._ownership.__exit__(None, None, None)


class WorkerHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    server_version = "HFSSExecutor/1"

    def setup(self):
        super().setup()
        self.connection.settimeout(15)

    def log_message(self, *args):
        pass  # Never log authorization headers, tokens or submitted code.

    def do_GET(self):
        self._handle()

    def do_POST(self):
        self._handle()

    def _handle(self):
        try:
            self._authorize()
            response = self._dispatch()
            if response is not None:
                self._json(HTTPStatus.OK, response)
        except ProtocolError as error:
            self._json(error.status, {"error": str(error)})
        except WorkerBusyError as error:
            # Return 503 (not 429) so bridge_v2 scheduler retries cleanly instead of
            # classifying 4xx as a permanent input_rejected job failure.
            self._json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {
                    "error": str(error),
                    "code": "worker_busy",
                    "active_jobs": error.active_jobs,
                    "max_concurrent_jobs": error.max_concurrent_jobs,
                },
                headers={"Retry-After": "30"},
            )
        except DiskSpaceError as error:
            self._json(
                HTTPStatus.INSUFFICIENT_STORAGE,
                {
                    "error": str(error),
                    "code": error.code,
                    "path": error.path,
                    "free_gb": round(error.free_bytes / (1024 ** 3), 2),
                    "required_gb": round(error.required_bytes / (1024 ** 3), 2),
                },
            )
        except DiskFullError as error:
            self._json(
                HTTPStatus.INSUFFICIENT_STORAGE,
                {"error": str(error), "code": "disk_full"},
            )
        except FileNotFoundError:
            self._json(HTTPStatus.NOT_FOUND, {"error": "job or artifact not found"})
        except ValueError as error:
            status = HTTPStatus.NOT_FOUND if "not found" in str(error) else HTTPStatus.BAD_REQUEST
            if "idempotency_key already" in str(error):
                status = HTTPStatus.CONFLICT
            self._json(status, {"error": str(error)})
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass  # Accepted jobs remain indexed even when their response is lost.
        except (OSError, StoreError) as error:
            if is_disk_full(error):
                self._json(
                    HTTPStatus.INSUFFICIENT_STORAGE,
                    {"error": "worker storage disk is full: %s" % error, "code": "disk_full"},
                )
            else:
                self._json(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {"error": "worker storage temporarily unavailable", "code": "storage_unavailable"},
                )

    def _authorize(self):
        supplied = self.headers.get("Authorization", "")
        expected = "Bearer " + self.server.config.token
        if not hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
            raise ProtocolError(HTTPStatus.UNAUTHORIZED, "authentication required")
        node = self.headers.get("X-HFSS-Worker-Id")
        if node and node != self.server.config.worker_id:
            raise ProtocolError(HTTPStatus.CONFLICT, "worker identity mismatch")

    def _body(self):
        if self.headers.get("Transfer-Encoding"):
            raise ProtocolError(HTTPStatus.BAD_REQUEST, "chunked requests are not supported")
        try:
            size = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise ProtocolError(HTTPStatus.BAD_REQUEST, "invalid content length") from None
        if not 0 <= size <= self.server.config.max_request_bytes:
            raise ProtocolError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "request exceeds worker byte limit")
        raw = self.rfile.read(size)
        if len(raw) != size:
            raise ProtocolError(HTTPStatus.BAD_REQUEST, "incomplete request")
        try:
            value = json.loads(raw or b"{}")
        except (ValueError, UnicodeError):
            raise ProtocolError(HTTPStatus.BAD_REQUEST, "invalid JSON request") from None
        if not isinstance(value, dict):
            raise ProtocolError(HTTPStatus.BAD_REQUEST, "request must be an object")
        return value

    @staticmethod
    def _public_job(job):
        return {key: value for key, value in job.items() if key != "source_request"}

    def _terminal(self, job_id):
        job = self.server.worker.job(job_id)
        if job.get("status") not in TERMINAL:
            raise ProtocolError(HTTPStatus.CONFLICT, "job is still active")
        return job

    def _dispatch(self):
        url = urlsplit(self.path)
        parts = [unquote(part) for part in url.path.strip("/").split("/")]
        worker = self.server.worker
        if self.command == "GET" and parts == ["v1", "health"]:
            snapshot = worker.health_snapshot(version=self.server.version)
            snapshot.update(
                protocol=PROTOCOL,
                actions=["raw_script", "run_stop"],
                cleanup="acknowledged-jobs-with-ttl-and-temp-gc",
            )
            return snapshot
        if self.command == "POST" and parts == ["v1", "maintenance", "cleanup"]:
            body = self._body()
            aggressive = bool(body.get("aggressive", False))
            cleaned_temp = worker.cleanup_temp(aggressive=aggressive)
            cleaned_jobs = worker.sweep(lambda _status: False, limit=64, emergency=aggressive)
            return {
                "temp_cleanup": cleaned_temp,
                "jobs_cleaned": cleaned_jobs,
                "health": worker.health_snapshot(version=self.server.version),
            }
        if self.command == "POST" and parts == ["v1", "actions"]:
            action = self._body()
            key = action.get("idempotency_key")
            if not isinstance(key, str) or not key.strip() or len(key) > 256:
                raise ProtocolError(HTTPStatus.BAD_REQUEST, "idempotency_key is required")
            if action.get("target_worker_id") != worker.worker_id:
                raise ProtocolError(HTTPStatus.CONFLICT, "request targets a different worker")
            return {"job": self._public_job(worker.submit(action))}
        if self.command == "GET" and parts == ["v1", "jobs"]:
            query = parse_qs(url.query, max_num_fields=8)
            key = query.get("key", [""])[0]
            if not key:
                raise ProtocolError(HTTPStatus.BAD_REQUEST, "key is required")
            job = worker.find_by_key(query.get("description", [""])[0], key)
            return {"job": self._public_job(job) if job else None}
        if len(parts) >= 3 and parts[:2] == ["v1", "jobs"]:
            job_id = parts[2]
            if self.command == "GET" and len(parts) == 3:
                return {"job": self._public_job(worker.job(job_id))}
            if self.command == "GET" and parts[3:] == ["result"]:
                result = worker.result(job_id)
                return {"result": self._public_job(result["result"])}
            if self.command == "POST" and parts[3:] == ["cancel"]:
                self._body()
                return {"job": self._public_job(worker.cancel(job_id)["job"])}
            if self.command == "POST" and parts[3:] == ["acknowledge"]:
                self._body()
                self._terminal(job_id)
                worker.acknowledge(job_id)
                worker.maintain(lambda: lambda status: False)
                return {"acknowledged": True, "job_id": job_id}
            if self.command == "GET" and parts[3:] == ["artifacts"]:
                self._terminal(job_id)
                artifacts = worker.artifacts(job_id)
                for item in artifacts:
                    item["metadata"].pop("worker_local_path", None)
                return {"artifacts": artifacts}
            if self.command == "GET" and len(parts) == 5 and parts[3] == "artifacts":
                self._terminal(job_id)
                path = worker.artifact_path(job_id, parts[4])
                with path.open("rb") as source:
                    size = os.fstat(source.fileno()).st_size
                    self.send_response(HTTPStatus.OK)
                    self._identity_headers()
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(size))
                    self.end_headers()
                    left = size
                    while left:
                        block = source.read(min(left, 1024 * 1024))
                        if not block:
                            break
                        self.wfile.write(block)
                        left -= len(block)
                return None
        raise ProtocolError(HTTPStatus.NOT_FOUND, "unknown worker endpoint")

    def _identity_headers(self):
        self.send_header("X-HFSS-Protocol", PROTOCOL)
        self.send_header("X-HFSS-Worker-Id", self.server.config.worker_id)

    def _json(self, status, value, *, headers=None):
        body = json.dumps(value, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self._identity_headers()
            if headers:
                for key, val in headers.items():
                    self.send_header(key, str(val))
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
