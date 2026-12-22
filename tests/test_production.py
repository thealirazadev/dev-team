"""Node projects, the Docker sandbox (when an image is available), GitHub pull request deploys
against a real git remote, the review screen and settings."""

import base64
import json
import os
import re
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from dev_team import api, cli, settings
from dev_team.deploy import GitHubPRDeployer, deploy
from dev_team.pipeline import Release
from dev_team.runner import NODE_PATTERNS, PYTEST_ARGS, DockerRunner, LocalRunner, summarize
from dev_team.workspace import FileSpec, Language, Owner, Plan, PlanRejected, validate_plan
from teamcore import ApprovalStatus, ApprovalStore, IntegrationError, MemoryRateLimiter, NotApproved
from teamcore.web import Reviewers

TOKEN = "ar-review-token-123456"
SANDBOX = os.environ.get("DEV_TEAM_SANDBOX_IMAGE", "")
NODE = shutil.which("node")

ADD = "export function add(a, b) {\n  return a + b;\n}\n"
ADD_TEST = (
    'import test from "node:test";\nimport assert from "node:assert/strict";\n'
    'import { add } from "../src/add.mjs";\n\n'
    'test("adds", () => assert.equal(add(2, 3), 5));\n'
    'test("adds negatives", () => assert.equal(add(-2, -3), -5));\n'
)


def node_project(root: Path, test: str = ADD_TEST) -> Path:
    (root / "src").mkdir(parents=True, exist_ok=True)
    (root / "tests").mkdir(exist_ok=True)
    (root / "src" / "add.mjs").write_text(ADD)
    (root / "tests" / "add.test.mjs").write_text(test)
    return root


# ---------------------------------------------------------------- Node projects


def test_node_plans_follow_node_rules() -> None:
    def plan(*files: tuple[str, Owner]) -> Plan:
        return Plan(
            summary="adder",
            language=Language.NODE,
            files=[FileSpec(path=p, purpose="x", owner=o) for p, o in files],
        )

    validate_plan(plan(("src/add.mjs", Owner.BACKEND), ("tests/add.test.mjs", Owner.TESTS)))
    with pytest.raises(PlanRejected, match=r"\*\.test\.js"):
        validate_plan(plan(("src/add.mjs", Owner.BACKEND), ("tests/test_add.py", Owner.TESTS)))
    with pytest.raises(PlanRejected, match="only QA"):
        validate_plan(plan(("tests/helper.mjs", Owner.BACKEND), ("tests/a.test.js", Owner.TESTS)))


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_local_runner_runs_node_tests(tmp_path: Path) -> None:
    runner = LocalRunner(timeout=60)
    good = runner.run(node_project(tmp_path / "good"), Language.NODE)
    assert good.passed, good.output
    assert summarize(good.output, Language.NODE) == "2 tests, 2 pass, 0 fail"
    failing = ADD_TEST.replace("5));\ntest", "6));\ntest")
    bad = runner.run(node_project(tmp_path / "bad", failing), Language.NODE)
    assert not bad.passed and "1 fail" in summarize(bad.output, Language.NODE)
    empty = tmp_path / "empty"
    (empty / "src").mkdir(parents=True)
    nothing = runner.run(empty, Language.NODE)
    assert nothing.exit_code == 0 and not nothing.passed  # no tests is not a pass
    # Code that ends the process on import leaves the file "passing" with no test run.
    quitter = node_project(tmp_path / "quitter", failing)
    (quitter / "src" / "add.mjs").write_text(ADD + "process.exit(0);\n")
    quit_early = runner.run(quitter, Language.NODE)
    assert quit_early.exit_code == 0 and not quit_early.passed, quit_early.output
    (quitter / "src" / "add.mjs").write_text(ADD)
    (quitter / "tests" / "add.test.mjs").write_text(ADD_TEST)
    (quitter / "tests" / "nothing.test.mjs").write_text("// no tests here\n")
    assert not runner.run(quitter, Language.NODE).passed  # an empty test file is not a pass
    leak = node_project(
        tmp_path / "env",
        'import test from "node:test";\nimport assert from "node:assert/strict";\n'
        'test("no secrets", () => assert.equal(process.env.OPENAI_API_KEY, undefined));\n',
    )
    os.environ["OPENAI_API_KEY"] = "sk-test"
    try:
        assert runner.run(leak, Language.NODE).passed
    finally:
        del os.environ["OPENAI_API_KEY"]


