"""``dev-team build|review|show|approve|reject|deploy|eval``.

Environment: ``LLM_*`` for the model, ``DEV_WORKDIR`` (default var/dev) for workspaces and the
approval database. ``build --docker`` runs tests in the sandbox image (see sandbox.Dockerfile).
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

from teamcore import ApprovalStatus, ApprovalStore, JSONLExporter, LLMSettings, Tracer

from .deploy import Deployer, DirectoryDeployer, GitBranchDeployer, deploy
from .pipeline import DevTeam, Release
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
    sub.add_parser("eval", help="run the offline eval set (runs real pytest)")
    args = parser.parse_args(argv)

    if args.command == "eval":
        from .evaluation import THRESHOLDS, evaluate

        report = asyncio.run(evaluate())
        print(report.render())
        failures = report.failures(THRESHOLDS)
        for failure in failures:
            print(f"FAIL {failure}", file=sys.stderr)
        return 1 if failures else 0

    workdir = Path(os.environ.get("DEV_WORKDIR", "var/dev"))
    with ApprovalStore(workdir / "approvals.db") as approvals:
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
            release = Release.model_validate(approvals.get(args.request_id).payload)
            for path in release.files:
                text = (Path(release.workspace) / path).read_text(encoding="utf-8")
                print(f"===== {path}\n{text}")
            print(f"tests: {release.test_summary}")
        elif args.command in ("approve", "reject"):
            approvals.decide(
                args.request_id, approved=args.command == "approve", by=args.by, note=args.note
            )
            print(f"{args.command}d {args.request_id}")
        elif args.command == "deploy":
            deployer: Deployer = (
                DirectoryDeployer(args.to) if args.to else GitBranchDeployer(args.git)
            )
            print(deploy(approvals, args.request_id, deployer))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
