from __future__ import annotations

import json
import os
import smtplib
from contextlib import nullcontext
from html.parser import HTMLParser
from types import SimpleNamespace

import httpx
import pytest

from langbot.pkg.workspace.invitation_delivery import (
    InvitationDeliveryResult,
    InvitationDeliveryService,
)


pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def isolated_settings(monkeypatch):
    for key in tuple(os.environ):
        if key.startswith(('EMAIL__', 'WORKSPACE__INVITATIONS__')):
            monkeypatch.delenv(key)


def _app(config: dict) -> SimpleNamespace:
    return SimpleNamespace(
        instance_config=SimpleNamespace(data=config),
        logger=SimpleNamespace(warning=lambda *args, **kwargs: None),
    )


async def test_link_only_delivery_builds_public_web_link_without_secret_capability():
    service = InvitationDeliveryService(
        _app(
            {
                'api': {
                    'webui_url': 'https://public.langbot.example/',
                    'webhook_prefix': 'http://internal:5300',
                }
            }
        )
    )

    assert service.build_invitation_link('lbi_secret') == (
        'https://public.langbot.example/invitations/accept#token=lbi_secret'
    )
    assert service.capability() == {'enabled': False, 'provider': None}
    result = await service.deliver_invitation(
        recipient_email='member@example.com',
        workspace_name='Workspace',
        invitation_link='https://public.langbot.example/invitations/accept#token=lbi_secret',
    )
    assert result == InvitationDeliveryResult(status='link_only', provider=None)


async def test_configured_provider_failure_returns_failed_without_raising(monkeypatch):
    outbox = []

    async def reject(_client, request, **kwargs):
        outbox.append((request.method, json.loads(request.content)))
        return httpx.Response(503, request=request)

    monkeypatch.setattr(httpx.AsyncClient, 'send', reject)
    email = {'provider': 'resend', 'from': 'noreply@example.com', 'resend': {'api_key': 'fixture'}}
    service = InvitationDeliveryService(_app({'workspace': {'invitations': {'email': email}}}))
    assert service.capability() == {'enabled': True, 'provider': 'resend'}
    link = service.build_invitation_link('test-link')
    result = await service.deliver_invitation(
        recipient_email='member@example.com', workspace_name='Research', invitation_link=link
    )
    assert result == InvitationDeliveryResult(status='failed', provider='resend')
    method, payload = outbox[0]
    assert method == 'POST' and payload['to'] == ['member@example.com']
    assert link in payload['text'] and link in payload['html']


async def test_top_level_email_section_and_new_env_names_drive_delivery(monkeypatch):
    service = InvitationDeliveryService(
        _app({'email': {'provider': 'smtp', 'from': 'LangBot <noreply@example.com>', 'smtp': {'host': ''}}})
    )
    assert service.capability() == {'enabled': False, 'provider': None}
    monkeypatch.setenv('EMAIL__SMTP__HOST', 'smtp.example.com')
    assert service.capability() == {'enabled': True, 'provider': 'smtp'}


async def test_environment_mapping_enables_provider_without_leaking_secret(monkeypatch):
    monkeypatch.setenv('WORKSPACE__INVITATIONS__PUBLIC_WEB_URL', 'https://env.langbot.example/')
    monkeypatch.setenv('WORKSPACE__INVITATIONS__EMAIL__PROVIDER', 'smtp')
    monkeypatch.setenv('WORKSPACE__INVITATIONS__EMAIL__FROM', 'LangBot <noreply@example.com>')
    monkeypatch.setenv('WORKSPACE__INVITATIONS__EMAIL__SMTP__HOST', 'smtp.example.com')
    monkeypatch.setenv('WORKSPACE__INVITATIONS__EMAIL__SMTP__PASSWORD', 'smtp-secret')
    service = InvitationDeliveryService(_app({'api': {'webui_url': 'https://config.example'}}))

    assert service.build_invitation_link('lbi_secret') == (
        'https://env.langbot.example/invitations/accept#token=lbi_secret'
    )
    assert service.capability() == {'enabled': True, 'provider': 'smtp'}


class InvitationLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.targets = []
        self.text = []

    def handle_starttag(self, tag, attrs):
        if tag == 'a':
            self.targets.append(dict(attrs).get('href'))

    def handle_data(self, data):
        self.text.append(data)


async def test_oss_smtp_configuration_delivers_the_generic_invitation_email(monkeypatch):
    outbox = []
    transport = SimpleNamespace(send_message=outbox.append)
    monkeypatch.setattr(smtplib, 'SMTP', lambda *args, **kwargs: nullcontext(transport))
    email = {
        'provider': 'smtp',
        'from': 'LangBot <noreply@example.com>',
        'smtp': {'host': 'smtp.example.com', 'starttls': False},
    }
    service = InvitationDeliveryService(_app({'workspace': {'invitations': {'email': email}}}))
    link = 'https://self-hosted.example/invitations/accept#token=test-link&next=<path>'
    workspace = 'Research & Development <Lab>'
    result = await service.deliver_invitation(
        recipient_email='member@example.com', workspace_name=workspace, invitation_link=link
    )
    assert result == InvitationDeliveryResult(status='sent', provider='smtp')
    (message,) = outbox
    assert message['From'] == email['from']
    assert message['To'] == 'member@example.com'
    assert message['Subject'] == f'You were invited to {workspace}'
    plain = message.get_body(preferencelist=('plain',)).get_content()
    html = message.get_body(preferencelist=('html',)).get_content()
    assert link in plain and workspace in plain
    assert 'LangBot' in plain and '7 days' in plain
    assert 'LangBot Cloud' not in plain + html
    assert 'https://langbot.app/docs/langbot-logo.png' in html
    assert 'Research &amp; Development &lt;Lab&gt;' in html and '&amp;next=&lt;path&gt;' in html
    rendered = InvitationLinks()
    rendered.feed(html)
    text = ''.join(rendered.text)
    assert 'Workspace invitation' in text and 'expires in 7 days' in text
    assert 'Accept invitation' in text and 'Open invitation link' in text
    assert rendered.targets == [link, link]
    assert link not in text
