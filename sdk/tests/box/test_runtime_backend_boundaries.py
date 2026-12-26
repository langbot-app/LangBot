"""Keep runtime decisions on the backend capability protocol."""

import ast
import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Literal, get_args, get_origin
from unittest.mock import Mock

import pytest

from langbot_plugin.box.backend import (
    BaseSandboxBackend,
    CLISandboxBackend,
    DockerBackend,
)
from langbot_plugin.box.e2b_backend import E2BSandboxBackend
from langbot_plugin.box.errors import BoxSessionNotFoundError
from langbot_plugin.box.host_backend import HostProcessBackend
from langbot_plugin.box.models import BoxSpec
from langbot_plugin.box.nsjail_backend import NsjailBackend
from langbot_plugin.box.opensandbox_backend import OpenSandboxBackend
from langbot_plugin.box.provider_registry import ProviderRegistry
from langbot_plugin.box.runtime import BoxRuntime
from langbot_plugin.box.session_registry import _RuntimeSession
from langbot_plugin.box.session_registry import SessionRegistry

BOX = Path(__file__).parents[2] / "src/langbot_plugin/box"
RUNTIME_MODULES = (
    "capacity.py",
    "runtime_admission.py",
    "durable_workspaces.py",
    "managed_e2b_lifecycle.py",
    "managed_recovery.py",
    "usage.py",
    "usage_checkpoint.py",
    "workspace_binding.py",
    "session_registry.py",
    "turn_holds.py",
    "session_acquisition.py",
    "runtime_files.py",
    "runtime_processes.py",
    "runtime_diagnostics.py",
    "runtime.py",
)
CONCRETE = {
    "CLISandboxBackend",
    "DockerBackend",
    "NsjailBackend",
    "HostProcessBackend",
    "E2BSandboxBackend",
    "OpenSandboxBackend",
}
BACKEND_NAMES = {
    name
    for variant in get_args(BoxSpec.model_fields["backend"].annotation)
    if get_origin(variant) is Literal
    for name in get_args(variant)
}


def _symbol(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _backend_name(node):
    return isinstance(node, ast.Attribute) and (
        node.attr == "backend_name"
        or (node.attr == "name" and _symbol(node.value).endswith("backend"))
    )


def _backend_literal(node):
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return any(_backend_literal(item) for item in node.elts)
    return isinstance(node, ast.Constant) and node.value in BACKEND_NAMES


def _violations(source):
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call) and len(node.args) == 2:
            target, arg = node.args
            if _symbol(node.func) == "isinstance" and any(
                _symbol(part) in CONCRETE for part in ast.walk(arg)
            ):
                yield node.lineno, "concrete backend"
            if _symbol(node.func) == "hasattr" and (
                _symbol(target).endswith("backend")
                or isinstance(arg, ast.Constant)
                and arg.value
                in {
                    "configure",
                    "inspect_template",
                    "start_managed_session",
                    "start_managed_process",
                    "delete_durable_workspace",
                    "check_workspace_quota",
                }
            ):
                yield node.lineno, "backend attribute probe"
        if isinstance(node, ast.Compare):
            left = node.left
            for op, right in zip(node.ops, node.comparators):
                if isinstance(op, (ast.Eq, ast.NotEq, ast.In, ast.NotIn)) and (
                    (_backend_name(left) and _backend_literal(right))
                    or (_backend_name(right) and _backend_literal(left))
                ):
                    yield node.lineno, "backend name dispatch"
                left = right
        if (
            isinstance(node, ast.Attribute)
            and node.attr == "start_managed_process"
            and isinstance(node.value, ast.Call)
            and _symbol(node.value.func) == "type"
        ):
            yield node.lineno, "managed process reflection"


@pytest.mark.parametrize("module", RUNTIME_MODULES)
def test_runtime_uses_backend_capabilities(module):
    assert list(_violations((BOX / module).read_text(encoding="utf-8"))) == []


def test_all_wire_backend_names_guard_dispatch():
    assert {"e2b", "opensandbox", "docker", "nsjail", "host"} <= BACKEND_NAMES
    for name in BACKEND_NAMES:
        for target in ("resume.info.backend_name", "existing.backend.name"):
            assert list(_violations(f"{target} == {name!r}")) == [
                (1, "backend name dispatch")
            ]


@pytest.mark.parametrize("backend", sorted(CONCRETE))
def test_concrete_backend_checks(backend):
    source = f"isinstance(session.backend, (Other, module.{backend}))"
    assert list(_violations(source)) == [(1, "concrete backend")]


@pytest.mark.parametrize(
    "source",
    [
        'hasattr(backend, "configure")',
        'hasattr(session.backend, "inspect_template")',
        'hasattr(b, "start_managed_session")',
        'hasattr(self._backend, "new_hook")',
        'backend.name == "docker"',
        '"e2b" != existing.backend.name',
        'owner_backend.name in {"docker", "nsjail"}',
        'session.backend.name not in ("host",)',
        'other == backend.name == "e2b"',
        "type(backend).start_managed_process",
        "type(session.backend).start_managed_process is not BaseSandboxBackend.start_managed_process",
    ],
)
def test_detects_dispatch(source):
    assert list(_violations(source))


