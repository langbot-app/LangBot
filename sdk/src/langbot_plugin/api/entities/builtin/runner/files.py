"""Metadata for a file registered in, or transferred to, one run."""

import pydantic


class RunFile(pydantic.BaseModel):
    id: str
    name: str
    type: str
    size: int
    path: str | None = None
    warning: str | None = None
    artifact_id: str | None = None
    mime_type: str | None = None
    digest: str | None = None
    lifecycle: str | None = None
    expires_at: str | None = None
