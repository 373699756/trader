from __future__ import annotations

from scripts.core.contracts import DiagnosticResult
from scripts.core.projections import BuildReport


def test_combined_report_is_bounded_and_does_not_forward_prices_or_vendor_payloads() -> None:
    results = (
        DiagnosticResult(
            "web_health",
            0,
            12.5,
            {
                "status": "passed",
                "summary": {"error_count": 0, "warning_count": 0},
                "findings": [],
                "samples": [
                    {
                        "degraded_reasons": ["observer:ResearchTraceCapacityError"],
                        "recommendation_round": {"sequence": 17, "profiles": ["v1", "v5"],
                                                 "statements": 0, "worker_inflight": 0,
                                                 "sql": "must-not-escape"},
                        "scoring_profile": {
                            "profile_id": "v2",
                            "heads": {
                                "tomorrow": {
                                    "profile_id": "v2",
                                    "is_enable": True,
                                    "model_id": "industry_ridge_lightgbm",
                                    "model_hash": "a" * 64,
                                    "request_count": 3,
                                    "candidate_count": 0,
                                    "predictor_batch_count": 0,
                                    "cache_hit_count": 2,
                                    "feature_payload": "must-not-escape",
                                }
                            },
                        },
                        "market": {
                            "candidate_quote_age": {
                                "p50_seconds": 1.0,
                                "p95_seconds": 2.0,
                                "maximum_seconds": 3.0,
                                "sample_count": 360,
                            },
                            "history_archive": {"maintenance_completed_units": 20},
                        },
                        "company_research": {
                            "state": "idle",
                            "running_codes": 0,
                            "pending_codes": 0,
                            "completed_batches": 2,
                            "tracked_output_codes": 12,
                        },
                        "recent_errors": [
                            {
                                "code": "refresh:timeout",
                                "stage": "refresh",
                                "severity": "degraded",
                                "count": 7,
                                "recovery_status": "recovered",
                                "private": "must-not-escape",
                            }
                        ],
                    }
                ],
            },
            None,
        ),
        DiagnosticResult(
            "history_sources",
            0,
            20.0,
            {
                "status": "degraded",
                "summary": {"usable_observations": 2, "error_observations": 1},
                "observations": [{"code": "600519", "error": "secret vendor payload"}],
            },
            None,
        ),
        DiagnosticResult(
            "tencent_quotes",
            0,
            4.0,
            {
                "latency": {"p95_ms": 4.0},
                "source_changed": True,
                "samples": [{"quotes": [{"code": "600519", "price": 999.0}]}],
            },
            None,
        ),
    )

    reports = tuple(BuildReport(identity, (result,)) for identity, result in zip(("web", "history", "tencent"), results, strict=True))
    report = reports[0]
    rendered = str(reports)

    assert [item["status"] for item in reports] == ["passed", "degraded", "passed"]
    assert all(item["summary"]["total"] == 1 for item in reports)
    assert "600519" not in rendered
    assert "999.0" not in rendered
    assert "secret vendor payload" not in rendered
    assert "must-not-escape" not in rendered
    assert report["checks"][0]["latest_runtime"]["recommendation_round"]["sequence"] == 17
    assert report["checks"][0]["latest_runtime"]["candidate_quote_age"]["p95_seconds"] == 2.0
    issue = report["checks"][0]["latest_runtime"]["recent_errors"][0]
    assert issue["count"] == 7 and issue["recovery_status"] == "recovered"
    assert report["checks"][0]["latest_runtime"]["history_archive"]["maintenance_completed_units"] == 20
    assert report["checks"][0]["latest_runtime"]["company_research"] == {
        "state": "idle",
        "running_codes": 0,
        "pending_codes": 0,
        "completed_batches": 2,
        "tracked_output_codes": 12,
    }
    assert report["checks"][0]["latest_runtime"]["degraded_reasons"] == ["observer:ResearchTraceCapacityError"]
    assert report["checks"][0]["latest_runtime"]["scoring_profile"] == {
        "profile_id": "v2",
        "heads": {
            "tomorrow": {
                "profile_id": "v2",
                "is_enable": True,
                "model_id": "industry_ridge_lightgbm",
                "model_hash": "a" * 64,
                "request_count": 3,
                "candidate_count": 0,
                "predictor_batch_count": 0,
                "cache_hit_count": 2,
                "score_scale": None,
                "production_authority": None,
                "training_label_cutoff": None,
            }
        },
    }
