"""Bounded, optional enrichment for the preliminary shortlist. No trade endpoints."""
import math
import os
import re
import time
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import urlencode, urlsplit
from xml.etree import ElementTree

from src.core.trading_calendar import get_session_open_close
from .events import clean
from .selection import Unavailable

HOST = "https://data.alpaca.markets"
BAD = (Unavailable, KeyError, ValueError, TypeError, IndexError, AttributeError, OverflowError, OSError)


def parse_feed(raw):
    if len(raw) > 2000000 or "<!DOCTYPE" in raw.upper() or "<!ENTITY" in raw.upper():
        raise ValueError
    root = ElementTree.fromstring(raw)
    if root.tag == "rss" and root.find("channel") is not None:
        return [(r.findtext("title"), r.findtext("pubDate"), r.findtext("link"))
                for r in root.findall("channel/item")[:100]]
    if root.tag == "{http://www.w3.org/2005/Atom}feed":
        return [(r.findtext("{*}title"), r.findtext("{*}published") or r.findtext("{*}updated"),
                 r.find("{*}link").get("href")) for r in root.findall("{*}entry")[:100]]
    raise ValueError


def quote_spread(q, close):
    stamp = datetime.fromisoformat(q["t"].replace("Z", "+00:00"))
    bid, ask, bs, size = (q[k] for k in ("bp", "ap", "bs", "as"))
    if (stamp.tzinfo is None or not close - timedelta(seconds=60) <= stamp < close
            or not all(type(x) in (float, int) and math.isfinite(x) and x > 0 for x in (bid, ask, bs, size))
            or bid >= ask or not q.get("bx") or not q.get("ax")):
        raise ValueError
    return 200 * (ask - bid) / (ask + bid), stamp.isoformat()


def us_quotes(feed, rows, day, limit, headers, issues):
    _, close = get_session_open_close("us", day)
    if not close or close.timestamp() > time.time() - 900 or not headers:
        return
    for row in rows[:]:
        if feed.deadline - time.time() < 90:
            break
        symbol = row["symbol"]
        params = dict(symbols=symbol, start=(close - timedelta(seconds=60)).isoformat(),
                      end=(close - timedelta(microseconds=1)).isoformat(), sort="desc", limit=1, feed="sip")
        try:
            data = feed.get(HOST + "/v2/stocks/quotes?" + urlencode(params), headers=headers)
            q, = data["quotes"][symbol]
            spread, stamp = quote_spread(q, close)
        except BAD as exc:
            if str(exc).endswith(("_401", "_403", "_429", "_422", "_400")):
                issues.append("quotes_denied")
                break
            continue
        if spread > limit:
            rows.remove(row)
            feed.audit["wide_sip"] = feed.audit.get("wide_sip", 0) + 1
        else:
            row.update(spread_pct=spread, spread_basis="sip_before_close", quote_time=stamp)


def add_news(news, symbol, title, stamp, url, now):
    if (not isinstance(title, str) or not title.strip() or stamp.tzinfo is None
            or not now - timedelta(hours=72) <= stamp <= now or not isinstance(url, str)
            or len(url) > 1800 or not re.fullmatch(r"https://[^\s<>]+", url)):
        return
    parts = urlsplit(url)
    if parts.netloc.lower() not in ("news.google.com", "www.benzinga.com", "benzinga.com", "www.cnbc.com"):
        return
    title = clean(title, 140)
    items = news.setdefault(symbol, [])
    if not any(e["title"].casefold() == title.casefold() or e["url"] == url for e in items):
        items.append(dict(kind="news", title=title, time=stamp, url=url))


def news_batch(feed, rows, headers, news, now):
    wanted = {r["symbol"] for r in rows}
    params = dict(symbols=",".join(sorted(wanted)), start=(now - timedelta(hours=72)).isoformat(),
                  end=(now - timedelta(minutes=16)).isoformat(), limit=50, sort="desc", include_content="false")
    data = feed.get(HOST + "/v1beta1/news?" + urlencode(params), headers=headers)
    for item in data["news"]:
        try:
            stamp = datetime.fromisoformat(item["created_at"].replace("Z", "+00:00"))
            for symbol in wanted.intersection(item["symbols"]):
                add_news(news, symbol, item["headline"], stamp, item["url"], now)
        except BAD:
            continue


def company_term(name):
    # Keep identifying words, drop instrument descriptions and legal suffixes.
    name = re.split(r"\b(?:class [A-Z]|common stock|ordinary shares?|incorporated|corporation|"
                    r"inc|plc|ltd|corp|limited|holdings)\b|,", name, maxsplit=1, flags=re.I)[0]
    return " ".join(name.strip(" .-").split()[:3])


