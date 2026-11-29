"""Dialect boundary for the Monitoring summary writer."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy.dialects import postgresql, sqlite

from langbot.pkg.api.http.service.monitoring import MonitoringService


def _service(dialect: str) -> MonitoringService:
    return MonitoringService(
        SimpleNamespace(
            persistence_mgr=SimpleNamespace(
                get_db_engine=lambda: SimpleNamespace(dialect=SimpleNamespace(name=dialect))
            )
        )
    )


@pytest.mark.parametrize(
    ('dialect', 'insert'),
    [('sqlite', sqlite.insert), ('postgresql', postgresql.insert)],
)
def test_summary_writer_binds_engine_dialect(dialect, insert):
    writer = _service(dialect)._summary_writer()

    assert writer._insert is insert
    assert writer._collation == ('C' if dialect == 'postgresql' else 'BINARY')
