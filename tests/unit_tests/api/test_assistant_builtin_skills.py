import re

import pytest

from langbot.pkg.api.http.service.assistant_builtin_skills import (
    BUILTIN_SKILLS,
    SKILL_ROOT,
    list_builtin_skills,
    read_builtin_skill,
)


def test_im_bot_setup_carries_the_setup_playbook():
    text = read_builtin_skill('im-bot-setup', 1, 100)['content']
    for fact in (
        'pipeline.configure_local_agent',
        'plugin.permissions.update',
        'present_setup_plan',
        'bot.routes.preview',
    ):
        assert fact in text


def test_assistant_skill_catalog_is_bundled_and_paginated():
    names = {item['name'] for item in list_builtin_skills()}
    # Only playbooks for tasks inside the product; developer skills live in skills/skills/ (LANG-871).
    assert names == {'im-bot-setup', 'scenario-setup', 'knowledge-editing', 'langbot-docs', 'langbot-plugin-dev'}
    assert 'onboarding.scenario.preview' in read_builtin_skill('scenario-setup')['content']

    first = read_builtin_skill('im-bot-setup', 1, 20)
    assert first['start_line'] == 1
    assert first['has_more'] is True
    second = read_builtin_skill('im-bot-setup', first['next_line'], 20)
    assert second['start_line'] == first['next_line']
    assert second['content'] != first['content']


def test_knowledge_editing_skill_explains_versioned_changes():
    guide = read_builtin_skill('knowledge-editing', 1, 100)['content']
    assert 'knowledge.document.get' in guide and 'knowledge.document.edit' in guide
    assert 'expected_version' in guide and 'old_text' in guide
    assert 'approval' in guide and 'truncated' in guide and 'next_offset' in guide
    assert 'knowledge-editing' in read_builtin_skill('im-bot-setup', 1, 100)['content']


def test_paging_on_with_the_returned_resource_name_works():
    # A result names its file SKILL.md; models pass that back for the next page (read_failed on Cloud, LANG-871).
    first = read_builtin_skill('im-bot-setup', 1, 20)
    again = read_builtin_skill('im-bot-setup', first['next_line'], 20, resource=first['resource'])
    assert again['start_line'] == first['next_line'] and again['content']


def test_assistant_skill_does_not_resolve_workspace_skills():
    result = read_builtin_skill('langbot-plugin-dev')
    assert result['name'] == 'langbot-plugin-dev'
    assert result['resource'] == 'SKILL.md'
    assert 'description:' in result['content']


def test_docs_skill_resources_are_listed_and_readable():
    skills = {item['name']: item for item in list_builtin_skills()}
    assert skills['langbot-docs']['resources'] > 200
    assert skills['im-bot-setup']['resources'] == 0
    assert skills['langbot-plugin-dev']['resources'] == 1
    pitfalls = read_builtin_skill('langbot-plugin-dev', resource='sdk-pitfalls.md')
    assert 'MessageChain' in pitfalls['content']

    index = read_builtin_skill('langbot-docs', resource='INDEX.md')
    assert index['resource'] == 'INDEX.md'
    assert '# LangBot Documentation Resources' in index['content']

    page = read_builtin_skill('langbot-docs', resource='deploy/langbot/docker.txt')
    assert 'Docker Deployment' in page['content']
    assert 'Deploy LangBot with Docker Compose' in page['content']
    assert page['resource'] == 'deploy/langbot/docker.txt'


def test_docs_skill_resources_are_english_only():
    skill = next(item for item in BUILTIN_SKILLS if item.name == 'langbot-docs')
    root = SKILL_ROOT.joinpath(skill.name, 'resources')
    sections = {path.name for path in root.iterdir() if path.is_dir()}
    assert not sections & {'zh', 'ja'}
    index = read_builtin_skill('langbot-docs', 1, 100_000, 'INDEX.md')['content']
    assert 'zh/' not in index
    assert 'ja/' not in index


def test_docs_skill_resource_pagination():
    first = read_builtin_skill('langbot-docs', 1, 10, 'INDEX.md')
    assert first['start_line'] == 1
    assert first['has_more'] is True
    second = read_builtin_skill('langbot-docs', first['next_line'], 10, 'INDEX.md')
    assert second['start_line'] == first['next_line']
    assert second['content'] != first['content']


@pytest.mark.parametrize(
    'resource',
    ['../SKILL.md', '/etc/passwd', 'deploy/../../SKILL.md', 'deploy/langbot/docker.png', '', 'missing.txt'],
)
def test_docs_skill_rejects_unsafe_or_missing_resources(resource):
    with pytest.raises(ValueError):
        read_builtin_skill('langbot-docs', resource=resource)


def test_docs_skill_resources_are_plain_text():
    skill = next(item for item in BUILTIN_SKILLS if item.name == 'langbot-docs')
    root = SKILL_ROOT.joinpath(skill.name, 'resources')
    resources = [path.relative_to(root).as_posix() for path in root.rglob('*') if path.is_file()]
    assert len(resources) == skill.resources
    for resource in resources:
        content = read_builtin_skill('langbot-docs', 1, 100_000, resource)['content']
        assert not re.search(r'!\[|<img\b|<picture\b|<video\b|<iframe\b', content, re.IGNORECASE), resource


def test_skill_read_tool_accepts_a_resource():
    from langbot.pkg.api.http.service.assistant_tools import AssistantSkillRead

    args = AssistantSkillRead.model_validate({'name': 'langbot-docs', 'resource': 'deploy/langbot/docker.txt'})
    assert args.resource == 'deploy/langbot/docker.txt'
    assert AssistantSkillRead.model_validate({'name': 'langbot-docs'}).resource is None