def rss_news(feed, symbol, name, now, news, tw):
    code = symbol.split(".")[0] if tw else symbol
    term = name if tw else company_term(name)
    if not term:
        return
    distinct = len(term.split()) >= 2 and len(term) >= 8
    query = f'"{term}" ' + ("股票" if tw else ("stock" if distinct else f'"{code}" stock')) + " when:3d"
    lang, country = ("zh-TW", "TW") if tw else ("en", "US")
    params = dict(q=query, hl=lang, gl=country, ceid=country + ":" + ("zh-Hant" if tw else "en"))
    for title, published, url in feed.get("https://news.google.com/rss/search?" + urlencode(params)):
        try:
            if not title or term.casefold() not in title.casefold():
                continue
            if not tw and not re.search(r"(?<!\w)" + re.escape(term) + r"(?!\w)", title, re.I):
                continue
            if not tw and not distinct and not re.search(r"(?<!\w)" + re.escape(code) + r"(?!\w)", title):
                continue
            add_news(news, symbol, title, parsedate_to_datetime(published), url, now)
        except BAD:
            continue


def ptt_counts(feed, rows, names, now):
    entries = feed.get("https://www.ptt.cc/atom/Stock.xml")
    counts, seen = {}, set()
    for title, published, link in entries:
        try:
            stamp = datetime.fromisoformat(published.replace("Z", "+00:00"))
            if (not title or stamp.tzinfo is None or not now - timedelta(hours=24) <= stamp <= now
                    or not link.startswith("https://www.ptt.cc/bbs/Stock/") or link in seen):
                continue
            seen.add(link)
            for row in rows:
                symbol = row["symbol"]
                name = names[symbol]
                if (len(name) >= 2 and name in title) or re.search(r"(?<!\d)" + symbol.split(".")[0] + r"(?!\d)", title):
                    counts[symbol] = counts.get(symbol, 0) + 1
        except BAD:
            continue
    return counts


def discussion_sample(feed, market, rows, names, social, now):
    # Only matching public submissions, never page views, likes or news as posts.
    for row in rows[:10]:
        symbol = row["symbol"]
        if symbol in social or feed.deadline - time.time() < 65:
            continue
        tw = market == "tw"
        term = names[symbol] if tw else company_term(names[symbol])
        if not term or (not tw and (len(term.split()) < 2 or len(term) < 8)):
            continue
        if tw:
            params = dict(q=f'site:ptt.cc/bbs/Stock "{term}" when:1d',
                          hl="zh-TW", gl="TW", ceid="TW:zh-Hant")
            entries = feed.get("https://news.google.com/rss/search?" + urlencode(params))
            matches = set()
            for title, published, url in entries:
                try:
                    stamp = parsedate_to_datetime(published)
                    if (now - timedelta(hours=24) <= stamp <= now and term in title
                            and ("批踢踢" in title or "ptt.cc" in title.lower())
                            and url.startswith("https://news.google.com/")):
                        matches.add(clean(title))
                except BAD:
                    continue
        else:
            params = dict(query=term, tags="(story,comment)", hitsPerPage=50,
                          numericFilters=f"created_at_i>{int(now.timestamp()) - 86400}")
            data = feed.get("https://hn.algolia.com/api/v1/search_by_date?" + urlencode(params))
            matches = set()
            for hit in data["hits"]:
                content = hit.get("comment_text") or hit.get("title") or ""
                if (hit.get("objectID") and 0 <= now.timestamp() - hit["created_at_i"] < 86400
                        and re.search(r"(?<!\w)" + re.escape(term) + r"(?!\w)", content, re.I)):
                    matches.add(hit["objectID"])
        if matches:
            social[symbol] = len(matches)
            row["social_source"] = "PTT 索引" if tw else "Hacker News"


def enrich(feed, market, rows, names, day, now, limit, events, social, issues):
    if not rows or feed.deadline - time.time() < 55:
        return
    tw = market == "tw"
    news = {}
    if tw:
        try:
            social.update(ptt_counts(feed, rows, names, now))
        except BAD:
            issues.append("social_unavailable")
    else:
        key, secret = os.getenv("RADAR_ALPACA_KEY_ID"), os.getenv("RADAR_ALPACA_SECRET_KEY")
        if key and secret and feed.audit.get("alpaca", {}).get("status") not in ("401", "403", "429"):
            headers = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}
            us_quotes(feed, rows, day, limit, headers, issues)
            if rows and "quotes_denied" not in issues and feed.deadline - time.time() > 60:
                try:
                    news_batch(feed, rows, headers, news, now)
                except BAD:
                    issues.append("news_partial")
    for row in rows[:15]:
        symbol = row["symbol"]
        if news.get(symbol) or feed.deadline - time.time() < 60:
            continue
        try:
            rss_news(feed, symbol, names[symbol], now, news, tw)
        except BAD as exc:
            issues.append("news_partial")
            if str(exc).endswith(("_403", "_429")):
                break
    try:
        discussion_sample(feed, market, rows, names, social, now)
    except BAD:
        issues.append("social_partial")
    if social and "social_unavailable" in issues:
        issues.remove("social_unavailable")
        issues.append("social_partial")
    for row in rows:
        symbol = row["symbol"]
        articles = sorted(news.get(symbol, []), key=lambda e: e["time"], reverse=True)
        row["news_count"] = len(articles) or None
        row.setdefault("social_source", "PTT 股板標題" if tw else "ApeWisdom")
        if articles:
            items = events.setdefault(symbol, [])
            items[:] = items[:2] + articles[:2]
    if rows and not news:
        issues.append("news_partial")
    if not social:
        issues.append("social_unavailable")
    issues[:] = list(dict.fromkeys(issues))
