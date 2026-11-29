#!/usr/bin/env python3
"""
FastAPI server: WebSocket endpoint + REST API (Layers 1-3).

Changes from original:
- Hardcoded API keys REMOVED.  Keys are stored in DB and managed via REST.
- lifespan context manager calls init_db() on startup.
- One FailoverLLM per WebSocket connection; captures the main event loop for
  cross-thread WebSocket notifications (correction A).
- AllKeysFailedError sends NO_KEYS_ERROR over WebSocket instead of crashing.
- REST router mounted at /  (see api/router.py).
- CORS open for local use; see security comment.
"""

import json
import asyncio
import logging
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware

from db.database import init_db
from llm.failover import FailoverLLM, AllKeysFailedError
from agents.llm_manager import LLMManager
from main import MultiAgentOrchestrator

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# App lifecycle
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    logger.info("Cogniterm backend starting — DB initialised.")
    yield
    logger.info("Cogniterm backend shutting down.")


app = FastAPI(title="Cogniterm API", lifespan=lifespan)

# ---------------------------------------------------------------------------
# CORS — local use only.
# TODO (before public hosting): restrict allow_origins to your actual frontend
#      origin and add authentication middleware.
# ---------------------------------------------------------------------------
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Mount REST router (Layers 3+)
from api.router import router as api_router  # noqa: E402  (import after app creation)
app.include_router(api_router)


# ---------------------------------------------------------------------------
# WebSocket endpoint
# ---------------------------------------------------------------------------

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()

    # Capture the running event loop so FailoverLLM can schedule WS sends
    # from asyncio.to_thread() worker threads via run_coroutine_threadsafe.
    loop = asyncio.get_running_loop()

    async def notify(msg: dict) -> None:
        """Forward a status dict as JSON over this WebSocket."""
        await websocket.send_text(json.dumps(msg))

    failover    = FailoverLLM(loop=loop, notify=notify)
    llm_manager = LLMManager(failover=failover)
    orchestrator = MultiAgentOrchestrator(llm_manager, websocket=websocket)

    try:
        while True:
            request_text = await websocket.receive_text()

            if not request_text or not request_text.strip():
                await websocket.send_text(json.dumps({"error": "Empty request"}))
                continue

            try:
                await orchestrator.execute_request(request_text)
            except AllKeysFailedError as exc:
                logger.error("All LLM keys failed: %s", exc)
                await websocket.send_text(json.dumps({
                    "type": "NO_KEYS_ERROR",
                    "data": {
                        "message": (
                            "All configured API keys failed or no keys are enabled. "
                            "Go to Settings → API Keys to add or fix a key."
                        ),
                        "details": {str(k): v for k, v in exc.errors.items()},
                    },
                }))
            except Exception as exc:
                logger.error("Orchestrator error: %s", exc, exc_info=True)
                await websocket.send_text(json.dumps({"error": str(exc)}))

            # Keep the {"__END__":"__END__"} sentinel so the existing
            # frontend handler still works (it checks for this before the
            # structured message parser).
            await websocket.send_text(json.dumps({"__END__": "__END__"}))

    except WebSocketDisconnect:
        logger.info("WebSocket client disconnected.")
    except Exception as exc:
        logger.error("WebSocket error: %s", exc, exc_info=True)
        try:
            await websocket.send_text(json.dumps({"error": str(exc)}))
        except Exception:
            pass
    finally:
        try:
            await websocket.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    uvicorn.run("server:app", host="0.0.0.0", port=8000, reload=True)
