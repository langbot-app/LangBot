"""Vector retrieval and audited Skill publications through the Workspace HTTP API."""

import asyncio
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import partial
from io import BytesIO
import math
from pathlib import Path
import tempfile
import time
from urllib.parse import urlencode, urlsplit
from zipfile import ZipFile

from tools.regression.evidence import checked
from tools.regression.regression_api_checks import (
    check,
    expected_access,
    owned_resource,
    request,
    unique_name,
    user_headers,
)
from tools.regression.regression_local_cases import api, require
from tools.regression.resource_cleanup import cleanup, journal
from tools.regression.run_ledger import parse_postgresql_reference


def vector_lifecycle(suite, row):
    call = partial(request, suite, row)
    provider = suite.variables['embedding_provider']
    provider_info = call('GET', '/api/v1/provider/providers/' + provider)['provider']
    require(urlsplit(provider_info['base_url']).hostname == '127.0.0.1', 'Expected the local fixture embedding server')
    model_id = suite.variables['embedding_model']
    model = call('GET', '/api/v1/provider/models/embedding/' + model_id)['model']
    require(model['provider_uuid'] == provider, 'Embedding model is not bound to the local provider')
    kb = {
        'name': unique_name(),
        'knowledge_engine_plugin_id': 'langbot-team/LangRAG',
        'creation_settings': {
            'embedding_model_uuid': model_id,
            'index_type': 'chunk',
            'chunk_size': 512,
            'overlap': 50,
        },
        'retrieval_settings': {'search_type': 'vector', 'query_rewrite': 'off', 'rerank': 'off'},
    }
    with owned_resource(
        suite, row, '/api/v1/knowledge/bases', kb, item_key='base', list_key='bases', record_absence=True
    ) as (path, kb_id):
        texts = ['Orchid petals in the greenhouse', 'Basalt forms from volcanic lava']
        files = []
        with tempfile.TemporaryDirectory(dir=suite.output) as directory:
            for index, text in enumerate(texts):
                document = Path(directory) / f'fixture-{index}.txt'
                document.write_text(text, encoding='utf-8')
                suite.call(
                    [
                        'knowledge-base',
                        'ingest',
                        kb_id,
                        '--file',
                        str(document),
                        '--parser-plugin-id',
                        'langbot-team/GeneralParsers',
                        '--wait',
                    ]
                )
                known = {item['uuid'] for item in files}
                added = [item for item in call('GET', path + '/files')['files'] if item['uuid'] not in known]
                require(len(added) == 1, 'Ingestion must add exactly one file')
                files.append(added[0])
        check(
            row,
            'files_indexed',
            len(files) == 2 and all(f['status'] == 'completed' for f in files),
            'Expected two completed documents in the disposable KB',
        )
        target, control = (f['engine_document_id'] for f in files)
        require(target and control and target != control, 'Indexed files must have distinct document identities')

        def retrieve(query=texts[0], **settings):
            return call('POST', path + '/retrieve', {'query': query, 'retrieval_settings': {'top_k': 2, **settings}})[
                'results'
            ]

        def matches(hit, doc_id, text):
            return hit['metadata']['file_id'] == doc_id and any(text in part.get('text', '') for part in hit['content'])

        hits = retrieve()
        check(
            row,
            'vector_ranking',
            len(hits) == 2
            and matches(hits[0], target, texts[0])
            and matches(hits[1], control, texts[1])
            and all(math.isfinite(hit['distance']) for hit in hits)
            and hits[0]['distance'] < hits[1]['distance'],
            'Expected the matching text to have the smaller distance',
        )
        lexical = retrieve('Orchid', search_type='full_text')
        hybrid = retrieve(search_type='hybrid')
        check(
            row,
            'lexical_and_hybrid',
            len(lexical) == 1
            and matches(lexical[0], target, texts[0])
            and len(hybrid) == 2
            and matches(hybrid[0], target, texts[0])
            and matches(hybrid[1], control, texts[1]),
            'Lexical search must exclude the nonmatch and hybrid search must rank the matching document first',
        )
        filtered = retrieve(filters={'file_id': control})
        check(
            row,
            'vector_filter',
            len(filtered) == 1 and matches(filtered[0], control, texts[1]),
            'File metadata filter did not exclude the closer document',
        )
        call('DELETE', path + '/files/' + files[0]['uuid'])
        surviving = retrieve()
        check(
            row,
            'vector_delete',
            len(surviving) == 1
            and matches(surviving[0], control, texts[1])
            and [f['uuid'] for f in call('GET', path + '/files')['files']] == [files[1]['uuid']],
            'Deletion must remove only the targeted document from listings and search',
        )


