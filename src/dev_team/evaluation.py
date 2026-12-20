"""Offline evals with scripted agents and real pytest runs on tiny generated projects.

They check the loop, not the prose: the fixer cap holds, the fixer cannot edit tests, unsafe
plans stop before anything is written, and only green builds reach review. ``expected`` per case:
``status`` and ``tries``.
"""

from __future__ import annotations

import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from teamcore import ApprovalStore, EvalCase, EvalReport, ScriptedLLM, load_cases, run_eval

from .pipeline import BuildResult, DevTeam
from .runner import LocalRunner

CASES = Path(__file__).resolve().parents[2] / "evals" / "cases.jsonl"
THRESHOLDS = {"status": 1.0, "fix_tries": 1.0, "review_only_when_green": 1.0}


async def evaluate(cases_path: Path = CASES) -> EvalReport:
    async def target(case: EvalCase) -> BuildResult:
        llm = ScriptedLLM({k: list(v) for k, v in case.input["mock"].items()})
        with tempfile.TemporaryDirectory() as tmp, ApprovalStore() as approvals:
            team = DevTeam(llm, LocalRunner(timeout=60), approvals, Path(tmp))
            return await team.build(case.input["brief"])

    def status(expected: Mapping[str, Any], actual: BuildResult) -> float:
        return float(actual.status == expected["status"])

    def tries(expected: Mapping[str, Any], actual: BuildResult) -> float:
        return float(actual.tries == expected.get("tries", 0))

    def green(expected: Mapping[str, Any], actual: BuildResult) -> float:
        reviewable = actual.approval_id is not None
        return float(reviewable == (actual.test is not None and actual.test.passed))

    scorers = {"status": status, "fix_tries": tries, "review_only_when_green": green}
    return await run_eval(load_cases(cases_path), target, scorers)
