from __future__ import annotations

import asyncio
import collections
import typing
import mimetypes
import time
import enum
import pydantic
import logging
import uuid

from ..api.http.context import ExecutionContext
import langbot_plugin.api.entities.builtin.platform.message as platform_message
import langbot_plugin.api.definition.abstract.platform.event_logger as abstract_platform_event_logger

if typing.TYPE_CHECKING:
    from ..core import app


class EventLogLevel(enum.Enum):
    """日志级别"""

    DEBUG = 'debug'
    INFO = 'info'
    WARNING = 'warning'
    ERROR = 'error'


class EventLog(pydantic.BaseModel):
    seq_id: int
    """日志序号"""

    timestamp: int
    """日志时间戳"""

    level: EventLogLevel
    """日志级别"""

    text: str
    """日志文本"""

    images: typing.Optional[list[str]] = None
    """日志图片 URL 列表，需要通过 /api/v1/image/{uuid} 获取图片"""

    message_session_id: typing.Optional[str] = None
    """消息会话ID，仅收发消息事件有值"""

    metadata: typing.Optional[dict[str, typing.Any]] = None
    """Structured machine-readable metadata for product surfaces."""

    def to_json(self) -> dict:
        return {
            'seq_id': self.seq_id,
            'timestamp': self.timestamp,
            'level': self.level.value,
            'text': self.text,
            'images': self.images,
            'message_session_id': self.message_session_id,
            'metadata': self.metadata,
        }


MAX_LOG_COUNT = 200
DELETE_COUNT_PER_TIME = 50
MAX_PENDING_IMAGE_DELETES = 500
MAX_LOG_TEXT_CHARS = 20000
_next_failure_warning = 0.0


