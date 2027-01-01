"""Immutable public actions and private worker allowlisting."""
from __future__ import annotations

from typing import Literal, NamedTuple

from scripts.core.paths import PROJECT_ROOT


class ToolDefinition(NamedTuple):
    identity: str
    business: str
    module: str
    action: str
    worker: str | None = None
    handler_package: str | None = None
    execution: Literal["subprocess", "foreground"] = "subprocess"
    foreground_handler: str | None = None
    reporter: str | None = None
    local_readiness: bool = False
    stdout_report_format: Literal["json", "text"] = "json"
    supports_text: bool = False
    worker_output_kind: Literal["json", "text", "tool"] = "json"
    protected_file_options: tuple[str, ...] = ()
    protected_directory_options: tuple[str, ...] = ()
    reserved_siblings: tuple[tuple[str, str], ...] = ()
    effects: tuple[str, ...] = ("read_only",)
    native_timeout_seconds: int | None = None

    def projection(self) -> dict[str, str]:
        return {"business": self.business, "module": self.module, "action": self.action}


_REPACK_SIBLINGS = tuple(
    (option, sibling)
    for option in ("--source", "--target")
    for sibling in ("history-before-repack", "history-repack-state.json", "history-repack-activation.json")
)


TOOLS = (
    ToolDefinition('disk', 'infra', 'disk', 'profile', None, 'scripts.infra.disk', 'subprocess', None, reporter='scripts.infra.disk.reporting'),
    ToolDefinition(
        'shared-preview', 'infra', 'shared', 'preview', worker='scripts.infra.shared_preview',
        protected_directory_options=('--shared-root', '--previous-root'),
        effects=('read_isolated_shared_files', 'temporary_model_copy', 'optional_isolated_manifest_write'),
        native_timeout_seconds=600,
    ),
    ToolDefinition('snapshot', 'recommendation', 'pipeline', 'snapshot', None, 'scripts.recommendation.pipeline', 'subprocess', None, reporter='scripts.recommendation.pipeline.reporting', local_readiness=True, effects=('read_current_data', 'isolated_replay')),
    ToolDefinition('web', 'recommendation', 'web', 'health', None, 'scripts.recommendation.web', 'subprocess', None, reporter='scripts.recommendation.web.reporting', effects=('local_http_requests',)),
    ToolDefinition('shutdown', 'recommendation', 'web', 'shutdown', None, None, 'foreground', 'scripts.recommendation.web.shutdown_cli', protected_file_options=("--shutdown-log",), effects=('read_explicit_process_and_shutdown_log', 'sigterm_only_with_explicit_send_sigterm', 'optional_launch_run_owns_child_and_family_cleanup')),
    ToolDefinition('history', 'download', 'history', 'sources', None, 'scripts.download.history', 'subprocess', None, reporter='scripts.download.history.reporting', effects=('network',)),
    ToolDefinition('security-master', 'download', 'market', 'security-master', None, 'scripts.download.market', 'subprocess', None, reporter='scripts.download.market.reporting', effects=('network',)),
    ToolDefinition('tencent', 'download', 'market', 'quotes', None, 'scripts.download.market', 'subprocess', None, reporter='scripts.download.market.reporting', effects=('network',)),
    ToolDefinition('tencent-transport', 'download', 'market', 'transport', None, 'scripts.download.market', 'subprocess', None, reporter='scripts.download.market.reporting', effects=('network',)),
    ToolDefinition('tushare', 'download', 'market', 'daily', None, 'scripts.download.market', 'subprocess', None, reporter='scripts.download.market.reporting', effects=('network',)),
    ToolDefinition('history-daily-capability', 'download', 'history', 'daily-capability', None, 'scripts.download.history', 'subprocess', None, reporter='scripts.download.history.reporting', effects=('network', 'temporary_databases')),
    ToolDefinition('baostock-concurrency', 'download', 'history', 'concurrency', None, 'scripts.download.history', 'subprocess', None, reporter='scripts.download.history.reporting', effects=('network',)),
    ToolDefinition('baostock-qfq-shadow', 'download', 'history', 'qfq-shadow', None, 'scripts.download.history', 'subprocess', None, reporter='scripts.download.history.reporting', effects=('read_published_history',)),
    ToolDefinition('tencent-download', 'download', 'history', 'download', None, 'scripts.download.history', 'subprocess', None, reporter='scripts.download.history.reporting', effects=('network', 'temporary_databases')),
    ToolDefinition('tencent-history-window', 'download', 'history', 'window', None, 'scripts.download.history', 'subprocess', None, reporter='scripts.download.history.reporting', effects=('network', 'temporary_databases')),
    ToolDefinition('v5-training', 'training', 'v5', 'training', None, 'scripts.training', 'subprocess', None, reporter='scripts.training.reporting', effects=('read_published_history', 'isolated_model_fit'), protected_directory_options=('--v5-probe-directory',)),
    ToolDefinition('v5-samples', 'training', 'v5', 'samples', None, 'scripts.training', 'subprocess', None, reporter='scripts.training.reporting', effects=('isolated_samples',), protected_directory_options=('--training-probe-directory',)),
    ToolDefinition('training-samples', 'training', 'samples', 'comparison', None, 'scripts.training', 'subprocess', None, reporter='scripts.training.reporting', effects=('read_explicit_checkout', 'isolated_samples'), protected_directory_options=('--training-probe-directory',)),
    ToolDefinition('v5-lite', 'training', 'v5', 'lite', None, 'scripts.training', 'subprocess', None, reporter='scripts.training.reporting', effects=('read_sealed_samples', 'isolated_model_fit'), protected_directory_options=('--training-probe-directory', '--v5-sample-root')),
    ToolDefinition('training-alignment', 'training', 'models', 'alignment', None, 'scripts.training', 'subprocess', None, reporter='scripts.training.reporting', effects=('read_published_history', 'isolated_model_fit'), protected_directory_options=('--training-probe-directory',)),
    ToolDefinition('training-coverage', 'training', 'samples', 'coverage', None, 'scripts.training', 'subprocess', None, reporter='scripts.training.reporting'),
    ToolDefinition('training-performance', 'training', 'resources', 'performance', None, 'scripts.training', 'subprocess', None, reporter='scripts.training.reporting', effects=('read_explicit_checkout', 'isolated_model_fit'), protected_directory_options=('--training-probe-directory',)),
    ToolDefinition('training-resources', 'training', 'resources', 'cpu', None, 'scripts.training', 'subprocess', None, reporter='scripts.training.reporting'),
    ToolDefinition('model-inputs', 'training', 'models', 'inputs', None, 'scripts.training', 'subprocess', None, reporter='scripts.training.reporting'),
    ToolDefinition('history-sqlite', 'download', 'history', 'sqlite', None, 'scripts.download.history', 'subprocess', None, reporter='scripts.download.history.reporting', protected_directory_options=('--database-probe-directory',), effects=('read_published_history', 'temporary_databases')),
    ToolDefinition('history-publication', 'download', 'history', 'publication', None, 'scripts.download.history', 'subprocess', None, reporter='scripts.download.history.reporting', protected_file_options=('--audit-checkpoint',), effects=('read_published_history', 'optional_external_checkpoint_write')),
    ToolDefinition('history-source-compare', 'download', 'history', 'compare', None, 'scripts.download.history', 'subprocess', None, reporter='scripts.download.history.reporting', effects=('network', 'read_published_history')),
    ToolDefinition('price-repair-audit', 'download', 'history', 'repair', None, 'scripts.download.history', 'subprocess', None, reporter='scripts.download.history.reporting', effects=('read_published_history', 'isolated_databases'), protected_directory_options=('--database-probe-directory',)),
    ToolDefinition('market-factor-compare', 'download', 'market', 'factors', None, 'scripts.download.market', 'subprocess', None, reporter='scripts.download.market.reporting', stdout_report_format="text", supports_text=True, protected_directory_options=('--cpu-profile-dir',), effects=('network', 'optional_external_profiles')),
    ToolDefinition('research-source-compare', 'download', 'company', 'sources', None, 'scripts.download.company', 'subprocess', None, reporter='scripts.download.company.reporting', protected_directory_options=('--official-financial-directory',), effects=('network', 'optional_external_materials')),
    ToolDefinition('history-write', 'download', 'history', 'write', None, 'scripts.download.history', 'subprocess', None, reporter='scripts.download.history.reporting', protected_directory_options=('--database-probe-directory',), effects=('isolated_databases', 'optional_published_history_copy')),
    ToolDefinition('download-performance', 'download', 'persistence', 'performance', None, 'scripts.download.history', 'subprocess', None, reporter='scripts.download.history.reporting', protected_directory_options=('--database-probe-directory',), effects=('isolated_databases',)),
    ToolDefinition('database-baseline', 'infra', 'database', 'baseline', None, 'scripts.infra.database', 'subprocess', None, reporter='scripts.infra.database.reporting', effects=('isolated_databases',), protected_directory_options=('--database-probe-directory',)),
    ToolDefinition('company-resume', 'download', 'company', 'coverage', None, 'scripts.download.company', 'subprocess', None, reporter='scripts.download.company.reporting', effects=('read_company_data', 'explicit_network_audit_or_isolated_replay'), protected_file_options=('--company-stock-fields',), protected_directory_options=('--company-replay-directory',)),
    ToolDefinition('company-ledger', 'recommendation', 'web', 'company-ledger', None, 'scripts.recommendation.web', 'subprocess', None, reporter='scripts.recommendation.web.reporting', effects=('isolated_browser',)),
    ToolDefinition('history-space', 'download', 'history', 'space', None, 'scripts.download.history', 'subprocess', None, reporter='scripts.download.history.reporting'),
    ToolDefinition('history-industry', 'download', 'history', 'industry', None, 'scripts.download.history', 'subprocess', None, reporter='scripts.download.history.reporting', effects=('network', 'writes_external_candidate'), protected_directory_options=('--industry-work-root',)),
    ToolDefinition('qfq-sqlite', 'download', 'history', 'qfq', None, 'scripts.download.history', 'subprocess', None, reporter='scripts.download.history.reporting', protected_file_options=('--audit-checkpoint',), effects=('read_published_history', 'optional_external_checkpoint_write')),
    ToolDefinition('download-failures', 'download', 'history', 'failures', None, 'scripts.download.history', 'subprocess', None, reporter='scripts.download.history.reporting'),
    ToolDefinition('research', 'recommendation', 'pipeline', 'readiness', None, 'scripts.recommendation.pipeline', 'subprocess', None, reporter='scripts.recommendation.pipeline.reporting'),
    ToolDefinition('long-watchlist', 'recommendation', 'long', 'admission', None, 'scripts.recommendation.long', 'subprocess', None, reporter='scripts.recommendation.long.reporting', effects=('read_company_data', 'optional_external_evidence'), protected_file_options=('--long-evidence-output',)),
    ToolDefinition('browser', 'recommendation', 'web', 'browser', None, 'scripts.recommendation.web', 'subprocess', None, reporter='scripts.recommendation.web.reporting', effects=('isolated_browser',)),
    ToolDefinition('browser-live', 'recommendation', 'web', 'browser-live', None, 'scripts.recommendation.web', 'subprocess', None, reporter='scripts.recommendation.web.reporting', effects=('browser', 'local_http_requests')),
    ToolDefinition('performance', 'recommendation', 'pipeline', 'latency', None, 'scripts.recommendation.pipeline', 'subprocess', None, reporter='scripts.recommendation.pipeline.reporting', protected_directory_options=('--cpu-profile-dir',), effects=('isolated_replay', 'optional_external_profiles')),
    ToolDefinition(
        'close-capture', 'recommendation', 'pipeline', 'close-capture',
        worker='scripts.recommendation.pipeline.close_capture',
        protected_directory_options=('--inputs', '--output-dir'),
        effects=('isolated_replay', 'writes_synthetic_research_traces'),
    ),
    ToolDefinition('quality-debt', 'engineering', 'quality', 'debt', 'scripts.engineering.quality.debt', None, 'subprocess', None, reporter=None, worker_output_kind="text", effects=('read_sources', 'ruff_lint')),
    ToolDefinition('quality-transform', 'engineering', 'quality', 'transform', 'scripts.engineering.quality.cli', None, 'subprocess', None, reporter=None, worker_output_kind="tool", effects=('explicit_source_transform',)),
    ToolDefinition('wheel-install', 'engineering', 'packaging', 'install', 'scripts.engineering.packaging.cli', None, 'subprocess', None, reporter='scripts.engineering.packaging.reporting', effects=('isolated_environment_install',)),
    ToolDefinition(
        'memory', 'training', 'resources', 'memory',
        worker='scripts.training.resources.memory', reporter='scripts.training.reporting',
        protected_directory_options=('--history-root', '--train-root', '--sample-root'),
        protected_file_options=('--output',),
        reserved_siblings=(('--history-root', 'metadata'), ('--history-root', '.history.lock')),
        effects=('read_published_history', 'publication_lock', 'isolated_samples', 'isolated_model_fit', 'external_results'),
    ),
    ToolDefinition(
        'model-baseline', 'training', 'models', 'baseline',
        worker='scripts.training.models.model_baseline', reporter='scripts.training.reporting',
        protected_directory_options=('--model-root',),
        effects=('read_isolated_models', 'temporary_model_copy'),
    ),
    ToolDefinition(
        'model-handoff', 'training', 'models', 'handoff',
        worker='scripts.training.models.model_handoff', reporter='scripts.training.reporting',
        protected_directory_options=('--model-root', '--shared-root'), protected_file_options=('--adoption-record',),
        effects=('read_isolated_models', 'temporary_model_copy', 'optional_isolated_model_export'),
        native_timeout_seconds=540,
    ),
    ToolDefinition(
        'tomorrow-selection-study', 'training', 'models', 'tomorrow-selection-study',
        worker='scripts.training.models.tomorrow_selection_study', protected_file_options=('--config',),
        effects=('read_published_history', 'read_company_data', 'isolated_model_fit'),
        native_timeout_seconds=10_860,
    ),
    ToolDefinition(
        'tomorrow-rank-study', 'training', 'models', 'tomorrow-rank-study',
        worker='scripts.training.models.tomorrow_rank_study', protected_file_options=('--config', '--signals-file'),
        effects=('read_published_history', 'read_company_data', 'isolated_model_fit', 'external_results'),
        native_timeout_seconds=10_860,
    ),
    ToolDefinition(
        'd25-tree-comparison', 'training', 'models', 'd25-tree-comparison',
        worker='scripts.training.models.d25_tree_comparison',
        protected_directory_options=('--samples', '--prefix'), protected_file_options=('--config',),
        effects=('read_sealed_samples', 'writes_external_samples', 'isolated_model_fit'),
        native_timeout_seconds=10_860,  # Three-hour calculation plus process startup and report delivery.
    ),
    ToolDefinition(
        'd25-industry', 'training', 'models', 'd25-industry',
        worker='scripts.training.models.d25_industry', protected_file_options=('--config',),
        protected_directory_options=('--sealed-samples',),
        effects=('read_published_history', 'read_published_model', 'read_sealed_samples', 'publication_lock', 'temporary_databases'),
        native_timeout_seconds=5460,
    ),
    ToolDefinition(
        'd25-market-recency', 'training', 'models', 'd25-market-recency',
        worker='scripts.training.models.d25_market_recency', protected_file_options=('--config', '--progress-file'),
        effects=('read_published_history', 'read_company_data', 'isolated_model_fit', 'optional_external_progress'),
        native_timeout_seconds=21_660,
    ),
    ToolDefinition('skill-evaluation', 'engineering', 'skills', 'evaluate', 'scripts.engineering.skills.cli', None, 'subprocess', None, reporter=None, worker_output_kind="tool", protected_directory_options=("--output-dir",), effects=('paid_model_requests_on_run', 'external_outputs')),
    ToolDefinition('assets', 'recommendation', 'assets', 'consistency', None, None, 'foreground', 'scripts.recommendation.assets.cli', reporter=None),
    ToolDefinition('assets-generate', 'recommendation', 'assets', 'generate', None, None, 'foreground', 'scripts.recommendation.assets.cli', reporter=None, effects=('writes_packaged_asset',)),
    ToolDefinition('history-repack-build', 'download', 'history', 'repack-build', None, None, 'foreground', 'scripts.download.history.repack', reporter=None, effects=('writes_repack_candidate',), protected_directory_options=('--source', '--target'), reserved_siblings=_REPACK_SIBLINGS),
    ToolDefinition('history-repack-activate', 'download', 'history', 'repack-activate', None, None, 'foreground', 'scripts.download.history.repack', reporter=None, effects=('switches_history_roots',), protected_directory_options=('--source', '--target'), reserved_siblings=_REPACK_SIBLINGS),
    ToolDefinition('history-repack-rollback', 'download', 'history', 'repack-rollback', None, None, 'foreground', 'scripts.download.history.repack', reporter=None, effects=('switches_history_roots',), protected_directory_options=('--source', '--target'), reserved_siblings=_REPACK_SIBLINGS),
    ToolDefinition('history-repack-finalize', 'download', 'history', 'repack-finalize', None, None, 'foreground', 'scripts.download.history.repack', reporter=None, effects=('deletes_verified_backup',), protected_directory_options=('--source', '--target'), reserved_siblings=_REPACK_SIBLINGS),
    ToolDefinition('company-live-sync', 'download', 'company', 'live-sync', None, None, 'foreground', 'scripts.download.company.live_sync', protected_file_options=('--measurement-output',), effects=('network', 'writes_current_company_data')),
    ToolDefinition('company-field-coverage', 'download', 'company', 'field-coverage', None, None, 'foreground', 'scripts.download.company.company_field_coverage', protected_file_options=('--output',), effects=('read_company_data', 'write_xlsx_report')),
    ToolDefinition(
        'company-daily-replay', 'download', 'company', 'daily-replay', execution='foreground',
        foreground_handler='scripts.download.company.company_daily_replay',
        protected_directory_options=('--data-root',), effects=('read_isolated_company_data',),
    ),
    ToolDefinition(
        'company-projection', 'download', 'company', 'project', execution='foreground',
        foreground_handler='scripts.download.company.company_projection',
        protected_file_options=('--company-database',), protected_directory_options=('--shared-root',),
        effects=('read_isolated_company_publication', 'write_isolated_company_projection'),
    ),
    ToolDefinition(
        'reference-projection', 'download', 'reference', 'project', execution='foreground',
        foreground_handler='scripts.download.market.reference_projection',
        protected_file_options=('--reference-database',), protected_directory_options=('--shared-root',),
        effects=('read_isolated_reference_publication', 'write_isolated_reference_projection'),
    ),
)

