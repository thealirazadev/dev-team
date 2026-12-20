import json
import subprocess
from pathlib import Path

import pytest

from dev_team import cli
from dev_team.deploy import DirectoryDeployer, GitBranchDeployer, deploy
from dev_team.evaluation import THRESHOLDS, evaluate
from dev_team.pipeline import DevTeam
from dev_team.runner import DockerRunner, LocalRunner
from dev_team.workspace import (
    FileContent,
    FileSet,
    Owner,
    Plan,
    PlanRejected,
    Workspace,
    check_path,
)
from teamcore import ApprovalStore, LLMError, NotApproved, ScriptedLLM

CASES = [
    json.loads(line)
    for line in (Path(__file__).resolve().parents[1] / "evals" / "cases.jsonl")
    .read_text()
    .splitlines()
]


def mock(case_id: str) -> dict:  # type: ignore[type-arg]
    case = next(c for c in CASES if c["id"] == case_id)
    return {k: list(v) for k, v in case["input"]["mock"].items()}


def plan() -> Plan:
    return Plan.model_validate(mock("fixed-on-second-try")["architect"][0])


@pytest.mark.parametrize(
    "path",
    [
        "/etc/passwd",
        "../x.py",
        "a/../../b.py",
        "C:/x.py",
        "a\\b.py",
        ".env",
        "pkg/.hidden.py",
        "run.sh",
        "",
        "a//b.py",
    ],
)
def test_bad_paths(path: str) -> None:
    assert check_path(path) is not None


def test_good_path() -> None:
    assert check_path("pkg/mod.py") is None and check_path("web/app.js") is None


def test_plan_rules(tmp_path: Path) -> None:
    files = plan().files
    with pytest.raises(PlanRejected, match="only QA"):
        Workspace(
            tmp_path,
            Plan(
                summary="x",
                files=[files[0].model_copy(update={"path": "tests/test_a.py"}), files[1]],
            ),
        )
    with pytest.raises(PlanRejected, match="tests live"):
        Workspace(
            tmp_path,
            Plan(summary="x", files=[files[0], files[1].model_copy(update={"path": "check.py"})]),
        )
    with pytest.raises(PlanRejected, match="twice"):
        Workspace(tmp_path, Plan(summary="x", files=[files[0], files[0], files[1]]))


def test_workspace_ownership(tmp_path: Path) -> None:
    ws = Workspace(tmp_path, plan())
    written, refused = ws.write(
        FileSet(
            files=[
                FileContent(path="slugs/__init__.py", content="x = 1\n"),
                FileContent(path="tests/test_slugs.py", content="def test(): pass\n"),
                FileContent(path="other.py", content=""),
                FileContent(path="slugs/__init__.py", content="x" * 300_000),
            ]
        ),
        {Owner.BACKEND},
    )
    assert written == ["slugs/__init__.py"] and len(refused) == 3
    assert ws.missing() == ["tests/test_slugs.py"]
    assert list(ws.digest()) == ["slugs/__init__.py"]


def test_local_runner_scrubs_env_and_times_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_env.py").write_text(
        "import os\n\ndef test_no_secrets():\n    assert 'OPENAI_API_KEY' not in os.environ\n"
    )
    assert LocalRunner().run(tmp_path).passed
    (tmp_path / "tests" / "test_slow.py").write_text(
        "import time\n\ndef test_slow():\n    time.sleep(5)\n"
    )
    result = LocalRunner(timeout=1).run(tmp_path)
    assert not result.passed and "TIMEOUT" in result.output


def test_docker_command_is_locked_down(tmp_path: Path) -> None:
    command = DockerRunner().command(tmp_path)
    for flag in ["--network", "none", "--read-only", "--cap-drop", "ALL", "--pids-limit"]:
        assert flag in command


async def test_offline_evals_pass() -> None:
    report = await evaluate()
    assert report.failures(THRESHOLDS) == [], report.render()


