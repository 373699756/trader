"""Parse explicit research commands; execution and dependencies belong to bootstrap."""

from __future__ import annotations

import argparse
import json
import math
import time
from collections.abc import Callable
from contextlib import ExitStack
from datetime import date
from pathlib import Path

from trader.infra.http_contracts import HttpError, HttpTimeout
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS, ParseScoringProfile
from trader.recommendation.domain.scoring.profile_selection import (
    DEFAULT_PROFILES,
    ParseProfileSelection,
    ParseTrainingProfiles,
)
from trader.training.application.research_commands import (
    BaselineCommand,
    CapabilityCommand,
    CompanyCaptureCommand,
    CompanyReplayCommand,
    DailyPredictionCommand,
    DailyStudyCommand,
    HoldoutCommand,
    IndustryAuditCommand,
    QualificationCommand,
    ResearchEvidenceCommand,
    ReturnStudyCommand,
    SelectionCommand,
)

COMMAND_SCHEMAS = {
    "research-heat": ("heat_comparison", "execution_failed"),
    "research-models": ("model_comparison", "execution_failed"),
    "research-returns": ("return_study", "execution_failed"),
    "research-factors": ("factor_comparison", "execution_failed"),
    "research-baseline": ("formal_seat_baseline", "execution_failed"),
    "research-h1-capability": ("h1_capability_execution", "probe_failed"),
    "research-data-qualification": ("point_in_time_data_qualification", "probe_failed"),
    "research-industry-audit": ("historical_industry_dataset", "audit_failed"),
    "research-terminal-holdout": ("terminal_holdout_execution", "execution_failed"),
    "research-selection": ("full_population_selection_validation", "execution_failed"),
    "research-company-replay": ("company_replay", "execution_failed"),
    "research-predictions": ("daily_predictions", "execution_failed"),
}


