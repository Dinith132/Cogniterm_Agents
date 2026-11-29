#!/usr/bin/env python3
"""
Planner Agent — breaks a user request into atomic steps via the LLM.

Changes from original:
- Accepts llm_manager in __init__ (injected from MultiAgentOrchestrator).
- Uses self.llm_manager for all LLM calls — same failover path as every
  other agent.
- Removed the gemini_api_call() free function (which had a hardcoded key).
- JSON parsing moved here; fence-stripping is done inside LLMManager.
"""

from agents.base_agent import BaseAgent
from agents.llm_manager import LLMManager
from typing import Dict, Any, List
import json


class PlannerAgent(BaseAgent):
    """
    Agent responsible for breaking down user requests into atomic steps.
    """

    def __init__(self, llm_manager: LLMManager) -> None:
        super().__init__("PlannerAgent")
        self.llm_manager = llm_manager

    def process(self, state: Dict[str, Any]) -> Dict[str, Any]:
        user_request = state.get("user_request", "")
        if not user_request:
            self._log_error("No user request provided")
            return state

        try:
            plan = self.plan_request(user_request)
        except Exception as e:
            self._log_error(f"Failed to generate plan: {e}")
            return state

        steps = plan.get("steps", [])
        if not isinstance(steps, list) or not steps:
            self._log_error("LLM returned invalid steps structure")
            return state

        return {
            "planned_steps":       steps,
            "original_request":    plan.get("request", user_request),
            "current_step_index":  0,
            "step_results":        {},
        }

    def plan_request(self, user_request: str) -> Dict[str, Any]:
        """
        Send the user request to the LLM and parse the structured plan.
        Returns a dict with keys: request, steps (list of step dicts).
        """
        system_prompt = f"""\
You are a Planner Agent with full knowledge of Linux systems. Assume you have access to a gnome terminal.
Your task is to break down the following user request into a sequence of short, ordered atomic steps.
All steps are executed in the same terminal session; do NOT open a new terminal.

⚠️ Rules:
- Each step must be under 50 words.
- Do NOT explain or add extra text outside JSON.
- Return ONLY valid JSON, no markdown, no prose.
- Each step must include exactly these keys:
  id, description, expected_input, expected_output, validation_rule
- validation_rule should describe how to verify correctness in plain language.
- expected_output should describe the expected terminal output realistically.
- expected_input should be the exact command to run.
- Make steps sequential and atomic; each step must be independently executable.
- Assume most libraries are preinstalled; do not add install steps.
- Create a file only when the user request explicitly asks to create, save, or write a file. Otherwise do not create files; the command output in the terminal is enough.

User Request: "{user_request}"

Return your output as a JSON object with this format:
{{
  "request": "<original user request>",
  "steps": [
    {{
      "id": "<step id>",
      "description": "<short description>",
      "expected_input": "<command to run>",
      "expected_output": "<what the terminal shows>",
      "validation_rule": "<how to check that this step was done correctly>"
    }}
  ]
}}"""

        raw = self.llm_manager.generate_text(system_prompt)

        try:
            return json.loads(raw)
        except json.JSONDecodeError as e:
            raise ValueError(f"PlannerAgent: Failed to parse LLM response: {e}\nResponse was: {raw}")
