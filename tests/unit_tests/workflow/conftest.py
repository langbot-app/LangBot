import contextlib
from types import SimpleNamespace

import pytest

from langbot.pkg.api.application.execution import ExecutionAPI
from langbot.pkg.api.application.workflow_operations import bind
from langbot.pkg.workflow import access


@pytest.fixture(autouse=True)
def execution_api(monkeypatch):
    """Bind the bare runtimes of these tests; their doubles have no Workspace placement."""

    @contextlib.asynccontextmanager
    async def scope(self, context):
        yield

    async def invoke(ap, runtime, action, payload=None, *, message=None):
        if not hasattr(runtime, 'execution_context'):
            runtime.execution_context = SimpleNamespace(workspace_uuid='w', bot_uuid='b')
        bind(ap, runtime)
        return await runtime.api(action, payload or {}, message or {})

    monkeypatch.setattr(ExecutionAPI, '_workflow_scope', scope)
    monkeypatch.setattr(access, 'invoke', invoke)
