"""Malformed-file handling at the Core boundary and the real LangRAG parser."""

import asyncio
from pathlib import Path
import socket
import subprocess
import sys
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import zipfile

from hypothesis import given, strategies as st
from tests.utils.hypothesis_profiles import scaled_settings
import pytest

from langbot.pkg.rag.knowledge.kbmgr import RuntimeKnowledgeBase
from tests.unit_tests.rag.test_rag_storage_hardening import CONTEXT


EDGE_FILES = [
    ('empty.pdf', b''),
    ('truncated.pdf', b'%PDF-1.7\n1 0 obj\n<< /Type /Catalog'),
    ('corrupt.pdf', b'%PDF-1.7\n\xff\x00%%EOF'),
    ('empty.txt', b''),
    ('bom.txt', b'\xef\xbb\xbfhello'),
    ('utf16.txt', 'hello 世界'.encode('utf-16')),
    ('gbk.txt', '中文测试文档'.encode('gbk')),
    ('shiftjis.csv', '列,値\n日本語,文書'.encode('shift_jis')),
    ('mixed.md', b'# hello\n' + '中文'.encode('gbk') + b'\n\xed\xa0\x80'),
    ('nul.txt', b'first\x00second'),
    ('surrogate.txt', b'\xed\xa0\x80'),
    ('nested.html', b'<div>' * 2000 + b'hello'),
    ('unclosed.html', b'<html><body><p>hello &broken; <'),
    ('long.md', b'x' * 65537),
    ('broken.epub', b'PK\x03\x04\x00'),
    ('empty.epub', b'PK\x05\x06' + b'\x00' * 18),
]


def make_runtime():
    runtime = object.__new__(RuntimeKnowledgeBase)
    runtime.execution_context = CONTEXT
    runtime.knowledge_base_entity = SimpleNamespace(
        uuid='kb-a',
        workspace_uuid=CONTEXT.workspace_uuid,
        knowledge_engine_plugin_id='author/engine',
        collection_id='collection-a',
        creation_settings={},
    )
    runtime.ap = SimpleNamespace(
        logger=Mock(),
        storage_mgr=SimpleNamespace(
            require_scoped_object_key=Mock(),
            size_scoped_object_key=AsyncMock(),
            load_scoped_object_key=AsyncMock(),
            delete_scoped_object_key=AsyncMock(),
            save_scoped=AsyncMock(),
        ),
        plugin_connector=SimpleNamespace(call_parser=AsyncMock(), call_rag_ingest=AsyncMock()),
    )
    runtime._ingestion_tasks = {}
    runtime.ingestion_admission_lock = asyncio.Lock()
    runtime._assert_execution_context = AsyncMock()
    runtime._require_plugin_runtime_context = AsyncMock()
    runtime._set_file_status = AsyncMock(return_value=True)
    return runtime


