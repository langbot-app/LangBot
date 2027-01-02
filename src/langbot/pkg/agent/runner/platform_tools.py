"""Run-scoped platform and event action tools exposed to Runners."""

from __future__ import annotations

from functools import partial

import copy
import fnmatch
import time
import typing
import uuid
from dataclasses import dataclass

import langbot_plugin.api.entities.builtin.platform.message as platform_message
from langbot_plugin.api.entities.builtin.platform import entities as platform_entities
from langbot_plugin.api.entities.builtin.platform import events as platform_events

from .host_models import AgentEventEnvelope


JsonSchema = dict[str, typing.Any]


@dataclass(frozen=True)
class PlatformToolDefinition:
    name: str
    api: str
    scope: typing.Literal['event', 'platform']
    category: str
    risk: typing.Literal['read', 'write', 'dangerous']
    label: dict[str, str]
    description: dict[str, str]
    parameters: JsonSchema
    event_patterns: tuple[str, ...] = ('*',)
    binding: str | None = None


def _object_schema(properties: dict[str, JsonSchema], required: list[str] | None = None) -> JsonSchema:
    schema: JsonSchema = {'type': 'object', 'properties': properties, 'additionalProperties': False}
    if required:
        schema['required'] = required
    return schema


_TEXT = {'type': 'string', 'minLength': 1}
_ID = {'type': 'string', 'minLength': 1}
_TARGET_TYPE = {'type': 'string', 'enum': ['person', 'group']}
_CHAT_TYPE = {'type': 'string', 'enum': ['person', 'private', 'group']}
_APPROVE = {'type': 'boolean', 'description': 'true to accept; false to reject'}

PRESENT_INTERACTIVE_CARD_TOOL = 'request_interaction'

_INTERACTION_OPTION_SCHEMA = {
    'type': 'object',
    'properties': {
        'value': {'type': 'string', 'minLength': 1, 'maxLength': 512},
        'label': {'type': 'string', 'minLength': 1, 'maxLength': 512},
        'description': {'type': 'string', 'maxLength': 2000},
    },
    'required': ['value', 'label'],
    'additionalProperties': False,
}
_INTERACTION_FIELD_SCHEMA = {
    'type': 'object',
    'properties': {
        'id': {'type': 'string', 'minLength': 1, 'maxLength': 128},
        'label': {'type': 'string', 'minLength': 1, 'maxLength': 512},
        'type': {
            'type': 'string',
            'enum': ['text', 'textarea', 'select', 'multiselect', 'number', 'boolean', 'file'],
        },
        'required': {'type': 'boolean'},
        'options': {'type': 'array', 'items': _INTERACTION_OPTION_SCHEMA, 'maxItems': 100},
        'placeholder': {'type': 'string', 'maxLength': 2000},
        'default': {},
    },
    'required': ['id', 'label', 'type'],
    'additionalProperties': False,
}
_INTERACTION_ACTION_SCHEMA = {
    'type': 'object',
    'properties': {
        'id': {'type': 'string', 'minLength': 1, 'maxLength': 128},
        'label': {'type': 'string', 'minLength': 1, 'maxLength': 512},
        'style': {'type': 'string', 'enum': ['default', 'primary', 'danger']},
    },
    'required': ['id', 'label'],
    'additionalProperties': False,
}


