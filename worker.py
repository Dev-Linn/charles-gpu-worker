"""Charles remote worker. Stdlib only, generic: no project code or data ships in the image.

The coordinator uploads a signed code bundle at runtime, starts jobs through the guard and
pulls their output. Container storage is ephemeral, so the coordinator owns all durable state.
Listens dual-stack on [::] because SaladCloud's Container Gateway routes over IPv6.
"""
from __future__ import annotations
import hashlib, hmac, json, os, shutil, signal, socket, subprocess, sys, tarfile, threading, time, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

VERSION = 'charles-worker/1'
WORK = Path(os.environ.get('CHARLES_WORK', '/work'))
HERE = Path(__file__).resolve().parent
TOKEN = os.environ.get('CHARLES_TOKEN', '')
PORT = int(os.environ.get('PORT', '8000'))
MAX_SECONDS = float(os.environ.get('CHARLES_MAX_SECONDS', str(24 * 3600)))
CHUNK_LIMIT = 64 * 2**20
STARTED = time.time()
LOCK = threading.Lock()
JOBS: dict[str, dict] = {}
STATE = {'bundle': None}


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as f:
        for block in iter(lambda: f.read(2**20), b''):
            h.update(block)
    return h.hexdigest()


def inside(root: Path, rel: str) -> Path:
    p = (root / rel).resolve()
    if p != root.resolve() and root.resolve() not in p.parents:
        raise PermissionError('path outside sandbox')
    return p


def gpu():
    try:
        out = subprocess.run(['nvidia-smi', '--query-gpu=name,memory.total,memory.used,utilization.gpu,temperature.gpu,driver_version',
                              '--format=csv,noheader,nounits'], capture_output=True, text=True, timeout=10).stdout.strip()
        rows = [dict(zip(('name', 'mem_total_mib', 'mem_used_mib', 'util_pct', 'temp_c', 'driver'),
                         [v.strip() for v in line.split(',')])) for line in out.splitlines() if line.strip()]
        return rows
    except Exception as e:  # no GPU in local tests
        return [{'error': type(e).__name__}]


def cpus():
    try:
        quota, period = Path('/sys/fs/cgroup/cpu.max').read_text().split()
        if quota != 'max':
            return max(1, int(int(quota) / int(period)))
    except Exception:
        pass
    try:
        return len(os.sched_getaffinity(0))
    except AttributeError:
        return os.cpu_count() or 1


def memory():
    try:
        import psutil
        v = psutil.virtual_memory()
        total, avail = v.total, v.available
    except Exception:
        info = {l.split(':')[0]: int(l.split()[1]) * 1024 for l in Path('/proc/meminfo').read_text().splitlines()}
        total, avail = info['MemTotal'], info['MemAvailable']
    try:  # container limit, cgroup v2
        lim = Path('/sys/fs/cgroup/memory.max').read_text().strip()
        if lim != 'max':
            used = int(Path('/sys/fs/cgroup/memory.current').read_text())
            total, avail = min(total, int(lim)), min(avail, int(lim) - used)
    except Exception:
        pass
    return dict(total_mib=total // 2**20, available_mib=avail // 2**20)


def expired():
    return time.time() - STARTED > MAX_SECONDS


def refresh(job):
    p = job.get('proc')
    if p is not None and job['status'] == 'running':
        rc = p.poll()
        if rc is not None:
            job.update(status='done' if rc == 0 else 'failed', rc=rc, ended=time.time())
            job['log_handle'].close()
    if job['status'] == 'running' and time.time() - job['started'] > job['timeout_s']:
        stop(job, 'timeout')


def stop(job, reason='stopped'):
    p = job.get('proc')
    if p is None or p.poll() is not None:
        return
    try:
        os.killpg(p.pid, signal.SIGTERM) if hasattr(os, 'killpg') else p.terminate()
        p.wait(20)
    except Exception:
        try:
            os.killpg(p.pid, signal.SIGKILL) if hasattr(os, 'killpg') else p.kill()
        except Exception:
            pass
    job.update(status=reason, rc=p.poll(), ended=time.time())
    job['log_handle'].close()


def public(job):
    return {k: v for k, v in job.items() if k not in ('proc', 'log_handle')}


def tail(path: Path, n: int):
    if not path.exists():
        return ''
    with path.open('rb') as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - 200_000))
        return b'\n'.join(f.read().splitlines()[-n:]).decode('utf8', 'replace')


