"""
Auto-apply: watches Reside New York's Airtable application form, and fills it in
and submits it. The form lists every open unit ("21 Meserole Street - Apt 3A - $2645.81 -"),
often including ones the website doesn't show.

The applicant's details come ONLY from the APPLICANT_PROFILE secret (YAML).
This repo and its run logs are public, so nothing in here may print a profile
value, a form value or a raw browser error (those can quote what was typed).
Without the secret, auto-apply is simply off.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
from concurrent.futures import ThreadPoolExecutor

import yaml

REQUIRED = ["first_name", "last_name", "phone", "email", "address", "city", "state", "zip",
            "household_size", "income"]
YES_NO = ["rental_subsidy", "mobility_disability", "hearing_or_visual_disability"]
MAX_TRIES = 15             # failed tries per unit before giving up
SAMPLE = {"first_name": "Sample", "last_name": "Preview", "phone": "2125550100",
          "email": "sample@example.com", "address": "1 Example Street", "apt": "1A",
          "city": "New York", "state": "New York", "zip": "10001", "household_size": 1,
          "income": 40000, "rental_subsidy": False, "mobility_disability": False,
          "hearing_or_visual_disability": False}


class ApplyError(Exception):
    """A failure with a short plain-English reason (never contains profile values)."""


# ----------------------------------------------------------------- profile
def load_profile(raw=None):
    """(profile, problems). profile is None when the secret isn't set."""
    raw = os.environ.get("APPLICANT_PROFILE", "") if raw is None else raw
    if not raw.strip():
        return None, []
    try:
        p = yaml.safe_load(raw)
    except yaml.YAMLError:
        p = None
    if not isinstance(p, dict):
        return {}, ["the APPLICANT_PROFILE secret isn't in the expected 'name: value' format"]
    bad = [f"{k} is missing" for k in REQUIRED if p.get(k) in (None, "")]
    for k in ("household_size", "income"):
        if p.get(k) in (None, ""):
            continue
        try:
            p[k] = int(float(re.sub(r"[$,\s]", "", str(p[k]))))
            if p[k] < (1 if k == "household_size" else 0):
                bad.append(f"{k} isn't valid")
        except ValueError:
            bad.append(f"{k} must be a number")
    if p.get("zip") not in (None, ""):
        p["zip"] = str(p["zip"]).strip().zfill(5)
        if not re.fullmatch(r"\d{5}", p["zip"]):
            bad.append("zip must be 5 digits")
    if str(p.get("state", "")).strip().upper() == "NY":
        p["state"] = "New York"
    for k in YES_NO:
        if not isinstance(p.get(k), bool):
            bad.append(f"{k} must be yes or no")
    if p.get("rental_subsidy") is True and not p.get("voucher_type"):
        bad.append("voucher_type is missing (needed because rental_subsidy is yes)")
    return p, bad


def tag(key):
    """Private ID for a listing, so the public state file doesn't show what was applied to."""
    secret = os.environ.get("TELEGRAM_BOT_TOKEN", "") or "local"
    return hmac.new(secret.encode(), str(key).encode(), hashlib.sha256).hexdigest()[:16]


# ----------------------------------------------------------------- reading the listing
def _amounts(s):
    return [float(x.replace(",", "")) for x in re.findall(r"\$\s*(\d[\d,]*(?:\.\d+)?)", str(s))]


def parse_offer(soup):
    """Rents and income limits from a listing's 'Rent & Income' table."""
    rents, limits = [], {}
    for table in soup.find_all("table"):
        rows = [[" ".join(c.get_text(" ").split()) for c in tr.find_all(["td", "th"])]
                for tr in table.find_all("tr")]
        head = next((r for r in rows if any(re.fullmatch(r"(monthly )?rent.*", c, re.I) for c in r)), None)
        if not head:
            continue
        col = next(i for i, c in enumerate(head) if re.fullmatch(r"(monthly )?rent.*", c, re.I))
        for r in rows[rows.index(head) + 1:]:
            if len(r) >= len(head) - 1:       # shorter rows only add another household size
                # the rent column, or (when the header is shifted) the first lone amount
                cells = [c for c in [r[col] if col < len(r) else "", *r] if len(_amounts(c)) == 1]
                rents += _amounts(cells[0]) if cells else []
            # "1 person | $96,679 – $154,440" (one household size per row)
            people = [i for i, c in enumerate(r) if re.fullmatch(r"\d+[\s-]*(person|people)s?", c, re.I)]
            if len(people) == 1 and people[0] + 1 < len(r) and len(_amounts(r[people[0] + 1])) == 2:
                size = int(re.match(r"\d+", r[people[0]]).group(0))
                lo, hi = _amounts(r[people[0] + 1])
                old = limits.get(size)
                limits[size] = [min(lo, old[0]), max(hi, old[1])] if old else [lo, hi]
    return {"rents": rents, "limits": limits}