PLATFORM_TOOL_DEFINITIONS: tuple[PlatformToolDefinition, ...] = (
    PlatformToolDefinition(
        PRESENT_INTERACTIVE_CARD_TOOL,
        'send_interaction',
        'event',
        'interaction',
        'write',
        {'en_US': 'Request user interaction'},
        {
            'en_US': (
                'Present a native interactive card in the current conversation. Define semantic buttons, selects, '
                'and input fields; LangBot owns the target, callback token, validation, and platform rendering. '
                'Each card is one step: provide either actions or fields, never both. '
                'The tool waits for the user and returns the structured submission in this run.'
            ),
        },
        _object_schema(
            {
                'kind': {'type': 'string', 'enum': ['form', 'confirmation', 'choice']},
                'title': {'type': 'string', 'minLength': 1, 'maxLength': 1000},
                'description': {'type': 'string', 'maxLength': 10000},
                'fields': {'type': 'array', 'items': _INTERACTION_FIELD_SCHEMA, 'maxItems': 50},
                'actions': {'type': 'array', 'items': _INTERACTION_ACTION_SCHEMA, 'maxItems': 20},
                'expires_in_seconds': {'type': 'integer', 'minimum': 60, 'maximum': 86400},
                'responders': {'type': 'string', 'enum': ['actor', 'any']},
            },
            ['title'],
        ),
        ('message.*',),
        'reply_target',
    ),
    PlatformToolDefinition(
        'reminder_create',
        'reminder',
        'event',
        'reminder',
        'write',
        {'zh_Hans': '设置提醒', 'en_US': 'Set a reminder'},
        {
            'zh_Hans': '在当前会话设置提醒，到点时由你在这个会话里主动发言。目标由 LangBot 固定。'
            '只有收到返回的确认后，才能答应用户会提醒。',
            'en_US': (
                'Set a reminder in the current conversation; when it is due you are run again and speak there. '
                'LangBot fixes the conversation. Give exactly one of at, after, every_minutes or cron. '
                'Promise the user a reminder only after this returns a confirmation, and repeat the time it states.'
            ),
        },
        _object_schema(
            {
                'instruction': {
                    **_TEXT,
                    'maxLength': 2000,
                    'description': 'What to do when it is due, written as a note to yourself',
                },
                'at': {'type': 'string', 'description': 'Local date-time such as 2026-12-02T07:00'},
                'after': {'type': 'string', 'description': 'ISO 8601 duration from now, such as PT5M or PT2H'},
                'every_minutes': {
                    'type': 'integer',
                    'minimum': 5,
                    'description': 'Repeat at this interval; stays silent at night',
                },
                'cron': {
                    'type': 'string',
                    'description': 'Repeat at clock times: minute hour day month weekday, such as 0 7 * * *',
                },
                'timezone': {'type': 'string', 'description': 'IANA time zone; the Workspace time zone by default'},
                'user_request_excerpt': {'type': 'string', 'maxLength': 200, 'description': "The user's own words"},
                'allow_skip': {'type': 'boolean', 'description': 'false for alarms that must always be sent'},
                'max_fires': {'type': 'integer', 'minimum': 1, 'description': 'Stop after this many runs'},
                'expires_at': {'type': 'string', 'description': 'Local date-time after which it stops'},
            },
            ['instruction'],
        ),
        ('message.*', 'schedule.triggered'),
        'reply_target',
    ),
    PlatformToolDefinition(
        'reminder_list',
        'reminder',
        'event',
        'reminder',
        'read',
        {'zh_Hans': '查看提醒', 'en_US': 'List reminders'},
        {
            'zh_Hans': '列出当前会话中生效的提醒。',
            'en_US': 'List the reminders set in the current conversation.',
        },
        _object_schema({}),
        ('message.*', 'schedule.triggered'),
        'reply_target',
    ),
    PlatformToolDefinition(
        'reminder_cancel',
        'reminder',
        'event',
        'reminder',
        'write',
        {'zh_Hans': '取消提醒', 'en_US': 'Cancel a reminder'},
        {
            'zh_Hans': '按 id 取消当前会话中的一条提醒，或传 all 取消全部。',
            'en_US': 'Cancel one reminder of the current conversation by id, or pass all.',
        },
        _object_schema(
            {'reminder_id': {**_ID, 'description': 'Reminder id from reminder_list, or all'}}, ['reminder_id']
        ),
        ('message.*', 'schedule.triggered'),
        'reply_target',
    ),
    PlatformToolDefinition(
        'event_reply',
        'send_message',
        'event',
        'message',
        'write',
        {'zh_Hans': '回复当前会话', 'en_US': 'Reply to current conversation'},
        {
            'zh_Hans': '向触发当前事件的会话发送回复或任务进度。目标由 LangBot 固定，Agent 无法改写。'
            '需要显式发送消息时请调用此工具；独立 Agent 的文本输出也可能自动回复。',
            'en_US': 'Send a reply or task progress to the conversation that triggered this run. LangBot fixes the target. '
            'Call this tool to send an explicit message. Direct Agent text output may also be delivered automatically.',
        },
        _object_schema({'text': {**_TEXT, 'description': 'Reply text'}}, ['text']),
        ('message.*', 'friend.*', 'group.*', 'feedback.*'),
        'reply_target',
    ),
    PlatformToolDefinition(
        'event_delete_message',
        'delete_message',
        'event',
        'message',
        'dangerous',
        {'zh_Hans': '删除当前消息', 'en_US': 'Delete current message'},
        {
            'zh_Hans': '删除触发当前事件的消息。消息与会话标识由 LangBot 固定。',
            'en_US': 'Delete the message that triggered the run. Message and chat IDs are fixed by LangBot.',
        },
        _object_schema({}),
        ('message.received', 'message.edited'),
        'current_message',
    ),
    PlatformToolDefinition(
        'event_get_actor',
        'get_user_info',
        'event',
        'identity',
        'read',
        {'zh_Hans': '查询事件发起者', 'en_US': 'Get event actor'},
        {
            'zh_Hans': '查询当前事件发起者的用户资料。用户标识由 LangBot 固定。',
            'en_US': 'Read the current event actor profile. LangBot fixes the user ID.',
        },
        _object_schema({}),
        ('*',),
        'actor',
    ),
    PlatformToolDefinition(
        'event_get_group',
        'get_group_info',
        'event',
        'group',
        'read',
        {'zh_Hans': '查询当前群组', 'en_US': 'Get current group'},
        {
            'zh_Hans': '查询当前事件所属群组的信息。群组标识由 LangBot 固定。',
            'en_US': 'Read the group associated with the current event. LangBot fixes the group ID.',
        },
        _object_schema({}),
        ('message.*', 'group.*', 'bot.invited_to_group', 'bot.removed_from_group', 'bot.muted', 'bot.unmuted'),
        'group',
    ),
    PlatformToolDefinition(
        'event_get_group_member',
        'get_group_member_info',
        'event',
        'group',
        'read',
        {'zh_Hans': '查询相关群成员', 'en_US': 'Get related group member'},
        {
            'zh_Hans': '查询当前事件发起者在当前群组中的成员信息。',
            'en_US': 'Read the current actor membership in the current group.',
        },
        _object_schema({}),
        ('message.*', 'group.*'),
        'group_actor',
    ),
    PlatformToolDefinition(
        'event_mute_member',
        'mute_member',
        'event',
        'moderation',
        'dangerous',
        {'zh_Hans': '禁言相关群成员', 'en_US': 'Mute related group member'},
        {
            'zh_Hans': '禁言当前事件关联的群成员，群组和成员标识由 LangBot 固定。',
            'en_US': 'Mute the member related to this event. LangBot fixes group and user IDs.',
        },
        _object_schema(
            {
                'duration': {
                    'type': 'integer',
                    'minimum': 0,
                    'description': 'Mute duration in seconds; 0 uses the adapter default',
                }
            }
        ),
        ('message.*', 'group.member_*'),
        'group_actor',
    ),
    PlatformToolDefinition(
        'event_unmute_member',
        'unmute_member',
        'event',
        'moderation',
        'dangerous',
        {'zh_Hans': '解除相关群成员禁言', 'en_US': 'Unmute related group member'},
        {'zh_Hans': '解除当前事件关联群成员的禁言。', 'en_US': 'Unmute the member related to this event.'},
        _object_schema({}),
        ('message.*', 'group.member_*'),
        'group_actor',
    ),
    PlatformToolDefinition(
        'event_kick_member',
        'kick_member',
        'event',
        'moderation',
        'dangerous',
        {'zh_Hans': '移出相关群成员', 'en_US': 'Kick related group member'},
        {
            'zh_Hans': '将当前事件关联的成员移出群组。',
            'en_US': 'Remove the member related to this event from the group.',
        },
        _object_schema({}),
        ('message.*', 'group.member_*'),
        'group_actor',
    ),
    PlatformToolDefinition(
        'event_respond_friend_request',
        'approve_friend_request',
        'event',
        'request',
        'dangerous',
        {'zh_Hans': '处理好友请求', 'en_US': 'Respond to friend request'},
        {
            'zh_Hans': '同意或拒绝触发当前事件的好友请求。请求标识由 LangBot 固定。',
            'en_US': 'Accept or reject the friend request that triggered this run. LangBot fixes the request ID.',
        },
        _object_schema({'approve': _APPROVE, 'remark': {'type': 'string'}}, ['approve']),
        ('friend.request_received',),
        'request',
    ),
    PlatformToolDefinition(
        'event_respond_group_invite',
        'approve_group_invite',
        'event',
        'request',
        'dangerous',
        {'zh_Hans': '处理入群邀请', 'en_US': 'Respond to group invite'},
        {
            'zh_Hans': '同意或拒绝触发当前事件的机器人入群邀请。',
            'en_US': 'Accept or reject the bot group invitation that triggered this run.',
        },
        _object_schema({'approve': _APPROVE}, ['approve']),
        ('bot.invited_to_group',),
        'request',
    ),
    PlatformToolDefinition(
        'platform_send_message',
        'send_message',
        'platform',
        'message',
        'write',
        {'zh_Hans': '发送消息', 'en_US': 'Send message'},
        {
            'zh_Hans': '使用当前机器人向指定用户或群组发送回复或任务进度。独立 Agent 的文本输出也可能自动回复。',
            'en_US': 'Send a reply or task progress to a specified person or group using the current bot. '
            'Direct Agent text output may also be delivered automatically.',
        },
        _object_schema(
            {'target_type': _TARGET_TYPE, 'target_id': _ID, 'text': _TEXT}, ['target_type', 'target_id', 'text']
        ),
    ),
    PlatformToolDefinition(
        'platform_get_message',
        'get_message',
        'platform',
        'message',
        'read',
        {'zh_Hans': '查询消息', 'en_US': 'Get message'},
        {'zh_Hans': '按会话和消息标识查询消息。', 'en_US': 'Get a message by chat and message ID.'},
        _object_schema(
            {'chat_type': _CHAT_TYPE, 'chat_id': _ID, 'message_id': _ID}, ['chat_type', 'chat_id', 'message_id']
        ),
    ),
    PlatformToolDefinition(
        'platform_delete_message',
        'delete_message',
        'platform',
        'message',
        'dangerous',
        {'zh_Hans': '删除指定消息', 'en_US': 'Delete message'},
        {'zh_Hans': '按会话和消息标识删除消息。', 'en_US': 'Delete a message by chat and message ID.'},
        _object_schema(
            {'chat_type': _CHAT_TYPE, 'chat_id': _ID, 'message_id': _ID}, ['chat_type', 'chat_id', 'message_id']
        ),
    ),
    PlatformToolDefinition(
        'platform_get_group_info',
        'get_group_info',
        'platform',
        'group',
        'read',
        {'zh_Hans': '查询群组', 'en_US': 'Get group'},
        {'zh_Hans': '查询指定群组的信息。', 'en_US': 'Read information about a specified group.'},
        _object_schema({'group_id': _ID}, ['group_id']),
    ),
    PlatformToolDefinition(
        'platform_get_group_list',
        'get_group_list',
        'platform',
        'group',
        'read',
        {'zh_Hans': '列出群组', 'en_US': 'List groups'},
        {'zh_Hans': '列出当前机器人加入的群组。', 'en_US': 'List groups joined by the current bot.'},
        _object_schema({}),
    ),
    PlatformToolDefinition(
        'platform_get_group_member_list',
        'get_group_member_list',
        'platform',
        'group',
        'read',
        {'zh_Hans': '列出群成员', 'en_US': 'List group members'},
        {'zh_Hans': '列出指定群组的成员。', 'en_US': 'List members of a specified group.'},
        _object_schema({'group_id': _ID}, ['group_id']),
    ),
    PlatformToolDefinition(
        'platform_get_group_member_info',
        'get_group_member_info',
        'platform',
        'group',
        'read',
        {'zh_Hans': '查询群成员', 'en_US': 'Get group member'},
        {'zh_Hans': '查询指定用户在指定群组中的成员信息。', 'en_US': 'Read a specified user membership in a group.'},
        _object_schema({'group_id': _ID, 'user_id': _ID}, ['group_id', 'user_id']),
    ),
    PlatformToolDefinition(
        'platform_set_group_name',
        'set_group_name',
        'platform',
        'group',
        'dangerous',
        {'zh_Hans': '修改群名称', 'en_US': 'Rename group'},
        {'zh_Hans': '修改指定群组的名称。', 'en_US': 'Change the name of a specified group.'},
        _object_schema({'group_id': _ID, 'name': _TEXT}, ['group_id', 'name']),
    ),
    PlatformToolDefinition(
        'platform_mute_member',
        'mute_member',
        'platform',
        'moderation',
        'dangerous',
        {'zh_Hans': '禁言群成员', 'en_US': 'Mute group member'},
        {'zh_Hans': '禁言指定群组中的指定成员。', 'en_US': 'Mute a specified member in a group.'},
        _object_schema(
            {'group_id': _ID, 'user_id': _ID, 'duration': {'type': 'integer', 'minimum': 0}}, ['group_id', 'user_id']
        ),
    ),
    PlatformToolDefinition(
        'platform_unmute_member',
        'unmute_member',
        'platform',
        'moderation',
        'dangerous',
        {'zh_Hans': '解除群成员禁言', 'en_US': 'Unmute group member'},
        {'zh_Hans': '解除指定群成员的禁言。', 'en_US': 'Unmute a specified group member.'},
        _object_schema({'group_id': _ID, 'user_id': _ID}, ['group_id', 'user_id']),
    ),
    PlatformToolDefinition(
        'platform_kick_member',
        'kick_member',
        'platform',
        'moderation',
        'dangerous',
        {'zh_Hans': '移出群成员', 'en_US': 'Kick group member'},
        {'zh_Hans': '将指定成员移出指定群组。', 'en_US': 'Remove a specified member from a group.'},
        _object_schema({'group_id': _ID, 'user_id': _ID}, ['group_id', 'user_id']),
    ),
    PlatformToolDefinition(
        'platform_leave_group',
        'leave_group',
        'platform',
        'moderation',
        'dangerous',
        {'zh_Hans': '退出群组', 'en_US': 'Leave group'},
        {'zh_Hans': '让当前机器人退出指定群组。', 'en_US': 'Make the current bot leave a specified group.'},
        _object_schema({'group_id': _ID}, ['group_id']),
    ),
    PlatformToolDefinition(
        'platform_get_user_info',
        'get_user_info',
        'platform',
        'identity',
        'read',
        {'zh_Hans': '查询用户', 'en_US': 'Get user'},
        {'zh_Hans': '查询指定用户的资料。', 'en_US': 'Read a specified user profile.'},
        _object_schema({'user_id': _ID}, ['user_id']),
    ),
    PlatformToolDefinition(
        'platform_get_friend_list',
        'get_friend_list',
        'platform',
        'identity',
        'read',
        {'zh_Hans': '列出好友', 'en_US': 'List friends'},
        {'zh_Hans': '列出当前机器人的好友。', 'en_US': 'List friends of the current bot.'},
        _object_schema({}),
    ),
)

