"""Read public exchange reports and Massive Basic. Cache only date-checked raw bars."""
import csv
import gzip
import io
import json
import math
import os
import re
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from zoneinfo import ZoneInfo

from .alpaca import sip_repair
from .backup import HALTS, TW_CSV, check_gaps, halt_rss
from .repairs import range_repair
from .selection import Unavailable, availability, valid

TW = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX"
OTC = "https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes"
SOURCES = {"L": "https://openapi.twse.com.tw/v1/opendata/t187ap",
           "O": "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap"}
MASSIVE = "https://api.massive.com"
MOPS_LISTS = {b: f"https://mopsfin.twse.com.tw/opendata/t187ap03_{b}.csv" for b in SOURCES}
NY = ZoneInfo("America/New_York")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise Unavailable("redirect_refused")


def request(url, headers=None, payload=None):
    # Never follow redirects with secrets or log exception URLs.
    req = Request(url, headers=headers or {})
    if payload is not None:
        req.data = json.dumps(payload).encode()
        req.add_header("Content-Type", "application/json")
    tw = urlsplit(url).hostname in {"www.tpex.org.tw", "mopsfin.twse.com.tw", "www.twse.com.tw"}
    if tw:
        req.add_header("Accept-Encoding", "gzip")
    with build_opener(ProxyHandler({}), NoRedirect()).open(req, timeout=25 if tw else 12) as res:
        stream = gzip.GzipFile(fileobj=res) if res.headers.get("Content-Encoding") == "gzip" else res
        raw = stream.read(32 << 20).decode("utf-8-sig")
        if url == TW_CSV or url in MOPS_LISTS.values():
            return list(csv.DictReader(io.StringIO(raw)))
        if url.startswith(HALTS):
            return halt_rss(raw)
        if url.startswith(("https://news.google.com/rss/", "https://www.ptt.cc/atom/")):
            from .enrichment import parse_feed
            return parse_feed(raw)
        return json.loads(raw)


class Feed:
    def __init__(self, deadline, *, audit_window=False):
        self.audit_window = audit_window
        self.deadline = deadline
        self.ready = {}
        self.calls = {}
        self.audit = {}
        self.venues, self.gaps, self.zero, self.unpriced, self.conflicts = {}, {}, {}, {}, {}
        self.backup_count = 0
        self.partial_values = {}

    def mark(self, day, symbol, bar, duplicate):
        if duplicate:
            self.conflicts.setdefault(day, set()).add(symbol)
        elif bar[1] == 0 and bar[2] == 0:
            self.zero.setdefault(day, set()).add(symbol)
        elif bar[1] and bar[1] > 0 and (not bar[0] or not bar[3]):
            self.unpriced.setdefault(day, set()).add(symbol)
            self.partial_values[day, symbol] = bar[1:3]

    def get(self, url, headers=None):
        host = urlsplit(url).hostname
        if host == "api.massive.com":
            key = os.getenv("RADAR_MASSIVE_KEY")
            if not key:
                raise Unavailable("missing_massive_key")
            headers = {"Authorization": "Bearer " + key}
        if host in {"push2his.eastmoney.com", "query1.finance.yahoo.com", "www.nasdaqtrader.com",
                    "apewisdom.io", "www.ptt.cc", "hn.algolia.com"}:
            headers = {"User-Agent": "PremarketRadar/1.0"}
        retries = 2 if host in {"www.tpex.org.tw", "www.twse.com.tw"} and "/openapi/" not in url else 0
        return self._fetch(url, headers, host, retries)

    def _fetch(self, url, headers, host, retries):
        delay = max(0, self.ready.get(host, 0) - time.monotonic())
        if time.time() + delay + (26 if host.endswith(".tw") else 13) >= self.deadline:
            raise Unavailable("time_budget")
        time.sleep(delay)
        interval = {"api.massive.com": 12.5, "data.sec.gov": .5}.get(host, 1.1)
        self.ready[host] = time.monotonic() + interval
        self.calls[host] = self.calls.get(host, 0) + 1
        try:
            return request(url, headers)
        except Exception as exc:
            code = getattr(exc, "code", None)
            if retries and (code in (502, 503, 504, 520, 521, 522, 523, 524, 525) or isinstance(exc, OSError) and code is None):
                if url.startswith(OTC + "?"):
                    url = url.replace("/zh-tw/", "/en-us/")
                time.sleep(3 if retries == 2 else 8)
                return self._fetch(url, headers, host, retries - 1)
            reason = code or type(getattr(exc, "reason", exc)).__name__
            raise Unavailable(f"{host}_{reason}") from None