def eligible(offer, profile, max_rent):
    """None if this should be applied to, else the plain-English reason not to."""
    if not any(r < max_rent for r in offer.get("rents", [])):
        return "rent"
    limits = offer.get("limits") or {}
    if limits:
        size = profile["household_size"]
        if size not in limits:
            return f"it isn't offered to a household of {size}"
        lo, hi = limits[size]
        if profile["income"] > hi:
            return f"your income is over its limit (${hi:,.0f})"
        if profile["income"] < lo and not profile["rental_subsidy"]:
            return f"your income is under its minimum (${lo:,.0f})"
    return None


# ----------------------------------------------------------------- matching the unit on the form
STREET = re.compile(r"\b(\d+(?:-\d+)?)\s+(?:(?:east|west|north|south|[ensw])\b\.?\s+)?([a-z0-9]+)", re.I)
UNIT = re.compile(r"\b(?:units?|apt\.?|#)\s*[:–-]?\s*([a-z]{0,2}\d+[a-z]?\d*|ph\w*)\b", re.I)


def _street(text):
    m = STREET.search(text)
    if not m:
        return None
    return m.group(1), re.sub(r"(?<=\d)(st|nd|rd|th)$", "", m.group(2).lower())


def _unit(text):
    m = UNIT.search(text)
    return m.group(1).lower() if m else ""


def pick_option(title, rents, options, max_rent):
    """The form's entry for this listing: same building, same unit, same rent, under the limit."""
    want, unit = _street(title), _unit(title)
    for opt in options:
        amounts = _amounts(opt)
        if not want or _street(opt) != want or len(amounts) != 1 or amounts[0] >= max_rent:
            continue
        if not any(abs(amounts[0] - r) <= 1 for r in rents):
            continue
        if unit and _unit(opt) != unit:
            continue
        return opt
    return None


def parse_unit(text):
    """'376 Franklin Ave - Apt 2C - $1161.02 - MI' -> its parts, or None if there's no single rent."""
    m = re.fullmatch(r"(.+?)(?:\s+-\s+Apt\b[\s:.]*(.*?))?\s+-\s+\$\s*(\d[\d,]*(?:\.\d+)?)\s*(?:-\s*(.*))?",
                     " ".join(text.split()))
    if not m:
        return None
    return {"address": m.group(1), "unit": m.group(2) or "", "rent": float(m.group(3).replace(",", "")),
            "note": (m.group(4) or "").strip(" -")}


def reserved(note, profile):
    """Reads a unit's tag (MI, HI-VI, Senior 60+). None = open to you, else ('no' | 'unsure', why)."""
    left = note
    for words, key, who in ((r"\bMI\b|mobility[\w -]*", "mobility_disability", "someone with a mobility disability"),
                            (r"\b(?:HI|VI|HV)\b|hearing[\w -]*|visual[\w -]*|vision[\w -]*",
                             "hearing_or_visual_disability", "someone with a hearing or vision disability")):
        if re.search(words, left, re.I):
            if not profile[key]:
                return "no", f"it's marked “{note}”, which looks reserved for {who}"
            left = re.sub(words, "", left, flags=re.I)
    if re.search(r"senior|\b(55|60|62|65)\s*\+", left, re.I):
        return "no", f"it's marked “{note}”, which looks reserved for seniors"
    if re.search(r"[a-z0-9]", left, re.I):
        return "unsure", f"it's marked “{note}”, and I don't know what that means"
    return None


# ----------------------------------------------------------------- where a unit is
WORDS = {"st": "street", "ave": "avenue", "av": "avenue", "blvd": "boulevard", "pl": "place", "rd": "road",
         "pkwy": "parkway", "dr": "drive", "ct": "court", "ter": "terrace", "sq": "square", "ln": "lane",
         "e": "east", "w": "west", "n": "north", "s": "south"}
