"""Load contract fixtures from integrity-checked official plugin source."""

import ast
import hashlib
import importlib.util
import json
import os
from pathlib import Path

import pytest
from langbot_plugin.api.entities.builtin.runner.context import RunnerContext


SOURCE_LOCK = Path(__file__).resolve().parents[1] / 'fixtures' / 'legacy_plugin_identity_sources.json'


def verified_plugin_root(*, files_key: str = 'files') -> Path:
    """Allow optional local execution, but never skip an explicitly provisioned source."""
    configured = os.environ.get('LANGBOT_LEGACY_PLUGIN_ROOT')
    if configured is None:
        configured = str(Path(__file__).resolve().parents[2] / 'plugins')
        if not Path(configured).is_dir():
            pytest.skip('official plugin sources are only available in the source checkout')
    if not configured.strip():
        pytest.fail('LANGBOT_LEGACY_PLUGIN_ROOT is set but empty', pytrace=False)
    root = Path(configured).resolve()
    lock = json.loads(SOURCE_LOCK.read_text())
    verify_hashes = lock.get('revision') != 'in-tree'
    for relative, expected in lock[files_key].items():
        path = root / relative
        if not path.resolve().is_relative_to(root) or not path.is_file():
            pytest.fail(f'Official plugin fixture is missing or outside its root: {relative}', pytrace=False)
        if verify_hashes:
            actual = hashlib.sha256(path.read_bytes()).hexdigest()
            if actual != expected:
                pytest.fail(
                    f'Official plugin fixture hash mismatch: {relative}; expected {lock["repository"]}@{lock["revision"]}',
                    pytrace=False,
                )
    return root


def load_identity_helper(root: Path, folder: str, method: str, error_name: str):
    """Execute actual identity code and its error class without vendor client I/O."""
    plugin = root / 'Runner' / folder
    path = plugin / 'components/runner/default.py'
    tree = ast.parse(path.read_text())
    runner_classes = [node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == 'DefaultRunner']
    assert len(runner_classes) == 1, f'{path}: expected one DefaultRunner'
    methods = [node for node in runner_classes[0].body if isinstance(node, ast.FunctionDef) and node.name == method]
    assert len(methods) == 1, f'{path}: expected one {method}'
    client_path = plugin / 'pkg' / f'{folder.removesuffix("-agent")}_client.py'
    client_tree = ast.parse(client_path.read_text())
    errors = [node for node in client_tree.body if isinstance(node, ast.ClassDef) and node.name == error_name]
    assert len(errors) == 1, f'{client_path}: expected one {error_name}'

    def load_module(name):
        path = plugin / 'pkg' / f'{name}.py'
        spec = importlib.util.spec_from_file_location(f'identity_contract_{folder.replace("-", "_")}_{name}', path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    namespace = {'RunnerContext': RunnerContext, 'scoped_identity': load_module('scoped_identity').scoped_identity}
    if any(isinstance(node, ast.Name) and node.id == 'scheduled_session' for node in ast.walk(methods[0])):
        namespace['scheduled_session'] = load_module('scheduled_input').scheduled_session
    exec(compile(ast.Module(body=errors, type_ignores=[]), str(client_path), 'exec'), namespace)
    exec(compile(ast.Module(body=methods, type_ignores=[]), str(path), 'exec'), namespace)
    return namespace[method], namespace[error_name]
