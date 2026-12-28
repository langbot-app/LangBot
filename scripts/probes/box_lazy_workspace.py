"""Compare eager materialization with a cold JuiceFS mount using a disposable local S3 service.

The fixture contains LocalAgent/ from the repository and deps/ with its Python packages.
Run with the interpreter matching those packages. Results include client startup and first use.
"""

import asyncio
import argparse
import contextlib
import hashlib
import http.client
import json
import os
import logging
import secrets
import shutil
import subprocess
import sys
import tarfile
import tempfile
from dataclasses import dataclass
import time
from pathlib import Path


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def elapsed(start):
    return round((time.monotonic() - start) * 1000, 2)


@contextlib.contextmanager
def container_service(image, port, credentials, command):
    container = run(
        'docker',
        'run',
        '--pull=never',
        '--detach',
        '--rm',
        '--publish',
        f'127.0.0.1::{port}',
        *(arg for key in credentials for arg in ('--env', key)),
        image,
        *command,
        env={**os.environ, **credentials},
        capture_output=True,
        text=True,
    ).stdout.strip()
    try:
        address = run('docker', 'port', container, f'{port}/tcp', capture_output=True, text=True).stdout.strip()
        yield container, address
    finally:
        run('docker', 'rm', '--force', container, stdout=subprocess.DEVNULL)


@dataclass
class Metadata:
    url: str
    env: dict


@contextlib.contextmanager
def metadata_store(image, parent):
    if not image:
        yield Metadata(f'sqlite3://{parent}/metadata.db', {})
        return
    password = secrets.token_hex(24)
    with container_service(image, 5432, {'POSTGRES_USER': 'probe', 'POSTGRES_PASSWORD': password}, []) as (
        cid,
        address,
    ):
        for _ in range(80):
            ready = subprocess.run(
                ['docker', 'exec', cid, 'pg_isready', '-h', '127.0.0.1', '-U', 'probe'],
                capture_output=True,
            )
            if ready.returncode == 0:
                break
            time.sleep(0.25)
        else:
            raise RuntimeError('PostgreSQL metadata service did not become ready')
        yield Metadata(f'postgres://probe@{address}/probe?sslmode=disable', {'META_PASSWORD': password})


@contextlib.contextmanager
def object_store(image, credentials):
    with container_service(image, 9000, credentials, ['server', '/data']) as (_, address):
        for _ in range(100):
            conn = http.client.HTTPConnection(address, timeout=1)
            try:
                conn.request('GET', '/minio/health/ready')
                if conn.getresponse().status == 200:
                    break
            except OSError:
                pass
            finally:
                conn.close()
            time.sleep(0.1)
        else:
            raise RuntimeError('The disposable object store did not become ready')
        yield f'http://{address}/workspace-probe'