async def ingest(runtime, filename, data, *, reject=False):
    file = SimpleNamespace(uuid=filename, file_name=filename, extension=filename.rsplit('.', 1)[-1], artifact_id=None)
    runtime.ap.storage_mgr.load_scoped_object_key.return_value = data
    runtime.ap.plugin_connector.call_parser.side_effect = ValueError('malformed document') if reject else None
    runtime.ap.plugin_connector.call_parser.return_value = {'text': filename}
    runtime.ap.plugin_connector.call_rag_ingest.return_value = {'document_id': filename, 'status': 'completed'}
    await asyncio.wait_for(
        runtime._store_file_task(CONTEXT, file, Mock(), parser_plugin_id='author/parser', file_size=len(data)),
        timeout=1,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize('filename,data', EDGE_FILES, ids=[name for name, _ in EDGE_FILES])
async def test_edge_files_reach_parser_without_core_decoding(filename, data):
    runtime = make_runtime()
    await ingest(runtime, filename, data)
    parser = runtime.ap.plugin_connector.call_parser
    assert parser.await_args.args[2] == data
    assert parser.await_args.args[1]['filename'] == filename
    context = runtime.ap.plugin_connector.call_rag_ingest.await_args.args[1]
    assert context['parsed_content'] == {'text': filename}
    assert context['file_object']['metadata']['file_size'] == len(data)
    assert runtime._ingestion_tasks == {}
    runtime.ap.storage_mgr.save_scoped.assert_not_awaited()


@scaled_settings(max_examples=30, deadline=None, derandomize=True)
@given(data=st.binary(max_size=4096), extension=st.sampled_from(['txt', 'csv', 'md', 'html', 'pdf', 'epub']))
@pytest.mark.asyncio
async def test_binary_files_do_not_contaminate_next_document(data, extension):
    runtime = make_runtime()
    await ingest(runtime, f'first.{extension}', data)
    await ingest(runtime, 'second.txt', b'clean-second-document')
    calls = runtime.ap.plugin_connector.call_parser.await_args_list
    assert [call.args[2] for call in calls] == [data, b'clean-second-document']
    ingestions = runtime.ap.plugin_connector.call_rag_ingest.await_args_list
    assert [call.args[1]['parsed_content'] for call in ingestions] == [
        {'text': f'first.{extension}'},
        {'text': 'second.txt'},
    ]
    assert runtime._ingestion_tasks == {}


@pytest.mark.asyncio
@pytest.mark.parametrize('filename,data', EDGE_FILES, ids=[name for name, _ in EDGE_FILES])
async def test_parser_error_propagates_without_dispatching_engine_or_losing_recovery_bytes(filename, data):
    runtime = make_runtime()
    with pytest.raises(ValueError, match='^malformed document$'):
        await ingest(runtime, filename, data, reject=True)
    runtime.ap.plugin_connector.call_rag_ingest.assert_not_awaited()
    # An RPC exception leaves the remote outcome unknown, matching interrupted-ingestion policy.
    assert runtime._set_file_status.await_args.args[2] == 'interrupted'
    runtime.ap.storage_mgr.delete_scoped_object_key.assert_not_awaited()
    assert runtime._ingestion_tasks == {}


@scaled_settings(max_examples=25, deadline=None, derandomize=True)
@given(data=st.binary(max_size=2048))
@pytest.mark.asyncio
async def test_nonzip_bytes_raise_badzip_and_release_upload(data):
    runtime = make_runtime()
    # Prefix keeps generated bytes outside the ZIP grammar, even if they contain PK.
    runtime.ap.storage_mgr.load_scoped_object_key.return_value = b'not-a-zip:' + data.replace(b'PK', b'XX')
    with pytest.raises(zipfile.BadZipFile):
        await asyncio.wait_for(runtime._store_zip_file(CONTEXT, 'upload.zip'), timeout=1)
    runtime.ap.storage_mgr.delete_scoped_object_key.assert_awaited_once_with(
        CONTEXT,
        'upload.zip',
        expected_owner_type='upload_document',
    )
    runtime.ap.storage_mgr.save_scoped.assert_not_awaited()


@pytest.mark.asyncio
async def test_zip_edge_documents_preserve_distinct_bytes():
    # asyncio.to_thread needs the event loop's socket wakeup in this sandbox.
    try:
        with socket.socket():
            pass
    except PermissionError:
        pytest.skip('Sandbox forbids sockets needed for asyncio thread wakeup; ZIP offload unverified')
    runtime = make_runtime()
    buffer = BytesIO()
    entries = [('a.txt', b'\xff\x00'), ('b.md', b'\xef\xbb\xbf# B'), ('c.html', b'<div>' * 50)]
    with zipfile.ZipFile(buffer, 'w') as archive:
        for filename, data in entries:
            archive.writestr(filename, data)
    runtime.ap.storage_mgr.load_scoped_object_key.return_value = buffer.getvalue()
    runtime.ap.storage_mgr.save_scoped.side_effect = ['key-a', 'key-b', 'key-c']
    runtime.store_file = AsyncMock(side_effect=[11, 12, 13])
    assert await asyncio.wait_for(runtime._store_zip_file(CONTEXT, 'upload.zip'), timeout=1) == 11
    assert [call.kwargs['value'] for call in runtime.ap.storage_mgr.save_scoped.await_args_list] == [
        data for _, data in entries
    ]
    assert [call.args[1] for call in runtime.store_file.await_args_list] == ['key-a', 'key-b', 'key-c']
    runtime.ap.storage_mgr.delete_scoped_object_key.assert_awaited_once()


def test_real_document_parser_and_chunker_acceptance_requires_plugin_sources():
    # Isolate the plugin's top-level components package from other installed plugins.
    plugin = Path(__file__).resolve().parents[3] / 'plugins' / 'KnowledgeEngine' / 'LangRAG'
    subprocess.run(
        [
            sys.executable,
            '-c',
            """
import asyncio
from components.knowledge_engine.parser import FileParser
from components.knowledge_engine.chunker import chunk_text

async def check():
    parser = FileParser()
    inputs = ['北京Alpha' * 60, '東京Beta' * 50]
    texts = await asyncio.gather(*(parser.parse(s.encode('utf-16'), 'same.txt') for s in inputs))
    assert texts == inputs
    for text in texts:
        parts = chunk_text(text, chunk_size=48, chunk_overlap=0)
        assert len(parts) > 1 and all(0 < len(p) <= 48 for p in parts)
        assert ''.join(parts) == text

asyncio.run(check())
""",
        ],
        cwd=plugin,
        timeout=30,
        check=True,
    )
