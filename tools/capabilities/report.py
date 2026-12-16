"""Summarize a completed Core regression run from its saved evidence."""

import hashlib
import json
import math
from pathlib import Path
import shlex

from tools.base.log_scan import redact
from tools.capabilities.box_rss_shadow import measure_box_rss


def read_json(path):
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text())
    except ValueError as exc:
        raise ValueError(f'{path}: {exc}') from exc
    if not isinstance(data, dict):
        raise ValueError(f'{path}: expected an object')
    return data


DAILY_WORKLOAD_BUDGETS = {
    'mixed': 900,
    'contracts': 300,
    'faults': 300,
    'legacy': 1860,
    'state': 300,
    'isolation': 300,
    'cli': 180,
    'fuzz': 600,
    'plugin-lifecycle': 600,
}


def daily_workload(root, profile, gate):
    recorded = None
    coverage_suite = profile.get('coverage_suite')
    if coverage_suite == 'endurance' or 'mixed' in gate:
        recorded = 'mixed'
    elif coverage_suite == 'scenarios':
        recorded = 'legacy' if 'execution' in profile else 'contracts'
    elif coverage_suite in ('state', 'isolation', 'cli', 'plugin-lifecycle', 'fuzz'):
        recorded = coverage_suite

    marker = root.parent / 'daily-workload.txt'
    if marker.exists():
        workload = marker.read_text().strip()
        if workload not in DAILY_WORKLOAD_BUDGETS:
            raise ValueError(f'{marker}: unknown workload {workload!r}')
        compatible = {workload} | ({'contracts'} if workload == 'faults' else set())
        if recorded and recorded not in compatible:
            raise ValueError(f'{marker}: workload {workload!r} conflicts with recorded {recorded!r} run')
        return workload
    return recorded or 'legacy'


