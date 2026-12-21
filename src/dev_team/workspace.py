"""The files a run may create, and the rules on who may write which.

The architect proposes paths; code decides whether they are acceptable. Builders may only write
the files assigned to them, QA only writes tests, and the fixer may change code but never tests,
so a failing test cannot be "fixed" by weakening it.
"""

from __future__ import annotations

import hashlib
from enum import StrEnum
from pathlib import Path, PurePosixPath

from pydantic import BaseModel, Field

ALLOWED_SUFFIXES = frozenset(
    {".py", ".html", ".css", ".js", ".mjs", ".cjs", ".md", ".toml", ".txt", ".json", ".cfg", ".ini"}
)
NODE_TEST_SUFFIXES = (".test.js", ".test.mjs", ".test.cjs")


class Language(StrEnum):
    """The toolchain a project is built and tested with."""

    PYTHON = "python"  # pytest, tests/test_*.py
    NODE = "node"  # node:test, tests/*.test.js


MAX_FILE_BYTES = 200_000


class Owner(StrEnum):
    BACKEND = "backend"
    FRONTEND = "frontend"
    TESTS = "tests"


class FileSpec(BaseModel):
    path: str
    purpose: str
    owner: Owner


class Plan(BaseModel):
    summary: str
    language: Language = Field(
        Language.PYTHON, description="python (pytest) or node (node:test, ES modules)"
    )
    folders: list[str] = Field(default_factory=list)
    files: list[FileSpec] = Field(max_length=25)


class FileContent(BaseModel):
    path: str
    content: str


class FileSet(BaseModel):
    files: list[FileContent]


class PlanRejected(Exception):
    """The architect's plan breaks a rule; the run stops before anything is written."""


def is_test_path(path: str, language: Language = Language.PYTHON) -> bool:
    parts = PurePosixPath(path).parts
    name = parts[-1]
    if parts[0] != "tests":
        return False
    if language is Language.NODE:
        return name.endswith(NODE_TEST_SUFFIXES)
    return name.endswith(".py") and (
        name.startswith("test_") or name in {"conftest.py", "__init__.py"}
    )


def check_path(path: str) -> str | None:
    """Why ``path`` is not acceptable, or None."""
    pure = PurePosixPath(path)
    if not path or path.startswith(("/", "~")) or any(c in path for c in ("\\", ":", "//")):
        return f"{path!r} must be a relative POSIX path"
    if any(part in ("..", ".", "") for part in pure.parts) or any(
        p.startswith(".") for p in pure.parts
    ):
        return f"{path!r} may not contain '..', '.', or hidden parts"
    if pure.suffix not in ALLOWED_SUFFIXES:
        return f"{path!r} has a file type builders may not write"
    return None


def validate_plan(plan: Plan) -> Plan:
    problems = []
    seen: set[str] = set()
    for spec in plan.files:
        if problem := check_path(spec.path):
            problems.append(problem)
        if spec.path in seen:
            problems.append(f"{spec.path} is listed twice")
        seen.add(spec.path)
        test_path = is_test_path(spec.path, plan.language)
        if spec.owner is Owner.TESTS and not test_path:
            where = "*.test.js" if plan.language is Language.NODE else "test_*.py"
            problems.append(f"{spec.path}: tests live in tests/ as {where}")
        if spec.owner is not Owner.TESTS and (test_path or spec.path.startswith("tests/")):
            problems.append(f"{spec.path}: only QA writes tests")
    if not any(s.owner is Owner.TESTS for s in plan.files):
        problems.append("the plan has no test files")
    if problems:
        raise PlanRejected("; ".join(problems))
    return plan


class Workspace:
    def __init__(self, root: str | Path, plan: Plan) -> None:
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.plan = validate_plan(plan)
        self.owners = {spec.path: spec.owner for spec in plan.files}

    def write(self, files: FileSet, allowed: set[Owner]) -> tuple[list[str], list[str]]:
        """Write files the given roles own. Returns (written, refused with reasons)."""
        written, refused = [], []
        for file in files.files:
            owner = self.owners.get(file.path)
            if owner is None or owner not in allowed:
                refused.append(f"{file.path}: not assigned to {'/'.join(sorted(allowed))}")
                continue
            if len(file.content.encode()) > MAX_FILE_BYTES:
                refused.append(f"{file.path}: larger than {MAX_FILE_BYTES} bytes")
                continue
            target = (self.root / file.path).resolve()
            if not target.is_relative_to(self.root):  # pragma: no cover - check_path forbids it
                refused.append(f"{file.path}: outside the workspace")
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(file.content, encoding="utf-8")
            written.append(file.path)
        return written, refused

    def missing(self) -> list[str]:
        return [path for path in self.owners if not (self.root / path).is_file()]

    def read(self, owners: set[Owner] | None = None) -> dict[str, str]:
        return {
            path: (self.root / path).read_text(encoding="utf-8")
            for path, owner in self.owners.items()
            if (owners is None or owner in owners) and (self.root / path).is_file()
        }

    def digest(self) -> dict[str, str]:
        """sha256 of every planned file: what the reviewer approves and the deployer checks."""
        return {
            path: hashlib.sha256(content.encode()).hexdigest()
            for path, content in sorted(self.read().items())
        }