def AddResearchEvidenceParsers(subparsers: argparse._SubParsersAction) -> None:
    descriptions = (
        ("research-heat", "Compare six preselection heat policies on published daily data."),
        ("research-models", "Audit candidate resources and optionally fit offline studies."),
        ("research-returns", "Check or fit one development-only daily return study on published data."),
        ("research-factors", "Measure factor coverage and rolling out-of-sample ablations."),
        ("research-baseline", "Summarize both strategies across all four profiles from existing evidence only."),
        ("research-h1-capability", "Probe two suppliers and seal fail-closed H1 evidence outside the repository."),
        ("research-data-qualification", "Read archive evidence and probe two suppliers without archive writes."),
        (
            "research-industry-audit",
            "Audit archived industry facts offline; detailed output requires an external path.",
        ),
        ("research-terminal-holdout", "Seal two terminal reports and a conclusion outside the repository; offline."),
        (
            "research-selection",
            "Validate the full-population eleven-layer selection study from external sealed evidence; offline.",
        ),
        ("research-company-replay", "Compare four fixed company inputs from sealed offline evidence."),
        ("research-predictions", "Capture, lock and check actual post-close predictions from local evidence."),
    )
    for name, description in descriptions:
        parser = subparsers.add_parser(name, help=description, description=description)
        parser.add_argument("--output", default="-", help="stdout or an absolute repository-external report path")
        if name == "research-returns":
            parser.add_argument("--model", choices=SCORING_PROFILE_IDS, required=True)
            parser.add_argument("--strategy", choices=(Strategy.TOMORROW.value, Strategy.D25.value), required=True)
            parser.add_argument("--evidence-dir", type=Path, help="absolute published data root")
            parser.add_argument("--evaluation-days", type=int)
            parser.add_argument("--fit", action="store_true", help="fit after a successful calendar and capacity check")
            continue
        if name in {"research-h1-capability", "research-data-qualification"}:
            parser.add_argument("--code", default="600519", help="single six-digit sample; omitted from summaries")
            parser.add_argument("--historical-anchor-date", type=date.fromisoformat, default=date(2022, 1, 4))
            parser.add_argument(
                "--timeout-seconds",
                type=float,
                default=8.0,
                help="per-request timeout in (0,60]; two attempts total, no retries or proxy fallback",
            )
        if name in {"research-heat", "research-models", "research-factors", "research-data-qualification"}:
            period = parser.add_mutually_exclusive_group()
            period.add_argument("--dates", type=date.fromisoformat, nargs="+")
            period.add_argument("--evaluation-days", type=int)
        if name in {"research-heat", "research-models", "research-factors"}:
            parser.add_argument("--evidence-dir", type=Path, help="absolute published data root")
            parser.add_argument("--features", nargs="+", help="ordered research factor names")
            if name != "research-factors":
                parser.add_argument("--fit", action="store_true", help="fit isolated candidates for V1, V2 and V3 only")
                parser.add_argument("--folds", type=int, default=1)
            if name == "research-models":
                parser.add_argument("--profiles", help="comma-separated profiles, V5 is available for audits only")
                parser.add_argument("--algorithms", nargs="+")
                parser.add_argument("--trials", nargs="+", help="up to three comparison keys listed in the study audit")
                parser.add_argument("--confirm-days", type=int, default=0, help="reserve trailing development days for independent confirmation")
                parser.add_argument("--require-regimes", action="store_true",
                                    help="check development market states before fitting a confirmation study")
                parser.add_argument("--window", type=int, help="select strategies with this registered fit window in each profile")
                parser.add_argument("--training-diagnostics", type=Path)
        elif name == "research-baseline":
            parser.add_argument("--evidence-dir", type=Path, help="absolute data root, defaults to configured data")
            parser.add_argument("--training-diagnostics", type=Path, help="existing joint train --diagnostics file")
            parser.add_argument(
                "--dates", type=date.fromisoformat, nargs="+", help="up to 366 ascending signal dates (YYYY-MM-DD)",
            )
        elif name == "research-h1-capability":
            parser.add_argument("--h1-runtime-dir", type=Path, required=True)
            parser.add_argument("--artifact-dir", dest="output_dir", type=Path, required=True)
        elif name == "research-terminal-holdout":
            parser.add_argument("--parent-artifact-dir", dest="parent_dir", type=Path, required=True)
            parser.add_argument("--evidence-dir", type=Path, required=True, help="sealed terminal inputs")
            action = parser.add_mutually_exclusive_group(required=True)
            action.add_argument("--output-dir", type=Path)
            action.add_argument("--preflight", action="store_true", help="validate registration and metadata without opening rows")
        elif name == "research-selection":
            parser.add_argument(
                "--evidence-dir", type=Path, required=True, help="external plan.json and rows.jsonl directory"
            )
        elif name == "research-predictions":
            parser.add_argument("--evidence-dir", type=Path, required=True, help="Dedicated external daily evidence root.")
            parser.add_argument("--candidate", type=Path, required=True, help="Independent company_published.sqlite3.")
            parser.add_argument("--history-root", type=Path, required=True, help="Isolated root containing history/ and metadata/.")
            parser.add_argument("--watch", action="store_true", help="Repeat every five minutes until interrupted. Use stdout.")
        elif name == "research-company-replay":
            parser.add_argument(
                "--capture-candidate", type=Path, metavar="PUBLISHED_DB",
                help="Before 15:00, preload an independent candidate database and seal today's inputs.",
            )
            parser.add_argument(
                "--evidence-dir",
                type=Path,
                required=True,
                help="External sealed replay directory, or an isolated data root for --audit-dates.",
            )
            parser.add_argument(
                "--audit-dates", type=date.fromisoformat, nargs="+",
                help="Audit formal freezes and research traces only, for up to 366 ascending dates (YYYY-MM-DD).",
            )
            parser.add_argument(
                "--audit-population", nargs=2, metavar=("PROFILE", "STRATEGY"),
                help="Show recorded selection details for one --audit-dates date, e.g. v3 tomorrow.",
            )
            parser.add_argument(
                "--verify-fallback", metavar="CANDIDATE_ADOPTION_SHA256",
                help="Reproduce actual close_fallback decisions for one audit date. Alone this never opens prices.",
            )
            parser.add_argument(
                "--lock-predictions", action="store_true",
                help="With --verify-fallback, retain the four lists on the signal day for prediction diagnostics only.",
            )
            parser.add_argument(
                "--check-predictions", metavar="LOCK_SHA256",
                help="With --verify-fallback and --audit-population, check one locked set against mature closes.",
            )
            parser.add_argument(
                "--audit-settlements", type=date.fromisoformat, nargs="+",
                help="Diagnose pending formal seats in an isolated history copy. Opens stored mature outcomes.",
            )
            parser.add_argument(
                "--prepare-plan", nargs=2, metavar=("PROFILE", "STRATEGY"),
                help="Verify original signals and publish a new blind plan without opening outcomes.",
            )
            parser.add_argument(
                "--signal", action="append", nargs=2, metavar=("DATE", "CANDIDATE_ADOPTION_SHA256"),
                help="Repeat in ascending order with --prepare-plan. Supply the independent capture receipt for each date.",
            )
            parser.add_argument(
                "--evaluate-outcomes", nargs=2, metavar=("REPLAYS_SHA256", "OUTCOMES_SHA256"),
                help="Reproduce a blind plan and verify the corresponding settlement without editing the plan.",
            )
            parser.add_argument(
                "--prepare-outcomes", metavar="REPLAYS_SHA256",
                help="Recheck the blind digest and write new outcomes.jsonl from isolated published history after maturity.",
            )
        else:
            parser.add_argument("--history-root", type=Path, required=True, help="explicit read-only history root")
        if name == "research-industry-audit":
            parser.add_argument("--required-sample-codes", type=int, default=300)
            parser.add_argument("--tushare-access-points", type=int, default=0, help="metadata only; no Tushare call")
            parser.add_argument("--include-details", action="store_true")
        if name == "research-data-qualification":
            parser.add_argument("--offline", action="store_true", help="read only published history and dated local evidence")


