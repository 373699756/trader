"""Find issuer originals for the closed latest batch using exact, current financial needs."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from trader.download.domain.company_evidence import Disclosure, EvidenceMarket
from trader.download.domain.company_financial_admission import CompanyFinancialRevisionProof
from trader.download.domain.company_financial_report import CompanyFinancialReportRequest
from trader.download.domain.company_source_records import CompanyFinancialSourceObservation
from trader.download.domain.company_sync import CompanySyncRoundScope
from trader.download.infra.company_fact_inputs import DecodeCompanyDisclosure, ReadCompanyRevisionWindow
from trader.download.infra.company_financial_publication import (
    IsCompanyFinancialCorrectionForPeriod,
    IsCompanyFinancialOriginal,
)
from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.infra.sqlite_connection import SQLiteConnection


@dataclass(frozen=True, slots=True)
class CompanyFinancialDirectoryLookup:
    request: CompanyFinancialReportRequest
    source_hash: str

    @property
    def identity(self) -> str:
        return CanonicalDigest((self.request, self.source_hash))

    def query_scope(self, cutoff: datetime) -> str:
        day = self.request.disclosed_at.date()
        start = max(day - timedelta(days=1), cutoff.date() - timedelta(days=365))
        end = min(day + timedelta(days=1), cutoff.date())
        # A still-open disclosure day can change between two intraday runs.
        checked_through = cutoff.isoformat() if end == cutoff.date() else end.isoformat()
        return CanonicalDigest((self.identity, start, checked_through))


class CompanyFinancialDocumentWork:
    def __init__(
        self,
        read_reports: Callable[[], tuple[CompanyFinancialSourceObservation, ...] | None],
        codes: tuple[str, ...],
        scope: CompanySyncRoundScope,
        proofs: tuple[CompanyFinancialRevisionProof, ...],
    ) -> None:
        self._read_reports = read_reports
        self._codes = frozenset(codes)
        self._scope = scope
        self._scope_id = scope.identity
        self._proved = {(p.original.codes[0], p.report_date, p.source_record_hash): p.original
                        for p in proofs if p.checked_through == scope.cutoff}
        self._targets: dict[str, CompanyFinancialSourceObservation] | None = None
        self._unused: set[str] = set()
        self._changed: set[str] = set()
        self._latest: dict[str, CompanyFinancialSourceObservation] = {}
        self._correction_codes: set[str] = set()
        self._correction_versions: dict[str, str] = {}
        self._ordinary: dict[str, Disclosure] = {}
        self._refresh_corrections = True
        self._unverified_codes: set[str] = set()
        self._unmatched_originals: set[str] = set()
        self._blocked = False
        self._settled = False

    @property
    def unavailable(self) -> bool:
        return bool(self._unverified_codes)

    @property
    def unverified_codes(self) -> tuple[str, ...]:
        """Count an issuer once even when both the original and a correction lack proof."""
        return tuple(sorted(self._unverified_codes))

    @property
    def unmatched_originals(self) -> tuple[str, ...]:
        """Only a completed disclosure-date lookup can confirm no matching full report."""
        return tuple(sorted(self._unmatched_originals))

    @property
    def settled(self) -> bool:
        return self._settled

    @property
    def blocked(self) -> bool:
        """Distinguish an unresolved request or body from exhausted source evidence."""
        return self._blocked

    def observe_directory(self, rows: tuple[Disclosure, ...], *, window_changed: bool = False) -> None:
        if self._targets is None:
            return
        if window_changed:
            self._refresh_corrections = True
            self._settled = False
        for item in rows:
            previous = self._correction_versions.get(item.identity)
            current = self._latest.get(item.codes[0]) if len(item.codes) == 1 else None
            correction_changed = previous != item.digest and (previous is not None or current is not None
                and IsCompanyFinancialCorrectionForPeriod(item.title, current.financial.report_date))
            original_changed = (current is not None and IsCompanyFinancialOriginal(item.title, current.financial.report_date)
                and (current.financial.code not in self._targets or current.financial.code in self._ordinary
                     and self._ordinary[current.financial.code] != item))
            if correction_changed or original_changed:
                self._refresh_corrections = True
                self._settled = False
            elif any(code in self._targets for code in item.codes):
                self._changed.update(item.codes)
                self._settled = False

    def pending_financial_targets(self, connection: SQLiteConnection) -> tuple[CompanyFinancialSourceObservation, ...]:
        """Return the pre-dispatch retirement candidates without consuming them or looking up a new directory."""
        if self._targets is None:
            reports = self._read_reports()
            if reports is None:
                return ()
            self._latest = {item.financial.code: item for item in reports if item.financial.code in self._codes
                            and item.financial.report_date < item.source_notice_at.date()}
        if self._refresh_corrections:
            self._targets = {code: item for code, item in self._latest.items()
                             if item.missing_fields or (*item.business_key, item.record_hash) in self._proved}
            self._correction_codes.clear()
            self._correction_versions.clear()
            self._ordinary.clear()
            windows: dict[tuple[str, date], bool] = {}
            rows = connection.run("""SELECT c.code,d.*
                FROM disclosures d JOIN disclosure_codes c ON c.disclosure_id=d.id
                WHERE d.source='cninfo' AND d.kind='announcement' AND d.title LIKE '%年%报%告%'
                AND d.published_at BETWEEN ? AND ?
                AND (SELECT COUNT(*) FROM disclosure_codes m WHERE m.disclosure_id=d.id)=1""",
                ((self._scope.cutoff.date() - timedelta(days=365)).isoformat(), self._scope.cutoff.isoformat()))
            for row in rows:
                code = row["code"]
                target = self._latest.get(code)
                if target is None:
                    continue
                period = target.financial.report_date
                if IsCompanyFinancialCorrectionForPeriod(row["title"], period):
                    self._targets[code] = target
                    self._correction_codes.add(code)
                    self._correction_versions[row["source_key"]] = row["record_hash"]
                    self._ordinary.pop(code, None)
                elif (code not in self._targets and not row["body_checked"]
                    and target.source_updated_at is not None
                    and target.source_updated_at.date() == target.source_notice_at.date()
                    and row["published_at"][:10] == target.source_notice_at.date().isoformat()
                    and IsCompanyFinancialOriginal(row["title"], period)):
                    key = EvidenceMarket(code), period
                    if key not in windows:
                        windows[key] = bool(ReadCompanyRevisionWindow(
                            connection, key[0], period + timedelta(days=1), self._scope.cutoff,
                        ))
                    if windows[key]:
                        self._ordinary[code] = DecodeCompanyDisclosure(row)
                        self._targets[code] = target
            self._refresh_corrections = False
            self._unused.clear()
            self._changed.update(self._targets)
        if self._targets is None or not self._changed:
            return ()
        return tuple(item for code, item in self._targets.items() if code in self._changed
                     and code not in self._correction_codes and (*item.business_key, item.record_hash) not in self._proved)

    def next_material(
        self,
        connection: SQLiteConnection,
        can_process: Callable[[Disclosure], bool],
        *,
        has_receipt: Callable[[Disclosure, bytes], bool] | None = None,
        unused_targets: Callable[[tuple[CompanyFinancialSourceObservation, ...]], frozenset[str]] | None = None,
        skip_failed_bodies: bool = False,
    ) -> Disclosure | CompanyFinancialDirectoryLookup | None:
        if self._settled:
            return None
        self._unverified_codes.clear()
        self._unmatched_originals.clear()
        self._blocked = False
        candidates = self.pending_financial_targets(connection)
        if self._targets is None:
            return None
        if not self._targets:
            self._settled = True
            return None
        # The supplier's latest row in this batch can predate a confirmed
        # report. Check before either looking up a directory or reading a body.
        if self._changed:
            self._unused.difference_update(self._changed)
            if candidates and unused_targets is not None:
                self._unused.update(unused_targets(candidates))
            self._changed.clear()
        required_codes = tuple(code for code in self._targets if code not in self._unused and code not in self._ordinary)
        originals: set[str] = set()
        corrections: set[tuple[str, str]] = set()
        cutoff = self._scope.cutoff
        pending_body = False
        rows = connection.run("""
            SELECT d.*, c.code FROM json_each(?) selected
            CROSS JOIN disclosure_codes c ON c.code=selected.value CROSS JOIN disclosures d ON d.id=c.disclosure_id
            WHERE d.source='cninfo' AND d.kind='announcement' AND d.published_at BETWEEN ? AND ?
              AND (SELECT COUNT(*) FROM disclosure_codes m WHERE m.disclosure_id=d.id)=1
            ORDER BY d.published_at DESC, d.source_key""",
            (json.dumps(required_codes), (cutoff.date() - timedelta(days=365)).isoformat(), cutoff.isoformat()))
        for row in rows:
            target = self._targets[row["code"]]
            code, period = target.business_key
            original = IsCompanyFinancialOriginal(row["title"], period)
            correction = IsCompanyFinancialCorrectionForPeriod(row["title"], period)
            if not (original or correction) or row["published_at"][:10] <= period.isoformat():
                continue
            item = DecodeCompanyDisclosure(row)
            proved = self._proved.get((code, period, target.record_hash))
            if original and item != proved and item.published_at.date() != target.source_notice_at.date():
                continue
            if not target.missing_fields and item != proved and code not in self._correction_codes:
                continue
            if original:
                originals.add(code)
                # A correction creates an immediate need for the original. A complete
                # revision window is still required to admit it as issuer evidence.
                if code in self._correction_codes and item != proved and not ReadCompanyRevisionWindow(
                    connection, EvidenceMarket(code), period + timedelta(days=1), cutoff,
                ):
                    self._unverified_codes.add(code)
            if correction:
                corrections.add((code, item.published_at.date().isoformat()))
            if not row["body_checked"]:
                if can_process(item):
                    return item
                if not skip_failed_bodies:
                    self._blocked = True
                self._unverified_codes.add(code)
                pending_body = True
            elif not row["body_retained"]:
                # Cleanup releases only the file, keeping its hash. Without the
                # matching publication receipt, a missing body is still a gap.
                body = row["body_hash"]
                if not isinstance(body, bytes) or len(body) != 32 or has_receipt is None or not has_receipt(item, body):
                    self._blocked = True
                self._unverified_codes.add(code)
        for code in required_codes:
            target = self._targets[code]
            period = target.financial.report_date
            if not target.missing_fields and code not in self._correction_codes:
                if code not in originals:
                    self._unverified_codes.add(code)
                continue
            anchors = []
            if code not in originals:
                anchors.append(target.source_notice_at)
            updated = target.source_updated_at
            if (updated is not None and updated.date() > target.source_notice_at.date()
                and (code, updated.date().isoformat()) not in corrections):
                anchors.append(updated)
            for anchor in anchors:
                if not cutoff.date() - timedelta(days=365) <= anchor.date() <= cutoff.date():
                    self._unverified_codes.add(code)
                    continue
                work = CompanyFinancialDirectoryLookup(CompanyFinancialReportRequest(code, period, anchor), target.record_hash)
                if connection.run("SELECT 1 FROM company_source_task WHERE scope=? AND family='financial_directory_failure' AND task=?",
                                  (self._scope_id, work.identity)).fetchone() is not None:
                    self._blocked = True
                    self._unverified_codes.add(code)
                    continue
                if connection.run("SELECT 1 FROM company_source_task WHERE scope=? AND family='financial_directory' AND task=?",
                                  (work.query_scope(cutoff), work.identity)).fetchone() is None:
                    return work
                if anchor == target.source_notice_at and code not in originals:
                    self._unmatched_originals.add(code)
                self._unverified_codes.add(code)
        # A complete supplier row still needs an issuer original. Only use
        # matching entries in the reconciled directory, never a guessed URL.
        for code, item in tuple(self._ordinary.items()):
            if code in self._unused:
                continue
            current = connection.run("""SELECT body_checked FROM disclosures
                WHERE source=? AND source_key=? AND record_hash=?""", (item.source, item.identity, item.digest)).fetchone()
            if current is None or current[0]:
                del self._ordinary[code]
                del self._targets[code]
                continue
            if can_process(item):
                return item
            if not skip_failed_bodies:
                self._blocked = True
            self._unverified_codes.add(code)
            pending_body = True
        self._settled = not pending_body
        return None


__all__ = ["CompanyFinancialDirectoryLookup", "CompanyFinancialDocumentWork"]
