"""Runtime settings from the environment. Tokens can also come from ``<NAME>_FILE``."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

from sqlalchemy import Engine

from teamcore import make_engine, secret

from .deploy import GitHubPRDeployer


def _env(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def workdir(env: Mapping[str, str] | None = None) -> Path:
    return Path(_env(env).get("DEV_WORKDIR", "var/dev"))


def database(env: Mapping[str, str] | None = None) -> str:
    """``DATABASE_URL`` (Postgres when several people review), else SQLite in the workdir."""
    env = _env(env)
    url = secret("DATABASE_URL", env)
    if url:
        return url
    root = workdir(env)
    root.mkdir(parents=True, exist_ok=True)
    return str(root / "approvals.db")


def engine(env: Mapping[str, str] | None = None) -> Engine:
    return make_engine(database(env))


def github_deployer(
    repo: Path, github_repo: str, base: str, env: Mapping[str, str] | None = None
) -> GitHubPRDeployer:
    env = _env(env)
    token = secret("GITHUB_TOKEN", env)
    if not token:
        raise SystemExit("set GITHUB_TOKEN to a token with contents and pull request write access")
    author = None
    if name := env.get("DEV_GIT_AUTHOR_NAME"):
        author = (name, env.get("DEV_GIT_AUTHOR_EMAIL", ""))
    return GitHubPRDeployer(
        repo,
        github_repo,
        token,
        base=base,
        draft=env.get("DEV_PR_DRAFT", "1") != "0",
        author=author,
    )
