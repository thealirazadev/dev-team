"""Running generated tests.

``LocalRunner`` runs pytest in a subprocess with a scrubbed environment (no API keys or tokens
leak in), a wall-clock timeout, and CPU, memory and file-size limits. It is not a security
boundary. For code from a model in production, use ``DockerRunner``: no network, read-only root,
capped memory and process count, and the workspace as the only writable mount.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


@dataclass(frozen=True)
class TestResult:
    passed: bool
    exit_code: int
    output: str
    seconds: float

    __test__ = False  # not a pytest test class


class Runner(Protocol):
    def run(self, workspace: Path) -> TestResult: ...


def _tail(text: str, limit: int = 6000) -> str:
    return text if len(text) <= limit else "...(truncated)...\n" + text[-limit:]


def _limits(cpu_seconds: int, memory_bytes: int) -> None:  # pragma: no cover - runs in the child
    import resource

    resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds))
    resource.setrlimit(resource.RLIMIT_AS, (memory_bytes, memory_bytes))
    resource.setrlimit(resource.RLIMIT_FSIZE, (20_000_000, 20_000_000))


class LocalRunner:
    def __init__(self, timeout: float = 120, cpu_seconds: int = 120, memory_mb: int = 1024) -> None:
        self.timeout = timeout
        self.cpu_seconds = cpu_seconds
        self.memory_bytes = memory_mb * 1024 * 1024

    def command(self) -> list[str]:
        return [sys.executable, "-m", "pytest", "-q", "-x", "--no-header", "-p", "no:cacheprovider"]

    def run(self, workspace: Path) -> TestResult:
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(workspace),
            "PYTHONPATH": str(workspace),
            "PYTHONDONTWRITEBYTECODE": "1",
            "LANG": "C.UTF-8",
        }
        started = time.perf_counter()
        try:
            completed = subprocess.run(  # noqa: S603 - fixed argv, no shell
                self.command(),
                cwd=workspace,
                env=env,
                capture_output=True,
                text=True,
                timeout=self.timeout,
                preexec_fn=(lambda: _limits(self.cpu_seconds, self.memory_bytes))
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
        return TestResult(
            completed.returncode == 0,
            completed.returncode,
            _tail(completed.stdout + completed.stderr),
            time.perf_counter() - started,
        )


class DockerRunner:
    """Runs tests in ``image``, which must already contain pytest (see sandbox.Dockerfile): the
    container has no network, so nothing can be installed at test time."""

    def __init__(
        self,
        image: str = "dev-team-sandbox:latest",
        timeout: float = 300,
        memory: str = "1g",
        pids: int = 256,
    ) -> None:
        self.image, self.timeout, self.memory, self.pids = image, timeout, memory, pids

    def command(self, workspace: Path) -> list[str]:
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
            "-e",
            "PYTHONPATH=/work",
            "-e",
            "PYTHONDONTWRITEBYTECODE=1",
            self.image,
            "python",
            "-m",
            "pytest",
            "-q",
            "-x",
            "-p",
            "no:cacheprovider",
        ]

    def run(self, workspace: Path) -> TestResult:  # pragma: no cover - needs docker
        started = time.perf_counter()
        try:
            completed = subprocess.run(  # noqa: S603
                self.command(workspace),
                capture_output=True,
                text=True,
                timeout=self.timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return TestResult(
                False, -1, f"TIMEOUT after {self.timeout}s", time.perf_counter() - started
            )
        return TestResult(
            completed.returncode == 0,
            completed.returncode,
            _tail(completed.stdout + completed.stderr),
            time.perf_counter() - started,
        )
