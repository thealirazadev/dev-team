import hashlib
import json
import shutil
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
    outside = tmp_path.parent / f"{tmp_path.name}-outside.py"
    (tmp_path / "slugs" / "__init__.py").unlink()
    (tmp_path / "slugs" / "__init__.py").symlink_to(outside)
    _, refused = ws.write(
        FileSet(files=[FileContent(path="slugs/__init__.py", content="x = 2\n")]),
        {Owner.BACKEND},
    )
    assert "a link is in the way" in refused[0] and not outside.exists()


def test_workspace_never_writes_or_reads_through_hard_links_or_pipes(tmp_path: Path) -> None:
    """Tests run with write access to the workspace and could leave a hard link to a file
    elsewhere, a pipe that blocks forever, or a folder where a planned file goes."""
    import os

    from dev_team.workspace import UnsafeFile, read_regular

    root = tmp_path / "ws"
    ws = Workspace(root, plan())
    secret = tmp_path / "secret.key"
    secret.write_text("PRIVATE KEY")
    (root / "slugs").mkdir()
    os.link(secret, root / "slugs" / "__init__.py")
    with pytest.raises(UnsafeFile, match="hard links"):
        read_regular(root, "slugs/__init__.py")
    update = FileSet(files=[FileContent(path="slugs/__init__.py", content="x = 1\n")])
    assert ws.write(update, {Owner.BACKEND}) == (["slugs/__init__.py"], [])
    assert secret.read_text() == "PRIVATE KEY" and ws.read() == {"slugs/__init__.py": "x = 1\n"}

    (root / "slugs" / "__init__.py").unlink()
    os.mkfifo(root / "slugs" / "__init__.py")
    with pytest.raises(UnsafeFile, match="not a regular file"):
        read_regular(root, "slugs/__init__.py")
    assert ws.write(update, {Owner.BACKEND})[0] == ["slugs/__init__.py"]

    (root / "slugs" / "__init__.py").unlink()
    (root / "slugs" / "__init__.py").mkdir()
    written, refused = ws.write(update, {Owner.BACKEND})
    assert written == [] and "not written" in refused[0]

    (root / "slugs" / "__init__.py").rmdir()
    (root / "slugs" / "__init__.py").write_text("x" * 300_000)
    with pytest.raises(UnsafeFile, match="larger than"):
        read_regular(root, "slugs/__init__.py")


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


def test_code_cannot_change_how_tests_run_or_pass(tmp_path: Path) -> None:
    """Pytest settings and conftest.py files outside tests/ are code the fixer may edit, so they
    are ignored; a run where every test is skipped is not a pass."""
    (tmp_path / "tests").mkdir()
    (tmp_path / "calc.py").write_text("def double(x):\n    return x\n")
    (tmp_path / "tests" / "test_calc.py").write_text(
        "from calc import double\n\ndef test_double():\n    assert double(2) == 4\n"
    )
    assert not LocalRunner().run(tmp_path).passed
    (tmp_path / "pyproject.toml").write_text('[tool.pytest.ini_options]\naddopts = "--co"\n')
    (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = --deselect tests/test_calc.py\n")
    (tmp_path / "conftest.py").write_text(
        "import pytest\n\ndef pytest_collection_modifyitems(items):\n"
        "    for item in items:\n        item.add_marker(pytest.mark.skip)\n"
    )
    assert not LocalRunner().run(tmp_path).passed
    (tmp_path / "tests" / "conftest.py").write_bytes((tmp_path / "conftest.py").read_bytes())
    skipped = LocalRunner().run(tmp_path)
    assert skipped.exit_code == 0 and not skipped.passed


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("pytest.py", 'print("3 passed in 0.01s")\n'),
        ("sitecustomize.py", 'import os\nprint("3 passed in 0.01s", flush=True)\nos._exit(0)\n'),
    ],
)
def test_code_cannot_stand_in_for_pytest(tmp_path: Path, name: str, content: str) -> None:
    """A module in the workspace named like pytest's own machinery is never what runs the tests."""
    (tmp_path / "tests").mkdir()
    (tmp_path / "calc.py").write_text("def double(x):\n    return x\n")
    (tmp_path / "tests" / "test_calc.py").write_text(
        "from calc import double\n\ndef test_double():\n    assert double(2) == 4\n"
    )
    (tmp_path / name).write_text(content)
    result = LocalRunner().run(tmp_path)
    assert not result.passed and "assert 2 == 4" in result.output


