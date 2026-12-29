"""Dashboard JavaScript contracts exercised by Node."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.contract

_DASHBOARD_SCRIPTS = (
    "test_dashboard_state.js", "test_dashboard_stream_polling.js", "test_empty_recommendations.js", "test_outcome_analysis.js",
    "test_research_boards.js",
)


def test_dashboard_driver_covers_each_script_once() -> None:
    scripts = Path(__file__).parent.glob("test_*.js")
    assert sorted(_DASHBOARD_SCRIPTS) == sorted(script.name for script in scripts)


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is required")
@pytest.mark.parametrize("script", _DASHBOARD_SCRIPTS)
def test_dashboard_script_contract(script: str) -> None:
    # This bounds the test process, including cold Node.js startup under parallel test load.
    result = subprocess.run(
        ["node", str(Path(__file__).with_name(script))],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    if script in ("test_dashboard_state.js", "test_research_boards.js"):
        # An unresolved Promise alone does not keep Node alive until the last assertion.
        name = script.removeprefix("test_").removesuffix(".js").replace("_", " ")
        assert result.stdout.splitlines()[-1:] == [f"{name} contract passed"], result.stderr or result.stdout
