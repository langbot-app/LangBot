"""Real SDK objects; storage/HTTP are explicit local fixtures, not live services."""
import asyncio
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def load_plugin(name):
    # Runtime uses one process per installation. Clear package names for this test loader.
    for key in list(sys.modules):
        if key == 'components' or key.startswith('components.'):
            del sys.modules[key]
    sys.path.insert(0, str(ROOT / name))
    try:
        spec = importlib.util.spec_from_file_location('candidate_main', ROOT / name / 'main.py')
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        from importlib import import_module
        engine = import_module('components.knowledge_engine.' + ('langrag' if name == 'LangRAG' else 'engine'))
        return getattr(mod, name), getattr(engine, name)
    finally:
        sys.path.pop(0)


class StorageFixture:
    """Explicit fixture for Host's installation-bound storage, not production storage."""
    def __init__(self):
        self.data = {}
        self.fail = False
        # Optional ``key -> exception`` fault injection for one durable write.
        self.write_fault = None
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()
        # Host-read instrumentation: how many key listings were served, and
        # one-shot gates that suspend the next read of one key so a test can land
        # a concurrent write inside that reader's window.
        self.keys_reads = 0
        self.gates = {}
        self.gate_entered = asyncio.Event()
        self.gate_release = asyncio.Event()

    def gate_read(self, key):
        """Suspend the next ``get_plugin_storage(key)`` until ``gate_release``.

        The gated reader captures the value it was answered with before it
        blocks, so the caller can change that record while the read is in flight
        exactly like a response computed before a concurrent write. Only the
        first read of ``key`` is gated; later readers pass through.
        """
        self.gate_entered = asyncio.Event()
        self.gate_release = asyncio.Event()
        self.gates[key] = self.gate_entered

    async def get_plugin_storage_keys(self):
        if self.fail:
            raise RuntimeError('fixture storage offline')
        self.keys_reads += 1
        return list(self.data)

    async def get_plugin_storage(self, key):
        if self.fail:
            raise RuntimeError('fixture storage offline')
        value = self.data[key]
        entered = self.gates.pop(key, None)
        if entered is not None:
            entered.set()
            await self.gate_release.wait()
        return value

    async def set_plugin_storage(self, key, value):
        # A detached Host commit survives cancellation of the caller, like real RPC.
        async def commit():
            self.started.set()
            await self.release.wait()
            if self.write_fault is not None:
                fault = self.write_fault(key)
                if fault is not None:
                    raise fault
            if self.fail:
                raise RuntimeError('fixture ambiguous commit')
            self.data[key] = value
        await asyncio.shield(asyncio.create_task(commit()))


def bind(plugin_cls, storage):
    plugin = plugin_cls()
    for name in ['get_plugin_storage_keys', 'get_plugin_storage', 'set_plugin_storage']:
        setattr(plugin, name, getattr(storage, name))
    return plugin


@pytest.mark.asyncio
async def test_langrag_telemetry_is_per_plugin_and_survives_restart():
    pc, _ = load_plugin('LangRAG')
    sa, sb = StorageFixture(), StorageFixture()
    a, b = bind(pc, sa), bind(pc, sb)
    await a.initialize()
    await b.initialize()
    assert hasattr(a, 'telemetry'), 'Telemetry must belong to the installation plugin'
    await a.telemetry.record_delete(collection_id='same', document_id='private-A', status='completed', duration_ms=1)
    assert (await b.telemetry.snapshot())['recent']['delete'] == []
    metrics = await b.telemetry.prometheus()
    warning_line = next(line for line in metrics.splitlines() if line.startswith('langrag_alerts_active{') and 'severity="warning"' in line)
    assert warning_line.endswith(' 0'), 'SDK persistence must not report JSONL-disabled warning'
    a2 = bind(pc, sa)
    await a2.initialize()
    assert (await a2.telemetry.snapshot())['recent']['delete'][0]['document_id'] == 'private-A'
    await a2.telemetry.clear()
    a3 = bind(pc, sa)
    await a3.initialize()
    assert (await a3.telemetry.snapshot())['recent']['delete'] == []


@pytest.mark.asyncio
async def test_text_parser_is_offloop(monkeypatch):
    load_plugin('LangRAG')
    from components.knowledge_engine.parser import FileParser
    import threading
    parser = FileParser()
    main_thread = threading.get_ident()
    monkeypatch.setattr(parser, '_decode_text', lambda data: str(threading.get_ident()))
    for filename in ['doc.txt', 'doc.unknown']:
        assert await parser.parse(b'x', filename) != str(main_thread)


@pytest.mark.asyncio
async def test_installation_revocation_releases_process_local_state():
    pc, ec = load_plugin('LangRAG')
    plugin = pc()
    engine = ec()
    engine.plugin = plugin
    await engine.initialize()
    binding = ('workspace', 'installation')
    lock = asyncio.Lock()
    engine._state._locks[(binding, 'kb')] = lock
    engine._state._fenced_keys(binding).add('ke.fence.v1.deadbeef')
    engine._state._fence_loaded.add(binding)
    if hasattr(engine._state, '_fence_load_locks'):
        # The single-flight load lock and the fence generation belong to the
        # binding too, so a revoked installation must not keep a stale pair.
        engine._state._fence_load_locks[binding] = asyncio.Lock()
        engine._state._fence_generation[binding] = 3
    await plugin.on_installation_revoked(binding)
    assert (binding, 'kb') not in engine._state._locks
    assert binding not in engine._state._fenced
    assert binding not in engine._state._fence_loaded
    if hasattr(engine._state, '_fence_load_locks'):
        assert binding not in engine._state._fence_load_locks
        assert binding not in engine._state._fence_generation


@pytest.mark.asyncio
async def test_langrag_fence_is_scoped_to_one_collection_and_survives_restart():
    """One knowledge base's ambiguous mutation must not block its siblings."""

    _, ec = load_plugin('LangRAG')
    engine = ec()
    plugin = StorageFixture()
    engine.plugin = plugin
    await engine.initialize()
    binding = engine._state.binding(plugin)

    async def boom():
        raise RuntimeError('host offline after dispatch')

    async def ok():
        return 7

    with pytest.raises(RuntimeError, match='host offline'):
        await engine._state.mutate(plugin, 'kb-a', boom, 'Host vector_upsert outcome unknown')

    # Only the failing knowledge base is fenced.
    assert engine._state.is_fenced(binding, 'kb-a')
    assert not engine._state.is_fenced(binding, 'kb-b')
    with pytest.raises(RuntimeError, match='fenced'):
        await engine._state.run(plugin, 'kb-a', ok)
    assert await engine._state.mutate(plugin, 'kb-b', ok, 'unrelated') == 7

    # A restarted worker still refuses the fenced knowledge base.
    restarted = ec()
    restarted.plugin = plugin
    with pytest.raises(RuntimeError, match='fenced'):
        await restarted._state.run(plugin, 'kb-a', ok)
    assert not restarted._state.is_fenced(restarted._state.binding(plugin), 'kb-b')

    # Deleting the knowledge base clears the fence.
    await restarted._state.clear_fence(plugin, 'kb-a')
    assert await restarted._state.run(plugin, 'kb-a', ok) == 7