def pgvector_row_counts(database_url, *, workspace_uuid, knowledge_base_uuid=None):
    """Read tenant-scoped pgvector rows and knowledge-base rows from the business database."""
    import asyncpg

    options = parse_postgresql_reference(database_url)

    async def query():
        connection = await asyncpg.connect(**options, timeout=10)
        try:
            if knowledge_base_uuid is None:
                vectors = await connection.fetchval(
                    'SELECT count(*) FROM langbot_vectors WHERE workspace_uuid = $1', workspace_uuid
                )
                bases = await connection.fetchval(
                    'SELECT count(*) FROM knowledge_bases WHERE workspace_uuid = $1', workspace_uuid
                )
                dimensions = []
            else:
                vectors = await connection.fetchval(
                    'SELECT count(*) FROM langbot_vectors WHERE workspace_uuid = $1 AND knowledge_base_uuid = $2',
                    workspace_uuid,
                    knowledge_base_uuid,
                )
                bases = await connection.fetchval(
                    'SELECT count(*) FROM knowledge_bases WHERE workspace_uuid = $1 AND uuid = $2',
                    workspace_uuid,
                    knowledge_base_uuid,
                )
                dimensions = [
                    row[0]
                    for row in await connection.fetch(
                        'SELECT DISTINCT embedding_dimension FROM langbot_vectors '
                        'WHERE workspace_uuid = $1 AND knowledge_base_uuid = $2',
                        workspace_uuid,
                        knowledge_base_uuid,
                    )
                ]
            return {
                'vectors': int(vectors or 0),
                'knowledge_bases': int(bases or 0),
                'dimensions': sorted(dimensions),
            }
        finally:
            await connection.close()

    return asyncio.run(query())