def number(value):
    try:
        value = float(str(value).replace(",", "").strip())
        return value if math.isfinite(value) else None
    except ValueError:
        return None


def roc(raw):
    return datetime.strptime(str(int(str(raw).replace("/", "")) + 19110000), "%Y%m%d").date()


def tw_list(feed, dates, session):
    result = {}
    for board, root in SOURCES.items():
        try:
            rows = feed.get(MOPS_LISTS[board])
            codes = {r["公司代號"] for r in rows if re.fullmatch(r"[1-9][0-9]{3}", r["公司代號"])}
            if len(codes) < 700 or not all(r["公司簡稱"] for r in rows):
                raise Unavailable("invalid_mops_directory")
            if not all(dates[-1] <= roc(r["出表日期"]) <= session for r in rows):
                raise Unavailable("stale_mops_directory")
        except (Unavailable, KeyError, ValueError, TypeError):
            rows = feed.get(root + "03_" + board)
        count = 0
        for r in rows:
            if not dates[-1] <= roc(r.get("出表日期") or r.get("Date")) <= session:
                raise Unavailable("stale_directory")
            code = r.get("公司代號") or r["SecuritiesCompanyCode"]
            if not re.fullmatch(r"[1-9][0-9]{3}", code):
                continue
            name = r.get("公司簡稱") or r["CompanyAbbreviation"]
            if name.upper().endswith("-DR"):
                continue
            result[code + (".TW" if board == "L" else ".TWO")] = name
            count += 1
        if count < 700:
            raise Unavailable("short_directory")
    return result


def tw_day(feed, day):
    output = {}
    for url, suffix, columns in [
        (f"{TW}?date={day:%Y%m%d}&type=ALLBUT0999&response=json", ".TW",
         ["證券代號", "收盤價", "成交股數", "成交金額", "最高價", "最後揭示買價", "最後揭示賣價"]),
        (f"{OTC}?date={day:%Y/%m/%d}&type=EW&response=json", ".TWO",
         ["代號", "收盤", "成交股數", "成交金額(元)", "最高", "最後買價", "最後賣價"]),
    ]:
        try:
            report = feed.get(url)
        except Unavailable:
            if not isinstance(feed, Feed) or day != getattr(feed, "latest_day", None):
                raise
            feed.audit.setdefault("board_outage", []).append(suffix)
            continue
        if str(report.get("date")) != day.strftime("%Y%m%d"):
            raise Unavailable("wrong_trade_date")
        table = max(report["tables"], key=lambda t: len(t.get("data", [])))
        fields = [v.strip() for v in table["fields"]]
        if suffix == ".TWO" and "Code" in fields:
            columns = ["Code", "Close", "Trading Shares", "Trans. Amount (NTD)", "High",
                       "Latest Bid Price", "Latest Ask Price"]
        indexes = [fields.index(k) for k in columns]
        for row in table["data"]:
            code = row[indexes[0]].strip()
            if not re.fullmatch(r"[1-9][0-9]{3}", code):
                continue
            symbol = code + suffix
            bar = [number(row[i]) for i in indexes[1:]]
            if isinstance(feed, Feed):
                feed.mark(day, symbol, bar, symbol in output)
            output[symbol] = None if symbol in output or None in bar[:4] else bar
    return output


def pages(feed, path, **params):
    url = MASSIVE + path + "?" + urlencode(params)
    for _ in range(20):
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.netloc != "api.massive.com" or parts.path != path:
            raise Unavailable("unexpected_pagination")
        data = feed.get(url)
        if data.get("status", "OK") != "OK" or not isinstance(data.get("results"), list):
            raise Unavailable("bad_reference_response")
        yield from data.get("results", [])
        url = data.get("next_url")
        if not url:
            return
    raise Unavailable("pagination_limit")


