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


class UnitTests(unittest.TestCase):
    def test_parse(self):
        u = ap.parse_unit("376 Franklin Ave - Apt 2C - $1161.02 - MI")
        self.assertEqual(u, {"address": "376 Franklin Ave", "unit": "2C", "rent": 1161.02, "note": "MI"})
        u = ap.parse_unit("1601 Dekalb Ave - 3 Bedroom - Apt 201 - $3031 - HI-VI")
        self.assertEqual((u["address"], u["unit"], u["note"]), ("1601 Dekalb Ave - 3 Bedroom", "201", "HI-VI"))
        self.assertEqual(ap.parse_unit("21 Meserole Street - Apt 3A - $2,645.81 -")["rent"], 2645.81)
        self.assertIsNone(ap.parse_unit("no rent here"))

    def test_reserved(self):
        me, mob = PROFILE, dict(PROFILE, mobility_disability=True)
        self.assertIsNone(ap.reserved("", me))
        self.assertEqual(ap.reserved("MI", me)[0], "no")
        self.assertIsNone(ap.reserved("MI", mob))
        self.assertEqual(ap.reserved("HI-VI", mob)[0], "no")
        self.assertEqual(ap.reserved("Senior Preferece 60+", me)[0], "no")
        self.assertEqual(ap.reserved("Municipal", me)[0], "unsure")


def fake_geo(*known):
    """known: (number, STREET, borough, neighborhood)"""
    def get(text):
        return [{"properties": {"housenumber": n, "street": s, "borough": b, "neighbourhood": nb, "postalcode": ""}}
                for n, s, b, nb in known if text.endswith(b)]
    return get


class PlaceTests(unittest.TestCase):
    def test_needs_the_whole_street_name(self):
        get = fake_geo(("102", "CENTRAL PARK SOUTH", "Manhattan", "Midtown West"),
                       ("102", "CENTRAL AVENUE", "Brooklyn", "Bushwick"))
        self.assertEqual(list(ap.find_places("102 Central Ave", get)), ["Brooklyn"])

    def test_two_boroughs_and_named_borough(self):
        get = fake_geo(("100", "BROADWAY", "Manhattan", "FiDi"), ("100", "BROADWAY", "Brooklyn", "Williamsburg"))
        self.assertEqual(len(ap.find_places("100 Broadway", get)), 2)
        self.assertEqual(list(ap.find_places("100 Broadway Brooklyn", get)), ["Brooklyn"])

    def test_streets_named_after_boroughs(self):
        get = fake_geo(("1024", "MANHATTAN AVENUE", "Brooklyn", "Greenpoint"), ("1613", "BROOKLYN AVENUE", "Brooklyn", "x"))
        self.assertEqual(list(ap.find_places("1024 Manhattan Ave", get)), ["Brooklyn"])
        self.assertEqual(list(ap.find_places("1613 Brooklyn Ave", get)), ["Brooklyn"])

    def test_spellings_ranges_and_names(self):
        self.assertTrue(ap.find_places("100 South 9th St", fake_geo(("100", "SOUTH 9 STREET", "Brooklyn", "x"))))
        self.assertTrue(ap.find_places("550-554 Trinity Avenue", fake_geo(("550", "TRINITY AVENUE", "Bronx", "x"))))
        self.assertEqual(ap.find_places("Williamsburg Apex", fake_geo()), {})


class BlockTests(unittest.TestCase):
    def test_blocked_neighborhoods(self):
        import watcher as w
        cfg = w.load_yaml("config.yaml")
        fw = w.FormWatch([], cfg, {}, w.Boujee(cfg, None, {}), None, None)

        def where(boro, nb, zp=""):
            fw.places[w.h("1 X St")] = {boro: {"nb": nb, "zip": zp}}
            return fw.locate({"address": "1 X St"})[0]
        for x in (("Manhattan", "Central Harlem"), ("Manhattan", "East Harlem"), ("Manhattan", "Upper West Side"),
                  ("Brooklyn", "East New York"), ("Brooklyn", "Coney Island"), ("Manhattan", "", "10027"),
                  ("Brooklyn", "Brownsville"), ("Brooklyn", "Canarsie"), ("Brooklyn", "Sheepshead Bay"),
                  ("Brooklyn", "Bay Ridge"), ("Manhattan", "Washington Heights"), ("Manhattan", "Inwood"),
                  ("Queens", "Astoria")):
            self.assertEqual(where(*x), "out", x)
        for x in (("Brooklyn", "Williamsburg"), ("Brooklyn", "Bushwick"), ("Brooklyn", "Bedford-Stuyvesant"),
                  ("Manhattan", "Upper East Side"), ("Manhattan", "Morningside Heights", "10027"), ("Brooklyn", "Gravesend")):
            self.assertEqual(where(*x), "in", x)