BOROUGHS = ["Manhattan", "Brooklyn", "Queens", "Bronx", "Staten Island"]

# A borough's name, but not a street named after one (Manhattan Ave is in Greenpoint)
NAMED = re.compile(r"\b(manhattan|brooklyn|queens|bronx|staten island)\b"
                   r"(?!\s+(?:ave|avenue|st|street|blvd|boulevard|plaza|pl|place|rd|road|pkwy|parkway|ter|terrace)\b)", re.I)


def split_address(text):
    """'1601 Dekalb Ave - 3 Bedroom' -> ('1601', 'dekalb avenue')"""
    text = NAMED.sub(",", re.sub(r"^.*\baka\b", "", text, flags=re.I))
    m = re.search(r"\b(\d+(?:-\d+)?)\s+([^,]*)", re.split(r"\s+[-–|]\s+", text)[0])
    if not m:
        return None
    words = [re.sub(r"^(\d+)(st|nd|rd|th)$", r"\1", x) for x in re.findall(r"[a-z0-9]+", m.group(2).lower())]
    out = []
    for i, x in enumerate(words):
        if x in ("apartment", "apartments", "ny"):
            break
        out.append(WORDS.get(x, x))
    return (m.group(1), " ".join(out)) if out else None


def find_places(address, get):
    """{borough: {nb, zip}} for every borough that really has this address. get(text) -> GeoSearch features."""
    want = split_address(address)
    if not want:
        return {}
    named = [x.title() for x in NAMED.findall(address)][:1]
    numbers = [want[0]] + ([want[0].split("-")[0]] if "-" in want[0] else [])    # '550-554' -> try 550
    for number in numbers:
        def one(boro):
            for f in get(f"{number} {want[1]}, {boro}"):
                p = f["properties"]
                if p.get("borough") == boro and \
                        split_address(f"{p.get('housenumber', '')} {p.get('street', '')}") == (number, want[1]):
                    return {"nb": p.get("neighbourhood", ""), "zip": p.get("postalcode", "")}
        with ThreadPoolExecutor(5) as pool:
            boros = named or BOROUGHS
            hits = {b: x for b, x in zip(boros, pool.map(one, boros)) if x}
        if hits:
            return hits
    return {}


# ----------------------------------------------------------------- the form
FORM_URL = "https://airtable.com/appsseXTOVx59HC0W/pagcVengefPFQvMZC/form"


