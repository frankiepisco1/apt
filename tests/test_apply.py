"""Run: python -m unittest discover tests   (no network needed)"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bs4 import BeautifulSoup  # noqa: E402

import apply as ap  # noqa: E402

PROFILE = dict(ap.SAMPLE)
TABLE = """<p>parking for $300 monthly</p>
<a href="https://airtable.com/appX/pagY/form">Click here to apply</a><table>
<tr><th>Unit Size</th><th>Rent</th><th>AMI</th><th>Household Size</th><th>Minimum – Maximum Income</th></tr>
<tr><td>1 Bedroom</td><td>$932.50</td><td>40%</td><td>1 person</td><td>$33,000 – $47,520</td></tr>
<tr><td>2 people</td><td>$33,000 – $54,280</td></tr></table>"""


def offer(html=TABLE):
    return ap.parse_offer(BeautifulSoup(html, "html.parser"))


class OfferTests(unittest.TestCase):
    def test_reads_table_not_parking_fee(self):
        self.assertEqual(offer(), {"rents": [932.5], "limits": {1: [33000, 47520], 2: [33000, 54280]}})

    def test_no_table_means_no_rent(self):
        self.assertEqual(offer("<p>Rent $900</p>")["rents"], [])
        self.assertEqual(ap.eligible(offer("<p>Rent $900</p>"), PROFILE, 1200), "rent")

    def test_shifted_header(self):
        o = offer("<table><tr><td>Unit Size</td><td>130% AMI</td><td>Monthly Rent 1</td><td></td><td>Household</td>"
                  "<td>Income</td></tr><tr><td>2 Bedroom</td><td>$4349</td><td>→</td><td>2 people</td>"
                  "<td>$162,446 – $168,480</td></tr></table>")
        self.assertEqual(o, {"rents": [4349], "limits": {2: [162446, 168480]}})

    def test_form_link(self):
        self.assertTrue(ap.form_link(BeautifulSoup(TABLE, "html.parser")).startswith("https://airtable.com/"))

    def test_eligibility(self):
        ok = lambda **k: ap.eligible(offer(), dict(PROFILE, **k), 1200)
        self.assertIsNone(ok())
        self.assertIn("over", ok(income=60000))
        self.assertIn("under", ok(income=20000))
        self.assertIsNone(ok(income=20000, rental_subsidy=True))
        self.assertIn("household", ok(household_size=5))
        self.assertEqual(ap.eligible(offer(), PROFILE, 932.5), "rent")


class PickTests(unittest.TestCase):
    OPTS = ["21 Meserole Street - Apt 3B - $932.50 -", "21 Meserole Street - Apt 3A - $2645.81 -",
            "121 Meserole Street - Apt 3A - $932.50 -", "21 Meserole Street - Apt 3A - $932.50 -"]

    def pick(self, title, rents=(932.5,), limit=1200):
        return ap.pick_option(title, rents, self.OPTS, limit)

    def test_exact_building_unit_and_rent(self):
        self.assertEqual(self.pick("21 Meserole Street Apartment – Unit 3A"), self.OPTS[3])
        self.assertIsNone(self.pick("21 Meserole Street Apartment – Unit 9A"))
        self.assertIsNone(self.pick("21 Meserole Street Apartment – Unit 3A", rents=(950,)))

    def test_never_over_the_limit(self):
        self.assertIsNone(self.pick("21 Meserole Street Apartment – Unit 3A", rents=(2645.81,)))


class ProfileTests(unittest.TestCase):
    GOOD = ("first_name: A\nlast_name: B\nphone: 212-555-0100\nemail: a@b.co\naddress: 1 X St\ncity: NY\n"
            "state: NY\nzip: 07302\nhousehold_size: 1\nincome: $40,000\nrental_subsidy: no\n"
            "mobility_disability: no\nhearing_or_visual_disability: no\n")

    def test_good(self):
        p, bad = ap.load_profile(self.GOOD)
        self.assertEqual((bad, p["income"], p["state"]), ([], 40000, "New York"))

    def test_off_and_broken(self):
        self.assertEqual(ap.load_profile(""), (None, []))
        self.assertTrue(ap.load_profile("just text")[1])
        self.assertIn("voucher_type", ap.load_profile(self.GOOD.replace("subsidy: no", "subsidy: yes"))[1][0])
        self.assertIn("rental_subsidy must be yes or no",
                      ap.load_profile(self.GOOD.replace("rental_subsidy: no\n", ""))[1])


class FakeForm:
    unit, ok, boom, submits = "opt", True, False, 0

    def __init__(self, pw): pass
    def open(self, url): pass
    def find_unit(self, *a): return self.unit
    def choose(self, o): pass
    def fill(self, p): pass
    def close(self): pass

    def submit(self):
        type(self).submits += 1
        if self.boom:
            raise RuntimeError("secret value")
        return self.ok


class AttemptTests(unittest.TestCase):
    REC = {"key": "1", "title": "x", "apply_url": "https://airtable.com/a", "offer": {"rents": [900]}}

    def run_it(self, mem, dry=False, **kw):
        cls = type("F", (FakeForm,), dict(kw, submits=0))
        saved = []
        res = ap.attempt(self.REC, PROFILE, 1200, mem, None,
                         lambda: saved.append(mem[ap.tag("1")]["s"]), dry, cls)
        return res, cls.submits, saved

    def test_marked_before_submit(self):
        mem = {}
        (status, _), n, saved = self.run_it(mem)
        self.assertEqual((status, n, saved, mem[ap.tag("1")]["s"]), ("done", 1, ["unsure"], "done"))

    def test_unconfirmed_is_never_retried(self):
        for kw in ({"ok": False}, {"boom": True}):
            mem = {}
            res, _, _ = self.run_it(mem, **kw)
            self.assertEqual((res[0], mem[ap.tag("1")]["s"]), ("unsure", "unsure"))
            self.assertNotIn("secret", res[1])

    def test_missing_unit_retries_then_gives_up(self):
        mem = {}
        out = [self.run_it(mem, unit=None)[0][0] for _ in range(ap.MAX_TRIES)]
        self.assertEqual(out, ["retry"] * (ap.MAX_TRIES - 1) + ["gave_up"])

    def test_dry_run_never_submits(self):
        mem = {}
        res, n, _ = self.run_it(mem, dry=True)
        self.assertEqual((res[0], n, mem), ("dry_run", 0, {}))


if __name__ == "__main__":
    unittest.main()
