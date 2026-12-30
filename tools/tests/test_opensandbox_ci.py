"""Prove the OpenSandbox gates fail without live, correctly attributed evidence."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools.runners.ci_engine import opensandbox_environment
from tools.runners.opensandbox_ci import provider_timings
from tools.runners.profiled_mixload import box_evidence
from tools.capabilities.report import _mixed_phase_metrics


class OpenSandboxRegressionTests(unittest.TestCase):
    def test_local_box_only_requires_explicit_egress_and_key_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            key = Path(tmp) / 'key'
            key.touch()
            values = {
                'LANGBOT_OPENSANDBOX_URL': 'http://127.0.0.1:18089',
                'LANGBOT_OPENSANDBOX_API_KEY_FILE': str(key),
                'LANGBOT_OPENSANDBOX_EGRESS_MODE': 'dns+nft',
                'LANGBOT_OPENSANDBOX_IMAGE': 'sandbox:qa',
                'LANGBOT_OPENSANDBOX_CLOUD': '1',
            }
            with patch.dict('os.environ', values, clear=True):
                self.assertNotIn('LANGBOT_OPENSANDBOX_CLOUD', opensandbox_environment())
            for field, value in [('URL', 'https://sandbox.example'), ('API_KEY_FILE', ''), ('EGRESS_MODE', '')]:
                with patch.dict('os.environ', {**values, f'LANGBOT_OPENSANDBOX_{field}': value}):
                    with self.assertRaises(ValueError):
                        opensandbox_environment()

    def test_logical_session_id_cannot_replace_the_guest_hostname(self):
        case = {'box_exec': {'count': 2, 'backend': 'opensandbox'}}

        def receipt(host):
            data = {'backend': 'opensandbox', 'exit_code': 0, 'session_id': 'logical', 'stdout': host}
            return None, json.dumps({'tool_name': 'exec', 'result': data})

        first = receipt('LB_BOX_HOST=abc')
        with patch('tools.runners.profiled_mixload.run_event_rows') as rows:
            rows.return_value = [first, first]
            self.assertEqual(box_evidence(None, 'run', case), 'abc')
            for other in ('', 'LB_BOX_HOST=other'):
                rows.return_value = [first, receipt(other)]
                with self.assertRaises(ValueError):
                    box_evidence(None, 'run', case)

    def test_every_workload_instance_must_be_retired(self):
        prefix = 'box_provider backend=opensandbox action='
        create = prefix + 'create sandbox_ref=a result=ok duration_ms=12.0'
        execute = prefix + 'exec sandbox_ref=a result=completed duration_ms=2.0'
        stop = prefix + 'stop sandbox_ref=a result=ok duration_ms=3.0'
        self.assertEqual(provider_timings([create, execute, stop], 1)['exec']['count'], 1)
        for rows in (
            [create, execute],
            [create, stop],
            [create, execute, stop, stop],
            [create, execute.replace('completed', 'nonzero'), stop],
            [create, execute.replace('ref=a', 'ref=b'), stop],
        ):
            with self.assertRaises(ValueError):
                provider_timings(rows, 1)

    def test_successful_rate_accounts_for_drain_even_if_all_requests_were_sent(self):
        phase = dict(planned_requests=12, requests=12, delivery_ratio=1.0, achieved_rps=3, target_rps=4)
        metrics = _mixed_phase_metrics(None, phase)
        self.assertEqual(metrics['Successful RPS / target'], '75.00%')
        self.assertEqual(metrics['Sent / planned'], '100.00%')
