#!/usr/bin/env python3
"""
Multi-provider LLM failover engine.

Design (per correction A & B):
- generate_sync() uses litellm.completion (sync) — safe to call from
  asyncio.to_thread() worker threads; no asyncio.run() / new event loop.
- WebSocket status messages are sent via asyncio.run_coroutine_threadsafe()
  using the main event loop captured in websocket_endpoint.
- num_retries=0: retries are ours, not litellm's.
- api_key passed per call, never via environment variables.
- 30-second timeout per call.

Failover behaviour (correction B):
- Last working key is remembered per FailoverLLM instance (one per WS connection).
- Failed keys get a 60-second in-memory cooldown; skipped while other keys exist.
- If ALL keys are in cooldown, try all anyway in priority order.
- FAILOVER_NOTICE only when the active key actually changes.
- ACTIVE_PROVIDER only when the active key/provider changes (and once on first success).
- Successful call resets fail_count in DB.
- Keys re-read from DB on every call → settings changes take effect mid-session.

Extending to Ollama (future):
- Add an entry to PROVIDER_PREFIX_MAP: e.g. "ollama" -> "ollama/"
- litellm supports Ollama natively via "ollama/<model>" strings.
- No other changes needed in this file.
"""

import asyncio
import logging
import time
import threading
from typing import Callable, Awaitable, Any

import litellm