# Host tools that act on the run's own chat through the Unified API.
REMINDER_API = 'reminder'
REMINDER_OPERATIONS = {
    'reminder_create': 'schedule.reminder.create',
    'reminder_list': 'schedule.reminder.list',
    'reminder_cancel': 'schedule.reminder.cancel',
}

PLATFORM_TOOLS_BY_NAME = {definition.name: definition for definition in PLATFORM_TOOL_DEFINITIONS}

# Pipelines reply with the LLM's text output automatically, so explicit reply
# tools would mislead the model into thinking it must call a tool to answer.
PIPELINE_DEFAULT_EXCLUDED_PLATFORM_TOOLS = frozenset({'event_reply', 'platform_send_message'})


def default_agent_platform_tools() -> list[str]:
    """Bot tools enabled for a newly created Agent."""
    return sorted(definition.name for definition in PLATFORM_TOOL_DEFINITIONS if definition.scope == 'platform')


def default_pipeline_platform_tools() -> list[str]:
    """Event and bot tools enabled for a newly created pipeline."""
    return sorted(
        definition.name
        for definition in PLATFORM_TOOL_DEFINITIONS
        if definition.name not in PIPELINE_DEFAULT_EXCLUDED_PLATFORM_TOOLS
    )


def resolve_agent_platform_tool_names(config: typing.Mapping[str, typing.Any], event_type: str) -> list[str]:
    """Resolve platform tools plus the event actions implied by this event."""
    return _resolve_platform_tool_names(config, event_type, implicit_event_tools=True)


