"""Real Box control RPC against an isolated SDK runtime with no execution provider."""

import asyncio
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
import logging
import secrets
from threading import Event
from uuid import uuid4

from aiohttp import web
from langbot_plugin.box.runtime import BoxRuntime
from langbot_plugin.box.server import create_app
import yaml

from tests.utils.box import FakeBackend


class _Files(FakeBackend):
    # Advertise the local storage profile exercised by the Workspace editor,
    # with no daemon, container, guest, command execution or external network.
    def __init__(self, logger):
        super().__init__(logger)
        self.name = 'docker'
        self.marker = None
        self.deleted = 0

    async def delete_durable_workspace(self, owner):
        assert self.marker is not None and self.marker.parent.name == owner
        assert self.marker.read_bytes() == b'parcel'
        self.marker.unlink()
        self.marker.parent.rmdir()
        self.deleted += 1

    async def start_session(self, spec):
        self.start_calls.append(spec.session_id)
        raise AssertionError('The settings journey must never provision a sandbox')


class _SettingsRuntime(BoxRuntime):
    def __init__(self, root, identity):
        logger = logging.getLogger('browser.sandbox')
        self.files = _Files(logger)
        self.probes = []
        super().__init__(logger, backends=[self.files], instance_id=identity, data_dir=root, session_ttl_sec=0)

    async def get_durable_workspace(self, name, action_context):
        # Represent the sleeping local workspace left by an earlier assistant turn.
        if name == 'assistant' and self.files.marker is None:
            folder = self._durable_path(action_context, name)
            folder.mkdir(mode=0o700)
            self.files.marker = folder / 'parcel.txt'
            self.files.marker.write_bytes(b'parcel')
        return await super().get_durable_workspace(name, action_context)

    async def get_backends(self, *, refresh=False, e2b_config=None, validate_e2b_template=False, workspace_uuid=None):
        # No external provider is registered. A read-only check can discover
        # a candidate, but the synthetic template validation always fails.
        if e2b_config is not None:
            assert e2b_config.api_url == e2b_config.sandbox_url == 'http://127.0.0.1:9'
            assert e2b_config.template == 'routing-draft'
            self.probes.append(validate_e2b_template)
        return [
            {'name': 'docker', 'available': True, 'limit_capabilities': {'timeout_sec': True}},
            {
                'name': 'e2b',
                'available': e2b_config is not None and not validate_e2b_template,
                'reason': 'connection_failed'
                if validate_e2b_template
                else None
                if e2b_config
                else 'missing_credentials',
                'template_validated': False,
                'limit_capabilities': {},
            },
        ]


async def _serve(root, identity, instance, control, started, stop):
    runtime = _SettingsRuntime(root, identity)
    await runtime.initialize()
    try:
        app = create_app(runtime, control_token=control, trusted_instance_uuid=instance)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        try:
            await web.TCPSite(runner, '127.0.0.1', 0).start()
            started.set_result(runner.addresses[0][1])
            while not stop.is_set():
                await asyncio.sleep(0.1)
        finally:
            await runner.cleanup()
    finally:
        await runtime.shutdown()
    return runtime


@contextmanager
def runtime(config_path):
    config = yaml.safe_load(config_path.read_text())
    identity, instance = 'daily-' + uuid4().hex, str(uuid4())
    control = secrets.token_urlsafe(48)
    started, stop = Future(), Event()

    def serve():
        try:
            return asyncio.run(_serve(config_path.parent / 'test-box', identity, instance, control, started, stop))
        except Exception as exc:
            if not started.done():
                started.set_exception(exc)
            raise

    with ThreadPoolExecutor(max_workers=1) as pool:
        worker = pool.submit(serve)
        try:
            port = started.result(timeout=30)
            config['system']['instance_id'] = instance
            config['box'].update(
                enabled=True, backend='docker', instance_id=identity, runtime={'endpoint': f'http://127.0.0.1:{port}'}
            )
            config_path.write_text(yaml.safe_dump(config))
            yield {'LANGBOT_BOX_CONTROL_TOKEN': control}
        finally:
            stop.set()
            runtime = worker.result(timeout=30)
    assert runtime.probes == [False, True]
    assert not runtime.files.start_calls and not runtime.files.exec_calls
    assert runtime.files.deleted == 1 and not runtime.files.marker.exists()
