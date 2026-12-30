"""Time a 64 MiB file and an 8 MiB change through the SDK's automatic JuiceFS mounts."""

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import tempfile
import time
from unittest.mock import patch

import boto3

from langbot_plugin.box.juicefs_workspace import JuiceFSWorkspace
from langbot_plugin.box.workspace_storage import durable_owner
from langbot_plugin.entities.io.context import ActionContext
from scripts.probes.box_lazy_workspace import elapsed, get_bytes, metadata_store, mounted, object_store, run


@contextmanager
def owner_view(root, generation):
    ctx = ActionContext(instance_uuid='io-probe', workspace_uuid='sample', placement_generation=generation)
    owner = durable_owner(ctx, 'assistant')
    with patch.dict(os.environ, LANGBOT_BOX_JUICEFS_ROOT=str(root)):
        volume = JuiceFSWorkspace.from_mount(owner, generation)
        try:
            volume.acquire(96, 4096)
            yield volume.files
        finally:
            volume.close()
    if (root / owner).is_mount():
        raise RuntimeError('The unmounted owner still has a local client')


def check_file(path, expected):
    with path.open('rb') as stream:
        if hashlib.file_digest(stream, 'sha256').digest() != expected:
            raise RuntimeError('File digest mismatch')


def trial(root, generation, payload, expected, store):
    # A single object with a verified local copy is a favorable eager baseline.
    path = root / 'copy.bin'
    start = time.monotonic()
    store.download_file('workspace-probe', 'baseline.bin', str(path))
    check_file(path, expected)
    baseline_ms = elapsed(start)
    path.unlink()
    delta = os.urandom(8 * 1024**2)
    start = time.monotonic()
    with owner_view(root, generation) as files:
        ready_ms = elapsed(start)
        with (files / 'source.bin').open('rb') as stream:
            if stream.read(4096) != payload[:4096]:
                raise RuntimeError('Prefix mismatch')
        prefix_ms, prefix_get = elapsed(start), get_bytes(files.parent)
        if not 0 < prefix_get < len(payload):
            raise RuntimeError('Expected a sparse cold read')
        check_file(files / 'source.bin', expected)
        full_ms, full_get = elapsed(start), get_bytes(files.parent)
        changed = time.monotonic()
        with (files / 'delta.tmp').open('wb') as stream:
            stream.write(delta)
            stream.flush()
            os.fsync(stream.fileno())
        (files / 'delta.tmp').replace(files / 'delta.bin')
        published_ms = elapsed(changed)
    closed_ms = elapsed(changed)
    start = time.monotonic()
    with owner_view(root, generation + 1) as files:
        if (files / 'delta.bin').read_bytes() != delta or (files / 'delta.tmp').exists():
            raise RuntimeError('Incomplete publication after a cold remount')
        verified_ms = elapsed(start)
    return dict(
        baseline_ms=baseline_ms,
        ready_ms=ready_ms,
        prefix_ms=prefix_ms,
        prefix_get_bytes=prefix_get,
        full_ms=full_ms,
        full_get_bytes=full_get,
        published_ms=published_ms,
        published_and_closed_ms=closed_ms,
        remount_verify_ms=verified_ms,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--work-dir', type=Path, required=True)
    parser.add_argument('--juicefs', type=Path, required=True)
    parser.add_argument('--postgres-image', required=True)
    parser.add_argument('--minio-image', required=True)
    parser.add_argument('--rounds', type=int, default=3)
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error('--rounds must be positive')
    work = Path(tempfile.mkdtemp(dir=args.work_dir, prefix='owner-io-')).resolve()
    root = work / 'mounts'
    root.mkdir(mode=0o700)
    binary = str(args.juicefs.resolve(strict=True))
    creds = dict(MINIO_ROOT_USER='probe', MINIO_ROOT_PASSWORD=secrets.token_hex(24))
    with metadata_store(args.postgres_image, work) as meta, object_store(args.minio_image, creds) as bucket:
        run(
            binary,
            'format',
            '--storage',
            'minio',
            '--bucket',
            bucket,
            meta.url,
            'owner-io',
            env=dict(
                os.environ, **meta.env, ACCESS_KEY=creds['MINIO_ROOT_USER'], SECRET_KEY=creds['MINIO_ROOT_PASSWORD']
            ),
            capture_output=True,
        )
        store = boto3.client(
            's3',
            endpoint_url=bucket.rsplit('/', 1)[0],
            aws_access_key_id=creds['MINIO_ROOT_USER'],
            aws_secret_access_key=creds['MINIO_ROOT_PASSWORD'],
            region_name='us-east-1',
        )
        payload = os.urandom(64 * 1024**2)
        expected = hashlib.sha256(payload).digest()
        store.put_object(Bucket='workspace-probe', Key='baseline.bin', Body=payload)
        opts = ['--entry-cache=0s', '--dir-entry-cache=0s', '--attr-cache=0s', '--cache-size=0']
        with (
            mounted(binary, meta, work, 'admin', mount_options=opts) as admin,
            patch.dict(
                os.environ,
                **meta.env,
                LANGBOT_BOX_JUICEFS_ADMIN=str(admin),
                LANGBOT_BOX_JUICEFS_META_URL=meta.url,
                LANGBOT_BOX_JUICEFS_BIN=binary,
                LANGBOT_BOX_JUICEFS_AUTO='1',
            ),
        ):
            start = time.monotonic()
            with owner_view(root, 1) as files:
                provisioned_ms = elapsed(start)
                (files / 'source.bin').write_bytes(payload)
            seed_ms = elapsed(start)
            rows = [trial(root, 2 + 2 * index, payload, expected, store) for index in range(args.rounds)]
    # Never traverse a still-mounted filesystem on failure.
    shutil.rmtree(work)
    print(json.dumps(dict(provisioned_ms=provisioned_ms, seed_ms=seed_ms, trials=rows), indent=2))


if __name__ == '__main__':
    main()
