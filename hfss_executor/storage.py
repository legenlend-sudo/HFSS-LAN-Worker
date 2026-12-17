"""Worker-owned atomic JSON files and process locks; no bridge dependency."""
import errno
import json
import os
from pathlib import Path
import time
import uuid


class StoreError(RuntimeError):
    pass


class DiskFullError(StoreError):
    """Raised when worker state cannot be written because the target disk is full."""


def is_disk_full(error):
    return (getattr(error, "errno", None) == errno.ENOSPC
            or getattr(error, "winerror", None) in (39, 112))


def _transient(error):
    return isinstance(error, PermissionError) or getattr(error, "winerror", None) in (5, 32, 33)


def read_json(path, default):
    for attempt in range(10):
        try:
            with Path(path).open("r", encoding="utf-8-sig") as handle:
                return json.load(handle)
        except FileNotFoundError:
            return default
        except OSError as error:
            if _transient(error) and attempt < 9:
                time.sleep(.02 * (attempt + 1))
                continue
            raise StoreError("cannot read worker state: %s" % path) from error
        except ValueError as error:
            raise StoreError("invalid worker state: %s" % path) from error


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp-" + uuid.uuid4().hex)
    try:
        with temporary.open("w", encoding="utf-8", newline="\n") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=1)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        for attempt in range(10):
            try:
                os.replace(temporary, path)
                return
            except OSError as error:
                if is_disk_full(error):
                    raise DiskFullError("worker storage disk is full: %s" % path) from error
                if not _transient(error) or attempt == 9:
                    raise
                time.sleep(.02 * (attempt + 1))
    except OSError as error:
        if is_disk_full(error):
            raise DiskFullError("worker storage disk is full: %s" % path) from error
        raise
    finally:
        temporary.unlink(missing_ok=True)


class FileLock:
    """Nonblocking process lock, scoped to a worker resource."""

    def __init__(self, path):
        self.path = Path(path)
        self.handle = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = self.path.open("a+b")
        self.handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                if not self.handle.read(1):
                    self.handle.write(b"0")
                    self.handle.flush()
                self.handle.seek(0)
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            self.handle.close()
            self.handle = None
            raise StoreError("worker resource is already locked: %s" % self.path) from error
        return self

    def __exit__(self, *args):
        if self.handle is None:
            return False
        try:
            if os.name == "nt":
                import msvcrt
                self.handle.seek(0)
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
        finally:
            self.handle.close()
            self.handle = None
        return False