def _valid_metric(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _core_cpu_window(suite_dir, phase):
    """Return sampled wall and CPU seconds only for one continuous load window."""
    name = phase.get('name')
    if not name or not isinstance(name, str) or Path(name).name != name or name == '..':
        return None
    first = last = None
    count = 0
    try:
        with (suite_dir / name / 'resources.jsonl').open() as stream:
            for count, line in enumerate(stream, 1):
                row = json.loads(line)
                if row['phase'] == 'cooldown':
                    continue
                if row['phase'] != 'load':
                    return None
                core = row['targets']['core']
                elapsed, cpu = row['elapsed'], core['cpu_seconds']
                if not _valid_metric(elapsed) or not _valid_metric(cpu):
                    return None
                # Archived runs predate process identity. Never mix tagged and untagged samples.
                identity = None
                if 'pid' in core or 'start_ticks' in core:
                    identity = (core['pid'], core['start_ticks'])
                    if not all(_valid_metric(value) for value in identity):
                        return None
                if last is not None:
                    previous_time, previous_cpu, process = last
                    if elapsed <= previous_time or cpu < previous_cpu or identity != process:
                        return None
                last = elapsed, cpu, identity
                if first is None:
                    first = last
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        return None
    if first == last or count != phase.get('health_samples', count):
        return None
    start, initial_cpu, process = first
    end, final_cpu, _ = last
    return end - start, final_cpu - initial_cpu, process is None


def _box_rss_observations(suite_dir, name):
    # Always show the current run when a change of workload prevents a comparison.
    if not name or not isinstance(name, str) or Path(name).name != name or name == '..':
        return {}
    directory = suite_dir / name
    try:
        if not (directory / 'box-rss.jsonl').exists():
            return {}
        values = measure_box_rss(directory)
        return {
            'Box 3 s peak RSS (MiB)': f'{values["legacy_peak_rss_bytes"] / 2**20:.2f}',
            'Box 1 s peak RSS (MiB)': f'{values["peak_rss_bytes"] / 2**20:.2f}',
            'Box highest 30 s mean RSS (MiB, shadow)': f'{values["max_30s_mean_bytes"] / 2**20:.2f}',
        }
    except (OSError, ValueError, KeyError, TypeError, IndexError, OverflowError, RecursionError):
        return {'Box RSS shadow evidence': 'INCOMPLETE'}


def _mixed_phase_metrics(suite_dir, phase):
    def show(value, spec=''):
        return format(value, spec) if _valid_metric(value) else 'n/a'

    planned, sent, ok = phase.get('planned_requests'), phase.get('requests'), phase.get('successful_requests')
    status = phase.get('status')
    # The sender omits zero counts. Only infer them from a complete set of outcomes.
    counted = isinstance(status, dict) and all(map(_valid_metric, status.values())) and sum(status.values()) == sent
    unsent = planned - sent if _valid_metric(planned) and _valid_metric(sent) else None
    window = _core_cpu_window(suite_dir, phase)
    span, cpu, legacy = window or (None, None, False)
    concurrency = phase.get('http_concurrency')
    peak = concurrency.get('peak_in_flight') if isinstance(concurrency, dict) else None
    achieved, target = phase.get('achieved_rps'), phase.get('target_rps')
    ratio = achieved / target if _valid_metric(achieved) and _valid_metric(target) and target > 0 else None
    metrics = {
        'Planned': show(planned),
        'Sent': show(sent),
        'Unsent': show(unsent),
        'Sent / planned': show(phase.get('delivery_ratio'), '.2%') if _valid_metric(planned) and planned else 'n/a',
        'Successful': show(ok),
        'Failed': show(status.get('failed', 0)) if counted else 'n/a',
        'Unknown': show(status.get('unknown', 0)) if counted else 'n/a',
        'Target RPS': show(phase.get('target_rps'), '.2f'),
        'Successful RPS': show(phase.get('achieved_rps'), '.2f'),
        'Successful RPS / target': show(ratio, '.2%'),
        'Peak HTTP requests in flight': show(peak),
        'Schedule lag P95 (s)': show(phase.get('schedule_lag_p95_seconds'), '.2f'),
        'Drain (s)': show(phase.get('drain_seconds'), '.2f'),
        'Core sample span (s)': show(span, '.2f') + (' (legacy)' if legacy else ''),
        'Avg Core CPU (cores)': show(cpu / span, '.2f') if window else 'n/a',
        'Est. Core CPU (ms/success)': show(cpu * 1000 / ok, '.0f') if window and _valid_metric(ok) and ok else 'n/a',
    }
    metrics.update(_box_rss_observations(suite_dir, phase.get('name')))
    cases = phase.get('cases')
    if isinstance(cases, dict):
        for name, case in cases.items():
            p95 = case.get('p95_seconds') if isinstance(case, dict) else None
            metrics[f'{name} success P95 (s)'] = show(p95, '.2f')
    return metrics


def _print_mixed_metrics(suite_dir, phases):
    if not phases:
        return
    columns = [_mixed_phase_metrics(suite_dir, phase) for phase in phases]
    print('| Observation | ' + ' | '.join(str(phase.get('name') or 'n/a') for phase in phases) + ' |')
    print('|---|' + '---:|' * len(columns))
    for label in dict.fromkeys(key for column in columns for key in column):
        print(f'| {label} | ' + ' | '.join(column.get(label, 'n/a') for column in columns) + ' |')
    print(
        '\nBounded workers and serialized groups can leave requests unsent. '
        'Core CPU covers the first to last load sample, including failed and background work. '
        'Cost divides sampled CPU by all phase successes. Legacy samples lack process identity.\n'
    )


def daily_details(workload, budget, gate, suite, profile, mixed, coverage, suite_dir):
    print(f'Workload: `{workload}`. Configured execution guard: {budget:g} seconds.')
    if workload == 'mixed' and 'box_groups_verified' in mixed:
        print(f'Profiled mixload · Box groups verified: {mixed["box_groups_verified"]}.')
    elif workload == 'mixed':
        print(
            'Configured for one Workspace, three HTTP Bots and separate mock generation endpoints. '
            'The mixed verdict requires Box hostname isolation and measured tool-event overlap.\n'
        )
    elif workload == 'contracts':
        print('One finite contract pass with the selected clean local scenario groups.\n')
    elif workload == 'faults':
        print('One finite fault-injection pass with fault scenarios and owned-service restart checks.\n')
    elif workload == 'state':
        print('One finite durable-state lifecycle pass across owned Runtime and Core restarts.\n')
    elif workload == 'isolation':
        print('One finite concurrency and cancellation isolation pass.\n')
    elif workload == 'fuzz':
        print(f'Seed: {suite.get("fuzz_seed")}. Observed HTTP status counts: {suite.get("http_status_buckets")}.')
    elif workload == 'cli':
        print('One finite CLI compatibility pass.\n')
    elif workload == 'plugin-lifecycle':
        print('One finite local plugin install, upgrade, rejection, recovery, and uninstall pass.\n')
    else:
        print('Legacy scenarios use an 1800-second execution budget with 120 seconds for drain and 60 for cooldown.\n')
    if workload == 'mixed':
        _print_mixed_metrics(suite_dir, suite.get('phases', []))
        print(f'Configured mixed-load phases: `{profile.get("phases", "not reported")}`.')
        if 'box_groups_verified' in mixed:
            print(
                f'Mixload delivery floors passed: {mixed.get("delivery_floor_passed")}. '
                f'Provider stages: {mixed.get("wire_stages")}.'
            )
        else:
            print(
                f'Mixed evidence: {mixed.get("outcome", "missing")}; counts: `{mixed.get("counts", {})}`; '
                f'Provider requests: `{mixed.get("provider_requests", {})}`; '
                f'Box tool-event overlap: `{mixed.get("box_tool_event_overlap", "not reported")}`.\n'
            )
        for phase in suite.get('phases', []):
            print(
                f'Phase `{phase.get("name")}`: ledger closeout `{phase.get("ledger_closeout", {}).get("matched", "not reported")}`; '
                f'HTTP concurrency `{phase.get("http_concurrency", {})}`; '
                f'resource/queue observations `{phase.get("resource_observations", {})}`.\n'
            )
    else:
        print(
            f'Required first pass complete: {suite.get("first_pass_complete", "not reported")}; '
            f'cycles: {len(suite.get("cycles", []))}; requests: {suite.get("requests", "not reported")}.'
        )
        print(f'Final ledger reconciliation: {suite.get("ledger_closeout", {}).get("matched", "not reported")}.\n')
        data = suite.get('test_data', {})
        print(
            f'Observed conversations: {data.get("observed_conversations", "not reported")}; '
            f'AgentRuns: {data.get("observed_agent_runs", "not reported")}; '
            f'group sessions: {data.get("group_sessions", "not reported")}; '
            f'owned API resources: {data.get("owned_api_resources", "not reported")}.\n'
        )
    print(f'Enabled local groups: {gate.get("scenario_groups", "not reported")}.\n')
    restart = gate.get('restart_checks')
    if restart:
        print(
            f'Owned-service restart checks: {restart.get("outcome", "not reported")}; '
            f'{restart.get("elapsed_seconds", 0):.2f}s, deducted from the shared budget.\n'
        )
        for error in restart.get('errors', []):
            print(f'Restart check error: {error}')
    observations = suite.get('observations', {})
    if 'successful_requests_per_second' in observations:
        print(f'Successful throughput: {observations["successful_requests_per_second"]:.3f} RPS.\n')
    if observations.get('step_p95_seconds'):
        print('| Case | Full-step P95 (s) |\n|---|---:|')
        for name, p95 in observations['step_p95_seconds'].items():
            print(f'| {name} | {p95} |')
    for kind, values in coverage.get('kinds', {}).items():
        print(f'\n{kind} behavior evidence: {values["decided"]} / {values["total"]}; statuses: {values["status"]}.')
    if suite.get('resources', {}).get('targets'):
        print('\n| Resource | Metric | Retained growth | Allowance |\n|---|---|---:|---:|')
        for target, metrics in suite['resources']['targets'].items():
            for metric, values in metrics.items():
                print(
                    f'| {target} | {metric} | {values.get("growth", "unavailable")} | {values.get("allowance", "unavailable")} |'
                )


def summarize(mode, root, sha=None, step_outcome=None):
    gate = read_json(root / 'gate/gate.json')
    suite = read_json(root / 'gate/suite/summary.json')
    coverage = read_json(root / 'gate/suite/coverage.json')
    profile = read_json(root / 'gate/suite/profile.json')
    manifest = read_json(root / 'plugins/manifest.json')
    run_manifest_path = root / 'gate/run-manifest.json'
    run_manifest = read_json(run_manifest_path)
    errors = (
        list(gate.get('resource_errors', []))
        + list(gate.get('coverage_errors', []))
        + list(gate.get('e2e_coverage_errors', []))
    )
    if gate.get('selected_case') or gate.get('scope') == 'single_case' or profile.get('vars', {}).get('selected_case'):
        errors.append('Single-case diagnosis cannot establish full acceptance. Run the suite without --case.')
    if gate.get('infrastructure_error'):
        errors.append(f'Preparation or teardown failed: {gate["infrastructure_error"]}')
    if not gate or not suite:
        errors.append('Missing verdict; inspect preparation and service logs.')
    if run_manifest_path.exists():
        completeness = run_manifest.get('completeness', 'missing')
        if completeness != 'complete':
            errors.append(f'Run manifest completeness is `{completeness}`, expected `complete`.')
        actions = run_manifest.get('actions')
        if 'actions' not in run_manifest:
            actions = {}
        elif not isinstance(actions, dict):
            errors.append('Run manifest `actions` must be an object.')
            actions = {}
        interrupted = actions.get('interrupted', 0)
        if interrupted:
            errors.append(f'Run manifest contains {interrupted} interrupted action record(s).')
        trace_index = run_manifest.get('trace_index')
        if trace_index is not None and not isinstance(trace_index, dict):
            errors.append('Run manifest `trace_index` must be an object.')
        elif trace_index is None and 'trace_index' in run_manifest:
            errors.append('Run manifest `trace_index` must be an object.')
    recorded_suite = profile.get('coverage_suite')
    if 'api_fixed_only' in gate or 'api_seed' in gate:
        recorded_suite = 'api'
    elif 'mixed' in gate:
        recorded_suite = 'endurance'
    if mode == 'daily':
        allowed_suites = ('scenarios', 'endurance', 'state', 'isolation', 'cli', 'plugin-lifecycle', 'fuzz')
        label = 'Daily regression'
        workload = daily_workload(root, profile, gate)
        budget = DAILY_WORKLOAD_BUDGETS[workload]
        if recorded_suite == 'endurance':
            budget = gate.get('budget_seconds', budget)
        mixed = read_json(root / 'gate/mixed.json')
        if workload == 'mixed' and mixed.get('passed') is not True:
            errors.append('Missing or unsuccessful independent mixed workload verdict.')
        errors.extend(mixed.get('errors', []))
    elif mode == 'core-smoke':
        allowed_suites = ('scenarios', 'smoke')
        label, budget = 'Core smoke', 300
    else:
        allowed_suites = ('api',)
        fixed = mode == 'api-fixed'
        label, budget = 'PR API contracts' if fixed else 'Daily API contracts', 600
        actual = gate.get('api_fixed_only')
        profile_mode = profile.get('vars', {}).get('api_fixed_only')
        if profile_mode is not None and actual is not profile_mode:
            errors.append('API profile and gate disagree about the run mode.')
        if (
            'api_fixed_only' not in gate
            and 'api_fixed_only' not in profile.get('vars', {})
            and gate.get('api_seed') is not None
        ):
            # Older Daily gates recorded the shuffled order before they recorded the mode.
            if any(name.startswith('shuffled_api_') for name in gate.get('case_order', [])):
                actual = False
        if gate.get('passed') is True and actual is not fixed:
            errors.append('API verdict does not match the requested run mode.')
        for contract in coverage.get('contracts', []):
            if contract.get('area') == 'api' and contract.get('status') in ('failed', 'incomplete', 'skipped'):
                errors.append(f'API contract `{contract["id"]}`: {contract["status"]}.')
    # Older artifacts can lack a suite identifier. Their recorded guard still distinguishes
    # a short Core Smoke from a legacy Daily run (which can spend part of its budget on restarts).
    if not recorded_suite and mode in ('core-smoke', 'daily') and 'budget_seconds' in gate:
        recorded_budget = gate['budget_seconds'] + gate.get('restart_elapsed_seconds', 0)
        if not math.isclose(recorded_budget, budget):
            errors.append(f'Recorded execution budget {recorded_budget:g}s does not match report mode {mode!r}.')
    if recorded_suite and recorded_suite not in allowed_suites:
        errors.append(f'Recorded suite `{recorded_suite}` does not match report mode `{mode}`.')
    if gate.get('timed_out'):
        errors.append(f'Suite exceeded its {budget:g}-second outer process guard.')
    outer_failed = bool(errors)
    errors.extend(suite.get('errors', []))
    if step_outcome and step_outcome != 'success':
        runner = 'API runner' if mode.startswith('api-') else 'Runner'
        errors.append(f'{runner} step: {step_outcome}.')

    passed = gate.get('passed') is True and suite.get('passed') is True and not errors
    outcome = 'PASS' if passed else 'FAIL / incomplete'
    if not passed and suite.get('outcome') == 'INCOMPLETE' and not outer_failed and mode == 'daily':
        outcome = 'INCOMPLETE'
    print(f'{label}: {outcome}\n')
    trace_summary = run_manifest.get('trace_index')
    if trace_summary is None:
        trace_summary = {}
    elif not isinstance(trace_summary, dict):
        trace_summary = {}
    actions = run_manifest.get('actions') or {}
    if not isinstance(actions, dict):
        actions = {}
    interrupted = actions.get('interrupted', 0)
    print(
        'manifest completeness: '
        f'`{run_manifest.get("completeness", "missing")}`; '
        f'interrupted: `{interrupted}`; '
        f'unindexed_records: `{trace_summary.get("unindexed_records", "not reported")}`; '
        f'global_observations: `{trace_summary.get("global_observations", "not reported")}`.\n'
    )
    if sha:
        print(f'Core: `{sha}`.\n')
    if mode == 'daily':
        daily_details(workload, budget, gate, suite, profile, mixed, coverage, root / 'gate/suite')
        print(f'Plugin selection: `{manifest.get("selection", "not reported")}`.\n')
    elif mode == 'core-smoke':
        print(
            f'Suite execution: {gate.get("elapsed_seconds", "not reported")}/{budget} seconds; '
            f'{gate.get("requests", "not reported")} requests. Service preparation precedes the execution budget.\n'
        )
    else:
        print('Fixed order once.\n' if fixed else 'Fixed order followed by a seeded chain shuffle.\n')
        if not fixed:
            print(f'Shuffle seed: `{gate.get("api_seed", "not reported")}`.\n')
        print(
            f'Cases: {suite.get("requests", "not reported")}; statuses: {suite.get("status", "not reported")}; '
            f'suite execution: {suite.get("elapsed_seconds", "not reported")}s.\n'
        )
        print(f'API behavior contracts: {coverage.get("areas", {}).get("api", "not reported")}.\n')
        if coverage.get('http_observations'):
            print(
                f'Observed HTTP route templates (including preparation): {len(coverage["http_observations"]["routes"])}.\n'
            )
    for plugin in manifest.get('plugins', []):
        print(
            f'Plugin: `{plugin["id"]}@{plugin["version"]}`; installation readback: '
            f'`{plugin.get("installed", "not confirmed")}`.\n'
        )
    for error in errors:
        print(f'- {error}')
    return passed


def _replay_command(gate, case, root):
    """Rebuild the selected invocation without raw argv, DSNs, credentials or automatic execution."""
    opts = gate.get('replay')
    if not opts or gate.get('suite') not in ('smoke', 'scenarios'):
        return None
    argv = ['uv', 'run', '--no-sync', 'python', '-m', 'tools.runners.regression_ci']
    argv += ['--suite', gate['suite'], '--lbctl', opts['lbctl'], '--box-backend', gate['box_backend']]
    for key in ('plugins', 'plugin_manifest', 'plugin_wheelhouse', 'extra_plugins', 'scenario_groups'):
        value = opts.get(key)
        if value is None or (key == 'extra_plugins' and not value):
            continue
        argv.append('--' + key.replace('_', '-'))
        argv.extend(value if isinstance(value, list) else [value])
    if opts.get('restart_services'):
        argv.append('--restart-services')
    elif case and not case.startswith('plugins.'):
        argv.extend(['--case', case])
    if opts.get('collect_coverage'):
        argv.append('--collect-coverage')
    root = root.resolve()
    argv.extend(['--output', str(root.with_name(root.name + '-replay'))])
    if opts.get('postgres') or gate.get('database_backend') == 'postgresql':
        return ': "${LANGBOT_REGRESSION_DATABASE_URL:?Set the test DSN}" && ' + shlex.join(argv)
    # regression_ci picks up an ambient PostgreSQL URL even without --database-url.
    return shlex.join(['env', '-u', 'LANGBOT_REGRESSION_DATABASE_URL', *argv])


def _case_rows(path):
    if not path.exists():
        return []
    rows = json.loads(path.read_text())
    if not isinstance(rows, list) or any(
        not isinstance(row, dict)
        or not isinstance(row.get('case'), str)
        or not row['case']
        or not isinstance(row.get('assertions', {}), dict)
        or any(status not in ('passed', 'failed') for status in row.get('assertions', {}).values())
        or any(not isinstance(run, dict) for run in row.get('scenario_runs', []))
        for row in rows
    ):
        raise ValueError(f'Malformed case evidence: {path}')
    return rows


def diagnose(root, step_outcome=None):
    """Explain a smoke or scenarios run using only recorded evidence."""
    evidence = root / 'gate'
    gate = read_json(evidence / 'gate.json')
    suite = read_json(evidence / 'suite/summary.json')
    manifest = read_json(evidence / 'run-manifest.json')
    selected = gate.get('selected_case')
    paths = (
        'gate/gate.json',
        'gate/run-manifest.json',
        'gate/suite/cases.json',
        'gate/suite/summary.json',
        'gate/trace-index.json',
        'restart-checks/cases.json',
        'cleanup-errors.json',
        'gate/suite.log',
        'core.log',
        'runtime.log',
        'box.log',
    )
    result = {
        'suite': gate.get('suite'),
        'scope': gate.get('scope', 'suite'),
        'run_id': manifest.get('run_id'),
        'selected_case': selected,
        'evidence': [str(root / path) for path in paths if (root / path).is_file()],
    }
    main_rows = _case_rows(evidence / 'suite/cases.json')
    restart_rows = _case_rows(root / 'restart-checks/cases.json')
    rows = restart_rows + main_rows
    failed = [r for r in rows if r.get('status') == 'failed' or 'failed' in r.get('assertions', {}).values()]
    unknown = [r for r in rows if r.get('status') not in ('passed', 'ok', 'failed')]
    result['failed_cases'] = sorted({r['case'] for r in failed})
    result['unverified_cases'] = sorted({r['case'] for r in unknown})
    problem = next(iter(failed or unknown), None)
    if problem:
        checks = problem.get('assertions', {})
        result['first_failure'] = {
            'case': problem['case'],
            'check': next((key for key, status in checks.items() if status == 'failed'), None),
            'reason': redact(str(problem.get('error', problem.get('status'))))[:600],
        }
        if 'model_sequence' in problem:
            sequence = problem['model_sequence']
            result['first_failure'].update(expected=sequence['expected'], actual=sequence['actual'])
        for run in problem.get('scenario_runs', []):
            if run.get('expected_status') and run.get('status') and run['status'] != run['expected_status']:
                result['first_failure'].update(
                    agent_run_id=run.get('run_id'), expected=run['expected_status'], actual=run.get('status')
                )
                break
    errors = [
        gate.get('infrastructure_error'),
        *gate.get('resource_errors', []),
        *gate.get('coverage_errors', []),
        *gate.get('e2e_coverage_errors', []),
        *gate.get('cleanup_errors', []),
        *suite.get('errors', []),
    ]
    result['errors'] = [redact(str(error))[:500] for error in errors if error][:5]
    if step_outcome and step_outcome != 'success':
        result['errors'].append(f'Runner step: {step_outcome}.')
    missing = []
    if result['suite'] not in ('smoke', 'scenarios'):
        missing.append('Expected a smoke or scenarios run.')
    if not gate or not suite or not main_rows:
        missing.append('Missing verdict, summary or executed cases.')
    elif (
        gate.get('requests') != len(main_rows)
        or suite.get('cases') != main_rows
        or suite.get('first_pass_complete') is not True
    ):
        missing.append('Executed cases do not match the complete suite summary and request count.')
    if gate.get('restart_checks', {}).get('cases', []) != restart_rows:
        missing.append('Restart checks differ from the recorded restart cases.')
    if manifest.get('completeness') != 'complete' or not manifest.get('run_id'):
        missing.append('Run manifest is absent or incomplete.')
    if (result['scope'] == 'single_case') != bool(selected) or (selected and any(r['case'] != selected for r in rows)):
        missing.append('Case evidence differs from the selected case.')
    if gate and manifest:
        digests = [
            item.get('sha256') for item in manifest.get('artifacts', []) if Path(item['path']).name == 'gate.json'
        ]
        if digests != [hashlib.sha256((evidence / 'gate.json').read_bytes()).hexdigest()]:
            missing.append('Final gate.json is missing from or differs from the run manifest.')
    result['errors'].extend(missing)
    if failed or gate.get('timed_out'):
        result['verdict'] = 'failed'
    elif gate.get('infrastructure_error') and not unknown:
        result['verdict'] = 'blocked'
    elif missing or unknown or step_outcome in ('cancelled', 'skipped'):
        result['verdict'] = 'incomplete'
    elif gate.get('passed') is not True or suite.get('passed') is not True or result['errors']:
        result['verdict'] = 'failed'
    else:
        result['verdict'] = 'passed'
    result['reproduce'] = _replay_command(gate, selected or (problem and problem['case']), root)
    return result
