"""Keep HTTP session identities stable while dispatching unified message events."""

from langbot_plugin.api.entities.builtin.platform import entities, events

from .types import ADAPTER_NAME


def received(legacy, session_id, message_id, bot_uuid, *, activity_events):
    is_group = isinstance(legacy, events.GroupMessage)
    sender = legacy.sender
    return events.MessageReceivedEvent(
        adapter_name=ADAPTER_NAME,
        bot_uuid=bot_uuid,
        message_id=message_id,
        message_chain=legacy.message_chain,
        sender=entities.User(id=sender.id, nickname=sender.member_name if is_group else sender.nickname),
        chat_type=entities.ChatType.GROUP if is_group else entities.ChatType.PRIVATE,
        chat_id=session_id,
        group=entities.UserGroup(id=session_id, name=sender.group.name) if is_group else None,
        timestamp=legacy.time,
        source_platform_object={'activity_events': activity_events},
    )
