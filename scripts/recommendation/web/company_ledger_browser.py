"""Render the production score column and drawer in isolated desktop Chrome."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
from datetime import datetime
from html import unescape
from pathlib import Path
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

from scripts.core.paths import PROJECT_ROOT as TOOL_ROOT
from scripts.core.reporting import EmitReport
from trader.infra.settings import LoadRuntimeSettings
from trader.recommendation.domain.evidence.review import RiskFact
from trader.recommendation.domain.publication.score_ledger import ScoreAdjustmentItem, ScoreLedgerPayload
from trader.recommendation.domain.scoring.company import (
    BuildScoreLedger,
    CompanyAdjustments,
    ScoreLedgerInput,
)
from trader.recommendation.domain.scoring.profile_identity import (
    SCORING_PROFILE_IDS,
    WEIGHTED_EVIDENCE_SCORE_SCALE,
    D25ScoreScale,
    TomorrowScoreScale,
)
from trader.recommendation.infra.settings.loading import LoadStrategySettings


def Main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--runtime-config", type=Path, default=TOOL_ROOT / "config/runtime.json")
    args = parser.parse_args(arguments)
    browser = os.environ.get("TRADER_DIAGNOSTIC_CHROME") or shutil.which("google-chrome") or shutil.which("chromium")
    if browser is None:
        EmitReport({ "status": "failed", "reason": "chrome_missing"})
        return 1
    static = TOOL_ROOT / "src/trader/web/static"
    now = datetime(2026, 10, 27, 10, tzinfo=ZoneInfo("Asia/Shanghai"))
    adjustments = CompanyAdjustments(
        (
            ScoreAdjustmentItem(
                "buyback",
                "positive_bonus",
                "实际回购",
                3,
                3,
                0,
                "eligible",
                ("fixture-notice",),
                now,
            ),
        ),
        (),
        0,
        now.date(),
    )
    runtime = LoadRuntimeSettings(args.runtime_config)
    policy = LoadStrategySettings(runtime.strategy_config_path).company_scoring
    ledger = BuildScoreLedger(
        ScoreLedgerInput(99, adjustments, (RiskFact("market", "high_volatility", "high", 8, "structured", now),)),
        strategy="d25",
        policy=policy,
        risk_cap=25,
    )
    item = {
        "code": "600001",
        "name": "示例公司",
        "board": "main",
        "industry": "制造",
        "rank": 1,
        "tier": "recommend",
        "action": "executable",
        "action_reason": "threshold_met",
        "price": 10,
        "pct_change": 1,
        "turnover_rate": 2,
        "amount": 100000000,
        "market_cap": 2000000000,
        "review_outcome": "applied",
        "scores": {"local_score": ledger.local_score, "final_score": ledger.local_score, "ledger": ScoreLedgerPayload(ledger)},
    }
    score_scales: dict[str, str] = {profile: D25ScoreScale(profile) for profile in SCORING_PROFILE_IDS}
    score_scales["tomorrow_v1"] = TomorrowScoreScale("v1")
    score_scales["legacy"] = WEIGHTED_EVIDENCE_SCORE_SCALE
    script = """