def pgvector_lifecycle(suite, row):
    """Exercise tenant-scoped pgvector storage through the public knowledge-base APIs."""
    call = partial(request, suite, row)
    provider = suite.variables['embedding_provider']
    provider_info = call('GET', '/api/v1/provider/providers/' + provider)['provider']
    require(urlsplit(provider_info['base_url']).hostname == '127.0.0.1', 'Expected the local fixture embedding server')
    model_id = suite.variables['embedding_model']
    model = call('GET', '/api/v1/provider/models/embedding/' + model_id)['model']
    require(model['provider_uuid'] == provider, 'Embedding model is not bound to the local provider')
    database_url = suite.profile['vars']['core_db_url']
    workspace_uuid = suite.variables['workspace_uuid']
    name = unique_name()
    path = None
    owned = {'kind': 'knowledge-base', 'name': name, 'state': 'creating'}
    row.setdefault('owned_resources', []).append(owned)
    journal(suite, row)

    def counts(knowledge_base_uuid=None):
        return pgvector_row_counts(database_url, workspace_uuid=workspace_uuid, knowledge_base_uuid=knowledge_base_uuid)

    def remove():
        if owned['state'] == 'deleted':
            return
        if 'uuid' not in owned:
            bases = call('GET', '/api/v1/knowledge/bases')['bases']
            matches = [item for item in bases if item.get('name') == name]
            require(len(matches) <= 1, 'Ambiguous owned knowledge base identity')
            if not matches:
                owned['state'] = 'absent'
                return
            owned['uuid'] = matches[0]['uuid']
            journal(suite, row)
        owned_path = '/api/v1/knowledge/bases/' + owned['uuid']
        status, _ = api(suite, 'GET', owned_path)
        if status == 404:
            owned['state'] = 'deleted'
            return
        require(status == 200, 'Cannot read the owned knowledge base before cleanup')
        request(suite, row, 'DELETE', owned_path)
        started = datetime.now(timezone.utc)
        status, payload = api(suite, 'GET', owned_path)
        require(status == 404 and payload.get('code') not in (None, 0), 'Owned knowledge base remains visible')
        expected_access(
            suite, row, 'GET', owned_path, 404, started, 'Verify the disposable pgvector knowledge base was deleted.'
        )
        owned['state'] = 'deleted'
        journal(suite, row)

    try:
        kb = {
            'name': name,
            'knowledge_engine_plugin_id': 'langbot-team/LangRAG',
            'creation_settings': {
                'embedding_model_uuid': model_id,
                'index_type': 'chunk',
                'chunk_size': 512,
                'overlap': 50,
            },
            'retrieval_settings': {'search_type': 'vector', 'query_rewrite': 'off', 'rerank': 'off'},
        }
        kb_id = call('POST', '/api/v1/knowledge/bases', kb)['uuid']
        owned.update(uuid=kb_id, state='created')
        journal(suite, row)
        path = '/api/v1/knowledge/bases/' + kb_id
        readback = call('GET', path)['base']
        check(
            row,
            'pgvector_kb_readback',
            readback.get('uuid') == kb_id
            and readback.get('name') == name
            and readback.get('knowledge_engine_plugin_id') == 'langbot-team/LangRAG'
            and (readback.get('retrieval_settings') or {}).get('search_type') == 'vector',
            'Created knowledge base does not expose the LangRAG vector configuration',
        )

        texts = ['Orchid petals in the greenhouse', 'Basalt forms from volcanic lava']
        files = []
        with tempfile.TemporaryDirectory(dir=suite.output) as directory:
            for index, text in enumerate(texts):
                document = Path(directory) / f'pgvector-{index}.txt'
                document.write_text(text, encoding='utf-8')
                suite.call(
                    [
                        'knowledge-base',
                        'ingest',
                        kb_id,
                        '--file',
                        str(document),
                        '--parser-plugin-id',
                        'langbot-team/GeneralParsers',
                        '--wait',
                    ]
                )
                known = {item['uuid'] for item in files}
                added = [item for item in call('GET', path + '/files')['files'] if item['uuid'] not in known]
                require(len(added) == 1, 'pgvector ingestion must add exactly one file')
                files.extend(added)
        check(
            row,
            'pgvector_files_indexed',
            len(files) == 2 and all(item.get('status') == 'completed' for item in files),
            'Expected two completed documents in the pgvector knowledge base',
        )
        target, control = (item['engine_document_id'] for item in files)
        require(bool(target) and bool(control) and target != control, 'pgvector files need distinct identities')
        dimension = call('GET', path)['base'].get('embedding_dimension')
        check(
            row,
            'pgvector_dimension_bound',
            isinstance(dimension, int) and dimension > 0,
            'Ingestion did not bind the knowledge base embedding dimension',
        )
        persisted = counts(kb_id)
        check(
            row,
            'pgvector_rows_persisted',
            persisted['vectors'] > 0 and persisted['knowledge_bases'] == 1 and persisted['dimensions'] == [dimension],
            'Expected tenant-scoped rows with the bound embedding dimension',
        )

        def retrieve(query=texts[0], **settings):
            return call('POST', path + '/retrieve', {'query': query, 'retrieval_settings': {'top_k': 2, **settings}})[
                'results'
            ]

        def matches(hit, doc_id, text):
            return hit['metadata']['file_id'] == doc_id and any(text in part.get('text', '') for part in hit['content'])

        hits = retrieve()
        check(
            row,
            'pgvector_vector_ranking',
            len(hits) == 2
            and matches(hits[0], target, texts[0])
            and matches(hits[1], control, texts[1])
            and all(math.isfinite(hit['distance']) for hit in hits)
            and hits[0]['distance'] < hits[1]['distance'],
            'Expected pgvector similarity search to rank the matching text first',
        )
        filtered = retrieve(filters={'file_id': control})
        check(
            row,
            'pgvector_filter_exclusion',
            len(filtered) == 1 and matches(filtered[0], control, texts[1]),
            'pgvector metadata filter did not exclude the closer document',
        )
        call('DELETE', path + '/files/' + files[0]['uuid'])
        surviving = retrieve()
        check(
            row,
            'pgvector_document_delete',
            len(surviving) == 1
            and matches(surviving[0], control, texts[1])
            and [item['uuid'] for item in call('GET', path + '/files')['files']] == [files[1]['uuid']],
            'Deleting one document must remove only its pgvector rows and listing',
        )

        request(suite, row, 'DELETE', path)
        started = datetime.now(timezone.utc)
        status, payload = api(suite, 'GET', path)
        check(
            row,
            'pgvector_kb_deleted',
            status == 404 and payload.get('code') not in (None, 0),
            'Deleted pgvector knowledge base is still readable',
        )
        expected_access(
            suite, row, 'GET', path, 404, started, 'Verify the disposable pgvector knowledge base was deleted.'
        )
        owned['state'] = 'deleted'
        journal(suite, row)
        cleared = counts(kb_id)
        check(
            row,
            'pgvector_rows_cleared',
            cleared['vectors'] == 0 and cleared['knowledge_bases'] == 0,
            'Deleting the knowledge base left tenant-scoped rows behind',
        )
        return {'result': 'LANGBOT_PGVECTOR_OK'}
    finally:
        cleanup(suite, row, 'cleanup_pgvector_knowledge_base', remove)


