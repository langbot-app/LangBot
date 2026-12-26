from langbot_plugin.api.definition.components.page import Page, PageRequest, PageResponse


def _public(value):
    """Keep delivery coordinates and request keys out of the iframe."""
    if isinstance(value, list):
        return [_public(item) for item in value]
    if not isinstance(value, dict):
        return value
    public = {
        key: bool(item) if key == 'origin' else _public(item)
        for key, item in value.items()
        if not key.startswith('_') and key not in {'request_id', 'worker_ref'}
    }
    if value.get('_room', {}).get('language'):
        public['room_language'] = value['_room']['language']
    return public


class TeamBoard(Page):
    """The host checks resource.manage before forwarding a page request."""

    async def handle_api(self, request: PageRequest) -> PageResponse:
        try:
            result = await self.plugin.handle(request.method, request.endpoint, request.body)
            return PageResponse.ok(_public(result) if isinstance(result, dict) and 'cards' in result else result)
        except ValueError as exc:
            return PageResponse.fail(str(exc))
        except Exception:
            return PageResponse.fail('Host unavailable. Refresh before trying again.')
