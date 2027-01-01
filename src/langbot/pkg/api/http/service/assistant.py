"""In-process management assistant using the existing model and resource services."""

import asyncio
import base64
import contextlib
import datetime
import io
import json
import re
import uuid
import zipfile
import xml.etree.ElementTree as ET

import sqlalchemy as sa
from langbot_plugin.api.entities.builtin.provider.message import Message

from ....entity.persistence.assistant import AssistantConversation as Conversation
from ....provider.modelmgr.errors import RequesterError
from ....provider.modelmgr.request_policy import llm_call_observer
from ....telemetry import usage
from ...application.operation_docs import get_operation_doc
from ...application.search_settings import stored as search_settings
from ..authz import Permission, has_permission, require_permission
from ..context import ExecutionContext, PrincipalType
from .assistant_disclosure import PresentSetupPlan, build_system_prompt, explain_invalid_call, is_write, sandbox_note
from .assistant_context import attachment_info, current_attachments, model_context, read_attachment
from .assistant_draft import DRAFT_TOOLS, advance
from .assistant_pages import Viewers, describe, resolve
from .assistant_records import TURN_KEY, TurnRecorder, keep_full_result, shared_records
from .assistant_web import may_list, may_read
from .assistant_tools import (
    READ_ATTACHMENT,
    UNCONFIRMED_WRITES,
    execute_tool,
    expand_draft,
    review_call,
    start_workflow,
    tool_definitions,
    validate_call,
    validate_proposal,
)
from .secrets import redact_secrets
from .assistant_usage import assistant_turn


SYSTEM_PROMPT = build_system_prompt()
_RESPONSE_SIZE_LIMIT = 128000


def _json_string_content_length(value: str) -> int:
    """Return the encoded JSON string length without its surrounding quotes."""

    return len(json.encoder.encode_basestring(value)) - 2


MAX_ATTACHMENT_BYTES = 5 * 1024 * 1024
MAX_DOCUMENT_TEXT = 1024 * 1024
MAX_TOTAL_EXTRACTED_TEXT = 5 * 1024 * 1024
MAX_DOCUMENT_ARCHIVE_BYTES = 16 * 1024 * 1024


def _read_document_archive(content: bytes, required_members: set[str]) -> zipfile.ZipFile:
    archive = zipfile.ZipFile(io.BytesIO(content))
    members = archive.infolist()
    if (
        len(members) > 1000
        or sum(member.file_size for member in members) > MAX_DOCUMENT_ARCHIVE_BYTES
        or any(member.file_size > MAX_DOCUMENT_ARCHIVE_BYTES for member in members)
        or any(name.startswith(('/', '\\')) or '..' in name.split('/') for name in archive.namelist())
        or not required_members.issubset(archive.namelist())
    ):
        archive.close()
        raise ValueError('Invalid or oversized document archive')
    return archive


def _extract_xlsx(content: bytes) -> str:
    with _read_document_archive(
        content,
        {'[Content_Types].xml', 'xl/workbook.xml'},
    ) as archive:
        shared_strings = []
        if 'xl/sharedStrings.xml' in archive.namelist():
            root = ET.fromstring(archive.read('xl/sharedStrings.xml'))
            shared_strings = [
                ''.join(node.text or '' for node in item.iter() if node.tag.rsplit('}', 1)[-1] == 't') for item in root
            ]

        lines = []
        worksheets = sorted(name for name in archive.namelist() if re.fullmatch(r'xl/worksheets/sheet\d+\.xml', name))
        if not worksheets:
            raise ValueError('Workbook contains no worksheets')
        total_text_size = 0
        total_cell_count = 0
        for worksheet in worksheets[:20]:
            root = ET.fromstring(archive.read(worksheet))
            lines.append(f'[{worksheet.rsplit("/", 1)[-1]}]')
            for row_index, row in enumerate(
                (node for node in root.iter() if node.tag.rsplit('}', 1)[-1] == 'row'),
                start=1,
            ):
                if row_index > 10_000:
                    raise ValueError('Worksheet row limit exceeded')
                values = []
                for cell in (node for node in row if node.tag.rsplit('}', 1)[-1] == 'c'):
                    total_cell_count += 1
                    if total_cell_count > 100_000:
                        raise ValueError('Workbook cell limit exceeded')
                    value = next((node.text or '' for node in cell if node.tag.rsplit('}', 1)[-1] == 'v'), '')
                    inline = ''.join(node.text or '' for node in cell.iter() if node.tag.rsplit('}', 1)[-1] == 't')
                    cell_type = cell.attrib.get('t')
                    if cell_type == 's' and value:
                        index = int(value)
                        if index < 0 or index >= len(shared_strings):
                            raise ValueError('Invalid shared string index')
                        value = shared_strings[index]
                    elif cell_type == 'inlineStr':
                        value = inline
                    values.append(value)
                if len(values) > 20_000:
                    raise ValueError('Worksheet column limit exceeded')
                lines.append('\t'.join(values))
                total_text_size += sum(map(len, values))
                if total_text_size > MAX_DOCUMENT_TEXT:
                    raise ValueError('Extracted document text exceeds limit')
        return '\n'.join(lines)


def _extract_document(name: str, mime: str, content: bytes) -> str:
    lower = name.lower()
    if lower.endswith(('.json', '.yaml', '.yml', '.txt', '.csv')):
        expected_mime = (
            'application/json'
            if lower.endswith('.json')
            else 'application/yaml'
            if lower.endswith(('.yaml', '.yml'))
            else 'text/csv'
            if lower.endswith('.csv')
            else 'text/plain'
        )
        if mime != expected_mime:
            raise ValueError('MIME type does not match the file extension')
        text = content.decode('utf-8-sig')
        if lower.endswith('.csv'):
            import csv

            text = '\n'.join('\t'.join(row) for row in csv.reader(io.StringIO(text)))
    elif lower.endswith('.docx') and mime == 'application/vnd.openxmlformats-officedocument.wordprocessingml.document':
        from docx import Document

        with _read_document_archive(content, {'[Content_Types].xml', 'word/document.xml'}):
            document = Document(io.BytesIO(content))
            parts = [paragraph.text for paragraph in document.paragraphs]
            for table in document.tables:
                parts.extend('\t'.join(cell.text for cell in row.cells) for row in table.rows)
            text = '\n'.join(parts)
    elif lower.endswith('.xlsx') and mime == 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet':
        text = _extract_xlsx(content)
    elif lower.endswith('.pdf') and mime == 'application/pdf':
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(content), strict=True)
        if reader.is_encrypted or len(reader.pages) > 100:
            raise ValueError('Encrypted or oversized PDF')
        text = '\n'.join(page.extract_text() or '' for page in reader.pages)
    else:
        raise ValueError('Unsupported document type')
    if len(text) > MAX_DOCUMENT_TEXT:
        raise ValueError('Extracted document text exceeds limit')
    return text


def _validate_attachments(attachments):
    attachments = [item.model_dump() if hasattr(item, 'model_dump') else item for item in attachments or []]
    if len(attachments or []) > 5 or sum(len(item.get('data', '')) for item in attachments or []) > 14_000_000:
        raise AssistantError('invalid_attachment', 400)
    total_document_text = 0
    for item in attachments or []:
        mime = item.get('mime_type')
        encoded = item.get('data', '')
        try:
            if len(encoded) > 7 * 1024 * 1024:
                raise ValueError
            content = base64.b64decode(encoded, validate=True)
            name = str(item.get('name', ''))
            if len(content) > MAX_ATTACHMENT_BYTES:
                raise ValueError
            if mime in {
                'application/json',
                'application/yaml',
                'text/yaml',
                'text/plain',
                'application/x-yaml',
                'text/csv',
                'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
                'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                'application/pdf',
            }:
                if len(content) > (
                    MAX_ATTACHMENT_BYTES if name.lower().endswith(('.docx', '.xlsx', '.pdf')) else 1024 * 1024
                ):
                    raise ValueError
                extracted_text = _extract_document(name, mime, content)
                total_document_text += len(extracted_text)
                if total_document_text > MAX_TOTAL_EXTRACTED_TEXT:
                    raise ValueError('Combined extracted text exceeds limit')
                item['_extracted_text'] = extracted_text
            elif mime == 'image/png':
                if not name.lower().endswith('.png'):
                    raise ValueError
                _validate_image(content, 'PNG')
            elif mime == 'image/jpeg':
                if not name.lower().endswith(('.jpg', '.jpeg')):
                    raise ValueError
                _validate_image(content, 'JPEG')
            elif mime == 'image/gif':
                if not name.lower().endswith('.gif'):
                    raise ValueError
                _validate_image(content, 'GIF')
            elif mime == 'image/webp':
                if not name.lower().endswith('.webp'):
                    raise ValueError
                _validate_image(content, 'WEBP')
            else:
                raise ValueError
        except Exception:
            raise AssistantError('invalid_attachment', 400) from None
    return attachments


