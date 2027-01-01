"""Persist normalized inputs before a pure formal commit and exact acknowledgement."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from itertools import chain
from os import link, stat_result
from os.path import samestat
from pathlib import Path
from sqlite3 import Row
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

from trader.download.domain.company_document_links import CompanyPublishedEvidenceLink
from trader.download.domain.company_events import CompanyEventPolicy
from trader.download.domain.company_evidence import (
    CompanyInputValidationFailure,
    CompanyLatestFinancialQuery,
    StructuredCompanyQuery,
)
from trader.download.domain.company_facts import CompanyFacts
from trader.download.domain.company_field_results import CompanyFieldConclusion
from trader.download.domain.company_normalization import CompanyNormalizationCommit, NormalizeCompanyFinancialFacts
from trader.download.domain.company_source_records import (
    CompanyFinancialBatchCoverage,
    CompanyFinancialSourceObservation,
    CompanyFinancialSourcePage,
)
from trader.download.infra.company_document_link_rows import PreserveCheckedCompanyLinks, ReadCompanyDocumentLinks
from trader.download.infra.company_evidence_adoption import (
    COMPANY_FINANCIAL_ADOPTION,
    COMPANY_RISK_ADOPTION,
    CompanyEvidenceAdoptionWitness,
    CompanyEvidenceAdoptionWitnessDigest,
    ProjectCompanyEvidenceAdoptions,
    ReadCompanyEvidenceAdoptionWitnesses,
)
from trader.download.infra.company_fact_inputs import BindCompanyEvidenceSource
from trader.download.infra.company_fact_rows import CompanyFactRowCache, ReadCompanyFactRows
from trader.download.infra.company_facts_index import (
    CompanyInputReceipt,
    CompanyPublicationIdentity,
    ReadCompanyPublicationIdentity,
    SQLiteCompanyFactsIndex,
)
from trader.download.infra.company_facts_protocol import (
    EVIDENCE_SOURCES,
    DecodeCompanyLabel,
    EncodeCompanyTime,
    RequireCompanyTime,
)
from trader.download.infra.company_field_publication import CompanyFieldProofRulesHash
from trader.download.infra.company_field_result_rows import ReadCompanyFactsWithFieldResults, ReadCompanyFieldResults
from trader.download.infra.company_financial_observations import (
    COMPANY_FINANCIAL_SCORING_POLICY_PREFIX,
    CompanyFinancialScoringSourceKey,
    ReadCompanyFinancialObservations,
    ReadCompanyFinancialScoringScopeObservations,
    ReadRoundCompanyFinancialBatch,
    ReadRoundCompanyFinancialObservations,
    ReadRoundLatestCompanyFinancialObservations,
    WriteCompanyFinancialObservations,
)
from trader.download.infra.company_financial_series import (
    CompanyFinancialPageScope,
    CompanyLatestFinancialScope,
    ReadCompanyLatestFinancialSeries,
    RecordCompanyFinancialSeriesPage,
    ReplanCompanyFinancialGroup,
)
from trader.download.infra.company_source_schema import COMPANY_SOURCE_SCHEMA
from trader.download.infra.company_sync_io import CompanySyncIoBudget
from trader.infra.atomic_files.json import SyncDirectory
from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.infra.sqlite_connection import (
    EnsureSQLiteSchema,
    SQLiteConnection,
    SQLiteConnectionOptions,
    SQLiteSession,
    SQLiteTransaction,
)
from trader.infra.sqlite_policy import SQLiteIoPolicy


class CompanyPreparedRulesChanged(ValueError):
    """The field rules changed before this preparation staged any writes."""

    def __init__(self) -> None:
        super().__init__("company_prepared_rules_changed")


@dataclass(frozen=True, slots=True)
class CompanyNormalizationBaseline:
    facts: tuple[CompanyFacts, ...]
    fields: tuple[CompanyFieldConclusion, ...]
    receipts: tuple[CompanyInputReceipt, ...]
    sources: tuple[tuple[str, str], ...]
    identity: CompanyPublicationIdentity
    field_rules_hash: bytes
    document_links: tuple[CompanyPublishedEvidenceLink, ...] = ()
    financial_observations: tuple[CompanyFinancialSourceObservation, ...] = ()
    evidence_adoptions: tuple[CompanyEvidenceAdoptionWitness, ...] = ()


@dataclass(frozen=True, slots=True)
class _PublicationWriter:
    connection: SQLiteConnection
    opened: stat_result


class SQLiteCompanyNormalizedIndex:
    def __init__(
        self,
        path: Path,
        facts: SQLiteCompanyFactsIndex,
        *,
        event_policy: CompanyEventPolicy,
        sqlite_policy: SQLiteIoPolicy,
        clean_material: Callable[[], None],
        cancel_requested: Callable[[], bool] | None = None,
        io_budget: CompanySyncIoBudget | None = None,
    ) -> None:
        if path.resolve() == facts.path.resolve() or path.exists() and facts.path.exists() and path.samefile(facts.path):
            raise ValueError("company_normalization_paths_must_differ")
        self.path, self._facts, self._sqlite_policy = path, facts, sqlite_policy
        self._clean_material, self._cancel_requested = clean_material, cancel_requested
        self._normalized = SQLiteCompanyFactsIndex(
            path,
            event_policy=event_policy,
            sqlite_policy=sqlite_policy,
            io_budget=io_budget,
            cancel_requested=cancel_requested,
            seal_file=False,
        )
        self._io_budget = io_budget

    @property
    def formal_path(self) -> Path:
        """Allow an explicitly bound caller to verify both targets before staging a publication."""
        return self._facts.path

    @contextmanager
    def _session(self, path: Path, options: SQLiteConnectionOptions | None = None, *,
        sqlite_policy: SQLiteIoPolicy, cancel_requested: Callable[[], bool] | None = None) -> Iterator[SQLiteConnection]:
        actual_options = SQLiteConnectionOptions() if options is None else options
        if self._io_budget is not None:
            with self._io_budget.session(path, actual_options, sqlite_policy=sqlite_policy, cancel_requested=cancel_requested) as connection:
                yield connection
        else:
            with SQLiteSession(path, actual_options, sqlite_policy=sqlite_policy, cancel_requested=cancel_requested) as connection:
                yield connection

    def has_pending_publication(self) -> bool:
        options = SQLiteConnectionOptions(read_only=True)
        with self._session(self.path, options, sqlite_policy=self._sqlite_policy) as source, SQLiteTransaction(source):
            if source.run("SELECT 1 FROM company_round_intent WHERE confirmed_content_hash IS NULL LIMIT 1").fetchone():
                return True
            pending = source.run("""SELECT g.scope,g.normalized_hash FROM company_round_generation g
                WHERE NOT EXISTS(SELECT 1 FROM company_round_intent i WHERE i.scope=g.scope)""")
            first = pending.fetchone()
            if first is None:
                return False
            # A superseded pre-intent snapshot cannot be published. Require a
            # matching receipt for both current heads before releasing its round.
            current = ReadCompanyPublicationIdentity(source)
            with self._session(self._facts.path, options, sqlite_policy=self._sqlite_policy) as formal, SQLiteTransaction(formal):
                head = ReadCompanyPublicationIdentity(formal)
                if current is None or head is None:
                    return True
                for scope, normalized_hash in chain((first,), pending):
                    if normalized_hash == current.content_hash or formal.run(
                        "SELECT 1 FROM company_normalization_commit WHERE scope=?", (scope,)
                    ).fetchone():
                        return True
                return not HasCompanyNormalizationReceipt(source, formal, current, head)

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._session(self.path, SQLiteConnectionOptions(foreign_keys=True), sqlite_policy=self._sqlite_policy) as connection:
            EnsureSQLiteSchema(connection, COMPANY_SOURCE_SCHEMA, allow_create=True, exact=True)
        self._facts.initialize()

    def validate_existing(self) -> None:
        if self.path.exists():
            with self._session(self.path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as connection:
                EnsureSQLiteSchema(connection, COMPANY_SOURCE_SCHEMA, exact=True)

    def restore_missing_source(self, publication: CompanyPublicationIdentity, release_previous_round: Callable[[], None]) -> None:
        """Start empty collection tables with the facts of the verified formal publication."""
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = self.path.with_name(self.path.name + suffix)
            if sidecar.exists() or sidecar.is_symlink():
                raise ValueError("company_source_rebuild_requires_archived_sidecars")
        with TemporaryDirectory(dir=self.path.parent, prefix=".company-source-") as directory:
            staged = Path(directory) / self.path.name
            options = SQLiteConnectionOptions(journal_mode="DELETE", foreign_keys=True)
            with (
                self._session(staged, options, sqlite_policy=self._sqlite_policy) as connection,
                self._session(self._facts.path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as formal,
                SQLiteTransaction(formal),
            ):
                EnsureSQLiteSchema(connection, COMPANY_SOURCE_SCHEMA, allow_create=True, exact=True)
                if ReadCompanyPublicationIdentity(formal) != publication:
                    raise ValueError("company_normalization_source_publication_changed")
                with SQLiteTransaction(connection):
                    connection.run("PRAGMA defer_foreign_keys=ON")
                    # Only the current, exact formal schema has passed validation. Its
                    # commit markers and formal adoption witnesses stay with that owner.
                    tables = formal.run("SELECT name FROM sqlite_master WHERE type='table' "
                        "AND name NOT GLOB 'sqlite_*' AND name<>'company_normalization_commit'")
                    for (table,) in tables:
                        self._check_cancelled()
                        name = '"' + table.replace('"', '""') + '"'
                        if table == "company_input_receipt":
                            rows = formal.run("SELECT * FROM company_input_receipt WHERE policy_id NOT GLOB ? AND policy_id NOT GLOB ?",
                                (COMPANY_RISK_ADOPTION + "*", COMPANY_FINANCIAL_ADOPTION + "*"))
                        else:
                            rows = formal.run(f"SELECT * FROM {name}")
                        while batch := rows.fetch_values(self._sqlite_policy.read_window_rows):
                            self._check_cancelled()
                            parameters = ",".join("?" for _ in batch[0])
                            connection.run_many(f"INSERT INTO {name} VALUES({parameters})", batch)
                    stamp = connection.run("SELECT rules_hash FROM main.company_field_proof_rule WHERE singleton=1").require_one()[0]
                    connection.run("INSERT INTO company_normalization_seed VALUES(1,?,?,?,?,1,?)",
                        (publication.content_hash, publication.extraction_hash, EncodeCompanyTime(publication.published_at),
                         CanonicalDigest(("source_from_publication", _identity_values(publication))), stamp))
            # The company writer lock serializes recovery. Never replace an existing source.
            release_previous_round()
            link(staged, self.path)
            SyncDirectory(self.path.parent)

    def seed(self, baseline: CompanyNormalizationBaseline) -> None:
        """Accept an explicit immutable baseline once; never read or migrate its source database."""
        codes = tuple(fact.code for fact in baseline.facts)
        if (not codes or len(set(codes)) != len(codes) or any(field.code not in codes for field in baseline.fields)
            or baseline.field_rules_hash != CompanyFieldProofRulesHash()):
            raise ValueError("company_normalization_baseline_invalid")
        digest = CompanyNormalizationBaselineDigest(baseline)
        with self._session(self.path, sqlite_policy=self._sqlite_policy) as connection:
            seeded = connection.run("SELECT baseline_digest,complete FROM company_normalization_seed WHERE singleton=1").fetchone()
        if seeded is not None:
            if seeded[0] != digest:
                raise ValueError("company_normalization_baseline_changed")
            if seeded[1]:
                return
        else:
            for path in (self.path, self._facts.path):
                with self._session(path, sqlite_policy=self._sqlite_policy) as connection:
                    if ReadCompanyPublicationIdentity(connection) is not None:
                        raise ValueError("company_normalization_nonempty_seed_target")
            with self._session(self.path, sqlite_policy=self._sqlite_policy) as connection, SQLiteTransaction(connection, immediate=True):
                connection.run("INSERT INTO company_normalization_seed VALUES(1,?,?,?,?,0,?)",
                               (baseline.identity.content_hash, baseline.identity.extraction_hash,
                                EncodeCompanyTime(baseline.identity.published_at), digest, baseline.field_rules_hash))
        for writer in (self._normalized, self._facts):
            with self._session(writer.path, sqlite_policy=self._sqlite_policy) as connection, SQLiteTransaction(connection):
                parent = ReadCompanyPublicationIdentity(connection)
                if parent is not None and (
                    ReadCompanyFactRows(connection, codes) != baseline.facts
                    or ReadCompanyFieldResults(connection, codes) != tuple(sorted(baseline.fields, key=lambda item: (item.code, item.event_id, item.field)))
                    or ReadCompanyNormalizationReceipts(connection) != tuple(sorted(baseline.receipts, key=lambda item: (
                        item.source, item.source_key, item.code, item.record_hash, item.extraction_hash,
                    )))
                    or ReadCompanyEvidenceAdoptionWitnesses(connection) != (baseline.evidence_adoptions if writer is self._facts else ())
                    or ReadCompanyDocumentLinks(connection, codes) != tuple(sorted(baseline.document_links, key=lambda item: (item.code, item.source, item.link.evidence_id)))
                    or ReadCompanyFinancialObservations(connection, codes) != tuple(sorted(
                        baseline.financial_observations, key=lambda item: (*item.business_key, item.record_hash),
                    ))
                ):
                    raise ValueError("company_normalization_partial_seed_changed")
            if parent is None:
                writer.publish(baseline.facts, dict(baseline.sources), None, max(baseline.identity.published_at, *(fact.published_at for fact in baseline.facts)),
                               receipts=baseline.receipts, field_results=baseline.fields, field_rules_hash=baseline.field_rules_hash,
                               document_links=baseline.document_links, financial_observations=baseline.financial_observations,
                               seed_witnesses=baseline.evidence_adoptions if writer is self._facts else ())
            else:
                writer.publish_file()
        with self._session(self.path, sqlite_policy=self._sqlite_policy) as connection, SQLiteTransaction(connection, immediate=True):
            connection.run("UPDATE company_normalization_seed SET complete=1 WHERE singleton=1")

    @staticmethod
    def _scope(query: StructuredCompanyQuery, codes: tuple[str, ...], cutoff: datetime) -> str:
        if query.component != "financial" or not codes or codes != tuple(sorted(set(codes))) or cutoff.utcoffset() is None:
            raise ValueError("company_round_scope_invalid")
        today = cutoff.astimezone(ZoneInfo("Asia/Shanghai")).date()
        if query.start < today - timedelta(days=365) or query.end > today:
            raise ValueError("company_round_window_invalid")
        if isinstance(query, CompanyLatestFinancialQuery):
            return CompanyLatestFinancialScope(query, codes, cutoff)
        return CanonicalDigest((query.component, query.start, query.end, codes, cutoff))

    def cursor(self, query: StructuredCompanyQuery, codes: tuple[str, ...], cutoff: datetime) -> StructuredCompanyQuery | None:
        scope = self._scope(query, codes, cutoff)
        with self._session(self.path, sqlite_policy=self._sqlite_policy) as connection, SQLiteTransaction(connection):
            if connection.run("SELECT 1 FROM company_normalization_seed WHERE singleton=1 AND complete=1").fetchone() is None:
                raise ValueError("company_normalization_baseline_missing")
            if isinstance(query, CompanyLatestFinancialQuery):
                return ReadCompanyLatestFinancialSeries(connection, query, codes, cutoff).cursor
            row = connection.run("SELECT MAX(page),pages,total,SUM(raw_count) FROM company_round_page WHERE scope=?", (scope,)).require_one()
        if row[0] is None:
            return replace(query, page=1, received_rows=0, expected_rows=None)
        if row[0] == row[1]:
            if row[3] != row[2]:
                raise CompanyInputValidationFailure("company_round_count_mismatch")
            return None
        return replace(query, page=row[0] + 1, expected_rows=row[2], received_rows=row[3])

    def financial_batch(
        self, query: StructuredCompanyQuery, codes: tuple[str, ...], cutoff: datetime,
    ) -> CompanyFinancialBatchCoverage:
        scope = self._scope(query, codes, cutoff)
        self._check_cancelled()
        with self._session(
            self.path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy,
        ) as connection, SQLiteTransaction(connection):
            series = ReadCompanyLatestFinancialSeries(connection, query, codes, cutoff) if isinstance(query, CompanyLatestFinancialQuery) else None
            return ReadRoundCompanyFinancialBatch(connection, scope, len(codes), series=series)

    def latest_financial_observations(
        self, query: StructuredCompanyQuery, codes: tuple[str, ...], cutoff: datetime,
    ) -> tuple[CompanyFinancialSourceObservation, ...]:
        """Read the per-issuer latest values only after the frozen page ledger closes."""
        self._check_cancelled()
        with self._session(
            self.path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy,
        ) as connection, SQLiteTransaction(connection):
            return ReadClosedCompanyFinancialObservations(connection, query, codes, cutoff)

    def financial_observation_watermark(
        self, query: StructuredCompanyQuery, codes: tuple[str, ...], cutoff: datetime,
    ) -> str | None:
        """Identify the exact accepted page content after all pages are present."""
        scope = self._scope(query, codes, cutoff)
        self._check_cancelled()
        with self._session(
            self.path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy,
        ) as connection, SQLiteTransaction(connection):
            return _financial_watermark(connection, query, scope, codes, cutoff)

    def replan_financial_group(
        self,
        cursor: CompanyLatestFinancialQuery,
        codes: tuple[str, ...],
        cutoff: datetime,
        eligible_codes: tuple[str, ...],
    ) -> bool:
        """Recheck the pending cursor under the same lock that changes its issuer selection."""
        root = self._scope(cursor, codes, cutoff)
        self._check_cancelled()
        with self._session(self.path, sqlite_policy=self._sqlite_policy) as connection, SQLiteTransaction(connection, immediate=True):
            if ReadCompanyLatestFinancialSeries(connection, cursor, codes, cutoff).cursor != cursor:
                raise CompanyInputValidationFailure("company_financial_group_cursor_changed")
            return ReplanCompanyFinancialGroup(connection, root, cursor, frozenset(codes).intersection(eligible_codes))

    def accept(self, query: StructuredCompanyQuery, page: CompanyFinancialSourcePage, codes: tuple[str, ...], cutoff: datetime, *, eligible_codes: tuple[str, ...] | None = None) -> int:
        root = self._scope(query, codes, cutoff)
        scope = CompanyFinancialPageScope(root, query) if isinstance(query, CompanyLatestFinancialQuery) else root
        eligible = frozenset(codes) if eligible_codes is None else frozenset(codes).intersection(eligible_codes)
        if isinstance(query, CompanyLatestFinancialQuery) and not eligible.issuperset(query.securities):
            raise CompanyInputValidationFailure("company_financial_exact_ineligible")
        if query.page != page.page:
            raise CompanyInputValidationFailure("company_round_page_number_mismatch")
        if query.expected_rows is not None and page.total != query.expected_rows:
            raise CompanyInputValidationFailure("company_round_total_changed")
        if any(item.observed_at != cutoff for item in page.observations):
            raise CompanyInputValidationFailure("company_round_observation_time_mismatch")
        if any(not query.start <= item.source_notice_at.date() <= query.end for item in page.observations):
            raise CompanyInputValidationFailure("company_round_notice_outside_window")
        self._check_cancelled()
        with self._session(self.path, SQLiteConnectionOptions(foreign_keys=True), sqlite_policy=self._sqlite_policy) as connection, SQLiteTransaction(connection, immediate=True):
            if isinstance(query, CompanyLatestFinancialQuery) and ReadCompanyLatestFinancialSeries(connection, query, codes, cutoff).cursor != query:
                raise CompanyInputValidationFailure("company_financial_group_cursor_changed")
            previous = connection.run("SELECT MAX(page),pages,total FROM company_round_page WHERE scope=?", (scope,)).require_one()
            if (page.page != (previous[0] or 0) + 1 or previous[0] is not None and (page.pages, page.total) != (previous[1], previous[2])):
                raise CompanyInputValidationFailure("company_round_pagination_changed")
            selected = tuple(item for item in page.observations if item.financial.code in eligible)
            for item in page.observations:
                if connection.run("SELECT 1 FROM company_round_member WHERE scope=? AND code=? AND report_date=?",
                                  (scope, item.financial.code, item.financial.report_date.isoformat())).fetchone() is not None:
                    raise CompanyInputValidationFailure("company_round_duplicate_report")
            WriteCompanyFinancialObservations(connection, selected)
            connection.run_many(
                "INSERT OR IGNORE INTO company_input_receipt VALUES(?,?,?,?,?,?,?,?,?)",
                (("eastmoney_financial", item.source_key, item.financial.code,
                  item.record_hash, self._facts.extraction_hash, None, EncodeCompanyTime(item.observed_at), "valid", "")
                 for item in selected),
            )
            selected_hashes = {item.record_hash for item in selected}
            connection.run_many("INSERT INTO company_round_member VALUES(?,?,?,?)",
                                ((scope, item.financial.code, item.financial.report_date.isoformat(),
                                  item.record_hash if item.record_hash in selected_hashes else None)
                                 for item in page.observations))
            connection.run("INSERT INTO company_round_page VALUES(?,?,?,?,?,?)", (scope, page.page, page.pages, page.total, page.raw_count, page.response_hash))
            if isinstance(query, CompanyLatestFinancialQuery):
                RecordCompanyFinancialSeriesPage(connection, root, scope, query, page, eligible)
        return len(selected)

    def normalize(self, query: StructuredCompanyQuery, codes: tuple[str, ...], cutoff: datetime) -> tuple[str, ...]:
        scope = self._scope(query, codes, cutoff)
        if self.cursor(query, codes, cutoff) is not None:
            raise ValueError("company_round_inputs_incomplete")
        self._check_cancelled()
        with self._session(self.path, sqlite_policy=self._sqlite_policy) as connection, SQLiteTransaction(connection):
            rules_hash = _require_current_field_rules(connection)
            previous = ReadCompanyFactRows(connection, codes)
            if tuple(item.code for item in previous) != codes:
                raise ValueError("company_round_population_missing")
            observations = ReadRoundCompanyFinancialObservations(connection, scope)
            current = {item.business_key: item.financial for item in observations}
            if any(
                item.observed_at <= cutoff and item.business_key in current and item.financial != current[item.business_key]
                for item in ReadCompanyFinancialObservations(connection, codes)
            ):
                raise CompanyInputValidationFailure("company_normalization_revision_unproven")
            by_code: dict[str, list[CompanyFinancialSourceObservation]] = {}
            for observation in observations:
                by_code.setdefault(observation.financial.code, []).append(observation)
            changed = tuple(candidate for fact in previous if (candidate := NormalizeCompanyFinancialFacts(
                fact, tuple(by_code.get(fact.code, ())), cutoff,
            )) is not fact)
            fields = ReadCompanyFieldResults(connection, tuple(item.code for item in changed))
            sources = _sources(connection)
            parent = ReadCompanyPublicationIdentity(connection)
        normalized_identity = self._normalized.publish(changed, dict(sources), parent, cutoff, field_results=fields, field_rules_hash=rules_hash).identity if changed else parent
        with self._session(self.path, sqlite_policy=self._sqlite_policy) as connection, SQLiteTransaction(connection, immediate=True):
            identity = ReadCompanyPublicationIdentity(connection)
            if identity is None or identity != normalized_identity:
                raise ValueError("company_normalization_identity_missing")
            generation = bytes.fromhex(CanonicalDigest((scope, _identity_values(identity), observations)))
            prior = connection.run("SELECT generation FROM company_round_generation WHERE scope=?", (scope,)).fetchone()
            if prior is not None and prior[0] != generation:
                raise ValueError("company_normalization_generation_changed")
            connection.run("INSERT OR IGNORE INTO company_round_generation VALUES(?,?,?)", (scope, generation, identity.content_hash))
        return tuple(item.code for item in changed)

    def publish_normalized(self, query: StructuredCompanyQuery, codes: tuple[str, ...], cutoff: datetime) -> tuple[str, ...]:
        """Read normalized rows only; no PDF, source, event extraction or material cleanup."""
        return self._publish_scope(self._scope(query, codes, cutoff), codes, cutoff)

    def publish_financial_scoring(
        self,
        query: StructuredCompanyQuery,
        codes: tuple[str, ...],
        cutoff: datetime,
        *,
        eligible_codes: tuple[str, ...],
        available_at: datetime,
    ) -> bool:
        """Publish exact latest observations from a closed batch for numeric scoring."""
        financial_scope = self._scope(query, codes, cutoff)
        eligible = frozenset(eligible_codes)
        if available_at.utcoffset() is None or available_at < cutoff or not eligible.issubset(codes):
            raise ValueError("company_financial_scoring_scope_invalid")
        self._check_cancelled()
        with self._session(self.path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as source, SQLiteTransaction(source):
            watermark = _financial_watermark(source, query, financial_scope, codes, cutoff)
            if watermark is None:
                return False
            scope = CanonicalDigest(("financial_scoring", financial_scope, watermark))
            policy = COMPANY_FINANCIAL_SCORING_POLICY_PREFIX + scope
            generation = source.run("SELECT generation FROM company_round_generation WHERE scope=?", (scope,)).fetchone()
            if source.run("SELECT 1 FROM company_round_intent WHERE scope=? AND confirmed_content_hash IS NOT NULL", (scope,)).fetchone() is not None:
                return False
            parent = ReadCompanyPublicationIdentity(source)
            if parent is None:
                raise ValueError("company_normalization_identity_missing")
            staged = bool(_financial_scoring_receipts(source, scope))
            if generation is None:
                if not staged and not eligible:
                    return False
                if not staged and source.run("""
                    SELECT 1 FROM company_round_generation g LEFT JOIN company_round_intent i ON i.scope=g.scope
                    WHERE i.confirmed_content_hash IS NULL AND (i.scope IS NOT NULL OR g.normalized_hash=?) LIMIT 1
                    """, (parent.content_hash,)).fetchone() is not None:
                    return False
                observations = tuple(item for item in ReadRoundLatestCompanyFinancialObservations(source, financial_scope)
                                     if item.financial.code in eligible) if not staged else ()
        if generation is not None:
            self._publish_scope(scope, codes, cutoff)
            return True
        if not staged:
            with self._session(self._facts.path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as formal:
                existing = frozenset(tuple(row) for row in formal.run(
                    "SELECT code,record_hash FROM company_input_receipt WHERE source='eastmoney_financial' "
                    "AND extraction_hash=? AND outcome='valid' AND body_hash IS NULL AND policy_id GLOB ?",
                    (self._facts.extraction_hash, COMPANY_FINANCIAL_SCORING_POLICY_PREFIX + "*"),
                ))
            receipts = tuple(CompanyInputReceipt(
                "eastmoney_financial",
                CompanyFinancialScoringSourceKey(scope, item),
                item.financial.code,
                item.record_hash,
                self._facts.extraction_hash,
                None,
                available_at,
                policy_id=policy,
            ) for item in observations if (item.financial.code, item.record_hash) not in existing)
            if not receipts:
                return False
            parent = self._normalized.publish(
                (), {}, parent, cutoff, receipts=receipts, field_results=(),
            ).identity
        with self._session(self.path, sqlite_policy=self._sqlite_policy) as source, SQLiteTransaction(source, immediate=True):
            if ReadCompanyPublicationIdentity(source) != parent:
                raise ValueError("company_normalization_generation_changed")
            generation_hash = bytes.fromhex(CanonicalDigest((scope, _identity_values(parent))))
            source.run("INSERT INTO company_round_generation VALUES(?,?,?)", (scope, generation_hash, parent.content_hash))
        self._publish_scope(scope, codes, cutoff)
        return True

    @contextmanager
    def _publication_write(self, writer: _PublicationWriter | None) -> Iterator[SQLiteConnection]:
        if writer is None:
            with self._session(self.path, sqlite_policy=self._sqlite_policy) as source, SQLiteTransaction(source, immediate=True):
                yield source
            return
        with self._io_budget.access() if self._io_budget is not None else nullcontext():
            if not samestat(writer.opened, self.path.stat()):
                raise ValueError("company_normalization_source_replaced")
            with SQLiteTransaction(writer.connection, immediate=True):
                yield writer.connection

    def _publish_scope(self, scope: str, codes: tuple[str, ...], cutoff: datetime, *, restore_only: bool = False,
        row_cache: CompanyFactRowCache | None = None, writer: _PublicationWriter | None = None,
    ) -> tuple[str, ...]:
        self._check_cancelled()
        with self._publication_write(writer) as source:
            scoring = _financial_scoring_receipts(source, scope)
            # The formal receipt must identify the exact rules that proved the staged rows.
            rules_hash = None if restore_only or scoring else _require_current_field_rules(source)
            row = source.run("SELECT generation,normalized_hash FROM company_round_generation WHERE scope=?", (scope,)).fetchone()
            if row is None:
                raise ValueError("company_normalization_missing")
            generation = row[0]
            normalized_identity = ReadCompanyPublicationIdentity(source)
            if normalized_identity is None or normalized_identity.content_hash != row[1]:
                raise ValueError("company_normalization_scope_changed")
            with self._session(self._facts.path, sqlite_policy=self._sqlite_policy) as formal, SQLiteTransaction(formal):
                parent = ReadCompanyPublicationIdentity(formal)
                marker = formal.run("SELECT generation,content_hash,extraction_hash,published_at FROM company_normalization_commit WHERE scope=?", (scope,)).fetchone()
                intent = source.run("SELECT generation,parent_content_hash,parent_extraction_hash,parent_published_at,confirmed_content_hash FROM company_round_intent WHERE scope=?", (scope,)).fetchone()
                if marker is not None:
                    if (intent is None or intent[0] != generation or marker[0] != generation or parent is None
                        or (marker[1], marker[2], marker[3]) != (parent.content_hash, parent.extraction_hash, EncodeCompanyTime(parent.published_at))):
                        raise ValueError("company_normalization_confirmation_changed")
                if restore_only and marker is None:
                    raise ValueError("company_normalization_restore_marker_missing")
                if marker is None and intent is not None and _intent_parent(tuple(intent)) != parent:
                    raise ValueError("company_normalization_parent_changed")
                if scoring:
                    observations = ReadCompanyFinancialScoringScopeObservations(source, scope, self._facts.extraction_hash)
                    expected = {(item.financial.code, item.record_hash, CompanyFinancialScoringSourceKey(scope, item)) for item in observations}
                    if expected != {(item.code, item.record_hash, item.source_key) for item in scoring} or len(expected) != len(scoring):
                        raise ValueError("company_financial_scoring_commit_scope_invalid")
                    changed: tuple[CompanyFacts, ...] = ()
                    fields: tuple[CompanyFieldConclusion, ...] = ()
                    links: tuple[CompanyPublishedEvidenceLink, ...] = ()
                    sources: tuple[tuple[str, str], ...] = ()
                    receipts = scoring
                else:
                    facts, fields = ReadCompanyFactsWithFieldResults(source, codes, row_cache=row_cache)
                    previous = {item.code: item for item in ReadCompanyFactRows(formal, codes, row_cache=row_cache)}
                    changed = tuple(item for item in facts if item != previous.get(item.code))
                    observations = ReadRoundCompanyFinancialObservations(source, scope)
                    financial_keys = {(item.financial.code, item.source_key, item.record_hash) for item in observations}
                    receipts = tuple(item for item in ReadCompanyNormalizationReceipts(source, include_financial_scoring=False) if item.source != "eastmoney_financial"
                                     or (item.code, item.source_key, item.record_hash) in financial_keys)
                    sources = _sources(source)
                    links = ReadCompanyDocumentLinks(source, codes)
                recovery_matches = False
                if marker is not None:
                    try:
                        if not scoring:
                            ProjectCompanyEvidenceAdoptions(formal, facts, self._facts.extraction_hash)
                            published_links = ReadCompanyDocumentLinks(formal, codes)
                            links = PreserveCheckedCompanyLinks(formal, published_links, links, self._facts.extraction_hash)
                        recovery_matches = (
                            not changed and (bool(scoring) or fields == ReadCompanyFieldResults(formal, codes))
                            and (_same_field_rules(source, formal) if rules_hash is None else _has_field_rules(formal, rules_hash))
                            and (bool(scoring) or links == published_links)
                            and (observations == ReadCompanyFinancialScoringScopeObservations(formal, scope, parent.extraction_hash)
                                 if scoring and parent is not None else set(observations).issubset(ReadCompanyFinancialObservations(formal, codes)))
                            and (receipts == _financial_scoring_receipts(formal, scope)
                                 if scoring else set(receipts).issubset(ReadCompanyNormalizationReceipts(formal, include_financial_scoring=False)))
                        )
                    except ValueError as exc:
                        raise ValueError("company_normalization_confirmation_changed") from exc
            if marker is not None:
                if parent is None or not recovery_matches:
                    raise ValueError("company_normalization_confirmation_changed")
                self._facts.publish_file()
                with self._session(self._facts.path, sqlite_policy=self._sqlite_policy) as formal, SQLiteTransaction(formal):
                    if ReadCompanyPublicationIdentity(formal) != parent:
                        raise ValueError("company_normalization_confirmation_changed")
                source.run("UPDATE company_round_intent SET confirmed_content_hash=? WHERE scope=?", (parent.content_hash, scope))
                return ()
            if intent is None:
                source.run("INSERT INTO company_round_intent VALUES(?,?,?,?,?,NULL)",
                           (scope, generation, parent.content_hash if parent else None,
                            parent.extraction_hash if parent else None, EncodeCompanyTime(parent.published_at) if parent else None))
        # The durable intent precedes the formal transaction. Re-open a collection
        # write lock and hold it across formal commit and acknowledgement.
        with self._publication_write(writer) as source:
            current = source.run("SELECT generation FROM company_round_generation WHERE scope=?", (scope,)).require_one()[0]
            if current != generation or ReadCompanyPublicationIdentity(source) != normalized_identity:
                raise ValueError("company_normalization_generation_changed")
            publication = self._facts.publish(changed, dict(sources), parent, cutoff, receipts=receipts,
                                              field_results=fields, financial_observations=observations,
                                              normalization=CompanyNormalizationCommit(scope, generation),
                                              field_rules_hash=rules_hash,
                                              document_links=links)
            with self._session(self._facts.path, sqlite_policy=self._sqlite_policy) as formal, SQLiteTransaction(formal):
                if ReadCompanyPublicationIdentity(formal) != publication.identity:
                    raise ValueError("company_normalization_confirmation_changed")
            source.run("UPDATE company_round_intent SET confirmed_content_hash=? WHERE scope=?",
                       (publication.identity.content_hash, scope))
            return publication.changed_codes

    def resume_prepared_fields(self, cutoff: datetime) -> None:
        """Finish the staged field generation before a resumed step can recompute a different scope."""
        with self._session(self.path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as source, SQLiteTransaction(source):
            intents = source.run("""SELECT i.scope,i.generation,g.generation,g.normalized_hash
                FROM company_round_intent i LEFT JOIN company_round_generation g ON g.scope=i.scope
                WHERE i.confirmed_content_hash IS NULL LIMIT 2""").fetchall()
            if not intents:
                return
            if len(intents) != 1:
                raise ValueError("company_normalization_generation_changed")
            scope, generation, staged, digest = intents[0]
            identity = ReadCompanyPublicationIdentity(source)
            if (identity is None or identity.content_hash != digest or generation != staged
                or generation != bytes.fromhex(CanonicalDigest((scope, _identity_values(identity))))
                or _financial_scoring_receipts(source, scope)):
                raise ValueError("company_normalization_generation_changed")
            codes = tuple(row[0] for row in source.run("SELECT code FROM company_facts ORDER BY code"))
        self._publish_scope(scope, codes, cutoff)

    def recover_publication_seal(self) -> bool:
        """Restore only an exact committed head with an unacknowledged intent.

        This never starts a new publication or treats the mutable normalized
        file's checksum as authoritative. A bad ordinary formal head is refused.
        """
        if not self.path.exists() or not self._facts.path.exists():
            return False
        with self._session(self.path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as source, SQLiteTransaction(source):
            scopes = tuple(row[0] for row in source.run("SELECT scope FROM company_round_intent WHERE confirmed_content_hash IS NULL ORDER BY scope"))
            codes = tuple(row[0] for row in source.run("SELECT code FROM company_facts ORDER BY code"))
        if len(scopes) != 1 or not codes:
            return False
        with self._session(self._facts.path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as formal:
            identity = ReadCompanyPublicationIdentity(formal)
            marker = formal.run("SELECT 1 FROM company_normalization_commit WHERE scope=?", (scopes[0],)).fetchone()
        if identity is None or marker is None:
            return False
        self._publish_scope(scopes[0], codes, identity.published_at, restore_only=True)
        return True

    def publish_fields(
        self,
        codes: tuple[str, ...],
        fields: tuple[CompanyFieldConclusion, ...],
        receipts: tuple[CompanyInputReceipt, ...],
        cutoff: datetime,
        *,
        field_rules_hash: bytes,
    ) -> tuple[str, ...]:
        """Publish each requested issuer's complete prepared field snapshot; never repair a document."""
        if (not codes or codes != tuple(sorted(set(codes))) or cutoff.utcoffset() is None
            or any(item.code not in codes for item in fields) or any(item.code not in codes for item in receipts)
            or field_rules_hash != CompanyFieldProofRulesHash()):
            raise ValueError("company_normalization_fields_invalid")
        with self._session(self.path, sqlite_policy=self._sqlite_policy) as connection, SQLiteTransaction(connection):
            if _require_current_field_rules(connection) != field_rules_hash:
                raise ValueError("company_normalization_field_rules_changed")
            if tuple(fact.code for fact in ReadCompanyFactRows(connection, codes)) != codes:
                raise ValueError("company_round_population_missing")
            previous = ReadCompanyFieldResults(connection, codes)
            ordered = tuple(sorted(fields, key=lambda item: (item.code, item.event_id, item.field)))
            parent, sources = ReadCompanyPublicationIdentity(connection), _sources(connection)
            if parent is None:
                raise ValueError("company_normalization_identity_missing")
            matches = previous == ordered and set(receipts).issubset(ReadCompanyNormalizationReceipts(connection))
            scope = CanonicalDigest(("field_proof", codes, cutoff, field_rules_hash.hex(), _prepared_digest(ordered, receipts)))
            generation_row = connection.run("SELECT generation FROM company_round_generation WHERE scope=?", (scope,)).fetchone()
            if matches and generation_row is None:
                with self._session(self._facts.path, sqlite_policy=self._sqlite_policy) as formal, SQLiteTransaction(formal):
                    if _has_field_rules(formal, field_rules_hash) and ordered == ReadCompanyFieldResults(formal, codes) and set(receipts).issubset(ReadCompanyNormalizationReceipts(formal)):
                        return ()
        if generation_row is not None:
            return self._publish_scope(scope, codes, cutoff)
        self._check_cancelled()
        identity = parent if matches else self._normalized.publish((), dict(sources), parent, cutoff,
                                            receipts=receipts, field_results=ordered, field_rules_hash=field_rules_hash).identity
        with self._session(self.path, sqlite_policy=self._sqlite_policy) as connection, SQLiteTransaction(connection, immediate=True):
            if ReadCompanyPublicationIdentity(connection) != identity:
                raise ValueError("company_normalization_generation_changed")
            generation = bytes.fromhex(CanonicalDigest((scope, _identity_values(identity))))
            connection.run("INSERT OR IGNORE INTO company_round_generation VALUES(?,?,?)",
                           (scope, generation, identity.content_hash))
        return self._publish_scope(scope, codes, cutoff)

    def clean(self) -> None:
        self._clean_material()

    def publish_prepared(
        self, codes: tuple[str, ...], facts: tuple[CompanyFacts, ...],
        fields: tuple[CompanyFieldConclusion, ...], receipts: tuple[CompanyInputReceipt, ...],
        links: tuple[CompanyPublishedEvidenceLink, ...], cutoff: datetime, *,
        field_rules_hash: bytes, sources: tuple[tuple[str, str], ...] = (),
        row_cache: CompanyFactRowCache | None = None,
    ) -> tuple[str, ...]:
        """Stage complete typed issuer snapshots, then use the sole formal publisher.

        Parsing, source qualification and proof preparation finish before this
        call. No document recovery, network or maintenance belongs to commit.
        """
        members = frozenset(codes)
        if not codes:
            raise ValueError("company_prepared_codes_empty")
        if len(codes) != len(members):
            raise ValueError("company_prepared_codes_duplicate")
        if codes != tuple(sorted(members)):
            raise ValueError("company_prepared_codes_unordered")
        if cutoff.utcoffset() is None:
            raise ValueError("company_prepared_cutoff_timezone_required")
        if any(item.code not in members for item in facts):
            raise ValueError("company_prepared_fact_outside_scope")
        if any(item.code not in members for item in fields):
            raise ValueError("company_prepared_field_outside_scope")
        if any(item.code not in members for item in receipts):
            raise ValueError("company_prepared_receipt_outside_scope")
        if any(item.code not in members for item in links):
            raise ValueError("company_prepared_link_outside_scope")
        if not isinstance(field_rules_hash, bytes) or len(field_rules_hash) != 32:
            raise ValueError("company_prepared_rules_hash_invalid")
        if field_rules_hash != CompanyFieldProofRulesHash():
            raise CompanyPreparedRulesChanged()
        ordered = tuple(sorted(fields, key=lambda item: (item.code, item.event_id, item.field)))
        prepared = CanonicalDigest(("prepared", codes, cutoff, facts, _prepared_digest(ordered, receipts), links, sources, field_rules_hash.hex()))
        # Only the collection handle is shared, never a transaction or formal
        # reader. A finite deadline needs a fresh busy timeout for each write.
        stamp = self.path.stat() if self._io_budget is None or self._io_budget.deadline is None else None
        with self._session(self.path, sqlite_policy=self._sqlite_policy) as snapshot:
            writer = _PublicationWriter(snapshot, stamp) if stamp is not None else None
            with SQLiteTransaction(snapshot):
                parent = ReadCompanyPublicationIdentity(snapshot)
                if parent is None:
                    raise ValueError("company_normalization_identity_missing")
                scope = CanonicalDigest((prepared, _identity_values(parent)))
                generation = snapshot.run("SELECT generation FROM company_round_generation WHERE scope=?", (scope,)).fetchone()
                if generation is not None and snapshot.run(
                    "SELECT 1 FROM company_round_intent WHERE scope=? AND confirmed_content_hash IS NOT NULL", (scope,),
                ).fetchone() is not None:
                    return ()
                previous = {item.code: item for item in ReadCompanyFactRows(snapshot, codes, row_cache=row_cache)}
                changed = tuple(item for item in facts if item != previous.get(item.code))
                source_pairs = _sources(snapshot)
            if generation is not None:
                return self._publish_scope(scope, codes, cutoff, row_cache=row_cache, writer=writer)
            self._check_cancelled()
            bound_sources = dict(source_pairs)
            for key, supplier in sources:
                BindCompanyEvidenceSource(bound_sources, key, supplier)
            identity = self._normalized.publish(changed, bound_sources, parent, cutoff,
                receipts=receipts, field_results=ordered, field_rules_hash=field_rules_hash, document_links=links).identity
            # A previously confirmed payload can become current again after an issuer
            # revision. A retry belongs to the exact normalized head it will publish.
            scope = CanonicalDigest((prepared, _identity_values(identity)))
            with self._publication_write(writer) as connection:
                if ReadCompanyPublicationIdentity(connection) != identity:
                    raise ValueError("company_normalization_generation_changed")
                # The sole writer has checked the complete field key set whenever
                # the global rule identity changed. Only that commit renews seed's
                # prepared-field identity; a partial caller cannot self-sign it.
                connection.run("UPDATE company_normalization_seed SET field_rules_hash=? WHERE singleton=1 AND complete=1", (field_rules_hash,))
                connection.run("INSERT INTO company_round_generation VALUES(?,?,?)",
                    (scope, bytes.fromhex(CanonicalDigest((scope, _identity_values(identity)))), identity.content_hash))
            return self._publish_scope(scope, codes, cutoff, row_cache=row_cache, writer=writer)

    def _check_cancelled(self) -> None:
        if self._io_budget is not None:
            self._io_budget.check()
        if self._cancel_requested is not None and self._cancel_requested():
            raise InterruptedError("company_round_cancelled")


