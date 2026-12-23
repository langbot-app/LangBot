"""Local service bootstrap, readiness and process ownership for regression runners."""

from contextlib import ExitStack, suppress
from hashlib import file_digest
from html import escape
import logging
import os
from pathlib import Path
import signal
import socket
import subprocess
import time
from urllib.parse import parse_qs, unquote, urlsplit

from tools.base.observations import read_endpoint_snapshot

ROOT = Path(__file__).resolve().parents[2]
logger = logging.getLogger(__name__)
# The Runtime CLI does not expose a bind address. Restrict both of its
# listeners in the explicitly local Host lane without changing Runtime defaults.
HOST_RUNTIME = """
from langbot_plugin.runtime.io.controllers.ws import server

class LocalController(server.WebSocketServerController):
    def __init__(self, port, *, host="127.0.0.1", **kwargs):
        super().__init__(port, host="127.0.0.1", **kwargs)

server.WebSocketServerController = LocalController
from langbot_plugin.cli.__init__ import main
main()
"""


def parse_postgresql_url(value: str) -> dict:
    """Parse the supported regression PostgreSQL DSN into Core config fields."""
    if not isinstance(value, str) or not value:
        raise ValueError('PostgreSQL database URL must be a non-empty string')
    try:
        parsed = urlsplit(value)
        if parsed.scheme.lower() not in {'postgresql', 'postgresql+asyncpg'}:
            raise ValueError('database URL must use postgresql or postgresql+asyncpg')
        if parsed.fragment:
            raise ValueError('database URL contains an invalid fragment')
        host = parsed.hostname
        user = unquote(parsed.username or '')
        password = unquote(parsed.password or '')
        if not parsed.path.startswith('/') or parsed.path.count('/') != 1:
            raise ValueError('database URL must contain exactly one database path segment')
        database = unquote(parsed.path[1:])
        port = 5432 if parsed.port is None else parsed.port
        query = parse_qs(parsed.query, keep_blank_values=True)
        sslmode = query.get('sslmode', [None])[-1]
        ssl = query.get('ssl', [None])[-1]
        if sslmode is not None and ssl is not None and ssl != sslmode:
            raise ValueError('database URL cannot specify conflicting ssl and sslmode options')
    except (TypeError, ValueError) as exc:
        raise ValueError(f'Invalid PostgreSQL database URL: {exc}') from None
    if not host or not user or not database or '/' in database or any(character.isspace() for character in database):
        raise ValueError('PostgreSQL database URL must include host, user, and database')
    if not 1 <= port <= 65535:
        raise ValueError('PostgreSQL database URL port must be between 1 and 65535')
    return {
        'url': value,
        'host': host,
        'port': port,
        'user': user,
        'password': password,
        'database': database,
    }


def validate_database_options(database_url, *, sqlite_queue=None, sqlite_timing=None):
    """Validate the selected backend before a disposable stack is created."""
    if database_url is not None:
        parse_postgresql_url(database_url)
        if sqlite_queue is not None or sqlite_timing is not None:
            raise ValueError('SQLite write queue/timing options cannot be used with PostgreSQL')
    if sqlite_queue is not None and sqlite_queue not in {'on', 'off'}:
        raise ValueError('LANGBOT_REGRESSION_SQLITE_WRITE_QUEUE must be on or off')


def ledger_reference(database_url, core_db_path):
    """Select the live database for in-process verification."""
    return database_url or core_db_path


def _core_plugin_runtime_connected(snapshot):
    return snapshot.get('body.resources.runtimes.plugin_runtime_connected') == 1.0


def ready(url, processes, timeout=120, *, predicate=None):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if any(p.poll() is not None for p in processes):
            raise RuntimeError('A regression dependency exited; inspect service logs')
        try:
            snapshot = read_endpoint_snapshot(url, timeout_seconds=1, require_ready_json=True)
            if predicate is None or predicate(snapshot):
                return snapshot
        except (RuntimeError, OSError):
            pass
        time.sleep(0.2)
    raise RuntimeError(f'Service did not become ready: {url}')


def _cleanup_process_group(pid, grace):
    """Remove children left behind after the process-group leader exits."""
    with suppress(ProcessLookupError):
        os.killpg(pid, signal.SIGTERM)
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            os.killpg(pid, 0)
            time.sleep(0.05)
        logger.warning('Killing remaining members of owned process group %s', pid)
        os.killpg(pid, signal.SIGKILL)


