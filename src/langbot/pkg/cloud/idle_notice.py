"""Email Workspace owners when an idle Workspace had its plugins unloaded.

The plugin idle sweep decides when to send and guarantees one email per idle
period; this module only renders and delivers it.
"""

from __future__ import annotations

import html

from ..alerts import render
from ..i18n import SUPPORTED_LANGUAGES, t
from ..i18n.workspace import LANGUAGE_KEY
from ..notification.email import EmailService
from ..persistence.workspace_metadata import get_workspace_metadata
from .quota_warning import owner_emails, workspace_name, workspace_url

# Most Workspaces never choose a language, so their owners get both.
_UNSET_LANGUAGES = ('zh_Hans', 'en_US')


def _section(locale: str, *, workspace: str, days: int) -> dict[str, str]:
    return {
        'subject': t(
            '[LangBot] Plugins in {workspace} were unloaded due to inactivity', locale=locale, workspace=workspace
        ),
        'heading': t('Your Workspace is inactive', locale=locale),
        'intro': t(
            'Bots in Workspace “{workspace}” have not received a message for {days} day(s) in a row, so its plugins '
            'were stopped and unloaded. Bots that depend on them cannot work until you reinstall the plugins. '
            'Settings and data are kept.',
            locale=locale,
            workspace=workspace,
            days=days,
        ),
        'count': t('Unloaded plugins', locale=locale),
        'restore': t('Reinstall plugins', locale=locale),
        'upgrade': t(
            'Want to remove this limit? Subscribe to Plus and idle plugins are no longer unloaded.', locale=locale
        ),
        'subscribe': t('Subscribe to Plus', locale=locale),
        'footer': t('Sent by LangBot Cloud because you own this Workspace.', locale=locale),
    }


def render_idle_notice_email(
    *,
    workspace: str,
    plugins: int,
    days: int,
    language: str | None,
    restore_url: str | None,
    upgrade_url: str | None,
) -> tuple[str, str, str]:
    """Return ``(subject, text, html)``; ``language=None`` renders both default languages."""

    locales = (language,) if language in SUPPORTED_LANGUAGES else _UNSET_LANGUAGES
    sections = [_section(locale, workspace=workspace, days=days) for locale in locales]
    first = sections[0]
    subject = ' / '.join([first['subject'], *(s['subject'].removeprefix('[LangBot] ') for s in sections[1:])])

    paragraph = '<p style="margin:20px 0 0;font-size:14px;line-height:1.7;color:#526173;">{}</p>'

    def upgrade_html(section):
        link = (
            f' <a href="{html.escape(upgrade_url, quote=True)}" target="_blank" style="color:#2563eb;">'
            f'{html.escape(section["subscribe"])}</a>'
            if upgrade_url
            else ''
        )
        return paragraph.format(html.escape(section['upgrade']) + link)

    extra = upgrade_html(first)
    for section in sections[1:]:
        extra += paragraph.format(html.escape(section['intro'])) + upgrade_html(section)
    body = render.render_layout(
        subject=subject,
        heading=' / '.join(s['heading'] for s in sections),
        intro=first['intro'],
        rows_html=(
            '<tr><td style="padding:12px 16px;font-size:14px;">'
            f'<span style="color:#5f6f84;">{html.escape(" / ".join(s["count"] for s in sections))}</span>'
            f'<span style="float:right;font-weight:700;color:#111827;">{plugins}</span></td></tr>'
        ),
        extra_html=extra,
        button_label=' / '.join(s['restore'] for s in sections),
        button_url=restore_url,
        footer=' '.join(s['footer'] for s in sections),
    )

    blocks = []
    for section in sections:
        lines = [section['heading'], '', section['intro'], '', f'- {section["count"]}: {plugins}', '']
        if restore_url:
            lines.append(f'{section["restore"]}: {restore_url}')
        lines.append(section['upgrade'])
        if upgrade_url:
            lines.append(f'{section["subscribe"]}: {upgrade_url}')
        blocks.append('\n'.join([*lines, '', section['footer']]))
    return subject, '\n\n---\n\n'.join(blocks) + '\n', body


async def send_idle_notice(ap, workspace_uuid: str, *, plugins: int, days: int, upgrade_url: str | None) -> str:
    """Mail every owner; returns sent | not_configured | no_recipients | failed."""

    email_service = EmailService(ap)
    if not email_service.capability()['enabled']:
        return 'not_configured'
    recipients = await owner_emails(ap, workspace_uuid)
    if not recipients:
        return 'no_recipients'
    async with ap.persistence_mgr.tenant_uow(workspace_uuid) as uow:
        language = await get_workspace_metadata(uow, workspace_uuid, LANGUAGE_KEY)
    subject, text, body = render_idle_notice_email(
        workspace=await workspace_name(ap, workspace_uuid),
        plugins=plugins,
        days=days,
        language=language,
        restore_url=workspace_url(ap, workspace_uuid, '/home/extensions'),
        upgrade_url=upgrade_url,
    )
    statuses = [
        (
            await email_service.send(
                to=[address], subject=subject, text=text, html=body, purpose='Idle Workspace notice email'
            )
        ).status
        for address in recipients
    ]
    # Retrying after a partial success would mail the reached owners twice.
    return 'sent' if 'sent' in statuses else 'failed'