def test_summaries() -> None:
    assert summarize("..\n2 passed in 0.1s\n") == "2 passed in 0.1s"
    assert summarize("") == ""
    assert summarize("no counts here", Language.NODE) == "no counts here"


def test_docker_commands_per_language(tmp_path: Path) -> None:
    runner = DockerRunner(memory="512m")
    node = runner.command(tmp_path, Language.NODE)
    assert node[node.index("--network") + 1] == "none"
    assert "NODE_OPTIONS=--max-old-space-size=384" in node
    assert node[-6:] == ["node", "--test", "--test-reporter=spec", *NODE_PATTERNS]
    python = runner.command(tmp_path)
    assert python[-len(PYTEST_ARGS) - 3 :] == ["python", *PYTEST_ARGS, "-o", "pythonpath=/work"]
    assert "NODE_OPTIONS=--max-old-space-size=896" in DockerRunner(memory="1g").command(
        tmp_path, Language.NODE
    )


@pytest.mark.skipif(not SANDBOX, reason="DEV_TEAM_SANDBOX_IMAGE not set")
def test_docker_sandbox(tmp_path: Path) -> None:
    """Runs in CI after the sandbox image is built: real tests, no network, both toolchains."""
    runner = DockerRunner(image=SANDBOX, timeout=120)
    work = tmp_path / "py"
    (work / "tests").mkdir(parents=True)
    (work / "calc.py").write_text("def double(x):\n    return 2 * x\n")
    (work / "tests" / "test_calc.py").write_text(
        "import socket\n\nimport pytest\n\nfrom calc import double\n\n"
        "def test_double():\n    assert double(4) == 8\n\n"
        "def test_no_network():\n"
        "    with pytest.raises(OSError):\n"
        "        socket.create_connection(('1.1.1.1', 53), timeout=3)\n"
    )
    os.chmod(work, 0o777)  # the sandbox user is uid 10001
    result = runner.run(work)
    assert result.passed, result.output
    node = node_project(tmp_path / "node")
    os.chmod(node, 0o777)
    result = runner.run(node, Language.NODE)
    assert result.passed, result.output


# ---------------------------------------------------------------- GitHub pull requests


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def remote(tmp_path: Path) -> Iterator[tuple[Path, Path]]:
    """A bare 'GitHub' remote with one commit on main, and a stale local clone of it."""
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--quiet", "--bare", "-b", "main", str(bare)], check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", "--quiet", str(bare), str(seed)], check=True)
    for key, value in (("user.name", "Seed"), ("user.email", "seed@example.test")):
        git(seed, "config", key, value)
    (seed / "README.md").write_text("hello\n")
    git(seed, "add", ".")
    git(seed, "commit", "--quiet", "-m", "first")
    git(seed, "push", "--quiet", "origin", "main")
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "--quiet", str(bare), str(clone)], check=True)
    for key, value in (("user.name", "Clone"), ("user.email", "clone@example.test")):
        git(clone, "config", key, value)
    (seed / "CHANGELOG.md").write_text("newer\n")  # the remote moves on after the clone
    git(seed, "add", ".")
    git(seed, "commit", "--quiet", "-m", "second")
    git(seed, "push", "--quiet", "origin", "main")
    yield bare, clone


def release(
    tmp_path: Path, approvals: ApprovalStore, brief: str = "Slugify helper\n\nLowercase a string."
) -> tuple[str, Release]:
    work = tmp_path / "run"
    (work / "slugs").mkdir(parents=True)
    (work / "slugs" / "__init__.py").write_text("def slugify(s):\n    return s.lower()\n")
    import hashlib

    files = {
        "slugs/__init__.py": hashlib.sha256(
            (work / "slugs" / "__init__.py").read_text().encode()
        ).hexdigest()
    }
    rel = Release(
        run_id="abc123",
        brief=brief,
        workspace=str(work),
        files=files,
        test_summary="3 passed",
    )
    request = approvals.request("release", "run abc123", rel)
    return request.id, rel