WORKERS = (('scripts.infra.shared_preview', 'Main'), ('scripts.recommendation.pipeline.close_capture', 'Main'), ('scripts.training.models.model_baseline', 'Main'), ('scripts.training.models.model_handoff', 'Main'), ('scripts.training.models.tomorrow_selection_study', 'Main'), ('scripts.training.models.tomorrow_rank_study', 'Main'), ('scripts.training.models.d25_industry', 'Main'), ('scripts.recommendation.web.web_health', 'Main'), ('scripts.training.models.v5_training', 'Main'), ('scripts.training.samples.v5_samples', 'Main'), ('scripts.training.models.v5_lite', 'Main'), ('scripts.training.models.d25_tree_comparison', 'Main'), ('scripts.training.models.d25_market_recency', 'Main'), ('scripts.download.market.tushare_daily', 'Main'), ('scripts.training.samples.training_samples', 'Main'), ('scripts.training.resources.training_resources', 'Main'), ('scripts.training.samples.training_read_comparison', 'Main'), ('scripts.training.samples.training_coverage', 'Main'), ('scripts.training.jobs.training_alignment', 'Main'), ('scripts.download.market.tencent_quotes', 'Main'), ('scripts.download.history.tencent_download', 'Main'), ('scripts.training.samples.sample_comparison_worker', 'Main'), ('scripts.download.company.research_source_compare', 'Main'), ('scripts.download.history.qfq_sqlite', 'Main'), ('scripts.download.history.price_repair_audit', 'Main'), ('scripts.download.market.market_factor_compare', 'Main'), ('scripts.recommendation.long.long_watchlist', 'Main'), ('scripts.download.history.history_write_benchmark', 'Main'), ('scripts.download.history.history_sqlite_performance', 'Main'), ('scripts.download.history.history_sources', 'Main'), ('scripts.download.history.history_source_compare', 'Main'), ('scripts.download.history.history_publication_audit', 'Main'), ('scripts.download.history.history_industry_preparation', 'Main'), ('scripts.download.history.history_daily_capability', 'Main'), ('scripts.download.market.exchange_security_master', 'Main'), ('scripts.download.history.download_performance', 'Main'), ('scripts.infra.disk.disk_profile', 'Main'), ('scripts.infra.database.database_layout_comparison', 'Main'), ('scripts.infra.database.database_baseline', 'Main'), ('scripts.download.company.company_resume', 'Main'), ('scripts.recommendation.web.company_ledger_browser', 'Main'), ('scripts.recommendation.web.browser_refresh', 'Main'), ('scripts.download.history.baostock_qfq_shadow', 'Main'), ('scripts.download.history.baostock_concurrency', 'Main'), ('scripts.engineering.quality.debt', 'Main'), ('scripts.training.resources.memory', 'Main'), ('scripts.engineering.packaging.cli', 'Main'), ('scripts.engineering.quality.cli', 'Main'), ('scripts.engineering.skills.cli', 'Main'), ('scripts.engineering.quality.rename_worker', 'Main'))


