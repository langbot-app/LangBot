"""Prepare an lbctl regression from JSON, run load phases, and clean owned resources."""

from contextlib import nullcontext
import copy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import urllib.error
import urllib.request
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from tools.base.box_rss import capture_box_rss
from tools.cases.local import modules
from tools.capabilities.analysis import resource_verdict, workload_contract
from tools.capabilities.profile_schema import validate_observe_shape, validate_profile_shape
from tools.capabilities.coverage import write_report
from tools.runners.scenarios import ExecutionWindow
from tools.capabilities.api_checks import user_headers, expected_access
from tools.cases.smoke import run_smoke
from tools.base.common import api, contains_fields, merge, resolve
from tools.base.http_bot import group_request, is_png_data_uri
from tools.base.cleanup import verify_cleanup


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
    """Apply load overrides, then validate profile structure and suite semantics."""
    if load_overrides and isinstance(profile, dict):
        if 'smoke' in profile:
            raise ValueError('Load overrides are not applicable to smoke mode')
        phases = profile.get('phases', [])
        if isinstance(phases, list) and all(isinstance(phase, dict) for phase in phases):
            for phase in phases:
                phase.update(load_overrides)
    validate_profile_shape(profile)

    smoke = profile.get('smoke')
    verification = profile.get('verification')
    execution = profile.get('execution')
    if execution is not None:
        if smoke is None:
            raise ValueError('execution requires finite smoke cases')
        if execution['drain_seconds'] + execution['cooldown_seconds'] >= execution['total_seconds']:
            raise ValueError('execution reserves must leave time for required cases')
    if verification is not None and smoke is not None:
        raise ValueError('verification is a load-only ledger configuration')

    variables = {
        'profile_dir': '.',
        'run_dir': '.',
        'workspace_uuid': 'workspace',
        'group_secret': 'private',
        **profile.get('vars', {}),
    }
    cases = profile['cases']
    for plugin in profile.get('plugins', []):
        resolve(plugin, variables)
    for item in profile.get('resources', []):
        name, body = item['id'], item['body']
        if name in variables:
            raise ValueError(f'invalid or duplicate resource id: {name}')
        if 'uuid' in body:
            raise ValueError(f'{name}: resources must create new objects; body.uuid is forbidden')
        if item['kind'] == 'bot' and not any(
            'http_group' in case and '${' + name + '}' in case['http_group']['url'] for case in cases
        ):
            raise ValueError('Bot resources require a matching http_group case')
        resolve(body, variables)  # References must point backwards; never guess missing UUIDs.
        variables[name] = name
        for document in item.get('documents', []):
            resolve(document, variables)
    if verification is not None:
        resolve(verification, variables)

    catalogue = {case['name']: case for case in cases}
    if len(catalogue) != len(cases):
        raise ValueError('case names must be unique')
    if sum(case.get('weight', 1) for case in cases) > 1000:
        raise ValueError('total case weight must be <= 1000')
    for case in cases:
        group = case.get('http_group')
        pipeline = case.get('args', [])[:2] == ['pipeline', 'run']
        mode_inputs = {'args', 'body', 'http_probe', 'http_group', 'box_exec', 'attachment'}
        if smoke is None and case.keys() & {'mock_requests', 'reject_group', 'http_probe', 'reset_group'}:
            raise ValueError('extended case checks require smoke mode')
        if 'mock_requests' in case and not smoke.get('mock_records'):
            raise ValueError('mock_requests requires smoke.mock_records')
        if 'reject_group' in case and (group is None or case.keys() & {'box_exec', 'attachment', 'mock_requests'}):
            raise ValueError('reject_group must name a signature rejection on an HTTP group case')
        if 'reset_group' in case and (group is None or 'reject_group' in case):
            raise ValueError('reset_group requires an accepted group case')
        if 'scenario' in case:
            if (
                smoke is None
                or case.keys() & mode_inputs
                or not any(
                    case['scenario'] in module.CASE_NAMES and name in profile.get('scenario_groups', [])
                    for name, module in modules().items()
                )
            ):
                raise ValueError('scenario must name a supported finite local case without another request mode')
        elif 'http_probe' in case:
            url = resolve(case['http_probe']['url'], variables)
            if not url.startswith(('http://', 'https://')) or case.keys() & (mode_inputs - {'http_probe'}):
                raise ValueError('http_probe requires an HTTP(S) URL without CLI or group inputs')
        elif group is not None:
            if (
                case.keys() & {'args', 'body'}
                or not resolve(group['url'], variables).startswith(('http://', 'https://'))
                or any(not is_png_data_uri(component['base64']) for component in group.get('components', []))
            ):
                raise ValueError('http_group requires an HTTP(S) URL and valid PNG data; no CLI args/body')
        resolve(case, variables)
        if 'body' in case and '--file' in case['args']:
            raise ValueError('case body cannot coexist with --file')
        if 'box_exec' in case:
            if smoke is None and verification is None:
                raise ValueError('box_exec requires smoke or load verification')
            if group is None and not pipeline:
                raise ValueError('box_exec requires a Pipeline or group case')
        if 'attachment' in case and (not pipeline or (smoke is None and verification is None)):
            raise ValueError('attachment requires a verified Pipeline case')

    phases = profile.get('phases', [])
    thresholds = profile.get('thresholds', {})
    if smoke is not None:
        resolve(smoke, variables)
        if phases or thresholds:
            raise ValueError('smoke uses fixed case counts; load phases/thresholds are not applicable')
    if len({phase['name'] for phase in phases}) != len(phases):
        raise ValueError('phase names must be unique')
    for phase in phases:
        name = phase['name']
        open_loop = phase.get('arrival_mode') == 'open-loop'
        if 'queue_capacity' in phase:
            if not open_loop:
                raise ValueError('queue_capacity requires open-loop arrival_mode')
            if phase['queue_capacity'] == 0 and not phase.get('drain_all'):
                raise ValueError('queue_capacity zero requires drain_all')
        if phase.get('drain_all') and not open_loop:
            raise ValueError('drain_all requires open-loop arrival_mode')
        if open_loop and 'max_requests' in phase:
            raise ValueError('open-loop arrival_mode cannot use max_requests')
        phase_cases = cases
        groups = phase.get('groups', 0)
        if 'scenario_weights' in phase:
            if open_loop:
                raise ValueError('scenario_weights uses fixed group slots and cannot use open-loop arrival_mode')
            weights = phase['scenario_weights']
            names = {case_name for case_name, _ in weights}
            total_weight = sum(weight for _, weight in weights)
            if names - catalogue.keys() or len(names) != len(weights) or total_weight > 1000:
                raise ValueError(f'{name}: invalid scenario weights')
            if not groups or groups % total_weight:
                raise ValueError(f'{name}: groups must be a positive multiple of total scenario weight')
            if verification is None:
                raise ValueError('Configurable mixload requires ledger verification')
            phase_cases = [dict(catalogue[case_name], weight=weight) for case_name, weight in weights]
        elif 'min_delivery_ratio' in phase:
            raise ValueError('min_delivery_ratio requires configurable mixload')
        group_cases = ['http_group' in case for case in phase_cases]
        if any(group_cases) and (not all(group_cases) or groups < sum(case.get('weight', 1) for case in phase_cases)):
            raise ValueError('group phases need only http_group cases and enough groups for all weighted cases')
        if not any(group_cases) and groups:
            raise ValueError('groups require http_group cases')
    for metric in ('max_p95_seconds', 'max_arrival_p95_seconds'):
        if unknown := thresholds.get(metric, {}).keys() - catalogue.keys():
            raise ValueError(f'unknown case in {metric}: {sorted(unknown)}')
    if thresholds.get('max_arrival_p95_seconds') and any(phase.get('arrival_mode') != 'open-loop' for phase in phases):
        raise ValueError('max_arrival_p95_seconds requires open-loop phases')

    observed = resolve(profile['observe'], variables)
    validate_observe_shape(observed)
    if any(not url.startswith(('http://', 'https://')) for url in observed['health'].values()):
        raise ValueError('health endpoints must map names to HTTP(S) URLs')
    if limits := profile.get('resource_limits'):
        if smoke is not None and execution is None:
            raise ValueError('resource_limits requires measured load and cooldown phases')
        if limits.get('containers') and not (
            observed.get('containers') or observed.get('box_data_root') or observed.get('opensandbox_instance')
        ):
            raise ValueError('Container budgets require container names or a Box data root')
        configured = observed.get('pids', {}).keys() | observed.get('pid_files', {}).keys()
        if limits['targets'].keys() - configured:
            raise ValueError('Resource limit targets must have configured PIDs or PID files')
        stable_end = limits['warmup_seconds'] + limits['window_seconds']
        if execution and (
            execution['cooldown_seconds'] < limits['window_seconds']
            or execution['total_seconds'] - execution['drain_seconds'] - execution['cooldown_seconds'] < stable_end
        ):
            raise ValueError('execution must cover resource warmup, stable window and cooldown')
        for phase in phases:
            if phase['duration_seconds'] < stable_end or phase.get('cooldown_seconds', 0) < limits['window_seconds']:
                raise ValueError('Phase must cover the configured warmup, resource window and cooldown')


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
            return run_smoke(self)
        catalogue = {case['name']: case for case in self.profile['cases']}
        shared_cases_path = None
        if any('scenario_weights' not in phase for phase in self.profile['phases']):
            shared_cases_path = self._traffic_cases(self.profile['cases'], 'cases.json')
        observed = resolve(self.profile.get('observe', {}), self.variables)
        box_pid = observed.get('pids', {}).get('box')
        shadow = (
            self.env.get('LANGBOT_QA_BOX_RSS_SHADOW') == 'true'
            and not self.env.get('LANGBOT_PERF_DIR')
            and observed.get('box_data_root')
            and box_pid
        )
        observe_args = []
        for name, pid in observed.get('pids', {}).items():
            observe_args += ['--pid', f'{name}={int(pid)}']
        for name, path in observed.get('pid_files', {}).items():
            observe_args += ['--pid', f'{name}={int(Path(self.path(path)).read_text().strip())}']
        for name, url in observed.get('health', {}).items():
            observe_args += ['--health', f'{name}={url}']
        for container in observed.get('containers', []):
            observe_args += ['--container', container]
        if observed.get('opensandbox_instance'):
            observe_args += ['--opensandbox-instance', observed['opensandbox_instance']]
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
                'tools.runners.regression_traffic',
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
            sampler = capture_box_rss(int(box_pid), destination) if shadow else nullcontext()
            with (self.output / f'{phase["name"]}.log').open('w') as log, sampler:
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


def run_command(args):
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
