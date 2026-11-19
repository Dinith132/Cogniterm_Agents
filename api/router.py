#!/usr/bin/env python3
"""
REST API router for Cogniterm (Layer 3).

Endpoints:
  GET    /keys              — list all keys (masked)
  POST   /keys              — add a key
  DELETE /keys/{id}         — delete a key
  PATCH  /keys/{id}         — update label / model / secret / priority / enabled
  PUT    /keys/order        — set failover order from a dragged list
  POST   /keys/{id}/test    — test a key with a live LLM call
  GET    /settings          — get all settings
  PUT    /settings          — update settings

Security:
  - api_key is NEVER returned in any response; only masked_key is.
  - Endpoints accept and return JSON only.
  - CORS is managed by the middleware in server.py (open for local use).
  - TODO before public hosting: add an authentication dependency here.
"""

import logging
from fastapi import APIRouter, HTTPException

from db.database import (
    get_all_keys,
    get_key_by_id,
    insert_key,
    update_key,
    reorder_keys,
    delete_key,
    get_all_settings,
    set_setting,
)
from api.models import (
    KeyCreate, KeyPatch, KeyReorder, KeyResponse, KeyTestResponse,
    SettingsUpdate, SettingsResponse,
    mask_key,
)
from llm.failover import FailoverLLM

logger = logging.getLogger(__name__)
router = APIRouter()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _row_to_response(row) -> KeyResponse:
    return KeyResponse(
        id=row["id"],
        provider=row["provider"],
        label=row["label"],
        masked_key=mask_key(row["api_key"]),
        model=row["model"],
        priority=row["priority"],
        enabled=bool(row["enabled"]),
        fail_count=row["fail_count"],
        last_error=row["last_error"],
        created_at=row["created_at"],
    )


# ---------------------------------------------------------------------------
# API Keys
# ---------------------------------------------------------------------------

@router.get("/keys", response_model=list[KeyResponse])
def list_keys():
    """Return all API keys (masked)."""
    return [_row_to_response(r) for r in get_all_keys()]


@router.post("/keys", response_model=KeyResponse, status_code=201)
def add_key(body: KeyCreate):
    """Add a new API key."""
    new_id = insert_key(
        provider=body.provider,
        label=body.label,
        api_key=body.api_key,
        model=body.model,
        priority=body.priority,
    )
    row = get_key_by_id(new_id)
    if row is None:
        raise HTTPException(status_code=500, detail="Failed to retrieve created key")
    return _row_to_response(row)


@router.put("/keys/order", response_model=list[KeyResponse])
def reorder_key_list(body: KeyReorder):
    """Set priority from top to bottom. Position 1 is tried first."""
    try:
        reorder_keys(body.ids)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return [_row_to_response(r) for r in get_all_keys()]


@router.delete("/keys/{key_id}", status_code=204)
def remove_key(key_id: int):
    """Delete a key by ID."""
    if not delete_key(key_id):
        raise HTTPException(status_code=404, detail="Key not found")


@router.patch("/keys/{key_id}", response_model=KeyResponse)
def patch_key(key_id: int, body: KeyPatch):
    """Update label, model, priority, or enabled on a key."""
    fields: dict = {}
    if body.enabled  is not None: fields["enabled"]  = int(body.enabled)
    if body.priority is not None: fields["priority"] = body.priority
    if body.label    is not None: fields["label"]    = body.label
    if body.model    is not None: fields["model"]    = body.model
    if body.api_key  is not None: fields["api_key"]  = body.api_key

    if not fields:
        raise HTTPException(status_code=422, detail="No fields to update")

    if not update_key(key_id, fields):
        raise HTTPException(status_code=404, detail="Key not found")

    row = get_key_by_id(key_id)
    return _row_to_response(row)  # type: ignore[arg-type]


@router.post("/keys/{key_id}/test", response_model=KeyTestResponse)
async def test_key(key_id: int):
    """Test a key with a live (minimal) LLM call."""
    row = get_key_by_id(key_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Key not found")

    # FailoverLLM.test_key() is async and uses litellm.acompletion.
    # No WebSocket notifications needed for the test endpoint.
    tester = FailoverLLM()
    ok, err = await tester.test_key(key_id)
    return KeyTestResponse(ok=ok, error=err)


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

@router.get("/settings", response_model=SettingsResponse)
def get_settings():
    s = get_all_settings()
    return SettingsResponse(auto_approve=s.get("auto_approve", "true") == "true")


@router.put("/settings", response_model=SettingsResponse)
def put_settings(body: SettingsUpdate):
    set_setting("auto_approve", "true" if body.auto_approve else "false")
    return SettingsResponse(auto_approve=body.auto_approve)
