from __future__ import annotations

from .proactive import proactive_info
from . import event_waiting
from ..cloud.plan_policy import require_workspace_platform

from ..i18n import language_scope, t
from ..command.permissions import builtin_settings, command_allowed, commands_bypass_group_rules
from ..command.catalog import DESCRIPTIONS
from ..telemetry.message_policy import observe
from ..i18n.workspace import get_workspace_language

import asyncio
import contextlib
import contextvars
import dataclasses
import functools
import hashlib
import json
import logging
import random
import re
import time
import traceback
import typing
import uuid
from concurrent.futures import ThreadPoolExecutor

import sqlalchemy

from ..core import app, entities as core_entities, taskmgr

from ..discover import engine

from ..entity.persistence import bot as persistence_bot
from ..entity.errors import platform as platform_errors
from ..persistence.replica_coordination import (
    LEASE_KIND_SESSION_TURN,
    LEASE_KIND_STATEFUL_BOT,
    build_session_lease_key,
)
from ..agent.runner.config_resolver import RunnerConfigResolver
from ..command import runner_sessions
from ..agent.runner.host_models import (
    AgentBinding,
    AgentEventEnvelope,
    BindingScope,
    DeliveryPolicy,
    StatePolicy,
)
from ..agent.runner.resource_policy import ResourcePolicyProjector
from ..agent.runner.platform_tools import resolve_agent_platform_tool_names
from ..agent.runner import input_media
from ..agent.runner.interaction_store import ORPHANED_REASON, InteractionAlreadySubmittedError, InteractionExpiredError
from langbot_plugin.api.entities.builtin.runner.interaction import InteractionHandle
from ..entity.persistence import workspace as persistence_workspace

from ..api.http.context import ExecutionContext, PrincipalContext, PrincipalType, RequestContext
from ..api.http.authz import WorkspaceRequiredError
from ..api.http.service.bot_errors import bot_error_message
from ..workspace.errors import WorkspaceInvariantError

from .logger import EventLogger
from .ingress_dedup import InboundDeliveries, InboundDelivery, delivery_key
from ..plugin.message_received import message_received_event
from ..message_policy import schema as policy_schema
from ..utils import constants, importutil
from .adapter_names import canonical_adapter_name
from .command_registration import PlatformCommandEvent, PlatformCommandRegistrar

import langbot_plugin.api.entities.builtin.provider.session as provider_session
import langbot_plugin.api.entities.events as plugin_events
import langbot_plugin.api.entities.builtin.platform.events as platform_events
import langbot_plugin.api.entities.builtin.platform.entities as platform_entities
import langbot_plugin.api.entities.builtin.platform.message as platform_message
import langbot_plugin.api.definition.abstract.platform.adapter as abstract_platform_adapter
from langbot_plugin.api.entities.builtin.runner.event import (
    ActorContext,
    SubjectContext,
    RawEventRef,
)
from langbot_plugin.api.entities.builtin.runner.input import AgentInput
from langbot_plugin.api.entities.builtin.runner.delivery import DeliveryContext


# Route filter operators, as evaluated by ``RuntimeBot._match_event_filter``.
ROUTE_FILTER_OPERATORS = ('eq', 'neq', 'contains', 'not_contains', 'starts_with', 'regex')
# Fields ``RuntimeBot._augment_event_data`` adds for route filters, keyed to the
# event field they are computed from.
ROUTE_VIRTUAL_FIELDS = {
    'message_text': 'message_chain',
    'message_element_types': 'message_chain',
    'is_at_bot': 'message_chain',
    'chat_type': 'group',
}


def _interrupted_request(request: dict, locale: str) -> dict:
    """Keep a question readable after the original waiter is gone, without replaying its answer."""
    title = request['title']
    fields = request.get('fields') or []
    if (
        request.get('kind') == 'form'
        and not request.get('actions')
        and len(fields) == 1
        and fields[0]['type'] in ('text', 'textarea')
    ):
        question = fields[0]['label']
        if question != title:
            title += f'\n{question}'
        hint = t(
            'Check what already ran. Send your task, this question and your answer in a new message.', locale=locale
        )
    else:
        hint = t('No answer was applied. Check what already ran and ask for a new prompt.', locale=locale)
    return {**request, 'title': f'{title}\n\n{hint}'}


def _eba_event_models() -> dict[str, type]:
    """Standard event type -> SDK event model, for every loaded EBA event.

    Not cached: adapter-specific events register when their adapter module loads.
    """
    models: dict[str, type] = {}
    pending = list(platform_events.EBAEvent.__subclasses__())
    while pending:
        model = pending.pop()
        pending.extend(model.__subclasses__())
        field = model.model_fields.get('type')
        default = getattr(field, 'default', None)
        if isinstance(default, str) and default:
            models.setdefault(default, model)
    return models


# Set while a command admitted without the group respond rules is handled, so
# every route trace it records says why a group message was answered without @.
_GROUP_RULES_BYPASSED_BY_COMMAND: contextvars.ContextVar[bool] = contextvars.ContextVar(
    'group_rules_bypassed_by_command', default=False
)


