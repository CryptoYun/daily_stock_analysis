"""Read public exchange reports and Massive Basic. Cache only date-checked raw bars."""
import gzip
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

from .selection import Unavailable

TW = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX"
OTC = "https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes"
SOURCES = {"L": "https://openapi.twse.com.tw/v1/opendata/t187ap",
           "O": "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap"}
MASSIVE = "https://api.massive.com"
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
    with build_opener(ProxyHandler({}), NoRedirect()).open(req, timeout=12) as res:
        return json.loads(res.read(32 << 20).decode("utf-8-sig"))


class Feed:
    def __init__(self, deadline):
        self.deadline = deadline
        self.ready = {}
        self.calls = {}

    def get(self, url, headers=None):
        host = urlsplit(url).hostname
        if host == "api.massive.com":
            key = os.getenv("RADAR_MASSIVE_KEY")
            if not key:
                raise Unavailable("missing_massive_key")
            headers = {"Authorization": "Bearer " + key}
        delay = max(0, self.ready.get(host, 0) - time.monotonic())
        if time.time() + delay + 13 >= self.deadline:
            raise Unavailable("time_budget")
        time.sleep(delay)
        interval = {"api.massive.com": 12.5, "data.sec.gov": .5}.get(host, 1.1)
        self.ready[host] = time.monotonic() + interval
        self.calls[host] = self.calls.get(host, 0) + 1
        try:
            return request(url, headers)
        except Exception as exc:
            raise Unavailable(host + "_" + str(getattr(exc, "code", "unavailable"))) from None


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
        report = feed.get(url)
        if str(report.get("date")) != day.strftime("%Y%m%d"):
            raise Unavailable("wrong_trade_date")
        table = max(report["tables"], key=lambda t: len(t.get("data", [])))
        fields = [v.strip() for v in table["fields"]]
        indexes = [fields.index(k) for k in columns]
        for row in table["data"]:
            code = row[indexes[0]].strip()
            if not re.fullmatch(r"[1-9][0-9]{3}", code):
                continue
            symbol = code + suffix
            bar = [number(row[i]) for i in indexes[1:]]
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


def us_list(feed, dates, session):
    # Reference data identifies common stocks explicitly. Never infer from names.
    names, ciks, exchanges = {}, {}, set()
    for r in pages(feed, "/v3/reference/tickers", market="stocks", active="true",
                   type="CS", date=str(dates[-1]), limit=1000):
        if r.get("primary_exchange") not in {"XNAS", "XNYS", "XASE"} or r.get("type") != "CS":
            continue
        symbol = r["ticker"]
        if re.fullmatch(r"[A-Z][A-Z0-9.]{0,11}", symbol):
            names[symbol] = r["name"]
            exchanges.add(r["primary_exchange"])
            if r.get("cik"):
                ciks[symbol] = str(r["cik"]).zfill(10)
    if len(names) < 2500 or len(exchanges) != 3:
        raise Unavailable("short_us_directory")
    splits = pages(feed, "/stocks/v1/splits", limit=1000,
                   **{"execution_date.gte": str(dates[0]), "execution_date.lte": str(session)})
    return names, ciks, {r["ticker"] for r in splits}


def us_day(feed, day):
    data = feed.get(f"{MASSIVE}/v2/aggs/grouped/locale/us/market/stocks/{day}?adjusted=false&include_otc=false")
    if (data.get("status") != "OK" or data.get("adjusted") is not False
            or data.get("resultsCount", len(data["results"])) != len(data["results"])):
        raise Unavailable("bad_grouped_response")
    rows = {}
    for r in data["results"]:
        if datetime.fromtimestamp(r["t"]/1000, NY).date() != day:
            raise Unavailable("wrong_trade_date")
        symbol = r["T"]
        close, vol, vw, high = [number(r.get(k)) for k in ("c", "v", "vw", "h")]
        if symbol in rows or not all((close, vol, vw, high)):
            rows[symbol] = None
        else:
            rows[symbol] = [close, vol, vw*vol, high, None, None]
    return rows


def history(feed, market, dates, names, cache):
    folder = Path(cache) / market
    folder.mkdir(parents=True, exist_ok=True)
    result = {}
    for d in reversed(dates):
        path = folder / f"{d}.json.gz"
        bars = {}
        if d != dates[-1] and path.is_file():
            try:
                with gzip.open(path, "rt", encoding="utf8") as stream:
                    entry = json.load(stream)
                if entry["day"] == str(d) and entry["market"] == market:
                    bars = entry["bars"]
            except (OSError, EOFError, ValueError, KeyError):
                pass
        if len(names.keys() & bars.keys()) < len(names)*.98:
            bars = (tw_day if market == "tw" else us_day)(feed, d)
            if len(names.keys() & bars.keys()) < len(names)*.98:
                raise Unavailable("coverage_below_98pct_" + str(d))
            tmp = path.with_suffix(".tmp")
            with gzip.open(tmp, "wt", encoding="utf8") as stream:
                json.dump(dict(day=str(d), market=market, bars=bars), stream, allow_nan=False)
            tmp.replace(path)
        result[d] = bars
    for old in folder.glob("????-??-??.json.gz"):
        if old.name[:10] < str(dates[0]):
            old.unlink()
    return result
