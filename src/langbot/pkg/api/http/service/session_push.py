import secrets
import uuid
from collections import OrderedDict, deque
import time

import sqlalchemy as sa
from langbot_plugin.api.entities.builtin.platform.message import MessageChain

from ....entity.persistence.bot import Bot
from ....entity.persistence.webhook import SessionPushWebhook as Hook
from ....persistence.session_summary_contract import parse_group_member_id
from ....pipeline.monitoring_helper import MonitoringHelper
from ....workspace.errors import WorkspaceNotFoundError
from .feishu_push import PushError


def new_token():
    return secrets.token_urlsafe(24)


class PushAdmission:
    def __init__(self):
        self.windows = OrderedDict()

    def admit(self, hook_id):
        now = time.monotonic()
        while self.windows and next(iter(self.windows.values()))[-1] <= now - 60:
            self.windows.popitem(last=False)
        window = self.windows.setdefault(hook_id, deque())
        while window and window[0] <= now - 60:
            window.popleft()
        if len(window) >= 100 or (len(window) >= 5 and window[-5] > now - 1):
            raise PushError(11232, 'Rate limit exceeded')
        window.append(now)
        self.windows.move_to_end(hook_id)


class SessionPushService:
    def __init__(self, ap):
        self.ap = ap

    async def execute(self, statement):
        return await self.ap.persistence_mgr.execute_async(statement)

    def present(self, row, visible):
        data = self.ap.persistence_mgr.serialize_model(Hook, row, ['workspace_uuid', 'token', 'secret'])
        prefix = self.ap.instance_config.data['api'].get('webhook_prefix', 'http://127.0.0.1:5300').rstrip('/')
        return dict(
            data,
            url=f'{prefix}/open-apis/bot/v2/hook/{row.token}' if visible else None,
            secret=row.secret if visible else None,
            credentials_visible=visible,
        )

    @staticmethod
    def scope(ctx, bot_uuid):
        return sa.and_(Hook.workspace_uuid == ctx.workspace_uuid, Hook.bot_uuid == bot_uuid)

    async def bot(self, ctx, bot_uuid):
        row = (
            await self.execute(
                sa.select(Bot.name, Bot.enable).where(Bot.uuid == bot_uuid, Bot.workspace_uuid == ctx.workspace_uuid)
            )
        ).first()
        if not row:
            raise WorkspaceNotFoundError('Bot not found')
        return row

    async def list(self, ctx, bot_uuid, session_id, visible):
        await self.bot(ctx, bot_uuid)
        query = sa.select(Hook).where(self.scope(ctx, bot_uuid))
        if session_id is not None:
            query = query.where(Hook.session_id == session_id)
        return [self.present(row, visible) for row in await self.execute(query.order_by(Hook.created_at, Hook.uuid))]

    async def get(self, ctx, bot_uuid, hook_uuid):
        row = (await self.execute(sa.select(Hook).where(self.scope(ctx, bot_uuid), Hook.uuid == hook_uuid))).first()
        if not row:
            raise WorkspaceNotFoundError('Push webhook not found')
        return row

    async def create(self, ctx, bot_uuid, data):
        await self.bot(ctx, bot_uuid)
        member = parse_group_member_id(data.get('session_id') or '')
        if member:
            data.update(target_type='group', target_id=member[0])
        secret = secrets.token_urlsafe(24) if data.pop('secret_enabled') else None
        hook_uuid = str(uuid.uuid4())
        await self.execute(
            sa.insert(Hook).values(
                **data,
                uuid=hook_uuid,
                workspace_uuid=ctx.workspace_uuid,
                bot_uuid=bot_uuid,
                token=new_token(),
                secret=secret,
                enabled=True,
                created_by=ctx.account_uuid or ctx.principal.api_key_uuid,
            )
        )
        return self.present(await self.get(ctx, bot_uuid, hook_uuid), True)

    async def change(self, ctx, bot_uuid, hook_uuid, values):
        row = await self.get(ctx, bot_uuid, hook_uuid)
        if 'secret_enabled' in values:
            values['secret'] = (row.secret or secrets.token_urlsafe(24)) if values.pop('secret_enabled') else None
        if values:
            await self.execute(
                sa.update(Hook).where(self.scope(ctx, bot_uuid), Hook.uuid == hook_uuid).values(**values)
            )
        return self.present(await self.get(ctx, bot_uuid, hook_uuid), True)

    async def delete(self, ctx, bot_uuid, hook_uuid):
        result = await self.execute(sa.delete(Hook).where(self.scope(ctx, bot_uuid), Hook.uuid == hook_uuid))
        if not result.rowcount:
            raise WorkspaceNotFoundError('Push webhook not found')

    async def record_attempt(self, ctx, hook, error):
        await self.execute(
            sa.update(Hook)
            .where(self.scope(ctx, hook.bot_uuid), Hook.uuid == hook.uuid)
            .values(last_used_at=sa.func.now(), last_error=str(error) if error else None)
        )

    async def deliver(self, ctx, hook, chain):
        bot = await self.bot(ctx, hook.bot_uuid)
        error = None
        try:
            if not bot.enable:
                raise PushError(11105, 'Bot is disabled')
            await self.ap.bot_service.send_message(ctx, hook.bot_uuid, hook.target_type, hook.target_id, chain)
        except Exception as exc:
            error = (
                exc
                if isinstance(exc, PushError)
                else PushError(11105, f'Adapter delivery failed: {type(exc).__name__}')
            )
        await self.record_attempt(ctx, hook, error)
        await MonitoringHelper.record_plugin_message(
            self.ap,
            ctx,
            plugin='push_webhook',
            message_chain=MessageChain.model_validate(chain),
            bot_id=hook.bot_uuid,
            bot_name=bot.name,
            pipeline_id='',
            pipeline_name='',
            session_id=hook.session_id or f'{hook.target_type}_{hook.target_id}',
            platform=hook.target_type,
            user_id=hook.target_id if hook.target_type == 'person' else None,
            error=error,
            error_type='PushWebhookError',
        )
        if error:
            raise error
