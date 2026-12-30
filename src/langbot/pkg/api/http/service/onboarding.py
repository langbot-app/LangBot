from __future__ import annotations

from copy import deepcopy
from functools import lru_cache
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

import yaml

from ....agent.runner.platform_tools import default_pipeline_platform_tools
from ....cloud.model_catalog import LANGBOT_MODELS_PROVIDER_REQUESTER
from ....i18n.workspace import get_workspace_language
from ....message_policy.schema import default_policy, merge_policy, validate_policy
from ....pipeline.extension_preferences import validate_extension_preferences
from ....pipeline.onboarding import requires_personal_copy
from ....workspace.errors import WorkspaceNotFoundError
from ...application.contracts import ApplicationAPIError, ApplicationAPIException
from ...application.plugin_permissions import workspace_operation_grants
from ...application.tool_grants import get_workspace_operations_catalog
from .secrets import redact_secrets
from .tenant import require_workspace_uuid

RUNNER = 'plugin:langbot-team/LocalAgent/default'
PUBLIC = ('id', 'order', 'label', 'description', 'highlights', 'chat_types', 'requires', 'questions')

# What a preset may declare. Behaviour hangs off these flags, never off a preset id,
# so a new scenario is a new YAML file and nothing else.
REQUIRES = {'owner_binding', 'knowledge_base', 'group_allowlist'}
FIELDS = {
    'id',
    'order',
    'label',
    'description',
    'highlights',
    'chat_types',
    'requires',
    'questions',
    'prompt_template',
    'runner_config',
    'extensions',
    'workspace_operations',
    'output_misc',
    'message_policy',
    'knowledge_only',
    'nickname_question',
}


@lru_cache
def presets():
    root = Path(__file__).resolve().parents[4] / 'templates/onboarding/scenarios'
    items = [yaml.safe_load(path.read_text(encoding='utf-8')) for path in root.glob('*.yaml')]
    return {item['id']: item for item in sorted(items, key=lambda item: item['order'])}


def fail(code, message):
    raise ApplicationAPIException(ApplicationAPIError(code, message, 400))


def select_operations(preset, catalog, grants):
    if not preset['workspace_operations']:
        return []
    if not preset['requires']['owner_binding']:
        raise ValueError('Workspace operations require an owner-only scenario')
    levels = ['read', 'write', 'dangerous']
    allowed = levels[: levels.index(preset['workspace_operations']['max_risk']) + 1]
    return [op for op in catalog if op['grantable'] and op['id'] in grants and op['risk'] in allowed]


def session(value, kind):
    return (
        isinstance(value, str)
        and value.startswith(kind + '_')
        and bool(value[len(kind) + 1 :].strip())
        and '*' not in value
        and value.strip() == value
    )


def text(en, zh, hant, ja):
    return dict(en_US=en, zh_Hans=zh, zh_Hant=hant, ja_JP=ja)


def routes(bot, source, target, types, keyword=''):
    previous = bot.get('event_bindings') or []
    others = [
        route
        for route in previous
        if not (route['target_type'] == 'pipeline' and route['target_uuid'] in (source, target))
    ]
    for kind in [*types, *(['nickname'] if keyword else [])]:
        chat_type = 'group' if kind == 'nickname' else kind
        filters = [{'field': 'chat_type', 'operator': 'eq', 'value': chat_type}]
        if kind == 'nickname':
            filters.append({'field': 'message_text', 'operator': 'starts_with', 'value': keyword})
        if kind == 'group':
            filters.append({'field': 'is_at_bot', 'operator': 'eq', 'value': True})
        others.append(
            dict(
                id=str(uuid5(NAMESPACE_URL, f'{bot["uuid"]}/{target}/{kind}')),
                event_pattern='message.received',
                target_type='pipeline',
                target_uuid=target,
                policy={},
                filters=filters,
                enabled=True,
                priority=0,
                order=len(others),
            )
        )
    return others


