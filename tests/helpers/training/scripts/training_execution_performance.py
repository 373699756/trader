"""Execution benchmark admission uses frozen four-profile, three-workload evidence."""

from __future__ import annotations
import hashlib
import json
from collections.abc import Sequence
from pathlib import Path
from scripts.core.contracts import DiagnosticResult
from scripts.training.jobs.training_performance import SAMPLE_PREPARATION_CONTROLLED_CAUSE
from scripts.training.options import TrainingOptions

_PROFILES = ("v1", "v2", "v3", "v5")

_STRATEGIES = ("tomorrow", "d25")

BENCHMARK_MODES = ("baseline_before", "candidate", "baseline_after")
_D25_TARGET = {"identity": "mean_close_gain_d2_d5_at_least_100_bps", "threshold_bps": 100}
_TOMORROW_TARGET = "next_close_gain_at_least_500_bps"


def BenchmarkDigest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def RequireBenchmarkMapping(value: object) -> dict[str, object]:
    assert isinstance(value, dict)
    return value


def BenchmarkRecords(value: object) -> list[dict[str, object]]:
    assert isinstance(value, list)
    return [RequireBenchmarkMapping(item) for item in value]


def BenchmarkSummary(result: DiagnosticResult) -> dict[str, object]:
    assert result.payload is not None
    return RequireBenchmarkMapping(result.payload["summary"])


def _fingerprints(profiles: Sequence[str], *, d25_only: bool) -> list[dict[str, object]]:
    return [
        {"profile": profile, "strategy": strategy, "model_values_and_metrics_sha256": BenchmarkDigest(profile + strategy)}
        for profile in profiles
        for strategy in (("d25",) if d25_only else _STRATEGIES)
    ]


def _profile_results(mode: str, profiles: Sequence[str], reused: bool) -> list[dict[str, object]]:
    return [
        {
            "profile": profile,
            "status": "engineering_ready",
            "training_input_hash": BenchmarkDigest("input:" + profile),
            "d25_target": dict(_D25_TARGET),
            "reused": reused,
            "post_commit_issues": [],
            "delivery_issues": [],
            "heads": [
                {
                    "strategy": "d25",
                    "status": "engineering_ready",
                    "model_hash": BenchmarkDigest(mode + profile + ":utility"),
                    "probability_model_hash": BenchmarkDigest(mode + profile + ":event"),
                    "scoring_model_hash": BenchmarkDigest(mode + profile + ":bound"),
                    "report_hash": BenchmarkDigest(mode + profile + ":report"),
                }
            ],
        }
        for profile in profiles
    ]


def _terminal_shutdown(profiles: Sequence[str]) -> dict[str, object]:
    return {
        "shutdown": {
            "name": "training_executor", "completed": True, "timed_out": False, "cancelled_count": 0,
            "failure": None, "watchdog_started": True, "watchdog_failure": None,
        },
        "progress_shutdown": [
            {"profile": profile, "name": "progress_heartbeat", "completed": True, "timed_out": False,
             "cancelled_count": 0, "detail": ""}
            for profile in profiles
        ],
    }


