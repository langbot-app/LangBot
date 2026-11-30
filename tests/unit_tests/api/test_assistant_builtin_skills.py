from langbot.pkg.api.http.service.assistant_builtin_skills import (
    list_builtin_skills,
    read_builtin_skill,
)


def test_assistant_skill_catalog_is_bundled_and_paginated():
    names = {item['name'] for item in list_builtin_skills()}
    assert names == {
        'langbot-deploy',
        'langbot-dev',
        'langbot-eba-adapter-dev',
        'langbot-env-setup',
        'langbot-mcp-ops',
        'langbot-plugin-dev',
        'langbot-skills-maintenance',
        'langbot-space-ops',
        'langbot-testing',
    }

    first = read_builtin_skill('langbot-mcp-ops', 1, 20)
    assert first['start_line'] == 1
    assert first['has_more'] is True
    second = read_builtin_skill('langbot-mcp-ops', first['next_line'], 20)
    assert second['start_line'] == first['next_line']
    assert second['content'] != first['content']


def test_assistant_skill_does_not_resolve_workspace_skills():
    result = read_builtin_skill('langbot-dev')
    assert result['name'] == 'langbot-dev'
    assert 'description:' in result['content']
