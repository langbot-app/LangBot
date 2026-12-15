from pathlib import Path
from string import Formatter

import pytest
import yaml

from langbot.pkg.api.application.operation_docs import OPERATION_DOCS
from langbot.pkg.api.http.service.onboarding import presets, select_operations, session
from langbot.pkg.message_policy.schema import validate_policy
from langbot.pkg.pipeline.extension_preferences import validate_extension_preferences

ROOT = Path(__file__).resolve().parents[3]
LOCALES = {'en_US', 'zh_Hans', 'zh_Hant', 'ja_JP'}


@pytest.mark.parametrize('scenario', presets().values(), ids=presets().keys())
def test_preset_contract(scenario):
    runner = ROOT / 'plugins/Runner/LocalAgent'
    schema = yaml.safe_load((runner / 'components/runner/default.yaml').read_text())
    output = yaml.safe_load((ROOT / 'src/langbot/templates/metadata/pipeline/output.yaml').read_text())
    assert scenario['runner_config'].keys() <= {item['name'] for item in schema['spec']['config']}
    misc = next(stage for stage in output['stages'] if stage['name'] == 'misc')
    assert scenario['output_misc'].keys() <= {item['name'] for item in misc['config']}
    validate_policy(scenario['message_policy'])
    validate_extension_preferences(scenario['extensions'])
    for field in (
        scenario['label'],
        scenario['description'],
        *scenario['highlights'],
        scenario['prompt_template'],
        *(q['label'] for q in scenario['questions']),
    ):
        assert LOCALES <= field.keys() and all(field.values())
    for template in scenario['prompt_template'].values():
        assert {key for _, key, _, _ in Formatter().parse(template) if key} <= {q['key'] for q in scenario['questions']}
    grants = yaml.safe_load((runner / 'manifest.yaml').read_text())['spec']['permissions']['workspace_operations']
    catalog = [
        {'id': key, 'risk': doc.risk, 'grantable': True} for key, doc in OPERATION_DOCS.items() if doc.exposure == 'all'
    ]
    catalog += [{'id': 'test.new', 'risk': 'dangerous', 'grantable': True}]
    selected = select_operations(scenario, catalog, set(grants) | {'test.new'})
    if scenario['id'] == 'personal-agent':
        assert scenario['requires']['owner_binding']
        assert {op['id'] for op in selected} >= {'test.new', 'bot.delete'}
    else:
        assert not selected and not scenario['runner_config']['box-enabled']


def test_concrete_owner_only():
    assert session('person_123', 'person')
    for invalid in [None, '', 'group_123', 'person_*', 'person_']:
        assert not session(invalid, 'person')
