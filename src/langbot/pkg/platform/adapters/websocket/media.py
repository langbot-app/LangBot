"""Legacy browser uploads that still need inline bytes at the adapter boundary."""

import mimetypes

from ....utils.image import encode_base64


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
