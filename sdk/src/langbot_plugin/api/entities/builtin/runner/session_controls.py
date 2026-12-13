"""Optional session management over the existing trusted Runner invocation."""

from typing import Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

SessionSettingKey = Literal["model", "effort", "fast"]
SESSION_SETTING_KEYS: tuple[SessionSettingKey, ...] = get_args(SessionSettingKey)
Operation = Literal[
    "sessions", "current", "resume", "new", "back", "models", SessionSettingKey
]


class SessionControls(BaseModel):
    """Advertise private commands and the binding option mapping bot IDs to owners."""

    model_config = ConfigDict(extra="forbid")
    owners_config: str = Field(min_length=1)
    commands: dict[Operation, dict[str, str]] = Field(min_length=1)


class SessionRequest(BaseModel):
    """The host supplies identity and state separately in RunnerContext."""

    model_config = ConfigDict(extra="forbid")
    operation: Literal["describe"] | Operation
    argument: str = Field(default="", max_length=4096)


class SessionSetting(BaseModel):
    model_config = ConfigDict(extra="forbid")
    current: str | None
    allowed: list[str]
    scope: Literal["session", "account"]
    writable: bool

    @model_validator(mode="after")
    def check_scope(self):
        if self.scope != "session" and self.writable:
            raise ValueError("Account settings are read-only in a session")
        return self


class SessionReply(BaseModel):
    """A single terminal frame. The host commits the patch before delivery."""

    model_config = ConfigDict(extra="forbid")
    text: str = ""
    settings: dict[SessionSettingKey, SessionSetting] = Field(default_factory=dict)
    changes: dict[str, JsonValue] = Field(default_factory=dict)
