"""Unit tests for core TaskContext, TaskWrapper, and AsyncTaskManager.

Tests exercise the real ``langbot.pkg.core.taskmgr`` module and
``LifecycleControlScope`` enum directly with deterministic ``asyncio.Event``
synchronization instead of fixed sleep delays or ``sys.modules`` reloading.
"""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import json
from unittest.mock import Mock, patch

import pytest

import langbot.pkg.core.taskmgr as taskmgr_module
from langbot.pkg.api.application.contracts import ApplicationAPIError, ApplicationAPIException
from langbot.pkg.api.authz import PermissionDeniedError
from langbot.pkg.core.entities import LifecycleControlScope
from langbot.pkg.core.errors import TaskCapacityError
from langbot.pkg.core.taskmgr import AsyncTaskManager, TaskContext, TaskWrapper
from langbot.pkg.utils.bounded_executor import current_blocking_work_scope


def create_mock_app(*, stopping: bool = False) -> Mock:
    """Create a minimal Application stub for AsyncTaskManager tests."""
    mock_app = Mock()
    mock_app.stopping = stopping
    mock_app.event_loop = asyncio.get_running_loop()
    mock_app.instance_config = Mock()
    mock_app.instance_config.data = {
        'system': {
            'task_retention': {
                'completed_limit': 200,
            }
        }
    }
    mock_app.persistence_mgr = None
    return mock_app


async def cancel_and_drain(*wrappers: TaskWrapper) -> None:
    """Cancel wrappers and await their underlying tasks so no pending tasks leak."""
    for wrapper in wrappers:
        wrapper.cancel()
    if wrappers:
        await asyncio.gather(*(wrapper.task for wrapper in wrappers), return_exceptions=True)


async def wait_for_event(gate: asyncio.Event) -> str:
    """Block until *gate* is set, avoiding wall-clock sleep delays."""
    await gate.wait()
    return 'done'


class TestTaskContext:
    """Tests for TaskContext class."""

    def test_init_default_values(self):
        ctx = TaskContext()

        assert ctx.current_action == 'default'
        assert ctx.log == ''
        assert ctx.metadata == {}

    def test_set_current_action(self):
        ctx = TaskContext()

        ctx.set_current_action('installing_plugin')
        assert ctx.current_action == 'installing_plugin'

    def test_trace_without_action(self):
        ctx = TaskContext()

        ctx.trace('Starting process')
        assert 'Starting process' in ctx.log
        assert ctx.current_action == 'default'

    def test_trace_with_action_override(self):
        ctx = TaskContext()

        ctx.trace('Downloading', action='download')
        assert 'Downloading' in ctx.log
        assert ctx.current_action == 'download'

    def test_trace_accumulates_logs(self):
        ctx = TaskContext()

        ctx.trace('Step 1')
        ctx.trace('Step 2')
        ctx.trace('Step 3')

        assert 'Step 1' in ctx.log
        assert 'Step 2' in ctx.log
        assert 'Step 3' in ctx.log
        assert ctx.log.count('\n') == 3

    def test_trace_truncates_old_log_lines_beyond_max_log_chars(self):
        ctx = TaskContext(max_log_chars=80)

        ctx.trace('oldest-entry-that-should-be-dropped')
        ctx.trace('middle-entry-that-should-be-dropped')
        ctx.trace('latest-entry-kept')

        assert ctx.log.startswith('[older task output truncated]\n'), (
            'task log grew past max_log_chars without truncation'
        )
        assert 'latest-entry-kept' in ctx.log
        assert 'oldest-entry-that-should-be-dropped' not in ctx.log
        assert len(ctx.log) <= 80

    def test_to_dict_serialization(self):
        ctx = TaskContext()
        ctx.set_current_action('test_action')
        ctx.trace('Test message')
        ctx.metadata['key'] = 'value'
        ctx.metadata['count'] = 5
        ctx.metadata['items'] = ['a', 'b', 'c']

        result = ctx.to_dict()

        assert result['current_action'] == 'test_action'
        assert 'Test message' in result['log']
        assert result['metadata'] == {'key': 'value', 'count': 5, 'items': ['a', 'b', 'c']}

    def test_static_new_factory(self):
        ctx = TaskContext.new()

        assert isinstance(ctx, TaskContext)
        assert ctx.current_action == 'default'

    def test_static_placeholder_singleton(self, monkeypatch):
        monkeypatch.setattr(taskmgr_module, 'placeholder_context', None)

        ctx1 = TaskContext.placeholder()
        ctx2 = TaskContext.placeholder()

        assert isinstance(ctx1, TaskContext)
        assert ctx1 is ctx2


