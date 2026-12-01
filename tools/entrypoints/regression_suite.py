#!/usr/bin/env python3
"""Prepare an lbctl regression from JSON, run load phases, and clean owned resources."""

import argparse
import copy
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import urllib.error
import urllib.request
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from tools.regression.regression_api_checks import expected_access
from tools.regression.http_bot import group_request, valid_group_settings
from tools.regression.resource_cleanup import verify_cleanup


KINDS = {'provider', 'model', 'pipeline', 'knowledge-base', 'bot'}
REFERENCE = re.compile(r'\$\{([a-zA-Z][a-zA-Z0-9_-]*)\}')


def resolve(value, variables):
    if isinstance(value, dict):
        return {key: resolve(item, variables) for key, item in value.items()}
    if isinstance(value, list):
        return [resolve(item, variables) for item in value]
    if isinstance(value, str):
        return REFERENCE.sub(lambda match: str(variables[match[1]]), value)
    return value


def merge(base, patch):
    result = copy.deepcopy(base)
    for key, value in patch.items():
        result[key] = (
            merge(result[key], value) if isinstance(value, dict) and isinstance(result.get(key), dict) else value
        )
    return result


def contains_fields(actual, expected):
    """Check submitted fields while allowing server-generated defaults."""
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(
            key in actual and contains_fields(actual[key], value) for key, value in expected.items()
        )
    if isinstance(expected, list):
        return (
            isinstance(actual, list)
            and len(actual) == len(expected)
            and all(contains_fields(left, right) for left, right in zip(actual, expected))
        )
    return actual == expected


def number(value, label, *, minimum=0, integer=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f'{label} must be a finite number')
    if value < minimum or (integer and not isinstance(value, int)):
        raise ValueError(f'{label} must be {"an integer " if integer else ""}>= {minimum}')


LOAD_ARGUMENTS = (
    ('--duration', 'duration_seconds', float, 'Override duration_seconds in every phase'),
    ('--rps', 'rps', float, 'Override RPS in every phase'),
    ('--workers', 'workers', int, 'Override workers in every phase'),
    ('--groups', 'groups', int, 'Override group count in every group phase'),
    ('--members-per-group', 'members_per_group', int, 'Override member count per group'),
)


def add_load_arguments(parser):
    for flag, field, kind, help_text in LOAD_ARGUMENTS:
        parser.add_argument(flag, dest=field, type=kind, help=help_text)


def phase_overrides(args):
    return {field: value for _, field, _, _ in LOAD_ARGUMENTS if (value := getattr(args, field)) is not None}


