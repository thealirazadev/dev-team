"""Review screen for releases.

Reviewers sign in with HTTP Basic (``APPROVERS`` holds ``name:token`` pairs) and read every file
of a release, the brief and the test result before approving or rejecting it. ``/api/approvals``
offers the same decisions as JSON with a bearer token. Each file shown is checked against the
hash in the release, so a file edited after the build is flagged on the page, and ``deploy``
refuses it anyway.

(No ``from __future__ import annotations``: FastAPI resolves the route dependencies at runtime.)
"""

import hashlib
import os
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI

from teamcore import ApprovalStore, RateLimiter, SQLRateLimiter, configure, ping
from teamcore.web import Reviewers, approvals_router, client_key, harden, health_router, rate_limit

from .settings import engine

MAX_SHOWN = 40_000


def render_release(payload: Mapping[str, Any]) -> Iterable[tuple[str, str]]:
    yield "Brief", str(payload.get("brief", ""))
    yield "Language", str(payload.get("language", "python"))
    yield "Tests", str(payload.get("test_summary", ""))
    root = Path(str(payload.get("workspace", "")))
    files: dict[str, str] = dict(payload.get("files") or {})
    for path, digest in sorted(files.items()):
        target = (root / path).resolve()
        if not target.is_relative_to(root.resolve()) or not target.is_file():
            yield path, "(missing from the workspace: deploy will refuse this release)"
            continue
        text = target.read_text(encoding="utf-8", errors="replace")
        if hashlib.sha256(text.encode()).hexdigest() != digest:
            yield path, "(CHANGED since the build: deploy will refuse this release)\n\n" + text
            continue
        yield path, text if len(text) <= MAX_SHOWN else text[:MAX_SHOWN] + "\n...(truncated)"


def create_app(approvals: ApprovalStore, reviewers: Reviewers, limiter: RateLimiter) -> FastAPI:
    app = FastAPI(title="dev-team", version="0.2.0")
    harden(app)
    app.include_router(health_router({"database": lambda: ping(approvals.engine)}))
    app.include_router(
        approvals_router(
            approvals,
            reviewers,
            kinds=["release"],
            renderers={"release": render_release},
            title="Release reviews",
        ),
        dependencies=[Depends(rate_limit(limiter, client_key))],
    )
    return app


def app_from_env() -> FastAPI:
    """Uvicorn factory: each worker builds its own engine and telemetry."""
    configure("dev-team")
    reviewers = Reviewers.from_env()
    if not reviewers:
        raise RuntimeError("APPROVERS is not set (name:token pairs, tokens of 16+ characters)")
    shared = engine()
    limit = int(os.environ.get("DEV_RATE_LIMIT", "120"))
    return create_app(ApprovalStore(shared), reviewers, SQLRateLimiter(shared, limit=limit))
