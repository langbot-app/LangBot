#!/usr/bin/env python3
"""Report explicitly asserted business contracts, independently of pass rate."""

import argparse
import ast
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit

CATALOG = Path(__file__).resolve().parents[1] / 'contracts' / 'regression_contracts.json'
STATES = ('passed', 'failed', 'incomplete', 'skipped', 'not_run', 'missing_test')
PRIORITIES = ('P0', 'P1', 'P2')
DATABASE_BACKENDS = ('sqlite', 'postgresql')
LIVE_MODES = ('real_adapter', 'real_embedding')
_LOOPBACK_HOSTS = frozenset({'127.0.0.1', 'localhost', '::1', '0.0.0.0'})
_FORBIDDEN_LIVE_ADAPTERS = frozenset({'http_bot', 'mock', 'mock_bot', 'fake'})
_FORBIDDEN_LIVE_SECRET_FIELDS = frozenset({'api_key', 'api_keys', 'access_token', 'llm_api_key', 'secret', 'token'})


def _is_valid_live_https_url(value):
    if not isinstance(value, str) or not value.strip():
        return False
    parsed = urlsplit(value.strip())
    return (
        parsed.scheme == 'https'
        and bool(parsed.hostname)
        and parsed.hostname.lower() not in _LOOPBACK_HOSTS
        and not parsed.username
        and not parsed.password
    )


def _is_valid_live_model(value):
    if not isinstance(value, str) or not value.strip():
        return False
    lowered = value.strip().lower()
    return not (lowered.startswith('mock') or 'mock-' in lowered or lowered in {'fake', 'stub', 'dummy'})


def _validate_live_profile(directory, profile):
    live = profile.get('live')
    if not isinstance(live, dict):
        return set(), [f'{directory}: live profile missing live provenance metadata']
    errors = []
    if live.get('mock_llm_used') is not False:
        errors.append(f'{directory}: live profile must explicitly record mock_llm_used=false')
    modes = live.get('modes')
    if (
        not isinstance(modes, list)
        or not modes
        or any(mode not in LIVE_MODES for mode in modes)
        or len(set(modes)) != len(modes)
    ):
        errors.append(f'{directory}: live profile must declare unique supported live modes')
        return set(), errors
    verified = set()
    for mode in modes:
        if mode == 'real_embedding':
            meta = live.get('embedding')
            if not isinstance(meta, dict):
                errors.append(f'{directory}: live real_embedding provenance is missing')
                continue
            if _FORBIDDEN_LIVE_SECRET_FIELDS & set(meta):
                errors.append(f'{directory}: live real_embedding provenance must not store raw secret fields')
                continue
            if meta.get('credentials_present') is not True:
                errors.append(f'{directory}: live real_embedding requires credentials_present=true')
                continue
            if not _is_valid_live_https_url(meta.get('base_url')):
                errors.append(f'{directory}: live real_embedding base_url must be an external https:// endpoint')
                continue
            if not _is_valid_live_model(meta.get('model')):
                errors.append(f'{directory}: live real_embedding model cannot be a mock or synthetic model')
                continue
            verified.add(mode)
        elif mode == 'real_adapter':
            meta = live.get('adapter')
            if not isinstance(meta, dict):
                errors.append(f'{directory}: live real_adapter provenance is missing')
                continue
            if _FORBIDDEN_LIVE_SECRET_FIELDS & set(meta):
                errors.append(f'{directory}: live real_adapter provenance must not store raw secret fields')
                continue
            if meta.get('credentials_present') is not True:
                errors.append(f'{directory}: live real_adapter requires credentials_present=true')
                continue
            adapter = meta.get('adapter')
            if (
                not isinstance(adapter, str)
                or not adapter.strip()
                or adapter.strip().lower() in _FORBIDDEN_LIVE_ADAPTERS
            ):
                errors.append(f'{directory}: live real_adapter cannot use synthetic or mock adapter {adapter!r}')
                continue
            if not _is_valid_live_https_url(meta.get('llm_base_url')):
                errors.append(f'{directory}: live real_adapter llm_base_url must be an external https:// endpoint')
                continue
            if not _is_valid_live_model(meta.get('llm_model')):
                errors.append(f'{directory}: live real_adapter llm_model cannot be a mock or synthetic model')
                continue
            verified.add(mode)
    if errors:
        return set(), errors
    return verified, []


