# -*- coding: utf-8 -*-
"""Public A-share feed formats. Endpoint reference: simonlin1212/a-stock-data §§2.1, 5."""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode, urljoin
from uuid import uuid4

from data_provider.base import is_bse_code
from src.services.stock_code_utils import normalize_code

_CHINA = timezone(timedelta(hours=8))
CN_NEWS_TEMPLATES = [
    {
        "template_id": "cls-market-news",
        "name": "财联社行业快讯",
        "source_type": "cls",
        "url": "https://www.cls.cn/v1/roll/get_roll_list",
        "market": "cn",
        "description": "财联社公开快讯，保存主题和关联股票标签。",
    },
    {
        "template_id": "wscn-market-news",
        "name": "华尔街见闻 A 股快讯",
        "source_type": "wscn",
        "url": "https://api-one-wscn.awtmt.com/apiv1/content/lives",
        "market": "cn",
        "description": "华尔街见闻 A 股公开快讯，保存关联主题。",
    },
    {
        "template_id": "eastmoney-market-news",
        "name": "东方财富 7x24 快讯",
        "source_type": "eastmoney",
        "url": "https://np-weblist.eastmoney.com/comm/web/getFastNewsList",
        "market": "cn",
        "description": "东方财富公开财经快讯，保存关联股票代码。",
    },
    {
        "template_id": "eastmoney-industry-reports",
        "name": "东方财富行业研报",
        "source_type": "eastmoney_reports",
        "url": "https://reportapi.eastmoney.com/report/list",
        "market": "cn",
        "description": "东方财富公开行业研报列表，按报告行业沉淀。",
    },
]
ENDPOINTS = {item["source_type"]: item["url"] for item in CN_NEWS_TEMPLATES}


def request_params(provider: str, limit: int) -> tuple[dict, str]:
    """Provider parameters and referring page for one bounded snapshot."""
    size = max(1, min(limit, 100))
    if provider == "cls":
        params = {
            "appName": "CailianpressWeb", "last_time": "", "os": "web",
            "refresh_type": "1", "rn": str(size), "sv": "7.7.5",
        }
        digest = hashlib.sha1(urlencode(sorted(params.items())).encode()).hexdigest()
        params["sign"] = hashlib.md5(digest.encode(), usedforsecurity=False).hexdigest()
        return params, "https://www.cls.cn/"
    if provider == "wscn":
        return {"channel": "a-stock-channel", "limit": size}, "https://wallstreetcn.com/"
    if provider == "eastmoney":
        return {
            "client": "web", "biz": "web_724", "fastColumn": "102", "sortEnd": "",
            "pageSize": size, "req_trace": str(uuid4()),
        }, "https://kuaixun.eastmoney.com/"
    if provider == "eastmoney_reports":
        today = datetime.now(_CHINA).date()
        return {
            "industryCode": "*", "pageSize": size, "industry": "*", "rating": "*",
            "ratingChange": "*", "beginTime": (today - timedelta(days=30)).isoformat(),
            "endTime": today.isoformat(), "pageNo": 1, "fields": "", "qType": 1,
        }, "https://data.eastmoney.com/"
    raise ValueError("Unsupported market feed")


def articles(provider: str, payload: Any) -> list:
    """Distinguish valid empty lists from errors or changed response envelopes."""
    if not isinstance(payload, dict):
        raise ValueError("Expected an object")
    data = payload.get("data")
    if provider == "eastmoney_reports":
        rows = data
    else:
        key = {"cls": "roll_data", "wscn": "items", "eastmoney": "fastNewsList"}[provider]
        rows = data.get(key) if isinstance(data, dict) else None
    if provider == "cls" and payload.get("errno", 0) != 0:
        raise ValueError("CLS feed error")
    if provider == "wscn" and payload.get("code", 20000) != 20000:
        raise ValueError("WSCN feed error")
    if not isinstance(rows, list):
        raise ValueError("Missing article list")
    return rows


def _values(rows: Any, *keys: str) -> list[str]:
    result = []
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict):
            row = next((row.get(k) for k in keys if row.get(k)), None)
        if isinstance(row, str) and row.strip():
            result.append(row.strip()[:64])
    return list(dict.fromkeys(result))[:20]


