"""Only complete matched sessions enter the common screening filters."""
from collections import Counter
from datetime import timedelta
from math import isfinite, tanh
from statistics import fmean

import pandas as pd

from src.core.trading_calendar import get_session_open_close, get_trading_dates
from ..filter import apply_hard_filters
from ..models import HardFilterConfig


class Unavailable(RuntimeError):
    """Safe reason code, with no request URLs or credentials."""


def calendar(market, day):
    sessions = get_trading_dates(market, day - timedelta(days=65), day)
    if sessions is None or len(sessions) < 21:
        raise Unavailable("calendar_unavailable")
    if sessions[-1].date() != day:
        return None
    opening, closing = get_session_open_close(market, day)
    if not opening or not closing or len(sessions) < 22:
        raise Unavailable("calendar_incomplete")
    dates = [s.date() for s in sessions[-22:-1]]
    return opening, closing, dates


def valid(bar):
    return bool(bar and len(bar) == 6 and all(type(v) in (int, float) and isfinite(v)
                and v > 0 for v in bar[:4]) and bar[3] >= bar[0])


def availability(universe, bars, details):
    """A symbol contributes once. A trading status is never a substitute bar."""
    symbols = set(universe)
    priced = {s for s in symbols if valid(bars.get(s))}
    excluded = symbols & (set(details.get("halt_record", ())) | set(details.get("no_trade", ())))
    acquired = len(priced | excluded)
    return dict(universe=len(symbols), acquired=acquired, valid=len(priced),
                missing=len(symbols) - acquired), excluded


def preliminary(market, universe, history, dates, limits, blocked, gaps=None):
    if len(dates) != 21 or sorted(set(dates)) != dates or set(history) != set(dates):
        raise Unavailable("invalid_session_window")
    audit = Counter(universe=len(universe))
    excluded = set()
    daily = {}
    for day in dates:
        stats, inactive = availability(universe, history[day], (gaps or {}).get(str(day), {}))
        daily[str(day)] = stats
        excluded.update(inactive)
        if not universe or not stats["valid"]:
            raise Unavailable("no_valid_prices_" + str(day))
    complete = sum(all(valid(history[d].get(k)) for d in dates) for k in universe if k not in excluded)
    if not complete:
        raise Unavailable("no_complete_history")
    audit.update({"complete_eligible": complete, "matched": len(universe.keys() & history[dates[-1]].keys()),
                  "valid_latest": stats["valid"], "acquired_latest": stats["acquired"],
                  "inactive": len(excluded)})
    rows = []
    for symbol in sorted(universe):
        if symbol in excluded:
            continue
        if symbol in blocked:
            audit["corporate_action"] += 1
            continue
        bars = [history[d].get(symbol) for d in dates]
        if not all(valid(b) for b in bars):
            audit["invalid_history"] += 1
            continue
        closes = [b[0] for b in bars]
        price, vol, amount, high, bid, ask = bars[-1]
        avg_vol = fmean(b[1] for b in bars[:-1])
        avg_amount = fmean(b[2] for b in bars[:-1])
        if min(vol / limits["volume"], avg_vol / limits["avg_volume"],
               avg_amount / limits["avg_amount"]) < 1:
            audit["thin"] += 1
            continue
        # Conservative extra guard for discontinuities, including unverified splits.
        jump = max(abs(b / a - 1) for a, b in zip(closes, closes[1:]))
        if jump > (.115 if market == "tw" else .45):
            audit["discontinuity"] += 1
            continue
        spread = None
        if bid is not None and ask is not None:
            if not (0 < bid <= ask and isfinite(ask)):
                audit["bad_quote"] += 1
                continue
            spread = 200 * (ask - bid) / (ask + bid)
            if spread > limits["spread_pct"]:
                audit["wide"] += 1
                continue
        ma5, ma10, ma20 = (fmean(closes[-n:]) for n in (5, 10, 20))
        # Smooth each previous binary comparison around 50% of its weight.
        trend = round(sum(w * (1 + tanh((a / b - 1) / scale)) / 2 for w, a, b, scale in (
            (30, price, ma20, .10), (25, ma5, ma10, .04),
            (25, ma10, ma20, .06), (20, price, closes[-6], .10))), 1)
        rvol = vol / avg_vol
        if not isfinite(rvol) or (rvol >= 8 and high / price >= 1.08):
            audit["suspect"] += 1
            continue
        liquidity = min(100, 50 * avg_amount / limits["avg_amount"])
        rows.append(dict(symbol=symbol, price=price, change_pct=100 * (price / closes[-2] - 1), amount=amount, volume=vol,
                         avg_volume=avg_vol, avg_amount=avg_amount, volume_ratio_20d=rvol,
                         trend=trend, ma5=ma5, ma10=ma10, ma20=ma20,
                         spread_pct=spread, spread_basis="previous_close" if spread is not None else None,
                         risk_flags=["extreme_volume"] if rvol >= 8 else [],
                         base=.30*trend + .15*min(100, 25*rvol) + .15*liquidity))
    audit = dict(audit, daily=daily, warning_days=sorted(
        day for day, row in daily.items() if row["acquired"] * 100 < 98 * len(universe)))
    if not rows:
        return [], dict(audit)
    cfg = HardFilterConfig(exclude_st=False, amount_min=limits["amount"],
                           price_min=limits["price"], volume_ratio_20d_min=2)
    passed = apply_hard_filters(pd.DataFrame(rows), cfg)
    audit["passed"] = len(passed)
    best = sorted((rows[i] for i in passed.index),
                  key=lambda x: (x["spread_pct"] is None, -x["base"], x["symbol"]))
    return best[:30], dict(audit)


def rank(rows, events, mentions, now):
    ranked = []
    for row in rows:
        symbol = row["symbol"]
        evidence = events.get(symbol, [])
        catalyst = max(((100 if now - e["time"] <= timedelta(hours=24) else 50)
                        * (.6 if e.get("kind") == "news" else 1) for e in evidence), default=0)
        count = mentions.get(symbol)
        ratio = row["volume_ratio_20d"]
        if ratio >= 15 and not any(e.get("kind") != "news" for e in evidence):
            continue
        flags = row["risk_flags"].copy()
        if not evidence:
            flags.append("no_verified_catalyst")
        if (count or 0) >= 100 and ratio >= 8:
            flags.append("social_spike")
        if row["spread_pct"] is None:
            flags.append("spread_unverified")
        score = row["base"] + .35*catalyst + .05*min(100, count or 0)
        if not mentions:
            score /= .95
        if ratio >= 8:
            score -= 10
        ranked.append(dict(row, risk_flags=flags, score=round(max(0, score), 2),
                           social_mentions=count, evidence=evidence, catalyst_score=catalyst,
                           missing_fields=[k for k, v in (("social", count), ("spread", row["spread_pct"]),
                                                          ("event", evidence or None)) if v is None]))
    ranked.sort(key=lambda x: (x["spread_pct"] is None, -x["score"], x["symbol"]))
    return ([r for r in ranked[:10] if r["spread_pct"] is not None],
            [r for r in ranked[:10] if r["spread_pct"] is None])