def _validate_image(content: bytes, expected_format: str) -> None:
    from PIL import Image

    with Image.open(io.BytesIO(content)) as image:
        if image.format != expected_format or image.width * image.height > 50_000_000:
            raise ValueError('Invalid image format or dimensions')
        image.verify()


# Parsed tool results of a running turn, kept next to the conversation and never saved.
TOOL_VIEWS_KEY = '_tool_views'
# A run that needs more is worth a look by whoever pays for it; they can continue it.
MAX_ROUNDS = 40
MAX_RUNS = 16
MAX_WORKSPACE_RUNS = 4
MAX_STEERS = 10
#: A run touches its conversation this often; one that stopped doing so died with its process.
HEARTBEAT = 15
STALE_AFTER = datetime.timedelta(seconds=60)
#: How long a stopped run gets to clean up before it is cut off.
STOP_GRACE = 10
#: A turn the user no longer wants to confirm, in a history models accept.
SUPERSEDED = 'The user sent a new message instead of confirming; nothing was executed.'


def _now():
    return datetime.datetime.now(datetime.UTC).replace(tzinfo=None)


class Frames(asyncio.Queue):
    """What a run reports. Text and drafts are states: a newer one replaces one nobody read yet."""

    def _init(self, maxsize):
        super()._init(maxsize)
        self._seen = None, 0

    def _get(self):
        frame = super()._get()
        if 'draft' not in frame:
            return frame
        # What its reader does not know yet, as of now.
        draft = frame['draft']
        since = self._seen[1] if self._seen[0] == draft.id else 0
        self._seen = draft.id, draft.version
        return {'kind': 'draft', 'data': draft.changes(min(since, draft.version - 1))}

    def drop_oldest(self):
        """Make room without counting what is dropped as read."""
        self._queue.popleft()

    def _put(self, item):
        if item['kind'] in ('text', 'draft') and self._queue and self._queue[-1]['kind'] == item['kind']:
            self._queue[-1] = item
        else:
            super()._put(item)


def _tool_view(message, content, function, views=None) -> dict:
    """One tool call as people see it. A run passes `views` to parse each saved result only once."""
    name, raw_arguments = function.get('name', ''), function.get('arguments')
    known = views.get(id(message)) if views is not None else None
    # The entry keeps its message alive, so the id cannot belong to another one.
    if known is not None and known[0] is message and known[1:4] == (content, name, raw_arguments):
        return known[4]
    try:
        arguments = json.loads(raw_arguments or '{}')
    except json.JSONDecodeError:
        arguments = {'unparsed': raw_arguments}
    result = json.loads(content)
    view = {
        'name': name,
        'arguments': arguments,
        'result': result,
        'write': name in UNCONFIRMED_WRITES or is_write(name, arguments),
        **_operation(name, arguments),
    }
    if isinstance(result, dict) and result.get('auto_approved') is True:
        view['auto_approved'] = True
    if views is not None:
        views[id(message)] = (message, content, name, raw_arguments, view)
    return view


def _operation(name, arguments) -> dict:
    """What a Workspace operation is called, for people."""
    doc = (
        get_operation_doc(arguments['operation_id']) if name == 'workspace_call' and _operation_id(arguments) else None
    )
    return {'label': doc.label} if doc and doc.label else {}


def _operation_id(arguments):
    return isinstance(arguments, dict) and isinstance(arguments.get('operation_id'), str) and arguments['operation_id']


class AssistantError(Exception):
    def __init__(self, code: str, status: int = 409):
        self.code = code
        self.status = status
        super().__init__(code)


