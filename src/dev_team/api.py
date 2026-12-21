"""Review screen for releases.

Reviewers sign in with HTTP Basic (``APPROVERS`` holds ``name:token`` pairs) and read every file
of a release, the brief and the test result before approving or rejecting it. ``/api/approvals``
offers the same decisions as JSON with a bearer token. Each file shown is checked against the
hash in the release (see ``review.py``), so a file edited or swapped after the build is flagged on
the page, and ``deploy`` refuses it anyway. Failed sign-ins are throttled per client address.

(No ``from __future__ import annotations``: FastAPI resolves the route dependencies at runtime.)
"""

import os

from fastapi import Depends, FastAPI

from teamcore import ApprovalStore, RateLimiter, SQLRateLimiter, configure, ping
from teamcore.web import (
    AuthThrottle,
    Reviewers,
    approvals_router,
    health_router,
    rate_limit,
    service_app,
)

from .review import MAX_SHOWN, render_release
from .settings import engine

__all__ = ["MAX_SHOWN", "app_from_env", "create_app", "render_release"]


def create_app(
    approvals: ApprovalStore,
    reviewers: Reviewers,
    limiter: RateLimiter,
    *,
    throttle: AuthThrottle | None = None,
) -> FastAPI:
    app = service_app("dev-team", "0.3.0", closing=[approvals.engine])
    app.include_router(health_router({"database": lambda: ping(approvals.engine)}))
    app.include_router(
        approvals_router(
            approvals,
            reviewers,
            kinds=["release"],
            renderers={"release": render_release},
            title="Release reviews",
            throttle=throttle,
        ),
        dependencies=[Depends(rate_limit(limiter))],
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
    return create_app(
        ApprovalStore(shared),
        reviewers,
        SQLRateLimiter(shared, limit=limit),
        throttle=AuthThrottle(SQLRateLimiter(shared, limit=10, window=300)),
    )
