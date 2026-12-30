
from datetime import date, timedelta
from pathlib import Path

import pytest

from tests.helpers.shared.configuration import SQLitePolicyFixture
from tests.helpers.training.training_resources import TrainingSampleSettingsFixture
from trader.infra.sqlite_codec import EncodeDate
from trader.infra.sqlite_connection import SQLiteSession, SQLiteTransaction
from trader.training.domain.training_dates import BuildTrainingDateSplit
from trader.training.infra.d25.v3.contracts import V3_D25_HEAD
from trader.training.infra.sample_index import SQLiteTrainingSampleIndex, TrainingSample


def _sample(code: str, day: date, hit: int | None = 1, industry: str = "银行") -> TrainingSample:
    return TrainingSample(code, day, "main", industry, 1_000_000.0, (0.1,) * 5, hit)


def test_industry_statistics_accumulate_by_date_and_count_zero_labels(tmp_path: Path) -> None:
    first, second = date(2025, 1, 2), date(2025, 1, 3)
    with SQLiteTrainingSampleIndex(
        tmp_path / "samples.sqlite3",
        V3_D25_HEAD.feature_manifest.names,
        sqlite_policy=SQLitePolicyFixture(),
        sample_settings=TrainingSampleSettingsFixture(),
    ) as index:
        index.add_final(
            (
                _sample("600001", second, None),
                _sample("600001", first, 0),
                _sample("600002", first, None, "保险"),
                _sample("600003", first, None),
            )
        )
        index.add_final(())
        index.add_final((_sample("600004", first, 1), _sample("600002", second, 0, "保险")))
        rows = index._connection.run("SELECT trade_date, industry, target, sample_count FROM sample_statistics")
        assert {tuple(row) for row in rows} == {
            (EncodeDate(first), "银行", "rows", 3),
            (EncodeDate(first), "银行", "target_d25_class", 2),
            (EncodeDate(first), "保险", "rows", 1),
            (EncodeDate(second), "银行", "rows", 1),
            (EncodeDate(second), "保险", "rows", 1),
            (EncodeDate(second), "保险", "target_d25_class", 1),
        }


@pytest.mark.parametrize("failure", (None, RuntimeError, InterruptedError))
def test_large_matrices_release_mappings_and_files_on_every_exit(tmp_path, monkeypatch, failure):
    split = BuildTrainingDateSplit(
        tuple(date(2021, 1, 1) + timedelta(days=i) for i in range(1600)), parent_manifest_hash="a" * 64
    )
    with SQLiteTrainingSampleIndex(
        tmp_path / "samples.sqlite3",
        V3_D25_HEAD.feature_manifest.names,
        sqlite_policy=SQLitePolicyFixture(),
        sample_settings=TrainingSampleSettingsFixture(matrix_memory_bytes=1),
    ) as index:
        index.add_final((_sample("600001", split.model_fit_dates[0]),))
        index.prepare_for_model_fitting(split)
        counts = index.industry_counts(V3_D25_HEAD)[0]
        buffers = []
        try:
            with index.d25_probability_training_data(counts, V3_D25_HEAD, lambda: None) as (matrix, _dates):
                buffers.extend((matrix.features.base, matrix.labels.base))
                assert matrix.features.flags.c_contiguous
                assert matrix.features.tolist() == [[0.1] * 5]
                assert tuple(tmp_path.glob("sample-fit-*"))
                if failure is not None:
                    raise failure("fixture exit")
        except (RuntimeError, InterruptedError) as exc:
            assert failure is not None and type(exc) is failure
        assert all(buffer.closed for buffer in buffers)
        assert not tuple(tmp_path.glob("sample-fit-*"))


def test_sample_index_distinguishes_pending_from_misses_and_keeps_date_order(tmp_path: Path) -> None:
    split = BuildTrainingDateSplit(
        tuple(date(2021, 1, 1) + timedelta(days=i) for i in range(1600)), parent_manifest_hash="a" * 64,
    )
    fit, validation = split.model_fit_dates[0], split.confirmation_dates[0]
    with SQLiteTrainingSampleIndex(
        tmp_path / "samples.sqlite3", V3_D25_HEAD.feature_manifest.names, sqlite_policy=SQLitePolicyFixture(),
        sample_settings=TrainingSampleSettingsFixture(),
    ) as index:
        index.add_final(
            _sample(f"{code:06d}", day, code % 2 if code else None)
            for day in (validation, fit) for code in reversed(range(300))
        )
        index.prepare_for_model_fitting(split)
        counts, = index.industry_counts(V3_D25_HEAD)
        assert counts.training == counts.validation == 299
        assert index.d25_validation_counts() == (300, 299)
        for partition in ("training", "validation"):
            batches = tuple(index.iter_batches("银行", V3_D25_HEAD, partition))
            assert tuple(len(batch.codes) for batch in batches) == (256, 43)
            assert [code for batch in batches for code in batch.codes] == [f"{n:06d}" for n in range(1, 300)]
            assert [int(hit) for batch in batches for hit in batch.labels] == [n % 2 for n in range(1, 300)]
        columns = tuple(row[1] for row in index._connection.run("PRAGMA table_info(samples)"))
        assert tuple(name for name in columns if name.startswith("target_")) == ("target_d25_class",)


def test_sample_index_has_only_the_shared_tables_and_one_build_transaction(tmp_path: Path) -> None:
    start = date(2025, 1, 1)
    with SQLiteTrainingSampleIndex(
        tmp_path / "samples.sqlite3",
        V3_D25_HEAD.feature_manifest.names,
        sqlite_policy=SQLitePolicyFixture(),
        sample_settings=TrainingSampleSettingsFixture(),
    ) as index:
        for offset in range(10):
            day = start + timedelta(days=offset)
            index.add_final(_sample(f"{code:06d}", day) for code in range(100))

        tables = {
            str(row[0])
            for row in index._connection.run("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        }
        assert tables == {"sample_contract", "sample_split_dates", "samples", "sample_statistics", "sample_day_diagnostics"}
        assert index._connection.in_transaction is True
        assert index.count() == 1_000


def test_sample_index_rolls_back_the_whole_workspace_build_on_failure(tmp_path: Path) -> None:
    path = tmp_path / "samples.sqlite3"
    with pytest.raises(RuntimeError, match="forced"):
        with SQLiteTrainingSampleIndex(
            path,
            V3_D25_HEAD.feature_manifest.names,
            sqlite_policy=SQLitePolicyFixture(),
            sample_settings=TrainingSampleSettingsFixture(),
        ) as index:
            index.add_final((_sample("600001", date(2025, 1, 1)),))
            raise RuntimeError("forced")

    with SQLiteSession(path) as connection, SQLiteTransaction(connection):
        assert tuple(connection.run("SELECT COUNT(*) FROM samples").fetchone()) == (0,)
