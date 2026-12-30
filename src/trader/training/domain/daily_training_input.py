"""Validate the published daily history projection before sample reads or model reuse."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date

from trader.download.domain.published_history import DailyInputField
from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.training.domain.training_dates import MAX_TRAINING_SESSIONS

_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_SOURCE_IDENTITY = "baostock_daily_core"
_PRIMARY_KEY = ("code", "trade_date")
_RAW_QFQ_LAYOUT = "same_row"
_ROW_HASH_ALGORITHM = "sha256"

_REQUIRED_DAILY_FIELDS = (
    DailyInputField("code", "security_code"),
    DailyInputField("trade_date", "iso_date"),
    DailyInputField("board", "board_id"),
    DailyInputField("raw_open", "cny_per_share"),
    DailyInputField("raw_high", "cny_per_share"),
    DailyInputField("raw_low", "cny_per_share"),
    DailyInputField("raw_close", "cny_per_share"),
    DailyInputField("raw_volume", "shares"),
    DailyInputField("raw_amount", "cny"),
    DailyInputField("raw_preclose", "cny_per_share"),
    DailyInputField("cell_status", "history_cell_status"),
    DailyInputField("qfq_open", "cny_per_share_qfq"),
    DailyInputField("qfq_high", "cny_per_share_qfq"),
    DailyInputField("qfq_low", "cny_per_share_qfq"),
    DailyInputField("qfq_close", "cny_per_share_qfq"),
    DailyInputField("qfq_reconstruction_anchor", "iso_date"),
    DailyInputField("qfq_amount", "cny"),
)


@dataclass(frozen=True)
class FrozenDailyInputDescriptor:
    """Fields supplied by one published history snapshot, independent of scoring features."""

    manifest_hash: str
    source_identity: str
    source_cutoff: date
    requested_sessions: int
    primary_key: tuple[str, ...]
    fields: tuple[DailyInputField, ...]
    raw_qfq_layout: str
    row_hash_algorithm: str
    frozen: bool
    production_authority: bool = False
    content_hash: str = field(init=False)

    def __post_init__(self) -> None:
        if _SHA256.fullmatch(self.manifest_hash) is None:
            raise ValueError("Daily input manifest hash is invalid")
        if not self.fields or len({field.name for field in self.fields}) != len(self.fields):
            raise ValueError("Daily input fields must be present and unique")
        object.__setattr__(self, "fields", tuple(sorted(self.fields)))
        object.__setattr__(self, "content_hash", CanonicalDigest(self))


def DailyInputFailures(
    descriptor: FrozenDailyInputDescriptor,
    *,
    expected_manifest_hash: str,
    expected_source_cutoff: date,
    expected_sessions: int,
) -> tuple[str, ...]:
    """Report mismatches against the daily fields consumed by training."""

    if _SHA256.fullmatch(expected_manifest_hash) is None:
        raise ValueError("Daily input expected manifest hash is invalid")
    reasons: list[str] = []
    _append_if(descriptor.source_identity != _SOURCE_IDENTITY, "source_identity_invalid", reasons)
    _append_if(descriptor.source_cutoff != expected_source_cutoff, "source_cutoff_mismatch", reasons)
    _append_if(
        type(expected_sessions) is not int or not 1 <= expected_sessions <= MAX_TRAINING_SESSIONS
        or type(descriptor.requested_sessions) is not int or descriptor.requested_sessions != expected_sessions,
        "requested_sessions_invalid", reasons,
    )
    _append_if(descriptor.primary_key != _PRIMARY_KEY, "primary_key_invalid", reasons)
    _append_if(descriptor.raw_qfq_layout != _RAW_QFQ_LAYOUT, "raw_qfq_layout_invalid", reasons)
    _append_if(descriptor.row_hash_algorithm != _ROW_HASH_ALGORITHM, "row_hash_algorithm_invalid", reasons)
    _append_if(descriptor.manifest_hash != expected_manifest_hash, "manifest_hash_mismatch", reasons)
    _append_if(not descriptor.frozen, "input_not_frozen", reasons)
    _append_if(descriptor.production_authority, "production_authority_forbidden", reasons)
    reasons.extend(DailyFieldFailures(descriptor.fields))
    return tuple(sorted(set(reasons)))


def DailyFieldFailures(fields: tuple[DailyInputField, ...]) -> tuple[str, ...]:
    """Check the reader's projection even when the job uses a shorter diagnostic calendar."""
    supplied_fields = {field.name: field.unit for field in fields}
    reasons: list[str] = []
    for required in _REQUIRED_DAILY_FIELDS:
        supplied_unit = supplied_fields.get(required.name)
        if supplied_unit is None:
            reasons.append(f"field_{required.name}_missing")
        elif supplied_unit != required.unit:
            reasons.append(f"field_{required.name}_unit_invalid")
    return tuple(reasons)


def _append_if(condition: bool, reason: str, reasons: list[str]) -> None:
    if condition:
        reasons.append(reason)


__all__ = ["DailyFieldFailures", "DailyInputFailures", "FrozenDailyInputDescriptor"]