async def test_model_failure_is_reported(tmp_path: Path) -> None:
    with ApprovalStore() as approvals:
        team = DevTeam(
            ScriptedLLM({"architect": [LLMError("down")]}), LocalRunner(), approvals, tmp_path
        )
        assert (await team.build("x")).status == "failed"


async def _approved_release(tmp_path: Path, approvals: ApprovalStore) -> tuple[str, Path]:
    team = DevTeam(
        ScriptedLLM(mock("green-first-time")), LocalRunner(), approvals, tmp_path / "runs"
    )
    result = await team.build("slugify")
    assert result.status == "awaiting_review" and result.approval_id and result.workspace
    return result.approval_id, result.workspace


async def test_deploy_requires_approval_and_unchanged_files(tmp_path: Path) -> None:
    with ApprovalStore() as approvals:
        request_id, workspace = await _approved_release(tmp_path, approvals)
        target = DirectoryDeployer(tmp_path / "out")
        with pytest.raises(NotApproved, match="pending"):
            deploy(approvals, request_id, target)
        approvals.decide(request_id, approved=True, by="ar")
        (workspace / "slugs" / "__init__.py").write_text("print('changed after review')\n")
        with pytest.raises(NotApproved, match="changed after review"):
            deploy(approvals, request_id, target)


async def test_deploy_to_directory_once(tmp_path: Path) -> None:
    with ApprovalStore() as approvals:
        request_id, _ = await _approved_release(tmp_path, approvals)
        approvals.decide(request_id, approved=True, by="ar")
        target = DirectoryDeployer(tmp_path / "out")
        assert "copied 3 files" in deploy(approvals, request_id, target)
        assert (tmp_path / "out" / "web" / "index.html").is_file()
        with pytest.raises(NotApproved, match="already used"):
            deploy(approvals, request_id, target)
        other = approvals.request("not-a-release", "x", {"a": 1})
        with pytest.raises(NotApproved, match="not a release"):
            deploy(approvals, other.id, target)


async def test_deploy_to_git_branch(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git = ["git", "-C", str(repo)]
    subprocess.run([*git, "init", "-q", "-b", "main"], check=True)
    subprocess.run(
        [
            *git,
            "-c",
            "user.name=T",
            "-c",
            "user.email=t@t.test",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "init",
        ],
        check=True,
    )
    subprocess.run([*git, "config", "user.name", "T"], check=True)
    subprocess.run([*git, "config", "user.email", "t@t.test"], check=True)
    with ApprovalStore() as approvals:
        request_id, _ = await _approved_release(tmp_path, approvals)
        approvals.decide(request_id, approved=True, by="ar")
        message = deploy(approvals, request_id, GitBranchDeployer(repo))
    assert "on release/" in message
    log = subprocess.run(
        [*git, "log", "--name-only", "--format=%s"], capture_output=True, text=True
    ).stdout
    assert "slugs/__init__.py" in log and log.startswith("Release ")


def test_cli_flow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from teamcore import LLMSettings

    monkeypatch.setenv("DEV_WORKDIR", str(tmp_path))
    monkeypatch.setattr(LLMSettings, "build", lambda self: ScriptedLLM(mock("green-first-time")))
    brief = tmp_path / "brief.md"
    brief.write_text("slugify")
    assert cli.main(["build", f"@{brief}"]) == 0
    out = capsys.readouterr().out
    request_id = out.split("dev-team show ")[1].strip()
    assert cli.main(["review"]) == 0 and request_id in capsys.readouterr().out
    assert cli.main(["show", request_id]) == 0 and "def slugify" in capsys.readouterr().out
    assert cli.main(["approve", request_id, "--by", "ar"]) == 0
    assert cli.main(["deploy", request_id, "--to", str(tmp_path / "out")]) == 0
    assert (tmp_path / "out" / "slugs" / "__init__.py").is_file()
    monkeypatch.setattr(LLMSettings, "build", lambda self: ScriptedLLM(mock("fixer-cap-holds")))
    assert cli.main(["build", "slugify"]) == 1
    assert "tests_failing" in capsys.readouterr().out
    assert cli.main(["eval"]) == 0