def ExternalPath(value: Path, *, project_root: Path, option: str, writable: bool = False) -> Path:
    path = value.expanduser()
    if not path.is_absolute():
        raise ValueError(f"{option} must be an absolute repository-external path")
    resolved = path.resolve()
    if (writable or option in {"--output", "--output-dir", "--artifact-dir"}) and (
        resolved != path or path.is_symlink() or any(parent.is_symlink() for parent in path.parents)
    ):
        raise ValueError(f"{option} cannot contain links or indirect paths")
    if resolved == project_root or project_root in resolved.parents:
        raise ValueError(f"{option} must be outside the repository")
    return resolved


def ParseEvidenceCommand(args: argparse.Namespace, *, project_root: Path, data_root: Path) -> ResearchEvidenceCommand:
    if args.command == "research-data-qualification" and not args.offline and (
        args.dates is not None or args.evaluation_days is not None
    ):
        raise ValueError("local study dates require --offline")
    if args.command == "research-data-qualification" and args.offline:
        history = args.history_root.expanduser().resolve()
        if not args.history_root.expanduser().is_absolute() or history.name != "history":
            raise ValueError("offline history root must name the history directory under the data root")
        return DailyStudyCommand("qualification", history.parent, tuple(args.dates or ()), args.evaluation_days)
    if args.command in {"research-heat", "research-models", "research-factors", "research-returns"}:
        root = data_root if args.evidence_dir is None else args.evidence_dir.expanduser()
        if not root.is_absolute() or args.evidence_dir is not None and not root.is_dir():
            raise ValueError("study requires an absolute existing data directory")
        if args.command == "research-returns":
            return ReturnStudyCommand(
                root.resolve(), ParseScoringProfile(args.model), Strategy(args.strategy), args.evaluation_days, args.fit,
            )
        dates, features = tuple(args.dates or ()), tuple(args.features or ())
        count = args.evaluation_days
        if args.command == "research-factors":
            return DailyStudyCommand("factors", root.resolve(), dates, count, features)
        profiles = DEFAULT_PROFILES if args.fit else SCORING_PROFILE_IDS
        if args.command == "research-heat":
            return DailyStudyCommand(
                "heat", root.resolve(), dates, count, features, profiles, fit=args.fit, folds=args.folds,
            )
        if args.profiles is not None:
            profiles = ParseTrainingProfiles(args.profiles) if args.fit else ParseProfileSelection(args.profiles)
        diagnostics = args.training_diagnostics
        if diagnostics is not None and not diagnostics.is_absolute():
            raise ValueError("diagnostics path must be absolute")
        return DailyStudyCommand(
            "models", root.resolve(), dates, count, features,
            profiles, tuple(args.algorithms or ()), args.fit, args.window, args.folds, diagnostics,
            args.confirm_days, tuple(args.trials or ()), require_regimes=args.require_regimes,
        )
    if args.command == "research-baseline":
        root = data_root if args.evidence_dir is None else args.evidence_dir.expanduser()
        if not root.is_absolute() or args.evidence_dir is not None and not root.is_dir():
            raise ValueError("baseline evidence must be an absolute data directory")
        diagnostics = args.training_diagnostics
        if diagnostics is not None:
            diagnostics = diagnostics.expanduser()
            if not diagnostics.is_absolute():
                raise ValueError("training diagnostics must be an absolute path")
        return BaselineCommand(root.resolve(), diagnostics, tuple(args.dates or ()))
    if args.command == "research-selection":
        return SelectionCommand(
            ExternalPath(args.evidence_dir, project_root=project_root, option="--evidence-dir")
        )
    if args.command == "research-predictions":
        destination = ExternalPath(args.evidence_dir, project_root=project_root, option="--evidence-dir", writable=True)
        candidate = ExternalPath(args.candidate, project_root=project_root, option="--candidate")
        history = ExternalPath(args.history_root, project_root=project_root, option="--history-root")
        roots = (destination, candidate.parent, history, data_root.resolve())
        if (
            candidate != args.candidate or candidate.name != "company_published.sqlite3"
            or args.history_root != history or args.watch and args.output != "-"
            or any(_overlap(left, right) for i, left in enumerate(roots) for right in roots[i + 1:])
        ):
            raise ValueError("daily predictions require separate evidence, candidate, history and runtime roots")
        return DailyPredictionCommand(data_root.resolve(), candidate, history, destination)
    if args.command == "research-company-replay":
        scope = args.audit_population
        if args.capture_candidate is not None:
            if (
                args.audit_dates or scope is not None or args.verify_fallback is not None or args.prepare_outcomes is not None
                or args.audit_settlements or args.prepare_plan or args.signal or args.evaluate_outcomes
                or args.lock_predictions or args.check_predictions is not None
            ):
                raise ValueError("candidate capture cannot audit historical dates")
            destination = ExternalPath(args.evidence_dir, project_root=project_root, option="--output-dir")
            candidate = ExternalPath(args.capture_candidate, project_root=project_root, option="--capture-candidate")
            if (
                candidate != args.capture_candidate or candidate.name != "company_published.sqlite3"
                or _overlap(destination, candidate.parent) or _overlap(candidate, data_root.resolve())
            ):
                raise ValueError("capture needs an independent candidate publication")
            return CompanyCaptureCommand(data_root.resolve(), candidate, destination)
        plan = args.prepare_plan
        isolated = (
            plan is not None or args.prepare_outcomes is not None or args.audit_settlements or args.evaluate_outcomes
            or args.lock_predictions or args.check_predictions is not None
        )
        directory_option = "--artifact-dir" if isolated else "--evidence-dir"
        return CompanyReplayCommand(
            ExternalPath(args.evidence_dir, project_root=project_root, option=directory_option),
            tuple(args.audit_dates or ()),
            (ParseScoringProfile(scope[0]), Strategy(scope[1])) if scope is not None else None,
            fallback_adoption_sha256=args.verify_fallback,
            lock_predictions=args.lock_predictions,
            check_predictions=args.check_predictions,
            prepare_outcomes=args.prepare_outcomes,
            settlement_dates=tuple(args.audit_settlements or ()),
            prepare_plan=(ParseScoringProfile(plan[0]), Strategy(plan[1])) if plan else None,
            signals=tuple((date.fromisoformat(day), pin) for day, pin in args.signal or ()),
            evaluate_outcomes=(args.evaluate_outcomes[0], args.evaluate_outcomes[1]) if args.evaluate_outcomes else None,
        )
    if args.command in {"research-h1-capability", "research-data-qualification"}:
        from trader.training.domain.evaluation.h1_point_in_time import H1_SOURCE_CUTOFF

        if len(args.code) != 6 or not args.code.isascii() or not args.code.isdigit():
            raise ValueError("sample code must have six ASCII digits")
        if args.historical_anchor_date >= H1_SOURCE_CUTOFF:
            raise ValueError("historical anchor date exceeds source cutoff")
    if args.command == "research-h1-capability":
        return CapabilityCommand(
            args.h1_runtime_dir.expanduser().resolve(),
            ExternalPath(args.output_dir, project_root=project_root, option="--artifact-dir"),
            args.code,
            args.historical_anchor_date,
            _timeout(args.timeout_seconds),
        )
    if args.command == "research-data-qualification":
        return QualificationCommand(
            args.history_root.expanduser().resolve(),
            args.code,
            args.historical_anchor_date,
            _timeout(args.timeout_seconds),
        )
    if args.command == "research-industry-audit":
        if args.required_sample_codes <= 0 or args.tushare_access_points < 0:
            raise ValueError("industry sample count must be positive and access points non-negative")
        return IndustryAuditCommand(
            args.history_root.expanduser().resolve(), args.required_sample_codes, args.tushare_access_points
        )
    if args.command == "research-terminal-holdout":
        parent = ExternalPath(args.parent_dir, project_root=project_root, option="--parent-artifact-dir")
        evidence = ExternalPath(args.evidence_dir, project_root=project_root, option="--evidence-dir")
        if args.preflight:
            if _overlap(parent, evidence) or args.output != "-":
                raise ValueError("preflight requires separate inputs and stdout")
            return HoldoutCommand(parent, evidence, None, data_root)
        output = ExternalPath(args.output_dir, project_root=project_root, option="--output-dir")
        if any(_overlap(first, second) for first, second in ((parent, output), (parent, evidence), (evidence, output))):
            raise ValueError("terminal parent, evidence and output directories must be separate")
        return HoldoutCommand(parent, evidence, output, data_root)
    raise ValueError("unknown research evidence command")


