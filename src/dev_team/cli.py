"""The ``dev-team`` command line: build, review, show, approve, reject, deploy, serve,
eval, db.

Environment (see .env.example): ``LLM_*`` for the model; ``DEV_WORKDIR`` (default var/dev) for
workspaces; ``DATABASE_URL`` for the approvals (default SQLite in the workdir); ``GITHUB_TOKEN``
for ``deploy --github``; ``APPROVERS`` for ``serve``. ``build --docker`` runs tests in the sandbox
image (see sandbox.Dockerfile).
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from teamcore import (
    ApprovalStatus,
    ApprovalStore,
    JSONLExporter,
    LLMSettings,
    Tracer,
    configure,
    schema,
)

from . import settings
from .deploy import Deployer, DirectoryDeployer, GitBranchDeployer, deploy
from .pipeline import DevTeam
from .review import render_release
from .runner import DockerRunner, LocalRunner, Runner


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="dev-team")
    sub = parser.add_subparsers(dest="command", required=True)
    build = sub.add_parser("build", help="plan, build and test a brief (deploys nothing)")
    build.add_argument("brief", help="the brief, or @path to read it from a file")
    build.add_argument("--docker", action="store_true", help="run tests in the sandbox image")
    sub.add_parser("review", help="list releases waiting for review")
    show = sub.add_parser("show", help="print every file in a release")
    show.add_argument("request_id")
    for name in ("approve", "reject"):
        p = sub.add_parser(name)
        p.add_argument("request_id")
        p.add_argument("--by", required=True)
        p.add_argument("--note")
    dep = sub.add_parser("deploy", help="deploy an approved release")
    dep.add_argument("request_id")
    target = dep.add_mutually_exclusive_group(required=True)
    target.add_argument("--to", type=Path, help="copy files into this folder")
    target.add_argument("--git", type=Path, help="commit to a new branch in this repository")
    target.add_argument("--github", metavar="OWNER/NAME", help="push a branch and open a PR")
    dep.add_argument("--repo", type=Path, default=Path("."), help="local clone for --github")
    dep.add_argument("--base", default="main", help="base branch for --github")
    serve = sub.add_parser("serve", help="review screen")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument("--workers", type=int, default=1)
    sub.add_parser("eval", help="run the offline eval set (runs real pytest)")
    schema.add_cli(sub)
    args = parser.parse_args(argv)

    if args.command == "eval":
        from .evaluation import THRESHOLDS, evaluate

        report = asyncio.run(evaluate())
        print(report.render())
        failures = report.failures(THRESHOLDS)
        for failure in failures:
            print(f"FAIL {failure}", file=sys.stderr)
        return 1 if failures else 0

    if args.command == "serve":
        import uvicorn

        uvicorn.run(
            "dev_team.api:app_from_env",
            factory=True,
            host=args.host,
            port=args.port,
            workers=args.workers,
            proxy_headers=True,
        )
        return 0

    if args.command == "db":
        engine = settings.engine()
        try:
            return schema.run_cli(args, engine, (schema.CORE,))
        finally:
            engine.dispose()

    configure("dev-team")
    workdir = settings.workdir()
    engine = settings.engine()
    try:
        with ApprovalStore(engine) as approvals:
            if args.command == "build":
                brief = args.brief
                if brief.startswith("@"):
                    brief = Path(brief[1:]).read_text(encoding="utf-8")
                runner: Runner = DockerRunner() if args.docker else LocalRunner()
                team = DevTeam(
                    LLMSettings.from_env().build(),
                    runner,
                    approvals,
                    workdir / "runs",
                    tracer=Tracer(JSONLExporter(workdir / "traces.jsonl"), service="dev-team"),
                )
                result = asyncio.run(team.build(brief))
                print(f"{result.status}  run {result.run_id}  fix tries {result.tries}")
                for note in result.notes:
                    print(f"  note: {note}")
                if result.test and not result.test.passed:
                    print(result.test.output)
                if result.approval_id:
                    print(f"review with: dev-team show {result.approval_id}")
                return 0 if result.status == "awaiting_review" else 1
            if args.command == "review":
                for r in approvals.list_requests("release", ApprovalStatus.PENDING):
                    print(f"{r.id}  {r.subject}  ({len(r.payload['files'])} files)")
            elif args.command == "show":
                for label, text in render_release(approvals.get(args.request_id).payload):
                    print(f"===== {label}\n{text}")
            elif args.command in ("approve", "reject"):
                approvals.decide(
                    args.request_id, approved=args.command == "approve", by=args.by, note=args.note
                )
                print(f"{args.command}d {args.request_id}")
            elif args.command == "deploy":
                deployer: Deployer
                if args.to:
                    deployer = DirectoryDeployer(args.to)
                elif args.git:
                    deployer = GitBranchDeployer(args.git)
                else:
                    deployer = settings.github_deployer(args.repo, args.github, args.base)
                print(deploy(approvals, args.request_id, deployer))
    finally:
        engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
