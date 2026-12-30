"""Survey manager: tracks events per Workspace, communicates with Space to fetch/submit surveys."""

from __future__ import annotations

import asyncio
import dataclasses
import json

import httpx
import sqlalchemy as sa

from ..core import app as core_app
from ..core import entities as core_entities
from ..entity.persistence.metadata import Metadata
from ..persistence.workspace_metadata import (
    delete_workspace_metadata,
    get_workspace_metadata_map,
    upsert_workspace_metadata,
)
from ..utils import constants, httpclient

SURVEY_TRIGGERED_KEY = 'survey_triggered_events'
BOT_RESPONSE_COUNT_KEY = 'survey_bot_response_count'
PENDING_SURVEY_KEY = 'survey_pending'

# Milestone events fired when a Workspace accumulates this many successful bot
# responses. Each threshold N emits ``bot_response_success_<N>`` once. Keep in
# sync with KNOWN_SURVEY_EVENTS in the Space admin survey page.
BOT_RESPONSE_MILESTONES: tuple[int, ...] = (20, 100)


def bot_response_milestone_event(threshold: int) -> str:
    return f'bot_response_success_{threshold}'


BOT_RESPONSE_MILESTONE_EVENTS: tuple[str, ...] = tuple(
    bot_response_milestone_event(threshold) for threshold in BOT_RESPONSE_MILESTONES
)

# Backward-compatible aliases for the original single milestone.
BOT_RESPONSE_MILESTONE = 100
BOT_RESPONSE_MILESTONE_EVENT = bot_response_milestone_event(BOT_RESPONSE_MILESTONE)


@dataclasses.dataclass(slots=True)
class _WorkspaceSurveyState:
    """In-memory view of one Workspace's survey rows; ``lock`` orders load and writes."""

    lock: asyncio.Lock = dataclasses.field(default_factory=asyncio.Lock)
    loaded: bool = False
    triggered_events: set[str] = dataclasses.field(default_factory=set)
    bot_response_count: int = 0
    pending_survey: dict | None = None