def install(name: str, digest: str):
    src = inside(WORK / 'incoming', name)
    if sha256(src) != digest:
        raise ValueError('bundle checksum mismatch')
    dest = WORK / 'bundles' / digest[:16]
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    with tarfile.open(src, 'r:gz') as tar:
        for m in tar.getmembers():
            if not (m.isfile() or m.isdir()) or m.name.startswith('/') or '..' in Path(m.name).parts:
                raise PermissionError(f'unsafe member {m.name}')
        tar.extractall(dest, filter='data')
    manifest = json.loads((dest / 'MANIFEST.json').read_text())
    for rel, h in manifest['files'].items():
        if sha256(inside(dest, rel)) != h:
            raise ValueError(f'file checksum mismatch {rel}')
    r = subprocess.run([sys.executable, str(HERE / 'install_bundle.py'), str(dest)], capture_output=True, text=True, timeout=600)
    if r.returncode:
        raise RuntimeError('install failed: ' + r.stderr[-4000:])
    STATE['bundle'] = dict(digest=digest, path=str(dest), platform=json.loads((dest / 'PLATFORM.json').read_text()))
    return STATE['bundle']


def submit(spec: dict):
    if expired():
        raise PermissionError('worker lifetime exhausted')
    b = STATE['bundle']
    if not b or b['digest'] != spec.get('bundle'):
        raise ValueError('bundle not installed')
    script = spec['script']
    if not script.startswith('cloud/experiments/') or not script.endswith('.py'):
        raise PermissionError('only cloud/experiments scripts may run')
    root = Path(b['path'])
    inside(root, script)
    jid = spec.get('id') or uuid.uuid4().hex[:12]
    if jid in JOBS and JOBS[jid]['status'] == 'running':
        raise ValueError('job already running')
    jdir = WORK / 'jobs' / jid
    (jdir / 'out').mkdir(parents=True, exist_ok=True)
    for prev in spec.get('link_jobs', []):  # outputs of earlier jobs on this node, read-only by convention
        src = inside(WORK / 'jobs', prev) / 'out'
        if not src.is_dir():
            raise ValueError(f'missing job data {prev}')
        dst = jdir / 'in' / 'data' / prev
        dst.parent.mkdir(parents=True, exist_ok=True)
        if not dst.exists():
            try:
                dst.symlink_to(src, target_is_directory=True)
            except OSError:
                shutil.copytree(src, dst)
    for rel in spec.get('inputs', []):  # previously uploaded files become job inputs
        src = inside(WORK / 'incoming', rel)
        dst = inside(jdir / 'in', rel)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    env = os.environ.copy()
    env.pop('CHARLES_TOKEN', None)
    env.update({k: str(v) for k, v in spec.get('env', {}).items()})
    env.update(PYTHONPATH=str(root), PYTHONUTF8='1', PYTHONDONTWRITEBYTECODE='1', CHARLES_REMOTE='1', CHARLES_JOB_ID=jid,
               CHARLES_JOB_OUT=str(jdir / 'out'), CHARLES_JOB_IN=str(jdir / 'in'))
    for k in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS'):
        env.setdefault(k, '1')
    cmd = [sys.executable, str(HERE / 'guard_run.py'), str(root), script, *map(str, spec.get('args', []))]
    log = (jdir / 'log.txt').open('ab')
    kw = dict(start_new_session=True) if os.name == 'posix' else {}
    proc = subprocess.Popen(cmd, cwd=root, env=env, stdout=log, stderr=subprocess.STDOUT, **kw)
    JOBS[jid] = dict(id=jid, script=script, args=spec.get('args', []), status='running', started=time.time(),
                     timeout_s=float(spec.get('timeout_s', 6 * 3600)), rc=None, proc=proc, log_handle=log, dir=str(jdir))
    return public(JOBS[jid])


