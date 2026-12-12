"""Use the selected checkout for the annual database layout comparison."""

from dataclasses import replace

from scripts.infra.database.database_layout_comparison import _annual_history_configuration
from tests.helpers.download.configuration import HistorySyncConfigurationFixture


def test_annual_comparison_configuration_uses_the_selected_checkout_defaults(tmp_path, monkeypatch):
    checkout = tmp_path / "selected-checkout"
    root, history = tmp_path / "work", tmp_path / "specific-history"
    configured = HistorySyncConfigurationFixture(tmp_path / "configured-history", tmp_path / "configured-reference")
    selected = []

    def load(received_checkout, paths):
        selected.append((received_checkout, paths.root, paths.reference))
        return replace(configured, reference_root=paths.reference)

    monkeypatch.setattr("trader.download.infra.download_settings.LoadHistorySyncConfiguration", load)
    actual = _annual_history_configuration(checkout, root, history)
    assert selected == [(checkout, root, root / "metadata")]
    assert actual.history_root == history and actual.reference_root == root / "metadata"
    assert actual.sessions == 2000 and actual.minimum_free_bytes == 0
    assert actual.reread_sessions == configured.reread_sessions
    assert actual.download_batch_size == configured.download_batch_size
    assert actual.history_workers == configured.history_workers
    assert actual.supplier_timeout_seconds == configured.supplier_timeout_seconds
    assert actual.write_batches == configured.write_batches
