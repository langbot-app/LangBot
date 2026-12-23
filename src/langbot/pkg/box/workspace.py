"""Reusable workspace/session helpers built on top of Box.

This module is the middle layer between raw Box runtime primitives and
application-specific consumers. Higher layers add their own semantics on top;
BoxWorkspaceSession retains only session exec and managed-process helpers.
"""

from __future__ import annotations

from typing import Any


from .compat import box_api


class BoxWorkspaceSession:
    """High-level handle for one reusable Box session.

    Wraps a stable ``session_id``, optional environment defaults, and
    convenience helpers for exec or long-running processes inside that
    Runtime-managed private workspace.
    """

    def __init__(
        self,
        box_service,
        execution_context,
        session_id: str,
        *,
        selected_backend: str | None = None,
        selected_limits: dict | None = None,
        selected_e2b_config: dict | None = None,
        workdir: str = '/workspace',
        env: dict[str, str] | None = None,
        network: str | None = None,
        read_only_rootfs: bool | None = None,
        image: str | None = None,
        cpus: float | None = None,
        memory_mb: int | None = None,
        pids_limit: int | None = None,
        persistent: bool = False,
    ):
        self.selected_e2b_config = selected_e2b_config
        self.selected_limits = selected_limits
        self.selected_backend = selected_backend
        self.box_service = box_service
        self.execution_context = execution_context
        self.session_id = session_id
        self.session_generation: str | None = None
        self._fence_processes = False
        self._process_receipts: dict[str, str] | None = None
        self._conditional_delete = False
        self.workdir = workdir
        self.env = dict(env or {})
        self.network = network
        self.read_only_rootfs = read_only_rootfs
        self.image = image
        self.cpus = cpus
        self.memory_mb = memory_mb
        self.pids_limit = pids_limit
        self.persistent = persistent

    def build_session_payload(self) -> dict[str, Any]:
        # Keep this payload generic so callers can reuse the same workspace
        # handle for plain exec, file-producing tasks, or managed processes.
        payload: dict[str, Any] = {
            'session_id': self.session_id,
            'workdir': self.workdir,
            'env': self.env,
            'persistent': self.persistent,
        }
        if self.network is not None:
            payload['network'] = self.network
        if self.read_only_rootfs is not None:
            payload['read_only_rootfs'] = self.read_only_rootfs
        for key in ('image', 'cpus', 'memory_mb', 'pids_limit'):
            value = getattr(self, key)
            if value is not None:
                payload[key] = value
        return payload

    def build_exec_payload(
        self,
        cmd: str,
        *,
        workdir: str | None = None,
        env: dict[str, str] | None = None,
        timeout_sec: int | None = None,
    ) -> dict[str, Any]:
        # Exec payloads inherit the session-level workspace config, then layer
        # per-call command/workdir/env overrides on top.
        payload = self.build_session_payload()
        payload['cmd'] = cmd
        payload['workdir'] = workdir or self.workdir
        if timeout_sec is not None:
            payload['timeout_sec'] = timeout_sec
        resolved_env = self.env if env is None else env
        if resolved_env:
            payload['env'] = resolved_env
        elif 'env' in payload and not payload['env']:
            payload.pop('env')
        return payload

    async def _resolve_backend_selection(self) -> None:
        if (
            self.selected_backend is None
            or self.selected_limits is None
            or (self.selected_backend == 'e2b' and self.selected_e2b_config is None)
        ):
            selected = await self.box_service.resolve_workspace_selection(self.execution_context)
            self.selected_backend = self.selected_backend or selected['backend']
            if self.selected_e2b_config is None:
                self.selected_e2b_config = selected['e2b']
            if self.selected_limits is None:
                self.selected_limits = selected.get('limits', {})

    async def execute_raw(
        self,
        cmd: str,
        *,
        workdir: str | None = None,
        env: dict[str, str] | None = None,
        timeout_sec: int | None = None,
    ):
        await self._resolve_backend_selection()
        payload = self.build_exec_payload(cmd, workdir=workdir, env=env, timeout_sec=timeout_sec)
        return await self.box_service.execute_in_context(
            self.execution_context,
            payload,
            selected_backend=self.selected_backend,
            selected_e2b_config=self.selected_e2b_config,
            selected_limits=self.selected_limits,
            on_session_resolved=self._bind_session_id,
        )

    def _bind_session_id(self, session_id: str) -> None:
        # Execution can allocate the session even if the command later fails.
        self.session_id = session_id

    async def execute_for_query(
        self,
        query,
        cmd: str,
        *,
        workdir: str | None = None,
        env: dict[str, str] | None = None,
        timeout_sec: int | None = None,
    ) -> dict:
        payload = self.build_exec_payload(cmd, workdir=workdir, env=env, timeout_sec=timeout_sec)
        return await self.box_service.execute_spec_payload(payload, query)

    async def create_session(self):
        await self._resolve_backend_selection()
        result = await self.box_service.create_session(
            self.execution_context,
            self.build_session_payload(),
            selected_backend=self.selected_backend,
            selected_e2b_config=self.selected_e2b_config,
            selected_limits=self.selected_limits,
        )
        # Keep the negotiated guarantee for this handle even if the control
        # channel reconnects to a peer with different capabilities.
        fence = getattr(self.box_service, 'supports_managed_process_generation', False) is True
        caps = getattr(getattr(self.box_service, 'client', None), 'capabilities', None)
        conditional_delete = isinstance(caps, (set, frozenset)) and 'conditional_session_delete' in caps
        generation = result.get('session_generation')
        if (fence or conditional_delete) and (not isinstance(generation, str) or not generation):
            raise ValueError('Box Runtime did not return a session generation')
        self.session_id = result['session_id']
        self.selected_backend = result['backend_name']
        self.session_generation = generation
        self._fence_processes = fence
        self._process_receipts = (
            {} if fence and getattr(self.box_service, 'supports_managed_process_receipt', False) is True else None
        )
        self._conditional_delete = conditional_delete
        return result

    def _process_options(self, process_id: str | None = None, *, discover: bool = False) -> dict[str, str]:
        if not self._fence_processes or not self.session_generation:
            return {}
        options = {'expected_session_generation': self.session_generation}
        if self._process_receipts is not None and process_id is not None:
            generation = self._process_receipts.get(process_id)
            if generation is not None:
                options['expected_process_generation'] = generation
            elif not discover:
                # A lost start reply does not give us ownership of whatever is running now.
                raise ValueError('Box process has no confirmed receipt')
        return options

    def _pin_process(self, process_id: str, result, receipts, *, started: bool) -> None:
        if receipts is None:
            return
        if self._process_receipts is not receipts:
            raise ValueError('Box session changed before receiving process receipt')
        generation = (
            result.get('process_generation')
            if isinstance(result, dict)
            else getattr(result, 'process_generation', None)
        )
        if not isinstance(generation, str) or not generation.strip():
            raise ValueError('Box Runtime did not return a process generation')
        # A delayed inspection must never overwrite the receipt for a new process.
        if not started and receipts.setdefault(process_id, generation) != generation:
            raise ValueError('Managed Box process changed during inspection')
        receipts[process_id] = generation

    def build_process_payload(
        self,
        command: str,
        args: list[str] | None = None,
        *,
        env: dict[str, str] | None = None,
        cwd: str = '/workspace',
    ) -> dict[str, Any]:
        return {
            'command': command,
            'args': list(args or []),
            'env': dict(env or {}),
            'cwd': cwd,
        }

    async def start_managed_process(
        self,
        command: str,
        args: list[str] | None = None,
        *,
        process_id: str = 'default',
        env: dict[str, str] | None = None,
        cwd: str = '/workspace',
    ):
        payload = self.build_process_payload(command, args, env=env, cwd=cwd)
        payload['process_id'] = process_id
        receipts = self._process_receipts
        result = await self.box_service.start_managed_process(
            self.execution_context,
            self.session_id,
            payload,
            **self._process_options(),
            **({'require_process_absent': True} if receipts is not None else {}),
        )
        self._pin_process(process_id, result, receipts, started=True)
        return result

    async def get_managed_process(self, process_id: str = 'default'):
        receipts = self._process_receipts
        result = await self.box_service.get_managed_process(
            self.execution_context, self.session_id, process_id, **self._process_options(process_id, discover=True)
        )
        self._pin_process(process_id, result, receipts, started=False)
        return result

    async def stop_managed_process(self, process_id: str = 'default') -> None:
        await self.box_service.stop_managed_process(
            self.execution_context, self.session_id, process_id, **self._process_options(process_id)
        )

    async def get_managed_process_websocket_connection(
        self,
        process_id: str = 'default',
    ) -> tuple[str, dict[str, str]]:
        return await self.box_service.get_managed_process_websocket_connection(
            self.execution_context,
            self.session_id,
            process_id,
            **self._process_options(process_id),
        )

    async def cleanup(self) -> None:
        action = box_api(self.box_service).action_context(self.execution_context)
        if self._conditional_delete:
            await self.box_service.client.delete_session_generation(
                self.session_id, self.session_generation, action_context=action
            )
            return
        await self.box_service.client.delete_session(self.session_id, action_context=action)