def _validate_catalog() -> None:
    workers = {module for module, _ in WORKERS}
    if len(workers) != len(WORKERS) or any(entry != "Main" for _, entry in WORKERS):
        raise ValueError("each internal worker must have one Main entry point")
    identities: set[str] = set()
    selections: set[tuple[str, str, str]] = set()
    for tool in TOOLS:
        selection = (tool.business, tool.module, tool.action)
        if not all(selection) or not tool.identity or tool.identity in identities or selection in selections:
            raise ValueError(f"invalid or duplicate action: {tool.identity}")
        routes = (tool.worker, tool.handler_package, tool.foreground_handler)
        if sum(bool(route) for route in routes) != 1 or (tool.execution == "foreground") != bool(tool.foreground_handler):
            raise ValueError(f"expected exactly one handler for {tool.identity}")
        if tool.worker is not None and tool.worker not in workers:
            raise ValueError(f"unregistered worker for {tool.identity}")
        identities.add(tool.identity)
        selections.add(selection)


_validate_catalog()


def ToolByIdentity(identity: str) -> ToolDefinition:
    for definition in TOOLS:
        if definition.identity == identity:
            return definition
    raise ValueError("unknown tool identity")


def SelectTool(business: str, module: str, action: str) -> ToolDefinition:
    for definition in TOOLS:
        if (definition.business, definition.module, definition.action) == (business, module, action):
            return definition
    raise ValueError("unknown business/module/action selection; use --list")


def SelectionArguments(identity: str) -> tuple[str, ...]:
    definition = ToolByIdentity(identity)
    return (definition.business, definition.module, definition.action)


def WorkerArguments(argv: tuple[str, ...]) -> tuple[str, ...]:
    if len(argv) >= 3 and argv[1] == "-m" and argv[2] in {name for name, _ in WORKERS}:
        return (argv[0], str(PROJECT_ROOT / "scripts/tools.py"), "--internal-worker", argv[2], "--", *argv[3:])
    return argv
