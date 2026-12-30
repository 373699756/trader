from dataclasses import replace
from datetime import date

from trader.download.infra.price_columns import PublishedTrainingFields
from trader.training.domain.daily_training_input import FrozenDailyInputDescriptor
from trader.training.domain.tomorrow_training_input import (
    TOMORROW_TRAINING_ALPHA_NAMES,
    TOMORROW_TRAINING_ALPHA_UNITS,
    EvaluateTomorrowTrainingInput,
)


def _descriptor() -> FrozenDailyInputDescriptor:
    return FrozenDailyInputDescriptor(
        manifest_hash="a" * 64,
        source_identity="baostock_daily_core",
        source_cutoff=date(2026, 8, 31),
        requested_sessions=2000,
        primary_key=("code", "trade_date"),
        fields=PublishedTrainingFields(),
        raw_qfq_layout="same_row",
        row_hash_algorithm="sha256",
        frozen=True,
    )


def test_compatible_frozen_daily_input_binds_six_alpha_contract_and_parent_hash() -> None:
    descriptor = _descriptor()

    report = EvaluateTomorrowTrainingInput(
        descriptor,
        expected_manifest_hash=descriptor.manifest_hash,
        expected_source_cutoff=descriptor.source_cutoff,
    )

    assert report.status == "compatible"
    assert report.parent_manifest_hash == descriptor.manifest_hash
    assert report.input_descriptor_hash == descriptor.content_hash
    assert report.feature_names == TOMORROW_TRAINING_ALPHA_NAMES
    assert report.feature_units == TOMORROW_TRAINING_ALPHA_UNITS
    assert report.failure_reasons == ()
    assert report.training_started is False
    assert report.terminal_holdout_opened is False
    assert report.production_authority is False
    assert report.automatic_model_update is False


def test_incompatible_input_reports_all_contract_failures_without_training() -> None:
    fields = tuple(
        replace(field, unit="percent") if field.name == "qfq_close" else field
        for field in _descriptor().fields
        if field.name != "qfq_amount"
    )
    descriptor = replace(
        _descriptor(),
        source_identity="score_baostock_daily_core_v1",
        source_cutoff=date(2026, 9, 1),
        requested_sessions=1500,
        primary_key=("trade_date", "code"),
        fields=fields,
        raw_qfq_layout="separate_rows",
        row_hash_algorithm="md5",
        frozen=False,
        production_authority=True,
    )

    report = EvaluateTomorrowTrainingInput(
        descriptor,
        expected_manifest_hash="b" * 64,
        expected_source_cutoff=date(2026, 8, 31),
    )

    assert report.status == "incompatible"
    assert report.parent_manifest_hash == "b" * 64
    assert report.input_manifest_hash == "a" * 64
    assert set(report.failure_reasons) == {
        "field_qfq_amount_missing",
        "field_qfq_close_unit_invalid",
        "input_not_frozen",
        "manifest_hash_mismatch",
        "primary_key_invalid",
        "production_authority_forbidden",
        "raw_qfq_layout_invalid",
        "requested_sessions_invalid",
        "row_hash_algorithm_invalid",
        "source_cutoff_mismatch",
        "source_identity_invalid",
    }
    assert report.training_started is False
    assert report.terminal_holdout_opened is False
    assert report.production_authority is False
    assert report.automatic_model_update is False


def test_extra_source_fields_do_not_break_the_consumer_contract() -> None:
    original = _descriptor()
    descriptor = replace(
        original, fields=(*original.fields, replace(original.fields[0], name="supplier_extension")),
    )

    report = EvaluateTomorrowTrainingInput(
        descriptor,
        expected_manifest_hash=descriptor.manifest_hash,
        expected_source_cutoff=descriptor.source_cutoff,
    )

    assert report.status == "compatible"


def test_recent_production_calendar_does_not_qualify_the_research_archive() -> None:
    descriptor = replace(_descriptor(), requested_sessions=800)
    report = EvaluateTomorrowTrainingInput(
        descriptor, expected_manifest_hash=descriptor.manifest_hash, expected_source_cutoff=descriptor.source_cutoff,
    )
    assert report.failure_reasons == ("requested_sessions_invalid",)


def test_dynamic_consumer_cutoff_is_compatible_only_when_bound_by_the_consumer() -> None:
    descriptor = replace(_descriptor(), source_cutoff=date(2026, 9, 2))

    compatible = EvaluateTomorrowTrainingInput(
        descriptor,
        expected_manifest_hash=descriptor.manifest_hash,
        expected_source_cutoff=date(2026, 9, 2),
    )
    stale = EvaluateTomorrowTrainingInput(
        descriptor,
        expected_manifest_hash=descriptor.manifest_hash,
        expected_source_cutoff=date(2026, 9, 1),
    )

    assert compatible.status == "compatible"
    assert stale.failure_reasons == ("source_cutoff_mismatch",)