class EventLogger(abstract_platform_event_logger.AbstractEventLogger):
    """used for logging bot events"""

    ap: app.Application

    seq_id_inc: int

    logs: list[EventLog]

    execution_context: ExecutionContext

    owner: str

    def __init__(
        self,
        name: str,
        ap: app.Application,
        execution_context: ExecutionContext,
        owner: str,
    ):
        self.name = name
        self.ap = ap
        self.execution_context = execution_context
        self.owner = owner
        self.logs = []
        self.seq_id_inc = 0
        self._lock = asyncio.Lock()
        self._pending_image_deletes: collections.deque[str] = collections.deque(maxlen=MAX_PENDING_IMAGE_DELETES)

    async def get_logs(self, from_seq_id: int, max_count: int) -> typing.Tuple[list[EventLog], int]:
        """Return up to ``max_count`` historical logs ending at ``from_seq_id``."""
        logs = list(self.logs)
        if len(logs) == 0:
            return [], 0

        if from_seq_id <= -1:
            from_seq_id = logs[-1].seq_id

        min_seq_id_in_logs = logs[0].seq_id
        max_seq_id_in_logs = logs[-1].seq_id

        if from_seq_id < min_seq_id_in_logs:  # Requested range was already evicted
            return [], len(logs)

        if (
            from_seq_id > max_seq_id_in_logs and from_seq_id - max_count > max_seq_id_in_logs
        ):  # Requested range has not been generated yet
            return [], len(logs)

        end_index = 1

        for i, log in enumerate(logs):
            if log.seq_id >= from_seq_id:
                end_index = i + 1
                break

        start_index = max(0, end_index - max_count)

        if max_count > 0:
            return logs[start_index:end_index], len(logs)
        else:
            return [], len(logs)

    @staticmethod
    async def _read_image_bytes(img: platform_message.Image) -> tuple[bytes, str]:
        """Read image bytes without sending local ``file://`` URLs to httpx."""
        url = str(img.url) if img.url else ''
        if url.startswith(('http://', 'https://')):
            return await img.get_bytes()
        if img.base64:
            return await platform_message.Image(base64=img.base64).get_bytes()
        local_path = str(img.path) if img.path else (url[7:] if url.startswith('file://') else '')
        if local_path:
            data, default_mime = await platform_message.Image(path=local_path).get_bytes()
            guessed_mime = mimetypes.guess_type(local_path)[0]
            return data, guessed_mime or default_mime
        return await img.get_bytes()

    def _pop_evicted_image_keys_locked(self) -> list[str]:
        image_keys: list[str] = []
        while self._pending_image_deletes and len(image_keys) < DELETE_COUNT_PER_TIME:
            image_keys.append(self._pending_image_deletes.popleft())
        if len(self.logs) > MAX_LOG_COUNT:
            evicted = self.logs[:DELETE_COUNT_PER_TIME]
            self.logs = self.logs[DELETE_COUNT_PER_TIME:]
            for entry in evicted:
                image_keys.extend(entry.images or [])
        return image_keys

    async def _delete_image_keys(self, image_keys: list[str]) -> None:
        failed_keys: list[str] = []
        first_error: Exception | None = None
        for image_key in image_keys:
            try:
                await self.ap.storage_mgr.delete_scoped_object_key(
                    self.execution_context,
                    image_key,
                    expected_owner_type='bot_log',
                )
            except Exception as exc:
                failed_keys.append(image_key)
                if first_error is None:
                    first_error = exc
        if failed_keys:
            async with self._lock:
                self._pending_image_deletes.extend(failed_keys)
        if first_error is not None:
            raise first_error

    async def _truncate_logs(self):
        async with self._lock:
            image_keys = self._pop_evicted_image_keys_locked()
        if image_keys:
            await self._delete_image_keys(image_keys)

    async def _add_log(
        self,
        level: EventLogLevel,
        text: str,
        images: typing.Optional[list[platform_message.Image]] = None,
        message_session_id: typing.Optional[str] = None,
        no_throw: bool = True,
        metadata: typing.Optional[dict[str, typing.Any]] = None,
    ):
        try:
            image_keys = []
            text = str(text)
            if len(text) > MAX_LOG_TEXT_CHARS:
                marker = '\n[log truncated]'
                text = text[: MAX_LOG_TEXT_CHARS - len(marker)] + marker

            if images is None:
                images = []

            if message_session_id is None:
                message_session_id = ''

            if not isinstance(message_session_id, str):
                message_session_id = str(message_session_id)

            for img in images:
                img_bytes, mime_type = await self._read_image_bytes(img)
                extension = mimetypes.guess_extension(mime_type)
                if extension is None:
                    extension = '.jpg'
                logical_key = f'{message_session_id}-{uuid.uuid4()}{extension}'
                image_key = await self.ap.storage_mgr.save_scoped(
                    self.execution_context,
                    owner_type='bot_log',
                    owner=self.owner,
                    key=logical_key,
                    value=img_bytes,
                )
                image_keys.append(image_key)

            async with self._lock:
                self.logs.append(
                    EventLog(
                        seq_id=self.seq_id_inc,
                        timestamp=int(time.time()),
                        level=level,
                        text=text,
                        images=image_keys,
                        message_session_id=message_session_id,
                        metadata=metadata,
                    )
                )
                self.seq_id_inc += 1
                evicted_image_keys = self._pop_evicted_image_keys_locked()

            if evicted_image_keys:
                await self._delete_image_keys(evicted_image_keys)

        except Exception as exc:
            if not no_throw:
                raise
            # Many adapters may encounter the same storage outage at boot.
            # Suppress repeats across bots and never log image data or URLs.
            global _next_failure_warning
            now = time.monotonic()
            if now >= _next_failure_warning:
                _next_failure_warning = now + 60
                logging.getLogger(__name__).warning('Could not save platform event log (%s)', type(exc).__name__)

    async def info(
        self,
        text: str,
        images: typing.Optional[list[platform_message.Image]] = None,
        message_session_id: typing.Optional[str] = None,
        no_throw: bool = True,
        metadata: typing.Optional[dict[str, typing.Any]] = None,
    ):
        await self._add_log(
            level=EventLogLevel.INFO,
            text=text,
            images=images,
            message_session_id=message_session_id,
            no_throw=no_throw,
            metadata=metadata,
        )

    async def debug(
        self,
        text: str,
        images: typing.Optional[list[platform_message.Image]] = None,
        message_session_id: typing.Optional[str] = None,
        no_throw: bool = True,
        metadata: typing.Optional[dict[str, typing.Any]] = None,
    ):
        await self._add_log(
            level=EventLogLevel.DEBUG,
            text=text,
            images=images,
            message_session_id=message_session_id,
            no_throw=no_throw,
            metadata=metadata,
        )

    async def warning(
        self,
        text: str,
        images: typing.Optional[list[platform_message.Image]] = None,
        message_session_id: typing.Optional[str] = None,
        no_throw: bool = True,
        metadata: typing.Optional[dict[str, typing.Any]] = None,
    ):
        await self._add_log(
            level=EventLogLevel.WARNING,
            text=text,
            images=images,
            message_session_id=message_session_id,
            no_throw=no_throw,
            metadata=metadata,
        )

    async def error(
        self,
        text: str,
        images: typing.Optional[list[platform_message.Image]] = None,
        message_session_id: typing.Optional[str] = None,
        no_throw: bool = True,
        metadata: typing.Optional[dict[str, typing.Any]] = None,
    ):
        await self._add_log(
            level=EventLogLevel.ERROR,
            text=text,
            images=images,
            message_session_id=message_session_id,
            no_throw=no_throw,
            metadata=metadata,
        )