def validate(profile, *, load_overrides=None):
    """Apply explicit load overrides to every phase and validate the resulting suite."""
    if not isinstance(profile, dict) or profile.get('version') != 1:
        raise ValueError('profile version must be 1')
    allowed = {
        'version',
        'cli',
        'vars',
        'plugins',
        'resources',
        'cases',
        'phases',
        'observe',
        'cleanup',
        'thresholds',
        'smoke',
        'verification',
        'resource_limits',
        'coverage_suite',
        'database_backend',
        'execution',
        'performance_mode',
        'scenario_groups',
    }
    if extra := profile.keys() - allowed:
        raise ValueError(f'unknown profile fields: {sorted(extra)}')
    for field in ('cli', 'vars', 'observe', 'thresholds'):
        if field in profile and not isinstance(profile[field], dict):
            raise ValueError(f'{field} must be an object')
    for field in ('plugins', 'resources', 'cases', 'phases'):
        if field in profile and (
            not isinstance(profile[field], list) or any(not isinstance(item, dict) for item in profile[field])
        ):
            raise ValueError(f'{field} must be an array of objects')
    if load_overrides:
        if 'smoke' in profile:
            raise ValueError('Load overrides are not applicable to smoke mode')
        for phase in profile.get('phases', []):
            phase.update(load_overrides)
    if 'coverage_suite' in profile and not re.fullmatch(r'[a-z][a-z0-9_-]*', str(profile['coverage_suite'])):
        raise ValueError('coverage_suite must be a stable suite identifier')
    if 'database_backend' in profile and profile['database_backend'] not in {'sqlite', 'postgresql'}:
        raise ValueError('database_backend must be sqlite or postgresql')
    if profile.get('performance_mode', 'gate') not in {'gate', 'observe'}:
        raise ValueError('performance_mode must be gate or observe')
    if 'scenario_groups' in profile:
        from tools.regression.regression_local_cases import GROUPS

        groups = profile['scenario_groups']
        if (
            not isinstance(groups, list)
            or any(not isinstance(name, str) or name not in GROUPS for name in groups)
            or len(groups) != len(set(groups))
        ):
            raise ValueError('scenario_groups must contain unique supported local groups')
    execution = profile.get('execution')
    if execution is not None:
        if (
            'smoke' not in profile
            or not isinstance(execution, dict)
            or set(execution) != {'total_seconds', 'drain_seconds', 'cooldown_seconds'}
        ):
            raise ValueError('execution requires finite smoke cases and total_seconds/drain_seconds/cooldown_seconds')
        for key, value in execution.items():
            number(value, f'execution.{key}', minimum=0.001)
        if execution['drain_seconds'] + execution['cooldown_seconds'] >= execution['total_seconds']:
            raise ValueError('execution reserves must leave time for required cases')
    cli = profile.get('cli', {})
    if not isinstance(cli, dict) or cli.keys() - {'config', 'executable'}:
        raise ValueError('cli accepts config and executable')
    if not isinstance(cli.get('config'), str) or not cli['config']:
        raise ValueError('cli.config must name a Workspace-bound lbctl config')
    variables = {'profile_dir': '.', 'run_dir': '.', 'workspace_uuid': 'workspace', 'group_secret': 'private'}
    supplied = profile.get('vars', {})
    if not isinstance(supplied, dict) or variables.keys() & supplied.keys():
        raise ValueError('vars must be an object without reserved names')
    if any(not isinstance(value, (str, int, float)) or '${' in str(value) for value in supplied.values()):
        raise ValueError('vars values must be scalar literals, without nested references')
    variables.update(supplied)
    for plugin in profile.get('plugins', []):
        if plugin.keys() - {'source', 'file'}:
            raise ValueError('plugins accept source and file')
        if plugin.get('source') not in {'local', 'github', 'marketplace'} or not plugin.get('file'):
            raise ValueError('plugins need source local/github/marketplace and file')
        resolve(plugin, variables)
    for item in profile.get('resources', []):
        if item.keys() - {'id', 'kind', 'type', 'body', 'documents'}:
            raise ValueError('unknown resource field')
        name = item.get('id', '')
        if not re.fullmatch(r'[a-zA-Z][a-zA-Z0-9_-]*', name) or name in variables:
            raise ValueError(f'invalid or duplicate resource id: {name}')
        if item.get('kind') not in KINDS or not isinstance(item.get('body'), dict):
            raise ValueError(f'{name}: resource needs kind and body')
        if 'uuid' in item['body']:
            raise ValueError(f'{name}: resources must create new objects; body.uuid is forbidden')
        if item['kind'] == 'bot' and (
            item['body'].get('adapter') != 'http_bot'
            or not isinstance(item['body'].get('adapter_config'), dict)
            or item['body'].get('adapter_config', {}).get('inbound_secret') != '${group_secret}'
            or not any(
                isinstance(case.get('http_group'), dict) and '${' + name + '}' in case['http_group'].get('url', '')
                for case in profile.get('cases', [])
            )
        ):
            raise ValueError('Bot resources require http_bot, ${group_secret}, and a matching http_group case')
        if item['kind'] == 'model' and item.get('type') not in {'llm', 'embedding', 'rerank'}:
            raise ValueError(f'{name}: model type must be llm/embedding/rerank')
        resolve(item['body'], variables)  # References must point backwards; never guess missing UUIDs.
        variables[name] = name
        documents = item.get('documents', [])
        if not isinstance(documents, list) or any(not isinstance(doc, dict) for doc in documents):
            raise ValueError(f'{name}: documents must be an array of objects')
        for document in documents:
            if item['kind'] != 'knowledge-base' or not document.get('file') or not document.get('parser_plugin_id'):
                raise ValueError(f'{name}: documents need file and parser_plugin_id on a knowledge-base')
            resolve(document, variables)
    verification = profile.get('verification')
    if verification is not None:
        if (
            'smoke' in profile
            or not isinstance(verification, dict)
            or verification.keys() - {'ledger_db', 'timeout_seconds'}
        ):
            raise ValueError('verification is a load-only ledger configuration')
        if not isinstance(verification.get('ledger_db'), str) or not verification['ledger_db']:
            raise ValueError('verification.ledger_db is required')
        resolve(verification, variables)
        number(verification.get('timeout_seconds', 5), 'verification timeout', minimum=0.001)
    cases = profile.get('cases')
    if not isinstance(cases, list) or not cases:
        raise ValueError('cases must be a non-empty array')
    names = set()
    for case in cases:
        if case.keys() - {
            'name',
            'weight',
            'args',
            'expect',
            'body',
            'http_group',
            'box_exec',
            'attachment',
            'stage',
            'mock_requests',
            'fields',
            'forbid',
            'reject_group',
            'http_probe',
            'reset_group',
            'scenario',
        }:
            raise ValueError('unknown case field')
        if not isinstance(case.get('name'), str) or not case['name'] or case['name'] in names:
            raise ValueError('case names must be non-empty and unique')
        names.add(case['name'])
        if 'stage' in case and (not isinstance(case['stage'], str) or not case['stage']):
            raise ValueError('case stage must be a non-empty string')
        if (
            any(key in case for key in ('mock_requests', 'reject_group', 'http_probe', 'reset_group'))
            and 'smoke' not in profile
        ):
            raise ValueError('extended case checks require smoke mode')
        if 'fields' in case and (not isinstance(case['fields'], dict) or not case['fields']):
            raise ValueError('fields must be a non-empty mapping of dotted paths to exact values')
        if 'fields' in case and any(not isinstance(key, str) or not key for key in case['fields']):
            raise ValueError('field paths must be non-empty strings')
        if 'forbid' in case and (
            not isinstance(case['forbid'], list)
            or not case['forbid']
            or any(not isinstance(item, str) or not item for item in case['forbid'])
        ):
            raise ValueError('forbid must contain non-empty response substrings')
        if 'mock_requests' in case:
            requests = case['mock_requests']
            if not isinstance(requests, list) or not requests or not profile.get('smoke', {}).get('mock_records'):
                raise ValueError('mock_requests requires expected requests and smoke.mock_records')
            for request in requests:
                if not isinstance(request, dict) or set(request) != {'model', 'status', 'stream'}:
                    raise ValueError('mock_requests entries require model, status and stream')
                if (
                    not isinstance(request['model'], str)
                    or not request['model']
                    or not isinstance(request['stream'], bool)
                ):
                    raise ValueError('invalid mock request model/stream')
                number(request['status'], 'mock request status', minimum=100, integer=True)
        if 'reject_group' in case and (
            'http_group' not in case
            or case['reject_group']
            not in (
                'missing_signature',
                'bad_signature',
                'expired_signature',
                'future_signature',
                'bad_timestamp',
                'tampered_body',
                'invalid_json',
                'invalid_object',
                'missing_session',
                'invalid_message',
            )
            or any(key in case for key in ('box_exec', 'attachment', 'mock_requests'))
        ):
            raise ValueError('reject_group must name a signature rejection on an HTTP group case')
        if 'reset_group' in case and (
            case['reset_group'] is not True or 'http_group' not in case or 'reject_group' in case
        ):
            raise ValueError('reset_group requires an accepted group case')
        if 'scenario' in case:
            from tools.regression.regression_local_cases import modules

            handlers = modules()
            if (
                'smoke' not in profile
                or not isinstance(case['scenario'], str)
                or not any(
                    case['scenario'] in module.CASE_NAMES and name in profile.get('scenario_groups', [])
                    for name, module in handlers.items()
                )
                or any(key in case for key in ('args', 'body', 'http_probe', 'http_group', 'box_exec', 'attachment'))
            ):
                raise ValueError('scenario must name a supported finite local case without another request mode')
        elif 'http_probe' in case:
            probe = case['http_probe']
            if (
                not isinstance(probe, dict)
                or set(probe) != {'url', 'auth'}
                or probe['auth'] not in ('missing', 'invalid')
                or not resolve(probe['url'], variables).startswith(('http://', 'https://'))
                or any(key in case for key in ('args', 'body', 'http_group', 'box_exec', 'attachment'))
            ):
                raise ValueError('http_probe requires url/auth without CLI or group inputs')
        elif 'http_group' in case:
            settings = case['http_group']
            if (
                'args' in case
                or 'body' in case
                or not isinstance(settings, dict)
                or not valid_group_settings(settings)
                or not resolve(settings['url'], variables).startswith(('http://', 'https://'))
                or settings['secret_env'] != 'LANGBOT_QA_GROUP_SECRET'
            ):
                raise ValueError(
                    'http_group needs url, message and secret_env=LANGBOT_QA_GROUP_SECRET; no CLI args/body'
                )
        elif (
            not isinstance(case.get('args'), list)
            or not case['args']
            or not all(isinstance(x, str) for x in case['args'])
        ):
            raise ValueError('case args must be a non-empty string array')
        if not isinstance(case.get('expect'), str) or not case['expect']:
            raise ValueError('case expect must be a non-empty string')
        number(case.get('weight', 1), 'case weight', minimum=1, integer=True)
        resolve(case, variables)
        if 'body' in case and (not isinstance(case['body'], dict) or '--file' in case['args']):
            raise ValueError('case body must be an object and cannot coexist with --file')
        if 'box_exec' in case:
            check = case['box_exec']
            if (
                not isinstance(check, dict)
                or not {'count', 'backend', 'stdout'} <= set(check)
                or check.keys() - {'count', 'backend', 'stdout', 'exit_code', 'stderr'}
            ):
                raise ValueError('box_exec requires count, backend and stdout')
            if 'exit_code' in check:
                number(check['exit_code'], 'box_exec.exit_code', minimum=0, integer=True)
            if 'stderr' in check and not isinstance(check['stderr'], str):
                raise ValueError('box_exec.stderr must be a string')
            number(check['count'], 'box_exec.count', minimum=1, integer=True)
            if any(not isinstance(check[k], str) or not check[k] for k in ('backend', 'stdout')):
                raise ValueError('box_exec backend/stdout must be non-empty strings')
            if 'smoke' not in profile and verification is None:
                raise ValueError('box_exec requires smoke or load verification')
            if 'http_group' not in case and case.get('args', [])[:2] != ['pipeline', 'run']:
                raise ValueError('box_exec requires a Pipeline or group case')
        if 'attachment' in case:
            check = case['attachment']
            if (
                ('smoke' not in profile and verification is None)
                or case.get('args', [])[:2] != ['pipeline', 'run']
                or not isinstance(check, dict)
                or set(check) != {'name', 'text'}
                or any(not isinstance(value, str) or not value for value in check.values())
            ):
                raise ValueError('attachment requires name/text on a smoke Pipeline case')
    if sum(case.get('weight', 1) for case in cases) > 1000:
        raise ValueError('total case weight must be <= 1000')
    smoke = profile.get('smoke')
    if 'smoke' in profile:
        if not isinstance(smoke, dict) or smoke.keys() - {
            'ledger_db',
            'mock_records',
            'timeout_seconds',
            'group_turns',
            'groups_per_case',
            'required_plugins',
        }:
            raise ValueError('invalid smoke settings')
        if not isinstance(smoke.get('ledger_db'), str) or not smoke['ledger_db']:
            raise ValueError('smoke.ledger_db must name the target Core SQLite database')
        if 'mock_records' in smoke and (not isinstance(smoke['mock_records'], str) or not smoke['mock_records']):
            raise ValueError('smoke.mock_records must name the dedicated mock recording file')
        resolve(smoke, variables)
        number(smoke.get('timeout_seconds', 30), 'smoke timeout_seconds', minimum=0.001)
        number(smoke.get('group_turns', 2), 'smoke group_turns', minimum=2, integer=True)
        number(smoke.get('groups_per_case', 2), 'smoke groups_per_case', minimum=2, integer=True)
        if smoke.get('group_turns', 2) > 10 or smoke.get('groups_per_case', 2) > 10:
            raise ValueError('smoke group_turns/groups_per_case must be <= 10')
        required = smoke.get('required_plugins', [])
        if not isinstance(required, list) or any(not isinstance(p, str) or not p for p in required):
            raise ValueError('smoke.required_plugins must be an array of plugin IDs')
        if profile.get('phases') or profile.get('thresholds'):
            raise ValueError('smoke uses fixed case counts; load phases/thresholds are not applicable')
    phases = profile.get('phases', [])
    if not isinstance(phases, list) or (smoke is None and not phases):
        raise ValueError('phases must be a non-empty array')
    names = set()
    for phase in phases:
        name = phase.get('name', '')
        if not re.fullmatch(r'[a-zA-Z][a-zA-Z0-9_-]*', name) or name in names:
            raise ValueError('phase names must be unique simple names')
        names.add(name)
        if phase.keys() - {
            'name',
            'duration_seconds',
            'rps',
            'workers',
            'sender_workers',
            'cooldown_seconds',
            'groups',
            'members_per_group',
            'max_requests',
            'arrival_mode',
            'queue_capacity',
            'drain_all',
            'drain_timeout_seconds',
            'scenario_weights',
            'min_delivery_ratio',
        }:
            raise ValueError(f'{name}: unknown phase field')
        number(phase.get('duration_seconds'), 'duration_seconds', minimum=0.001)
        number(phase.get('rps'), 'rps', minimum=0.001)
        number(phase.get('workers'), 'workers', minimum=1, integer=True)
        if 'sender_workers' in phase:
            number(phase['sender_workers'], 'sender_workers', minimum=1, integer=True)
            if phase['sender_workers'] > 256:
                raise ValueError('sender_workers must be <= 256')
        number(phase.get('cooldown_seconds', 0), 'cooldown_seconds')
        if 'max_requests' in phase:
            number(phase['max_requests'], 'max_requests', minimum=1, integer=True)
        arrival_mode = phase.get('arrival_mode', 'paced')
        if not isinstance(arrival_mode, str) or arrival_mode not in {'paced', 'open-loop'}:
            raise ValueError('arrival_mode must be paced or open-loop')
        if 'queue_capacity' in phase:
            number(phase['queue_capacity'], 'queue_capacity', minimum=0, integer=True)
            if phase.get('arrival_mode') != 'open-loop':
                raise ValueError('queue_capacity requires open-loop arrival_mode')
            if phase['queue_capacity'] == 0 and not phase.get('drain_all'):
                raise ValueError('queue_capacity zero requires drain_all')
        if 'drain_all' in phase and not isinstance(phase['drain_all'], bool):
            raise ValueError('drain_all must be boolean')
        if 'drain_timeout_seconds' in phase:
            number(phase['drain_timeout_seconds'], 'drain_timeout_seconds', minimum=0.001)
        if phase.get('drain_all') and arrival_mode != 'open-loop':
            raise ValueError('drain_all requires open-loop arrival_mode')
        if phase.get('arrival_mode') == 'open-loop' and 'max_requests' in phase:
            raise ValueError('open-loop arrival_mode cannot use max_requests')
        if phase['workers'] > 32:
            raise ValueError('workers must be <= 32')
        number(phase.get('groups', 0), 'groups', integer=True)
        number(phase.get('members_per_group', 3), 'members_per_group', minimum=1, integer=True)
        if phase.get('groups', 0) > 4096 or phase.get('members_per_group', 3) > 1000:
            raise ValueError('groups must be <= 4096 and members_per_group <= 1000')
        phase_cases = cases
        if 'scenario_weights' in phase:
            if arrival_mode == 'open-loop':
                raise ValueError('scenario_weights uses fixed group slots and cannot use open-loop arrival_mode')
            weights = phase['scenario_weights']
            catalogue = {case['name']: case for case in cases}
            if (
                not isinstance(weights, list)
                or not weights
                or any(
                    not isinstance(item, list)
                    or len(item) != 2
                    or not isinstance(item[0], str)
                    or item[0] not in catalogue
                    or type(item[1]) is not int
                    or not 1 <= item[1] <= 1000
                    for item in weights
                )
                or len({name for name, _ in weights}) != len(weights)
                or sum(weight for _, weight in weights) > 1000
            ):
                raise ValueError(f'{name}: invalid scenario weights')
            if not phase.get('groups') or phase['groups'] % sum(weight for _, weight in weights):
                raise ValueError(f'{name}: groups must be a positive multiple of total scenario weight')
            if verification is None:
                raise ValueError('Configurable mixload requires ledger verification')
            phase_cases = [dict(catalogue[case_name], weight=weight) for case_name, weight in weights]
        if 'min_delivery_ratio' in phase:
            number(phase['min_delivery_ratio'], 'min_delivery_ratio')
            if 'scenario_weights' not in phase or phase['min_delivery_ratio'] > 1:
                raise ValueError('min_delivery_ratio requires configurable mixload and must be <= 1')
        group_cases = ['http_group' in case for case in phase_cases]
        if any(group_cases) and (
            not all(group_cases) or phase.get('groups', 0) < sum(case.get('weight', 1) for case in phase_cases)
        ):
            raise ValueError('group phases need only http_group cases and enough groups for all weighted cases')
        if not any(group_cases) and phase.get('groups', 0):
            raise ValueError('groups require http_group cases')
    if profile.get('cleanup', 'on-success') not in {'always', 'on-success', 'never'}:
        raise ValueError('cleanup must be always/on-success/never')
    thresholds = profile.get('thresholds', {})
    if extra := thresholds.keys() - {'min_rps_ratio', 'max_p95_seconds', 'max_arrival_p95_seconds'}:
        raise ValueError(f'unknown thresholds: {sorted(extra)}')
    number(thresholds.get('min_rps_ratio', 0), 'min_rps_ratio')
    if thresholds.get('min_rps_ratio', 0) > 1:
        raise ValueError('min_rps_ratio must be <= 1')
    for metric in ('max_p95_seconds', 'max_arrival_p95_seconds'):
        if not isinstance(thresholds.get(metric, {}), dict):
            raise ValueError(f'{metric} must map case names to seconds')
        for name, value in thresholds.get(metric, {}).items():
            if name not in {case['name'] for case in cases}:
                raise ValueError(f'unknown case in {metric}: {name}')
            number(value, metric, minimum=0.001)
    if thresholds.get('max_arrival_p95_seconds') and any(phase.get('arrival_mode') != 'open-loop' for phase in phases):
        raise ValueError('max_arrival_p95_seconds requires open-loop phases')
    if 'resource_limits' in profile:
        if 'smoke' in profile and execution is None:
            raise ValueError('resource_limits requires measured load and cooldown phases')
        from tools.entrypoints.regression_analysis import validate_resource_limits

        validate_resource_limits(profile['resource_limits'])
    observed = resolve(profile.get('observe', {}), variables)
    if not isinstance(observed, dict) or observed.keys() - {
        'health',
        'pids',
        'pid_files',
        'containers',
        'box_data_root',
        'service_logs',
    }:
        raise ValueError('observe accepts health, pids, pid_files, containers, box_data_root, service_logs')
    if 'box_data_root' in observed and (
        not isinstance(observed['box_data_root'], str) or not observed['box_data_root']
    ):
        raise ValueError('observe.box_data_root must name the deployment Box data directory')
    if 'service_logs' in observed:
        if not isinstance(observed['service_logs'], dict) or any(
            not isinstance(name, str) or not name or not isinstance(path, str) or not path
            for name, path in observed['service_logs'].items()
        ):
            raise ValueError('observe.service_logs must map non-empty service names to paths')
    if not isinstance(observed.get('health'), dict) or not observed['health']:
        raise ValueError('observe.health must contain at least one health endpoint')
    for name, url in observed['health'].items():
        if not isinstance(name, str) or not isinstance(url, str) or not url.startswith(('http://', 'https://')):
            raise ValueError('health endpoints must map names to HTTP(S) URLs')
    for field in ('pids', 'pid_files'):
        if not isinstance(observed.get(field, {}), dict):
            raise ValueError(f'observe.{field} must be an object')
    for pid in observed.get('pids', {}).values():
        number(pid, 'PID', minimum=1, integer=True)
    if profile.get('resource_limits'):
        if profile['resource_limits'].get('containers') and not (
            observed.get('containers') or observed.get('box_data_root')
        ):
            raise ValueError('Container budgets require container names or a Box data root')
        configured = set(observed.get('pids', {})) | set(observed.get('pid_files', {}))
        if set(profile['resource_limits']['targets']) - configured:
            raise ValueError('Resource limit targets must have configured PIDs or PID files')
        if execution:
            limits = profile['resource_limits']
            if (
                execution['cooldown_seconds'] < limits['window_seconds']
                or execution['total_seconds'] - execution['drain_seconds'] - execution['cooldown_seconds']
                < limits['warmup_seconds'] + limits['window_seconds']
            ):
                raise ValueError('execution must cover resource warmup, stable window and cooldown')
        for phase in phases:
            limits = profile['resource_limits']
            if (
                phase['duration_seconds'] < limits['warmup_seconds'] + limits['window_seconds']
                or phase.get('cooldown_seconds', 0) < limits['window_seconds']
            ):
                raise ValueError('Phase must cover the configured warmup, resource window and cooldown')
    if not isinstance(observed.get('containers', []), list) or any(
        not isinstance(item, str) or not item for item in observed.get('containers', [])
    ):
        raise ValueError('observe.containers must be an array of container names/IDs')


