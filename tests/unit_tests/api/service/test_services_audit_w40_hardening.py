from __future__ import annotations

import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from langbot.pkg.api.http.service import mcp as mcp_service
from langbot.pkg.api.http.service.monitoring import MonitoringService
from langbot.pkg.api.http.service.space import SpaceService


def test_monitoring_csv_escapes_formula_leading_values():
    service = MonitoringService.__new__(MonitoringService)

    assert service._escape_csv_field('=SUM(A1:A2)') == "'=SUM(A1:A2)"
    assert service._escape_csv_field('  @import') == "'  @import"


def test_monitoring_message_preview_skips_malformed_plain_text():
    service = MonitoringService.__new__(MonitoringService)

    assert service._extract_message_text('[{"type": "Plain", "text": 42}]') == ''


def test_monitoring_export_diagnostics_redact_credentials():
    service = MonitoringService.__new__(MonitoringService)
    redact = getattr(service, '_redact_export_text', None)
    assert redact is not None

    result = redact('authorization: Bearer live-token token=second-token')
    assert result == 'authorization: Bearer *** token=***'


@pytest.mark.asyncio
async def test_mcp_log_limit_zero_returns_no_logs_and_caps_large_limits():
    service = mcp_service.MCPService(SimpleNamespace())
    service._require_server = AsyncMock(return_value=(None, {}))
    service.ap.tool_mgr = SimpleNamespace(
        mcp_tool_loader=SimpleNamespace(
            get_session=lambda _context, _name: SimpleNamespace(_log_buffer=list(range(2500)))
        )
    )

    assert await service.get_mcp_server_logs(None, 'server', limit=0) == []
    assert len(await service.get_mcp_server_logs(None, 'server', limit=100000)) == 2000


def test_mcp_resource_limit_is_positive_and_bounded():
    normalize = getattr(mcp_service, '_normalize_mcp_resource_limit', None)
    assert normalize is not None

    assert normalize(1000000) == 64 * 1024
    with pytest.raises(ValueError, match='positive integer'):
        normalize(0)


@pytest.mark.asyncio
async def test_space_token_expiry_accepts_timezone_aware_datetimes():
    ap = SimpleNamespace()
    service = SpaceService(ap)
    user = SimpleNamespace(
        account_type='space',
        space_access_token='access-token',
        space_refresh_token=None,
        space_access_token_expires_at=datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=1),
    )
    service._get_user_by_email = AsyncMock(return_value=user)

    assert await service._ensure_valid_token('user@example.com') == 'access-token'
