"""Offline LAN deployment commands. All state is owned by the extracted bundle."""
import argparse
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import ssl
import subprocess
import sys
import time
import uuid

from . import PROTOCOL, package_version
from .client import WorkerClient
from hfss_executor.core import _pid_identity, _status_alive
from hfss_executor.storage import read_json, write_json


def _rotate_if_large(path, *, max_bytes=5 * 1024 * 1024, backups=2):
    path = Path(path)
    try:
        if not path.is_file() or path.stat().st_size < max_bytes:
            return
        for idx in range(backups, 0, -1):
            src = path.with_name(path.name + ('.%d' % (idx - 1) if idx > 1 else ''))
            dst = path.with_name(path.name + ('.%d' % idx))
            if src.exists():
                os.replace(src, dst)
    except OSError:
        pass


def bundle_root():
    return Path(__file__).resolve().parents[1]


def private_directory(path):
    path.mkdir(parents=True, exist_ok=True)
    if os.name == 'nt':
        result = subprocess.run(['whoami', '/user', '/fo', 'csv', '/nh'], capture_output=True)
        match = re.search(rb'S-1-5-[0-9-]+', result.stdout)
        if not match:
            raise RuntimeError('cannot identify the Windows account for state permissions')
        sid = match.group().decode('ascii')
        result = subprocess.run(['icacls', str(path), '/inheritance:r', '/grant:r',
                                 '*%s:(OI)(CI)F' % sid, '*S-1-5-18:(OI)(CI)F',
                                 '*S-1-5-32-544:(OI)(CI)F'], capture_output=True)
        if result.returncode:
            raise RuntimeError('cannot restrict state permissions; extract to a local NTFS directory')


def settings(root):
    value = read_json(root / 'config/deployment.json', None)
    if not isinstance(value, dict):
        raise ValueError('edit config/deployment.json first')
    return value


def _ipv4(value, label, allow_loopback):
    try:
        address = ipaddress.IPv4Address(value)
    except ipaddress.AddressValueError:
        raise ValueError('fill in %s with the real LAN IPv4 address' % label) from None
    if address.is_unspecified or address.is_multicast or address.is_link_local:
        raise ValueError('invalid LAN address for %s' % label)
    if address.is_loopback and not allow_loopback:
        raise ValueError('%s must be a LAN address, not 127.0.0.1' % label)
    return str(address)


