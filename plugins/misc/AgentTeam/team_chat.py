"""Redeem a short-lived review request through a real inbound Bot message."""

from datetime import datetime, timezone
import re
import time

from langbot_plugin.api.entities.builtin.platform.message import MessageChain, Plain, Source

import team_tools as tools


_PATTERN = re.compile(r'(AT-[0-9]{3,})\s+(ACCEPT|REVISE|验收|返工|承認|修正)\s+([0-9A-F]{8})', re.IGNORECASE | re.ASCII)
_RECEIPTS = {
    'accept': ('Accepted.', '已验收。', '承認しました。'),
    'revise': ('Revision requested.', '已提交返工请求。', '修正を依頼しました。'),
    'invalid': (
        'Confirmation unavailable. Check the task.',
        '无法确认，请查看任务状态。',
        '確認できません。タスクの状態を確認してください。',
    ),
    'unknown': (
        'Check task status before retrying.',
        '请先检查任务状态再重试。',
        '再試行する前にタスクの状態を確認してください。',
    ),
}


async def _confirm(plugin, ctx, task, decision, code):
    event = ctx.event
    bot = await ctx.get_bot_uuid()
    scope = tools.scope_key(bot, event.launcher_type, event.launcher_id, event.sender_id)
    async with plugin.lock:
        board = await plugin.load()
        teams, cards = tools.view(board, scope, bot_chat=True)
        card = tools.lookup(cards, task)
        team = teams[card['team']]
        pending = card.get('_chat_review')
        if (
            not pending
            or pending['code'] != code
            or pending['decision'] != decision
            or pending['expires'] <= time.time()
            or pending['snapshot'] != tools.review_snapshot(board, card, team)
        ):
            return 'invalid'

        # A tool can propose but cannot redeem this action. Consume before
        # submitting work, so an uncertain acknowledgement cannot cause a replay.
        del card['_chat_review']
        card.setdefault('_reviewed', []).append(pending['request_id'])
        if decision == 'accept':
            card.update(state='done', accepted_at=datetime.now(timezone.utc).isoformat())
        else:
            if team.get('notify_chat'):
                card['_route'] = dict(bot_uuid=bot, target_type=event.launcher_type, target_id=str(event.launcher_id))
                card['notification'] = 'pending'
            await plugin.rework(board, card, pending['note'], source='tool')
        await plugin.save(board)
        return 'unknown' if card['state'] == 'failed' else decision


async def confirm_message(plugin, ctx):
    """Do not interpret quoted, forwarded or embedded approval phrases."""
    event = ctx.event
    match = _PATTERN.fullmatch(event.text_message.strip())
    if (
        not match
        or str(event.message_chain).strip() != match.group()
        or not all(isinstance(part, (Source, Plain)) for part in event.message_chain)
    ):
        return
    task, verb, code = (part.upper() for part in match.groups())
    decision = 'accept' if verb in tools.WORDS['accept'] else 'revise'
    locale = tools.WORDS[decision].index(verb)
    ctx.prevent_default()
    try:
        result = await _confirm(plugin, ctx, task, decision, code)
    except ValueError:
        result = 'invalid'
    except Exception:
        # Never return raw schedule errors, inputs or delivery addresses to chat.
        result = 'unknown'
    event.reply_message_chain = MessageChain([Plain(text=f'{task} · {_RECEIPTS[result][locale]}')])
