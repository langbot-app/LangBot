"""Release identity, template integrity and local CLI compatibility."""

import json
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import pytest

from langbot.pkg.agent.runner.runtime_catalog import harness_catalog
from scripts.build.sign_runtime_harnesses import build, verify


def test_only_reviewed_templates_are_signed(monkeypatch, tmp_path: Path):
    key = Ed25519PrivateKey.generate()
    unrelated = Ed25519PrivateKey.generate().public_key()
    folder = tmp_path / 'release'
    monkeypatch.setenv('LANGBOT_HARNESS_DIR', str(tmp_path))
    (tmp_path / 'codex.json').write_text('{"id":"codex","protocol":"line-v1","command":"other","args":[]}')
    with pytest.raises(InvalidSignature):
        build(folder, 'issuer', key, unrelated)
    assert not folder.exists()
    build(folder, 'issuer', key, key.public_key())
    monkeypatch.setenv('LANGBOT_HARNESS_DIR', str(folder))
    specs = harness_catalog()
    assert {name: (s.command, tuple(s.args)) for name, s in specs.items()} == {
        'codex': ('codex-acp', ()),
        'claude-code': ('claude-agent-acp', ()),
        'opencode': ('opencode', ('acp',)),
        'gemini': ('gemini', ('--acp',)),
        'kimi': ('kimi', ('acp',)),
        'antigravity': ('agy', ('acp',)),
    }
    assert all(s.protocol == 'acp-v1' for s in specs.values())
    assert all(s.signature and s.signature.key_id == 'issuer' for s in specs.values())
    with pytest.raises(ValueError):
        build(folder, 'issuer', key, key.public_key())
    with pytest.raises(ValueError):
        verify(folder, 'other', key.public_key())
    with pytest.raises(InvalidSignature):
        verify(folder, 'issuer', unrelated)
    path = folder / 'codex.json'
    changed = json.loads(path.read_text())
    changed['args'].append('--different')
    path.write_text(json.dumps(changed))
    with pytest.raises(ValueError):
        verify(folder, 'issuer', key.public_key())
    path.unlink()
    with pytest.raises(ValueError):
        verify(folder, 'issuer', key.public_key())
