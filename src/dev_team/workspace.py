"""The files a run may create, and the rules on who may write which.

The architect proposes paths; code decides whether they are acceptable. Builders may only write
the files assigned to them, QA only writes tests, and the fixer may change code but never tests,
so a failing test cannot be "fixed" by weakening it.

Generated code runs (the tests) with write access to the workspace, so it could replace a planned
file with a symbolic or hard link to something else on the machine (a key, a token file), or with
a pipe that blocks forever. Workspace files are therefore only ever read as regular files inside
the workspace with a single link (``read_regular``), and written as new files: a link is never
followed into a prompt, a review page, a hash or a deploy, and never written through.
"""

from __future__ import annotations

import hashlib
import os
import stat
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


class UnsafeFile(Exception):
    """A planned file is a link, not a regular file, or lies outside the workspace."""


def read_regular(root: Path, path: str) -> bytes | None:
    """The bytes of ``root/path`` if it is a regular file inside ``root``; None if it is missing.

    Raises UnsafeFile for a symbolic link (at the file or any folder above it), a hard link,
    anything that is not a regular file, a file over ``MAX_FILE_BYTES``, or a path that leads
    outside ``root``.
    """
    base = root.resolve()
    target = base / path
    if check_path(path) is not None:
        raise UnsafeFile(f"{path}: not an acceptable path")
    current = base
    for part in PurePosixPath(path).parts:
        current = current / part
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            return None
        if stat.S_ISLNK(info.st_mode):
            raise UnsafeFile(f"{path}: is a symbolic link, which is never followed")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(target, flags)
    except OSError as exc:  # a socket, or a link swapped in since the walk above
        raise UnsafeFile(f"{path}: can't be opened as a regular file ({exc.strerror})") from exc
    info = os.fstat(descriptor)  # what was opened, not what the path pointed to earlier
    problem = None
    if not stat.S_ISREG(info.st_mode):
        problem = "is not a regular file"
    elif info.st_nlink != 1:
        problem = "has other hard links, which are never followed"
    if problem:
        os.close(descriptor)
        raise UnsafeFile(f"{path}: {problem}")
    with os.fdopen(descriptor, "rb") as handle:
        data = handle.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise UnsafeFile(f"{path}: larger than {MAX_FILE_BYTES} bytes")
    return data


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Workspace:
    def __init__(self, root: str | Path, plan: Plan) -> None:
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.plan = validate_plan(plan)
        self.owners = {spec.path: spec.owner for spec in plan.files}
        self._tests: dict[str, str] = {}  # the tests exactly as QA wrote them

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
            target = self.root / file.path
            inside = [p for p in target.parents if p.is_relative_to(self.root) and p != self.root]
            if any(p.is_symlink() for p in (target, *inside)):
                refused.append(f"{file.path}: a link is in the way; not written")
                continue
            if not target.resolve().is_relative_to(self.root):  # pragma: no cover - checked above
                refused.append(f"{file.path}: outside the workspace")
                continue
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                # A new file every time: never write through a hard link or into a pipe.
                target.unlink(missing_ok=True)
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                descriptor = os.open(target, flags, 0o666)
            except OSError as exc:
                refused.append(f"{file.path}: {exc.strerror or exc}; not written")
                continue
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(file.content)
            written.append(file.path)
            if owner is Owner.TESTS:
                self._tests[file.path] = file.content
        return written, refused

    def restore_tests(self) -> None:
        """Put back exactly the tests QA wrote and remove everything else under ``tests/``.

        Code under test can write to the workspace, so during one run it could rewrite a test,
        or add a ``conftest.py`` that reports failures as passes, and the next run would be
        judged on those. Called before every run and before the release is hashed. Raises
        UnsafeFile if a test can't be put back.
        """
        folder = self.root / "tests"
        try:
            if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
                folder.unlink()  # a link is removed, never followed
            elif folder.is_dir():
                for directory, folders, names in os.walk(folder, topdown=False):
                    here = Path(directory)
                    for name in names:
                        (here / name).unlink()
                    for name in folders:
                        path = here / name
                        if path.is_symlink():
                            path.unlink()
                        else:
                            path.rmdir()
        except OSError as exc:  # e.g. a folder the code made unreadable
            raise UnsafeFile(f"tests could not be reset: {exc}") from exc
        tests = FileSet(files=[FileContent(path=p, content=c) for p, c in self._tests.items()])
        if refused := self.write(tests, {Owner.TESTS})[1]:
            raise UnsafeFile(f"tests could not be restored: {'; '.join(refused)}")

    def files(self, owners: set[Owner] | None = None) -> dict[str, bytes]:
        """Planned files that exist, as bytes. Raises UnsafeFile if one has become a link."""
        found = {}
        for path, owner in sorted(self.owners.items()):
            if owners is None or owner in owners:
                data = read_regular(self.root, path)
                if data is not None:
                    found[path] = data
        return found

    def missing(self) -> list[str]:
        present = self.files()
        return [path for path in self.owners if path not in present]

    def read(self, owners: set[Owner] | None = None) -> dict[str, str]:
        return {
            path: data.decode("utf-8", errors="replace")
            for path, data in self.files(owners).items()
        }

    def digest(self) -> dict[str, str]:
        """sha256 of every planned file's bytes: what the reviewer approves and deploy checks."""
        return {path: sha256(data) for path, data in self.files().items()}
