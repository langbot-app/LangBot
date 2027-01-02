"""Workspace-local control connections for lbctl. No Plugin Runtime or file bytes on this channel."""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field
import datetime as dt
import hashlib
import json
import math
import re
import secrets
import time
from collections.abc import Awaitable, Callable

import sqlalchemy as sa

from ...entity.persistence.agent_run import AgentRun
from ...entity.runtime_harness import IDENTIFIER
from ...pipeline.pool import get_query_execution_context
from ...utils.execution_lease import OWNER_ID
from .errors import RunnerExecutionError
from .runtime_options import catalog
from .event_log_store import EventLogStore
from .session_registry import AgentRunSession, get_session_registry

CONTROL_LIMIT = 512 * 1024
_MAX_BUFFERED = 2 * 1024 * 1024
_MAX_RUN_SECONDS = 3600
_OPTIONS_TIMEOUT = 25
_MAX_ACTIVE_RUNS = 8  # Same limit as lbctl's execution queue.
_PROBE_TIMEOUT = 2
_STREAM_AUTH_TTL = 2
_STEERING_WINDOW = 8  # lbctl bounds the pending ACP turns on the execution machine.
_ID = re.compile(IDENTIFIER)
_TOKEN = re.compile(r'lbr_[A-Za-z0-9_-]{43}')
_TERMINAL = ('run.completed', 'run.cancelled', 'run.failed')


def _scope(context):
    return context.instance_uuid, context.workspace_uuid, context.placement_generation


@dataclass(eq=False, slots=True)
class RuntimePeer:
    scope: tuple[str, str, int]
    runtime_id: str
    harnesses: tuple[str, ...]
    write: Callable[[str], Awaitable[None]] = field(repr=False)
    validate: Callable[[], Awaitable[bool]] = field(repr=False)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    closed: bool = False
    ready: bool = True
    detected: tuple[str, ...] = ()
    missing_adapters: tuple[str, ...] = ()
    lbctl_version: str = ''
    paired: bool = False
    capabilities: frozenset[str] = frozenset()
    close: Callable[[int], Awaitable[None]] | None = field(default=None, repr=False)
    runtime_options: bool = False
    probe_key: str | None = field(default=None, repr=False)
    probe: tuple[str, asyncio.Event] | None = field(default=None, repr=False)
    validated_until: float = 0
    option_requests: dict[str, asyncio.Future] = field(default_factory=dict, repr=False)

    async def send(self, message):
        payload = json.dumps(message, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
        if len(payload.encode()) > CONTROL_LIMIT:
            raise ValueError('Runtime control frame is too large')
        async with asyncio.timeout(10), self.lock:
            if self.closed:
                raise ConnectionError('Runtime disconnected')
            await self.write(payload)


@dataclass(eq=False, slots=True, repr=False)
class _Run:
    peer: RuntimePeer
    session: AgentRunSession
    digest: bytes
    deadline: float
    events: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(256))
    callbacks: set[asyncio.Task] = field(default_factory=set)
    buffered: int = 0
    ended: bool = False
    text: str = ''
    delivered: bool = False
    deliveries: set[str] = field(default_factory=set)
    wakeup: asyncio.TimerHandle | None = None

    def revoke(self):
        self.ended = True
        if self.wakeup is not None:
            self.wakeup.cancel()
        for task in self.callbacks:
            if task is not asyncio.current_task():
                task.cancel()

    def abort(self, reason, *, cancelled=False):
        self.revoke()
        while not self.events.empty():
            self.events.get_nowait()
        self.buffered = 0
        result = (
            {'type': 'run.cancelled', 'data': {'reason': reason, 'cleanup_confirmed': False}}
            if cancelled
            else {'type': 'run.failed', 'data': {'error': reason, 'code': 'runtime.disconnected'}}
        )
        self.events.put_nowait((result, 0))

    def result(self, frame):
        """Accept assistant text and progress, never arbitrary Host actions or message attachments."""
        kind = frame.get('type')
        if kind == 'run.event':
            event = frame.get('event')
            if not isinstance(event, dict) or not isinstance(event.get('data'), dict):
                raise ValueError('Invalid runtime event')
            kind, data = event.get('type'), event['data']
            if kind in ('tool_call.started', 'tool_call.updated'):
                return {'type': 'run.progress', 'data': {'stage': kind, 'message': str(data.get('title', ''))[:256]}}
            if kind == 'run.progress':
                return {
                    'type': kind,
                    'data': {'stage': str(data.get('stage', ''))[:256], 'message': str(data.get('message', ''))[:4096]},
                }
            if kind not in ('message.delta', 'message.completed') or self.delivered:
                raise ValueError('Unexpected runtime event')
            text = data.get('content')
            if not isinstance(text, str):
                raise ValueError('Invalid runtime message')
            if kind == 'message.delta':
                self.text += text
                if len(self.text.encode()) > CONTROL_LIMIT:
                    raise ValueError('Runtime message exceeds the control limit')
                return {
                    'type': kind,
                    'data': {'chunk': {'role': 'assistant', 'content': text, 'all_content': self.text}},
                }
            self.delivered = True
            self.text = ''
            return {'type': kind, 'data': {'message': {'role': 'assistant', 'content': text}}}
        if kind == 'run.completed':
            data = {'finish_reason': 'stop'}
            if self.text and not self.delivered:
                data['message'] = {'role': 'assistant', 'content': self.text}
        elif kind == 'run.failed':
            data = {'error': str(frame.get('error') or 'Runtime failed')[:4096], 'code': 'runtime.error'}
        elif kind == 'run.cancelled':
            data = {'reason': 'cancelled', 'cleanup_confirmed': frame.get('cleanup_confirmed') is True}
        else:
            raise ValueError('Unknown runtime control frame')
        return {'type': kind, 'data': data}