def _profile_database_backend(profile):
    backend = profile.get('database_backend')
    if backend is not None:
        if backend not in DATABASE_BACKENDS:
            raise ValueError(f'Unsupported database_backend: {backend!r}')
        return backend
    if profile.get('vars', {}).get('core_db_url'):
        return 'postgresql'
    return 'sqlite'


def load_catalog(path=CATALOG):
    catalog = json.loads(Path(path).read_text())
    if catalog.get('version') != 1 or not catalog.get('scope'):
        raise ValueError('Coverage catalog requires version 1 and an explicit scope')
    seen = set()
    for item in catalog['contracts']:
        if item['id'] in seen or item['kind'] not in ('blackbox', 'graybox'):
            raise ValueError('Coverage contract IDs must be unique and kinds explicit')
        seen.add(item['id'])
        if not item['description'] or not item['area'] or item['priority'] not in PRIORITIES:
            raise ValueError('Coverage contracts require a description, area and priority')
        if 'require_all_bindings' in item and not isinstance(item['require_all_bindings'], bool):
            raise ValueError('Coverage contract require_all_bindings must be a boolean')
        for binding in item['bindings']:
            checks = binding.get('checks')
            backend = binding.get('database_backend')
            live_mode = binding.get('live_mode')
            if (
                not binding.get('profile')
                or not binding.get('case')
                or not isinstance(checks, list)
                or not checks
                or any(not isinstance(check, str) or not check.strip() for check in checks)
                or len(set(checks)) != len(checks)
                or (backend is not None and backend not in DATABASE_BACKENDS)
                or (live_mode is not None and (live_mode not in LIVE_MODES or binding.get('profile') != 'live'))
            ):
                raise ValueError('Coverage bindings require a profile, case and unique non-empty assertions')
    return catalog


def api_checks_by_case(catalog):
    cases = {}
    for contract in catalog['contracts']:
        for binding in contract['bindings']:
            if binding['profile'] == 'api':
                cases.setdefault(binding['case'], {})[contract['id']] = binding['checks']
    return cases


def verify_api_evidence(profile, rows, catalog):
    expected = [case['name'] for case in profile['cases']]
    required = api_checks_by_case(catalog)
    fixed_only = profile.get('vars', {}).get('api_fixed_only')
    required_cases = (
        set(expected)
        if fixed_only is None
        else {name for name in required if not fixed_only or name.startswith('fixed_')}
    )
    errors = []
    if set(expected) != required_cases:
        errors.append('API profile does not include the required cases for its run mode')
    if [row['case'] for row in rows] != expected:
        errors.append('API execution did not match the planned case order and count')
    counts_by_case = Counter(row['case'] for row in rows)
    missing = {name for name in required_cases if name not in expected or counts_by_case[name] != 1}
    for row in rows:
        if row['status'] != 'passed':
            continue
        name = row['case']
        bindings = required.get(name, {})
        recorded_ids = row.get('contract_ids', bindings if fixed_only is None else ())
        if not bindings or set(recorded_ids) != set(bindings):
            errors.append(f'{name}: missing or mismatched API contract IDs')
            missing.add(name)
        for contract_id, checks in bindings.items():
            unverified = [check for check in checks if row.get('assertions', {}).get(check) != 'passed']
            if unverified:
                errors.append(f'{contract_id} / {name}: assertions not verified: {", ".join(unverified)}')

    # An unobserved planned round must show as incomplete in the contract summary.
    return [{'profile': 'api', 'case': name, 'status': 'unknown'} for name in sorted(missing)], errors


