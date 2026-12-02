"""Run owned-service restart checks before regression resource sampling."""

from contextlib import closing
import copy
from datetime import datetime, timezone
from pathlib import Path
import secrets
import threading
import time

from tools.base.common import ScenarioUnavailable, api, require, resolve
from tools.base.evidence import checked, declare_expected_log_anomaly
from tools.base.http_bot import group_request
from tools.base.ledger import (
    UnresolvedRun,
    after_id,
    completed,
    completed_run,
    ledger,
    reconcile_scenario_runs,
    record_run,
)
from tools.runners.suite_engine import Suite

RESTART_WINDOW_ANOMALIES = (
    (
        'plugin:langbot-team/LocalAgent|PLUGIN.langbot-team/LocalAgent|add_line||'
        'Agent run assembly failed AgentAPIException: ConnectionClosedError: '
        'Connection closed by local runtime',
        'The owned Runtime restart can interrupt LocalAgent during run assembly.',
    ),
    (
        'core|CORE.AGENT|invoke||Runner plugin:langbot-team/LocalAgent/default '
        'unexpected error:*PluginRuntimeNotConnectedError: Plugin runtime is not connected',
        'The owned Runtime restart can reject a LocalAgent invocation while the Runtime is not connected.',
    ),
    (
        'core|CORE.PIPELINE|_check_output||Agent runner plugin:langbot-team/LocalAgent/default '
        'execution failed: Plugin runtime is not connected',
        'Pipeline records the expected runner failure while the owned Runtime is not connected.',
    ),
    (
        'core|CORE.PIPELINE|handle||Conversation(#) Request Failed:*RunnerExecutionError: '
        'Agent runner plugin:langbot-team/LocalAgent/default execution failed: '
        'Plugin runtime is not connected',
        'Pipeline chat handler logs the expected RunnerExecutionError while the owned Runtime is not connected.',
    ),
)


def restart_profile(profile):
    """Build the exact one-time restart fixture profile for execution and catalog checks."""
    current = copy.deepcopy(profile)
    for key in ('execution', 'resource_limits', 'scenario_groups'):
        current.pop(key, None)
    wanted = {'mock_provider', 'chat_model', 'chat_pipeline', 'chat_bot', 'slow_model', 'slow_pipeline'}
    current['resources'] = [item for item in current['resources'] if item['id'] in wanted]
    require(
        {item['id'] for item in current['resources']} == wanted,
        'Restart checks require the standard chat/slow fixtures',
    )
    slow_bot = copy.deepcopy(next(item for item in current['resources'] if item['id'] == 'chat_bot'))
    slow_bot['id'] = 'restart_slow_bot'
    slow_bot['body']['name'] = 'QA runtime restart slow'
    slow_bot['body']['event_bindings'][0]['target_uuid'] = '${slow_pipeline}'
    current['resources'].append(slow_bot)
    current.update(coverage_suite='scenarios', cleanup='always', plugins=[], cases=[])
    for name, bot, expected in (
        ('core_restart_history', 'chat_bot', 'LANGBOT_CHAT_OK'),
        ('runtime_restart_recovery', 'restart_slow_bot', 'LANGBOT_SLOW_STREAM_OK'),
    ):
        current['cases'].append(
            {
                'name': name,
                'stage': 'restart',
                'expect': expected,
                'http_group': {
                    'url': '${core_base_url}/bots/${' + bot + '}/sync',
                    'secret_env': 'LANGBOT_QA_GROUP_SECRET',
                    'message': 'ai Run the restart QA scenario',
                },
            }
        )
    return current


def declare_restart_window_anomalies(suite, row, *, started, finished):
    """Declare the bounded log anomalies an owned Runtime restart may produce."""
    for pattern, reason in RESTART_WINDOW_ANOMALIES:
        declare_expected_log_anomaly(
            suite,
            row,
            pattern=pattern,
            case=row['case'],
            reason=reason,
            max_count=1,
            not_before=started,
            not_after=finished,
        )


