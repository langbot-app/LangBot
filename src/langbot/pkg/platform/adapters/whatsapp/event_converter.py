"""Event conversion for the WhatsApp Business Cloud API.

The converter's unit is one inbound webhook item: either a ``messages[]`` entry
or a ``statuses[]`` entry. Delivery status has no standard EBA event, so it is
surfaced as ``platform.specific`` with a namespaced action.
"""

from __future__ import annotations

import typing

import langbot_plugin.api.definition.abstract.platform.adapter as abstract_platform_adapter
from langbot_plugin.api.entities.builtin.platform import entities as platform_entities
from langbot_plugin.api.entities.builtin.platform import events as platform_events

from .interaction import interaction_event_from_message, parse_interaction_callback
from .message_converter import WhatsAppMessageConverter, interactive_reply_text
from .types import ADAPTER_NAME, DEFAULT_MAX_MEDIA_BYTES

# Inbound message types that carry no standard event and stay platform-specific.
PLATFORM_SPECIFIC_TYPES = frozenset({'order', 'system', 'unsupported', 'unknown', 'errors'})


def _timestamp(item: dict) -> float:
    try:
        return float(item.get('timestamp') or 0)
    except (TypeError, ValueError):
        return 0.0


def _contact_name(item: dict, contacts: typing.Any) -> str:
    """Display name Meta resolved for the sender, falling back to its identifier."""
    if not isinstance(contacts, list):
        return ''
    sender = str(item.get('from') or '')
    sender_user_id = str(item.get('from_user_id') or '')
    for contact in contacts:
        if not isinstance(contact, dict):
            continue
        if sender and str(contact.get('wa_id') or '') == sender:
            profile = contact.get('profile')
            return str(profile.get('name') or '') if isinstance(profile, dict) else ''
        if sender_user_id and str(contact.get('user_id') or '') == sender_user_id:
            profile = contact.get('profile')
            return str(profile.get('name') or '') if isinstance(profile, dict) else ''
    return ''


def _sender_id(item: dict) -> str:
    """Prefer the phone number and fall back to the business-scoped user id."""
    return str(item.get('from') or item.get('from_user_id') or '')


def _chat_identity(item: dict) -> tuple[platform_entities.ChatType, str, typing.Any, str]:
    """Chat type, chat id, group entity and sender id for one inbound message."""
    sender_id = _sender_id(item)
    group_id = str(item.get('group_id') or '')
    if group_id:
        return (
            platform_entities.ChatType.GROUP,
            group_id,
            platform_entities.UserGroup(id=group_id, name=group_id),
            sender_id,
        )
    return platform_entities.ChatType.PRIVATE, sender_id, None, sender_id


def _interactive_reply_id(message: dict) -> str:
    interactive = message.get('interactive')
    if not isinstance(interactive, dict):
        return ''
    for key in ('button_reply', 'list_reply'):
        reply = interactive.get(key)
        if isinstance(reply, dict):
            return str(reply.get('id') or '')
    return ''


class WhatsAppEventConverter(abstract_platform_adapter.AbstractEventConverter):
    """Convert inbound WhatsApp webhook items into unified EBA events."""

    def __init__(
        self,
        client: typing.Any = None,
        *,
        max_media_bytes: int = DEFAULT_MAX_MEDIA_BYTES,
        logger: typing.Any = None,
        interaction_target: typing.Callable[[dict], tuple[str, str] | None] | None = None,
    ):
        self.client = client
        self.max_media_bytes = max_media_bytes
        self.logger = logger
        self.interaction_target = interaction_target

    @staticmethod
    async def yiri2target(event: platform_events.Event) -> typing.Any:
        return getattr(event, 'source_platform_object', None)

    async def target2yiri(
        self,
        item: dict,
        *,
        contacts: typing.Any = None,
    ) -> typing.Optional[platform_events.EBAEvent]:
        """Convert one ``messages[]`` or ``statuses[]`` entry; None when it carries nothing."""
        if not isinstance(item, dict):
            return None
        common = dict(
            adapter_name=ADAPTER_NAME,
            timestamp=_timestamp(item),
            source_platform_object=item,
        )
        if 'status' in item:
            return self._status_event(item, common)

        kind = str(item.get('type') or '')
        chat_type, chat_id, group, sender_id = _chat_identity(item)
        chat = dict(chat_type=chat_type, chat_id=chat_id, group=group)
        sender = platform_entities.User(id=sender_id, nickname=_contact_name(item, contacts) or sender_id)

        if kind == 'reaction':
            reaction = item.get('reaction') if isinstance(item.get('reaction'), dict) else {}
            emoji = str(reaction.get('emoji') or '')
            return platform_events.MessageReactionEvent(
                **common,
                **chat,
                message_id=str(reaction.get('message_id') or ''),
                user=sender,
                reaction=emoji,
                # Meta reports a removed reaction as an empty emoji.
                is_add=bool(emoji),
            )

        if kind == 'interactive':
            parsed = parse_interaction_callback(_interactive_reply_id(item))
            if parsed is not None:
                # Core validates the callback against the conversation id it persisted
                # when the interaction was sent, so prefer the target it handed us.
                resolved = self.interaction_target(item) if self.interaction_target else None
                if resolved is None:
                    resolved = ('group' if chat_type == platform_entities.ChatType.GROUP else 'person', chat_id)
                return interaction_event_from_message(
                    item,
                    parsed,
                    actor_id=sender_id,
                    target_type=resolved[0],
                    target_id=resolved[1],
                    timestamp=common['timestamp'],
                )

        if kind in PLATFORM_SPECIFIC_TYPES or (kind == 'interactive' and not interactive_reply_text(item)):
            return platform_events.PlatformSpecificEvent(
                **common,
                action=f'whatsapp.{kind or "unknown"}',
                data={**item, 'chat_type': chat_type.value, 'chat_id': chat_id, 'sender_id': sender_id},
            )

        return platform_events.MessageReceivedEvent(
            **common,
            **chat,
            message_id=str(item.get('id') or ''),
            message_chain=await WhatsAppMessageConverter.target2yiri(
                item,
                client=self.client,
                max_media_bytes=self.max_media_bytes,
                logger=self.logger,
            ),
            sender=sender,
        )

    async def target2legacy(
        self,
        item: dict,
        *,
        contacts: typing.Any = None,
    ) -> platform_events.FriendMessage | platform_events.GroupMessage | None:
        """Build the legacy message event used by pipeline-based bindings."""
        event = await self.target2yiri(item, contacts=contacts)
        if not isinstance(event, platform_events.MessageReceivedEvent):
            return None
        return event.to_legacy_event()

    def _status_event(self, status: dict, common: dict) -> platform_events.PlatformSpecificEvent:
        recipient = str(status.get('recipient_id') or status.get('recipient_user_id') or '')
        data = {
            'message_id': str(status.get('id') or ''),
            'status': str(status.get('status') or ''),
            'recipient_id': recipient,
            'chat_type': platform_entities.ChatType.PRIVATE.value,
            'chat_id': recipient,
            'timestamp': common['timestamp'],
        }
        for key in ('errors', 'conversation', 'pricing', 'recipient_participant_id'):
            if status.get(key):
                data[key] = status[key]
        return platform_events.PlatformSpecificEvent(**common, action='whatsapp.status', data=data)
