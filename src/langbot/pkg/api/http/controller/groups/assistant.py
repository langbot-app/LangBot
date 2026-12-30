"""Web-session-only assistant endpoints; resource tools use the existing service layer."""

import asyncio
import json

import quart
from uuid import UUID
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .. import group
from ...authz import Permission
from ...context import RequestContext
from ...service.assistant import AssistantError, shared_service
from ...service.assistant_records import RecordsError, shared_records
from ...service.assistant_pages import CurrentPage


#: Seconds between frames that only show how far something got.
STATE_FRAMES = {'text': 0.04, 'draft': 0.2}


class StopInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    revision: int = Field(ge=0, strict=True)


class AttachmentInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    name: str = Field(min_length=1, max_length=255)
    mime_type: str = Field(min_length=1, max_length=100)
    data: str = Field(min_length=1, max_length=7 * 1024 * 1024)


class TurnInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    revision: int = Field(ge=0, strict=True)
    text: str | None = Field(default=None, min_length=1, max_length=8000)
    approved: bool | None = Field(default=None, strict=True)
    confirm_dangerous: bool = Field(default=False, strict=True)
    choices: dict[str, str] | None = Field(default=None, max_length=10)
    continue_run: bool | None = Field(default=None, strict=True)
    model_uuid: UUID | None = None
    #: The tab that asked, so pages open there when several show the conversation.
    viewer: str | None = Field(default=None, min_length=1, max_length=64)
    page: CurrentPage | None = None
    attachments: list[AttachmentInput] = Field(default_factory=list, max_length=5)


class SteerInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    text: str = Field(min_length=1, max_length=8000)
    page: CurrentPage | None = None


