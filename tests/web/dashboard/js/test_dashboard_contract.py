"""Dashboard JavaScript contracts exercised by Node."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.contract
@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is required")
@pytest.mark.parametrize(
    "script", ("test_dashboard_state.js", "test_dashboard_stream_polling.js", "test_empty_recommendations.js")
)
def test_dashboard_state_contract(script: str) -> None:
    # This bounds the test process, including cold Node.js startup under parallel test load.
    result = subprocess.run(
        ["node", str(Path(__file__).with_name(script))],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr or result.stdout
