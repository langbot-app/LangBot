"""Admission and inline media for the browser transport."""

import asyncio
import mimetypes

from langbot_plugin.api.entities.builtin.platform import message

from ....utils.image import encode_base64


class DashboardDocuments:
    """A document dispatch reserves one listener until the upload transaction ends."""

    def __init__(self):
        self.uploads = {}
        self.accepted: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self.listener: asyncio.Task | None = None

    def require_listener(self):
        if self.listener is None or self.listener.done() or self.listener.cancelling():
            raise RuntimeError('WebSocket document listener is no longer available')

    def finish(self, commit: asyncio.Future[None] | None):
        # Only the root transaction knows the outcome, including when an
        # outer transaction rolls back or cleanup fails after COMMIT.
        self.listener = None
        if commit is None:
            self.accepted.set_result(False)
        else:
            commit.add_done_callback(lambda gate: self.accepted.set_result(not gate.cancelled()))

    def attach(self, connection, chain: message.MessageChain, expected_size: int):
        if len(chain) != expected_size:
            raise ValueError('Invalid dashboard message')
        for index, upload in self.uploads.items():
            upload.require_scope(connection)
            component = chain[index]
            if not isinstance(component, message.File):
                raise ValueError('Invalid dashboard document')
            object.__setattr__(component, '_dashboard_upload', upload)


async def inline_upload(storage, context, key, parts, *, owner_type):
    """Read one validated key once. Its caller owns acceptance and retention."""
    content = await storage.load_scoped_object_key(context, key, expected_owner_type=owner_type)
    encoded = await encode_base64(content)
    for part in parts:
        kind = part['type']
        if kind == 'Image':
            suffix = key.lower().rsplit('.', 1)[-1]
            mime = {'jpg': 'image/jpeg', 'jpeg': 'image/jpeg', 'gif': 'image/gif', 'webp': 'image/webp'}.get(
                suffix, 'image/png'
            )
        else:
            fallback = 'audio/wav' if kind == 'Voice' else 'application/octet-stream'
            mime = mimetypes.guess_type(key)[0] or fallback
            part['path'] = ''
        part['base64'] = f'data:{mime};base64,{encoded}'