def _intent_parent(row: tuple[object, ...]) -> CompanyPublicationIdentity | None:
    if row[1] is None:
        return None
    if not isinstance(row[1], bytes) or not isinstance(row[2], bytes):
        raise ValueError("company_normalization_intent_invalid")
    return CompanyPublicationIdentity(row[1], row[2], RequireCompanyTime(row[3]))


def HasCompanyNormalizationReceipt(
    source: SQLiteConnection, formal: SQLiteConnection, current: CompanyPublicationIdentity, head: CompanyPublicationIdentity,
) -> bool:
    """Match the two different content hashes through the same confirmed publication generation."""
    for scope, generation in source.run("""SELECT g.scope,g.generation FROM company_round_generation g
        JOIN company_round_intent i ON i.scope=g.scope AND i.generation=g.generation
        WHERE g.normalized_hash=? AND i.confirmed_content_hash=?""", (current.content_hash, head.content_hash)):
        if formal.run("""SELECT 1 FROM company_normalization_commit WHERE scope=? AND generation=?
            AND content_hash=? AND extraction_hash=? AND published_at=?""",
            (scope, generation, head.content_hash, head.extraction_hash, EncodeCompanyTime(head.published_at))).fetchone():
            return True
    return False


def ReadClosedCompanyFinancialObservations(
    connection: SQLiteConnection, query: StructuredCompanyQuery, codes: tuple[str, ...], cutoff: datetime,
) -> tuple[CompanyFinancialSourceObservation, ...]:
    """Require a completed page ledger and use only the issuer revisions in that exact fixed round."""
    scope = SQLiteCompanyNormalizedIndex._scope(query, codes, cutoff)
    if _financial_watermark(connection, query, scope, codes, cutoff) is None:
        return ()
    return ReadRoundLatestCompanyFinancialObservations(connection, scope)