@contextmanager
def mutation_tracing(suite, row, call):
    path = '/api/v1/settings/governance'

    def read():
        config = call('GET', path)
        return {'level': config['configured_level'], 'dedupe_window_seconds': config['dedupe_window_seconds']}

    original = read()
    # Consecutive PUTs to the same Skill share a dedupe key, even when their content differs.
    capture = {'level': max(1, original['level']), 'dedupe_window_seconds': 0}
    if original == capture:
        yield
        return

    def restore():
        call('PUT', path, original)
        require(read() == original, 'Tracing policy was not restored')

    try:
        call('PUT', path, capture)
        require(read() == capture, 'Mutation tracing was not enabled with one record per write')
        yield
    finally:
        cleanup(suite, row, 'tracing_restored', restore)


def verify_trace_pages(suite, row, call, headers, name, descriptions):
    catalog = '/api/v1/operations'
    operation = 'monitoring.operation_logs'
    status, listing = api(suite, 'GET', catalog + '?domain=monitoring&q=operation_logs', headers=headers)
    require(status == 200 and operation in [item['id'] for item in listing['operations']], 'Log operation not listed')
    status, detail = api(suite, 'GET', catalog + '/' + operation, headers=headers)
    check(
        row,
        'trace_operation',
        status == 200 and detail['id'] == operation and detail['permission'] == 'audit.view',
        'Unexpected audit operation detail',
    )

    def page(offset, search=name):
        return call(
            'POST',
            catalog + '/settings.operation_logs.list',
            {'action': 'skill_update', 'resource_type': 'skill', 'search': search, 'limit': 1, 'offset': offset},
        )

    # Persistence is asynchronous. Wait for our second update, not just a nonempty page.
    deadline = time.monotonic() + suite.timeout(15)
    while True:
        latest = page(0)
        if latest['records'] and any(
            change['field'] == 'display_name' and change['after'] == descriptions[2]
            for change in latest['records'][0]['changes']
        ):
            break
        if time.monotonic() >= deadline:
            raise TimeoutError('Latest Skill update did not appear in the filtered trace')
        time.sleep(0.2)
    absent = page(0, name + '-absent')
    check(
        row,
        'trace_filter',
        absent['total'] == 0 and absent['records'] == [],
        'Nonmatching audit filter returned records',
    )
    previous = page(1)
    first, second = latest['records'][0], previous['records'][0]
    check(
        row,
        'trace_pages',
        latest['total'] == previous['total'] >= 2
        and latest['offset'] == 0
        and previous['offset'] == 1
        and len(latest['records']) == len(previous['records']) == 1
        and first['id'] > second['id'],
        'Filtered audit pages must return distinct updates, newest first',
    )
    for record, before, after in (
        (first, descriptions[1], descriptions[2]),
        (second, descriptions[0], descriptions[1]),
    ):
        require(
            record['resource_id'] == name
            and record['workspace_uuid'] == suite.variables['workspace_uuid']
            and record['resource_type'] == 'skill'
            and record['http_method'] == 'PUT'
            and record['action'] == 'skill_update'
            and record['status_code'] == 200
            and record['outcome'] == 'ok'
            and record['integrity_ok']
            and record['chain_ok']
            and {'field': 'display_name', 'before': before, 'after': after} in record['changes'],
            'Trace must identify the exact successful Skill update and its field transition',
        )