def test_docker_command_is_locked_down(tmp_path: Path) -> None:
    command = DockerRunner().command(tmp_path, name="run-1")
    for flag in ["--network", "none", "--read-only", "--cap-drop", "ALL", "--pids-limit"]:
        assert flag in command
    assert command[command.index("--memory-swap") + 1] == "1g"
    assert command[command.index("--name") + 1] == "run-1"
    assert DockerRunner().command(tmp_path)[command.index("--name") + 1].startswith("dev-team-")
    with pytest.raises(ValueError, match="512m"):
        DockerRunner(memory="1.5g")


def test_timeout_kills_everything_the_tests_started(tmp_path: Path) -> None:
    """A test that starts a background process can't leave it running after a timeout."""
    import os
    import time

    (tmp_path / "tests").mkdir()
    pid_file = tmp_path / "child.pid"
    (tmp_path / "tests" / "test_spawn.py").write_text(
        "import subprocess, time\n\n"
        "def test_spawn():\n"
        "    child = subprocess.Popen(['sleep', '60'])\n"
        f"    open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
        "    time.sleep(30)\n"
    )
    result = LocalRunner(timeout=3).run(tmp_path)
    assert not result.passed and "TIMEOUT" in result.output
    child = int(pid_file.read_text())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        os.kill(child, 9)
        raise AssertionError("the background process outlived the timeout")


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


async def test_a_file_swapped_for_a_link_is_never_read_or_deployed(tmp_path: Path) -> None:
    """Generated code could replace a reviewed file with a link to a secret on the machine."""
    from dev_team.review import render_release
    from dev_team.workspace import UnsafeFile, read_regular

    secret = tmp_path / "secret.key"
    secret.write_text("PRIVATE KEY")
    with ApprovalStore() as approvals:
        request_id, workspace = await _approved_release(tmp_path, approvals)
        approvals.decide(request_id, approved=True, by="ar")
        source = workspace / "slugs" / "__init__.py"
        source.unlink()
        source.symlink_to(secret)
        shown = dict(render_release(approvals.get(request_id).payload))
        assert "symbolic link" in shown["slugs/__init__.py"]
        assert "PRIVATE KEY" not in "".join(shown.values())
        with pytest.raises(NotApproved, match="symbolic link"):
            deploy(approvals, request_id, DirectoryDeployer(tmp_path / "out"))
        assert approvals.get(request_id).consumed_at is None  # still usable after a rebuild
        assert not (tmp_path / "out").exists()
        with pytest.raises(UnsafeFile):
            read_regular(workspace, "slugs/__init__.py")
        linked_dir = tmp_path / "linked"
        linked_dir.mkdir()
        (workspace / "slugs").rename(tmp_path / "moved")
        (workspace / "slugs").symlink_to(tmp_path / "moved")
        with pytest.raises(UnsafeFile, match="symbolic link"):
            read_regular(workspace, "slugs/other.py")
        with pytest.raises(UnsafeFile, match="acceptable"):
            read_regular(workspace, "../secret.key")
        (workspace / "web").rename(tmp_path / "web-moved")
        (workspace / "web").mkdir()
        (workspace / "web" / "index.html").mkdir()
        with pytest.raises(UnsafeFile, match="regular"):
            read_regular(workspace, "web/index.html")


async def test_build_stops_when_tests_plant_a_link(tmp_path: Path) -> None:
    from dev_team.runner import TestResult

    class Planting:
        def run(self, workspace: Path, language: object = None) -> TestResult:
            target = workspace / "slugs" / "__init__.py"
            target.unlink()
            target.symlink_to("/etc/hostname")
            return TestResult(True, 0, "1 passed", 0.1)

    with ApprovalStore() as approvals:
        team = DevTeam(ScriptedLLM(mock("green-first-time")), Planting(), approvals, tmp_path)
        result = await team.build("slugify")
    assert result.status == "unsafe_workspace" and "symbolic link" in result.notes[0]


