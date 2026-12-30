"""Keep Core on the public Box SDK surface."""

import ast
from pathlib import Path
import subprocess
import sys

_ROOT = Path(__file__).resolve().parents[3]
_BOX = 'langbot_plugin.box'
_PUBLIC = {_BOX} | {
    f'{_BOX}.{name}' for name in ('__init__', 'async_utils', 'client', 'errors', 'models', 'protocol', 'security')
}
_LEGACY = {('src/langbot/pkg/box/checkpoints.py', 'langbot_plugin.box.workspace_checkpoint')}


def _violations(path: str, source: str) -> list[str]:
    violations = []
    for node in ast.walk(ast.parse(source, filename=path)):
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            # Relative dots are stored separately in node.level. Check the same
            # SDK prefix at any depth, including imports inside functions.
            if node.module in ('langbot_plugin', _BOX):
                modules = [f'{node.module}.{alias.name}' for alias in node.names]
            else:
                modules = [node.module or '']
        else:
            continue
        for module in modules:
            if module.startswith(f'{_BOX}.') and module not in _PUBLIC and (path, module) not in _LEGACY:
                violations.append(f'{path}:{node.lineno} -> {module}')
    return violations


def test_core_uses_only_public_box_sdk_modules():
    violations = []
    for path in sorted((_ROOT / 'src/langbot').rglob('*.py')):
        violations.extend(_violations(path.relative_to(_ROOT).as_posix(), path.read_text(encoding='utf-8')))
    assert not violations, '\n' + '\n'.join(violations)


def test_legacy_sdk_can_load_core_without_the_workspace_api():
    # Exercise fresh imports without changing the SDK modules held by other tests.
    script = """
import pytest
from langbot_plugin.box import client
from langbot_plugin.box.errors import BoxValidationError

for name in ('workspace_profiles', 'WorkspaceOperation', 'WORKSPACE_FILE_LIMIT'):
    if hasattr(client, name):
        delattr(client, name)

from langbot.pkg.api.application.assistant_operations import operations
from langbot.pkg.box import assistant, service
from langbot.pkg.box.backend_policy import workspace_storage

assert assistant.AssistantSandbox and service.BoxService
assert workspace_storage({}).supports_checkpoints('docker')
assert workspace_storage({}).mismatch(['juicefs_workspace'])
assert workspace_storage({'workspace_storage': {'provider': 'juicefs'}}).mounted
assert workspace_storage({'workspace_storage': {'provider': 'opensandbox'}}).volume_backend == 'opensandbox'
versions = next(op for op in operations() if op.operation_id == 'assistant.sandbox.versions')
with pytest.raises(BoxValidationError, match='Upgrade the Box SDK'):
    versions.input_type.model_validate({'action': 'list'})
"""
    subprocess.run([sys.executable, '-c', script], check=True, cwd=_ROOT)


def test_boundary_checks_aliases_nested_imports_and_exact_legacy_exception():
    source = """from langbot_plugin import box
from langbot_plugin.box.models import BoxSpec
def nested():
    import os, langbot_plugin.box.runtime as runtime
    from ..langbot_plugin.box.server import handler
    from langbot_plugin.box import client, e2b_backend as backend
    from langbot_plugin.box import workspace_checkpoint as codec
    from langbot_plugin.box.client.private import helper
"""
    path = 'src/langbot/pkg/box/checkpoints.py'
    assert _violations(path, source) == [
        f'{path}:4 -> langbot_plugin.box.runtime',
        f'{path}:5 -> langbot_plugin.box.server',
        f'{path}:6 -> langbot_plugin.box.e2b_backend',
        f'{path}:8 -> langbot_plugin.box.client.private',
    ]
    assert _violations('other.py', 'from langbot_plugin.box import workspace_checkpoint') == [
        'other.py:1 -> langbot_plugin.box.workspace_checkpoint'
    ]
