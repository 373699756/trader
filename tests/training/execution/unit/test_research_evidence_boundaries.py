from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from trader import bootstrap
from trader.entrypoints.cli import Main as cli_main
from trader.infra.http_contracts import HttpConnectionError, HttpError, HttpResponse, HttpResponseTooLarge, HttpTimeout
from trader.training.infra.research.capability_http import BoundedCapabilitySession
from trader.training.infra.research.command_evidence import CapabilityEvidencePublisher

PROJECT_ROOT = Path(__file__).resolve().parents[4]


class _Session:
    def __init__(self, response=None, *, failure=None):
        self.response = response or HttpResponse(200, b"{}")
        self.failure = failure
        self.calls = []
        self.headers = {}
        self.trust_env = True
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.closed = True

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if self.failure is not None:
            raise self.failure
        return self.response


def _get(transport, *, timeout=8):
    return transport.get("https://gu.qq.com/", params={"param": ("sample",)}, timeout=timeout)


def test_transport_budget_starts_after_offline_scan_and_caps_physical_requests():
    clock = [0.0]
    session = _Session()
    transport = BoundedCapabilitySession(session, timeout_seconds=8, monotonic=lambda: clock[0])
    clock[0] = 400.0
    assert _get(transport, timeout=60).json() == {}
    assert _get(transport).json() == {}
    with pytest.raises(HttpTimeout):
        _get(transport)
    assert len(session.calls) == 2
    assert session.calls[0][1]["timeout"] == 8
    assert all(call[1]["max_response_bytes"] == 4 * 1024 * 1024 for call in session.calls)
    assert session.calls[0][1]["deadline"] == 416


@pytest.mark.parametrize("failure", [HttpTimeout("private timeout"), HttpConnectionError("private error")])
def test_transport_failure_is_one_attempt_without_fallback(failure):
    session = _Session(failure=failure)
    transport = BoundedCapabilitySession(session, timeout_seconds=8, monotonic=lambda: 0)
    with pytest.raises(type(failure)):
        _get(transport)
    assert len(session.calls) == 1


@pytest.mark.parametrize("status", [302, 500])
def test_transport_rejects_redirect_and_http_error(status):
    transport = BoundedCapabilitySession(_Session(HttpResponse(status, b"{}")), timeout_seconds=8, monotonic=lambda: 0)
    with pytest.raises(HttpError):
        _get(transport)


def test_transport_propagates_driver_response_limit_failure():
    session = _Session(failure=HttpResponseTooLarge("http_response_too_large"))
    transport = BoundedCapabilitySession(session, timeout_seconds=8, monotonic=lambda: 0)
    with pytest.raises(HttpResponseTooLarge):
        _get(transport)
    assert session.calls[0][1]["max_response_bytes"] == transport.MAX_RESPONSE_BYTES


def test_transport_deadline_prevents_another_request():
    clock = [0.0]
    session = _Session()
    transport = BoundedCapabilitySession(session, timeout_seconds=8, monotonic=lambda: clock[0])
    _get(transport)
    clock[0] = 16.0
    with pytest.raises(HttpTimeout):
        _get(transport)
    assert len(session.calls) == 1


@pytest.mark.parametrize("timeout", [0, -1, 61, float("nan"), float("inf")])
def test_transport_rejects_invalid_timeout_before_io(timeout):
    session = _Session()
    with pytest.raises(ValueError):
        BoundedCapabilitySession(session, timeout_seconds=timeout, monotonic=lambda: 0)
    assert not session.calls


def _cli(command, argv):
    return cli_main(["--config", str(PROJECT_ROOT / "config/runtime.json"), command, *argv])