def _timeout(value: float) -> float:
    if not math.isfinite(value) or not 0 < value <= 60:
        raise ValueError("supplier timeout must be finite and in (0,60]")
    return value


def RunResearchEvidence(
    args: argparse.Namespace, *, project_root: Path, data_root: Path, config_dir: Path, strategy_config_path: Path,
    sqlite_policy: SQLiteIoPolicy, cancel_requested: Callable[[], bool],
) -> int:

    from trader.bootstrap import ExecuteResearchEvidence
    from trader.training.entrypoints.research_evidence_projection import ProjectEvidenceResult

    output: Path | None = None
    try:
        if args.output != "-":
            output = ExternalPath(Path(args.output), project_root=project_root, option="--output")
        include_details = args.command == "research-industry-audit" and args.include_details
        if include_details and output is None:
            raise ValueError("--include-details requires an external --output path")
        command = ParseEvidenceCommand(args, project_root=project_root, data_root=data_root)
        if isinstance(command, (CompanyCaptureCommand, DailyPredictionCommand)) and (
            Path(args.config).expanduser().resolve() != config_dir / "runtime.json"
            or strategy_config_path != config_dir / "strategy.json"
        ):
            from trader.training.application.company_replay import CompanyCaptureError

            raise CompanyCaptureError("candidate_capture_configuration_mismatch")
        _validate_output_separation(command, output)
        runtime = (data_root.resolve(), config_dir.resolve(), strategy_config_path.resolve())
        writers = (CapabilityCommand, CompanyCaptureCommand, DailyPredictionCommand, HoldoutCommand)
        artifacts = command.output_dir if isinstance(command, writers) else None
        if isinstance(command, CompanyReplayCommand) and (
            command.prepare_outcomes is not None or command.prepare_plan is not None
            or command.settlement_dates or command.evaluate_outcomes is not None or command.prediction_diagnostic
        ):
            artifacts = command.evidence_dir
        for destination in (output, artifacts):
            if destination is not None and any(_overlap(root, destination) for root in runtime):
                raise ValueError("research output overlaps runtime files")
        with ExitStack() as resources:
            if isinstance(command, DailyPredictionCommand):
                from trader.training.infra.research.prediction_journal import PredictionJournalLock

                resources.enter_context(PredictionJournalLock(command.output_dir))
            require_new = isinstance(command, (IndustryAuditCommand, QualificationCommand, *writers))
            if isinstance(command, CompanyReplayCommand) and artifacts is not None:
                require_new = True
            if output is not None:
                from trader.training.infra.research.selection_reports import ReserveResearchSummary

                resources.enter_context(ReserveResearchSummary(output, require_new=require_new))
            while True:
                report = ExecuteResearchEvidence(
                    command, config_dir=config_dir, strategy_config_path=strategy_config_path,
                    sqlite_policy=sqlite_policy, cancel_requested=cancel_requested,
                )
                if not isinstance(command, DailyPredictionCommand) or not args.watch:
                    break
                _write(ProjectEvidenceResult(report)[0], None)
                until = time.monotonic() + 300
                while (remaining := until - time.monotonic()) > 0:
                    if cancel_requested():
                        return 130
                    time.sleep(min(remaining, 0.5))
            payload, exit_code = ProjectEvidenceResult(report, include_details=include_details)
            if output is None or require_new:
                _write(payload, output)
            elif isinstance(command, (DailyStudyCommand, ReturnStudyCommand)):
                from trader.training.infra.research.selection_reports import PublishStudyReport

                PublishStudyReport(output, payload)
            else:
                from trader.training.infra.research.selection_reports import PublishSelectionReport

                PublishSelectionReport(output, payload)
        return exit_code
    except (OSError, RuntimeError, TypeError, ValueError, HttpError) as exc:
        from trader.training.application.terminal_holdout_execution import ResearchCancelledError
        _schema, status = COMMAND_SCHEMAS[args.command]
        payload = {
            "status": "cancelled" if isinstance(exc, ResearchCancelledError) else status,
            "error_code": _error_code(exc, args.command),
            "production_authority": False,
        }
        if args.command == "research-industry-audit":
            payload["training_authority"] = False
        # Never retry a failed report write against the same destination.
        _write(payload, None)
        return 130 if isinstance(exc, ResearchCancelledError) else 2


