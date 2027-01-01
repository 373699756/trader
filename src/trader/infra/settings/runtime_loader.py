"""Runtime settings construction and validation."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import warnings
from collections.abc import Mapping
from pathlib import Path

from trader.infra.settings.credentials import CREDENTIAL_FILE_NAME, ReadCredentialFile
from trader.infra.settings.data_paths import DataPaths
from trader.infra.settings.disk_medium import ParseDiskMedium
from trader.infra.settings.execution import ParseExecutionSettings
from trader.infra.settings.market_policy import (
    ParseCachePolicy as _parse_cache_policy,
)
from trader.infra.settings.market_policy import (
    ParsePerformanceBudgets as _parse_performance_budgets,
)
from trader.infra.settings.models import (
    ApiSettings,
    CompanyPreloadSettings,
    DeepSeekAdaptiveSettings,
    DeepSeekSettings,
    GptSettings,
    HistoryPreloadSettings,
    MarketDataSettings,
    MarketSessionSettings,
    PipelineSettings,
    RuntimeSettings,
    ServerSettings,
    TushareSettings,
)
from trader.infra.settings.parser import (
    Boolean as _boolean,
)
from trader.infra.settings.parser import (
    ConfigurationError,
)
from trader.infra.settings.parser import (
    EnvironmentInteger as _environment_integer,
)
from trader.infra.settings.parser import (
    InferProjectRoot as _infer_project_root,
)
from trader.infra.settings.parser import (
    Integer as _integer,
)
from trader.infra.settings.parser import (
    IntegerMapping as _integer_mapping,
)
from trader.infra.settings.parser import (
    Number as _number,
)
from trader.infra.settings.parser import ReadConfigSections as _read_config_sections
from trader.infra.settings.parser import (
    ReadJsonObject as _read_json_object,
)
from trader.infra.settings.parser import (
    RequireExactKeys as _require_exact_keys,
)
from trader.infra.settings.parser import (
    RequireMapping as _mapping,
)
from trader.infra.settings.parser import (
    ResolveConfigPath as _resolve_config_path,
)
from trader.infra.settings.parser import (
    ResolveProjectPath as _resolve_project_path,
)
from trader.infra.settings.parser import (
    Text as _text,
)
from trader.infra.settings.sqlite_policy import ParseSQLiteSettings


def LoadRuntimeSettings(config_path: str | os.PathLike[str], *, offline: bool = False) -> RuntimeSettings:
    """Offline replay uses only captured configuration, without host overrides or credentials."""
    path = Path(config_path).expanduser().resolve()
    raw = _read_config_sections(
        path,
        {"runtime_dir", "data_dir", "strategy_config", "long_watchlist", "default_server_profiles", "default_training_profiles"},
        {
            "delivery.json": {"server", "api"},
            "scheduler.json": {"pipeline", "gpt"},
            "market_data.json": {"market_data"},
            "performance.json": {"performance_budgets"},
            "sqlite.json": {"sqlite_policy"},
            "deepseek.json": {"deepseek"},
        },
        label="runtime",
        optional_root_keys=frozenset({"disk_medium"}),
    )
    raw.setdefault("disk_medium", None)
    cache_sections = _read_json_object(path.parent / "cache.json")
    _require_exact_keys(cache_sections, {"cache_policy"}, "cache")
    market_section = _mapping(raw, "market_data")
    if "cache_policy" in market_section:
        raise ConfigurationError("market_data.cache_policy belongs only in cache.json")
    raw["market_data"] = {**market_section, "cache_policy": cache_sections["cache_policy"]}
    _require_exact_keys(
        raw,
        {
            "runtime_dir",
            "default_server_profiles",
            "default_training_profiles",
            "data_dir",
            "strategy_config",
            "long_watchlist",
            "server",
            "pipeline",
            "market_data",
            "performance_budgets",
            "sqlite_policy",
            "deepseek",
            "gpt",
            "api",
            "disk_medium",
        },
        "runtime",
    )
    config_dir = path.parent
    project_root = _infer_project_root(config_dir)
    server_raw = _mapping(raw, "server")
    pipeline_raw = _mapping(raw, "pipeline")
    market_raw = _mapping(raw, "market_data")
    performance_raw = _mapping(raw, "performance_budgets")
    sqlite_policy_raw = _mapping(raw, "sqlite_policy")
    deepseek_raw = _mapping(raw, "deepseek")
    deepseek_adaptive_raw = _mapping(deepseek_raw, "adaptive")
    api_raw = _mapping(raw, "api")
    _require_exact_keys(
        server_raw,
        {"host", "port", "debug", "use_reloader", "allow_insecure_non_loopback"},
        "server",
    )
    pipeline_keys = {
        "market_sessions",
        "event_queue_size",
        "priority_queue_size",
        "executors",
        "round_timeout_seconds",
        "shutdown_timeout_seconds",
        "long_quote_max_age_seconds",
        "history_preload",
        "company_preload",
        "cadence_seconds",
        "publish_heartbeat_seconds",
    }
    _require_exact_keys(pipeline_raw, pipeline_keys, "pipeline")
    preload_raw = _mapping(pipeline_raw, "history_preload")
    _require_exact_keys(preload_raw, {"warn_after_seconds"}, "pipeline.history_preload")
    company_preload_raw = _mapping(pipeline_raw, "company_preload")
    _require_exact_keys(company_preload_raw, {"timeout_seconds", "publication_attempts"}, "pipeline.company_preload")
    market_keys = {
        "eastmoney_timeout_seconds",
        "candidate_timeout_seconds",
        "minimum_market_rows",
        "single_flight",
        "circuit_breaker_failures",
        "circuit_breaker_seconds",
        "source_contracts",
        "tushare",
        "cache_policy",
    }
    market_keys.update({"sina_timeout_seconds", "full_market_primary_timeout_seconds", "full_market_quote_attempts"})
    _require_exact_keys(market_raw, market_keys, "market_data")
    _require_exact_keys(
        deepseek_raw,
        {
            "enabled",
            "base_url",
            "model",
            "timeout_seconds",
            "batch_size",
            "max_tokens",
            "daily_hard_limit",
            "strategy_limits",
            "stage_targets",
            "stage_limits",
            "adaptive",
        },
        "deepseek",
    )
    _require_exact_keys(
        deepseek_adaptive_raw,
        {
            "consecutive_failure_limit",
            "rolling_window",
            "minimum_application_ratio",
            "healthy_application_ratio",
            "healthy_batch_count",
            "cooldown_seconds",
        },
        "deepseek.adaptive",
    )
    _require_exact_keys(
        api_raw,
        {
            "default_top_n",
            "maximum_top_n",
            "sse_history_size",
            "sse_client_queue_size",
            "sse_max_clients",
            "web_snapshot_retention_seconds",
        },
        "api",
    )

    host = _text(server_raw, "host")
    port = _integer(server_raw, "port", minimum=1, maximum=65535)
    if not offline:
        host = os.environ.get("TRADER_HOST", host)
        port = _environment_integer("TRADER_PORT", port)
    runtime_dir = _resolve_project_path(project_root, _text(raw, "runtime_dir"))
    data_paths = DataPaths(_resolve_project_path(project_root, _text(raw, "data_dir")))
    strategy_config_path = _resolve_config_path(config_dir, _text(raw, "strategy_config"))
    long_watchlist_path = _resolve_config_path(config_dir, _text(raw, "long_watchlist"))
    if _boolean(deepseek_raw, "enabled"):
        warnings.warn("DeepSeek is disabled, no outbound requests are supported", RuntimeWarning, stacklevel=2)

    cadence_seconds = _nested_positive_number_mapping(
        pipeline_raw,
        "cadence_seconds",
    )
    # Startup timing warnings do not change feature or sample semantics.
    settings = RuntimeSettings(
        config_version=_configuration_identity(
            "runtime",
            {
                **{key: value for key, value in raw.items() if key != "sqlite_policy"},
                "pipeline": {key: value for key, value in pipeline_raw.items() if key != "history_preload"},
            },
        ),
        config_path=path,
        default_server_profiles=_text(raw, "default_server_profiles"),
        default_training_profiles=_text(raw, "default_training_profiles"),
        disk_medium=ParseDiskMedium(raw["disk_medium"]),
        project_root=project_root,
        runtime_dir=runtime_dir,
        data_paths=data_paths,
        strategy_config_path=strategy_config_path,
        long_watchlist_path=long_watchlist_path,
        server=ServerSettings(
            host=host,
            port=port,
            debug=_boolean(server_raw, "debug"),
            use_reloader=_boolean(server_raw, "use_reloader"),
            allow_insecure_non_loopback=_boolean(server_raw, "allow_insecure_non_loopback"),
        ),
        pipeline=PipelineSettings(
            market_sessions=_parse_market_sessions(_mapping(pipeline_raw, "market_sessions")),
            event_queue_size=_integer(pipeline_raw, "event_queue_size", minimum=1),
            priority_queue_size=_integer(pipeline_raw, "priority_queue_size", minimum=1),
            executors=ParseExecutionSettings(_mapping(pipeline_raw, "executors")),
            round_timeout_seconds=_number(
                pipeline_raw, "round_timeout_seconds", minimum=0.1, maximum=180.0
            ),
            shutdown_timeout_seconds=_number(pipeline_raw, "shutdown_timeout_seconds", minimum=0.1),
            history_preload=HistoryPreloadSettings(
                warn_after_seconds=_number(preload_raw, "warn_after_seconds", minimum=0.001, maximum=3600),
            ),
            company_preload=CompanyPreloadSettings(
                timeout_seconds=_number(company_preload_raw, "timeout_seconds", minimum=0.001, maximum=3600),
                publication_attempts=_integer(company_preload_raw, "publication_attempts", minimum=1, maximum=10),
            ),
            long_quote_max_age_seconds=_number(pipeline_raw, "long_quote_max_age_seconds", minimum=0.001),
            cadence_seconds=cadence_seconds,
            publish_heartbeat_seconds=_integer(pipeline_raw, "publish_heartbeat_seconds", minimum=1),
        ),
        market_data=MarketDataSettings(
            eastmoney_timeout_seconds=_number(market_raw, "eastmoney_timeout_seconds", minimum=0.1),
            sina_timeout_seconds=_number(market_raw, "sina_timeout_seconds", minimum=0.1),
            full_market_primary_timeout_seconds=_number(
                market_raw,
                "full_market_primary_timeout_seconds",
                minimum=0.05,
                maximum=120.0,
            ),
            candidate_timeout_seconds=_number(market_raw, "candidate_timeout_seconds", minimum=0.1),
            full_market_quote_attempts=_integer(market_raw, "full_market_quote_attempts", minimum=1, maximum=5),
            minimum_market_rows=_integer(market_raw, "minimum_market_rows", minimum=1),
            single_flight=_boolean(market_raw, "single_flight"),
            circuit_breaker_failures=_integer(market_raw, "circuit_breaker_failures", minimum=1),
            circuit_breaker_seconds=_integer(market_raw, "circuit_breaker_seconds", minimum=1),
            source_contracts=_text_mapping(market_raw, "source_contracts"),
            tushare=_parse_tushare_settings(_mapping(market_raw, "tushare"), project_root, offline=offline),
            cache_policy=_parse_cache_policy(_mapping(market_raw, "cache_policy")),
        ),
        performance_budgets=_parse_performance_budgets(performance_raw),
        sqlite_policy=ParseSQLiteSettings(sqlite_policy_raw),
        gpt=_parse_gpt_settings(_mapping(raw, "gpt"), project_root, offline=offline),
        deepseek=DeepSeekSettings(
            enabled=False,
            base_url=_text(deepseek_raw, "base_url").rstrip("/"),
            model=_text(deepseek_raw, "model"),
            timeout_seconds=_number(deepseek_raw, "timeout_seconds", minimum=0.1),
            batch_size=_integer(deepseek_raw, "batch_size", minimum=1, maximum=8),
            max_tokens=_integer(deepseek_raw, "max_tokens", minimum=64),
            daily_hard_limit=_integer(deepseek_raw, "daily_hard_limit", minimum=0, maximum=168),
            strategy_limits=_integer_mapping(deepseek_raw, "strategy_limits", minimum=0),
            stage_targets=_integer_mapping(deepseek_raw, "stage_targets", minimum=0),
            stage_limits=_integer_mapping(deepseek_raw, "stage_limits", minimum=0),
            adaptive=DeepSeekAdaptiveSettings(
                consecutive_failure_limit=_integer(
                    deepseek_adaptive_raw,
                    "consecutive_failure_limit",
                    minimum=1,
                ),
                rolling_window=_integer(deepseek_adaptive_raw, "rolling_window", minimum=1),
                minimum_application_ratio=_number(
                    deepseek_adaptive_raw,
                    "minimum_application_ratio",
                    minimum=0.0,
                    maximum=1.0,
                ),
                healthy_application_ratio=_number(
                    deepseek_adaptive_raw,
                    "healthy_application_ratio",
                    minimum=0.0,
                    maximum=1.0,
                ),
                healthy_batch_count=_integer(deepseek_adaptive_raw, "healthy_batch_count", minimum=1),
                cooldown_seconds=_integer(deepseek_adaptive_raw, "cooldown_seconds", minimum=1),
            ),
        ),
        api=ApiSettings(
            default_top_n=_integer(api_raw, "default_top_n", minimum=0),
            maximum_top_n=_integer(api_raw, "maximum_top_n", minimum=0, maximum=18),
            sse_history_size=_integer(api_raw, "sse_history_size", minimum=1),
            sse_client_queue_size=_integer(api_raw, "sse_client_queue_size", minimum=1),
            sse_max_clients=_integer(api_raw, "sse_max_clients", minimum=1, maximum=256),
            web_snapshot_retention_seconds=_number(
                api_raw,
                "web_snapshot_retention_seconds",
                minimum=0.001,
            ),
        ),
    )
    _validate_runtime_settings(settings)
    return settings


def _parse_market_sessions(raw: Mapping[str, object]) -> MarketSessionSettings:
    keys = ("morning_open", "morning_close", "afternoon_open", "afternoon_close")
    _require_exact_keys(raw, set(keys), "pipeline.market_sessions")
    minutes: list[int] = []
    for key in keys:
        value = _text(raw, key)
        if re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value) is None:
            raise ConfigurationError(f"pipeline.market_sessions.{key} must use HH:MM")
        hour, minute = value.split(":")
        minutes.append(int(hour) * 60 + int(minute))
    morning_open, morning_close, afternoon_open, afternoon_close = minutes
    if not 0 <= morning_open < morning_close < afternoon_open < afternoon_close <= 900:
        raise ConfigurationError("pipeline.market_sessions must be ordered and end no later than 15:00")
    return MarketSessionSettings(morning_open, morning_close, afternoon_open, afternoon_close)


def _parse_gpt_settings(raw: Mapping[str, object], project_root: Path, *, offline: bool) -> GptSettings:
    _require_exact_keys(raw, {"enabled", "timeout_seconds"}, "gpt")
    enabled = _boolean(raw, "enabled")
    timeout = _number(raw, "timeout_seconds", minimum=0.1, maximum=180)
    if offline or not enabled:
        return GptSettings(enabled, timeout, "offline" if offline else "disabled", "")
    key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not key:
        path = project_root / CREDENTIAL_FILE_NAME
        try:
            if path.exists():
                key = ReadCredentialFile(path, label="OpenAI API key", key="OPENAI_API_KEY")
        except (ConfigurationError, OSError):
            return GptSettings(enabled, timeout, "credential_invalid", "")
    if not key:
        return GptSettings(enabled, timeout, "credential_missing", "")
    if len(key) > 4096 or not key.isascii() or not key.isprintable() or " " in key:
        return GptSettings(enabled, timeout, "credential_invalid", "")
    return GptSettings(enabled, timeout, "", key)


def _load_tushare_token(project_root: Path, configured_file: str) -> tuple[str, Path | None]:
    environment_token = os.environ.get("TUSHARE_TOKEN", "").strip()
    if environment_token:
        return environment_token, None
    environment_path = os.environ.get("TUSHARE_TOKEN_FILE", "").strip()
    selected_path = environment_path or configured_file.strip()
    if not selected_path:
        return "", None
    token_path = Path(selected_path).expanduser()
    if not token_path.is_absolute():
        token_path = project_root / token_path
    token_path = token_path.resolve()
    if not token_path.exists():
        if environment_path:
            raise ConfigurationError("TUSHARE_TOKEN_FILE does not exist")
        return "", token_path
    try:
        value = ReadCredentialFile(token_path, label="Tushare token", key="TUSHARE_TOKEN")
    except ConfigurationError:
        if environment_path or token_path.name != CREDENTIAL_FILE_NAME:
            raise
        warnings.warn("Tushare unavailable: shared credential file invalid", RuntimeWarning, stacklevel=2)
        return "", token_path
    if not value and (environment_path or token_path.name != CREDENTIAL_FILE_NAME):
        raise ConfigurationError("Tushare token file does not contain TUSHARE_TOKEN")
    return value, token_path


def _parse_tushare_settings(raw: Mapping[str, object], project_root: Path, *, offline: bool) -> TushareSettings:
    _require_exact_keys(raw, {"enabled", "points", "timeout_seconds", "token_file"}, "market_data.tushare")
    timeout = _number(raw, "timeout_seconds", minimum=0.1, maximum=8.0)
    token_file = _text(raw, "token_file")
    token, resolved_token_file = ("", None) if offline else _load_tushare_token(project_root, token_file)
    return TushareSettings(
        enabled=_boolean(raw, "enabled"),
        points=_integer(raw, "points", minimum=120),
        timeout_seconds=timeout,
        token_file=resolved_token_file,
        token=token,
    )


def _text_mapping(raw: Mapping[str, object], key: str) -> dict[str, str]:
    values = _mapping(raw, key)
    result = {str(name): _text(values, str(name)) for name in values}
    expected = {"eastmoney", "sina", "tencent", "tushare"}
    if set(result) != expected:
        raise ConfigurationError("market_data.source_contracts must define all five sources")
    return result


def _configuration_identity(label: str, raw: Mapping[str, object]) -> str:
    try:
        payload = json.dumps(raw, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except ValueError as exc:
        raise ConfigurationError(f"{label} configuration numbers must be finite") from exc
    return f"{label}_sha256_{hashlib.sha256(payload.encode('utf-8')).hexdigest()[:20]}"


def _validate_runtime_settings(settings: RuntimeSettings) -> None:
    _validate_cadence_settings(settings.pipeline.cadence_seconds)
    _validate_pipeline_runtime(settings)
    _validate_deepseek_runtime(settings)


def _validate_pipeline_runtime(settings: RuntimeSettings) -> None:
    if settings.pipeline.priority_queue_size >= settings.pipeline.event_queue_size:
        raise ConfigurationError("priority_queue_size must be smaller than event_queue_size")
    if settings.api.default_top_n > settings.api.maximum_top_n:
        raise ConfigurationError("default_top_n cannot exceed maximum_top_n")
    if not settings.market_data.single_flight:
        raise ConfigurationError("market_data.single_flight must remain enabled")
    if settings.market_data.cache_policy.total_bytes != settings.performance_budgets.memory.cache_logical_bytes:
        raise ConfigurationError("cache logical and performance logical byte budgets must match")
    cadence_tasks = {
        policy.cadence_task
        for policy in settings.market_data.cache_policy.datasets.values()
        if policy.cadence_task is not None
    }
    if not cadence_tasks.issubset(settings.pipeline.cadence_seconds):
        raise ConfigurationError("cache cadence tasks must reference configured pipeline tasks")


def _validate_deepseek_runtime(settings: RuntimeSettings) -> None:
    _validate_deepseek_identity(settings.deepseek)
    _validate_deepseek_allocation(settings.deepseek)
    _validate_deepseek_adaptive(settings.deepseek)


def _validate_deepseek_identity(deepseek: DeepSeekSettings) -> None:
    if deepseek.daily_hard_limit != 168:
        raise ConfigurationError("DeepSeek daily hard limit must remain fixed at 168")
    if deepseek.base_url != "https://api.deepseek.com":
        raise ConfigurationError("DeepSeek base_url must use the official https://api.deepseek.com endpoint")
    if deepseek.model != "deepseek-v4-flash":
        raise ConfigurationError("DeepSeek primary model must be deepseek-v4-flash")
    if deepseek.batch_size != 4:
        raise ConfigurationError("DeepSeek primary batch size must remain fixed at 4")
    if deepseek.timeout_seconds != 20.0:
        raise ConfigurationError("DeepSeek timeout must remain fixed at 20 seconds")


def _validate_deepseek_allocation(deepseek: DeepSeekSettings) -> None:
    required_buckets = {"tomorrow", "d25", "shared_preheat", "emergency"}
    if set(deepseek.strategy_limits) != required_buckets:
        raise ConfigurationError("DeepSeek strategy limits must define tomorrow, d25, shared_preheat and emergency")
    expected_strategy_limits = {
        "tomorrow": 38,
        "d25": 16,
        "shared_preheat": 4,
        "emergency": 5,
    }
    if dict(deepseek.strategy_limits) != expected_strategy_limits:
        raise ConfigurationError("DeepSeek strategy limits must match the section 11 allocation")
    expected_stage_targets = {
        "shared_preheat": 2,
        "tomorrow_morning": 6,
        "tomorrow_afternoon": 10,
        "tomorrow_final": 5,
        "d25_morning": 2,
        "d25_afternoon": 4,
        "d25_final": 2,
        "emergency": 0,
    }
    expected_stage_limits = {
        "shared_preheat": 4,
        "tomorrow_morning": 10,
        "tomorrow_afternoon": 18,
        "tomorrow_final": 10,
        "d25_morning": 4,
        "d25_afternoon": 8,
        "d25_final": 4,
        "emergency": 5,
    }
    if dict(deepseek.stage_targets) != expected_stage_targets:
        raise ConfigurationError("DeepSeek stage targets must match the section 11 allocation")
    if dict(deepseek.stage_limits) != expected_stage_limits:
        raise ConfigurationError("DeepSeek stage limits must match the section 11 allocation")
    if sum(deepseek.stage_targets.values()) != 31:
        raise ConfigurationError("DeepSeek normal stage targets must total 31")
    if sum(value for key, value in deepseek.stage_limits.items() if key != "emergency") != 58:
        raise ConfigurationError("DeepSeek normal stage limits must total 58")
    if sum(deepseek.stage_limits.values()) != sum(deepseek.strategy_limits.values()):
        raise ConfigurationError("DeepSeek stage and strategy envelopes must match")


def _validate_deepseek_adaptive(deepseek: DeepSeekSettings) -> None:
    adaptive = deepseek.adaptive
    if adaptive.healthy_application_ratio < adaptive.minimum_application_ratio:
        raise ConfigurationError("DeepSeek healthy application ratio must not be below the minimum ratio")
    if adaptive.healthy_batch_count > adaptive.rolling_window:
        raise ConfigurationError("DeepSeek healthy batch count must fit the rolling window")


def _nested_positive_number_mapping(
    raw: Mapping[str, object],
    key: str,
) -> dict[str, Mapping[str, float]]:
    values = _mapping(raw, key)
    result: dict[str, Mapping[str, float]] = {}
    for task, task_raw in values.items():
        if not isinstance(task, str) or not isinstance(task_raw, dict) or not task_raw:
            raise ConfigurationError(f"{key} must contain non-empty task objects")
        intervals: dict[str, float] = {}
        for band, value in task_raw.items():
            if not isinstance(band, str) or not isinstance(value, (int, float)) or isinstance(value, bool):
                raise ConfigurationError(f"{key}.{task} must contain numeric intervals")
            interval = float(value)
            if not math.isfinite(interval) or interval <= 0.0:
                raise ConfigurationError(f"{key}.{task}.{band} must be a positive finite interval")
            intervals[band] = interval
        result[task] = intervals
    return result


def _validate_cadence_settings(
    cadence: Mapping[str, Mapping[str, float]],
) -> None:
    expected = {
        "full_market": {"before_close"},
        "candidate_quotes": {"before_close"},
        "topk_quotes": {"before_close", "after_close"},
        "long_quotes": {"before_close", "after_close"},
        "score": {"before_close"},
        "intraday_tail": {"afternoon", "final_review"},
        "industry_heat": {"warmup", "morning", "afternoon", "final_review"},
    }
    if set(cadence) != set(expected) or any(set(cadence[task]) != bands for task, bands in expected.items()):
        raise ConfigurationError("pipeline cadence_seconds must define the complete task and phase set")