class ResideForm:
    def __init__(self, playwright):
        # channel="chromium" = the full browser; the form stays blank in the cut-down headless one
        self.browser = playwright.chromium.launch(channel="chromium")
        self.page = self.browser.new_page(viewport={"width": 1100, "height": 1600}, locale="en-US")
        self.page.set_default_timeout(15000)
        self.ready = None                     # url already loaded and untouched

    def close(self):
        self.browser.close()

    def open(self, url, fresh=False):
        if self.ready == url and not fresh:
            return
        p = self.page
        p.goto(url, wait_until="commit", timeout=45000)
        self.submit_button().wait_for(timeout=45000)
        try:
            p.get_by_role("button", name=re.compile("^Reject All")).click(timeout=2000)
        except Exception:
            pass                              # no cookie banner
        self.ready = url

    def submit_button(self):
        return self.page.get_by_role("button", name="Submit", exact=True)

    def search(self):
        p = self.page
        box = p.get_by_role("dialog").get_by_placeholder("Search")
        if not box.count():
            p.get_by_role("button", name=re.compile("^Add unit")).click()
            box.wait_for()
        return box

    def units(self):
        """Every unit on the form right now: [(permanent id, text)]. Each call asks Airtable again."""
        box = self.search()
        self.query = "" if getattr(self, "query", "") else "$"     # both list everything; changing it reloads
        with self.page.expect_response(lambda r: "listRowsMatchingNameAndFilters" in r.url) as got:
            box.fill(self.query)
        data = got.value.json()["data"]
        if data.get("hasMoreResults"):
            print("[form] warning: more units than one search returns")
        return [(row["id"], " ".join(str(next(iter(row["cellValuesByColumnId"].values()), "")).split()))
                for row in data["rowResults"]]

    def find(self, text):
        """Bring one unit up in the picker, ready to click."""
        plain = lambda t: " ".join(t.split())
        self.search().fill(text.split(" - $")[0])
        for _ in range(25):
            self.page.wait_for_timeout(120)
            for shown in self.page.get_by_role("dialog").get_by_role("option").all_inner_texts():
                if plain(shown) == text:
                    return shown.strip()
        raise ApplyError("the unit was taken off the form")

    def choose(self, option):
        p = self.page
        p.get_by_role("dialog").get_by_role("option").filter(has_text=option).first.click()
        p.wait_for_timeout(800)
        if p.get_by_role("dialog").count():
            p.keyboard.press("Escape")
        if option not in p.inner_text("body"):
            raise ApplyError("the unit didn't stay selected on the form")

    def fill(self, prof):
        p = self.page
        fields = {"First Name": prof["first_name"], "Last Name": prof["last_name"],
                  "Phone": prof["phone"], "Email": prof["email"], "Address": prof["address"],
                  "Apt #": prof.get("apt"), "City": prof["city"], "Zip Code": prof["zip"],
                  "Household Size": prof["household_size"], "Income": prof["income"]}
        plain = lambda s: re.sub(r"[^a-z0-9@]", "", re.sub(r"\.00$", "", str(s).lower()))
        for label, value in fields.items():
            if value in (None, ""):
                continue
            box = p.get_by_label(label, exact=True)
            box.fill(str(value))
            box.blur()
            if plain(box.input_value()) != plain(value):
                raise ApplyError(f"the form didn't accept the {label} field")
        self.pick("State", prof["state"])
        for label, key in (("Rental Subsidy", "rental_subsidy"),
                           ("Mobility Disability", "mobility_disability"),
                           ("Hearing or Visual Disability", "hearing_or_visual_disability")):
            if prof[key]:
                box = p.get_by_role("checkbox", name=label)
                box.click()
                if box.get_attribute("aria-checked") != "true":
                    raise ApplyError(f"the form didn't accept the {label} box")
        if prof["rental_subsidy"]:
            self.pick("Voucher Type", prof["voucher_type"])
        # Ticking a box can reveal more questions: never submit with a required one empty
        p.wait_for_timeout(800)
        for el in p.locator("[aria-required=true]").all():
            if el.is_visible() and not el.evaluate("e => (e.value || e.innerText || '').trim()"):
                raise ApplyError("the form has a required question the bot doesn't know")

    def pick(self, label, value):
        value = str(value).strip()
        box = self.page.get_by_role("combobox", name=label)
        try:
            box.click()
            self.page.get_by_role("option", name=value, exact=True).click()
        except Exception:
            raise ApplyError(f"the form has no such choice for {label}") from None
        if value not in box.inner_text():
            raise ApplyError(f"the form didn't accept the {label} field")

    def submit(self):
        """True if the form was accepted, False if that couldn't be confirmed."""
        self.submit_button().click()
        try:
            self.submit_button().wait_for(state="detached", timeout=30000)
        except Exception:
            return False
        self.page.wait_for_timeout(1500)
        return not re.search(r"something went wrong|couldn.t be submitted|error", self.page.inner_text("body"), re.I)

    def screenshot(self):
        return self.page.screenshot(full_page=True)


def reason(e):
    if isinstance(e, ApplyError):
        return str(e)
    return "the form timed out" if "Timeout" in type(e).__name__ else "the form couldn't be filled in"


# ----------------------------------------------------------------- one listing
def attempt(rec, profile, memory, form, save):
    """Try to apply once with an open form. rec = {'key', 'text'}; memory is state['applied'].
    Returns (status, detail): done | unsure | retry | gave_up.
    The unit is marked BEFORE Submit is pressed, so it can never be sent twice."""
    t = tag(rec["key"])
    entry = memory.setdefault(t, {"s": "pending", "n": 0})
    clicked = False
    try:
        form.choose(form.find(rec["text"]))
        form.fill(profile)
        entry["s"] = "unsure"
        save()
        clicked = True
        ok = form.submit()
        entry["s"] = "done" if ok else "unsure"
        return entry["s"], ""
    except Exception as e:
        if clicked:
            return "unsure", ""
        entry.update(s="pending", n=entry["n"] + 1)
        if entry["n"] >= MAX_TRIES:
            entry["s"] = "gave_up"
            return "gave_up", reason(e)
        return "retry", reason(e)