@pytest.mark.parametrize("publication_failure", [False, True])
def test_bootstrap_closes_the_only_session_on_success_and_publication_failure(
    tmp_path, monkeypatch, capsys, publication_failure
):
    session = _Session()
    created = []

    def create_session():
        created.append(session)
        return session

    monkeypatch.setattr(bootstrap, "OpenExternalHttp", create_session)
    monkeypatch.setattr(bootstrap, "BuildSystem", lambda *_a, **_kw: pytest.fail("server must not start"))
    if publication_failure:

        def fail_publication(*_args):
            raise RuntimeError("private artifact detail")

        monkeypatch.setattr(CapabilityEvidencePublisher, "publish", fail_publication)
    result = _cli(
        "research-h1-capability",
        ["--h1-runtime-dir", str(tmp_path / "input"), "--artifact-dir", str(tmp_path / "artifacts")],
    )
    payload = json.loads(capsys.readouterr().out)
    assert result == (2 if publication_failure else 1)
    assert payload["production_authority"] is False
    assert "private" not in json.dumps(payload)
    assert created == [session]
    assert session.closed
    assert len(session.calls) == 2


@pytest.mark.parametrize(
    "case",
    ["repo_output", "details_stdout", "archive_summary", "h1_overlap", "holdout_overlap", "bad_code", "nan_timeout"],
)
def test_cli_rejects_invalid_boundaries_before_evidence_io(tmp_path, monkeypatch, capsys, case):
    monkeypatch.setattr(bootstrap, "ExecuteResearchEvidence", lambda _c, **_kw: pytest.fail("must reject before I/O"))
    command = "research-industry-audit"
    argv = ["--history-root", str(tmp_path / "input")]
    if case == "repo_output":
        argv += ["--output", str(PROJECT_ROOT / "report.json")]
    elif case == "details_stdout":
        argv += ["--include-details"]
    elif case == "archive_summary":
        argv += ["--output", str(tmp_path / "input" / "catalog.sqlite3")]
    elif case == "h1_overlap":
        command = "research-h1-capability"
        argv = ["--h1-runtime-dir", str(tmp_path / "input"), "--artifact-dir", str(tmp_path / "input" / "artifacts")]
    elif case == "holdout_overlap":
        command = "research-terminal-holdout"
        argv = ["--parent-artifact-dir", str(tmp_path / "input"), "--evidence-dir", str(tmp_path / "terminal-inputs"), "--output-dir", str(tmp_path / "input")]
    else:
        command = "research-data-qualification"
        argv += ["--code", "private-input"] if case == "bad_code" else ["--timeout-seconds", "nan"]
    assert _cli(command, argv) == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["production_authority"] is False
    assert "private-input" not in json.dumps(payload)
    assert not (tmp_path / "input").exists()


@pytest.mark.parametrize("command", [
    "research-industry-audit", "research-data-qualification", "research-h1-capability", "research-terminal-holdout",
])
def test_research_summary_conflict_precedes_requests_and_one_time_opening(tmp_path, monkeypatch, capsys, command):
    from trader.training.infra.research.selection_reports import PublishSelectionReport

    def unexpected(*_args, **_kwargs):
        pytest.fail("summary conflict must be rejected before execution")

    monkeypatch.setattr(bootstrap, "ExecuteResearchEvidence", unexpected)
    inputs, artifacts = tmp_path / "inputs", tmp_path / "artifacts"
    output = tmp_path / "sealed.json"
    PublishSelectionReport(output, {"original": True})
    original = output.read_bytes()
    if command == "research-terminal-holdout":
        options = ["--parent-artifact-dir", str(tmp_path / "parents"), "--evidence-dir", str(inputs),
                   "--output-dir", str(artifacts)]
    elif command == "research-h1-capability":
        options = ["--h1-runtime-dir", str(inputs), "--artifact-dir", str(artifacts)]
    else:
        options = ["--history-root", str(inputs)]
    for path in (output, inputs / "new.json"):
        assert _cli(command, [*options, "--output", str(path)]) == 2
        payload = json.loads(capsys.readouterr().out)
        if path == output:
            assert payload["error_code"] == "artifact_conflict"
        assert not payload["production_authority"]
        assert output.read_bytes() == original
    assert not inputs.exists() and not artifacts.exists()


