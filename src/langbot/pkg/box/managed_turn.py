"""Cooperative ownership of a managed sandbox session by an active Runner invocation."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid

from langbot_plugin.box.async_utils import await_shielded_deferred_cancel
from langbot_plugin.box.errors import BoxValidationError

from ..i18n import t
from .backend_policy import PLATFORM_BACKENDS
from .compat import box_api

logger = logging.getLogger(__name__)


class ManagedBoxTurn:
    """Only the Runtime grants a hold, scoped to an existing session generation."""

    def __init__(self, run_id, action_context):
        self.run_id = run_id
        self.context = action_context
        self.id = uuid.uuid4().hex
        self.lock = asyncio.Lock()
        self._acquire_lock = asyncio.Lock()
        self.closed = False
        self.receipts: set[tuple[str, str, str]] = set()
        self._uncertain: set[tuple[str, str, str]] = set()
        self._suspended: tuple[str, str] | None = None
        self._waiting_depth = 0

    @classmethod
    def for_run(cls, box, query, run_id, context):
        if not getattr(box, 'managed_admission_required', False):
            return None
        backend = getattr(query, '_sandbox_backend', None)
        if backend not in PLATFORM_BACKENDS and not (backend == 'e2b' and box.allows_workspace_e2b):
            return None
        if not all(
            callable(getattr(box.client, method, None)) for method in ('retain_managed_turn', 'finish_managed_turn')
        ):
            return None
        return cls(run_id, box_api(box).action_context(context))

    async def acquire(self, client, create):
        # Serialize creates without making finish wait for a potentially slow RPC.
        async with self._acquire_lock:
            async with self.lock:
                if self.closed:
                    raise BoxValidationError(t('The Box turn has ended'))
                token = self.id

            async def collect():
                result = await create(token)
                async with self.lock:
                    if self.closed:
                        if result.get('managed_turn_tracked'):
                            receipt = (result['session_id'], result['session_generation'], token)
                            self._uncertain.add(receipt)
                            await self._release(client, {receipt})
                        raise BoxValidationError(t('The Box turn has ended'))
                    if not result.get('managed_turn_tracked'):
                        return result
                    session, generation = result['session_id'], result['session_generation']
                    if self.id == token:
                        self.track(session, generation)
                        return result

                    # An interaction rotated the token while create was in flight.
                    receipt = (session, generation, token)
                    self._uncertain.add(receipt)
                    try:
                        if self._waiting_depth > 0:
                            self._suspended = (session, generation)
                        else:
                            await self._retain(client, session, generation)
                    finally:
                        await self._release(client, {receipt})
                    return result

            return await await_shielded_deferred_cancel(collect())

    def track(self, session_id, generation):
        # A timeout can replace global while this invocation is still running.
        self.receipts = {item for item in self.receipts if item[0] != session_id or item[1] == generation}
        self.receipts.add((session_id, generation, self.id))
        self._suspended = None

    async def bind(self, client, run_id, session_id, generation):
        async with self.lock:
            if self.closed or self.run_id != run_id:
                raise BoxValidationError(t('The Box turn has ended'))
            await self._retain(client, session_id, generation)

    async def _retain(self, client, session_id, generation):
        receipt = (session_id, generation, self.id)
        if receipt in self.receipts:
            return
        # A cancelled or timed-out RPC may have registered the hold. Never use
        # an unconfirmed receipt to bind, but release it during finalization.
        self._uncertain.add(receipt)
        retained = await client.retain_managed_turn(*receipt, self.context)
        self._uncertain.discard(receipt)
        if not retained:
            raise BoxValidationError('The managed Box session is no longer available')
        self.track(session_id, generation)

    async def _release(self, client, receipts=None):
        if client is None:
            return
        if receipts is None:
            receipts = self.receipts | self._uncertain
        for receipt in receipts:
            try:
                await client.finish_managed_turn(*receipt, self.context)
            except Exception as exc:
                # The Runtime's idle/admission cleanup still applies. An uncertain wait
                # release can be retried at finalization without releasing a newer hold.
                logger.warning('Managed Box turn release failed (%s)', type(exc).__name__)
            else:
                self.receipts.discard(receipt)
                self._uncertain.discard(receipt)

    async def _resume(self, client):
        if self._suspended is None:
            return
        session, self._suspended = self._suspended, None
        try:
            await self._retain(client, *session)
        except Exception as exc:
            # A callback must not renew an expired grant or replace a stale session.
            # A later actual operation still validates admission and generation.
            logger.warning('Managed Box turn registration failed (%s)', type(exc).__name__)

    async def finish(self, client):
        self.closed = True
        async with self.lock:
            # A disconnected Runner can finish while its interaction is still pending.
            # File cleanup may have woken the VM, so release it again in that case.
            await self._resume(client)
            await self._release(client)

    @contextlib.asynccontextmanager
    async def waiting(self, client):
        # The first of several concurrent interactions to return reclaims the hold.
        entered = False
        try:
            async with self.lock:
                if not self.closed:
                    self._waiting_depth += 1
                    entered = True
                    for session_id, generation, token in self.receipts:
                        if token == self.id:
                            self._suspended = (session_id, generation)
                            break
                    self.id = uuid.uuid4().hex
                    if self._suspended:
                        await self._release(client)
            yield
        finally:
            if entered:
                self._waiting_depth -= 1
            async with self.lock:
                if not self.closed:
                    await self._resume(client)
