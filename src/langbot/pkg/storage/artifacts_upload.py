"""A request-owned Artifact spool measured before the SQLite write transaction."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import BinaryIO

from ..persistence.sqlite_artifact_blob import ARTIFACT_UPLOAD_CHUNK_BYTES


@dataclass(frozen=True, slots=True)
class PreparedArtifactUpload:
    stream: BinaryIO
    size: int
    digest: str

    def __len__(self) -> int:
        return self.size

    @classmethod
    def from_stream(cls, stream: BinaryIO, limit: int) -> PreparedArtifactUpload | None:
        """Return a rewound upload, or None if the file exceeds the byte limit."""
        stream.seek(0)
        size = 0
        digest = hashlib.sha256()
        while block := stream.read(min(ARTIFACT_UPLOAD_CHUNK_BYTES, limit + 1 - size)):
            size += len(block)
            if size > limit:
                return None
            digest.update(block)
        stream.seek(0)
        return cls(stream, size, digest.hexdigest())
