#!/usr/bin/env python3
"""
LLMManager — thin wrapper around FailoverLLM.

Every agent calls llm_manager.generate_text(prompt) exactly as before.
Internally, generate_text() calls FailoverLLM.generate_sync(), which is
safe to call from asyncio.to_thread() worker threads (no asyncio.run()).

generate_embedding() is kept for API compatibility but is not used by the
failover path; it still requires GOOGLE_API_KEY in the environment if called.
"""

import re
import logging
from typing import List

from llm.failover import FailoverLLM, AllKeysFailedError

logger = logging.getLogger(__name__)


class LLMManager:
    """
    Centralized manager for LLM calls.

    Accepts a FailoverLLM instance (injected from websocket_endpoint) so
    that the failover state (last working key, cooldowns, WS notifications)
    is per-connection.
    """

    def __init__(self, failover: FailoverLLM) -> None:
        self._failover = failover

    def generate_text(self, prompt: str) -> str:
        """
        Generate text using the failover LLM.

        Called from asyncio.to_thread() worker threads — sync, no event loop.
        Strips ```json fences from the response (agents rely on this).
        Raises AllKeysFailedError if every key fails.
        """
        raw = self._failover.generate_sync(prompt)
        return _strip_fences(raw)

    # -----------------------------------------------------------------------
    # Legacy compatibility — kept but not used by agents in the failover path
    # -----------------------------------------------------------------------

    def generate_embedding(self, text: str) -> List[float]:
        """
        Generate embeddings via Google's embedding model.
        Requires GOOGLE_API_KEY to be set in the environment.
        Not wired into the failover layer (embeddings are provider-specific).
        """
        try:
            from langchain_google_genai import GoogleGenerativeAIEmbeddings
            model = GoogleGenerativeAIEmbeddings(model="models/embedding-001")
            return model.embed_query(text)
        except Exception as exc:
            logger.error("generate_embedding failed: %s", exc)
            raise


def _strip_fences(text: str) -> str:
    """Remove ```json / ``` fences that some models wrap their JSON output in."""
    return re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.MULTILINE).strip()