@contextlib.contextmanager
def mounted(binary, meta, parent, name, *, mount_options=()):
    target = parent / name
    target.mkdir()
    started = time.monotonic()
    with (parent / (name + '.log')).open('w') as log:
        process = subprocess.Popen(
            [
                binary,
                'mount',
                '--no-usage-report',
                '--cache-dir',
                str(parent / (name + '-cache')),
                *mount_options,
                meta.url,
                str(target),
            ],
            env={**os.environ, **meta.env},
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            while not os.path.ismount(target):
                if process.poll() is not None or elapsed(started) > 30000:
                    raise RuntimeError(f'Failed mounting {name}. See {log.name}')
                time.sleep(0.02)
            yield target
        finally:
            for retry in range(20):
                if not os.path.ismount(target):
                    break
                unmount = subprocess.run(['fusermount3', '-u', str(target)], capture_output=True)
                if unmount.returncode == 0:
                    break
                if retry == 19 or b'busy' not in unmount.stderr.lower():
                    raise RuntimeError(f'Could not unmount {target}: {unmount.stderr!r}')
                time.sleep(0.1)
            if process.poll() is None:
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.terminate()
                    process.wait(timeout=10)
            if os.path.ismount(target):
                raise RuntimeError(f'Mount remains at {target}')


# -I -S prevents an ambient SDK or site-packages from satisfying the import.
TASK = """
import sys
from pathlib import Path
root = Path.cwd()
sys.path[:0] = [str(root / 'LocalAgent'), str(root / 'deps')]
from pkg.config import parse_model_config
from langbot_plugin.api.entities.builtin.platform.message import MessageChain, Plain
models = parse_model_config({'primary': 'a', 'fallbacks': ['b', 'a', 'unknown']}, {'a', 'b'})
print(''.join(x.text for x in MessageChain([Plain(text=','.join(models))])))
"""


def first_command(path):
    result = run(sys.executable, '-I', '-S', '-B', '-c', TASK, cwd=path, capture_output=True, text=True)
    if result.stdout.strip() != 'a,b':
        raise RuntimeError('The command produced the wrong result')


_CONTROL_ENTRIES = {'.config-link', '.empty', '.remove-me'}


def tree_fingerprint(root):
    """Read each regular file once; include paths, links, empty directories, and executable bits."""
    digest = hashlib.sha256()
    total = count = 0

    def visit(directory):
        nonlocal total, count
        for entry in sorted(os.scandir(directory), key=lambda e: e.name):
            path = Path(entry.path)
            if directory == root and entry.name in _CONTROL_ENTRIES:
                continue
            rel = str(path.relative_to(root))
            if entry.is_symlink():
                record = ['link', rel, os.readlink(path)]
            elif entry.is_dir(follow_symlinks=False):
                record = ['dir', rel]
            elif entry.is_file(follow_symlinks=False):
                info = entry.stat(follow_symlinks=False)
                with path.open('rb') as contents:
                    leaf = hashlib.file_digest(contents, 'sha256').hexdigest()
                total += info.st_size
                count += 1
                record = ['file', rel, bool(info.st_mode & 0o111), leaf]
            else:
                raise ValueError(f'Unsupported fixture entry: {rel}')
            digest.update(json.dumps(record).encode() + b'\n')
            if record[0] == 'dir':
                visit(path)

    visit(root)
    return {'digest': digest.hexdigest(), 'logical_bytes': total, 'files': count}


def get_bytes(mount):
    for line in (mount / '.stats').read_text().splitlines():
        key, _, value = line.partition(' ')
        if key == 'juicefs_object_request_data_bytes_GET':
            return int(float(value))
    raise RuntimeError('Missing JuiceFS object GET byte counter')


def check_dense(workspace, expected):
    if tree_fingerprint(workspace) != expected:
        raise RuntimeError('Restored workspace differs from the source')


def trial(binary, meta, parent, index, mode, expected, *, mount_options=(), delta_bytes=32):
    name = f'{index}-{mode}'
    started = time.monotonic()
    with mounted(binary, meta, parent, name, mount_options=mount_options) as mount:
        mount_ms = elapsed(started)
        remote = mount / 'workspace'
        workspace = remote
        if mode == 'eager':
            workspace = parent / (name + '-copy')
            shutil.copytree(remote, workspace, symlinks=True)
        prepared_ms = elapsed(started)
        first_command(workspace)
        first_result_ms = elapsed(started)

        sparse_bytes = get_bytes(mount)
        if mode == 'lazy' and not 0 < sparse_bytes < expected['logical_bytes']:
            raise RuntimeError('Sparse command did not demonstrate partial transfer on the cold client')
        check_dense(workspace, expected)
        full_result_ms = elapsed(started)
        full_bytes = get_bytes(mount)
        marker = '.probe-result'
        data = os.urandom(delta_bytes)
        changed = time.monotonic()
        (workspace / (marker + '.tmp')).write_bytes(data)
        (workspace / (marker + '.tmp')).replace(workspace / marker)
        (workspace / '.remove-me').unlink()
        if mode == 'eager':
            # Publish the known delta. No full-tree scan cost is charged to this baseline.
            shutil.copy2(workspace / marker, remote / marker)
            (remote / '.remove-me').unlink()
    settled_ms = elapsed(changed)
    verifying = time.monotonic()
    with mounted(binary, meta, parent, name + '-verify', mount_options=mount_options) as verify:
        view = verify / 'workspace'
        if (view / marker).read_bytes() != data or (view / '.remove-me').exists():
            raise RuntimeError('Remounted workspace has a stale or missing change')
        remount_read_ms = elapsed(verifying)
        if os.readlink(view / '.config-link') != 'LocalAgent/pkg/config.py' or not (view / '.empty').is_dir():
            raise RuntimeError('Lost symlink or empty directory')
        (view / marker).unlink()
        (view / '.remove-me').touch()
    if mode == 'eager':
        shutil.rmtree(workspace)
    return dict(
        mode=mode,
        mount_ms=mount_ms,
        ready_ms=prepared_ms,
        first_result_ms=first_result_ms,
        change_and_unmount_ms=settled_ms,
        remount_read_ms=remount_read_ms,
        full_result_ms=full_result_ms,
        first_result_get_bytes=sparse_bytes,
        full_result_get_bytes=full_bytes,
    )


async def sandbox_write(folder, parent, cgroup_parent):
    """Use the in-tree backend against the mounted worktree without passing its store credentials."""
    from langbot_plugin.box.models import BoxSpec
    from langbot_plugin.box.nsjail_backend import NsjailBackend

    backend = NsjailBackend(logging.getLogger('lazy-workspace'), base_dir=str(parent / 'jails'))
    backend.configure({'cgroup_v1_parent': cgroup_parent})
    if not await backend.probe_available():
        raise RuntimeError('nsjail readiness failed')
    spec = BoxSpec(
        session_id='lazy-workspace-check',
        host_path=str(folder),
        network='off',
        cmd='test ! -e /dev/fuse && test -z "$SECRET_KEY" && sha256sum LocalAgent/manifest.yaml > .jail-digest',
        memory_mb=128,
        pids_limit=32,
    )
    session = await backend.start_session(spec)
    try:
        result = await backend.exec(session, spec)
        if not result.ok:
            raise RuntimeError(f'nsjail workspace check failed: {result.stderr}')
    finally:
        await backend.stop_session(session)


def packed_trial(store, archive_digest, parent, index, expected):
    """A single-object baseline avoids charging eager recovery for thousands of FUSE lookups."""
    started = time.monotonic()
    restored = parent / f'packed-{index}'
    restored.mkdir()
    archive = parent / 'download.tar.gz'
    store.download_file('workspace-probe', 'probe-baseline.tar.gz', str(archive))
    with archive.open('rb') as contents:
        if hashlib.file_digest(contents, 'sha256').digest() != archive_digest:
            raise RuntimeError('Snapshot digest mismatch')
    with tarfile.open(archive) as reader:
        reader.extractall(restored, filter='data')
    ready_ms = elapsed(started)
    first_command(restored)
    row = dict(mode='packed', ready_ms=ready_ms, first_result_ms=elapsed(started))
    check_dense(restored, expected)
    row.update(
        full_result_ms=elapsed(started),
        first_result_get_bytes=archive.stat().st_size,
        full_result_get_bytes=archive.stat().st_size,
    )
    shutil.rmtree(restored)
    archive.unlink()
    return row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--fixture', type=Path, required=True)
    parser.add_argument('--work-dir', type=Path, required=True)
    parser.add_argument('--juicefs', default='juicefs')
    parser.add_argument('--minio-image', required=True, help='Already installed MinIO Docker image or image ID.')
    parser.add_argument('--postgres-image', help='Use a separate PostgreSQL metadata service instead of SQLite.')
    parser.add_argument('--rounds', type=int, default=4)
    parser.add_argument('--strict-client', action='store_true', help='Disable JuiceFS metadata caches as Box requires')
    parser.add_argument('--delta-bytes', type=int, default=32, help='Bytes to publish and verify on a fresh client')
    parser.add_argument(
        '--check-nsjail', action='store_true', help='Verify the mounted workspace through the real SDK backend'
    )
    parser.add_argument('--cgroup-v1-parent', default='', help='Existing delegated cgroup for nsjail')
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error('--rounds must be positive')
    if not 1 <= args.delta_bytes <= 64 * 1024**2:
        parser.error('--delta-bytes must be between 1 byte and 64 MiB')
    mount_options = ('--entry-cache=0s', '--dir-entry-cache=0s', '--attr-cache=0s') if args.strict_client else ()
    if args.work_dir.resolve().is_relative_to(args.fixture.resolve()):
        parser.error('--work-dir must be outside the fixture to avoid copying the probe into itself')
    if _CONTROL_ENTRIES.intersection(p.name for p in args.fixture.iterdir()):
        parser.error('Fixture contains reserved probe entries')
    expected = tree_fingerprint(args.fixture)
    first_command(args.fixture)
    parent = Path(tempfile.mkdtemp(prefix='juicefs-probe-', dir=args.work_dir)).resolve()
    env = dict(MINIO_ROOT_USER='probe', MINIO_ROOT_PASSWORD=secrets.token_hex(24))
    rows = []
    print(f'Probe directory: {parent}', file=sys.stderr, flush=True)
    with metadata_store(args.postgres_image, parent) as meta, object_store(args.minio_image, env) as bucket:
        run(
            args.juicefs,
            'format',
            '--storage',
            'minio',
            '--bucket',
            bucket,
            meta.url,
            'workspace-probe',
            env=dict(os.environ, **meta.env, ACCESS_KEY=env['MINIO_ROOT_USER'], SECRET_KEY=env['MINIO_ROOT_PASSWORD']),
            stdout=sys.stderr,
        )
        with mounted(args.juicefs, meta, parent, 'seed', mount_options=mount_options) as first:
            ws = first / 'workspace'
            shutil.copytree(args.fixture, ws, symlinks=True)
            (ws / '.config-link').symlink_to('LocalAgent/pkg/config.py')
            (ws / '.empty').mkdir()
            (ws / '.remove-me').touch()
        # A new client must work with none of the publishing client's cached blocks.
        shutil.rmtree(parent / 'seed-cache')
        if args.check_nsjail:
            with mounted(args.juicefs, meta, parent, 'jail-write', mount_options=mount_options) as view:
                asyncio.run(sandbox_write(view / 'workspace', parent, args.cgroup_v1_parent))
            with mounted(args.juicefs, meta, parent, 'jail-verify', mount_options=mount_options) as view:
                expected_jail_digest = hashlib.sha256(
                    (args.fixture / 'LocalAgent/manifest.yaml').read_bytes()
                ).hexdigest()
                marker = view / 'workspace/.jail-digest'
                if marker.read_text().split()[0] != expected_jail_digest:
                    raise RuntimeError('Sandbox write did not survive remount')
                marker.unlink()

        import boto3

        store = boto3.client(
            's3',
            endpoint_url=bucket.rsplit('/', 1)[0],
            aws_access_key_id=env['MINIO_ROOT_USER'],
            aws_secret_access_key=env['MINIO_ROOT_PASSWORD'],
            region_name='us-east-1',
        )
        # A distinct object in the test bucket, never inside JuiceFS's own volume prefix.
        archive = parent / 'fixture.tar.gz'
        with tarfile.open(archive, 'w:gz', compresslevel=3) as writer:
            writer.add(args.fixture, arcname='.')
        with archive.open('rb') as contents:
            archive_digest = hashlib.file_digest(contents, 'sha256').digest()
        store.upload_file(str(archive), 'workspace-probe', 'probe-baseline.tar.gz')
        archive_bytes = archive.stat().st_size
        for i in range(args.rounds):
            order = ('packed', 'lazy', 'eager') if i % 2 == 0 else ('eager', 'lazy', 'packed')
            for mode in order:
                if mode == 'packed':
                    row = packed_trial(store, archive_digest, parent, i, expected)
                else:
                    row = trial(
                        args.juicefs,
                        meta,
                        parent,
                        i,
                        mode,
                        expected,
                        mount_options=mount_options,
                        delta_bytes=args.delta_bytes,
                    )
                rows.append(row)
                print(json.dumps(row), file=sys.stderr, flush=True)
    # Only the directory allocated by mkdtemp is removed, after every mount exits.
    shutil.rmtree(parent)
    print(
        json.dumps(
            {
                'fixture': expected,
                'metadata': 'postgres' if args.postgres_image else 'sqlite',
                'archive_bytes': archive_bytes,
                'strict_client': args.strict_client,
                'delta_bytes': args.delta_bytes,
                'nsjail_checked': args.check_nsjail,
                'trials': rows,
            },
            indent=2,
        )
    )


if __name__ == '__main__':
    main()
