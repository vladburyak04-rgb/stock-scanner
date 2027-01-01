"""Run with: python -m unittest"""
import unittest
from datetime import datetime, timedelta
from unittest import mock

import scanner

CRIT = {"minChange": 20, "minChangeEarly": 10}


def at(h, m, day=21):
    return datetime(2026, 12, day, h, m, 7, tzinfo=scanner.NY)


def candles(now, price, opening=None):
    t = int(now.timestamp()) // 300 * 300
    return [[t, opening or price, price, price, price]]


class LiveData(unittest.TestCase):
    def test_friday_jump_that_faded_is_dropped(self):
        now = at(9, 47)
        r = {"close": 3.2, "change": 219.7, "open": 1, "VWAP": 1, "stage": "full"}
        live = scanner.live_quote(candles(now, 2.24), {"chartPreviousClose": 3.2}, now)
        self.assertFalse(scanner.apply_live(r, live, CRIT, True))

    def test_live_price_replaces_the_delayed_one(self):
        now = at(11, 0)
        r = {"close": 11.0, "change": 10.0, "open": 10, "VWAP": 10, "stage": "early"}
        live = scanner.live_quote(candles(now, 12.5), {"chartPreviousClose": 10}, now)
        self.assertTrue(scanner.apply_live(r, live, CRIT, True))
        self.assertEqual((r["close"], r["stage"]), (12.5, "full"))

    def test_premarket_change_is_from_yesterdays_close(self):
        # CSBR on Dec 22: closed at 6.75 on Friday and 13.10 on Monday
        meta = {"chartPreviousClose": 6.75, "regularMarketPrice": 13.1, "regularMarketTime": at(16, 0).timestamp()}
        now = at(4, 30, day=22)
        self.assertAlmostEqual(scanner.live_quote(candles(now, 12.68), meta, now)["change"], -3.2, 1)
        meta = {"chartPreviousClose": 13.1, "regularMarketPrice": 14.41, "regularMarketTime": at(9, 40, day=22).timestamp()}
        now = at(9, 40, day=22)
        self.assertAlmostEqual(scanner.live_quote(candles(now, 14.41), meta, now)["change"], 10, 1)

    def test_split_day_change_uses_the_adjusted_close(self):
        # JEM on Dec 29, a 1 for 20 reverse split: Yahoo's last close was still 0.2476, TradingView's was 4.952
        now = at(8, 30, day=29)
        meta = {"chartPreviousClose": 0.41, "regularMarketPrice": 0.2476, "regularMarketTime": at(16, 0, day=28).timestamp()}
        live = scanner.live_quote(candles(now, 5.81), meta, now)
        self.assertGreater(live["change"], 2000)
        r = {"name": "JEM", "premarket_close": 6.17, "premarket_change": 24.596}
        self.assertAlmostEqual(scanner.split_adjusted(r, live)["change"], 17.3, 1)

    def test_split_check_leaves_ordinary_stocks_alone(self):
        live = {"price": 12.0, "change": 20.0, "open": None}
        # the delayed price differs, the previous close does not
        self.assertIs(scanner.split_adjusted({"premarket_close": 15.0, "premarket_change": 50.0}, live), live)
        self.assertIs(scanner.split_adjusted({"premarket_close": None, "premarket_change": None}, live), live)
        self.assertIsNone(scanner.split_adjusted({"premarket_close": 15.0, "premarket_change": 50.0}, None))

    def test_candles_from_an_earlier_day_are_not_live(self):
        now = at(9, 47)
        self.assertIsNone(scanner.live_quote(candles(now - timedelta(days=3), 5), {"chartPreviousClose": 4}, now))

    def test_last_price_follows_the_session(self):
        data = {"data": [{"s": "X", "d": [16.0, 18.0, 12.2, 12.5]}]}
        with mock.patch.object(scanner, "post", return_value=data):
            self.assertEqual(scanner.quotes(["X"], "reg")["X"]["last"], 16.0)
            self.assertEqual(scanner.quotes(["X"], "pre")["X"]["last"], 12.2)


