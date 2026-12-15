"""Pin the mypy target version to the interpreter in each CI workflow."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


def _assert_mypy_args(args: list[str], version: str) -> None:
    assert "--strict" in args
    assert "src/rigplane/web" in args
    assert any(
        args[index : index + 2] == ["--python-version", version]
        for index in range(len(args))
    )


@pytest.mark.parametrize("workflow", ["quick.yml", "full.yml", "publish.yml"])
@pytest.mark.parametrize("version", ["3.11", "3.12", "3.13"])
def test_web_mypy_uses_interpreter_version(
    workflow: str, version: str, tmp_path: Path
) -> None:
    doc = yaml.safe_load((WORKFLOWS / workflow).read_text())
    steps = [
        step
        for job in doc["jobs"].values()
        for step in job.get("steps", [])
        if step.get("name") == "Type-check web boundary"
    ]
    assert len(steps) == 1

    uv = tmp_path / "uv"
    uv.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = run ] && [ "$2" = python ] && [ "$3" = -c ]; then\n'
        '  printf "%s\\n" "$FAKE_PYTHON_VERSION"\n'
        'elif [ "$1" = run ] && [ "$2" = mypy ]; then\n'
        '  [ ! -e "$MYPY_ARGS_FILE" ] || exit 1\n'
        '  shift 2; printf "%s\\n" "$@" > "$MYPY_ARGS_FILE"\n'
        "else\n"
        "  exit 1\n"
        "fi\n"
    )
    uv.chmod(0o755)
    args_file = tmp_path / "mypy-args"
    env = {
        **os.environ,
        "PATH": f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}",
        "FAKE_PYTHON_VERSION": version,
        "MYPY_ARGS_FILE": str(args_file),
    }
    subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", steps[0]["run"]],
        cwd=tmp_path,
        env=env,
        check=True,
    )
    _assert_mypy_args(args_file.read_text().splitlines(), version)
    with pytest.raises(AssertionError):
        _assert_mypy_args(["--strict", "src/rigplane/web"], version)