def resolve_pipeline_platform_tool_names(config: typing.Mapping[str, typing.Any], event_type: str) -> list[str]:
    """Resolve Chat actions without implicitly enabling explicit sends."""
    return _resolve_platform_tool_names(config, event_type, implicit_event_tools=False)


def _resolve_platform_tool_names(
    config: typing.Mapping[str, typing.Any], event_type: str, *, implicit_event_tools: bool
) -> list[str]:
    configured = [name for name in config.get('allowed_platform_tools', []) if isinstance(name, str)]
    reminders = config.get('allow_reminders', True) is not False
    event_tools = set(configured)
    # Interaction cards have a separate delivery/capability gate, including
    # for older Chats without a saved platform tool list.
    event_tools.add(PRESENT_INTERACTIVE_CARD_TOOL)
    # Opting into arbitrary-target sends also permits the narrower
    # current-conversation reply used by the SDK reply_stream API.
    if 'platform_send_message' in event_tools:
        event_tools.add('event_reply')
    selected = [
        name
        for name in configured
        if (definition := PLATFORM_TOOLS_BY_NAME.get(name)) is not None and definition.scope == 'platform'
    ]
    selected.extend(
        definition.name
        for definition in PLATFORM_TOOL_DEFINITIONS
        if definition.scope == 'event'
        and _event_matches(event_type, definition.event_patterns)
        and (reminders if definition.api == REMINDER_API else implicit_event_tools or definition.name in event_tools)
    )
    return selected


def platform_tool_catalog() -> list[dict[str, typing.Any]]:
    return [
        {
            'name': item.name,
            'api': item.api,
            'scope': item.scope,
            'category': item.category,
            'risk': item.risk,
            'label': item.label,
            'description': item.description,
            'event_patterns': list(item.event_patterns),
            'parameters': copy.deepcopy(item.parameters),
            # Reminders are served by LangBot for every bot, not by an adapter API.
            'provided_by': 'langbot' if item.api == REMINDER_API else 'adapter',
        }
        for item in PLATFORM_TOOL_DEFINITIONS
    ]


def validate_debug_mock_options(value: typing.Any) -> dict[str, typing.Any]:
    if not isinstance(value, dict) or set(value) - {'errors', 'results', 'unsupported_apis'}:
        raise ValueError('Mock options must contain only errors, results and unsupported_apis')
    for field in ('errors', 'results'):
        entries = value.get(field, {})
        if not isinstance(entries, dict) or set(entries) - set(PLATFORM_TOOLS_BY_NAME):
            raise ValueError(f'Mock {field} must map platform tool names to outcomes')
    if any(not isinstance(error, str) or not error.strip() for error in value.get('errors', {}).values()):
        raise ValueError('Mock errors must be non-empty strings')
    if set(value.get('errors', {})) & set(value.get('results', {})):
        raise ValueError('A mock tool cannot have both an error and a result')
    unsupported = value.get('unsupported_apis', [])
    if not isinstance(unsupported, list) or any(
        not isinstance(api, str) or api not in {tool.api for tool in PLATFORM_TOOL_DEFINITIONS} for api in unsupported
    ):
        raise ValueError('Mock unsupported_apis must be an array of platform API names')
    return copy.deepcopy(value)