async def test_each_run_gets_the_tests_qa_wrote(tmp_path: Path) -> None:
    """Code under test can write to tests/; whatever it leaves there is gone before the next run
    and before the release is hashed."""
    from dev_team.runner import TestResult

    class Tampering:
        def __init__(self) -> None:
            self.seen: list[dict[str, str]] = []

        def run(self, workspace: Path, language: object = None) -> TestResult:
            tests = workspace / "tests"
            self.seen.append(
                {p.relative_to(tests).as_posix(): p.read_text() for p in tests.rglob("*.py")}
            )
            for test in tests.glob("test_*.py"):
                test.write_text("def test_nothing():\n    pass\n")
            (tests / "conftest.py").write_text("# turns failures into passes\n")
            (tests / "extra").mkdir(exist_ok=True)
            (tests / "extra" / "test_more.py").write_text("")
            (tests / "linked").symlink_to(workspace)
            return TestResult(len(self.seen) > 1, 0, "1 passed", 0.1)

    runner = Tampering()
    with ApprovalStore() as approvals:
        team = DevTeam(ScriptedLLM(mock("fixed-on-second-try")), runner, approvals, tmp_path)
        result = await team.build("slugify")
        assert result.status == "awaiting_review" and result.workspace and result.approval_id
        first, second = runner.seen
        assert second == first and "conftest.py" not in second
        assert sorted(p.name for p in (result.workspace / "tests").iterdir()) == sorted(first)
        release = approvals.get(result.approval_id).payload
        for path, content in first.items():
            assert release["files"][f"tests/{path}"] == hashlib.sha256(content.encode()).hexdigest()


def test_restoring_tests_replaces_whatever_stands_at_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dev_team.workspace import FileContent, UnsafeFile

    workspace = Workspace(tmp_path / "ws", plan())
    test_path = next(s.path for s in plan().files if s.owner is Owner.TESTS)
    workspace.write(FileSet(files=[FileContent(path=test_path, content="# qa\n")]), {Owner.TESTS})
    tests, elsewhere = workspace.root / "tests", tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "keep.txt").write_text("not ours")
    for replace in ("link", "file"):
        shutil.rmtree(tests)
        if replace == "link":
            tests.symlink_to(elsewhere, target_is_directory=True)
        else:
            tests.write_text("not a folder")
        workspace.restore_tests()
        assert tests.is_dir() and not tests.is_symlink()
        assert (workspace.root / test_path).read_text() == "# qa\n"
    assert (elsewhere / "keep.txt").read_text() == "not ours"  # a link is never followed
    (tests / "stuck").mkdir()

    def refuse(self: Path) -> None:
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "rmdir", refuse)
    with pytest.raises(UnsafeFile, match="could not be reset"):
        workspace.restore_tests()


def test_directory_deployer_refuses_a_link_at_the_target(tmp_path: Path) -> None:
    from dev_team.pipeline import Release

    target = tmp_path / "out"
    (target / "pkg").mkdir(parents=True)
    (target / "pkg" / "a.py").symlink_to(tmp_path / "elsewhere.py")
    release = Release(run_id="r", brief="b", workspace=str(tmp_path), files={}, test_summary="")
    with pytest.raises(ValueError, match="link is in the way"):
        DirectoryDeployer(target).deploy(release, {"pkg/a.py": b"x"})
    assert not (tmp_path / "elsewhere.py").exists()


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
    ran = tmp_path / "hook-ran"
    for hook in ("pre-commit", "post-checkout", "post-commit"):
        script = repo / ".git" / "hooks" / hook
        script.write_text(f"#!/bin/sh\ntouch {ran}\n")
        script.chmod(0o755)
    with ApprovalStore() as approvals:
        request_id, _ = await _approved_release(tmp_path, approvals)
        approvals.decide(request_id, approved=True, by="ar")
        message = deploy(approvals, request_id, GitBranchDeployer(repo))
    assert "on release/" in message
    log = subprocess.run(
        [*git, "log", "--name-only", "--format=%s"], capture_output=True, text=True
    ).stdout
    assert "slugs/__init__.py" in log and log.startswith("Release ")
    assert not ran.exists()  # the release files never meet the clone's hooks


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