def _validate_output_separation(command: ResearchEvidenceCommand, summary: Path | None) -> None:
    roots: tuple[Path, ...]
    if isinstance(command, DailyPredictionCommand):
        roots = (command.output_dir, command.candidate.parent, command.history_root)
    elif isinstance(command, CompanyCaptureCommand):
        roots = (command.output_dir, command.candidate.parent)
    elif isinstance(command, CapabilityCommand):
        roots = (command.runtime_dir, command.output_dir)
        if _overlap(command.runtime_dir, command.output_dir):
            raise ValueError("H1 input and output directories must be separate")
    elif isinstance(command, HoldoutCommand):
        roots = (command.parent_dir, command.evidence_dir, command.data_root)
        if command.output_dir is not None:
            roots += (command.output_dir,)
    elif isinstance(command, (BaselineCommand, DailyStudyCommand)):
        roots = (command.evidence_dir,)
        if command.diagnostics is not None:
            roots += (command.diagnostics.resolve(),)
    elif isinstance(command, (SelectionCommand, CompanyReplayCommand, ReturnStudyCommand)):
        roots = (command.evidence_dir,)
    else:
        roots = (command.history_root,)
    if summary is not None and any(_overlap(summary, root) for root in roots):
        raise ValueError("summary output must be separate from evidence directories")