def _event_matches(event_type: str, patterns: tuple[str, ...]) -> bool:
    return any(fnmatch.fnmatchcase(event_type, pattern) for pattern in patterns)


def _event_binding_available(event: AgentEventEnvelope, binding: str | None) -> bool:
    if binding is None:
        return True
    reply_target = event.delivery.reply_target or {}
    if binding == 'reply_target':
        return bool(reply_target.get('target_type') and reply_target.get('target_id'))
    if binding == 'current_message':
        return bool(
            reply_target.get('target_type') and reply_target.get('target_id') and reply_target.get('message_id')
        )
    if binding == 'actor':
        return bool(event.actor and event.actor.actor_id)
    group_id = reply_target.get('group_id') or (
        event.subject.subject_id if event.subject and event.subject.subject_type == 'group' else None
    )
    if binding == 'group':
        return bool(group_id)
    if binding == 'group_actor':
        return bool(group_id and event.actor and event.actor.actor_id)
    if binding == 'request':
        # A Host event reference is only a journal identity.  It is not a
        # platform request token and must never be forwarded to an adapter as
        # one.  Request actions are therefore available only when the adapter
        # event supplied its real request_id.
        return bool(event.data.get('request_id'))
    return False


def build_platform_tool_resources(
    event: AgentEventEnvelope, selected_names: typing.Iterable[str] | None, operations: list[str]
) -> tuple[list[dict[str, typing.Any]], dict[str, typing.Any]]:
    selected = list(dict.fromkeys(selected_names or []))
    supported_apis = set((event.delivery.platform_capabilities or {}).get('supported_apis') or [])
    resources: list[dict[str, typing.Any]] = []
    unavailable: list[dict[str, str]] = []
    if 'call' not in operations:
        capabilities = copy.deepcopy(event.delivery.platform_capabilities or {})
        capabilities.update(
            {
                'authorized_tools': [],
                'unavailable_tools': [{'name': name, 'reason': 'runner_call_permission_missing'} for name in selected],
            }
        )
        return resources, capabilities
    for name in selected:
        definition = PLATFORM_TOOLS_BY_NAME.get(name)
        reason = None
        if definition is None:
            reason = 'unknown_tool'
        elif (
            definition.api not in supported_apis
            and not (
                definition.name == PRESENT_INTERACTIVE_CARD_TOOL or definition.api == REMINDER_API
                if 'send_message' in supported_apis
                else False
            )
            and not (
                definition.name == 'event_reply'
                and {'reply_message', 'get_message'} <= supported_apis
                and (event.delivery.reply_target or {}).get('message_id')
            )
        ):
            reason = 'adapter_api_unsupported'
        elif definition.scope == 'event' and not _event_matches(event.event_type, definition.event_patterns):
            reason = 'event_incompatible'
        elif definition.scope == 'event' and not _event_binding_available(event, definition.binding):
            reason = 'event_target_unavailable'
        if reason:
            unavailable.append({'name': name, 'reason': reason})
            continue
        assert definition is not None
        parameters = copy.deepcopy(definition.parameters)
        if definition.name == PRESENT_INTERACTIVE_CARD_TOOL:
            capabilities = getattr(event.delivery, 'interactions', None)
            field_types = list(getattr(capabilities, 'field_types', []) or [])
            action_styles = list(getattr(capabilities, 'action_styles', []) or [])
            max_fields = getattr(capabilities, 'max_fields', None)
            field_schema = parameters['properties']['fields']
            if field_types:
                field_schema['items']['properties']['type']['enum'] = field_types
            if isinstance(max_fields, int):
                field_schema['maxItems'] = max_fields
            if action_styles:
                parameters['properties']['actions']['items']['properties']['style']['enum'] = action_styles
        resources.append(
            {
                'tool_name': definition.name,
                'tool_type': 'platform',
                'description': definition.description.get('en_US') or definition.description.get('zh_Hans'),
                'operations': list(operations),
                'parameters': parameters,
                'source': 'platform',
                'source_id': definition.name,
            }
        )
    capabilities = copy.deepcopy(event.delivery.platform_capabilities or {})
    capabilities.update(
        {'authorized_tools': [item['tool_name'] for item in resources], 'unavailable_tools': unavailable}
    )
    return resources, capabilities


def freeze_platform_context(event: AgentEventEnvelope) -> dict[str, typing.Any]:
    return {
        'event_type': event.event_type,
        'data': copy.deepcopy(event.data),
        'actor': event.actor.model_dump(mode='json') if event.actor else None,
        'subject': event.subject.model_dump(mode='json') if event.subject else None,
        'delivery': event.delivery.model_dump(mode='json'),
        'raw_ref': event.raw_ref.model_dump(mode='json') if event.raw_ref else None,
    }


def _require_string(parameters: dict[str, typing.Any], name: str) -> str:
    value = parameters.get(name)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{name} must be a non-empty string')
    return value.strip()


def _event_params(
    definition: PlatformToolDefinition, context: dict[str, typing.Any], parameters: dict[str, typing.Any]
) -> dict[str, typing.Any]:
    reply_target = (context.get('delivery') or {}).get('reply_target') or {}
    actor = context.get('actor') or {}
    subject = context.get('subject') or {}
    data = context.get('data') or {}
    group_id = reply_target.get('group_id') or (
        subject.get('subject_id') if subject.get('subject_type') == 'group' else None
    )
    actor_id = actor.get('actor_id')
    if definition.name == PRESENT_INTERACTIVE_CARD_TOOL or definition.api == REMINDER_API:
        return dict(parameters)
    if definition.binding == 'reply_target':
        return {
            'target_type': reply_target.get('target_type'),
            'target_id': reply_target.get('target_id'),
            'text': _require_string(parameters, 'text'),
        }
    if definition.binding == 'current_message':
        return {
            'chat_type': reply_target.get('target_type'),
            'chat_id': reply_target.get('target_id'),
            'message_id': reply_target.get('message_id'),
        }
    if definition.binding == 'actor':
        return {'user_id': actor_id}
    if definition.binding == 'group':
        return {'group_id': group_id}
    if definition.binding == 'group_actor':
        result = {'group_id': group_id, 'user_id': actor_id}
        if definition.api == 'mute_member':
            duration = parameters.get('duration', 0)
            if not isinstance(duration, int) or duration < 0:
                raise ValueError('duration must be a non-negative integer')
            result['duration'] = duration
        return result
    if definition.binding == 'request':
        result = {
            'request_id': data.get('request_id'),
            'approve': parameters.get('approve'),
        }
        if not isinstance(result['approve'], bool):
            raise ValueError('approve must be a boolean')
        if definition.api == 'approve_friend_request' and isinstance(parameters.get('remark'), str):
            result['remark'] = parameters['remark']
        return result
    return dict(parameters)