class TestTaskWrapper:
    """Tests for TaskWrapper class."""

    @pytest.mark.asyncio
    async def test_id_auto_increment(self, monkeypatch):
        monkeypatch.setattr(TaskWrapper, '_id_index', 0)
        mock_app = create_mock_app()
        gate = asyncio.Event()

        wrapper1 = TaskWrapper(mock_app, wait_for_event(gate))
        wrapper2 = TaskWrapper(mock_app, wait_for_event(gate))
        try:
            assert wrapper1.id == 0
            assert wrapper2.id == 1
        finally:
            await cancel_and_drain(wrapper1, wrapper2)

    @pytest.mark.asyncio
    async def test_default_task_type_and_kind(self):
        mock_app = create_mock_app()

        async def dummy_coro():
            return 'done'

        wrapper = TaskWrapper(mock_app, dummy_coro())
        try:
            assert wrapper.task_type == 'system'
            assert wrapper.kind == 'system_task'
            assert wrapper.scopes == [LifecycleControlScope.APPLICATION]
            await wrapper.task
        finally:
            await cancel_and_drain(wrapper)

    @pytest.mark.asyncio
    async def test_default_scopes_are_isolated_and_explicit_scopes_are_copied(self):
        """Mutating one task wrapper scopes list must not bleed into other tasks."""
        mock_app = create_mock_app()
        gate = asyncio.Event()
        caller_scopes = [LifecycleControlScope.PROVIDER]

        first = TaskWrapper(mock_app, wait_for_event(gate))
        first.scopes.append(LifecycleControlScope.PLATFORM)

        second = TaskWrapper(mock_app, wait_for_event(gate))
        explicit = TaskWrapper(mock_app, wait_for_event(gate), scopes=caller_scopes)
        empty = TaskWrapper(mock_app, wait_for_event(gate), scopes=[])
        caller_scopes.append(LifecycleControlScope.PLUGIN)

        try:
            assert second.scopes == [LifecycleControlScope.APPLICATION]
            assert second.scopes is not first.scopes
            assert explicit.scopes == [LifecycleControlScope.PROVIDER]
            assert empty.scopes == []
        finally:
            await cancel_and_drain(first, second, explicit, empty)

    @pytest.mark.asyncio
    async def test_workspace_task_sets_blocking_work_scope(self):
        """Detached tasks recover tenant fairness from durable ownership."""
        mock_app = create_mock_app()

        async def read_scope():
            return current_blocking_work_scope()

        wrapper = TaskWrapper(
            mock_app,
            read_scope(),
            workspace_uuid='workspace-a',
        )

        assert await wrapper.task == 'workspace-a'
        assert current_blocking_work_scope() is None

    @pytest.mark.asyncio
    async def test_to_dict_serialization(self):
        mock_app = create_mock_app()

        async def immediate_coro():
            return 'result'

        wrapper = TaskWrapper(
            mock_app,
            immediate_coro(),
            name='test_task',
            label='Test Task',
        )

        await wrapper.task
        result = wrapper.to_dict()

        assert result['name'] == 'test_task'
        assert result['label'] == 'Test Task'
        assert result['task_type'] == 'system'
        assert result['scopes'] == ['application']
        assert result['runtime']['done'] is True
        assert result['runtime']['result'] == 'result'

    @pytest.mark.asyncio
    async def test_to_dict_with_exception(self):
        mock_app = create_mock_app()

        async def failing_coro():
            raise ValueError('Test error')

        wrapper = TaskWrapper(mock_app, failing_coro())
        with pytest.raises(ValueError, match='Test error'):
            await wrapper.task

        result = wrapper.to_dict()

        assert result['runtime']['done'] is True
        assert result['runtime']['exception'] == 'Test error'
        assert 'Test error' in result['runtime']['exception_traceback']

    @pytest.mark.asyncio
    async def test_public_dict_has_stable_success_projection(self):
        mock_app = create_mock_app()

        async def successful_coro():
            return {'file_id': 'file-a'}

        with patch('time.time', return_value=1720000000.25):
            wrapper = TaskWrapper(mock_app, successful_coro(), kind='knowledge_base.store')
        await wrapper.task

        result = wrapper.to_public_dict()

        assert result == {
            'id': wrapper.id,
            'task_type': 'system',
            'kind': 'knowledge_base.store',
            'status': 'succeeded',
            'error': None,
            'result': {'file_id': 'file-a'},
            'created_at': 1720000000.25,
        }
        assert 'runtime' not in result
        assert 'traceback' not in str(result).lower()

    @pytest.mark.asyncio
    async def test_public_dict_covers_running_cancelled_and_pending_confirmation(self):
        mock_app = create_mock_app()
        gate = asyncio.Event()
        ctx = TaskContext()
        ctx.metadata['pending_permission_confirmation'] = True

        wrapper = TaskWrapper(mock_app, wait_for_event(gate), context=ctx)
        try:
            running_view = wrapper.to_public_dict()
            assert running_view['status'] == 'running'
            assert running_view['error'] is None
            assert running_view['result'] is None
            assert running_view['pending_permission_confirmation'] is True

            await cancel_and_drain(wrapper)
            cancelled_view = wrapper.to_public_dict()
            assert cancelled_view['status'] == 'cancelled'
            assert cancelled_view['error']['type'] == 'task_cancelled'
            assert cancelled_view['result'] is None
        finally:
            await cancel_and_drain(wrapper)

    @pytest.mark.asyncio
    async def test_public_dict_hides_exception_traceback(self):
        mock_app = create_mock_app()

        async def failing_coro():
            raise ValueError('private failure')

        wrapper = TaskWrapper(mock_app, failing_coro())
        with pytest.raises(ValueError):
            await wrapper.task

        result = wrapper.to_public_dict()

        assert result['status'] == 'failed'
        assert result['error'] == {'type': 'task_failed', 'message': 'Task execution failed'}, (
            'public task projection leaked raw exception text'
        )
        assert 'runtime' not in result
        assert 'traceback' not in str(result).lower()

    @pytest.mark.asyncio
    async def test_public_dict_preserves_permission_and_version_incompatibility_codes(self):
        async def api_denied_coro():
            raise ApplicationAPIException(
                ApplicationAPIError('permission_denied', 'private failure', 403, {'internal': 'private detail'})
            )

        denied_wrapper = TaskWrapper(create_mock_app(), api_denied_coro())
        with pytest.raises(ApplicationAPIException):
            await denied_wrapper.task
        denied_result = denied_wrapper.to_public_dict()
        assert denied_result['error']['code'] == 'permission_denied'
        assert 'private' not in str(denied_result)

        async def authz_denied_coro():
            raise PermissionDeniedError('workspace.secret_admin_perm')

        authz_wrapper = TaskWrapper(create_mock_app(), authz_denied_coro())
        with pytest.raises(PermissionDeniedError):
            await authz_wrapper.task
        authz_result = authz_wrapper.to_public_dict()
        assert authz_result['status'] == 'failed'
        assert authz_result['error']['code'] == 'permission_denied'
        assert 'workspace.secret_admin_perm' not in str(authz_result)

        async def incompatible_coro():
            raise ApplicationAPIException(
                ApplicationAPIError(
                    'plugin_incompatible_langbot_version',
                    'Requires LangBot >= 5.0',
                    400,
                    {'required': '>=5.0'},
                )
            )

        incompat_wrapper = TaskWrapper(create_mock_app(), incompatible_coro())
        with pytest.raises(ApplicationAPIException):
            await incompat_wrapper.task
        incompat_public = incompat_wrapper.to_public_dict()
        assert incompat_public['error']['code'] == 'plugin_incompatible_langbot_version'
        assert incompat_public['error']['details'] == {'required': '>=5.0'}
        assert incompat_public['error']['message'] == 'Requires LangBot >= 5.0'
        incompat_internal = incompat_wrapper.to_dict()
        assert incompat_internal['runtime']['error'] == {
            'code': 'plugin_incompatible_langbot_version',
            'details': {'required': '>=5.0'},
        }

    @pytest.mark.asyncio
    async def test_public_dict_does_not_change_success_when_result_is_not_json_serializable(self):
        mock_app = create_mock_app()

        async def successful_coro():
            return object()

        wrapper = TaskWrapper(mock_app, successful_coro())
        await wrapper.task

        result = wrapper.to_public_dict()

        assert result['status'] == 'succeeded'
        assert result['error'] is None
        assert result['result'] is None

    @pytest.mark.asyncio
    async def test_cancel_task(self):
        mock_app = create_mock_app()
        gate = asyncio.Event()

        wrapper = TaskWrapper(mock_app, wait_for_event(gate))
        assert not wrapper.task.done()

        await cancel_and_drain(wrapper)

        assert wrapper.task.done()
        assert wrapper.task.cancelled()

    @pytest.mark.asyncio
    async def test_shutdown_cancel_is_idempotent_across_overlapping_scopes(self):
        """Repeated shutdown cancellation across scopes must not interrupt async cleanup."""
        mock_app = create_mock_app(stopping=True)
        manager = AsyncTaskManager(mock_app)
        started = asyncio.Event()
        cleanup_entered = asyncio.Event()
        allow_cleanup_finish = asyncio.Event()
        cleanup_completed = False
        cleanup_interrupted = False

        async def query_with_cleanup():
            nonlocal cleanup_completed, cleanup_interrupted
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cleanup_entered.set()
                try:
                    await allow_cleanup_finish.wait()
                    cleanup_completed = True
                except asyncio.CancelledError:
                    cleanup_interrupted = True
                raise

        wrapper = manager.create_task(
            query_with_cleanup(),
            scopes=[LifecycleControlScope.APPLICATION, LifecycleControlScope.PLATFORM],
        )
        await started.wait()

        manager.cancel_by_scope(LifecycleControlScope.APPLICATION)
        await cleanup_entered.wait()
        # Second scope cancellation during shutdown must not deliver a duplicate cancel.
        manager.cancel_by_scope(LifecycleControlScope.PLATFORM)
        await asyncio.sleep(0)
        allow_cleanup_finish.set()
        await asyncio.gather(wrapper.task, return_exceptions=True)

        assert cleanup_completed is True, 'duplicate shutdown cancellation interrupted async cleanup'
        assert cleanup_interrupted is False
        assert wrapper.task.cancelled()

    @pytest.mark.asyncio
    async def test_to_dict_handles_cancelled_task_and_non_serializable_result(self):
        """to_dict must not leak CancelledError or non-JSON results to HTTP callers."""
        mock_app = create_mock_app()
        gate = asyncio.Event()

        cancelled_wrapper = TaskWrapper(mock_app, wait_for_event(gate))
        await cancel_and_drain(cancelled_wrapper)

        cancelled_payload = cancelled_wrapper.to_dict()
        assert cancelled_payload['runtime']['done'] is True
        assert cancelled_payload['runtime']['state'] == 'CANCELLED'
        assert cancelled_payload['runtime']['exception'] is None
        assert cancelled_payload['runtime']['result'] is None
        json.dumps(cancelled_payload)

        async def object_coro():
            return object()

        object_wrapper = TaskWrapper(mock_app, object_coro())
        await object_wrapper.task

        object_payload = object_wrapper.to_dict()
        assert object_payload['runtime']['done'] is True
        assert object_payload['runtime']['result'] is None
        json.dumps(object_payload)


