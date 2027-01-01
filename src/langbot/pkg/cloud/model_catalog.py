from __future__ import annotations

import asyncio
import hashlib
import time
import uuid
from datetime import datetime
from typing import Any, Literal, Protocol, runtime_checkable

import sqlalchemy
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from ..entity.persistence import model as persistence_model
from ..persistence.workspace_metadata import get_workspace_metadata, upsert_workspace_metadata
from ..workspace.errors import WorkspaceExecutionUnavailableError, WorkspaceInvariantError, WorkspaceNotFoundError
from .directory import HARD_MAX_ACTIVE_WORKSPACES


LANGBOT_MODELS_PROVIDER_REQUESTER = 'space-chat-completions'
LANGBOT_MODELS_PROVIDER_NAME = 'LangBot Models'
# WorkspaceMetadata key recording the catalog last committed to a Workspace.
APPLIED_CATALOG_MARKER_KEY = 'cloud_model_catalog.applied'
_APPLIED_CATALOG_MARKER_VERSION = 'v1'
# First wait before retrying Workspaces a pass had to skip; doubles per retry.
_UNAVAILABLE_RETRY_SECONDS = 15.0
_MODEL_RESOURCE_NAMESPACE = uuid.UUID('94c703ca-1df5-4e91-bcd3-74ac65cb7921')
SUPPORTED_MODEL_CATEGORIES = ('chat', 'embedding', 'rerank', 'tts', 'asr')
_SUPPORTED_CATEGORIES = set(SUPPORTED_MODEL_CATEGORIES)
_MODEL_TABLES = (
    persistence_model.LLMModel,
    persistence_model.EmbeddingModel,
    persistence_model.RerankModel,
    persistence_model.TTSModel,
    persistence_model.ASRModel,
)


class CloudModelCatalogItem(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)

    uuid: str = Field(min_length=1, max_length=255)
    model_id: str = Field(min_length=1, max_length=255)
    category: Literal['chat', 'embedding', 'rerank', 'tts', 'asr']
    default_voice: str | None = None
    llm_abilities: tuple[str, ...] = ()
    is_featured: bool = False
    featured_order: int = 0

    @field_validator('llm_abilities', mode='before')
    @classmethod
    def normalize_missing_abilities(cls, value: Any) -> Any:
        return () if value is None else value

    @field_validator('llm_abilities')
    @classmethod
    def validate_abilities(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not item.strip() or len(item) > 64 for item in value):
            raise ValueError('Model abilities must be non-empty strings of at most 64 characters')
        if len(set(value)) != len(value):
            raise ValueError('Model abilities must be unique')
        return value


class CloudWorkspaceModelBilling(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)

    workspace_uuid: str = Field(min_length=36, max_length=36)
    owner_account_uuid: str | None = Field(default=None, min_length=36, max_length=36)
    api_key: SecretStr | None = None
    credits: int | None = None

    @field_validator('workspace_uuid')
    @classmethod
    def validate_uuid(cls, value: str) -> str:
        return str(uuid.UUID(value))

    @field_validator('owner_account_uuid')
    @classmethod
    def validate_optional_uuid(cls, value: str | None) -> str | None:
        return None if value is None else str(uuid.UUID(value))


class CloudModelCatalogSnapshot(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)

    instance_uuid: str = Field(min_length=1, max_length=255)
    generated_at: datetime
    base_url: str = Field(min_length=1, max_length=512)
    models: tuple[CloudModelCatalogItem, ...]
    workspaces: tuple[CloudWorkspaceModelBilling, ...]

    @field_validator('base_url')
    @classmethod
    def validate_base_url(cls, value: str) -> str:
        normalized = value.rstrip('/')
        if not normalized.startswith('https://'):
            raise ValueError('Cloud model gateway base URL must use HTTPS')
        return normalized

    @field_validator('models')
    @classmethod
    def validate_models(cls, value: tuple[CloudModelCatalogItem, ...]) -> tuple[CloudModelCatalogItem, ...]:
        if len(value) > 500:
            raise ValueError('Cloud model catalog exceeds 500 models')
        identities = {(item.category, item.uuid) for item in value}
        if len(identities) != len(value):
            raise ValueError('Cloud model catalog contains duplicate model identities')
        return value

    @field_validator('workspaces')
    @classmethod
    def validate_workspaces(
        cls, value: tuple[CloudWorkspaceModelBilling, ...]
    ) -> tuple[CloudWorkspaceModelBilling, ...]:
        if len(value) > HARD_MAX_ACTIVE_WORKSPACES:
            raise ValueError(f'Cloud model catalog exceeds {HARD_MAX_ACTIVE_WORKSPACES} Workspaces')
        identities = {item.workspace_uuid for item in value}
        if len(identities) != len(value):
            raise ValueError('Cloud model catalog contains duplicate Workspaces')
        return value


