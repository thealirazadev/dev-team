"""Deploying a reviewed release.

``deploy`` refuses unless a person approved this release, the approval has not been used, and
every file still matches the hash that was approved. The files are read once, as regular files
(never through a link), checked against the approved hashes, and the deployer writes exactly those
bytes: nothing on disk can change between the check and the deploy. Deployers write to a folder,
commit to a new local git branch, or push a branch to GitHub and open a pull request. None of them
merges: merging stays with your normal review process and branch protection.
"""

from __future__ import annotations

import asyncio
import base64
import os
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Protocol

import httpx

from teamcore import ApprovalStore, IntegrationError, NotApproved
from teamcore.http import request

from .pipeline import Release
from .workspace import UnsafeFile, read_regular, sha256

Files = Mapping[str, bytes]
# The clone's hooks never run: tools they start (lint-staged, husky, pre-commit) read settings
# from the working tree, where the model-written files now are, and would run them on this machine.
NO_HOOKS = ("-c", "core.hooksPath=/dev/null")


class Deployer(Protocol):
    def deploy(self, release: Release, files: Files) -> str: ...


def approved_files(release: Release) -> dict[str, bytes]:
    """The release's files exactly as approved, or NotApproved if any is missing, has changed,
    or has become a link."""
    root = Path(release.workspace)
    files: dict[str, bytes] = {}
    for path, digest in sorted(release.files.items()):
        try:
            data = read_regular(root, path)
        except UnsafeFile as exc:
            raise NotApproved(f"{exc}; build and review again") from exc
        if data is None or sha256(data) != digest:
            raise NotApproved(f"{path} changed after review; build and review again")
        files[path] = data
    return files


def deploy(approvals: ApprovalStore, request_id: str, deployer: Deployer) -> str:
    request = approvals.get(request_id)
    if request.kind != "release":
        raise NotApproved(f"{request_id} is not a release")
    release = Release.model_validate(request.payload)
    files = approved_files(release)  # checked and held in memory from here on
    approvals.consume(request_id, release)
    return deployer.deploy(release, files)


class DirectoryDeployer:
    def __init__(self, target: str | Path) -> None:
        self.target = Path(target).resolve()

    def deploy(self, release: Release, files: Files) -> str:
        for path, data in files.items():
            destination = self.target / path
            inside = [p for p in destination.parents if p.is_relative_to(self.target)]
            if any(p.is_symlink() for p in (destination, *inside) if p != self.target):
                raise ValueError(f"{path}: a link is in the way at the target")
            if not destination.resolve().is_relative_to(self.target):  # pragma: no cover
                raise ValueError(f"{path} escapes the target")
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(data)
        return f"copied {len(files)} files to {self.target}"


