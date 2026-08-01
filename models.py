from __future__ import annotations

from typing import Any, Dict, List, Optional, Literal
from pydantic import BaseModel, Field, model_validator


class SearchFilters(BaseModel):
    court: Optional[str] = None
    court_code: Optional[str] = None
    court_level: Optional[str] = None
    year: Optional[int] = None
    year_from: Optional[int] = None
    year_to: Optional[int] = None
    act: Optional[str] = None
    acts: Optional[List[str]] = None
    section: Optional[str] = None
    sections: Optional[List[str]] = None
    article: Optional[str] = None
    articles: Optional[List[str]] = None
    judge: Optional[str] = None
    judges: Optional[List[str]] = None
    subject: Optional[str] = None
    subjects: Optional[List[str]] = None
    party: Optional[str] = None
    petitioner: Optional[str] = None
    respondent: Optional[str] = None
    citation: Optional[str] = None
    case_uid: Optional[str] = None
    negative_terms: Optional[List[str]] = None

    @model_validator(mode="after")
    def validate_year_range(self):
        if self.year_from and self.year_to and self.year_from > self.year_to:
            raise ValueError("year_from cannot be greater than year_to")
        return self


class SearchRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=2000)
    mode: Literal["normal", "research", "study", "traditional"] = "normal"
    filters: Optional[SearchFilters] = None
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0)
    session_uid: Optional[str] = None
    matter_uid: Optional[str] = None
    include_paragraphs: bool = True
    include_semantic: bool = False


class BooleanSearchRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=2000)
    filters: Optional[SearchFilters] = None
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0)


class ChatRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=2000)
    mode: Literal["normal", "research", "study"] = "normal"
    filters: Optional[SearchFilters] = None
    session_uid: Optional[str] = None
    matter_uid: Optional[str] = None


class APIResponse(BaseModel):
    success: bool = True
    data: Any = None
    message: Optional[str] = None
    errors: Optional[List[str]] = None
    meta: Dict[str, Any] = Field(default_factory=dict)