@runtime_checkable
class CloudModelCatalogProvider(Protocol):
    async def fetch_model_catalog(self, instance_uuid: str) -> CloudModelCatalogSnapshot:
        """Fetch and verify the complete model catalog and Workspace billing projection."""
        ...


def system_provider_uuid(workspace_uuid: str) -> str:
    workspace = str(uuid.UUID(workspace_uuid))
    return str(uuid.uuid5(_MODEL_RESOURCE_NAMESPACE, f'{workspace}:provider:{LANGBOT_MODELS_PROVIDER_REQUESTER}'))


def system_model_uuid(workspace_uuid: str, category: str, upstream_uuid: str) -> str:
    workspace = str(uuid.UUID(workspace_uuid))
    if category not in _SUPPORTED_CATEGORIES:
        raise ValueError(f'Unsupported model category: {category}')
    if not upstream_uuid:
        raise ValueError('Upstream model UUID is required')
    return str(uuid.uuid5(_MODEL_RESOURCE_NAMESPACE, f'{workspace}:model:{category}:{upstream_uuid}'))


class CloudModelCatalogSyncService:
    """Reconcile Space-owned model catalog and Owner billing tokens into every Cloud Workspace."""

    def __init__(
        self,
        ap: Any,
        provider: CloudModelCatalogProvider,
        instance_uuid: str,
        *,
        sync_interval_seconds: float = 3600.0,
    ) -> None:
        if not isinstance(provider, CloudModelCatalogProvider):
            raise TypeError('Cloud model catalog sync requires a CloudModelCatalogProvider')
        if sync_interval_seconds < 10:
            raise ValueError('Cloud model catalog sync interval must be at least 10 seconds')
        self.ap = ap
        self.provider = provider
        self.instance_uuid = instance_uuid
        self.sync_interval_seconds = float(sync_interval_seconds)
        # A tenant UoW commits one Workspace at a time. Keep a durable in-memory
        # convergence marker so a failed runtime reload is retried even when the
        # following database reconciliation is a no-op.
        self._runtime_reload_pending: set[str] = set()
        self._workspace_credits: dict[str, int | None] = {}
        self._sync_requested = asyncio.Event()
        # Digest of the desired state last committed per Workspace. Directory
        # changes wake the loop many times an hour; with thousands of Workspaces
        # an incremental pass only reconciles Workspaces whose desired state
        # changed (or that are new), while the periodic pass stays a full
        # reconcile that also repairs drift in the database.
        self._applied_digests: dict[str, str] = {}
        self._last_full_sync_at: float | None = None
        # Workspaces the last pass left without their desired catalog because
        # execution was unavailable, e.g. a stale directory projection.
        self._skipped_unavailable = False
        self._retry_delay_seconds: float | None = None

    def get_workspace_credits(self, workspace_uuid: str) -> int | None:
        """Return the latest signed owner-credit projection for a Workspace."""
        return self._workspace_credits.get(str(uuid.UUID(workspace_uuid)))

    async def initialize(self, *, startup_metadata: dict[str, dict[str, str]] | None = None) -> None:
        # Boot trusts each Workspace's persisted applied-catalog marker, so a
        # restart only rewrites Workspaces whose catalog or billing changed.
        # The hourly full pass in ``run`` still reconciles every Workspace.
        await self.sync_once(reload_runtime=False, trust_persisted_markers=True, startup_metadata=startup_metadata)
        # Directory refresh already runs while the application is being built,
        # before it can reach this service. Workspaces it added after the
        # startup listing are picked up by one incremental pass in ``run``.
        self.request_sync()

    def _full_sync_due(self) -> bool:
        return (
            self._last_full_sync_at is None or time.monotonic() - self._last_full_sync_at >= self.sync_interval_seconds
        )

    def request_sync(self) -> None:
        """Wake the catalog loop after a directory Workspace change."""

        self._sync_requested.set()

    def _schedule_retry(self, needed: bool) -> None:
        """Retry unavailable Workspaces soon, backing off to the regular interval.

        The projection becoming usable again does not request a sync, so without
        this a new Workspace waits for the next directory change or full pass.
        """
        if not needed:
            self._retry_delay_seconds = None
        elif self._retry_delay_seconds is None:
            self._retry_delay_seconds = min(_UNAVAILABLE_RETRY_SECONDS, self.sync_interval_seconds)
        else:
            self._retry_delay_seconds = min(self._retry_delay_seconds * 2, self.sync_interval_seconds)

    async def run(self) -> None:
        while True:
            try:
                await asyncio.wait_for(
                    self._sync_requested.wait(),
                    timeout=self._retry_delay_seconds or self.sync_interval_seconds,
                )
            except TimeoutError:
                pass
            self._sync_requested.clear()
            try:
                await self.sync_once(reload_runtime=True, incremental=not self._full_sync_due())
                self._schedule_retry(self._skipped_unavailable)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._schedule_retry(self._skipped_unavailable or isinstance(exc, WorkspaceExecutionUnavailableError))
                # Exception messages can contain rendered SQL bound values,
                # including provider API keys. Log only the exception class.
                self.ap.logger.warning(f'Cloud model catalog synchronization failed ({type(exc).__name__})')

    async def sync_once(
        self,
        *,
        reload_runtime: bool = True,
        incremental: bool = False,
        trust_persisted_markers: bool = False,
        startup_metadata: dict[str, dict[str, str]] | None = None,
    ) -> dict[str, int]:
        """Reconcile the catalog into Workspaces.

        ``incremental`` skips Workspaces whose desired state is unchanged since
        their last committed reconcile; a full pass reconciles every Workspace.
        ``trust_persisted_markers`` (boot only) additionally skips Workspaces
        whose durable applied-catalog marker already matches, without loading
        their ~50 model rows.

        Workspaces that never received a catalog go first, and ones created
        while a long pass is running are provisioned before it continues: their
        owners are waiting in the setup wizard for a usable model.
        """
        summary = {'workspaces': 0, 'created': 0, 'updated': 0, 'deleted': 0}
        full_pass_started_at = None if incremental else time.monotonic()
        snapshot: CloudModelCatalogSnapshot | None = None
        sync_error: Exception | None = None
        reload_error: Exception | None = None
        workspace_uuids: list[str] = []
        # Bindings validated by this pass. Validation opens a tenant transaction
        # per Workspace, so it happens right before a Workspace is written:
        # validating all of them up front would hold back new Workspaces.
        bindings: dict[str, Any] = {}
        requested_during_pass = False
        self._skipped_unavailable = False
        try:
            if trust_persisted_markers:
                # Boot shares one validated listing across all managers.
                snapshot = await self._fetch_snapshot()
                active_bindings = await self.ap.workspace_service.list_active_execution_bindings()
                bindings = {binding.workspace_uuid: binding for binding in active_bindings}
                workspace_uuids = list(bindings)
            else:
                # Listed before the fetch, so the snapshot covers every entry.
                workspace_uuids = await self.ap.workspace_service.list_active_execution_workspace_uuids()
                snapshot = await self._fetch_snapshot()
            self._runtime_reload_pending.intersection_update(workspace_uuids)
            billing_by_workspace = {item.workspace_uuid: item for item in snapshot.workspaces}
            missing = [
                workspace_uuid for workspace_uuid in workspace_uuids if workspace_uuid not in billing_by_workspace
            ]
            if missing:
                raise ValueError(
                    f'Cloud model catalog is missing billing projections for {len(missing)} active Workspaces'
                )

            catalog_digest = self._catalog_digest(snapshot)
            for workspace_uuid in sorted(workspace_uuids, key=lambda item: item in self._applied_digests):
                if not trust_persisted_markers and self._sync_requested.is_set():
                    self._sync_requested.clear()
                    requested_during_pass = True
                    await self._provision_new_workspaces(set(workspace_uuids), reload_runtime=reload_runtime)
                billing = billing_by_workspace[workspace_uuid]
                desired_digest = self._workspace_digest(catalog_digest, billing)
                marker_matches = (
                    trust_persisted_markers
                    and startup_metadata is not None
                    and startup_metadata[workspace_uuid].get(APPLIED_CATALOG_MARKER_KEY)
                    == self._applied_marker(desired_digest)
                )
                if marker_matches or (incremental and self._applied_digests.get(workspace_uuid) == desired_digest):
                    self._applied_digests[workspace_uuid] = desired_digest
                    summary['workspaces'] += 1
                    self._workspace_credits[workspace_uuid] = billing.credits
                    continue
                if workspace_uuid not in bindings:
                    binding = await self._active_binding(workspace_uuid)
                    if binding is None:
                        if self._applied_digests.get(workspace_uuid) != desired_digest:
                            self._skipped_unavailable = True
                        continue
                    bindings[workspace_uuid] = binding
                counts = await self._reconcile_workspace(
                    workspace_uuid,
                    snapshot,
                    billing,
                    desired_digest,
                    reload_runtime=reload_runtime,
                    skip_if_marker_matches=trust_persisted_markers,
                )
                summary['workspaces'] += 1
                for key in ('created', 'updated', 'deleted'):
                    summary[key] += counts[key]
            if full_pass_started_at is not None:
                self._last_full_sync_at = full_pass_started_at
                # Keep Workspaces provisioned while this pass was running.
                active = (
                    set(await self.ap.workspace_service.list_active_execution_workspace_uuids())
                    if requested_during_pass
                    else set(workspace_uuids)
                )
                for workspace_uuid in set(self._applied_digests) - active:
                    del self._applied_digests[workspace_uuid]
        except Exception as exc:
            sync_error = exc
        finally:
            if requested_during_pass:
                # Only new Workspaces were handled above. Another pass picks up
                # the other changes behind that request, such as a new owner.
                self._sync_requested.set()
            if reload_runtime:
                reload_error = await self._reload_pending_runtimes(set(workspace_uuids), bindings)

        if sync_error is not None:
            if reload_error is not None:
                raise sync_error from reload_error
            raise sync_error
        if reload_error is not None:
            raise reload_error

        changed = any(summary[key] > 0 for key in ('created', 'updated', 'deleted'))
        if changed and snapshot is not None:
            self.ap.logger.info(
                'Cloud model catalog synchronized '
                f'({summary["workspaces"]} Workspaces, {len(snapshot.models)} models, '
                f'created={summary["created"]}, updated={summary["updated"]}, deleted={summary["deleted"]})'
            )
        return summary

    async def _fetch_snapshot(self) -> CloudModelCatalogSnapshot:
        snapshot = await self.provider.fetch_model_catalog(self.instance_uuid)
        if snapshot.instance_uuid != self.instance_uuid:
            raise ValueError('Cloud model catalog targets another LangBot instance')
        return snapshot

    async def _active_binding(self, workspace_uuid: str) -> Any | None:
        """Validate one listed Workspace; ``None`` when it stopped being usable since."""
        try:
            return await self.ap.workspace_service.get_execution_binding(workspace_uuid)
        except (WorkspaceExecutionUnavailableError, WorkspaceInvariantError, WorkspaceNotFoundError) as exc:
            self.ap.logger.warning(
                f'Skipping model catalog for Workspace {workspace_uuid} without a valid binding ({type(exc).__name__})'
            )
            return None

    async def _provision_new_workspaces(self, known: set[str], *, reload_runtime: bool) -> None:
        """Give Workspaces created during a long pass their catalog right away.

        Failures are left to the pass that follows: this one must not abort the
        reconcile it interrupts.
        """
        try:
            workspace_uuids = [
                workspace_uuid
                for workspace_uuid in await self.ap.workspace_service.list_active_execution_workspace_uuids()
                if workspace_uuid not in known and workspace_uuid not in self._applied_digests
            ]
            if not workspace_uuids:
                return
            snapshot = await self._fetch_snapshot()
            billing_by_workspace = {item.workspace_uuid: item for item in snapshot.workspaces}
            catalog_digest = self._catalog_digest(snapshot)
            bindings: dict[str, Any] = {}
            for workspace_uuid in workspace_uuids:
                billing = billing_by_workspace.get(workspace_uuid)
                binding = await self._active_binding(workspace_uuid) if billing is not None else None
                if billing is None or binding is None:
                    continue
                bindings[workspace_uuid] = binding
                await self._reconcile_workspace(
                    workspace_uuid,
                    snapshot,
                    billing,
                    self._workspace_digest(catalog_digest, billing),
                    reload_runtime=reload_runtime,
                )
            if reload_runtime:
                await self._reload_pending_runtimes(set(bindings), bindings)
        except Exception as exc:
            # As in ``run``, the message can contain provider API keys.
            self.ap.logger.warning(f'Cloud model catalog provisioning of new Workspaces failed ({type(exc).__name__})')

    async def _reconcile_workspace(
        self,
        workspace_uuid: str,
        snapshot: CloudModelCatalogSnapshot,
        billing: CloudWorkspaceModelBilling,
        desired_digest: str,
        *,
        reload_runtime: bool,
        skip_if_marker_matches: bool = False,
    ) -> dict[str, int]:
        # Forget the digest first so a failed reconcile is retried.
        self._applied_digests.pop(workspace_uuid, None)
        counts = await self._sync_workspace(
            workspace_uuid,
            snapshot,
            billing,
            desired_digest=desired_digest,
            skip_if_marker_matches=skip_if_marker_matches,
        )
        if reload_runtime and any(counts.values()):
            # _sync_workspace returns only after its tenant UoW commits.
            self._runtime_reload_pending.add(workspace_uuid)
        self._applied_digests[workspace_uuid] = desired_digest
        self._workspace_credits[workspace_uuid] = billing.credits
        return counts

    async def _reload_pending_runtimes(self, active: set[str], bindings: dict[str, Any]) -> Exception | None:
        """Reload changed runtimes among ``active``; return the last failure."""
        model_mgr = getattr(self.ap, 'model_mgr', None)
        if model_mgr is None:
            return None
        reload_error: Exception | None = None
        started = time.monotonic()
        refreshed = 0
        for workspace_uuid in sorted(self._runtime_reload_pending & active):
            try:
                binding = bindings.get(workspace_uuid) or await self._active_binding(workspace_uuid)
                if binding is None:
                    continue
                if await model_mgr.refresh_workspace_models(binding):
                    refreshed += 1
            except Exception as exc:
                # SQL errors can include bound provider credentials.
                reload_error = RuntimeError(f'Workspace model reload failed ({type(exc).__name__})')
            else:
                self._runtime_reload_pending.discard(workspace_uuid)
        self.ap.logger.info(
            f'Refreshed runtime models for {refreshed} Workspaces in {time.monotonic() - started:.3f} s'
        )
        return reload_error

    async def _sync_workspace(
        self,
        workspace_uuid: str,
        snapshot: CloudModelCatalogSnapshot,
        billing: CloudWorkspaceModelBilling,
        *,
        desired_digest: str | None = None,
        skip_if_marker_matches: bool = False,
    ) -> dict[str, int]:
        counts = {'created': 0, 'updated': 0, 'deleted': 0}
        provider_uuid = system_provider_uuid(workspace_uuid)
        desired_keys = [billing.api_key.get_secret_value()] if billing.api_key is not None else []
        marker = self._applied_marker(desired_digest) if desired_digest is not None else None

        async with self.ap.persistence_mgr.tenant_uow(workspace_uuid) as uow:
            applied = (
                await get_workspace_metadata(uow, workspace_uuid, APPLIED_CATALOG_MARKER_KEY)
                if marker is not None
                else None
            )
            if skip_if_marker_matches and marker is not None and applied == marker:
                return counts
            provider = await uow.session.scalar(
                sqlalchemy.select(persistence_model.ModelProvider).where(
                    persistence_model.ModelProvider.uuid == provider_uuid
                )
            )
            provider_values = {
                'workspace_uuid': workspace_uuid,
                'name': LANGBOT_MODELS_PROVIDER_NAME,
                'requester': LANGBOT_MODELS_PROVIDER_REQUESTER,
                'base_url': snapshot.base_url,
                'api_keys': desired_keys,
            }
            if provider is None:
                provider = persistence_model.ModelProvider(uuid=provider_uuid, **provider_values)
                uow.session.add(provider)
                await uow.session.flush()
                counts['created'] += 1
            elif self._update_entity(provider, provider_values):
                counts['updated'] += 1

            existing_by_table: dict[type, dict[str, Any]] = {}
            for table in _MODEL_TABLES:
                rows = (
                    await uow.session.scalars(sqlalchemy.select(table).where(table.provider_uuid == provider_uuid))
                ).all()
                existing_by_table[table] = {row.uuid: row for row in rows}

            desired_ids: dict[type, set[str]] = {table: set() for table in _MODEL_TABLES}
            for item in snapshot.models:
                table, values = self._model_values(workspace_uuid, provider_uuid, item)
                model_uuid = system_model_uuid(workspace_uuid, item.category, item.uuid)
                desired_ids[table].add(model_uuid)
                existing = existing_by_table[table].get(model_uuid)
                if existing is None:
                    uow.session.add(table(uuid=model_uuid, **values))
                    counts['created'] += 1
                elif self._update_entity(existing, values):
                    counts['updated'] += 1

            for table, entities in existing_by_table.items():
                for model_uuid, entity in entities.items():
                    if model_uuid not in desired_ids[table]:
                        await uow.session.delete(entity)
                        counts['deleted'] += 1

            if marker is not None and applied != marker:
                # Same transaction as the rows above: the marker can never claim
                # a catalog that was not committed.
                await upsert_workspace_metadata(
                    uow,
                    workspace_uuid,
                    APPLIED_CATALOG_MARKER_KEY,
                    marker,
                    target=self.ap.persistence_mgr,
                )

        return counts

    @staticmethod
    def _applied_marker(desired_digest: str) -> str:
        # Hash again so the stored value is not the in-memory digest that
        # folds in the Workspace API key; bump the version when
        # ``_sync_workspace``/``_model_values`` change what a catalog writes.
        payload = f'{_APPLIED_CATALOG_MARKER_VERSION}\0{desired_digest}'
        return f'{_APPLIED_CATALOG_MARKER_VERSION}:{hashlib.sha256(payload.encode()).hexdigest()}'

    @staticmethod
    def _catalog_digest(snapshot: CloudModelCatalogSnapshot) -> str:
        digest = hashlib.sha256(snapshot.base_url.encode())
        for item in snapshot.models:
            digest.update(b'\0' + item.model_dump_json().encode())
        return digest.hexdigest()

    @staticmethod
    def _workspace_digest(catalog_digest: str, billing: CloudWorkspaceModelBilling) -> str:
        api_key = billing.api_key.get_secret_value() if billing.api_key is not None else ''
        return hashlib.sha256(f'{catalog_digest}\0{api_key}'.encode()).hexdigest()

    @staticmethod
    def _update_entity(entity: Any, values: dict[str, Any]) -> bool:
        changed = False
        for key, value in values.items():
            if getattr(entity, key) != value:
                setattr(entity, key, value)
                changed = True
        return changed

    @staticmethod
    def _model_values(
        workspace_uuid: str,
        provider_uuid: str,
        item: CloudModelCatalogItem,
    ) -> tuple[type, dict[str, Any]]:
        ranking = 100 - item.featured_order if item.is_featured else 0
        common = {
            'workspace_uuid': workspace_uuid,
            'name': item.model_id,
            'provider_uuid': provider_uuid,
            'extra_args': {},
            'prefered_ranking': ranking,
        }
        if item.category == 'chat':
            return persistence_model.LLMModel, {
                **common,
                'abilities': list(item.llm_abilities),
                'context_length': None,
            }
        if item.category == 'embedding':
            return persistence_model.EmbeddingModel, common
        if item.category == 'rerank':
            return persistence_model.RerankModel, common
        if item.category == 'tts':
            if item.default_voice:
                common['extra_args'] = {'voice': item.default_voice}
            return persistence_model.TTSModel, common
        if item.category == 'asr':
            return persistence_model.ASRModel, common
        raise ValueError(f'Unsupported model category: {item.category}')


async def models_gateway(ap, workspace_uuid):
    rows = await ap.persistence_mgr.execute_async(
        sqlalchemy.select(persistence_model.ModelProvider.base_url, persistence_model.ModelProvider.api_keys).where(
            persistence_model.ModelProvider.workspace_uuid == workspace_uuid,
            persistence_model.ModelProvider.requester == LANGBOT_MODELS_PROVIDER_REQUESTER,
        )
    )
    row = rows.first()
    keys = [key for key in (row.api_keys or []) if key] if row else []
    return (row.base_url.rstrip('/'), keys[0]) if keys else None
