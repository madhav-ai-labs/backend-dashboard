from __future__ import annotations

from typing import Any, Optional
from pydantic import BaseModel, Field


class WorkspaceCreatePayload(BaseModel):
    title: str = Field(..., min_length=1, max_length=300)
    description: Optional[str] = None
    court_name: Optional[str] = None
    case_number: Optional[str] = None
    client_name: Optional[str] = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class WorkspacePatchPayload(BaseModel):
    metadata: dict[str, Any] = Field(default_factory=dict)


class WorkspaceSectionItemPayload(BaseModel):
    item: dict[str, Any] = Field(default_factory=dict)