def configure(root, *, allow_loopback=False, check_hfss=True):
    data = settings(root)
    worker_id = data.get('worker_id', '')
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}', worker_id) or worker_id == 'local':
        raise ValueError('worker_id must be a unique node name, not local')
    lan_ip = _ipv4(data.get('lan_ip', ''), 'lan_ip', allow_loopback)
    bridge_ip = _ipv4(data.get('bridge_ip', ''), 'bridge_ip', allow_loopback)
    https_port, http_port = data.get('https_port', 8443), data.get('http_port', 8791)
    if any(type(p) is not int or not 1024 <= p <= 65535 for p in (https_port, http_port)) or https_port == http_port:
        raise ValueError('use different HTTP/HTTPS ports between 1024 and 65535')
    version = str(data.get('aedt_version', ''))
    if not re.fullmatch(r'[0-9]{3}', version):
        raise ValueError('aedt_version must be a three-digit code such as 202, 242 or 251')
    aedt_root = Path(data.get('aedt_root', '')).expanduser()
    if check_hfss and not (aedt_root / 'ansysedt.exe').is_file():
        raise ValueError('aedt_root must be the directory containing ansysedt.exe')
    portable = root / 'runtime/python/python.exe'
    task_python = Path(data.get('task_python') or portable).expanduser()
    if not task_python.is_file():
        raise ValueError('task_python does not exist; leave it blank to use the bundled Python')
    running = read_json(root / 'state/launcher.json', {})
    if running.get('running') and _status_alive(running):
        raise RuntimeError('stop the worker before changing its configuration')
    private_directory(root / 'state')
    (root / 'state/secrets').mkdir(exist_ok=True)
    token_file = root / 'state/secrets/token.txt'
    if not token_file.exists():
        with token_file.open('x', encoding='ascii') as handle:
            handle.write(secrets.token_urlsafe(48) + '\n')
    token = token_file.read_text(encoding='ascii').strip()
    if len(token) < 24:
        raise ValueError('existing token is invalid; restore it or deliberately rotate it while stopped')
    identity = read_json(root / 'state/worker/identity.json', None)
    if identity and identity.get('worker_id') != worker_id:
        raise ValueError('this state directory already belongs to another worker_id')
    max_concurrent_jobs = data.get('max_concurrent_jobs', 1)
    if isinstance(max_concurrent_jobs, bool) or not isinstance(max_concurrent_jobs, int) or max_concurrent_jobs < 1:
        raise ValueError('max_concurrent_jobs must be a positive integer')
    min_free_gb = data.get('min_free_gb', 20)
    warn_free_gb = data.get('warn_free_gb', 50)
    emergency_free_gb = data.get('emergency_free_gb', 5)
    unacked_ttl_hours = data.get('unacked_ttl_hours', 48)
    max_records = data.get('max_records', 2000)
    for field_name, val in (('min_free_gb', min_free_gb), ('warn_free_gb', warn_free_gb),
                            ('emergency_free_gb', emergency_free_gb), ('unacked_ttl_hours', unacked_ttl_hours)):
        if isinstance(val, bool) or not isinstance(val, (int, float)) or val < 0:
            raise ValueError('%s must be a non-negative number' % field_name)
    if isinstance(max_records, bool) or not isinstance(max_records, int) or max_records < 0:
        raise ValueError('max_records must be a non-negative integer')
    aedt_temp_dir = str(data.get('aedt_temp_dir') or '').strip()
    temp_dir_value = aedt_temp_dir if aedt_temp_dir else '../state/aedt_temp'
    if not aedt_temp_dir:
        (root / 'state/aedt_temp').mkdir(parents=True, exist_ok=True)
    config = dict(
        worker_id=worker_id,
        host='127.0.0.1',
        port=http_port,
        root='../state/worker',
        temp_dir=temp_dir_value,
        python=str(task_python.resolve()),
        token_file='../state/secrets/token.txt',
        env={'AEDT_PREFERENCE': version, 'ANSYSEM_ROOT' + version: str(aedt_root.resolve())},
        cleanup_interval_seconds=2.0,
        max_request_bytes=8388608,
        max_concurrent_jobs=int(max_concurrent_jobs),
        min_free_gb=float(min_free_gb),
        warn_free_gb=float(warn_free_gb),
        emergency_free_gb=float(emergency_free_gb),
        unacked_ttl_hours=float(unacked_ttl_hours),
        max_records=int(max_records),
    )
    write_json(root / 'config/worker.json', config)
    storage = (root / 'state/caddy').as_posix()
    caddyfile = '''{
    admin off
    auto_https disable_redirects
    skip_install_trust
    storage file_system {
        root %s
    }
    servers {
        protocols h1 h2
    }
}
https://%s:%d {
    bind %s
    tls internal
    reverse_proxy 127.0.0.1:%d
}
''' % (json.dumps(storage, ensure_ascii=False), lan_ip, https_port, lan_ip, http_port)
    (root / 'config/Caddyfile').write_text(caddyfile, encoding='utf-8')
    caddy = root / 'bin/caddy/caddy.exe'
    result = subprocess.run([str(caddy), 'validate', '--config', str(root / 'config/Caddyfile'),
                             '--adapter', 'caddyfile'], capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError('Caddy configuration validation failed: ' + result.stderr[-1500:])
    return {'configured': True, 'version': package_version(root), 'worker_id': worker_id,
            'base_url': 'https://%s:%d' % (lan_ip, https_port),
            'http_bind': '127.0.0.1:%d' % http_port,
            'max_concurrent_jobs': int(max_concurrent_jobs),
            'min_free_gb': float(min_free_gb),
            'aedt_executable_found': (aedt_root / 'ansysedt.exe').is_file()}


def certificate(root):
    return root / 'state/caddy/pki/authorities/local/root.crt'


def local_client(root):
    data = settings(root)
    token = (root / 'state/secrets/token.txt').read_text(encoding='ascii').strip()
    return WorkerClient('https://%s:%d' % (data['lan_ip'], data.get('https_port', 8443)),
                        data['worker_id'], token, ca_file=certificate(root), timeout=5)


def export_connection(root):
    data = settings(root)
    ca = certificate(root)
    if not ca.is_file():
        raise RuntimeError('start the worker and HTTPS service before exporting the connection')
    output = root / 'bridge-connection'
    private_directory(output)
    shutil.copyfile(ca, output / 'root-ca.crt')
    shutil.copyfile(root / 'state/secrets/token.txt', output / 'token.txt')
    fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(ca.read_text(encoding='ascii'))).hexdigest()
    connection = dict(protocol=PROTOCOL, worker_id=data['worker_id'],
                      base_url='https://%s:%d' % (data['lan_ip'], data.get('https_port', 8443)),
                      token_file='token.txt', ca_file='root-ca.crt', ca_sha256=fingerprint)
    write_json(output / 'connection.json', connection)
    (output / 'READ_ME.txt').write_text(
        'Copy this folder back to the bridge machine using the trusted disk.\n'
        'It contains an access token and the PUBLIC root CA certificate.\n'
        'Do not copy state/caddy: that directory holds the PRIVATE CA key.\n'
        'The worker must be reachable at the exact HTTPS IP address in connection.json.\n', encoding='utf-8')
    return {'exported': str(output), 'worker_id': data['worker_id'], 'ca_sha256': fingerprint}


