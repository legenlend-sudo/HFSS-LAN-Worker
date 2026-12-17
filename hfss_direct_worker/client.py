"""Small direct-worker protocol client; no bridge or HFSS imports."""
import hashlib
import http.client
import json
import os
from pathlib import Path
import ssl
import time
from urllib import error, parse, request

from . import PROTOCOL


class WorkerError(RuntimeError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class WorkerClient:
    def __init__(self, base_url, worker_id, token, *, timeout=15, retries=2, ca_file=None):
        url = parse.urlsplit(base_url)
        if url.scheme not in ("http", "https") or not url.netloc or url.query or url.fragment or url.username:
            raise ValueError("invalid worker base URL")
        self.base = base_url.rstrip("/")
        self.worker_id, self.token = worker_id, token
        self.timeout, self.retries = max(.1, float(timeout)), max(1, int(retries))
        handlers = [request.ProxyHandler({})]
        if ca_file is not None:
            handlers.append(request.HTTPSHandler(context=ssl.create_default_context(cafile=str(ca_file))))
        self._opener = request.build_opener(*handlers)

    def _request(self, method, path, payload=None):
        body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return request.Request(self.base + path, data=body, method=method, headers={
            "Authorization": "Bearer " + self.token,
            "X-HFSS-Worker-Id": self.worker_id,
            "Content-Type": "application/json",
        })

    def _identity(self, response):
        if (response.headers.get("X-HFSS-Protocol") != PROTOCOL
                or response.headers.get("X-HFSS-Worker-Id") != self.worker_id):
            raise WorkerError("unexpected worker identity or protocol")

    def _call(self, method, path, payload=None):
        failure = None
        for attempt in range(self.retries):
            try:
                with self._opener.open(self._request(method, path, payload), timeout=self.timeout) as response:
                    self._identity(response)
                    body = response.read(16 * 1024 * 1024 + 1)
                    if len(body) > 16 * 1024 * 1024:
                        raise WorkerError("worker response exceeds metadata limit")
                    return json.loads(body)
            except error.HTTPError as exc:
                try:
                    detail = exc.read(1000).decode("utf-8", "replace")
                finally:
                    exc.close()
                failure = WorkerError("worker HTTP %d: %s" % (exc.code, detail), exc.code)
                if exc.code < 500:
                    raise failure from exc
            except (OSError, error.URLError, http.client.HTTPException, ValueError) as exc:
                failure = WorkerError("worker connection failed: %s" % exc)
            if attempt + 1 < self.retries:
                time.sleep(.1 * (attempt + 1))
        raise failure

    @staticmethod
    def _job_path(job_id):
        return "/v1/jobs/" + parse.quote(job_id, safe="")

    def health(self):
        return self._call("GET", "/v1/health")

    def cleanup(self, *, aggressive=False):
        return self._call("POST", "/v1/maintenance/cleanup", {"aggressive": bool(aggressive)})

    def submit(self, action):
        return self._call("POST", "/v1/actions", action)["job"]

    def find_by_key(self, description, key):
        query = parse.urlencode({"description": description or "", "key": key})
        return self._call("GET", "/v1/jobs?" + query)["job"]

    def job(self, job_id):
        return self._call("GET", self._job_path(job_id))["job"]

    def result(self, job_id):
        return self._call("GET", self._job_path(job_id) + "/result")

    def cancel(self, job_id):
        return self._call("POST", self._job_path(job_id) + "/cancel", {})

    def artifacts(self, job_id):
        return self._call("GET", self._job_path(job_id) + "/artifacts")["artifacts"]

    def acknowledge(self, job_id):
        return self._call("POST", self._job_path(job_id) + "/acknowledge", {})

    def download(self, job_id, artifact, target, *, max_bytes=None):
        target = Path(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(target.name + ".part")
        path = self._job_path(job_id) + "/artifacts/" + parse.quote(artifact["artifact_id"], safe="")
        try:
            with self._opener.open(self._request("GET", path), timeout=self.timeout) as response:
                self._identity(response)
                length = int(response.headers["Content-Length"])
                if max_bytes is not None and length > max_bytes:
                    raise WorkerError("artifact exceeds download limit")
                digest, size = hashlib.sha256(), 0
                with temporary.open("wb") as handle:
                    while block := response.read(1024 * 1024):
                        size += len(block)
                        if max_bytes is not None and size > max_bytes:
                            raise WorkerError("artifact exceeds download limit")
                        digest.update(block)
                        handle.write(block)
                    handle.flush()
                    os.fsync(handle.fileno())
                meta = artifact.get("metadata", {})
                if size != length or ("size_bytes" in meta and size != int(meta["size_bytes"])):
                    raise WorkerError("artifact byte count mismatch")
                if not meta.get("sha256") or digest.hexdigest() != meta["sha256"]:
                    raise WorkerError("artifact SHA-256 mismatch")
            os.replace(temporary, target)
            return size
        except error.HTTPError as exc:
            exc.close()
            raise WorkerError("artifact HTTP %d" % exc.code, exc.code) from exc
        finally:
            temporary.unlink(missing_ok=True)