def _normalize_platform_params(
    definition: PlatformToolDefinition, parameters: dict[str, typing.Any]
) -> dict[str, typing.Any]:
    if not isinstance(parameters, dict):
        raise ValueError('parameters must be an object')
    allowed = set((definition.parameters.get('properties') or {}).keys())
    # Some model responses annotate no-argument calls with a textual intent.
    # Keep the original trace, but never pass this annotation to the adapter.
    if not allowed and isinstance(parameters.get('_call'), str):
        parameters = {key: value for key, value in parameters.items() if key != '_call'}
    extra = set(parameters) - allowed
    if extra:
        raise ValueError(f'Unexpected parameters: {", ".join(sorted(extra))}')
    for required in definition.parameters.get('required', []):
        if required not in parameters:
            raise ValueError(f'{required} is required')
    for name, value in parameters.items():
        field = definition.parameters['properties'][name]
        expected_type = field.get('type')
        if expected_type == 'string' and not isinstance(value, str):
            raise ValueError(f'{name} must be a string')
        if expected_type == 'boolean' and not isinstance(value, bool):
            raise ValueError(f'{name} must be a boolean')
        if expected_type == 'integer' and (isinstance(value, bool) or not isinstance(value, int)):
            raise ValueError(f'{name} must be an integer')
        if isinstance(value, str) and field.get('minLength', 0) > len(value):
            raise ValueError(f'{name} must be a non-empty string')
        if isinstance(value, int) and 'minimum' in field and value < field['minimum']:
            raise ValueError(f'{name} must be at least {field["minimum"]}')
        if 'enum' in field and value not in field['enum']:
            raise ValueError(f'{name} must be one of: {", ".join(field["enum"])}')
    return dict(parameters)


def _interactive_card_request(parameters: dict[str, typing.Any]) -> dict[str, typing.Any]:
    fields = copy.deepcopy(parameters.get('fields') or [])
    actions = copy.deepcopy(parameters.get('actions') or [])
    if not isinstance(fields, list) or not isinstance(actions, list):
        raise ValueError('fields and actions must be arrays')
    if not fields and not actions:
        raise ValueError('An interactive card requires at least one field or action')
    if fields and actions:
        raise ValueError('An interactive card step cannot combine fields and actions')

    title = _require_string(parameters, 'title')
    description = parameters.get('description')
    lines = [title]
    if isinstance(description, str) and description.strip():
        lines.extend(['', description.strip()])
    for field in fields:
        if not isinstance(field, dict):
            raise ValueError('Every interaction field must be an object')
        label = str(field.get('label') or field.get('id') or 'Input')
        options = field.get('options') if isinstance(field.get('options'), list) else []
        option_labels = [str(item.get('label')) for item in options if isinstance(item, dict) and item.get('label')]
        lines.append(f'{label}: {", ".join(option_labels) if option_labels else "input required"}')
    if actions:
        lines.append(
            'Actions: '
            + ', '.join(str(item.get('label')) for item in actions if isinstance(item, dict) and item.get('label'))
        )

    expires_in = parameters.get('expires_in_seconds', 30 * 60)
    if isinstance(expires_in, bool) or not isinstance(expires_in, int) or not 60 <= expires_in <= 86400:
        raise ValueError('expires_in_seconds must be an integer from 60 to 86400')
    return {
        'interaction_id': f'card-{uuid.uuid4().hex}',
        'kind': parameters.get('kind', 'form'),
        'title': title,
        'description': description,
        'fields': fields,
        'actions': actions,
        'expires_at': int(time.time()) + expires_in,
        'fallback_text': '\n'.join(lines),
    }


def resolve_platform_api_call(session, bot_uuid, action, params, context_tool=None):
    """Resolve an adapter call against Host-frozen tool grants and event targets."""
    authorization = session.get('authorization') or {}
    context = authorization.get('platform_context') or {}
    if context_tool is None and (not bot_uuid or bot_uuid != authorization.get('bot_id')):
        raise ValueError('Platform API bot is not authorized for this run')
    if context_tool is not None and context_tool != 'event_reply':
        raise ValueError('Unknown context platform API')
    params = dict(params)
    message = None
    quote_origin = False
    if action == 'send_message':
        message = platform_message.MessageChain.model_validate(params.pop('message'))
        if not message.root:
            raise ValueError('Message must not be empty')
        quote_origin = params.pop('quote_origin', False)
        if not isinstance(quote_origin, bool):
            raise ValueError('quote_origin must be a boolean')
        if quote_origin and context_tool != 'event_reply':
            raise ValueError('quote_origin requires the current event context')
        # Only text is used for tool-schema validation. The original chain is delivered intact.
        params['text'] = ''.join(c.text for c in message.root if isinstance(c, platform_message.Plain)) or '[message]'
    granted = {
        tool['tool_name']
        for tool in authorization.get('resources', {}).get('tools', [])
        if tool.get('source') == 'platform' and (not tool.get('operations') or 'call' in tool['operations'])
    }
    for definition in PLATFORM_TOOL_DEFINITIONS:
        if definition.name not in granted or definition.api != action:
            continue
        if context_tool is not None and definition.name != context_tool:
            continue
        properties = definition.parameters.get('properties') or {}
        tool_params = {key: value for key, value in params.items() if key in properties}
        try:
            normalized = _normalize_platform_params(definition, tool_params)
            bound = _event_params(definition, context, normalized) if definition.scope == 'event' else normalized
        except ValueError:
            continue
        if context_tool is None and bound != params:
            continue
        if context_tool is not None and set(params) - set(properties):
            raise ValueError('Unexpected context API parameters')
        if message is not None and quote_origin:
            target = (context.get('delivery') or {}).get('reply_target') or {}
            if not target.get('message_id'):
                raise ValueError('The current event has no message to quote')
            message = platform_message.MessageChain(
                [
                    platform_message.Quote(
                        id=target['message_id'],
                        group_id=target.get('group_id'),
                        sender_id=(context.get('actor') or {}).get('actor_id'),
                        target_id=target.get('target_id'),
                        origin=platform_message.MessageChain([]),
                    ),
                    *message.root,
                ]
            )
        return definition.name, tool_params, message
    raise ValueError(f'Platform API {action} or its target is not authorized for this run')


