from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

from datetime import datetime, timedelta


import pytest

from tests.helpers.shared.module_boundaries import LayerImportViolations, SourceImports, SourceModuleName

from tests.helpers.recommendation.cycle_fixture import CycleFixtureDependencies, BuildCycleFixture

from tests.helpers.recommendation.review_helpers import BuildDeepSeekReview

from tests.helpers.recommendation.runtime.input_runtime import FreezeDependencies, MarketFixture, PrimeScoringCache, CycleRequestFixture

from tests.helpers.recommendation.publication.tomorrow_projection import EVALUATED_AT, _native_input

from tests.helpers.recommendation.selection.application.tomorrow_selection import (
    SelectionSnapshotReader,
    BuildSelectionSnapshot,
    BuildSelectionPolicy,
)

from trader.infra.atomic_files.json import AtomicReadJson, AtomicWriteJson

from trader.infra.clock.shanghai import ShanghaiClock


from trader.recommendation.application.pipeline.candidate_pool.candidate_pool_service import CandidateFilteringService

from trader.recommendation.application.pipeline.dynamic_filter.filter_executor import ScoredSelectionUseCase


from trader.recommendation.application.pipeline.final_selection.grouped_ranking import RankingSelectionService

from trader.recommendation.application.pipeline.freeze_publish.draft_index import UnifiedFreezeDraftIndex

from trader.recommendation.application.pipeline.local_score.base_scoring import LocalScoringService

from trader.recommendation.application.pipeline.local_score.model_capability import PublishedModelScoringService


from trader.recommendation.application.pipeline.score_merge.score_fusion import ScoreFusionService
from trader.recommendation.application.pipeline.final_selection.freeze_projection import PrepareScoredReviewDraft


from trader.recommendation.application.ports.runtime import FreezeUnavailableError



from trader.recommendation.domain.market.models import FeatureSnapshot
from trader.recommendation.domain.publication.models import RecommendationAction, Strategy


from tests.helpers.recommendation.runtime.recommendation_boundaries import (
    SHANGHAI,
    SOURCE_ROOT,
    RecordingCandidateFiltering,
    RecordingFeatureCalculation,
    RecordingLocalScoring,
    RecordingModelCapability,
    RecordingRankingSelection,
    RecordingRiskControl,
    BuildRecommendationFeatures,
    BuildRuntimePolicy,
)


def test_market_adapter_uses_candidate_and_local_boundaries(application_feature_factory) -> None:
    observed_at = datetime(2026, 8, 12, 14, 40, tzinfo=SHANGHAI)
    feature = application_feature_factory("600001", observed_at - timedelta(seconds=1))
    policy = BuildRuntimePolicy()
    candidate = RecordingCandidateFiltering(CandidateFilteringService(policy, None))
    local = RecordingLocalScoring(LocalScoringService())
    adapter = BuildCycleFixture(
        MarketFixture((feature,)),
        config_version="test-config",
        freeze_build=CycleFixtureDependencies(
            FreezeDependencies().long_runtime,
            policy,
            UnifiedFreezeDraftIndex(),
            lambda: observed_at,
            candidate_filtering=candidate,
            local_scoring=local,
        ),
    )
    request = CycleRequestFixture(observed_at, phase="afternoon")

    PrimeScoringCache(adapter, observed_at)
    adapter.market_inputs.refresh(request)
    try:
        adapter.freezes.build_local(request)
    except FreezeUnavailableError:
        # The fixture is intentionally minimal; the boundary call is the contract under test.
        pass

    assert candidate.plan_calls == 1
    assert candidate.refresh_calls == 1
    assert local.calls == 1


def test_selection_use_case_delegates_feature_assembly() -> None:
    snapshot = BuildSelectionSnapshot()
    calculator = RecordingFeatureCalculation()
    use_case = ScoredSelectionUseCase(SelectionSnapshotReader(snapshot), BuildSelectionPolicy(BuildRuntimePolicy()), calculator)

    use_case.execute(evaluated_at=snapshot.market.observed_at, max_age_seconds=60.0)  # type: ignore[union-attr]

    assert calculator.calls == 1