class RuntimeBot:
    """运行时机器人"""

    ap: app.Application

    bot_entity: persistence_bot.Bot

    enable: bool

    adapter: abstract_platform_adapter.AbstractMessagePlatformAdapter

    task_wrapper: taskmgr.TaskWrapper | None

    task_context: taskmgr.TaskContext

    logger: EventLogger

    execution_context: ExecutionContext

    workspace_uuid: str

    placement_generation: int

    def __init__(
        self,
        ap: app.Application,
        bot_entity: persistence_bot.Bot,
        adapter: abstract_platform_adapter.AbstractMessagePlatformAdapter,
        logger: EventLogger,
        execution_context: ExecutionContext,
    ):
        if not isinstance(execution_context, ExecutionContext):
            raise WorkspaceRequiredError('RuntimeBot requires an ExecutionContext')
        self._ingress_dedup_lock = asyncio.Lock()
        if not execution_context.instance_uuid.strip() or not execution_context.workspace_uuid.strip():
            raise WorkspaceRequiredError('RuntimeBot requires an instance and Workspace')
        if execution_context.placement_generation <= 0:
            raise WorkspaceRequiredError('RuntimeBot requires a positive placement generation')
        entity_workspace_uuid = getattr(bot_entity, 'workspace_uuid', None)
        if entity_workspace_uuid != execution_context.workspace_uuid:
            raise WorkspaceRequiredError('RuntimeBot entity Workspace does not match its ExecutionContext')
        if execution_context.bot_uuid not in (None, bot_entity.uuid):
            raise WorkspaceRequiredError('RuntimeBot bot UUID does not match its ExecutionContext')

        self.ap = ap
        self.bot_entity = bot_entity
        self.execution_context = dataclasses.replace(execution_context, bot_uuid=bot_entity.uuid)
        self.workspace_uuid = self.execution_context.workspace_uuid
        self.placement_generation = self.execution_context.placement_generation
        self.enable = bot_entity.enable
        self.adapter = adapter
        self.task_wrapper = None
        self.adapter_status = None
        self.last_adapter_error = None
        self.task_context = taskmgr.TaskContext()
        self.logger = logger
        self._shutdown_lock = asyncio.Lock()
        self._shutdown_started = False
        self._shutdown_complete = False
        self._waiting_events: set[asyncio.Task] = set()
        self._platform_command_sync_lock = asyncio.Lock()

    async def assert_execution_active(self) -> None:
        """Fail closed when this long-lived adapter belongs to a stale placement."""

        await require_workspace_platform(self.ap, self.workspace_uuid, self.bot_entity.adapter)
        await self.ap.workspace_service.get_execution_binding(
            self.workspace_uuid,
            expected_generation=self.placement_generation,
        )

    PIPELINE_DISCARD = '__discard__'
    PIPELINE_DISCARD_DISPLAY_NAME = 'Discarded'
    EVENT_DATA_MAX_STRING_BYTES = 512

    @staticmethod
    def _eba_event_to_plugin_event(event: platform_events.EBAEvent) -> plugin_events.BaseEventModel | None:
        """Map a platform EBA event to a plugin EventListener event model."""
        event_mapping: list[tuple[type[platform_events.EBAEvent], type[plugin_events.BaseEventModel]]] = [
            (platform_events.MessageReceivedEvent, plugin_events.MessageReceived),
            (platform_events.MessageEditedEvent, plugin_events.MessageEdited),
            (platform_events.MessageDeletedEvent, plugin_events.MessageDeleted),
            (platform_events.MessageReactionEvent, plugin_events.MessageReactionReceived),
            (platform_events.FeedbackReceivedEvent, plugin_events.FeedbackReceived),
            (platform_events.MemberJoinedEvent, plugin_events.GroupMemberJoined),
            (platform_events.MemberLeftEvent, plugin_events.GroupMemberLeft),
            (platform_events.MemberBannedEvent, plugin_events.GroupMemberBanned),
            (platform_events.BotInvitedToGroupEvent, plugin_events.BotInvitedToGroup),
            (platform_events.BotRemovedFromGroupEvent, plugin_events.BotRemovedFromGroup),
            (platform_events.BotMutedEvent, plugin_events.BotMuted),
            (platform_events.BotUnmutedEvent, plugin_events.BotUnmuted),
            (platform_events.PlatformSpecificEvent, plugin_events.PlatformSpecificEventReceived),
        ]

        for platform_event_type, plugin_event_type in event_mapping:
            if isinstance(event, platform_event_type):
                return plugin_event_type.from_platform_event(event)

        return None

    @staticmethod
    def _match_event_pattern(event_type: str, pattern: str) -> bool:
        if not event_type or not pattern:
            return False
        if pattern == '*':
            return True
        if pattern.endswith('.*'):
            return event_type.startswith(f'{pattern[:-2]}.')
        return event_type == pattern

    @classmethod
    def _is_message_event_type(cls, event_type: str) -> bool:
        return event_type == 'message.received'

    @classmethod
    def _agent_supports_event_type(
        cls,
        supported_patterns: list[str] | None,
        event_type: str,
    ) -> bool:
        patterns = supported_patterns if isinstance(supported_patterns, list) else ['*']
        return any(cls._match_event_pattern(event_type, pattern) for pattern in patterns)

    @staticmethod
    def _get_nested_value(data: dict[str, typing.Any], path: str) -> typing.Any:
        current: typing.Any = data
        for key in path.split('.'):
            if isinstance(current, dict):
                current = current.get(key)
            else:
                current = getattr(current, key, None)
            if current is None:
                return None
        return current

    @classmethod
    def _match_event_filter(
        cls,
        event_data: dict[str, typing.Any],
        event_filter: dict[str, typing.Any],
    ) -> bool:
        field = str(event_filter.get('field') or event_filter.get('path') or '').strip()
        if not field:
            return True

        operator = str(event_filter.get('operator') or 'eq')
        expected = event_filter.get('value')
        actual = cls._get_nested_value(event_data, field)

        if operator == 'eq':
            return actual == expected
        if operator == 'neq':
            return actual != expected
        if operator == 'contains':
            if isinstance(actual, (list, tuple, set)):
                return expected in actual
            return str(expected) in str(actual or '')
        if operator == 'not_contains':
            if isinstance(actual, (list, tuple, set)):
                return expected not in actual
            return str(expected) not in str(actual or '')
        if operator == 'starts_with':
            return str(actual or '').startswith(str(expected))
        if operator == 'regex':
            try:
                return bool(re.search(str(expected), str(actual or '')))
            except re.error:
                return False
        return False

    @classmethod
    def _augment_event_data(
        cls,
        event_data: dict[str, typing.Any],
        bot_account_id: str | None = None,
    ) -> dict[str, typing.Any]:
        """Inject virtual computed fields to simplify common filter patterns."""
        message_chain = event_data.get('message_chain')
        if isinstance(message_chain, list):
            text_parts = [
                comp.get('text', '') for comp in message_chain if isinstance(comp, dict) and comp.get('type') == 'Plain'
            ]
            event_data['message_text'] = ''.join(text_parts)
            event_data['message_element_types'] = [
                comp.get('type', '') for comp in message_chain if isinstance(comp, dict)
            ]
            if bot_account_id:
                event_data['is_at_bot'] = any(
                    isinstance(comp, dict)
                    and comp.get('type') == 'At'
                    and str(comp.get('target', '')) == str(bot_account_id)
                    for comp in message_chain
                )
        if 'group' in event_data:
            event_data['chat_type'] = 'group' if event_data.get('group') is not None else 'person'
        return event_data

    @classmethod
    def route_filter_fields(cls, event_pattern: str) -> list[str] | None:
        """Top-level fields a route filter can test for events matching ``event_pattern``.

        The single source of truth for route filter fields: the SDK event model
        fields plus the virtual fields added by ``_augment_event_data``. A pattern
        such as ``*`` or ``group.*`` gets the union of the events it matches.
        None means no standard event matches, so nothing can be checked.
        """
        fields: set[str] = set()
        matched = False
        for event_type, model in _eba_event_models().items():
            if not cls._match_event_pattern(event_type, str(event_pattern or '')):
                continue
            matched = True
            own = set(model.model_fields) - {'source_platform_object'}
            fields |= own
            fields |= {name for name, source in ROUTE_VIRTUAL_FIELDS.items() if source in own}
        return sorted(fields) if matched else None

    @classmethod
    def unknown_filter_fields(cls, binding: dict[str, typing.Any], event_type: str | None = None) -> list[str]:
        """Filter fields of ``binding`` that no matching event has; dotted paths are checked by their first part."""
        available = cls.route_filter_fields(event_type or binding.get('event_pattern') or '')
        filters = binding.get('filters')
        if available is None or not isinstance(filters, list):
            return []
        unknown: list[str] = []
        for event_filter in filters:
            if not isinstance(event_filter, dict):
                continue
            field = str(event_filter.get('field') or event_filter.get('path') or '').strip()
            head = field.split('.', 1)[0]
            if head and head not in available and head not in unknown:
                unknown.append(head)
        return unknown

    @classmethod
    def describe_unknown_filter_fields(cls, unknown: list[str], event_pattern: str) -> str:
        available = cls.route_filter_fields(event_pattern) or []
        return (
            f'Unknown route filter field(s) {", ".join(unknown)} for {event_pattern}. '
            f'Available fields: {", ".join(available)}'
        )

    @classmethod
    def _match_event_filters(
        cls,
        event: platform_events.EBAEvent,
        filters: typing.Any,
        bot_account_id: str | None = None,
    ) -> bool:
        if not filters:
            return True
        if not isinstance(filters, list):
            return False

        event_data = cls._augment_event_data(cls._safe_model_dump(event), bot_account_id=bot_account_id)
        return all(
            cls._match_event_filter(event_data, event_filter)
            for event_filter in filters
            if isinstance(event_filter, dict)
        )

    @staticmethod
    def _get_event_bindings_from_value(raw_bindings: typing.Any) -> list[dict[str, typing.Any]]:
        raw_bindings = raw_bindings or []
        if isinstance(raw_bindings, str):
            try:
                raw_bindings = json.loads(raw_bindings)
            except json.JSONDecodeError:
                raw_bindings = []
        if not isinstance(raw_bindings, list):
            return []
        return [binding for binding in raw_bindings if isinstance(binding, dict)]

    def _get_event_bindings(self) -> list[dict[str, typing.Any]]:
        return self._get_event_bindings_from_value(self.bot_entity.event_bindings)

    @classmethod
    def _evaluate_eba_event_bindings(
        cls,
        bindings: list[dict[str, typing.Any]],
        event: platform_events.EBAEvent,
        event_type: str,
        bot_account_id: str | None = None,
        *,
        strict_fields: bool = False,
    ) -> tuple[dict[str, typing.Any] | None, list[dict[str, typing.Any]]]:
        """Evaluate Bot event bindings with the same precedence used at runtime.

        ``strict_fields`` (route previews) fails a binding whose filters name a
        field the event cannot have, instead of evaluating it against a missing value.
        """
        matched: list[tuple[int, int, dict[str, typing.Any], dict[str, typing.Any]]] = []
        diagnostic_steps: list[dict[str, typing.Any]] = []

        for index, binding in enumerate(bindings):
            if binding.get('target_type') == 'event_processor':
                continue
            event_pattern = str(binding.get('event_pattern') or '')
            priority = int(binding.get('priority') or 0)
            order = int(binding.get('order', index))
            step = {
                'step': 'evaluate_binding',
                'binding_id': binding.get('id'),
                'event_pattern': event_pattern,
                'target_type': binding.get('target_type'),
                'target_uuid': binding.get('target_uuid') or '',
                'enabled': binding.get('enabled', True),
                'priority': priority,
                'order': order,
                'matched': False,
                'failure_code': None,
                'reason': '',
            }

            if not binding.get('enabled', True):
                step['failure_code'] = 'binding_disabled'
                step['reason'] = 'Binding is disabled'
                diagnostic_steps.append(step)
                continue

            if not cls._match_event_pattern(event_type, event_pattern):
                step['failure_code'] = 'event_pattern_mismatch'
                step['reason'] = 'Event type does not match binding event_pattern'
                diagnostic_steps.append(step)
                continue
            if binding.get('target_type') == 'pipeline' and not cls._is_message_event_type(event_type):
                step['failure_code'] = 'processor_incompatible'
                step['reason'] = 'Pipeline targets only support message.received'
                diagnostic_steps.append(step)
                continue

            unknown = cls.unknown_filter_fields(binding, event_type) if strict_fields else []
            if unknown:
                step['failure_code'] = 'unknown_filter_field'
                step['reason'] = cls.describe_unknown_filter_fields(unknown, event_type)
                step['unknown_fields'] = unknown
                diagnostic_steps.append(step)
                continue

            if not cls._match_event_filters(event, binding.get('filters'), bot_account_id=bot_account_id):
                step['failure_code'] = 'filters_mismatch'
                step['reason'] = 'Event data does not satisfy binding filters'
                diagnostic_steps.append(step)
                continue

            step['matched'] = True
            step['reason'] = 'Binding matched event pattern and filters'
            diagnostic_steps.append(step)
            matched.append((priority, -order, binding, step))

        if not matched:
            return None, diagnostic_steps

        matched.sort(key=lambda item: (item[0], item[1]), reverse=True)
        selected_binding = matched[0][2]
        selected_step = matched[0][3]
        selected_step['selected'] = True
        selected_step['reason'] = 'Selected by priority and order'
        for _, _, _, step in matched[1:]:
            step['selected'] = False
            step['failure_code'] = 'lower_priority'
            step['reason'] = 'Another matching binding has higher priority or earlier order'
        return selected_binding, diagnostic_steps

    def _resolve_eba_event_binding(
        self,
        event: platform_events.EBAEvent,
        event_type: str,
    ) -> dict[str, typing.Any] | None:
        """Resolve the highest priority Bot event binding for a platform event."""
        bot_account_id = getattr(getattr(self, 'adapter', None), 'bot_account_id', None) or None
        selected, _ = self._evaluate_eba_event_bindings(
            self._get_event_bindings(), event, event_type, bot_account_id=bot_account_id
        )
        return selected

    def diagnose_eba_event_binding(
        self,
        event: platform_events.EBAEvent,
        event_type: str,
    ) -> tuple[dict[str, typing.Any] | None, list[dict[str, typing.Any]]]:
        """Return the selected event binding plus per-binding diagnostic steps."""
        bot_account_id = getattr(getattr(self, 'adapter', None), 'bot_account_id', None) or None
        return self._evaluate_eba_event_bindings(
            self._get_event_bindings(), event, event_type, bot_account_id=bot_account_id
        )

    @staticmethod
    def _route_ref(
        binding: dict | None,
        target_type: str | None = None,
        target_uuid: str | None = None,
    ) -> str:
        """Code-defined route identity for telemetry; never a user-facing name."""
        binding = binding or {}
        kind = str(target_type or binding.get('target_type') or '').strip()
        target = str(target_uuid or binding.get('target_uuid') or '').strip()
        if kind == 'plugin_command':
            return 'plugin_command'
        if kind == 'builtin_command' and target in DESCRIPTIONS:
            return f'builtin:{target}'
        if not kind or not target:
            return ''
        return f'{kind}:{target}'[:160]

    async def _record_event_route_trace(
        self,
        *,
        event_type: str,
        status: str,
        text: str,
        level: str = 'info',
        binding: dict[str, typing.Any] | None = None,
        target_type: str | None = None,
        target_uuid: str | None = None,
        failure_code: str | None = None,
        reason: str | None = None,
        run_id: str | None = None,
        node: str | None = None,
        error: str = '',
        details: dict | None = None,
    ) -> dict[str, typing.Any]:
        """Record structured event routing state while preserving the human log.

        ``node`` is the routing step opened by the caller *before* it delivered
        the event, so the Pipeline or Agent it delivered to nests under it and
        the step's interval covers the delivery. Without it the step is opened
        here.
        """
        binding = binding or {}
        metadata = {
            'kind': 'event_route_trace',
            'event_type': event_type,
            'status': status,
            'binding_id': binding.get('id'),
            'event_pattern': binding.get('event_pattern'),
            'target_type': target_type or binding.get('target_type'),
            'target_uuid': target_uuid or binding.get('target_uuid') or '',
            'failure_code': failure_code,
            'reason': reason or text,
            'run_id': run_id,
            **(details or {}),
        }
        if _GROUP_RULES_BYPASSED_BY_COMMAND.get():
            metadata.setdefault('group_rules', 'bypassed_by_command')
        if metadata.get('policy_item'):
            observe(
                self.ap,
                self.execution_context,
                'policy.drop',
                item=metadata['policy_item'],
                layer=metadata['policy_layer'],
            )
        if metadata.get('hook'):
            observe(self.ap, self.execution_context, 'hook.intercept', event=metadata['hook'])
        if (
            metadata.get('policy_item')
            or metadata.get('hook')
            or metadata['target_type'] in {'builtin_command', 'plugin_command'}
        ):
            from langbot_plugin.utils.log import trace_id
            import logging

            metadata['trace'] = trace_id.get()
            logging.getLogger(__name__).info(
                '%s %s: %s',
                metadata['target_type'],
                status,
                text if metadata.get('policy_item') else metadata['target_uuid'],
            )
        log_method = getattr(self.logger, level, self.logger.info)
        await log_method(text, metadata=metadata)
        if status in {'delivered', 'failed'}:
            from ..telemetry import trace as trace_mod
            from ..telemetry.execution import record

            state = trace_mod.current()
            detail = ''
            if status == 'failed':
                detail = error or ': '.join(part for part in (failure_code or 'route_failed', reason or '') if part)
            if status == 'failed' and state is not None and state.reportable and not trace_mod.reporting_suppressed():
                # The root event can finish successfully after a delivery failed.
                # Preserve that failure for closure reporting in failures mode.
                state.mark_failure(detail)

            def _record_route(route_node: str) -> None:
                record(
                    getattr(self, 'ap', None),
                    getattr(self, 'execution_context', None),
                    family='event_route',
                    operation=event_type,
                    adapter=type(getattr(self, 'adapter', None)).__name__,
                    mode=target_type if target_type in {'pipeline', 'agent', 'event_processor', 'workflow'} else 'none',
                    outcome={'delivered': 'success', 'failed': 'failed'}.get(status, 'skipped'),
                    error=detail,
                    node=route_node,
                )

            with trace_mod.scope(route_ref=self._route_ref(binding, target_type, target_uuid)):
                if node is not None:
                    _record_route(node)
                else:
                    # The routing decision is its own workflow step.
                    with trace_mod.stage_scope() as opened:
                        _record_route(opened)
        return metadata

    def get_pipeline_target_for_event_type(self, event_type: str = 'message.received') -> str | None:
        """Return the first Pipeline target configured for an event type."""
        if not self._is_message_event_type(event_type):
            return None
        matched: list[tuple[int, int, str]] = []
        for index, binding in enumerate(self._get_event_bindings()):
            if not binding.get('enabled', True):
                continue
            if binding.get('target_type') != 'pipeline':
                continue
            target_uuid = str(binding.get('target_uuid') or '')
            if not target_uuid:
                continue
            if not self._match_event_pattern(event_type, str(binding.get('event_pattern') or '')):
                continue
            priority = int(binding.get('priority') or 0)
            order = int(binding.get('order', index))
            matched.append((priority, -order, target_uuid))

        if not matched:
            return None

        matched.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return matched[0][2]

    @staticmethod
    def _safe_model_dump(model: typing.Any) -> dict[str, typing.Any]:
        if model is None:
            return {}
        if hasattr(model, 'model_dump'):
            try:
                # Native adapter objects are for replying, not event logging.
                # Exclude them before JSON serialization, since some (OAEvent,
                # for example) cannot be serialized by Pydantic.
                return model.model_dump(mode='json', exclude={'source_platform_object'})
            except TypeError:
                try:
                    return model.model_dump(exclude={'source_platform_object'})
                except Exception:
                    return {}
            except Exception:
                return {}
        if isinstance(model, dict):
            return model
        return {}

    @classmethod
    def _compact_event_data(cls, event: platform_events.EBAEvent) -> dict[str, typing.Any]:
        raw_event_data = cls._safe_model_dump(event)
        compact: dict[str, typing.Any] = {}
        for key, value in raw_event_data.items():
            if key == 'source_platform_object' or key.startswith('_'):
                continue
            if value is None or isinstance(value, (bool, int, float)):
                compact[key] = value
                continue
            if isinstance(value, str):
                if len(value.encode('utf-8')) <= cls.EVENT_DATA_MAX_STRING_BYTES:
                    compact[key] = value
                continue
            if isinstance(value, (list, dict)):
                try:
                    encoded = json.dumps(value, ensure_ascii=False)
                except (TypeError, ValueError):
                    continue
                if len(encoded.encode('utf-8')) <= cls.EVENT_DATA_MAX_STRING_BYTES:
                    compact[key] = value
        return compact

    async def _record_adapter_event(
        self,
        event: platform_events.EBAEvent,
        adapter: abstract_platform_adapter.AbstractMessagePlatformAdapter,
    ) -> dict[str, typing.Any]:
        """Record a normalized adapter event for the platform debugging surface."""
        event_type = getattr(event, 'type', None) or event.__class__.__name__
        metadata = {
            'kind': 'adapter_event_received',
            'event_type': event_type,
            'event_data': self._compact_event_data(event),
            'adapter': getattr(self.bot_entity, 'adapter', None) or adapter.__class__.__name__,
            'bot_uuid': self.bot_entity.uuid,
        }
        await self.logger.debug(
            f'Platform adapter received {event_type}',
            metadata=metadata,
        )
        return metadata

    @staticmethod
    def _get_entity_id(entity: typing.Any) -> str | None:
        entity_id = getattr(entity, 'id', None)
        if entity_id is None and isinstance(entity, dict):
            entity_id = entity.get('id')
        if entity_id is None or entity_id == '':
            return None
        return str(entity_id)

    @staticmethod
    def _get_entity_name(entity: typing.Any) -> str | None:
        if entity is None:
            return None
        if hasattr(entity, 'get_name'):
            try:
                name = entity.get_name()
                if name:
                    return str(name)
            except Exception:
                pass
        for attr in ('nickname', 'member_name', 'name', 'display_name'):
            value = getattr(entity, attr, None)
            if value:
                return str(value)
        if isinstance(entity, dict):
            for attr in ('nickname', 'member_name', 'name', 'display_name'):
                value = entity.get(attr)
                if value:
                    return str(value)
        return None

    @classmethod
    def _infer_actor_context(cls, event: platform_events.EBAEvent) -> ActorContext | None:
        actor = getattr(event, 'sender', None) or getattr(event, 'member', None) or getattr(event, 'user', None)
        actor_id = cls._get_entity_id(actor)
        actor_name = cls._get_entity_name(actor)

        if actor_id is None:
            user_id = getattr(event, 'user_id', None)
            if user_id:
                actor_id = str(user_id)

        if actor_id is None:
            return None

        return ActorContext(
            actor_type='user',
            actor_id=actor_id,
            actor_name=actor_name,
            metadata={},
        )

    @classmethod
    def _infer_subject_context(cls, event: platform_events.EBAEvent) -> SubjectContext:
        group = getattr(event, 'group', None)
        if group is not None:
            group_id = cls._get_entity_id(group)
            return SubjectContext(
                subject_type='group',
                subject_id=group_id,
                data={'group_name': cls._get_entity_name(group)},
            )

        feedback_id = getattr(event, 'feedback_id', None)
        if feedback_id:
            return SubjectContext(
                subject_type='feedback',
                subject_id=str(feedback_id),
                data={'message_id': getattr(event, 'message_id', None)},
            )

        message_id = getattr(event, 'message_id', None)
        if message_id:
            return SubjectContext(
                subject_type='message',
                subject_id=str(message_id),
                data={},
            )

        action = getattr(event, 'action', None)
        if action:
            return SubjectContext(
                subject_type='platform_action',
                subject_id=str(action),
                data={},
            )

        return SubjectContext(
            subject_type='event',
            subject_id=getattr(event, 'type', None),
            data={},
        )

    @staticmethod
    def _session_to_reply_target(session_id: str | None) -> tuple[str | None, str | None]:
        if not session_id or '_' not in session_id:
            return None, None
        target_type, target_id = session_id.split('_', 1)
        if target_type == 'person':
            target_type = 'person'
        elif target_type == 'group':
            target_type = 'group'
        else:
            return None, None
        return target_type, target_id or None

    @classmethod
    def _infer_reply_target(
        cls,
        event: platform_events.EBAEvent,
    ) -> tuple[str | None, str | None, dict[str, typing.Any]]:
        metadata: dict[str, typing.Any] = {}
        group = getattr(event, 'group', None)
        group_id = cls._get_entity_id(group)
        if group_id:
            metadata['group_id'] = group_id

        chat_id = getattr(event, 'chat_id', None)
        chat_type = getattr(event, 'chat_type', None)
        chat_type_value = getattr(chat_type, 'value', chat_type)
        if chat_id:
            metadata['chat_id'] = str(chat_id)
            if chat_type_value == 'group':
                return 'group', str(chat_id), metadata
            return 'person', str(chat_id), metadata

        # A guild can contain multiple delivery channels. Keep its id for
        # membership APIs, but prefer the event's explicit chat for replies.
        if group_id:
            return 'group', group_id, metadata

        session_target_type, session_target_id = cls._session_to_reply_target(getattr(event, 'session_id', None))
        if session_target_type and session_target_id:
            return session_target_type, session_target_id, metadata

        raw_data = getattr(event, 'data', None)
        if isinstance(raw_data, dict):
            target_type = raw_data.get('target_type') or raw_data.get('chat_type')
            target_id = (
                raw_data.get('target_id')
                or raw_data.get('chat_id')
                or raw_data.get('group_id')
                or raw_data.get('user_id')
            )
            if target_type and target_id:
                return str(target_type), str(target_id), metadata

        return None, None, metadata

    @staticmethod
    def _extract_message_id(message_chain: platform_message.MessageChain) -> str:
        for component in message_chain:
            if isinstance(component, platform_message.Source):
                value = getattr(component, 'id', '')
                return str(value) if value is not None else ''
        return ''

    def _legacy_message_to_eba_event(
        self,
        event: platform_events.FriendMessage | platform_events.GroupMessage,
        adapter: abstract_platform_adapter.AbstractMessagePlatformAdapter,
    ) -> platform_events.MessageReceivedEvent:
        if isinstance(event, platform_events.GroupMessage):
            group = platform_entities.UserGroup(
                id=event.group.id,
                name=event.group.name,
            )
            return platform_events.MessageReceivedEvent(
                legacy_event=event,
                message_id=self._extract_message_id(event.message_chain),
                message_chain=event.message_chain,
                sender=platform_entities.User(
                    id=event.sender.id,
                    nickname=event.sender.member_name,
                ),
                chat_type=platform_entities.ChatType.GROUP,
                chat_id=event.group.id,
                group=group,
                timestamp=event.time or time.time(),
                bot_uuid=self.bot_entity.uuid,
                adapter_name=adapter.__class__.__name__,
                source_platform_object=event.source_platform_object,
            )

        return platform_events.MessageReceivedEvent(
            legacy_event=event,
            message_id=self._extract_message_id(event.message_chain),
            message_chain=event.message_chain,
            sender=platform_entities.User(
                id=event.sender.id,
                nickname=event.sender.nickname,
                remark=event.sender.remark,
            ),
            chat_type=platform_entities.ChatType.PRIVATE,
            chat_id=event.sender.id,
            timestamp=event.time or time.time(),
            bot_uuid=self.bot_entity.uuid,
            adapter_name=adapter.__class__.__name__,
            source_platform_object=event.source_platform_object,
        )

    @classmethod
    def _build_agent_input(cls, event: platform_events.EBAEvent) -> AgentInput:
        rendered = None
        message_chain = getattr(event, 'message_chain', None)
        if message_chain:
            rendered = input_media.render_input(message_chain, include_quotes=True, include_other_text=True)

        text = (rendered.text if rendered else '') or platform_events.event_summary(event)
        if rendered and rendered.contents:
            contents = [item.model_dump(mode='json') for item in rendered.contents]
        else:
            contents = [{'type': 'text', 'text': text}] if text else []

        return AgentInput(
            text=text,
            contents=contents,
            # The envelope is Host-internal: inline payloads ride along until
            # prepare_input_files registers them and clears the descriptors.
            attachments=rendered.attachments(include_content=True) if rendered else [],
        )

    def _eba_event_to_agent_envelope(
        self,
        event: platform_events.EBAEvent,
        adapter: abstract_platform_adapter.AbstractMessagePlatformAdapter,
        execution_id: str | None = None,
    ) -> AgentEventEnvelope:
        event_type = getattr(event, 'type', None) or event.__class__.__name__
        event_time = getattr(event, 'timestamp', None) or time.time()
        if execution_id:
            # Reuse the ingress execution identity so the run view, the journaled
            # event and the uploaded chain all share one id.
            envelope_event_id = str(execution_id)
            prefix = self._platform_event_prefix(event)
            event_id = envelope_event_id[len(prefix) :] if envelope_event_id.startswith(prefix) else envelope_event_id
        else:
            event_id = self._platform_event_raw_id(event)
            envelope_event_id = f'{self._platform_event_prefix(event)}{event_id}'
        target_type, target_id, target_metadata = self._infer_reply_target(event)
        supported_apis = self._get_adapter_supported_apis(adapter)

        conversation_id = None
        if target_type and target_id:
            conversation_id = f'{target_type}_{target_id}'
        elif getattr(event, 'session_id', None):
            conversation_id = str(getattr(event, 'session_id'))

        delivery_data: dict[str, typing.Any] = {
            'surface': 'platform',
            'reply_target': {
                'target_type': target_type,
                'target_id': target_id,
                'message_id': getattr(event, 'message_id', None),
                **target_metadata,
            },
            'supports_streaming': False,
            'supports_edit': 'edit_message' in supported_apis,
            'supports_reaction': bool({'add_reaction', 'remove_reaction'} & set(supported_apis)),
            'platform_capabilities': {
                'adapter': adapter.__class__.__name__,
                'event_type': event_type,
                'supported_apis': supported_apis,
            },
        }
        interaction_capabilities = self._get_adapter_interaction_capabilities(adapter, supported_apis)
        if interaction_capabilities is not None:
            delivery_data['interactions'] = interaction_capabilities

        return AgentEventEnvelope(
            event_id=envelope_event_id,
            event_type=event_type,
            event_time=int(event_time) if isinstance(event_time, (int, float)) else None,
            source='platform',
            source_event_type=event_type,
            bot_id=self.bot_entity.uuid,
            workspace_id=None,
            conversation_id=conversation_id,
            thread_id=None,
            actor=self._infer_actor_context(event),
            subject=self._infer_subject_context(event),
            input=self._build_agent_input(event),
            delivery=DeliveryContext.model_validate(delivery_data),
            raw_ref=RawEventRef(ref_id=str(event_id), storage_key=None),
            data=self._compact_event_data(event),
        )

    @staticmethod
    def _get_adapter_supported_apis(
        adapter: abstract_platform_adapter.AbstractMessagePlatformAdapter,
    ) -> list[str]:
        get_supported_apis = getattr(adapter, 'get_supported_apis', None)
        if not callable(get_supported_apis):
            return []
        try:
            declared_apis = get_supported_apis()
        except Exception:
            return []
        if not isinstance(declared_apis, (list, tuple, set)):
            return []
        return list(dict.fromkeys(api_name for api_name in declared_apis if isinstance(api_name, str) and api_name))

    @staticmethod
    def _get_adapter_interaction_capabilities(
        adapter: abstract_platform_adapter.AbstractMessagePlatformAdapter,
        supported_apis: list[str],
    ) -> dict[str, typing.Any] | None:
        if 'interactions' not in DeliveryContext.model_fields or 'send_interaction' not in supported_apis:
            return None
        get_capabilities = getattr(adapter, 'get_interaction_capabilities', None)
        if not callable(get_capabilities):
            return None
        try:
            capabilities = get_capabilities()
        except Exception:
            return None
        return capabilities if isinstance(capabilities, dict) else None

    @staticmethod
    def _agent_product_to_binding(
        agent: dict[str, typing.Any],
        event_binding: dict[str, typing.Any],
        event_type: str,
        bot_uuid: str,
    ) -> AgentBinding | None:
        config = agent.get('config') if isinstance(agent, dict) else None
        if config is None:
            return None

        _, runner_id, runner_config = RunnerConfigResolver.resolve_agent_config(config)
        if not runner_id:
            return None

        return AgentBinding(
            binding_id=(
                f'event_processor:{agent["uuid"]}'
                if agent.get('kind') == 'event_processor'
                else f'bot:{bot_uuid}:{event_binding.get("id") or uuid.uuid4()}'
            ),
            scope=BindingScope(scope_type='bot', scope_id=bot_uuid),
            event_types=[event_type],
            runner_id=runner_id,
            runner_config=runner_config,
            max_concurrent_runs=config.get('max_concurrent_runs', 0),
            resource_policy=ResourcePolicyProjector.from_agent_config(
                config,
                runner_config,
                allowed_platform_tool_names=resolve_agent_platform_tool_names(config, event_type),
            ),
            state_policy=StatePolicy(state_scopes=['conversation', 'actor', 'subject', 'runner']),
            delivery_policy=DeliveryPolicy(
                enable_streaming=agent.get('kind') == 'agent' and event_type == 'message.received',
                enable_reply=agent.get('kind') == 'agent' and event_type == 'message.received',
                enable_interactions=agent.get('kind') != 'event_processor',
            ),
            agent_id=agent.get('uuid'),
            processor_type=agent.get('kind', 'agent'),
            processor_id=agent.get('uuid'),
        )

    def _platform_event_execution_id(self, event: platform_events.EBAEvent) -> str:
        """Space-visible execution identity for one inbound platform event.

        Matches the ``AgentEventEnvelope.event_id`` the same event produces, so
        the stored chain and the Space run view share one identity.
        """
        return f'{self._platform_event_prefix(event)}{self._platform_event_raw_id(event)}'

    def _platform_event_prefix(self, event) -> str:
        prefix = f'platform:{self.bot_entity.uuid}:'
        # Telegram allocates message numbers within each chat. Keep the raw
        # number unchanged for platform replies and the Agent's raw reference.
        if isinstance(event, platform_events.MessageReceivedEvent) and event.adapter_name == 'telegram-omni':
            return f'{prefix}{event.chat_id}:'
        return prefix

    @staticmethod
    def _platform_event_raw_id(event: platform_events.EBAEvent) -> str:
        event_type = getattr(event, 'type', None) or event.__class__.__name__
        if isinstance(event, platform_events.MessageDeletedEvent) and event.message_id:
            # A recall is distinct from the original message.
            return f'{event_type}:{event.message_id}'
        if getattr(event, 'adapter_name', None) == 'wecomcs-omni':
            source = getattr(event, 'source_platform_object', None)
            if isinstance(source, dict):
                if source.get('msgid'):
                    return str(source['msgid'])
                # Native service events can lack msgid. Preserve their identity
                # across sync retries and process restarts instead of using UUIDs.
                payload = json.dumps(source, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
                return f'{event_type}:{hashlib.sha256(payload.encode()).hexdigest()}'
        return str(
            getattr(event, 'message_id', None) or getattr(event, 'feedback_id', None) or f'{event_type}:{uuid.uuid4()}'
        )

    @functools.cached_property
    def _inbound_deliveries(self) -> InboundDeliveries:
        return InboundDeliveries()

    async def _handle_platform_event(
        self,
        event: platform_events.EBAEvent,
        adapter: abstract_platform_adapter.AbstractMessagePlatformAdapter,
    ) -> None:
        async with self._inbound_deliveries.admit(delivery_key(event)) as delivery:
            if delivery is not None:
                await self._process_platform_event(event, adapter, delivery)

    async def _process_platform_event(self, event, adapter, delivery):
        # One inbound event owns one execution trace; every stage recorded while
        # it is handled (routing, runner, platform API calls) joins that trace.
        from ..telemetry import trace as trace_mod
        from ..telemetry.execution import ingress

        await self.assert_execution_active()
        event.bot_uuid = self.bot_entity.uuid
        execution_id = self._platform_event_execution_id(event)
        if getattr(event, 'adapter_name', None) == 'wecomcs-omni':
            from ..agent.runner.event_log_store import EventLogStore

            # The sync API can replay history after an adapter restart. Reuse
            # the durable ingress journal, including records from earlier runs.
            async with self._ingress_dedup_lock:
                store = EventLogStore(self.ap.persistence_mgr.get_db_engine())
                if await store.get_event(execution_id):
                    return
                await self._persist_monitoring_ingress(event, adapter, execution_id)
        from langbot_plugin.utils.log import log_scope, trace_id

        object.__setattr__(event, '_policy_ingress_id', execution_id)
        with (
            log_scope(workspace=self.execution_context.workspace_uuid),
            ingress(
                getattr(self, 'ap', None),
                'completed',
                getattr(self, 'execution_context', None),
                execution_id,
                require_route=True,
            ) as binding,
        ):
            object.__setattr__(event, '_message_log_trace', trace_id.get())
            if binding.created:
                # The platform is known at ingress, whatever the route does next.
                binding.state.adapter = adapter.__class__.__name__
            # The inbound event is the root workflow step: everything recorded
            # while handling it hangs under this node.
            with trace_mod.stage_scope() as node:
                await self._handle_platform_event_body(event, adapter, execution_id, node, delivery)

    @staticmethod
    def _summarize_event_delivery(results: list[typing.Any]) -> tuple[str, str]:
        from ..telemetry.execution import describe_exception, is_cancellation

        failure_detail = ''
        cancel_detail = ''
        for result in results:
            if not isinstance(result, BaseException):
                continue
            if is_cancellation(result):
                # A cancelled delivery (stopped run, superseding message,
                # shutdown) is not a failed one.
                cancel_detail = cancel_detail or describe_exception(result)
            else:
                failure_detail = failure_detail or describe_exception(result)
        if failure_detail:
            return 'failed', failure_detail
        if cancel_detail:
            return 'cancelled', cancel_detail
        return 'success', ''

    def _record_platform_event(self, event, adapter, outcome: str, error_detail: str, node: str = '') -> None:
        from ..telemetry.execution import record

        record(
            getattr(self, 'ap', None),
            getattr(self, 'execution_context', None),
            family='platform_event',
            operation=str(getattr(event, 'type', None) or event.__class__.__name__),
            adapter=adapter.__class__.__name__,
            outcome=outcome,
            error=error_detail,
            node=node,
        )

    async def _persist_monitoring_ingress(self, event, adapter, execution_id, status='running', routes=None):
        service = getattr(getattr(self, 'ap', None), 'monitoring_service', None)
        if service is None or not execution_id:
            return
        try:
            sender = getattr(event, 'sender', None) or getattr(event, 'user', None) or getattr(event, 'operator', None)
            target_type, target_id, _ = self._infer_reply_target(event)
            await service.record_ingress_event(
                self.execution_context,
                event_id=execution_id,
                event_type=getattr(event, 'type', None) or event.__class__.__name__,
                bot_id=self.bot_entity.uuid,
                bot_name=self.bot_entity.name,
                platform=getattr(self.bot_entity, 'adapter', None) or adapter.__class__.__name__,
                payload={
                    key: value
                    for key, value in self._safe_model_dump(event).items()
                    if key != 'source_platform_object' and not key.startswith('_')
                },
                actor_id=self._get_entity_id(sender),
                actor_name=self._get_entity_name(sender),
                conversation_id=f'{target_type}_{target_id}' if target_type and target_id else None,
                status=status,
                routes=routes,
            )
        except Exception as exc:
            await self.logger.warning(f'Failed to persist monitoring ingress: {exc}')

    @staticmethod
    def _command_text_from_event(event: platform_events.MessageReceivedEvent) -> str:
        """Plain text of a message; mentions such as ``@bot /draw`` must not hide the prefix."""
        return ''.join(
            component.text for component in event.message_chain if isinstance(component, platform_message.Plain)
        ).strip()

    async def _resolve_command_processors(self, processors: list) -> list[tuple[str, dict]]:
        """Resolve enabled command processor bindings to (plugin_id, agent) in priority order."""
        from ..command import processor as command_processor

        resolved: list[tuple[str, dict]] = []
        for item in processors:
            if not isinstance(item, dict) or not item.get('enabled', True):
                continue
            processor_uuid = item.get('processor_uuid')
            if not processor_uuid:
                if item.get('plugin_id'):
                    resolved.append((item['plugin_id'], {}))
                continue
            agent = await self.ap.agent_service.get_agent(self.execution_context, processor_uuid)
            if not agent or agent.get('kind') != command_processor.COMMAND_PROCESSOR_KIND:
                continue
            plugin_id = command_processor.plugin_id_from_component_ref(agent.get('component_ref'))
            if plugin_id is not None:
                resolved.append((plugin_id, agent))
        return resolved

    async def _match_plugin_command(
        self,
        event: platform_events.EBAEvent,
    ) -> tuple[str, str, str, str, dict, str] | None:
        """Match an incoming message against the bot's command processors.

        Returns (plugin_id, command_name, command_text, full_command_text, command_config,
        processor_uuid) if a registered command name matches, else None.
        """
        from ..command import processor as command_processor

        if not isinstance(event, platform_events.MessageReceivedEvent):
            return None

        command_settings = getattr(self.bot_entity, 'command_settings', None) or {}
        if not isinstance(command_settings, dict) or not command_settings.get('enabled', True):
            return None

        prefixes = command_settings.get('prefixes', ['/'])
        if not isinstance(prefixes, list) or not prefixes:
            prefixes = ['/']

        processors = command_settings.get('processors', [])
        if not isinstance(processors, list):
            return None

        full_command_text = self._command_text_from_event(event)
        if not full_command_text:
            return None

        # Longest prefix match
        matched_prefix = None
        for prefix in sorted(prefixes, key=len, reverse=True):
            if isinstance(prefix, str) and prefix and full_command_text.startswith(prefix):
                matched_prefix = prefix
                break

        if isinstance(event, PlatformCommandEvent):
            command_text = f'{event.command_name} {event.command_args}'.strip()
        elif matched_prefix is None:
            return None
        else:
            command_text = full_command_text[len(matched_prefix) :].strip()
        if not command_text:
            return None

        object.__setattr__(event, '_runner_session_route', None)
        object.__setattr__(event, '_command_runner_id', None)
        command_name = command_text.split()[0]
        canonical = 'new' if command_name == 'reset' else command_name
        builtin = None
        if canonical in DESCRIPTIONS and builtin_settings(command_settings, canonical)['enabled']:
            builtin = ('', canonical, command_text, full_command_text, {}, '')
            if canonical not in ('new', 'model') or not runner_sessions.private_entry(event):
                return builtin
            command_name = canonical

        for plugin_id, agent, manifest in await self._effective_plugin_commands(event, processors):
            if command_name != command_processor.command_name(manifest):
                continue
            if isinstance(manifest, runner_sessions.SessionCommand):
                object.__setattr__(event, '_runner_session_route', manifest.route)
            elif builtin:
                return builtin
            else:
                object.__setattr__(event, '_command_runner_id', command_processor.command_runner_id(manifest))
            return (
                plugin_id,
                command_name,
                command_text,
                full_command_text,
                command_processor.instance_command_config(agent, command_name),
                str(agent.get('uuid') or ''),
            )
        return builtin

    async def _command_route_runner(self, event) -> runner_sessions.CommandRunner | None:
        """Resolve the selected binding once for both scoped Commands and session operations."""
        route = getattr(event, '_selected_route', None) or {}
        target = route.get('target_uuid')
        if not target or not getattr(self.ap, 'runner_registry', None):
            return None
        context = self.execution_context
        try:
            pipeline = agent = None
            if route.get('target_type') == 'pipeline':
                pipeline = await self.ap.pipeline_mgr.get_pipeline_by_uuid(context, target)
                if not pipeline:
                    return None
                config = RunnerConfigResolver.validate_pipeline_config(pipeline.pipeline_entity.config)
                runner_id = RunnerConfigResolver.resolve_runner_id(config)
                runner_config = RunnerConfigResolver.resolve_runner_config(config, runner_id) if runner_id else {}
            elif route.get('target_type') == 'agent':
                agent = await self.ap.agent_service.get_agent(context, target)
                if not agent or agent.get('kind') != 'agent':
                    return None
                _, runner_id, runner_config = RunnerConfigResolver.resolve_agent_config(agent.get('config'))
            else:
                return None
            if runner_id:
                for descriptor in await self.ap.runner_registry.list_runners(context):
                    if descriptor.id == runner_id:
                        return runner_sessions.CommandRunner(descriptor, runner_config, pipeline, agent)
        except Exception as exc:
            # A missing or invalid binding must not hide unrelated commands or expose scoped ones.
            await self.logger.warning(f'Unable to resolve command runner: {type(exc).__name__}')
        return None

    async def _effective_plugin_commands(self, event, processors):
        from ..command import processor as command_processor

        plugin_connector = getattr(self.ap, 'plugin_connector', None)
        if plugin_connector is None:
            return []

        resolved = await self._resolve_command_processors(processors)
        query = getattr(event, '_entry_query', None)
        allowed = getattr(query, '_listener_plugins', None)
        if allowed is not None:
            resolved = [(name, instance) for name, instance in resolved if name in allowed]
        if not resolved and query is None:
            return []

        try:
            available_commands = await plugin_connector.list_commands(
                allowed if query is not None else [name for name, _ in resolved]
            )
        except Exception as exc:
            await self.logger.warning(f'Failed to list plugin commands: {exc}')
            return []

        selected = None
        if runner_sessions.private_entry(event) or any(
            command_processor.command_runner_id(cmd) for cmd in available_commands
        ):
            selected = await self._command_route_runner(event)
        runner_id = selected.descriptor.id if selected else None
        commands_by_plugin = {}
        for cmd in available_commands:
            scope = command_processor.command_runner_id(cmd)
            if scope is not None and scope != runner_id:
                continue
            owner = str(getattr(cmd, 'owner', '') or '').strip()
            name = command_processor.command_name(cmd)
            if not owner or not name or (allowed is not None and owner not in allowed):
                continue
            commands_by_plugin.setdefault(owner, {})[name] = cmd
        if selected:
            await runner_sessions.merge_commands(self, event, selected, commands_by_plugin, allowed)

        # Registered names only, in binding priority order.
        if query is not None:
            configured = {name for name, _ in resolved}
            for item in processors:
                if not item.get('enabled', True):
                    disabled = await self._resolve_command_processors([{**item, 'enabled': True}])
                    configured.update(name for name, _ in disabled)
            resolved.extend(
                (name, {})
                for name in (allowed if allowed is not None else commands_by_plugin)
                if name not in configured
            )
            if allowed is not None:
                # Duplicate command names resolve in the order plugins are enabled on the bot,
                # the same order lifecycle hooks are dispatched in.
                position = {name: index for index, name in enumerate(allowed)}
                resolved.sort(key=lambda item: position.get(item[0], len(position)))
        # Resolve names before checking permission so denial cannot fall through to another plugin.
        winners = {}
        for owner, agent in resolved:
            for name, command in commands_by_plugin.get(owner, {}).items():
                winners.setdefault(name, (owner, agent, command))
        return list(winners.values())

    async def _command_access(self, event, owner, name):
        settings = getattr(self.bot_entity, 'command_settings', None) or {}
        is_admin = await self.ap.cmd_mgr.is_admin(
            self.execution_context.workspace_uuid, self.bot_entity.uuid, 'person', event.sender.id, event.sender.id
        )
        return is_admin, command_allowed(settings, owner, name, is_admin)

    def _commands_skip_group_rules(self) -> bool:
        """Whether a matched command on this bot is admitted without the group respond rules."""
        return commands_bypass_group_rules(getattr(self.bot_entity, 'command_settings', None))

    @contextlib.asynccontextmanager
    async def _admit_command(self, query, text):
        """Apply the message policy to a matched system, plugin or workflow command.

        Shared by every command path so the group respond rules switch is
        decided in one place; ``bot.routes.preview`` uses the same switch.
        """
        runtime = getattr(query, '_message_policy', None)
        if runtime is None:
            yield None
            return
        async with runtime.admit(query, text, skip_group_rules=self._commands_skip_group_rules()) as item:
            token = _GROUP_RULES_BYPASSED_BY_COMMAND.set(
                not item and bool(getattr(query, '_group_rules_bypassed', False))
            )
            try:
                yield item
            finally:
                _GROUP_RULES_BYPASSED_BY_COMMAND.reset(token)

    async def _try_handle_plugin_command(
        self,
        event: platform_events.EBAEvent,
        adapter: abstract_platform_adapter.AbstractMessagePlatformAdapter,
        execution_id: str | None = None,
        node: str = '',
    ) -> bool | dict:
        """Match a plugin command, returning its trace if policy blocked delivery."""
        matched = await self._match_plugin_command(event)
        if matched is None:
            return await self._try_handle_workflow_command(event, adapter, node)
        from ..telemetry import trace as trace_mod

        trace_mod.admit()
        plugin_id, cmd_name, cmd_text, full_cmd_text, cmd_config, processor_uuid = matched
        query = getattr(event, '_entry_query', None)
        runtime = getattr(query, '_message_policy', None)
        settings = getattr(self.bot_entity, 'command_settings', None) or {}
        is_admin, allowed = await self._command_access(event, plugin_id, cmd_name)
        denied_reply = settings.get('denied_reply', 'silent')
        kind = 'processor' if processor_uuid else 'plugin' if plugin_id else 'builtin'
        dims = {'kind': kind, 'name': 'plugin' if plugin_id else cmd_name}
        if not allowed:
            observe(self.ap, self.execution_context, 'command.run', outcome='denied', **dims)
            denial = await self._record_event_route_trace(
                event_type=event.type,
                binding=getattr(event, '_selected_route', None),
                status='denied',
                target_type='plugin_command' if plugin_id else 'builtin_command',
                target_uuid=f'{plugin_id}/{cmd_name}' if plugin_id else cmd_name,
                failure_code='command_permission_denied',
                text=f'Command {cmd_name} denied ({denied_reply})',
                details={'denied_reply': denied_reply, 'command_kind': 'plugin' if plugin_id else 'builtin'},
            )
            object.__setattr__(event, '_command_denial', denial)
            if denied_reply == 'silent':
                return True
        async with self._admit_command(query, cmd_text) as item:
            if item:
                binding = dict(
                    getattr(event, '_selected_route', None) or {},
                    target_type='plugin_command',
                    target_uuid=f'{plugin_id}/{cmd_name}',
                )
                return await self._record_policy_drop(event, binding, item)
            if not allowed:
                chain = platform_message.MessageChain([platform_message.Plain(text=t('Permission denied'))])
                if runtime is not None:
                    await runtime.send_command_reply(query, chain, handled_by=f'command:{cmd_name}')
                else:
                    await adapter.reply_message(
                        message_source=event.to_legacy_event(), message=chain, quote_origin=False
                    )
                return True
            try:
                result = await self._execute_matched_plugin_command(
                    event=event,
                    adapter=adapter,
                    plugin_id=plugin_id,
                    command_name=cmd_name,
                    command_text=cmd_text,
                    full_command_text=full_cmd_text,
                    is_admin=is_admin,
                    command_config=cmd_config,
                    processor_uuid=processor_uuid,
                    execution_id=execution_id,
                    node=node,
                )
            except Exception:
                observe(self.ap, self.execution_context, 'command.run', outcome='failed', **dims)
                raise
            outcome = 'ok'
            if isinstance(result, dict):
                if result.get('hook'):
                    outcome = 'intercepted'
                elif result.get('status') == 'failed':
                    outcome = 'failed'
            observe(self.ap, self.execution_context, 'command.run', outcome=outcome, **dims)
        return result if isinstance(result, dict) else True

    async def _execute_matched_plugin_command(
        self,
        event: platform_events.MessageReceivedEvent,
        adapter: abstract_platform_adapter.AbstractMessagePlatformAdapter,
        plugin_id: str,
        command_name: str,
        command_text: str,
        full_command_text: str,
        is_admin: bool,
        execution_id: str | None = None,
        node: str = '',
        command_config: dict | None = None,
        processor_uuid: str = '',
    ) -> dict | None:
        """Execute a matched command and return its terminal routing result."""
        legacy_event = event.to_legacy_event() if hasattr(event, 'to_legacy_event') else event
        is_group_message = (
            isinstance(legacy_event, platform_events.GroupMessage)
            or getattr(event, 'chat_type', None) == 'group'
            or getattr(event, 'group', None) is not None
        )
        launcher_type = (
            provider_session.LauncherTypes.GROUP if is_group_message else provider_session.LauncherTypes.PERSON
        )
        launcher_id = (
            legacy_event.group.id
            if is_group_message
            else (getattr(legacy_event, 'sender', None) and legacy_event.sender.id) or getattr(event, 'chat_id', '')
        )
        sender_id = getattr(legacy_event, 'sender', None) and legacy_event.sender.id or launcher_id

        if hasattr(adapter, 'get_launcher_id'):
            custom_launcher_id = adapter.get_launcher_id(legacy_event)
            if custom_launcher_id:
                launcher_id = custom_launcher_id

        sess_mgr = getattr(self.ap, 'sess_mgr', None)
        if sess_mgr and hasattr(sess_mgr, 'get_session_by_launcher'):
            session = await sess_mgr.get_session_by_launcher(
                self.execution_context,
                self.bot_entity.uuid,
                launcher_type,
                launcher_id,
                sender_id,
            )
        else:
            session = None

        query = getattr(event, '_entry_query', None)
        query_id = query.query_id if query is not None else int(time.time() * 1000)
        query_uuid = query.query_uuid if query is not None else str(uuid.uuid4())
        cmd_ctx = await self.ap.cmd_mgr.build_context(
            command_text=command_text,
            full_command_text=full_command_text,
            session=session,
            instance_uuid=self.execution_context.instance_uuid,
            workspace_uuid=self.execution_context.workspace_uuid,
            placement_generation=self.execution_context.placement_generation,
            query_id=str(query_id),
            query_uuid=query_uuid,
            bot_uuid=self.bot_entity.uuid,
            launcher_type=launcher_type.value,
            launcher_id=launcher_id,
            sender_id=sender_id,
            config=command_config,
            is_admin=is_admin,
        )

        if query is not None:
            hook = plugin_events.GroupCommandSent if is_group_message else plugin_events.PersonCommandSent
            ctx = await self.ap.plugin_connector.emit_event(
                hook(
                    query=query,
                    launcher_type=launcher_type.value,
                    launcher_id=launcher_id,
                    sender_id=sender_id,
                    command=command_name,
                    params=command_text.split()[1:],
                    text_message=full_command_text,
                    is_admin=is_admin,
                ),
                query._listener_plugins,
            )
            if ctx.is_prevented_default():
                from ..pipeline import monitoring_helper

                monitoring_helper.mark_plugin_handled(query, ctx)
                owner = monitoring_helper.get_handled_by(query)
                if ctx.event.reply_message_chain is not None:
                    await query._message_policy.send_command_reply(
                        query, ctx.event.reply_message_chain, handled_by=owner
                    )
                return await self._record_event_route_trace(
                    event_type=event.type,
                    binding=getattr(event, '_selected_route', None),
                    status='delivered',
                    target_type='plugin',
                    target_uuid=owner,
                    text=f'{hook.__name__} handled by {owner}',
                    details={'hook': 'CommandSent'},
                )
        session_route = getattr(event, '_runner_session_route', None)
        if session_route is not None or not plugin_id:
            from ..command.builtin import execute_builtin

            try:
                if session_route is not None:
                    cmd_ctx.command = command_name
                    text = await session_route.execute(self, event, adapter, cmd_ctx)
                else:
                    text = await execute_builtin(
                        self, event, adapter, command_name, command_text, query, session, is_admin
                    )
                chain = platform_message.MessageChain([platform_message.Plain(text=text)])
                if query is not None:
                    await query._message_policy.send_command_reply(query, chain, handled_by=f'command:{command_name}')
                else:
                    await adapter.reply_message(message_source=legacy_event, message=chain, quote_origin=False)
            except Exception:
                status = 'failed'
            else:
                status = 'delivered'
            return await self._record_event_route_trace(
                event_type=event.type,
                binding=getattr(event, '_selected_route', None),
                status=status,
                target_type='plugin_command' if plugin_id else 'builtin_command',
                target_uuid=f'{plugin_id}/{command_name}' if plugin_id else command_name,
                text=f'Command {command_name}: {status}',
                details={'route_ref': 'plugin_command' if plugin_id else f'builtin:{command_name}'},
                failure_code='command_execution_failed' if status == 'failed' else None,
            )

        event_type = getattr(event, 'type', None) or 'message.received'
        binding = {
            'id': (getattr(event, '_selected_route', None) or {}).get('id'),
            'target_type': 'plugin_command',
            'target_uuid': f'{plugin_id}/{command_name}',
            'event_pattern': event_type,
        }

        from ..telemetry import trace as trace_mod

        trace_mod.admit()
        await self._record_event_route_trace(
            event_type=event_type,
            status='matched',
            binding=binding,
            target_type='plugin_command',
            target_uuid=f'{plugin_id}/{command_name}',
            text=f'Event {event_type} matched plugin command {command_name} from plugin {plugin_id}',
        )

        from ..command.runs import CommandRunRecorder

        run_recorder = CommandRunRecorder(self.ap, self.execution_context.workspace_uuid)
        if processor_uuid:
            await run_recorder.start(
                processor_uuid=processor_uuid,
                plugin_id=plugin_id,
                command_name=command_name,
                full_command_text=full_command_text,
                bot_uuid=self.bot_entity.uuid,
                conversation_id=f'{launcher_type.value}_{launcher_id}',
                source='platform',
                launcher={'type': launcher_type.value, 'id': str(launcher_id), 'sender_id': str(sender_id)},
            )
        command_error: str | None = None

        try:
            with trace_mod.scope(route_ref='plugin_command'):
                async for ret in self.ap.cmd_mgr.execute_command(
                    cmd_ctx, bound_plugins=[plugin_id], runner_id=getattr(event, '_command_runner_id', None)
                ):
                    await run_recorder.output(ret)
                    if ret.error is not None:
                        command_error = str(ret.error)
                    components: list[platform_message.MessageComponent] = []
                    if ret.error is not None:
                        components.append(platform_message.Plain(text=str(ret.error)))
                        await self.logger.debug(f'Command({query_id}) error: {ret.error}')
                    else:
                        if ret.text is not None:
                            components.append(platform_message.Plain(text=ret.text))
                        if ret.image_url is not None:
                            components.append(platform_message.Image(url=ret.image_url))
                        if ret.image_base64 is not None:
                            components.append(platform_message.Image(base64=ret.image_base64))
                        if ret.file_url is not None:
                            components.append(platform_message.File(url=ret.file_url, name=ret.file_name or ''))

                    if components:
                        chain = platform_message.MessageChain(components)
                        if query is None:
                            await adapter.reply_message(message_source=legacy_event, message=chain, quote_origin=False)
                        else:
                            await query._message_policy.send_command_reply(
                                query, chain, handled_by=f'command:{command_name}', run_id=run_recorder.run_id
                            )
        except Exception as exc:
            await self._record_event_route_trace(
                event_type=event_type,
                status='failed',
                level='error',
                binding=binding,
                target_type='plugin_command',
                target_uuid=f'{plugin_id}/{command_name}',
                failure_code='command_execution_failed',
                reason=str(exc),
                run_id=run_recorder.run_id,
                text=f'Plugin command {plugin_id}/{command_name} failed: {exc}',
            )
            await run_recorder.finish(error=str(exc))
            raise

        await run_recorder.finish(error=command_error)

        return await self._record_event_route_trace(
            event_type=event_type,
            status='failed' if command_error else 'delivered',
            binding=binding,
            target_type='plugin_command',
            target_uuid=f'{plugin_id}/{command_name}',
            text=f'Plugin command {plugin_id}/{command_name}: {"failed" if command_error else "delivered"}',
            run_id=run_recorder.run_id,
        )

    async def _begin_message(self, event, adapter):
        route = self._resolve_eba_event_binding(event, event.type)
        object.__setattr__(event, '_selected_route', route)
        legacy = event.to_legacy_event()
        group = isinstance(legacy, platform_events.GroupMessage)
        launcher_id = (adapter.get_launcher_id(legacy) if hasattr(adapter, 'get_launcher_id') else None) or (
            legacy.group.id if group else legacy.sender.id
        )
        query = await self.ap.query_pool.add_query(
            bot_uuid=self.bot_entity.uuid,
            launcher_type=provider_session.LauncherTypes.GROUP if group else provider_session.LauncherTypes.PERSON,
            launcher_id=launcher_id,
            sender_id=legacy.sender.id,
            message_event=legacy,
            message_chain=event.message_chain,
            adapter=adapter,
            execution_context=self.execution_context,
            enqueue=False,
            pipeline_uuid=route.get('target_uuid') if route and route.get('target_type') == 'pipeline' else None,
            route_id=route.get('id') if route else None,
        )
        try:
            object.__setattr__(event, '_entry_query', query)
            object.__setattr__(query, '_message_log_trace', getattr(event, '_message_log_trace', None))
            object.__setattr__(query, '_policy_ingress_id', getattr(event, '_policy_ingress_id', None))
            object.__setattr__(query, '_policy_route', route)
            await self.ap.message_policy_mgr.bind_query(query)
            await self._notify_platform_listeners(event, query=query)
            ctx = await self.ap.plugin_connector.emit_event(message_received_event(query), query._listener_plugins)
            object.__setattr__(query, '_message_received_dispatched', True)
            command_handled = ctx.is_prevented_default()
            if command_handled:
                from ..pipeline import monitoring_helper

                monitoring_helper.mark_plugin_handled(query, ctx)
            query.message_chain = event.message_chain = ctx.event.message_chain
            query.message_event.message_chain = query.message_chain
            return query, command_handled
        except BaseException:
            await self.ap.query_pool.remove_query(query)
            raise

    async def _handle_platform_event_body(
        self,
        event: platform_events.EBAEvent,
        adapter: abstract_platform_adapter.AbstractMessagePlatformAdapter,
        execution_id: str | None = None,
        node: str = '',
        delivery: InboundDelivery | None = None,
    ) -> None:
        def accept_primary(result):
            if isinstance(result, BaseException) or (isinstance(result, dict) and result.get('status') == 'failed'):
                return
            if delivery is not None:
                delivery.accept()

        async def deliver_primary(handler):
            result = await self._run_event_delivery(handler, event, adapter, execution_id=execution_id)
            # An unrelated subscriber may still be pending when the platform retries.
            accept_primary(result)
            return result

        results: list[typing.Any] = []
        query = None
        try:
            await self._record_adapter_event(event, adapter)
            await self._persist_monitoring_ingress(event, adapter, execution_id)

            command_handled = False
            if isinstance(event, platform_events.MessageReceivedEvent):
                query, command_handled = await self._begin_message(event, adapter)
                if command_handled:
                    from ..pipeline import monitoring_helper
                    from ..telemetry import trace as trace_mod

                    if event._selected_route and event._selected_route.get('target_type') != 'discard':
                        trace_mod.admit()
                    owner = monitoring_helper.get_handled_by(query)
                    results.append(
                        await self._record_event_route_trace(
                            event_type=event.type,
                            status='delivered',
                            target_type='plugin',
                            target_uuid=owner,
                            text=f'{event.type} handled by {owner}',
                            binding=event._selected_route,
                            details={'hook': 'MessageReceived'},
                        )
                    )
            command_settings = getattr(self.bot_entity, 'command_settings', None) or {}
            if (
                isinstance(event, platform_events.MessageReceivedEvent)
                and command_settings.get('enabled', True)
                and not command_handled
            ):
                cmd_tasks = [
                    self._run_event_delivery(
                        self._try_handle_plugin_command,
                        event=event,
                        adapter=adapter,
                        execution_id=execution_id,
                        node=node,
                    )
                ]
                cmd_results = await asyncio.gather(*cmd_tasks, return_exceptions=True)
                if cmd_results and isinstance(cmd_results[0], dict):
                    command_handled = True
                    results = cmd_results
                elif cmd_results and cmd_results[0] is True:
                    command_handled = True
                    results = [None]
                elif cmd_results and isinstance(cmd_results[0], BaseException):
                    results = cmd_results
                    command_handled = True

            if command_handled:
                accept_primary(results[0])
            denial = getattr(event, '_command_denial', None)
            if denial:
                results.append(denial)
            if not command_handled or denial:
                primary_handler = (
                    self._handle_interaction_submission
                    if isinstance(event, platform_events.InteractionCallbackEvent)
                    else self._dispatch_eba_event_to_processor
                )
                subscriptions = self._get_event_bindings_from_value(getattr(self.bot_entity, 'plugin_processors', []))
                seen = set()
                tasks = []
                if not command_handled:
                    tasks.append(deliver_primary(primary_handler))
                if (
                    not isinstance(event, platform_events.MessageReceivedEvent)
                    and getattr(self.ap, 'plugin_connector', None) is not None
                ):
                    tasks.append(self._run_event_delivery(self._notify_platform_listeners, event))
                for subscription in subscriptions:
                    processor_uuid = subscription.get('processor_uuid')
                    if not processor_uuid or processor_uuid in seen or not subscription.get('enabled', True):
                        continue
                    seen.add(processor_uuid)
                    if subscription.get('kind') == 'workflow':
                        tasks.append(
                            self._run_event_delivery(self._dispatch_workflow_listener, event, adapter, processor_uuid)
                        )
                        continue
                    tasks.append(
                        self._run_event_delivery(
                            self._dispatch_plugin_subscription, event, adapter, processor_uuid, execution_id
                        )
                    )
                # Start all deliveries together. A slow or failed subscriber cannot block
                # another subscriber or the primary route from receiving the event.
                results.extend(await asyncio.gather(*tasks, return_exceptions=True))
        except BaseException as exc:
            from ..telemetry.execution import describe_exception, is_cancellation

            self._record_platform_event(
                event, adapter, 'cancelled' if is_cancellation(exc) else 'failed', describe_exception(exc), node
            )
            await self._persist_monitoring_ingress(event, adapter, execution_id, 'failed', [exc])
            raise
        finally:
            if query is not None and not getattr(query, '_handed_to_messaging', False):
                await self.ap.query_pool.remove_query(query)

        # Recorded after handling so the inbound stage carries the real outcome
        # instead of a hardcoded success.
        outcome, error_detail = self._summarize_event_delivery(results)
        for result in results:
            if isinstance(result, BaseException):
                try:
                    await self.logger.error(f'Event delivery failed: {result}')
                except Exception:
                    pass
        self._record_platform_event(event, adapter, outcome, error_detail, node)
        route_failed = any(isinstance(result, dict) and result.get('status') == 'failed' for result in results)
        await self._persist_monitoring_ingress(
            event,
            adapter,
            execution_id,
            'failed' if route_failed else {'success': 'completed', 'skipped': 'ignored'}.get(outcome, 'failed'),
            results,
        )

    async def _run_event_delivery(self, handler, *args, **kwargs):
        # gather creates child tasks. Each delivery needs its own database scope;
        # copying the listener's ContextVar does not transfer task ownership.
        persistence = getattr(getattr(self, 'ap', None), 'persistence_mgr', None)
        if getattr(getattr(persistence, 'mode', None), 'value', None) == 'cloud_runtime':
            tenant_scope = getattr(persistence, 'tenant_scope', None)
            if not callable(tenant_scope):
                raise RuntimeError('Cloud event deliveries require a tenant scope')
            async with tenant_scope(self.workspace_uuid):
                return await handler(*args, **kwargs)
        return await handler(*args, **kwargs)

    async def _notify_platform_listeners(self, event, query=None):
        try:
            hook = self._eba_event_to_plugin_event(event)
            if hook is None:
                return
            hook.inherit_execution_scope(self.execution_context)
            if query is not None:
                hook.query = query
                hook.query_uuid = query.query_uuid
                listeners = query._listener_plugins
            else:
                route = self._resolve_eba_event_binding(event, event.type) or {}
                policy = policy_schema.resolve_policy(
                    getattr(self.bot_entity, 'message_policy', None), route.get('policy')
                )
                await self.ap.plugin_connector.require_workspace_context(self.execution_context)
                listeners = policy_schema.enabled_plugins(policy)
            if listeners != []:
                await self.ap.plugin_connector.emit_event(hook, listeners)
        except Exception as exc:
            await self.logger.warning(f'Plugin notification for {event.type} failed: {exc}')

    async def _dispatch_plugin_subscription(self, event, adapter, processor_uuid, execution_id=None):
        event_type = event.type
        event_binding = {
            'id': f'plugin_processor:{processor_uuid}',
            'target_type': 'event_processor',
            'target_uuid': processor_uuid,
            'event_pattern': event_type,
        }
        try:
            agent = await self.ap.agent_service.get_agent(self.execution_context, processor_uuid)
            if not agent or agent.get('kind') != 'event_processor':
                raise ValueError('Plugin processor not found')
            descriptor = await self.ap.runner_registry.get(self.execution_context, agent.get('component_ref'))
            if 'event' not in descriptor.usages:
                raise ValueError('Runner does not support event processing')
            # Resolve the installed declaration each time, including after plugin updates.
            patterns = descriptor.supported_event_patterns
            if not patterns or not self._agent_supports_event_type(patterns, event_type):
                return
        except Exception as exc:
            from ..telemetry import trace as trace_mod
            from ..telemetry.execution import describe_exception

            # No matching declaration was resolved: log locally without
            # reporting a failed delivery for every unrelated incoming event.
            with trace_mod.suppress_reporting():
                return await self._record_event_route_trace(
                    event_type=event_type,
                    status='failed',
                    level='error',
                    binding=event_binding,
                    target_type='event_processor',
                    target_uuid=processor_uuid,
                    failure_code='runner_failed',
                    reason=str(exc),
                    text=f'Plugin processor {processor_uuid} failed: {exc}',
                    error=describe_exception(exc),
                )
        agent = {**agent, 'supported_event_patterns': patterns}
        return await self._dispatch_eba_event_to_processor(
            event, adapter, event_binding, agent, execution_id=execution_id
        )

    async def _dispatch_eba_event_to_processor(
        self,
        event: platform_events.EBAEvent,
        adapter: abstract_platform_adapter.AbstractMessagePlatformAdapter,
        event_binding: dict | None = None,
        agent: dict | None = None,
        execution_id: str | None = None,
        *,
        admitted_query=None,
        workflow_parent=None,
    ) -> dict[str, typing.Any]:
        event_type = getattr(event, 'type', None) or event.__class__.__name__

        if admitted_query is None and isinstance(event, platform_events.MessageReceivedEvent):
            interaction_manager = getattr(getattr(self.ap, 'agent_run_orchestrator', None), 'interaction_manager', None)
        else:
            interaction_manager = None
        if callable(getattr(interaction_manager, 'consume_text_message', None)):
            target_type_for_text, target_id_for_text, _ = self._infer_reply_target(event)
            sender_for_text = getattr(event, 'sender', None) or getattr(event, 'user', None)
            actor_id_for_text = self._get_entity_id(sender_for_text)
            text_for_interaction = ''.join(
                part.text for part in event.message_chain if isinstance(part, platform_message.Plain)
            )
            if target_type_for_text and target_id_for_text and actor_id_for_text and text_for_interaction:
                consumed = await interaction_manager.consume_text_message(
                    workspace_id=self.execution_context.workspace_uuid,
                    bot_id=self.bot_entity.uuid,
                    conversation_id=f'{target_type_for_text}_{target_id_for_text}',
                    actor_id=str(actor_id_for_text),
                    text=text_for_interaction,
                )
                if consumed:
                    return {'status': 'delivered', 'interaction': 'text_reply'}

        if event_binding is None:
            event_binding = (
                event._selected_route
                if hasattr(event, '_selected_route')
                else self._resolve_eba_event_binding(event, event_type)
            )
        if event_binding is None:
            return await self._record_event_route_trace(
                event_type=event_type,
                status='not_matched',
                failure_code='route_not_found',
                reason='No event route matched',
                text=f'Platform event {event_type} ignored: no event route matched',
            )

        target_type = event_binding.get('target_type')
        from ..telemetry import trace as trace_mod

        if target_type != 'discard':
            # Matching precedes target lookup/execution, so genuine delivery
            # failures remain observable even when the target is unavailable.
            trace_mod.admit()
        await self._record_event_route_trace(
            event_type=event_type,
            status='matched',
            binding=event_binding,
            target_type=target_type,
            target_uuid=event_binding.get('target_uuid'),
            text=f'Event {event_type} matched route {event_binding.get("id") or ""}'.strip(),
        )
        if target_type == 'discard':
            if isinstance(event, platform_events.MessageReceivedEvent):
                from ..telemetry import trace as trace_mod

                with trace_mod.suppress_reporting(), trace_mod.scope(route_ref=self._route_ref(event_binding)):
                    await self._dispatch_eba_message_to_pipeline(
                        event,
                        adapter,
                        pipeline_uuid=self.PIPELINE_DISCARD,
                        routed_by_event_binding=True,
                    )
                return await self._record_event_route_trace(
                    event_type=event_type,
                    status='discarded',
                    binding=event_binding,
                    target_type=target_type,
                    text=f'Event {event_type} discarded by event binding',
                )
            return await self._record_event_route_trace(
                event_type=event_type,
                status='discarded',
                binding=event_binding,
                target_type=target_type,
                text=f'Event {event_type} discarded by event binding',
            )
        if target_type == 'pipeline':
            if not self._is_message_event_type(event_type):
                return await self._record_event_route_trace(
                    event_type=event_type,
                    status='failed',
                    level='warning',
                    binding=event_binding,
                    target_type=target_type,
                    target_uuid=event_binding.get('target_uuid'),
                    failure_code='processor_incompatible',
                    reason='Pipeline targets only support message events',
                    text=f'Event {event_type} ignored Pipeline target for non-message event',
                )
            pipeline_uuid = event_binding.get('target_uuid')
            if not await self._pipeline_target_exists(pipeline_uuid):
                # A binding left pointing at a deleted Pipeline must fail
                # visibly instead of queueing a query that is later dropped.
                return await self._record_event_route_trace(
                    event_type=event_type,
                    status='failed',
                    level='warning',
                    binding=event_binding,
                    target_type=target_type,
                    target_uuid=pipeline_uuid,
                    failure_code='processor_not_found',
                    reason='Pipeline target not found',
                    text=f'Event {event_type} target Pipeline not found: {pipeline_uuid or ""}'.strip(),
                )
            from ..telemetry import trace as trace_mod

            # The routing step opens before delivery so the queued Pipeline
            # lane nests under it and runs after it in the chain order.
            with trace_mod.stage_scope() as route_node:
                with trace_mod.scope(
                    route_ref=self._route_ref(event_binding, target_type, event_binding.get('target_uuid'))
                ):
                    await self._dispatch_eba_message_to_pipeline(
                        event,
                        adapter,
                        pipeline_uuid=event_binding.get('target_uuid'),
                        routed_by_event_binding=True,
                        route_id=str(event_binding.get('id') or '') or None,
                    )
                return await self._record_event_route_trace(
                    event_type=event_type,
                    status='delivered',
                    binding=event_binding,
                    target_type=target_type,
                    target_uuid=event_binding.get('target_uuid'),
                    text=f'Event {event_type} delivered to Pipeline {event_binding.get("target_uuid") or ""}'.strip(),
                    node=route_node,
                )
        if target_type == 'workflow':
            from ..telemetry import trace as trace_mod

            async with contextlib.AsyncExitStack() as stack:
                query = getattr(event, '_entry_query', None)
                altered = None
                if query is not None and query is not admitted_query:
                    event, altered, outcome = await self._admit_normal_message(stack, event, event_binding, query)
                    if outcome is not None:
                        return outcome
                with trace_mod.stage_scope() as node:
                    return await self._dispatch_eba_workflow(
                        event, adapter, event_binding, query, altered, node, workflow_parent=workflow_parent
                    )
        if target_type not in {'agent', 'event_processor'}:
            return await self._record_event_route_trace(
                event_type=event_type,
                status='failed',
                level='warning',
                binding=event_binding,
                target_type=target_type,
                target_uuid=event_binding.get('target_uuid'),
                failure_code='processor_incompatible',
                reason=f'Unsupported event binding target type: {target_type}',
                text=f'Event {event_type} ignored unsupported target type {target_type}',
            )

        target_uuid = event_binding.get('target_uuid')
        if agent is None:
            agent = await self.ap.agent_service.get_agent(self.execution_context, target_uuid)
        if not agent or agent.get('kind') != target_type:
            return await self._record_event_route_trace(
                event_type=event_type,
                status='failed',
                level='warning',
                binding=event_binding,
                target_type=target_type,
                target_uuid=target_uuid,
                failure_code='processor_not_found',
                reason='Agent target not found',
                text=f'Event {event_type} target agent not found: {target_uuid}',
            )
        if not self._agent_supports_event_type(agent.get('supported_event_patterns'), event_type):
            return await self._record_event_route_trace(
                event_type=event_type,
                status='failed',
                binding=event_binding,
                target_type=target_type,
                target_uuid=target_uuid,
                failure_code='processor_incompatible',
                reason='Agent target does not support this event type',
                text=f'Event {event_type} target agent does not support this event: {target_uuid}',
            )

        try:
            binding = self._agent_product_to_binding(agent, event_binding, event_type, self.bot_entity.uuid)
        except Exception as exc:
            from ..telemetry.execution import describe_exception

            return await self._record_event_route_trace(
                event_type=event_type,
                status='failed',
                level='error',
                binding=event_binding,
                target_type=target_type,
                target_uuid=target_uuid,
                failure_code='runner_failed',
                reason='Agent configuration is invalid',
                text=f'Failed to build Agent binding for EBA event {event_type}: {traceback.format_exc()}',
                error=describe_exception(exc),
            )
        if binding is None:
            return await self._record_event_route_trace(
                event_type=event_type,
                status='failed',
                level='warning',
                binding=event_binding,
                target_type=target_type,
                target_uuid=target_uuid,
                failure_code='processor_not_found',
                reason='Agent target has no runner',
                text=f'Event {event_type} target agent has no runner: {target_uuid}',
            )

        query = getattr(event, '_entry_query', None)
        async with contextlib.AsyncExitStack() as stack:
            altered = None
            if query is not None and query is not admitted_query and target_type == 'agent':
                event, altered, outcome = await self._admit_normal_message(stack, event, event_binding, query)
                if outcome is not None:
                    return outcome
            shared = workflow_parent.sandbox_scope if workflow_parent is not None and target_type == 'agent' else None
            return await self._deliver_runner_event(
                event, adapter, execution_id, event_binding, binding, altered, shared_sandbox=shared
            )

    async def _admit_normal_message(self, stack, event, event_binding, query):
        runtime = query._message_policy
        group = query.launcher_type == provider_session.LauncherTypes.GROUP
        query.message_chain = query.message_chain.model_copy(deep=True)
        item = await stack.enter_async_context(runtime.admit(query))
        if item:
            return event, None, await self._record_policy_drop(event, event_binding, item)
        event = event.model_copy(update={'message_chain': query.message_chain})
        query.message_event.message_chain = query.message_chain
        hook = plugin_events.GroupNormalMessageReceived if group else plugin_events.PersonNormalMessageReceived
        ctx = await self.ap.plugin_connector.emit_event(
            hook(
                launcher_type=query.launcher_type.value,
                launcher_id=query.launcher_id,
                sender_id=query.sender_id,
                query=query,
                message_event=query.message_event,
                message_chain=query.message_chain,
                text_message=str(query.message_chain),
            ),
            query._listener_plugins,
        )
        if ctx.is_prevented_default():
            from ..pipeline import monitoring_helper

            monitoring_helper.mark_plugin_handled(query, ctx)
            if ctx.event.reply_message_chain is not None:
                await runtime.send_command_reply(
                    query, ctx.event.reply_message_chain, handled_by=monitoring_helper.get_handled_by(query)
                )
            return (
                event,
                None,
                await self._record_event_route_trace(
                    event_type=event.type,
                    binding=event_binding,
                    target_type='plugin',
                    status='delivered',
                    target_uuid=monitoring_helper.get_handled_by(query),
                    text=f'{hook.__name__} handled by plugin',
                    details={'hook': 'NormalMessageReceived'},
                ),
            )
        return event, ctx.event.user_message_alter, None

    async def _record_policy_drop(self, event, binding, item):
        query = getattr(event, '_entry_query', None)
        notice = getattr(query, '_policy_drop_notice', None)
        runtime = getattr(query, '_message_policy', None)
        if (
            notice
            and runtime is not None
            and callable(getattr(runtime, 'send_notice', None))
            and callable(getattr(runtime, 'build_notice', None))
        ):
            try:
                await runtime.send_notice(query, runtime.build_notice(query.message_event, notice))
            except Exception as exc:
                await self.logger.warning(f'Failed to send policy drop notice: {exc}')
        reason = policy_schema.drop_reason(self.bot_entity.uuid, binding, item)
        return await self._record_event_route_trace(
            event_type=event.type,
            binding=binding,
            status='discarded',
            failure_code='message_policy',
            details={'policy_layer': reason.split(':', 1)[0], 'policy_item': item.split('.', 1)[1]},
            reason=reason,
            text=reason,
        )

    async def _deliver_runner_event(
        self, event, adapter, execution_id, event_binding, binding, altered, *, shared_sandbox=None
    ):
        target_type = event_binding['target_type']
        target_uuid = event_binding.get('target_uuid')
        event_type = event.type
        envelope = self._eba_event_to_agent_envelope(event, adapter, execution_id)
        if altered is not None:
            if isinstance(altered, str):
                envelope.input = AgentInput(text=altered, contents=[{'type': 'text', 'text': altered}])
            else:
                parts = altered if isinstance(altered, list) else [altered]
                envelope.input = AgentInput(text=''.join(part.text or '' for part in parts), contents=parts)
        if target_type == 'agent' and isinstance(event, platform_events.MessageReceivedEvent):
            envelope.delivery.supports_streaming = True
        if target_type == 'event_processor':
            envelope.data = event.model_dump(mode='json', exclude={'source_platform_object', 'legacy_event'})
            if isinstance(event, platform_events.MessageReceivedEvent):
                # Use the SDK wire format for Source timestamps and nested chains.
                # Pydantic's enclosing event serializer bypasses model_dump overrides.
                envelope.data['message_chain'] = event.message_chain.model_dump()
        from ..telemetry import trace as trace_mod

        # The routing step opens before the Agent runs, so the run nests under it.
        with trace_mod.stage_scope() as route_node:
            try:
                with trace_mod.scope(route_ref=self._route_ref(event_binding, target_type, target_uuid)):
                    # Steering an already running Agent would lose this handoff's sandbox.
                    if (
                        target_type == 'agent'
                        and shared_sandbox is None
                        and not getattr(event, '_langbot_standalone_turn', False)
                        and await self.ap.agent_run_orchestrator.try_claim_steering_from_event(
                            envelope, binding, self.execution_context
                        )
                    ):
                        return await self._record_event_route_trace(
                            event_type=event_type,
                            status='delivered',
                            binding=event_binding,
                            target_type=target_type,
                            target_uuid=target_uuid,
                            text=f'Event {event_type} queued as steering',
                            node=route_node,
                        )
                    from .processing_indicator import processing_indicator

                    reply_type, reply_id = (None, None)
                    if isinstance(event, platform_events.MessageReceivedEvent):
                        reply_type, reply_id, _ = self._infer_reply_target(event)

                    async def _run_agent_stream() -> None:
                        async for _ in self.ap.agent_run_orchestrator.run(
                            envelope,
                            binding,
                            adapter_context={
                                '_delivery_adapter': adapter,
                                '_platform_event': event,
                                '_execution_context': self.execution_context,
                                **({'_sandbox_scope': shared_sandbox} if shared_sandbox is not None else {}),
                                **(
                                    {'_entry_query': event._entry_query}
                                    if target_type == 'agent' and hasattr(event, '_entry_query')
                                    else {}
                                ),
                            },
                        ):
                            # Results are journaled by the orchestrator; platform sends require explicit actions.
                            pass

                    coordinator = getattr(self.ap, 'replica_coordinator', None)
                    if coordinator is not None and coordinator.enabled and target_type == 'agent':
                        legacy_identity = getattr(envelope, 'legacy_identity', None)
                        session_scope = (legacy_identity.session_id if legacy_identity else None) or getattr(
                            envelope, 'conversation_id', None
                        )
                        if session_scope:
                            session_key = build_session_lease_key(
                                self.workspace_uuid,
                                self.bot_entity.uuid,
                                session_scope,
                                envelope.thread_id,
                            )
                            current_task = asyncio.current_task()
                            async with coordinator.hold_lease(
                                LEASE_KIND_SESSION_TURN,
                                session_key,
                                on_lost=(current_task.cancel if current_task is not None else None),
                            ) as held:
                                async with processing_indicator(adapter, reply_type, reply_id):
                                    try:
                                        await _run_agent_stream()
                                    except asyncio.CancelledError:
                                        if held.lost:
                                            self.logger.warning(
                                                f'Fenced direct Agent turn for session {session_scope} '
                                                f'after losing replica lease {held.resource_key} '
                                                f'(token={held.fencing_token})'
                                            )
                                        else:
                                            raise
                        else:
                            async with processing_indicator(adapter, reply_type, reply_id):
                                await _run_agent_stream()
                    else:
                        async with processing_indicator(adapter, reply_type, reply_id):
                            await _run_agent_stream()
            except Exception as exc:
                from ..telemetry.execution import describe_exception

                return await self._record_event_route_trace(
                    event_type=event_type,
                    status='failed',
                    level='error',
                    binding=event_binding,
                    target_type=target_type,
                    target_uuid=target_uuid,
                    failure_code='runner_failed',
                    reason='Agent runner failed',
                    text=f'Failed to run Agent for EBA event {event_type}: {traceback.format_exc()}',
                    error=describe_exception(exc),
                    node=route_node,
                )
            return await self._record_event_route_trace(
                event_type=event_type,
                status='delivered',
                binding=event_binding,
                target_type=target_type,
                target_uuid=target_uuid,
                text=f'Event {event_type} delivered to Agent {target_uuid}',
                node=route_node,
            )

    def resolve_event_pipeline_uuid(
        self,
        adapter: abstract_platform_adapter.AbstractMessagePlatformAdapter,
        launcher_type: str,
        launcher_id: str,
        message_text: str,
        message_element_types: list[str] | None = None,
    ) -> tuple[str | None, bool]:
        """Resolve a pipeline, honoring a trusted per-task adapter override."""

        get_override = getattr(adapter, 'get_pipeline_uuid_override', None)
        if callable(get_override):
            override = get_override()
            if override:
                return str(override), False
        return self.resolve_pipeline_uuid(
            launcher_type,
            launcher_id,
            message_text,
            message_element_types,
        )

    async def _record_discarded_message(
        self,
        launcher_type: provider_session.LauncherTypes,
        launcher_id: str | int,
        sender_id: str | int,
        message_event: platform_events.MessageEvent,
        message_chain: platform_message.MessageChain,
    ) -> None:
        """Record a discarded message in the monitoring system."""
        try:
            if hasattr(message_chain, 'model_dump'):
                message_content = message_chain.model_dump()
            else:
                message_content = str(message_chain)

            from ..pipeline.monitoring_helper import build_monitoring_session_id, extract_sender_name

            sender_name = extract_sender_name(message_event)

            # Use the same session_id format as monitoring_helper.py
            platform = launcher_type.value if hasattr(launcher_type, 'value') else str(launcher_type)
            session_id = build_monitoring_session_id(platform, launcher_id, sender_id)

            await self.ap.monitoring_service.record_message(
                self.execution_context,
                bot_id=self.bot_entity.uuid,
                bot_name=self.bot_entity.name or self.bot_entity.uuid,
                pipeline_id=self.PIPELINE_DISCARD,
                pipeline_name=self.PIPELINE_DISCARD_DISPLAY_NAME,
                message_content=message_content,
                session_id=session_id,
                status='discarded',
                level='info',
                platform=platform,
                user_id=str(sender_id),
                user_name=sender_name,
            )

        except Exception as e:
            await self.logger.error(f'Failed to record discarded message: {e}')

    def _command_body(self, event):
        """Text after the bot's command prefix, or None when the message is not a command."""
        settings = getattr(self.bot_entity, 'command_settings', None) or {}
        if not isinstance(settings, dict) or not settings.get('enabled', True):
            return None
        if isinstance(event, PlatformCommandEvent):
            return f'{event.command_name} {event.command_args}'.strip() or None
        text = self._command_text_from_event(event)
        prefixes = settings.get('prefixes', ['/'])
        if not isinstance(prefixes, list) or not prefixes:
            prefixes = ['/']
        for prefix in sorted((p for p in prefixes if isinstance(p, str) and p), key=len, reverse=True):
            if text and text.startswith(prefix):
                return text[len(prefix) :].strip() or None
        return None

    async def _match_workflow_command(self, event):
        """Return (workflow, trigger, body, args text) for a workflow command trigger, else None."""
        from ..workflow.triggers import triggers_of

        service = getattr(self.ap, 'workflow_service', None)
        if service is None or not isinstance(event, platform_events.MessageReceivedEvent):
            return None
        body = self._command_body(event)
        if not body:
            return None
        name, _, rest = body.partition(' ')
        for workflow in await service.command_workflows(self.execution_context):
            for trigger in triggers_of(workflow, 'command'):
                bots = trigger.get('bots', 'all')
                if name not in (trigger['name'], *(trigger.get('aliases') or [])):
                    continue
                if bots != 'all' and self.bot_entity.uuid not in bots:
                    continue
                return workflow, trigger, body, rest.strip()
        return None

    async def _try_handle_workflow_command(self, event, adapter, node=''):
        """Run a workflow whose command trigger matches; system and plugin commands win first."""
        matched = await self._match_workflow_command(event)
        if matched is None:
            return False
        workflow, trigger, body, rest = matched
        return await self._run_workflow_command(event, adapter, workflow, trigger, body, rest, node)

    async def _run_workflow_command(self, event, adapter, workflow, trigger, body, rest, node):
        from ..telemetry import trace as trace_mod
        from ..workflow.triggers import parse_command_args

        trace_mod.admit()
        query = getattr(event, '_entry_query', None)
        runtime = getattr(query, '_message_policy', None)
        binding = {
            **(getattr(event, '_selected_route', None) or {}),
            'id': f'command:{trigger["name"]}',
            'target_type': 'workflow',
            'target_uuid': workflow['uuid'],
        }

        async def answer(text):
            chain = platform_message.MessageChain([platform_message.Plain(text=text)])
            if runtime is not None:
                await runtime.send_command_reply(query, chain, handled_by=f'command:{trigger["name"]}')
            else:
                await adapter.reply_message(message_source=event.to_legacy_event(), message=chain, quote_origin=False)

        if trigger.get('admin_only'):
            is_admin = await self.ap.cmd_mgr.is_admin(
                self.execution_context.workspace_uuid, self.bot_entity.uuid, 'person', event.sender.id, event.sender.id
            )
            if not is_admin:
                settings = getattr(self.bot_entity, 'command_settings', None) or {}
                if settings.get('denied_reply', 'silent') == 'notice':
                    await answer(t('Permission denied'))
                return True
        args, missing = parse_command_args(trigger, rest)
        if missing:
            usage = ' '.join(f'<{arg["name"]}>' for arg in trigger.get('args') or [])
            await answer(t('Usage: /{command} {usage}', command=trigger['name'], usage=usage))
            return True
        async with self._admit_command(query, body) as item:
            if item:
                return await self._record_policy_drop(event, binding, item)
            return await self._dispatch_eba_workflow(
                event,
                adapter,
                binding,
                query=query,
                node=node or None,
                command={'args': args, 'start': trigger.get('start')},
            )

    async def run_triggered_workflow(self, workflow, trigger_type, data, target=None, start=None):
        """Run a schedule or webhook trigger through this bot; replies go to ``target``."""
        from ..workflow.entities import MessageContext
        from ..workflow.operations import platform_session
        from ..workflow.runtime import WorkflowRuntime

        await self.assert_execution_active()

        async def reply_sender(chain, quote):
            if target is None:
                raise ValueError('Nothing to reply to here; use the send step')
            await self.adapter.send_message(target['type'], target['id'], chain)

        runtime = WorkflowRuntime(self.execution_context, reply_sender, self.adapter.send_message)
        runtime.platform_session = platform_session(
            bot_uuid=self.bot_entity.uuid,
            context={
                'delivery': {
                    'surface': 'platform',
                    'reply_target': {
                        'target_type': target['type'],
                        'target_id': target['id'],
                        **({'group_id': target['id']} if target['type'] == 'group' else {}),
                    }
                    if target
                    else {},
                }
            },
        )
        payload = data.get('payload') if isinstance(data.get('payload'), dict) else {}
        message_context = MessageContext(
            message_id='',
            message_content=str(payload.get('text', '')) if trigger_type == 'webhook' else '',
            sender_id='',
            platform=type(self.adapter).__name__,
            conversation_id=target['id'] if target else '',
            is_group=bool(target and target['type'] == 'group'),
            group_id=target['id'] if target and target['type'] == 'group' else None,
        )
        return await self.ap.workflow_service.execute_workflow(
            self.execution_context,
            workflow['uuid'],
            trigger_type=trigger_type,
            trigger_data=data,
            message_context=message_context,
            session_id=f'{target["type"]}_{target["id"]}' if target else trigger_type,
            runtime=runtime,
            start=start,
        )

    def _workflow_platform_context(self, event, adapter) -> dict[str, typing.Any]:
        """Event targets frozen like an Agent envelope, without rendering the message input."""
        target_type, target_id, metadata = self._infer_reply_target(event)
        actor = self._infer_actor_context(event)
        subject = self._infer_subject_context(event)
        return {
            'event_type': event.type,
            'data': self._compact_event_data(event),
            'actor': actor.model_dump(mode='json') if actor else None,
            'subject': subject.model_dump(mode='json') if subject else None,
            'delivery': {
                'surface': 'platform',
                'reply_target': {
                    'target_type': target_type,
                    'target_id': target_id,
                    'message_id': getattr(event, 'message_id', None),
                    **metadata,
                },
                'platform_capabilities': {
                    'adapter': adapter.__class__.__name__,
                    'event_type': event.type,
                    'supported_apis': self._get_adapter_supported_apis(adapter),
                },
            },
        }

    async def _reply_to_workflow_event(self, runtime, chain, quote):
        """Answer an event the way Agents do: some platforms need the event's own credential."""
        from ..agent.runner.platform_tools import execute_platform_tool

        session = runtime.platform_session
        context = session['authorization']['platform_context']
        target = context['delivery']['reply_target']
        text = ''.join(part.text for part in chain if isinstance(part, platform_message.Plain))
        if quote and target.get('message_id'):
            chain = platform_message.MessageChain(
                [
                    platform_message.Quote(
                        id=target['message_id'],
                        group_id=target.get('group_id'),
                        sender_id=(context.get('actor') or {}).get('actor_id'),
                        target_id=target.get('target_id'),
                        origin=platform_message.MessageChain([]),
                    ),
                    *chain,
                ]
            )
        await execute_platform_tool(
            self.ap, self.execution_context, session, 'event_reply', {'text': text or '[message]'}, message_chain=chain
        )

    async def _record_workflow_conversation(self, event, workflow, message, kind, chat, runtime, failed=False):
        """Put what was said into the message records, like a Chat does."""
        from ..persistence.session_summary_contract import build_monitoring_session_id

        service = getattr(self.ap, 'monitoring_service', None)
        if service is None or not chat:
            return
        shared = {
            'bot_id': self.bot_entity.uuid,
            'bot_name': self.bot_entity.name or self.bot_entity.uuid,
            'pipeline_id': workflow['uuid'],
            'pipeline_name': workflow['name'],
            'session_id': build_monitoring_session_id(kind, chat, message.sender_id or None),
            'platform': kind,
            'user_id': message.sender_id or None,
            'user_name': message.sender_name or None,
            'handled_by': f'workflow:{workflow["uuid"]}',
            'run_id': runtime.run_id,
        }
        try:
            parent = None
            if not runtime.recorded:
                parent = await service.record_message(
                    self.execution_context,
                    message_content=event.message_chain.model_dump(),
                    status='error' if failed else 'success',
                    **shared,
                )
            for chain in runtime.replies:
                await service.record_message(
                    self.execution_context,
                    message_content=chain.model_dump(),
                    role='assistant',
                    parent_message_id=parent,
                    **shared,
                )
        except Exception as exc:
            await self.logger.warning(f'Failed to record a workflow conversation: {exc}')

    async def _call_from_workflow(
        self, runtime, event, adapter, binding, kind, target, text, deliver, dispatch
    ) -> dict[str, typing.Any]:
        """Run a processor for a workflow step and return what it answered."""
        from ..workflow.runtime import WorkflowRuntime

        if kind == 'event_processor':
            # It acts on the event itself and has no answer to pass on.
            outcome = await self._dispatch_eba_event_to_processor(
                event, adapter, event_binding={**binding, 'target_type': kind, 'target_uuid': target}
            )
            if outcome and outcome.get('status') == 'failed':
                raise ValueError(outcome.get('reason') or 'The plugin processor failed')
            return {'text': ''}
        if kind == 'workflow':
            collected: list[platform_message.MessageChain] = []

            async def collect(chain, quote):
                collected.append(chain)

            child = WorkflowRuntime(
                self.execution_context, runtime.reply_sender if deliver else collect, runtime.target_sender
            )
            child.depth = runtime.depth + 1
            child.sandbox_scope = runtime.sandbox_scope
            for name in ('platform_session', 'envelope'):
                setattr(child, name, getattr(runtime, name))
            child.pause, child.idle = runtime.pause, runtime.idle
            child.delivery = runtime.delivery if deliver else None
            child.call = lambda *args: self._call_from_workflow(child, event, adapter, binding, *args, dispatch)
            child.dispatch = lambda handoff: dispatch(child, handoff)
            child.message = runtime.message.model_copy(update={'message_content': text})
            await self.ap.workflow_service.execute_workflow(
                self.execution_context,
                target,
                trigger_type='workflow',
                message_context=child.message,
                session_id=runtime.session_id,
                user_id=runtime.user_id,
                runtime=child,
            )
            if deliver:
                runtime.replies.extend(child.replies)
            answers = child.replies if deliver else collected
        elif kind == 'chat':
            answers = await self._run_chat(event, adapter, target, text, deliver)
            # The Chat records the message, and the answers it sends itself.
            runtime.recorded = True
        else:
            raise ValueError('Unsupported processor')
        return {
            'text': '\n'.join(
                filter(
                    None,
                    (
                        ''.join(part.text for part in chain if isinstance(part, platform_message.Plain))
                        for chain in answers
                    ),
                )
            )
        }

    async def _run_chat(self, event, adapter, pipeline_uuid, text, deliver, timeout=300):
        """Run a message through a Chat and wait; its answers are sent only when ``deliver`` is set."""
        from ..telemetry import execution as telemetry_execution
        from ..workflow.delivery import ChatAnswers

        if not isinstance(event, platform_events.MessageReceivedEvent):
            raise ValueError('A chat can only answer a received message')
        if not await self._pipeline_target_exists(pipeline_uuid):
            raise ValueError('The chat was not found')
        forwarded = event.model_copy()
        if text:
            forwarded.message_chain = platform_message.MessageChain([platform_message.Plain(text=text)])
        legacy = forwarded.to_legacy_event()
        is_group = isinstance(legacy, platform_events.GroupMessage)
        launcher_id = legacy.group.id if is_group else legacy.sender.id
        if hasattr(adapter, 'get_launcher_id'):
            launcher_id = adapter.get_launcher_id(legacy) or launcher_id
        answers = ChatAnswers(adapter, deliver)
        query = await self.ap.query_pool.add_query(
            bot_uuid=self.bot_entity.uuid,
            launcher_type=provider_session.LauncherTypes.GROUP if is_group else provider_session.LauncherTypes.PERSON,
            launcher_id=launcher_id,
            sender_id=legacy.sender.id,
            message_event=legacy,
            message_chain=legacy.message_chain,
            adapter=adapter,
            pipeline_uuid=pipeline_uuid,
            routed_by_rule=True,
            variables={'_cli_run_status': 'failed', **telemetry_execution.handoff(self.ap)},
            execution_context=self.execution_context,
        )
        # add_query does not yield after enqueueing, so nothing runs before this.
        completed = asyncio.Event()
        object.__setattr__(query, '_completion_event', completed)
        # The workflow's message was admitted by the bot already.
        object.__setattr__(query, '_workflow_admitted', True)
        object.__setattr__(query, '_answer_collected', not deliver)
        object.__setattr__(query, 'adapter', answers)
        try:
            await asyncio.wait_for(completed.wait(), timeout)
        except asyncio.TimeoutError as exc:
            raise ValueError(f'The chat did not finish within {timeout} seconds') from exc
        if query.variables.get('_cli_run_status') != 'completed' and not answers.chains:
            raise ValueError(str(query.variables.get('_cli_run_error') or 'The chat did not answer'))
        return answers.chains

    async def _dispatch_workflow_listener(self, event, adapter, workflow_uuid):
        """Run a workflow alongside the processor that handles this event."""
        from ..workflow.triggers import accepts_event

        workflow = await self.ap.workflow_service.get_workflow(self.execution_context, workflow_uuid)
        if not workflow or not accepts_event(workflow, event.type):
            return None
        return await self._dispatch_eba_workflow(
            event,
            adapter,
            {
                'id': f'workflow_listener:{workflow_uuid}',
                'target_type': 'workflow',
                'target_uuid': workflow_uuid,
                'event_pattern': event.type,
            },
            listening=True,
        )

    async def _dispatch_eba_workflow(
        self,
        event,
        adapter,
        binding,
        query=None,
        altered=None,
        node=None,
        command=None,
        listening=False,
        *,
        workflow_parent=None,
    ):
        from ..api.http.service.workflow import WorkflowExecutionFailedError
        from ..telemetry import trace as trace_mod
        from ..workflow.entities import MessageContext
        from ..workflow.operations import platform_session
        from ..workflow.runtime import WorkflowRuntime
        from ..workflow.triggers import accepts_event
        from .processing_indicator import processing_indicator

        target_uuid = binding.get('target_uuid')
        failure_code = None
        reason = None
        is_message = isinstance(event, platform_events.MessageReceivedEvent)
        workflow = await self.ap.workflow_service.get_workflow(self.execution_context, target_uuid)
        if not workflow:
            failure_code, reason = 'processor_not_found', 'Workflow not found'
        elif command is None and not accepts_event(workflow, event.type):
            failure_code, reason = 'processor_incompatible', 'Workflow has no trigger for this event'
        if failure_code is None:
            reply_type, reply_id, _ = self._infer_reply_target(event)
            person = getattr(event, 'user', None) or getattr(event, 'user_id', None)
            if not reply_id and person:
                # Friend and feedback events have no chat; answer the person.
                reply_type, reply_id = 'person', str(getattr(person, 'id', person))

            async def reply_sender(chain, quote):
                if not is_message:
                    if not reply_type or not reply_id:
                        raise ValueError('This event has no reply destination')
                    await self._reply_to_workflow_event(runtime, chain, quote)
                    return
                if query is None:
                    await adapter.reply_message(event.to_legacy_event(), chain, quote_origin=quote)
                    return
                from ..agent.runner.reply_stream import apply_normal_message_responded

                # Same order as the Agent reply path: plugins see the raw reply
                # first, then the outbound policy shapes what is delivered.
                chain = await apply_normal_message_responded(query, chain)
                if chain is None:
                    return 'plugin_prevented'
                policy = query._message_policy
                chain = await policy.prepare_reply_chain(query, chain)
                if chain is None:
                    return 'outbound_block'
                await adapter.reply_message(
                    message_source=query.message_event, message=chain, quote_origin=quote or policy.quote_origin
                )

            runtime = WorkflowRuntime(self.execution_context, reply_sender, adapter.send_message)
            if workflow_parent is not None:
                runtime.depth = workflow_parent.depth + 1
                runtime.sandbox_scope = workflow_parent.sandbox_scope
            runtime.platform_session = platform_session(
                bot_uuid=self.bot_entity.uuid,
                context=self._workflow_platform_context(event, adapter),
            )
            target = runtime.platform_session['authorization']['platform_context']['delivery']['reply_target']
            if not target.get('target_id'):
                target.update(target_type=reply_type, target_id=reply_id)

            async def dispatch(parent, handoff):
                if not is_message:
                    raise ValueError('Handoff requires a message')
                forwarded = event.model_copy()
                if 'text' in handoff and handoff['text'] is not None:
                    if query is None:
                        raise ValueError('Cannot filter replacement text without the original message policy')
                    verdict = await query._message_policy.filter_inbound(query, handoff['text'])
                    if not verdict.allowed:
                        raise ValueError(verdict.user_notice or 'The bot content filter blocked the handoff message')
                    text = verdict.text if verdict.rewritten else handoff['text']
                    forwarded.message_chain = platform_message.MessageChain([platform_message.Plain(text=text)])
                target = 'pipeline' if handoff['target_type'] == 'chat' else handoff['target_type']
                if query is not None and target == 'pipeline':
                    object.__setattr__(query, '_workflow_admitted', True)
                outcome = await self._dispatch_eba_event_to_processor(
                    forwarded,
                    adapter,
                    event_binding={**binding, 'target_type': target, 'target_uuid': handoff['target_uuid']},
                    admitted_query=query,
                    workflow_parent=parent,
                )
                if outcome.get('status') == 'failed':
                    raise ValueError(outcome.get('reason') or 'Workflow handoff failed')

            runtime.dispatch = lambda handoff: dispatch(runtime, handoff)
            runtime.envelope = lambda: self._eba_event_to_agent_envelope(event, adapter)
            if is_message:
                runtime.delivery = {
                    '_delivery_adapter': adapter,
                    '_platform_event': event,
                    **({'_entry_query': query} if query is not None else {}),
                }

            async def call(kind, target, text, deliver):
                return await self._call_from_workflow(
                    runtime, event, adapter, binding, kind, target, text, deliver, dispatch
                )

            runtime.call = call
            if altered is not None and not isinstance(altered, str):
                parts = altered if isinstance(altered, list) else [altered]
                altered = ''.join(part.text or '' for part in parts)
            sender = next(
                (
                    getattr(event, name)
                    for name in ('sender', 'member', 'user', 'editor', 'operator', 'inviter')
                    if getattr(event, name, None)
                ),
                None,
            )
            if sender is None and getattr(event, 'user_id', None):
                sender = platform_entities.User(id=event.user_id)
            message_context = MessageContext(
                message_id=str(getattr(event, 'message_id', '')),
                message_content=altered
                if altered is not None
                else ''.join(
                    part.text
                    for part in getattr(event, 'message_chain', None) or getattr(event, 'new_content', None) or []
                    if isinstance(part, platform_message.Plain)
                ),
                sender_id=str(getattr(sender, 'id', '')),
                sender_name=getattr(sender, 'nickname', '') or '',
                platform=type(adapter).__name__,
                conversation_id=reply_id or '',
                is_group=reply_type == 'group',
                group_id=reply_id if reply_type == 'group' else None,
            )
            runtime.message = message_context
            try:
                with trace_mod.scope(route_ref=self._route_ref(binding)):
                    indicator = contextlib.AsyncExitStack()

                    async def show_processing():
                        if not listening:
                            await indicator.enter_async_context(processing_indicator(adapter, reply_type, reply_id))

                    @contextlib.asynccontextmanager
                    async def idle():
                        # The bot is not busy while it waits for someone, and takes other events.
                        await indicator.aclose()
                        event_waiting.release()
                        yield
                        await show_processing()

                    runtime.idle = idle
                    async with indicator:
                        await show_processing()
                        await self.ap.workflow_service.execute_workflow(
                            self.execution_context,
                            target_uuid,
                            trigger_type='command' if command else 'message' if is_message else 'event',
                            trigger_data={
                                **event.model_dump(mode='json', exclude={'source_platform_object', 'legacy_event'}),
                                **({'args': command['args']} if command else {}),
                            },
                            message_context=message_context,
                            session_id=f'{reply_type}_{reply_id}',
                            user_id=message_context.sender_id,
                            runtime=runtime,
                            start=command.get('start') if command else None,
                        )
            except WorkflowExecutionFailedError as exc:
                failure_code, reason = 'runner_failed', str(exc)
            if is_message and not listening and not runtime.depth:
                await self._record_workflow_conversation(
                    event, workflow, message_context, reply_type, reply_id, runtime, failed=failure_code is not None
                )
        return await self._record_event_route_trace(
            event_type=event.type,
            status='failed' if failure_code else 'delivered',
            level='warning' if failure_code else 'info',
            binding=binding,
            target_type='workflow',
            node=node,
            details={
                'route_ref': self._route_ref(binding),
                **({'handoff': runtime.handoff} if failure_code is None and runtime.handoff else {}),
            },
            target_uuid=target_uuid,
            failure_code=failure_code,
            reason=reason,
            text=reason or f'Event {event.type} delivered to Workflow {target_uuid}',
        )

    async def _handle_legacy_message_event(
        self,
        event: platform_events.FriendMessage | platform_events.GroupMessage,
        adapter: abstract_platform_adapter.AbstractMessagePlatformAdapter,
        pipeline_uuid_override: str | None = None,
        routed_by_event_binding: bool = False,
        variables: dict[str, typing.Any] | None = None,
        route_id: str | None = None,
    ) -> None:
        await self.assert_execution_active()
        is_group_message = isinstance(event, platform_events.GroupMessage)
        launcher_kind = 'group' if is_group_message else 'person'
        launcher_type = (
            provider_session.LauncherTypes.GROUP if is_group_message else provider_session.LauncherTypes.PERSON
        )
        launcher_id = event.group.id if is_group_message else event.sender.id
        sender_id = event.sender.id

        image_components = [
            component for component in event.message_chain if isinstance(component, platform_message.Image)
        ]

        await self.logger.debug(
            f'{event.message_chain}',
            images=image_components,
            message_session_id=f'{launcher_kind}_{launcher_id}',
        )

        skip_pipeline = False
        if hasattr(self.ap, 'webhook_pusher') and self.ap.webhook_pusher:
            if is_group_message:
                skip_pipeline = await self.ap.webhook_pusher.push_group_message(
                    self.execution_context,
                    event,
                    self.bot_entity.uuid,
                    adapter.__class__.__name__,
                )
            else:
                skip_pipeline = await self.ap.webhook_pusher.push_person_message(
                    self.execution_context,
                    event,
                    self.bot_entity.uuid,
                    adapter.__class__.__name__,
                )

        if skip_pipeline:
            await self.logger.info(f'Pipeline skipped for {launcher_kind} message due to webhook response')
            return

        if hasattr(adapter, 'get_launcher_id'):
            custom_launcher_id = adapter.get_launcher_id(event)
            if custom_launcher_id:
                launcher_id = custom_launcher_id

        if pipeline_uuid_override is None:
            pipeline_uuid = None
            routed_by_rule = False
        else:
            pipeline_uuid = pipeline_uuid_override
            routed_by_rule = routed_by_event_binding

        if pipeline_uuid == self.PIPELINE_DISCARD:
            await self.logger.info(f'{launcher_kind.title()} message discarded by routing rule')
            await self._record_discarded_message(
                launcher_type,
                launcher_id,
                sender_id,
                event,
                event.message_chain,
            )
            return

        await self.ap.msg_aggregator.add_message(
            bot_uuid=self.bot_entity.uuid,
            launcher_type=launcher_type,
            launcher_id=launcher_id,
            sender_id=sender_id,
            message_event=event,
            message_chain=event.message_chain,
            adapter=adapter,
            pipeline_uuid=pipeline_uuid,
            routed_by_rule=routed_by_rule,
            variables=variables,
            execution_context=self.execution_context,
            route_id=route_id,
        )
        if hasattr(event, '_entry_query'):
            object.__setattr__(event._entry_query, '_handed_to_messaging', True)

    async def _handle_interaction_submission(
        self,
        event: platform_events.InteractionCallbackEvent,
        adapter: abstract_platform_adapter.AbstractMessagePlatformAdapter,
        execution_id: str | None = None,
    ) -> None:
        """Validate a callback and wake the Runner waiting in the original run."""
        del execution_id
        manager = self.ap.agent_run_orchestrator.interaction_manager
        target_type = event.target_type
        target_id = event.target_id
        conversation_id = f'{target_type}_{target_id}' if target_type and target_id else None
        submission: dict[str, typing.Any] = {
            'action_id': event.action_id,
            'values': event.values,
        }
        for ref_name in ('action_ref', 'field_ref', 'option_ref'):
            value = event.raw_submission.get(ref_name)
            if value is not None:
                submission[ref_name] = value

        try:
            record = await manager.consume_callback(
                callback_token=event.callback_token,
                submission=submission,
                bot_id=self.bot_entity.uuid,
                conversation_id=conversation_id,
                actor_id=event.actor_id,
            )
        except InteractionAlreadySubmittedError:
            return
        except InteractionExpiredError:
            stale = await manager.store.get_by_callback_token(event.callback_token)
            delivery_result = stale.get('delivery_result') if stale else None
            if isinstance(delivery_result, dict) and callable(getattr(adapter, 'update_interaction', None)):
                try:
                    handle = InteractionHandle.model_validate(delivery_result)
                    handle.context.setdefault('request', stale.get('request') or {})
                    if stale.get('status_reason') == ORPHANED_REASON:
                        if (
                            stale.get('workspace_id') != self.workspace_uuid
                            or stale.get('bot_id') != self.bot_entity.uuid
                            or stale.get('conversation_id') != conversation_id
                            or stale.get('actor_id') not in (None, event.actor_id)
                        ):
                            return
                        locale = await get_workspace_language(self.ap, self.workspace_uuid)
                        handle.context['request'] = _interrupted_request(stale['request'], locale)
                    handle.context['callback_context'] = event.callback_context
                    await adapter.update_interaction(handle, 'expired')
                except Exception as exc:
                    await self.logger.warning(f'Failed to invalidate stale interaction card: {exc}')
            return

        if not manager.wake_waiter(record, event.actor_id, event.callback_context):
            delivery_result = record.get('delivery_result')
            if isinstance(delivery_result, dict) and callable(getattr(adapter, 'update_interaction', None)):
                try:
                    handle = InteractionHandle.model_validate(delivery_result)
                    handle.context.setdefault('request', record.get('request') or {})
                    handle.context['callback_context'] = event.callback_context
                    await adapter.update_interaction(handle, 'cancelled')
                except Exception as exc:
                    await self.logger.warning(f'Failed to invalidate orphaned interaction card: {exc}')

    async def _pipeline_target_exists(self, pipeline_uuid: str | None) -> bool:
        """Whether a bound Pipeline target still exists in this Workspace.

        The loaded Pipeline answers the common case; only a miss falls back to
        the database, so a Pipeline being reloaded is never reported missing.
        """
        pipeline_uuid = str(pipeline_uuid or '').strip()
        if not pipeline_uuid:
            return False
        try:
            if await self.ap.pipeline_mgr.get_pipeline_by_uuid(self.execution_context, pipeline_uuid) is not None:
                return True
            return await self.ap.pipeline_service.get_pipeline(self.execution_context, pipeline_uuid) is not None
        except Exception:
            # An inconclusive lookup keeps the previous delivery behaviour.
            return True

    async def _dispatch_eba_message_to_pipeline(
        self,
        event: platform_events.EBAEvent,
        adapter: abstract_platform_adapter.AbstractMessagePlatformAdapter,
        pipeline_uuid: str | None = None,
        routed_by_event_binding: bool = False,
        route_id: str | None = None,
    ) -> None:
        if not isinstance(event, platform_events.MessageReceivedEvent):
            event_type = getattr(event, 'type', None) or event.__class__.__name__
            await self.logger.warning(f'Event {event_type} cannot be dispatched to legacy Pipeline')
            return

        legacy = event.to_legacy_event()
        if hasattr(event, '_entry_query'):
            object.__setattr__(legacy, '_entry_query', event._entry_query)
        await self._handle_legacy_message_event(
            legacy,
            adapter,
            pipeline_uuid_override=pipeline_uuid,
            variables={'_standalone_turn': True} if getattr(event, '_langbot_standalone_turn', False) else None,
            routed_by_event_binding=routed_by_event_binding,
            route_id=route_id,
        )

    async def initialize(self):
        from ..telemetry.platform import observe_adapter

        observe_adapter(self.ap, self.execution_context, self.adapter)

        def tenant_scoped_listener(listener, *, inbound=False):
            @functools.wraps(listener)
            async def wrapped(*args, **kwargs):
                if inbound and self.adapter.__class__.__name__ != 'WebSocketAdapter':
                    try:
                        await self.ap.workspace_service.record_inbound(self.workspace_uuid)
                    except Exception as exc:
                        logging.getLogger(__name__).warning(
                            'Workspace inbound timestamp write failed: %s', type(exc).__name__
                        )
                with language_scope(await get_workspace_language(self.ap, self.workspace_uuid)):
                    tenant_scope = getattr(self.ap.persistence_mgr, 'tenant_scope', None)
                    cloud_runtime = (
                        getattr(
                            getattr(self.ap.persistence_mgr, 'mode', None),
                            'value',
                            None,
                        )
                        == 'cloud_runtime'
                    )
                    if cloud_runtime:
                        if not callable(tenant_scope):
                            raise RuntimeError('Cloud platform callbacks require a tenant scope')
                        async with tenant_scope(self.workspace_uuid):
                            return await listener(*args, **kwargs)
                    return await listener(*args, **kwargs)

            return wrapped

        def event_listener(listener):
            scoped = tenant_scoped_listener(listener, inbound=True)

            async def handle(*args, **kwargs):
                return await event_waiting.handle(lambda: scoped(*args, **kwargs), self._waiting_events)

            return handle

        def websocket_pipeline_uuid(event, adapter):
            if adapter.__class__.__name__ != 'WebSocketAdapter':
                return None
            value = getattr(event, '_langbot_pipeline_uuid', None)
            return value if isinstance(value, str) and value else None

        async def on_friend_message(
            event: platform_events.FriendMessage,
            adapter: abstract_platform_adapter.AbstractMessagePlatformAdapter,
        ):
            pipeline_uuid = websocket_pipeline_uuid(event, adapter)
            if pipeline_uuid:
                await self._handle_legacy_message_event(event, adapter, pipeline_uuid_override=pipeline_uuid)
                return
            await self._handle_platform_event(self._legacy_message_to_eba_event(event, adapter), adapter)

        async def on_group_message(
            event: platform_events.GroupMessage,
            adapter: abstract_platform_adapter.AbstractMessagePlatformAdapter,
        ):
            pipeline_uuid = websocket_pipeline_uuid(event, adapter)
            if pipeline_uuid:
                await self._handle_legacy_message_event(event, adapter, pipeline_uuid_override=pipeline_uuid)
                return
            await self._handle_platform_event(self._legacy_message_to_eba_event(event, adapter), adapter)

        get_supported_events = getattr(self.adapter, 'get_supported_events', None)
        supported_events: list[str] = []
        if callable(get_supported_events):
            try:
                supported_events = list(get_supported_events() or [])
            except Exception:
                supported_events = []

        # EBA adapters emit MessageReceivedEvent directly. Registering both
        # entry paths would process each native message twice because these
        # adapters also expose legacy conversion for compatibility consumers.
        if 'message.received' not in supported_events:
            self.adapter.register_listener(
                platform_events.FriendMessage,
                event_listener(on_friend_message),
            )
            self.adapter.register_listener(
                platform_events.GroupMessage,
                event_listener(on_group_message),
            )

        # Register feedback listener (only effective on adapters that support it)
        async def on_feedback(
            event: platform_events.FeedbackEvent,
            adapter: abstract_platform_adapter.AbstractMessagePlatformAdapter,
        ):
            try:
                await self.assert_execution_active()
                pipeline_id = self.get_pipeline_target_for_event_type('message.received') or ''
                pipeline_name = ''
                if pipeline_id:
                    pipeline = await self.ap.pipeline_service.get_pipeline(
                        self.execution_context,
                        pipeline_id,
                    )
                    pipeline_name = pipeline.get('name', '') if pipeline else ''

                await self.ap.monitoring_service.record_feedback(
                    self.execution_context,
                    feedback_id=event.feedback_id,
                    feedback_type=event.feedback_type,
                    feedback_content=event.feedback_content,
                    inaccurate_reasons=event.inaccurate_reasons,
                    bot_id=self.bot_entity.uuid,
                    bot_name=self.bot_entity.name,
                    pipeline_id=pipeline_id,
                    pipeline_name=pipeline_name,
                    session_id=event.session_id,
                    message_id=event.message_id,
                    stream_id=event.stream_id,
                    user_id=event.user_id,
                    platform=adapter.__class__.__name__,
                )
                await self.logger.info(
                    f'Recorded feedback: feedback_id={event.feedback_id}, type={event.feedback_type}'
                )
            except Exception:
                await self.logger.error(f'Failed to record feedback: {traceback.format_exc()}')

        self.adapter.register_listener(platform_events.FeedbackEvent, tenant_scoped_listener(on_feedback, inbound=True))

        async def on_eba_event(
            event: platform_events.EBAEvent,
            adapter: abstract_platform_adapter.AbstractMessagePlatformAdapter,
        ):
            await self._handle_platform_event(event, adapter)

        self.adapter.register_listener(
            platform_events.EBAEvent,
            event_listener(on_eba_event),
        )
        if isinstance(self.adapter, PlatformCommandRegistrar):

            async def sync_commands():
                try:
                    await self.ap.bot_service.sync_platform_commands(self.execution_context, self.bot_entity.uuid)
                except Exception as exc:
                    await self.logger.warning(f'Platform command synchronization failed: {type(exc).__name__}')

            settings = self.bot_entity.command_settings or {}
            self.adapter.configure_platform_commands(
                settings.get('prefixes', ['/'])[0], tenant_scoped_listener(sync_commands)
            )

    def _observe_alert(
        self, *, error_type: str | None = None, error_message: str | None = None, recovered: bool = False
    ) -> None:
        """Report adapter crashes and restarts to Workspace alerts."""

        alert_service = getattr(self.ap, 'alert_service', None)
        bot_entity = getattr(self, 'bot_entity', None)
        if alert_service is None or bot_entity is None:
            return
        workspace_uuid = getattr(self.execution_context, 'workspace_uuid', None)
        try:
            if recovered:
                alert_service.observe_recovery(workspace_uuid, 'bot_offline', bot_entity.uuid)
            else:
                alert_service.observe_failure(
                    workspace_uuid,
                    'bot_offline',
                    bot_entity.uuid,
                    getattr(bot_entity, 'name', None) or bot_entity.uuid,
                    error_type=error_type,
                    error_message=error_message,
                )
        except Exception:
            pass

    def adapter_reconnecting(self, adapter):
        if self._shutdown_started or self.adapter is not adapter or self.adapter_status not in ('running', 'starting'):
            return
        self.adapter_status = 'retrying'
        self.task_context.set_current_action('Retrying...')
        self.last_adapter_error = 'connection lost'
        self._observe_alert(error_type='ConnectionError', error_message=self.last_adapter_error)

    def adapter_connected(self, adapter):
        if self._shutdown_started or self.adapter is not adapter or self.adapter_status not in ('starting', 'retrying'):
            return
        self.adapter_status = 'running'
        self.task_context.set_current_action('Running...')
        self._observe_alert(recovered=True)

    async def run(self):
        # run_async may return while adapter-owned listeners are still active.
        if self.task_wrapper is not None or self._shutdown_started:
            return

        async def supervise():
            delay = 5
            retry = False
            while self.enable and not self._shutdown_started:
                try:
                    if retry:
                        await asyncio.wait_for(self.adapter.kill(), timeout=15)
                        self.adapter = self.ap.platform_mgr._create_adapter(self.bot_entity, self.logger)
                        if hasattr(self.adapter, 'bind_runtime'):
                            self.adapter.bind_runtime(self)
                        await self.initialize()
                    self.adapter_status = 'starting'
                    self.task_context.set_current_action('Starting...')
                    listener = asyncio.create_task(self.adapter.run_async())
                    try:
                        window = None if getattr(self.adapter, 'startup_returns_when_connected', False) else 30
                        done, _ = await asyncio.wait({listener}, timeout=window)
                        if done:
                            await listener
                        if self.adapter_status == 'starting':
                            self.adapter_connected(self.adapter)
                        if retry and self.adapter_status == 'running':
                            await self.logger.info('Platform adapter recovered.')
                        delay = 5
                        await listener
                        if window is not None:
                            self.task_context.set_current_action('Exited.')
                    finally:
                        if not listener.done():
                            listener.cancel()
                            await asyncio.gather(listener, return_exceptions=True)
                    return
                except Exception as exc:
                    message = bot_error_message(exc, self.bot_entity.adapter_config)
                    self.last_adapter_error = f'{type(exc).__name__}: {message}'
                    self._observe_alert(error_type=type(exc).__name__, error_message=message)
                    logging.getLogger(__name__).error(
                        'Adapter %s failed in workspace %s: %s',
                        self.bot_entity.uuid,
                        self.workspace_uuid,
                        self.last_adapter_error,
                        exc_info=(RuntimeError, RuntimeError(message), exc.__traceback__),
                    )
                    await self.logger.error(f'平台适配器运行出错:\n{self.last_adapter_error}')
                    if isinstance(exc, platform_errors.AdapterConfigurationError):
                        self.adapter_status = 'exited_with_error'
                        self.task_context.set_current_action('Exited with error.')
                        return
                    self.adapter_status = 'retrying'
                    self.task_context.set_current_action('Retrying...')
                    wait = random.uniform(0.8 * delay, delay)
                    await self.logger.warning(f'Retrying platform adapter in {wait:.1f}s.')
                    await asyncio.sleep(wait)
                    delay = min(300, delay * 2)
                    retry = True

        async def exception_wrapper():
            try:
                await supervise()
            except asyncio.CancelledError:
                self.task_context.set_current_action('Exited.')
                raise

        self.adapter_status = 'starting'
        self.task_wrapper = self.ap.task_mgr.create_task(
            exception_wrapper(),
            kind='platform-adapter',
            name=f'platform-adapter-{self.adapter.__class__.__name__}',
            context=self.task_context,
            scopes=[
                core_entities.LifecycleControlScope.APPLICATION,
                core_entities.LifecycleControlScope.PLATFORM,
            ],
            instance_uuid=self.execution_context.instance_uuid,
            workspace_uuid=self.execution_context.workspace_uuid,
            placement_generation=self.execution_context.placement_generation,
        )

    async def shutdown(self):
        async with self._shutdown_lock:
            if self._shutdown_complete:
                return

            self._shutdown_started = True
            wrapper = self.task_wrapper
            self.task_wrapper = None
            for task in tuple(self._waiting_events):
                task.cancel()
            try:
                if wrapper is not None:
                    self.ap.task_mgr.cancel_task(wrapper.id)
                    if wrapper.task is not asyncio.current_task():
                        with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError):
                            await asyncio.wait_for(wrapper.task, timeout=5)
            finally:
                await asyncio.wait_for(self.adapter.kill(), timeout=15)
            self._shutdown_complete = True

    async def pause_for_lease_loss(self):
        """Stop an active stateful adapter without permanently shutting down this bot."""

        async with self._shutdown_lock:
            wrapper = self.task_wrapper
            self.task_wrapper = None
            self.adapter_status = 'standby'
            for task in tuple(self._waiting_events):
                task.cancel()
            try:
                if wrapper is not None:
                    self.ap.task_mgr.cancel_task(wrapper.id)
                    if wrapper.task is not asyncio.current_task():
                        with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError):
                            await asyncio.wait_for(wrapper.task, timeout=5)
            finally:
                await asyncio.wait_for(self.adapter.kill(), timeout=15)