def test_allows_metadata_and_policy_matching():
    source = """
config.get(backend.name, {})
storage.require_backend(backend.name)
logger.info("docker", backend.name)
backend.name == policy.required_backend
backend.name in registered
isinstance(backend, BaseSandboxBackend)
hasattr(os, "geteuid")
"""
    assert not list(_violations(source))


class MinimalBackend(BaseSandboxBackend):
    name = "minimal"

    async def is_available(self):
        return False

    async def start_session(self, spec):
        raise NotImplementedError

    async def stop_session(self, session):
        raise NotImplementedError

    async def exec(self, session, spec):
        raise NotImplementedError


LOCAL = {"supports_durable_local_workspace", "supports_workspace_checkpoints"}
CLI = {"supports_artifact_cache_mount", "supports_managed_processes"}
HOST = {"uses_host_windows_cleanup", "reports_host_shell", "supports_managed_processes"}
REMOTE = {
    "handles_workspace_quota_natively",
    "supports_template_inspection",
    "supports_managed_remote_lifecycle",
    "requires_connection_config_match_on_reuse",
    "supports_platform_allocation",
    "uses_remote_workspace",
    "supports_durable_workspace_deletion",
}


@pytest.mark.parametrize(
    ("factory", "expected"),
    [
        (MinimalBackend, set()),
        (lambda log: CLISandboxBackend(log, "cli", "cli"), CLI),
        (DockerBackend, CLI | LOCAL | {"supports_hard_resource_limits"}),
        (NsjailBackend, LOCAL | {"supports_managed_processes"}),
        (HostProcessBackend, HOST),
        (E2BSandboxBackend, REMOTE),
        (
            OpenSandboxBackend,
            {
                "uses_remote_workspace",
                "handles_workspace_quota_natively",
                "supports_managed_remote_lifecycle",
                "supports_platform_allocation",
            },
        ),
    ],
)
def test_capabilities(factory, expected):
    backend = factory(logging.getLogger(__name__))
    for flag in LOCAL | CLI | HOST | REMOTE | {"supports_hard_resource_limits"}:
        assert getattr(backend, flag) is (flag in expected), flag
    namespace = "local-files" if LOCAL <= expected else backend.name
    assert backend.durable_owner_namespace() == namespace


async def test_minimal_backend_defaults():
    backend = MinimalBackend(logging.getLogger(__name__))
    assert backend.configure({}) is None
    assert await backend.delete_durable_workspace("owner") is None
    with pytest.raises(NotImplementedError):
        await backend.inspect_template()


def _lease_session():
    return _RuntimeSession(
        info=SimpleNamespace(session_id="id", last_used_at=None),
        lock=asyncio.Lock(),
        backend=MinimalBackend(logging.getLogger(__name__)),
    )


@pytest.mark.parametrize("touch, pause", [(True, True), (False, True), (False, False)])
async def test_session_lease_releases_on_cancellation(touch, pause):
    session = _lease_session()
    registry = SessionRegistry()
    registry.live["id"] = session
    assert registry.lease("id") is session
    runtime = SimpleNamespace(_registry=registry, _schedule_managed_pause=Mock())
    with pytest.raises(asyncio.CancelledError):
        async with BoxRuntime._session_lease(
            runtime, session, touch=touch, schedule_pause=pause
        ):
            assert not registry.lock.locked()
            raise asyncio.CancelledError
    assert session.lease_count == 0
    assert (session.info.last_used_at is not None) is touch
    assert runtime._schedule_managed_pause.called is pause


async def test_session_lease_ignores_replaced_session():
    old = _lease_session()
    new = _lease_session()
    registry = SessionRegistry()
    registry.live["id"] = old
    runtime = SimpleNamespace(_registry=registry)
    assert registry.lease("id") is old
    registry.claim_execution(old)
    async with BoxRuntime._session_lease(runtime, old, touch=True):
        registry.live["id"] = new
        assert registry.lease("id") is new
        registry.claim_execution(new)
        with pytest.raises(BoxSessionNotFoundError):
            registry.claim_execution(old)
        assert not registry.finish_execution(old)
    assert old.lease_count == new.lease_count == 1
    assert old.active_exec_count == new.active_exec_count == 1


@pytest.mark.parametrize("factory", [SimpleNamespace, Mock])
async def test_unbound_runtime_delegates(factory):
    runtime = factory(
        admission_required=False,
        _box_config={},
        _backend=MinimalBackend(logging.getLogger(__name__)),
    )
    runtime._providers = ProviderRegistry(runtime, [runtime._backend], 60)
    assert await BoxRuntime.get_backend_info(runtime) == {
        "name": "minimal",
        "available": False,
    }
    assert BoxRuntime._reap_expired_admissions_locked(runtime) == []
    lock = BoxRuntime._durable_owner_lock(runtime, ("owner",))
    assert isinstance(lock, asyncio.Lock)
    assert BoxRuntime._durable_owner_lock(runtime, ("owner",)) is lock
