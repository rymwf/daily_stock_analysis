"""Exercise the two automatic triggers and the GitHub run-history contract."""
import io
import json
from datetime import datetime
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml

from scripts import check_daily_schedule as schedule


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/00-daily-analysis.yml"
GITHUB = {"schedule": "16 8 * * 1-5"}
SLOT = "2026-12-14T08:16Z"
WORKER = {"inputs": {"scheduled_for": SLOT}}
NOW = datetime.fromisoformat("2026-12-14T10:00:00+00:00")


def test_workflow_serializes_and_gates_both_automatic_triggers():
    workflow = yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    config = json.loads((ROOT / "scripts/cloudflare/wrangler.json").read_text(encoding="utf-8"))
    assert config["triggers"]["crons"] == ["16 8 * * MON-FRI"]
    assert workflow["on"]["schedule"] == [{"cron": GITHUB["schedule"]}]
    assert workflow["on"]["workflow_dispatch"]["inputs"]["scheduled_for"]["required"] == "false"
    assert "format('Cloudflare {0}', inputs.scheduled_for)" in workflow["run-name"]
    assert workflow["concurrency"] == {"group": "stock-analysis", "cancel-in-progress": "false"}
    assert workflow["permissions"]["actions"] == "read"
    steps = workflow["jobs"]["analyze"]["steps"]
    guard = next(step for step in steps if step.get("id") == "schedule")
    assert guard["if"] == "github.event_name == 'schedule' || inputs.scheduled_for != ''"
    assert guard["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert guard["run"] == "python3 scripts/check_daily_schedule.py"
    analysis = next(step for step in steps if step["name"] == "执行股票分析")
    assert steps.index(analysis) > steps.index(guard)
    for step in steps[steps.index(guard) + 1:]:
        assert "steps.schedule.outputs.skip != 'true'" in step["if"]


@pytest.fixture
def github(monkeypatch):
    for key, value in {
        "GH_TOKEN": "test",
        "GITHUB_REPOSITORY": "owner/stocks",
        "GITHUB_API_URL": "https://api.github.com",
        "GITHUB_REF_NAME": "main",
        "GITHUB_RUN_ID": "101",
    }.items():
        monkeypatch.setenv(key, value)
    replies, requests = [], []

    def open_request(request, timeout):
        assert request.get_header("Authorization") == "Bearer test"
        assert timeout > 0
        requests.append(urlsplit(request.full_url))
        reply = replies.pop(0)
        if isinstance(reply, int):
            raise HTTPError(request.full_url, reply, "error", {}, None)
        return io.BytesIO(json.dumps(reply).encode())

    monkeypatch.setattr(schedule, "urlopen", open_request)
    monkeypatch.setattr(schedule.time, "sleep", lambda _: None)
    return replies, requests


@pytest.mark.parametrize("event,first", [
    (GITHUB, "workflow_dispatch"),
    (WORKER, "schedule"),
    (WORKER, "workflow_dispatch"),
])
def test_duplicate_after_beijing_midnight_uses_previous_slot(github, event, first):
    replies, requests = github
    replies.append({"workflow_runs": [
        {"id": 98, "event": first, "display_title": f"Cloudflare {SLOT}", "conclusion": "success"},
    ]})
    now = datetime.fromisoformat("2026-12-14T17:10:00+00:00")
    assert "98" in schedule.skip_reason(event, now)
    assert requests[0].path == "/repos/owner/stocks/actions/workflows/00-daily-analysis.yml/runs"
    query = parse_qs(requests[0].query)
    assert query["created"] == [">=2026-12-14T08:16:00Z"]
    assert query["branch"] == ["main"]
    assert query["status"] == ["completed"]


def test_weekend_does_not_consume_monday_slot(github):
    replies, requests = github
    replies.extend([{"workflow_runs": []}, {"workflow_runs": []}])
    for day in ("2026-12-13T12:01", "2026-12-14T08:16"):
        assert schedule.skip_reason(GITHUB, datetime.fromisoformat(day + "+00:00")) is None
    assert [parse_qs(req.query)["created"][0] for req in requests] == [
        ">=2026-12-11T08:16:00Z", ">=2026-12-14T08:16:00Z",
    ]
    assert schedule.skip_reason(WORKER, datetime.fromisoformat("2026-12-15T10:00+00:00"))


def test_manual_dispatch_and_previous_slot_do_not_block_automatic_run(github):
    replies, requests = github
    assert schedule.skip_reason({"inputs": {"mode": "full", "scheduled_for": ""}}, NOW) is None
    assert not requests
    replies.append({"workflow_runs": [
        {"id": 101, "event": "schedule", "conclusion": "success"},
        {"id": 99, "event": "workflow_dispatch", "display_title": "每日股票分析", "conclusion": "success"},
        {"id": 98, "event": "workflow_dispatch", "display_title": "Cloudflare 2026-12-11T08:16Z"},
    ]})
    assert schedule.skip_reason(WORKER, NOW) is None


@pytest.mark.parametrize("conclusion,skip", [("skipped", False), ("failure", True), ("success", True)])
def test_failed_job_can_already_have_sent_notifications(github, conclusion, skip):
    replies, requests = github
    replies.extend([
        {"workflow_runs": [{"id": 88, "event": "schedule", "conclusion": "failure"}]},
        {"jobs": [{"steps": [{"name": "执行股票分析", "conclusion": conclusion}]}]},
    ])
    assert bool(schedule.skip_reason(WORKER, NOW)) == skip
    assert requests[1].path.endswith("/runs/88/jobs")


def test_history_check_retries_transient_errors_and_fails_closed(github):
    replies, requests = github
    replies.extend([503, {"workflow_runs": []}, 403])
    assert schedule.skip_reason(WORKER, NOW) is None
    with pytest.raises(HTTPError):
        schedule.skip_reason(GITHUB, NOW)
    assert len(requests) == 3