@respx.mock
def test_github_deploy_pushes_a_branch_and_opens_a_pr(
    tmp_path: Path, remote: tuple[Path, Path]
) -> None:
    bare, clone = remote
    pulls = respx.post("https://api.github.com/repos/ar/demo/pulls").mock(
        return_value=httpx.Response(201, json={"html_url": "https://github.com/ar/demo/pull/7"})
    )
    with ApprovalStore() as approvals:
        request_id, _ = release(tmp_path, approvals)
        deployer = GitHubPRDeployer(
            clone, "ar/demo", "ghs_token", push_url=str(bare), author=("Ali Raza", "a@example.test")
        )
        with pytest.raises(NotApproved):
            deploy(approvals, request_id, deployer)
        approvals.decide(request_id, approved=True, by="ar")
        for hook in ("pre-commit", "post-checkout", "pre-push"):
            script = clone / ".git" / "hooks" / hook
            script.write_text(f"#!/bin/sh\ntouch {tmp_path / 'hook-ran'}\n")
            script.chmod(0o755)
        (clone / "notes.txt").write_text("work in progress\n")
        git(clone, "add", "notes.txt")  # staged in the clone, not part of the release
        assert deploy(approvals, request_id, deployer) == "opened https://github.com/ar/demo/pull/7"
        with pytest.raises(NotApproved):  # an approval deploys once
            deploy(approvals, request_id, deployer)
    log = git(bare, "log", "--format=%an|%s", "release/abc123")
    assert log.splitlines()[0] == "Ali Raza|Release abc123: Slugify helper"
    assert git(bare, "show", "release/abc123:CHANGELOG.md") == "newer"  # based on the remote main
    assert "slugify" in git(bare, "show", "release/abc123:slugs/__init__.py")
    pushed = git(bare, "ls-tree", "-r", "--name-only", "release/abc123").split()
    assert "notes.txt" not in pushed and not (tmp_path / "hook-ran").exists()
    body = json.loads(pulls.calls[0].request.content)
    assert (body["head"], body["base"], body["draft"]) == ("release/abc123", "main", True)
    assert "`slugs/__init__.py`" in body["body"] and "3 passed" in body["body"]
    assert pulls.calls[0].request.headers["authorization"] == "Bearer ghs_token"
    assert "ghs_token" not in (clone / ".git" / "config").read_text()


@respx.mock
def test_github_pr_failure_names_the_pushed_branch(
    tmp_path: Path, remote: tuple[Path, Path]
) -> None:
    bare, clone = remote
    respx.post("https://api.github.com/repos/ar/demo/pulls").mock(
        return_value=httpx.Response(422, json={"message": "Validation Failed"})
    )
    with ApprovalStore() as approvals:
        request_id, _ = release(tmp_path, approvals)
        approvals.decide(request_id, approved=True, by="ar")
        deployer = GitHubPRDeployer(clone, "ar/demo", "t", push_url=str(bare))
        with pytest.raises(IntegrationError, match=r"release/abc123 was pushed.*422"):
            deploy(approvals, request_id, deployer)


@respx.mock
@pytest.mark.parametrize("brief", ["", "\n\n  \nSlugify helper"])
def test_github_deploy_titles_any_brief(
    tmp_path: Path, remote: tuple[Path, Path], brief: str
) -> None:
    bare, clone = remote
    pulls = respx.post("https://api.github.com/repos/ar/demo/pulls").mock(
        return_value=httpx.Response(201, json={"html_url": "https://github.com/ar/demo/pull/8"})
    )
    with ApprovalStore() as approvals:
        request_id, _ = release(tmp_path, approvals, brief)
        approvals.decide(request_id, approved=True, by="ar")
        deployer = GitHubPRDeployer(clone, "ar/demo", "t", push_url=str(bare))
        assert deploy(approvals, request_id, deployer).endswith("/pull/8")
    title = json.loads(pulls.calls[0].request.content)["title"]
    assert title == ("Release abc123: Slugify helper" if brief else "Release abc123")


