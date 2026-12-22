"""Running generated tests: pytest for Python projects, ``node --test`` for Node projects.

``LocalRunner`` runs the tests in a subprocess with a scrubbed environment (no API keys or tokens
leak in), a wall-clock timeout, and CPU, memory and file-size limits set by a small launcher
before it starts the test command (no ``preexec_fn``, which is unsafe in a threaded server). The
tests run in their own process group, so a timeout kills everything they started. It is not a
security boundary. For code from a model in production, use ``DockerRunner``: no network,
read-only root, capped memory (no extra swap), processes and file size, and the workspace as the
only writable mount; a container that times out is killed, not left running.

A run in which no test passed counts as a failure: "nothing ran" must never read as "all passed".
"""

from __future__ import annotations

import contextlib
import os
import re
import signal
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .workspace import Language

NODE_PATTERNS = ("tests/**/*.test.js", "tests/**/*.test.mjs", "tests/**/*.test.cjs")
# The workspace's own pytest settings (pyproject.toml, pytest.ini, setup.cfg, tox.ini) and any
# conftest.py outside tests/ are ignored: files the fixer may change must not decide which tests
# run or how they are reported. Python starts isolated (-I), so the workspace is not on the path
# while pytest itself loads: a generated pytest.py, sitecustomize.py or pluggy/ can't stand in for
# the real ones and print a passing result. ``pytest_command`` then has pytest add the workspace
# (pythonpath, an absolute path: with ``-c /dev/null`` a relative one would mean /dev), so the
# tests still import the code they test.
PYTEST_ARGS = (
    *("-I", "-B", "-m", "pytest", "-q", "-x", "--no-header", "-p", "no:cacheprovider"),
    *("-c", "/dev/null", "--rootdir", ".", "--confcutdir", "tests", "tests"),
)


def pytest_command(python: str, workspace: str | Path) -> list[str]:
    return [python, *PYTEST_ARGS, "-o", f"pythonpath={workspace}"]


_NODE_COUNT = re.compile(r"^\S*\s*(tests|pass|fail) (\d+)\s*$", re.MULTILINE)
# node lists a test file that ran no test as one passing "test" named after the file: an empty
# file, or one whose imported code ended the process first (``process.exit(0)``).
_NODE_FILE_WITHOUT_TESTS = re.compile(r"^\s*\S+ tests/\S+\.test\.[cm]?js \(\d", re.MULTILINE)
_PYTEST_PASSED = re.compile(r"\b[1-9]\d* passed\b")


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
        if _NODE_FILE_WITHOUT_TESTS.search(output):
            return False
        counts = {name: int(n) for name, n in _NODE_COUNT.findall(output)}
        return counts.get("pass", 0) > 0 and counts.get("fail", 1) == 0
    # At least one test passed: a run where everything was skipped or deselected ran nothing.
    return _PYTEST_PASSED.search(summarize(output)) is not None


# Runs as ``python -I -c LAUNCHER cpu_seconds memory_bytes command...`` (isolated, so no module
# from the workspace runs in it): sets the limits on itself, then becomes the test command, which
# inherits them.
LAUNCHER = """
import os, resource, sys
cpu, memory = int(sys.argv[1]), int(sys.argv[2])
resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))
if memory:
    resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
resource.setrlimit(resource.RLIMIT_FSIZE, (20_000_000, 20_000_000))
os.execvp(sys.argv[3], sys.argv[3:])
"""


def _run_group(
    command: list[str], *, cwd: Path | None, env: dict[str, str] | None, timeout: float
) -> tuple[int, str, bool]:
    """(exit code, output, timed out). The command runs in its own session; on timeout the whole
    process group is killed, so nothing it started outlives the run."""
    process = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
        command,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )
    try:
        output, _ = process.communicate(timeout=timeout)
        return process.returncode, output, False
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):  # it may have ended just now
            os.killpg(process.pid, signal.SIGKILL)
        output, _ = process.communicate()
        return -1, output or "", True


class LocalRunner:
    def __init__(self, timeout: float = 120, cpu_seconds: int = 120, memory_mb: int = 1024) -> None:
        self.timeout = timeout
        self.cpu_seconds = cpu_seconds
        self.memory_bytes = memory_mb * 1024 * 1024

    def command(
        self, language: Language = Language.PYTHON, workspace: Path | None = None
    ) -> list[str]:
        if language is Language.NODE:
            return ["node", "--test", "--test-reporter=spec", *NODE_PATTERNS]
        return pytest_command(sys.executable, (workspace or Path.cwd()).resolve())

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
        memory = self.memory_bytes
        if language is Language.NODE:
            env["NODE_OPTIONS"] = f"--max-old-space-size={self.memory_bytes // (1024 * 1024)}"
            memory = 0
        command = self.command(language, workspace)
        if sys.platform == "linux":
            command = [
                sys.executable,
                "-I",
                "-c",
                LAUNCHER,
                str(self.cpu_seconds),
                str(memory),
                *command,
            ]
        started = time.perf_counter()
        code, output, timed_out = _run_group(command, cwd=workspace, env=env, timeout=self.timeout)
        seconds = time.perf_counter() - started
        if timed_out:
            return TestResult(False, -1, _tail(f"{output}\nTIMEOUT after {self.timeout}s"), seconds)
        return TestResult(_judge(code, output, language), code, _tail(output), seconds)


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
        if not re.fullmatch(r"\d+[mMgG]", memory):
            raise ValueError("memory must look like 512m or 1g")
        self.image, self.timeout, self.memory, self.pids = image, timeout, memory, pids

    def command(
        self, workspace: Path, language: Language = Language.PYTHON, name: str | None = None
    ) -> list[str]:
        if language is Language.NODE:
            heap = int(self.memory[:-1]) * (1024 if self.memory[-1] in "gG" else 1)
            tool = ["-e", f"NODE_OPTIONS=--max-old-space-size={max(heap - 128, 64)}", self.image]
            tool += ["node", "--test", "--test-reporter=spec", *NODE_PATTERNS]
        else:
            tool = ["-e", "PYTHONPATH=/work", "-e", "PYTHONDONTWRITEBYTECODE=1", self.image]
            tool += pytest_command("python", "/work")
        return [
            "docker",
            "run",
            "--rm",
            "--name",
            name or f"dev-team-{uuid.uuid4().hex[:12]}",
            "--network",
            "none",
            "--read-only",
            "--memory",
            self.memory,
            "--memory-swap",
            self.memory,  # the same as --memory: no swap on top
            "--ulimit",
            "fsize=20000000",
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
        name = f"dev-team-{uuid.uuid4().hex[:12]}"
        started = time.perf_counter()
        code, output, timed_out = _run_group(
            self.command(workspace, language, name), cwd=None, env=None, timeout=self.timeout
        )
        if timed_out:
            # Killing the docker client does not stop the container; stop it by name.
            subprocess.run(  # noqa: S603
                ["docker", "kill", name],  # noqa: S607
                capture_output=True,
                check=False,
                timeout=30,
            )
            return TestResult(
                False, -1, f"TIMEOUT after {self.timeout}s", time.perf_counter() - started
            )
        return TestResult(
            _judge(code, output, language), code, _tail(output), time.perf_counter() - started
        )
