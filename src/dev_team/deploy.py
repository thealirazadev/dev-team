"""Deploying a reviewed release.

``deploy`` refuses unless a person approved this release, the approval has not been used, and
every file still matches the hash that was approved. The built-in deployers write to a folder or
commit to a new local git branch; pushing and merging stay with your normal review process.
"""

from __future__ import annotations

import hashlib
import shutil
import subprocess
from pathlib import Path
from typing import Protocol

from teamcore import ApprovalStore, NotApproved

from .pipeline import Release


class Deployer(Protocol):
    def deploy(self, release: Release, source: Path) -> str: ...


def _digest(root: Path, paths: list[str]) -> dict[str, str]:
    return {
        p: hashlib.sha256((root / p).read_text(encoding="utf-8").encode()).hexdigest()
        for p in sorted(paths)
        if (root / p).is_file()
    }


def deploy(approvals: ApprovalStore, request_id: str, deployer: Deployer) -> str:
    request = approvals.get(request_id)
    if request.kind != "release":
        raise NotApproved(f"{request_id} is not a release")
    release = Release.model_validate(request.payload)
    source = Path(release.workspace)
    if _digest(source, list(release.files)) != release.files:
        raise NotApproved("files changed after review; build and review again")
    approvals.consume(request_id, release)
    return deployer.deploy(release, source)


class DirectoryDeployer:
    def __init__(self, target: str | Path) -> None:
        self.target = Path(target).resolve()

    def deploy(self, release: Release, source: Path) -> str:
        for path in release.files:
            destination = (self.target / path).resolve()
            if not destination.is_relative_to(self.target):  # pragma: no cover - paths are checked
                raise ValueError(f"{path} escapes the target")
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source / path, destination)
        return f"copied {len(release.files)} files to {self.target}"


class GitBranchDeployer:
    """Commits the release to ``<prefix><run id>`` in a local repository. Does not push."""

    def __init__(self, repo: str | Path, prefix: str = "release/") -> None:
        self.repo = Path(repo).resolve()
        self.prefix = prefix

    def _git(self, *args: str) -> str:
        return subprocess.run(  # noqa: S603
            ["git", "-C", str(self.repo), *args],  # noqa: S607
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def deploy(self, release: Release, source: Path) -> str:
        branch = f"{self.prefix}{release.run_id}"
        self._git("switch", "-c", branch)
        DirectoryDeployer(self.repo).deploy(release, source)
        self._git("add", "--", *release.files)
        self._git("commit", "-m", f"Release {release.run_id}\n\n{release.brief[:500]}")
        return f"committed {len(release.files)} files on {branch} in {self.repo}"