def connection_client(path):
    path = Path(path).resolve()
    data = read_json(path, None)
    if not isinstance(data, dict) or data.get('protocol') != PROTOCOL:
        raise ValueError('invalid connection.json')
    if not data.get('base_url', '').startswith('https://'):
        raise ValueError('the LAN bundle requires HTTPS')
    ca = path.parent / data['ca_file']
    actual = hashlib.sha256(ssl.PEM_cert_to_DER_cert(ca.read_text(encoding='ascii'))).hexdigest()
    if actual != data.get('ca_sha256'):
        raise ValueError('CA fingerprint differs from the exported connection')
    token = (path.parent / data['token_file']).read_text(encoding='ascii').strip()
    return WorkerClient(data['base_url'], data['worker_id'], token, ca_file=ca, timeout=5)


def smoke(client, *, timeout=30):
    key = 'deployment-smoke-' + uuid.uuid4().hex
    code = '''import hashlib,json,os,sys
from pathlib import Path
out=Path(os.environ['HFSS_WORKER_OUTPUT_DIR'])
tmp=os.environ.get('HFSS_WORKER_TEMP_DIR','')
if tmp:
    (Path(tmp)/'smoke_scratch.tmp').write_text('scratch',encoding='utf-8')
data=json.dumps({'ok':True,'worker_job':os.environ['HFSS_WORKER_JOB_ID'],'python':sys.version,'temp_isolated':bool(tmp)}).encode()
(out/'smoke.json').write_bytes(data)
(out/'result_status.json').write_text(json.dumps(dict(ok=True,finished=True,files=[dict(path='smoke.json',size=len(data),sha256=hashlib.sha256(data).hexdigest())])))
'''
    job = client.submit(dict(action='raw_script', target_worker_id=client.worker_id,
                             idempotency_key=key, payload={'code': code, 'timeout_seconds': 20}))
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = client.job(job['job_id'])
        if job['status'] in ('completed', 'failed', 'cancelled'):
            break
        time.sleep(.1)
    if job['status'] != 'completed':
        raise RuntimeError('smoke task did not complete: %s' % job['status'])
    artifact = next(a for a in client.artifacts(job['job_id']) if a['metadata']['label'] == 'smoke.json')
    # Download into a temporary per-client directory; never write into the real bridge pool.
    import tempfile
    with tempfile.TemporaryDirectory(prefix='hfss-worker-probe-') as folder:
        target = Path(folder) / 'smoke.json'
        client.download(job['job_id'], artifact, target, max_bytes=65536)
        if not json.loads(target.read_text())['ok']:
            raise RuntimeError('smoke result invalid')
    client.acknowledge(job['job_id'])
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if client.job(job['job_id']).get('metrics', {}).get('artifacts_released') and not client.artifacts(job['job_id']):
            return {'smoke': 'passed', 'job_id': job['job_id'], 'cleanup': 'confirmed'}
        time.sleep(.15)
    raise RuntimeError('smoke task cleanup not confirmed yet')


