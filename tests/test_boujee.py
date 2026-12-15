"""Run: python -m unittest discover tests   (no network needed)"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import yaml  # noqa: E402
from datetime import datetime, timedelta  # noqa: E402
from zoneinfo import ZoneInfo  # noqa: E402

from watcher import Boujee, Matcher, Telegram, forget_gone  # noqa: E402

CFG = yaml.safe_load((ROOT / "config.yaml").read_text())
M = Matcher(CFG)


def bj():
    return Boujee(CFG, session=None, cache={})


def geo(borough, nb, zp, cd, year=1920, floors=5):
    return {"borough": borough, "nb": nb, "zip": str(zp), "cd": cd, "year": year, "floors": floors}


class ZoneTests(unittest.TestCase):
    def test_zones_from_building_data(self):
        b = bj()
        yes = [geo("Brooklyn", "Williamsburg", 11211, 301), geo("Brooklyn", "Greenpoint", 11222, 301),
               geo("Manhattan", "Chelsea", 10001, 105), geo("Manhattan", "Financial District", 10038, 101),
               geo("Manhattan", "Upper East Side", 10028, 108), geo("Manhattan", "Washington Heights", 10033, 112)]
        no = [geo("Manhattan", "Upper West Side", 10024, 107), geo("Manhattan", "Harlem", 10027, 110),
              geo("Manhattan", "East Harlem", 10029, 111), geo("Manhattan", "Hamilton Heights", 10031, 109),
              geo("Brooklyn", "Bushwick", 11237, 304), geo("Brooklyn", "Park Slope", 11215, 306)]
        for g in yes:
            self.assertTrue(b.zone("", g)[0], g)
        for g in no:
            self.assertFalse(b.zone("", g)[0], g)

    def test_city_data_borough_wins(self):
        b = bj()
        q = {"borough": "Queens", "nb": "Long Island City", "zip": "11101", "cd": 402, "year": 2023, "floors": 27}
        self.assertFalse(b.zone("25-01 Queens Plaza North, waterfront", q)[0])
        bx = {"borough": "Bronx", "nb": "Hunts Point", "zip": "10474", "cd": 202}
        self.assertFalse(b.zone("700 Manida Street. MHANY manages homes in Manhattan", bx,
                                "700 Manida Street")[0])
        # lookup disagrees with the borough in the address itself -> trust the address
        self.assertTrue(b.zone("55 Wythe Ave, Williamsburg, Brooklyn", q,
                               "55 Wythe Ave, Williamsburg, Brooklyn")[0])

    def test_zones_from_text_only(self):
        b = bj()
        self.assertTrue(b.zone("Loft in Greenpoint", None)[0])
        self.assertTrue(b.zone("55 Wythe Ave, Brooklyn, NY 11249", None)[0])
        self.assertFalse(b.zone("885 Rogers Ave, Brooklyn, NY 11226", None)[0])
        self.assertTrue(b.zone("100 West 31st Street, New York, NY 10001", None)[0])
        self.assertFalse(b.zone("212 W. 124th Street, Harlem, NY 10027", None)[0])
        self.assertFalse(b.zone("Studio on the Upper West Side, Manhattan", None)[0])


class SignalTests(unittest.TestCase):
    def test_building_facts(self):
        b = bj()
        self.assertIn("built 2014", b.signals("", geo("Manhattan", "Chelsea", 10001, 105, 2014, 41)))
        self.assertIn("41 floors", b.signals("", geo("Manhattan", "Chelsea", 10001, 105, 2014, 41)))
        self.assertEqual(b.signals("plain walk-up", geo("Manhattan", "Chelsea", 10001, 105, 1910, 5)), [])

    def test_text_signals(self):
        b = bj()
        self.assertTrue(b.signals("24-hour doorman, roof deck and gym", None))
        self.assertTrue(b.signals("Managed by The Durst Organization", None))
        self.assertTrue(b.signals("in-unit washer and dryer", None))
        self.assertEqual(b.signals("Laundry room in basement, no pets", None), [])
        self.assertEqual(b.signals("Related services for seniors", None), [])   # 'related' alone isn't the developer

    def test_check_needs_zone_and_signal(self):
        b = bj()
        b.cache = {}
        b.max_lookups = 0          # no network: text only
        self.assertTrue(b.check({}, "Studio · doorman · 55 Wythe Ave, Brooklyn, NY 11249")[0])
        self.assertFalse(b.check({}, "Studio · doorman · 885 Rogers Ave, Brooklyn, NY 11226")[0])   # wrong zone
        self.assertFalse(b.check({}, "Studio · walk-up · 55 Wythe Ave, Brooklyn, NY 11249")[0])     # no signal
        self.assertTrue(b.check({}, "505 W 37th St, New York, NY 10018",
                                {"developer": "TF Cornerstone"})[0])                          # site is a developer


class AreaTests(unittest.TestCase):
    def test_classify(self):
        self.assertEqual(M.classify("100 Main St, Brooklyn, NY 11201"), "area")
        self.assertEqual(M.classify("917 Westchester Ave, Bronx, NY 10459"), "other_borough")
        self.assertIsNone(M.classify("Our vision and mission"))


class RentTests(unittest.TestCase):
    def test_rent_limit(self):
        b = bj()
        b.max_lookups = 0
        base = "doorman · 55 Wythe Ave, Brooklyn, NY 11249"
        self.assertTrue(b.check({"rent": "$1,450"}, base)[0])
        self.assertTrue(b.check({"rent": "$1,077 - $1,782"}, base)[0])
        self.assertTrue(b.check({"rent": "$1,950–$2,600"}, base)[0])      # cheapest unit is under
        self.assertFalse(b.check({"rent": "$2,000"}, base)[0])
        self.assertFalse(b.check({"rent": "$3,113"}, base)[0])
        ok, why, _ = b.check({}, base)
        self.assertTrue(ok)
        self.assertIn("rent not listed", why)


class RelistTests(unittest.TestCase):
    T0 = datetime(2026, 12, 14, 9, 0, tzinfo=ZoneInfo("America/New_York"))

    def run_checks(self, mem, present, hours_list, is_feed=True):
        for hrs in hours_list:
            forget_gone(mem, present, len(mem["seen"]), is_feed, self.T0 + timedelta(hours=hrs))

    def test_gone_under_7_days_is_still_remembered(self):
        mem = {"seen": ["eos", "a", "b"]}
        self.run_checks(mem, {"a", "b"}, [0, 0.25, 24, 24 * 6.9])
        self.assertIn("eos", mem["seen"])          # back within a week -> no alert

    def test_gone_7_days_is_forgotten(self):
        mem = {"seen": ["eos", "a", "b"]}
        self.run_checks(mem, {"a", "b"}, [0, 24, 24 * 7])
        self.assertNotIn("eos", mem["seen"])
        self.assertIn("eos", mem["past"])          # comes back -> "Back on the market"

    def test_back_resets_the_clock(self):
        mem = {"seen": ["eos", "a", "b"]}
        self.run_checks(mem, {"a", "b"}, [0, 24 * 5])
        self.run_checks(mem, {"eos", "a", "b"}, [24 * 6])
        self.run_checks(mem, {"a", "b"}, [24 * 8, 24 * 12])   # gone again, only 6 days this time
        self.assertIn("eos", mem["seen"])

    def test_html_pages_same_rule(self):
        mem = {"seen": ["x", "a", "b"]}
        self.run_checks(mem, {"a", "b"}, [0, 24 * 7], is_feed=False)
        self.assertNotIn("x", mem["seen"])

    def test_bad_read_forgets_nothing(self):
        mem = {"seen": [str(i) for i in range(10)]}
        for hrs in (0, 24 * 8):
            forget_gone(mem, {"1", "2"}, 10, True, self.T0 + timedelta(hours=hrs))
        self.assertEqual(len(mem["seen"]), 10)


class TelegramChunkTests(unittest.TestCase):
    def test_chunks_keep_lines_whole(self):
        text = "\n".join(f'• <a href="https://x.com/{i}">Site {i}</a>: thin page' for i in range(400))
        parts = Telegram.chunks(text)
        self.assertGreater(len(parts), 1)
        for p in parts:
            self.assertLessEqual(len(p), Telegram.LIMIT)
            self.assertEqual(p.count("<a "), p.count("</a>"))
        self.assertEqual("\n".join(parts), text)


class RoomShareTests(unittest.TestCase):
    def test_rooms_are_skipped(self):
        for t in ["Private Room For Rent in Canarsie | Brooklyn, NY 11236",
                  "5 Star Private Room Near Gateway Center Mall | Brooklyn",
                  "SRO unit, Manhattan", "Co-living suite in Williamsburg"]:
            self.assertEqual(M.classify(t), "skip", t)

    def test_apartments_are_not(self):
        for t in ["1 bedroom available | Brooklyn, NY 11211", "Laundry room available, Chelsea",
                  "2BR with private roof deck, Manhattan", "Studio | 10001 | bedroom for rent"]:
            self.assertEqual(M.classify(t), "area", t)


if __name__ == "__main__":
    unittest.main()