def _financial_watermark(
    connection: SQLiteConnection, query: StructuredCompanyQuery, scope: str, codes: tuple[str, ...], cutoff: datetime,
) -> str | None:
    if isinstance(query, CompanyLatestFinancialQuery):
        return ReadCompanyLatestFinancialSeries(connection, query, codes, cutoff).watermark
    pages = tuple(tuple(row) for row in connection.run(
        "SELECT page,pages,total,raw_count,response_hash FROM company_round_page WHERE scope=? ORDER BY page", (scope,),
    ))
    if not pages or pages[-1][0] != pages[-1][1]:
        return None
    last, declared_pages, total, _, _ = pages[-1]
    if (last != len(pages) or sum(row[3] for row in pages) != total
        or any((page, declared_pages, total) != row[:3] for page, row in enumerate(pages, 1))):
        raise CompanyInputValidationFailure("company_round_count_mismatch")
    return CanonicalDigest((scope, pages))


def _has_field_rules(connection: SQLiteConnection, rules_hash: bytes) -> bool:
    row = connection.run("SELECT rules_hash FROM company_field_proof_rule WHERE singleton=1").fetchone()
    return row is not None and row[0] == rules_hash


def _same_field_rules(source: SQLiteConnection, formal: SQLiteConnection) -> bool:
    source_rule = source.run("SELECT rules_hash FROM company_field_proof_rule WHERE singleton=1").fetchone()
    formal_rule = formal.run("SELECT rules_hash FROM company_field_proof_rule WHERE singleton=1").fetchone()
    seed = source.run("SELECT field_rules_hash FROM company_normalization_seed WHERE singleton=1 AND complete=1").fetchone()
    return source_rule is not None and formal_rule is not None and seed is not None and source_rule[0] == formal_rule[0] == seed[0]