class TelegramSelection(unittest.TestCase):
    def scan(self, rows, now, alerts=(), no_live=False, **crit):
        """Runs one scan over the given rows; returns the messages sent and the saved alerts."""
        saved, sent = {}, []
        files = {"data/alerts.json": list(alerts)}
        by_name = {r["name"]: r for r in rows}

        def bars(ticker, _):
            r = by_name[ticker]
            return [], None if no_live else {"price": r["close"], "change": r["change"], "open": r["open"]}
        with mock.patch.multiple(scanner, screen=lambda *_: [dict(r) for r in rows], bars=bars,
                                 news=lambda *_: ([], None), quotes=lambda *_: {}, telegram=sent.append,
                                 load=lambda p, d: files.get(p, d), save=saved.__setitem__):
            scanner.run_once({"criteria": {**CRIT, **crit}}, now)
        return sent, saved["data/alerts.json"]

    def row(self, name, change, opening=10.5, vol=0.5, high=100):
        return {"name": name, "symbol": "NASDAQ:" + name, "close": 10 * (1 + change / 100), "change": change,
                "open": opening, "volRatio": vol, "price_52_week_high": high, "stage": "full" if change >= 20 else "early"}

    def test_only_strong_stocks_are_sent_and_all_are_saved(self):
        rows = [self.row("GOOD", 25), self.row("EARLY", 12), self.row("GAP", 45, opening=14.5), self.row("BUSY", 25, vol=3)]
        sent, alerts = self.scan(rows, at(10, 30))
        self.assertEqual(len(sent), 1)
        self.assertIn("GOOD", sent[0])
        self.assertEqual({a["symbol"]: a.get("sent") for a in alerts},
                         {"GOOD": "run", "EARLY": None, "GAP": None, "BUSY": None})

    def test_early_stock_is_sent_once_when_it_crosses(self):
        _, alerts = self.scan([self.row("X", 12)], at(10, 30))
        sent, alerts = self.scan([self.row("X", 22)], at(10, 35), alerts)
        self.assertEqual(len(sent), 1)
        self.assertEqual(self.scan([self.row("X", 24)], at(10, 40), alerts)[0], [])

    def test_premarket_and_late_morning(self):
        self.assertEqual(len(self.scan([self.row("A", 30), self.row("B", 70)], at(8, 0))[0]), 1)
        self.assertEqual(self.scan([self.row("A", 30)], at(11, 20))[0], [])

    def test_calm_rules(self):
        kind = lambda r, now: [a.get("sent") for a in self.scan([r], now)[1]]
        self.assertEqual(kind(self.row("PRE", 12, high=12), at(8, 0)), ["calm"])
        self.assertEqual(kind(self.row("PRE", 12, high=50), at(8, 0)), [None])
        self.assertEqual(kind(self.row("OPEN", 12), at(9, 50)), ["calm"])
        self.assertEqual(kind(self.row("LATE", 22, high=20), at(14, 0)), ["calm"])

    def test_each_kind_has_its_own_daily_limit(self):
        rows = [self.row(f"R{i}", 25) for i in range(5)] + [self.row(f"C{i}", 12) for i in range(5)]
        sent, alerts = self.scan(rows, at(10, 0), maxTelegram=4)
        self.assertEqual(len(alerts), 10)
        self.assertEqual(sorted(a["sent"] for a in alerts if a.get("sent")), ["calm", "calm", "run", "run"])
        sent, alerts = self.scan([self.row("NEW", 25)], at(10, 5), alerts, maxTelegram=4)
        self.assertEqual((sent, alerts[-1]["fits"], alerts[-1].get("sent")), ([], ["run"], None))

    def test_delayed_price_is_marked(self):
        sent, alerts = self.scan([self.row("LIVE", 25)], at(10, 0))
        self.assertNotIn("מחיר מעוכב", sent[0])
        self.assertFalse(alerts[0]["delayed"])
        sent, alerts = self.scan([self.row("OLD", 25)], at(10, 0), no_live=True)
        self.assertIn("מחיר מעוכב", sent[0].split("\n")[1])
        self.assertTrue(alerts[0]["delayed"])

    def test_notify_off(self):
        self.assertEqual(self.scan([self.row("A", 25)], at(10, 0), notify=False)[0], [])


class SessionByDataTime(unittest.TestCase):
    def run_at(self, now):
        with mock.patch.object(scanner, "screen", return_value=[]) as scr, mock.patch.object(scanner, "save"), \
                mock.patch.object(scanner, "load", return_value=[]):
            scanner.run_once({"criteria": CRIT}, now)
        return [c.args[1] for c in scr.call_args_list]

    def test_first_minutes_use_the_session_the_data_describes(self):
        self.assertEqual(self.run_at(at(4, 5)), [])
        self.assertEqual(self.run_at(at(9, 30)), ["pre"])
        self.assertEqual(self.run_at(at(9, 45)), ["pre"])
        self.assertEqual(self.run_at(at(9, 50)), ["reg"])