def test_local_scoring_injects_risk_control(application_feature_factory) -> None:
    risk = RecordingRiskControl()
    policy = BuildRuntimePolicy()
    features = tuple(
        replace(
            row,
            values={
                key: 100.0 if value is not None and 60 <= value <= 80 else value
                for key, value in row.values.items()
            },
        )
        for row in BuildRecommendationFeatures(application_feature_factory)
    )
    native = _native_input(features)
    baseline = LocalScoringService().score(native, policy, sequence=1)
    assert sorted(item.local_score for item in baseline.local.items) == [78.44] * 2 + [79.72] * 4
    assert all(item.action is RecommendationAction.EXECUTABLE for item in baseline.local.items)
    scored = LocalScoringService(risk_control=risk).score(native, policy, sequence=1)
    assert len(scored.review_candidates) == 6
    assert all(candidate.context.in_protection_set for candidate in scored.review_candidates)
    assert risk.calls == len(scored.local.items)

    code = scored.review_candidates[0].code
    candidate_review = replace(BuildDeepSeekReview(code, 100.0), completed_at=EVALUATED_AT + timedelta(seconds=5))
    fused = ScoreFusionService().fuse(
        PrepareScoredReviewDraft(scored),
        policy,
        {code: candidate_review},
        review_deadline=EVALUATED_AT.replace(hour=14, minute=50, second=0),
    )

    assert fused is not None
    assert fused.freeze is not None
    assert risk.calls == len(scored.local.items)
    for snapshot in (scored.local, fused.freeze):
        assert [(item.code, item.rank, item.local_score) for item in snapshot.items] == [
            (item.code, item.rank, item.local_score) for item in baseline.local.items
        ]
        for item in snapshot.items:
            assert item.setup_type == "fixture"
            assert item.downside is not None and item.downside.status == "observe"
            assert item.action is RecommendationAction.OBSERVE
            assert item.reason == "downside_guard:trend_breakdown"


def test_local_scoring_injects_ranking_selection(application_feature_factory) -> None:
    ranking = RecordingRankingSelection(RankingSelectionService())
    policy = BuildRuntimePolicy()
    scored = LocalScoringService(ranking_selection=ranking).score(
        _native_input(BuildRecommendationFeatures(application_feature_factory)),
        policy,
        sequence=1,
    )

    assert scored.local.items
    assert ranking.calls == 1


def test_published_model_scoring_only_delegates_to_a_capability(
    application_feature_factory: Callable[[str, datetime], FeatureSnapshot],
) -> None:
    capability = RecordingModelCapability()
    service = PublishedModelScoringService(capability)
    feature = application_feature_factory("600001", EVALUATED_AT)

    assert service.uses_model(Strategy.TOMORROW) is True
    assert service.history_required_sessions(Strategy.TOMORROW) == 61
    assert service.is_input_eligible(Strategy.TOMORROW, feature) is True
    assert service.score(Strategy.TOMORROW, ()) is capability.batch
    assert service.status() is capability.profile_status
    assert capability.score_calls == 1


def test_score_fusion_service_preserves_manifest_gate_and_parentage(application_feature_factory) -> None:
    policy = BuildRuntimePolicy()
    projection = LocalScoringService().score(_native_input(BuildRecommendationFeatures(application_feature_factory)), policy, sequence=1)
    code = projection.review_candidates[0].code
    deadline = EVALUATED_AT.replace(hour=14, minute=50, second=0)
    candidate_review = replace(BuildDeepSeekReview(code, 100.0), completed_at=EVALUATED_AT + timedelta(seconds=5))
    service = ScoreFusionService()

    draft = PrepareScoredReviewDraft(projection)
    assert service.manifests_match(draft, {code: candidate_review}, {code: f"manifest:{code}"})
    fused = service.fuse(draft, policy, {code: candidate_review}, review_deadline=deadline)

    assert fused is not None
    assert fused.freeze is not None
    assert fused.freeze.parent_version == projection.local.version


def test_recommendation_application_does_not_import_infrastructure_or_training() -> None:
    violations = tuple(
        f"{path.relative_to(SOURCE_ROOT)}:{imported.line} -> {imported.targets[-1]}"
        for path in sorted((SOURCE_ROOT / "recommendation/application").rglob("*.py"))
        for imported in LayerImportViolations(SourceModuleName(path, SOURCE_ROOT), SourceImports(path, SOURCE_ROOT))
    )
    assert violations == ()


def test_atomic_json_has_one_infrastructure_owner() -> None:
    owner = SOURCE_ROOT / "infra/atomic_files/json.py"
    retired = SOURCE_ROOT / "infra/persistence/runtime_json.py"
    assert owner.is_file()
    assert not retired.exists()
    assert "AtomicWriteJson" in owner.read_text(encoding="utf-8")


def test_atomic_json_round_trip_and_shanghai_clock_boundary(tmp_path) -> None:
    path = tmp_path / "runtime" / "state.json"
    AtomicWriteJson(path, {"ready": True, "count": 2})

    assert AtomicReadJson(path) == {"count": 2, "ready": True}
    aware = datetime(2026, 9, 15, 7, 10, tzinfo=SHANGHAI)
    assert ShanghaiClock(lambda: aware).now() == aware

    with pytest.raises(ValueError, match="timezone-aware"):
        ShanghaiClock(lambda: datetime(2026, 9, 15, 7, 10)).now()
