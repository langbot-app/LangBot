"""Platform-specific WhatsApp actions behind ``call_platform_api``."""

from __future__ import annotations

import typing

from .message_converter import WhatsAppMessageConverter
from .types import (
    MAX_INTERACTIVE_BODY_LENGTH,
    MAX_INTERACTIVE_FOOTER_LENGTH,
    MAX_INTERACTIVE_HEADER_LENGTH,
    MAX_LIST_BUTTON_LABEL_LENGTH,
    MAX_LIST_ROW_DESCRIPTION_LENGTH,
    MAX_LIST_ROW_ID_LENGTH,
    MAX_LIST_ROW_TITLE_LENGTH,
    MAX_LIST_ROWS,
    MAX_LIST_SECTION_TITLE_LENGTH,
    MAX_LIST_SECTIONS,
    MAX_REPLY_BUTTON_ID_LENGTH,
    MAX_REPLY_BUTTON_TITLE_LENGTH,
    MAX_REPLY_BUTTONS,
)


def _target(params: dict, action: str) -> tuple[str, str]:
    target_id = str(params.get('to') or params.get('target_id') or '')
    if not target_id:
        raise ValueError(f'{action} requires to')
    return str(params.get('target_type') or 'person'), target_id


def _interactive_chrome(params: dict, body_limit: int) -> dict[str, typing.Any]:
    body_text = str(params.get('body') or '')
    if not body_text:
        raise ValueError('An interactive message requires body')
    interactive: dict[str, typing.Any] = {'body': {'text': body_text[:body_limit]}}
    if params.get('header'):
        interactive['header'] = {'type': 'text', 'text': str(params['header'])[:MAX_INTERACTIVE_HEADER_LENGTH]}
    if params.get('footer'):
        interactive['footer'] = {'text': str(params['footer'])[:MAX_INTERACTIVE_FOOTER_LENGTH]}
    return interactive


async def send_template(adapter, params: dict) -> dict:
    """Send a template message, which is the only kind allowed outside the 24-hour window."""
    target_type, target_id = _target(params, 'send_template')
    name = str(params.get('name') or '')
    if not name:
        raise ValueError('send_template requires name')
    language = str(params.get('language') or 'en_US')
    parameters = params.get('body_parameters')
    body = WhatsAppMessageConverter.template_body(
        name,
        language,
        [str(value) for value in parameters] if isinstance(parameters, list) and parameters else None,
    )
    return await adapter.send_raw(target_type, target_id, 'template', body)


async def send_interactive_buttons(adapter, params: dict) -> dict:
    """Send up to three reply buttons."""
    target_type, target_id = _target(params, 'send_interactive_buttons')
    buttons = params.get('buttons')
    if not isinstance(buttons, list) or not buttons:
        raise ValueError('send_interactive_buttons requires buttons')
    if len(buttons) > MAX_REPLY_BUTTONS:
        raise ValueError(f'WhatsApp allows at most {MAX_REPLY_BUTTONS} reply buttons')
    interactive = {'type': 'button', **_interactive_chrome(params, MAX_INTERACTIVE_BODY_LENGTH)}
    interactive['action'] = {
        'buttons': [
            {
                'type': 'reply',
                'reply': {
                    'id': str(button.get('id') or f'button-{index}')[:MAX_REPLY_BUTTON_ID_LENGTH],
                    'title': str(button.get('title') or index + 1)[:MAX_REPLY_BUTTON_TITLE_LENGTH],
                },
            }
            for index, button in enumerate(buttons)
            if isinstance(button, dict)
        ]
    }
    return await adapter.send_raw(target_type, target_id, 'interactive', interactive)


async def send_interactive_list(adapter, params: dict) -> dict:
    """Send a single-section list of up to ten rows."""
    target_type, target_id = _target(params, 'send_interactive_list')
    sections = params.get('sections')
    if not isinstance(sections, list) or not sections:
        raise ValueError('send_interactive_list requires sections')
    if len(sections) > MAX_LIST_SECTIONS:
        raise ValueError(f'WhatsApp allows at most {MAX_LIST_SECTIONS} list sections')
    interactive = {'type': 'list', **_interactive_chrome(params, MAX_INTERACTIVE_BODY_LENGTH)}
    built_sections = []
    rows_total = 0
    for index, section in enumerate(sections):
        if not isinstance(section, dict):
            continue
        rows = [row for row in (section.get('rows') or []) if isinstance(row, dict)]
        rows_total += len(rows)
        if rows_total > MAX_LIST_ROWS:
            raise ValueError(f'WhatsApp allows at most {MAX_LIST_ROWS} list rows across all sections')
        built_sections.append(
            {
                'title': str(section.get('title') or f'Section {index + 1}')[:MAX_LIST_SECTION_TITLE_LENGTH],
                'rows': [
                    {
                        'id': str(row.get('id') or f'row-{position}')[:MAX_LIST_ROW_ID_LENGTH],
                        'title': str(row.get('title') or position + 1)[:MAX_LIST_ROW_TITLE_LENGTH],
                        **(
                            {'description': str(row['description'])[:MAX_LIST_ROW_DESCRIPTION_LENGTH]}
                            if row.get('description')
                            else {}
                        ),
                    }
                    for position, row in enumerate(rows)
                ],
            }
        )
    if not built_sections:
        raise ValueError('send_interactive_list requires at least one section with rows')
    interactive['action'] = {
        'button': str(params.get('button') or 'Options')[:MAX_LIST_BUTTON_LABEL_LENGTH] or 'Options',
        'sections': built_sections,
    }
    return await adapter.send_raw(target_type, target_id, 'interactive', interactive)


async def mark_as_read(adapter, params: dict) -> dict:
    """Show blue ticks for one inbound message."""
    message_id = str(params.get('message_id') or '')
    if not message_id:
        raise ValueError('mark_as_read requires message_id')
    return await adapter.client.mark_as_read(message_id)


async def get_media_url(adapter, params: dict) -> dict:
    """Resolve a media id to its five-minute download URL and metadata."""
    media_id = str(params.get('media_id') or '')
    if not media_id:
        raise ValueError('get_media_url requires media_id')
    return await adapter.client.get_media_info(media_id)


async def get_phone_number_info(adapter, params: dict) -> dict:
    """Return the business phone number's display name and quality rating."""
    return await adapter.client.get_phone_number_info()


async def get_business_profile(adapter, params: dict) -> dict:
    """Return the public WhatsApp Business profile of the configured number."""
    return await adapter.client.get_business_profile()


async def list_templates(adapter, params: dict) -> dict:
    """List the message templates of the configured WhatsApp Business Account."""
    return await adapter.client.list_templates(int(params.get('limit') or 100))


PLATFORM_API_MAP: dict[str, typing.Callable[[typing.Any, dict], typing.Awaitable[dict]]] = {
    'send_template': send_template,
    'send_interactive_buttons': send_interactive_buttons,
    'send_interactive_list': send_interactive_list,
    'mark_as_read': mark_as_read,
    'get_media_url': get_media_url,
    'get_phone_number_info': get_phone_number_info,
    'get_business_profile': get_business_profile,
    'list_templates': list_templates,
}