def stop_owned_process(process, timeout, *, abrupt=False, group_grace=0) -> bool:
    """Let the leader close its stdio peers before signalling any surviving children.

    POSIX callers must start a private session. Its group ID remains the original
    PID even after the leader exits. Return False if the leader was force-stopped
    after a timeout or as part of an explicit crash.
    """
    if not abrupt and process.poll() is None:
        with suppress(ProcessLookupError):
            process.terminate()
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            logger.warning('Process %s did not exit in %ss, forcing shutdown', process.pid, timeout)
            abrupt = True
    if abrupt:
        with suppress(ProcessLookupError):
            if os.name == 'nt':
                process.kill()
            else:
                os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=5)
    elif os.name != 'nt':
        _cleanup_process_group(process.pid, group_grace)
    return not abrupt


def allocate_ports(names=('core', 'runtime', 'debug', 'box', 'mock', 'mock_box', 'mock_rag')):
    # Keep reservations open together so this Job never selects the same port twice.
    with ExitStack() as reservations:
        ports = {}
        for name in names:
            listener = reservations.enter_context(socket.socket())
            listener.bind(('127.0.0.1', 0))
            ports[name] = listener.getsockname()[1]
        return ports


def host_wheel_index(private, wheelhouse):
    """Publish a private, file-based PEP 503 index for the OSS installer."""
    from packaging.utils import parse_wheel_filename

    index = private / 'wheel-index'
    index.mkdir()
    entries = {}
    for wheel in sorted(wheelhouse.glob('*.whl')):
        package, _, _, _ = parse_wheel_filename(wheel.name)
        with wheel.open('rb') as contents:
            digest = file_digest(contents, 'sha256').hexdigest()
        href = escape(f'{wheel.resolve().as_uri()}#sha256={digest}', quote=True)
        entries.setdefault(package, []).append(f'<a href="{href}">{escape(wheel.name)}</a>')
    for package, links in entries.items():
        destination = index / package
        destination.mkdir()
        (destination / 'index.html').write_text('\n'.join(links) + '\n')
    return index.as_uri() + '/'


def host_environment(private, wheelhouse):
    """Remove ambient credentials and use only prefetched dependency wheels."""
    home = private / 'home'
    home.mkdir(mode=0o700)
    scratch = private / 'tmp'
    scratch.mkdir(mode=0o700)
    # Control tools and trusted fixture scripts only: Host Box is not a sandbox.
    # These proxy settings are defense in depth for cooperative HTTP clients,
    # not an operating-system network isolation boundary.
    proxy = 'http://127.0.0.1:9'
    loopback = '127.0.0.1,localhost,::1'
    keep = ('PATH', 'LANG', 'LC_ALL', 'LC_CTYPE', 'TZ')
    env = {name: os.environ[name] for name in keep if name in os.environ}
    env.update(
        HOME=str(home),
        TMPDIR=str(scratch),
        PIP_CONFIG_FILE=os.devnull,
        PIP_DISABLE_PIP_VERSION_CHECK='1',
        LANGBOT_PLUGIN_PYPI_INDEX_URL=host_wheel_index(private, wheelhouse),
        UV_OFFLINE='1',
        ANONYMIZED_TELEMETRY='False',
        HTTP_PROXY=proxy,
        HTTPS_PROXY=proxy,
        ALL_PROXY=proxy,
        NO_PROXY=loopback,
        http_proxy=proxy,
        https_proxy=proxy,
        all_proxy=proxy,
        no_proxy=loopback,
    )
    return env


class OwnedProcesses:
    """Track the CI stack's services, their commands, and their open logs."""

    def __init__(self, root, private, env, *, stop_timeout):
        self.root = root
        self.private = private
        self.env = env
        self.stop_timeout = stop_timeout
        self.processes = []
        self.logs = []
        self.services = {}

    def start(self, name, command, *, extra_env=None):
        log = (self.root / f'{name}.log').open('a')
        self.logs.append(log)
        env = self.env | extra_env if extra_env else self.env
        if env.get('LANGBOT_PERF_DIR') and name in {'runtime', 'core', 'box'}:
            env = dict(env, LANGBOT_PERF_ROLE=name)
        process = subprocess.Popen(
            command, cwd=self.private, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True
        )
        self.processes.append(process)
        self.services[name] = (process, command)
        return process.pid

    def restart(self, name, timeout):
        process, command = self.services[name]
        stop_owned_process(process, min(self.stop_timeout, timeout))
        self.processes.remove(process)
        return self.start(name, command)

    def close(self):
        # A failed wait must not strand sibling services or their logs.
        with ExitStack() as cleanup:
            for log in self.logs:
                cleanup.callback(log.close)
            for process in self.processes:
                cleanup.callback(stop_owned_process, process, self.stop_timeout)