def run_restart_checks(profile, profile_path, output, env, restart_owned):
    """Run owned-service restart checks once, before fixed-PID resource sampling starts."""
    started = time.monotonic()
    deadline = started + 120

    def timeout(maximum):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('Restart preflight exceeded its 120-second deadline')
        return min(maximum, remaining)

    current = restart_profile(profile)
    output = Path(output)
    output.mkdir(parents=True, exist_ok=False, mode=0o700)
    suite = Suite(current, Path(profile_path), output, env)
    suite.timeout = timeout
    user_token = suite.env.get('LANGBOT_QA_USER_TOKEN')
    if user_token:
        suite.secrets.append(user_token)
    suite.write('profile.json', current)
    result = {'mode': 'restart_preflight', 'errors': [], 'incomplete': [], 'cases': [], 'phases': []}

    def restart(row, name):
        receipt = restart_owned(name, timeout=timeout(60))
        require(
            isinstance(receipt, dict)
            and receipt.get('old_pid')
            and receipt.get('new_pid')
            and receipt['old_pid'] != receipt['new_pid'],
            'Owned restart did not replace the service process',
        )
        row['restart'] = receipt
        timeout(1)

    try:
        if not user_token:
            raise ScenarioUnavailable('Restart terminal readback requires LANGBOT_QA_USER_TOKEN')
        suite.prepare()
        for original in current['cases']:
            row = {'case': original['name'], 'stage': 'restart', 'status': 'failed', 'after_id': after_id(suite)}
            result['cases'].append(row)
            case = resolve(original, suite.variables)
            session_id = 'qa-restart-' + secrets.token_hex(8)
            token = secrets.token_hex(16)
            worker = None
            before = time.monotonic()
            try:
                if row['case'] == 'core_restart_history':
                    checked(
                        row,
                        'before_restart',
                        lambda: group_request(
                            case, session_id, 'qa-member', 1, token, 'none', suite.env, timeout=timeout(20)
                        ),
                    )
                    completed(suite, row, session_id, row['after_id'])
                    checked(row, 'process_replaced', lambda: restart(row, 'core'))
                    after = after_id(suite)
                    checked(
                        row,
                        'history_after_restart',
                        lambda: group_request(
                            case,
                            session_id,
                            'qa-member',
                            2,
                            secrets.token_hex(16),
                            token,
                            suite.env,
                            timeout=timeout(20),
                        ),
                    )
                    completed(suite, row, session_id, after)
                else:
                    outcome = {}

                    def request():
                        try:
                            outcome['response'] = group_request(
                                case, session_id, 'qa-member', 1, token, 'none', suite.env, timeout=timeout(25)
                            )
                        except Exception as exc:
                            outcome['error'] = type(exc).__name__ + ': ' + str(exc)

                    worker = threading.Thread(target=request, daemon=True)
                    worker.start()
                    running_deadline = time.monotonic() + timeout(10)
                    while True:
                        with closing(ledger(suite)) as connection:
                            runs = connection.execute(
                                'SELECT run_id, status, finished_at FROM agent_run '
                                'WHERE workspace_id=? AND conversation_id=? AND id>?',
                                (suite.variables['workspace_uuid'], 'group_' + session_id, row['after_id']),
                            ).fetchall()
                        if len(runs) == 1 and runs[0]['status'] == 'running' and not runs[0]['finished_at']:
                            break
                        if outcome or time.monotonic() >= running_deadline:
                            raise TimeoutError('No unique in-flight run was observed before Runtime restart')
                        time.sleep(0.05)
                    row['interrupted_run_id'] = runs[0]['run_id']
                    interruption_started = datetime.now(timezone.utc)
                    checked(row, 'process_replaced', lambda: restart(row, 'runtime'))
                    worker.join(timeout=timeout(25))
                    if worker.is_alive():
                        raise TimeoutError('Interrupted request did not finish after Runtime restart')
                    row['interrupted_response'] = outcome
                    checked(
                        row,
                        'no_false_success',
                        lambda: require(
                            'response' not in outcome, 'Interrupted request returned a successful business response'
                        ),
                    )
                    with closing(ledger(suite)) as connection:
                        terminal = completed_run(
                            connection,
                            suite.variables['workspace_uuid'],
                            'group_' + session_id,
                            row['after_id'],
                            timeout(20),
                        )

                    def public_terminal():
                        status, payload = api(
                            suite,
                            'GET',
                            f'/api/v1/monitoring/executions/agent/{row["interrupted_run_id"]}?section=overview',
                            headers={'Authorization': 'Bearer ' + user_token},
                        )
                        run = payload.get('data', {}).get('run', {})
                        require(
                            status == 200
                            and payload.get('code') == 0
                            and run.get('run_id') == row['interrupted_run_id'] == terminal['run_id']
                            and run.get('status') == terminal['status']
                            and run['status'] in ('failed', 'cancelled', 'timeout'),
                            'Interrupted run did not expose the expected failure terminal state',
                        )
                        return run

                    row['public_terminal'] = checked(row, 'interrupted_terminal', public_terminal)
                    interruption_finished = datetime.now(timezone.utc)
                    declare_restart_window_anomalies(
                        suite,
                        row,
                        started=interruption_started,
                        finished=interruption_finished,
                    )
                    record_run(suite, row, terminal['run_id'], terminal['status'])
                    recovery = resolve(current['cases'][0], suite.variables)
                    recovery_session = 'qa-runtime-recovered-' + secrets.token_hex(8)
                    after = after_id(suite)
                    checked(
                        row,
                        'response_after_restart',
                        lambda: group_request(
                            recovery,
                            recovery_session,
                            'qa-member',
                            1,
                            secrets.token_hex(16),
                            'none',
                            suite.env,
                            timeout=timeout(20),
                        ),
                    )
                    completed(suite, row, recovery_session, after)
                row['status'] = 'passed'
            except Exception as exc:
                row.update(
                    status='unknown'
                    if isinstance(exc, (TimeoutError, UnresolvedRun, ScenarioUnavailable))
                    else 'failed',
                    error=str(exc),
                )
                result['errors'].append(f'{row["case"]}: {row["error"]}')
                if row['status'] == 'unknown':
                    result['incomplete'].append(result['errors'][-1])
            finally:
                if worker is not None and worker.is_alive():
                    worker.join(timeout=max(0, min(5, deadline - time.monotonic())))
                    if worker.is_alive():
                        error = 'Restart request worker did not stop before cleanup deadline'
                        row.setdefault('cleanup_errors', []).append(error)
                        result['errors'].append(f'{row["case"]}: cleanup failed: {error}')
                row['seconds'] = time.monotonic() - before
                suite.write('cases.json', result['cases'])
            if row['status'] != 'passed':
                break
        reconcile_scenario_runs(suite, result, key='ledger_closeout')
    except Exception as exc:
        result['errors'].append('restart preparation: ' + str(exc))
        if isinstance(exc, (TimeoutError, ScenarioUnavailable)):
            result['incomplete'].append(result['errors'][-1])
    finally:
        suite.write('cases.json', result['cases'])
        try:
            suite.finish(result)
        except Exception as exc:
            result['errors'].append('restart finalization: ' + str(exc))
            result.update(passed=False, outcome='FAIL')
        result.update(elapsed_seconds=time.monotonic() - started, coverage_dir=str(output))
        suite.write('summary.json', result)
    return result
