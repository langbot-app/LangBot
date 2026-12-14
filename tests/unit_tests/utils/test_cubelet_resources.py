import hashlib
from unittest.mock import Mock, patch

import pytest

from scripts.probes import cubelet_resources as probe


def test_correlate_only_allowlisted_cubelet_metrics():
    samples = probe.parse_samples(
        """# TYPE cubesandbox_node_sandbox_count gauge
cubesandbox_node_sandbox_count 1
cubesandbox_host_sandbox_cpu_usage_seconds_total{sandbox_id="sbx-01"} 1.25e1
cubesandbox_host_sandbox_cpu_throttled_periods_total{sandbox_id="sbx-01"} 3
cubesandbox_guest_workload_memory_current_bytes{container_id="sbx-01",sandbox_id="sbx-01"} 64
cubesandbox_guest_workload_memory_failures_total{sandbox_id="sbx-01",container_id="sbx-01"} 2
cubesandbox_guest_workload_memory_limit_bytes{sandbox_id="sbx-01",container_id="other"} 999
cubesandbox_host_sandbox_memory_limit_bytes{sandbox_id="sbx-01",extra="private"} 999
cubesandbox_host_sandbox_memory_limit_bytes{sandbox_id="sbx-01"} NaN
cubesandbox_host_sandbox_unknown{sandbox_id="sbx-01"} 999"""
    )
    ref = hashlib.sha256(b'sbx-01').hexdigest()[:16]
    assert samples == [
        {'scope': 'node', 'sandbox_count': 1},
        {
            'scope': 'host_sandbox',
            'sandbox_ref': ref,
            'cpu_usage_seconds_total': 12.5,
            'cpu_throttled_periods_total': 3,
        },
        {'scope': 'guest_workload', 'sandbox_ref': ref, 'memory_current_bytes': 64, 'memory_failures_total': 2},
    ]


@pytest.mark.parametrize('status,payload', [(302, b''), (200, b'bad'), (200, b'x' * (probe._MAX_BYTES + 1))])
def test_invalid_scrape_is_not_an_idle_node(status, payload):
    response = Mock(status=status)
    response.read.return_value = payload
    with patch.object(probe, 'HTTPConnection') as connect:
        client = connect.return_value
        client.getresponse.return_value = response
        with pytest.raises((probe.HTTPException, ValueError)):
            probe.collect()
        connect.assert_called_once_with('127.0.0.1', 9998, timeout=3)
        client.request.assert_called_once_with('GET', '/v1/metrics/resource')
        client.close.assert_called_once()


def test_idle_node_has_no_fabricated_sandbox_samples():
    assert probe.parse_samples('cubesandbox_node_sandbox_count 0') == [{'scope': 'node', 'sandbox_count': 0}]
