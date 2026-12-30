"""Build or verify a static lbctl release directory. Signing material is read only from stdin."""

from __future__ import annotations

import argparse
import base64
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from langbot.pkg.entity.runtime_harness import HarnessSpec, Signature, builtin_harnesses


def canonical(spec: HarnessSpec) -> bytes:
    # Keep the field order in sync with lbctl internal/harness.Canonical.
    payload = {'id': spec.id, 'protocol': spec.protocol, 'command': spec.command, 'args': spec.args}
    return json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode()


def verify(directory: Path, key_id: str, public: Ed25519PublicKey):
    specs = builtin_harnesses()
    if {entry.name for entry in directory.iterdir()} != {name + '.json' for name in specs}:
        raise ValueError('Unexpected or missing release files')
    for name, expected in specs.items():
        path = directory / (name + '.json')
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 16384:
            raise ValueError('Invalid release file')
        spec = HarnessSpec.model_validate_json(path.read_bytes())
        if not spec.signature or spec.signature.key_id != key_id or canonical(spec) != canonical(expected):
            raise ValueError(f'Invalid release declaration for {name}')
        public.verify(base64.b64decode(spec.signature.value, validate=True), canonical(spec))


def build(directory: Path, key_id: str, key: Ed25519PrivateKey, public: Ed25519PublicKey):
    # Only the reviewed repository catalog is signed. Never read deployment overrides.
    if directory.exists():
        raise ValueError('Choose a new release directory')
    with TemporaryDirectory(dir=directory.parent) as stage:
        root = Path(stage)
        for name, spec in builtin_harnesses().items():
            signature = Signature(key_id=key_id, value=base64.b64encode(key.sign(canonical(spec))).decode())
            signed = spec.model_copy(update={'signature': signature})
            (root / (name + '.json')).write_text(signed.model_dump_json(indent=2) + '\n', encoding='utf-8')
        verify(root, key_id, public)
        root.rename(directory)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['build', 'verify'])
    parser.add_argument('directory', type=Path, help='Release directory for LANGBOT_HARNESS_DIR')
    parser.add_argument('--key-id', required=True)
    parser.add_argument(
        '--public-key', required=True, type=Path, help='Independently pinned Base64 Ed25519 public key file'
    )
    args = parser.parse_args()
    try:
        public = Ed25519PublicKey.from_public_bytes(
            base64.b64decode(args.public_key.read_bytes().strip(), validate=True)
        )
        if args.action == 'build':
            key = serialization.load_pem_private_key(sys.stdin.buffer.read(16384), password=None)
            if not isinstance(key, Ed25519PrivateKey):
                raise ValueError('Expected Ed25519 signing key')
            build(args.directory, args.key_id, key, public)
        else:
            verify(args.directory, args.key_id, public)
    except (OSError, TypeError, ValueError, InvalidSignature):
        parser.error('Release verification failed. Check the catalog, output directory, key ID and signing keys.')
    print(f'Verified {len(builtin_harnesses())} harnesses for {args.key_id}')


if __name__ == '__main__':
    main()