_STATELESS_WEBHOOK_ADAPTERS = frozenset(
    {
        'http_bot',
        'web_page_bot',
        'officialaccount',
        'wecom',
        'wecomcs',
        'line',
        'whatsapp',
    }
)


def is_stateless_webhook_adapter(adapter_name: str, adapter_config: dict | None = None) -> bool:
    """Return whether an adapter runs purely over inbound HTTP webhooks.

    Stateless webhook adapters can accept traffic on every Core replica behind
    a load balancer. Stateful adapters (polling, WebSocket, gateway clients)
    default to exclusive single-owner leases; unknown adapters fail closed to
    exclusive ownership so new adapters never double-connect accidentally.
    """

    canonical = canonical_adapter_name(adapter_name)
    cfg = adapter_config if isinstance(adapter_config, dict) else {}
    if canonical in _STATELESS_WEBHOOK_ADAPTERS:
        return True
    if canonical in ('lark', 'qqofficial', 'wecombot'):
        return bool(cfg.get('enable-webhook', False))
    if canonical == 'slack':
        return not bool(cfg.get('socket_mode', False))
    if canonical == 'zalo':
        return cfg.get('connection_mode') == 'webhook'
    return False


# 控制QQ消息输入输出的类
class PlatformManager:
    # ====== 4.0 ======
    ap: app.Application = None

    bots: list[RuntimeBot]

    websocket_proxy_bots: dict[str, RuntimeBot]

    adapter_components: list[engine.Component]

    adapter_dict: dict[str, type[abstract_platform_adapter.AbstractMessagePlatformAdapter]]

    def __init__(self, ap: app.Application = None):
        self.ap = ap
        self._bots_by_key: dict[tuple[str, str, str], RuntimeBot] = {}
        self._bot_keys_by_workspace: dict[
            str,
            set[tuple[str, str, str]],
        ] = {}
        self._bot_keys_by_uuid: dict[str, set[tuple[str, str, str]]] = {}
        self.websocket_proxy_bots = {}
        self.adapter_components = []
        self.adapter_dict = {}
        self._scope_generations: dict[tuple[str, str], int] = {}
        self._proxy_last_accessed: dict[str, float] = {}
        self._runtime_mutation_lock = asyncio.Lock()
        # Submit at most one cold import. Other starts wait on Core, outside
        # the runtime lock, so they can recheck their Bot before submitting.
        self._import_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix='langbot-adapter')
        self._adapter_import: tuple[str, asyncio.Task[None]] | None = None
        self._stopping = False
        self._stateful_bot_supervisors: dict[tuple[str, str, str], asyncio.Task[None]] = {}
        self._public_bot_miss_until: dict[str, float] = {}

    @staticmethod
    def _runtime_bot_key(bot: RuntimeBot) -> tuple[str, str, str]:
        context = getattr(bot, 'execution_context', None)
        instance_uuid = str(getattr(context, 'instance_uuid', '__test_instance__'))
        workspace_uuid = str(
            getattr(bot, 'workspace_uuid', None) or getattr(context, 'workspace_uuid', '__test_workspace__')
        )
        bot_uuid = str(
            getattr(getattr(bot, 'bot_entity', None), 'uuid', None)
            or getattr(context, 'bot_uuid', None)
            or f'__runtime_{id(bot)}'
        )
        return instance_uuid, workspace_uuid, bot_uuid

    def _invalidate_message_policy(self, key: tuple[str, str, str]) -> None:
        """Drop compiled message policies of a bot whose runtime was replaced or removed."""
        policy_mgr = getattr(self.ap, 'message_policy_mgr', None)
        if policy_mgr is not None:
            policy_mgr.invalidate_bot(key[1], key[2])

    def find_runtime_bot(
        self,
        context: ExecutionContext | None,
        bot_uuid: str,
    ) -> RuntimeBot | None:
        """Return a loaded bot of the caller's placement without touching the database.

        For hot paths that already hold a validated execution scope. The
        WebSocket proxy bot is not a stored bot and is never returned.
        """
        if context is None:
            return None
        bot = self._bots_by_key.get((context.instance_uuid, context.workspace_uuid, bot_uuid))
        if bot is None or bot.placement_generation != context.placement_generation:
            return None
        return bot

    def _register_runtime_bot(self, bot: RuntimeBot) -> RuntimeBot | None:
        key = self._runtime_bot_key(bot)
        previous = self._bots_by_key.get(key)
        self._bots_by_key[key] = bot
        self._invalidate_message_policy(key)
        self._bot_keys_by_workspace.setdefault(key[1], set()).add(key)
        self._bot_keys_by_uuid.setdefault(key[2], set()).add(key)
        return previous

    def _pop_runtime_bot(
        self,
        key: tuple[str, str, str],
    ) -> RuntimeBot | None:
        bot = self._bots_by_key.pop(key, None)
        if bot is None:
            return None
        self._invalidate_message_policy(key)
        workspace_keys = self._bot_keys_by_workspace.get(key[1])
        if workspace_keys is not None:
            workspace_keys.discard(key)
            if not workspace_keys:
                self._bot_keys_by_workspace.pop(key[1], None)
        uuid_keys = self._bot_keys_by_uuid.get(key[2])
        if uuid_keys is not None:
            uuid_keys.discard(key)
            if not uuid_keys:
                self._bot_keys_by_uuid.pop(key[2], None)
        return bot

    @property
    def bots(self) -> list[RuntimeBot]:
        """Compatibility view over the indexed platform runtime registry."""

        return list(self._bots_by_key.values())

    @bots.setter
    def bots(self, bots: list[RuntimeBot]) -> None:
        self._bots_by_key = {}
        self._bot_keys_by_workspace = {}
        self._bot_keys_by_uuid = {}
        for bot in bots:
            self._register_runtime_bot(bot)

    def _max_workspace_proxies(self) -> int:
        instance_data = getattr(
            getattr(self.ap, 'instance_config', None),
            'data',
            {},
        )
        value = instance_data.get('system', {}).get('websocket_retention', {}).get('max_workspace_proxies', 1024)
        try:
            return max(int(value), 1)
        except (TypeError, ValueError):
            return 1024

    async def _evict_idle_websocket_proxy_unlocked(self) -> None:
        """Make room without interrupting a live socket or in-flight query."""

        if len(self.websocket_proxy_bots) < self._max_workspace_proxies():
            return
        from .sources.websocket_manager import WebSocketScope, ws_connection_manager

        for workspace_uuid in sorted(
            self.websocket_proxy_bots,
            key=lambda item: self._proxy_last_accessed.get(item, 0.0),
        ):
            proxy_bot = self.websocket_proxy_bots[workspace_uuid]
            listener_tasks = getattr(proxy_bot.adapter, 'inbound_listener_tasks', ())
            if any(not task.done() for task in tuple(listener_tasks)):
                continue
            scope = WebSocketScope.from_context(proxy_bot.execution_context)
            if ws_connection_manager.get_stats(scope=scope)['total_connections'] > 0:
                continue
            self.websocket_proxy_bots.pop(workspace_uuid, None)
            self._proxy_last_accessed.pop(workspace_uuid, None)
            await proxy_bot.shutdown()
            if not self._bot_keys_by_workspace.get(workspace_uuid):
                self._scope_generations.pop(
                    (proxy_bot.execution_context.instance_uuid, workspace_uuid),
                    None,
                )
            return
        raise RuntimeError('WebSocket Workspace proxy capacity reached and every proxy is active')

    async def _observe_execution_context(self, context: ExecutionContext) -> None:
        """Shutdown superseded Workspace adapters when placement advances."""

        async with self._runtime_mutation_lock:
            await self._observe_execution_context_unlocked(context)

    async def _observe_execution_context_unlocked(self, context: ExecutionContext) -> None:
        scope = (context.instance_uuid, context.workspace_uuid)
        previous_generation = self._scope_generations.get(scope)
        if previous_generation is not None and context.placement_generation < previous_generation:
            raise WorkspaceInvariantError('Platform runtime placement generation rolled back')
        if previous_generation == context.placement_generation:
            return
        if previous_generation is not None:
            proxy_bot = self.websocket_proxy_bots.pop(context.workspace_uuid, None)
            self._proxy_last_accessed.pop(context.workspace_uuid, None)
            if proxy_bot is not None and proxy_bot.enable:
                await proxy_bot.shutdown()
            for key in tuple(self._bot_keys_by_workspace.get(context.workspace_uuid, ())):
                bot = self._pop_runtime_bot(key)
                if bot is None:
                    continue
                if bot.enable:
                    await bot.shutdown()
        self._scope_generations[scope] = context.placement_generation

    async def prepare_adapter(self, adapter: str) -> bool:
        """Return False after waiting so the caller rechecks the saved Bot."""
        adapter = canonical_adapter_name(adapter)
        if adapter in self.adapter_dict or self._stopping:
            return True
        if self._adapter_import is None:
            task = asyncio.create_task(self._import_cold_adapter(adapter))
            self._adapter_import = adapter, task
            task.add_done_callback(self._adapter_import_done)

        # Cancelling a request must not cancel a shared import. Only callers
        # asking for this platform should see its import error.
        importing, task = self._adapter_import
        await asyncio.wait({task})
        if importing == adapter and not task.cancelled():
            task.result()
        return False

    async def _import_cold_adapter(self, adapter: str) -> None:
        component = self._require_adapter_component(adapter)
        # Publish only successful results on Core. Constructors and listeners also belong there.
        self.adapter_dict[adapter] = await importutil.import_off_loop(
            component.get_python_component_class, executor=self._import_worker
        )

    def _adapter_import_done(self, task: asyncio.Task[None]) -> None:
        self._adapter_import = None
        if not task.cancelled():
            task.exception()  # Collected here, because everyone who waited may have left.

    async def initialize(self):
        coordinator = getattr(self.ap, 'replica_coordinator', None)
        if not (coordinator is not None and coordinator.enabled):
            # Delete all bot log images on single-replica startup; in multi-replica
            # mode deleting shared storage on a new replica's boot would wipe
            # images still referenced by live peers.
            await self.ap.storage_mgr.storage_provider.delete_dir_recursive('bot_log_images')

        disabled_adapters = {
            canonical_adapter_name(name)
            for name in (self.ap.instance_config.data.get('system', {}).get('disabled_adapters', []) or [])
        }

        self.adapter_components = [
            component
            for component in self.ap.discover.get_components_by_kind('MessagePlatformAdapter')
            if canonical_adapter_name(component.metadata.name) == component.metadata.name
            # These unified adapters share public IDs with their original source manifests.
            and getattr(component, 'rel_path', '')
            not in {
                'pkg/platform/sources/http_bot.yaml',
                'pkg/platform/sources/websocket.yaml',
                'pkg/platform/sources/web_page_bot.yaml',
            }
        ]
        self.adapter_dict = {}

        # Filter out disabled adapters from components list (for API responses)
        if disabled_adapters:
            self.adapter_components = [c for c in self.adapter_components if c.metadata.name not in disabled_adapters]

        await self.load_bots_from_db()

        # OSS may have no persisted bots.  Its singleton Workspace still needs
        # a debug WebSocket proxy.  SaaS creates proxies lazily from an explicit
        # request/runtime context instead of guessing among Workspaces.
        if not self.websocket_proxy_bots:
            try:
                binding = await self.ap.workspace_service.get_execution_binding()
            except Exception:
                pass
            else:
                await self.get_websocket_proxy_bot(
                    ExecutionContext(
                        instance_uuid=binding.instance_uuid,
                        workspace_uuid=binding.workspace_uuid,
                        placement_generation=binding.placement_generation,
                        trigger_principal=PrincipalContext(PrincipalType.SYSTEM),
                    )
                )

    @property
    def websocket_proxy_bot(self) -> RuntimeBot:
        """Compatibility accessor that is safe only for a singleton Workspace."""

        if len(self.websocket_proxy_bots) != 1:
            raise WorkspaceRequiredError('An explicit Workspace is required for the WebSocket proxy bot')
        return next(iter(self.websocket_proxy_bots.values()))

    @websocket_proxy_bot.setter
    def websocket_proxy_bot(self, runtime_bot: RuntimeBot) -> None:
        """Keep isolated tests that inject one proxy bot working."""

        workspace_uuid = getattr(runtime_bot, 'workspace_uuid', '__test_singleton__')
        self.websocket_proxy_bots = {workspace_uuid: runtime_bot}

    @staticmethod
    def _normalize_execution_context(
        context: ExecutionContext | RequestContext,
        *,
        bot_uuid: str | None = None,
        pipeline_uuid: str | None = None,
    ) -> ExecutionContext:
        if isinstance(context, RequestContext):
            return ExecutionContext.from_request(
                context,
                bot_uuid=bot_uuid,
                pipeline_uuid=pipeline_uuid,
            )
        if not isinstance(context, ExecutionContext):
            raise WorkspaceRequiredError('Runtime operations require an ExecutionContext')
        if not context.instance_uuid.strip() or not context.workspace_uuid.strip():
            raise WorkspaceRequiredError('Runtime operations require an instance and Workspace')
        if context.placement_generation <= 0:
            raise WorkspaceRequiredError('Runtime operations require a positive placement generation')
        updates = {}
        if bot_uuid is not None:
            if context.bot_uuid not in (None, bot_uuid):
                raise WorkspaceRequiredError('Runtime bot UUID does not match its ExecutionContext')
            updates['bot_uuid'] = bot_uuid
        if pipeline_uuid is not None:
            if context.pipeline_uuid not in (None, pipeline_uuid):
                raise WorkspaceRequiredError('Runtime pipeline UUID does not match its ExecutionContext')
            updates['pipeline_uuid'] = pipeline_uuid
        return dataclasses.replace(context, **updates) if updates else context

    def has_websocket_proxy_bot(self, workspace_uuid: str) -> bool:
        """Whether this Workspace currently has a live WebSocket debug proxy.

        Never creates one. The proxy is in-memory only, so callers that would
        otherwise look a bot up in the ``bots`` table use this for its reserved
        UUID instead.
        """
        return workspace_uuid in self.websocket_proxy_bots

    async def get_websocket_proxy_bot(
        self,
        context: ExecutionContext | RequestContext,
    ) -> RuntimeBot:
        execution_context = self._normalize_execution_context(context)
        await self.ap.workspace_service.get_execution_binding(
            execution_context.workspace_uuid,
            expected_generation=execution_context.placement_generation,
        )
        async with self._runtime_mutation_lock:
            await self.ap.workspace_service.get_execution_binding(
                execution_context.workspace_uuid,
                expected_generation=execution_context.placement_generation,
            )
            await self._observe_execution_context_unlocked(execution_context)
            existing = self.websocket_proxy_bots.get(execution_context.workspace_uuid)
            if existing is not None:
                if existing.placement_generation != execution_context.placement_generation:
                    raise WorkspaceRequiredError('WebSocket proxy placement generation is stale')
                self._proxy_last_accessed[execution_context.workspace_uuid] = time.monotonic()
                return existing

            await self._evict_idle_websocket_proxy_unlocked()
            binding = await self.ap.workspace_service.get_execution_binding(
                execution_context.workspace_uuid,
                expected_generation=execution_context.placement_generation,
            )
            websocket_adapter_class = self._get_adapter_class('websocket')
            websocket_logger = EventLogger(
                name='websocket-adapter',
                ap=self.ap,
                execution_context=execution_context,
                owner=constants.WEBSOCKET_PROXY_BOT_UUID,
            )
            websocket_adapter_inst = websocket_adapter_class({}, websocket_logger, ap=self.ap)
            proxy_context = dataclasses.replace(
                execution_context,
                instance_uuid=binding.instance_uuid,
                bot_uuid=constants.WEBSOCKET_PROXY_BOT_UUID,
            )
            runtime_bot = RuntimeBot(
                ap=self.ap,
                bot_entity=persistence_bot.Bot(
                    uuid=constants.WEBSOCKET_PROXY_BOT_UUID,
                    workspace_uuid=binding.workspace_uuid,
                    name='WebSocket',
                    description='',
                    adapter='websocket',
                    adapter_config={},
                    enable=True,
                ),
                adapter=websocket_adapter_inst,
                logger=websocket_logger,
                execution_context=proxy_context,
            )
            await runtime_bot.initialize()
            self.websocket_proxy_bots[binding.workspace_uuid] = runtime_bot
            self._proxy_last_accessed[binding.workspace_uuid] = time.monotonic()
            return runtime_bot

    def get_running_adapters(
        self,
        context: ExecutionContext | RequestContext,
    ) -> list[abstract_platform_adapter.AbstractMessagePlatformAdapter]:
        execution_context = self._normalize_execution_context(context)
        return [
            bot.adapter
            for bot in self.bots
            if bot.enable
            and bot.workspace_uuid == execution_context.workspace_uuid
            and bot.placement_generation == execution_context.placement_generation
        ]

    async def load_bots_from_db(self):
        self.ap.logger.info('Loading bots from db...')

        async with self._runtime_mutation_lock:
            old_bots = [*self.websocket_proxy_bots.values(), *self.bots]
            self.websocket_proxy_bots = {}
            self._proxy_last_accessed = {}
            self.bots = []
            self._scope_generations = {}
            for bot in old_bots:
                if not bot.enable:
                    continue
                try:
                    await bot.shutdown()
                except Exception as exc:
                    self.ap.logger.warning(f'Failed to stop old platform runtime during reload: {exc}')

        list_bindings = getattr(
            self.ap.workspace_service,
            'list_active_execution_bindings',
            None,
        )
        tenant_uow = getattr(self.ap.persistence_mgr, 'tenant_uow', None)
        cloud_runtime = getattr(getattr(self.ap.persistence_mgr, 'mode', None), 'value', None) == 'cloud_runtime'
        if cloud_runtime:
            if not callable(list_bindings) or not callable(tenant_uow):
                raise RuntimeError('Cloud platform loading requires explicit instance discovery and tenant UoWs')
            for binding in await list_bindings():
                try:
                    async with tenant_uow(binding.workspace_uuid):
                        await self._load_workspace_bots(
                            binding.workspace_uuid,
                            _binding=binding,
                        )
                except Exception as exc:
                    self.ap.logger.error(
                        f'Failed to load Workspace bots for {binding.workspace_uuid}: {exc}\n{traceback.format_exc()}'
                    )
            return

        instance_uow = getattr(self.ap.persistence_mgr, 'instance_discovery_uow', None)
        tenant_scope = getattr(self.ap.persistence_mgr, 'tenant_scope', None)
        if callable(instance_uow) and callable(tenant_scope):
            async with instance_uow(self.ap.workspace_service.instance_uuid) as discovery:
                workspace_uuids = list(
                    (
                        await discovery.session.scalars(
                            sqlalchemy.select(persistence_workspace.WorkspaceExecutionState.workspace_uuid)
                            .where(
                                persistence_workspace.WorkspaceExecutionState.instance_uuid
                                == self.ap.workspace_service.instance_uuid,
                                persistence_workspace.WorkspaceExecutionState.state
                                == persistence_workspace.WorkspaceExecutionStatus.ACTIVE.value,
                                persistence_workspace.WorkspaceExecutionState.write_fenced.is_(False),
                            )
                            .order_by(persistence_workspace.WorkspaceExecutionState.workspace_uuid)
                        )
                    ).all()
                )
        else:
            # Compatibility for lightweight tests and pre-tenancy managers.
            result = await self.ap.persistence_mgr.execute_async(sqlalchemy.select(persistence_bot.Bot))
            workspace_uuids = sorted({bot.workspace_uuid for bot in result.all()})

        for workspace_uuid in workspace_uuids:
            try:
                if callable(tenant_scope):
                    async with tenant_scope(workspace_uuid):
                        await self._load_workspace_bots(workspace_uuid)
                else:
                    await self._load_workspace_bots(workspace_uuid)
            except Exception as e:
                self.ap.logger.error(
                    f'Failed to load Workspace bots for {workspace_uuid}: {e}\n{traceback.format_exc()}'
                )

    async def _load_workspace_bots(
        self,
        workspace_uuid: str,
        *,
        _binding=None,
    ) -> None:
        result = await self.ap.persistence_mgr.execute_async(
            sqlalchemy.select(persistence_bot.Bot)
            .where(persistence_bot.Bot.workspace_uuid == workspace_uuid)
            .order_by(persistence_bot.Bot.uuid)
        )
        binding = _binding
        for bot in result.all():
            # Disabled drafts may not have the credentials needed to construct
            # an adapter. They become runtime bots when explicitly enabled.
            if not bot.enable:
                continue
            try:
                if binding is None:
                    binding = await self.ap.workspace_service.get_execution_binding(workspace_uuid)
                execution_context = ExecutionContext(
                    instance_uuid=binding.instance_uuid,
                    workspace_uuid=binding.workspace_uuid,
                    placement_generation=binding.placement_generation,
                    bot_uuid=bot.uuid,
                    trigger_principal=PrincipalContext(PrincipalType.SYSTEM),
                )
                await self.load_bot(
                    execution_context,
                    bot,
                    _binding_validated=True,
                )
            except platform_errors.AdapterNotFoundError as e:
                self.ap.logger.warning(f'Adapter {e.adapter_name} not found, skipping bot {bot.uuid}')
            except Exception as e:
                message = bot_error_message(e, bot.adapter_config)
                self.ap.logger.error(f'Failed to load bot {bot.uuid}: {type(e).__name__}: {message}')

    async def load_bot(
        self,
        context: ExecutionContext | RequestContext,
        bot_entity: persistence_bot.Bot | sqlalchemy.Row[persistence_bot.Bot] | dict,
        *,
        _binding_validated: bool = False,
        read_saved: typing.Callable[[], typing.Awaitable[sqlalchemy.Row[persistence_bot.Bot] | None]] | None = None,
    ) -> RuntimeBot | None:
        """加载机器人

        ``read_saved`` reads the Bot again under the lock that every change takes after it
        is saved. That version is loaded, so nothing saved since ``bot_entity`` was read is
        undone. The result is None if there is nothing to start: the Bot was deleted, disabled
        or given another adapter meanwhile, or LangBot is shutting down.
        """
        if isinstance(bot_entity, sqlalchemy.Row):
            bot_entity = persistence_bot.Bot(**bot_entity._mapping)
        elif isinstance(bot_entity, dict):
            # Service dictionaries also carry derived fields such as platform_command_registration.
            columns = persistence_bot.Bot.__table__.columns.keys()
            bot_entity = persistence_bot.Bot(**{key: value for key, value in bot_entity.items() if key in columns})

        execution_context = self._normalize_execution_context(context, bot_uuid=bot_entity.uuid)
        await require_workspace_platform(self.ap, execution_context.workspace_uuid, bot_entity.adapter)
        if bot_entity.workspace_uuid != execution_context.workspace_uuid:
            raise WorkspaceRequiredError('Bot entity Workspace does not match its runtime context')
        if not _binding_validated:
            await self.ap.workspace_service.get_execution_binding(
                execution_context.workspace_uuid,
                expected_generation=execution_context.placement_generation,
            )
        # A cold SDK is imported before taking the lock, because every Bot lookup needs that lock.
        while not await self.prepare_adapter(bot_entity.adapter):
            pass
        async with self._runtime_mutation_lock:
            if self._stopping:
                return None
            if not _binding_validated:
                await self.ap.workspace_service.get_execution_binding(
                    execution_context.workspace_uuid,
                    expected_generation=execution_context.placement_generation,
                )
            await self._observe_execution_context_unlocked(execution_context)
            if read_saved is not None:
                saved = await read_saved()
                if (
                    saved is None
                    or not saved.enable
                    or canonical_adapter_name(saved.adapter) != canonical_adapter_name(bot_entity.adapter)
                ):
                    return None
                bot_entity = persistence_bot.Bot(**saved._mapping)

            logger = EventLogger(
                name=f'platform-adapter-{bot_entity.name}',
                ap=self.ap,
                execution_context=execution_context,
                owner=bot_entity.uuid,
            )

            bot_entity.adapter = canonical_adapter_name(bot_entity.adapter)
            adapter_inst = self._create_adapter(bot_entity, logger)

            runtime_bot = RuntimeBot(
                ap=self.ap,
                bot_entity=bot_entity,
                adapter=adapter_inst,
                logger=logger,
                execution_context=execution_context,
            )

            try:
                if hasattr(adapter_inst, 'bind_runtime'):
                    adapter_inst.bind_runtime(runtime_bot)
                await runtime_bot.initialize()
                existing_bot = self._bots_by_key.get(self._runtime_bot_key(runtime_bot))
                if existing_bot is not None and existing_bot.enable:
                    await existing_bot.shutdown()
            except BaseException:
                if runtime_bot.enable:
                    try:
                        await runtime_bot.shutdown()
                    except Exception as exc:
                        self.ap.logger.warning(f'Failed to clean up bot {bot_entity.uuid}: {type(exc).__name__}')
                raise
            self._register_runtime_bot(runtime_bot)

            # A shutdown that began meanwhile gets the lock next and removes this Bot.
            return None if self._stopping else runtime_bot

    async def get_bot_by_uuid(
        self,
        context: ExecutionContext | RequestContext,
        bot_uuid: str,
    ) -> RuntimeBot | None:
        execution_context = self._normalize_execution_context(context, bot_uuid=bot_uuid)
        await self.ap.workspace_service.get_execution_binding(
            execution_context.workspace_uuid,
            expected_generation=execution_context.placement_generation,
        )
        await self._observe_execution_context(execution_context)
        proxy_bot = self.websocket_proxy_bots.get(execution_context.workspace_uuid)
        if proxy_bot and proxy_bot.bot_entity.uuid == bot_uuid:
            if proxy_bot.placement_generation != execution_context.placement_generation:
                return None
            return proxy_bot
        key = (execution_context.instance_uuid, execution_context.workspace_uuid, bot_uuid)
        bot = self._bots_by_key.get(key)
        if bot is None or bot.placement_generation != execution_context.placement_generation:
            return None
        await require_workspace_platform(self.ap, execution_context.workspace_uuid, bot.bot_entity.adapter)
        return bot if self._bots_by_key.get(key) is bot else None

    async def _ensure_public_bot_loaded(self, bot_uuid: str) -> RuntimeBot | None:
        """Load a bot created on another replica on demand when multi-replica mode is enabled."""

        now = time.monotonic()
        if self._public_bot_miss_until.get(bot_uuid, 0.0) > now:
            return None
        persistence_mgr = getattr(self.ap, 'persistence_mgr', None)
        if persistence_mgr is None:
            return None
        try:
            result = await persistence_mgr.execute_async(
                sqlalchemy.select(persistence_bot.Bot).where(
                    persistence_bot.Bot.uuid == bot_uuid,
                    persistence_bot.Bot.enable.is_(True),
                )
            )
            rows = result.all()
        except Exception as exc:
            self.ap.logger.warning(f'On-demand replica bot lookup failed for {bot_uuid}: {exc}')
            return None

        for row in rows:
            bot_entity = row[0] if isinstance(row, sqlalchemy.Row) else row
            key = (constants.instance_id, bot_entity.workspace_uuid, bot_entity.uuid)
            existing = self._bots_by_key.get(key)
            if existing is not None:
                return existing
            try:
                loaded = await self.load_bot(
                    ExecutionContext(
                        instance_uuid=constants.instance_id,
                        workspace_uuid=bot_entity.workspace_uuid,
                        bot_uuid=bot_entity.uuid,
                        trigger_principal=PrincipalContext(PrincipalType.SYSTEM),
                    ),
                    bot_entity,
                )
            except Exception as exc:
                self.ap.logger.warning(f'Failed to load peer replica bot {bot_uuid}: {type(exc).__name__}: {exc}')
                continue
            if loaded is not None:
                if is_stateless_webhook_adapter(bot_entity.adapter, bot_entity.adapter_config):
                    await loaded.run()
                else:
                    self._start_stateful_bot_supervisor(loaded)
                return loaded

        self._public_bot_miss_until[bot_uuid] = now + 2.0
        if len(self._public_bot_miss_until) > 1024:
            expired = [k for k, deadline in self._public_bot_miss_until.items() if deadline <= now]
            for k in expired:
                self._public_bot_miss_until.pop(k, None)
        return None

    async def resolve_public_bot(self, route_key: str) -> RuntimeBot | None:
        """Resolve an opaque public bot UUID without consulting request headers."""

        try:
            normalized = str(uuid.UUID(route_key))
        except (ValueError, AttributeError, TypeError):
            return None
        keys = tuple(self._bot_keys_by_uuid.get(normalized, ()))
        bot = self._bots_by_key.get(keys[0]) if len(keys) == 1 else None
        if bot is None:
            coordinator = getattr(self.ap, 'replica_coordinator', None)
            if coordinator is not None and coordinator.enabled:
                bot = await self._ensure_public_bot_loaded(normalized)
        if bot is None:
            return None
        try:
            await self.ap.workspace_service.get_execution_binding(
                bot.workspace_uuid,
                expected_generation=bot.placement_generation,
            )
        except Exception:
            return None
        key = self._runtime_bot_key(bot)
        if self._bots_by_key.get(key) is bot and not bot._shutdown_started:
            return bot
        return None

    async def remove_bot(
        self,
        context: ExecutionContext | RequestContext,
        bot_uuid: str,
    ) -> None:
        execution_context = self._normalize_execution_context(context, bot_uuid=bot_uuid)
        await self.ap.workspace_service.get_execution_binding(
            execution_context.workspace_uuid,
            expected_generation=execution_context.placement_generation,
        )
        async with self._runtime_mutation_lock:
            await self.ap.workspace_service.get_execution_binding(
                execution_context.workspace_uuid,
                expected_generation=execution_context.placement_generation,
            )
            await self._observe_execution_context_unlocked(execution_context)
            key = (
                execution_context.instance_uuid,
                execution_context.workspace_uuid,
                bot_uuid,
            )
            bot = self._bots_by_key.get(key)
            if bot is not None and bot.placement_generation == execution_context.placement_generation:
                if bot.enable:
                    await bot.shutdown()
                self._pop_runtime_bot(key)

    def _create_adapter(self, bot_entity, logger):
        adapter_class = self._get_adapter_class(bot_entity.adapter)
        if bot_entity.uuid == constants.WEBSOCKET_PROXY_BOT_UUID:
            return adapter_class(bot_entity.adapter_config, logger, ap=self.ap)
        adapter = adapter_class(bot_entity.adapter_config, logger)
        if hasattr(adapter, 'ap'):
            adapter.ap = self.ap
        if hasattr(adapter, 'set_bot_uuid'):
            adapter.set_bot_uuid(bot_entity.uuid)
        if hasattr(adapter, 'set_workspace_uuid') and getattr(bot_entity, 'workspace_uuid', None):
            adapter.set_workspace_uuid(bot_entity.workspace_uuid)
        return adapter

    def _require_adapter_component(self, name: str) -> engine.Component:
        component = self.get_available_adapter_manifest_by_name(name)
        if component is None:
            raise platform_errors.AdapterNotFoundError(name)
        return component

    def _get_adapter_class(self, name: str) -> type[abstract_platform_adapter.AbstractMessagePlatformAdapter]:
        name = canonical_adapter_name(name)
        if name not in self.adapter_dict:
            # The built-in WebSocket proxy has no external platform SDK.
            self.adapter_dict[name] = self._require_adapter_component(name).get_python_component_class()
        return self.adapter_dict[name]

    def get_available_adapters_info(self) -> list[dict]:
        result = []
        for component in self.adapter_components:
            if component.metadata.name == 'websocket':
                continue
            item = component.to_plain_dict()
            # Whether the platform lets a bot write first, for scheduled sends and reminders.
            if isinstance(item.get('spec'), dict):
                item['spec']['proactive'] = proactive_info(component.metadata.name)
            adapter_class = self.adapter_dict.get(component.metadata.name)
            if adapter_class is not None and hasattr(adapter_class, 'command_registration_capability'):
                item['spec']['command_registration'] = dataclasses.asdict(
                    adapter_class.command_registration_capability()
                )
            result.append(item)
        return result

    async def sync_workspace_commands(self, context):
        for bot in tuple(self.bots):
            if (
                bot.workspace_uuid == context.workspace_uuid
                and bot.placement_generation == context.placement_generation
                and isinstance(bot.adapter, PlatformCommandRegistrar)
            ):
                try:
                    await self.ap.bot_service.sync_platform_commands(context, bot.bot_entity.uuid)
                except Exception as exc:
                    self.ap.logger.warning(f'Platform command synchronization failed: {type(exc).__name__}')

    def get_available_adapter_info_by_name(self, name: str) -> dict | None:
        name = canonical_adapter_name(name)
        for component in self.adapter_components:
            if component.metadata.name == name:
                item = component.to_plain_dict()
                if isinstance(item.get('spec'), dict):
                    item['spec']['proactive'] = proactive_info(name)
                adapter_class = self.adapter_dict.get(name)
                if adapter_class is not None and hasattr(adapter_class, 'command_registration_capability'):
                    item['spec']['command_registration'] = dataclasses.asdict(
                        adapter_class.command_registration_capability()
                    )
                return item
        return None

    def get_available_adapter_manifest_by_name(self, name: str) -> engine.Component | None:
        name = canonical_adapter_name(name)
        for component in self.adapter_components:
            if component.metadata.name == name:
                return component
        return None

    def _start_stateful_bot_supervisor(self, bot: RuntimeBot) -> None:
        key = self._runtime_bot_key(bot)
        existing = self._stateful_bot_supervisors.get(key)
        if existing is not None and not existing.done():
            return
        task = asyncio.create_task(
            self._supervise_stateful_bot(bot, key),
            name=f'replica-bot-lease-{bot.bot_entity.uuid}',
        )
        self._stateful_bot_supervisors[key] = task

    async def _supervise_stateful_bot(self, bot: RuntimeBot, key: tuple[str, str, str]) -> None:
        coordinator = getattr(self.ap, 'replica_coordinator', None)
        if coordinator is None or not coordinator.enabled:
            await bot.run()
            return
        lease_key = f'{bot.workspace_uuid}:{bot.bot_entity.uuid}'
        poll = coordinator.config.renew_interval_seconds
        while bot.enable and not self._stopping and not bot._shutdown_started:
            if self._bots_by_key.get(key) is not bot:
                return
            lease = await coordinator.try_acquire_lease(
                LEASE_KIND_STATEFUL_BOT,
                lease_key,
                metadata={'bot_uuid': bot.bot_entity.uuid, 'adapter': bot.bot_entity.adapter},
            )
            if lease is None:
                bot.adapter_status = 'standby'
                await asyncio.sleep(poll * random.uniform(0.85, 1.15))
                continue

            lease_lost = asyncio.Event()
            try:
                async with coordinator.maintain_lease(lease, on_lost=lease_lost.set):
                    await bot.run()
                    wrapper = bot.task_wrapper
                    if wrapper is not None and not wrapper.task.done():
                        lost_waiter = asyncio.create_task(lease_lost.wait())
                        try:
                            done, _ = await asyncio.wait(
                                {wrapper.task, lost_waiter},
                                return_when=asyncio.FIRST_COMPLETED,
                            )
                        finally:
                            if not lost_waiter.done():
                                lost_waiter.cancel()
                                with contextlib.suppress(asyncio.CancelledError):
                                    await lost_waiter
                        if lease_lost.is_set() and not wrapper.task.done():
                            self.ap.logger.warning(
                                f'Pausing stateful bot {bot.bot_entity.uuid} after losing replica lease {lease_key}'
                            )
                            await bot.pause_for_lease_loss()
            except asyncio.CancelledError:
                if not self._stopping and bot.task_wrapper is not None:
                    await bot.pause_for_lease_loss()
                raise
            except Exception as exc:
                self.ap.logger.warning(
                    f'Stateful bot supervisor failed for {bot.bot_entity.uuid} on lease {lease_key}: {exc}'
                )
            if not bot.enable or self._stopping or bot._shutdown_started:
                return
            await asyncio.sleep(poll * random.uniform(0.85, 1.15))

    async def run(self):
        # This method will only be called when the application launching
        for proxy_bot in self.websocket_proxy_bots.values():
            await proxy_bot.run()

        coordinator = getattr(self.ap, 'replica_coordinator', None)
        if coordinator is None or not coordinator.enabled:
            for bot in self.bots:
                if bot.enable:
                    await bot.run()
            return

        for bot in list(self.bots):
            if not bot.enable:
                continue
            if is_stateless_webhook_adapter(bot.bot_entity.adapter, bot.bot_entity.adapter_config):
                await bot.run()
            else:
                self._start_stateful_bot_supervisor(bot)

    async def shutdown(self):
        # Set before waiting for the lock: a load that gets it later must not start its Bot.
        self._stopping = True
        supervisors = list(self._stateful_bot_supervisors.values())
        self._stateful_bot_supervisors.clear()
        for task in supervisors:
            if not task.done():
                task.cancel()
        if supervisors:
            await asyncio.gather(*supervisors, return_exceptions=True)
        if self._adapter_import is not None:
            # Stop waiting without joining a thread in the middle of an import.
            self._adapter_import[1].cancel()
        self._import_worker.shutdown(wait=False, cancel_futures=True)
        async with self._runtime_mutation_lock:
            runtime_bots = [*self.websocket_proxy_bots.values(), *self.bots]
            self.websocket_proxy_bots = {}
            self._proxy_last_accessed = {}
            self.bots = []
            for bot in runtime_bots:
                if not bot.enable:
                    continue
                try:
                    await bot.shutdown()
                except Exception as exc:
                    self.ap.logger.warning(f'Failed to stop platform runtime during shutdown: {exc}')
        self.ap.task_mgr.cancel_by_scope(core_entities.LifecycleControlScope.PLATFORM)
