"""Verify opt-in live adapters/embedding nightly workflow, P2 bindings, and secret safety."""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

from tools.entrypoints.regression_coverage import (
    check_required_priorities,
    collect,
    load_catalog,
    report,
    write_report,
)
from tools.entrypoints.regression_live import main as live_main, validate_live_environment
from tools.regression.regression_live_cases import (
    OneBotSandboxPeer,
    SEMANTIC_DOCUMENTS,
    SEMANTIC_QUERIES,
    extract_onebot_message_text,
    live_profile,
    redact_payload,
    redact_text,
    validate_live_adapter_config,
    validate_live_embedding_config,
    verify_semantic_ranking,
)

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_PATH = ROOT / '.github/workflows/live-adapters-nightly.yml'


def _valid_embedding_env() -> dict[str, str]:
    return {
        'LIVE_EMBEDDING_API_KEY': 'sk-live-emb-test-secret-01',
        'LIVE_EMBEDDING_BASE_URL': 'https://api.openai.com/v1',
        'LIVE_EMBEDDING_MODEL': 'text-embedding-3-small',
    }


def _valid_adapter_env() -> dict[str, str]:
    return {
        'LIVE_LLM_API_KEY': 'sk-live-llm-test-secret-02',
        'LIVE_LLM_BASE_URL': 'https://api.openai.com/v1',
        'LIVE_LLM_MODEL': 'gpt-4o-mini',
        'LIVE_ONEBOT_ACCESS_TOKEN': 'ob-live-token-secret-03',
        'LIVE_ONEBOT_SELF_ID': '900001',
    }


