"""Optional local scenarios share the Suite's verified Workspace and credentials."""

import importlib

from tools.regression.common import require

GROUPS = {
    'faults': 'tools.regression.regression_execution_cases',
    'resources': 'tools.regression.regression_resource_cases',
    'lifecycle': 'tools.regression.regression_lifecycle_cases',
    'plugins': 'tools.regression.regression_plugin_cases',
    'api': 'tools.regression.regression_api_cases',
    'isolation': 'tools.regression.regression_isolation_cases',
    'plugin-lifecycle': 'tools.regression.regression_plugin_lifecycle',
    'fuzz': 'tools.regression.regression_fuzz',
    'cli': 'tools.regression.regression_cli_cases',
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
