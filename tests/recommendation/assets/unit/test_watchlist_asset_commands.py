"""Keep packaged watchlist checks read-only and generation explicit."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock

from scripts.recommendation.assets import cli as assets_cli


def test_asset_consistency_cannot_write_and_generation_reuses_the_same_rendering(monkeypatch) -> None:
    from scripts.recommendation.assets import generation

    source = Mock(spec=Path)
    source.read_text.return_value = '{"codes":["600000"],"label":"观察"}'
    asset = Mock(spec=Path)
    asset.is_file.return_value = True
    expected = '(function(){"use strict";window.TraderLongWatchlistData=Object.freeze({"codes":["600000"],"label":"观察"});})();\n'
    asset.read_text.return_value = expected
    monkeypatch.setattr(generation, "CONFIG_PATH", source)
    monkeypatch.setattr(generation, "ASSET_PATH", asset)

    checked = assets_cli.Run("assets", [])
    assert checked.exit_code == 0
    assert checked.payload["summary"] == {"asset_matches_source": True, "read_only": True}
    asset.write_text.assert_not_called()

    generated = assets_cli.Run("assets-generate", [])
    assert generated.exit_code == 0
    assert generated.payload["state"] == "generated"
    asset.write_text.assert_called_once_with(expected, encoding="utf-8")
    assert source.read_text.call_count == 2


def test_asset_mismatch_is_a_failed_read_only_result(monkeypatch) -> None:
    from scripts.recommendation.assets import generation

    asset = Mock(spec=Path)
    asset.is_file.return_value = False
    monkeypatch.setattr(generation, "ASSET_PATH", asset)
    monkeypatch.setattr(generation, "RenderAsset", lambda: "expected")
    outcome = assets_cli.Run("assets", [])
    assert outcome.exit_code == 1
    assert outcome.payload["status"] == "failed"
    asset.write_text.assert_not_called()