def _symbols(codes: list[str]) -> list[str]:
    # Eastmoney 1.000001 is the Shanghai Composite, 0.000001 is a Shenzhen stock.
    symbols = []
    for code in codes:
        if re.fullmatch(r"[01]\.[0-9]{6}", code):
            number = code[2:]
            exchange = "SH" if code[0] == "1" else ("BJ" if is_bse_code(number) else "SZ")
            code = exchange + number
        symbol = normalize_code(code)
        if symbol and re.fullmatch(r"[0-9]{6}", symbol):
            if symbol.startswith(("00", "30", "60", "68")) or is_bse_code(symbol):
                symbols.append(symbol)
    return list(dict.fromkeys(symbols))


def sector_key(name: str) -> str:
    """Match common vendor suffixes without inferring sectors from arbitrary substrings."""
    base = re.sub(r"(?:行业新闻|板块|概念|[ⅠⅡⅢ])$", "", name.strip()).strip() or name.strip()
    return {"半导体芯片": "半导体"}.get(base, base)


def _china_time(value: Any) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=_CHINA)
    return stamp.astimezone(timezone.utc).replace(tzinfo=None)


def published_iso(utc_value: datetime | None) -> str | None:
    """Show local publication dates, including reports released at China midnight."""
    if utc_value is None:
        return None
    return utc_value.replace(tzinfo=timezone.utc).astimezone(_CHINA).isoformat()


def parse_article(provider: str, row: dict) -> dict | None:
    """Extract public fields only. No raw article blobs go into prompts or the API."""
    title = row.get("title")
    title = title.strip() if isinstance(title, str) else ""
    tags = []
    securities = []
    issuer = ""
    if provider == "cls":
        if row.get("is_ad") in (True, "1"):
            return None
        summary = row.get("content") or row.get("brief") or ""
        stamp = row.get("ctime")
        article_id = str(row.get("id") or "")
        url = f"https://www.cls.cn/detail/{article_id}" if article_id.isdigit() else row.get("shareurl")
        tags = _values(row.get("subjects"), "subject_name")
        tags += _values(row.get("plate_list"), "name", "plate_name")
        securities = _values(row.get("stock_list"), "StockID", "code", "symbol")
    elif provider == "wscn":
        summary = row.get("content_text") or row.get("content") or ""
        stamp = row.get("display_time")
        uri = row.get("uri")
        url = urljoin("https://wallstreetcn.com/", uri) if isinstance(uri, str) and uri else ""
        tags = _values(row.get("related_themes"), "title")
        securities = _values(row.get("symbols"), "symbol", "code", "ticker")
    elif provider == "eastmoney":
        summary = row.get("summary") or ""
        stamp = _china_time(row.get("showTime"))
        code = str(row.get("code") or "")
        if not code.isdigit():
            return None
        url = f"https://finance.eastmoney.com/a/{code}.html"
        securities = _values(row.get("stockList"))
        tags = [value[3:] for value in securities if re.fullmatch(r"90\.BK\d+", value)]
    elif provider == "eastmoney_reports":
        code = str(row.get("infoCode") or "")
        industry = row.get("industryName")
        industry = industry.strip() if isinstance(industry, str) else ""
        if not re.fullmatch(r"[A-Za-z0-9]+", code) or not industry or not title:
            return None
        url = f"https://data.eastmoney.com/report/zw_industry.jshtml?infocode={code}"
        stamp = _china_time(row.get("publishDate"))
        tags = [industry[:64]]
        issuer = str(row.get("orgSName") or row.get("orgName") or "").strip()
        rating = row.get("emRatingName")
        summary = " · ".join(filter(None, (industry, issuer, rating if isinstance(rating, str) else "")))
    else:
        raise ValueError("Unsupported market feed")

    summary = summary.strip() if isinstance(summary, str) else ""
    title = title or summary[:100]
    if not title or not isinstance(url, str) or not url.strip():
        return None
    return {
        "title": title, "summary": summary, "url": url, "published_at": stamp,
        "raw_payload": {
            "industry_tags": list(dict.fromkeys(tags))[:10], "symbols": _symbols(securities),
            "securities": securities, "publisher": issuer[:100],
        },
    }