def _selected_media(chain):
    """Snapshot immutable fields before a policy can mutate the original chain in place."""
    return [
        (type(part), getattr(part, 'name', None), part.base64)
        for part in chain.root
        if isinstance(part, (platform_message.File, platform_message.Image, platform_message.Voice))
    ]


async def execute_platform_tool(
    ap: typing.Any,
    execution_context: typing.Any,
    session: typing.Mapping[str, typing.Any],
    tool_name: str,
    parameters: dict[str, typing.Any],
    message_chain: platform_message.MessageChain | None = None,
    before_delivery: typing.Callable[[], typing.Awaitable[None]] | None = None,
    *,
    require_delivery: bool = False,
) -> typing.Any:
    definition = PLATFORM_TOOLS_BY_NAME.get(tool_name)
    if definition is None:
        raise ValueError(f'Unknown platform tool: {tool_name}')
    authorization = session.get('authorization', {})
    context = authorization.get('platform_context') or {}
    delivery = context.get('delivery') or {}
    normalized = _normalize_platform_params(definition, parameters)
    if definition.scope == 'event':
        normalized = _event_params(definition, context, normalized)
    # Plugin/RPC actions run outside the ingress context, so bind the owning
    # execution id here: nested adapter observations then join its trace.
    from ...telemetry.execution import record, reset_execution_id, set_execution_id

    execution_id = str(session.get('run_id') or '').strip()
    execution_token = set_execution_id(execution_id)
    try:
        # This flag is frozen by the Host from the synthetic debug envelope, not tool arguments.
        mock = (
            delivery.get('surface') == 'webui'
            and (delivery.get('platform_capabilities') or {}).get('debug_mock') is True
        )
        if mock:
            outcome = 'unknown'
            error_detail = ''
            try:
                if before_delivery is not None:
                    await before_delivery()
                result = _execute_mock_platform_tool(definition, context, normalized)
                if message_chain is not None:
                    result['parameters']['message'] = message_chain.model_dump(mode='json')
                outcome = 'success'
            except Exception as exc:
                outcome = 'failed'
                error_detail = str(exc)
                raise
            finally:
                record(
                    ap,
                    execution_context,
                    family='platform_api',
                    operation=definition.api,
                    mode=authorization.get('processor_type', 'none'),
                    synthetic=True,
                    outcome=outcome,
                    error=error_detail,
                    execution_id=execution_id or None,
                )
            return result
        bot_id = authorization.get('bot_id')
        if not bot_id:
            raise ValueError('This run is not associated with a platform bot')
        if definition.api == REMINDER_API:
            return await ap.application_api.execute_for_run(session, REMINDER_OPERATIONS[definition.name], normalized)
        bot = await ap.platform_mgr.get_bot_by_uuid(execution_context, bot_id)
        if bot is None:
            raise ValueError(f'Bot {bot_id} is not running')
        supported_apis = set(bot.adapter.get_supported_apis() or [])
        reply_via_source = (
            definition.name == 'event_reply'
            and 'send_message' not in supported_apis
            and {'reply_message', 'get_message'} <= supported_apis
            and (delivery.get('reply_target') or {}).get('message_id')
        )
        if (
            definition.api not in supported_apis
            and not reply_via_source
            and not (definition.name == PRESENT_INTERACTIVE_CARD_TOOL and 'send_message' in supported_apis)
        ):
            raise ValueError(f'Platform API {definition.api} is no longer supported by bot {bot_id}')
        if definition.name == PRESENT_INTERACTIVE_CARD_TOOL:
            manager = getattr(getattr(ap, 'agent_run_orchestrator', None), 'interaction_manager', None)
            if manager is None:
                raise ValueError('Interactive card delivery is unavailable')
            return await manager.request_interaction(
                request_payload=_interactive_card_request(normalized),
                session=session,
                adapter=bot.adapter,
                timeout=normalized.get('expires_in_seconds', 600),
                on_unsupported='degrade',
                responders=normalized.get('responders', 'actor'),
            )

        # Bot lookup, source-message lookup and reply policy may all suspend.
        # Check file delivery after those awaits, at the adapter handoff.
        async def deliver(method, *args, **kwargs):
            if before_delivery is not None:
                await before_delivery()
            return await method(*args, **kwargs)

        api_func = getattr(bot.adapter, definition.api, None)
        if before_delivery is not None and callable(api_func):
            api_func = partial(deliver, api_func)
        if reply_via_source:

            async def api_func(target_type, target_id, message):
                source = await bot.adapter.get_message(
                    chat_type=target_type,
                    chat_id=target_id,
                    message_id=delivery['reply_target']['message_id'],
                )
                return await deliver(bot.adapter.reply_message, source, message)

        # Some platforms require a one-time event credential instead of an
        # ordinary conversation send. Only pass the Host-frozen event context.
        event_reply_handler = getattr(bot.adapter, 'reply_to_event', None)
        if definition.name == 'event_reply' and callable(event_reply_handler):

            async def api_func(target_type, target_id, message):
                return await deliver(
                    event_reply_handler, context=context, target_type=target_type, target_id=target_id, message=message
                )

        reply_streams = session.get('reply_streams')
        if (
            definition.name == 'event_reply'
            and message_chain is not None
            and reply_streams is not None
            and reply_streams.adapter is bot.adapter
            and reply_streams.policy_query is not None
        ):

            async def api_func(target_type, target_id, message):
                selected = _selected_media(message) if require_delivery else None
                chain = await reply_streams.prepare_reply(message)
                if require_delivery and (chain is None or not selected or _selected_media(chain) != selected):
                    raise PermissionError('File reply suppressed or changed by message policy')
                if chain is None:
                    return None
                return await deliver(
                    bot.adapter.reply_message,
                    message_source=reply_streams.source,
                    message=chain,
                    quote_origin=reply_streams.policy_query._message_policy.quote_origin,
                )

        if (
            definition.name == 'event_reply'
            and message_chain is None
            and reply_streams is not None
            and getattr(reply_streams, 'adapter', None) is bot.adapter
        ):
            from uuid import uuid4

            from .reply_stream import ReplyStreamRequest

            async def api_func(target_type, target_id, message):
                text = ''.join(part.text for part in message if isinstance(part, platform_message.Plain))
                return await reply_streams.apply(
                    ReplyStreamRequest(
                        stream_id=uuid4(),
                        operation='finish',
                        text=text,
                    )
                )

        if not callable(api_func):
            raise ValueError(f'Platform API {definition.api} is declared but not implemented')
        if definition.api == 'send_message':
            normalized = {
                'target_type': _require_string(normalized, 'target_type'),
                'target_id': _require_string(normalized, 'target_id'),
                'message': message_chain
                if message_chain is not None
                else platform_message.MessageChain([platform_message.Plain(text=_require_string(normalized, 'text'))]),
            }
        from ...telemetry.platform import processing_mode

        token = processing_mode.set(authorization.get('processor_type', 'none'))
        delivery_error = None
        try:
            return await api_func(**normalized)
        except Exception as exc:
            delivery_error = str(exc)
            raise
        finally:
            processing_mode.reset(token)
            if definition.api == 'send_message' and getattr(ap, 'monitoring_service', None) is not None:
                try:
                    import json

                    chain = normalized.get('message')
                    content = chain.model_dump(mode='json') if hasattr(chain, 'model_dump') else str(chain or '')
                    await ap.monitoring_service.record_message(
                        execution_context,
                        bot_id=bot_id,
                        bot_name=str(getattr(getattr(bot, 'bot_entity', None), 'name', bot_id)),
                        pipeline_id=str(authorization.get('processor_id') or ''),
                        pipeline_name=str(authorization.get('processor_id') or authorization.get('runner_id') or ''),
                        message_content=content
                        if isinstance(content, (list, dict))
                        else json.dumps(content, ensure_ascii=False),
                        session_id=str(authorization.get('conversation_id') or ''),
                        role='assistant',
                        status='error' if delivery_error else 'success',
                        level='error' if delivery_error else 'info',
                        run_id=execution_id,
                        parent_message_id=execution_id,
                        variables=json.dumps(
                            {
                                'delivery_error': delivery_error,
                                'target_type': normalized.get('target_type'),
                                'target_id': normalized.get('target_id'),
                            }
                        ),
                    )
                except Exception as exc:
                    ap.logger.warning(f'Failed to record platform delivery: {exc}')
    finally:
        reset_execution_id(execution_token)


