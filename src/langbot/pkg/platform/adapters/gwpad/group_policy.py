"""Per-bot group admission, roster changes and opt-in chat automation."""

import asyncio
import re
import time

from langbot_plugin.api.entities.builtin.platform import entities, events, message as msg

from .client import GWPadError
from .directory import identifier


def ids(value, group=True):
    if not value:
        return set()
    return {identifier(x, group=group) for x in re.split(r'[,，\s]+', value.strip()) if x}


def change_hint(item: dict):
    if item.get('type') not in (10000, 10002):
        return False
    system = item.get('system') or {}
    if system.get('category') == 'message_recalled':
        return False

    def texts(node, depth=0):
        if depth > 6:
            return
        if isinstance(node, str):
            yield node[:2048]
        elif isinstance(node, (dict, list)):
            for child in node.values() if isinstance(node, dict) else node:
                yield from texts(child, depth + 1)

    return any(
        re.search(
            r'加入了?群聊|退出了?群聊|移出了?群聊|通过扫描.*二维码加入|joined the group|left the group|removed .* from the group',
            s,
            re.I,
        )
        for s in texts([item.get('content'), system])
    )


class GroupPolicy:
    def __init__(self, config):
        self.groups = ids(config.get('group_allowlist'))
        if (config.get('group_allowlist') or '').strip() and not self.groups:
            raise ValueError('Invalid GWPad group allowlist')
        self.restricted = bool(self.groups)
        self.admins = ids(config.get('admin_ids'), False)
        self.welcome = config.get('welcome_enabled') is True
        self.template = config.get('welcome_text') or '欢迎加入本群！'
        self.proactive = ids(config.get('proactive_groups'))
        self.topic = (config.get('proactive_text') or '').strip()
        self.delay = int(config.get('idle_minutes', 60)) * 60
        if self.delay < 60:
            raise ValueError('GWPad idle time must be at least one minute')
        if not self.proactive <= self.groups:
            raise ValueError('GWPad proactive groups must be explicitly allowlisted')
        self.mode = 'all'
        self.rosters = {}
        self.due = {}
        self.last_topic = {}
        self.locks = {}
        self.paused = False

    def reset(self):
        self.rosters.clear()
        self.due.clear()
        self.locks.clear()

    def allowed(self, chat):
        return bool(
            chat
            and chat == chat.strip()
            and ',' not in chat
            and (not chat.endswith('@chatroom') or not self.restricted or chat in self.groups)
        )

    def check(self, chat):
        if not self.allowed(chat):
            raise GWPadError('GWPad group outside allowlist')

    def command(self, cmd):
        args = cmd.strip().split()[1:]
        if args == ['status']:
            scope = ','.join(sorted(self.groups)) or ('无' if self.restricted else '未限制')
            return f'群白名单 {scope}\n群消息 {self.mode}，欢迎 {"开" if self.welcome else "关"}，主动聊天 {"暂停" if self.paused else "可用"}，已配置 {len(self.proactive)} 群'
        if len(args) == 2 and args[0] in ('welcome', 'proactive') and args[1] in ('on', 'off'):
            if args[0] == 'welcome':
                self.welcome = args[1] == 'on'
            else:
                self.paused = args[1] == 'off'
                self.due.clear()
        elif len(args) == 2 and args[0] == 'mode' and args[1] in ('all', 'at', 'mute'):
            self.mode = args[1]
            self.due.clear()
        elif len(args) == 3 and args[0] == 'group' and args[1] in ('add', 'del'):
            try:
                chat = identifier(args[2], group=True)
            except ValueError:
                return '请使用完整群 ID'
            if args[1] == 'add':
                self.groups.add(chat)
            elif chat in self.groups:
                self.groups.remove(chat)
                self.proactive.discard(chat)
                self.rosters.pop(chat, None)
                self.due.pop(chat, None)
            else:
                return '群不在白名单内'
            self.restricted = True
        else:
            return '用法 /gwpad status | group add/del 群ID | welcome on/off | proactive on/off | mode all/at/mute'
        return '本次运行已更新，重启恢复后台配置。\n' + self.command('/gwpad status')

    async def intercept(self, bot, item):
        chat = item.get('conversation_id')
        if not isinstance(chat, str) or not self.allowed(chat):
            return True
        if item.get('direction') != 'incoming' or item.get('recipient_id') != bot.bot_account_id:
            return True
        mid = str(item.get('new_msg_id') or item.get('svr_id') or item.get('id') or '')
        key = (chat, mid)
        if not mid or mid == '0' or key in bot._seen:
            return True
        text = item.get('content')
        if item.get('type') == 1 and isinstance(text, str) and text.strip().split(maxsplit=1)[:1] == ['/gwpad']:
            if (
                not item.get('is_group')
                and not chat.endswith('@chatroom')
                and chat == item.get('sender_id')
                and chat in self.admins
                and chat != bot.bot_account_id
                and abs(time.time() - item['created_at']) <= 120
            ):
                # Mark consumed before a potentially ambiguous send.
                bot._remember(key)
                reply = self.command(text)
                await bot.send_message('person', chat, msg.MessageChain([msg.Plain(text=reply)]))
            return True
        if chat not in self.groups or not item.get('is_group'):
            return False
        if item.get('sender_id') != bot.bot_account_id and change_hint(item):
            bot._remember(key)
            await self.refresh(bot, chat)
            return True
        return False

    def accept_message(self, item, account):
        chat = item['conversation_id']
        if not item.get('is_group') or item.get('type') in (10000, 10002):
            return True
        if self.mode == 'mute':
            return False
        if chat in self.proactive and self.topic and not self.paused and abs(time.time() - item['created_at']) < 120:
            self.due[chat] = time.monotonic() + self.delay
        mentions = (item.get('message_context') or {}).get('mentioned_user_ids') or []
        return self.mode != 'at' or (isinstance(mentions, list) and account in mentions)

    async def refresh(self, bot, chat):
        async with self.locks.setdefault(chat, asyncio.Lock()):
            roster = await bot._client.group_members(chat, refresh=True)
            if chat not in self.groups or bot.bot_account_id not in roster:
                return
            previous = self.rosters.get(chat)
            self.rosters[chat] = roster
            if not previous:
                return
            group = entities.UserGroup(id=chat, name=chat, member_count=len(roster))
            joined = sorted(roster.keys() - previous.keys())
            for kind, members, changed in (
                (events.MemberLeftEvent, previous, sorted(previous.keys() - roster.keys())),
                (events.MemberJoinedEvent, roster, joined),
            ):
                for uid in changed:
                    await bot._dispatch(
                        kind(
                            adapter_name='gwpad',
                            timestamp=time.time(),
                            group=group,
                            member=members[uid].user.model_copy(deep=True),
                        )
                    )
            if joined and self.welcome and self.mode != 'mute' and chat in self.groups:
                chain = [msg.At(target=uid, display=roster[uid].display_name) for uid in joined]
                chain.append(msg.Plain(text=self.template))
                await bot.send_message('group', chat, msg.MessageChain(chain))

    async def idle(self, bot):
        now = time.monotonic()
        for chat, due in list(self.due.items()):
            if due > now or self.due.get(chat) != due:
                continue
            self.due.pop(chat, None)
            if (
                chat not in self.groups
                or chat not in self.proactive
                or self.paused
                or self.mode == 'mute'
                or now - self.last_topic.get(chat, float('-inf')) < self.delay
            ):
                continue
            self.last_topic[chat] = now
            await bot.send_message('group', chat, msg.MessageChain([msg.Plain(text=self.topic)]))

    async def monitor(self, bot):
        next_poll = {}
        while True:
            for chat in sorted(self.groups):
                if chat not in self.groups or next_poll.get(chat, 0) > time.monotonic():
                    continue
                try:
                    await self.refresh(bot, chat)
                except Exception as exc:
                    await bot.logger.warning(f'GWPad roster refresh failed ({type(exc).__name__})')
                next_poll[chat] = time.monotonic() + 300
                await asyncio.sleep(0.5)
            try:
                await self.idle(bot)
            except Exception as exc:
                await bot.logger.warning(f'GWPad idle topic failed ({type(exc).__name__})')
            await asyncio.sleep(10)