def start(root):
    if not (root / 'config/worker.json').is_file():
        raise RuntimeError('run 01-Configure.ps1 first')
    previous = read_json(root / 'state/launcher.json', {})
    if previous.get('running') and _status_alive(previous):
        return {'running': True, 'pid': previous['pid'], 'already_started': True}
    ready = root / 'state/launcher.json'
    (root / 'state/stop.request').unlink(missing_ok=True)
    options = {'creationflags': 0x08000000 | 0x00000200} if os.name == 'nt' else {'start_new_session': True}
    _rotate_if_large(root / 'state/launcher.stdout.log')
    _rotate_if_large(root / 'state/launcher.stderr.log')
    with (root / 'state/launcher.stdout.log').open('ab') as out, (root / 'state/launcher.stderr.log').open('ab') as err:
        process = subprocess.Popen([str(root / 'runtime/python/python.exe'), '-B', '-m',
                                    'hfss_direct_worker.launcher'], cwd=root, stdin=subprocess.DEVNULL,
                                   stdout=out, stderr=err, **options)
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        record = read_json(ready, {})
        if record.get('pid') == process.pid and record.get('ready') and record.get('running'):
            return {'running': True, 'pid': record['pid'], 'https': record['base_url']}
        if process.poll() is not None:
            raise RuntimeError('service startup failed; see state/launcher.stderr.log and state/caddy.stderr.log')
        time.sleep(.15)
    (root / 'state/stop.request').write_text('startup timeout\n', encoding='ascii')
    raise RuntimeError('service startup timed out; stop requested, check state logs')


def stop(root):
    record = read_json(root / 'state/launcher.json', {})
    if not record.get('running') or not _status_alive(record):
        return {'running': False}
    (root / 'state/stop.request').write_text('operator stop\n', encoding='ascii')
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        record = read_json(root / 'state/launcher.json', {})
        if not record.get('running') or not _status_alive(record):
            return {'running': False, 'active_jobs': 'preserved for restart'}
        time.sleep(.15)
    raise RuntimeError('stop timed out; inspect state/launcher.json and logs')


def main(argv=None):
    for output in (sys.stdout, sys.stderr):
        if hasattr(output, 'reconfigure'):
            output.reconfigure(encoding='utf-8', errors='replace')
    parser = argparse.ArgumentParser()
    parser.add_argument('command', choices=['configure', 'start', 'stop', 'status', 'test', 'export', 'probe'])
    parser.add_argument('--root', type=Path, default=bundle_root())
    parser.add_argument('--connection', type=Path)
    parser.add_argument('--smoke', action='store_true')
    args = parser.parse_args(argv)
    root = args.root.resolve()
    try:
        if args.command == 'configure':
            result = configure(root)
        elif args.command == 'start':
            result = start(root)
        elif args.command == 'stop':
            result = stop(root)
        elif args.command == 'status':
            # A reboot or a hard kill leaves "running": true behind; verify the pid
            # before claiming the worker is up, and expose the stale record instead.
            record = read_json(root / 'state/launcher.json', {'running': False})
            alive = bool(record.get('running') and _status_alive(record))
            result = dict(record)
            result['version'] = package_version(root)
            result['stale'] = bool(record.get('running')) and not alive
            result['running'] = alive
            if alive:
                try:
                    client = local_client(root)
                    client.timeout = 2.0
                    client.retries = 1
                    result['health'] = client.health()
                except Exception as health_err:
                    result['health_error'] = str(health_err)
        elif args.command == 'export':
            result = export_connection(root)
        else:
            client = connection_client(args.connection) if args.command == 'probe' else local_client(root)
            result = {'health': client.health()}
            if args.smoke:
                result.update(smoke(client))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except Exception as error:
        print('Worker deployment: %s' % error, file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