def collect(directory, catalog_path=CATALOG):
    directory = Path(directory)
    profile = json.loads((directory / 'profile.json').read_text())
    suite = profile.get('coverage_suite', 'unclassified')
    backend = _profile_database_backend(profile)
    sources = (
        [directory / 'cases.json']
        if 'smoke' in profile
        else [directory / phase['name'] / 'requests.jsonl' for phase in profile.get('phases', [])]
    )
    rows, errors = [], []
    verified_live_modes = set()
    if suite == 'live':
        verified_live_modes, live_errors = _validate_live_profile(directory, profile)
        errors.extend(live_errors)
    for path in sources:
        if not path.exists():
            errors.append(f'{path}: missing executed-case evidence')
            continue
        try:
            data = (
                [json.loads(line) for line in path.read_text().splitlines()]
                if path.suffix == '.jsonl'
                else json.loads(path.read_text())
            )
            if not isinstance(data, list) or any(
                not isinstance(row, dict)
                or row.get('status') not in ('passed', 'ok', 'failed', 'unknown', 'skipped')
                or not isinstance(row.get('case'), str)
                or not isinstance(row.get('assertions', {}), dict)
                or any(value not in ('passed', 'failed') for value in row.get('assertions', {}).values())
                or not isinstance(row.get('turn', 0), int)
                for row in data
            ):
                raise ValueError('Malformed executed-case evidence')
            if not data:
                errors.append(f'{path}: empty executed-case evidence')
            for row in data:
                normalized = {**row, 'profile': suite, 'database_backend': backend, 'source': str(path)}
                if suite == 'live':
                    claimed = row.get('live_mode')
                    if claimed in verified_live_modes:
                        normalized['live_mode'] = claimed
                    else:
                        normalized.pop('live_mode', None)
                        errors.append(f'{path}: unverified live_mode {claimed!r} for case {row["case"]!r}')
                else:
                    normalized.pop('live_mode', None)
                rows.append(normalized)
        except (ValueError, OSError) as exc:
            errors.append(f'{path}: {exc}')
    missing = {case['name'] for case in profile.get('cases', [])} - {row['case'] for row in rows}
    if missing:
        errors.append(f'{directory}: no evidence for planned cases: {sorted(missing)}')
    if suite == 'api':
        unobserved, invalid = verify_api_evidence(profile, rows, load_catalog(catalog_path))
        rows.extend({**row, 'database_backend': backend} for row in unobserved)
        errors.extend(invalid)
    return rows, errors


def route_inventory(catalog, root=None):
    """Discover RouterGroup HTTP declarations; links express test intent, not endpoint hits."""
    root = Path(root) if root else Path(__file__).resolve().parents[2]
    routes, unresolved = [], []
    for path in sorted((root / 'src/langbot/pkg').rglob('*.py')):
        if 'group_class' not in path.read_text():
            continue
        tree = ast.parse(path.read_text())
        for cls in (node for node in ast.walk(tree) if isinstance(node, ast.ClassDef)):
            groups = [
                d
                for d in cls.decorator_list
                if isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute) and d.func.attr == 'group_class'
            ]
            if not groups:
                continue
            try:
                prefix = ast.literal_eval(groups[0].args[1])
            except (ValueError, IndexError):
                unresolved.append(f'{path.relative_to(root)}:{cls.lineno}')
                continue
            for func in (node for node in ast.walk(cls) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))):
                for dec in func.decorator_list:
                    if (
                        not isinstance(dec, ast.Call)
                        or not isinstance(dec.func, ast.Attribute)
                        or dec.func.attr != 'route'
                    ):
                        continue
                    location = f'{path.relative_to(root)}:{func.lineno}'
                    try:
                        rule = ast.literal_eval(dec.args[0])
                        methods = next((ast.literal_eval(k.value) for k in dec.keywords if k.arg == 'methods'), ['GET'])
                        if not isinstance(prefix, str) or not isinstance(rule, str) or not isinstance(methods, list):
                            raise ValueError('Dynamic route declaration')
                    except (ValueError, IndexError):
                        unresolved.append(location)
                        continue
                    for method in methods:
                        key = f'{method.upper()} {prefix}{rule}'
                        routes.append(
                            {
                                'route': key,
                                'source': location,
                                'contracts': [c['id'] for c in catalog['contracts'] if key in c.get('routes', [])],
                            }
                        )
    return {
        'scope': 'Static RouterGroup HTTP declarations only; excludes WebSockets, platform-dispatched and dynamic routes. Contract links are intent, not HTTP hit coverage.',
        'routes': routes,
        'unresolved': unresolved,
    }


