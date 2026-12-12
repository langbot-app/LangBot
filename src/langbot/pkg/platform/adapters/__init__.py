from langbot_plugin.api.entities.builtin.platform.entities import ChatType
from langbot_plugin.api.entities.builtin.platform.events import MessageReceivedEvent


def with_private_thread(event: MessageReceivedEvent, thread_id: str | int | None) -> MessageReceivedEvent:
    """Keep the platform thread on the Host without changing the event wire format or chat ID."""
    if event.chat_type == ChatType.PRIVATE and isinstance(thread_id, (str, int)) and thread_id:
        object.__setattr__(event, '_private_thread_id', str(thread_id))
    return event