def us_directory(feed, day):
    # Reference data identifies common stocks explicitly. Never infer from names.
    names, ciks, exchanges = {}, {}, set()
    for r in pages(feed, "/v3/reference/tickers", market="stocks", active="true",
                   type="CS", date=str(day), limit=1000):
        if r.get("primary_exchange") not in {"XNAS", "XNYS", "XASE"} or r.get("type") != "CS":
            continue
        symbol = r["ticker"]
        if re.fullmatch(r"[A-Z][A-Z0-9.]{0,11}", symbol):
            if symbol in names:
                raise Unavailable("duplicate_us_listing")
            if isinstance(feed, Feed):
                feed.venues[symbol] = r["primary_exchange"]
            names[symbol] = r["name"]
            exchanges.add(r["primary_exchange"])
            if r.get("cik"):
                ciks[symbol] = str(r["cik"]).zfill(10)
    if len(names) < 2500 or len(exchanges) != 3:
        raise Unavailable("short_us_directory")
    return names, ciks


def us_list(feed, dates, session):
    names, ciks = us_directory(feed, dates[-1])
    # Never remove an issue from the coverage denominator based on history.
    splits = pages(feed, "/stocks/v1/splits", limit=1000,
                   **{"execution_date.gte": str(dates[0]), "execution_date.lte": str(session)})
    return names, ciks, {r["ticker"] for r in splits}


def us_day(feed, day, *, expanded=False):
    path = f"{MASSIVE}/v2/aggs/grouped/locale/us/market/stocks/{day}"
    data = feed.get(path + "?adjusted=false&include_otc=" + ("true" if expanded else "false"))
    if (data.get("status") != "OK" or data.get("adjusted") is not False
            or data.get("resultsCount", len(data["results"])) != len(data["results"])):
        raise Unavailable("bad_grouped_response")
    rows = {}
    for r in data["results"]:
        if datetime.fromtimestamp(r["t"]/1000, NY).date() != day:
            raise Unavailable("wrong_trade_date")
        if r.get("otc", False) is not False:
            continue
        symbol = r["T"]
        close, vol, vw, high = [number(r.get(k)) for k in ("c", "v", "vw", "h")]
        if isinstance(feed, Feed) and not expanded:
            feed.mark(day, symbol, [close, vol, 0 if vol == 0 else None, high], symbol in rows)
        if symbol in rows or not all((close, vol, vw, high)):
            rows[symbol] = None
        else:
            rows[symbol] = [close, vol, vw*vol, high, None, None]
    return rows


def recover_missing(feed, names, bars, day, remaining, latest):
    """Use only exact, unadjusted vendor bars. Reserve time for the rest of the window."""
    needed = math.ceil(.98 * len(names)) - len(names.keys() & bars.keys())
    budget = min(68 - feed.calls.get("api.massive.com", 0),
                 int((feed.deadline - time.time() - 45) / 12.5)) - remaining
    if needed <= 0 or budget < needed:
        return
    missing = sorted(names.keys() - bars.keys(),
                     key=lambda k: (-(latest.get(k) or [0, 0])[1], k))
    misses = 0
    for symbol in missing[:budget]:
        if needed <= 0 or misses >= 3 or not re.fullmatch(r"[A-Z][A-Z0-9.]{0,11}", symbol):
            break
        path = f"/v2/aggs/ticker/{symbol}/range/1/day/{day}/{day}?adjusted=false"
        data = feed.get(MASSIVE + path)
        rows = data.get("results") or []
        if (data.get("status") != "OK" or data.get("ticker") != symbol
                or data.get("adjusted") is not False or len(rows) != 1
                or data.get("resultsCount", 1) != 1 or data.get("next_url")):
            misses += 1
            continue
        r = rows[0]
        if (r.get("otc") or r.get("T", symbol) != symbol
                or datetime.fromtimestamp(r["t"]/1000, NY).date() != day):
            raise Unavailable("wrong_recovery_bar")
        c, v, vw, h = (number(r.get(k)) for k in ("c", "v", "vw", "h"))
        if not all(x and x > 0 for x in (c, v, vw, h)) or h < c:
            misses += 1
            continue
        bars[symbol] = [c, v, vw*v, h, None, None]
        needed -= 1
        feed.audit["recovered_bars"] = feed.audit.get("recovered_bars", 0) + 1