def http_observations(paths, inventory):
    """Map Hypercorn access records to declared routes without retaining request URLs."""
    patterns, unsupported = [], []
    for route in inventory['routes']:
        method, path = route['route'].split(' ', 1)
        parts = re.split(r'(<[^>]+>)', path)
        if any(part.startswith('<') and ':' in part and not part.startswith(('<int:', '<path:')) for part in parts):
            unsupported.append(route['route'])
            continue
        pattern = ''.join(
            ('.+' if part.startswith('<path:') else r'\d+' if part.startswith('<int:') else '[^/]+')
            if part.startswith('<') and part.endswith('>')
            else re.escape(part)
            for part in parts
        )
        literal_length = sum(len(part) for part in parts if not part.startswith('<'))
        patterns.append((literal_length, method, re.compile(pattern), route['route']))
    patterns.sort(key=lambda item: item[0], reverse=True)
    access = re.compile(r'\b(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS) (\S+) (?:HTTP/)?[123]\.[01] (\d{3})\b')
    matched, unclassified, records, errors = {}, Counter(), 0, []
    for path in paths:
        try:
            with Path(path).open() as stream:
                for line_number, line in enumerate(stream, 1):
                    match = access.search(line)
                    if not match:
                        continue
                    method, target, status = match.groups()
                    records += 1
                    try:
                        request_path = urlsplit(target).path
                    except ValueError:
                        errors.append(f'{path}:{line_number}: invalid request target')
                        unclassified[f'{method} {status}'] += 1
                        continue
                    route = next(
                        (
                            name
                            for _, expected_method, pattern, name in patterns
                            if method == expected_method and pattern.fullmatch(request_path)
                        ),
                        None,
                    )
                    if route is None:
                        unclassified[f'{method} {status}'] += 1
                    else:
                        matched.setdefault(route, Counter())[status] += 1
        except (OSError, ValueError) as exc:
            errors.append(f'{path}: {exc}')
    if paths and not records:
        errors.append('No HTTP access records were recognized')
    return {
        'scope': 'Observed HTTP methods and declared route templates; this does not prove behavior assertions or adapter sub-path coverage.',
        'records': records,
        'routes': [{'route': route, 'statuses': dict(statuses)} for route, statuses in sorted(matched.items())],
        'unclassified': dict(unclassified),
        'unsupported_templates': unsupported,
        'evidence_errors': errors,
    }


def counts(items):
    status = Counter(item['status'] for item in items)
    decided = status['passed'] + status['failed']
    passed = status['passed']
    return {
        'total': len(items),
        'passed': passed,
        'decided': decided,
        'achievement_percent': round(100 * passed / len(items), 2) if items else None,
        'coverage_percent': round(100 * decided / len(items), 2) if items else None,
        'pass_percent': round(100 * passed / decided, 2) if decided else None,
        'status': {name: status[name] for name in STATES},
    }


def check_required_priorities(data, required_priorities, *, kind='blackbox'):
    if kind not in ('blackbox', 'graybox'):
        raise ValueError(f'Unsupported contract kind: {kind}')
    unknown = [priority for priority in required_priorities if priority not in PRIORITIES]
    if unknown:
        raise ValueError(f'Unsupported priority levels: {", ".join(unknown)}')
    ordered = [priority for priority in PRIORITIES if priority in set(required_priorities)]
    selected = [item for item in data['contracts'] if item['kind'] == kind and item['priority'] in ordered]
    unmet = [
        {
            'id': item['id'],
            'priority': item['priority'],
            'area': item['area'],
            'status': item['status'],
        }
        for item in sorted(selected, key=lambda x: (x['priority'], x['area'], x['id']))
        if item['status'] != 'passed'
    ]
    errors = []
    if data.get('evidence_errors'):
        errors.append('Evidence is incomplete; priority gate cannot pass with evidence errors')
    for priority in ordered:
        if not any(item['priority'] == priority for item in selected):
            errors.append(f'No {kind} contracts registered for required priority {priority}')
    for item in unmet:
        errors.append(f'{item["priority"]} {kind} contract {item["id"]} ({item["area"]}): {item["status"]}')
    return {
        'required_priorities': ordered,
        'kind': kind,
        'passed': not errors,
        'checked': len(selected),
        'passed_count': sum(item['status'] == 'passed' for item in selected),
        'unmet': unmet,
        'errors': errors,
    }