def _execute_mock_platform_tool(
    definition: PlatformToolDefinition, context: dict[str, typing.Any], parameters: dict[str, typing.Any]
) -> dict[str, typing.Any]:
    """Simulate the adapter boundary while preserving real model calls and validated targets."""
    data = context.get('data') or {}
    actor = context.get('actor') or {}
    options = ((context.get('delivery') or {}).get('platform_capabilities') or {}).get('mock_options') or {}
    result: typing.Any = None
    user_id = parameters.get('user_id') or actor.get('actor_id') or 'debug-user'
    user = platform_entities.User(
        id=user_id,
        nickname=(actor.get('actor_name') or 'Debug User')
        if user_id == actor.get('actor_id')
        else f'Mock user {user_id}',
    )
    group_id = parameters.get('group_id') or data.get('group_id') or 'debug-group'
    group = platform_entities.UserGroup(id=group_id, name=data.get('group_name') or 'Mock group')
    member = platform_entities.UserGroupMember(user=user, group_id=group_id)
    if definition.api == 'send_message':
        for field in ('target_type', 'target_id', 'text'):
            _require_string(parameters, field)
        result = {'message_id': 'mock-message'}
    elif definition.api == 'get_user_info':
        result = user.model_dump(mode='json')
    elif definition.api == 'get_group_member_info':
        result = member.model_dump(mode='json')
    elif definition.api == 'get_group_info':
        result = group.model_dump(mode='json')
    elif definition.api == 'get_group_list':
        result = [group.model_dump(mode='json')]
    elif definition.api == 'get_group_member_list':
        result = [member.model_dump(mode='json')]
    elif definition.api == 'get_friend_list':
        result = [user.model_dump(mode='json')]
    elif definition.api == 'get_message':
        result = platform_events.MessageReceivedEvent(
            message_id=parameters['message_id'],
            chat_id=parameters['chat_id'],
            chat_type='group' if parameters['chat_type'] == 'group' else 'private',
            sender=user,
            message_chain=platform_message.MessageChain(
                [platform_message.Plain(text=str(data.get('text') or 'Mock message'))]
            ),
        ).model_dump(mode='json')
    error = options.get('errors', {}).get(definition.name)
    if definition.name in options.get('results', {}):
        result = copy.deepcopy(options['results'][definition.name])
    return {
        'ok': error is None,
        'mock': True,
        'delivery': 'simulated',
        'tool': definition.name,
        'api': definition.api,
        'parameters': parameters,
        'result': None if error else result,
        **({'error': error} if error else {}),
        'notice': 'Simulated platform operation. No real platform API was called.',
    }


__all__ = [
    'PLATFORM_TOOL_DEFINITIONS',
    'PRESENT_INTERACTIVE_CARD_TOOL',
    'build_platform_tool_resources',
    'execute_platform_tool',
    'freeze_platform_context',
    'platform_tool_catalog',
    'resolve_agent_platform_tool_names',
    'resolve_pipeline_platform_tool_names',
]