class Calendar(unittest.TestCase):
    def test_holiday_and_half_day(self):
        self.assertIsNone(scanner.session(at(10, 0, 25)))
        self.assertEqual(scanner.session(at(12, 59, 24)), "reg")
        self.assertEqual(scanner.session(at(13, 0, 24)), "post")
        self.assertEqual(scanner.session(at(15, 59, 23)), "reg")

    def test_next_premarket(self):
        self.assertEqual(scanner.next_premarket(at(3, 0, 23)).day, 23)
        self.assertEqual(scanner.next_premarket(at(16, 0, 23)).day, 24)
        self.assertEqual(scanner.next_premarket(at(13, 0, 24)).day, 28)  # holiday and weekend

    def loop(self, now, hours):
        """Runs the loop on a fake clock; returns the scan times and whether it started the next loop."""
        clock, scans = [now.timestamp()], []
        cfg = {"criteria": CRIT, "schedule": {"every": 5, "pre": True, "reg": True, "post": False}}

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.fromtimestamp(clock[0], tz)
        with mock.patch.object(scanner, "datetime", Clock), \
                mock.patch.object(scanner.time, "time", lambda: clock[0]), \
                mock.patch.object(scanner.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s)), \
                mock.patch.multiple(scanner, load=lambda p, d: cfg if p == "config.json" else d, save=mock.DEFAULT,
                                    commit_pull=mock.DEFAULT, commit_push=mock.DEFAULT, fill_outcomes=mock.DEFAULT,
                                    relaunch=mock.DEFAULT, run_once=lambda c, n: scans.append(n)) as m:
            scanner.main()
        self.assertLessEqual((clock[0] - now.timestamp()) / 3600, hours)
        return scans, m["relaunch"].called, m["fill_outcomes"].call_count

    def test_loop_waits_overnight_and_starts_with_the_premarket(self):
        scans, again, _ = self.loop(at(22, 30, 22), 6)
        self.assertEqual([(s.hour, s.minute) for s in scans[:2]], [(4, 0), (4, 5)])
        self.assertTrue(again)
        scans, again, saved = self.loop(at(15, 50, 22), 6)
        self.assertEqual((len(scans), again, saved), (2, True, 1))

    def test_loop_ends_before_a_holiday_or_weekend(self):
        scans, again, saved = self.loop(at(12, 50, 24), 1)
        self.assertEqual((len(scans), again, saved), (2, False, 1))
        self.assertEqual(self.loop(at(10, 0, 25), 0.1)[:2], ([], False))
        self.assertEqual(self.loop(at(12, 0, 27), 6)[1], True)  # Sunday: waits for Monday


class Relaunch(unittest.TestCase):
    def test_tries_again_after_a_server_error(self):
        ok = mock.MagicMock()
        with mock.patch.dict(scanner.os.environ, {"GITHUB_REPOSITORY": "o/r", "GITHUB_TOKEN": "t"}), \
                mock.patch.object(scanner.time, "sleep"), \
                mock.patch.object(scanner.urllib.request, "urlopen", side_effect=[OSError("500"), ok]) as call:
            scanner.relaunch()
        self.assertEqual(call.call_count, 2)


class ResultsLog(unittest.TestCase):
    def hist(self, day=21):
        start = int(at(9, 30, day).timestamp()) // 300 * 300
        return [(start + i * 300, 10 + i * 0.1) for i in range(78)]  # 9:30 to 15:55

    def test_fills_price_at_alert_30_minutes_and_close(self):
        a = {"at": at(10, 0).isoformat()}
        out = scanner.outcome(a, self.hist(), at(17, 0))
        self.assertEqual(out["refPrice"], 10.6)
        self.assertEqual(out["p30"], 11.2)
        self.assertEqual(out["closePrice"], 17.7)

    def test_no_close_before_the_session_ends(self):
        out = scanner.outcome({"at": at(10, 0).isoformat()}, self.hist(), at(12, 0))
        self.assertNotIn("closePrice", out)

    def test_alert_near_the_close_has_no_p30(self):
        out = scanner.outcome({"at": at(15, 40).isoformat()}, self.hist(), at(17, 0))
        self.assertNotIn("p30", out)
        self.assertIn("closePrice", out)

    def test_ignores_candles_from_another_day(self):
        h = self.hist(21) + [(t + 86400, 99) for t, _ in self.hist(21)]
        out = scanner.outcome({"at": at(10, 0).isoformat()}, h, at(17, 0, 22))
        self.assertEqual(out["closePrice"], 17.7)


if __name__ == "__main__":
    unittest.main()
