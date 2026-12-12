"""Check company replay modes, material selection and command budgets."""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.download.company.cli import BuildParser, ParseOptions
from scripts.download.company.commands import BuildCommands


def _company_arguments(tmp_path: Path, mode: str) -> list[str]:
    return [
        mode,
        "--company-replay-directory", str(tmp_path / "replay"),
        "--company-collection-database", str(tmp_path / "collection.sqlite3"),
        "--company-evidence-database", str(tmp_path / "facts.sqlite3"),
        "--command-timeout-seconds", "180",
        "--company-audit-budget-seconds", "120",
    ]


@pytest.mark.parametrize(
    ("mode", "native"),
    (
        ("--company-pacing-audit", "--pacing-only"),
        ("--company-pipeline-audit", "--pipeline-only"),
    ),
)
def test_company_isolated_modes_keep_directory_and_exact_worker_budget(tmp_path, mode, native):
    options = ParseOptions(BuildParser("company-resume").parse_args(_company_arguments(tmp_path, mode)))
    command, = BuildCommands(options, python_executable="/python3")
    assert native in command.argv and "--live-sync" not in command.argv
    assert command.argv[command.argv.index("--directory") + 1] == str(tmp_path / "replay")
    assert command.argv[command.argv.index("--budget-seconds") + 1] == "120.0"
    assert command.timeout_seconds == 180
    assert not (tmp_path / "replay").exists()


@pytest.mark.parametrize("mode", ("--company-pacing-audit", "--company-pipeline-audit"))
def test_company_isolated_modes_require_explicit_external_directory(mode):
    with pytest.raises(ValueError, match="company-replay-directory"):
        ParseOptions(BuildParser("company-resume").parse_args([mode]))
    with pytest.raises(ValueError, match="outside the repository"):
        ParseOptions(BuildParser("company-resume").parse_args([
            mode, "--company-replay-directory", str(Path.cwd() / "data/replay"),
        ]))


def test_company_material_keys_are_read_only_and_pass_the_facts_input(tmp_path):
    options = ParseOptions(BuildParser("company-resume").parse_args([
        "--company-material-keys", "notice-a", "notice-b",
        "--company-collection-database", str(tmp_path / "collection.sqlite3"),
        "--company-evidence-database", str(tmp_path / "facts.sqlite3"),
    ]))
    command, = BuildCommands(options, python_executable="/python3")
    assert command.argv[-3:] == ("--material-keys", "notice-a", "notice-b")
    assert command.argv[command.argv.index("--facts-database") + 1] == str(tmp_path / "facts.sqlite3")
    assert "--directory" not in command.argv and "--live-sync" not in command.argv
    assert options.company_material_keys == ("notice-a", "notice-b")


@pytest.mark.parametrize(
    "keys",
    (
        ("duplicate", "duplicate"),
        ("contains space",),
        ("",),
        ("a", "b", "c", "d", "e", "f", "g"),
    ),
)
def test_company_material_keys_reject_invalid_source_selections(keys):
    with pytest.raises(ValueError, match="one to six"):
        ParseOptions(BuildParser("company-resume").parse_args(["--company-material-keys", *keys]))


@pytest.mark.parametrize(
    "arguments",
    (
        ("--company-pacing-audit", "--company-pipeline-audit"),
        ("--company-pipeline-audit", "--company-material-keys", "notice"),
    ),
)
def test_company_modes_are_mutually_exclusive(arguments):
    with pytest.raises(SystemExit):
        BuildParser("company-resume").parse_args(list(arguments))


@pytest.mark.parametrize(
    "arguments",
    (
        ("--command-timeout-seconds", "100", "--company-audit-budget-seconds", "90"),
        ("--command-timeout-seconds", "30"),
        ("--company-audit-budget-seconds", "nan"),
        ("--company-audit-budget-seconds", "29"),
    ),
)
def test_company_budget_cannot_exceed_the_actual_command_window(arguments):
    with pytest.raises(ValueError, match="audit budget"):
        ParseOptions(BuildParser("company-resume").parse_args(["--company-database-audit", *arguments]))