def _require_current_field_rules(connection: SQLiteConnection) -> bytes:
    row = connection.run("SELECT field_rules_hash FROM company_normalization_seed WHERE singleton=1 AND complete=1").fetchone()
    rules_hash = CompanyFieldProofRulesHash()
    if row is None or row[0] != rules_hash or not _has_field_rules(connection, rules_hash):
        raise ValueError("company_normalization_field_rules_changed")
    return rules_hash


def _sources(connection: SQLiteConnection) -> tuple[tuple[str, str], ...]:
    return tuple((row[0], DecodeCompanyLabel(EVIDENCE_SOURCES, row[1])) for row in connection.run(
        "SELECT source_key,source FROM company_evidence_ref ORDER BY source_key",
    ))


def _decode_receipt(row: Row) -> CompanyInputReceipt:
    return CompanyInputReceipt(row[0], row[1], row[2], row[3], row[4], row[5], RequireCompanyTime(row[6]), row[7], row[8])


def ReadCompanyNormalizationReceipts(connection: SQLiteConnection, *, include_financial_scoring: bool = True) -> tuple[CompanyInputReceipt, ...]:
    # Formal visibility witnesses belong to the committed destination, never to the staged inputs.
    predicate = "" if include_financial_scoring else "AND (source<>'eastmoney_financial' OR source_key NOT GLOB 'scoring:*') "
    return tuple(_decode_receipt(row) for row in connection.run(
        "SELECT * FROM company_input_receipt WHERE policy_id NOT GLOB ? AND policy_id NOT GLOB ? " + predicate +
        "ORDER BY source,source_key,code,record_hash,extraction_hash", (COMPANY_RISK_ADOPTION + "*", COMPANY_FINANCIAL_ADOPTION + "*"),
    ))


