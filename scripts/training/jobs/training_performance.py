"""Plan fresh, directly supervised training processes for comparable benchmark rounds."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import replace
from statistics import median
from typing import TYPE_CHECKING, TypedDict

from scripts.core.contracts import DiagnosticCommand, DiagnosticResult
from scripts.core.paths import PROJECT_ROOT as TOOL_ROOT
from scripts.training.output_paths import RequireIndependentOutput
from scripts.training.resources.execution_selection import COMPUTATION_CANDIDATES

if TYPE_CHECKING:
    from scripts.training.options import TrainingOptions

SAMPLE_PREPARATION_CONTROLLED_CAUSE = "training_sample_probe_controlled_fit_failure"


class _Round(TypedDict):
    mode: str
    complete: bool
    seconds: float | None
    repeat_seconds: float | None
    peak_rss_bytes: int | None
    reuse_failures: tuple[str, ...]
    sample_reuse_seconds: float | None
    sample_reuse_failures: tuple[str, ...]


class _CheckoutRound(TypedDict):
    mode: str
    complete: bool
    initial_seconds: float | None
    repeat_seconds: float | None
    repeat_profiles: object
    repeat_execution: object
    peak_rss_bytes: object
    reuse_failures: tuple[str, ...]
    sample_reuse: object
    sample_reuse_failures: tuple[str, ...]
    sample_reuse_seconds: float | None


def TrainingReuseFailures(initial: object, repeat: object, profiles: Sequence[str]) -> tuple[str, ...]:
    """Check explicit execution and immutable model evidence at the JSON boundary."""
    if not isinstance(initial, Mapping) or not isinstance(repeat, Mapping):
        return ("reuse_run_missing",)
    failures: list[str] = []
    if initial.get("complete") is not True or repeat.get("complete") is not True:
        failures.append("reuse_run_incomplete")
    execution = repeat.get("execution")
    if not isinstance(execution, Mapping) or execution.get("status") != "completed":
        failures.append("reuse_execution_missing_or_failed")
    else:
        for key in ("history_scan_passes", "history_rows_read"):
            value = execution.get(key)
            if type(value) is not int or value != 0:
                failures.append("reuse_" + key + "_not_zero")
        selected = execution.get("profiles")
        if (not isinstance(selected, (list, tuple)) or not all(isinstance(item, str) for item in selected)
                or tuple(sorted(selected)) != tuple(sorted(profiles))):
            failures.append("reuse_execution_profiles_mismatch")
    before = TrainingModelEvidence(initial, profiles)
    after = TrainingModelEvidence(repeat, profiles)
    if before is None or after is None or before != after:
        failures.append("reuse_artifact_identity_mismatch")
    runs = repeat.get("profiles")
    if not isinstance(runs, list) or not runs or any(
        not isinstance(run, Mapping) or run.get("reused") is not True for run in runs
    ):
        failures.append("reuse_profiles_not_reused")
    if isinstance(execution, Mapping):
        prior = initial.get("execution")
        first = _keyed_rows(prior.get("tomorrow_probability"), set(profiles)) if isinstance(prior, Mapping) else None
        tomorrow = _keyed_rows(execution.get("tomorrow_probability"), set(profiles))
        if first is None or tomorrow is None or any(
            head.get("reused") is not True or head.get("diagnostic") != first[profile].get("diagnostic")
            for profile, head in tomorrow.items()
        ):
            failures.append("reuse_tomorrow_refitted_or_missing")
    return tuple(failures)


def TrainingSampleReuseFailures(initial: object, scenario: object, profiles: Sequence[str]) -> tuple[str, ...]:
    """Require a real refit from copied sealed samples, with no raw history scan."""
    if not isinstance(initial, Mapping) or not isinstance(scenario, Mapping):
        return ("sample_reuse_run_missing",)
    selected = tuple(profile for profile in profiles if profile != "v1")
    excluded = tuple(profile for profile in profiles if profile == "v1")
    if scenario.get("profiles") not in (selected, list(selected)) or scenario.get("not_applicable_profiles") not in (
        excluded, list(excluded)
    ):
        return ("sample_reuse_profiles_mismatch",)
    if not selected:
        return () if scenario.get("run") is None else ("sample_reuse_v1_not_applicable",)
    run = scenario.get("run")
    if not isinstance(run, Mapping):
        return ("sample_reuse_run_missing",)
    failures = list(TrainingSamplePreparationFailures(initial, scenario.get("preparation"), selected))
    if initial.get("complete") is not True or run.get("complete") is not True:
        failures.append("sample_reuse_run_incomplete")
    execution = run.get("execution")
    if not isinstance(execution, Mapping) or execution.get("status") != "completed":
        failures.append("sample_reuse_execution_missing_or_failed")
    else:
        for key in ("history_scan_passes", "history_rows_read"):
            value = execution.get(key)
            if type(value) is not int or value != 0:
                failures.append("sample_reuse_" + key + "_not_zero")
        if (execution.get("profiles") not in (selected, list(selected))
                or execution.get("strategy") != "d25" or "tomorrow_probability" in execution):
            failures.append("sample_reuse_execution_profiles_mismatch")
    runs = run.get("profiles")
    if not isinstance(runs, list):
        failures.append("sample_reuse_profile_results_missing")
    else:
        before = TrainingModelEvidence(initial, profiles)
        after = TrainingModelEvidence(run, selected, d25_only=True)
        if before is None or after is None:
            failures.append("sample_reuse_artifacts_incomplete")
        elif _model_inputs(tuple(row for row in before if row["profile"] in selected and row["strategy"] == "d25")) != _model_inputs(after):
            failures.append("sample_reuse_input_mismatch")
        if not runs or any(not isinstance(item, Mapping) or item.get("reused") is not False for item in runs):
            failures.append("sample_reuse_did_not_refit")
    fingerprints = initial.get("numeric_fingerprints")
    expected = (
        [item for item in fingerprints if isinstance(item, Mapping) and item.get("profile") in selected
         and item.get("strategy") == "d25"]
        if isinstance(fingerprints, (tuple, list)) else None
    )
    values = _fingerprint_values(expected, selected, d25_only=True)
    if values is None or values != _fingerprint_values(run.get("numeric_fingerprints"), selected, d25_only=True):
        failures.append("sample_reuse_model_values_mismatch")
    if scenario.get("source_cache_unchanged") is not True:
        failures.append("sample_reuse_source_cache_changed")
    if scenario.get("target_cache_cleared") is not True:
        failures.append("sample_reuse_target_cache_not_cleared")
    if scenario.get("cache_verified") is not True:
        failures.append("sample_reuse_cache_unverified")
    transfer = scenario.get("cache_transfer_method", "copy")
    copied = scenario.get("linked_bytes") if transfer == "hardlink" else scenario.get("copied_bytes")
    if transfer not in ("copy", "hardlink") or type(copied) is not int or copied <= 0:
        failures.append("sample_reuse_cache_copy_missing")
    if transfer == "hardlink" and (type(scenario.get("copied_bytes")) is not int or scenario.get("copied_bytes") != 0):
        failures.append("sample_reuse_cache_transfer_inconsistent")
    if transfer == "copy" and (type(scenario.get("linked_bytes", 0)) is not int or scenario.get("linked_bytes", 0) != 0):
        failures.append("sample_reuse_cache_transfer_inconsistent")
    if type(scenario.get("model_files_copied")) is not int or scenario.get("model_files_copied") != 0:
        failures.append("sample_reuse_models_copied")
    if _seconds(run.get("seconds")) is None:
        failures.append("sample_reuse_duration_invalid")
    if _seconds(scenario.get("copy_verification_seconds")) is None:
        failures.append("sample_reuse_copy_duration_invalid")
    return tuple(failures)


def TrainingSamplePreparationFailures(
    initial: object, preparation: object, profiles: Sequence[str]
) -> tuple[str, ...]:
    if not isinstance(initial, Mapping) or not isinstance(preparation, Mapping) or not profiles:
        return ("sample_preparation_missing",)
    failures: list[str] = []
    if (preparation.get("method") != "controlled_failure_before_fit"
            or preparation.get("fault_injected") is not True or preparation.get("fitter_restored") is not True):
        failures.append("sample_preparation_fault_scope_invalid")
    counts = preparation.get("fit_entry_counts")
    if (not isinstance(counts, Mapping) or set(counts) != set(profiles)
            or any(type(count) is not int or count != 1 for count in counts.values())):
        failures.append("sample_preparation_fit_entry_missing_or_repeated")
    for key in ("unexpected_workspaces", "model_files_created"):
        if type(preparation.get(key)) is not int or preparation.get(key) != 0:
            failures.append("sample_preparation_" + key + "_not_zero")
    if type(preparation.get("exit_code")) is not int or preparation.get("exit_code") != 1:
        failures.append("sample_preparation_exit_invalid")
    execution = preparation.get("execution")
    if (not isinstance(execution, Mapping) or execution.get("status") != "failed"
            or execution.get("training_status") != "failed"):
        failures.append("sample_preparation_failure_result_missing")
    else:
        if (execution.get("profiles") not in (tuple(profiles), list(profiles))
                or execution.get("strategy") != "d25" or "tomorrow_probability" in execution):
            failures.append("sample_preparation_execution_profiles_mismatch")
        scans, rows = execution.get("history_scan_passes"), execution.get("history_rows_read")
        if type(scans) is not int or scans != 1 or type(rows) is not int or rows <= 0:
            failures.append("sample_preparation_history_scan_invalid")
        if not _training_shutdown_complete(execution, set(profiles)):
            failures.append("sample_preparation_shutdown_incomplete")
    baseline, prepared = initial.get("profiles"), preparation.get("profiles")
    if (not isinstance(baseline, list) or not isinstance(prepared, list) or len(prepared) != len(profiles)
            or any(not isinstance(item, Mapping) for item in prepared)):
        failures.append("sample_preparation_profiles_missing")
    else:
        expected = {item.get("profile"): (item.get("training_input_hash"), item.get("d25_target")) for item in baseline
                    if isinstance(item, Mapping) and isinstance(item.get("profile"), str) and item.get("profile") in profiles}
        seen = set()
        for item in prepared:
            profile, heads = item.get("profile"), item.get("heads")
            input_hash, target = item.get("training_input_hash"), item.get("d25_target")
            if (not isinstance(profile, str) or profile not in profiles or profile in seen
                    or item.get("status") != "blocked" or item.get("reused") is not False
                    or not _is_sha256(input_hash) or not isinstance(target, Mapping)
                    or (input_hash, target) != expected.get(profile)
                    or not isinstance(heads, list) or len(heads) != 1
                    or any(not isinstance(head, Mapping) for head in heads)):
                failures.append("sample_preparation_profile_result_invalid")
                continue
            seen.add(profile)
            head = heads[0]
            if (head.get("strategy") != "d25" or head.get("status") != "blocked" or head.get("model_hash") != ""
                    or head.get("report_hash") != "" or head.get("failure_reasons") != ["profile_training_failed"]):
                failures.append("sample_preparation_head_result_invalid")
            if not _has_controlled_sample_failure(head.get("diagnostic")):
                failures.append("sample_preparation_controlled_cause_missing")
    if _seconds(preparation.get("seconds")) is None:
        failures.append("sample_preparation_duration_invalid")
    return tuple(failures)


def _clean_shutdown(step: Mapping[str, object], name: str) -> bool:
    return (
        step.get("name") == name and step.get("completed") is True and step.get("timed_out") is False
        and type(step.get("cancelled_count")) is int and step["cancelled_count"] == 0
    )


def _training_shutdown_complete(execution: Mapping[str, object], profiles: set[str]) -> bool:
    shutdown = execution.get("shutdown")
    progress = _keyed_rows(execution.get("progress_shutdown"), profiles)
    return (
        isinstance(shutdown, Mapping) and _clean_shutdown(shutdown, "training_executor")
        and "failure" in shutdown and shutdown["failure"] is None
        and "watchdog_failure" in shutdown and shutdown["watchdog_failure"] is None
        and "shutdown_diagnostic" not in execution and progress is not None
        and all(_clean_shutdown(step, "progress_heartbeat") for step in progress.values())
    )


def _has_controlled_sample_failure(diagnostic: object) -> bool:
    causes = diagnostic.get("causes") if isinstance(diagnostic, Mapping) else None
    if not isinstance(causes, list) or not causes or any(not isinstance(cause, Mapping) for cause in causes):
        return False
    terminal: Mapping[str, object] = causes[-1]
    return terminal.get("code") == SAMPLE_PREPARATION_CONTROLLED_CAUSE and terminal.get("error_type") == "ValueError"


def _keyed_rows(value: object, expected: set[str]) -> dict[str, Mapping[str, object]] | None:
    if not isinstance(value, list) or len(value) != len(expected):
        return None
    rows: dict[str, Mapping[str, object]] = {}
    for row in value:
        if not isinstance(row, Mapping):
            return None
        profile = row.get("profile")
        if not isinstance(profile, str) or profile not in expected or profile in rows:
            return None
        rows[profile] = row
    return rows


def TrainingSuccessfulReceipt(outcomes: object, execution: object, profiles: Sequence[str]) -> bool:
    """Require clean terminal results and resource shutdown for every selected profile."""
    selected = set(profiles)
    if (not profiles or len(selected) != len(profiles) or not isinstance(execution, Mapping)
            or execution.get("status") != "completed" or execution.get("training_status") != "completed"
            or execution.get("profiles") not in (list(profiles), tuple(profiles)) or execution.get("not_started") != []):
        return False
    profile_rows = _keyed_rows(outcomes, selected)
    results = _keyed_rows(execution.get("results"), selected)
    if profile_rows is None or results is None or not _training_shutdown_complete(execution, selected):
        return False
    for profile, outcome in profile_rows.items():
        result = results[profile]
        if (outcome.get("status") != "engineering_ready" or "maintenance_failure" in outcome
                or type(result.get("exit_code")) is not int or result["exit_code"] != 0
                or any(outcome.get(key) != [] or result.get(key) != [] for key in ("post_commit_issues", "delivery_issues"))):
            return False
    return True


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(char in "0123456789abcdef" for char in value)


def _matches_target(strategy: str, identity: object) -> bool:
    prefix = "next_close_gain_at_least_" if strategy == "tomorrow" else "mean_close_gain_d2_d5_at_least_"
    if not isinstance(identity, str) or not identity.startswith(prefix) or not identity.endswith("_bps"):
        return False
    amount = identity[len(prefix):-4]
    return amount == "0" or (amount.isascii() and amount.isdecimal() and not amount.startswith("0"))


def _d25_evidence(identity: Mapping[str, object], outcome: Mapping[str, object]) -> bool:
    heads = outcome.get("heads")
    target = outcome.get("d25_target")
    if not isinstance(heads, list) or len(heads) != 1 or not isinstance(heads[0], Mapping) or not isinstance(target, Mapping):
        return False
    event = heads[0]
    return (
        outcome.get("status") == event.get("status") == "engineering_ready"
        and event.get("strategy") == "d25"
        and identity.get("input_hash") == outcome.get("training_input_hash")
        and identity.get("target") == target.get("identity")
        and _matches_threshold(identity["target"], target.get("threshold_bps"))
        and identity["model_hash"] == identity["probability_model_hash"]
        and event.get("model_hash") == event.get("probability_model_hash") == identity["model_hash"]
        and event.get("report_hash") == identity["report_hash"] and _is_sha256(identity["report_hash"])
    )


def _matches_threshold(identity: object, threshold: object) -> bool:
    return isinstance(identity, str) and type(threshold) is int and threshold >= 0 and identity.endswith(f"_{threshold}_bps")


def TrainingModelEvidence(
    value: object, profiles: Sequence[str], *, d25_only: bool = False,
) -> tuple[dict[str, str], ...] | None:
    """Validate the native readback against the unique current CLI receipt."""
    expected_profiles = set(profiles)
    if not isinstance(value, Mapping) or not profiles or len(expected_profiles) != len(profiles):
        return None
    outcomes = _keyed_rows(value.get("profiles"), expected_profiles)
    execution = value.get("execution")
    if outcomes is None or not isinstance(execution, Mapping):
        return None
    if (execution.get("strategy") != ("d25" if d25_only else None) or "strategy" not in execution
            or not TrainingSuccessfulReceipt(value.get("profiles"), execution, profiles)):
        return None
    tomorrow = {} if d25_only else _keyed_rows(execution.get("tomorrow_probability"), expected_profiles)
    if tomorrow is None or d25_only and "tomorrow_probability" in execution:
        return None
    expected = {(profile, strategy) for profile in profiles for strategy in (("d25",) if d25_only else ("tomorrow", "d25"))}
    raw = value.get("artifacts")
    if not isinstance(raw, list) or len(raw) != len(expected):
        return None
    identities: dict[tuple[str, str], dict[str, str]] = {}
    for item in raw:
        if not isinstance(item, dict) or not all(isinstance(key, str) and isinstance(field, str) for key, field in item.items()):
            return None
        profile, strategy = item.get("profile"), item.get("strategy")
        if (not isinstance(profile, str) or not isinstance(strategy, str)
                or (profile, strategy) not in expected or (profile, strategy) in identities):
            return None
        fields = {"profile", "strategy", "input_hash", "target", "model_hash"}
        if strategy == "d25":
            fields.update(("probability_model_hash", "report_hash"))
        if (set(item) != fields or not _is_sha256(item["input_hash"]) or not _is_sha256(item["model_hash"])
                or not _matches_target(strategy, item["target"])):
            return None
        if strategy == "d25":
            if not _d25_evidence(item, outcomes[profile]):
                return None
        else:
            head = tomorrow[profile]
            diagnostic = head.get("diagnostic")
            assessment_rows = head.get("assessment_rows")
            if (head.get("ready") is not True or head.get("target") != item["target"]
                    or not _matches_threshold(item["target"], head.get("threshold_bps"))
                    or type(assessment_rows) is not int or assessment_rows <= 0 or not isinstance(diagnostic, Mapping)
                    or not {"positive_rows", "brier", "daily_close_proxy"} <= diagnostic.keys()
                    or not _is_sha256(diagnostic.get("model_identity")) or diagnostic.get("rows") != assessment_rows
                    or any(head.get(summary) != diagnostic.get(detail) for summary, detail in (
                        ("assessment_positive_rows", "positive_rows"), ("assessment_brier", "brier"),
                        ("assessment_daily_close_proxy", "daily_close_proxy"),
                    ))
                    or head.get("model_identity") != item["model_hash"] or head.get("history_snapshot_hash") != item["input_hash"]):
                return None
        identities[profile, strategy] = item
    return tuple(identities[key] for key in sorted(identities))


def _model_inputs(identities: Sequence[Mapping[str, str]]) -> tuple[tuple[str, str, str, str], ...]:
    return tuple((row["profile"], row["strategy"], row["input_hash"], row["target"]) for row in identities)


def BuildTrainingBenchmarkCommands(options: TrainingOptions, python_executable: str) -> tuple[DiagnosticCommand, ...]:
    if options.history_root is None or options.training_probe_directory is None:
        raise ValueError("training_benchmark_requires_history_and_output")
    rounds = options.training_benchmark_rounds
    if type(rounds) is not int or not 1 <= rounds <= 5:
        raise ValueError("training_benchmark_rounds_invalid")
    if (
        rounds > 1 or options.execution_candidate != "baseline" or options.cpu_candidate != "baseline"
        or options.fanout_candidate != "baseline" or options.computation_candidate != "baseline"
    ) and options.baseline_checkout is None:
        raise ValueError("training_execution_comparison_requires_baseline_checkout")
    if rounds > 1:
        if options.training_probe_directory.exists():
            raise ValueError("training_benchmark_requires_external_history_copy_and_new_output")
        commands = []
        for number in range(1, rounds + 1):
            round_options = replace(
                options, training_benchmark_rounds=1,
                training_probe_directory=options.training_probe_directory / f"round_{number}",
            )
            for command in BuildTrainingBenchmarkCommands(round_options, python_executable):
                prefix, rest = command.name.split(":", 1)
                commands.append(replace(command, name=f"{prefix}:round_{number}:{rest}"))
        return tuple(commands)
    project = TOOL_ROOT
    history, work = options.history_root.resolve(), options.training_probe_directory.resolve()
    if (
        (history.is_relative_to(project) and not options.published_history_read_only)
        or work.is_relative_to(project)
        or work.exists()
        or history.is_relative_to(work)
        or work.is_relative_to(history)
    ):
        raise ValueError("training_benchmark_requires_external_history_copy_and_new_output")
    baseline = options.baseline_checkout.resolve(strict=True) if options.baseline_checkout is not None else None
    if baseline is not None and (
        baseline == project or baseline.is_relative_to(project) or not (baseline / "src/trader").is_dir()
    ):
        raise ValueError("training_benchmark_requires_external_product_checkout")
    if baseline is not None:
        RequireIndependentOutput(work, baseline)
    profiles = options.training_profiles
    commands = []
    modes = (
        ("baseline_before", "candidate", "baseline_after")
        if baseline
        else ("serial_before", "parallel", "serial_after")
    )
    for mode in modes:
        selections = (
            (profiles,) if baseline is not None or mode == "parallel" else tuple((profile,) for profile in profiles)
        )
        checkout = baseline if baseline is not None and mode.startswith("baseline_") else project
        for selected in selections:
            commands.append(
                DiagnosticCommand(
                    "training_alignment:" + mode + ":" + ",".join(selected),
                    (
                        python_executable,
                        str(TOOL_ROOT / "scripts/tools.py"), "--internal-worker", 'scripts.training.jobs.training_alignment', "--",
                        "--history-root",
                        str(history),
                        "--work-root",
                        str(work / (mode + "-" + "_".join(selected))),
                        "--profiles",
                        ",".join(selected),
                        "--benchmark-mode",
                        mode,
                        "--product-checkout",
                        str(checkout),
                        "--runtime-config",
                        str(options.runtime_config.resolve()),
                    )
                    + (("--published-history-read-only",) if options.published_history_read_only else ())
                    + (("--sample-cache-transfer", options.sample_cache_transfer) if options.sample_cache_transfer != "copy" else ())
                    + (("--execution-candidate", options.execution_candidate)
                       if mode == "candidate" and options.execution_candidate != "baseline" else ())
                    + (("--cpu-candidate", options.cpu_candidate)
                       if mode == "candidate" and options.cpu_candidate != "baseline" else ())
                    + (("--execution-components", ",".join(options.execution_components))
                       if mode == "candidate" and options.execution_components else ())
                    + (("--fanout-candidate", options.fanout_candidate)
                       if mode == "candidate" and options.fanout_candidate != "baseline" else ())
                    + (("--computation-candidate", options.computation_candidate)
                       if mode == "candidate" and options.computation_candidate != "baseline" else ()),
                    options.command_timeout_seconds,
                )
            )
    return tuple(commands)


def SummarizeTrainingBenchmark(results: Sequence[DiagnosticResult]) -> dict[str, object]:
    if any(result.name.startswith("training_alignment:round_") for result in results):
        return _summarize_repeated(results)
    return _summarize_single(results)


def _summarize_single(results: Sequence[DiagnosticResult]) -> dict[str, object]:
    if any(result.name.startswith("training_alignment:baseline_") for result in results):
        return _summarize_checkouts(results)
    modes = ("serial_before", "parallel", "serial_after")
    rounds: list[_Round] = []
    identities = []
    for mode in modes:
        selected = tuple(result for result in results if result.name.startswith("training_alignment:" + mode + ":"))
        ready = bool(selected) and all(
            result.return_code == 0 and result.payload is not None and result.payload.get("status") == "passed"
            for result in selected
        )
        fingerprints: list[tuple[tuple[str, str], ...]] = []
        peak = 0
        initial_times = []
        repeat_times = []
        sample_times = []
        reuse_failures: list[str] = []
        sample_failures: list[str] = []
        for result in selected:
            summary = result.payload.get("summary") if result.payload is not None else None
            if not isinstance(summary, Mapping):
                ready = False
                continue
            initial, repeat = summary.get("initial"), summary.get("repeat")
            if not isinstance(initial, Mapping) or not isinstance(repeat, Mapping):
                ready = False
                continue
            initial_seconds, repeat_seconds = _seconds(initial.get("seconds")), _seconds(repeat.get("seconds"))
            if initial_seconds is None or repeat_seconds is None:
                ready = False
            else:
                initial_times.append(initial_seconds)
                repeat_times.append(repeat_seconds)
            ready = ready and bool(initial.get("complete")) and bool(repeat.get("complete"))
            expected = result.name.rsplit(":", 1)[-1].split(",")
            reuse_failures.extend(TrainingReuseFailures(initial, repeat, expected))
            scenario = summary.get("sample_reuse")
            sample_failures.extend(TrainingSampleReuseFailures(initial, scenario, expected))
            if isinstance(scenario, Mapping):
                sample_run = scenario.get("run")
                seconds = _seconds(sample_run.get("seconds")) if isinstance(sample_run, Mapping) else None
                if seconds is not None:
                    sample_times.append(seconds)
            model_evidence = TrainingModelEvidence(initial, expected)
            if model_evidence is None:
                ready = False
                continue
            peak = max(peak, int(summary.get("process_peak_rss_bytes") or 0))
            fingerprints.extend(tuple(sorted(row.items())) for row in model_evidence)
        identities.append(tuple(sorted(fingerprints)))
        rounds.append(
            {
                "mode": mode,
                "complete": ready,
                "seconds": sum(initial_times) if selected and len(initial_times) == len(selected) else None,
                "repeat_seconds": sum(repeat_times) if selected and len(repeat_times) == len(selected) else None,
                "peak_rss_bytes": peak or None,
                "reuse_failures": tuple(sorted(set(reuse_failures))),
                "sample_reuse_seconds": sum(sample_times) if sample_times and not sample_failures else None,
                "sample_reuse_failures": tuple(sorted(set(sample_failures))),
            }
        )
    comparable = (
        all(item["complete"] for item in rounds)
        and all(not item["reuse_failures"] for item in rounds)
        and all(not item["sample_reuse_failures"] for item in rounds)
        and bool(identities[0])
        and identities[0] == identities[1] == identities[2]
    )
    before_seconds, parallel_seconds, after_seconds = (_seconds(item["seconds"]) for item in rounds)
    speedup = (
        min(before_seconds, after_seconds) / parallel_seconds
        if comparable and before_seconds is not None and parallel_seconds is not None and after_seconds is not None
        else None
    )
    return {
        "rounds": rounds,
        "comparable": comparable,
        "speedup_vs_best_serial": speedup,
        "production_authority": False,
        "concurrency_enablement_gate": False,
    }


def BenchmarkProfiles(value: object) -> tuple[str, ...]:
    """Accept complete current or historical profile sets for evidence review only."""
    from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS
    from trader.recommendation.domain.scoring.profile_selection import DEFAULT_PROFILES

    if isinstance(value, (list, tuple)) and tuple(value) in (DEFAULT_PROFILES, SCORING_PROFILE_IDS):
        return tuple(value)
    return ()


def _summarize_repeated(results: Sequence[DiagnosticResult]) -> dict[str, object]:
    groups: dict[int, list[DiagnosticResult]] = {}
    expected = BenchmarkProfiles(results[0].name.rsplit(":", 1)[-1].split(",")) if results else ()
    malformed = not expected
    for result in results:
        parts = result.name.split(":")
        if (len(parts) != 4 or parts[0] != "training_alignment" or not parts[1].startswith("round_")
                or tuple(parts[-1].split(",")) != expected):
            malformed = True
            continue
        try:
            number = int(parts[1].removeprefix("round_"))
        except ValueError:
            malformed = True
            continue
        if not 1 <= number <= 5:
            malformed = True
            continue
        groups.setdefault(number, []).append(replace(result, name=":".join((parts[0], *parts[2:]))))
    comparisons = [_summarize_checkouts(groups[number]) for number in sorted(groups)]
    comparable = bool(comparisons) and not malformed and all(item["comparable"] is True for item in comparisons)
    identities = [_repeated_identity(result, expected) for result in results]
    comparable = comparable and bool(identities) and identities[0] is not None and all(
        identity == identities[0] for identity in identities
    )
    policies: dict[str, list[str]] = {"baseline": [], "candidate": []}
    for result in results:
        policy = _repeated_policy(result, expected)
        role = "candidate" if ":candidate:" in result.name else "baseline"
        if policy is None:
            comparable = False
        else:
            policies[role].append(policy)
    comparable = comparable and all(values and len(set(values)) == 1 for values in policies.values())
    ratios: dict[str, list[float]] = {name: [] for name in ("initial_seconds", "sample_reuse_seconds", "repeat_seconds")}
    for comparison in comparisons:
        values = comparison["candidate_ratio_vs_best_baseline"]
        if not isinstance(values, Mapping):
            comparable = False
            continue
        for scenario, collected in ratios.items():
            value = _seconds(values.get(scenario))
            if value is None:
                comparable = False
            else:
                collected.append(value)
    enough = tuple(sorted(groups)) == (1, 2, 3, 4, 5)
    medians = {scenario: median(values) if comparable else None for scenario, values in ratios.items()}
    wins = sum(value < 1 for value in ratios["initial_seconds"]) if comparable else 0
    initial = medians["initial_seconds"]
    others = (medians["sample_reuse_seconds"], medians["repeat_seconds"])
    accepted = bool(
        comparable and enough and wins >= 4 and initial is not None and initial <= 0.90
        and all(value is not None and value <= 1.05 for value in others)
    )
    scope = {3: "three", 4: "four"}.get(len(expected), "invalid")
    return {
        "mode": "repeated_product_checkouts", "rounds": comparisons,
        "comparable": comparable, "required_rounds": 5, "observed_rounds": len(groups),
        "initial_wins": wins, "candidate_median_ratio_vs_best_baseline": medians,
        "timing_acceptance": accepted, "performance_acceptance": False,
        "acceptance_scope": f"{scope}_profiles_three_training_workloads; uncontended_window_and_resource_peaks_require_review",
        "production_authority": False, "concurrency_enablement_gate": False,
    }


def _repeated_identity(result: DiagnosticResult, expected: tuple[str, ...]) -> tuple[object, ...] | None:
    summary = result.payload.get("summary") if result.payload is not None else None
    if not isinstance(summary, Mapping):
        return None
    initial = summary.get("initial")
    if not isinstance(initial, Mapping):
        return None
    identities = TrainingModelEvidence(initial, expected)
    fingerprints = _fingerprint_values(initial.get("numeric_fingerprints"), expected)
    if identities is None or fingerprints is None:
        return None
    if TrainingReuseFailures(initial, summary.get("repeat"), expected):
        return None
    writes = summary.get("source_data_writes")
    if type(writes) is not int or writes != 0 or summary.get("source_files_unchanged") is not True:
        return None
    # Model/report hashes legitimately include source and CPU-request identities.
    return summary.get("training_configuration_sha256"), _model_inputs(identities), fingerprints


def _repeated_policy(result: DiagnosticResult, expected: tuple[str, ...]) -> str | None:
    summary = result.payload.get("summary") if result.payload is not None else None
    if not isinstance(summary, Mapping):
        return None
    implementation = summary.get("training_implementation_sha256")
    if not _valid_digest(implementation):
        return None
    policy: dict[str, object] = {"implementation": implementation}
    for key in ("execution_candidate", "computation_candidate", "scheduling_candidate"):
        candidate = summary.get(key)
        if not isinstance(candidate, Mapping):
            return None
        projected: dict[str, object] = {field: candidate.get(field) for field in (
            "name", "execution", "cpu", "components", "fanout", "candidate_source_hash", "options",
        )}
        if key == "execution_candidate":
            budgets = _run_budgets(candidate.get("runs"), expected)
            if budgets is None:
                return None
            projected["runs"] = budgets
        policy[key] = projected
    try:
        return json.dumps(policy, sort_keys=True, allow_nan=False)
    except (TypeError, ValueError):
        return None


def _run_budgets(value: object, expected: tuple[str, ...]) -> list[dict[str, object]] | None:
    if not isinstance(value, (tuple, list)) or not value:
        return None
    settings = []
    for run in value:
        if not isinstance(run, Mapping):
            return None
        profiles = run.get("profiles")
        if not isinstance(profiles, (tuple, list)) or tuple(profiles) not in (expected, expected[1:]):
            return None
        numbers = {field: run.get(field) for field in (
            "cpu_capacity", "native_threads", "batch_rows", "queue_batches",
        )}
        if any(type(number) is not int or number < 1 for number in numbers.values()):
            return None
        threads = run.get("profile_threads")
        if (not isinstance(threads, Mapping) or set(threads) != {"v1", "v2", "v3"}
                or any(type(number) is not int or number < 1 for number in threads.values())):
            return None
        memory = run.get("memory_capacity_bytes")
        if "memory_capacity_bytes" not in run or memory is not None and (type(memory) is not int or memory < 1):
            return None
        settings.append({
            "profiles": list(profiles), **numbers,
            "profile_threads": {profile: threads[profile] for profile in ("v1", "v2", "v3")},
            "memory_capacity_bytes": memory,
        })
    return settings


def _valid_digest(digest: object) -> bool:
    return (
        isinstance(digest, str) and len(digest) == 64
        and all(character in "0123456789abcdef" for character in digest)
    )


def IsComputationEvidenceValid(candidate: Mapping[str, object]) -> bool:
    """A baseline must not carry counters from a computation experiment."""
    name = candidate.get("name")
    if name not in COMPUTATION_CANDIDATES:
        return False
    allowed = {"name", "production_enabled", "performance_evidence"}
    if name != "baseline":
        allowed.update(("indexed_anchor_calls", "schema_requests", "schema_computations", "schema_cache_capacity"))
    return candidate.keys() <= allowed


def _summarize_checkouts(results: Sequence[DiagnosticResult]) -> dict[str, object]:
    rounds: list[_CheckoutRound] = []
    fingerprints = []
    profiles = []
    configuration_hashes = []
    modes = ("baseline_before", "candidate", "baseline_after")
    for mode in modes:
        selected = tuple(result for result in results if result.name.startswith("training_alignment:" + mode + ":"))
        complete = len(selected) == 1
        summary = selected[0].payload.get("summary") if selected and selected[0].payload is not None else None
        if not isinstance(summary, Mapping):
            summary = {}
            complete = False
        computation = summary.get("computation_candidate")
        complete = complete and isinstance(computation, Mapping) and IsComputationEvidenceValid(computation)
        initial, repeat = summary.get("initial"), summary.get("repeat")
        configuration_hash = summary.get("training_configuration_sha256")
        configuration_hashes.append(configuration_hash)
        complete = complete and _valid_digest(configuration_hash)
        if not isinstance(initial, Mapping) or not isinstance(repeat, Mapping):
            initial, repeat = {}, {}
            complete = False
        expected = selected[0].name.rsplit(":", 1)[-1].split(",") if selected else []
        model_evidence = TrainingModelEvidence(initial, expected)
        profiles.append(_model_inputs(model_evidence) if model_evidence is not None else None)
        reuse_failures = TrainingReuseFailures(initial, repeat, expected)
        sample_reuse = summary.get("sample_reuse")
        sample_failures = TrainingSampleReuseFailures(initial, sample_reuse, expected)
        sample_run = sample_reuse.get("run") if isinstance(sample_reuse, Mapping) else None
        complete = (
            complete
            and selected[0].return_code == 0
            and selected[0].payload is not None
            and selected[0].payload.get("status") == "passed"
            and bool(initial.get("complete"))
            and bool(repeat.get("complete"))
            and bool(summary.get("source_identity_unchanged"))
            and model_evidence is not None
            and TrainingModelEvidence(repeat, expected) is not None
            and (mode != "candidate" or not reuse_failures)
            and not sample_failures
        )
        values = _fingerprint_values(initial.get("numeric_fingerprints"), expected)
        complete = (
            complete
            and values is not None
            and values == _fingerprint_values(repeat.get("numeric_fingerprints"), expected)
        )
        fingerprints.append(values)
        initial_seconds, repeat_seconds = _seconds(initial.get("seconds")), _seconds(repeat.get("seconds"))
        timed = initial_seconds is not None and repeat_seconds is not None
        rounds.append(
            {
                "mode": mode,
                "complete": bool(complete and timed),
                "initial_seconds": initial_seconds if timed else None,
                "repeat_seconds": repeat_seconds if timed else None,
                "repeat_profiles": repeat.get("profiles"),
                "repeat_execution": repeat.get("execution"),
                "peak_rss_bytes": summary.get("process_peak_rss_bytes"),
                "reuse_failures": reuse_failures,
                "sample_reuse": sample_reuse,
                "sample_reuse_failures": sample_failures,
                "sample_reuse_seconds": _seconds(sample_run.get("seconds")) if isinstance(sample_run, Mapping) else None,
            }
        )
    comparable = (
        all(item["complete"] for item in rounds)
        and fingerprints[0] == fingerprints[1] == fingerprints[2]
        and profiles[0] == profiles[1] == profiles[2]
        and configuration_hashes[0] == configuration_hashes[1] == configuration_hashes[2]
    )
    ratios = {}
    for scenario in ("initial_seconds", "sample_reuse_seconds", "repeat_seconds"):
        old, current, old_after = (_seconds(item[scenario]) for item in rounds)
        ratios[scenario] = (
            current / min(old, old_after)
            if comparable and old is not None and current is not None and old_after is not None
            else None
        )
    return {
        "mode": "product_checkouts",
        "rounds": rounds,
        "comparable": comparable,
        "candidate_ratio_vs_best_baseline": ratios,
        "comparison_scope": "persisted_model_values_and_validation_metrics; no separate prediction replay",
        "production_authority": False,
        "concurrency_enablement_gate": False,
    }


def _seconds(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0:
        return float(value)
    return None


def _fingerprint_values(
    value: object, profiles: Sequence[str], *, d25_only: bool = False,
) -> tuple[tuple[str, str, str], ...] | None:
    expected = {(profile, strategy) for profile in profiles for strategy in (("d25",) if d25_only else ("tomorrow", "d25"))}
    if not isinstance(value, (tuple, list)) or len(value) != len(expected):
        return None
    parsed: dict[tuple[str, str], str] = {}
    for item in value:
        if not isinstance(item, Mapping):
            return None
        profile, strategy, digest = (
            item.get(key) for key in ("profile", "strategy", "model_values_and_metrics_sha256")
        )
        if not isinstance(profile, str) or not isinstance(strategy, str) or not isinstance(digest, str):
            return None
        key = (profile, strategy)
        if (
            key not in expected
            or key in parsed
            or len(digest) != 64
            or any(char not in "0123456789abcdef" for char in digest)
        ):
            return None
        parsed[key] = digest
    return tuple((profile, strategy, digest) for (profile, strategy), digest in sorted(parsed.items()))
