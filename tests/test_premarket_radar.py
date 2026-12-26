"""Offline acceptance and regression tests, without external credentials."""
import json
import os
import tempfile
import time
import unittest
from datetime import date, datetime, timedelta
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from zoneinfo import ZoneInfo

import yaml

from scripts.premarket_radar import CONFIG, check_time, scan
from src.services.screening.radar.events import collect
from src.services.screening.radar.market_data import Feed, history, pages, tw_day, us_day
from src.services.screening.radar.report import summarize, telegram, render
from src.services.screening.radar.selection import Unavailable, calendar, preliminary, rank

NY = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 22, 9, tzinfo=NY)
DATES = calendar("us", NOW.date())[2]
CFG = yaml.safe_load(CONFIG.read_text(encoding="utf8"))


def fixtures(count=1):
    names = {f"A{i}": "Example" for i in range(count)}
    bars = {d: {s: [100, 1_000_000, 100_000_000, 101, 99.9, 100.1] for s in names} for d in DATES}
    for row in bars[DATES[-1]].values():
        row[1:3] = [2_000_000, 200_000_000]
    return names, bars


def choose(names, bars, blocked=()):
    return preliminary("us", names, bars, DATES, CFG["us"], set(blocked))[0]


class RadarTests(unittest.TestCase):
    def test_threshold_excluding_comparison_day(self):
        names, bars = fixtures()
        for v, result in [(1_999_999, 0), (2_000_000, 1), (2_010_000, 1)]:
            bars[DATES[-1]]["A0"][1] = v
            rows = choose(names, bars)
            self.assertEqual(len(rows), result)
            if rows:
                self.assertEqual(rows[0]["volume_ratio_20d"], v/1_000_000)

    def test_missing_and_invalid(self):
        for invalid in [0, -1, float("nan"), float("inf")]:
            n, b = fixtures()
            b[DATES[4]]["A0"][1] = invalid
            with self.assertRaisesRegex(Unavailable, "no_valid_prices"):
                choose(n, b)
            n, b = fixtures(100)
            b[DATES[4]]["A0"][1] = invalid
            self.assertNotIn("A0", [r["symbol"] for r in choose(n, b)])
        n, b = fixtures(100)
        del b[DATES[1]]["A0"]
        self.assertNotIn("A0", [r["symbol"] for r in choose(n, b)])
        del b[DATES[1]]
        with self.assertRaises(Unavailable):
            choose(n, b)

    def test_coverage_guard(self):
        n, b = fixtures()
        b[DATES[-1]] = {}
        with self.assertRaises(Unavailable):
            choose(n, b)

    def test_spread_split_and_liquidity(self):
        n, b = fixtures()
        bar = b[DATES[-1]]["A0"]
        self.assertFalse(choose(n, b, ["A0"]))
        for bid, ask in [(102, 99), (0, 1), (99, 101)]:
            bar[-2:] = [bid, ask]
            self.assertFalse(choose(n, b))
        bar[-2:] = [None, None]
        picks, watch = rank(choose(n, b), {}, {}, NOW)
        self.assertEqual((len(picks), len(watch)), (0, 1))
        self.assertIsNone(watch[0]["social_mentions"])
        bar[2] = 100
        self.assertFalse(choose(n, b))

    def test_limits_and_extremes(self):
        for k in (1, 3, 50):
            rows = choose(*fixtures(k))
            self.assertEqual(len(rows), min(30, k))
            self.assertEqual(len(rank(rows, {}, {}, NOW)[0]), min(k, 10))
        names, bars = fixtures()
        bars[DATES[-1]]["A0"][1] = 15_000_000
        self.assertFalse(rank(choose(names, bars), {}, {}, NOW)[0])

    def test_calendar_dst_holidays_and_deadlines(self):
        self.assertIsNone(calendar("us", date(2026, 12, 25)))
        self.assertIsNone(calendar("tw", date(2026, 12, 20)))
        op, cl, _ = calendar("us", date(2026, 12, 24))
        self.assertEqual((op.hour, op.minute, cl.hour), (9, 30, 13))
        self.assertEqual(op.utcoffset(), timedelta(hours=-5))
        self.assertEqual(calendar("us", date(2026, 7, 6))[0].utcoffset(), timedelta(hours=-4))
        check_time(op, op - timedelta(minutes=30))
        for delta in (31, 10, 0, -5):
            with self.assertRaises(Unavailable):
                check_time(op, op - timedelta(minutes=delta))

    def test_us_aggregate_timestamp_and_duplicates(self):
        row = dict(T="ABC", t=int(NOW.timestamp()*1000), c=10, h=11, vw=9, v=30)
        feed = Mock()
        feed.get.return_value = dict(status="OK", adjusted=False, results=[row])
        self.assertEqual(us_day(feed, NOW.date())["ABC"][2], 270)
        feed.get.return_value["results"].append(dict(row, T="ONLYOTC", otc=True))
        self.assertNotIn("ONLYOTC", us_day(feed, NOW.date(), expanded=True))
        feed.get.return_value["results"].append(row)
        self.assertIsNone(us_day(feed, NOW.date())["ABC"])
        with self.assertRaises(Unavailable):
            us_day(feed, DATES[-1])
        with self.assertRaises(Unavailable):
            tw_day(Mock(get=lambda url: {"date": "20260101"}), DATES[-1])

    def test_pagination_never_sends_key_to_other_host(self):
        feed = Mock()
        feed.get.return_value = dict(status="OK", results=[], next_url="https://invalid.example/")
        with self.assertRaises(Unavailable):
            list(pages(feed, "/test"))
        self.assertEqual(feed.get.call_count, 1)
        with self.assertRaises(Unavailable):
            Feed(0).get("https://example.invalid")

    def test_cache(self):
        names, bars = fixtures()
        with tempfile.TemporaryDirectory() as path, patch(
                "src.services.screening.radar.market_data.us_day", side_effect=lambda _, d: bars[d]) as loader:
            history(None, "us", DATES, names, path)
            self.assertEqual(loader.call_count, 21)
            history(None, "us", DATES, names, path)
            self.assertEqual(loader.call_count, 22)

    def test_event_freshness_and_social(self):
        f = Mock(deadline=time.time() + 90)
        f.get.side_effect = [{"filings": {"recent": {
            "form": ["8-K"]*3,
            "acceptanceDateTime": [(NOW + timedelta(hours=h)).isoformat() for h in [1, -2, -80]],
            "primaryDocDescription": ["Update"]*3, "accessionNumber": ["0000000001-26-000001"]*3}}},
            {"results": [{"ticker": "A0", "mentions": 51}]}]
        events, counts, _ = collect(f, "us", [{"symbol": "A0"}], {"A0": "0000000001"}, NOW, "a@example.org")
        self.assertEqual(len(events["A0"]), 1)
        self.assertEqual(counts["A0"], 51)

    @patch.dict(os.environ, {"RADAR_FREE_CONFIRMED": "true", "RADAR_GEMINI_KEY": "dummy",
                             "RADAR_GEMINI_MODEL": "gemini-2.5-flash"}, clear=True)
    def test_free_guard_and_quota(self):
        send = Mock(side_effect=HTTPError("mock", 429, "", {}, None))
        data = [{"evidence": [{"title": "Fact only"}]}]
        self.assertEqual(summarize([], True, send)["calls"], 0)
        self.assertEqual(summarize(data, False, send)["calls"], 0)
        self.assertEqual(summarize(data, True, send)["status"], "quota_stopped")
        os.environ["RADAR_FREE_CONFIRMED"] = "false"
        self.assertEqual(summarize(data, True, send)["calls"], 0)
        self.assertEqual(send.call_count, 1)

    @patch.dict(os.environ, {"RADAR_FREE_CONFIRMED": "true", "RADAR_GEMINI_KEY": "dummy",
                             "RADAR_GEMINI_MODEL": "gemini-2.5-flash"}, clear=True)
    def test_ai_cannot_change_numbers(self):
        rows = [{"evidence": [{"title": "Fact only"}], "price": 5}]
        for title, status in [("Fake news", "invalid_response"), ("Fact only", "ok")]:
            payload = json.dumps([dict(i=0, j=int(title != "Fact only"), channel="unknown", risk="timing")])
            send = Mock(return_value={"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": payload}]}}]})
            self.assertEqual(summarize(rows, True, send)["status"], status)
            self.assertEqual(rows[0]["price"], 5)

    @patch.dict(os.environ, {"RADAR_BOT_TOKEN": "123:fake", "RADAR_CHAT_ID": "123"}, clear=True)
    def test_telegram(self):
        send = Mock(return_value={"ok": True})
        telegram(("a"*200 + "\n")*30, send)
        self.assertEqual(send.call_count, 2)
        with self.assertRaises(Unavailable):
            telegram("test", Mock(return_value={"ok": False}))

    @patch.dict(os.environ, {}, clear=True)
    def test_us_watch_only_end_to_end(self):
        names, bars = fixtures(12)
        for row in bars[DATES[-1]].values():
            row[-2:] = [None, None]
        feed = Mock(deadline=time.time()+90, calls={})
        feed.get.return_value = {"results": []}
        with patch("scripts.premarket_radar.us_list", return_value=(names, {}, set())), patch(
                "scripts.premarket_radar.history", return_value=bars):
            result = scan("us", NOW, feed, "unused")
        self.assertFalse(result["candidates"])
        self.assertEqual(len(result["watch"]), 10)
        text = render(result)
        self.assertIn("僅供觀察", text)
        self.assertIn("未設定聯絡信箱", text)
        self.assertNotIn("no_verified_catalyst", text)
        self.assertIn("前收價差 未驗證", text)
        self.assertIn("100.00 美元（+0.00%）", text)
        self.assertEqual(result["ai"]["calls"], 0)

    def test_paginated_us_list(self):
        from src.services.screening.radar.market_data import us_list
        stocks = [dict(ticker=f"A{i}", name="Common", primary_exchange=("XNYS", "XNAS", "XASE")[i % 3],
                       type="CS", cik="1234") for i in range(2500)]
        stocks.append(dict(ticker="ETF", name="Fund", primary_exchange="XNYS", type="ETF"))
        feed = Mock()
        feed.get.side_effect = [
            dict(results=stocks[:1000], next_url="https://api.massive.com/v3/reference/tickers?cursor=1"),
            dict(results=stocks[1000:2000], next_url="https://api.massive.com/v3/reference/tickers?cursor=2"),
            dict(results=stocks[2000:]), dict(results=[dict(ticker="A1")])]
        names, ciks, blocked = us_list(feed, DATES, NOW.date())
        self.assertEqual((len(names), ciks["A1"], blocked), (2500, "0000001234", {"A1"}))
        self.assertNotIn("ETF", names)

    def test_recovery_requires_real_unadjusted_bars(self):
        from src.services.screening.radar.market_data import recover_missing
        names, history_rows = fixtures(100)
        day = DATES[-2]
        bars = dict(list(history_rows[day].items())[3:])
        f = Feed(time.time()+900)
        tick = int(datetime.combine(day, NOW.time(), NY).timestamp()*1000)
        bar = dict(t=tick, c=5, h=6, v=20, vw=5)
        def response(sym, adjusted=False):
            return dict(status="OK", ticker=sym, adjusted=adjusted, results=[bar])
        f.get = Mock(side_effect=[response("A0", True), response("A1")])
        recover_missing(f, names, bars, day, 19, {})
        self.assertNotIn("A0", bars)
        self.assertEqual(bars["A1"], [5, 20, 100, 6, None, None])
        self.assertEqual(len(names), 100)
        self.assertEqual(len(bars), 98)
        f.get = Mock(return_value={"status": "OK", "results": []})
        recover_missing(f, names, {}, day, 19, {})
        self.assertEqual(f.get.call_count, 0)
        recover_missing(f, names, dict(list(bars.items())[4:]), day, 19, {})
        self.assertEqual(f.get.call_count, 3)

    def test_incomplete_latest_excludes_only_missing(self):
        n, b = fixtures(100)
        for i in range(3):
            b[DATES[-1]][f"A{i}"] = None
        selected = choose(n, b)
        self.assertTrue(selected)
        self.assertFalse({"A0", "A1", "A2"} & {r["symbol"] for r in selected})

    @patch.dict(os.environ, {"RADAR_FREE_CONFIRMED": "true", "RADAR_GEMINI_KEY": "dummy",
                             "RADAR_GEMINI_MODEL": "gemini-2.5-flash"}, clear=True)
    @patch("src.services.screening.radar.report.time.sleep")
    def test_busy_retry_and_stop(self, sleep):
        rows = [{"evidence": [{"title": "Fact only"}]}]
        busy = HTTPError("mock", 503, "", {}, None)
        payload = json.dumps([dict(i=0, j=0, channel="unknown", risk="timing")])
        valid = {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": payload}]}}]}
        send = Mock(side_effect=[busy, valid])
        self.assertEqual(summarize(rows, True, send)["status"], "ok")
        self.assertEqual(send.call_count, 2)
        self.assertEqual(summarize(rows, True, Mock(side_effect=busy))["calls"], 3)
        self.assertEqual(summarize(rows, True, send, deadline=0)["calls"], 0)
        send = Mock(side_effect=[busy, HTTPError("mock", 429, "", {}, None)])
        self.assertEqual(summarize(rows, True, send)["status"], "quota_stopped")
        self.assertEqual(send.call_count, 2)

    def test_missing_only_bulk_recovery(self):
        names, bars = fixtures(100)
        d = DATES[0]
        missing = dict(list(bars[d].items())[3:])
        missing["A5"] = None
        for fallback, expected in [(bars[d], True), ({"OTC": bars[d]["A0"]}, False)]:
            with tempfile.TemporaryDirectory() as folder, patch(
                    "src.services.screening.radar.market_data.us_day", side_effect=[missing.copy(), fallback]):
                if expected:
                    data = history(None, "us", [d], names, folder)
                    self.assertIsNone(data[d]["A5"])
                    self.assertEqual(len(data[d]), 100)
                else:
                    self.assertEqual(history(None, "us", [d], names, folder)[d], missing)

    @patch("src.services.screening.radar.market_data.time.sleep")
    @patch("src.services.screening.radar.market_data.request")
    def test_exchange_retry(self, request, sleep):
        request.side_effect = [TimeoutError(), {"ok": True}]
        f = Feed(time.time()+90)
        self.assertTrue(f.get("https://www.tpex.org.tw/")["ok"])
        self.assertEqual(f.calls["www.tpex.org.tw"], 2)

    @patch("src.services.screening.radar.market_data.time.sleep")
    @patch("src.services.screening.radar.market_data.request")
    def test_tpex_525_english_fallback(self, request, sleep):
        fields = ["Code", "Close", "Trading Shares", "Trans. Amount (NTD)", "High",
                  "Latest Bid Price", "Latest Ask Price"]
        day = NOW.date()
        twse = {"date": "20261222", "tables": [{"fields": [
            "證券代號", "收盤價", "成交股數", "成交金額", "最高價", "最後揭示買價", "最後揭示賣價"], "data": []}]}
        tpex = {"date": "20261222", "tables": [{"fields": fields,
                "data": [["1234", "11", "2,000", "22,000", "12", "10", "11"]]}]}
        failure = HTTPError("mock", 525, "", {}, None)
        request.side_effect = [twse, failure, tpex]
        result = tw_day(Feed(time.time()+90), day)
        self.assertIn("/en-us/", request.call_args.args[0])
        self.assertEqual(result["1234.TWO"], [11, 2000, 22000, 12, 10, 11])
        request.side_effect = [twse, failure, dict(tpex, date="20261221")]
        with self.assertRaisesRegex(Unavailable, "wrong_trade_date"):
            tw_day(Feed(time.time()+90), day)

    def test_directory_rollover(self):
        from src.services.screening.radar.market_data import tw_list
        good = [dict(公司代號=str(i), 公司簡稱="公司", 出表日期="1151221") for i in range(1100, 1800)]
        stale = [dict(row, 出表日期="1151218") for row in good]
        feed = Mock()
        feed.get.side_effect = [stale, good, good]
        self.assertEqual(len(tw_list(feed, DATES, NOW.date())), 1400)
        self.assertEqual(feed.get.call_count, 3)
        feed.get.side_effect = [stale, stale]
        with self.assertRaisesRegex(Unavailable, "stale_directory"):
            tw_list(feed, DATES, NOW.date())

    def test_gap_partition_and_denominator(self):
        from src.services.screening.radar.backup import check_gaps
        from src.services.screening.radar.report import gap_text
        feed = Feed(time.time()+200)
        d = DATES[-1]
        names = {f"{i}.TW": "company" for i in range(1000, 1006)}
        feed.get = Mock(side_effect=[
            [{"Code": "1000", "TradingHaltDate": "1151221"}], [], [],
            [{"日期": "1151221", "證券代號": "1003", "收盤價": "9", "成交股數": "20",
              "成交金額": "180", "最高價": "10"}]])
        bars = {"1001.TW": None, "1002.TW": None, "1004.TW": [10, 3, 30, 11, 9, 10]}
        feed.mark(d, "1001.TW", [None, 0, 0, None], False)
        feed.mark(d, "1002.TW", [None, 4, 36, None], False)
        check_gaps(feed, "tw", d, names, bars, {}, 20)
        self.assertEqual(len(names), 6)
        self.assertEqual(bars["1003.TW"], [9, 20, 180, 10, None, None])
        self.assertEqual(feed.gaps[str(d)], dict(halt_record=["1000.TW"], no_trade=["1001.TW"],
                         missing_price=["1002.TW"], recovered=["1003.TW"], missing=["1005.TW"]))
        self.assertIn("有量缺價 1", gap_text(feed.audit))

    def test_stale_quotes_are_not_prices(self):
        from src.services.screening.radar.backup import tw_quotes
        f = Mock()
        f.get.return_value = [{"Date": "1151218", "SecuritiesCompanyCode": "1234"}]
        with self.assertRaises(ValueError):
            tw_quotes(f, ".TWO", DATES[-1])

    def test_halt_date_not_missing_bar(self):
        from src.services.screening.radar.backup import halt_records, halt_rss
        raw = """<rss xmlns:n="urn:example"><channel><title>NASDAQTrader.com</title>
        <item><n:IssueSymbol>ABC</n:IssueSymbol><n:HaltTime>10:30</n:HaltTime>
        <n:HaltDate>12/18/2026</n:HaltDate></item></channel></rss>"""
        f = Mock()
        f.get.return_value = halt_rss(raw)
        self.assertEqual(halt_records(f, "us", DATES[-2]), {"ABC"})
        self.assertFalse(halt_records(f, "us", DATES[-1]))
        with self.assertRaises(ValueError):
            halt_rss("<!DOCTYPE bad>" + raw)

    def test_us_crosscheck(self):
        from src.services.screening.radar.backup import us_quote
        f = Feed(time.time()+200)
        f.venues["ABC"] = "XNAS"
        a = dict(rc=0, data=dict(code="ABC", market=105,
                 klines=["2026-12-21,11,10,12,9,123,1230"]))
        q = dict(open=[11], high=[12], low=[9], close=[10], volume=[123])
        chart = dict(chart=dict(result=[dict(meta=dict(symbol="ABC", currency="USD", exchangeName="NMS",
                     instrumentType="EQUITY", exchangeTimezoneName="America/New_York"),
                     timestamp=[int((NOW-timedelta(days=1)).timestamp())], indicators=dict(quote=[q]))]))
        f.get = Mock(side_effect=[a, chart, a, chart])
        self.assertEqual(us_quote(f, "ABC", DATES[-1]), [10, 123, 1230, 12, None, None])
        q["volume"] = [124]
        with self.assertRaises(ValueError):
            us_quote(f, "ABC", DATES[-1])

    def test_acquisition_not_tradability(self):
        names, bars = fixtures(100)
        day = DATES[-1]
        for i in range(4):
            bars[day][f"A{i}"] = None
        gaps = {str(day): dict(halt_record=["A0", "A4", "OUT"], no_trade=["A0", "A1"])}
        rows, stats = preliminary("us", names, bars, DATES, CFG["us"], set(), gaps)
        self.assertEqual((stats["acquired_latest"], stats["valid_latest"]), (98, 96))
        self.assertEqual(stats["warning_days"], [])
        self.assertEqual(stats["daily"][str(day)]["missing"], 2)
        self.assertTrue(rows)
        self.assertFalse({"A0", "A1", "A2", "A3", "A4"} & {r["symbol"] for r in rows})
        gaps[str(day)]["no_trade"] = ["A0"]
        rows, stats = preliminary("us", names, bars, DATES, CFG["us"], set(), gaps)
        self.assertEqual(stats["acquired_latest"], 97)
        self.assertEqual(stats["warning_days"], [str(day)])
        self.assertTrue(rows)

    def test_historical_gap_and_halt_exclude_only_affected(self):
        names, bars = fixtures(100)
        d = DATES[2]
        for i in range(3):
            del bars[d][f"A{i}"]
        self.assertTrue(choose(names, bars))
        gaps = {str(d): dict(halt_record=["A2", "A3"])}
        rows, stats = preliminary("us", names, bars, DATES, CFG["us"], set(), gaps)
        self.assertEqual(stats["daily"][str(d)]["acquired"], 98)
        self.assertFalse({"A0", "A1", "A2", "A3"} & {r["symbol"] for r in rows})

    def test_vendor_zero_is_not_official(self):
        from src.services.screening.radar.backup import check_gaps
        f = Feed(time.time()+80)
        f.get = Mock(return_value=[])
        f.mark(DATES[0], "A", [None, 0, 0, None], False)
        check_gaps(f, "us", DATES[0], {"A": "name"}, {"A": None}, {}, 20)
        self.assertEqual(f.gaps[str(DATES[0])]["missing"], ["A"])

    @patch("src.services.screening.radar.market_data.tw_day")
    def test_full_window_retains_warning_dates(self, loader):
        names, bars = fixtures(100)
        for d in DATES[:2]:
            for k in list(names)[:3]:
                bars[d][k] = None
        loader.side_effect = lambda feed, d: bars[d]
        feed = Feed(time.time()+90, audit_window=True)
        feed.get = Mock(return_value=[])
        with tempfile.TemporaryDirectory() as folder:
            history(feed, "tw", DATES, names, folder)
        self.assertEqual(len(feed.audit["gap_checks"]), 21)
        self.assertEqual(feed.audit["warning_days"], [str(DATES[1]), str(DATES[0])])

    def test_otc_halt_with_valid_bar_is_not_double_counted(self):
        from src.services.screening.radar.backup import check_gaps
        from src.services.screening.radar.selection import availability
        feed = Feed(time.time()+100)
        feed.get = Mock(side_effect=[[], [], [
            {"SecuritiesCompanyCode": "1234", "DateOfSuspendedTrading": "1151221"},
            {"SecuritiesCompanyCode": "4321", "DateOfSuspendedTrading": "1151218"}]])
        d = DATES[-1]
        names = {"1234.TWO": "a", "4321.TWO": "b"}
        bars = {k: [3, 40, 120, 4, None, None] for k in names}
        check_gaps(feed, "tw", d, names, bars, {}, 20)
        stats, inactive = availability(names, bars, feed.gaps[str(d)])
        self.assertEqual(stats["acquired"], 2)
        self.assertEqual(inactive, {"1234.TWO"})

    def test_live_schedule_and_manual_preview(self):
        wf = CONFIG.parents[1] / ".github/workflows/01-premarket-radar.yml"
        text = wf.read_text(encoding="utf8")
        spec = yaml.load(text, Loader=yaml.BaseLoader)
        self.assertIn("workflow_dispatch", spec["on"])
        self.assertEqual(spec["on"]["workflow_dispatch"]["inputs"]["deliver"]["default"], "false")
        self.assertEqual(spec["permissions"], {"contents": "read"})
        self.assertEqual(spec["on"]["schedule"], [
            {"cron": "30 8 * * 1-5", "timezone": "Asia/Taipei"},
            {"cron": "0 9 * * 1-5", "timezone": "America/New_York"},
        ])
        self.assertEqual(set(spec["on"]), {"schedule", "workflow_dispatch"})
        self.assertIn("github.event.schedule == '30 8 * * 1-5' && 'tw' || 'us'", spec["env"]["MARKET"])
        self.assertIn("github.event_name == 'schedule' || inputs.deliver", spec["env"]["LIVE"])
        self.assertEqual(spec["jobs"]["scan"]["environment"], "premarket-radar")
        self.assertEqual(spec["jobs"]["scan"]["if"], "github.ref == 'refs/heads/main'")
        self.assertNotIn("STOCK_LIST", text)

    def test_official_month_strict_units_and_dates(self):
        from src.services.screening.radar.repairs import monthly
        f = Feed(time.time()+900)
        report = dict(title="1234 公司", fields=["日期", "成交股數", "成交金額", "收盤價", "最高價"],
                      data=[["115/12/21", "1,000", "10,000", "10", "11"],
                            ["115/12/18", "0", "0", "--", "--"]])
        f.get = Mock(return_value=report)
        self.assertEqual(monthly(f, "1234.TW", DATES[-1])[DATES[-1]][:4], [10, 1000, 10000, 11])
        with self.assertRaises(ValueError):
            monthly(f, "1235.TW", DATES[-1])
        report["fields"][1] = "成交張數"
        with self.assertRaises(ValueError):
            monthly(f, "1234.TWO", DATES[-1])

    def test_partial_repair_requires_exact_match(self):
        from src.services.screening.radar.repairs import tw_repair
        d, s = DATES[-1], "1234.TW"
        f = Feed(time.time()+900)
        f.months = {(s, d.year, d.month): {d: [10, 20, 200, 11, None, None]}}
        bars = {s: None}
        f.partial_values[d, s] = [20, 201]
        self.assertEqual(tw_repair(f, d, {s}, bars, 0, 1, set())[0], set())
        f.partial_values[d, s] = [20, 200]
        self.assertEqual(tw_repair(f, d, {s}, bars, 0, 1, set())[0], {s})

    def test_range_repair_rejects_adjustments_and_duplicates(self):
        from src.services.screening.radar.repairs import range_repair
        f = Feed(time.time()+900)
        days = DATES[-2:]
        batches = {d: {} for d in days}
        rows = [dict(t=int(datetime.combine(d, NOW.time(), NY).timestamp()*1000),
                     c=10, h=11, v=20, vw=10) for d in days]
        payload = dict(status="OK", ticker="ABC", adjusted=True, results=rows)
        f.get = Mock(return_value=payload)
        for adj, values, expected in [(True, rows, 0), (False, rows*2, 0), (False, rows, 2)]:
            payload.update(adjusted=adj, results=values)
            range_repair(f, {"ABC": "Example"}, days, batches, "https://api.massive.com", NY)
            self.assertEqual(f.audit["range_filled"], expected)
        self.assertEqual(batches[days[0]]["ABC"][:4], [10, 20, 200, 11])

    def test_failed_window_cache_never_implies_approval(self):
        from pathlib import Path
        names, bars = fixtures(100)
        for s in list(names)[:3]:
            bars[DATES[0]][s] = None
        with tempfile.TemporaryDirectory() as folder, patch(
                "src.services.screening.radar.market_data.tw_day", side_effect=lambda f, d: bars[d]) as loader:
            for hits in (0, 20, 19):
                f = Feed(time.time()+60, audit_window=True)
                f.get = Mock(return_value=[])
                history(f, "tw", DATES, names, folder)
                self.assertEqual(f.audit["warning_days"], [str(DATES[0])])
                self.assertEqual(f.audit.get("cache_hits", 0), hits)
                if hits == 20:
                    (Path(folder) / "tw" / f"{DATES[1]}.json.gz").write_bytes(b"invalid")
            self.assertEqual(loader.call_count, 24)

    @patch.dict(os.environ, {"RADAR_ALPACA_KEY_ID": "fixture", "RADAR_ALPACA_SECRET_KEY": "fixture"})
    @patch("src.services.screening.radar.alpaca.time.time", return_value=2000000000)
    def test_sip_pagination_missing_only_and_market_date(self, clock):
        from src.services.screening.radar.alpaca import sip_repair
        from urllib.parse import parse_qs, urlsplit
        days = [date(2025, 3, 7), date(2025, 3, 10)]
        batches = {days[0]: {"B": None}, days[1]: {"A": [8, 1, 8, 9, None, None]}}
        row = dict(t="2025-03-07T05:00:00Z", o=9, c=10, h=11, l=8, v=50, vw=9.5)
        f = Feed(time.time()+300)
        f.get = Mock(side_effect=[{"bars": {"A": [row]}, "next_page_token": "page"},
                                  {"bars": {"B": [row, dict(row, t="2025-03-10T04:00:00Z")]}}])
        out = sip_repair(f, {"A": "a", "B": "b"}, days, batches, NY)
        self.assertEqual(out, {days[0]: {"A": [10, 50, 475, 11, None, None]},
                               days[1]: {"B": [10, 50, 475, 11, None, None]}})
        self.assertNotIn("A", batches[days[0]])
        self.assertEqual(f.audit["alpaca"]["filled"], 2)
        url = urlsplit(f.get.call_args.args[0])
        self.assertEqual((url.scheme, url.netloc, url.path), ("https", "data.alpaca.markets", "/v2/stocks/bars"))
        params = parse_qs(url.query)
        self.assertEqual([params[k][0] for k in ("feed", "adjustment", "asof", "page_token")],
                         ["sip", "raw", "-", "page"])
        self.assertNotIn("fixture", url.query)

    @patch.dict(os.environ, {"RADAR_ALPACA_KEY_ID": "fixture", "RADAR_ALPACA_SECRET_KEY": "fixture"})
    def test_sip_rejects_errors_duplicates_and_zero(self):
        from src.services.screening.radar.alpaca import sip_repair
        day = date(2025, 3, 7)
        row = dict(t="2025-03-07T05:00:00Z", o=9, c=10, h=11, l=8, v=50, vw=9.5)
        for reply, state in [(Unavailable("data.alpaca.markets_403"), "403"),
                             (Unavailable("data.alpaca.markets_429"), "429"),
                             ({"bars": {"A": [row, row]}}, "invalid_response"),
                             ({"bars": {"A": [dict(row, v=0)]}}, "ok"),
                             ({"bars": {"A": [dict(row, t="2025-03-08T05:00:00Z")]}}, "invalid_response")]:
            f = Feed(time.time()+300)
            f.get = Mock(side_effect=[reply])
            self.assertFalse(sip_repair(f, {"A": "a"}, [day], {day: {}}, NY))
            self.assertEqual(f.audit["alpaca"]["status"], state)
            self.assertEqual(f.get.call_count, 1)

    @patch.dict(os.environ, {}, clear=True)
    def test_sip_disabled_and_recent_window(self):
        from src.services.screening.radar.alpaca import sip_repair
        f = Feed(time.time()+300)
        f.get = Mock()
        d = datetime.now(NY).date()
        for expected in ("unconfigured", "too_recent"):
            self.assertFalse(sip_repair(f, {"A": "a"}, [d], {d: {}}, NY))
            self.assertEqual(f.audit["alpaca"]["status"], expected)
            os.environ.update(RADAR_ALPACA_KEY_ID="fixture", RADAR_ALPACA_SECRET_KEY="fixture")
        f.get.assert_not_called()

    def test_incomplete_window_has_no_eligible_symbol(self):
        n, b = fixtures(2)
        del b[DATES[0]]["A0"]
        del b[DATES[1]]["A1"]
        with self.assertRaisesRegex(Unavailable, "no_complete_history"):
            choose(n, b)

    def test_differentiated_trend_and_daily_price(self):
        n, b = fixtures()
        scores = []
        for last in (101, 103, 107):
            b[DATES[-1]]["A0"][0] = last
            b[DATES[-1]]["A0"][3] = last
            row = choose(n, b)[0]
            self.assertAlmostEqual(row["change_pct"], last - 100)
            scores.append(row["trend"])
        self.assertTrue(50 < scores[0] < scores[1] < scores[2] < 100)

    def test_early_close_sip_and_wide_quotes(self):
        from src.services.screening.radar.enrichment import quote_spread, us_quotes
        d = date(2025, 12, 24)
        close = calendar("us", d)[1]
        q = dict(t="2025-12-24T17:59:59.001Z", bp=99.9, ap=100.1, bx="N", ax="Q", bs=2)
        q["as"] = 1
        self.assertAlmostEqual(quote_spread(q, close)[0], .2)
        for bad in [dict(q, bp=101), dict(q, bs=0), dict(q, t="2025-12-24T18:01:00Z")]:
            with self.assertRaises(ValueError):
                quote_spread(bad, close)
        f = Feed(time.time()+160)
        f.get = Mock(side_effect=[{"quotes": {"ABC": [q]}}, {"quotes": {"DEF": [dict(q, bp=90)]}}])
        rows = [{"symbol": "ABC"}, {"symbol": "DEF"}]
        us_quotes(f, rows, d, .5, {"test": "dummy"}, [])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["spread_basis"], "sip_before_close")
        self.assertIn("feed=sip", f.get.call_args.args[0])

    def test_news_dates_dedup_and_sample_mentions(self):
        from src.services.screening.radar.enrichment import add_news, ptt_counts, parse_feed
        news = {}
        for delta in (-80, -2, -2, 2):
            add_news(news, "A", "Example", NOW + timedelta(hours=delta), "https://news.google.com/a", NOW)
        add_news(news, "A", "Spoof", NOW, "https://news.google.com.evil.invalid/a", NOW)
        self.assertEqual(len(news["A"]), 1)
        with self.assertRaises(ValueError):
            parse_feed("<!DOCTYPE rss><rss/>")
        post = ("股票 1234", NOW.isoformat(), "https://www.ptt.cc/bbs/Stock/M.1.html")
        f = Mock()
        f.get.return_value = [post, post, ("12345", NOW.isoformat(), post[2]+"b")]
        self.assertEqual(ptt_counts(f, [{"symbol": "1234.TW"}], {"1234.TW": "台股"}, NOW), {"1234.TW": 1})

    @patch.dict(os.environ, {"RADAR_BOT_TOKEN": "123:fake", "RADAR_CHAT_ID": "123"}, clear=True)
    def test_escape_telegram_and_link(self):
        send = Mock(return_value={"ok": True})
        telegram("A < B & C\nhttps://news.google.com/a", send)
        message = send.call_args.kwargs["payload"]["text"]
        self.assertIn("A &lt; B &amp; C", message)
        self.assertIn("查看來源", message)

    def test_news_identity_and_real_discussion(self):
        from src.services.screening.radar.enrichment import rss_news, discussion_sample
        from email.utils import format_datetime
        f = Feed(time.time()+300)
        url = "https://news.google.com/rss/articles/test"
        f.get = Mock(return_value=[("MP Materials reports", format_datetime(NOW), url),
                                  ("MP other company", format_datetime(NOW), url+"2")])
        news = {}
        rss_news(f, "MP", "MP Materials Corp.", NOW, news, False)
        self.assertEqual(len(news["MP"]), 1)
        hit = dict(objectID="1", created_at_i=int(NOW.timestamp()), title="MP Materials reports")
        f.get = Mock(return_value=dict(hits=[hit, hit, dict(hit, objectID="2", created_at_i=0)]))
        social = {}
        discussion_sample(f, "us", [{"symbol": "MP"}], {"MP": "MP Materials Corp."}, social, NOW)
        self.assertEqual(social, {"MP": 1})