def history(feed, market, dates, names, cache):
    if isinstance(feed, Feed):
        feed.latest_day = dates[-1]
    folder = Path(cache) / market
    folder.mkdir(parents=True, exist_ok=True)
    result, batches, failed, fetched = {}, {}, [], {}
    for old in folder.glob("????-??-??.json.gz"):
        if old.name[:10] < str(dates[0]):
            old.unlink()
    for d in reversed(dates):
        path = folder / f"{d}.json.gz"
        if d != dates[-1] and path.is_file():
            try:
                with gzip.open(path, "rt", encoding="utf8") as stream:
                    entry = json.loads(stream.read(8 << 20))
                bars = entry["bars"]
                if (entry["day"] != str(d) or entry["market"] != market or entry.get("format") != 3
                        or not isinstance(bars, dict) or not bars
                        or any(b is not None and (not isinstance(b, list) or not valid(b)) for b in bars.values())):
                    raise ValueError
                age = time.time() - float(entry["fetched"])
                if not 0 <= age <= (86400 if d in dates[-3:] else 7 * 86400):
                    raise ValueError
                fetched[d] = entry["fetched"]
                evidence = {k: set(entry[k]) for k in ("zero", "unpriced", "conflicts")}
                partial = entry["partial"]
                if not isinstance(partial, dict):
                    raise ValueError
                if isinstance(feed, Feed):
                    for k, values in evidence.items():
                        getattr(feed, k)[d] = values
                    feed.partial_values.update({(d, k): v for k, v in partial.items()})
                    feed.audit["cache_hits"] = feed.audit.get("cache_hits", 0) + 1
                batches[d] = bars
                continue
            except (OSError, EOFError, ValueError, KeyError, TypeError, OverflowError):
                pass
        fetched[d] = time.time()
        bars = (tw_day if market == "tw" else us_day)(feed, d)
        if market == "us" and len(names.keys() & bars.keys()) * 100 < len(names) * 98:
            try:
                extra = us_day(feed, d, expanded=True)
            except Unavailable:
                if not isinstance(feed, Feed):
                    raise
                feed.audit.setdefault("missing_expanded", []).append(str(d))
                extra = {}
            for ticker in names.keys() - bars.keys():
                if valid(extra.get(ticker)):
                    bars[ticker] = extra[ticker]
        batches[d] = bars
    sip = {}
    if market == "us" and isinstance(feed, Feed):
        if len(dates) > 1:
            range_repair(feed, names, dates, batches, MASSIVE, NY)
            sip = sip_repair(feed, names, dates, batches, NY)
        else:
            recover_missing(feed, names, batches[dates[0]], dates[0], 0, {})
    for d in reversed(dates):
        bars = batches[d]
        path = folder / f"{d}.json.gz"
        # Persist only primary observations. Recompute status and coverage on every read.
        evidence = {k: sorted(getattr(feed, k).get(d, set())) if isinstance(feed, Feed) else []
                    for k in ("zero", "unpriced", "conflicts")}
        partial = {k: feed.partial_values[d, k] for k in evidence["unpriced"]
                   if (d, k) in feed.partial_values}
        clean = {k: b if valid(b) else None for k, b in bars.items()}
        if clean and not (isinstance(feed, Feed) and d == dates[-1] and feed.audit.get("board_outage")):
            tmp = path.with_suffix(".tmp")
            with gzip.open(tmp, "wt", encoding="utf8", compresslevel=3) as stream:
                json.dump(dict(day=str(d), market=market, bars=clean, format=3, partial=partial, fetched=fetched[d],
                               **evidence), stream, allow_nan=False)
            tmp.replace(path)
        bars.update(sip.get(d, {}))
        details = {}
        if isinstance(feed, Feed):
            check_gaps(feed, market, d, names, bars, result.get(dates[-1], {}), dates.index(d))
            details = feed.gaps[str(d)]
            if market == "us" and "alpaca" in feed.audit:
                check = feed.audit["gap_checks"][-1]
                check["alpaca_filled"] = len(sip.get(d, {}))
                check["recovered"] += check["alpaca_filled"]
                details["recovered"].extend(sorted(sip.get(d, {})))
                if feed.audit["alpaca"]["status"] not in ("ok", "not_needed", "unconfigured"):
                    check["unavailable"].append("alpaca")
        stats, _ = availability(names, bars, details)
        if isinstance(feed, Feed):
            feed.audit.update(last_checked=str(d), acquired_on_check=stats["acquired"], directory_size=len(names))
            feed.audit["gap_checks"][-1].update(stats)
            print("Coverage", market, d, stats, feed.audit["gap_checks"][-1], flush=True)
        if not names or stats["acquired"] * 100 < len(names) * 98:
            if not stats["valid"]:
                raise Unavailable("no_valid_prices_" + str(d))
            failed.append(str(d))
        result[d] = bars
    if failed and isinstance(feed, Feed):
        feed.audit["warning_days"] = failed
    return result
