#!/usr/bin/env python3
"""
Pydantic request / response models for the REST API.

Security note: KeyResponse.masked_key is derived from api_key on the
server side.  The raw api_key field is NEVER included in any response body.
"""

from __future__ import annotations
from typing import Optional, Literal
from pydantic import BaseModel, field_validator


# ---------------------------------------------------------------------------
# Key masking helper
# ---------------------------------------------------------------------------

def mask_key(key: str) -> str:
    """Return a masked version of an API key.  e.g. 'AIza...x7Qa'."""
    if len(key) <= 7:
        return "***"
    return key[:3] + "..." + key[-4:]


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------

ProviderName = Literal["gemini", "openai", "anthropic", "grok", "openrouter", "llamacpp"]


class KeyCreate(BaseModel):
    provider: ProviderName
    label:    str
    api_key:  str
    model:    str
    priority: int = 10

    @field_validator("label", "api_key", "model")
    @classmethod
    def not_empty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("Field must not be blank")
        return v.strip()

    @field_validator("priority")
    @classmethod
    def priority_range(cls, v: int) -> int:
        if not (1 <= v <= 999):
            raise ValueError("Priority must be between 1 and 999")
        return v


class KeyPatch(BaseModel):
    enabled:  Optional[bool] = None
    priority: Optional[int]  = None
    label:    Optional[str]  = None
    model:    Optional[str]  = None
    api_key:  Optional[str]  = None

    @field_validator("priority")
    @classmethod
    def priority_range(cls, v: Optional[int]) -> Optional[int]:
        if v is not None and not (1 <= v <= 999):
            raise ValueError("Priority must be between 1 and 999")
        return v

    @field_validator("label", "model", "api_key")
    @classmethod
    def not_blank(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        if not v.strip():
            raise ValueError("Field must not be blank")
        return v.strip()


class KeyReorder(BaseModel):
    ids: list[int]

    @field_validator("ids")
    @classmethod
    def unique_ids(cls, v: list[int]) -> list[int]:
        if not v:
            raise ValueError("ids must not be empty")
        if len(v) != len(set(v)):
            raise ValueError("ids must be unique")
        return v


class SettingsUpdate(BaseModel):
    auto_approve: bool


# ---------------------------------------------------------------------------
# Response models
# ---------------------------------------------------------------------------

class KeyResponse(BaseModel):
    id:         int
    provider:   str
    label:      str
    masked_key: str        # never the raw api_key
    model:      str
    priority:   int
    enabled:    bool
    fail_count: int
    last_error: Optional[str]
    created_at: str


class KeyTestResponse(BaseModel):
    ok:    bool
    error: str = ""


class SettingsResponse(BaseModel):
    auto_approve: bool
