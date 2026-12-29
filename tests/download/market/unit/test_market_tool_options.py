"""Check security master coverage controls."""

import pytest

from scripts.download.market import cli as market_cli
from scripts.download.market import commands as market_commands
from tests.helpers.shared.tool_cli import CommandValue


def test_security_master_minimum_rows_is_positive_and_preserves_default():
    default_options = market_cli.ParseOptions(market_cli.BuildParser("security-master").parse_args([]))
    default, = market_commands.BuildCommands(default_options)
    assert CommandValue(default, "--minimum-rows") == "4000"
    options = market_cli.ParseOptions(market_cli.BuildParser("security-master").parse_args(["--minimum-rows", "5000"]))
    selected, = market_commands.BuildCommands(options)
    assert CommandValue(selected, "--minimum-rows") == "5000"
    with pytest.raises(ValueError, match="positive"):
        market_cli.ParseOptions(market_cli.BuildParser("security-master").parse_args(["--minimum-rows", "0"]))