def BuildBenchmarkRun(
    mode: str, profiles: Sequence[str], seconds: float, reused: bool, *, d25_only: bool = False,
) -> dict[str, object]:
    outcomes = _profile_results(mode, profiles, reused)
    artifacts = []
    tomorrow = []
    for outcome in outcomes:
        profile = str(outcome["profile"])
        utility = BenchmarkRecords(outcome["heads"])[0]
        artifacts.append({
            "profile": profile, "strategy": "d25", "target": _D25_TARGET["identity"],
            "input_hash": outcome["training_input_hash"], "model_hash": BenchmarkDigest(mode + profile + ":bound"),
            "utility_model_hash": utility["model_hash"], "utility_report_hash": utility["report_hash"],
            "probability_model_hash": utility["probability_model_hash"],
        })
        if not d25_only:
            artifacts.append({
                "profile": profile, "strategy": "tomorrow", "target": _TOMORROW_TARGET,
                "input_hash": BenchmarkDigest("history"), "model_hash": BenchmarkDigest(mode + profile + ":tomorrow"),
            })
            proxy = (
                {"hits": None, "seats": None, "unsettled": None}
                if profile == "v1" else {"hits": 3, "seats": 6, "unsettled": 0}
            )
            tomorrow.append({
                "profile": profile, "target": _TOMORROW_TARGET, "threshold_bps": 500, "ready": True,
                "ranking_source": "local_score" if profile == "v1" else "target_probability",
                "history_snapshot_hash": BenchmarkDigest("history"), "model_identity": BenchmarkDigest(mode + profile + ":tomorrow"),
                "assessment_rows": 100, "assessment_positive_rows": 25, "assessment_brier": 0.2,
                "assessment_daily_close_proxy": dict(proxy), "reused": reused,
                "diagnostic": {"model_identity": BenchmarkDigest(mode + profile + ":diagnostic"),
                               "rows": 100, "positive_rows": 25, "brier": 0.2,
                               "seat_assessment_unavailable_reason": "local_score_unavailable" if profile == "v1" else None,
                               "daily_close_proxy": proxy},
            })
    return {
        "complete": True,
        "exit_code": 0,
        "reloaded_heads": len(artifacts),
        "seconds": seconds,
        "profiles": outcomes,
        "artifacts": artifacts,
        "numeric_fingerprints": _fingerprints(profiles, d25_only=d25_only),
        "execution": {
            "status": "completed",
            "training_status": "completed",
            "strategy": "d25" if d25_only else None,
            "profiles": list(profiles),
            "results": [
                {"profile": profile, "exit_code": 0, "post_commit_issues": [], "delivery_issues": []}
                for profile in profiles
            ],
            "not_started": [],
            "history_scan_passes": 0 if reused or d25_only else 3,
            "history_rows_read": 0 if reused or d25_only else 400,
            "history_reads_by_strategy": {
                **({} if d25_only else {"tomorrow": {"scans": 0 if reused else 2, "rows": 0 if reused else 200}}),
                "d25": {"scans": 0 if reused or d25_only else 1, "rows": 0 if reused or d25_only else 200},
            },
            **_terminal_shutdown(profiles),
            **({"tomorrow_probability": tomorrow} if not d25_only else {}),
        },
    }


def BuildSampleScenario(mode: str, seconds: float, profiles: Sequence[str] = _PROFILES) -> dict[str, object]:
    selected = tuple(profile for profile in profiles if profile != "v1")
    excluded = [profile for profile in profiles if profile == "v1"]
    if not selected:
        return {"profiles": [], "not_applicable_profiles": excluded, "run": None}
    run = BuildBenchmarkRun(mode, selected, seconds, False, d25_only=True)
    return {
        "profiles": list(selected),
        "not_applicable_profiles": excluded,
        "cache_verified": True,
        "source_cache_unchanged": True,
        "target_cache_cleared": True,
        "cache_transfer_method": "copy",
        "copied_bytes": 4096,
        "linked_bytes": 0,
        "model_files_copied": 0,
        "copy_verification_seconds": 0.25,
        "preparation": {
            "method": "controlled_failure_before_fit",
            "fault_injected": True,
            "fitter_restored": True,
            "fit_entry_counts": dict.fromkeys(selected, 1),
            "unexpected_workspaces": 0,
            "model_files_created": 0,
            "exit_code": 1,
            "seconds": 1.0,
            "execution": {
                "status": "failed", "training_status": "failed", "strategy": "d25", "profiles": list(selected),
                "history_scan_passes": 1, "history_rows_read": 400,
                **_terminal_shutdown(selected),
            },
            "profiles": [
                {
                    "profile": profile,
                    "training_input_hash": BenchmarkDigest("input:" + profile),
                    "d25_target": dict(_D25_TARGET),
                    "reused": False,
                    "status": "blocked",
                    "heads": [
                        {
                            "strategy": "d25", "status": "blocked", "model_hash": "", "report_hash": "",
                            "failure_reasons": ["profile_training_failed"],
                            "diagnostic": {"causes": [
                                {"code": "profile_training_failed", "error_type": "ProfileTrainingOperationError"},
                                {"code": SAMPLE_PREPARATION_CONTROLLED_CAUSE, "error_type": "ValueError"},
                            ]},
                        }
                    ],
                }
                for profile in selected
            ],
        },
        "run": run,
    }


