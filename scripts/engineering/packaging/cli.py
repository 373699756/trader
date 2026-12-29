#!/usr/bin/env python3
"""Install the built wheel outside the repository and verify public entrypoints and resources."""

from __future__ import annotations

from scripts.core.paths import PROJECT_ROOT as TOOL_ROOT

import argparse
import json
import os
import subprocess
import sysconfig
import tempfile
import venv
from pathlib import Path

PROJECT_ROOT = TOOL_ROOT


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist-dir", type=Path, default=PROJECT_ROOT / "dist")
    parser.add_argument(
        "--runtime-config",
        type=Path,
        default=PROJECT_ROOT / "config" / "runtime.json",
    )
    parser.add_argument("--use-environment-pip", action="store_true",
                        help="Use the invoking environment's existing pip through the dependency site; do not bootstrap bundled pip.")
    return parser


def _verify_wheel_install(*, dist_dir: Path, runtime_config: Path, use_environment_pip: bool = False) -> dict[str, object]:
    wheels = tuple(sorted(dist_dir.resolve().glob("*.whl"), key=lambda path: path.stat().st_mtime_ns))
    if not wheels:
        raise FileNotFoundError("no wheel exists in the requested dist directory")
    wheel = wheels[-1]
    with tempfile.TemporaryDirectory(prefix="trader-wheel-install-") as temporary_name:
        temporary = Path(temporary_name)
        environment = temporary / "venv"
        venv.EnvBuilder(with_pip=not use_environment_pip, system_site_packages=True).create(environment)
        python = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python3")
        cli = environment / ("Scripts/trader-cli.exe" if os.name == "nt" else "bin/trader-cli")
        dependency_site = Path(sysconfig.get_paths()["purelib"]).resolve()
        installed_site = subprocess.run(
            (str(python), "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"),
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        Path(installed_site, "trader-build-dependencies.pth").write_text(
            f"{dependency_site}{os.linesep}", encoding="utf-8"
        )
        clean_environment = dict(os.environ)
        clean_environment.pop("PYTHONPATH", None)
        subprocess.run(
            (
                str(python),
                "-m",
                "pip",
                "install",
                "--no-index",
                "--disable-pip-version-check",
                "--no-deps",
                str(wheel),
            ),
            cwd=temporary,
            env=clean_environment,
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            (str(cli), "--config", str(runtime_config.resolve()), "validate-config"),
            cwd=temporary,
            env=clean_environment,
            check=True,
            capture_output=True,
            text=True,
        )
        evidence_commands = (
            "research-h1-capability",
            "research-data-qualification",
            "research-industry-audit",
            "research-terminal-holdout",
            "research-selection",
        )
        for command in evidence_commands:
            subprocess.run(
                (str(cli), command, "--help"),
                cwd=temporary,
                env=clean_environment,
                check=True,
                capture_output=True,
                text=True,
                timeout=30,
            )
        missing_history = temporary / "missing-history"
        smoke = subprocess.run(
            (
                str(cli),
                "--config",
                str(runtime_config.resolve()),
                "research-industry-audit",
                "--history-root",
                str(missing_history),
            ),
            cwd=temporary,
            env=clean_environment,
            check=False,
            capture_output=True,
            text=True,
        )
        smoke_report = json.loads(smoke.stdout)
        if (
            smoke.returncode != 2
            or smoke_report.get("status") != "audit_failed"
            or smoke_report.get("production_authority") is not False
            or missing_history.exists()
        ):
            raise RuntimeError("installed industry audit did not fail closed without archive writes")
        missing_selection = temporary / "missing-selection"
        selection_smoke = subprocess.run(
            (
                str(cli),
                "--config",
                str(runtime_config.resolve()),
                "research-selection",
                "--evidence-dir",
                str(missing_selection),
            ),
            cwd=temporary,
            env=clean_environment,
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
        selection_report = json.loads(selection_smoke.stdout)
        if (
            selection_smoke.returncode != 2
            or selection_report.get("status") != "execution_failed"
            or selection_report.get("production_authority") is not False
            or missing_selection.exists()
        ):
            raise RuntimeError("installed selection study did not fail closed without evidence writes")
        subprocess.run(
            (str(python), "-m", "pip", "check"),
            cwd=temporary,
            env=clean_environment,
            check=True,
            capture_output=True,
            text=True,
        )
        probe = subprocess.run(
            (str(python), "-c", _RESOURCE_PROBE, str(PROJECT_ROOT)),
            cwd=temporary,
            env=clean_environment,
            check=True,
            capture_output=True,
            text=True,
        )
        payload = json.loads(probe.stdout)
    if not isinstance(payload, dict):
        raise TypeError("wheel resource probe returned an invalid result")
    return {
        "status": "passed",
        "wheel": wheel.name,
        "resource_count": payload["resource_count"],
        "installed_outside_repository": payload["installed_outside_repository"],
        "research_evidence_commands_verified": len(evidence_commands),
        "missing_history_read_only_smoke": "passed",
        "missing_selection_read_only_smoke": "passed",
        "pip_provider": "invoking_environment" if use_environment_pip else "bundled_ensurepip",
    }


_RESOURCE_PROBE = r"""
import json
import sys
from importlib import resources
from pathlib import Path

import trader

repository = Path(sys.argv[1]).resolve()
installed = Path(trader.__file__).resolve()
web = repository / "src" / "trader" / "web"
required = {"templates/index.html", "static/dashboard.css", "static/dashboard.js", "static/freeze_payload.js"}
required.update(
    path.relative_to(web).as_posix()
    for path in (web / "static").rglob("*")
    if path.is_file() and path.suffix in {".css", ".js", ".svg"}
)
for relative in sorted(required):
    content = resources.files("trader.web").joinpath(relative).read_bytes()
    if not content or content != (web / relative).read_bytes():
        raise RuntimeError(f"wheel resource is empty or stale: trader.web/{relative}")
if not resources.files("trader.http_api").joinpath("py.typed").is_file():
    raise RuntimeError("wheel is missing the HTTP API type marker")
try:
    installed.relative_to(repository)
    outside = False
except ValueError:
    outside = True
if not outside:
    raise RuntimeError("wheel import resolved inside the repository")
print(json.dumps({"installed_outside_repository": outside, "resource_count": len(required)}, sort_keys=True))
"""


def Main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    result = _verify_wheel_install(dist_dir=args.dist_dir, runtime_config=args.runtime_config,
                                 use_environment_pip=args.use_environment_pip)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2))
    return 0
