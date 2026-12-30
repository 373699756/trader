"""Review durable complete-training child reports and aggregate reviewed evidence."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from scripts.core.contracts import DiagnosticResult
from scripts.training.jobs.training_performance import (
    BenchmarkProfiles,
    IsComputationEvidenceValid,
    SummarizeTrainingBenchmark,
    TrainingModelEvidence,
    TrainingReuseFailures,
    TrainingSampleReuseFailures,
)
from trader.infra.atomic_files.json import SyncDirectory
from trader.infra.serialization.sealing import PublishImmutable
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS
from trader.recommendation.domain.scoring.profile_selection import DEFAULT_PROFILES

_STRATEGIES = ("tomorrow", "d25")
_MODES = ("baseline_before", "candidate", "baseline_after")
_REPORT_LIMIT = 32 * 1024**2
_EXECUTION_FLAGS = (
    "memory_first", "release_cpu_before_publish",
)
_RESOURCE_FIELDS = (
    "cpu_seconds", "observed_peak_rss_bytes", "observed_peak_os_threads",
    "physical_read_bytes", "physical_write_bytes", "samples", "sampling_failures",
    "sampling_interval_seconds", "scope", "native_thread_utilization_verified",
    "filesystem_free_bytes_at_start", "filesystem_minimum_free_bytes", "filesystem_measurement_scope",
    "sampled_peak_swap_bytes", "major_page_faults", "minor_page_faults",
    "system_swap_in_pages", "system_swap_out_pages", "system_swap_scope", "page_fault_scope",
)


@dataclass(frozen=True)
class _ChildReview:
    identity: dict[str, object]
    details: dict[str, object]
    total_seconds: float
    mode: str
    profiles: tuple[str, ...]
    numeric_failure: str | None = None


def ReviewTrainingBenchmarkChild(report: Path, *, identity_path: Path) -> dict[str, object]:
    """Verify one raw child JSON and seal the first valid common input identity.

    The caller persists the returned review separately. Failed reviews never replace
    an identity. A verified review binds the original bytes for later aggregation.
    """
    try:
        payload, report_hash = _read_document(report)
        reviewed = _review_child(payload)
        identity_file = identity_path.absolute()
        if identity_file.is_symlink():
            raise ValueError("training_benchmark_identity_symlink")
        if reviewed.numeric_failure is not None:
            if identity_file.exists():
                persisted, _identity_file_hash = _read_document(identity_file)
                _require_identity(persisted, reviewed.identity, reviewed.profiles, compare_numeric=False)
            raise ValueError(reviewed.numeric_failure)
        created = PublishImmutable(identity_file, _render(reviewed.identity))
        if created:
            SyncDirectory(identity_file.parent)
        persisted, _identity_file_hash = _read_document(identity_file)
        _require_identity(persisted, reviewed.identity, reviewed.profiles)
        return {
            "status": "verified",
            "verified": True,
            "report_path": str(report.absolute()),
            "report_sha256": report_hash,
            "identity_path": str(identity_file),
            "identity_sha256": _digest(reviewed.identity),
            "identity": reviewed.identity,
            "details": reviewed.details,
            "performance_acceptance": False,
            "production_authority": False,
        }
    except (OSError, UnicodeError, ValueError) as exc:
        return _failed(_failure_reason(exc))


def SummarizeTrainingBenchmarkFiles(entries: tuple[tuple[str, Path], ...]) -> dict[str, object]:
    """Load persisted review JSON files, recheck raw bytes, then use the existing timing gate."""
    try:
        if not entries or len(entries) > 15:
            raise ValueError("training_benchmark_entries_invalid")
        results: list[DiagnosticResult] = []
        seen_reports: set[Path] = set()
        identities: set[str] = set()
        for name, review_path in entries:
            record, _record_hash = _read_document(review_path)
            verified_fields = {"status", "verified", "report_path", "report_sha256", "identity_path", "identity_sha256", "identity", "details", "performance_acceptance", "production_authority"}
            failed_fields = {"status", "failure_reasons", "failure_kind", "performance_acceptance", "production_authority"}
            if set(record) not in (verified_fields, failed_fields):
                raise ValueError("training_benchmark_child_not_reviewed")
            if record.get("status") != "verified" or record.get("verified") is not True:
                reasons = record.get("failure_reasons")
                if (isinstance(reasons, list) and reasons
                        and all(isinstance(reason, str) and reason.startswith("training_benchmark_") for reason in reasons)):
                    raise ValueError("training_benchmark_child_review_failed:" + ",".join(reasons))
                raise ValueError("training_benchmark_child_not_reviewed")
            report = Path(_text(record.get("report_path"), "training_benchmark_report_path_missing"))
            identity_path = Path(_text(record.get("identity_path"), "training_benchmark_identity_path_missing"))
            if not report.is_absolute() or not identity_path.is_absolute() or report.resolve() in seen_reports:
                raise ValueError("training_benchmark_report_path_invalid_or_repeated")
            seen_reports.add(report.resolve())
            payload, report_hash = _read_document(report)
            if record.get("report_sha256") != report_hash:
                raise ValueError("training_benchmark_reviewed_report_changed")
            reviewed = _review_child(payload)
            identity, _identity_file_hash = _read_document(identity_path)
            identity_hash = _digest(reviewed.identity)
            if identity != reviewed.identity or record.get("identity") != identity or record.get("identity_sha256") != identity_hash:
                raise ValueError("training_benchmark_reviewed_identity_changed")
            identities.add(identity_hash)
            parts = name.split(":")
            if (len(parts) not in (3, 4) or parts[0] != "training_alignment"
                    or parts[-2] != reviewed.mode or tuple(parts[-1].split(",")) != reviewed.profiles):
                raise ValueError("training_benchmark_child_name_mismatch")
            if reviewed.numeric_failure is not None:
                raise ValueError(reviewed.numeric_failure)
            results.append(DiagnosticResult(name, 0, reviewed.total_seconds * 1000, payload, None))
        if len(identities) != 1:
            raise ValueError("training_benchmark_input_identity_changed")
        comparison = SummarizeTrainingBenchmark(tuple(results))
        comparable = comparison.get("comparable") is True
        return {
            **comparison,
            "status": "verified" if comparable else "failed",
            "reviewed_children": len(results),
            "failure_reasons": [] if comparable else ["training_benchmark_children_not_comparable"],
            "performance_acceptance": False,
            "production_authority": False,
        }
    except (OSError, UnicodeError, ValueError) as exc:
        return _failed(_failure_reason(exc))


def _review_child(payload: dict[str, object]) -> _ChildReview:
    required = {"status", "summary", "benchmark_mode"}
    if not required <= set(payload) <= required | {"product_checkout"}:
        raise ValueError("training_benchmark_child_fields_invalid")
    status = payload.get("status")
    if status not in ("passed", "degraded"):
        raise ValueError("training_benchmark_child_not_passed")
    mode = _text(payload.get("benchmark_mode"), "training_benchmark_mode_missing")
    if mode not in _MODES:
        raise ValueError("training_benchmark_mode_invalid")
    summary = _mapping(payload.get("summary"), "training_benchmark_summary_missing")
    if (type(summary.get("source_data_writes")) is not int or summary.get("source_data_writes") != 0
            or summary.get("source_identity_unchanged") is not True or summary.get("source_files_unchanged") is not True):
        raise ValueError("training_benchmark_source_changed_or_unverified")
    input_mode = summary.get("input_mode")
    guard = summary.get("published_source_guard")
    if input_mode not in ("published_history_read_only", "external_history_copy"):
        raise ValueError("training_benchmark_source_mode_missing")
    if input_mode == "published_history_read_only" and guard != "sqlite_mode_ro; due_projection_persist_false; fitter_unmodified":
        raise ValueError("training_benchmark_source_guard_missing")
    if input_mode == "external_history_copy" and guard != "not_required_for_isolated_copy":
        raise ValueError("training_benchmark_source_guard_missing")
    configuration = _hash(summary.get("training_configuration_sha256"))
    implementation = _hash(summary.get("training_implementation_sha256"))
    initial = _mapping(summary.get("initial"), "training_benchmark_initial_missing")
    repeat = _mapping(summary.get("repeat"), "training_benchmark_repeat_missing")
    scenario = _mapping(summary.get("sample_reuse"), "training_benchmark_sample_reuse_missing")
    sample = _mapping(scenario.get("run"), "training_benchmark_sample_reuse_missing")
    execution = _mapping(initial.get("execution"), "training_benchmark_execution_missing")
    profiles = BenchmarkProfiles(execution.get("profiles"))
    if not profiles:
        raise ValueError("training_benchmark_profiles_incomplete")
    heads = _head_values(initial, profiles, reused=False)
    _head_values(repeat, profiles, reused=True)
    _head_values(sample, profiles[1:], reused=False, d25_only=True)
    history_reads = {
        "initial": _scan(initial, profiles, first=True),
        "repeat": _scan(repeat, profiles, first=False),
        "sample_reuse": _scan(sample, profiles[1:], first=False),
    }
    reuse_failures = TrainingReuseFailures(initial, repeat, profiles)
    sample_failures = TrainingSampleReuseFailures(initial, scenario, profiles)
    if "repeat_reuse_failures" in summary and _failure_codes(summary["repeat_reuse_failures"]) != reuse_failures:
        raise ValueError("training_benchmark_evidence_invalid:reuse_reported_failures_mismatch")
    if "failures" in scenario and _failure_codes(scenario["failures"]) != sample_failures:
        raise ValueError("training_benchmark_evidence_invalid:sample_reuse_reported_failures_mismatch")
    evidence_failures = (
        *reuse_failures,
        *(failure for failure in sample_failures if failure != "sample_reuse_model_values_mismatch"),
    )
    if evidence_failures:
        raise ValueError("training_benchmark_evidence_invalid:" + ",".join(evidence_failures))
    fingerprints = _fingerprints(initial, profiles)
    repeat_numeric = fingerprints != _fingerprints(repeat, profiles)
    sample_numeric = [head for head in fingerprints if head["profile"] in profiles[1:] and head["strategy"] == "d25"] != _fingerprints(
        sample, profiles[1:], d25_only=True,
    )
    before = _cache_signatures(scenario.get("source_cache_signatures_before"), profiles[1:])
    after = _cache_signatures(scenario.get("source_cache_signatures_after"), profiles[1:])
    if before != after:
        raise ValueError("training_benchmark_sample_source_changed")
    if scenario.get("cache_transfer_method") == "hardlink":
        released = scenario.get("preparation_cache_released_after_verification")
        # The real diagnostic releases preparation hardlinks only after a refit with no
        # failures. A verified numeric mismatch therefore retains them by design.
        if released is not True and not (sample_numeric and released is False):
            raise ValueError("training_benchmark_hardlink_cache_not_released")
    policies = {
        key: _policy(summary.get(key), key, profiles) for key in
        ("execution_candidate", "computation_candidate", "scheduling_candidate")
    }
    if mode.startswith("baseline_") and (
        policies["execution_candidate"].get("execution") != "baseline"
        or policies["execution_candidate"].get("cpu") != "baseline"
        or policies["execution_candidate"].get("fanout", "baseline") != "baseline"
        or policies["computation_candidate"].get("name") != "baseline"
        or policies["scheduling_candidate"].get("name") != "baseline"
        or any(value is True for value in _mapping(
            policies["execution_candidate"].get("options", {}), "training_benchmark_policy_options_invalid"
        ).values())
    ):
        raise ValueError("training_benchmark_baseline_has_candidate")
    workloads: dict[str, object] = {}
    for name, run in (("initial", initial), ("repeat", repeat), ("sample_reuse", sample)):
        scans, rows = history_reads[name]
        workloads[name] = {
            "seconds": _seconds(run.get("seconds")),
            "resources": _resources(run.get("resources")),
            "strategies": ["d25"] if name == "sample_reuse" else list(_STRATEGIES),
            "history_scan_scope": "d25_fanout" if name == "sample_reuse" else "tomorrow_and_d25",
            "history_scan_passes": scans,
            "history_rows_read": rows,
        }
    preparation = _mapping(scenario.get("preparation"), "training_benchmark_sample_preparation_missing")
    preparation_details = {
        "strategy": "d25",
        "history_scan_scope": "d25_fanout",
        "seconds": _seconds(preparation.get("seconds")),
        "copy_verification_seconds": _seconds(scenario.get("copy_verification_seconds")),
        "cache_transfer_method": scenario.get("cache_transfer_method"),
        "copied_bytes": scenario.get("copied_bytes"),
        "linked_bytes": scenario.get("linked_bytes"),
        "preparation_cache_released_after_verification": scenario.get("preparation_cache_released_after_verification"),
        "resources": _resources(preparation["resources"]) if "resources" in preparation else None,
    }
    total = _seconds(summary.get("total_seconds"))
    inputs = [{key: head[key] for key in ("profile", "strategy", "input_hash", "target")} for head in heads]
    identity: dict[str, object] = {
        "training_configuration_sha256": configuration,
        "inputs": inputs,
        "numeric_fingerprints": fingerprints,
        "initial_history_rows_read": history_reads["initial"][1],
    }
    numeric_failure = (
        "training_benchmark_repeat_numeric_values_changed" if repeat_numeric else
        "training_benchmark_sample_reuse_model_values_mismatch" if sample_numeric else None
    )
    if status == "degraded" and numeric_failure is None:
        raise ValueError("training_benchmark_child_not_passed")
    return _ChildReview(identity, {
        "benchmark_mode": mode,
        "training_configuration_sha256": configuration,
        "training_implementation_sha256": implementation,
        "input_mode": input_mode,
        "published_source_guard": guard,
        "heads": heads,
        "numeric_fingerprints": fingerprints,
        "workloads": workloads,
        "preparation": preparation_details,
        "policies": policies,
        "total_seconds": total,
    }, total, mode, profiles, numeric_failure=numeric_failure)


def _failure_codes(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or any(not isinstance(code, str) for code in value):
        raise ValueError("training_benchmark_evidence_invalid:failure_codes_invalid")
    return tuple(value)


def _head_values(
    run: dict[str, object], expected: tuple[str, ...], *, reused: bool, d25_only: bool = False,
) -> tuple[dict[str, str], ...]:
    if (run.get("complete") is not True or type(run.get("exit_code")) is not int or run.get("exit_code") != 0
            or type(run.get("reloaded_heads")) is not int
            or run.get("reloaded_heads") != len(expected) * (1 if d25_only else 2)):
        raise ValueError("training_benchmark_run_incomplete")
    profiles = run.get("profiles")
    if not isinstance(profiles, list) or len(profiles) != len(expected):
        raise ValueError("training_benchmark_profiles_incomplete")
    if any(_mapping(value, "training_benchmark_profile_invalid").get("reused") is not reused for value in profiles):
        raise ValueError("training_benchmark_profile_invalid")
    evidence = TrainingModelEvidence(run, expected, d25_only=d25_only)
    if evidence is None:
        raise ValueError("training_benchmark_heads_incomplete")
    return evidence


def _scan(run: dict[str, object], expected: tuple[str, ...], *, first: bool) -> tuple[int, int]:
    execution = _mapping(run.get("execution"), "training_benchmark_execution_missing")
    if execution.get("status") != "completed" or execution.get("profiles") != list(expected):
        raise ValueError("training_benchmark_execution_invalid")
    scans, rows = execution.get("history_scan_passes"), execution.get("history_rows_read")
    scope = ("d25",) if execution.get("strategy") == "d25" else ("tomorrow", "d25")
    by_strategy = execution.get("history_reads_by_strategy")
    if type(scans) is not int or type(rows) is not int or not isinstance(by_strategy, dict) or set(by_strategy) != set(scope):
        raise ValueError("training_benchmark_history_scan_invalid")
    measured_scans = measured_rows = 0
    for strategy in scope:
        counter = _mapping(by_strategy[strategy], "training_benchmark_history_scan_invalid")
        count, size = counter.get("scans"), counter.get("rows")
        if type(count) is not int or type(size) is not int or (
            (size < count or count < 1 or (strategy == "d25" and count != 1)) if first else (size != 0 or count != 0)
        ):
            raise ValueError("training_benchmark_history_scan_invalid")
        measured_scans += count
        measured_rows += size
    if (scans, rows) != (measured_scans, measured_rows):
        raise ValueError("training_benchmark_history_scan_invalid")
    return scans, rows


def _fingerprints(
    run: dict[str, object], expected: tuple[str, ...], *, d25_only: bool = False,
) -> list[dict[str, object]]:
    values = run.get("numeric_fingerprints")
    strategies = ("d25",) if d25_only else _STRATEGIES
    if not isinstance(values, list) or len(values) != len(expected) * len(strategies):
        raise ValueError("training_benchmark_numeric_fingerprints_missing")
    parsed: dict[tuple[str, str], str] = {}
    for value in values:
        item = _mapping(value, "training_benchmark_numeric_fingerprint_invalid")
        profile = _text(item.get("profile"), "training_benchmark_numeric_fingerprint_invalid")
        strategy = _text(item.get("strategy"), "training_benchmark_numeric_fingerprint_invalid")
        if profile not in expected or strategy not in strategies or (profile, strategy) in parsed:
            raise ValueError("training_benchmark_numeric_fingerprint_invalid")
        parsed[(profile, strategy)] = _hash(item.get("model_values_and_metrics_sha256"))
    return [{"profile": profile, "strategy": strategy, "model_values_and_metrics_sha256": digest}
            for (profile, strategy), digest in sorted(parsed.items())]


def _cache_signatures(value: object, expected: tuple[str, ...]) -> list[list[object]]:
    if not isinstance(value, list) or len(value) != len(expected):
        raise ValueError("training_benchmark_sample_source_signatures_missing")
    parsed: list[list[object]] = []
    seen: set[str] = set()
    for row in value:
        if not isinstance(row, list) or len(row) != 5:
            raise ValueError("training_benchmark_sample_source_signature_invalid")
        profile = _text(row[0], "training_benchmark_sample_source_signature_invalid")
        if profile not in expected or profile in seen or any(type(row[position]) is not int or row[position] <= 0 for position in (2, 3)):
            raise ValueError("training_benchmark_sample_source_signature_invalid")
        seen.add(profile)
        parsed.append([profile, _hash(row[1]), row[2], row[3], _hash(row[4])])
    return sorted(parsed, key=lambda row: str(row[0]))


def _resources(value: object) -> dict[str, object]:
    fields = _mapping(value, "training_benchmark_resources_missing")
    _seconds(fields.get("cpu_seconds"))
    for name in ("observed_peak_rss_bytes", "observed_peak_os_threads", "samples"):
        number = fields.get(name)
        if type(number) is not int or number <= 0:
            raise ValueError("training_benchmark_resources_invalid:" + name)
    for name in ("physical_read_bytes", "physical_write_bytes", "filesystem_free_bytes_at_start", "filesystem_minimum_free_bytes"):
        number = fields.get(name)
        if type(number) is not int or number < 0:
            raise ValueError("training_benchmark_resources_invalid:" + name)
    if type(fields.get("sampling_failures")) is not int or fields.get("sampling_failures") != 0:
        raise ValueError("training_benchmark_resource_sampling_failed")
    for name in ("scope", "filesystem_measurement_scope"):
        if name in fields:
            _text(fields[name], "training_benchmark_resource_scope_invalid")
    if "sampling_interval_seconds" in fields:
        _seconds(fields["sampling_interval_seconds"])
    if "native_thread_utilization_verified" in fields and type(fields["native_thread_utilization_verified"]) is not bool:
        raise ValueError("training_benchmark_resource_scope_invalid")
    for name in ("sampled_peak_swap_bytes", "major_page_faults", "minor_page_faults", "system_swap_in_pages", "system_swap_out_pages"):
        number = fields.get(name)
        if number is not None and (type(number) is not int or number < 0):
            raise ValueError("training_benchmark_resources_invalid:" + name)
    for name, expected in (
        ("system_swap_scope", "whole_machine; /proc/vmstat; page_count_deltas; includes_other_processes"),
        ("page_fault_scope", "current_process; RUSAGE_SELF; excludes_child_processes"),
    ):
        if name in fields and fields[name] != expected:
            raise ValueError("training_benchmark_resource_scope_invalid:" + name)
    return {name: fields[name] for name in _RESOURCE_FIELDS if name in fields}


def _policy(value: object, name: str, expected: tuple[str, ...]) -> dict[str, object]:
    fields = _mapping(value, "training_benchmark_policy_missing:" + name)
    if name == "execution_candidate":
        if (fields.get("execution") not in ("baseline", "resources", "selected")
                or fields.get("cpu") not in ("baseline", "two_plus_one", "three_single")
                or fields.get("fanout", "baseline") not in ("baseline", "batch_double", "queue_double")):
            raise ValueError("training_benchmark_policy_invalid")
        from scripts.training.resources.execution_selection import ParseExecutionComponents

        components = fields.get("components", [])
        if not isinstance(components, list) or any(not isinstance(item, str) for item in components):
            raise ValueError("training_benchmark_policy_components_invalid")
        if fields.get("execution") == "selected":
            if list(ParseExecutionComponents(",".join(components))) != components:
                raise ValueError("training_benchmark_policy_components_invalid")
        elif components:
            raise ValueError("training_benchmark_policy_components_invalid")
        if not isinstance(fields.get("runs"), list) or not fields["runs"]:
            raise ValueError("training_benchmark_policy_runs_invalid")
        if fields.get("execution") != "baseline" or fields.get("cpu") != "baseline" or fields.get("fanout", "baseline") != "baseline":
            _hash(fields.get("candidate_source_hash"))
            if "options" not in fields:
                raise ValueError("training_benchmark_policy_options_invalid")
    elif name == "computation_candidate" and not IsComputationEvidenceValid(fields):
        raise ValueError("training_benchmark_policy_invalid")
    elif name == "scheduling_candidate" and fields.get("name") not in ("baseline", "fixed", "long_task_first", "borrowing"):
        raise ValueError("training_benchmark_policy_invalid")
    projected: dict[str, object] = {}
    for key in ("name", "execution", "cpu", "fanout", "candidate_source_hash"):
        if key in fields:
            projected[key] = _hash(fields[key]) if key == "candidate_source_hash" else _text(fields[key], "training_benchmark_policy_invalid")
    if "components" in fields:
        projected["components"] = fields["components"]
    if "options" in fields:
        options = _mapping(fields["options"], "training_benchmark_policy_options_invalid")
        if any(type(options.get(flag)) is not bool for flag in _EXECUTION_FLAGS):
            raise ValueError("training_benchmark_policy_options_invalid")
        components = fields.get("components", []) if fields.get("execution") == "selected" else [fields.get("execution")]
        if not isinstance(components, list) or options != {
            "memory_first": "resources" in components,
            "release_cpu_before_publish": "resources" in components,
        }:
            raise ValueError("training_benchmark_policy_options_invalid")
        projected["options"] = {flag: options[flag] for flag in _EXECUTION_FLAGS}
    if "runs" in fields:
        runs = fields["runs"]
        if not isinstance(runs, list):
            raise ValueError("training_benchmark_policy_runs_invalid")
        projected["runs"] = [_policy_run(run, expected) for run in runs]
    return projected


def _policy_run(value: object, expected: tuple[str, ...]) -> dict[str, object]:
    run = _mapping(value, "training_benchmark_policy_runs_invalid")
    profiles = run.get("profiles")
    if not isinstance(profiles, list) or tuple(profiles) not in (expected, expected[1:]):
        raise ValueError("training_benchmark_policy_runs_invalid")
    for key in ("cpu_capacity", "native_threads"):
        number = run.get(key)
        if type(number) is not int or number < 1:
            raise ValueError("training_benchmark_policy_runs_invalid")
    for key in ("batch_rows", "queue_batches"):
        if not isinstance(number := run.get(key), int) or isinstance(number, bool) or number < 1:
            raise ValueError("training_benchmark_policy_runs_invalid")
    if "memory_capacity_bytes" not in run:
        raise ValueError("training_benchmark_policy_runs_invalid")
    threads = _mapping(run.get("profile_threads"), "training_benchmark_policy_runs_invalid")
    for profile in DEFAULT_PROFILES:
        number = threads.get(profile)
        if type(number) is not int or number < 1:
            raise ValueError("training_benchmark_policy_runs_invalid")
    memory = run.get("memory_capacity_bytes")
    if memory is not None and (type(memory) is not int or memory < 1):
        raise ValueError("training_benchmark_policy_runs_invalid")
    return {
        "profiles": profiles, "cpu_capacity": run["cpu_capacity"], "native_threads": run["native_threads"],
        "profile_threads": {profile: threads[profile] for profile in DEFAULT_PROFILES}, "memory_capacity_bytes": memory,
        "batch_rows": run["batch_rows"], "queue_batches": run["queue_batches"],
    }


def _mapping(value: object, reason: str) -> dict[str, object]:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ValueError(reason)
    return {key: item for key, item in value.items()}


def _text(value: object, reason: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(reason)
    return value


def _hash(value: object) -> str:
    digest = _text(value, "training_benchmark_hash_invalid")
    if len(digest) != 64 or any(character not in "0123456789abcdef" for character in digest):
        raise ValueError("training_benchmark_hash_invalid")
    return digest


def _seconds(value: object) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise ValueError("training_benchmark_duration_invalid")
    try:
        number = float(value)
    except OverflowError as exc:
        raise ValueError("training_benchmark_duration_invalid") from exc
    if not math.isfinite(number) or number <= 0:
        raise ValueError("training_benchmark_duration_invalid")
    return number


def _read_document(path: Path) -> tuple[dict[str, object], str]:
    if path.is_symlink() or not path.is_file():
        raise ValueError("training_benchmark_record_not_regular")
    with path.open("rb") as stream:
        contents = stream.read(_REPORT_LIMIT + 1)
    if len(contents) > _REPORT_LIMIT:
        raise ValueError("training_benchmark_record_too_large")
    try:
        value: object = json.loads(contents, object_pairs_hook=_json_pairs, parse_constant=_nonfinite, parse_float=_finite_float)
    except RecursionError as exc:
        raise ValueError("training_benchmark_json_too_deep") from exc
    return _mapping(value, "training_benchmark_record_not_object"), sha256(contents).hexdigest()


def _json_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    values: dict[str, object] = {}
    for key, value in pairs:
        if key in values:
            raise ValueError("training_benchmark_json_duplicate_key")
        values[key] = value
    return values


def _nonfinite(value: str) -> object:
    raise ValueError("training_benchmark_json_nonfinite")


def _finite_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("training_benchmark_json_nonfinite")
    return number


def _render(value: dict[str, object]) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(value: dict[str, object]) -> str:
    return sha256(_render(value).encode("utf-8")).hexdigest()


def _require_identity(
    persisted: dict[str, object], current: dict[str, object], profiles: tuple[str, ...], *, compare_numeric: bool = True,
) -> None:
    if set(persisted) != set(current):
        raise ValueError("training_benchmark_frozen_identity_invalid")
    if persisted["training_configuration_sha256"] != current["training_configuration_sha256"]:
        raise ValueError("training_benchmark_configuration_identity_changed")
    if persisted["inputs"] != current["inputs"]:
        raise ValueError("training_benchmark_input_identity_changed")
    if persisted["initial_history_rows_read"] != current["initial_history_rows_read"]:
        raise ValueError("training_benchmark_source_population_changed")
    if not compare_numeric and _fingerprints(
        {"numeric_fingerprints": persisted["numeric_fingerprints"]}, profiles
    ) != persisted["numeric_fingerprints"]:
        raise ValueError("training_benchmark_frozen_identity_invalid")
    if compare_numeric and persisted["numeric_fingerprints"] != current["numeric_fingerprints"]:
        before = persisted["numeric_fingerprints"]
        after = current["numeric_fingerprints"]
        if not isinstance(before, list) or not isinstance(after, list) or len(before) != len(after):
            raise ValueError("training_benchmark_frozen_identity_invalid")
        for original, changed in zip(before, after, strict=True):
            if original != changed:
                head = _mapping(changed, "training_benchmark_numeric_fingerprint_invalid")
                raise ValueError("training_benchmark_numeric_values_changed:" + str(head["profile"]) + ":" + str(head["strategy"]))


def _failure_reason(exc: OSError | UnicodeError | ValueError) -> str:
    if isinstance(exc, ValueError) and str(exc).startswith("training_benchmark_"):
        return str(exc)
    return "training_benchmark_record_" + type(exc).__name__


def _failed(reason: str) -> dict[str, object]:
    codes = reason.removeprefix("training_benchmark_child_review_failed:").removeprefix(
        "training_benchmark_evidence_invalid:"
    ).split(",")
    if any(code.startswith("training_benchmark_configuration_") for code in codes):
        kind = "configuration"
    elif any(code.startswith(("training_benchmark_input_", "sample_reuse_input_")) for code in codes):
        kind = "input"
    elif any(code.startswith((
        "training_benchmark_source_", "training_benchmark_sample_source_", "sample_reuse_source_",
    )) for code in codes):
        kind = "source"
    elif "identity" in reason:
        kind = "identity"
    elif all(_numeric_difference_code(code) for code in codes):
        kind = "numeric"
    else:
        kind = "evidence"
    return {
        "status": "failed", "failure_reasons": [reason],
        "failure_kind": kind,
        "performance_acceptance": False, "production_authority": False,
    }


def _numeric_difference_code(code: str) -> bool:
    if code in {
        "training_benchmark_repeat_numeric_values_changed", "training_benchmark_sample_reuse_model_values_mismatch",
    }:
        return True
    parts = code.split(":")
    return (
        len(parts) == 3 and parts[0] == "training_benchmark_numeric_values_changed"
        and parts[1] in SCORING_PROFILE_IDS and parts[2] in _STRATEGIES
    )


__all__ = [
    "ReviewTrainingBenchmarkChild",
    "SummarizeTrainingBenchmarkFiles",
]
