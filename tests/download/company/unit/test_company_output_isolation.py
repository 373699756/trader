"""Company audit outputs stay separate from external runtime data too."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.download.company.cli import BuildParser, ParseOptions
from scripts.download.company.commands import BuildCommands
from scripts.download.company.options import CompanyOptions
from scripts.download.company.output_paths import RequireIsolatedReplay


@pytest.mark.parametrize("relation", ("same", "child", "parent", "symlink"))
def test_replay_rejects_every_overlap_before_writing(tmp_path: Path, relation: str) -> None:
    protected = tmp_path / "current" / "data"
    protected.mkdir(parents=True)
    replay = protected if relation == "same" else protected / "replay" if relation == "child" else protected.parent
    if relation == "symlink":
        replay = tmp_path / "linked"
        replay.symlink_to(protected, target_is_directory=True)
    before = sorted(str(path) for path in tmp_path.rglob("*"))
    with pytest.raises(ValueError, match="company_replay_overlaps"):
        RequireIsolatedReplay(replay, (protected,))
    assert sorted(str(path) for path in tmp_path.rglob("*")) == before


def test_public_replay_rejects_external_current_data_before_dispatch(tmp_path: Path, monkeypatch) -> None:
    import trader.infra.settings

    data_dir = tmp_path / "current" / "data"
    runtime = SimpleNamespace(
        project_root=tmp_path / "product", runtime_dir=tmp_path / "current" / "runtime",
        data_paths=SimpleNamespace(root=data_dir, company=data_dir / "facts.sqlite3", company_sources=data_dir / "raw.sqlite3"),
    )
    monkeypatch.setattr(trader.infra.settings, "LoadRuntimeSettings", lambda config: runtime)
    options = CompanyOptions("company-resume", company_replay_directory=data_dir / "replay")
    with pytest.raises(ValueError, match="company_replay_overlaps"):
        BuildCommands(options)
    assert not data_dir.exists()


def test_independent_replay_is_only_validated_without_creating_it(tmp_path: Path) -> None:
    replay = tmp_path / "diagnostic" / "replay"
    RequireIsolatedReplay(replay, (tmp_path / "product", tmp_path / "current"))
    assert not replay.exists()


@pytest.mark.parametrize("existing", ("directory", "symlink"))
def test_public_ocr_replay_rejects_used_paths_before_dispatch(tmp_path: Path, monkeypatch, existing: str) -> None:
    import trader.infra.settings

    runtime = SimpleNamespace(project_root=tmp_path / "project", runtime_dir=tmp_path / "runtime",
        data_paths=SimpleNamespace(root=tmp_path / "data"))
    monkeypatch.setattr(trader.infra.settings, "LoadRuntimeSettings", lambda config: runtime)
    directory = tmp_path / "audit"
    if existing == "directory":
        directory.mkdir()
    else:
        directory.symlink_to(tmp_path / "missing", target_is_directory=True)
    options = CompanyOptions("company-resume", company_replay_directory=directory, company_ocr_audit=True)
    args = BuildParser("company-resume").parse_args(("--company-ocr-audit", "--company-replay-directory", str(directory)))
    with pytest.raises(ValueError, match="company_ocr_audit_directory_exists"):
        ParseOptions(args)
    with pytest.raises(ValueError, match="company_ocr_audit_directory_exists"):
        BuildCommands(options)
    assert not (tmp_path / "missing").exists()
