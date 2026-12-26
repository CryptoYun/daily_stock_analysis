"""Public, credential-free checks. No imputation or changes to the universe."""
import math
import re
import time
from datetime import datetime
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

from .selection import Unavailable, valid

TW_CSV = "https://www.twse.com.tw/exchangeReport/STOCK_DAY_ALL?response=open_data"
LISTED = "https://openapi.twse.com.tw/v1/exchangeReport/"
OTC = "https://www.tpex.org.tw/openapi/v1/"
HALTS = "https://www.nasdaqtrader.com/rss.aspx?feed=tradehalts&haltdate="
VENUES = {"XNAS": (105, {"NMS", "NGM", "NCM"}), "XNYS": (106, {"NYQ"}), "XASE": (107, {"ASE"})}
BAD = (Unavailable, KeyError, ValueError, IndexError, TypeError, AttributeError, OverflowError, OSError)


def roc_date(x):
    value = str(x).strip().replace("/", "")
    if not re.fullmatch(r"\d{7}", value):
        raise ValueError
    return datetime.strptime(str(int(value) + 19110000), "%Y%m%d").date()


def halt_rss(raw):
    if "<!DOCTYPE" in raw.upper() or "<!ENTITY" in raw.upper():
        raise ValueError
    root = ElementTree.fromstring(raw)
    if root.findtext("channel/title") != "NASDAQTrader.com":
        raise ValueError
    return [{e.tag.split("}")[-1]: (e.text or "").strip() for e in item}
            for item in root.findall("channel/item")]


def halt_records(feed, market, day):
    halted = set()
    if market == "us":
        for r in feed.get(HALTS + day.strftime("%m%d%Y")):
            if r["HaltDate"] == day.strftime("%m/%d/%Y") and r.get("HaltTime"):
                halted.add(r["IssueSymbol"])
    else:
        if not hasattr(feed, "tw_halts") or not isinstance(feed.tw_halts, tuple):
            feed.tw_halts = (feed.get(LISTED + "TWTAWU"), feed.get(OTC + "tpex_cmode"))
        if isinstance(getattr(feed, "audit", None), dict) and not hasattr(feed, "otc_history"):
            try:
                feed.otc_history = feed.get(OTC + "tpex_spendi_history")
            except BAD:
                feed.otc_history = []
                feed.audit["otc_history_unavailable"] = True
        for r in getattr(feed, "otc_history", ()):
            if r.get("DateOfSuspendedTrading") and roc_date(r["DateOfSuspendedTrading"]) == day:
                halted.add(r["SecuritiesCompanyCode"] + ".TWO")
        for r in feed.tw_halts[0]:
            start = roc_date(r["TradingHaltDate"])
            end = r.get("TradingResumptionDate")
            if start == day or (end and start < day < roc_date(end)):
                halted.add(r["Code"] + ".TW")
        for r in feed.tw_halts[1]:
            if roc_date(r["Date"]) == day and r.get("SuspensionOfTrading") in ("Ｙ", "Y"):
                halted.add(r["SecuritiesCompanyCode"] + ".TWO")
    return halted


def tw_quotes(feed, suffix, day):
    listed = suffix == ".TW"
    url = TW_CSV if listed else OTC + "tpex_mainboard_daily_close_quotes"
    keys = (["收盤價", "成交股數", "成交金額", "最高價"] if listed else
            ["Close", "TradingShares", "TransactionAmount", "High", "LatestBidPrice", "LatesAskPrice"])
    result = {}
    for r in feed.get(url):
        if roc_date(r["日期" if listed else "Date"]) != day:
            raise ValueError
        code = r["證券代號" if listed else "SecuritiesCompanyCode"] + suffix
        bar = []
        for k in keys:
            try:
                bar.append(float(str(r.get(k)).replace(",", "")))
            except ValueError:
                bar.append(None)
        result[code] = None if code in result else bar + ([None, None] if listed else [])
    if not result:
        raise ValueError
    return result


