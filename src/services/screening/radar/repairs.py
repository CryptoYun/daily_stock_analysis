"""Bounded historical repairs. Missing evidence never becomes a synthetic bar."""
import math
import re
import time
from collections import Counter
from datetime import datetime

from .backup import BAD, roc_date
from .selection import valid


def monthly(feed, symbol, day):
    code, board = symbol.split(".")
    if not re.fullmatch(r"[1-9][0-9]{3}", code) or board not in ("TW", "TWO"):
        raise ValueError
    if board == "TW":
        url = ("https://www.twse.com.tw/rwd/zh/afterTrading/STOCK_DAY"
               f"?date={day:%Y%m}01&stockNo={code}&response=json")
    else:
        url = ("https://www.tpex.org.tw/www/zh-tw/afterTrading/tradingStock"
               f"?code={code}&date={day:%Y/%m}/01&response=json")
    report = feed.get(url)
    table = report["tables"][0] if "tables" in report else report
    identity = str(report.get("stockNo") or report.get("code") or
                   table.get("title") or report.get("title") or "")
    if not re.search(rf"(?<!\d){code}(?!\d)", identity) or report.get("stat", "OK") != "OK":
        raise ValueError
    fields = [x.strip() for x in table["fields"]]
    # Rounded lots or thousands do not establish exact volume, value or zero.
    indices = [fields.index(k) for k in ("日期", "成交股數", "成交金額",
               "收盤價" if "收盤價" in fields else "收盤", "最高價" if "最高價" in fields else "最高")]
    result = {}
    for row in table["data"]:
        raw, v, a, c, h = (str(row[i]).strip().replace(",", "") for i in indices)
        d = roc_date(raw)
        if d.strftime("%Y%m") != day.strftime("%Y%m") or d in result:
            raise ValueError
        if not (v.isdecimal() and a.isdecimal()):
            continue
        if int(v) == int(a) == 0 and c in ("", "--", "---", "0") and h in ("", "--", "---", "0"):
            result[d] = [None, 0, 0, None, None, None]
        elif int(v) > 0:
            try:
                bar = [float(c), int(v), int(a), float(h), None, None]
            except ValueError:
                continue
            if valid(bar):
                result[d] = bar
    return result


def tw_repair(feed, day, targets, bars, remaining, needed, failures):
    if needed <= 0:
        return set(), set()
    if not hasattr(feed, "months"):
        feed.months = {}
    filled, zeros = set(), set()
    for symbol in sorted(targets, key=lambda k: (k in bars, k)):
        if len(filled) + len(zeros) >= needed:
            break
        key = (symbol, day.year, day.month)
        if key not in feed.months:
            if (len(feed.months) >= 36 or time.time() + remaining * 9 + 90 >= feed.deadline
                    or getattr(feed, "stop_monthly", False)):
                continue
            feed.months[key] = {}
            try:
                feed.months[key] = monthly(feed, symbol, day)
            except BAD as exc:
                failures.add("monthly_" + symbol.split(".")[-1])
                if str(exc).endswith(("_429", "_403")):
                    feed.stop_monthly = True
        b = feed.months[key].get(day)
        if b is None:
            continue
        partial = feed.partial_values.get((day, symbol))
        if symbol in bars and (partial is None or partial != b[1:3]):
            continue
        if valid(b):
            bars[symbol] = b
            filled.add(symbol)
        elif symbol not in bars and b[1:3] == [0, 0]:
            zeros.add(symbol)
    feed.audit["monthly_requests"] = len(feed.months)
    return filled, zeros


def range_repair(feed, names, days, batches, root, zone):
    """One raw multi-session query per missing ticker, most affected days first."""
    gaps = {}
    for d in days:
        missing = names.keys() - batches[d].keys()
        if sum(valid(batches[d].get(k)) for k in names) * 100 < len(names) * 98:
            gaps[d] = missing
    counts = Counter(k for symbols in gaps.values() for k in symbols)
    feed.audit.update(absent_symbols=len(counts), absent_all_days=sum(n == len(days) for n in counts.values()))
    attempts = recovered = misses = 0
    for sym in sorted(counts, key=lambda k: (-counts[k], k)):
        if (feed.calls.get("api.massive.com", 0) >= 68 or time.time() + 75 >= feed.deadline
                or misses >= 4 or attempts >= 24):
            break
        if not re.fullmatch(r"[A-Z][A-Z0-9.]{0,11}", sym):
            continue
        attempts += 1
        try:
            data = feed.get(f"{root}/v2/aggs/ticker/{sym}/range/1/day/{days[0]}/{days[-1]}?adjusted=false")
            rows = data.get("results") or []
            if (data.get("status") != "OK" or data.get("ticker") != sym or data.get("next_url")
                    or data.get("adjusted") is not False or data.get("resultsCount", len(rows)) != len(rows)):
                raise ValueError
            found = {}
            for r in rows:
                d = datetime.fromtimestamp(r["t"] / 1000, zone).date()
                if d not in days or d in found or r.get("otc") or r.get("T", sym) != sym:
                    raise ValueError
                c, v, vw, h = (float(r[k]) for k in ("c", "v", "vw", "h"))
                bar = [c, v, v * vw, h, None, None]
                if not valid(bar) or not math.isfinite(vw):
                    raise ValueError
                old = batches[d].get(sym)
                if valid(old) and old[:4] != bar[:4]:
                    raise ValueError
                found[d] = bar
            additions = [d for d in found if sym in gaps.get(d, ())]
            if not additions:
                raise ValueError
            for d in additions:
                batches[d][sym] = found[d]
            recovered += len(additions)
            misses = 0
        except BAD as exc:
            misses += 1
            if str(exc).endswith(("_403", "_429", "time_budget")):
                break
    feed.audit.update(range_requests=attempts, range_filled=recovered)
