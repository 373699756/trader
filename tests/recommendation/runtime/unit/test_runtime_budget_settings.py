from __future__ import annotations

import pytest

from tests.helpers.recommendation.config_documents import RUNTIME_CONFIG, RuntimeDocument, WriteRuntimeConfig
from trader.infra.settings import ConfigurationError, LoadRuntimeSettings


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (
            lambda raw: raw["market_data"]["cache_policy"].update({"unallocated_bytes": 0}),
            "cache group limits and unallocated bytes must sum",
        ),
        (
            lambda raw: raw["market_data"]["cache_policy"]["datasets"].update({"model_publication_metadata": {}}),
            "complete unified data-plane dataset set",
        ),
        (lambda raw: raw["market_data"]["cache_policy"].pop("groups"), "cache_policy.groups"),
        (
            lambda raw: raw["market_data"]["cache_policy"].update({"unknown": True}),
            "cache_policy contains unknown keys",
        ),
        (
            lambda raw: raw["market_data"]["cache_policy"].update({"policy_version": "unknown"}),
            "cache_policy contains unknown keys",
        ),
        (
            lambda raw: raw["market_data"]["cache_policy"].update({"estimator": "unknown"}),
            "estimator must be canonical_json_utf8",
        ),
        (
            lambda raw: raw["performance_budgets"]["memory"].update({"cache_total_bytes": 268435456}),
            "performance_budgets.memory contains unknown keys",
        ),
        (
            lambda raw: raw["market_data"].update({"single_flight": False}),
            "single_flight must remain enabled",
        ),
    ],
)
def test_current_cache_and_performance_configuration_rejects_missing_unknown_or_drift(
    tmp_path, mutate, message
) -> None:
    raw = RuntimeDocument()
    mutate(raw)
    changed_path = WriteRuntimeConfig(tmp_path, raw)

    with pytest.raises(ConfigurationError, match=message):
        LoadRuntimeSettings(changed_path)


def test_runtime_tuning_values_are_loaded_from_their_single_configuration_owner(tmp_path) -> None:
    raw = RuntimeDocument()
    raw["pipeline"]["round_timeout_seconds"] = 119
    raw["pipeline"]["shutdown_timeout_seconds"] = 17.5
    raw["pipeline"]["cadence_seconds"]["candidate_quotes"]["before_close"] = 11
    raw["market_data"]["cache_policy"]["datasets"]["candidate_quotes"]["capacity"] = 11000
    raw["performance_budgets"]["workload"].update({"market_rows": 5499, "candidate_rows": 1079})
    raw["performance_budgets"]["rounds"].update({"warmup": 2, "measurement": 4})
    raw["performance_budgets"]["latency_p95_ms"]["market_normalization"] = 251
    raw["performance_budgets"]["data_age_p95_seconds"]["candidate_main"] = 6
    raw["performance_budgets"]["memory"].update(
        {"process_peak_rss_bytes": 2147483649, "growth_percent": 21}
    )
    raw["performance_budgets"]["relative_regression_percent"] = 6
    raw["performance_budgets"]["database"]["hdd"].update(
        {"sqlite_improvement_percent": 11, "parquet_improvement_percent": 16, "minimum_wins": 3}
    )
    raw["sqlite_policy"]["hdd"]["read_window_rows"] = 513

    runtime = LoadRuntimeSettings(WriteRuntimeConfig(tmp_path, raw))

    assert runtime.pipeline.round_timeout_seconds == 119
    assert runtime.pipeline.shutdown_timeout_seconds == 17.5
    assert runtime.pipeline.cadence_seconds["candidate_quotes"]["before_close"] == 11
    assert runtime.market_data.cache_policy.datasets["candidate_quotes"].capacity == 11000
    assert runtime.performance_budgets.workload.market_rows == 5499
    assert runtime.performance_budgets.workload.candidate_rows == 1079
    assert runtime.performance_budgets.rounds.warmup == 2
    assert runtime.performance_budgets.rounds.measurement == 4
    assert runtime.performance_budgets.latency_p95_ms["market_normalization"] == 251
    assert runtime.performance_budgets.data_age_p95_seconds["candidate_main"] == 6
    assert runtime.performance_budgets.memory.process_peak_rss_bytes == 2147483649
    assert runtime.performance_budgets.memory.growth_percent == 21
    assert runtime.performance_budgets.relative_regression_percent == 6
    assert runtime.performance_budgets.database.hdd.minimum_wins == 3
    assert runtime.sqlite_policy.hdd.read_window_rows == 513


def test_runtime_rejects_round_timeout_above_business_limit(tmp_path) -> None:
    raw = RuntimeDocument()
    raw["pipeline"]["round_timeout_seconds"] = 180.001

    with pytest.raises(ConfigurationError, match="round_timeout_seconds"):
        LoadRuntimeSettings(WriteRuntimeConfig(tmp_path, raw))


def test_sqlite_policy_changes_do_not_invalidate_feature_identity(tmp_path) -> None:
    baseline = LoadRuntimeSettings(RUNTIME_CONFIG)
    raw = RuntimeDocument()
    raw["sqlite_policy"]["hdd"]["read_window_rows"] = 513

    changed = LoadRuntimeSettings(WriteRuntimeConfig(tmp_path, raw))

    assert changed.sqlite_policy.hdd.read_window_rows == 513
    assert changed.config_version == baseline.config_version


@pytest.mark.parametrize(
    ("medium", "field", "value"),
    (
        ("hdd", "connection_timeout_seconds", 0),
        ("ssd", "read_window_rows", 0),
        ("hdd", "transaction_batch_rows", True),
        ("ssd", "checkpoint_mode", "UNKNOWN"),
    ),
)
def test_sqlite_policy_rejects_invalid_values(tmp_path, medium: str, field: str, value: object) -> None:
    raw = RuntimeDocument()
    raw["sqlite_policy"][medium][field] = value

    with pytest.raises(ConfigurationError):
        LoadRuntimeSettings(WriteRuntimeConfig(tmp_path, raw))


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (
            lambda raw: raw["performance_budgets"]["workload"].update(
                {"market_rows": 100, "candidate_rows": 101}
            ),
            "candidate rows cannot exceed market rows",
        ),
        (
            lambda raw: raw["pipeline"]["cadence_seconds"].pop("candidate_quotes"),
            "complete task and phase set",
        ),
        (
            lambda raw: raw["performance_budgets"]["latency_p95_ms"].pop("market_normalization"),
            "complete metric set",
        ),
    ],
)
def test_runtime_tuning_rejects_invalid_relationships_or_incomplete_metric_sets(
    tmp_path, mutate, message
) -> None:
    raw = RuntimeDocument()
    mutate(raw)

    with pytest.raises(ConfigurationError, match=message):
        LoadRuntimeSettings(WriteRuntimeConfig(tmp_path, raw))


def test_priority_reserve_must_leave_capacity_for_normal_events(tmp_path) -> None:
    raw = RuntimeDocument()
    raw["pipeline"]["priority_queue_size"] = raw["pipeline"]["event_queue_size"]
    changed_path = WriteRuntimeConfig(tmp_path, raw)

    with pytest.raises(ConfigurationError, match="priority_queue_size must be smaller"):
        LoadRuntimeSettings(changed_path)
