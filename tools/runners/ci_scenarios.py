"""Suite profiles and mock responses for the disposable CI stack."""

import json

from tools.base.common import REFERENCE, number, require
from tools.base.env import ROOT
from tools.cases.local import DEFAULT_GROUPS, modules
from tools.capabilities.plugins import PLUGIN_IDS
from tools.capabilities.coverage import load_catalog
from tools.runners.suite_engine import validate

SUITE_BUDGETS = {
    'smoke': 60,
    'scenarios': 300,
    'daily': 1860,
    'endurance': 900,
    'api': 600,
    'state': 300,
    'fuzz': 600,
    'isolation': 300,
    'plugin-lifecycle': 600,
    'cli': 180,
}


def apply_thread_drift_allowance(profile, allowance):
    """Add an explicit thread-growth allowance to every observed service target."""
    if allowance is None:
        return profile
    for metrics in profile.get('resource_limits', {}).get('targets', {}).values():
        metrics['threads'] = allowance
    return profile


def scenario_groups(args):
    groups = args.scenario_groups
    if groups is None:
        groups = list(DEFAULT_GROUPS) if args.suite in ('scenarios', 'daily') else []
        if args.suite in ('api', 'isolation', 'plugin-lifecycle', 'cli', 'fuzz'):
            groups = [args.suite]
        if 'plugins' in groups and not {'misc/EssentialCommands', 'misc/FAQManager'} <= set(args.extra_plugins):
            groups.remove('plugins')
    return groups


def case_inventory(profile):
    """Describe the cases actually enabled by this profile, including optional groups."""
    groups = {
        case: group
        for group, module in modules().items()
        if group in profile.get('scenario_groups', [])
        for case in module.CASE_NAMES
    }
    obligations = {}
    for contract in load_catalog()['contracts']:
        for binding in contract['bindings']:
            if binding['profile'] == profile['coverage_suite']:
                obligations.setdefault(binding['case'], []).append(contract['id'])
    for case in profile['cases']:
        group = groups[case['scenario']] if 'scenario' in case else 'base'
        entry = dict(name=case['name'], stage=case.get('stage', 'execution'), group=group, selectable=True)
        entry['contracts'] = obligations.get(case['name'], [])
        if group == 'plugins':
            entry.update(
                selectable=False,
                reason='Plugin checks require the shared chat Bot or installed FAQManager. Run --suite scenarios --scenario-groups plugins '
                '--plugins plugins --extra-plugins misc/EssentialCommands misc/FAQManager without --case.',
            )
        else:
            entry['resources'] = _case_resources(profile, case, group)
        yield entry


def select_case(profile, name):
    """Narrow a fresh smoke/scenarios profile before any services or resources are created."""
    matches = [entry for entry in case_inventory(profile) if entry['name'] == name]
    if not matches and name.startswith('plugins.'):
        raise ValueError(
            'Use --suite scenarios --scenario-groups plugins --plugins plugins '
            '--extra-plugins misc/EssentialCommands misc/FAQManager without --case.'
        )
    if not matches:
        from tools.runners.restart_checks import restart_profile

        if any(case['name'] == name for case in restart_profile(profile)['cases']):
            raise ValueError('Run --suite scenarios --scenario-groups faults --restart-services without --case.')
    if len(matches) != 1:
        raise ValueError(f'Expected one enabled case named {name!r}. Check --list-cases and --scenario-groups.')
    entry = matches[0]
    if not entry['selectable']:
        raise ValueError(entry['reason'])
    case = next(case for case in profile['cases'] if case['name'] == name)
    profile['resources'] = [item for item in profile['resources'] if item['id'] in entry['resources']]
    profile['cases'] = [case]
    profile['vars']['selected_case'] = name
    validate(profile)


def _case_resources(profile, case, group):
    resources = profile['resources']
    needed = set(REFERENCE.findall(json.dumps(case)))
    if group == 'faults':
        # Fault handlers pick their primary, fallback and recovery models in Python.
        needed.update(item['id'] for item in resources if item.get('type') == 'llm')
    elif group == 'lifecycle':
        needed.add('chat_pipeline')
    elif group == 'resources':
        # Resource handlers access shared fixtures directly, including peer data for isolation checks.
        needed.update(item['id'] for item in resources if item['kind'] != 'bot')
    if case.get('stage') == 'retrieval':
        needed.update(item['id'] for item in resources if item['kind'] == 'knowledge-base')
    # Suite validation requires references to point backwards. Keep creation order and all turns.
    for item in reversed(resources):
        if item['id'] in needed:
            needed.update(REFERENCE.findall(json.dumps(item)))
    return [item['id'] for item in resources if item['id'] in needed]