def us_quote(feed, symbol, day):
    venue, exchanges = VENUES[feed.venues[symbol]]
    if not re.fullmatch(r"[A-Z]{1,6}", symbol):
        raise ValueError
    raw = feed.get(f"https://push2his.eastmoney.com/api/qt/stock/kline/get?secid={venue}.{symbol}"
                   "&fields1=f1,f2,f3,f4,f5,f6&fields2=f51,f52,f53,f54,f55,f56,f57&klt=101&fqt=0"
                   f"&beg={day:%Y%m%d}&end={day:%Y%m%d}")
    data = raw["data"]
    if raw["rc"] != 0 or data["code"] != symbol or data["market"] != venue or len(data["klines"]) != 1:
        raise ValueError
    date, op, close, high, low, vol, amount = data["klines"][0].split(",")
    if date != str(day):
        raise ValueError
    op, c, h, low, v, a = map(float, [op, close, high, low, vol, amount])
    if not all(math.isfinite(x) for x in (op, c, h, low, v, a)) or not v.is_integer() or v < 0:
        raise ValueError
    if v and not (0 < low <= min(op, c, a/v) <= max(op, c, a/v) <= h):
        raise ValueError
    chart = feed.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval=1d&range=3mo")
    info = chart["chart"]["result"][0]
    meta = info["meta"]
    if (meta["symbol"] != symbol or meta["currency"] != "USD" or meta["exchangeName"] not in exchanges
            or meta["instrumentType"] != "EQUITY" or meta["exchangeTimezoneName"] != "America/New_York"
            or chart["chart"].get("error")):
        raise ValueError
    i, = [i for i, stamp in enumerate(info["timestamp"])
          if datetime.fromtimestamp(stamp, ZoneInfo("America/New_York")).date() == day]
    quote = info["indicators"]["quote"][0]
    if quote["volume"][i] != v:
        raise ValueError
    if v == 0 and a == 0:
        return [None, 0, 0, None, None, None]
    for field, value in zip(("open", "close", "high", "low"), (op, c, h, low)):
        if not math.isclose(quote[field][i], value, rel_tol=1e-7, abs_tol=0.00001):
            raise ValueError
    if not v:
        raise ValueError
    return [c, v, a, h, None, None]


def check_gaps(feed, market, day, names, bars, latest, remaining):
    missing = {k for k in names if not valid(bars.get(k))}
    audit = feed.audit
    failures = set()
    try:
        halts = halt_records(feed, market, day) & names.keys()
    except BAD:
        halts = set()
        failures.add("halt_feed")
    if market == "tw" and audit.get("otc_history_unavailable"):
        failures.add("otc_history")
    zeros = feed.zero.get(day, set()) & missing
    partial = feed.unpriced.get(day, set()) & missing
    conflicts = feed.conflicts.get(day, set()) & missing
    zeros = zeros - conflicts - halts if market == "tw" else set()
    targets = missing - halts - zeros - conflicts
    filled = set()
    if market == "tw" and day == getattr(feed, "latest_day", day):
        for suffix in (".TW", ".TWO"):
            group = {k for k in targets if k.endswith(suffix)}
            if not group:
                continue
            try:
                extra = tw_quotes(feed, suffix, day)
            except BAD:
                failures.add(suffix)
                continue
            for k in group:
                b = extra.get(k)
                if not b:
                    continue
                if b[1] == 0 and b[2] == 0 and k not in partial:
                    zeros.add(k)
                elif valid(b) and (k not in bars or feed.partial_values.get((day, k)) == b[1:3]):
                    bars[k] = b
                    filled.add(k)
    elif market == "us" and len(targets | conflicts) > .02 * len(names):
        attempts = 0
        for k in sorted(targets - bars.keys(), key=lambda s: (-(latest.get(s) or [0, 0])[1], s)):
            if (time.time() + remaining*12.5 + 80 >= feed.deadline or feed.backup_count >= 40
                    or attempts >= 5 or len(missing - halts - filled) <= .02 * len(names)):
                break
            feed.backup_count += 1
            try:
                b = us_quote(feed, k, day)
            except Unavailable as e:
                failures.add("us_public")
                if str(e).endswith(("_429", "_403")):
                    feed.backup_count = 40
                    break
                attempts += 1
                continue
            except BAD:
                failures.add("us_unverified")
                attempts += 1
                continue
            if valid(b):
                bars[k] = b
                filled.add(k)
    if market == "tw":
        from .repairs import tw_repair
        needed = len(missing - halts - zeros - filled) - len(names) // 50
        more, inactive = tw_repair(feed, day, targets - filled - zeros, bars, remaining, needed, failures)
        filled.update(more)
        zeros.update(inactive)
    unresolved = missing - filled - halts
    stats = dict(day=str(day), recovered=len(filled), halt_record=len(halts),
                 no_trade=len(zeros & unresolved), missing_price=len(partial & unresolved - zeros),
                 other_missing=len(unresolved - zeros - partial), unavailable=sorted(failures))
    stats.update(absent=len(names.keys() - bars.keys()), invalid=len(missing - filled - (names.keys() - bars.keys())),
                 conflicts=len(conflicts))
    audit.setdefault("gap_checks", []).append(stats)
    feed.gaps[str(day)] = dict(recovered=sorted(filled), halt_record=sorted(halts),
                               no_trade=sorted(zeros & unresolved), missing_price=sorted(partial & unresolved - zeros),
                               missing=sorted(unresolved - zeros - partial))