class LiveWorkflowContractTests(unittest.TestCase):
    def workflow(self) -> dict:
        return yaml.safe_load(WORKFLOW_PATH.read_text(encoding='utf-8'))

    def test_workflow_triggers_exclude_pr_and_push_and_do_not_inflate_default_ci(self):
        wf = self.workflow()
        triggers = wf[True]
        self.assertEqual(set(triggers.keys()), {'schedule', 'workflow_dispatch'})
        self.assertNotIn('pull_request', triggers)
        self.assertNotIn('push', triggers)
        inputs = triggers['workflow_dispatch']['inputs']
        self.assertEqual(inputs['require_live_embedding']['type'], 'boolean')
        self.assertTrue(inputs['require_live_embedding']['default'])
        self.assertEqual(inputs['require_live_adapter']['type'], 'boolean')
        self.assertTrue(inputs['require_live_adapter']['default'])
        self.assertEqual(wf['permissions'], {'contents': 'read'})
        self.assertFalse(wf['concurrency']['cancel-in-progress'])

        for ci_file in (
            '.github/workflows/run-tests.yml',
            '.github/workflows/core-smoke.yml',
            '.github/workflows/daily-endurance.yml',
        ):
            content = (ROOT / ci_file).read_text(encoding='utf-8')
            self.assertNotIn('regression_live', content)
            self.assertNotIn('live-adapters-nightly', content)

    def test_secret_check_steps_fail_closed_when_any_required_secret_is_missing(self):
        wf = self.workflow()
        cases = (
            (
                'live-embedding',
                'Verify required live embedding secrets (fail-closed)',
                _valid_embedding_env(),
            ),
            (
                'live-adapter',
                'Verify required live LLM and adapter secrets (fail-closed)',
                {
                    'LIVE_LLM_API_KEY': 'sk-live-llm-1',
                    'LIVE_LLM_BASE_URL': 'https://api.openai.com/v1',
                    'LIVE_LLM_MODEL': 'gpt-4o-mini',
                },
            ),
        )
        for job_name, step_name, valid_env in cases:
            step = next(s for s in wf['jobs'][job_name]['steps'] if s.get('name') == step_name)
            ok = subprocess.run(
                ['bash', '-e', '-c', step['run']],
                env={**os.environ, **valid_env},
                capture_output=True,
                text=True,
            )
            self.assertEqual(ok.returncode, 0, ok.stderr)

            for missing_key in valid_env:
                with self.subTest(job=job_name, missing=missing_key):
                    broken_env = {**os.environ, **valid_env, missing_key: ''}
                    failed = subprocess.run(
                        ['bash', '-e', '-c', step['run']],
                        env=broken_env,
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(failed.returncode, 1)
                    self.assertIn(missing_key, failed.stderr)
                    self.assertIn('fail-closed', failed.stderr)

    def test_artifact_uploads_exclude_private_dir_and_secret_guard_blocks_leaks(self):
        wf = self.workflow()
        for job_name, run_subdir, env_key in (
            ('live-embedding', '.qa/live/embedding/run', 'LIVE_EMBEDDING_API_KEY'),
            ('live-adapter', '.qa/live/adapter/run', 'LIVE_LLM_API_KEY'),
        ):
            steps = {step.get('name'): step for step in wf['jobs'][job_name]['steps']}
            scan_step = steps['Scan service logs']
            self.assertFalse(scan_step.get('continue-on-error', False))
            self.assertIn('tools.entrypoints.log_scan', scan_step['run'])

            upload_step = next(
                step for step in wf['jobs'][job_name]['steps'] if 'upload-artifact' in step.get('uses', '')
            )
            self.assertNotIn('.private', upload_step['with']['path'])
            self.assertIn("steps.secret_guard.outcome == 'success'", upload_step['if'])

            guard_cmd = steps['Verify artifacts contain no live secrets']['run']
            secret = 'sk-live-super+secret/value'
            with tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                run_dir = root / run_subdir
                (run_dir / '.private').mkdir(parents=True)
                (run_dir / 'suite').mkdir(parents=True)
                # Secrets inside .private are intentionally excluded from upload and ignored by the guard.
                (run_dir / '.private/config.yaml').write_text(f'api_key: {secret}\n', encoding='utf-8')
                (run_dir / 'suite/summary.json').write_text('{"api_key": "[REDACTED]"}\n', encoding='utf-8')
                clean = subprocess.run(
                    ['bash', '-e', '-c', guard_cmd],
                    cwd=root,
                    env={**os.environ, env_key: secret},
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(clean.returncode, 0, clean.stderr)

                (run_dir / 'core.log').write_text(f'leaked={secret}\n', encoding='utf-8')
                leaked = subprocess.run(
                    ['bash', '-e', '-c', guard_cmd],
                    cwd=root,
                    env={**os.environ, env_key: secret},
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(leaked.returncode, 1)
                self.assertIn('core.log', leaked.stderr)

    def test_verdict_job_enforces_selected_lanes_and_rejects_empty_selection(self):
        wf = self.workflow()
        verdict = wf['jobs']['verdict']
        self.assertEqual(set(verdict['needs']), {'live-embedding', 'live-adapter', 'coverage'})
        cmd = verdict['steps'][0]['run']
        cases = (
            (
                True,
                True,
                {'live-embedding': 'success', 'live-adapter': 'success', 'coverage': 'success'},
                0,
            ),
            (
                True,
                False,
                {'live-embedding': 'success', 'live-adapter': 'skipped', 'coverage': 'success'},
                0,
            ),
            (
                False,
                True,
                {'live-embedding': 'skipped', 'live-adapter': 'success', 'coverage': 'success'},
                0,
            ),
            (
                False,
                False,
                {'live-embedding': 'skipped', 'live-adapter': 'skipped', 'coverage': 'skipped'},
                1,
            ),
            (
                True,
                True,
                {'live-embedding': 'skipped', 'live-adapter': 'success', 'coverage': 'success'},
                1,
            ),
            (
                True,
                True,
                {'live-embedding': 'failure', 'live-adapter': 'success', 'coverage': 'success'},
                1,
            ),
            (
                True,
                False,
                {'live-embedding': 'success', 'live-adapter': 'skipped', 'coverage': 'failure'},
                1,
            ),
        )
        for req_emb, req_adp, states, expected_rc in cases:
            with (
                self.subTest(req_emb=req_emb, req_adp=req_adp, states=states),
                tempfile.NamedTemporaryFile() as summary,
            ):
                needs = {name: {'result': result} for name, result in states.items()}
                proc = subprocess.run(
                    ['bash', '-e', '-c', cmd],
                    env={
                        **os.environ,
                        'JOB_RESULTS': json.dumps(needs),
                        'REQUIRE_EMBEDDING': 'true' if req_emb else 'false',
                        'REQUIRE_ADAPTER': 'true' if req_adp else 'false',
                        'GITHUB_SHA': 'deadbeef',
                        'GITHUB_STEP_SUMMARY': summary.name,
                    },
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(proc.returncode, expected_rc, proc.stderr)

    def test_coverage_job_aggregates_live_lanes_and_fails_on_missing_or_empty_selection(self):
        wf = self.workflow()
        agg_cmd = next(
            step['run']
            for step in wf['jobs']['coverage']['steps']
            if step.get('name') == 'Aggregate live P2 contract coverage'
        )
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            bindir = root / 'bin'
            bindir.mkdir()
            (bindir / 'python').symlink_to(sys.executable)

            _, emb_cfg, adp_cfg = validate_live_environment('all', {**_valid_embedding_env(), **_valid_adapter_env()})
            emb_suite = root / '.qa/live-artifacts/embedding/run/suite'
            emb_suite.mkdir(parents=True)
            (emb_suite / 'profile.json').write_text(
                json.dumps(live_profile(['real_embedding'], embedding_config=emb_cfg)), encoding='utf-8'
            )
            (emb_suite / 'cases.json').write_text(
                json.dumps(
                    [
                        {
                            'case': 'live_semantic_embedding',
                            'live_mode': 'real_embedding',
                            'status': 'passed',
                            'assertions': {
                                'embedding_provider_verified': 'passed',
                                'semantic_documents_ingested': 'passed',
                                'semantic_recall_ranking': 'passed',
                                'distractor_filtered': 'passed',
                                'embedding_cleanup': 'passed',
                            },
                        }
                    ]
                ),
                encoding='utf-8',
            )
            adp_suite = root / '.qa/live-artifacts/adapter/run/suite'
            adp_suite.mkdir(parents=True)
            (adp_suite / 'profile.json').write_text(
                json.dumps(live_profile(['real_adapter'], adapter_config=adp_cfg)), encoding='utf-8'
            )
            (adp_suite / 'cases.json').write_text(
                json.dumps(
                    [
                        {
                            'case': 'live_real_adapter',
                            'live_mode': 'real_adapter',
                            'status': 'passed',
                            'assertions': {
                                'adapter_auth_rejected': 'passed',
                                'adapter_private_roundtrip': 'passed',
                                'adapter_group_roundtrip': 'passed',
                                'adapter_ledger_terminal': 'passed',
                                'adapter_cleanup': 'passed',
                            },
                        }
                    ]
                ),
                encoding='utf-8',
            )

            summary = root / 'summary.md'
            base_env = {
                **os.environ,
                'PATH': str(bindir) + os.pathsep + os.environ['PATH'],
                'PYTHONPATH': str(ROOT),
                'GITHUB_STEP_SUMMARY': str(summary),
            }
            ok = subprocess.run(
                ['bash', '-e', '-c', agg_cmd],
                cwd=root,
                env={**base_env, 'REQUIRE_EMBEDDING': 'true', 'REQUIRE_ADAPTER': 'true'},
                capture_output=True,
                text=True,
            )
            self.assertEqual(ok.returncode, 0, ok.stderr)

            empty_sel = subprocess.run(
                ['bash', '-e', '-c', agg_cmd],
                cwd=root,
                env={**base_env, 'REQUIRE_EMBEDDING': 'false', 'REQUIRE_ADAPTER': 'false'},
                capture_output=True,
                text=True,
            )
            self.assertEqual(empty_sel.returncode, 1)

            (adp_suite / 'profile.json').unlink()
            missing_adp = subprocess.run(
                ['bash', '-e', '-c', agg_cmd],
                cwd=root,
                env={**base_env, 'REQUIRE_EMBEDDING': 'true', 'REQUIRE_ADAPTER': 'true'},
                capture_output=True,
                text=True,
            )
            self.assertEqual(missing_adp.returncode, 1)
            self.assertIn('Missing live coverage evidence', missing_adp.stderr)


class LiveValidationAndOracleTests(unittest.TestCase):
    def test_live_config_validation_rejects_missing_loopback_and_mock_inputs(self):
        emb = validate_live_embedding_config(_valid_embedding_env())
        self.assertEqual(emb.model, 'text-embedding-3-small')
        adp = validate_live_adapter_config(_valid_adapter_env())
        self.assertEqual(adp.adapter, 'onebot-v11')
        self.assertEqual(adp.adapter_mode, 'onebot_reverse_ws')

        for mutation in (
            {'LIVE_EMBEDDING_API_KEY': ''},
            {'LIVE_EMBEDDING_BASE_URL': 'http://api.openai.com/v1'},
            {'LIVE_EMBEDDING_BASE_URL': 'https://127.0.0.1:18080/v1'},
            {'LIVE_EMBEDDING_BASE_URL': 'https://localhost/v1'},
            {'LIVE_EMBEDDING_BASE_URL': 'https://user:pass@api.openai.com/v1'},
            {'LIVE_EMBEDDING_MODEL': 'mock-embedding'},
            {'LIVE_EMBEDDING_MODEL': 'stub'},
        ):
            with self.subTest(embedding_mutation=mutation), self.assertRaises(ValueError):
                validate_live_embedding_config({**_valid_embedding_env(), **mutation})

        for mutation in (
            {'LIVE_LLM_API_KEY': '   '},
            {'LIVE_LLM_BASE_URL': 'http://127.0.0.1:18080/v1'},
            {'LIVE_LLM_MODEL': 'mock-chat'},
            {'LIVE_PLATFORM_ADAPTER': 'http_bot'},
            {'LIVE_ADAPTER_MODE': 'fake_mode'},
            {'LIVE_ONEBOT_SELF_ID': 'not-a-number'},
        ):
            with self.subTest(adapter_mutation=mutation), self.assertRaises(ValueError):
                validate_live_adapter_config({**_valid_adapter_env(), **mutation})

    def test_cli_fails_closed_before_creating_output_when_secrets_missing(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / 'should-not-exist'
            with patch.dict(os.environ, {}, clear=True), patch('sys.stderr'):
                rc = live_main(['--mode', 'real_embedding', '--lbctl', 'unused', '--output', str(target)])
            self.assertEqual(rc, 2)
            self.assertFalse(target.exists())

    def test_redaction_strips_raw_and_url_encoded_secrets_recursively(self):
        secret = 'sk-live+abc/123=xyz'
        payload = {
            'error': f'auth failed with {secret} and encoded sk-live%2Babc%2F123%3Dxyz',
            'nested': [{'token': secret}],
        }
        redacted = redact_payload(payload, [secret])
        serialized = json.dumps(redacted)
        self.assertNotIn(secret, serialized)
        self.assertNotIn('sk-live%2Babc%2F123%3Dxyz', serialized)
        self.assertEqual(redact_text(f'Bearer {secret}', [secret]), 'Bearer [REDACTED]')

    def test_semantic_ranking_oracle_requires_top1_target_and_strict_distance_margin(self):
        docs = {spec['key']: {'engine_document_id': f'doc-{spec["key"]}'} for spec in SEMANTIC_DOCUMENTS}
        query_spec = SEMANTIC_QUERIES[0]
        good_top1 = [
            {
                'metadata': {'file_id': 'doc-cardiology'},
                'content': [{'type': 'text', 'text': SEMANTIC_DOCUMENTS[0]['text']}],
                'distance': 0.18,
            }
        ]
        good_top3 = [
            good_top1[0],
            {
                'metadata': {'file_id': 'doc-orbital'},
                'content': [{'type': 'text', 'text': SEMANTIC_DOCUMENTS[1]['text']}],
                'distance': 0.62,
            },
            {
                'metadata': {'file_id': 'doc-baking'},
                'content': [{'type': 'text', 'text': SEMANTIC_DOCUMENTS[2]['text']}],
                'distance': 0.79,
            },
        ]
        result = verify_semantic_ranking(query_spec, good_top1, good_top3, docs)
        self.assertEqual(result['expected_marker'], 'LIVE_SEMANTIC_CARDIO_A1')
        self.assertLess(result['top1_distance'], min(result['distractor_distances']))

        # Distractor ranked first must fail.
        with self.assertRaises(ValueError):
            verify_semantic_ranking(query_spec, [good_top3[2]], list(reversed(good_top3)), docs)

        # Equal or worse distance than a distractor must fail.
        tied_top3 = copy.deepcopy(good_top3)
        tied_top3[1]['distance'] = 0.18
        with self.assertRaises(ValueError):
            verify_semantic_ranking(query_spec, good_top1, tied_top3, docs)

    def test_onebot_sandbox_peer_and_text_extraction(self):
        peer = OneBotSandboxPeer(900001)
        priv = peer.build_message_event('private', 'hello priv')
        grp = peer.build_message_event('group', 'hello grp')
        self.assertEqual(priv['message_type'], 'private')
        self.assertEqual(grp['message_type'], 'group')
        self.assertEqual(grp['group_id'], peer.group_id)
        self.assertEqual(peer.handle_action({'action': 'send_msg'})['retcode'], 0)
        self.assertEqual(peer.handle_action({'action': 'get_group_info'})['data']['group_id'], peer.group_id)
        self.assertEqual(peer.handle_action({'action': 'unknown_action'})['retcode'], 1404)
        self.assertEqual(
            extract_onebot_message_text([{'type': 'text', 'data': {'text': 'LANGBOT_LIVE_ADAPTER_OK_1'}}]),
            'LANGBOT_LIVE_ADAPTER_OK_1',
        )
        self.assertEqual(extract_onebot_message_text('plain-text'), 'plain-text')


class LiveP2CoverageAttributionTests(unittest.TestCase):
    def _write_live_run(
        self,
        root: Path,
        name: str,
        *,
        mode: str,
        profile_override: dict | None = None,
        row_override: dict | None = None,
    ) -> Path:
        run_dir = root / name
        run_dir.mkdir(parents=True)
        _, emb_cfg, adp_cfg = validate_live_environment(mode, {**_valid_embedding_env(), **_valid_adapter_env()})
        prof = live_profile([mode], embedding_config=emb_cfg, adapter_config=adp_cfg)
        if profile_override:
            prof = copy.deepcopy(prof)
            prof.update(profile_override)
        (run_dir / 'profile.json').write_text(json.dumps(prof), encoding='utf-8')
        if mode == 'real_embedding':
            row = {
                'case': 'live_semantic_embedding',
                'live_mode': 'real_embedding',
                'status': 'passed',
                'assertions': {
                    'embedding_provider_verified': 'passed',
                    'semantic_documents_ingested': 'passed',
                    'semantic_recall_ranking': 'passed',
                    'distractor_filtered': 'passed',
                    'embedding_cleanup': 'passed',
                },
            }
        else:
            row = {
                'case': 'live_real_adapter',
                'live_mode': 'real_adapter',
                'status': 'passed',
                'assertions': {
                    'adapter_auth_rejected': 'passed',
                    'adapter_private_roundtrip': 'passed',
                    'adapter_group_roundtrip': 'passed',
                    'adapter_ledger_terminal': 'passed',
                    'adapter_cleanup': 'passed',
                },
            }
        if row_override:
            row.update(row_override)
        (run_dir / 'cases.json').write_text(json.dumps([row]), encoding='utf-8')
        return run_dir

    def test_catalog_has_zero_missing_tests_and_binds_both_p2_contracts_to_live_profile(self):
        catalog = load_catalog()
        unbound = [item['id'] for item in catalog['contracts'] if not item['bindings']]
        self.assertEqual(unbound, [])
        p2 = {item['id']: item for item in catalog['contracts'] if item['priority'] == 'P2'}
        self.assertTrue({'platform.real_adapter', 'retrieval.semantic_embedding'} <= set(p2.keys()))
        self.assertEqual(p2['platform.real_adapter']['bindings'][0]['profile'], 'live')
        self.assertEqual(p2['platform.real_adapter']['bindings'][0]['live_mode'], 'real_adapter')
        self.assertEqual(p2['retrieval.semantic_embedding']['bindings'][0]['profile'], 'live')
        self.assertEqual(p2['retrieval.semantic_embedding']['bindings'][0]['live_mode'], 'real_embedding')

        # live_mode on non-live profile must be rejected by catalog validation.
        broken = copy.deepcopy(catalog)
        broken['contracts'][0]['bindings'][0]['live_mode'] = 'real_adapter'
        with tempfile.TemporaryDirectory() as folder:
            bad_path = Path(folder) / 'catalog.json'
            bad_path.write_text(json.dumps(broken), encoding='utf-8')
            with self.assertRaises(ValueError):
                load_catalog(bad_path)

    def test_mock_and_spoofed_profiles_cannot_satisfy_p2_live_contracts(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)

            # 1. Non-live suite trying to pass identical case names and live_mode must NEVER light up P2.
            mock_dir = root / 'mock-spoof'
            mock_dir.mkdir()
            (mock_dir / 'profile.json').write_text(
                json.dumps(
                    {
                        'coverage_suite': 'smoke',
                        'smoke': {},
                        'cases': [{'name': 'live_semantic_embedding'}, {'name': 'live_real_adapter'}],
                    }
                ),
                encoding='utf-8',
            )
            (mock_dir / 'cases.json').write_text(
                json.dumps(
                    [
                        {
                            'case': 'live_semantic_embedding',
                            'live_mode': 'real_embedding',
                            'status': 'passed',
                            'assertions': {
                                'embedding_provider_verified': 'passed',
                                'semantic_documents_ingested': 'passed',
                                'semantic_recall_ranking': 'passed',
                                'distractor_filtered': 'passed',
                                'embedding_cleanup': 'passed',
                            },
                        },
                        {
                            'case': 'live_real_adapter',
                            'live_mode': 'real_adapter',
                            'status': 'passed',
                            'assertions': {
                                'adapter_auth_rejected': 'passed',
                                'adapter_private_roundtrip': 'passed',
                                'adapter_group_roundtrip': 'passed',
                                'adapter_ledger_terminal': 'passed',
                                'adapter_cleanup': 'passed',
                            },
                        },
                    ]
                ),
                encoding='utf-8',
            )
            mock_out = write_report([mock_dir], root / 'out-mock')
            mock_statuses = {item['id']: item['status'] for item in mock_out['contracts']}
            self.assertEqual(mock_statuses['retrieval.semantic_embedding'], 'not_run')
            self.assertEqual(mock_statuses['platform.real_adapter'], 'not_run')

            # 2. Spoofed live profiles (mock_llm_used=True, http_bot adapter, loopback URL, mock model, raw secret)
            # must produce explicit evidence errors and fail P2 gate.
            spoof_cases = (
                (
                    'mock-llm-true',
                    'real_embedding',
                    {
                        'live': {
                            'mock_llm_used': True,
                            'modes': ['real_embedding'],
                            'embedding': {
                                'base_url': 'https://api.openai.com/v1',
                                'model': 'text-embedding-3-small',
                                'credentials_present': True,
                            },
                        }
                    },
                ),
                (
                    'loopback-embedding',
                    'real_embedding',
                    {
                        'live': {
                            'mock_llm_used': False,
                            'modes': ['real_embedding'],
                            'embedding': {
                                'base_url': 'http://127.0.0.1:18080/v1',
                                'model': 'text-embedding-3-small',
                                'credentials_present': True,
                            },
                        }
                    },
                ),
                (
                    'leaked-secret-field',
                    'real_embedding',
                    {
                        'live': {
                            'mock_llm_used': False,
                            'modes': ['real_embedding'],
                            'embedding': {
                                'base_url': 'https://api.openai.com/v1',
                                'model': 'text-embedding-3-small',
                                'credentials_present': True,
                                'api_key': 'sk-should-not-exist',
                            },
                        }
                    },
                ),
                (
                    'http-bot-adapter',
                    'real_adapter',
                    {
                        'live': {
                            'mock_llm_used': False,
                            'modes': ['real_adapter'],
                            'adapter': {
                                'adapter': 'http_bot',
                                'llm_base_url': 'https://api.openai.com/v1',
                                'llm_model': 'gpt-4o-mini',
                                'credentials_present': True,
                            },
                        }
                    },
                ),
                (
                    'mock-llm-model',
                    'real_adapter',
                    {
                        'live': {
                            'mock_llm_used': False,
                            'modes': ['real_adapter'],
                            'adapter': {
                                'adapter': 'onebot-v11',
                                'llm_base_url': 'https://api.openai.com/v1',
                                'llm_model': 'mock-chat',
                                'credentials_present': True,
                            },
                        }
                    },
                ),
            )
            for label, mode, override in spoof_cases:
                with self.subTest(spoof=label):
                    spoof_dir = self._write_live_run(root, label, mode=mode, profile_override=override)
                    rows, errors = collect(spoof_dir)
                    self.assertTrue(errors)
                    data = report(load_catalog(), rows, errors)
                    statuses = {item['id']: item['status'] for item in data['contracts']}
                    self.assertEqual(statuses['retrieval.semantic_embedding'], 'not_run')
                    self.assertEqual(statuses['platform.real_adapter'], 'not_run')
                    self.assertFalse(check_required_priorities(data, ('P2',))['passed'])

    def test_valid_single_and_dual_live_runs_pass_p2_coverage_gate(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            emb_dir = self._write_live_run(root, 'live-emb', mode='real_embedding')
            adp_dir = self._write_live_run(root, 'live-adp', mode='real_adapter')

            # Single-lane embedding run lights up only retrieval.semantic_embedding.
            emb_only = write_report([emb_dir], root / 'out-emb')
            self.assertEqual(emb_only['evidence_errors'], [])
            emb_statuses = {item['id']: item['status'] for item in emb_only['contracts']}
            self.assertEqual(emb_statuses['retrieval.semantic_embedding'], 'passed')
            self.assertEqual(emb_statuses['platform.real_adapter'], 'not_run')

            # Dual-lane live run lights up both live P2 contracts without secrets.
            both = write_report([emb_dir, adp_dir], root / 'out-both')
            self.assertEqual(both['evidence_errors'], [])
            both_statuses = {item['id']: item['status'] for item in both['contracts']}
            self.assertEqual(both_statuses['retrieval.semantic_embedding'], 'passed')
            self.assertEqual(both_statuses['platform.real_adapter'], 'passed')
            self.assertEqual(both['priorities']['P2']['status']['missing_test'], 0)
            encoded = (root / 'out-both/coverage.json').read_text(encoding='utf-8')
            for secret in ('sk-live-emb-test-secret-01', 'sk-live-llm-test-secret-02', 'ob-live-token-secret-03'):
                self.assertNotIn(secret, encoded)

            # Combined with the CLI P2 suite, the full P2 priority gate achieves 5/5 (100%) PASS.
            cli_dir = root / 'cli-suite'
            cli_dir.mkdir()
            (cli_dir / 'profile.json').write_text(
                json.dumps(
                    {
                        'coverage_suite': 'cli',
                        'smoke': {},
                        'cases': [
                            {'name': 'cli.identity'},
                            {'name': 'cli.pipeline_roundtrip'},
                            {'name': 'cli.invalid_credential'},
                        ],
                    }
                ),
                encoding='utf-8',
            )
            (cli_dir / 'cases.json').write_text(
                json.dumps(
                    [
                        {
                            'case': 'cli.identity',
                            'status': 'passed',
                            'assertions': {
                                'cli_chain': 'passed',
                                'workspace_identity': 'passed',
                                'capability_discovery': 'passed',
                            },
                        },
                        {
                            'case': 'cli.pipeline_roundtrip',
                            'status': 'passed',
                            'assertions': {
                                'cli_chain': 'passed',
                                'create_identity': 'passed',
                                'cli_get': 'passed',
                                'cli_list': 'passed',
                                'create_state': 'passed',
                                'update_state': 'passed',
                            },
                        },
                        {
                            'case': 'cli.invalid_credential',
                            'status': 'passed',
                            'assertions': {
                                'cli_chain': 'passed',
                                'credential_rejected': 'passed',
                                'error_signal': 'passed',
                            },
                        },
                    ]
                ),
                encoding='utf-8',
            )
            full_p2 = write_report([cli_dir, emb_dir, adp_dir], root / 'out-full-p2', require_priorities=('P2',))
            self.assertEqual(full_p2['evidence_errors'], [])
            self.assertTrue(full_p2['priority_gate']['passed'])
            self.assertEqual(full_p2['priorities']['P2']['passed'], 5)
            self.assertEqual(full_p2['priorities']['P2']['total'], 5)
            self.assertEqual(full_p2['priorities']['P2']['achievement_percent'], 100.0)


if __name__ == '__main__':
    unittest.main()