def _percent(value):
    return 'n/a' if value is None else f'{value}%'


def _dashboard_row(label, summary):
    st = summary['status']
    return (
        f'| {label} | {summary["passed"]}/{summary["total"]} | {_percent(summary["achievement_percent"])} '
        f'| {st["failed"]} | {st["incomplete"]} | {st["skipped"]} | {st["not_run"]} | {st["missing_test"]} |'
    )


def report(catalog, rows, errors=()):
    items, bound = [], set()
    for contract in catalog['contracts']:
        observations = []
        unmatched_bindings = 0
        for binding in contract['bindings']:
            bound.add((binding['profile'], binding['case']))
            binding_observations = []
            for row in rows:
                if (row['profile'], row['case']) != (binding['profile'], binding['case']):
                    continue
                if (
                    'database_backend' in binding
                    and row.get('database_backend', 'sqlite') != binding['database_backend']
                ):
                    continue
                if 'live_mode' in binding and row.get('live_mode') != binding['live_mode']:
                    continue
                if 'group_index' in binding and row.get('group_index') != binding['group_index']:
                    continue
                if 'turn' in binding and row.get('turn') != binding['turn']:
                    continue
                if row.get('turn', 0) < binding.get('min_turn', 0):
                    continue
                checks = [row.get('assertions', {}).get(name) for name in binding['checks']]
                status = (
                    'failed'
                    if 'failed' in checks
                    else 'skipped'
                    if row['status'] == 'skipped'
                    else 'passed'
                    if all(value == 'passed' for value in checks)
                    else 'incomplete'
                )
                binding_observations.append({'status': status, 'case': row['case'], 'profile': row['profile']})
            if not binding_observations:
                unmatched_bindings += 1
            observations.extend(binding_observations)
        statuses = {row['status'] for row in observations}
        require_all = bool(contract.get('require_all_bindings'))
        status = (
            'missing_test'
            if not contract['bindings']
            else 'not_run'
            if not observations
            else 'failed'
            if 'failed' in statuses
            else 'skipped'
            if statuses == {'skipped'} and (not require_all or unmatched_bindings == 0)
            else 'incomplete'
            if require_all and unmatched_bindings > 0
            else 'passed'
            if statuses == {'passed'}
            else 'incomplete'
        )
        items.append({**contract, 'status': status, 'observations': dict(Counter(x['status'] for x in observations))})
    blackbox = [x for x in items if x['kind'] == 'blackbox']
    return {
        'version': 1,
        'scope': catalog['scope'],
        'catalog_version': catalog['version'],
        'catalog_sha256': hashlib.sha256(json.dumps(catalog, sort_keys=True).encode()).hexdigest(),
        'complete_evidence': not errors,
        'kinds': {kind: counts([x for x in items if x['kind'] == kind]) for kind in ('blackbox', 'graybox')},
        'priorities': {priority: counts([x for x in blackbox if x['priority'] == priority]) for priority in PRIORITIES},
        'areas': {
            area: counts([x for x in blackbox if x['area'] == area]) for area in sorted({x['area'] for x in blackbox})
        },
        'contracts': items,
        'unclassified_cases': [
            {'profile': p, 'case': c} for p, c in sorted({(row['profile'], row['case']) for row in rows} - bound)
        ],
        'evidence_errors': list(errors),
    }


