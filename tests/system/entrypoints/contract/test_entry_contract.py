from __future__ import annotations

import ast
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

import trader.entrypoints.server as server_module
import trader.training.entrypoints.commands as research_commands
from tests.helpers.shared.cold_start import BuildColdStartConfig
from tests.helpers.shared.configuration import SQLitePolicyFixture
from tests.helpers.shared.python_source import ParseSourceTree
from trader.entrypoints.cli import BuildParser, Main
from trader.entrypoints.server import BuildParser as build_server_parser
from trader.infra.process_lock import ProcessLockError
from trader.infra.settings import LoadRuntimeSettings
from trader.recommendation.domain.publication.models import Strategy
from trader.training.application.tomorrow_research_orchestrator import TomorrowResearchPrerequisiteStatus
from trader.training.infra.research.h1_point_in_time_snapshot import H1PointInTimeSnapshotConflictError
from trader.training.infra.research.tomorrow_research_evidence import TomorrowResearchEvidenceIndexError

ROOT = Path(__file__).resolve().parents[4]


def test_server_import_for_spawn_does_not_load_composition_or_model_stack() -> None:
    result = subprocess.run(
        [sys.executable, "-c", (
            "import sys; import trader.entrypoints.server; "
            "assert 'trader.bootstrap' not in sys.modules; "
            "assert 'numpy' not in sys.modules; assert 'torch' not in sys.modules"
        )],
        capture_output=True, text=True, timeout=15, check=False,
    )
    assert result.returncode == 0, result.stderr


def _runtime_config(tmp_path: Path) -> Path:
    config_dir = tmp_path / "config"
    shutil.copytree(ROOT / "config", config_dir, dirs_exist_ok=True)
    path = config_dir / "runtime.json"
    runtime = json.loads(path.read_text(encoding="utf-8"))
    runtime["runtime_dir"] = str(tmp_path / "runtime")
    path.write_text(json.dumps(runtime), encoding="utf-8")
    return path


def _research_modules_loaded_by(module_name: str) -> set[str]:
    probe = (
        "import importlib,json,sys;"
        f"importlib.import_module({module_name!r});"
        "roots=('trader.training.application','trader.training.domain.evaluation','trader.training.infra.research');"
        "print(json.dumps(sorted(name for name in sys.modules if name.startswith(roots))))"
    )
    completed = subprocess.run(
        (sys.executable, "-c", probe),
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=True,
    )
    return set(json.loads(completed.stdout))


