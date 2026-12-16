"""Deterministic contract checks for the network-smoke probe."""

import json
import socket
import subprocess
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
import requests

from scripts import check_cn_intelligence as check
from src.services.cn_intelligence import ENDPOINTS


SKILL = '''
```python
REPORT_API = "https://example.com/report"
WSCN_LIVES_URL = "https://example.com/lives"
def cls_telegraph():
    """Comment"""
    return sign(params)
def eastmoney_global_news():
    return item.get("title")
def wallstreetcn_lives(channel="global-channel"):
    return get(WSCN_LIVES_URL, channel)
def eastmoney_industry_reports():
    return get(REPORT_API, qType=1)
raise AssertionError("remote code must never run")
```
'''
HEAD = "a" * 40


@pytest.mark.parametrize("old,new,name", [
    ("sign(params)", "sign_v2(params)", "cls_telegraph"),
    ('get("title")', 'get("headline")', "eastmoney_global_news"),
    ("global-channel", "a-stock-channel", "wallstreetcn_lives"),
    ("qType=1", "qType=2", "eastmoney_industry_reports"),
    ("/lives", "/feed", "WSCN_LIVES_URL"),
    ("/report", "/list", "REPORT_API"),
    ("cls_telegraph", "removed", "cls_telegraph"),
])
def test_upstream_contract_changes_print_targeted_diff(old, new, name, capsys):
    with patch.object(check, "_upstream_head", return_value=HEAD), \
            patch.object(check, "_get_skill", side_effect=[SKILL, SKILL.replace(old, new)]):
        assert not check._check_upstream()
    output = capsys.readouterr().out
    assert f"changed {name}" in output
    assert f"--- {check.BASELINE[:8]}/{name}" in output
    assert output.count("--- ") == 1


def test_upstream_ignores_docs_format_and_unrelated_changes():
    updated = SKILL.replace("Comment", "Reworded").replace("sign(params)", "sign( params ) # comment")
    updated += "\n```python\ndef unrelated(): return 1\n```\n"
    with patch.object(check, "_upstream_head", return_value=HEAD), \
            patch.object(check, "_get_skill", side_effect=[SKILL, updated]) as download:
        assert check._check_upstream()
    assert [call.args[0] for call in download.call_args_list] == [check.BASELINE, HEAD]
    with patch.object(check, "_upstream_head", return_value=HEAD), \
            patch.object(check, "_get_skill", return_value="missing"):
        with pytest.raises(ValueError, match="baseline missing"):
            check._check_upstream()


def _feeds():
    now = datetime.now(timezone.utc)
    return {
        "cls": {"data": {"roll_data": [
            {"id": 1, "ctime": now.timestamp(), "title": "芯片", "content": "扩产", "subjects": [{"subject_name": "半导体"}],
             "stock_list": [{"StockID": "sh688981"}]},
            {"is_ad": 1},
        ]}},
        "wscn": {"data": {"items": [
            {"uri": "/livenews/2", "display_time": now.timestamp(), "content_text": "储能",
             "related_themes": [{"title": "储能概念"}]},
        ]}},
        "eastmoney": {"data": {"fastNewsList": [
            {"code": "123", "showTime": now.isoformat(), "title": "行情", "summary": "行业消息",
             "stockList": ["1.688981", "90.BK0486"]},
        ]}},
        "eastmoney_reports": {"data": [
            {"infoCode": "AP123", "publishDate": (now - timedelta(days=7)).isoformat(),
             "title": "周报", "industryName": "证券Ⅱ"},
        ]},
    }


def _run(feeds, upstream=check.BASELINE):
    seen = []

    def get(url, **kwargs):
        response = requests.Response()
        response.url = url
        response.status_code = 200
        response._content_consumed = True
        provider = next(key for key, endpoint in ENDPOINTS.items() if endpoint == url)
        seen.append(provider)
        payload = feeds[provider]
        if isinstance(payload, Exception):
            raise payload
        response._content = json.dumps(payload).encode()
        return response

    dns = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
    git = subprocess.CompletedProcess([], 0, stdout=f"{upstream}\tHEAD\n".encode())
    with patch.object(check.subprocess, "run", return_value=git), \
            patch("socket.getaddrinfo", return_value=dns), patch("requests.get", side_effect=get), \
            patch("src.services.intelligence_service.IntelligenceRepository") as repo:
        result = check.main()
        repo.assert_not_called()
    assert seen == list(ENDPOINTS)
    return result


def test_live_probe_uses_production_parser_without_storage(capsys):
    assert _run(_feeds()) == 0
    output = capsys.readouterr().out
    assert "OK cls articles=1/1 tagged=1 linked=1" in output
    assert "OK wscn articles=1/1 tagged=1 linked=0" in output
    assert "OK eastmoney articles=1/1 tagged=1 linked=1" in output
    assert "OK eastmoney_reports articles=1/1 tagged=1 linked=0" in output


def test_timeout_empty_and_invalid_feeds_do_not_interrupt_other_probes(capsys):
    feeds = _feeds()
    feeds.update(cls=requests.Timeout("sensitive"), wscn={"data": {"items": []}}, eastmoney={"data": {}})
    assert _run(feeds, "malformed") == 1
    output = capsys.readouterr().out
    assert "FAIL a-stock-data invalid upstream commit ID" in output
    assert "FAIL cls Timeout" in output
    assert "FAIL wscn empty feed" in output
    assert "FAIL eastmoney Missing article list" in output
    assert "OK eastmoney_reports" in output
    assert "sensitive" not in output


def test_freshness_partial_rows_and_missing_associations(capsys):
    feeds = _feeds()
    now = datetime.now(timezone.utc)
    cls = feeds["cls"]["data"]["roll_data"]
    cls[0].update(ctime=(now - timedelta(days=4)).timestamp(), stock_list=[], content=None)
    cls.append({"id": 2, "title": "缺失时间"})
    feeds["wscn"]["data"]["items"][0]["related_themes"] = []
    feeds["eastmoney"]["data"]["fastNewsList"][0]["showTime"] = (now + timedelta(hours=1)).isoformat()
    feeds["eastmoney_reports"]["data"][0]["publishDate"] = (now - timedelta(days=15)).isoformat()
    assert _run(feeds) == 1
    output = capsys.readouterr().out
    assert "unusable articles=1" in output
    assert "no A-share links" in output
    assert "no article summaries" in output
    assert "no industry or theme tags" in output
    assert "future publication time" in output
    assert output.count("stale feed") == 2
