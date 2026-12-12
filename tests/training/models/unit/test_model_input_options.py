from __future__ import annotations

from tests.helpers.shared.tool_cli import BuildToolCommands, ToolOptionsFixture


def test_model_inputs_forwards_the_selected_runtime_configuration() -> None:
    options = ToolOptionsFixture("model-inputs", "--runtime-config", "config/runtime.json")
    command = BuildToolCommands(options, python_executable="/python3")[0]
    assert command.argv[command.argv.index("--runtime-config") + 1] == str(options.runtime_config)
