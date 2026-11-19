#!/usr/bin/env python3
"""
Multi-Agent Orchestrator with WebSocket streaming.

Changes from original:
- MultiAgentOrchestrator.__init__ now injects llm_manager into PlannerAgent.
- _prompt_user_execution:
  - Loops until a matching EXECUTE_CODE_RESULT or COMMAND_REJECTED arrives.
  - Ignores unrelated messages (e.g. WS control frames, stale messages).
  - Handles invalid JSON safely.
  - Returns only the parsed "output" field to the validator (not the raw JSON).
- execute_request handles rejection: sends STEP_FAIL + REQUEST_COMPLETE with
  status "stopped", then unlocks the frontend.
"""

from typing import Any, Dict
from agents.planner_agent import PlannerAgent
from agents.step_manager import StepManager
from agents.coder_agent import CoderAgent
from agents.debugger_agent import DebuggerAgent
from agents.summarizer_agent import SummarizerAgent
from agents.llm_manager import LLMManager
import json
import asyncio
import datetime
import uuid
import logging

logger = logging.getLogger(__name__)


class MultiAgentOrchestrator:
    """Main orchestrator — coordinates all agents in the system."""

    def __init__(self, llm_manager: LLMManager, websocket=None):
        # All agents share the same LLMManager (and therefore the same
        # FailoverLLM instance with shared last-key / cooldown state).
        self.planner      = PlannerAgent(llm_manager)   # fixed: inject llm_manager
        self.step_manager = StepManager(llm_manager)
        self.coder        = CoderAgent(llm_manager)
        self.debugger     = DebuggerAgent(llm_manager)
        self.summarizer   = SummarizerAgent(llm_manager)
        self.websocket    = websocket

    # -----------------------------------------------------------------------
    # Internal messaging
    # -----------------------------------------------------------------------

    async def _send(self, type_: str, request_id: str, data: Dict[str, Any], step_id: str | None = None):
        """Send a well-structured JSON message via WebSocket."""
        message: Dict[str, Any] = {
            "type":       type_,
            "request_id": request_id,
            "timestamp":  datetime.datetime.utcnow().isoformat() + "Z",
            "data":       data,
        }
        if step_id:
            message["step_id"] = step_id

        logger.debug("[%s] %s", type_, json.dumps(data))

        if self.websocket:
            try:
                await self.websocket.send_text(json.dumps(message))
            except Exception as e:
                logger.warning("Failed to send WS message: %s", e)

    # -----------------------------------------------------------------------
    # Main execution loop
    # -----------------------------------------------------------------------

    async def execute_request(self, user_request: str):
        request_id = f"req-{uuid.uuid4().hex[:8]}"

        await self._send("REQUEST_START", request_id, {"user_request": user_request})

        # --- Planning ---
        await self._send("PLAN_START", request_id, {"message": "Loading Planning agent request..."})
        plan = await asyncio.to_thread(self.planner.plan_request, user_request)
        steps_list = [
            {"step_id": p["id"], "description": p["description"]}
            for p in plan["steps"]
        ]
        await self._send("PLAN_STEPS",    request_id, {"steps": steps_list})
        await self._send("PLAN_COMPLETE", request_id, {"total_steps": len(plan["steps"])})

        # --- Execution loop ---
        step_results: Dict[str, str] = {}
        await self._send("EXEC_INIT", request_id, {"message": "Executing steps..."})

        for idx, current_step in enumerate(plan["steps"]):
            step_id = current_step["id"]

            await self._send("STEP_START", request_id, {"description": current_step["description"]}, step_id)

            code_result = await asyncio.to_thread(
                self.coder.generate_code, current_step, step_results
            )

            await self._send("STEP_REASONING", request_id, {"reasoning": code_result["reasoning"]}, step_id)
            await self._send("STEP_CODE",      request_id, {"language": code_result.get("language", "bash"), "code": code_result["code"]}, step_id)

            # --- First execution attempt ---
            user_result = await self._prompt_user_execution(request_id, code_result, step_id)

            # Rejection → stop cleanly (later steps depend on earlier output)
            if user_result.get("rejected"):
                await self._send("STEP_FAIL", request_id, {"reason": "Rejected by user"}, step_id)
                await self._send("REQUEST_COMPLETE", request_id, {"status": "stopped"})
                return None

            # --- Validation ---
            is_valid, reason = await asyncio.to_thread(
                self.step_manager.validate_result, current_step, user_result
            )
            if is_valid:
                await self._send("STEP_SUCCESS", request_id, {"message": reason, "output": user_result["output"]}, step_id)
                step_results[step_id] = user_result["output"]
                continue

            await self._send("STEP_FAIL", request_id, {"reason": reason}, step_id)

            # --- Debug loop (up to 2 retries) ---
            max_retries = 2
            last_code   = code_result
            succeeded   = False

            for attempt in range(1, max_retries + 1):
                await self._send("DEBUG_START", request_id,
                                 {"attempt": attempt, "max_attempts": max_retries}, step_id)

                error_info = {
                    "error_message": reason,
                    "user_output":   user_result.get("output", ""),
                    "success":       user_result.get("success", False),
                }
                fix = await asyncio.to_thread(
                    self.debugger.debug_code, current_step, last_code, error_info
                )

                await self._send("DEBUG_REASONING", request_id, {"reasoning": fix["reasoning"]}, step_id)
                await self._send("DEBUG_CODE",      request_id, {"language": fix["language"], "code": fix["fixed_code"]}, step_id)

                fixed_code_result = {
                    "step_id":        step_id,
                    "code":           fix["fixed_code"],
                    "language":       fix["language"],
                    "reasoning":      fix.get("reasoning", ""),
                    "expected_output": fix.get("expected_output", ""),
                }

                user_result = await self._prompt_user_execution(request_id, fixed_code_result, step_id)

                if user_result.get("rejected"):
                    await self._send("STEP_FAIL", request_id, {"reason": "Rejected by user"}, step_id)
                    await self._send("REQUEST_COMPLETE", request_id, {"status": "stopped"})
                    return None

                is_valid, reason = await asyncio.to_thread(
                    self.step_manager.validate_result, current_step, user_result
                )
                if is_valid:
                    await self._send("DEBUG_SUCCESS", request_id,
                                     {"message": reason, "output": user_result["output"]}, step_id)
                    step_results[step_id] = user_result["output"]
                    succeeded = True
                    break

                await self._send("DEBUG_FAIL", request_id, {"reason": reason}, step_id)
                last_code = fixed_code_result

            if not succeeded:
                await self._send("DEBUG_ABORT", request_id,
                                 {"message": f"Gave up after {max_retries} attempts."}, step_id)
                break  # stop workflow; produce partial summary

        # --- Summary ---
        await self._send("SUMMARY_START", request_id, {"message": "Loading summary report..."})
        summary = await asyncio.to_thread(
            self.summarizer.generate_summary, user_request, step_results, plan["steps"]
        )
        await self._send("SUMMARY_REPORT",    request_id, summary)
        await self._send("REQUEST_COMPLETE",  request_id, {"status": "finished"})

        return summary

    # -----------------------------------------------------------------------
    # Waiting for client execution result
    # -----------------------------------------------------------------------

    async def _prompt_user_execution(
        self, request_id: str, code_result: Dict[str, Any], step_id: str
    ) -> Dict[str, Any]:
        """
        1. Send STEP_EXECUTION_REQUEST to the client.
        2. Loop until a matching EXECUTE_CODE_RESULT or COMMAND_REJECTED
           arrives (by request_id AND step_id).  Ignore all other messages.
        3. Return dict with keys: output (str), success (bool), rejected (bool).
        """
        await self._send(
            "STEP_EXECUTION_REQUEST",
            request_id,
            {
                "instructions": "Execute the code and send back the output.",
                "code": code_result["code"],
            },
            step_id,
        )

        while True:
            try:
                raw = await self.websocket.receive_text()
            except Exception as e:
                logger.error("WebSocket receive error: %s", e)
                raise

            # Safe JSON parse
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                logger.debug("Ignoring non-JSON WS message: %.80s", raw)
                continue

            msg_type   = parsed.get("type")
            msg_req_id = parsed.get("request_id")
            msg_step   = parsed.get("step_id")

            # Must match our current request+step
            if msg_req_id != request_id or msg_step != step_id:
                logger.debug(
                    "Ignoring mismatched message type=%s req=%s step=%s",
                    msg_type, msg_req_id, msg_step,
                )
                continue

            if msg_type == "EXECUTE_CODE_RESULT":
                return {
                    "output":   str(parsed.get("output", "")),
                    "success":  bool(parsed.get("success", True)),
                    "rejected": False,
                }

            if msg_type == "COMMAND_REJECTED":
                return {
                    "output":   str(parsed.get("output", "[Command rejected by user]")),
                    "success":  False,
                    "rejected": True,
                }

            logger.debug("Ignoring unexpected message type: %s", msg_type)
