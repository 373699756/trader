"""Keep sibling reference databases inside the test's own temporary directory."""

from pathlib import Path

import pytest


@pytest.fixture
def tmp_path(tmp_path: Path) -> Path:
    # A history root and its sibling reference directory form one publication.
    # With the plain pytest path all cases in a worker share the same parent.
    work = tmp_path / "work"
    work.mkdir()
    return work
