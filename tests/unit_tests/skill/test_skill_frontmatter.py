import pytest

from langbot.pkg.skill.utils import parse_frontmatter


def test_frontmatter_with_utf8_bom():
    content = '\ufeff---\r\nname: demo\r\n---\r\nBody'
    assert parse_frontmatter(content) == ({'name': 'demo'}, 'Body')


@pytest.mark.parametrize('newline', ['\n', '\r\n'])
def test_parse_frontmatter_preserves_delimiters_inside_yaml_values(newline):
    content = newline.join(
        [
            '---',
            'name: sample-skill',
            'description: "Use --- carefully"',
            'notes: |-',
            '  Before',
            '  ---',
            '  After',
            '---',
            '# Instructions',
            '---',
        ]
    )

    metadata, instructions = parse_frontmatter(content)

    assert metadata == {
        'name': 'sample-skill',
        'description': 'Use --- carefully',
        'notes': 'Before\n---\nAfter',
    }
    assert instructions == f'# Instructions{newline}---'


@pytest.mark.parametrize('content', ['---not-a-marker\nname: skill\n---', '---\nname: skill---\n'])
def test_parse_frontmatter_without_a_complete_delimiter_pair(content):
    assert parse_frontmatter(content) == ({}, content)
