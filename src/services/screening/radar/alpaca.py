"""Optional historical SIP repair. No trading, live quotes or alternate feeds."""
import math
import os
import re
import time
from datetime import datetime
from urllib.parse import urlencode

from .selection import Unavailable, valid

BARS = "https://data.alpaca.markets/v2/stocks/bars"


def _batch(feed, symbols, days, zone, end, headers):
    params = dict(symbols=",".join(symbols), timeframe="1Day", feed="sip", adjustment="raw",
                  asof="-", start=str(days[0]), end=end.isoformat(), limit=10000, sort="asc")
    found = {}
    for _ in range(4):
        data = feed.get(BARS + "?" + urlencode(params), headers=headers)
        if not isinstance(data["bars"], dict) or data.get("message"):
            raise ValueError
        for symbol, rows in data["bars"].items():
            if symbol not in symbols or not isinstance(rows, list):
                raise ValueError
            for row in rows:
                stamp = datetime.fromisoformat(row["t"].replace("Z", "+00:00"))
                if stamp.tzinfo is None:
                    raise ValueError
                local = stamp.astimezone(zone)
                key = local.date(), symbol
                if local.date() not in days or local.time() != datetime.min.time() or key in found:
                    raise ValueError
                found[key] = None
                o, h, low, c, v, vw = (row.get(k) for k in ("o", "h", "l", "c", "v", "vw"))
                if not all(type(x) in (int, float) and math.isfinite(x) and x > 0 for x in (o, h, low, c, v, vw)):
                    continue
                if not low <= min(o, c, vw) <= max(o, c, vw) <= h or not float(v).is_integer():
                    continue
                bar = [c, v, v * vw, h, None, None]
                if valid(bar):
                    found[key] = bar
        token = data.get("next_page_token")
        if not token:
            return found
        if not isinstance(token, str) or token == params.get("page_token") or len(token) > 2048:
            raise ValueError
        params["page_token"] = token
    raise ValueError


def sip_repair(feed, names, days, batches, zone):
    """Return ephemeral repairs separately so they never enter shared caches."""
    stats = dict(status="not_needed", symbols=0, filled=0, rejected=0)
    feed.audit["alpaca"] = stats
    missing = {d: names.keys() - batches[d].keys() for d in days}
    symbols = sorted(s for s in set().union(*missing.values()) if re.fullmatch(r"[A-Z][A-Z0-9.]{0,11}", s))
    stats["symbols"] = len(symbols)
    if not symbols:
        return {}
    key, secret = os.getenv("RADAR_ALPACA_KEY_ID"), os.getenv("RADAR_ALPACA_SECRET_KEY")
    if not key or not secret:
        stats["status"] = "unconfigured"
        return {}
    end = datetime.combine(days[-1], datetime.max.time().replace(microsecond=0), zone)
    if end.timestamp() > time.time() - 900:
        stats["status"] = "too_recent"
        return {}
    headers = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}
    repairs = {}
    stats["status"] = "ok"
    for i in range(0, len(symbols), 100):
        if i >= 1200 or time.time() + 75 >= feed.deadline:
            stats["status"] = "budget"
            break
        try:
            found = _batch(feed, symbols[i:i+100], days, zone, end, headers)
        except Unavailable as exc:
            code = str(exc).rsplit("_", 1)[-1]
            stats["status"] = code if code in ("401", "403", "429", "400", "422") else "unavailable"
            break
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError, OSError):
            stats["status"] = "invalid_response"
            break
        for (d, symbol), bar in found.items():
            if symbol not in missing[d]:
                continue
            if bar is None:
                stats["rejected"] += 1
                continue
            repairs.setdefault(d, {})[symbol] = bar
            stats["filled"] += 1
    return repairs