def _write_fake_entrypoint(path: Path, body: str) -> None:
    path.write_text(f"#!/usr/bin/env bash\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    newer = (ROOT / "pyproject.toml").stat().st_mtime + 10.0
    os.utime(path, (newer, newer))


def test_default_runtime_config_uses_the_canonical_namespace() -> None:
    config = json.loads((ROOT / "config/runtime.json").read_text(encoding="utf-8"))

    assert config["runtime_dir"] == ".runtime/trader"
    assert config["default_training_profiles"] == config["default_server_profiles"] == "v1,v2,v3,v5"


@pytest.mark.parametrize(
    "missing", [None, "runtime.json", "training.json", "download.json", "industry.json", "research.json"],
)
def test_validate_config_reports_each_configuration_boundary(tmp_path, capsys, missing):
    path = _runtime_config(tmp_path)
    if missing is not None:
        (path.parent / missing).unlink()
    result = Main(["--config", str(path), "validate-config"])
    payload = json.loads(capsys.readouterr().out)
    if missing is None:
        assert result == 0 and payload["status"] == "ok"
        assert payload["training_fit_dates"] == {"v1": 250, "v2": 250, "v3": 250, "v5": 250}
        assert payload["d25_v2_fit_dates"] == 500
    else:
        assert result == 2 and payload["failure"] == "configuration_invalid"
        assert payload["category"]


def test_cli_exposes_current_maintenance_and_explicit_offline_research_commands() -> None:
    help_text = BuildParser().format_help()

    for removed in ("migrate-v17", "recommendation-archive", "tomorrow-cutover-evidence"):
        assert removed not in help_text
    for retained in (
        "sync",
        "train",
        "validate-config",
        "performance-check",
        "research-status",
    ):
        assert retained in help_text
    for retired in ("research-history", "research-screen", "research-baostock-history", "serve", "app"):
        assert retired not in help_text


def test_cli_module_does_not_eagerly_load_research_implementations() -> None:
    # Immutable command values belong to application; execution remains lazy.
    assert _research_modules_loaded_by("trader.entrypoints.cli") <= {
        "trader.training.application",
        "trader.training.application.research_commands",
    }


def test_server_module_loads_only_authorized_background_research_consumers() -> None:
    allowed = {
        "trader.training.application",
        "trader.training.application.research_audit",
        "trader.training.application.research_coordination",
        "trader.training.application.research_runtime",
        "trader.training.application.tomorrow_training",
        "trader.training.application.baseline_replay_report",
        "trader.training.application.challenger_replay_report",
        "trader.training.application.historical_extraction_models",
        "trader.training.application.json_values",
        "trader.training.application.research_ports",
        "trader.training.domain.evaluation",
        "trader.training.domain.evaluation.research_identity",
        "trader.training.domain.evaluation.challengers",
        "trader.training.domain.evaluation.historical",
        "trader.training.domain.evaluation.specification",
        "trader.training.infra.research",
        "trader.recommendation.infra.persistence.trace_schema",
        "trader.recommendation.infra.persistence.trace_codec",
        "trader.infra.serialization.research_trace_validation",
        "trader.recommendation.infra.persistence.trace_projection",
        "trader.recommendation.infra.persistence.outcome_evidence_index",
        "trader.recommendation.infra.persistence.freeze_trace_index",
        "trader.recommendation.infra.persistence.trace_capacity",
    }

    assert _research_modules_loaded_by("trader.entrypoints.server") <= allowed


def test_server_defers_to_runtime_and_accepts_explicit_v5() -> None:
    parser = build_server_parser()

    assert parser.parse_args(["--config", "/tmp/runtime.json", "v1"]).profiles == ("v1",)
    assert parser.parse_args(["--config", "/tmp/runtime.json", "v2"]).profiles == ("v2",)
    assert parser.parse_args(["--config", "/tmp/runtime.json", "v5"]).profiles == ("v5",)
    assert parser.parse_args(["--config", "/tmp/runtime.json"]).profiles is None
    assert parser.parse_args(["--config", "/tmp/runtime.json", "v1,v2,v3"]).profiles == ("v1", "v2", "v3")
    assert parser.parse_args(["--config", "/tmp/runtime.json", "v1,v5"]).profiles == ("v1", "v5")
    with pytest.raises(SystemExit) as error:
        parser.parse_args(["--config", "/tmp/runtime.json", "latest"])
    assert error.value.code == 2


def test_performance_entrypoint_does_not_import_posix_resource_at_module_load() -> None:
    module = ParseSourceTree(ROOT / "src/trader/entrypoints/performance.py")

    assert all(
        not (isinstance(statement, ast.Import) and any(alias.name == "resource" for alias in statement.names))
        for statement in module.body
    )


def test_run_script_exposes_only_the_aggregated_public_workflows() -> None:
    shell = (ROOT / "run.sh").read_text(encoding="utf-8")

    assert "./run.sh check" not in shell
    assert "train" in shell
    assert "sync" in shell
    assert "download_risk" not in shell
    assert "research-r7-dossier" not in shell
    assert "serve|app" not in shell
    for internal_stage in (
        "validate-config",
        "research-status",
        "performance-check",
        "research-history",
        "research-screen",
        "research-baostock-history",
    ):
        assert internal_stage not in shell


@pytest.mark.parametrize("help_argument", ("help", "-h", "--help"))
def test_run_script_help_lists_retained_download_and_training_commands(tmp_path: Path, help_argument: str) -> None:
    missing_venv = tmp_path / "missing-venv"
    completed = subprocess.run(
        ("bash", str(ROOT / "run.sh"), help_argument),
        cwd=ROOT,
        env={**os.environ, "VENV_DIR": str(missing_venv)},
        text=True,
        capture_output=True,
        check=False,
    )

    assert completed.returncode == 0
    assert "日常使用（不做离线研究）:" in completed.stdout
    assert "./run.sh                         默认启动 V1、V2、V3、V5\n" in completed.stdout
    assert "./run.sh v2                      只启动 V2" in completed.stdout
    assert "./run.sh v1,v2,v3,v5             同时启动四档，可在网页上切换" in completed.stdout
    commands = completed.stdout.split("下载与训练:\n", 1)[1].split("\n\n", 1)[0]
    assert [line.strip().split("  ", 1)[0] for line in commands.splitlines()] == [
        "./run.sh sync",
        "./run.sh sync history",
        "./run.sh sync company",
        "./run.sh sync company fill",
        "./run.sh sync company gpt",
        "./run.sh train", "./run.sh train v1,v2", "./run.sh train v5",
        "./run.sh train tomorrow", "./run.sh train d25",
        "./run.sh train v3 tomorrow", "./run.sh train v2 d25",
    ]
    assert "--root <目录>" not in completed.stdout
    assert "./run.sh train v3 tomorrow       只训练 V3 的 Tomorrow 策略" in commands
    assert "./run.sh train v2 d25            只训练 V2 的 D25 策略" in commands
    assert "./run.sh train v5 " in commands
    assert "获授权后用 GPT 补证，核实后入库并导出到 share/" in commands
    for removed in ("高级配置", "scripts/tools.py", "--repair-codes", "--json", "--diagnostics", "--fill"):
        assert removed not in completed.stdout
    assert "--allow-partial-history" not in completed.stdout
    assert "research-r7-dossier" not in completed.stdout
    assert "档位以逗号分隔。省略档位时使用配置中的默认列表。" in completed.stdout
    assert "未完成可重跑原命令续传，仍需处理具体失败原因。" in completed.stdout
    assert "./run.sh serve" not in completed.stdout
    assert not missing_venv.exists()


def test_run_script_unknown_command_fails_before_environment_setup_with_concise_guidance(tmp_path: Path) -> None:
    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    for name in ("python3", "trader-server"):
        _write_fake_entrypoint(venv_bin / name, "exit 99")

    completed = subprocess.run(
        ("bash", str(ROOT / "run.sh"), "serv"),
        cwd=ROOT,
        env={**os.environ, "VENV_DIR": str(venv_bin.parent)},
        text=True,
        capture_output=True,
        check=False,
    )

    assert completed.returncode == 2
    assert completed.stdout == ""
    assert completed.stderr == ("未知命令: serv\n日常启动直接运行: ./run.sh\n查看全部命令: ./run.sh help\n")


@pytest.mark.parametrize(
    "arguments",
    (
        ("train", "--sessions", "2000"),
        ("train", "--mode", "update"),
        ("train", "--json"),
        ("train", "v1", "--json"),
        ("train", "v3", "--strategy", "tomorrow"),
        ("train", "tomorrow", "v3"),
        ("train", "v3", "unknown"),
        ("train", "v5,v5", "d25"),
        ("train", "tomorrow", "d25"),
        ("train", "--diagnostics", "report.json"),
        ("train", "v1", "v5"),
        ("train", "v1,v1"),
        ("train", "v9", "tomorrow"),
        ("train", "v9", "d25", "--root", "output"),
        ("sync", "fill"),
        ("sync", "history", "fill"),
        ("sync", "gpt"),
        ("sync", "history", "gpt"),
        ("sync", "company", "gpt", "fill"),
        ("sync", "company", "gpt", "--publish"),
        ("sync", "market", "fill"),
        ("sync", "all"),
        ("sync", "history", "--json"),
        ("sync", "market", "fill", "extra"),
        ("sync", "company", "--retained-company-source", "archive.sqlite3"),
        ("sync", "company", "fill", "--retained-company-source", "archive.sqlite3"),
        ("sync", "history", "--fill"),
        ("sync", "market", "--fill"),
        ("sync", "company", "--fill"),
        ("--profile", "v2", "train"),
    ),
)
def test_run_script_rejects_unsupported_arguments_before_environment_setup(
    arguments: tuple[str, ...], tmp_path: Path
) -> None:
    missing_venv = tmp_path / "must-not-exist"

    completed = subprocess.run(
        ("bash", str(ROOT / "run.sh"), *arguments),
        cwd=ROOT,
        env={**os.environ, "VENV_DIR": str(missing_venv)},
        text=True,
        capture_output=True,
        check=False,
    )

    assert completed.returncode == 2
    assert completed.stdout == ""
    if arguments[0] == "--profile":
        assert completed.stderr.startswith("未知命令: --profile")
    else:
        assert completed.stderr.startswith(("用法：./run.sh", "档位列表只能包含", "档位不能重复"))
    assert not missing_venv.exists()


@pytest.mark.parametrize("command", ("install-history-automation", "uninstall-history-automation"))
def test_run_script_rejects_retired_automation_commands_before_environment_setup(command: str, tmp_path: Path) -> None:
    missing_venv = tmp_path / "must-not-exist"

    completed = subprocess.run(
        ("bash", str(ROOT / "run.sh"), command),
        cwd=ROOT,
        env={**os.environ, "VENV_DIR": str(missing_venv)},
        text=True,
        capture_output=True,
        check=False,
    )

    assert completed.returncode == 2
    assert completed.stdout == ""
    assert completed.stderr == (f"未知命令: {command}\n日常启动直接运行: ./run.sh\n查看全部命令: ./run.sh help\n")
    assert not missing_venv.exists()


def test_run_script_without_arguments_still_starts_the_dashboard(tmp_path: Path) -> None:
    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    python = venv_bin / "python3"
    server = venv_bin / "trader-server"
    _write_fake_entrypoint(python, "exit 99")
    _write_fake_entrypoint(server, "printf 'server:%s\\n' \"$*\"")
    config = tmp_path / "runtime.json"

    completed = subprocess.run(
        ("bash", str(ROOT / "run.sh")),
        cwd=ROOT,
        env={
            **os.environ,
            "VENV_DIR": str(venv_bin.parent),
            "TRADER_CONFIG": str(config),
        },
        text=True,
        capture_output=True,
        check=False,
    )

    assert completed.returncode == 0
    assert completed.stdout == f"server:--config {config}\n"


@pytest.mark.parametrize("arguments", [(), ("sync", "history"), ("train", "v2", "d25")])
def test_run_script_invokes_installed_command_only_once(tmp_path: Path, arguments: tuple[str, ...]) -> None:
    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    executable = venv_bin / "python3"
    _write_fake_entrypoint(executable, f'if [[ "$1" == "-m" ]]; then exit 98; fi\nexec "{sys.executable}" "$@"')
    _write_fake_entrypoint(venv_bin / "uname", "printf 'Darwin\\n'")
    entry = venv_bin / ("trader-cli" if arguments else "trader-server")
    calls = tmp_path / "calls"
    entry.write_text(
        f"#!{executable}\nimport sys\nwith open({str(calls)!r}, 'a') as log:\n"
        "    print(*sys.argv[1:], file=log)\nraise SystemExit(0 if '--help' in sys.argv else 17)\n",
        encoding="utf-8",
    )
    entry.chmod(0o755)
    config = tmp_path / "runtime.json"
    result = subprocess.run(
        ("bash", str(ROOT / "run.sh"), *arguments),
        env={**os.environ, "VENV_DIR": str(venv_bin.parent), "TRADER_CONFIG": str(config),
             "PATH": f"{venv_bin}:{os.environ['PATH']}", "PIP_NO_INDEX": "1", "FORCE_INSTALL_DEPS": "0"},
        text=True, capture_output=True, timeout=10, check=False,
    )
    assert result.returncode == 17, result.stderr
    assert calls.read_text().splitlines() == [" ".join(("--config", str(config), *arguments))]


@pytest.mark.parametrize("old_interpreter_exists", (False, True))
def test_run_script_repairs_a_moved_virtual_environment_before_starting(tmp_path: Path, old_interpreter_exists: bool) -> None:
    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    python = venv_bin / "python3"
    server = venv_bin / "trader-server"
    _write_fake_entrypoint(
        python,
        """if [[ "$*" == *"--no-build-isolation"* ]]; then
  exit 98
fi
if [[ "$*" == *"-m pip install"* ]]; then
  printf '#!/usr/bin/env bash\\nprintf "server:%%s\\\\n" "$*"\\n' > "$REPAIR_ENTRYPOINT"
  chmod +x "$REPAIR_ENTRYPOINT"
  exit 0
fi
exit 99""",
    )
    previous = tmp_path / "old" / "bin" / "python3"
    if old_interpreter_exists:
        previous.parent.mkdir(parents=True)
        _write_fake_entrypoint(previous, "exit 0")
    server.write_text(f"#!{previous}\n", encoding="utf-8")
    server.chmod(0o755)
    newer = (ROOT / "pyproject.toml").stat().st_mtime + 10.0
    os.utime(server, (newer, newer))
    config = tmp_path / "runtime.json"

    completed = subprocess.run(
        ("bash", str(ROOT / "run.sh")),
        cwd=ROOT,
        env={
            **os.environ,
            "VENV_DIR": str(venv_bin.parent),
            "TRADER_CONFIG": str(config),
            "REPAIR_ENTRYPOINT": str(server),
        },
        text=True,
        capture_output=True,
        check=False,
    )

    assert completed.returncode == 0
    assert completed.stdout == f"server:--config {config}\n"


@pytest.mark.parametrize(
    ("arguments", "profile"),
    (
        (("v2",), "v2"),
        (("v1,v2,v3",), "v1,v2,v3"),
        (("v3",), "v3"),
        (("v5",), "v5"),
        (("v1,v2,v3,v5",), "v1,v2,v3,v5"),
        (("v1",), "v1"),
    ),
)
def test_run_script_accepts_an_explicit_profile_without_a_serve_alias(
    tmp_path: Path,
    arguments: tuple[str, ...],
    profile: str,
) -> None:
    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    _write_fake_entrypoint(venv_bin / "python3", "exit 99")
    _write_fake_entrypoint(venv_bin / "trader-server", "printf 'server:%s\\n' \"$*\"")
    config = tmp_path / "runtime.json"

    completed = subprocess.run(
        ("bash", str(ROOT / "run.sh"), *arguments),
        cwd=ROOT,
        env={**os.environ, "VENV_DIR": str(venv_bin.parent), "TRADER_CONFIG": str(config)},
        text=True,
        capture_output=True,
        check=False,
    )

    assert completed.returncode == 0
    assert completed.stdout == f"server:--config {config} {profile}\n"


@pytest.mark.parametrize("arguments", (
    ("train",), ("train", "v1"), ("train", "v1,v2"), ("train", "v2"), ("train", "v2,v3"),
    ("train", "v1,v2,v3,v5"), ("train", "v5,v2", "tomorrow"), ("train", "v1,v5,v3", "d25"),
    ("train", "v1,v2,v3"), ("train", "v5"), ("train", "v5", "d25"), ("train", "tomorrow"), ("train", "d25"),
    ("train", "v3", "tomorrow"), ("train", "v2", "d25"), ("train", "v1,v2", "d25"),
))
def test_run_script_forwards_training_profiles_and_strategies(tmp_path: Path, arguments: tuple[str, ...]) -> None:
    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    _write_fake_entrypoint(venv_bin / "python3", f'exec "{sys.executable}" "$@"')
    _write_fake_entrypoint(venv_bin / "trader-server", "exit 99")
    _write_fake_entrypoint(venv_bin / "trader-cli", "printf 'cli:%s\\n' \"$*\"")
    _write_fake_entrypoint(venv_bin / "uname", "printf 'Darwin\\n'")
    config = tmp_path / "runtime.json"

    completed = subprocess.run(
        ("bash", str(ROOT / "run.sh"), *arguments),
        cwd=ROOT,
        env={
            **os.environ,
            "PATH": f"{venv_bin}:{os.environ['PATH']}",
            "VENV_DIR": str(venv_bin.parent),
            "TRADER_CONFIG": str(config),
        },
        text=True,
        capture_output=True,
        check=False,
    )

    assert completed.returncode == 0
    assert completed.stdout == f"cli:--config {config} {' '.join(arguments)}\n"


def test_train_cli_accepts_profile_without_strategy_switch() -> None:
    parser = BuildParser()
    assert parser.parse_args(["train", "v3"]).profiles == ("v3",)
    with pytest.raises(SystemExit) as rejected:
        parser.parse_args(["train", "v3", "--strategy", "tomorrow"])
    assert rejected.value.code == 2


@pytest.mark.parametrize(("arguments", "profiles", "strategy"), (
    (("train",), ("v1", "v2", "v3", "v5"), None),
    (("train", "v3"), ("v3",), None),
    (("train", "v1,v2,v3,v5"), ("v1", "v2", "v3", "v5"), None),
    (("train", "v5"), ("v5",), None),
    (("train", "v5", "d25"), ("v5",), Strategy.D25),
    (("train", "tomorrow"), ("v1", "v2", "v3", "v5"), Strategy.TOMORROW),
    (("train", "d25"), ("v1", "v2", "v3", "v5"), Strategy.D25),
    (("train", "v3", "tomorrow"), ("v3",), Strategy.TOMORROW),
    (("train", "v1,v2", "d25"), ("v1", "v2"), Strategy.D25),
))
def test_training_command_selects_profiles_and_strategy(arguments, profiles, strategy, tmp_path, monkeypatch):
    calls = []

    def train(_runtime, selected_profiles, **options):
        calls.append((selected_profiles, options["strategy"]))
        return 0

    monkeypatch.setattr("trader.bootstrap.ExecuteSelectedTraining", train)
    assert Main(["--config", str(BuildColdStartConfig(tmp_path)), *arguments]) == 0
    assert calls == [(profiles, strategy)]


@pytest.mark.parametrize("arguments", (("tomorrow", "v3"), ("d25", "tomorrow"), ("v2", "long")))
def test_train_cli_rejects_invalid_strategy_selection(arguments: tuple[str, str]) -> None:
    with pytest.raises(SystemExit) as rejected:
        Main(["train", *arguments])
    assert rejected.value.code == 2


@pytest.mark.parametrize("arguments", (
    (), ("history",),
    ("company",), ("company", "fill"), ("company", "gpt"),
))
def test_run_script_forwards_sync_commands(tmp_path: Path, arguments: tuple[str, ...]) -> None:
    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    _write_fake_entrypoint(venv_bin / "python3", f'exec "{sys.executable}" "$@"')
    _write_fake_entrypoint(venv_bin / "trader-cli", "printf 'cli:%s\\n' \"$*\"")
    config = tmp_path / "runtime.json"

    completed = subprocess.run(
        ("bash", str(ROOT / "run.sh"), "sync", *arguments),
        cwd=ROOT,
        env={**os.environ, "VENV_DIR": str(venv_bin.parent), "TRADER_CONFIG": str(config)},
        text=True, capture_output=True, timeout=10, check=False,
    )

    assert completed.returncode == 0, completed.stderr
    suffix = " " + " ".join(arguments) if arguments else ""
    assert completed.stdout == f"cli:--config {config} sync{suffix}\n"
    if not arguments:
        parsed = BuildParser().parse_args(["sync"])
        assert parsed.target == "all"
    assert not config.exists()


@pytest.mark.parametrize("args", [
    ["sync", "all", "gpt"], ["sync", "history", "gpt"], ["sync", "company", "gpt", "--publish"],
    ["sync", "company", "gpt", "--api-key", "fixture"], ["sync", "company", "gpt", "fill"],
])
def test_company_gpt_has_no_unscoped_or_paid_cli_argument(args):
    with pytest.raises(SystemExit) as error:
        Main(args)
    assert error.value.code == 2


@pytest.mark.parametrize("api_key", ("", "fixture-only"))
def test_company_gpt_verifies_locally_without_authorization_and_ignores_tushare(tmp_path, monkeypatch, capsys, api_key):
    from tests.helpers.download.company.financial_admission import RegisterFinancialJournal
    from tests.helpers.download.company_resources import CompanyDocumentFilesFixture, CompanyResearchFixture
    from tests.helpers.shared.reference_fixtures import PreparedFixture
    from trader.download.domain.company_evidence import CompanyListing
    from trader.download.domain.security_master import ListedSecurity
    from trader.download.infra.company_sync_journal import SQLiteCompanySyncRoundJournal
    from trader.download.infra.reference_index import SQLiteReferenceIndex
    from trader.infra.process_lock import ProcessLock

    path = BuildColdStartConfig(tmp_path)
    schedule = path.with_name("scheduler.json")
    raw = json.loads(schedule.read_text(encoding="utf-8"))
    raw["gpt"]["enabled"] = True
    schedule.write_text(json.dumps(raw), encoding="utf-8")
    offline = LoadRuntimeSettings(path, offline=True)
    assert not offline.gpt.api_key
    paths, sql = offline.data_paths, SQLitePolicyFixture(offline)
    assert paths.root.is_relative_to(tmp_path)
    now = datetime.fromisoformat("2027-01-04T10:00:00+08:00")
    fixture = CompanyResearchFixture(
        paths.company_sources, facts_path=paths.company, documents=CompanyDocumentFilesFixture(paths.company_documents),
        listings=(CompanyListing("600001", now.date()),), sqlite_policy=sql,
    )
    fixture.initialize()
    fixture.publish(("600001",), now)
    journal = SQLiteCompanySyncRoundJournal(paths.company_sync, sqlite_policy=sql, publication_identity=lambda: "")
    RegisterFinancialJournal(journal, ("600001",), now)
    security = ListedSecurity("600001", "测试股份", "main", now.date(), None, "exchange_security_master")
    prepared = PreparedFixture(now, (security,))
    SQLiteReferenceIndex(paths.reference_database, sqlite_policy=sql).publish(
        prepared, prepared.st_evidence, completion_clock=lambda: now,
    )
    monkeypatch.setenv("OPENAI_API_KEY", api_key)
    monkeypatch.delenv("TUSHARE_TOKEN", raising=False)
    monkeypatch.setenv("TUSHARE_TOKEN_FILE", str(tmp_path / "missing.token"))
    monkeypatch.setattr("trader.bootstrap._utc_now", lambda: now)

    def denied(*_args, **_kwargs):
        pytest.fail("supplementation without authorization must not download, contact GPT or load supplier tokens")

    for name in ("ExecuteSync", "OpenExternalHttp", "RequestsHttpTransport.execute"):
        monkeypatch.setattr(f"trader.bootstrap.{name}", denied)
    monkeypatch.setattr("trader.infra.settings.runtime_loader._load_tushare_token", denied)
    args = ["--config", str(path), "sync", "company", "gpt"]
    before = {file: file.read_bytes() for file in (paths.company, paths.company_sources, paths.company_sync)}
    with ProcessLock(paths.company_raw / "evidence.lock"):
        assert Main(args) == 2
        busy = json.loads(capsys.readouterr().out)
        assert busy["failure"] == "company_lock_busy" and "requests" not in busy
        assert "年度补采" in busy["message"] and not paths.share.exists()
    assert Main(args) == 1
    output = capsys.readouterr().out
    payload = json.loads(output)
    assert payload["status"] == "pending" and payload["mode"] == "company_supplement"
    assert payload["scanned_stocks"] == 1
    assert payload["gpt"]["outbound"] is False
    assert payload["requests"] == payload["cost_nusd"] == payload["published"] == 0
    assert payload["pending"] == sum(payload["gaps"].values()) == 8
    assert payload["pending_unit"] == "fields" and payload["cost_complete"]
    assert payload["reasons"] == {"source_missing": 8}
    assert not payload["export_failed"] and payload["export"]["root"] == "share/"
    assert "manifest.json" in payload["export"]["changed"] and (paths.share / "manifest.json").is_file()
    assert "fixture-only" not in output and "600001" not in output
    for file, contents in before.items():
        assert file.read_bytes() == contents
    assert not (paths.root / "openai_budget.sqlite3").exists()
    assert not (tmp_path / ".runtime").exists()


@pytest.mark.parametrize(("failure", "status", "code"), [
    (None, "completed", 0),
    ("shared_export_failed", "failed", 2),
    ("shared_export_timeout", "failed", 2),
    ("shared_export_cancelled", "cancelled", 130),
])
def test_company_gpt_distinguishes_committed_fields_from_export(tmp_path, monkeypatch, capsys, failure, status, code):
    from trader.download.application.company_supplement import CompanySupplementResult
    from trader.download.application.sync_data import DownloadExport

    path = BuildColdStartConfig(tmp_path)
    schedule = path.with_name("scheduler.json")
    raw = json.loads(schedule.read_text(encoding="utf-8"))
    raw["gpt"]["enabled"] = True
    schedule.write_text(json.dumps(raw), encoding="utf-8")
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-private")
    now = datetime.fromisoformat("2027-01-04T10:00:00+08:00")
    changed = ("company/financial.jsonl", "manifest.json")
    export = DownloadExport(("company/financial.jsonl", "meta/calendar.json", "manifest.json"), changed, now, now, now)

    def supplement(settings, *, cancel_requested):
        assert settings.gpt.api_key == "fixture-private" and not cancel_requested()
        return CompanySupplementResult(
            scanned_stocks=2, gaps=(("book_value_per_share", 2),), python_resolved=1, requests=2,
            cost_nusd=12345, published=2, pending=0, reasons=((failure, 1),) if failure else (),
            export=None if failure else export, export_failed=bool(failure),
        )

    monkeypatch.setattr("trader.bootstrap.ExecuteCompanySupplement", supplement)
    assert Main(["--config", str(path), "sync", "company", "gpt"]) == code
    output = capsys.readouterr().out
    assert "fixture-private" not in output
    payload = json.loads(output)
    assert payload["status"] == status and payload["mode"] == "company_supplement"
    assert payload["gpt"]["outbound"] and payload["requests"] == 2 and payload["cost_nusd"] == 12345
    assert payload["python_resolved"] == 1 and payload["published"] == 2 and payload["pending"] == 0
    assert payload["export_failed"] is bool(failure)
    if failure:
        assert payload["failure"] == failure and payload["reasons"] == {failure: 1}
        assert payload["export"] is None and "已入库 2 个财务字段" in payload["message"]
    else:
        assert payload["export"] == {
            "root": "share/", "files": list(export.files), "changed": list(changed),
            "cutoff": now.isoformat(), "company_published_at": now.isoformat(), "reference_completed_at": now.isoformat(),
        }


@pytest.mark.parametrize("reason", (None, "daily_sync_required", "publication_recheck_required", "company_lock_busy"))
def test_company_gpt_unconfirmed_delivery_retains_request_and_cost_receipts(tmp_path, monkeypatch, capsys, reason):
    from trader.download.application.company_supplement import CompanySupplementResult

    path = BuildColdStartConfig(tmp_path)
    reasons = {"usage_unconfirmed": 1}
    if reason:
        reasons[reason] = 1
    result = CompanySupplementResult(1, (), 0, 2, 123, 0, 0, tuple(reasons.items()))
    monkeypatch.setattr("trader.bootstrap.ExecuteCompanySupplement", lambda *args, **kwargs: result)
    code = Main(["--config", str(path), "sync", "company", "gpt"])
    payload = json.loads(capsys.readouterr().out)
    assert payload["requests"] == 2 and payload["cost_nusd"] == 123 and not payload["cost_complete"]
    assert payload["reasons"] == reasons and payload["export"] is None
    if reason == "company_lock_busy":
        assert code == 2 and payload["status"] == "failed" and payload["failure"] == reason
    else:
        assert code == 1 and payload["status"] == "pending" and payload["pending"] == 0
        if reason == "daily_sync_required":
            assert "先执行 sync company" in payload["message"] and "再执行 sync company gpt" in payload["message"]


def test_company_gpt_missing_publication_never_starts_a_download(tmp_path, capsys):
    path = BuildColdStartConfig(tmp_path)
    assert Main(["--config", str(path), "sync", "company", "gpt"]) == 2
    output = capsys.readouterr().out
    assert json.loads(output)["status"] == "failed" and str(tmp_path) not in output
    assert not (tmp_path / "data").exists()


@pytest.mark.parametrize("requested", (True, False))
def test_company_gpt_cancellation_and_timeout_are_distinct(tmp_path, capsys, monkeypatch, requested):
    from contextlib import nullcontext
    from threading import Event

    path = BuildColdStartConfig(tmp_path)
    signal = Event()

    def interrupted(_runtime, *, cancel_requested):
        if requested:
            signal.set()
        assert cancel_requested() is requested
        raise InterruptedError("fixture-private")

    monkeypatch.setattr("trader.entrypoints.cli.ManualCancellation", lambda **_kwargs: nullcontext(signal))
    monkeypatch.setattr("trader.bootstrap.ExecuteCompanySupplement", interrupted)
    code = Main(["--config", str(path), "sync", "company", "gpt"])
    assert code == (130 if requested else 2)
    assert json.loads(capsys.readouterr().out) == {
        "mode": "company_supplement", "status": "cancelled" if requested else "timeout",
    }


@pytest.mark.parametrize("error", (OSError, RuntimeError, ValueError))
def test_train_reports_local_failure_without_exposing_details(tmp_path, monkeypatch, capsys, error):
    from trader.training.entrypoints import training_progress

    config = _runtime_config(tmp_path)
    layout_reads = []

    def read_layout():
        layout_reads.append(True)
        return training_progress.TrainingProgressLayout(96)

    def train(_runtime, _profiles, *, started_at, terminal_columns, report_output, strategy):
        assert started_at >= 0 and terminal_columns == 96 and strategy is None
        raise error("private training details")

    monkeypatch.setattr(training_progress, "ReadTrainingProgressLayout", read_layout)
    monkeypatch.setattr("trader.bootstrap.ExecuteSelectedTraining", train)
    assert Main(["--config", str(config), "train", "v2,v3", "--json"]) == 1
    assert layout_reads == [True]
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload.pop("diagnostic")["causes"][0]["error_type"] == error.__name__
    assert payload == {
        "status": "failed",
        "category": error.__name__,
    }
    assert "private training details" not in captured.out + captured.err


@pytest.mark.parametrize(("arguments", "forwarded"), [
    ((), ("train",)),
    (("v2", "d25"), ("train", "v2", "d25")),
])
def test_train_uses_one_bounded_linux_scope(tmp_path: Path, arguments, forwarded) -> None:
    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    _write_fake_entrypoint(venv_bin / "python3", f'exec "{sys.executable}" "$@"')
    _write_fake_entrypoint(venv_bin / "trader-server", "exit 99")
    _write_fake_entrypoint(venv_bin / "trader-cli", "exit 0")
    _write_fake_entrypoint(venv_bin / "uname", "printf 'Linux\\n'")
    _write_fake_entrypoint(venv_bin / "systemctl", "exit 0")
    _write_fake_entrypoint(venv_bin / "systemd-run", "printf '%s\\n' \"$@\"")
    config = tmp_path / "runtime.json"

    completed = subprocess.run(
        ("bash", str(ROOT / "run.sh"), "train", *arguments),
        cwd=ROOT,
        env={
            **os.environ,
            "PATH": f"{venv_bin}:{os.environ['PATH']}",
            "VENV_DIR": str(venv_bin.parent),
            "TRADER_CONFIG": str(config),
        },
        text=True,
        capture_output=True,
        check=False,
    )

    assert completed.returncode == 0
    assert "--property=MemoryHigh=4608M" in completed.stdout
    assert "--property=MemoryMax=5120M" in completed.stdout
    command = completed.stdout.splitlines()
    assert command[command.index("--") + 1:] == [str(venv_bin / "trader-cli"), "--config", str(config), *forwarded]


@pytest.mark.parametrize(("arguments", "command"), [
    ((), "train"),
    (("v2", "d25"), "train v2 d25"),
])
def test_run_script_warns_when_training_scope_is_unavailable(tmp_path: Path, arguments, command) -> None:
    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    _write_fake_entrypoint(venv_bin / "python3", f'exec "{sys.executable}" "$@"')
    _write_fake_entrypoint(venv_bin / "trader-server", "exit 99")
    _write_fake_entrypoint(venv_bin / "trader-cli", "printf 'cli:%s\\n' \"$*\"")
    _write_fake_entrypoint(venv_bin / "uname", "printf 'Linux\\n'")
    _write_fake_entrypoint(venv_bin / "systemctl", "exit 1")
    config = tmp_path / "runtime.json"

    completed = subprocess.run(
        ("bash", str(ROOT / "run.sh"), "train", *arguments),
        cwd=ROOT,
        env={
            **os.environ,
            "PATH": f"{venv_bin}:{os.environ['PATH']}",
            "VENV_DIR": str(venv_bin.parent),
            "TRADER_CONFIG": str(config),
        },
        text=True,
        capture_output=True,
        check=False,
    )

    assert completed.returncode == 0
    assert completed.stdout == f"cli:--config {config} {command}\n"
    assert "不能提供 cgroup 硬隔离" in completed.stderr


def test_run_script_rejects_an_unknown_profile_before_environment_setup(tmp_path: Path) -> None:
    missing_venv = tmp_path / "missing-venv"

    completed = subprocess.run(
        ("bash", str(ROOT / "run.sh"), "v9"),
        cwd=ROOT,
        env={**os.environ, "VENV_DIR": str(missing_venv)},
        text=True,
        capture_output=True,
        check=False,
    )

    assert completed.returncode == 2
    assert completed.stdout == ""
    assert completed.stderr == "档位列表只能包含 v1、v2、v3、v5，以逗号分隔且不得重复。\n"
    assert not missing_venv.exists()


@pytest.mark.parametrize("command", (
    "train-v9", "research-boards", "v8-panel", "v8-weights", "check", "download_train",
    "download_qfq", "download_risk", "download_scheduled",
))
def test_removed_data_commands_are_rejected_before_configuration(command):
    with pytest.raises(SystemExit) as error:
        Main(["--config", "/unavailable/runtime.json", command])
    assert error.value.code == 2


def test_powershell_help_uses_the_same_command_groups() -> None:
    powershell = (ROOT / "run.ps1").read_text(encoding="utf-8")
    shell_help = subprocess.run(
        ("bash", str(ROOT / "run.sh"), "-h"),
        cwd=ROOT, text=True, capture_output=True, check=True, timeout=10,
    ).stdout.rstrip("\n")
    powershell_help = powershell.split('    @"\n', 1)[1].split('\n"@ | Write-Host', 1)[0]

    assert powershell_help.replace(".\\run.ps1", "./run.sh") == shell_help
    assert '$ForwardArgs[1] -cnotin @("fill", "gpt")' in powershell
    assert "日常使用（不做离线研究）:" in powershell
    assert "下载与训练:" in powershell
    assert ".\\run.ps1                         默认启动 V1、V2、V3、V5\n" in powershell
    assert ".\\run.ps1 v1,v2,v3,v5             同时启动四档，可在网页上切换" in powershell
    assert "research-history" not in powershell
    assert "research-screen" not in powershell
    assert "--allow-partial-history" not in powershell
    assert "档位以逗号分隔。省略档位时使用配置中的默认列表。" in powershell
    assert "& $SelectedEntryPoint --help" in powershell
    assert "$ForwardArgs = @($Selection)" in powershell
    assert "^v(1|2|3|5)(,v(1|2|3|5))*$" in powershell
    assert "config\\runtime.json" in powershell
    assert "config\\v2\\runtime.json" not in powershell
    assert '$PublicModes = @("help", "-h", "--help", "sync", "train")' in powershell
    assert "install-history-automation" not in powershell
    assert "uninstall-history-automation" not in powershell
    for removed in ("--repair-codes", "--json", "--diagnostics", "--fill", "高级配置", "工程Shadow"):
        assert removed not in powershell


def test_research_status_is_historical_only_and_does_not_create_runtime_files(
    tmp_path: Path,
    capsys,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime_dir = tmp_path / "runtime"
    config = _runtime_config(tmp_path)
    research_root = LoadRuntimeSettings(config).data_paths.research("v2")
    research_root.mkdir(parents=True)
    legacy_database = research_root / "samples.sqlite3"
    legacy_database.write_bytes(b"retired shared research database")

    assert Main(["--config", str(config), "research-status"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert "schema_version" not in payload
    assert payload["production_authority"] is False
    assert payload["validation_mode"] == "historical_only"
    assert payload["history_archive"] == {
        "snapshot_hash": None,
        "calendar_sessions": 0,
        "data_cutoff": None,
        "label_cutoff": None,
        "partition_count": 0,
        "point_in_time_parity": False,
        "production_authority": False,
        "reason": "history_snapshot_unavailable",
        "state": "unavailable",
        "universe_count": 0,
    }
    assert "baostock_history" not in payload
    assert payload["recorded_trade_dates"] == []
    assert payload["outcomes"]["initialized"] is False
    assert payload["blockers"] == ["target_selection_external_validation_required"]
    assert payload["target_selection"]["research_identity"] == "eleven_layer_full_population"
    assert payload["target_selection"]["strategies"] == ["tomorrow", "d25"]
    assert legacy_database.read_bytes() == b"retired shared research database"
    assert not (research_root / "experiments/historical_screening/samples.sqlite3").exists()
    assert not (research_root / "experiments/h1_point_in_time/samples.sqlite3").exists()
    assert payload["historical_screening"]["target_selection_evidence"] is False
    assert payload["tomorrow_historical"]["validation_mode"] == "historical_only"
    assert payload["tomorrow_historical_risk"] == {
        "model_artifact_hash": "",
        "production_authority": False,
        "report_hash": "",
        "status": "not_run",
    }
    assert payload["tomorrow_research"]["status"] == "blocked"
    assert payload["tomorrow_research"]["run_id"] is None
    assert payload["tomorrow_research"]["next_stage"] == "resource_probe"
    assert payload["tomorrow_research"]["input_prerequisite_status"] == "blocked"
    assert len(payload["tomorrow_research"]["input_prerequisite_hash"]) == 64
    assert payload["tomorrow_research"]["input_blockers"] == [
        "tomorrow_common_trading_days_below_1000",
        "tomorrow_h1_historical_data_insufficient",
        "tomorrow_terminal_holdout_below_200",
    ]
    assert payload["tomorrow_research"]["production_authority"] is False
    assert payload["retired_research"] == [
        {
            "blocker": "historical_point_in_time_missing",
            "research_identity": "historical_research_baseline",
            "status": "historical_rejected",
        },
        {
            "blocker": "fixed_historical_dates_missed",
            "research_identity": "preregistered_research",
            "status": "historical_collection_failed",
        },
    ]
    for retired in ("active_research", "promotion_blockers", "score_r7", "tomorrow_profile_comparison"):
        assert retired not in payload
    assert not runtime_dir.exists()


def test_tomorrow_training_resource_policy_is_two_threads_and_lower_priority(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed: list[int] = []
    monkeypatch.setattr(research_commands, "_TRAINING_PRIORITY_LOWERED", False)
    monkeypatch.setattr(research_commands.os, "name", "posix")
    monkeypatch.setattr(research_commands.os, "nice", observed.append)

    research_commands.ConfigureTrainingResources(2)
    research_commands.ConfigureTrainingResources(2)

    assert observed == [10]
    assert {
        os.environ[name]
        for name in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS")
    } == {"2"}


def test_research_status_and_h1_audit_read_the_same_registered_snapshot(tmp_path: Path, capsys) -> None:
    from tests.helpers.shared.configuration import SQLitePolicyFixture
    from trader.training.application.historical_label import HistoricalLabelPreregistrationService
    from trader.training.application.historical_screening import HistoricalSecurity
    from trader.training.domain.evaluation.h1_point_in_time import H1PointInTimeSpec
    from trader.training.entrypoints.h1_point_in_time import Main as h1_audit
    from trader.training.infra.research.h1_point_in_time_snapshot import SQLiteH1PointInTimeSnapshot

    config = _runtime_config(tmp_path)
    runtime = LoadRuntimeSettings(config)
    root = runtime.data_paths.research("v2")
    snapshot = SQLiteH1PointInTimeSnapshot(root, sqlite_policy=SQLitePolicyFixture(runtime))
    securities = (HistoricalSecurity("600001", "main", "A", False, False),)
    for spec in (H1PointInTimeSpec("tomorrow"), H1PointInTimeSpec("d25")):
        snapshot.register_universe(spec, securities)
    labels = HistoricalLabelPreregistrationService(snapshot).execute()

    assert h1_audit(["--config", str(config), "--runtime-dir", str(root)]) == 1
    audit = json.loads(capsys.readouterr().out)["strategies"]
    assert all(item["universe_count"] == 1 for item in audit)
    assert {item["strategy"]: item["manifest_hash"] for item in audit} == {
        item.strategy: item.h1_manifest_hash for item in labels.strategies
    }
    assert Main(["--config", str(config), "research-status"]) == 0
    status = json.loads(capsys.readouterr().out)["tomorrow_research"]
    assert status["input_prerequisite_status"] == "blocked"
    assert status["input_prerequisite_hash"] == labels.content_hash


def test_research_status_keeps_tomorrow_graph_conflict_out_of_h1_input_blockers(tmp_path: Path, monkeypatch) -> None:
    config = _runtime_config(tmp_path)

    class _ReadyPrerequisite:
        def inspect(self) -> TomorrowResearchPrerequisiteStatus:
            return TomorrowResearchPrerequisiteStatus("ready", "a" * 64)

    monkeypatch.setattr(research_commands, "_tomorrow_research_prerequisite", lambda _runtime, *, sqlite_policy: _ReadyPrerequisite())
    monkeypatch.setattr(
        research_commands.TomorrowResearchEvidenceIndex,
        "load_graph",
        lambda _project: (_ for _ in ()).throw(TomorrowResearchEvidenceIndexError("graph invalid")),
    )

    result = research_commands._read_tomorrow_research_status(LoadRuntimeSettings(config).data_paths.research("v2"), sqlite_policy=SQLitePolicyFixture())

    assert result["status"] == "artifact_conflict"
    assert result["input_prerequisite_status"] == "ready"
    assert result["input_prerequisite_hash"] == "a" * 64
    assert result["input_blockers"] == []
    assert result["production_blockers"] == ["tomorrow_research_artifact_invalid"]


def test_research_status_reports_h1_conflict_as_the_input_boundary(tmp_path: Path, monkeypatch) -> None:
    config = _runtime_config(tmp_path)

    class _BrokenPrerequisite:
        def inspect(self) -> TomorrowResearchPrerequisiteStatus:
            raise H1PointInTimeSnapshotConflictError("H1 archive invalid")

    monkeypatch.setattr(research_commands, "_tomorrow_research_prerequisite", lambda _runtime, *, sqlite_policy: _BrokenPrerequisite())

    result = research_commands._read_tomorrow_research_status(LoadRuntimeSettings(config).data_paths.research("v2"), sqlite_policy=SQLitePolicyFixture())

    assert result["status"] == "artifact_conflict"
    assert result["input_prerequisite_status"] == "artifact_conflict"
    assert result["input_prerequisite_hash"] == ""
    assert result["input_blockers"] == ["h1_archive_invalid"]
    assert result["production_blockers"] == ["tomorrow_research_artifact_invalid"]


@pytest.mark.parametrize(
    "command",
    (
        "download",
        "download-train",
        "qfq_download",
        "risk_download",
        "train-v2",
        "train-v3",
        "train-both",
        "migrate-v17",
        "recommendation-archive",
        "tomorrow-cutover-evidence",
        "research-r7-dossier",
        "research-tomorrow-profile-report",
        "research-history",
        "research-screen",
        "research-baostock-history",
        "research-history-download",
        "research-backtest",
        "research-r6-screen",
        "research-r6-daily-screen",
        "research-r6-stability-screen",
        "research-tomorrow-p2-screen",
        "research-tomorrow-v1-v2-holdout",
        "research-tomorrow-v2-risk-validation",
        "serve",
        "app",
    ),
)
def test_removed_legacy_cli_commands_are_rejected(command: str) -> None:
    with pytest.raises(SystemExit) as error:
        BuildParser().parse_args([command])
    assert error.value.code == 2


def test_start_scripts_do_not_map_legacy_environment_names() -> None:
    shell = (ROOT / "run.sh").read_text(encoding="utf-8")
    powershell = (ROOT / "run.ps1").read_text(encoding="utf-8")

    assert "${HOST" not in shell
    assert "${PORT" not in shell
    assert "$env:HOST" not in powershell
    assert "$env:PORT" not in powershell
    assert "TRADER_HOST" in shell and "TRADER_PORT" in shell
    assert "TRADER_HOST" in powershell and "TRADER_PORT" in powershell


def test_entrypoints_and_lock_are_runtime_directory_relative() -> None:
    server = (ROOT / "src/trader/entrypoints/server.py").read_text(encoding="utf-8")
    lock = (ROOT / "src/trader/infra/process_lock.py").read_text(encoding="utf-8")

    assert 'ProcessLock(settings.runtime_dir / "server.lock")' in server
    assert "class ProcessLock" in lock
    assert ".runtime/v17" not in server
    assert ".runtime/v17" not in lock


def test_server_lock_conflict_explains_the_existing_service_and_safe_restart(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class _LockedProcess:
        def __init__(self, _path: Path) -> None:
            pass

        def acquire(self) -> None:
            raise ProcessLockError(f"trader-server is already running for {tmp_path}")

    settings = SimpleNamespace(
        runtime_dir=tmp_path,
        server=SimpleNamespace(host="127.0.0.1", port=5050, allow_insecure_non_loopback=False),
    )

    def forbidden_build(*args, **kwargs):
        raise AssertionError("duplicate server must be rejected before loading resources")

    monkeypatch.setattr("trader.bootstrap.BuildSystem", forbidden_build)
    monkeypatch.setattr(server_module, "LoadRuntimeSettings", lambda _path: settings)
    monkeypatch.setattr(server_module, "ProcessLock", _LockedProcess)

    with pytest.raises(SystemExit) as error:
        server_module.Main(["--config", str(tmp_path / "runtime.json"), "v2"])

    message = str(error.value)
    assert "trader-server is already running" in message
    assert "现有服务地址->http://127.0.0.1:5050" in message
    assert "请在原启动终端按 Ctrl+C 正常停止后，再运行原启动命令（./run.sh 或 .\\run.ps1）" in message
    assert "不要删除 server.lock" in message


def test_budget_uses_its_own_file_and_never_opens_the_legacy_runtime_name(tmp_path, monkeypatch) -> None:
    from tests.helpers.shared.cold_start import BuildColdStartConfig
    from trader.bootstrap import BuildSystem
    from trader.recommendation.infra.runtime import publication_persistence

    paths = []
    state_file = publication_persistence.BudgetStateFile

    def observe(path, *args, **kwargs):
        paths.append(path)
        return state_file(path, *args, **kwargs)

    monkeypatch.setattr(publication_persistence, "BudgetStateFile", observe)
    system = BuildSystem(BuildColdStartConfig(tmp_path))

    assert paths == [system.settings.runtime_dir / "deepseek/state.json"]
    assert not paths[0].exists()
    assert not (system.settings.runtime_dir / "runtime.sqlite3").exists()
