from __future__ import annotations

from scripts.core.contracts import DiagnosticResult
from scripts.core.projections import BuildReport


def test_research_source_compare_projects_bounded_component_errors() -> None:
    report = BuildReport(
        "research-source-compare",
        (
            DiagnosticResult(
                "research_source_compare",
                0,
                4.0,
                {
                    "status": "degraded",
                    "required_fields": ["financial", "pledge"],
                    "sources": [
                        {
                            "source": "eastmoney",
                            "tested": True,
                            "excluded_by_budget": False,
                            "physical_http_requests": 5,
                            "sample_count": 1,
                            "field_coverage": {"financial": {"covered": 1, "sample_count": 1}},
                            "interface_status": "partial",
                            "samples": [
                                {
                                    "code": "600519",
                                    "physical_http_requests": 5,
                                    "missing_fields": ["pledge"],
                                    "component_errors": ["pledge:Timeout"],
                                    "raw_payload": "secret",
                                }
                            ],
                            "raw_payload": "secret",
                        },
                        {
                            "source": "cninfo",
                            "tested": True,
                            "excluded_by_budget": False,
                            "physical_http_requests": 2,
                            "sample_count": 1,
                            "interface_status": "complete",
                            "production_role": "issuer_announcement_history_supplement",
                            "regulatory_history_complete": False,
                            "exchange_cross_check_status": "pending",
                        },
                    ],
                    "selected_route": {"primary": None},
                    "budget": {"elapsed_ms": 4.0},
                },
                None,
            ),
        ),
    )

    summary = report["checks"][0]["summary"]
    assert summary["required_fields"] == ["financial", "pledge"]
    assert summary["sources"][0]["missing_field_counts"] == {"pledge": 1}
    assert summary["sources"][0]["component_error_counts"] == {"pledge:Timeout": 1}
    assert summary["sources"][1]["production_role"] == "issuer_announcement_history_supplement"
    assert summary["sources"][1]["regulatory_history_complete"] is False
    assert summary["sources"][1]["exchange_cross_check_status"] == "pending"
    assert "600519" not in str(summary)
    assert "raw_payload" not in str(summary)