def _financial_scoring_receipts(connection: SQLiteConnection, scope: str) -> tuple[CompanyInputReceipt, ...]:
    return tuple(_decode_receipt(row) for row in connection.run(
        "SELECT * FROM company_input_receipt WHERE source='eastmoney_financial' AND source_key GLOB ? AND policy_id=? "
        "ORDER BY source_key,code,record_hash,extraction_hash",
        (f"scoring:{scope}:*", COMPANY_FINANCIAL_SCORING_POLICY_PREFIX + scope),
    ))


def _identity_values(identity: CompanyPublicationIdentity) -> tuple[str, str, datetime]:
    return identity.content_hash.hex(), identity.extraction_hash.hex(), identity.published_at


def _prepared_digest(
    conclusions: tuple[CompanyFieldConclusion, ...], inputs: tuple[CompanyInputReceipt, ...],
) -> str:
    fields = tuple((item.code, item.event_id, item.field, item.value, item.state, item.applicable, item.reason,
                    tuple((proof.source, proof.source_key, proof.record_hash, proof.body_hash.hex(), proof.rule_id,
                           proof.published_at, proof.start_line, proof.end_line, proof.quote, proof.unit, proof.subject.value)
                          for proof in item.evidence)) for item in conclusions)
    receipts = tuple((item.source, item.source_key, item.code, item.record_hash, item.extraction_hash.hex(),
                      item.body_hash.hex() if item.body_hash is not None else None, item.published_at, item.outcome, item.policy_id)
                     for item in inputs)
    return CanonicalDigest((fields, receipts))


