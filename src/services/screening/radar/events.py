"""Official disclosures and bounded public social samples."""
import re
import time
from datetime import datetime, timedelta

from .market_data import SOURCES, roc
from .selection import Unavailable


def clean(text, length=120):
    return re.sub(r"[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069\s]+", " ", str(text)).strip()[:length]


def collect(feed, market, rows, ciks, now, contact):
    events, mentions, issues = {}, {}, []
    wanted = {r["symbol"] for r in rows}
    if not wanted:
        return events, mentions, issues

    def add(symbol, stamp, title, url):
        if stamp.tzinfo is None or not now - timedelta(hours=72) <= stamp <= now:
            return
        title = clean(title)
        if not title or symbol not in wanted:
            return
        group = events.setdefault(symbol, [])
        if not any(e["title"] == title and e["url"] == url for e in group):
            group.append(dict(title=title, time=stamp, url=url))

    if market == "tw":
        for board, root in SOURCES.items():
            url = root + "04_" + board
            try:
                for item in feed.get(url):
                    item = {k.strip(): v for k, v in item.items()}
                    key = "公司代號" if board == "L" else "SecuritiesCompanyCode"
                    symbol = item[key] + (".TW" if board == "L" else ".TWO")
                    if symbol not in wanted:
                        continue
                    clock = datetime.strptime(str(item["發言時間"]).zfill(6), "%H%M%S").time()
                    stamp = datetime.combine(roc(item["發言日期"]), clock, now.tzinfo)
                    add(symbol, stamp, item["主旨"], "https://mops.twse.com.tw/mops/#/web/t05st01")
            except (Unavailable, KeyError, TypeError, ValueError, AttributeError):
                issues.append(board + "_disclosures_incomplete")
    else:
        if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", contact):
            issues.append("sec_contact_missing")
        else:
            for row in rows:
                symbol = row["symbol"]
                cik = ciks.get(symbol, "")
                if not re.fullmatch(r"\d{10}", cik):
                    issues.append("no_cik_" + symbol)
                    continue
                try:
                    doc = feed.get(f"https://data.sec.gov/submissions/CIK{cik}.json",
                                   {"User-Agent": "PremarketRadar " + contact})
                    data = doc["filings"]["recent"]
                    for i, form in enumerate(data["form"][:10]):
                        if form not in {"8-K", "10-Q", "10-K", "6-K", "20-F"}:
                            continue
                        stamp = datetime.fromisoformat(data["acceptanceDateTime"][i])
                        accession = data["accessionNumber"][i]
                        if not re.fullmatch(r"\d{10}-\d{2}-\d{6}", accession):
                            continue
                        url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}/{accession}-index.htm"
                        add(symbol, stamp, form + " " + data["primaryDocDescription"][i], url)
                except (Unavailable, KeyError, TypeError, ValueError, IndexError):
                    issues.append("sec_incomplete")
                    break
        if feed.deadline - time.time() > 30:
            try:
                for page in range(1, 6):
                    result = feed.get(f"https://apewisdom.io/api/v1.0/filter/all-stocks/page/{page}")
                    for r in result["results"]:
                        if r["ticker"] in wanted and str(r["mentions"]).isdecimal():
                            mentions.setdefault(r["ticker"], int(r["mentions"]))
                    if page >= int(result.get("pages", 1)) or feed.deadline - time.time() < 100:
                        break
                issues.append("social_page1_time_unverified")
            except (Unavailable, KeyError, ValueError, TypeError):
                issues.append("social_unavailable")
        else:
            issues.append("social_timeout")
    for group in events.values():
        group.sort(key=lambda e: e["time"], reverse=True)
        del group[3:]
    return events, mentions, issues