from db.database import (
    get_enabled_keys,
    record_key_failure,
    reset_key_failures,
    get_key_by_id,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# litellm global config
# ---------------------------------------------------------------------------
litellm.num_retries = 0
litellm.drop_params = True          # ignore unsupported params per provider
litellm.set_verbose = False

# ---------------------------------------------------------------------------
# Provider → litellm model-string prefix mapping
# ---------------------------------------------------------------------------
# Format: litellm expects "<prefix><model_name>".
# Empty-string prefix means the model name is used as-is (OpenAI default).
#
# To add Ollama support later: "ollama": "ollama/"
# llama.cpp's OpenAI server is reached with the openai/ prefix plus api_base.
PROVIDER_PREFIX_MAP: dict[str, str] = {
    "gemini":      "gemini/",
    "openai":      "",           # e.g. "gpt-4o" is used bare
    "anthropic":   "anthropic/",
    "grok":        "xai/",
    "openrouter":  "openrouter/",
    "llamacpp":    "openai/",    # llama-server OpenAI-compatible endpoint
    # TODO: "ollama": "ollama/",   -- add OllamaProvider support here
}

# llama-server default: llama-server -m model.gguf --alias <model> --port 8080
LLAMACPP_API_BASE = "http://127.0.0.1:8080/v1"

_COOLDOWN_SECONDS = 60
_TIMEOUT_SECONDS  = 30
_LOCAL_TIMEOUT_SECONDS = 180


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

class AllKeysFailedError(Exception):
    """Raised when every enabled key has been tried and all failed."""

    def __init__(self, errors: dict[int, str]):
        """
        Args:
            errors: mapping of key_id → error message.
        """
        self.errors = errors
        lines = "\n".join(f"  key {k}: {v}" for k, v in errors.items())
        super().__init__(f"All LLM keys failed:\n{lines}")


# ---------------------------------------------------------------------------
# Notify callback type
# ---------------------------------------------------------------------------
# A callable that accepts a dict (the WebSocket message payload) and returns
# an awaitable.  Typically: lambda msg: ws.send_text(json.dumps(msg))
# running via asyncio.run_coroutine_threadsafe.
NotifyFn = Callable[[dict], Awaitable[None]]


# ---------------------------------------------------------------------------
# FailoverLLM
# ---------------------------------------------------------------------------

class FailoverLLM:
    """
    Stateful per-WebSocket-connection failover manager.

    One instance is created per WebSocket connection in websocket_endpoint.
    State (last_key_id, cooldowns) lives in the instance; not shared between
    connections.
    """

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop | None = None,
        notify: NotifyFn | None = None,
    ) -> None:
        """
        Args:
            loop:   The main asyncio event loop (from websocket_endpoint).
                    Used to schedule WebSocket sends from worker threads.
            notify: Async callable(msg: dict) that sends a JSON message over
                    the WebSocket.  Called via run_coroutine_threadsafe.
        """
        self._loop = loop
        self._notify = notify

        # Key-id of the last successfully used key (None on first call).
        self._last_key_id: int | None = None
        # key_id → timestamp when the cooldown expires.
        self._cooldowns: dict[int, float] = {}
        # key_id of the key currently considered "active" (for ACTIVE_PROVIDER).
        self._active_key_id: int | None = None

        self._lock = threading.Lock()   # protect _last_key_id/_cooldowns/_active_key_id

    # -----------------------------------------------------------------------
    # Internal helpers
    # -----------------------------------------------------------------------

    def _notify_sync(self, msg: dict) -> None:
        """Send *msg* to the WebSocket from a worker thread (fire-and-forget)."""
        if self._notify is None or self._loop is None:
            return
        try:
            asyncio.run_coroutine_threadsafe(self._notify(msg), self._loop)
        except Exception as exc:
            logger.warning("Failed to send WS notice: %s", exc)

    def _litellm_model(self, provider: str, model: str) -> str:
        prefix = PROVIDER_PREFIX_MAP.get(provider, "")
        return f"{prefix}{model}"

    def _provider_call_kwargs(self, provider: str) -> dict[str, Any]:
        """Extra litellm args. llama.cpp needs a local base URL and a longer timeout."""
        if provider == "llamacpp":
            return {
                "api_base": LLAMACPP_API_BASE,
                "timeout": _LOCAL_TIMEOUT_SECONDS,
            }
        return {"timeout": _TIMEOUT_SECONDS}

    def _is_in_cooldown(self, key_id: int) -> bool:
        exp = self._cooldowns.get(key_id)
        if exp is None:
            return False
        if time.monotonic() < exp:
            return True
        # Expired — remove it.
        del self._cooldowns[key_id]
        return False

    def _set_cooldown(self, key_id: int) -> None:
        self._cooldowns[key_id] = time.monotonic() + _COOLDOWN_SECONDS

    def _build_ordered_candidates(self, rows: list) -> list:
        """
        Return rows in call order:
        1. Last working key first (if still enabled & not in cooldown).
        2. All others in priority order, skipping cooldown keys if alternatives exist.
        3. If every key is in cooldown → try all in priority order anyway.
        """
        with self._lock:
            last_id = self._last_key_id

        # Separate last-working from the rest.
        last_row = None
        rest = []
        for row in rows:
            if row["id"] == last_id:
                last_row = row
            else:
                rest.append(row)

        # Build preferred order.
        ordered = []
        if last_row is not None and not self._is_in_cooldown(last_row["id"]):
            ordered.append(last_row)
        for row in rest:
            if not self._is_in_cooldown(row["id"]):
                ordered.append(row)

        # If everything is in cooldown, try all in priority order.
        if not ordered:
            logger.warning("All keys in cooldown; trying all anyway.")
            ordered = list(rows)   # already sorted by priority ASC from DB

        return ordered

    # -----------------------------------------------------------------------
    # Public: sync generate (called from asyncio.to_thread workers)
    # -----------------------------------------------------------------------

    def generate_sync(self, prompt: str) -> str:
        """
        Call the LLM with failover.  Sync — safe to call from worker threads.

        Returns the stripped text response.
        Raises AllKeysFailedError if every key fails.
        """
        rows = get_enabled_keys()   # re-read from DB every call
        if not rows:
            raise AllKeysFailedError({})

        candidates = self._build_ordered_candidates(rows)
        errors: dict[int, str] = {}

        for row in candidates:
            key_id   = row["id"]
            provider = row["provider"]
            model    = row["model"]
            api_key  = row["api_key"]
            label    = row["label"]
            lm_model = self._litellm_model(provider, model)

            try:
                logger.info("Trying key %d (%s / %s)", key_id, provider, model)
                response = litellm.completion(
                    model=lm_model,
                    messages=[{"role": "user", "content": prompt}],
                    api_key=api_key,
                    num_retries=0,
                    **self._provider_call_kwargs(provider),
                )
                text: str = response.choices[0].message.content or ""

                # --- Success ---
                reset_key_failures(key_id)
                with self._lock:
                    prev_key_id = self._active_key_id
                    self._last_key_id = key_id
                    self._active_key_id = key_id
                # Clear any cooldown on success.
                self._cooldowns.pop(key_id, None)

                if prev_key_id != key_id:
                    self._notify_sync({
                        "type": "ACTIVE_PROVIDER",
                        "data": {
                            "provider": provider,
                            "model": model,
                            "label": label,
                        },
                    })

                return text

            except Exception as exc:
                err_msg = _classify_error(exc)
                logger.warning("Key %d (%s) failed: %s", key_id, provider, err_msg)
                errors[key_id] = err_msg
                record_key_failure(key_id, err_msg)
                self._set_cooldown(key_id)

                # Find next non-failed candidate for the FAILOVER_NOTICE.
                next_row = _next_candidate(candidates, key_id, self._cooldowns)
                if next_row:
                    self._notify_sync({
                        "type": "FAILOVER_NOTICE",
                        "data": {
                            "failed_key_label": label,
                            "failed_provider":  provider,
                            "next_key_label":   next_row["label"],
                            "next_provider":    next_row["provider"],
                            "reason":           err_msg,
                        },
                    })

        raise AllKeysFailedError(errors)

    # -----------------------------------------------------------------------
    # Public: async test_key (called from REST endpoint thread pool)
    # -----------------------------------------------------------------------

    async def test_key(self, key_id: int) -> tuple[bool, str]:
        """
        Test a specific key by making a minimal LLM call.
        Returns (ok: bool, error_message: str).
        On success, resets fail_count in the DB.
        """
        row = get_key_by_id(key_id)
        if row is None:
            return False, "Key not found"

        lm_model = self._litellm_model(row["provider"], row["model"])
        try:
            await litellm.acompletion(
                model=lm_model,
                messages=[{"role": "user", "content": "Say OK"}],
                api_key=row["api_key"],
                num_retries=0,
                max_tokens=5,
                **self._provider_call_kwargs(row["provider"]),
            )
            reset_key_failures(key_id)
            return True, ""
        except Exception as exc:
            err_msg = _classify_error(exc)
            record_key_failure(key_id, err_msg)
            return False, err_msg


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _classify_error(exc: Exception) -> str:
    """Return a concise, loggable error string.  Never includes the full API key."""
    name = type(exc).__name__
    msg  = str(exc)
    # litellm wraps provider errors; trim at 300 chars to avoid log bloat.
    if len(msg) > 300:
        msg = msg[:297] + "..."
    return f"{name}: {msg}"


def _next_candidate(
    candidates: list,
    failed_id: int,
    cooldowns: dict[int, float],
) -> Any | None:
    """Return the next candidate after *failed_id* that isn't in cooldown, or None."""
    found = False
    now = time.monotonic()
    for row in candidates:
        if row["id"] == failed_id:
            found = True
            continue
        if found:
            exp = cooldowns.get(row["id"])
            if exp is None or now >= exp:
                return row
    return None
