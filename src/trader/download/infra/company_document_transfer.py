"""Match a completed PDF stream with its exact fixed-round reservation."""

import json
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from trader.download.application.company_failures import IsRetryableCompanySourceFailure
from trader.download.application.company_sync import (
    CompanyDocumentRequestIntent,
    CompanyDocumentTransfer,
    CompanyDocumentVerificationRetry,
)
from trader.download.infra.company_journal_projection import (
    DOCUMENT_REPLACED,
    DOCUMENT_RETRY_AT_PREFIX,
    DOCUMENT_VERIFICATION_ORIGIN_PREFIX,
    JournalStrings,
)
from trader.infra.atomic_files import AtomicWriteJson
from trader.infra.regular_file import OpenRegularFile
from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.infra.sqlite_connection import SQLiteConnection


def CompanyDocumentVerificationRetryFailure(wire_failure: str) -> str | None:
    """Return an existing retry category only for an observed transport failure."""
    reason = {"HttpTimeout": "timeout", "connection_failed": "http_transport_error",
              "transport_failed": "http_transport_error", "HttpConnectionError": "http_transport_error",
              "http_429": "rate_limited"}.get(wire_failure, wire_failure)
    return reason if IsRetryableCompanySourceFailure(reason) else None


def RetainCompanyDocumentTransfer(
    path: Path,
    intent: CompanyDocumentRequestIntent,
) -> None:
    transfer = intent.transfer
    if transfer is None or intent.status not in (200, 206) or transfer.size <= 0 or len(transfer.payload_hash) != 32:
        raise ValueError("company_document_transfer_invalid")
    payload = {
        "round_id": intent.round_id, "step": intent.step, "attempt": intent.attempt,
        "request_hash": intent.request_hash, "state_hash": intent.state_hash, "status": intent.status,
        "code": transfer.code, "source_key": transfer.source_key, "record_hash": transfer.record_hash,
        "size": transfer.size, "payload_hash": transfer.payload_hash.hex(),
    }
    AtomicWriteJson(path, {**payload, "checksum": CanonicalDigest(payload)})


