"""Run and monitor the local-only HTTP worker plus its LAN HTTPS proxy."""
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

from . import package_version
from .deployment import bundle_root, local_client, settings
from hfss_executor.core import _pid_identity, _status_alive
from hfss_executor.storage import FileLock, read_json, write_json

LOG_MAX_BYTES = 10 * 1024 * 1024
LOG_BACKUPS = 3


class _RotatingPipeWriter:
    """Bounded size-rotating log sink for child stdout/stderr pipes."""

    def __init__(self, path, *, max_bytes=LOG_MAX_BYTES, backups=LOG_BACKUPS):
        self.path = Path(path)
        self.max_bytes = max(65536, int(max_bytes))
        self.backups = max(1, int(backups))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._handle = self.path.open("ab")
        self._size = self.path.stat().st_size if self.path.exists() else 0
        if self._size >= self.max_bytes:
            self._rotate()

    def _rotate(self):
        self._handle.close()
        for idx in range(self.backups, 0, -1):
            src = self.path.with_name(self.path.name + (".%d" % (idx - 1) if idx > 1 else ""))
            dst = self.path.with_name(self.path.name + (".%d" % idx))
            if src.exists():
                try:
                    os.replace(src, dst)
                except OSError:
                    pass
        self._handle = self.path.open("ab")
        self._size = 0

    def write(self, chunk):
        if not chunk:
            return
        try:
            if self._size + len(chunk) > self.max_bytes:
                self._rotate()
            self._handle.write(chunk)
            self._handle.flush()
            self._size += len(chunk)
        except OSError:
            pass

    def close(self):
        try:
            self._handle.close()
        except OSError:
            pass


def _pump_pipe(stream, sink):
    read_fn = getattr(stream, "read1", stream.read)
    try:
        while True:
            chunk = read_fn(8192)
            if not chunk:
                break
            sink.write(chunk)
    except OSError:
        pass
    finally:
        try:
            stream.close()
        except OSError:
            pass
        sink.close()


def _terminate(record):
    # Terminate only a previously recorded service process whose creation ID
    # still matches. Do not kill the HTTP worker's active job descendants.
    expected = record.get('pid_identity')
    if expected and _pid_identity(record.get('pid')) == expected and _status_alive(record):
        import signal
        os.kill(record['pid'], signal.SIGTERM)


def run(root):
    state = root / 'state'
    with FileLock(state / '.launcher.lock'):
        previous = read_json(state / 'launcher.json', {})
        for record in previous.get('children', {}).values():
            _terminate(record)
        data = settings(root)
        record = dict(pid=os.getpid(), pid_identity=_pid_identity(os.getpid()), running=True,
                      ready=False, worker_id=data['worker_id'], version=package_version(root),
                      children={},
                      base_url='https://%s:%d' % (data['lan_ip'], data.get('https_port', 8443)))
        if not record['pid_identity']:
            raise RuntimeError('cannot record launcher process identity')
        write_json(state / 'launcher.json', record)
        (state / 'http-ready.json').unlink(missing_ok=True)
        children, pumps = {}, []
        commands = {
            'worker': [sys.executable, '-B', '-m', 'hfss_direct_worker', '--config',
                       str(root / 'config/worker.json'), '--ready-file', str(state / 'http-ready.json')],
            'caddy': [str(root / 'bin/caddy/caddy.exe'), 'run', '--config',
                      str(root / 'config/Caddyfile'), '--adapter', 'caddyfile'],
        }
        reason = 'operator stop'
        try:
            for name, command in commands.items():
                out_sink = _RotatingPipeWriter(state / (name + '.stdout.log'))
                err_sink = _RotatingPipeWriter(state / (name + '.stderr.log'))
                options = {'creationflags': 0x08000000} if os.name == 'nt' else {}
                process = subprocess.Popen(command, cwd=root, stdin=subprocess.DEVNULL,
                                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options)
                for suffix, pipe, sink in (('stdout', process.stdout, out_sink), ('stderr', process.stderr, err_sink)):
                    thread = threading.Thread(target=_pump_pipe, args=(pipe, sink),
                                              name='log-%s-%s' % (name, suffix), daemon=True)
                    thread.start()
                    pumps.append(thread)
                children[name] = process
                identity = _pid_identity(process.pid)
                if not identity:
                    raise RuntimeError('cannot record %s process identity' % name)
                record['children'][name] = dict(pid=process.pid, pid_identity=identity)
                write_json(state / 'launcher.json', record)
            deadline = time.monotonic() + 20
            while not (state / 'stop.request').exists():
                for name, process in children.items():
                    if process.poll() is not None:
                        raise RuntimeError('%s exited: %s' % (name, process.returncode))
                if not record['ready']:
                    try:
                        health = local_client(root).health()
                        if health.get('worker_id') != data['worker_id']:
                            raise RuntimeError('wrong worker identity')
                        record['ready'] = True
                        write_json(state / 'launcher.json', record)
                    except (OSError, ValueError, RuntimeError):
                        if time.monotonic() > deadline:
                            raise RuntimeError('HTTPS health check did not become ready') from None
                time.sleep(.2)
        except BaseException as error:
            reason = str(error)
            raise
        finally:
            for process in reversed(list(children.values())):
                if process.poll() is None:
                    process.terminate()
            for process in children.values():
                try:
                    process.wait(8)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(5)
            for thread in pumps:
                thread.join(3)
            record.update(running=False, ready=False, exit_reason=reason)
            write_json(state / 'launcher.json', record)
            (state / 'stop.request').unlink(missing_ok=True)


if __name__ == '__main__':
    try:
        run(bundle_root())
    except Exception as error:
        print('Worker launcher: %s' % error, file=sys.stderr, flush=True)
        raise SystemExit(1)