def test_research_summary_reserves_name_before_execution_and_rejects_dangling_link(tmp_path, monkeypatch, capsys):
    from trader.training.entrypoints import research_evidence_projection

    output = tmp_path / "new" / "summary.json"
    args = ["--history-root", str(tmp_path / "inputs"), "--output", str(output)]
    calls = []

    def execute(*_args, **_kwargs):
        calls.append(1)
        assert not output.exists() and len(calls) == 1
        assert _cli("research-industry-audit", args) == 2
        assert json.loads(capsys.readouterr().out)["error_code"] == "artifact_conflict"
        return object()

    monkeypatch.setattr(bootstrap, "ExecuteResearchEvidence", execute)
    monkeypatch.setattr(research_evidence_projection, "ProjectEvidenceResult", lambda *_a, **_kw: ({"ok": True}, 1))
    assert _cli("research-industry-audit", args) == 1
    assert json.loads(output.read_bytes()) == {"ok": True}
    link = tmp_path / "alias"
    try:
        link.symlink_to(tmp_path / "missing")
    except OSError:
        pytest.skip("symlinks unavailable")
    assert _cli("research-industry-audit", [*args[:-1], str(link)]) == 2
    assert link.is_symlink() and not link.exists() and calls == [1]


def test_failed_execution_leaves_summary_available_for_retry(tmp_path, monkeypatch, capsys):
    from trader.training.entrypoints import research_evidence_projection

    output = tmp_path / "reports" / "summary.json"
    args = ["--history-root", str(tmp_path / "inputs"), "--output", str(output)]

    def fail(*_args, **_kwargs):
        raise ValueError("invalid input")

    monkeypatch.setattr(bootstrap, "ExecuteResearchEvidence", fail)
    assert _cli("research-industry-audit", args) == 2
    assert not output.exists()
    assert json.loads(capsys.readouterr().out)["error_code"] == "invalid_industry_evidence"
    monkeypatch.setattr(bootstrap, "ExecuteResearchEvidence", lambda *_a, **_kw: object())
    monkeypatch.setattr(research_evidence_projection, "ProjectEvidenceResult", lambda *_a, **_kw: ({"ok": True}, 0))
    assert _cli("research-industry-audit", args) == 0
    assert json.loads(output.read_bytes()) == {"ok": True}


def test_report_write_failure_returns_bounded_stdout_without_retry(tmp_path, monkeypatch, capsys):
    from trader.training.entrypoints import research_evidence_projection

    monkeypatch.setattr(bootstrap, "ExecuteResearchEvidence", lambda _c, **_options: object())
    monkeypatch.setattr(
        research_evidence_projection, "ProjectEvidenceResult", lambda *_a, **_kw: ({"status": "qualified"}, 0)
    )
    blocker = tmp_path / "file"
    blocker.write_text("preserve", encoding="utf-8")
    assert (
        _cli(
            "research-industry-audit",
            ["--history-root", str(tmp_path / "input"), "--output", str(blocker / "report.json")],
        )
        == 2
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["error_code"] == "artifact_io_failed"
    assert str(tmp_path) not in json.dumps(payload)
    assert blocker.read_text(encoding="utf-8") == "preserve"


def test_ordinary_cli_validation_does_not_load_new_research_implementations():
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from trader.entrypoints.cli import Main; "
            "assert Main(sys.argv[1:]) == 0; "
            "assert not any(name in sys.modules for name in ("
            "'trader.training.infra.research.command_evidence',"
            "'trader.training.infra.research.capability_http',"
            "'trader.training.application.capability_completion',"
            "'trader.training.application.terminal_holdout_execution'))",
            "--config",
            str(PROJECT_ROOT / "config/runtime.json"),
            "validate-config",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
