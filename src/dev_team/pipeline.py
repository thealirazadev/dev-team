"""Brief to reviewed release: plan, build, test, fix (three tries at most), human review.

1. The architect plans the files; code rejects unsafe paths and plans without tests.
2. Backend and frontend builders write only the files assigned to them, in parallel.
3. QA writes the tests. Code runs them in the runner (a sandbox in production).
4. On failure the fixer gets the output and may change code, never tests. Three tries, then the
   run stops as ``tests_failing`` with the last output for a person to look at.
5. A passing build becomes an approval request carrying a hash of every file. Deploying checks
   the approval and that no file changed since it was given.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import BaseModel

from teamcore import (
    LLM,
    Agent,
    AgentOutputError,
    ApprovalStore,
    Budget,
    BudgetExceeded,
    LLMError,
    RunContext,
    Tracer,
    as_prompt,
)

from .runner import Runner, TestResult, summarize
from .workspace import FileSet, Language, Owner, Plan, PlanRejected, UnsafeFile, Workspace

ARCHITECT = Agent(
    "architect",
    """You are the architect for a small project. Choose the language the brief asks for:
python (the default) or node. Then plan the files.
- python: source under a package folder, tests under tests/ as test_*.py (pytest).
- node: ES modules (.mjs) under src/, tests under tests/ as *.test.mjs using node:test and
  node:assert.
Any HTML/CSS/browser JS goes under web/. Assign each file an owner: backend (source), frontend
(web assets), tests (QA). Keep it small: the fewest files that do the job well. Standard library
only (plus pytest for Python): there is no package install.""",
    Plan,
)
BACKEND = Agent(
    "backend",
    """You are the backend engineer. Write the complete contents of the files assigned to you,
following the plan: typed, readable Python 3.12, or modern JavaScript ES modules for Node 22, in
the plan's language. Standard library only. Write only your files.""",
    FileSet,
)
FRONTEND = Agent(
    "frontend",
    """You are the frontend engineer. Write the complete contents of the web files assigned to
you, following the plan. Plain HTML, CSS and JavaScript, accessible markup.
Write only your files.""",
    FileSet,
)
QA = Agent(
    "qa",
    """You are QA. Write tests for the plan and the code given: pytest for Python, node:test with
node:assert/strict for Node. Cover the main behaviour, edge cases and error handling. Tests must
be deterministic and need no network. Write only test files.""",
    FileSet,
)
FIXER = Agent(
    "fixer",
    """Tests are failing. Read the output and fix the code. You may change source and web files
only; the tests are the specification and must not change. Return complete file contents for
each file you change.""",
    FileSet,
)


class Release(BaseModel):
    """What the reviewer approves: the brief, the run, and a hash of every file."""

    run_id: str
    brief: str
    language: Language = Language.PYTHON
    workspace: str
    files: dict[str, str]
    test_summary: str


@dataclass
class BuildResult:
    run_id: str
    status: str
    workspace: Path | None
    tries: int = 0
    approval_id: str | None = None
    test: TestResult | None = None
    notes: list[str] = field(default_factory=list)


class DevTeam:
    def __init__(
        self,
        llm: LLM,
        runner: Runner,
        approvals: ApprovalStore,
        workdir: str | Path,
        *,
        max_fix_tries: int = 3,
        tracer: Tracer | None = None,
        max_model_calls: int = 12,
    ) -> None:
        self.llm = llm
        self.runner = runner
        self.approvals = approvals
        self.workdir = Path(workdir)
        self.max_fix_tries = max_fix_tries
        self.tracer = tracer or Tracer(service="dev-team")
        self.max_model_calls = max_model_calls

    async def build(self, brief: str) -> BuildResult:
        run_id = uuid.uuid4().hex[:12]
        ctx = RunContext(self.llm, self.tracer, Budget(max_calls=self.max_model_calls), run_id)
        with self.tracer.span("build", run_id=run_id) as span:
            try:
                result = await self._build(ctx, run_id, brief)
            except PlanRejected as exc:
                result = BuildResult(run_id, "plan_rejected", None, notes=[str(exc)])
            except UnsafeFile as exc:  # generated code swapped a file for a link: stop here
                result = BuildResult(run_id, "unsafe_workspace", None, notes=[str(exc)])
            except (AgentOutputError, BudgetExceeded, LLMError) as exc:
                result = BuildResult(run_id, "failed", None, notes=[str(exc)])
            span.set(status=result.status, tries=result.tries)
        return result

    async def _build(self, ctx: RunContext, run_id: str, brief: str) -> BuildResult:
        plan = await ARCHITECT.run(ctx, as_prompt(brief=brief))
        workspace = Workspace(self.workdir / run_id, plan)
        notes: list[str] = []

        def assigned(owner: Owner) -> list[str]:
            return [s.path for s in plan.files if s.owner is owner]

        builders = [(BACKEND, Owner.BACKEND), (FRONTEND, Owner.FRONTEND)]
        jobs = [
            agent.run(ctx, as_prompt(brief=brief, plan=plan, your_files=assigned(owner)))
            for agent, owner in builders
            if assigned(owner)
        ]
        owners = [owner for _, owner in builders if assigned(owner)]
        for owner, files in zip(owners, await asyncio.gather(*jobs), strict=True):
            notes += workspace.write(files, {owner})[1]

        code = workspace.read({Owner.BACKEND, Owner.FRONTEND})
        tests = await QA.run(
            ctx, as_prompt(brief=brief, plan=plan, code=code, your_files=assigned(Owner.TESTS))
        )
        notes += workspace.write(tests, {Owner.TESTS})[1]
        if missing := workspace.missing():
            notes.append(f"missing files: {missing}")

        result = await self._test(workspace, plan.language)
        tries = 0
        while not result.passed and tries < self.max_fix_tries:
            tries += 1
            fix = await FIXER.run(
                ctx,
                as_prompt(plan=plan, files=workspace.read(), test_output=result.output),
            )
            notes += workspace.write(fix, {Owner.BACKEND, Owner.FRONTEND})[1]
            result = await self._test(workspace, plan.language)

        if not result.passed:
            return BuildResult(run_id, "tests_failing", workspace.root, tries, None, result, notes)
        workspace.restore_tests()  # the reviewer reads, and approves, QA's tests as written
        release = Release(
            run_id=run_id,
            brief=brief,
            language=plan.language,
            workspace=str(workspace.root),
            files=workspace.digest(),
            test_summary=summarize(result.output, plan.language),
        )
        request = await asyncio.to_thread(
            self.approvals.request, "release", f"run {run_id}: {plan.summary[:80]}", release
        )
        return BuildResult(
            run_id, "awaiting_review", workspace.root, tries, request.id, result, notes
        )

    async def _test(self, workspace: Workspace, language: Language) -> TestResult:
        # The previous run's code may have edited the tests or added files under tests/.
        workspace.restore_tests()
        with self.tracer.span("tests", workspace=workspace.root.name, language=language) as span:
            result = await asyncio.to_thread(self.runner.run, workspace.root, language)
            span.set(
                passed=result.passed, exit_code=result.exit_code, seconds=round(result.seconds, 2)
            )
        return result
