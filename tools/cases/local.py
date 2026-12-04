"""Optional local scenarios share the Suite's verified Workspace and credentials."""

import importlib

from tools.base.common import require

GROUPS = {
    'faults': 'tools.cases.execution',
    'resources': 'tools.cases.resource',
    'lifecycle': 'tools.cases.lifecycle',
    'plugins': 'tools.cases.plugin',
    'api': 'tools.cases.api',
    'isolation': 'tools.cases.isolation',
    'plugin-lifecycle': 'tools.capabilities.plugin_lifecycle',
    'fuzz': 'tools.cases.fuzz',
    'cli': 'tools.cases.cli',
}


DEFAULT_GROUPS = ('faults', 'resources', 'lifecycle', 'plugins')


def modules():
    return {name: importlib.import_module(module) for name, module in GROUPS.items()}


def add_cases(profile, groups):
    groups = list(groups)
    require(len(groups) == len(set(groups)), 'Scenario groups must not repeat')
    require(not (set(groups) - GROUPS.keys()), 'Unknown local scenario group')
    for name in groups:
        importlib.import_module(GROUPS[name]).add_cases(profile)
    profile['scenario_groups'] = groups


def run_case(suite, case, row):
    for name, module in modules().items():
        if case['scenario'] in module.CASE_NAMES:
            require(name in suite.profile.get('scenario_groups', []), f'Scenario group is disabled: {name}')
            return module.run_case(suite, case, row)
    raise ValueError(f'Unknown local scenario: {case["scenario"]}')