def test_github_deployer_settings_and_git_errors(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        GitHubPRDeployer(tmp_path, "no-slash", "t")
    deployer = GitHubPRDeployer(tmp_path, "ar/demo", "secret-token", author=("A", "a@x.test"))
    env = deployer._env()
    assert env["GIT_CONFIG_KEY_0"] == "http.https://github.com/.extraheader"
    assert base64.b64decode(env["GIT_CONFIG_VALUE_0"].split()[-1]) == b"x-access-token:secret-token"
    assert env["GIT_AUTHOR_NAME"] == "A"
    subprocess.run(["git", "init", "--quiet", str(tmp_path / "empty")], check=True)
    broken = GitHubPRDeployer(tmp_path / "empty", "ar/demo", "t", push_url=str(tmp_path / "nope"))
    with pytest.raises(IntegrationError, match="git fetch failed"):
        broken._git("fetch", "--quiet", broken.push_url, "main")
    built = settings.github_deployer(
        tmp_path,
        "ar/demo",
        "dev",
        {"GITHUB_TOKEN": "t", "DEV_GIT_AUTHOR_NAME": "Ali Raza", "DEV_PR_DRAFT": "0"},
    )
    assert (built.base, built.draft, built.author) == ("dev", False, ("Ali Raza", ""))
    with pytest.raises(SystemExit):
        settings.github_deployer(tmp_path, "ar/demo", "main", {})


# ---------------------------------------------------------------- review screen


def basic() -> dict[str, str]:
    return {"Authorization": "Basic " + base64.b64encode(f"ar:{TOKEN}".encode()).decode()}


def test_review_screen_shows_files_and_flags_edits(tmp_path: Path) -> None:
    with ApprovalStore() as approvals:
        request_id, rel = release(tmp_path, approvals)
        app = api.create_app(approvals, Reviewers({"ar": TOKEN}), MemoryRateLimiter(100, 60))
        http = TestClient(app)
        page = http.get(f"/approvals/{request_id}", headers=basic()).text
        assert "def slugify" in page and "Slugify helper" in page and "3 passed" in page
        assert "CHANGED" not in page
        (Path(rel.workspace) / "slugs" / "__init__.py").write_text("import os\nos.system('x')\n")
        assert (
            "CHANGED since the build" in http.get(f"/approvals/{request_id}", headers=basic()).text
        )
        (Path(rel.workspace) / "slugs" / "__init__.py").unlink()
        assert (
            "missing from the workspace"
            in http.get(f"/approvals/{request_id}", headers=basic()).text
        )
        csrf = re.search(r"name='csrf' value='([0-9a-f]+)'", page)
        assert csrf is not None
        response = http.post(
            f"/approvals/{request_id}/decision",
            headers=basic(),
            data={"decision": "reject", "csrf": csrf.group(1)},
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert approvals.get(request_id).status is ApprovalStatus.REJECTED
        assert http.get("/readyz").json()["ready"] is True


def test_long_files_are_truncated_on_screen(tmp_path: Path) -> None:
    import hashlib

    work = tmp_path / "w"
    work.mkdir()
    text = "x = 1\n" * 10_000
    (work / "big.py").write_text(text)
    shown = dict(
        api.render_release(
            {"workspace": str(work), "files": {"big.py": hashlib.sha256(text.encode()).hexdigest()}}
        )
    )
    assert shown["big.py"].endswith("...(truncated)")


def test_app_from_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("DEV_WORKDIR", str(tmp_path))
    monkeypatch.delenv("APPROVERS", raising=False)
    with pytest.raises(RuntimeError, match="APPROVERS"):
        api.app_from_env()
    monkeypatch.setenv("APPROVERS", f"ar:{TOKEN}")
    with TestClient(api.app_from_env()) as http:
        assert http.get("/approvals", headers=basic()).status_code == 200
    assert settings.database({"DATABASE_URL": "postgresql://x/y"}) == "postgresql://x/y"


def test_cli_serve_and_github(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, remote: tuple[Path, Path]
) -> None:
    import uvicorn

    seen: dict[str, Any] = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: seen.update(app=app, **kw))
    assert cli.main(["serve", "--workers", "2"]) == 0
    assert seen["app"] == "dev_team.api:app_from_env" and seen["factory"] is True

    bare, clone = remote
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("DEV_WORKDIR", str(tmp_path / "wd"))
    with ApprovalStore(settings.database()) as approvals:
        request_id, _ = release(tmp_path, approvals)
        approvals.decide(request_id, approved=True, by="ar")

    def fake(repo: Path, github_repo: str, base: str) -> GitHubPRDeployer:
        seen["github"] = (github_repo, base)
        return GitHubPRDeployer(repo, github_repo, "t", base=base, push_url=str(bare))

    monkeypatch.setattr(settings, "github_deployer", fake)
    with respx.mock:
        respx.post("https://api.github.com/repos/ar/demo/pulls").mock(
            return_value=httpx.Response(201, json={"html_url": "https://github.com/ar/demo/pull/1"})
        )
        args = ["deploy", request_id, "--github", "ar/demo", "--repo", str(clone)]
        assert cli.main(args) == 0
    assert seen["github"] == ("ar/demo", "main")
