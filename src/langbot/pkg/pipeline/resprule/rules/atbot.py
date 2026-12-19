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
        found = False
        captured_target = getattr(query, '_bot_mention_target', None)

        def remove_at(message_chain: platform_message.MessageChain):
            nonlocal found
            for component in message_chain.root:
                if isinstance(component, platform_message.At) and str(component.target) in (
                    str(query.adapter.bot_account_id),
                    captured_target,
                ):
                    message_chain.remove(component)
                    found = True
                    break

        remove_at(message_chain)
        remove_at(message_chain)  # 回复消息时会at两次，检查并删除重复的

        should_respond_at = rule_dict.get('at', None)
        if should_respond_at is not None:
            return entities.RuleJudgeResult(matching=found and bool(should_respond_at), replacement=message_chain)

        return entities.RuleJudgeResult(matching=found, replacement=message_chain)