class GitBranchDeployer:
    """Commits the release to ``<prefix><run id>`` in a local repository. Does not push."""

    def __init__(self, repo: str | Path, prefix: str = "release/") -> None:
        self.repo = Path(repo).resolve()
        self.prefix = prefix

    def _git(self, *args: str) -> str:
        return subprocess.run(  # noqa: S603
            ["git", "-C", str(self.repo), *NO_HOOKS, *args],  # noqa: S607
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def deploy(self, release: Release, files: Files) -> str:
        branch = f"{self.prefix}{release.run_id}"
        self._git("switch", "-c", branch)
        DirectoryDeployer(self.repo).deploy(release, files)
        self._git("add", "--", *files)
        # Only the release's paths: anything else already staged in the clone stays out of it.
        message = f"Release {release.run_id}\n\n{release.brief[:500]}"
        self._git("commit", "-m", message, "--", *files)
        return f"committed {len(files)} files on {branch} in {self.repo}"


class GitHubPRDeployer:
    """Pushes the release to a new branch and opens a pull request against ``base``.

    ``repo`` is a local clone of ``owner/name``. The branch starts from the remote's current
    ``base``, so the pull request shows only this release's changes. The token (a fine-grained
    token with contents and pull-request write access to that one repository) goes to git as an
    environment-only header, never into ``.git/config``, the remote URL or a process argument.
    """

    def __init__(
        self,
        repo: str | Path,
        github_repo: str,
        token: str,
        *,
        base: str = "main",
        prefix: str = "release/",
        draft: bool = True,
        push_url: str | None = None,
        api_url: str = "https://api.github.com",
        author: tuple[str, str] | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if github_repo.count("/") != 1 or not token:
            raise ValueError("need github_repo as owner/name and a token")
        self.repo = Path(repo).resolve()
        self.github_repo, self.token, self.base = github_repo, token, base
        self.prefix, self.draft = prefix, draft
        self.push_url = push_url or f"https://github.com/{github_repo}.git"
        self.api_url = api_url.rstrip("/")
        self.author = author
        self._client = client

    def _env(self) -> dict[str, str]:
        env = dict(os.environ)
        if self.push_url.startswith("https://"):
            basic = base64.b64encode(f"x-access-token:{self.token}".encode()).decode()
            env |= {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": f"http.{self.push_url.rsplit('/', 2)[0]}/.extraheader",
                "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {basic}",
                "GIT_TERMINAL_PROMPT": "0",
            }
        if self.author:
            name, email = self.author
            env |= {
                "GIT_AUTHOR_NAME": name,
                "GIT_AUTHOR_EMAIL": email,
                "GIT_COMMITTER_NAME": name,
                "GIT_COMMITTER_EMAIL": email,
            }
        return env

    def _git(self, *args: str) -> str:
        completed = subprocess.run(  # noqa: S603
            ["git", "-C", str(self.repo), *NO_HOOKS, *args],  # noqa: S607
            capture_output=True,
            text=True,
            env=self._env(),
            check=False,
        )
        if completed.returncode != 0:
            # git can echo the remote URL; never the token, which only lives in the environment.
            raise IntegrationError(
                "git", f"git {args[0]} failed: {completed.stderr.strip()[-500:]}"
            )
        return completed.stdout.strip()

    def deploy(self, release: Release, files: Files) -> str:
        branch = f"{self.prefix}{release.run_id}"
        self._git("fetch", "--quiet", self.push_url, self.base)
        self._git("switch", "--quiet", "-c", branch, "FETCH_HEAD")
        DirectoryDeployer(self.repo).deploy(release, files)
        self._git("add", "--", *files)
        # The brief's first non-blank line; an empty brief must not fail after the push.
        first = next((line.strip() for line in release.brief.splitlines() if line.strip()), "")
        title = f"Release {release.run_id}: {first[:60]}" if first else f"Release {release.run_id}"
        message = f"{title}\n\n{release.brief[:2000]}"
        self._git("commit", "--quiet", "-m", message, "--", *files)  # never other staged work
        self._git("push", "--quiet", self.push_url, f"{branch}:{branch}")
        url = asyncio.run(self._open_pr(branch, title, release))
        return f"opened {url}"

    async def _open_pr(self, branch: str, title: str, release: Release) -> str:
        body = (
            f"{release.brief}\n\n---\nTests: {release.test_summary}\n\n"
            "Files (sha256 as approved):\n"
            + "\n".join(f"- `{path}` {digest[:12]}" for path, digest in release.files.items())
        )
        client = self._client or httpx.AsyncClient(timeout=30)
        try:
            response = await request(
                client,
                "POST",
                f"{self.api_url}/repos/{self.github_repo}/pulls",
                service="github",
                headers={
                    "Authorization": f"Bearer {self.token}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
                json={
                    "title": title,
                    "head": branch,
                    "base": self.base,
                    "body": body,
                    "draft": self.draft,
                },
            )
        except IntegrationError as exc:
            raise IntegrationError(
                "github", f"branch {branch} was pushed but the pull request failed: {exc}"
            ) from exc
        finally:
            if self._client is None:
                await client.aclose()
        return str(response.json()["html_url"])