def _overlap(first: Path, second: Path) -> bool:
    return first == second or first in second.parents or second in first.parents


def _write(payload: dict[str, object], output: Path | None) -> None:
    rendered = json.dumps(payload, ensure_ascii=False, sort_keys=True, allow_nan=False, indent=2) + "\n"
    if output is None:
        print(rendered, end="", flush=True)
    else:
        from trader.infra.serialization.sealing import PublishImmutable
        from trader.training.infra.research.selection_reports import SelectionReportConflictError

        if not PublishImmutable(output, rendered):
            raise SelectionReportConflictError("research summary already exists")


def _error_code(exc: BaseException, command: str) -> str:
    from trader.infra.process_lock import ProcessLockError
    from trader.training.application.company_replay import CompanyCaptureError
    from trader.training.application.terminal_holdout_execution import (
        ResearchCancelledError,
        TerminalHoldoutAlreadyOpenedError,
    )
    from trader.training.domain.evaluation.research_registration import ResearchNotReadyError
    from trader.training.infra.research.selection_reports import (
        SelectionReportConflictError,
        StudyReportBudgetExceededError,
    )

    if isinstance(exc, CompanyCaptureError):
        return str(exc)
    if command == "research-returns" and isinstance(exc, ValueError) and str(exc) in {
        "return_roster_conflict", "return_snapshot_invalid", "return_daily_maturity_invalid",
        "study_daily_evidence_changed", "study_company_publication_changed", "study_price_publication_changed",
        "return_history_order_invalid", "return_trial_pool_mismatch", "return_outcome_invalid",
    }:
        return str(exc)
    if isinstance(exc, StudyReportBudgetExceededError):
        return "study_report_budget_exceeded"
    if isinstance(exc, ResearchCancelledError):
        return "research_cancelled"
    if command == "research-predictions" and isinstance(exc, ProcessLockError):
        return "prediction_journal_busy"
    if isinstance(exc, ResearchNotReadyError):
        return str(exc)
    if isinstance(exc, TerminalHoldoutAlreadyOpenedError):
        return "terminal_holdout_already_opened"
    if isinstance(exc, HttpTimeout):
        return "source_timeout"
    if isinstance(exc, HttpError):
        return "source_request_failed"
    if isinstance(exc, OSError):
        return "artifact_io_failed"
    if command == "research-industry-audit" and any(word in str(exc).lower() for word in ("manifest", "partition")):
        return "daily_archive_invalid"
    if isinstance(exc, RuntimeError) and command in {
        "research-h1-capability",
        "research-terminal-holdout",
        "research-selection",
        "research-company-replay",
    }:
        return "artifact_conflict"
    if isinstance(exc, SelectionReportConflictError):
        return "artifact_conflict"
    return {
        "research-heat": "invalid_study_evidence",
        "research-models": "invalid_study_evidence",
        "research-returns": "invalid_return_study_evidence",
        "research-factors": "invalid_study_evidence",
        "research-baseline": "invalid_baseline_evidence",
        "research-h1-capability": "invalid_capability_evidence",
        "research-data-qualification": "invalid_qualification_evidence",
        "research-industry-audit": "invalid_industry_evidence",
        "research-terminal-holdout": "invalid_parent_artifacts",
        "research-selection": "invalid_selection_evidence",
        "research-company-replay": "invalid_company_replay_evidence",
        "research-predictions": "invalid_prediction_evidence",
    }[command]
