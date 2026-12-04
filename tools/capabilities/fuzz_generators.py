"""Seeded inputs and fixture payloads for input contract tests."""

from io import BytesIO
import warnings
from zipfile import ZipFile, ZipInfo

from tools.capabilities.api_checks import unique_name


SENTINEL = 'FUZZ_SENTINEL_KEY_778899'


def examples(seed_value):
    from hypothesis import Phase, given, seed, settings, strategies as st

    values = []

    @seed(seed_value)
    @settings(max_examples=6, database=None, deadline=None, phases=(Phase.generate,))
    @given(st.integers(1, 65535), st.binary(min_size=1, max_size=64))
    def collect(number, content):
        values.append((number, content))

    collect()
    return values


def query_examples(seed_value):
    from hypothesis import Phase, given, seed, settings, strategies as st

    values = []

    @seed(seed_value)
    @settings(max_examples=5, database=None, deadline=None, phases=(Phase.generate,))
    @given(st.sampled_from((-1, 0, 1, 17, 1000000)), st.integers(0, 32), st.text(alphabet="AZ中_%'[]().*", max_size=12))
    def collect(limit, offset, search):
        values.append((limit, offset, search))

    collect()
    return values


def package(members):
    buf = BytesIO()
    with ZipFile(buf, 'w') as archive:
        for filename, content in members:
            archive.writestr(ZipInfo(filename), content)
    return buf.getvalue()


def skill_doc(name, text):
    return f'---\nname: {name}\ndescription: Fixture\n---\n{text}\n'.encode()


def invalid_archives(name, sample):
    valid = skill_doc(name, sample.hex())
    yield 'Empty upload', b''
    yield 'Non-ZIP input', sample.replace(b'PK', b'pk')
    yield 'Truncated ZIP', package([('SKILL.md', valid)])[:-22]
    yield 'Missing entry document', package([('notes.txt', sample)])
    yield 'Invalid UTF-8', package([('SKILL.md', b'\xff' + sample)])
    yield 'Broken frontmatter', package([('SKILL.md', b'---\nname: [\n---\n' + sample.hex().encode())])
    yield 'Non-mapping frontmatter', package([('SKILL.md', b'---\n- item\n---\n' + sample.hex().encode())])
    with warnings.catch_warnings():
        warnings.filterwarnings('ignore', message="Duplicate name: 'SKILL.md'", category=UserWarning)
        duplicate = package([('SKILL.md', valid), ('SKILL.md', valid)])
    yield 'Duplicate entry document', duplicate


def multipart(name, content, revision):
    from urllib3.filepost import encode_multipart_formdata

    return encode_multipart_formdata({'file': (name + '.zip', content, 'application/zip'), 'base_revision': revision})


def provider_body(suite):
    return {
        'name': unique_name(),
        'requester': 'openai-chat-completions',
        'base_url': suite.variables['mock_base_url'],
        'api_keys': [SENTINEL],
    }


def bot_body(adapter, pipeline_id, enabled):
    config = {}
    if adapter == 'http_bot':
        config = {'signature_required': True, 'inbound_secret': 'offline-fixture'}
    return {
        'adapter': adapter,
        'adapter_config': config,
        'enable': enabled,
        'event_bindings': [
            {
                'event_pattern': 'message.received',
                'target_type': 'pipeline',
                'target_uuid': pipeline_id,
                'enabled': True,
            }
        ],
    }