class OpenedPage(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: str = Field(max_length=64)
    opened: bool = Field(strict=True)
    reason: str | None = Field(default=None, pattern=r'^[a-z_]{1,32}$')


class FeedbackInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    turn: str = Field(min_length=1, max_length=36)
    #: Null takes a rating back.
    rating: str | None = Field(default=None, pattern=r'^(up|down)$')
    note: str | None = Field(default=None, max_length=1000)


class ViewInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    viewer: str = Field(min_length=1, max_length=64)
    active: bool = Field(strict=True)
    focused: bool = Field(default=False, strict=True)
    done: list[OpenedPage] = Field(default_factory=list, max_length=10)


@group.group_class('assistant', '/api/v1/assistant')
class AssistantRouterGroup(group.RouterGroup):
    async def initialize(self):
        # One registry of runs, whichever way they were started.
        service = shared_service(self.ap)
        records = shared_records(self.ap)

        @self.route('/conversations', methods=['GET'], permission=Permission.RESOURCE_VIEW)
        async def list_conversations(request_context: RequestContext):
            return self.success(data={'conversations': await service.list_conversations(request_context)})

        @self.route('/conversations/<conversation_id>/stop', methods=['POST'], permission=Permission.RUNTIME_OPERATE)
        async def stop(conversation_id: str, request_context: RequestContext):
            try:
                body = StopInput.model_validate(await quart.request.get_json())
                return self.success(data=await service.stop(request_context, conversation_id, body.revision))
            except ValidationError:
                return self.http_status(400, 'invalid_input', 'Invalid stop request')
            except AssistantError as exc:
                return self.http_status(exc.status, exc.code, exc.code)

        @self.route('/conversations/<conversation_id>/steer', methods=['POST'], permission=Permission.RUNTIME_OPERATE)
        async def steer(conversation_id: str, request_context: RequestContext):
            try:
                body = SteerInput.model_validate(await quart.request.get_json())
                if not body.text.strip():
                    return self.http_status(400, 'invalid_input', 'Provide a message')
                return self.success(data=await service.steer(request_context, conversation_id, body.text, body.page))
            except ValidationError:
                return self.http_status(400, 'invalid_input', 'Invalid message')
            except AssistantError as exc:
                return self.http_status(exc.status, exc.code, exc.code)

        @self.route('/conversations/<conversation_id>/view', methods=['POST'], permission=Permission.RESOURCE_VIEW)
        async def view(conversation_id: str, request_context: RequestContext):
            try:
                body = ViewInput.model_validate(await quart.request.get_json())
                commands = await service.view(
                    request_context,
                    conversation_id,
                    body.viewer,
                    active=body.active,
                    focused=body.focused,
                    done=[item.model_dump() for item in body.done],
                )
                return self.success(data={'commands': commands})
            except ValidationError:
                return self.http_status(400, 'invalid_input', 'Invalid view report')
            except AssistantError as exc:
                return self.http_status(exc.status, exc.code, exc.code)

        @self.route('/sandbox', methods=['GET'], permission=Permission.RUNTIME_OPERATE)
        async def sandbox(request_context: RequestContext):
            return self.success(
                data=await self.ap.application_api.execute('assistant.sandbox.get', request_context, {})
            )

        @self.route('/sandbox', methods=['PUT'], permission=Permission.WORKSPACE_UPDATE)
        async def update_sandbox(request_context: RequestContext):
            return self.success(
                data=await self.ap.application_api.execute(
                    'assistant.sandbox.update', request_context, await quart.request.get_json() or {}
                )
            )

        @self.route('/sandbox/checkpoint', methods=['POST'], permission=Permission.WORKSPACE_UPDATE)
        async def checkpoint_sandbox(request_context: RequestContext):
            return self.success(
                data=await self.ap.application_api.execute('assistant.sandbox.checkpoint', request_context, {})
            )

        @self.route('/sandbox/restore', methods=['POST'], permission=Permission.WORKSPACE_UPDATE)
        async def restore_sandbox(request_context: RequestContext):
            return self.success(
                data=await self.ap.application_api.execute('assistant.sandbox.restore', request_context, {})
            )

        @self.route('/sandbox/versions', methods=['POST'], permission=Permission.WORKSPACE_UPDATE)
        async def sandbox_versions(request_context: RequestContext):
            return self.success(
                data=await self.ap.application_api.execute(
                    'assistant.sandbox.versions', request_context, await quart.request.get_json()
                )
            )

        @self.route('/sandbox/reset', methods=['POST'], permission=Permission.WORKSPACE_UPDATE)
        async def reset_sandbox(request_context: RequestContext):
            return self.success(
                data=await self.ap.application_api.execute('assistant.sandbox.reset', request_context, {})
            )

        @self.route('/recommended-model', methods=['GET'], permission=Permission.RUNTIME_OPERATE)
        async def recommended_model(request_context: RequestContext):
            try:
                return self.success(data=await service.recommended_model(request_context))
            except AssistantError as exc:
                return self.http_status(exc.status, exc.code, exc.code)

        @self.route('/conversations', methods=['POST'], permission=Permission.RUNTIME_OPERATE)
        async def create(request_context: RequestContext):
            try:
                payload = await quart.request.get_json() or {}
                mode = payload.get('approval_mode', 'pre_approval')
                if mode not in {'auto', 'pre_approval', 'checkpoint'}:
                    return self.http_status(400, 'invalid_input', 'Invalid approval mode')
                return self.success(data=service.public_view(await service.create(request_context, mode)))
            except AssistantError as exc:
                return self.http_status(exc.status, exc.code, exc.code)

        @self.route('/conversations/<conversation_id>', methods=['GET'], permission=Permission.RESOURCE_VIEW)
        async def get(conversation_id: str, request_context: RequestContext):
            try:
                data = await service.progress(request_context, conversation_id)
                return self.success(
                    data={**data, 'feedback': await records.feedback_for(request_context, data['uuid'])}
                )
            except AssistantError as exc:
                return self.http_status(exc.status, exc.code, exc.code)

        @self.route(
            '/conversations/<conversation_id>/approval-mode', methods=['PATCH'], permission=Permission.RUNTIME_OPERATE
        )
        async def update_approval_mode(conversation_id: str, request_context: RequestContext):
            try:
                payload = await quart.request.get_json() or {}
                if not isinstance(payload.get('revision'), int) or payload.get('approval_mode') not in {
                    'auto',
                    'pre_approval',
                    'checkpoint',
                }:
                    return self.http_status(400, 'invalid_input', 'Invalid approval mode request')
                return self.success(
                    data=await service.update_approval_mode(
                        request_context, conversation_id, payload['revision'], payload['approval_mode']
                    )
                )
            except AssistantError as exc:
                return self.http_status(exc.status, exc.code, exc.code)

        @self.route(
            '/conversations/<conversation_id>/feedback', methods=['POST'], permission=Permission.RUNTIME_OPERATE
        )
        async def feedback(conversation_id: str, request_context: RequestContext):
            try:
                body = FeedbackInput.model_validate(await quart.request.get_json())
                return self.success(
                    data=await records.give_feedback(
                        request_context, conversation_id, body.turn, body.rating, body.note
                    )
                )
            except ValidationError:
                return self.http_status(400, 'invalid_input', 'Invalid feedback')
            except RecordsError as exc:
                return self.http_status(exc.status, exc.code, exc.code)

        @self.route('/records/settings', methods=['GET'], permission=Permission.RESOURCE_VIEW)
        async def record_settings(request_context: RequestContext):
            return self.success(
                data=await self.ap.application_api.execute('assistant.records.settings.get', request_context, {})
            )

        @self.route('/records/settings', methods=['PUT'], permission=Permission.WORKSPACE_UPDATE)
        async def update_record_settings(request_context: RequestContext):
            return self.success(
                data=await self.ap.application_api.execute(
                    'assistant.records.settings.update', request_context, await quart.request.get_json() or {}
                )
            )

        @self.route('/records/export', methods=['GET'], permission=Permission.WORKSPACE_UPDATE)
        async def export_records(request_context: RequestContext):
            """Every turn record in the range as JSON Lines, read a page at a time."""
            query = {key: quart.request.args[key] for key in ('since', 'until') if quart.request.args.get(key)}
            # The first page answers permission and input errors before the download starts.
            first = await self.ap.application_api.execute(
                'assistant.records.export', request_context, {**query, 'limit': 200}
            )

            async def lines():
                page = first
                while True:
                    for record in page['records']:
                        yield json.dumps(record, ensure_ascii=False) + '\n'
                    if not page['next']:
                        return
                    async with records.tenant_scope(request_context.workspace_uuid):
                        page = await self.ap.application_api.execute(
                            'assistant.records.export',
                            request_context,
                            {**query, 'after': page['next'], 'limit': 200},
                        )

            response = quart.Response(lines(), content_type='application/x-ndjson; charset=utf-8')
            response.timeout = None
            response.headers['Cache-Control'] = 'no-store'
            response.headers['Content-Disposition'] = 'attachment; filename="assistant-records.jsonl"'
            return response

        @self.route('/conversations/<conversation_id>/turn', methods=['POST'], permission=Permission.RUNTIME_OPERATE)
        async def turn(conversation_id: str, request_context: RequestContext):
            try:
                body = TurnInput.model_validate(await quart.request.get_json())
                if (
                    sum(value is not None for value in (body.text, body.approved, body.choices, body.continue_run)) != 1
                    or (body.text is not None and not body.text.strip())
                    or body.continue_run is False
                ):
                    return self.http_status(
                        400, 'invalid_input', 'Provide text, approval, setup choices or continuation'
                    )
                return self.success(data=await service.run_to_end(request_context, conversation_id, body))
            except ValidationError:
                return self.http_status(400, 'invalid_input', 'Invalid assistant request')
            except AssistantError as exc:
                return self.http_status(exc.status, exc.code, exc.code)

        @self.route(
            '/conversations/<conversation_id>/turn/stream', methods=['POST'], permission=Permission.RUNTIME_OPERATE
        )
        async def stream_turn(conversation_id: str, request_context: RequestContext):
            try:
                body = TurnInput.model_validate(await quart.request.get_json())
                if (
                    sum(value is not None for value in (body.text, body.approved, body.choices, body.continue_run)) != 1
                    or (body.text is not None and not body.text.strip())
                    or body.continue_run is False
                ):
                    return self.http_status(
                        400, 'invalid_input', 'Provide text, approval, setup choices or continuation'
                    )
                await service.get(request_context, conversation_id)
            except ValidationError:
                return self.http_status(400, 'invalid_input', 'Invalid assistant request')
            except AssistantError as exc:
                return self.http_status(exc.status, exc.code, exc.code)
            try:
                return assistant_stream_response(service, request_context, conversation_id, body)
            except AssistantError as exc:
                return self.http_status(exc.status, exc.code, exc.code)


def assistant_stream_response(service, context, conversation_id, body):
    """Detach execution from the subscriber; only an explicit stop cancels a run."""
    queue = service.start_run(context, conversation_id, body)

    async def stream():
        while True:
            try:
                frame = await asyncio.wait_for(queue.get(), timeout=15)
            except TimeoutError:
                yield '\n'
                continue
            yield json.dumps(frame, ensure_ascii=False) + '\n'
            if frame['kind'] in {'completed', 'error'}:
                break
            if frame['kind'] in STATE_FRAMES:
                # What arrives meanwhile is sent as one.
                await asyncio.sleep(STATE_FRAMES[frame['kind']])

    response = quart.Response(stream(), content_type='application/x-ndjson; charset=utf-8')
    response.timeout = None
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Accel-Buffering'] = 'no'
    return response