class Suite:
    def __init__(self, profile, profile_path, output, env=None):
        self.profile = profile
        self.output = output.resolve()
        self.variables = {
            **profile.get('vars', {}),
            'profile_dir': str(profile_path.parent.resolve()),
            'run_dir': str(self.output),
        }
        self.cli = [
            profile.get('cli', {}).get('executable', 'lbctl'),
            '--config',
            self.path(profile['cli']['config']),
            '-o',
            'json',
        ]
        self.owned = []
        self.connection = {}
        self.execution = None
        self.env = dict(os.environ if env is None else env)
        if any('http_group' in case for case in profile['cases']):
            self.variables['group_secret'] = secrets.token_urlsafe(32)
            self.env['LANGBOT_QA_GROUP_SECRET'] = self.variables['group_secret']
        self.secrets = [
            value for key, value in self.env.items() if ('API_KEY' in key or key == 'LANGBOT_QA_GROUP_SECRET') and value
        ]
        database_urls = {
            self.env.get('LANGBOT_REGRESSION_DATABASE_URL'),
            profile.get('vars', {}).get('core_db_url'),
        }
        for database_url in database_urls - {None, ''}:
            self.secrets.append(database_url)
            password = urlsplit(database_url).password
            if password:
                self.secrets.append(unquote(password))

    def timeout(self, maximum):
        return self.execution.timeout(maximum) if self.execution else maximum

    def path(self, value):
        path = Path(resolve(value, self.variables)).expanduser()
        return str(path if path.is_absolute() else Path(self.variables['profile_dir']) / path)

    def write(self, name, value):
        path = self.output / name
        if name == 'request.json':
            private = self.output / '.private'
            private.mkdir(exist_ok=True, mode=0o700)
            path = private / name
        serialized = json.dumps(value, ensure_ascii=False, indent=2)
        if name != 'request.json':
            for secret in self.secrets:
                serialized = serialized.replace(secret, '[REDACTED]')
        path.write_text(serialized)
        path.chmod(0o600)
        return str(path)

    def finish(self, result, before_report=None):
        policy = self.profile.get('cleanup', 'on-success')
        if policy == 'always' or (policy == 'on-success' and not result['errors']):
            if (self.output / 'owned.json').exists():
                try:
                    result['errors'].extend(self.cleanup())
                except (RuntimeError, ValueError, OSError, KeyError) as exc:
                    result['errors'].append(f'cleanup failed: {exc}')
        if self.execution:
            self.execution.finish(result)
        if before_report is not None:
            before_report()
        if self.profile.get('coverage_suite'):
            from tools.entrypoints.regression_coverage import write_report

            coverage = write_report([self.output], self.output)
            result['errors'].extend(coverage['evidence_errors'])
            result.setdefault('incomplete', []).extend(coverage['evidence_errors'])
        result['passed'] = not result['errors']
        if result['errors']:
            result['outcome'] = 'FAIL' if set(result['errors']) - set(result.get('incomplete', [])) else 'INCOMPLETE'
        else:
            result['outcome'] = 'PASS'
        self.write('summary.json', result)

    def call(self, args, body=None, *, defer_bot_readback=False):
        command = [*self.cli, *args]
        if body is not None:
            command += ['--file', self.write('request.json', body)]
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=self.timeout(360), env=self.env)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError('lbctl timed out; outcome unknown, no automatic retry') from exc
        if result.returncode:
            if defer_bot_readback and args == ['bot', 'create']:
                response = json.loads(result.stdout)
                data = response.get('data', {})
                if (
                    response.get('error', {}).get('type') == 'verification_failed'
                    and data.get('operation') == 'bot.create'
                    and data.get('uuid')
                    and data.get('bot', {}).get('uuid') == data['uuid']
                ):
                    return data
            error = result.stdout + result.stderr
            try:
                response = json.loads(result.stdout)
            except ValueError:
                response = None
            if isinstance(response, dict) and response.get('error'):
                error = json.dumps(response['error'], ensure_ascii=False) + '\n' + error
            for secret in self.secrets:
                error = error.replace(secret, '[REDACTED]')
            raise RuntimeError(error[:3000])
        response = json.loads(result.stdout)
        if not isinstance(response, dict) or response.get('ok') is False or response.get('error'):
            error = result.stdout
            for secret in self.secrets:
                error = error.replace(secret, '[REDACTED]')
            raise RuntimeError('CLI returned a failure response: ' + error[:3000])
        if args == ['whoami']:
            self.connection = response.get('meta') or {}
        return response['data']

    def read_bot(self, bot_uuid):
        """Read full Bot fields using the endpoint and environment credential confirmed by lbctl."""
        source = self.connection.get('credential_source', '')
        key = self.env.get(source.removeprefix('env:')) if source.startswith('env:') else None
        if not key or not self.connection.get('endpoint'):
            raise RuntimeError('Group Bot readback requires environment-backed lbctl credentials')
        self.secrets.append(key)
        request = urllib.request.Request(
            self.connection['endpoint'].rstrip('/') + '/api/v1/platform/bots/' + bot_uuid,
            headers={'Authorization': 'Bearer ' + key, 'X-Workspace-Id': self.variables['workspace_uuid']},
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=self.timeout(30)) as response:
                payload = json.load(response)
        except (urllib.error.URLError, OSError) as exc:
            raise RuntimeError('Bot readback request failed; the creation was not retried') from exc
        if (
            not isinstance(payload, dict)
            or payload.get('code') != 0
            or not isinstance(payload.get('data'), dict)
            or not isinstance(payload['data'].get('bot'), dict)
        ):
            raise RuntimeError('Bot readback did not return a successful Bot resource')
        return payload['data']['bot']

    def journal(self):
        self.write('owned.json', {'workspace_uuid': self.variables['workspace_uuid'], 'resources': self.owned})

    def prepare(self):
        verification = self.profile.get('smoke') or self.profile.get('verification')
        if verification and not Path(self.path(verification['ledger_db'])).is_file():
            raise ValueError('ledger_db must be an existing target Core SQLite database')
        identity = self.call(['whoami'])
        self.variables['workspace_uuid'] = identity['workspace_uuid']
        self.journal()
        for plugin in self.profile.get('plugins', []):
            self.call(['plugin', 'install', plugin['source'], '--file', self.path(plugin['file']), '--wait'])
        if 'smoke' in self.profile or 'verification' in self.profile:
            capabilities = self.call(['capabilities'])
            plugins = self.call(['plugin', 'list'])
            ready = {
                f'{item["author"]}/{item["name"]}'
                for item in plugins['plugins']
                if item.get('enabled') and item.get('status') == 'initialized'
            }
            missing = set(self.profile.get('smoke', {}).get('required_plugins', [])) - ready
            self.write('environment.json', {'identity': identity, 'capabilities': capabilities, 'plugins': plugins})
            if missing:
                raise RuntimeError(f'Required plugins are not initialized: {sorted(missing)}')
        if self.profile.get('execution'):
            from tools.regression.regression_scenarios import ExecutionWindow

            self.execution = ExecutionWindow(self)
            self.execution.start()
        for item in self.profile.get('resources', []):
            kind = item['kind']
            body = resolve(item['body'], self.variables)
            config = body.pop('config', None) if kind == 'pipeline' else None
            args = [kind, 'apply' if kind == 'pipeline' else 'create']
            if kind == 'model':
                args += ['--type', item['type']]
            created = self.call(args, body, defer_bot_readback=True) if kind == 'bot' else self.call(args, body)
            created = created.get('pipeline', created) if kind == 'pipeline' else created
            uuid = created['uuid']
            self.variables[item['id']] = uuid
            self.owned.append({'kind': kind, 'uuid': uuid, **({'type': item['type']} if kind == 'model' else {})})
            self.journal()  # Record ownership before any later configuration or ingestion can fail.
            if kind == 'bot':
                # lbctl 0.3's Bot projection omits event bindings; verify the existing Core API instead.
                actual = self.read_bot(uuid)
                expected = copy.deepcopy(body)
                expected['adapter_config'].pop('inbound_secret')
                if not contains_fields(actual, expected):
                    raise RuntimeError(f'Bot readback differs from submitted non-secret fields: {uuid}')
            if config is not None:
                current = self.call(['pipeline', 'get', uuid])
                current = current.get('pipeline', current)
                self.call(
                    ['pipeline', 'apply'],
                    {
                        'uuid': uuid,
                        'name': current['name'],
                        'description': current['description'],
                        'config': merge(current['config'], config),
                    },
                )
            if kind == 'pipeline' and item['id'] == 'memory_pipeline':
                from tools.regression.regression_api_checks import user_headers
                from tools.regression.regression_local_cases import api

                headers = user_headers(self)
                bindings = {
                    'enable_all_plugins': False,
                    'bound_plugins': [
                        {'author': 'langbot-team', 'name': 'LocalAgent'},
                        {'author': 'langbot-team', 'name': 'LongTermMemory'},
                    ],
                    'enable_all_mcp_servers': False,
                    'bound_mcp_servers': [],
                    'enable_all_skills': False,
                    'bound_skills': [],
                }
                status, report = api(self, 'PUT', f'/api/v1/pipelines/{uuid}/extensions', bindings, headers)
                if status != 200 or report.get('code') != 0:
                    raise ValueError('Cannot scope the memory pipeline to the fixture plugins')
                status, report = api(self, 'GET', f'/api/v1/tools?pipeline_uuid={uuid}', headers=headers)
                catalog = report.get('data', {}).get('tools', []) if status == 200 else []
                memory_tools = sorted(
                    tool['name'] for tool in catalog if tool.get('source_id') == 'langbot-team/LongTermMemory'
                )
                self.write(
                    'memory-tool-discovery.json',
                    {
                        'status': status,
                        'memory_tools': memory_tools,
                        'tool_names': sorted(tool['name'] for tool in catalog),
                    },
                )
                if not {'remember', 'recall_memory'} <= set(memory_tools):
                    raise ValueError('Memory pipeline did not discover both LongTermMemory tools')
            for document in item.get('documents', []):
                self.call(
                    [
                        'knowledge-base',
                        'ingest',
                        uuid,
                        '--file',
                        self.path(document['file']),
                        '--parser-plugin-id',
                        document['parser_plugin_id'],
                        '--wait',
                    ]
                )
        self.write(
            'resources.json',
            {
                key: value
                for key, value in self.variables.items()
                if key not in self.profile.get('vars', {}) and key != 'group_secret'
            },
        )
        if 'smoke' in self.profile:
            return
        warmups = []
        for case in self.profile['cases']:
            if 'http_group' in case:
                case = resolve(case, self.variables)
                group = f'qa-warmup-{uuid4().hex[:12]}'
                response = group_request(case, group, 'qa-member-000', 1, uuid4().hex, 'none', self.env)
                warmups.append({'case': case['name'], 'output': response})
                self.write('warmup.json', warmups)

    def cleanup(self):
        if self.execution:
            self.execution.mark('cleanup')
        saved = json.loads((self.output / 'owned.json').read_text())
        identity = self.call(['whoami'])
        if saved['workspace_uuid'] != identity['workspace_uuid']:
            raise RuntimeError('cleanup refused: Workspace differs from owned.json')
        failures = []
        original = saved['resources'].copy()
        for resource in reversed(original):
            args = [resource['kind'], 'delete', resource['uuid'], '--yes']
            if resource['kind'] == 'model':
                args += ['--type', resource['type']]
            started = datetime.now(timezone.utc)
            try:
                self.call(args)
            except (RuntimeError, ValueError, OSError) as exc:
                failures.append(str(exc))
            else:
                # lbctl verifies each successful deletion with a GET on the removed UUID.
                collections = {
                    'bot': 'platform/bots',
                    'pipeline': 'pipelines',
                    'provider': 'provider/providers',
                    'knowledge-base': 'knowledge/bases',
                    'model': 'provider/models/' + resource.get('type', ''),
                }
                path = '/api/v1/' + collections[resource['kind']] + '/' + resource['uuid']
                expected_access(
                    self, {'case': 'suite_cleanup'}, 'GET', path, 404, started, 'lbctl verifies resource deletion.'
                )
                saved['resources'].remove(resource)
                self.write('owned.json', saved)
        if 'smoke' in self.profile or 'verification' in self.profile:
            try:
                verify_cleanup(self, [item for item in original if item not in saved['resources']])
            except (RuntimeError, ValueError, OSError, KeyError) as exc:
                failures.append(f'cleanup readback failed: {exc}')
        return failures

    def _traffic_cases(self, originals, file_name):
        cases = []
        for original in originals:
            case = resolve(original, self.variables)
            if 'body' in case:
                case['args'] += ['--file', self.write(f'case-{len(cases)}.json', case.pop('body'))]
            cases.extend(
                [
                    {
                        key: case[key]
                        for key in (
                            'name',
                            'args',
                            'expect',
                            'http_group',
                            'box_exec',
                            'attachment',
                            'fields',
                            'forbid',
                        )
                        if key in case
                    }
                ]
                * case.get('weight', 1)
            )
        return self.write(file_name, cases)

    def run(self):
        if 'smoke' in self.profile:
            from tools.regression.regression_smoke import run_smoke

            return run_smoke(self)
        catalogue = {case['name']: case for case in self.profile['cases']}
        shared_cases_path = None
        if any('scenario_weights' not in phase for phase in self.profile['phases']):
            shared_cases_path = self._traffic_cases(self.profile['cases'], 'cases.json')
        observed = resolve(self.profile.get('observe', {}), self.variables)
        observe_args = []
        for name, pid in observed.get('pids', {}).items():
            observe_args += ['--pid', f'{name}={int(pid)}']
        for name, path in observed.get('pid_files', {}).items():
            observe_args += ['--pid', f'{name}={int(Path(self.path(path)).read_text().strip())}']
        for name, url in observed.get('health', {}).items():
            observe_args += ['--health', f'{name}={url}']
        for container in observed.get('containers', []):
            observe_args += ['--container', container]
        if observed.get('box_data_root'):
            observe_args += ['--box-data-root', self.path(observed['box_data_root'])]
        for name, path in observed.get('service_logs', {}).items():
            observe_args += ['--service-log', f'{name}={self.path(path)}']
        if verification := self.profile.get('verification'):
            observe_args += [
                '--ledger-db',
                self.path(verification['ledger_db']),
                '--workspace',
                self.variables['workspace_uuid'],
                '--verification-timeout',
                str(verification.get('timeout_seconds', 5)),
            ]
        results = []
        errors = []
        for phase in self.profile['phases']:
            destination = self.output / phase['name']
            profiled = 'scenario_weights' in phase
            group_state = 'group-state.json'
            cases_path = shared_cases_path
            if profiled:
                selected = [dict(catalogue[name], weight=weight) for name, weight in phase['scenario_weights']]
                cases_path = self._traffic_cases(selected, f'{phase["name"]}-cases.json')
                group_state = f'{phase["name"]}-group-state.json'
            command = [
                sys.executable,
                '-m',
                'tools.entrypoints.regression_traffic',
                '--lbctl',
                self.cli[0],
                '--config',
                self.cli[2],
                '--cases',
                cases_path,
                '--output',
                str(destination),
                '--duration',
                str(phase['duration_seconds']),
                '--rps',
                str(phase['rps']),
                '--workers',
                str(phase['workers']),
                '--cooldown',
                str(phase.get('cooldown_seconds', 0)),
                '--shared-case-sequence',
                '--groups',
                str(phase.get('groups', 0)),
                '--members-per-group',
                str(phase.get('members_per_group', 3)),
                '--group-state',
                str(self.output / group_state),
                *observe_args,
            ]
            if profiled:
                command.append('--open-loop-groups')
            if 'max_requests' in phase:
                command += ['--max-requests', str(phase['max_requests'])]
            if 'arrival_mode' in phase:
                command += ['--arrival-mode', phase['arrival_mode']]
            if 'sender_workers' in phase:
                command += ['--sender-workers', str(phase['sender_workers'])]
            if 'queue_capacity' in phase:
                command += ['--queue-capacity', str(phase['queue_capacity'])]
            if phase.get('drain_all'):
                command.append('--drain-all')
            if 'drain_timeout_seconds' in phase:
                command += ['--drain-timeout', str(phase['drain_timeout_seconds'])]
            with (self.output / f'{phase["name"]}.log').open('w') as log:
                result = subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, env=self.env)
            phase_summary = destination / 'summary.json'
            if profiled and not phase_summary.is_file():
                errors.append(f'{phase["name"]}: no completed phase summary (exit {result.returncode})')
                continue
            summary = json.loads(phase_summary.read_text())
            summary['name'] = phase['name']
            summary['achieved_rps'] = (
                summary.get(
                    'successful_requests', sum(row.get('status', {}).get('ok', 0) for row in summary['cases'].values())
                )
                / summary['load_elapsed_seconds']
            )
            results.append(summary)
            if self.profile.get('resource_limits'):
                from tools.entrypoints.regression_analysis import resource_verdict

                summary['resources'] = resource_verdict(destination, self.profile['resource_limits'])
                resource_errors = summary['resources']['errors']
                if self.profile.get('performance_mode') == 'observe':
                    resource_errors = [error for error in resource_errors if not error.startswith('docker_containers/')]
                errors.extend(f'{phase["name"]}: {error}' for error in resource_errors)
            if result.returncode:
                errors.append(f'{phase["name"]}: business or health/resource checks failed')
            summary['performance_mode'] = self.profile.get('performance_mode', 'gate')
            if summary['performance_mode'] == 'observe':
                continue
            thresholds = self.profile.get('thresholds', {})
            if summary['achieved_rps'] < phase['rps'] * thresholds.get('min_rps_ratio', 0):
                errors.append(f'{phase["name"]}: achieved RPS below configured threshold')
            for name, maximum in thresholds.get('max_p95_seconds', {}).items():
                if profiled and name not in summary['cases']:
                    continue
                p95 = summary['cases'][name]['p95_seconds']
                if p95 is None or p95 > maximum:
                    errors.append(f'{phase["name"]}/{name}: P95 missing or above configured threshold')
            for name, maximum in thresholds.get('max_arrival_p95_seconds', {}).items():
                p95 = summary['cases'][name].get('arrival_p95_seconds')
                if p95 is None or p95 > maximum:
                    errors.append(f'{phase["name"]}/{name}: arrival P95 missing or above configured threshold')
        return {'phases': results, 'errors': errors}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('validate', 'run', 'cleanup'))
    parser.add_argument('--profile', required=True, type=Path)
    parser.add_argument('--output', type=Path, help='New run directory; existing run directory for cleanup')
    add_load_arguments(parser)
    args = parser.parse_args()
    try:
        profile = json.loads(args.profile.read_text())
        validate(profile, load_overrides=phase_overrides(args))
        if args.action == 'validate':
            print('Profile valid (no services or resources changed).')
            return
        if args.output is None:
            raise ValueError('--output is required for run/cleanup')
        suite = Suite(profile, args.profile.resolve(), args.output)
        if args.action == 'cleanup':
            errors = suite.cleanup()
            if errors:
                raise RuntimeError('\n'.join(errors))
            return
        args.output.mkdir(parents=True, exist_ok=False, mode=0o700)
        suite.write('profile.json', profile)
        if 'smoke' not in profile:
            from tools.entrypoints.regression_analysis import workload_contract

            suite.write('workload.json', workload_contract(profile, args.profile))
        result = {'phases': [], 'errors': []}
        completed = False
        try:
            suite.prepare()
            result = suite.run()
            completed = True
        except KeyboardInterrupt:
            result['errors'].append('Interrupted; in-flight outcomes may be unknown. Inspect retained resources.')
        except (RuntimeError, ValueError, OSError, KeyError) as exc:
            result['errors'].append(str(exc))
        finally:
            if not completed and not result['errors']:
                result['errors'].append('Run aborted before completion; inspect logs and retained resources.')
            suite.finish(result)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if not result['passed']:
            raise SystemExit(1)
    except (RuntimeError, ValueError, OSError, KeyError) as exc:
        parser.exit(1, f'{type(exc).__name__}: {exc}\n')


if __name__ == '__main__':
    main()