def suite_profile(name, run_id, groups=(), api_seed=1, load_settings=None, *, api_fixed_only=False, fuzz_seed=20261201):
    profile_path = ROOT / 'tools/profiles' / ('endurance.json' if name == 'endurance' else 'smoke.json')
    if name in ('scenarios', 'daily'):
        from tools.runners.scenarios import expanded_profile

        profile = expanded_profile(groups)
    else:
        profile = json.loads(profile_path.read_text())
    if name == 'state':
        from tools.runners.state import state_profile

        profile = state_profile(profile)
    if name == 'api':
        from tools.cases.api import add_cases

        profile.update(resources=[], cases=[], coverage_suite='api')
        profile['vars'].update(api_seed=api_seed, api_fixed_only=api_fixed_only)
        add_cases(profile, fixed_only=api_fixed_only)
    if name == 'isolation':
        from tools.cases.isolation import isolation_profile

        profile = isolation_profile(profile)
    if name == 'plugin-lifecycle':
        from tools.capabilities.plugin_lifecycle import add_cases

        profile.update(resources=[], cases=[], coverage_suite='plugin-lifecycle')
        add_cases(profile)
    if name == 'fuzz':
        from tools.cases.fuzz import add_cases

        fixtures = {'mock_provider', 'chat_model', 'embedding_provider', 'embedding_model', 'knowledge_base'}
        profile['resources'] = [item for item in profile['resources'] if item['id'] in fixtures]
        profile.update(cases=[], coverage_suite='fuzz')
        profile['vars']['fuzz_seed'] = fuzz_seed
        add_cases(profile)
    if name == 'cli':
        from tools.cases.cli import configure

        configure(profile)
    for resource in profile['resources']:
        if resource['kind'] == 'pipeline':
            resource['body'].setdefault(
                'extensions_preferences',
                {
                    'enable_all_plugins': False,
                    'workspace_operations': [],
                    'plugins': [dict(zip(('author', 'name'), plugin.split('/'))) for plugin in PLUGIN_IDS],
                },
            )
    if name == 'smoke':
        profile['smoke']['group_turns'] = 2
    if name == 'daily':
        limits = json.loads((profile_path.parent / 'endurance.json').read_text())['resource_limits']
        limits['warmup_seconds'] = 180
        profile.update(
            execution={'total_seconds': 1800, 'drain_seconds': 120, 'cooldown_seconds': 60},
            resource_limits=limits,
        )
        for resource in profile['resources']:
            if resource['kind'] != 'pipeline':
                continue
            for config in resource['body']['config']['ai']['runner_config'].values():
                if config.get('box-enabled'):
                    # This workload measures repeated tool use; each pipeline owns one sandbox per CI run.
                    config['box-session-id-template'] = f'qa-{run_id}-{resource["id"]}'
    profile.update(cleanup='always', performance_mode='observe')
    if load_settings is not None:
        if name != 'endurance':
            raise ValueError('A load profile requires --suite endurance')
        if not isinstance(load_settings, dict) or not load_settings:
            raise ValueError('A load profile must be a non-empty object')
        allowed = {'phases', 'thresholds', 'resource_limits', 'performance_mode', 'box_command_delay_seconds'}
        if extra := load_settings.keys() - allowed:
            raise ValueError(f'Unsupported load profile fields: {sorted(extra)}')
        number(load_settings.get('box_command_delay_seconds', 1), 'box_command_delay_seconds')
        profile.update({key: value for key, value in load_settings.items() if key != 'box_command_delay_seconds'})
        validate(profile)
    return profile, profile_path


def mixed_scenarios(box_command_delay_seconds=1):
    """Build the measured mixed stimulus with an explicit Box command duration."""
    number(box_command_delay_seconds, 'box_command_delay_seconds')
    scenarios = json.loads((ROOT / 'tools/fixtures/mock_llm_scenarios.json').read_text())
    for model in ('mock-chat', 'mock-smoke-box', 'mock-rag'):
        scenarios[model]['delay_seconds'] = 0.6
    for step in scenarios['mock-smoke-box']['steps']:
        for call in step.get('tool_calls', []):
            call['arguments']['command'] = (
                'printf \'LB_BOX_HOST=%s\\n\' "$(hostname)"; '
                f'sleep {box_command_delay_seconds}; ' + call['arguments']['command']
            )
    return scenarios


def state_pgvector_config(config, database_url, suite):
    """Select the shared pgvector backend only for the PostgreSQL durable-state lane."""
    if database_url is None or suite != 'state':
        return config
    config['vdb'].update(
        use='pgvector',
        pgvector={
            **config['vdb'].get('pgvector', {}),
            'use_business_database': True,
            'allowed_dimensions': [384, 512, 768, 1024, 1536, 2048, 3072],
        },
    )
    return config


def merge_skill_exec_scenarios(base, extra):
    """Merge the Skill execution mock model into the shared scenario fixture."""
    require(not set(base) & set(extra), 'Skill execution scenarios collide with existing mock models')
    return {**base, **extra}


def skill_exec_scenarios():
    base = json.loads((ROOT / 'tools/fixtures/mock_llm_scenarios.json').read_text())
    extra = json.loads((ROOT / 'tools/fixtures/mock_llm_skill_exec_scenarios.json').read_text())
    return merge_skill_exec_scenarios(base, extra)
