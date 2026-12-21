"""Deploying a reviewed release.

``deploy`` refuses unless a person approved this release, the approval has not been used, and
every file still matches the hash that was approved. Deployers write to a folder, commit to a new
local git branch, or push a branch to GitHub and open a pull request. None of them merges:
merging stays with your normal review process and branch protection.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import shutil
import subprocess
from pathlib import Path
from typing import Protocol

import httpx

from teamcore import ApprovalStore, IntegrationError, NotApproved
from teamcore.http import request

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
            ["git", "-C", str(self.repo), *args],  # noqa: S607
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

    def deploy(self, release: Release, source: Path) -> str:
        branch = f"{self.prefix}{release.run_id}"
        self._git("fetch", "--quiet", self.push_url, self.base)
        self._git("switch", "--quiet", "-c", branch, "FETCH_HEAD")
        DirectoryDeployer(self.repo).deploy(release, source)
        self._git("add", "--", *release.files)
        title = f"Release {release.run_id}: {release.brief.splitlines()[0][:60]}"
        self._git("commit", "--quiet", "-m", f"{title}\n\n{release.brief[:2000]}")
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