class RuntimeGateway:
    """An instance owns its live connections. Reconnecting never inherits an active run."""

    def __init__(self, ap):
        self.ap = ap
        self._peers: dict[tuple, RuntimePeer] = {}
        self._runs: dict[str, _Run] = {}

    async def _probe_existing(self, peer, key_id):
        # Only a reconnect using the same credential may challenge a live peer.
        # Legacy peers cannot answer and keep the normal disconnect timeout.
        if not peer.ready or not key_id or peer.probe_key != key_id or peer.probe:
            return
        nonce, pong = secrets.token_hex(16), asyncio.Event()
        peer.probe = nonce, pong
        try:
            async with asyncio.timeout(_PROBE_TIMEOUT):
                await peer.send({'type': 'runtime.ping', 'request_id': nonce})
                await pong.wait()
        except (TimeoutError, ConnectionError):
            self.detach(peer)
            if peer.close:
                with contextlib.suppress(Exception):
                    async with asyncio.timeout(_PROBE_TIMEOUT):
                        await peer.close(1001)
        finally:
            peer.probe = None

    async def attach(self, identity, hello, *, send, validate, close=None):
        node = hello.get('runtime_id')
        harnesses = hello.get('harnesses')
        detected = hello.get('detected', [])
        missing = hello.get('missing_adapters', [])
        version = hello.get('lbctl_version', '')
        capabilities = hello.get('capabilities', [])
        paired = getattr(identity, 'runtime_id', None)
        if paired is not None and paired != node:
            raise PermissionError('Runtime binding mismatch')
        if (
            hello.get('type') != 'runtime.hello'
            or type(hello.get('version')) is not int
            or hello['version'] != 1
            or not isinstance(node, str)
            or not _ID.fullmatch(node)
            or not isinstance(harnesses, list)
            or len(harnesses) > 64
            or (not harnesses and not paired and node != 'local')
            or not isinstance(missing, list)
            or len(missing) > 64
            or any(not isinstance(v, str) or not _ID.fullmatch(v) for v in missing)
            or len(set(missing)) != len(missing)
            or not isinstance(detected, list)
            or len(detected) > 64
            or any(not isinstance(v, str) or not _ID.fullmatch(v) for v in detected)
            or len(set(detected)) != len(detected)
            or type(hello.get('runtime_options', False)) is not bool
            or type(hello.get('runtime_probe', False)) is not bool
            or not isinstance(capabilities, list)
            or len(capabilities) > 64
            or any(not isinstance(v, str) or not _ID.fullmatch(v) for v in capabilities)
            or not isinstance(version, str)
            or not re.fullmatch(r'[a-zA-Z0-9._+-]{0,96}', version)
            or any(not isinstance(v, str) or not _ID.fullmatch(v) for v in harnesses)
            or len(set(harnesses)) != len(harnesses)
        ):
            raise ValueError('Invalid runtime registration')
        key = (_scope(identity), node)
        key_id = getattr(identity, 'api_key_uuid', None)
        if old := self._peers.get(key):
            await self._probe_existing(old, key_id)
            if key in self._peers:
                raise ValueError('Runtime already connected')
        if sum(scope == key[0] for scope, _ in self._peers) >= 64:
            raise ValueError('Runtime capacity exceeded')
        peer = RuntimePeer(
            key[0],
            node,
            tuple(harnesses),
            send,
            validate,
            ready=close is None,
            detected=tuple(detected),
            missing_adapters=tuple(missing),
            lbctl_version=version,
            runtime_options=hello.get('runtime_options', False),
            probe_key=key_id if hello.get('runtime_probe') else None,
            paired=paired is not None,
            capabilities=frozenset(capabilities),
            close=close,
        )
        self._peers[key] = peer
        return peer

    def detach(self, peer):
        if peer.closed:
            return
        peer.closed = True
        if peer.probe:
            peer.probe[1].set()
        self._peers.pop((peer.scope, peer.runtime_id), None)
        for future in peer.option_requests.values():
            if not future.done():
                future.set_result(None)
        for run in self._runs.values():
            if run.peer is peer and not run.ended:
                run.abort('Runtime disconnected')

    def connections(self, context):
        scope = _scope(context)
        return {
            node: peer
            for (owner, node), peer in self._peers.items()
            if owner == scope and peer.ready and not peer.closed
        }

    def active_runs(self, context, node):
        peer = self._peers.get((_scope(context), node))
        return sum(run.peer is peer and not run.ended for run in self._runs.values())

    async def revoke_machine(self, context, node):
        peer = self._peers.get((_scope(context), node))
        if not peer or not peer.paired:
            return
        self.detach(peer)
        with contextlib.suppress(Exception):
            async with asyncio.timeout(2), peer.lock:
                await peer.write(json.dumps({'type': 'runtime.revoked'}))
        if peer.close:
            with contextlib.suppress(Exception):
                async with asyncio.timeout(2):
                    await peer.close(1008)

    def available(self, context) -> list[tuple[str, str]]:
        return sorted((node, harness) for node, peer in self.connections(context).items() for harness in peer.harnesses)

    async def revalidate(self, peer, *, streaming=False):
        if not peer.closed:
            # Reuse a short positive check only for output chunks. Run starts,
            # callbacks, terminal frames and control operations always check live.
            now = time.monotonic()
            if streaming and now < peer.validated_until:
                return
            try:
                async with asyncio.timeout(10):
                    if await peer.validate() and not peer.closed:
                        peer.validated_until = now + _STREAM_AUTH_TTL
                        return
            except Exception:
                pass
            self.detach(peer)
        raise PermissionError('Runtime authorization expired')

    async def discover(self, peer, spec, options):
        """Request a fresh catalog on this connection only, without creating an Agent run."""
        if not peer.ready or not peer.runtime_options or spec.id not in peer.harnesses:
            raise ConnectionError('Runtime options unavailable')
        if len(peer.option_requests) >= 2:
            raise BlockingIOError('Runtime busy')
        request_id = secrets.token_hex(16)
        future = asyncio.get_running_loop().create_future()
        peer.option_requests[request_id] = future
        try:
            async with asyncio.timeout(_OPTIONS_TIMEOUT):
                await self.revalidate(peer)
                await peer.send(
                    {
                        'type': 'runtime.options',
                        'request_id': request_id,
                        'harness': spec.model_dump(exclude_none=True),
                        'provider': options.get('provider', ''),
                        'model': options.get('model', ''),
                    }
                )
                frame = await future
                if frame is None:
                    raise ConnectionError('Runtime disconnected')
                await self.revalidate(peer)
        finally:
            peer.option_requests.pop(request_id, None)
        try:
            result = catalog(
                frame.get('options'),
                harness=spec.id,
                requested_model=options.get('model', ''),
                provider=options.get('provider', ''),
            )
        except ValueError:
            raise ConnectionError('Invalid runtime catalog') from None
        # A failed model probe can still expose alternative local providers.
        if frame.get('error'):
            if frame['error'] != 'unavailable' or not result['providers']:
                raise ConnectionError('Runtime options unavailable')
            return {'providers': result['providers'], 'models': [], 'efforts': []}
        return result

    async def receive(self, peer, payload: str):
        if not isinstance(payload, str) or len(payload.encode()) > CONTROL_LIMIT or peer.closed:
            raise ValueError('Invalid runtime control frame')
        # Never journal or relay the bearer issued to the local child.
        frame = json.loads(_TOKEN.sub('[redacted]', payload))
        if not isinstance(frame, dict):
            raise ValueError('Invalid runtime control frame')
        if frame.get('type') == 'runtime.options.result':
            request_id = frame.get('request_id')
            future = peer.option_requests.get(request_id) if isinstance(request_id, str) else None
            if future is not None and not future.done():
                future.set_result(frame)
            return
        if frame.get('type') == 'runtime.pong' and peer.probe_key:
            if peer.probe and frame.get('request_id') == peer.probe[0]:
                peer.probe[1].set()
            return
        if frame.get('type') == 'runtime.ping':
            await self.revalidate(peer)
            await peer.send({'type': 'runtime.pong'})
            return
        run_id = frame.get('run_id')
        if not isinstance(run_id, str):
            raise ValueError('Invalid run id')
        run = self._runs.get(run_id)
        if run is None or run.peer is not peer or run.ended:
            return  # Late frames after cancellation, including from a previous connection.
        if frame.get('type') == 'run.steer.ack':
            delivery = frame.get('delivery_id')
            if isinstance(delivery, str) and delivery in run.deliveries:
                await self.revalidate(peer)
                await self._acknowledge(run_id, run, delivery)
            return
        if frame.get('type') not in ('run.event', *_TERMINAL):
            raise ValueError('Unknown runtime control frame')
        if frame.get('type') == 'run.event' and not isinstance(frame.get('event'), dict):
            raise ValueError('Invalid runtime control frame')
        await self.revalidate(peer, streaming=frame['type'] == 'run.event')
        if run.ended:
            return
        try:
            result = run.result(frame)
        except ValueError:
            run.abort('Invalid runtime result')
            await peer.send({'type': 'run.cancel', 'run_id': run_id})
            return
        if result['type'] in _TERMINAL:
            run.revoke()
        cost = len(payload.encode())
        if result['type'] == 'message.delta':
            cost += len(run.text.encode())
        if run.buffered + cost > _MAX_BUFFERED or run.events.full():
            run.abort('Runtime event buffer exceeded')
            await peer.send({'type': 'run.cancel', 'run_id': run_id})
            return
        run.buffered += cost
        run.events.put_nowait((result, cost))

    async def run(self, context, runtime_id, start: dict, *, timeout: float):
        run_id, harness = start['run_id'], start['harness']['id']
        peer = self._peers.get((_scope(context), runtime_id))
        runner_id = f'runtime:{runtime_id}/{harness}'
        if peer is None or not peer.ready or harness not in peer.harnesses:
            raise RunnerExecutionError(runner_id, 'Runtime not connected', retryable=True)
        if start.get('runtime_options') and not peer.runtime_options:
            raise RunnerExecutionError(runner_id, 'The connected runtime does not support model selection')
        if start.get('input_mode') == 'on-demand' and 'input_on_demand' not in peer.capabilities:
            raise RunnerExecutionError(runner_id, 'Runtime does not support on-demand input files')
        await self.revalidate(peer)
        session = await get_session_registry().get(run_id)
        if (
            not session
            or session['runner_id'] != runner_id
            or session['workspace_id'] != context.workspace_uuid
            or run_id in self._runs
            or peer.closed
        ):
            raise RunnerExecutionError(runner_id, 'Runtime session is not active')
        if peer.paired:
            from .runtime_access import authorize_binding

            if not await authorize_binding(self.ap, context, session, runner_id) or peer.closed:
                raise PermissionError('Runtime unavailable for this binding')
        # Keep admission adjacent to registration, with no await between them.
        if self.active_runs(context, runtime_id) >= _MAX_ACTIVE_RUNS:
            raise RunnerExecutionError(runner_id, 'Runtime busy', retryable=True)
        lifetime = min(timeout, _MAX_RUN_SECONDS)
        if not math.isfinite(lifetime) or lifetime <= 0:
            raise TimeoutError
        token = 'lbr_' + secrets.token_urlsafe(32)
        run = _Run(peer, session, hashlib.sha256(token.encode()).digest(), time.monotonic() + lifetime)
        self._runs[run_id] = run
        try:
            await peer.send(
                {**start, 'type': 'run.start', 'run_token': token, 'expires_at': math.ceil(time.time() + lifetime)}
            )
            del token
            self.wake_steering(run_id)
            while True:
                async with asyncio.timeout(run.deadline - time.monotonic()):
                    result, size = await run.events.get()
                    if result is None:
                        await self._deliver_steering(run_id, run)
                        continue
                run.buffered -= size
                if time.monotonic() >= run.deadline:
                    raise TimeoutError
                yield {**result, 'run_id': run_id}
                if result['type'] in _TERMINAL:
                    return
        finally:
            self._runs.pop(run_id, None)
            if not run.ended:
                run.revoke()
                with contextlib.suppress(Exception):
                    await peer.send({'type': 'run.cancel', 'run_id': run_id})

    def wake_steering(self, run_id):
        """Wake the transport reader. No work runs inside the publisher's transaction."""
        run = self._runs.get(run_id)
        if not run or run.ended or len(run.deliveries) >= _STEERING_WINDOW or not run.session['steering_queue']:
            return
        apis = run.session['authorization']['available_apis']
        if apis.get('steering_pull') and apis.get('steering_ack'):
            if not run.events.full():
                run.events.put_nowait((None, 0))

    async def _deliver_steering(self, run_id, run):
        """Bound outstanding turns and never replay an unacknowledged turn on the same connection."""
        registry = get_session_registry()
        store = EventLogStore(self.ap.persistence_mgr.get_db_engine())
        while not run.ended and len(run.deliveries) < _STEERING_WINDOW:
            if await registry.get(run_id) is not run.session:
                return
            items = await registry.pull_steering(run_id, mode='one', claim=True, in_flight=frozenset(run.deliveries))
            if not items:
                # A recovered record may still have a valid claim by a previous process.
                leases = [
                    i['_steering_lease_expires_at']
                    for i in run.session['steering_queue']
                    if i.get('_steering_lease_expires_at', 0) > time.time()
                    and i.get('_steering_delivery_id') not in run.deliveries
                ]
                if leases:
                    if run.wakeup is not None:
                        run.wakeup.cancel()
                    run.wakeup = asyncio.get_running_loop().call_later(
                        max(0, min(leases) - time.time()), self.wake_steering, run_id
                    )
                return
            item = items[0]
            delivery_id = item['delivery_id']
            if not await store.claim_steering_delivery(
                item['event']['event_id'],
                run_id=run_id,
                delivery_id=delivery_id,
                lease_expires_at=item['lease_expires_at'],
            ):
                await registry.ack_steering(run_id, [delivery_id])
                continue
            text = item['input'].get('text') or '\n'.join(
                c.get('text', '') for c in item['input'].get('contents', []) if c.get('type') == 'text'
            )
            if not text.strip():
                # No ACP turn can represent this item. Consume its durable claim
                # so a later message never waits for its lease to expire.
                await self._acknowledge(run_id, run, delivery_id)
                continue
            if run.ended:
                return
            await self.revalidate(run.peer)
            if run.ended:
                return
            run.deliveries.add(delivery_id)
            await run.peer.send({'type': 'run.steer', 'run_id': run_id, 'text': text, 'delivery_id': delivery_id})

    async def _acknowledge(self, run_id, run, delivery_id):
        auth = run.session['authorization']
        store = EventLogStore(self.ap.persistence_mgr.get_db_engine())
        accepted = await store.acknowledge_steering_deliveries(
            [delivery_id], run_id=run_id, workspace_id=auth['workspace_id'], conversation_id=auth['conversation_id']
        )
        if accepted:
            await get_session_registry().ack_steering(run_id, accepted)
            run.deliveries.discard(delivery_id)
            self.wake_steering(run_id)

    async def steer(self, run_id, text):
        run = self._runs.get(run_id)
        if run is None or run.ended:
            return False
        await self.revalidate(run.peer)
        if run.ended or time.monotonic() >= run.deadline:
            return False
        await run.peer.send({'type': 'run.steer', 'run_id': run_id, 'text': text})
        return True

    async def cancel(self, run_id):
        run = self._runs.get(run_id)
        if run is None or run.ended:
            return False
        run.abort('cancelled', cancelled=True)
        await run.peer.send({'type': 'run.cancel', 'run_id': run_id})
        return True

    @contextlib.asynccontextmanager
    async def callback(self, run_id, token, workspace):
        """Check admission before body handling, then cancel in-flight requests on revocation."""
        run = self._runs.get(run_id)
        if (
            run is None
            or run.ended
            or time.monotonic() >= run.deadline
            or not _TOKEN.fullmatch(token)
            or not secrets.compare_digest(hashlib.sha256(token.encode()).digest(), run.digest)
            or (workspace is not None and workspace != run.peer.scope[1])
        ):
            raise PermissionError('Inactive runtime token')
        await self.revalidate(run.peer)
        if run.ended or time.monotonic() >= run.deadline:
            raise PermissionError('Inactive runtime token')
        task = asyncio.current_task()
        run.callbacks.add(task)
        try:
            async with asyncio.timeout(run.deadline - time.monotonic()):
                yield run.session
        finally:
            run.callbacks.discard(task)

    async def authorize_callback(self, run_id, session):
        """Revalidate the same invocation after receiving a potentially slow upload."""
        run = self._runs.get(run_id)
        if (
            run is None
            or run.ended
            or run.session is not session
            or asyncio.current_task() not in run.callbacks
            or time.monotonic() >= run.deadline
        ):
            raise PermissionError('Inactive runtime session')
        await self.revalidate(run.peer)
        workspace = run.peer.scope[1]
        async with self.ap.persistence_mgr.tenant_uow(workspace) as uow:
            statement = sa.select(AgentRun.run_id).where(
                AgentRun.workspace_id == workspace,
                AgentRun.run_id == run_id,
                AgentRun.runner_id == run.session['runner_id'],
                AgentRun.status == 'running',
                AgentRun.execution_owner_id == OWNER_ID,
                AgentRun.execution_lease_expires_at > dt.datetime.now(dt.UTC).replace(tzinfo=None),
                AgentRun.cancel_requested_at.is_(None),
            )
            live = (await uow.execute(statement)).scalar_one_or_none()
        session = await get_session_registry().get(run_id)
        if (
            live is None
            or run.ended
            or session is not run.session
            or time.monotonic() >= run.deadline
            or session['workspace_id'] != workspace
            or _scope(get_query_execution_context(session['execution_query'])) != run.peer.scope
        ):
            raise PermissionError('Inactive runtime session')


def gateway_for(ap) -> RuntimeGateway:
    gateway = getattr(ap, '_runtime_gateway', None)
    if not isinstance(gateway, RuntimeGateway):
        gateway = RuntimeGateway(ap)
        ap._runtime_gateway = gateway
    return gateway
