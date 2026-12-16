"""Check a-stock-data examples and live A-share feeds without persisting articles."""

from __future__ import annotations

import ast
import difflib
import os
import re
import subprocess
from datetime import datetime, timedelta, timezone

import requests

from src.config import Config
from src.services import cn_intelligence
from src.services.intelligence_service import IntelligenceService, IntelligenceServiceError

UPSTREAM = "simonlin1212/a-stock-data"
# Advance only after reviewing the diff and validating the adapters.
BASELINE = "71360bf6f0eacd61c6d00ad833999c3a62f299f4"
FUNCTIONS = {"cls_telegraph", "wallstreetcn_lives", "eastmoney_global_news", "eastmoney_industry_reports"}
CONSTANTS = {"REPORT_API", "WSCN_LIVES_URL"}
TARGET = re.compile(
    rf"^(?:def[ \t]+(?:{'|'.join(FUNCTIONS)})\b|(?:{'|'.join(CONSTANTS)})\s*=)", re.MULTILINE,
)
SAMPLE_SIZE = 50


def _upstream_head() -> str:
    # Query the public ref without consuming GitHub's anonymous REST API quota.
    result = subprocess.run(
        ["git", "ls-remote", "--exit-code", f"https://github.com/{UPSTREAM}.git", "HEAD"],
        capture_output=True, timeout=20, check=True, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )
    head = result.stdout.decode("ascii").partition("\t")[0]
    if not re.fullmatch("[0-9a-f]{40}", head):
        raise ValueError("invalid upstream commit ID")
    return head


def _get_skill(commit: str) -> str:
    url = f"https://raw.githubusercontent.com/{UPSTREAM}/{commit}/SKILL.md"
    with requests.get(url, timeout=(5, 20), stream=True, allow_redirects=False) as response:
        if response.status_code != 200:
            raise ValueError(f"GitHub HTTP {response.status_code}")
        return IntelligenceService._read_limited_response(response).decode("utf-8")


def _definitions(markdown: str) -> dict[str, str]:
    """Normalize only the relevant fenced Python definitions. Never evaluate remote code."""
    result = {}
    blocks = re.findall(r"^```(?:python|py)[ \t]*\n(.*?)^```[ \t]*$", markdown.replace("\r\n", "\n"), re.M | re.S)
    for block in blocks:
        if not TARGET.search(block):
            continue
        for node in ast.parse(block).body:
            if isinstance(node, ast.FunctionDef) and node.name in FUNCTIONS:
                name = node.name
                if ast.get_docstring(node) is not None:
                    node.body.pop(0)
            elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                name = node.targets[0].id
                if name not in CONSTANTS:
                    continue
            else:
                continue
            if name in result:
                raise ValueError(f"ambiguous definition of {name}")
            result[name] = ast.unparse(node)
    return result


def _check_upstream() -> bool:
    head = _upstream_head()
    if head == BASELINE:
        print(f"OK a-stock-data HEAD matches {BASELINE}")
        return True

    print(f"Compare https://github.com/{UPSTREAM}/compare/{BASELINE}...{head}")
    before = _definitions(_get_skill(BASELINE))
    missing = (FUNCTIONS | CONSTANTS) - before.keys()
    if missing:
        raise ValueError(f"baseline missing {', '.join(sorted(missing))}")
    after = _definitions(_get_skill(head))
    changed = sorted(name for name in before if before[name] != after.get(name))
    if not changed:
        print(f"OK a-stock-data {head} has no relevant changes")
        return True
    print(f"REVIEW a-stock-data {head} changed {', '.join(changed)}")
    for name in changed:
        diff = difflib.unified_diff(
            before[name].splitlines(), after.get(name, "").splitlines(),
            fromfile=f"{BASELINE[:8]}/{name}", tofile=f"{head[:8]}/{name}", lineterm="",
        )
        for line in diff:
            print(f"| {line}")
    return False


def _check_feed(service: IntelligenceService, template: dict) -> bool:
    provider = template["source_type"]
    payload = service._fetch_json_payload(template, limit=SAMPLE_SIZE)
    rows = cn_intelligence.articles(provider, payload)[:SAMPLE_SIZE]
    entries = service._parse_cn_entries(provider, payload, template["name"], SAMPLE_SIZE)
    if not entries:
        raise ValueError("empty feed")

    expected = sum(
        1 for row in rows
        if not (provider == "cls" and isinstance(row, dict) and row.get("is_ad") in (True, "1"))
    )
    issues = []
    if len(entries) < expected:
        issues.append(f"unusable articles={expected - len(entries)}")
    if any(entry.title == entry.url or not entry.url.startswith(("http://", "https://")) for entry in entries):
        issues.append("missing title or link")
    if not any(entry.summary for entry in entries):
        issues.append("no article summaries in sample")

    # FeedEntry timestamps are naive UTC. Reports may pause over long market holidays.
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    latest = max(entry.published_at for entry in entries)
    max_age = timedelta(days=14 if provider == "eastmoney_reports" else 3)
    if latest > now + timedelta(minutes=15):
        issues.append("future publication time")
    elif now - latest > max_age:
        issues.append("stale feed")

    tagged = sum(bool(entry.raw_payload["industry_tags"]) for entry in entries)
    linked = sum(bool(entry.raw_payload["symbols"]) for entry in entries)
    if not tagged:
        issues.append("no industry or theme tags in sample")
    if provider in {"cls", "eastmoney"} and not linked:
        issues.append("no A-share links in sample")

    status = "REVIEW" if issues else "OK"
    print(f"{status} {provider} articles={len(entries)}/{expected} tagged={tagged} linked={linked} "
          f"latest={latest.isoformat()}Z" + (" - " + ", ".join(issues) if issues else ""))
    return not issues


def _run_check(name, check, *args) -> bool:
    try:
        return check(*args)
    except Exception as exc:
        # Each independent probe must finish even when another endpoint or parser fails.
        cause = exc.__cause__ or exc
        if isinstance(cause, requests.RequestException):
            detail = type(cause).__name__
            if cause.response is not None:
                detail += f" HTTP {cause.response.status_code}"
        elif isinstance(exc, subprocess.CalledProcessError):
            detail = f"git ls-remote exited with status {exc.returncode}"
        elif isinstance(exc, (IntelligenceServiceError, ValueError)):
            detail = str(exc)
        else:
            detail = type(exc).__name__
        print(f"FAIL {name} {detail}")
        return False


def main() -> int:
    service = IntelligenceService(config=Config())
    results = [_run_check("a-stock-data", _check_upstream)]
    for template in cn_intelligence.CN_NEWS_TEMPLATES:
        results.append(_run_check(template["source_type"], _check_feed, service, template))
    return 0 if all(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
