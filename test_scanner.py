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

    def test_candles_from_an_earlier_day_are_not_live(self):
        now = at(9, 47)
        self.assertIsNone(scanner.live_quote(candles(now - timedelta(days=3), 5), {"chartPreviousClose": 4}, now))

    def test_last_price_follows_the_session(self):
        data = {"data": [{"s": "X", "d": [16.0, 18.0, 12.2, 12.5]}]}
        with mock.patch.object(scanner, "post", return_value=data):
            self.assertEqual(scanner.quotes(["X"], "reg")["X"]["last"], 16.0)
            self.assertEqual(scanner.quotes(["X"], "pre")["X"]["last"], 12.2)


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


if __name__ == "__main__":
    unittest.main()
