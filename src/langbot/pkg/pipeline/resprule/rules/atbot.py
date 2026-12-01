from __future__ import annotations


from .. import rule as rule_model
from .. import entities
import langbot_plugin.api.entities.builtin.platform.message as platform_message
import langbot_plugin.api.entities.builtin.pipeline.query as pipeline_query


@rule_model.rule_class('at-bot')
class AtBotRule(rule_model.GroupRespondRule):
    async def match(
        self,
        message_text: str,
        message_chain: platform_message.MessageChain,
        rule_dict: dict,
        query: pipeline_query.Query,
    ) -> entities.RuleJudgeResult:
        # A quoted reply can contain two mentions of the bot.
        indices = []
        for index, component in enumerate(message_chain):
            if isinstance(component, platform_message.At) and str(component.target) == str(
                query.adapter.bot_account_id
            ):
                indices.append(index)
                if len(indices) == 2:
                    break
        if not indices:
            return entities.RuleJudgeResult(matching=False, replacement=message_chain)

        parts = message_chain.root.copy()
        for index in reversed(indices):
            del parts[index]
        enabled = rule_dict.get('at')
        return entities.RuleJudgeResult(
            matching=enabled is None or bool(enabled),
            replacement=platform_message.MessageChain(parts),
        )