class TestAsyncTaskManager:
    """Tests for AsyncTaskManager class."""

    @pytest.mark.asyncio
    async def test_completed_retention_keeps_newest_tasks_and_running_task(self):
        mock_app = create_mock_app()
        mock_app.instance_config.data['system']['task_retention']['completed_limit'] = 2
        manager = AsyncTaskManager(mock_app)
        gate = asyncio.Event()
        running = manager.create_task(wait_for_event(gate))

        async def immediate_coro():
            return 'done'

        try:
            completed = [manager.create_task(immediate_coro()) for _ in range(2)]
            await asyncio.gather(*(wrapper.task for wrapper in completed))
            assert manager.tasks == [running, *completed]

            newest = manager.create_task(immediate_coro())
            await newest.task
            assert manager.tasks == [running, completed[1], newest]
        finally:
            await cancel_and_drain(running)

    @pytest.mark.asyncio
    async def test_create_task_adds_to_list_and_isolates_default_scopes(self):
        mock_app = create_mock_app()
        manager = AsyncTaskManager(mock_app)
        gate = asyncio.Event()

        w1 = manager.create_task(wait_for_event(gate))
        w1.scopes.append(LifecycleControlScope.PLATFORM)
        w2 = manager.create_task(wait_for_event(gate))
        u1 = manager.create_user_task(wait_for_event(gate))
        u1.scopes.append(LifecycleControlScope.PLUGIN)
        u2 = manager.create_user_task(wait_for_event(gate))

        try:
            assert [w1, w2, u1, u2] == manager.tasks
            assert w2.scopes == [LifecycleControlScope.APPLICATION]
            assert u2.scopes == [LifecycleControlScope.APPLICATION]

            manager.cancel_by_scope(LifecycleControlScope.PLATFORM)
            await asyncio.gather(w1.task, return_exceptions=True)
            assert w1.task.cancelled()
            assert not w2.task.done()
            assert not u2.task.done()
        finally:
            await cancel_and_drain(w1, w2, u1, u2)

    @pytest.mark.asyncio
    async def test_create_task_enforces_log_limit_on_supplied_context(self):
        mock_app = create_mock_app()
        mock_app.instance_config.data['system']['task_retention']['max_log_chars'] = 24
        manager = AsyncTaskManager(mock_app)
        ctx = TaskContext()
        ctx.log = '0123456789abcdefghijklmnopqrstuvwxyz'

        async def done_coro():
            return 'ok'

        wrapper = manager.create_task(done_coro(), context=ctx)
        await wrapper.task

        assert ctx.max_log_chars == 24
        assert len(ctx.log) == 24
        assert ctx.log == 'cdefghijklmnopqrstuvwxyz'

    @pytest.mark.asyncio
    async def test_create_task_does_not_inherit_request_context(self):
        """Long-lived tasks must receive identity through explicit arguments."""
        mock_app = create_mock_app()
        manager = AsyncTaskManager(mock_app)
        request_value = contextvars.ContextVar('request_value', default=None)
        token = request_value.set('request-scoped-transaction')
        observed = []

        async def detached_task(captured_workspace: str) -> None:
            observed.append((request_value.get(), captured_workspace))

        try:
            wrapper = manager.create_task(detached_task('workspace-a'))
            await wrapper.task
        finally:
            request_value.reset(token)

        assert observed == [(None, 'workspace-a')]

    @pytest.mark.asyncio
    async def test_create_task_waits_for_registered_transaction_commit(self):
        mock_app = create_mock_app()
        gate = asyncio.get_running_loop().create_future()

        class PersistenceManagerStub:
            def create_after_commit_gate(self):
                return gate

        mock_app.persistence_mgr = PersistenceManagerStub()
        manager = AsyncTaskManager(mock_app)
        observed = []

        async def background_work() -> None:
            observed.append('started')

        wrapper = manager.create_task(background_work())
        await asyncio.sleep(0)
        assert observed == []

        gate.set_result(None)
        await wrapper.task
        assert observed == ['started']

    @pytest.mark.asyncio
    async def test_wait_all_drains_tasks_registered_while_waiting(self):
        mock_app = create_mock_app()
        manager = AsyncTaskManager(mock_app)
        events: list[str] = []
        child_gate = asyncio.Event()

        async def child_coro():
            await child_gate.wait()
            events.append('child')

        async def release_child():
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            child_gate.set()

        async def parent_coro():
            events.append('parent')
            manager.create_task(child_coro())
            asyncio.create_task(release_child())

        manager.create_task(parent_coro())
        await manager.wait_all()

        assert events == ['parent', 'child'], 'wait_all returned before draining dynamically registered child tasks'
        assert all(w.task.done() for w in manager.tasks)

    @pytest.mark.asyncio
    async def test_get_stats_counts_correctly(self):
        mock_app = create_mock_app()
        manager = AsyncTaskManager(mock_app)
        gate = asyncio.Event()

        async def immediate_coro():
            return 'done'

        w1 = manager.create_task(immediate_coro())
        w2 = manager.create_task(wait_for_event(gate))
        try:
            await w1.task
            stats = manager.get_stats()

            assert stats['total'] == 2
            assert stats['completed'] == 1
            assert stats['running'] == 1
        finally:
            await cancel_and_drain(w2)

    @pytest.mark.asyncio
    async def test_get_tasks_dict_filters_by_type(self):
        mock_app = create_mock_app()
        manager = AsyncTaskManager(mock_app)
        gate = asyncio.Event()

        w1 = manager.create_task(wait_for_event(gate), task_type='system')
        w2 = manager.create_task(wait_for_event(gate), task_type='user')
        w3 = manager.create_task(wait_for_event(gate), task_type='user')
        try:
            result = manager.get_tasks_dict(type='user')
            assert len(result['tasks']) == 2
            for task_payload in result['tasks']:
                assert task_payload['task_type'] == 'user'
        finally:
            await cancel_and_drain(w1, w2, w3)

    @pytest.mark.asyncio
    async def test_public_task_queries_keep_workspace_and_generation_isolation(self):
        mock_app = create_mock_app()
        manager = AsyncTaskManager(mock_app)
        gate = asyncio.Event()

        current = manager.create_user_task(
            wait_for_event(gate),
            instance_uuid='instance-a',
            workspace_uuid='workspace-a',
            placement_generation=2,
        )
        other_workspace = manager.create_user_task(
            wait_for_event(gate),
            instance_uuid='instance-a',
            workspace_uuid='workspace-b',
            placement_generation=2,
        )
        stale_generation = manager.create_user_task(
            wait_for_event(gate),
            instance_uuid='instance-a',
            workspace_uuid='workspace-a',
            placement_generation=1,
        )

        try:
            result = manager.get_tasks_dict(
                instance_uuid='instance-a',
                workspace_uuid='workspace-a',
                placement_generation=2,
                public=True,
            )

            assert [task['id'] for task in result['tasks']] == [current.id]
            assert 'id_index' not in result
            assert (
                manager.get_task_by_id(
                    other_workspace.id,
                    instance_uuid='instance-a',
                    workspace_uuid='workspace-a',
                    placement_generation=2,
                )
                is None
            )
            assert (
                manager.get_task_by_id(
                    stale_generation.id,
                    instance_uuid='instance-a',
                    workspace_uuid='workspace-a',
                    placement_generation=2,
                )
                is None
            )
        finally:
            await cancel_and_drain(current, other_workspace, stale_generation)

    @pytest.mark.asyncio
    async def test_cancel_by_scope(self):
        mock_app = create_mock_app()
        manager = AsyncTaskManager(mock_app)
        gate = asyncio.Event()

        w1 = manager.create_task(wait_for_event(gate), scopes=[LifecycleControlScope.APPLICATION])
        w2 = manager.create_task(wait_for_event(gate), scopes=[LifecycleControlScope.PROVIDER])
        try:
            manager.cancel_by_scope(LifecycleControlScope.APPLICATION)
            await asyncio.gather(w1.task, return_exceptions=True)

            assert w1.task.cancelled()
            assert not w2.task.done()
        finally:
            await cancel_and_drain(w2)

    @pytest.mark.asyncio
    async def test_cancel_task_by_id(self):
        mock_app = create_mock_app()
        manager = AsyncTaskManager(mock_app)
        gate = asyncio.Event()

        w1 = manager.create_task(wait_for_event(gate))
        w2 = manager.create_task(wait_for_event(gate))
        try:
            manager.cancel_task(w1.id)
            await asyncio.gather(w1.task, return_exceptions=True)

            assert w1.task.cancelled()
            assert not w2.task.done()
        finally:
            await cancel_and_drain(w2)

    @pytest.mark.asyncio
    async def test_create_user_task_sets_user_type(self):
        mock_app = create_mock_app()
        manager = AsyncTaskManager(mock_app)
        gate = asyncio.Event()

        wrapper = manager.create_user_task(wait_for_event(gate))
        try:
            assert wrapper.task_type == 'user'
        finally:
            await cancel_and_drain(wrapper)

    @pytest.mark.asyncio
    async def test_create_user_task_enforces_workspace_active_limit_and_closes_rejected_coroutine(self):
        """A noisy Workspace cannot accumulate unbounded background work."""
        mock_app = create_mock_app()
        mock_app.instance_config.data['system']['task_retention'].update(
            {
                'max_active_user_tasks': 10,
                'max_active_user_tasks_per_workspace': 1,
            }
        )
        manager = AsyncTaskManager(mock_app)
        gate = asyncio.Event()

        first = manager.create_user_task(wait_for_event(gate), workspace_uuid='workspace-a')
        rejected = wait_for_event(gate)
        other_workspace = None
        try:
            with pytest.raises(TaskCapacityError, match='Workspace has too many active user operations'):
                manager.create_user_task(rejected, workspace_uuid='workspace-a')

            assert inspect.getcoroutinestate(rejected) == inspect.CORO_CLOSED
            other_workspace = manager.create_user_task(wait_for_event(gate), workspace_uuid='workspace-b')
        finally:
            await cancel_and_drain(*(w for w in (first, other_workspace) if w is not None))

    @pytest.mark.asyncio
    async def test_create_user_task_enforces_instance_active_limit(self):
        """The shared process retains a hard cap even across Workspaces."""
        mock_app = create_mock_app()
        mock_app.instance_config.data['system']['task_retention'].update(
            {
                'max_active_user_tasks': 1,
                'max_active_user_tasks_per_workspace': 10,
            }
        )
        manager = AsyncTaskManager(mock_app)
        gate = asyncio.Event()

        first = manager.create_user_task(wait_for_event(gate), workspace_uuid='workspace-a')
        rejected = wait_for_event(gate)
        try:
            with pytest.raises(TaskCapacityError, match='instance has too many active user operations'):
                manager.create_user_task(rejected, workspace_uuid='workspace-b')

            assert inspect.getcoroutinestate(rejected) == inspect.CORO_CLOSED
        finally:
            await cancel_and_drain(first)

    @pytest.mark.asyncio
    async def test_get_task_by_id(self):
        mock_app = create_mock_app()
        manager = AsyncTaskManager(mock_app)
        gate = asyncio.Event()

        w1 = manager.create_task(wait_for_event(gate))
        w2 = manager.create_task(wait_for_event(gate))
        try:
            found = manager.get_task_by_id(w1.id)
            assert found is w1
            assert manager.get_task_by_id(9999) is None
        finally:
            await cancel_and_drain(w1, w2)
