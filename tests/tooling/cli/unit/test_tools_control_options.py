"""Worker controls must stay local to their selected actions."""

import pytest

from scripts.download.history import cli as history_cli
from scripts.download.market import cli as market_cli
from scripts.training import cli as training_cli


def test_worker_controls_are_not_accepted_by_other_actions():
    with pytest.raises(SystemExit):
        history_cli.BuildParser("history").parse_args(["--flush-codes", "8"])
    with pytest.raises(SystemExit):
        market_cli.BuildParser("tencent").parse_args(["--minimum-rows", "5000"])
    with pytest.raises(SystemExit):
        training_cli.BuildParser("training-resources").parse_args(["--sessions", "64"])