class DecisionTests(unittest.TestCase):
    """What happens to one unit, with the real rules and a pretend form."""
    def decide(self, text, places, listing=None, **me):
        import watcher as w
        cfg, sent = w.load_yaml("config.yaml"), []
        tg = type("T", (), {"send": lambda self, m, loud=True: sent.append(m)})()
        fw = w.FormWatch([], cfg, {}, w.Boujee(cfg, None, {}), None, tg)
        fw.profile, fw.problems, fw.listing_for = dict(PROFILE, **me), [], lambda t: listing
        fw.places[w.h(ap.parse_unit(text)["address"])] = places
        fw.form, fw.close, save = FakeForm(), lambda: None, w.save_state
        w.save_state = lambda s: None
        try:
            fw.consider("rec1", text)
            applied = False
        except w.FormUsed:
            applied = True
        finally:
            w.save_state = save
        return applied, "\n".join(sent)

    BK = {"Brooklyn": {"nb": "Bushwick", "zip": "11237"}}

    def test_clear_match(self):
        applied, msg = self.decide("1 X St - Apt 2 - $900 -", self.BK)
        self.assertTrue(applied)
        self.assertIn("Bushwick, Brooklyn", msg)
        self.assertNotIn("Double-check", msg)

    def test_in_doubt_applies(self):
        two = {"Manhattan": {"nb": "Chelsea", "zip": ""}, "Queens": {"nb": "Astoria", "zip": ""}}
        for text, places in (("1 X St - Apt 2 - $900 -", {}), ("1 X St - Apt 2 - $900 -", two),
                             ("1 X St - Apt 2 - $900 - ZZ", self.BK)):
            applied, msg = self.decide(text, places)
            self.assertTrue(applied, text)
            self.assertIn("Double-check", msg)

    def test_clear_no(self):
        blocked = {"Brooklyn": {"nb": "Canarsie", "zip": "11236"}}
        self.assertEqual(self.decide("1 X St - Apt 2 - $900 -", blocked), (False, ""))
        self.assertEqual(self.decide("1 X St - Apt 2 - $1200 -", self.BK), (False, ""))
        self.assertFalse(self.decide("1 X St - Apt 2 - $900 - MI", self.BK)[0])
        self.assertFalse(self.decide("1 X St - Apt 2 - $900 - Senior 62+", self.BK)[0])
        rich = {"text": "", "offer": {"rents": [900], "limits": {1: [90000, 99000]}}}
        self.assertFalse(self.decide("1 X St - Apt 2 - $900 -", self.BK, rich)[0])


class SameAddressTests(unittest.TestCase):
    def test_address_in_several_boroughs(self):
        import watcher as w
        cfg = w.load_yaml("config.yaml")
        fw = w.FormWatch([], cfg, {}, w.Boujee(cfg, None, {}), None, None)
        fidi, dumbo = {"nb": "Financial District", "zip": "10004"}, {"nb": "DUMBO", "zip": "11201"}
        si, lic = {"nb": "Stapleton", "zip": "10304"}, {"nb": "Long Island City", "zip": "11106"}
        key, unit = w.h("25 Water Street"), {"address": "25 Water Street"}
        fw.places[key] = {"Manhattan": fidi, "Brooklyn": dumbo, "Staten Island": si}
        self.assertEqual(fw.locate(unit)[0], "in")
        fw.places[key] = {"Staten Island": si}
        self.assertEqual(fw.locate(unit)[0], "out")
        fw.places[key] = {"Manhattan": fidi, "Queens": lic}
        self.assertEqual(fw.locate(unit)[0], "unknown")
        self.assertEqual(fw.locate(unit, "A home in Queens"), ("out", "Long Island City, Queens"))
        self.assertEqual(fw.locate(unit, "Live in Manhattan"), ("in", "Financial District, Manhattan"))


class FakeForm:
    gone, ok, boom, submits = False, True, False, 0

    def find(self, text):
        if self.gone:
            raise ap.ApplyError("gone")
        return text

    def choose(self, o): pass
    def fill(self, p): pass

    def submit(self):
        type(self).submits += 1
        if self.boom:
            raise RuntimeError("secret value")
        return self.ok


class AttemptTests(unittest.TestCase):
    REC = {"key": "rec1", "text": "1 A St - Apt 1 - $900 -"}

    def run_it(self, mem, **kw):
        cls = type("F", (FakeForm,), dict(kw, submits=0))
        saved = []
        res = ap.attempt(self.REC, PROFILE, mem, cls(), lambda: saved.append(mem[ap.tag("rec1")]["s"]))
        return res, cls.submits, saved

    def test_marked_before_submit(self):
        mem = {}
        (status, _), n, saved = self.run_it(mem)
        self.assertEqual((status, n, saved, mem[ap.tag("rec1")]["s"]), ("done", 1, ["unsure"], "done"))

    def test_unconfirmed_is_never_retried(self):
        for kw in ({"ok": False}, {"boom": True}):
            mem = {}
            res, _, _ = self.run_it(mem, **kw)
            self.assertEqual((res[0], mem[ap.tag("rec1")]["s"]), ("unsure", "unsure"))
            self.assertNotIn("secret", res[1])

    def test_failure_retries_then_gives_up(self):
        mem = {}
        out = [self.run_it(mem, gone=True)[0][0] for _ in range(ap.MAX_TRIES)]
        self.assertEqual(out, ["retry"] * (ap.MAX_TRIES - 1) + ["gave_up"])


if __name__ == "__main__":
    unittest.main()
