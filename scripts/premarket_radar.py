"""Run from the repository root with python -m scripts.premarket_radar."""
import argparse
import json
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

from src.core.trading_calendar import MARKET_TIMEZONE
from src.services.screening.radar.enrichment import enrich
from src.services.screening.radar.events import collect
from src.services.screening.radar.market_data import Feed, history, tw_list, us_list
from src.services.screening.radar.report import render, summarize, telegram
from src.services.screening.radar.selection import Unavailable, calendar, preliminary, rank

CONFIG = Path(__file__).resolve().parents[1] / "config/premarket_radar.yaml"


def scan(market, now, feed, cache, ai=False, *, session=None):
    schedule = calendar(market, session or now.date())
    if schedule is None:
        return None
    opening, closing, dates = schedule
    limits = yaml.safe_load(CONFIG.read_text(encoding="utf8"))[market]
    if market == "tw":
        names, ciks, blocked = tw_list(feed, dates, now.date()), {}, set()
    else:
        names, ciks, blocked = us_list(feed, dates, now.date())
    bars = history(feed, market, dates, names, cache)
    gaps = feed.gaps if isinstance(feed, Feed) else {}
    rows, audit = preliminary(market, names, bars, dates, limits, blocked, gaps)
    if isinstance(feed, Feed):
        audit.update(feed.audit)
    events, social, issues = collect(feed, market, rows, ciks, now, os.getenv("RADAR_SEC_CONTACT", ""))
    enrich(feed, market, rows, names, dates[-1], now, limits["spread_pct"], events, social, issues)
    picks, watch = rank(rows, events, social, now)
    for row in picks + watch:
        row["name"] = names[row["symbol"]]
    if any(row["missing"] for row in audit["daily"].values()):
        issues.append("history_gaps")
    if market == "us" and watch and not picks:
        issues.append("no_verified_bid_ask")
    if feed.deadline - time.time() < 45:
        issues.append("ai_time_budget")
        ai = False
    result = summarize(picks + watch, ai, deadline=feed.deadline)
    return dict(schema_version="1.0", market=market.upper(), session_date=str(session or now.date()),
                data_as_of=str(dates[-1]), cutoff=now.isoformat(), session_open=opening,
                session_close=closing, history_sessions=dates, status="partial" if issues else "ok",
                gap_details=feed.gaps if isinstance(feed, Feed) else {},
                coverage=audit, candidates=picks, watch=watch, issues=issues, ai=result,
                source_calls=feed.calls, currency="TWD" if market == "tw" else "USD",
                amount_basis="交易所" if market == "tw" else "VWAP×股數估算",
                generated_at=datetime.now(now.tzinfo).isoformat())


def check_time(opening, now):
    if now < opening - timedelta(minutes=30):
        raise Unavailable("before_window")
    if now >= opening - timedelta(minutes=10):
        raise Unavailable("delivery_deadline_passed")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--market", required=True, choices=["tw", "us"])
    p.add_argument("--send", action="store_true")
    p.add_argument("--check", action="store_true", help="Print session times without fetching prices")
    args = p.parse_args()
    market = args.market
    now = datetime.now(ZoneInfo(MARKET_TIMEZONE[market]))
    schedule = calendar(market, now.date())
    if args.check:
        print(schedule[:2] if schedule else "Non-trading day")
        return
    if not schedule:
        print("Non-trading day")
        return
    opening = schedule[0]
    if args.send:
        check_time(opening, now)
    end = (opening - timedelta(minutes=10)).timestamp() if args.send else time.time() + 960
    feed = Feed(min(end - 30, time.time() + 930))
    directory = Path(".radar") / market
    receipt = directory / (str(now.date()) + ".sent")
    if args.send and receipt.exists():
        print("Already sent")
        return
    directory.mkdir(parents=True, exist_ok=True)
    try:
        report = scan(market, now, feed, ".radar/bars", ai=args.send)
    except Unavailable:
        print("Coverage audit", feed.audit, feed.calls)
        raise
    message = render(report)
    (directory / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, allow_nan=False, default=lambda d: d.isoformat(), indent=2),
        encoding="utf8")
    if args.send:
        check_time(opening, datetime.now(now.tzinfo))
        if time.time() + 26 > end:
            raise Unavailable("insufficient_delivery_time")
        telegram(message)
        receipt.touch()
    print("Completed", market, report["coverage"], report["ai"], feed.calls)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print("Radar failed:", str(exc) if isinstance(exc, Unavailable) else type(exc).__name__, file=sys.stderr)
        sys.exit(1)