class OnboardingService:
    def __init__(self, ap):
        self.ap = ap

    async def capabilities(self, context):
        models = not self.ap.instance_config.data.get('space', {}).get('disable_models_service') and any(
            provider.get('requester') == LANGBOT_MODELS_PROVIDER_REQUESTER and provider.get('api_keys')
            for provider in await self.ap.provider_service.get_providers(context)
        )
        box = self.ap.box_service
        return {
            'langbot_models': models,
            'web_search': models,
            'box': bool(box and await box.is_workspace_sandbox_available(context)),
        }

    async def list_scenarios(self, context) -> dict:
        caps = await self.capabilities(context)
        return {
            'scenarios': [
                {**{key: preset[key] for key in PUBLIC}, 'capabilities': caps} for preset in presets().values()
            ]
        }

    async def prepare(
        self,
        context,
        scenario_id,
        bot_uuid,
        pipeline_uuid,
        answers,
        owner_session_id,
        group_session_ids,
        knowledge_base_uuids,
        language=None,
    ):
        preset = presets().get(scenario_id)
        if not preset:
            raise WorkspaceNotFoundError('Scenario not found')
        personal = preset['requires']['owner_binding']
        if personal and not session(owner_session_id, 'person'):
            fail('owner_session_required', 'Select the owner’s private test conversation.')
        groups = group_session_ids or []
        if groups and (
            not preset['requires'].get('group_allowlist') or not all(session(item, 'group') for item in groups)
        ):
            fail('invalid_group_sessions', 'Select concrete team group sessions.')
        inputs = {}
        for question in preset['questions']:
            value = answers.get(question['key'], question.get('default', ''))
            if not isinstance(value, str) or (question['required'] and not value.strip()):
                fail('scenario_answer_required', question['key'])
            inputs[question['key']] = value.strip()
        bot = await self.ap.bot_service.get_bot(context, bot_uuid)
        pipeline = await self.ap.pipeline_service.get_pipeline(context, pipeline_uuid, include_secret=True)
        if not bot or not pipeline:
            raise WorkspaceNotFoundError('Bot or pipeline not found')
        shared = any(
            other['uuid'] != bot_uuid
            and any(route.get('target_uuid') == pipeline_uuid for route in other.get('event_bindings') or [])
            for other in await self.ap.bot_service.get_bots(context)
        )
        create = personal and requires_personal_copy(pipeline, bot_uuid, shared)
        kbs = list(dict.fromkeys(knowledge_base_uuids or []))
        if kbs and preset['requires']['knowledge_base'] == 'none':
            fail('knowledge_not_supported', 'This scenario does not use a knowledge base.')
        for kb in kbs:
            if not await self.ap.knowledge_service.get_knowledge_base(context, kb):
                raise WorkspaceNotFoundError('Knowledge base not found')
        caps = await self.capabilities(context)
        template = preset['prompt_template']
        # The prompt follows the language the user set the bot up in, else the Workspace's.
        locale = (
            language if language in template else await get_workspace_language(self.ap, require_workspace_uuid(context))
        )
        config = deepcopy(pipeline['config'])
        config.setdefault('onboarding', {})['knowledge_only'] = preset.get('knowledge_only', False) is True
        ai = config.setdefault('ai', {})
        ai['runner'] = {**(ai.get('runner') or {}), 'id': RUNNER}
        local = ai.setdefault('runner_config', {}).setdefault(RUNNER, {})
        local.update(
            preset['runner_config'],
            prompt=[{'role': 'system', 'content': template.get(locale, template['en_US']).format_map(inputs)}],
        )
        local['knowledge-bases'] = kbs
        local['box-enabled'] = bool(personal and caps['box'] and local['box-enabled'])
        config.setdefault('output', {}).setdefault('misc', {}).update(preset['output_misc'])
        prefs = {
            **preset['extensions'],
            'plugins': [{'author': 'langbot-team', 'name': 'LocalAgent'}],
            'skills': [],
            'mcp_servers': [],
            'mcp_resources': [],
            'mcp_resource_agent_read_enabled': personal,
            # A personal agent may act on the owner's chats; nobody else gets platform tools.
            'allowed_platform_tools': default_pipeline_platform_tools() if personal else [],
            'workspace_operations': [],
        }
        policy = merge_policy(default_policy(), preset['message_policy'])
        summary = [{'kind': 'scenario', 'label': preset['label'], 'detail': detail} for detail in preset['highlights']]
        warnings = []

        def note(kind, detail):
            summary.append({'kind': kind, 'label': preset['label'], 'detail': detail})

        if personal:
            config['onboarding'] = {'scenario': scenario_id, 'owner_bot_uuid': bot_uuid}
            grants = await workspace_operation_grants(self.ap, context)
            catalog = get_workspace_operations_catalog(self.ap, context)['workspace_operations']
            ops = select_operations(preset, catalog, grants.get('langbot-team/LocalAgent', []))
            prefs['workspace_operations'] = [op['id'] for op in ops if caps['web_search'] or op['id'] != 'web.search']
            dangerous = [op for op in ops if op['risk'] == 'dangerous']
            count = len(dangerous)

            def examples(lang):
                separator = ', ' if lang == 'en_US' else '、'
                return separator.join(op['label'].get(lang, op['label']['en_US']) for op in dangerous[:2])

            note(
                'dangerous',
                text(
                    f'Allows {count} high-risk operations: {examples("en_US")}',
                    f'允许 {count} 个高风险操作：{examples("zh_Hans")}',
                    f'允許 {count} 個高風險操作：{examples("zh_Hant")}',
                    f'高リスク操作 {count} 件：{examples("ja_JP")}',
                ),
            )
            note(
                'owner',
                text(
                    f'Only {owner_session_id} can chat.',
                    f'仅 {owner_session_id} 可私聊。',
                    f'僅 {owner_session_id} 可私聊。',
                    f'{owner_session_id} のみ利用できます。',
                ),
            )
            if create:
                note(
                    'dedicated_pipeline',
                    text(
                        'Creates a dedicated chat processor; other bots are unchanged.',
                        '创建专属处理器，不影响其他机器人。',
                        '建立專屬處理器，不影響其他機器人。',
                        '専用の処理設定を作成し、他のボットには影響しません。',
                    ),
                )
            if not caps['box']:
                warnings.append(
                    text('Sandbox unavailable.', '沙箱不可用。', '沙箱不可用。', 'サンドボックスは利用できません。')
                )
            if not caps['web_search']:
                warnings.append(
                    text(
                        'Web search unavailable.',
                        '联网搜索不可用。',
                        '網路搜尋不可用。',
                        'ウェブ検索は利用できません。',
                    )
                )
        elif shared:
            warnings.append(
                text(
                    'Other bots use this processor and will also change.',
                    '共用这个处理器的其他机器人也会受影响。',
                    '共用此處理器的其他機器人也會受影響。',
                    '同じ設定を使う他のボットにも影響します。',
                )
            )
        if not kbs and preset['requires']['knowledge_base'] == 'recommended':
            warnings.append(
                text(
                    'No knowledge base selected.',
                    '尚未选择知识库。',
                    '尚未選擇知識庫。',
                    'ナレッジが選択されていません。',
                )
            )
        if personal or groups:
            policy['trigger']['access-control'].update(
                mode='whitelist', whitelist=[owner_session_id] if personal else groups
            )
        keyword = inputs.get(preset['nickname_question']) if preset.get('nickname_question') else ''
        policy['trigger']['group-respond-rules'].update(
            at=True, prefix=[keyword] if keyword else [], regexp=[], random=0.0
        )
        if keyword:
            note(
                'nickname',
                text(
                    f'Also replies to group messages that start with "{keyword}".',
                    f'群消息以「{keyword}」开头时也会回复。',
                    f'群訊息以「{keyword}」開頭時也會回覆。',
                    f'グループで「{keyword}」から始まる投稿にも返信します。',
                ),
            )
        return (
            bot,
            pipeline,
            dict(
                locale=locale,
                summary=summary,
                warnings=warnings,
                pipeline_config=config,
                extensions_preferences=validate_extension_preferences(prefs),
                message_policy=validate_policy(policy),
                pipeline_will_be_created=create,
            ),
        )

    async def preview_scenario(
        self,
        context,
        scenario_id: str,
        bot_uuid: str,
        pipeline_uuid: str,
        answers: dict,
        owner_session_id: str | None = None,
        group_session_ids: list[str] | None = None,
        knowledge_base_uuids: list[str] | None = None,
        language: str | None = None,
    ) -> dict:
        _, _, result = await self.prepare(
            context,
            scenario_id,
            bot_uuid,
            pipeline_uuid,
            answers,
            owner_session_id,
            group_session_ids,
            knowledge_base_uuids,
            language,
        )
        result.pop('locale')
        return {**result, 'pipeline_config': redact_secrets(result['pipeline_config'])}

    async def apply_scenario(
        self,
        context,
        scenario_id: str,
        bot_uuid: str,
        pipeline_uuid: str,
        answers: dict,
        owner_session_id: str | None = None,
        group_session_ids: list[str] | None = None,
        knowledge_base_uuids: list[str] | None = None,
        language: str | None = None,
    ) -> dict:
        bot, pipeline, result = await self.prepare(
            context,
            scenario_id,
            bot_uuid,
            pipeline_uuid,
            answers,
            owner_session_id,
            group_session_ids,
            knowledge_base_uuids,
            language,
        )
        locale = result.pop('locale')
        preset = presets()[scenario_id]
        personal = preset['requires']['owner_binding']
        nickname = (
            (answers.get(preset['nickname_question'], '') or '').strip() if preset.get('nickname_question') else ''
        )
        created = result['pipeline_will_be_created']
        target = pipeline_uuid
        data = {'config': result['pipeline_config'], 'extensions_preferences': result['extensions_preferences']}
        if created:
            label = presets()[scenario_id]['label']
            data.update(
                name=f'{pipeline["name"]} · {label.get(locale, label["en_US"])}',
                description=pipeline.get('description', ''),
            )
            target = await self.ap.pipeline_service.create_pipeline(
                context,
                {**data, 'extensions_preferences': {**data['extensions_preferences'], 'workspace_operations': []}},
            )
        elif not personal:
            await self.ap.pipeline_service.update_pipeline(context, target, data)
        await self.ap.bot_service.update_bot(
            context,
            bot_uuid,
            {
                'message_policy': result['message_policy'],
                'event_bindings': routes(
                    bot,
                    pipeline_uuid,
                    target,
                    presets()[scenario_id]['chat_types'],
                    nickname,
                ),
            },
        )
        if personal:
            owner = owner_session_id.removeprefix('person_')
            admins = await self.ap.bot_service.get_bot_admins(context, bot_uuid)
            if not any(admin['launcher_type'] == 'person' and admin['launcher_id'] == owner for admin in admins):
                await self.ap.bot_service.add_bot_admin(context, bot_uuid, 'person', owner)
            await self.ap.pipeline_service.update_pipeline(context, target, data)
        return dict(pipeline_uuid=target, bot_uuid=bot_uuid, summary=result['summary'], pipeline_created=created)
