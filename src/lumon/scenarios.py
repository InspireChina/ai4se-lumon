"""The execution scenarios shared by model selection and usage reporting."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

Feature = Literal["agent", "auto-scan", "auto-test", "auto-delivery", "workflow"]
# Effort names are provider-owned tokens. New catalog values need no schema migration.
AGENT_REASONING_EFFORT_PATTERN = r"^[a-z][a-z0-9_-]{0,31}$"


class ScenarioOverride(BaseModel):
    """Omitted fields follow the shared setting at the start of each run."""

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    model: str | None = Field(default=None, pattern=r"^\S+$", max_length=256)
    reasoning_effort: str | None = Field(default=None, pattern=AGENT_REASONING_EFFORT_PATTERN)

    @model_validator(mode="after")
    def require_selection(self) -> Self:
        if self.model is None and self.reasoning_effort is None:
            raise ValueError("Select a model or reasoning effort, or remove the override.")
        return self


ScenarioOverrides = Mapping[Feature, ScenarioOverride]
