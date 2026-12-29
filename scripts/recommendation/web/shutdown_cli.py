"""Select observation of an explicit Linux process or launch an isolated owned child."""

from __future__ import annotations

import argparse
import errno
import math
from pathlib import Path

from scripts.core.contracts import ToolOutcome
from scripts.recommendation.web.shutdown import ObserveShutdown, ShutdownObservationError, ShutdownObservationOptions
from trader.infra.linux_process import LinuxProcessCapabilityError
from trader.recommendation.domain.scoring.profile_selection import ParseProfileSelection
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS


def BuildParser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--pid", type=int, help="exact target PID; never a process name or group")
    parser.add_argument("--birth-ticks", type=int, help="expected /proc PID stat birth identity")
    parser.add_argument("--launch-run", action="store_true", help="explicitly own a new run.sh child and verify its real exit status")
    parser.add_argument("--runtime-config", type=Path, help="explicit configuration for the owned run.sh child")
    parser.add_argument("--profiles", type=ParseProfileSelection, default=SCORING_PROFILE_IDS, help="owned run profiles; defaults to all four")
    parser.add_argument("--trigger", choices=("serving", "acquisition", "model", "publication", "frozen"), default="acquisition")
    parser.add_argument("--startup-seconds", type=float, default=600, help="bounded readiness/trigger wait, at most 900 seconds")
    parser.add_argument("--shutdown-log", required=True, type=Path, help="existing regular stderr/log file containing this server's shutdown events")
    parser.add_argument("--observation-seconds", type=float, default=40.0, help="bounded pidfd observation, at most 60 seconds; does not change the 30-second gate")
    parser.add_argument("--send-sigterm", action="store_true", help="explicitly send one SIGTERM to this identity; default only observes and never signals or force-kills it")
    return parser


def Run(action_identity: str, arguments: list[str]) -> ToolOutcome:
    if action_identity != "shutdown":
        raise ValueError("unsupported shutdown observation action")
    parser = BuildParser()
    args = parser.parse_args(arguments)
    if args.launch_run:
        if args.pid is not None or args.birth_ticks is not None or not args.send_sigterm or args.runtime_config is None:
            parser.error("--launch-run requires --runtime-config and --send-sigterm, without external PID options")
        from scripts.recommendation.web.shutdown_runtime import OwnedShutdownOptions, ObserveOwnedRuntimeShutdown

        return ObserveOwnedRuntimeShutdown(OwnedShutdownOptions(
            args.runtime_config.resolve(), args.shutdown_log.resolve(), args.trigger,
            args.startup_seconds, args.observation_seconds,
            profiles=args.profiles,
        ))
    if args.runtime_config is not None:
        parser.error("--runtime-config requires --launch-run")
    if args.pid is None or args.birth_ticks is None or args.pid <= 0 or args.birth_ticks < 0:
        parser.error("--pid must be positive and --birth-ticks nonnegative")
    if not math.isfinite(args.observation_seconds) or not 0 < args.observation_seconds <= 60:
        parser.error("--observation-seconds must be within (0, 60]")
    options = ShutdownObservationOptions(
        args.pid, args.birth_ticks, args.shutdown_log.expanduser().resolve(),
        args.observation_seconds, args.send_sigterm,
    )
    try:
        return ObserveShutdown(options)
    except ShutdownObservationError as exc:
        return _failure(options, exc.code)
    except LinuxProcessCapabilityError as exc:
        return _failure(options, str(exc), category="unsupported")
    except OSError as exc:
        category = {
            errno.ENOSYS: "unsupported", errno.EPERM: "permission_denied", errno.EACCES: "permission_denied",
            errno.ESRCH: "target_exited",
        }.get(exc.errno, "os_error") if exc.errno is not None else "os_error"
        return _failure(options, "shutdown_observation_" + category, category=category, error_number=exc.errno)


def _failure(
    options: ShutdownObservationOptions, code: str, *, category: str = "invalid_observation",
    error_number: int | None = None,
) -> ToolOutcome:
    return ToolOutcome(1, {
        "status": "failed",
        "summary": {"read_only": not options.send_sigterm, "runtime_shutdown_acceptance": False,
                    "failure_category": category, "failure_errno": error_number},
        "findings": [code],
    })
