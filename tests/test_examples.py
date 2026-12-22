import ast
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

import deadman_breaker

ROOT = Path(__file__).resolve().parent.parent
PACKAGE = ROOT / "deadman_breaker"


def run_script(path, cwd):
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    env.pop("PYTHONPATH", None)  # the examples must find the package on their own
    return subprocess.run([sys.executable, str(path)], cwd=cwd, env=env, capture_output=True, text=True, timeout=120)


@pytest.mark.parametrize(
    "name, expect",
    [
        ("agent_budget.py", ["operator_absent", "single_limit", "daily_limit", "not_approved", "chain intact"]),
        ("breaker_latch.py", ["tripped", "allowed=False", "same_person", "bad_code", "allowed=True"]),
    ],
)
def test_examples_run_offline_and_exit_zero(name, expect, tmp_path):
    proc = run_script(ROOT / "examples" / name, tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    for token in expect:
        assert token in proc.stdout


def test_examples_are_deterministic(tmp_path):
    first = run_script(ROOT / "examples" / "agent_budget.py", tmp_path).stdout
    second = run_script(ROOT / "examples" / "agent_budget.py", tmp_path).stdout
    assert first == second


def quickstart_block() -> str:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    section = readme.split("## Quickstart", 1)[1]
    match = re.search(r"```python\n(.*?)```", section, re.S)
    assert match, "README has no python block under Quickstart"
    return match.group(1)


def test_the_readme_quickstart_runs_as_written(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    exec(compile(quickstart_block(), "README.md", "exec"), {"__name__": "__readme__"})
    out = capsys.readouterr().out
    assert "VerifyReport(ok=True" in out
    assert (tmp_path / "guard.json").exists() and (tmp_path / "guard.audit.jsonl").exists()


def test_the_readme_quickstart_is_short():
    code_lines = [line for line in quickstart_block().splitlines() if line.strip() and not line.startswith("#")]
    assert len(code_lines) <= 22


# -- package hygiene -----------------------------------------------------------------------------------------

NETWORK_MODULES = {"socket", "ssl", "http", "urllib", "ftplib", "smtplib", "imaplib", "poplib", "telnetlib", "xmlrpc"}


def imported_roots(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots.add(node.module.split(".")[0])
    return roots


@pytest.mark.parametrize("path", sorted(PACKAGE.glob("*.py")), ids=lambda p: p.name)
def test_the_package_uses_only_the_standard_library_and_no_network(path):
    roots = imported_roots(path) - {"deadman_breaker"}
    assert roots <= set(sys.stdlib_module_names), roots - set(sys.stdlib_module_names)
    assert not roots & NETWORK_MODULES


def test_every_exported_name_exists():
    for name in deadman_breaker.__all__:
        assert hasattr(deadman_breaker, name), name


def test_the_version_matches_pyproject():
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    declared = re.search(r'^version = "([^"]+)"', pyproject, re.M)
    assert declared and declared.group(1) == deadman_breaker.__version__


def test_the_changelog_mentions_the_current_version():
    assert f"[{deadman_breaker.__version__}]" in (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")


def test_the_package_is_typed():
    assert (PACKAGE / "py.typed").exists()


def test_the_licence_holder_is_exactly_wilshaw():
    licence = (ROOT / "LICENSE").read_text(encoding="utf-8")
    assert "Copyright (c) 2026 Wilshaw\n" in licence and licence.startswith("MIT License")


def test_text_files_use_lf_line_endings():
    for path in [*ROOT.glob("*.md"), *ROOT.glob("*.toml"), *PACKAGE.glob("*.py"), *ROOT.glob("tests/*.py")]:
        assert b"\r" not in path.read_bytes(), path.name