class Handler(BaseHTTPRequestHandler):
    server_version = VERSION
    protocol_version = 'HTTP/1.1'

    def log_message(self, fmt, *args):
        sys.stderr.write('%s %s\n' % (time.strftime('%H:%M:%S'), fmt % args))

    def reply(self, code, obj=None, raw=None, ctype='application/json'):
        body = raw if raw is not None else json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        n = int(self.headers.get('Content-Length') or 0)
        if n > CHUNK_LIMIT:
            raise ValueError('chunk too large')
        return self.rfile.read(n)

    def authed(self):
        given = self.headers.get('X-Charles-Token', '')
        return bool(TOKEN) and hmac.compare_digest(given.encode(), TOKEN.encode())

    def route(self, method):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        parts = [p for p in u.path.split('/') if p]
        if parts == ['ping']:
            return self.reply(200, dict(ok=True, version=VERSION))
        if not self.authed():
            return self.reply(401, dict(error='unauthorized'))
        with LOCK:
            for j in JOBS.values():
                refresh(j)
            if expired():
                for j in JOBS.values():
                    stop(j, 'expired')
        if method == 'GET' and parts == ['health']:
            disk = shutil.disk_usage(WORK)
            return self.reply(200, dict(ok=True, version=VERSION, uptime_s=time.time() - STARTED, expired=expired(),
                gpu=gpu(), cpus=cpus(), memory=memory(), disk_free_gib=disk.free / 2**30, bundle=STATE['bundle'],
                jobs={k: v['status'] for k, v in JOBS.items()}, python=sys.version.split()[0], machine=os.environ.get('SALAD_MACHINE_ID')))
        if method == 'PUT' and parts == ['upload']:
            name, offset = q['name'], int(q.get('offset', 0))
            p = inside(WORK / 'incoming', name)
            p.parent.mkdir(parents=True, exist_ok=True)
            data = self.body()
            size = p.stat().st_size if p.exists() else 0
            if offset != size:
                return self.reply(409, dict(error='offset', size=size))
            with p.open('ab' if offset else 'wb') as f:
                f.write(data)
            return self.reply(200, dict(size=offset + len(data)))
        if method == 'GET' and parts == ['upload']:
            p = inside(WORK / 'incoming', q['name'])
            return self.reply(200, dict(size=p.stat().st_size if p.exists() else 0,
                                        sha256=sha256(p) if p.exists() and q.get('hash') else None))
        if method == 'POST' and parts == ['bundle']:
            spec = json.loads(self.body())
            return self.reply(200, install(spec['name'], spec['sha256']))
        if method == 'POST' and parts == ['jobs']:
            with LOCK:
                return self.reply(200, submit(json.loads(self.body())))
        if method == 'GET' and parts == ['jobs']:
            return self.reply(200, [public(j) for j in JOBS.values()])
        if len(parts) >= 2 and parts[0] == 'jobs':
            job = JOBS.get(parts[1])
            if not job:
                return self.reply(404, dict(error='no job'))
            jdir = Path(job['dir'])
            if method == 'GET' and len(parts) == 2:
                return self.reply(200, public(job) | dict(log=tail(jdir / 'log.txt', int(q.get('tail', 40)))))
            if method == 'POST' and parts[2:] == ['stop']:
                with LOCK:
                    stop(job)
                return self.reply(200, public(job))
            if method == 'GET' and parts[2:] == ['files']:
                out = jdir / 'out'
                files = {str(p.relative_to(out)).replace('\\', '/'): dict(size=p.stat().st_size, mtime=p.stat().st_mtime)
                         for p in out.rglob('*') if p.is_file() and not p.name.endswith('.tmp')}
                return self.reply(200, files)
            if method == 'GET' and parts[2:] == ['file']:
                p = inside(jdir / 'out', q['path'])
                off, n = int(q.get('offset', 0)), min(int(q.get('length', 8 * 2**20)), CHUNK_LIMIT)
                with p.open('rb') as f:
                    f.seek(off)
                    data = f.read(n)
                return self.reply(200, raw=data, ctype='application/octet-stream')
            if method == 'GET' and parts[2:] == ['hash']:
                return self.reply(200, dict(sha256=sha256(inside(jdir / 'out', q['path']))))
        if method == 'POST' and parts == ['stop-all']:
            with LOCK:
                for j in JOBS.values():
                    stop(j)
            return self.reply(200, dict(ok=True))
        return self.reply(404, dict(error='no route'))

    def handle_any(self, method):
        try:
            self.route(method)
        except PermissionError as e:
            self.reply(403, dict(error=str(e)))
        except (KeyError, ValueError, json.JSONDecodeError) as e:
            self.reply(400, dict(error=f'{type(e).__name__}: {e}'))
        except Exception as e:
            self.reply(500, dict(error=f'{type(e).__name__}: {e}'))

    def do_GET(self):
        self.handle_any('GET')

    def do_PUT(self):
        self.handle_any('PUT')

    def do_POST(self):
        self.handle_any('POST')


class DualStack(ThreadingHTTPServer):
    address_family = socket.AF_INET6
    daemon_threads = True

    def server_bind(self):
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()


def main():
    if len(TOKEN) < 32:
        sys.exit('CHARLES_TOKEN must have at least 32 characters')
    for d in ('incoming', 'bundles', 'jobs'):
        (WORK / d).mkdir(parents=True, exist_ok=True)
    srv = DualStack(('::', PORT), Handler)
    print(f'{VERSION} listening on [::]:{PORT}', flush=True)
    srv.serve_forever()


if __name__ == '__main__':
    main()