def CompanyNormalizationBaselineDigest(baseline: CompanyNormalizationBaseline) -> str:
    content: tuple[object, ...] = (baseline.facts, _prepared_digest(baseline.fields, baseline.receipts), baseline.sources,
                            _identity_values(baseline.identity), baseline.field_rules_hash.hex(), baseline.document_links, baseline.financial_observations)
    if baseline.evidence_adoptions:
        content = (*content, CompanyEvidenceAdoptionWitnessDigest(baseline.evidence_adoptions))
    return CanonicalDigest(content)


def ReadCompanyNormalizationBaseline(connection: SQLiteConnection) -> CompanyNormalizationBaseline:
    """Decode only the current complete schema and its actual current proof stamp."""
    identity = ReadCompanyPublicationIdentity(connection)
    rules_hash = CompanyFieldProofRulesHash()
    if identity is None or not _has_field_rules(connection, rules_hash):
        raise ValueError("company_normalization_current_baseline_required")
    codes = tuple(row[0] for row in connection.run("SELECT code FROM company_facts ORDER BY code"))
    if not 1 <= len(codes) <= 12000:
        raise ValueError("company_normalization_baseline_population_invalid")
    facts = ReadCompanyFactRows(connection, codes)
    ProjectCompanyEvidenceAdoptions(connection, facts, identity.extraction_hash)
    return CompanyNormalizationBaseline(facts, ReadCompanyFieldResults(connection, codes),
        ReadCompanyNormalizationReceipts(connection), _sources(connection), identity, rules_hash,
        ReadCompanyDocumentLinks(connection, codes), ReadCompanyFinancialObservations(connection, codes),
        ReadCompanyEvidenceAdoptionWitnesses(connection))


__all__ = [
    "HasCompanyNormalizationReceipt",
    "ReadClosedCompanyFinancialObservations",
    "CompanyNormalizationBaseline",
    "CompanyNormalizationBaselineDigest",
    "CompanyPreparedRulesChanged",
    "ReadCompanyNormalizationBaseline",
    "ReadCompanyNormalizationReceipts",
    "SQLiteCompanyNormalizedIndex",
]
