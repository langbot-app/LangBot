import pytest

import langbot_plugin.api.entities.builtin.platform.message as platform_message


def test_command_text_uses_message_chain_root_without_changing_text_projection():
    chain = platform_message.MessageChain(
        [
            platform_message.Source(id='fixture-message', time=0),
            platform_message.At(target='test-user'),
            platform_message.Plain(text=' /stop '),
        ]
    )

    from langbot.pkg.pipeline.command_text import command_text_from_chain

    assert command_text_from_chain(chain) == '/stop'
    assert command_text_from_chain(None) == ''
    assert command_text_from_chain('fixture text') == 'fixture text'


def test_funcschema_regex_cache_preserves_schema_output():
    from langbot.pkg.utils.funcschema import get_func_schema

    def fixture_tool(values: list, label: str = 'fixture'):
        """Render a fixture.

        Args:
            values(list[int]): Values to render.
            label: Optional label.
        """

    schema = get_func_schema(fixture_tool)

    assert schema['description'] == 'Render a fixture.'
    assert schema['parameters']['required'] == ['values']
    assert schema['parameters']['properties'] == {
        'values': {
            'type': 'array',
            'description': 'Values to render.',
            'items': {'type': 'string'},
        },
        'label': {'type': 'string', 'description': 'Optional label.'},
    }


@pytest.mark.parametrize(
    ('uri', 'template', 'expected'),
    [
        ('https://example.com/items/fixture', 'https://example.com/items/{id}', True),
        ('https://example.com/items/fixture extra', 'https://example.com/items/{id}', False),
        ('https://example.com/items', 'https://example.com/items/{id}', False),
        ('fixture', 'fixture', True),
        ('fixture', '', False),
    ],
)
def test_mcp_uri_template_matching_preserves_boundaries(uri, template, expected):
    from langbot.pkg.provider.tools.loaders.mcp import _uri_matches_template

    assert _uri_matches_template(uri, template) is expected


@pytest.mark.asyncio
async def test_mattermost_mention_matching_preserves_boundaries():
    from langbot.pkg.platform.sources.mattermost import MattermostMessageConverter

    post = {'id': 'fixture-post', 'create_at': 0, 'message': 'hello @TestBot'}
    chain = await MattermostMessageConverter.target2yiri(post, 'TestBot')
    assert [(type(item), getattr(item, 'target', None), getattr(item, 'text', None)) for item in chain] == [
        (platform_message.Source, None, None),
        (platform_message.At, 'TestBot', None),
        (platform_message.Plain, None, 'hello'),
    ]

    boundary_post = {'id': 'fixture-post-2', 'create_at': 0, 'message': '@TestBot-helper'}
    boundary_chain = await MattermostMessageConverter.target2yiri(boundary_post, 'TestBot')
    assert len(boundary_chain) == 2
    assert getattr(boundary_chain[1], 'text', None) == '@TestBot-helper'