def BuildBenchmarkResult(number: int, mode: str, ratios: tuple[float, float, float]) -> DiagnosticResult:
    candidate = mode == "candidate"
    factor = 1.1 if mode == "baseline_before" else 1.0
    initial, sample, repeat = ratios if candidate else (factor, factor, factor)
    summary = {
        "initial": BuildBenchmarkRun(mode, _PROFILES, 100.0 * initial, False),
        "repeat": BuildBenchmarkRun(mode, _PROFILES, 2.0 * repeat, True),
        "sample_reuse": BuildSampleScenario(mode, 20.0 * sample),
        "source_identity_unchanged": True,
        "source_files_unchanged": True,
        "source_data_writes": 0,
        "training_configuration_sha256": BenchmarkDigest("configuration"),
        "training_implementation_sha256": BenchmarkDigest("candidate" if candidate else "baseline"),
        "execution_candidate": {
            "execution": "combined" if candidate else "baseline",
            "cpu": "two_plus_one" if candidate else "baseline",
            "production_enabled": False,
            "performance_evidence": False,
            "runs": [{
                "profiles": list(profiles), "cpu_capacity": 3, "native_threads": 1 if candidate else 2,
                "profile_threads": {"v1": 2, "v2": 2, "v3": 2}, "memory_capacity_bytes": 1024,
                "batch_rows": 256, "queue_batches": 2,
            } for profiles in (_PROFILES, _PROFILES, _PROFILES[1:], _PROFILES[1:])],
            **({
                "candidate_source_hash": BenchmarkDigest("execution-candidate"),
                "options": {
                    "memory_first": True, "release_cpu_before_publish": True, "shared_matrix_memory": True,
                    "shared_validation": True, "normalized_tcn_batches": True,
                },
            } if candidate else {}),
        },
        "computation_candidate": {"name": "baseline", "production_enabled": False, "performance_evidence": False},
        "scheduling_candidate": {"name": "baseline", "production_enabled": False, "performance_evidence": False},
        "process_peak_rss_bytes": 512 * 1024 * 1024,
    }
    # Exercise the JSON adapter's actual lists and primitives, including independent child payloads.
    payload: object = json.loads(json.dumps({"status": "passed", "summary": summary}, allow_nan=False))
    return DiagnosticResult(
        f"training_alignment:round_{number}:{mode}:v1,v2,v3,v5", 0, 999999.0, RequireBenchmarkMapping(payload), None,
    )


def BuildBenchmarkResults(
    initial_ratios: Sequence[float] = (0.8, 0.85, 0.9, 0.95, 1.1),
    sample_ratio: float = 1.05,
    repeat_ratio: float = 1.05,
) -> tuple[DiagnosticResult, ...]:
    return tuple(
        BuildBenchmarkResult(number, mode, (initial, sample_ratio, repeat_ratio))
        for number, initial in enumerate(initial_ratios, 1)
        for mode in BENCHMARK_MODES
    )


def BuildBenchmarkOptions(tmp_path: Path) -> TrainingOptions:
    baseline = tmp_path / "baseline"
    (baseline / "src/trader").mkdir(parents=True)
    return TrainingOptions(
        action_identity="training-performance",
        history_root=tmp_path / "history",
        training_probe_directory=tmp_path / "work",
        baseline_checkout=baseline,
        execution_candidate="combined",
        cpu_candidate="two_plus_one",
        training_benchmark_rounds=5,
    )