def ReadCompanyDocumentRequest(
    connection: SQLiteConnection,
    round_id: str,
    path: Path,
    check: Callable[[], None] | None,
) -> CompanyDocumentRequestIntent | None:
    row = connection.run("""SELECT s.step,r.attempt,r.request_hash,s.state_hash,r.observed,r.status,r.failure,s.failure,s.gaps
        FROM company_sync_step s JOIN company_sync_request r USING(round_id,family,step)
        JOIN company_sync_round active USING(round_id)
        WHERE s.round_id=? AND s.family='announcements' AND active.active=1 AND s.source_required=1
        AND (s.complete=0 OR (s.can_continue=0 AND (s.failure='source_attempt_unconfirmed'
            OR s.gaps LIKE '%"document_verification_failed"%')))
        AND s.step=(SELECT MAX(step) FROM company_sync_step WHERE round_id=s.round_id AND family=s.family)
        AND r.attempt=(SELECT MAX(attempt) FROM company_sync_request WHERE round_id=s.round_id AND family=s.family AND step=s.step)
        AND r.method='GET' AND r.host='static.cninfo.com.cn'
        AND NOT EXISTS(SELECT 1 FROM company_sync_step pending WHERE pending.round_id=s.round_id AND pending.complete=0
            AND (pending.family!=s.family OR pending.step!=s.step))""", (round_id,)).fetchone()
    if row is None:
        return None
    step, attempt, request_hash, state_hash, observed, status, wire_failure, step_failure, gaps = row
    markers = JournalStrings(gaps or "[]")
    origins = [int(gap[len(DOCUMENT_VERIFICATION_ORIGIN_PREFIX):]) for gap in markers if gap.startswith(DOCUMENT_VERIFICATION_ORIGIN_PREFIX)]
    if len(origins) > 1:
        return None
    # Only the exact original GET may still be unresolved alongside its independent verification.
    pending = {entry[0] for entry in connection.run("""SELECT attempt FROM company_sync_request
        WHERE round_id=? AND observed=0 AND failure!=? AND attempt!=? LIMIT 2""", (round_id, DOCUMENT_REPLACED, attempt))}
    unobserved_origin = None
    if origins:
        origin = connection.run("""SELECT r.attempt,r.observed FROM company_sync_step s JOIN company_sync_request r USING(round_id,family,step)
            WHERE s.round_id=? AND s.family='announcements' AND s.step=? AND s.step<? AND s.state_hash=? AND r.request_hash=?
            AND s.complete=1 AND s.failure='source_attempt_unconfirmed' AND r.failure=''
            AND r.method='GET' AND r.host='static.cninfo.com.cn'
            AND ((r.observed=1 AND r.status IN (200,206)) OR (r.observed=0 AND r.status IS NULL))
            AND r.attempt=(SELECT MAX(attempt) FROM company_sync_request WHERE round_id=s.round_id AND family=s.family AND step=s.step)
            """, (round_id, origins[0], step, state_hash, request_hash)).fetchone()
        if origin is None:
            return None
        if not origin[1]:
            unobserved_origin = origin[0]
    if pending != (set() if unobserved_origin is None else {unobserved_origin}):
        return None
    if observed and (wire_failure or status not in (200, 206)):
        reason = CompanyDocumentVerificationRetryFailure(wire_failure)
        if reason is None or step_failure != reason:
            return None
        stamps = [gap[len(DOCUMENT_RETRY_AT_PREFIX):] for gap in markers if gap.startswith(DOCUMENT_RETRY_AT_PREFIX)]
        if len(stamps) != 1 or len(origins) != 1:
            return None
        retry_at = datetime.fromisoformat(stamps[0])
        if retry_at.utcoffset() is None:
            raise ValueError("company_document_verification_retry_clock_invalid")
        return CompanyDocumentRequestIntent(round_id, step, attempt, request_hash, state_hash, status, None,
                                            CompanyDocumentVerificationRetry(origins[0], retry_at), unobserved_origin)
    if wire_failure or step_failure not in (None, "source_attempt_unconfirmed"):
        return None
    try:
        with OpenRegularFile(path, maximum_bytes=16384, check=check) as stream:
            payload = json.loads(stream.read())
        if (not isinstance(payload, dict) or payload.keys() != {
            "round_id", "step", "attempt", "request_hash", "state_hash", "status",
            "code", "source_key", "record_hash", "size", "payload_hash", "checksum",
        } or payload.pop("checksum") != CanonicalDigest(payload)):
            raise ValueError("company_document_receipt_checksum")
        if ((payload["round_id"], payload["step"], payload["attempt"], payload["request_hash"], payload["state_hash"])
            != (round_id, step, attempt, request_hash, state_hash)
            or type(payload["step"]) is not int or type(payload["attempt"]) is not int
            or type(payload["status"]) is not int or payload["status"] not in (200, 206) or observed and payload["status"] != status
            or type(payload["size"]) is not int or payload["size"] <= 0
            or not all(isinstance(payload[k], str) for k in ("code", "source_key", "record_hash", "payload_hash"))):
            raise ValueError("company_document_receipt_mismatch")
        digest = bytes.fromhex(payload["payload_hash"])
        if len(digest) != 32:
            raise ValueError("company_document_receipt_digest")
        transfer = CompanyDocumentTransfer(payload["code"], payload["source_key"], payload["record_hash"], payload["size"], digest)
        return CompanyDocumentRequestIntent(round_id, step, attempt, request_hash, state_hash, payload["status"], transfer,
                                            unobserved_origin=unobserved_origin)
    except (FileNotFoundError, ValueError, KeyError):
        if not observed and status is None and not origins:
            return CompanyDocumentRequestIntent(round_id, step, attempt, request_hash, state_hash, None, None,
                                                unobserved_origin=attempt)
        if unobserved_origin is not None:
            return None
        # An observed GET can be reconciled using an independently sealed exact original.
        return CompanyDocumentRequestIntent(round_id, step, attempt, request_hash, state_hash, status, None) if observed else None