def audited_skill_publication(suite, row):
    from tools.regression.regression_resource_cases import raw_request
    from tools.regression.regression_storage_cases import rejected_request

    headers = user_headers(suite)
    call = partial(request, suite, row, headers=headers)
    name = unique_name()
    path = '/api/v1/skills/' + name
    titles = ['First publication', 'Second publication', 'Third publication']
    instructions = ['Read the first revision.', 'Read the second revision.', 'Read the third revision.']

    def listed():
        return [item for item in call('GET', '/api/v1/skills')['skills'] if item['name'] == name]

    def remove():
        if listed():
            call('DELETE', path)
        require(not listed(), 'Deleted Skill remains in the catalog')

    with mutation_tracing(suite, row, call):
        require(not listed(), 'Generated Skill name already exists')
        try:
            created = call(
                'POST',
                '/api/v1/skills',
                {'name': name, 'description': name, 'display_name': titles[0], 'instructions': instructions[0]},
            )['skill']
            revision = created['revision']
            check(
                row,
                'skill_listed',
                [item['revision'] for item in listed()] == [revision],
                'Created Skill revision is missing from the catalog',
            )
            for title, content in zip(titles[1:], instructions[1:]):
                updated = call(
                    'PUT', path, {'display_name': title, 'instructions': content, 'base_revision': revision}
                )['skill']
                readback = call('GET', path)['skill']
                require(
                    updated['revision'] != revision
                    and readback == updated
                    and updated['display_name'] == title
                    and updated['instructions'] == content,
                    'Skill revision, metadata or instructions did not change',
                )
                revision = updated['revision']
            checked(row, 'trace_changes', lambda: verify_trace_pages(suite, row, call, headers, name, titles))
            rejected_request(
                suite,
                row,
                'PUT',
                path,
                {'base_revision': created['revision'], 'instructions': 'Stale edit.'},
                expected=409,
                headers=headers,
            )
            check(
                row,
                'stale_revision_rejected',
                call('GET', path)['skill'] == updated,
                'Stale update changed the current revision',
            )
            status, response_headers, package = raw_request(
                suite, 'GET', path + '/package?' + urlencode({'revision': created['revision']}), headers=headers
            )
            require(status == 200, 'Pinned Skill download failed')
            with ZipFile(BytesIO(package)) as archive:
                published = archive.read('SKILL.md').decode()
            check(
                row,
                'skill_pinned_package',
                response_headers.get('x-langbot-skill-revision') == created['revision']
                and instructions[0] in published
                and instructions[-1] not in published,
                'Downloading the original revision returned the wrong publication',
            )
        finally:
            cleanup(suite, row, 'skill_removed', remove)
        rejected_request(suite, row, 'GET', path, expected=404, headers=headers)


CASES = {'vector_lifecycle': vector_lifecycle, 'audited_skill_publication': audited_skill_publication}
