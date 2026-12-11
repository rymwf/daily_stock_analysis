"""Deduplicate automatic daily analyses inside the workflow's concurrency group."""

import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


SLOT_FORMAT = "%Y-%m-%dT%H:%MZ"


def latest_slot(now, hour, minute):
    """A delayed weekday cron can arrive the next morning or over the weekend."""
    slot = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if slot > now:
        slot -= timedelta(days=1)
    while slot.weekday() >= 5:
        slot -= timedelta(days=1)
    return slot


def github_get(url):
    request = Request(url, headers={
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {os.environ['GH_TOKEN']}",
        "User-Agent": "dsa-daily-schedule",
    })
    for attempt in range(3):
        try:
            with urlopen(request, timeout=10) as response:
                return json.load(response)
        except (URLError, TimeoutError) as error:
            if attempt == 2 or (isinstance(error, HTTPError) and error.code < 500 and error.code != 429):
                raise
            time.sleep(2 ** attempt)


def analysis_started(actions, run_id):
    # A failure after the first notification must not trigger an automatic resend.
    jobs = github_get(f"{actions}/runs/{run_id}/jobs")["jobs"]
    return any(
        step["name"] == "执行股票分析" and step["conclusion"] in ("success", "failure", "cancelled")
        for job in jobs
        for step in job.get("steps", [])
    )


def previous_analysis(slot):
    repo = os.environ["GITHUB_REPOSITORY"]
    actions = f"{os.environ['GITHUB_API_URL']}/repos/{repo}/actions"
    url = f"{actions}/workflows/00-daily-analysis.yml/runs"
    external_title = f"Cloudflare {slot:{SLOT_FORMAT}}"
    page = 1
    while True:
        query = urlencode({
            "branch": os.environ["GITHUB_REF_NAME"],
            "created": slot.strftime(">=%Y-%m-%dT%H:%M:%SZ"),
            "status": "completed",
            "per_page": 100,
            "page": page,
        })
        runs = github_get(f"{url}?{query}")["workflow_runs"]
        for run in runs:
            if str(run["id"]) == os.environ["GITHUB_RUN_ID"]:
                continue
            external = run["event"] == "workflow_dispatch" and run["display_title"] == external_title
            if run["event"] != "schedule" and not external:
                continue
            if run["conclusion"] == "success" or analysis_started(actions, run["id"]):
                return run
        if len(runs) < 100:
            return None
        page += 1


def skip_reason(event, now):
    scheduled_for = (event.get("inputs") or {}).get("scheduled_for")
    if scheduled_for:
        requested = datetime.strptime(scheduled_for, SLOT_FORMAT).replace(tzinfo=timezone.utc)
        slot = latest_slot(now, requested.hour, requested.minute)
        if requested != slot:
            return "External trigger is outside the current weekday slot."
    else:
        # Only pair the bundled weekday schedule with its external counterpart.
        match = re.fullmatch(r"(\d+) (\d+) \* \* 1-5", event.get("schedule", ""))
        if not match:
            return None
        minute, hour = map(int, match.groups())
        slot = latest_slot(now, hour, minute)

    previous = previous_analysis(slot)
    if previous:
        return (
            f"Run {previous['id']} ({previous['conclusion']}) already processed {slot:{SLOT_FORMAT}}. "
            "Check its logs before a manual retry."
        )
    return None


if __name__ == "__main__":
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    reason = skip_reason(event, datetime.now(timezone.utc))
    if reason:
        print(f"::notice::{reason}")
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            print("skip=true", file=output)
