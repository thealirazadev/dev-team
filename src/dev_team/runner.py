"""Running generated tests: pytest for Python projects, ``node --test`` for Node projects.

``LocalRunner`` runs the tests in a subprocess with a scrubbed environment (no API keys or tokens
leak in), a wall-clock timeout, and CPU, memory and file-size limits. It is not a security
boundary. For code from a model in production, use ``DockerRunner``: no network, read-only root,
capped memory and process count, and the workspace as the only writable mount.

A run with no tests counts as a failure: "nothing ran" must never read as "all passed".
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .workspace import Language

NODE_PATTERNS = ("tests/**/*.test.js", "tests/**/*.test.mjs", "tests/**/*.test.cjs")
_NODE_COUNT = re.compile(r"^\S*\s*(tests|pass|fail) (\d+)\s*$", re.MULTILINE)


@dataclass(frozen=True)
class TestResult:
    passed: bool
    exit_code: int
    output: str
    seconds: float

    __test__ = False  # not a pytest test class


class Runner(Protocol):
    def run(self, workspace: Path, language: Language = Language.PYTHON) -> TestResult: ...


def _tail(text: str, limit: int = 6000) -> str:
    return text if len(text) <= limit else "...(truncated)...\n" + text[-limit:]


def summarize(output: str, language: Language = Language.PYTHON) -> str:
    """One line for the reviewer: pytest's last line, or node's test/pass/fail counts."""
    if language is Language.NODE:
        counts = {name: int(n) for name, n in _NODE_COUNT.findall(output)}
        if counts:
            return ", ".join(f"{counts.get(k, 0)} {k}" for k in ("tests", "pass", "fail"))
    lines = output.strip().splitlines()
    return lines[-1] if lines else ""


def _judge(exit_code: int, output: str, language: Language) -> bool:
    if exit_code != 0:
        return False
    if language is Language.NODE:
        counts = {name: int(n) for name, n in _NODE_COUNT.findall(output)}
        return counts.get("tests", 0) > 0 and counts.get("fail", 1) == 0
    return True  # pytest exits 5 when it collects no tests


def _limits(cpu_seconds: int, memory_bytes: int | None) -> None:  # pragma: no cover - in the child
    import resource

    resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds))
    if memory_bytes:
        resource.setrlimit(resource.RLIMIT_AS, (memory_bytes, memory_bytes))
    resource.setrlimit(resource.RLIMIT_FSIZE, (20_000_000, 20_000_000))


class LocalRunner:
    def __init__(self, timeout: float = 120, cpu_seconds: int = 120, memory_mb: int = 1024) -> None:
        self.timeout = timeout
        self.cpu_seconds = cpu_seconds
        self.memory_bytes = memory_mb * 1024 * 1024

    def command(self, language: Language = Language.PYTHON) -> list[str]:
        if language is Language.NODE:
            return ["node", "--test", "--test-reporter=spec", *NODE_PATTERNS]
        return [sys.executable, "-m", "pytest", "-q", "-x", "--no-header", "-p", "no:cacheprovider"]

    def run(self, workspace: Path, language: Language = Language.PYTHON) -> TestResult:
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(workspace),
            "PYTHONPATH": str(workspace),
            "PYTHONDONTWRITEBYTECODE": "1",
            "LANG": "C.UTF-8",
        }
        # V8 reserves far more address space than it uses, so Node gets a heap cap instead of
        # an address-space limit.
        memory: int | None = self.memory_bytes
        if language is Language.NODE:
            env["NODE_OPTIONS"] = f"--max-old-space-size={self.memory_bytes // (1024 * 1024)}"
            memory = None
        started = time.perf_counter()
        try:
            completed = subprocess.run(  # noqa: S603 - fixed argv, no shell
                self.command(language),
                cwd=workspace,
                env=env,
                capture_output=True,
                text=True,
                timeout=self.timeout,
                preexec_fn=(lambda: _limits(self.cpu_seconds, memory))
                if sys.platform == "linux"
                else None,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            output = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
            return TestResult(
                False,
                -1,
                _tail(f"{output}\nTIMEOUT after {self.timeout}s"),
                time.perf_counter() - started,
            )
        output = completed.stdout + completed.stderr
        return TestResult(
            _judge(completed.returncode, output, language),
            completed.returncode,
            _tail(output),
            time.perf_counter() - started,
        )


class DockerRunner:
    """Runs tests in ``image``, which must already contain pytest and Node (see
    sandbox.Dockerfile): the container has no network, so nothing can be installed at test
    time."""

    def __init__(
        self,
        image: str = "dev-team-sandbox:latest",
        timeout: float = 300,
        memory: str = "1g",
        pids: int = 256,
    ) -> None:
        self.image, self.timeout, self.memory, self.pids = image, timeout, memory, pids

    def command(self, workspace: Path, language: Language = Language.PYTHON) -> list[str]:
        if language is Language.NODE:
            heap = int(self.memory.rstrip("gGmM")) * (1024 if self.memory[-1] in "gG" else 1)
            tool = ["-e", f"NODE_OPTIONS=--max-old-space-size={max(heap - 128, 64)}", self.image]
            tool += ["node", "--test", "--test-reporter=spec", *NODE_PATTERNS]
        else:
            tool = ["-e", "PYTHONPATH=/work", "-e", "PYTHONDONTWRITEBYTECODE=1", self.image]
            tool += ["python", "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider"]
        return [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--read-only",
            "--memory",
            self.memory,
            "--pids-limit",
            str(self.pids),
            "--cpus",
            "1",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--tmpfs",
            "/tmp:rw,size=64m",  # noqa: S108 - a tmpfs inside the container
            "-v",
            f"{workspace}:/work:rw",
            "-w",
            "/work",
            *tool,
        ]

    def run(  # pragma: no cover - needs docker; the sandbox CI job runs it
        self, workspace: Path, language: Language = Language.PYTHON
    ) -> TestResult:
        started = time.perf_counter()
        try:
            completed = subprocess.run(  # noqa: S603
                self.command(workspace, language),
                capture_output=True,
                text=True,
                timeout=self.timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return TestResult(
                False, -1, f"TIMEOUT after {self.timeout}s", time.perf_counter() - started
            )
        output = completed.stdout + completed.stderr
        return TestResult(
            _judge(completed.returncode, output, language),
            completed.returncode,
            _tail(output),
            time.perf_counter() - started,
        )