const item = FIXTURE;
const expected = item.scores.ledger;
const results = [];
(async () => {
for (const [profile, score_scale] of Object.entries(SCORE_SCALES)) {
  const tomorrow = profile === 'tomorrow_v1';
  const snapshot = {strategy: tomorrow ? 'tomorrow' : 'd25', input_versions: {score_scale}};
  const current = JSON.parse(JSON.stringify(item));
  if (profile === 'legacy') {
    delete current.scores.ledger;
  } else if (tomorrow) {
    snapshot.scoring_profile = 'v1';
    snapshot.prediction_target = {strategy: 'tomorrow', threshold_bps: 500};
    snapshot.trade_date = '2026-10-27';
    snapshot.observed_at = '2026-10-27T10:00:00+08:00';
    current.scores.target_probability = 0;
  } else {
    snapshot.scoring_profile = profile;
    snapshot.prediction_target = {strategy: 'd25', threshold_bps: 125};
    current.scores.target_probability = 0.6432;
    if (profile !== 'v1') current.scores.final_score = 97;
  }
  const container = document.createElement('section');
  const table = TraderRender.tableDefinition(snapshot);
  container.innerHTML = `<table><colgroup>${table.columns}</colgroup><thead>${table.head}</thead><tbody>${TraderRender.tableRows([current], snapshot)}</tbody></table><article>${TraderRender.drawer(current, snapshot)}</article>`;
  document.body.append(container);
  const row = container.querySelector('tbody tr');
  const score = row.cells[9].textContent;
  const scoreLabels = Array.from(row.cells[9].querySelectorAll('b'), node => node.textContent);
  const detail = container.querySelector('article').textContent;
  results.push({profile, columns: row.cells.length, score, detail,
    ledgerVisible: profile === 'legacy' ? score.includes('加减分暂无') : score.includes(`+${expected.applied_bonus.toFixed(2)}`) && score.includes(`−${expected.applied_risk_penalty.toFixed(2)}`),
    drawerVisible: profile === 'legacy' ? detail.includes('未保存加减分账本') : detail.includes('实际加分') && detail.includes('实际扣分'),
    evidenceButton: profile === 'legacy' || !!container.querySelector('[data-company-documents]'),
    finiteLayout: Array.from(container.querySelectorAll('.score-stack span')).every(element => element.getBoundingClientRect().width > 0 && element.scrollWidth <= element.clientWidth + 1),
    modelDistinct: profile === 'legacy' || (scoreLabels.includes(tomorrow ? '盘中达标预估 0.00%' : '达标 64.32%')
      && scoreLabels.includes(`本地 ${expected.local_score.toFixed(2)}`)
      && (!tomorrow || detail.includes('席位按本地评分排序'))
      && (snapshot.scoring_profile === 'v1'
        ? scoreLabels.includes(`最终 ${expected.local_score.toFixed(2)}`) && detail.includes('最终评分')
        : scoreLabels.includes('模型 97.00') && detail.includes('模型排序分')))});
}
const detailRoot = document.createElement('article');
document.body.append(detailRoot);
const drawer = TraderDetailDrawer.create(detailRoot);
const snapshot = {strategy: 'd25'};
const current = structuredClone(item);
let finishRequest;
window.fetch = () => new Promise(resolve => {
  finishRequest = title => resolve({ok: true, json: async () => ({documents: [{title, body_checked: true}]})});
});
const button = () => detailRoot.querySelector('[data-company-documents]');
const text = () => button().nextElementSibling.textContent;
const flush = () => new Promise(resolve => setTimeout(resolve, 0));
drawer.render(current, snapshot, 'v2');
button().click();
current.scores.local_score += 1;
drawer.render(current, snapshot, 'v2');
const pending = button().disabled && text().includes('正在读取');
finishRequest('原公告');
await flush();
current.price += 1;
drawer.render(current, snapshot, 'v2');
const restored = text().includes('原公告');
const rejected = [];
for (const change of ['evidence', 'code', 'profile']) {
  button().click();
  if (change === 'evidence') current.scores.ledger.items.find(entry => entry.evidence_ids?.length).evidence_ids = ['new-id'];
  if (change === 'code') current.code = '600002';
  drawer.render(current, snapshot, change === 'profile' ? 'v3' : 'v2');
  finishRequest('迟到公告');
  await flush();
  rejected.push(!button().disabled && text() === '');
}
results[0].documentRefresh = pending && restored && rejected.every(Boolean);
const result = document.createElement('pre'); result.id = 'company-probe';
result.textContent = JSON.stringify(results.map(({detail, ...rest}) => rest)); document.body.append(result);
})();
""".replace("FIXTURE", json.dumps(item, ensure_ascii=False)).replace("SCORE_SCALES", json.dumps(score_scales))
    html = (
        "<!doctype html><meta charset='utf-8'><title>Company ledger fixture</title>"
        f"<link rel='stylesheet' href='{(static / 'dashboard.css').as_uri()}'>"
        "<style>body{padding:20px}section{margin-bottom:24px}table{width:1350px;table-layout:fixed}article{width:760px}</style>"
        f"<script src='{(static / 'render.js').as_uri()}'></script>"
        f"<script src='{(static / 'detail_drawer.js').as_uri()}'></script><body><script>{script}</script></body>"
    )
    with TemporaryDirectory(prefix="trader-company-browser-") as directory:
        root = Path(directory)
        page = root / "ledger.html"
        page.write_text(html, encoding="utf-8")
        completed = _run_browser(
            [
                browser,
                "--headless=new",
                "--no-sandbox",
                "--disable-gpu",
                "--disable-dev-shm-usage",
                "--disable-background-networking",
                "--no-first-run",
                "--no-default-browser-check",
                "--timeout=10000",
                "--virtual-time-budget=3000",
                f"--user-data-dir={root / 'profile'}",
                "--window-size=1500,1100",
                "--dump-dom",
                page.as_uri(),
            ],
        )
        match = re.search(r'<pre id="company-probe">(.*?)</pre>', completed.stdout, re.DOTALL)
        rows = json.loads(unescape(match[1])) if match is not None else []
        passed = (
            completed.returncode == 0
            and [row["profile"] for row in rows] == list(score_scales)
            and rows[0].get("documentRefresh") is True
            and all(
                row["columns"] == 11
                and all(
                    row[key]
                    for key in ("ledgerVisible", "drawerVisible", "evidenceButton", "finiteLayout", "modelDistinct")
                )
                for row in rows
            )
        )
        version = subprocess.run(
            [browser, "--version"], capture_output=True, text=True, timeout=10, check=True
        ).stdout.strip()
        EmitReport(
            {
                "status": "passed" if passed else "failed",
                "summary": {
                    "fixture": True,
                    "browser": version,
                    "results": rows,
                    "data_source": "isolated_static_fixture",
                },
                "findings": []
                if passed
                else [
                    {
                        "reason": "browser_fixture_failed",
                        "process_code": completed.returncode,
                        "stderr": completed.stderr[-800:],
                    }
                ],
            }
        )
        return 0 if passed else 1


def _run_browser(command: list[str]) -> subprocess.CompletedProcess[str]:
    process = subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True
    )
    try:
        try:
            stdout, stderr = process.communicate(timeout=45)
        except subprocess.TimeoutExpired:
            _stop_browser(process)
            stdout, stderr = process.communicate(timeout=2)
            return subprocess.CompletedProcess(command, 124, stdout, "browser_timeout")
        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
    finally:
        try:
            _stop_browser(process)
        finally:
            if process.stdout is not None:
                process.stdout.close()
            if process.stderr is not None:
                process.stderr.close()


def _stop_browser(process: subprocess.Popen[str]) -> None:
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait(timeout=2)
