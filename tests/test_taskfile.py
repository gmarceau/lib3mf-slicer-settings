"""Taskfile.yml: every cmd is a single command, with no shell code."""

from __future__ import annotations

import re
from typing import Any

import yaml

from .conftest import REAL_ROOT

SHELL_CODE = re.compile(r"[|;&<>`$]|\b(if|then|for|do|mkdir|cp|mv|rm|echo|test)\b")


def _taskfile() -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load((REAL_ROOT / "Taskfile.yml").read(encoding="utf-8"))
    return data


def test_taskfile_cmds_are_single_commands_without_shell_code() -> None:
    for name, task in _taskfile()["tasks"].items():
        for cmd in task.get("cmds", []):
            text = cmd if isinstance(cmd, str) else cmd.get("cmd", "")
            # {{.VAR}} templates are fine; anything shell-like belongs in Python.
            assert not SHELL_CODE.search(re.sub(r"\{\{[^}]*\}\}", "", text)), f"{name}: {text!r}"
