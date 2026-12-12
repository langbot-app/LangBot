"""WhatsApp rendering and callback conversion for structured interactions.

WhatsApp cannot edit a sent message, so an interaction is rendered once and its
state lives in the Host. The Host's callback token is carried inside the reply
button id or the list row id, which is what the messages webhook echoes back
when the user taps.
"""

from __future__ import annotations

import typing

import langbot_plugin.api.entities.builtin.platform.events as platform_events
from langbot_plugin.api.entities.builtin.runner.interaction import (
    InteractionDeliveryCapabilities,
    InteractionRequest,
)

from .types import (
    ADAPTER_NAME,
    MAX_INTERACTIVE_BODY_LENGTH,
    MAX_INTERACTIVE_HEADER_LENGTH,
    MAX_LIST_BUTTON_LABEL_LENGTH,
    MAX_LIST_ROW_DESCRIPTION_LENGTH,
    MAX_LIST_ROW_ID_LENGTH,
    MAX_LIST_ROW_TITLE_LENGTH,
    MAX_LIST_ROWS,
    MAX_LIST_SECTION_TITLE_LENGTH,
    MAX_REPLY_BUTTON_ID_LENGTH,
    MAX_REPLY_BUTTON_TITLE_LENGTH,
    MAX_REPLY_BUTTONS,
)

INTERACTION_CALLBACK_PREFIX = 'lbi'

DEFAULT_LIST_BUTTON_LABEL = 'Options'


def interaction_delivery_capabilities() -> InteractionDeliveryCapabilities:
    """The structured interaction subset WhatsApp renders natively."""
    return InteractionDeliveryCapabilities(
        field_types=['select'],
        # WhatsApp buttons carry no style; the Host degrades every style to 'default'.
        action_styles=[],
        # A sent WhatsApp message cannot be edited, so an interaction is never updated.
        supports_updates=False,
        max_fields=1,
        max_options=MAX_LIST_ROWS,
        max_actions=MAX_REPLY_BUTTONS,
        supports_markdown=False,
        text_fallback=True,
    )


def parse_interaction_callback(data: str | None) -> dict[str, typing.Any] | None:
    """Read a callback token out of a reply id, or None when it is not ours.

    Inbound ids are echoed by the user's device, so anything that does not
    match the exact shape is treated as an ordinary message instead of an error.
    """
    if not data or not data.startswith(f'{INTERACTION_CALLBACK_PREFIX}:'):
        return None
    parts = str(data).split(':')
    if len(parts) == 4 and parts[2] == 'a' and parts[1] and parts[3].isdigit():
        return {'callback_token': parts[1], 'action_ref': int(parts[3])}
    if len(parts) == 5 and parts[2] == 'f' and parts[1] and parts[3].isdigit() and parts[4].isdigit():
        return {'callback_token': parts[1], 'field_ref': int(parts[3]), 'option_ref': int(parts[4])}
    return None


def _callback_id(callback_token: str, *parts: str | int, limit: int) -> str:
    value = ':'.join((INTERACTION_CALLBACK_PREFIX, callback_token, *(str(part) for part in parts)))
    if len(value) > limit:
        raise ValueError(f'WhatsApp interaction callback id exceeds {limit} characters')
    return value


def _truncate(text: str, limit: int) -> str:
    return text[:limit]


def _unique_titles(labels: list[str], limit: int) -> list[str]:
    """Meta rejects duplicate button titles, so a collision gets a positional suffix."""
    seen: set[str] = set()
    result: list[str] = []
    for index, label in enumerate(labels):
        title = _truncate(label, limit)
        if title in seen:
            suffix = f' {index + 1}'
            title = _truncate(label, max(limit - len(suffix), 1)) + suffix
        seen.add(title)
        result.append(title)
    return result


def build_interactive_payload(request: InteractionRequest, callback_token: str) -> dict:
    """Render one interaction request as a WhatsApp ``interactive`` object.

    Actions become reply buttons and a single ``select`` field becomes a list.
    When a request carries both, the actions win and the field is not rendered.
    """
    if not request.actions and not request.fields:
        raise ValueError('WhatsApp interactions need actions or one select field')
    title = (request.title or '').strip()
    description = (request.description or '').strip()
    interactive: dict[str, typing.Any] = {'type': 'button' if request.actions else 'list'}
    if description and title:
        interactive['header'] = {'type': 'text', 'text': _truncate(title, MAX_INTERACTIVE_HEADER_LENGTH)}
    interactive['body'] = {'text': _truncate(description or title, MAX_INTERACTIVE_BODY_LENGTH)}

    if request.actions:
        chosen = request.actions[:MAX_REPLY_BUTTONS]
        labels = [str(action.label or action.id or index + 1) for index, action in enumerate(chosen)]
        titles = _unique_titles(labels, MAX_REPLY_BUTTON_TITLE_LENGTH)
        interactive['action'] = {
            'buttons': [
                {
                    'type': 'reply',
                    'reply': {
                        'id': _callback_id(callback_token, 'a', index, limit=MAX_REPLY_BUTTON_ID_LENGTH),
                        'title': titles[index],
                    },
                }
                for index in range(len(titles))
            ]
        }
        return interactive

    field = request.fields[0]
    options = field.options[:MAX_LIST_ROWS]
    if not options:
        raise ValueError('A WhatsApp list interaction needs at least one option')
    section_title = _truncate(str(field.label or title or DEFAULT_LIST_BUTTON_LABEL), MAX_LIST_SECTION_TITLE_LENGTH)
    rows = []
    for index, option in enumerate(options):
        row: dict[str, typing.Any] = {
            'id': _callback_id(callback_token, 'f', 0, index, limit=MAX_LIST_ROW_ID_LENGTH),
            'title': _truncate(str(option.label or option.value), MAX_LIST_ROW_TITLE_LENGTH),
        }
        if option.description:
            row['description'] = _truncate(str(option.description), MAX_LIST_ROW_DESCRIPTION_LENGTH)
        rows.append(row)
    interactive['action'] = {
        'button': _truncate(str(field.label or DEFAULT_LIST_BUTTON_LABEL), MAX_LIST_BUTTON_LABEL_LENGTH)
        or DEFAULT_LIST_BUTTON_LABEL,
        'sections': [{'title': section_title or DEFAULT_LIST_BUTTON_LABEL, 'rows': rows}],
    }
    return interactive


def interaction_event_from_message(
    message: dict,
    parsed: dict[str, typing.Any],
    *,
    actor_id: str,
    target_type: str,
    target_id: str,
    timestamp: float = 0.0,
) -> platform_events.InteractionCallbackEvent:
    """Convert a tapped reply id into the Host interaction event."""
    return platform_events.InteractionCallbackEvent(
        timestamp=timestamp,
        adapter_name=ADAPTER_NAME,
        callback_token=str(parsed.get('callback_token') or ''),
        actor_id=actor_id,
        conversation_id=f'{target_type}_{target_id}' if target_type and target_id else None,
        target_type=target_type,
        target_id=target_id,
        raw_submission=dict(parsed),
        source_platform_object=message,
    )
