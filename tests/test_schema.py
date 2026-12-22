"""The ``db`` command migrates the core's tables in this team's database."""

from pathlib import Path

import pytest

from dev_team.cli import main


def test_db_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("DEV_WORKDIR", str(tmp_path))
    assert main(["db", "check"]) == 1
    assert main(["db", "upgrade"]) == 0
    assert main(["db", "check"]) == 0
    assert "teamcore: teamcore_0001 (current)" in capsys.readouterr().out