class AssistantService:
    def __init__(self, ap):
        self.ap = ap
        # ponytail: per-process admission; shared quotas if multiple workers need a global ceiling.
        self._slots = asyncio.Semaphore(MAX_RUNS)
        self._runs = {}
        # Turns in this process, also those without a run of their own.
        self._turns = set()
        # What each turn in progress records about itself.
        self._recorders: dict[str, TurnRecorder] = {}
        self._viewers = Viewers()

    async def list_conversations(self, context):
        self._scope(context, '')
        result = await self.ap.persistence_mgr.execute_async(
            sa.select(Conversation)
            .where(
                Conversation.workspace_uuid == context.workspace_uuid,
                Conversation.account_uuid == context.account_uuid,
            )
            .order_by(Conversation.updated_at.desc(), Conversation.uuid)
            .limit(100)
        )
        return [
            dict(
                uuid=row['uuid'],
                status='failed' if self._abandoned(row) else row['status'],
                revision=row['revision'],
                approval_mode=row.get('approval_mode', 'pre_approval'),
                title=next(
                    (
                        m.get('content', '')[:80]
                        for m in row['messages']
                        if m['role'] == 'user' and isinstance(m.get('content'), str)
                    ),
                    '',
                ),
            )
            for row in result.mappings()
        ]

    def _abandoned(self, conversation) -> bool:
        """Whether a running conversation has nobody running it any more."""
        return (
            conversation['status'] == 'running'
            and conversation['uuid'] not in self._runs
            and conversation['uuid'] not in self._turns
            and conversation['updated_at'] < _now() - STALE_AFTER
        )

    async def _current(self, context, conversation_id):
        """The conversation, after settling a run that died with its process."""
        conversation = await self.get(context, conversation_id)
        if self._abandoned(conversation) and await self._settle(
            context, conversation_id, conversation['revision'], 'interrupted'
        ):
            conversation = await self.get(context, conversation_id)
        return conversation

    async def _settle(self, context, conversation_id, revision, error, *, advance=False):
        """End a run from outside: only if it is still that run, and without touching its messages."""
        result = await self.ap.persistence_mgr.execute_async(
            sa.update(Conversation)
            .where(
                *self._scope(context, conversation_id),
                Conversation.revision == revision,
                Conversation.status == 'running',
            )
            # Advancing the revision locks out whatever the run still tries to save.
            .values(status='failed', error=error, revision=revision + advance, updated_at=_now())
        )
        return result.rowcount == 1

    def _tenant_scope(self, context):
        # Scopes belong to a task, so every task opens its own.
        tenant_scope = getattr(self.ap.persistence_mgr, 'tenant_scope', None)
        return tenant_scope(context.workspace_uuid) if callable(tenant_scope) else contextlib.nullcontext()

    async def _in_own_scope(self, context, operation):
        async with self._tenant_scope(context):
            return await operation()

    def _view(self, conversation):
        run = self._runs.get(conversation['uuid'])
        return {**self.public_view(conversation), 'queued': [item['text'] for item in run['steer']] if run else []}

    async def progress(self, context, conversation_id):
        conversation = await self._current(context, conversation_id)
        run = self._runs.get(conversation_id)
        if run:
            return {
                **(run['snapshot'] or self.public_view(conversation)),
                'queued': [item['text'] for item in run['steer']],
                'progress': run['progress'],
                'draft': run['draft'].changes() if run['draft'] else None,
            }
        return self.public_view(conversation)

    def start_run(self, context, conversation_id, body):
        """Own execution independently of any HTTP subscriber; never block on a slow browser."""
        if conversation_id in self._runs:
            raise AssistantError('stale_turn')
        mine = sum(run['workspace'] == context.workspace_uuid for run in self._runs.values())
        if len(self._runs) >= MAX_RUNS or mine >= MAX_WORKSPACE_RUNS:
            raise AssistantError('busy', 429)
        queue = Frames(maxsize=32)

        async def emit(frame):
            if frame['kind'] == 'snapshot':
                run['snapshot'] = frame['data']
                run['progress'] = {}
            elif frame['kind'] == 'text':
                run['progress']['text'] = frame['data']['text']
            elif frame['kind'] == 'phase':
                run['progress'].update(frame['data'])
            elif frame['kind'] == 'draft':
                run['draft'] = advance(run['draft'], frame['data'])
                frame = {'kind': 'draft', 'draft': run['draft']}
            if queue.full():
                queue.drop_oldest()
            queue.put_nowait(frame)

        run = {
            'queue': queue,
            'emit': emit,
            'workspace': context.workspace_uuid,
            'snapshot': None,
            'progress': {},
            'draft': None,
            'stopping': False,
            'revision': body.revision + 1,
            'started': asyncio.Event(),
            'ended': asyncio.Event(),
            # Messages sent while the run works; it reads them before its next step.
            'steer': [],
            'closed': False,
            'viewer': getattr(body, 'viewer', None),
        }
        self._runs[conversation_id] = run

        async def beat():
            async with self._tenant_scope(context):
                while True:
                    # Never cancelled in the middle of a query.
                    with contextlib.suppress(TimeoutError):
                        async with asyncio.timeout(HEARTBEAT):
                            await run['ended'].wait()
                    if run['ended'].is_set():
                        return
                    try:
                        await self.ap.persistence_mgr.execute_async(
                            sa.update(Conversation)
                            .where(
                                *self._scope(context, conversation_id),
                                Conversation.revision == run['revision'],
                                Conversation.status == 'running',
                            )
                            .values(updated_at=_now())
                        )
                    except Exception as exc:
                        self.ap.logger.warning('Management assistant heartbeat failed (%s)', type(exc).__name__)

        async def execute():
            run['started'].set()
            # Kept on the run: a task nobody refers to may be collected.
            run['heartbeat'] = asyncio.create_task(beat())
            try:
                async with self._tenant_scope(context):
                    try:
                        conversation = await self.turn(
                            context,
                            conversation_id,
                            body.revision,
                            body.text,
                            body.approved,
                            str(body.model_uuid) if body.model_uuid else None,
                            on_event=emit,
                            choices=getattr(body, 'choices', None),
                            continue_run=getattr(body, 'continue_run', None) is True,
                            page=getattr(body, 'page', None),
                            attachments=getattr(body, 'attachments', []),
                            confirm_dangerous=getattr(body, 'confirm_dangerous', False),
                        )
                    except asyncio.CancelledError:
                        if not run['stopping']:
                            raise
                        # Preserve interrupted tool outcomes; stopping cannot undo an external write.
                        conversation = await self.get(context, conversation_id)
                        if conversation['revision'] == run['revision'] and (
                            conversation['status'] == 'running' or conversation['error'] == 'result_unknown'
                        ):
                            await self._save(context, conversation, 'failed', 'stopped')
                    await emit({'kind': 'completed', 'data': self.public_view(conversation)})
            except AssistantError as exc:
                await emit({'kind': 'error', 'code': exc.code})
            except Exception:
                self.ap.logger.exception('Assistant background run failed')
                await emit({'kind': 'error', 'code': 'turn_failed'})
            finally:
                run['ended'].set()
                run['closed'] = True
                if self._runs.get(conversation_id) is run:
                    del self._runs[conversation_id]
                try:
                    # Whatever went wrong above, nobody is running this any more.
                    async with self._tenant_scope(context):
                        await self._settle(
                            context, conversation_id, run['revision'], 'stopped' if run['stopping'] else 'turn_failed'
                        )
                except Exception:
                    self.ap.logger.exception('Assistant run could not be settled')

        run['task'] = asyncio.create_task(execute())
        return queue

    async def run_to_end(self, context, conversation_id, body):
        """A run for callers that do not stream."""
        queue = self.start_run(context, conversation_id, body)
        while True:
            frame = await queue.get()
            if frame['kind'] == 'completed':
                return frame['data']
            if frame['kind'] == 'error':
                raise AssistantError(frame['code'])

    async def steer(self, context, conversation_id, text, page=None):
        """Add a message to a run in progress; it is read before the run's next step."""
        require_permission(context, Permission.RUNTIME_OPERATE)
        conversation = await self.get(context, conversation_id)
        note = await describe(self.ap, context, page) if page else None
        run = self._runs.get(conversation_id)
        if run is None or run['closed'] or run['stopping']:
            raise AssistantError('stale_turn')
        if len(run['steer']) >= MAX_STEERS:
            raise AssistantError('busy', 429)
        run['steer'].append({'text': text, 'page': note})
        return {
            **(run['snapshot'] or self.public_view(conversation)),
            'queued': [item['text'] for item in run['steer']],
            'progress': run['progress'],
        }

    def _take_steer(self, conversation):
        run = self._runs.get(conversation['uuid'])
        if not run or not run['steer']:
            return False
        waiting, run['steer'] = run['steer'], []
        for item in waiting:
            conversation['messages'].append(self._user_message(item['text'], item['page']))
        return True

    @staticmethod
    def _user_message(text, page=None):
        message = Message(role='user', content=text).model_dump(mode='json')
        return {**message, 'page': page} if page else message

    async def _store_attachments(self, attachments):
        files = {}
        for item in attachments:
            name = str(item.get('name', 'attachment'))[:255]
            name = re.sub(r'[\r\n\x00-\x1f\x60]', '_', name.replace('\\', '/').rsplit('/', 1)[-1])
            mime = item['mime_type']
            if mime.startswith('image/'):
                body = await self.ap.storage_mgr.media_cache.externalize_chain_dump(
                    {'type': 'image_base64', 'image_base64': f'data:{mime};base64,{item["data"]}'}
                )
            else:
                body = item['_extracted_text']
            files[f'att-{uuid.uuid4().hex}'] = {'name': name, 'mime_type': mime, 'body': body}
        return files

    async def _resume_attachments(self, context, messages):
        """Restore successful reads only if the last tool batch has no model reply yet."""
        inputs = current_attachments(messages)
        if not inputs or not has_permission(context, Permission.RUNTIME_OPERATE):
            return []
        start = len(messages)
        while start and messages[start - 1]['role'] == 'tool':
            start -= 1
        if not start or start == len(messages):
            return []
        reads = {call['id'] for call in self._calls(messages[start - 1]) if call['function']['name'] == READ_ATTACHMENT}
        selected = {}
        for message in messages[start:]:
            if message.get('tool_call_id') not in reads:
                continue
            receipt = json.loads(message['content'])
            ref = receipt.get('ref')
            if receipt.get('status') == 'read' and ref in inputs and ref not in selected:
                try:
                    selected[ref] = await read_attachment(self.ap, ref, inputs[ref])
                except ValueError:
                    selected[ref] = [{'type': 'text', 'text': f'Attachment {ref} is no longer available.'}]
        return [part for parts in selected.values() for part in parts]

    async def _finish(self, context, conversation, status, error=None):
        """End the turn, unless the user said something meanwhile that is still to be read."""
        run = self._runs.get(conversation['uuid'])
        if run:
            if run['steer']:
                return False
            # No await between this and the check: a message arrives before it or is refused.
            run['closed'] = True
        await self._save(context, conversation, status, error)
        return True

    async def view(self, context, conversation_id, viewer, *, active, focused, done):
        """A browser tab reports whether it is showing this conversation."""
        if active:
            await self.get(context, conversation_id)
        else:
            self._scope(context, conversation_id)
        return self._viewers.report(context, conversation_id, viewer, active=active, focused=focused, done=done)

    @staticmethod
    def _may_access(name, arguments, messages) -> bool:
        if name == 'workspace_call':
            # The same operations by their own names.
            name = {'web.fetch': 'web_fetch', 'web.repository.files': 'repository_files'}.get(
                arguments.get('operation_id'), name
            )
            arguments = arguments.get('arguments') or {}
        if name == 'web_fetch':
            return may_read(str(arguments.get('url') or ''), messages)
        if name == 'repository_files':
            return may_list(str(arguments.get('owner') or ''), str(arguments.get('repo') or ''), messages)
        return True

    async def _start_workflow(self, context, conversation, call, args, on_event):
        earlier = [
            message['tool']['result']['uuid']
            for message in self.public_view(conversation)['messages']
            if (message.get('tool') or {}).get('name') == 'start_workflow'
            and isinstance(message['tool']['result'], dict)
            and message['tool']['result'].get('uuid')
        ]
        started = await start_workflow(self.ap, context, args, earlier)
        if started.get('error'):
            return started
        if on_event is not None:
            # From here on the editor of this workflow shows that it is being built.
            opening = json.dumps({'workflow_uuid': started['uuid']})[:-1] + ','
            await on_event({'kind': 'draft', 'data': {'call': call['id'], 'delta': opening}})
        page = {'page': 'processor', 'id': started['uuid']}
        return {**started, **await self._open_page(context, conversation, page, on_event)}

    async def _open_page(self, context, conversation, args, on_event):
        run = self._runs.get(conversation['uuid'])
        try:
            target = await resolve(self.ap, context, args['page'], args.get('id'))
        except (LookupError, ValueError) as exc:
            return {'error': str(exc) or 'Not found'}

        async def notify(viewer_id):
            if on_event is not None:
                await on_event({'kind': 'command', 'data': {'viewer': viewer_id}})

        outcome = await self._viewers.open(
            context, conversation['uuid'], target, preferred=run and run['viewer'], notify=notify
        )
        return {**outcome, 'url': target['path'], **({'name': target['name']} if target.get('name') else {})}

    async def stop(self, context, conversation_id, revision):
        require_permission(context, Permission.RUNTIME_OPERATE)
        conversation = await self.get(context, conversation_id)
        run = self._runs.get(conversation_id)
        if run and run['revision'] != revision:
            raise AssistantError('stale_turn')
        if not run:
            if conversation['revision'] != revision:
                raise AssistantError('stale_turn')
            # Stopping was asked for and nobody here runs it: it must not stay running.
            await self._settle(context, conversation_id, revision, 'stopped', advance=True)
            return self.public_view(await self.get(context, conversation_id))
        await run['started'].wait()
        if not run['stopping']:
            run['stopping'] = True
            run['task'].cancel()
        await asyncio.wait({run['task']}, timeout=STOP_GRACE)
        if not run['task'].done() and await self._settle(context, conversation_id, revision, 'stopped', advance=True):
            # Something in the run ignores cancellation; it can finish, but no longer save.
            if self._runs.get(conversation_id) is run:
                del self._runs[conversation_id]
            run['closed'] = True
            await run['emit']({'kind': 'completed', 'data': self.public_view(await self.get(context, conversation_id))})
        return self.public_view(await self.get(context, conversation_id))

    async def recommended_model(self, context):
        require_permission(context, Permission.RUNTIME_OPERATE)
        try:
            recommended = await self.ap.space_service.get_recommended_assistant_model(context)
            model = await self.ap.model_mgr.get_model_by_uuid(
                ExecutionContext.from_request(context), recommended['uuid']
            )
            return {'uuid': recommended['uuid'], 'name': model.model_entity.name}
        except Exception as exc:
            raise AssistantError('model_unavailable', 503) from exc

    async def _invoke(self, model, kwargs, on_event):
        if on_event is None:
            return await model.provider.invoke_llm(**kwargs)
        message = {'role': 'assistant', 'content': ''}
        calls = {}
        call_json_lengths = {}
        content_json_length = 0
        message_overhead = None
        finished = False
        async for chunk in model.provider.invoke_llm_stream(**kwargs):
            finished = finished or chunk.is_final
            content = chunk.content or ''
            if isinstance(content, list):
                content = ''.join(item.text or '' for item in content if item.type == 'text')
            if chunk.all_content is not None:
                previous_content = message['content']
                message['content'] = chunk.all_content
                if (
                    isinstance(previous_content, str)
                    and isinstance(chunk.all_content, str)
                    and chunk.all_content.startswith(previous_content)
                ):
                    content_json_length += _json_string_content_length(chunk.all_content[len(previous_content) :])
                elif isinstance(chunk.all_content, str):
                    content_json_length = _json_string_content_length(chunk.all_content)
                else:
                    content_json_length = -1
            else:
                message['content'] += content
                if isinstance(content, str) and content_json_length >= 0:
                    content_json_length += _json_string_content_length(content)
                else:
                    content_json_length = -1
            for field in ('resp_message_id', 'provider_specific_fields'):
                value = getattr(chunk, field, None)
                if value is not None:
                    if field == 'provider_specific_fields':
                        existing = message.get(field)
                        merged = {**(existing or {}), **value}
                        if merged != existing:
                            message[field] = merged
                            message_overhead = None
                    elif message.get(field) != value:
                        message[field] = value
                        message_overhead = None
            changed_call_ids = set()
            for call in chunk.tool_calls or []:
                value = call.model_dump(mode='json')
                changed_call_ids.add(call.id)
                if call.id in calls:
                    saved = calls[call.id]
                    saved['function']['arguments'] += call.function.arguments or ''
                    if call.function.name:
                        saved['function']['name'] = call.function.name
                    if value.get('provider_specific_fields'):
                        saved['provider_specific_fields'] = {
                            **(saved.get('provider_specific_fields') or {}),
                            **value['provider_specific_fields'],
                        }
                else:
                    calls[call.id] = value
                name = calls[call.id]['function']['name']
                if name in DRAFT_TOOLS and call.function.arguments:
                    await on_event({'kind': 'draft', 'data': {'call': call.id, 'delta': call.function.arguments}})
            for call_id in changed_call_ids:
                # The legacy guard serialized ``calls`` with json's default
                # ensure_ascii=True.  Keep that exact size contract while
                # serializing only changed call entries.
                call_json_lengths[call_id] = len(json.dumps({call_id: calls[call_id]}))
            if len(calls) > 32:
                raise AssistantError('response_too_large')
            if content_json_length < 0 or message_overhead is None:
                message_size = len(json.dumps(message, ensure_ascii=False))
                if content_json_length >= 0:
                    message_overhead = message_size - content_json_length - 2
            else:
                message_size = message_overhead + content_json_length + 2
            calls_size = sum(call_json_lengths.values()) if calls else 2
            if message_size + calls_size > _RESPONSE_SIZE_LIMIT:
                raise AssistantError('response_too_large')
            if content or chunk.all_content is not None:
                await on_event({'kind': 'text', 'data': {'text': message['content']}})
        if not finished:
            raise AssistantError('stream_interrupted')
        if calls:
            message['tool_calls'] = list(calls.values())
        return Message.model_validate(message)

    async def _snapshot(self, conversation, on_event):
        if on_event is not None:
            conversation.setdefault(TOOL_VIEWS_KEY, {})
            await on_event({'kind': 'snapshot', 'data': self._view(conversation)})

    @staticmethod
    def _scope(context, conversation_id):
        if context.principal.principal_type != PrincipalType.ACCOUNT or not context.account_uuid:
            raise AssistantError('account_required', 403)
        require_permission(context, Permission.RESOURCE_VIEW)
        return (
            Conversation.uuid == conversation_id,
            Conversation.workspace_uuid == context.workspace_uuid,
            Conversation.account_uuid == context.account_uuid,
        )

    async def create(self, context, approval_mode='pre_approval'):
        if approval_mode not in {'auto', 'pre_approval', 'checkpoint'}:
            raise AssistantError('invalid_input', 400)
        conversation_id = str(uuid.uuid4())
        self._scope(context, conversation_id)
        await self.ap.persistence_mgr.execute_async(
            sa.insert(Conversation).values(
                uuid=conversation_id,
                workspace_uuid=context.workspace_uuid,
                account_uuid=context.account_uuid,
                revision=0,
                status='ready',
                approval_mode=approval_mode,
                checkpoint_plan=None,
                checkpoint_reason=None,
                messages=[],
                updated_at=_now(),
            )
        )
        usage.inc(self.ap, context.workspace_uuid, 'assistant.conversation', action='create')
        return await self.get(context, conversation_id)

    async def update_approval_mode(self, context, conversation_id, revision, approval_mode):
        if approval_mode not in {'auto', 'pre_approval', 'checkpoint'}:
            raise AssistantError('invalid_input', 400)
        result = await self.ap.persistence_mgr.execute_async(
            sa.update(Conversation)
            .where(*self._scope(context, conversation_id), Conversation.revision == revision)
            .where(Conversation.status.in_(['ready', 'approval', 'checkpoint', 'choice']))
            .values(approval_mode=approval_mode, revision=revision + 1, updated_at=_now())
        )
        if result.rowcount != 1:
            raise AssistantError('stale_turn')
        return self.public_view(await self.get(context, conversation_id))

    async def get(self, context, conversation_id):
        result = await self.ap.persistence_mgr.execute_async(
            sa.select(Conversation).where(*self._scope(context, conversation_id))
        )
        row = result.mappings().first()
        if row is None:
            raise AssistantError('conversation_not_found', 404)
        return dict(row)

    @staticmethod
    def _calls(message):
        calls = message.get('tool_calls') or []
        if len(calls) > 32:
            raise ValueError('Too many tool calls')
        return calls

    @staticmethod
    def public_view(conversation):
        messages = []
        calls = {}
        for message in conversation['messages']:
            calls.update({call['id']: call['function'] for call in message.get('tool_calls') or []})
            content = message.get('content') or ''
            if isinstance(content, list):
                content = '\n'.join(item.get('text') or '' for item in content if item.get('type') == 'text')
            for item in message.get('input_attachments', {}).values():
                # Preserve the file markers the WebUI renders without including document contents.
                if item['mime_type'].startswith('image/'):
                    content += f'\n[Attached image: {item["name"]}]'
                else:
                    content += f'\n\nExtracted text from attachment {json.dumps(item["name"])}:'
            if content:
                visible = {'role': message['role'], 'content': content}
                if message.get(TURN_KEY):
                    visible['turn'] = message[TURN_KEY]
                if message['role'] == 'tool':
                    function = calls.get(message.get('tool_call_id'), {})
                    visible['tool'] = _tool_view(message, content, function, conversation.get(TOOL_VIEWS_KEY))
                messages.append(visible)
        pending = []
        choice_plan = None
        if conversation['status'] in {'approval', 'checkpoint'}:
            for call in conversation['messages'][-1].get('tool_calls') or []:
                function = call['function']
                name = function['name']
                arguments = json.loads(function['arguments'] or '{}')
                if not is_write(name, arguments):
                    # Lookups in the same batch need no decision.
                    continue
                item = {
                    'name': name,
                    'arguments': arguments,
                }
                if name == 'workspace_call':
                    op_id = arguments.get('operation_id')
                    if op_id and isinstance(op_id, str):
                        doc = get_operation_doc(op_id)
                        item['operation'] = {
                            'id': op_id,
                            'label': doc.label,
                            'risk': doc.risk,
                            'summary': doc.summary,
                        }
                pending.append(item)
        elif conversation['status'] == 'choice':
            call = conversation['messages'][-1]['tool_calls'][0]
            choice_plan = PresentSetupPlan.model_validate_json(call['function']['arguments']).model_dump()
        return {
            'uuid': conversation['uuid'],
            'revision': conversation['revision'],
            'status': conversation['status'],
            'approval_mode': conversation.get('approval_mode', 'pre_approval'),
            'messages': messages,
            'pending': pending,
            'choice_plan': choice_plan,
            'checkpoint_plan': conversation.get('checkpoint_plan'),
            'checkpoint_reason': conversation.get('checkpoint_reason'),
            'error': conversation['error'],
            'model_name': conversation['model_name'],
            'model_uuid': conversation['model_uuid'],
        }

    async def _save(self, context, conversation, status, error=None, *, messages=True):
        """Save the turn. `messages=False` still claims the revision but skips rewriting the whole history."""
        recorder = self._recorders.get(conversation['uuid'])
        if recorder is not None:
            recorder.tag(conversation['messages'])
        result = await self.ap.persistence_mgr.execute_async(
            sa.update(Conversation)
            .where(
                *self._scope(context, conversation['uuid']),
                Conversation.revision == conversation['revision'],
            )
            .values(
                **({'messages': conversation['messages']} if messages else {}),
                status=status,
                error=error,
                model_name=conversation['model_name'],
                model_uuid=conversation['model_uuid'],
                approval_mode=conversation.get('approval_mode', 'pre_approval'),
                checkpoint_plan=conversation.get('checkpoint_plan'),
                checkpoint_reason=conversation.get('checkpoint_reason'),
                updated_at=_now(),
            )
        )
        if result.rowcount != 1:
            raise AssistantError('stale_turn')
        conversation.update(status=status, error=error)

    async def turn(
        self,
        context,
        conversation_id,
        revision,
        text=None,
        approved=None,
        model_uuid=None,
        on_event=None,
        choices=None,
        continue_run=False,
        page=None,
        attachments=None,
        confirm_dangerous=False,
    ):
        require_permission(context, Permission.RUNTIME_OPERATE)
        attachments = _validate_attachments(attachments)
        if self._slots.locked():
            raise AssistantError('busy', 429)
        box = getattr(self.ap, 'box_service', None)
        sandbox_turn = box.assistant.turn() if box is not None else contextlib.nullcontext()
        async with self._slots, sandbox_turn:
            conversation = await self._current(context, conversation_id)
            investigation_paused = conversation['error'] in {'round_limit', 'no_progress', 'time_budget'}
            model_error = conversation['error'] in {
                'model_quota_exceeded',
                'model_auth_failed',
                'model_permission_denied',
                'model_request_failed',
                'model_unavailable',
            }
            system_error = conversation['error'] in {'turn_failed', 'tool_failed'}
            resumable = (investigation_paused or model_error or system_error) and conversation['status'] in {
                'paused',
                'failed',
            }
            expected_status = (
                'approval'
                if approved is not None and conversation['status'] == 'approval'
                else 'checkpoint'
                if approved is not None and conversation['status'] == 'checkpoint'
                else 'choice'
                if choices is not None
                else None
            )
            if continue_run:
                expected_status = conversation['status'] if resumable else None
            if text is not None:
                # A new message always moves the conversation on, whatever it was waiting for.
                expected_status = conversation['status'] if conversation['status'] != 'running' else 'ready'
            if conversation['status'] != expected_status or conversation['revision'] != revision:
                raise AssistantError('stale_turn')
            if expected_status in {'approval', 'checkpoint'} and approved:
                calls = conversation['messages'][-1].get('tool_calls') or []
                if any(self._is_dangerous(call) for call in calls) and not confirm_dangerous:
                    raise AssistantError('dangerous_confirmation_required', 400)
            if expected_status == 'choice' and choices is not None:
                plan = PresentSetupPlan.model_validate_json(
                    conversation['messages'][-1]['tool_calls'][0]['function']['arguments']
                )
                valid = {field.key: {option.id for option in field.options} for field in plan.fields}
                if set(choices) != set(valid) or any(value not in valid[key] for key, value in choices.items()):
                    raise AssistantError('invalid_input', 400)
            selected_model = None
            if model_uuid is not None:
                try:
                    selected_model = await self.ap.model_mgr.get_model_by_uuid(
                        ExecutionContext.from_request(context), model_uuid
                    )
                except Exception as exc:
                    raise AssistantError('model_unavailable', 400) from exc
            result = await self.ap.persistence_mgr.execute_async(
                sa.update(Conversation)
                .where(
                    *self._scope(context, conversation_id),
                    Conversation.revision == revision,
                    Conversation.status == expected_status,
                )
                .values(status='running', revision=revision + 1, error=None, updated_at=_now())
            )
            if result.rowcount != 1:
                raise AssistantError('stale_turn')
            conversation['revision'] += 1
            uncertain_write = False
            self._turns.add(conversation_id)
            recorder = self._recorders[conversation_id] = TurnRecorder(
                conversation,
                'approval'
                if approved is not None
                else 'choice'
                if choices is not None
                else 'message'
                if text is not None
                else 'continue',
            )
            if expected_status == 'approval':
                decision = 'superseded' if approved is None else 'approved' if approved else 'declined'
                usage.inc(self.ap, context.workspace_uuid, 'assistant.approval', decision=decision)
            model = None
            acting = usage.actor.set('assistant')
            observing = llm_call_observer.set(recorder.observe_model_call)
            try:
                async with asyncio.timeout(600):
                    if model_uuid is not None and model_uuid != conversation['model_uuid']:
                        # Provider signatures and response IDs belong to the previous model.
                        for message in conversation['messages']:
                            message['provider_specific_fields'] = None
                            message['resp_message_id'] = None
                            for call in message.get('tool_calls') or []:
                                call['provider_specific_fields'] = None
                        conversation['model_uuid'] = model_uuid
                        conversation['model_name'] = selected_model.model_entity.name
                    if expected_status == 'choice':
                        call = conversation['messages'][-1]['tool_calls'][0]
                        self._append_result(
                            conversation,
                            call,
                            {'selected': choices} if choices is not None else {'status': 'revised'},
                        )
                    elif expected_status in {'approval', 'checkpoint'} and text is not None:
                        self._decline(conversation)
                        conversation['checkpoint_plan'] = None
                        conversation['checkpoint_reason'] = None
                    if text is not None:
                        # Answer what an earlier run left open before saying anything new.
                        self._close_calls(conversation)
                        note = await describe(self.ap, context, page) if page else None
                        message = self._user_message(text, note)
                        if attachments:
                            message['input_attachments'] = await self._store_attachments(attachments)
                        conversation['messages'].append(message)
                    await self._save(context, conversation, 'running')
                    try:
                        if not conversation['model_uuid']:
                            recommended = await self.recommended_model(context)
                            conversation['model_uuid'] = recommended['uuid']
                        execution = ExecutionContext.from_request(context)
                        model = selected_model or await self.ap.model_mgr.get_model_by_uuid(
                            execution, conversation['model_uuid']
                        )
                        conversation['model_name'] = model.model_entity.name
                    except Exception:
                        await self._save(context, conversation, 'failed', 'model_unavailable')
                        return conversation
                    selected = []
                    if continue_run:
                        selected = await self._resume_attachments(context, conversation['messages'])
                    if approved is not None:
                        calls = self._calls(conversation['messages'][-1])
                        uncertain_write = any(
                            is_write(call['function']['name'], json.loads(call['function']['arguments'] or '{}'))
                            for call in calls
                        )
                        source = (
                            'checkpoint_plan_approved'
                            if expected_status == 'checkpoint'
                            and approved
                            and conversation.get('checkpoint_reason') == 'initial_plan'
                            else 'user_approved'
                        )
                        selected = await self._execute(context, conversation, calls, approved, on_event, source=source)
                        uncertain_write = False
                    self._close_calls(conversation)
                    sandbox = await self._sandbox_state(context)
                    round_index = 0
                    repeated_call = None
                    repeated_count = 0
                    while True:
                        if self._take_steer(conversation):
                            # The user is here and gave a direction: limits on working alone start over.
                            selected = []
                            round_index = repeated_count = 0
                            repeated_call = None
                            await self._save(context, conversation, 'running')
                        if round_index >= MAX_ROUNDS:
                            if await self._finish(context, conversation, 'paused', 'round_limit'):
                                return conversation
                            continue
                        round_index += 1
                        await self._snapshot(conversation, on_event)
                        if on_event is not None:
                            await on_event({'kind': 'phase', 'data': {'phase': 'thinking', 'round': round_index}})
                        # Another tab can change the search provider while a tool is running.
                        try:
                            async with self._tenant_scope(context):
                                search_provider = (await search_settings(self.ap, context.workspace_uuid))['provider']
                        except sa.exc.SQLAlchemyError as exc:
                            self.ap.logger.warning(
                                'Search settings unavailable for assistant prompt (%s)', type(exc).__name__
                            )
                            search_provider = 'space'
                        system_prompt = f'{build_system_prompt(self.ap, context, search_provider=search_provider)}\n\n{sandbox_note(sandbox)}'
                        inputs = current_attachments(conversation['messages'])
                        funcs = tool_definitions(context, sandbox['state'] == 'ready', attachments=bool(inputs))
                        recorder.saw(system_prompt, funcs)
                        invocation_messages = [Message(role='system', content=system_prompt)]
                        if investigation_paused:
                            invocation_messages.append(
                                Message(
                                    role='system',
                                    content=(
                                        'This conversation paused after repeated investigation. '
                                        'Use the saved findings. Do not repeat completed searches or reads. '
                                        'Present a setup plan, propose the next action, or explain a real blocker.'
                                    ),
                                )
                            )
                        model_messages = model_context(conversation['messages'])
                        if selected:
                            model_messages.append(Message(role='user', content=selected))
                            selected = []
                        response = await self._invoke(
                            model,
                            dict(
                                query=None,
                                model=model,
                                messages=invocation_messages + model_messages,
                                funcs=funcs,
                                extra_args=model.model_entity.extra_args or {},
                                remove_think=True,
                                execution_context=execution,
                            ),
                            on_event,
                        )
                        message = response.model_dump(mode='json')
                        if len(json.dumps(message, ensure_ascii=False)) > 128000:
                            raise AssistantError('response_too_large')
                        conversation['messages'].append(message)
                        await self._snapshot(conversation, on_event)
                        calls = self._calls(message)
                        if not calls:
                            if await self._finish(context, conversation, 'ready'):
                                return conversation
                            continue
                        fingerprint = json.dumps(
                            [(call['function']['name'], call['function']['arguments']) for call in calls],
                            ensure_ascii=False,
                        )
                        repeated_count = repeated_count + 1 if fingerprint == repeated_call else 1
                        repeated_call = fingerprint
                        invalid_calls = {}
                        valid_calls = []
                        for call in calls:
                            function = call['function']
                            arguments = None
                            try:
                                arguments = json.loads(function['arguments'] or '{}')
                                asked = arguments
                                if function['name'] in DRAFT_TOOLS:
                                    arguments = await expand_draft(
                                        self.ap, context, conversation['messages'], arguments
                                    )
                                checked = validate_proposal(
                                    self.ap, context, function['name'], arguments, attachments=inputs
                                )
                                if function['name'] == 'workspace_call' and set(arguments) - {
                                    'operation_id',
                                    'arguments',
                                }:
                                    # Fields sent next to operation_id were folded in; show and run that form.
                                    arguments = {'operation_id': checked.operation_id, 'arguments': checked.arguments}
                                if not self._may_access(function['name'], arguments, conversation['messages']):
                                    raise LookupError(
                                        'This address was not given by the user, a search or a page already read. '
                                        'Search for it, or ask the user to send it.'
                                    )
                                if function['name'] in DRAFT_TOOLS and on_event is not None:
                                    await on_event({'kind': 'draft', 'data': {'call': call['id'], 'final': arguments}})
                                reviewed, problem = await review_call(self.ap, context, function['name'], arguments)
                                if problem is not None and arguments is not asked:
                                    # Later drafts may build on this one.
                                    function['arguments'] = json.dumps(arguments, ensure_ascii=False)
                                if problem is not None:
                                    invalid_calls[call['id']] = problem
                                    continue
                                if reviewed is not asked:
                                    function['arguments'] = json.dumps(reviewed, ensure_ascii=False)
                                valid_calls.append(call)
                            except LookupError as exc:
                                invalid_calls[call['id']] = {'error': str(exc)}
                            except Exception as exc:
                                # Which fields and what shape is expected, never what was in them.
                                invalid_calls[call['id']] = explain_invalid_call(
                                    self.ap, context, function['name'], arguments, exc
                                )
                        if invalid_calls:
                            # What is confirmed is the whole batch, so a broken one is proposed again.
                            for call in list(valid_calls):
                                function = call['function']
                                if is_write(function['name'], json.loads(function['arguments'] or '{}')):
                                    valid_calls.remove(call)
                                    invalid_calls[call['id']] = {
                                        'error': 'Not executed: another call in this batch was invalid. Propose it again.'
                                    }
                        if invalid_calls and not valid_calls:
                            for call in calls:
                                self._append_result(conversation, call, invalid_calls[call['id']])
                            if repeated_count >= 3 and await self._finish(
                                context, conversation, 'paused', 'no_progress'
                            ):
                                return conversation
                            await self._save(context, conversation, 'running')
                            continue
                        if invalid_calls:
                            for call in calls:
                                if call['id'] in invalid_calls:
                                    self._append_result(conversation, call, invalid_calls[call['id']])
                        if any(call['function']['name'] == 'present_setup_plan' for call in valid_calls):
                            if len(calls) == 1:
                                if await self._finish(context, conversation, 'choice'):
                                    return conversation
                                self._append_result(conversation, calls[0], {'status': 'revised'})
                                continue
                            for call in valid_calls:
                                self._append_result(
                                    conversation, call, {'error': 'Present the setup plan in a separate tool call.'}
                                )
                            if repeated_count >= 3 and await self._finish(
                                context, conversation, 'paused', 'no_progress'
                            ):
                                return conversation
                            await self._save(context, conversation, 'running')
                            continue
                        write_calls = [
                            call
                            for call in valid_calls
                            if is_write(call['function']['name'], json.loads(call['function']['arguments'] or '{}'))
                        ]
                        if any(
                            is_write(
                                call['function']['name'],
                                json.loads(call['function']['arguments'] or '{}'),
                            )
                            for call in valid_calls
                        ):
                            mode = conversation.get('approval_mode', 'pre_approval')
                            if mode == 'auto':
                                selected = await self._execute(
                                    context, conversation, valid_calls, True, on_event, source='automatic'
                                )
                                continue
                            if mode == 'checkpoint':
                                plan = conversation.get('checkpoint_plan') or []
                                if plan and all(
                                    not self._is_dangerous(call) and self._plan_item(call) in plan
                                    for call in write_calls
                                ):
                                    selected = await self._execute(
                                        context,
                                        conversation,
                                        valid_calls,
                                        True,
                                        on_event,
                                        source='checkpoint_automatic',
                                    )
                                    continue
                                conversation['checkpoint_plan'] = [self._plan_item(call) for call in write_calls]
                                previous_reason = conversation.get('checkpoint_reason')
                                conversation['checkpoint_reason'] = (
                                    'initial_plan' if previous_reason is None else 'out_of_plan_or_dangerous'
                                )
                                if await self._finish(context, conversation, 'checkpoint'):
                                    return conversation
                                conversation['checkpoint_plan'] = None
                                conversation['checkpoint_reason'] = None
                                self._decline(conversation)
                                continue
                            if await self._finish(context, conversation, 'approval'):
                                return conversation
                            self._decline(conversation)
                            continue
                        selected = await self._execute(context, conversation, valid_calls, True, on_event)
                        if repeated_count >= 3 and await self._finish(context, conversation, 'paused', 'no_progress'):
                            return conversation
            except asyncio.CancelledError:
                partial = self._runs.get(conversation_id, {}).get('progress', {}).get('text')
                if partial:
                    conversation['messages'].append(Message(role='assistant', content=partial).model_dump(mode='json'))
                self._take_steer(conversation)
                await asyncio.shield(
                    asyncio.create_task(
                        self._in_own_scope(
                            context, lambda: self._save(context, conversation, 'failed', 'result_unknown')
                        )
                    )
                )
                raise
            except TimeoutError:
                if uncertain_write:
                    await self._save(context, conversation, 'failed', 'result_unknown')
                else:
                    for index in range(len(conversation['messages']) - 1, -1, -1):
                        message = conversation['messages'][index]
                        if message.get('role') == 'assistant' and message.get('tool_calls'):
                            completed = {
                                item.get('tool_call_id')
                                for item in conversation['messages'][index + 1 :]
                                if item.get('role') == 'tool'
                            }
                            for call in message['tool_calls']:
                                if call['id'] not in completed:
                                    self._append_result(conversation, call, {'error': 'read_timeout'})
                            break
                    await self._save(context, conversation, 'paused', 'time_budget')
            except AssistantError as exc:
                await self._save(context, conversation, 'failed', exc.code)
            except RequesterError as exc:
                self.ap.logger.warning(
                    'Management assistant model request failed; conversation=%s code=%s status=%s request_id=%s',
                    conversation_id,
                    exc.code,
                    exc.status_code,
                    exc.request_id,
                )
                if exc.code == 'quota_exceeded':
                    error = 'model_quota_exceeded'
                elif exc.code in {'authentication', 'invalid_key'} or exc.status_code == 401:
                    error = 'model_auth_failed'
                elif exc.code == 'permission_denied' or exc.status_code == 403:
                    error = 'model_permission_denied'
                else:
                    error = 'model_request_failed'
                await self._save(context, conversation, 'failed', error)
            except Exception as exc:
                self.ap.logger.warning(
                    'Management assistant turn failed (%s: %s); conversation=%s',
                    type(exc).__name__,
                    exc,
                    conversation_id,
                    exc_info=True,
                )
                await self._save(context, conversation, 'failed', 'turn_failed')
            finally:
                self._turns.discard(conversation_id)
                llm_call_observer.reset(observing)
                usage.actor.reset(acting)
                if self._recorders.get(conversation_id) is recorder:
                    del self._recorders[conversation_id]
                await self._record(context, conversation, recorder, model)
            if conversation_id in self._runs:
                self._runs[conversation_id]['closed'] = True
            if self._take_steer(conversation):
                # The turn failed first; what was said is kept for the next one.
                await self._save(context, conversation, conversation['status'], conversation['error'])
            return conversation

    async def _record(self, context, conversation, recorder, model=None):
        """Keep the turn as it happened; a record that cannot be written never fails the turn."""
        try:
            row = recorder.row(context, conversation)
            provider = getattr(getattr(model, 'provider', None), 'provider_entity', None)
            assistant_turn(
                self.ap,
                context,
                row,
                conversation,
                stopped=bool(self._runs.get(conversation['uuid'], {}).get('stopping')),
                official=getattr(provider, 'requester', None) == 'space-chat-completions',
            )
            await asyncio.shield(
                asyncio.create_task(self._in_own_scope(context, lambda: shared_records(self.ap).write(context, row)))
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.ap.logger.warning('Assistant turn record not written (%s)', type(exc).__name__)

    @staticmethod
    def _consume_plan_item(plan, item):
        """Remove one matching occurrence; duplicate planned operations require duplicate entries."""
        remaining = list(plan or [])
        for index, planned in enumerate(remaining):
            if planned.get('name') == item.get('name') and planned.get('arguments') == item.get('arguments'):
                remaining.pop(index)
                return remaining or None
        return remaining or None

    @staticmethod
    def _plan_item(call):
        function = call['function']
        return {'name': function['name'], 'arguments': json.loads(function['arguments'] or '{}')}

    @staticmethod
    def _is_dangerous(call):
        function = call['function']
        if function['name'] != 'workspace_call':
            return False
        operation_id = json.loads(function['arguments'] or '{}').get('operation_id')
        if not isinstance(operation_id, str):
            return False
        return getattr(get_operation_doc(operation_id), 'risk', None) == 'dangerous'

    @classmethod
    def _decline(cls, conversation):
        """The user went on without confirming what was proposed."""
        messages = conversation['messages']
        start = len(messages) - 1
        while start > 0 and messages[start].get('role') == 'tool':
            start -= 1
        done = {item.get('tool_call_id') for item in messages[start + 1 :]}
        for call in messages[start].get('tool_calls') or []:
            if call['id'] not in done:
                cls._append_result(conversation, call, {'status': 'denied', 'message': SUPERSEDED})

    @classmethod
    def _close_calls(cls, conversation):
        """Answer calls an earlier run left open; providers reject a history without their results."""
        messages = conversation['messages']
        conversation['messages'] = []
        for index, message in enumerate(messages):
            conversation['messages'].append(message)
            if message.get('role') not in ('assistant', 'tool'):
                continue
            following = messages[index + 1] if index + 1 < len(messages) else {}
            if following.get('role') == 'tool':
                continue
            start = index
            while start > 0 and messages[start].get('role') == 'tool':
                start -= 1
            done = {item.get('tool_call_id') for item in messages[start + 1 : index + 1]}
            for call in messages[start].get('tool_calls') or []:
                if call.get('id') not in done:
                    cls._append_result(
                        conversation,
                        call,
                        {'error': 'Interrupted; the outcome is unknown. Check the resource before repeating it.'},
                    )

    async def _sandbox_state(self, context) -> dict:
        if not has_permission(context, Permission.RUNTIME_OPERATE):
            return {'state': 'not_permitted'}
        if getattr(self.ap, 'box_service', None) is None:
            return {'state': 'disabled'}
        try:
            return await self.ap.box_service.assistant.state(context)
        except Exception as exc:
            self.ap.logger.warning('Assistant sandbox state unavailable (%s)', type(exc).__name__)
            return {'state': 'unreachable'}

    @staticmethod
    def _checks(conversation):
        """How many drafts were checked; their number names them."""
        return sum(
            call['function']['name'] == 'check_workflow'
            for message in conversation['messages']
            for call in message.get('tool_calls') or []
            if any(
                item.get('tool_call_id') == call['id'] and '"draft": "d' in (item.get('content') or '')
                for item in conversation['messages']
            )
        )

    @staticmethod
    def _append_result(conversation, call, result):
        content = json.dumps(redact_secrets(result), ensure_ascii=False, default=str)
        if len(content) > 16000:
            keep_full_result(conversation, call['id'], content)
            content = json.dumps({'truncated': True, 'preview': content[:16000]}, ensure_ascii=False)
        conversation['messages'].append(
            Message(
                role='tool',
                content=content,
                tool_call_id=call['id'],
            ).model_dump(mode='json')
        )

    async def _execute(self, context, conversation, calls, approved, on_event=None, *, source='user_approved'):
        # Validate the complete saved batch before any write, including after approval.
        read_only_batch = not any(
            is_write(call['function']['name'], json.loads(call['function']['arguments'] or '{}')) for call in calls
        )
        repeatable = read_only_batch and not any(call['function']['name'] in UNCONFIRMED_WRITES for call in calls)
        inputs = current_attachments(conversation['messages'])
        selected = {}
        if approved:
            for call in calls:
                func = call['function']
                validate_proposal(
                    self.ap, context, func['name'], json.loads(func['arguments'] or '{}'), attachments=inputs
                )
        for position, call in enumerate(calls):
            func = call['function']
            if not approved:
                result = {'status': 'denied', 'message': 'User declined this batch; nothing executed.'}
            else:
                # Consume each approved checkpoint item before effects: at-most-once execution.
                # If execution fails or the process crashes, the uncertain operation is not replayed;
                # the assistant must propose a new plan after the user inspects the resource.
                if (
                    source in {'checkpoint_plan_approved', 'user_approved', 'checkpoint_automatic'}
                    and conversation.get('approval_mode') == 'checkpoint'
                ):
                    conversation['checkpoint_plan'] = self._consume_plan_item(
                        conversation.get('checkpoint_plan'), self._plan_item(call)
                    )
                # Persist before effects. A crash leaves a running/unknown operation, never a replayable approval.
                # A lookup can simply be repeated, and later calls were saved with the result before them.
                await self._save(context, conversation, 'running', messages=not repeatable and position == 0)
                if on_event is not None:
                    shown = json.loads(func['arguments'] or '{}')
                    tool = {'name': func['name'], 'arguments': redact_secrets(shown), **_operation(func['name'], shown)}
                    await on_event({'kind': 'phase', 'data': {'phase': 'tool', 'tool': tool}})
                recorder = self._recorders.get(conversation['uuid'])
                started = recorder.tool_started() if recorder else None
                try:
                    arguments = json.loads(func['arguments'] or '{}')
                    if func['name'] == READ_ATTACHMENT:
                        ref = arguments['ref']
                        if ref not in selected:
                            selected[ref] = await read_attachment(self.ap, ref, inputs[ref])
                        result = {'status': 'read', **attachment_info(ref, inputs[ref])}
                    elif func['name'] == 'open_page':
                        result = await self._open_page(
                            context, conversation, validate_call(context, 'open_page', arguments).model_dump(), on_event
                        )
                    elif func['name'] == 'start_workflow':
                        result = await self._start_workflow(
                            context,
                            conversation,
                            call,
                            validate_call(context, 'start_workflow', arguments).model_dump(),
                            on_event,
                        )
                    else:
                        result = await execute_tool(self.ap, context, func['name'], arguments)
                        if func['name'] == 'check_workflow':
                            result = {'draft': f'd{self._checks(conversation) + 1}', **result}
                except Exception as exc:
                    if recorder:
                        recorder.tool_finished(call['id'], started)
                    self.ap.logger.warning('Management assistant tool %s failed (%s)', func['name'], type(exc).__name__)
                    if read_only_batch:
                        self._append_result(conversation, call, {'error': 'read_failed'})
                        await self._save(context, conversation, 'running')
                        await self._snapshot(conversation, on_event)
                        continue
                    self._append_result(
                        conversation,
                        call,
                        {
                            'error': 'Tool failed. Inspect the resource before retrying; the write outcome may be unknown.',
                        },
                    )
                    for later in calls[calls.index(call) + 1 :]:
                        self._append_result(
                            conversation, later, {'error': 'Not executed, because an earlier call of the batch failed.'}
                        )
                    await self._save(context, conversation, 'failed', 'tool_failed')
                    raise AssistantError('tool_failed')
                if recorder:
                    recorder.tool_finished(call['id'], started)
                if (
                    isinstance(result, dict)
                    and is_write(func['name'], json.loads(func['arguments'] or '{}'))
                    and source in {'automatic', 'checkpoint_automatic', 'checkpoint_plan_approved'}
                    and not (source == 'checkpoint_plan_approved' and self._is_dangerous(call))
                ):
                    result = {**result, 'auto_approved': True}
            self._append_result(conversation, call, result)
            if (
                approved
                and isinstance(result, dict)
                and result.get('ok') is False
                and is_write(func['name'], json.loads(func['arguments'] or '{}'))
            ):
                for later in calls[calls.index(call) + 1 :]:
                    self._append_result(
                        conversation, later, {'error': 'Not executed, because an earlier call of the batch failed.'}
                    )
                await self._save(context, conversation, 'failed', 'tool_failed')
                raise AssistantError('tool_failed')
            await self._save(context, conversation, 'running')
            await self._snapshot(conversation, on_event)
        return [part for parts in selected.values() for part in parts]


def shared_service(ap) -> AssistantService:
    """The one service of an application; runs and open tabs are only known to it."""
    service = getattr(ap, '_application_assistant_service', None)
    if service is None:
        service = ap._application_assistant_service = AssistantService(ap)
    return service