class SurveyManager:
    """Manages survey lifecycle: event tracking, pending survey fetch, submission.

    All survey state belongs to a Workspace. One Cloud instance hosts many
    Workspaces, so nothing here may be shared at instance level.
    """

    def __init__(self, ap: core_app.Application):
        self.ap = ap
        self._space_url: str = ''
        self._states: dict[str, _WorkspaceSurveyState] = {}

    async def initialize(self):
        space_config = self.ap.instance_config.data.get('space', {})
        self._space_url = space_config.get('url', '').rstrip('/')

    def _state(self, workspace_uuid: str) -> _WorkspaceSurveyState:
        return self._states.setdefault(workspace_uuid, _WorkspaceSurveyState())

    async def _load(self, workspace_uuid: str, state: _WorkspaceSurveyState) -> None:
        """Load the Workspace's rows once. The caller holds ``state.lock``.

        Failures propagate: treating them as empty state would overwrite the
        stored count and show already-answered surveys again.
        """
        if state.loaded:
            return
        persistence_mgr = self.ap.persistence_mgr
        async with persistence_mgr.tenant_uow(workspace_uuid) as uow:
            values = await get_workspace_metadata_map(
                uow, workspace_uuid, (SURVEY_TRIGGERED_KEY, BOT_RESPONSE_COUNT_KEY, PENDING_SURVEY_KEY)
            )
            legacy_keys = [key for key in (SURVEY_TRIGGERED_KEY, BOT_RESPONSE_COUNT_KEY) if key not in values]
            # Self-hosted instances kept this state per instance before it moved
            # to the Workspace; carry it over so they don't see old surveys
            # again. On Cloud those rows mix every tenant and must be ignored.
            if legacy_keys and persistence_mgr.mode.value != 'cloud_runtime':
                result = await uow.execute(sa.select(Metadata.key, Metadata.value).where(Metadata.key.in_(legacy_keys)))
                values.update(dict(result.all()))

        state.triggered_events = set(json.loads(values.get(SURVEY_TRIGGERED_KEY) or '[]'))
        state.bot_response_count = int(values.get(BOT_RESPONSE_COUNT_KEY) or 0)
        state.pending_survey = json.loads(values.get(PENDING_SURVEY_KEY) or 'null')
        state.loaded = True

    async def _save(self, workspace_uuid: str, values: dict[str, str]) -> None:
        async with self.ap.persistence_mgr.tenant_uow(workspace_uuid) as uow:
            for key, value in values.items():
                await upsert_workspace_metadata(uow, workspace_uuid, key, value, target=self.ap.persistence_mgr)

    def _is_space_configured(self) -> bool:
        space_config = self.ap.instance_config.data.get('space', {})
        if space_config.get('disable_telemetry', False):
            return False
        return bool(self._space_url)

    async def record_bot_response_success(self, workspace_uuid: str):
        """Count a successful bot response; fires each milestone event at its threshold.

        Called by the chat handler after each successful (non-WebSocket) response.
        The count is persisted so it survives restarts. Once every milestone event
        has been triggered, counting stops (no further writes needed).
        """
        if not self._is_space_configured():
            return

        state = self._state(workspace_uuid)
        async with state.lock:
            await self._load(workspace_uuid, state)
            if state.triggered_events.issuperset(BOT_RESPONSE_MILESTONE_EVENTS):
                return
            count = state.bot_response_count + 1
            fired = [
                event
                for threshold, event in zip(BOT_RESPONSE_MILESTONES, BOT_RESPONSE_MILESTONE_EVENTS)
                if count >= threshold and event not in state.triggered_events
            ]
            values = {BOT_RESPONSE_COUNT_KEY: str(count)}
            if fired:
                values[SURVEY_TRIGGERED_KEY] = json.dumps(sorted(state.triggered_events.union(fired)))
            await self._save(workspace_uuid, values)
            state.bot_response_count = count
            state.triggered_events.update(fired)

        for event in fired:
            self._schedule_fetch(workspace_uuid, event)

    async def trigger_event(self, workspace_uuid: str, event: str):
        """Called when an event occurs in a Workspace. Checks Space for a pending survey."""
        if not self._is_space_configured():
            return

        state = self._state(workspace_uuid)
        async with state.lock:
            await self._load(workspace_uuid, state)
            if event in state.triggered_events:
                return
            await self._save(
                workspace_uuid,
                {SURVEY_TRIGGERED_KEY: json.dumps(sorted(state.triggered_events | {event}))},
            )
            state.triggered_events.add(event)

        self._schedule_fetch(workspace_uuid, event)

    def _schedule_fetch(self, workspace_uuid: str, event: str) -> None:
        self.ap.task_mgr.create_task(
            self._fetch_pending_survey(workspace_uuid, event),
            kind='survey-fetch',
            name=f'survey-fetch-{event}',
            scopes=[core_entities.LifecycleControlScope.APPLICATION],
            instance_uuid=self.ap.workspace_service.instance_uuid,
            workspace_uuid=workspace_uuid,
        )

    async def _fetch_pending_survey(self, workspace_uuid: str, event: str):
        """Fetch pending survey from Space for this event."""
        try:
            url = f'{self._space_url}/api/v1/survey/pending'
            payload = {
                'instance_id': constants.instance_id,
                'workspace_id': workspace_uuid,
                'event': event,
            }
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(10),
                event_hooks=httpclient.httpx_response_limit_hooks(),
            ) as client:
                resp = await client.post(url, json=payload)
                if resp.status_code != 200:
                    return
                data = await httpclient.parse_json_response(resp)
            survey = data.get('data', {}).get('survey') if data.get('code') == 0 else None
            if not survey:
                return
            state = self._state(workspace_uuid)
            async with state.lock:
                await self._load(workspace_uuid, state)
                await self._save(workspace_uuid, {PENDING_SURVEY_KEY: json.dumps(survey)})
                state.pending_survey = survey
            self.ap.logger.info(f'Survey pending: {survey.get("survey_id")}')
        except Exception as e:
            self.ap.logger.debug(f'Failed to fetch pending survey: {e}')

    async def get_pending_survey(self, workspace_uuid: str) -> dict | None:
        """Return the Workspace's pending survey (if any) for the frontend to display."""
        if not self._is_space_configured():
            return None
        state = self._state(workspace_uuid)
        try:
            async with state.lock:
                await self._load(workspace_uuid, state)
        except Exception as e:
            self.ap.logger.debug(f'Failed to load pending survey: {e}')
            return None
        return state.pending_survey

    async def _clear_pending_survey(self, workspace_uuid: str, survey_id: str) -> None:
        """Clear the pending survey once any member of the Workspace responded or dismissed it."""
        state = self._state(workspace_uuid)
        try:
            async with state.lock:
                await self._load(workspace_uuid, state)
                # A stale tab may answer an older survey than the pending one.
                if not state.pending_survey or state.pending_survey.get('survey_id') != survey_id:
                    return
                state.pending_survey = None
                async with self.ap.persistence_mgr.tenant_uow(workspace_uuid) as uow:
                    await delete_workspace_metadata(uow, workspace_uuid, (PENDING_SURVEY_KEY,))
        except Exception as e:
            self.ap.logger.warning(f'Failed to clear pending survey: {e}')

    async def _build_base_metadata(self, user_email: str | None = None) -> dict:
        metadata = {
            'version': constants.semantic_version,
            'instance_id': constants.instance_id,
        }
        if user_email:
            metadata['login_account'] = user_email
            try:
                user_obj = await self.ap.user_service.get_user_by_email(user_email)
                metadata['account_type'] = getattr(user_obj, 'account_type', '') or 'local'
                metadata['space_account_uuid'] = getattr(user_obj, 'space_account_uuid', '') or ''
            except Exception:
                pass
        return metadata

    async def submit_response(
        self,
        workspace_uuid: str,
        survey_id: str,
        answers: dict,
        completed: bool = True,
        user_email: str | None = None,
    ) -> bool:
        """Submit a survey response to Space.

        ``user_email`` is the logged-in WebUI account; it lets Space attribute the
        response (e.g. to reward an adopted answer to the matching account).
        """
        if not self._is_space_configured():
            return False
        try:
            url = f'{self._space_url}/api/v1/survey/respond'
            payload = {
                'survey_id': survey_id,
                'instance_id': constants.instance_id,
                'workspace_id': workspace_uuid,
                'answers': answers,
                'metadata': await self._build_base_metadata(user_email),
                'completed': completed,
            }
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(10),
                event_hooks=httpclient.httpx_response_limit_hooks(),
            ) as client:
                resp = await client.post(url, json=payload)
                # 404: the survey was closed on Space, so stop showing it.
                if resp.status_code in (200, 404):
                    await self._clear_pending_survey(workspace_uuid, survey_id)
                return resp.status_code == 200
        except Exception as e:
            self.ap.logger.warning(f'Failed to submit survey response: {e}')
        return False

    async def submit_feedback(
        self,
        workspace_uuid: str,
        content: str,
        attachments: list[dict],
        user_email: str | None = None,
    ) -> bool:
        """Submit an on-demand user feedback item to Space."""
        if not self._is_space_configured():
            return False
        try:
            url = f'{self._space_url}/api/v1/survey/feedback'
            metadata = await self._build_base_metadata(user_email)
            payload = {
                'instance_id': constants.instance_id,
                'workspace_id': workspace_uuid,
                'content': content,
                'attachments': attachments,
                'metadata': metadata,
            }
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(30),
                event_hooks=httpclient.httpx_response_limit_hooks(),
            ) as client:
                resp = await client.post(url, json=payload)
                if resp.status_code == 200:
                    return True
                body = await httpclient.response_text(resp, max_chars=200)
                self.ap.logger.warning(f'Failed to submit feedback: {resp.status_code} {body}')
        except Exception as e:
            self.ap.logger.warning(f'Failed to submit feedback: {e}')
        return False

    async def dismiss_survey(self, workspace_uuid: str, survey_id: str) -> bool:
        """Dismiss a survey."""
        if not self._is_space_configured():
            return False
        try:
            url = f'{self._space_url}/api/v1/survey/dismiss'
            payload = {
                'survey_id': survey_id,
                'instance_id': constants.instance_id,
                'workspace_id': workspace_uuid,
            }
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(10),
                event_hooks=httpclient.httpx_response_limit_hooks(),
            ) as client:
                resp = await client.post(url, json=payload)
                if resp.status_code == 200:
                    await self._clear_pending_survey(workspace_uuid, survey_id)
                    return True
        except Exception as e:
            self.ap.logger.warning(f'Failed to dismiss survey: {e}')
        return False
