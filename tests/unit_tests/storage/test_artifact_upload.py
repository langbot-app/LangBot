import hashlib
import io
import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from langbot.pkg.api.application.artifact_operations import ArtifactCreate
from langbot.pkg.storage.artifacts import ArtifactService, MAX_ARTIFACT_BYTES
from langbot.pkg.storage.artifacts_upload import ARTIFACT_UPLOAD_CHUNK_BYTES, PreparedArtifactUpload
from langbot.pkg.storage.content import ContentStore


def test_preparation_reads_bounded_chunks_and_rewinds():
    class Spool(io.BytesIO):
        def read(self, n=-1):
            assert 0 < n <= ARTIFACT_UPLOAD_CHUNK_BYTES
            return super().read(n)

    data = bytes(ARTIFACT_UPLOAD_CHUNK_BYTES + 1)
    stream = Spool(data)
    prepared = PreparedArtifactUpload.from_stream(stream, len(data))
    assert prepared.stream is stream and stream.tell() == 0
    assert len(prepared) == len(data) and prepared.digest == hashlib.sha256(data).hexdigest()
    assert PreparedArtifactUpload.from_stream(stream, len(data) - 1) is None


def test_only_live_spool_instances_can_enter_artifact_create():
    upload = PreparedArtifactUpload.from_stream(io.BytesIO(b'data'), 4)
    assert ArtifactCreate.model_validate({'filename': 'f', 'content': upload}).content is upload
    wire_input = {'filename': 'f', 'content': {'stream': 'file', 'size': 4, 'digest': upload.digest}}
    with pytest.raises(ValidationError) as error:
        ArtifactCreate.model_validate(wire_input)
    assert [e['loc'] for e in error.value.errors()] == [('content',)]
    with pytest.raises(ValidationError):
        ArtifactCreate.model_validate_json(json.dumps(wire_input))
    assert 'PreparedArtifactUpload' not in json.dumps(ArtifactCreate.model_json_schema())


def test_oversize_content_preserves_validation_field():
    for value in (bytes(MAX_ARTIFACT_BYTES + 1), PreparedArtifactUpload(io.BytesIO(), MAX_ARTIFACT_BYTES + 1, '')):
        with pytest.raises(ValidationError) as error:
            ArtifactCreate.model_validate({'filename': 'f', 'content': value})
        assert [e['loc'] for e in error.value.errors()] == [('content',)]


@pytest.mark.parametrize(('backend', 'dialect'), [('archive', 'sqlite'), ('database', 'postgresql')])
async def test_other_content_backends_keep_byte_uploads(backend, dialect):
    engine = SimpleNamespace(dialect=SimpleNamespace(name=dialect))
    app = SimpleNamespace(
        persistence_mgr=SimpleNamespace(get_db_engine=lambda: engine),
        instance_config=SimpleNamespace(data={'storage': {'content': {'backend': backend}}}),
    )
    app.storage_mgr = SimpleNamespace(content_store=ContentStore(app))
    assert await ArtifactService(app).prepare_upload(io.BytesIO(b'data')) == b'data'
