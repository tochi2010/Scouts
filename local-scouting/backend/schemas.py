from typing import Any, Literal
from pydantic import BaseModel, Field

class EventCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    event_code: str | None = None
    season: str = "2026-2027"

class MatchCreate(BaseModel):
    recording_id: int | None = None
    event_id: int | None = None
    match_number: str
    level: str = "qm"
    start_seconds: float | None = None
    end_seconds: float | None = None
    red_1: int | None = None
    red_2: int | None = None
    blue_1: int | None = None
    blue_2: int | None = None
    confidence: float = Field(default=1, ge=0, le=1)

class ObservationCreate(BaseModel):
    team_number: int | None = None
    alliance: Literal["red", "blue"] | None = None
    position: Literal["RED_1", "RED_2", "BLUE_1", "BLUE_2"] | None = None
    action_type: str = Field(min_length=1)
    value: Any = None
    phase: str | None = None
    timestamp_start: float | None = None
    timestamp_end: float | None = None
    confidence: float = Field(default=0, ge=0, le=1)
    evidence_reference: str | None = None
    model_id: str = "local-rules"
    status: Literal["confirmed", "estimated", "unknown", "needs_review"] = "needs_review"

class ReviewResolve(BaseModel):
    decision: Literal["approved", "corrected", "discarded"]
    corrected_value: Any = None
    notes: str | None = None
