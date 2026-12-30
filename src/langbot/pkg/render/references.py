import base64

from langbot_plugin.api.entities.builtin.platform.message import Image


async def resolve_images(ap, context, chain):
    for part in chain:
        if (
            isinstance(part, Image)
            and (part.url or '').startswith('v1/')
            and ap.storage_mgr.is_scoped_object_key(part.url, expected_owner_type='upload_image')
        ):
            image = await ap.storage_mgr.load_scoped_object_key(context, part.url, expected_owner_type='upload_image')
            part.base64 = base64.b64encode(image).decode('ascii')
            part.url = ''
