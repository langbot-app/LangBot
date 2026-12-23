from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]


class CreateHook(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    name: Name
    target_type: Literal['person', 'group']
    target_id: Name
    session_id: str | None = None
    secret_enabled: bool = False
    keywords: list[Name] = Field(default_factory=list)


class EditHook(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    name: Name = Field(default='')
    enabled: bool = True
    secret_enabled: bool = False
    keywords: list[Name] = Field(default_factory=list)


class RotateHook(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    reset_secret: bool = False
