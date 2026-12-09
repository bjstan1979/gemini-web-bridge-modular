"""Read-only /plan mode state machine.

Allows users to ask Gemini to inspect and produce a numbered implementation plan
before making any edits, then either execute it directly (/plan run) or promote
it into an autonomous /goal loop (/plan goal).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class PlanState:
    active: bool = False
    objective: str = ""
    last_plan: str = ""

    def start(self, objective: str) -> None:
        self.active = True
        self.objective = objective.strip()
        self.last_plan = ""

    def record_plan(self, plan_text: str) -> None:
        self.last_plan = plan_text.strip()

    def clear(self) -> None:
        self.active = False
        self.objective = ""
        self.last_plan = ""


def build_plan_prompt(objective: str) -> str:
    """Wrap an objective with strict read-only planning instructions."""
    return (
        "[PLAN MODE — READ-ONLY]\n"
        "You are in planning mode. Do NOT modify files, do NOT run destructive commands, "
        "and do NOT commit changes yet.\n"
        "Analyze the request and output a clear, numbered implementation plan:\n"
        "1. Scope & assumptions\n"
        "2. Exact files to touch and modular changes\n"
        "3. Concrete verification commands / acceptance criteria\n"
        "4. Risks or edge cases\n\n"
        f"Task Objective:\n{objective.strip()}"
    )


def build_plan_execution_prompt(state: PlanState) -> str:
    """Build the execution prompt once the user approves the plan."""
    return (
        "[PLAN APPROVED — EXECUTE NOW]\n"
        "Execute the approved plan below step by step and verify each change.\n\n"
        f"Original Objective:\n{state.objective}\n\n"
        f"Approved Plan:\n{state.last_plan}"
    )