def write_report(directories, output, catalog_path=CATALOG, http_logs=(), require_priorities=()):
    rows, errors = [], []
    for directory in directories:
        try:
            found, invalid = collect(directory, catalog_path)
            rows.extend(found)
            errors.extend(invalid)
        except (ValueError, OSError, KeyError) as exc:
            errors.append(f'{directory}: {exc}')
    catalog = load_catalog(catalog_path)
    data = report(catalog, rows, errors)
    data['route_inventory'] = route_inventory(catalog)
    if http_logs:
        data['http_observations'] = http_observations(http_logs, data['route_inventory'])
        errors.extend(data['http_observations']['evidence_errors'])
        data['evidence_errors'] = list(errors)
        data['complete_evidence'] = not errors
    if require_priorities:
        data['priority_gate'] = check_required_priorities(data, require_priorities)
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    (output / 'coverage.json').write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n')
    lines = [
        '# Business behavior coverage',
        '',
        data['scope'],
        '',
        'Coverage counts evaluated contracts (pass or fail), not requests or code lines.',
        'Incomplete evidence and skipped/not-run contracts do not count. Gray-box evidence is separate.',
        '',
        '| Evidence | Decided / registered | Coverage | Pass rate |',
        '|---|---:|---:|---:|',
    ]
    for kind, values in data['kinds'].items():
        lines.append(
            f'| {kind} | {values["decided"]}/{values["total"]} | {_percent(values["coverage_percent"])} | {_percent(values["pass_percent"])} |'
        )
    lines += [
        '',
        '## Blackbox progress by priority',
        '',
        '| Priority | Passed / total | Achievement | Failed | Incomplete | Skipped | Not run | Missing test |',
        '|---|---:|---:|---:|---:|---:|---:|---:|',
    ]
    for priority in PRIORITIES:
        lines.append(_dashboard_row(priority, data['priorities'][priority]))
    lines += [
        '',
        '## Blackbox progress by area',
        '',
        '| Area | Passed / total | Achievement | Failed | Incomplete | Skipped | Not run | Missing test |',
        '|---|---:|---:|---:|---:|---:|---:|---:|',
    ]
    for area, values in data['areas'].items():
        lines.append(_dashboard_row(area, values))
    if 'priority_gate' in data:
        gate = data['priority_gate']
        verdict = 'PASS' if gate['passed'] else 'FAIL'
        lines += [
            '',
            '## Priority gate',
            '',
            f'Required {gate["kind"]} priorities: {", ".join(gate["required_priorities"])} — '
            f'{verdict} ({gate["passed_count"]}/{gate["checked"]}).',
        ]
        for message in gate['errors']:
            lines.append(f'- {message}')
    lines += ['', '| Priority | Contract | Area | Evidence | Status |', '|---|---|---|---|---|']
    for item in sorted(data['contracts'], key=lambda x: (x['priority'], x['area'], x['id'])):
        lines.append(
            f'| {item["priority"]} | {item["id"]}: {item["description"]} | {item["area"]} | {item["kind"]} | {item["status"]} |'
        )
    inventory = data['route_inventory']
    unlinked = sum(not r['contracts'] for r in inventory['routes'])
    lines += [
        '',
        f'Route inventory: {len(inventory["routes"])} HTTP declarations; {unlinked} have no linked behavior contract; {len(inventory["unresolved"])} need manual classification.',
        inventory['scope'],
        'Full route list and source locations are in coverage.json.',
    ]
    if http_logs:
        observed = data['http_observations']
        lines += [
            '',
            f'Observed HTTP: {len(observed["routes"])} declared routes, {observed["records"]} access records.',
            observed['scope'],
            '| Route | HTTP statuses and counts |',
            '|---|---|',
        ]
        lines.extend(f'| {row["route"]} | {row["statuses"]} |' for row in observed['routes'])
        lines.append(f'Unclassified method/status counts: {observed["unclassified"]}')
    for item in data['unclassified_cases']:
        lines.append(f'\nUnclassified case: {item["profile"]}/{item["case"]}')
    for error in errors:
        lines.append(f'\nEvidence error: {error}')
    (output / 'coverage.md').write_text('\n'.join(lines) + '\n')
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', type=Path, action='append', required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--catalog', type=Path, default=CATALOG)
    parser.add_argument('--http-log', type=Path, action='append', default=[])
    parser.add_argument(
        '--require-priority',
        action='append',
        choices=PRIORITIES,
        default=[],
        help='Require 100%% of blackbox contracts at this priority to be executed and passed (repeatable)',
    )
    args = parser.parse_args()
    data = write_report(
        args.run,
        args.output,
        catalog_path=args.catalog,
        http_logs=args.http_log,
        require_priorities=args.require_priority,
    )
    print(json.dumps(data['kinds'], indent=2))
    gate_failed = 'priority_gate' in data and not data['priority_gate']['passed']
    if gate_failed:
        for message in data['priority_gate']['errors']:
            print(f'Priority gate failed: {message}', file=sys.stderr)
    if data['evidence_errors'] or gate_failed:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
