"""Email Workspace owners when an idle Workspace had its plugins unloaded.

The plugin idle sweep decides when to send and guarantees one email per idle
period; this module only renders and delivers it.
"""

from __future__ import annotations

import html

from ..alerts import render
from ..i18n import t
from ..notification.email import EmailService
from .owner_contacts import owner_recipients, workspace_name, workspace_url


def render_idle_notice_email(
    *,
    workspace: str,
    plugins: int,
    days: int,
    language: str,
    restore_url: str | None,
    upgrade_url: str | None,
) -> tuple[str, str, str]:
    """Return ``(subject, text, html)`` in the recipient's language."""

    subject = t(
        '[LangBot] Plugins in {workspace} were unloaded due to inactivity', locale=language, workspace=workspace
    )
    heading = t('Your Workspace is inactive', locale=language)
    intro = t(
        'Bots in Workspace “{workspace}” have not received a message for {days} day(s) in a row, so its plugins '
        'were stopped and unloaded. Bots that depend on them cannot work until you reinstall the plugins. '
        'Settings and data are kept.',
        locale=language,
        workspace=workspace,
        days=days,
    )
    count = t('Unloaded plugins', locale=language)
    restore = t('Reinstall plugins', locale=language)
    upgrade = t(
        'Want to remove this limit? Subscribe to Plus and idle plugins are no longer unloaded.', locale=language
    )
    subscribe = t('Subscribe to Plus', locale=language)
    footer = t('Sent by LangBot Cloud because you own this Workspace.', locale=language)

    link = (
        f' <a href="{html.escape(upgrade_url, quote=True)}" target="_blank" style="color:#2563eb;">'
        f'{html.escape(subscribe)}</a>'
        if upgrade_url
        else ''
    )
    body = render.render_layout(
        subject=subject,
        heading=heading,
        intro=intro,
        rows_html=(
            '<tr><td style="padding:12px 16px;font-size:14px;">'
            f'<span style="color:#5f6f84;">{html.escape(count)}</span>'
            f'<span style="float:right;font-weight:700;color:#111827;">{plugins}</span></td></tr>'
        ),
        extra_html=(
            f'<p style="margin:20px 0 0;font-size:14px;line-height:1.7;color:#526173;">{html.escape(upgrade)}{link}</p>'
        ),
        button_label=restore,
        button_url=restore_url,
        footer=footer,
    )

    lines = [heading, '', intro, '', f'- {count}: {plugins}', '']
    if restore_url:
        lines.append(f'{restore}: {restore_url}')
    lines.append(upgrade)
    if upgrade_url:
        lines.append(f'{subscribe}: {upgrade_url}')
    lines += ['', footer]
    return subject, '\n'.join(lines) + '\n', body


async def send_idle_notice(ap, workspace_uuid: str, *, plugins: int, days: int, upgrade_url: str | None) -> str:
    """Mail every owner; returns sent | not_configured | no_recipients | failed.

    Raises when the owners' languages are unavailable, so the sweep retries.
    """

    email_service = EmailService(ap)
    if not email_service.capability()['enabled']:
        return 'not_configured'
    recipients = await owner_recipients(ap, workspace_uuid, require_language=True)
    if not recipients:
        return 'no_recipients'
    name = await workspace_name(ap, workspace_uuid)
    statuses = []
    for address, language in recipients:
        subject, text, body = render_idle_notice_email(
            workspace=name,
            plugins=plugins,
            days=days,
            language=language,
            restore_url=workspace_url(ap, workspace_uuid, '/home/extensions'),
            upgrade_url=upgrade_url,
        )
        result = await email_service.send(
            to=[address], subject=subject, text=text, html=body, purpose='Idle Workspace notice email'
        )
        statuses.append(result.status)
    # Retrying after a partial success would mail the reached owners twice.
    return 'sent' if 'sent' in statuses else 'failed'
