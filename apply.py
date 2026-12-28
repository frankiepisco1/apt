"""
Auto-apply: fills in and submits Reside New York's Airtable application form.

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

import yaml

REQUIRED = ["first_name", "last_name", "phone", "email", "address", "city", "state", "zip",
            "household_size", "income"]
YES_NO = ["rental_subsidy", "mobility_disability", "hearing_or_visual_disability"]
MAX_TRIES = 60             # a unit missing from the form is retried this many checks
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


def form_link(soup):
    for el in soup.find_all("a", href=True):
        if re.match(r"https://airtable\.com/app\w+/pag\w+/form", el["href"]):
            return el["href"]
    return ""


def eligible(offer, profile, max_rent):
    """None if this should be applied to, else the plain-English reason not to."""
    rents = [r for r in offer.get("rents", []) if r < max_rent]
    if not rents:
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


# ----------------------------------------------------------------- the form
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

    def options(self, query):
        """Search the unit picker; returns the entries shown."""
        p = self.page
        box = p.get_by_role("dialog").get_by_placeholder("Search")
        if not box.count():
            p.get_by_role("button", name=re.compile("^Add unit")).click()
            box.wait_for()
        box.fill(query)
        for _ in range(10):                   # up to 2s; done as soon as the results match the search
            p.wait_for_timeout(200)
            found = [t.strip() for t in p.get_by_role("dialog").get_by_role("option").all_inner_texts()]
            if found and all(query.lower() in t.lower() for t in found):
                break
        return found

    def find_unit(self, title, rents, max_rent):
        street = _street(title)
        for q in (street or ()):
            opt = pick_option(title, rents, self.options(q), max_rent)
            if opt:
                return opt
        return None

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
def attempt(rec, profile, max_rent, memory, playwright, save, dry_run=False, form_cls=ResideForm):
    """Try to apply once. memory is state['applied'].
    Returns (status, detail): done | unsure | retry | gave_up | dry_run.
    The listing is marked BEFORE Submit is pressed, so it can never be sent twice."""
    t = tag(rec["key"])
    entry = memory.setdefault(t, {"s": "pending", "n": 0})
    form = None
    clicked = False
    try:
        form = form_cls(playwright)
        url = rec["apply_url"].split("?")[0]
        warm = getattr(form, "ready", None) == url
        form.open(url)
        option = form.find_unit(rec["title"], rec["offer"]["rents"], max_rent)
        if not option and warm:               # opened before this unit was added? reload once
            form.open(url, fresh=True)
            option = form.find_unit(rec["title"], rec["offer"]["rents"], max_rent)
        if not option:
            raise ApplyError("the unit isn't in the form's list yet")
        form.choose(option)
        form.fill(profile)
        if dry_run:
            memory.pop(t)
            return "dry_run", option
        entry["s"] = "unsure"
        save()
        clicked = True
        ok = form.submit()
        entry["s"] = "done" if ok else "unsure"
        return entry["s"], option
    except Exception as e:
        if clicked:
            return "unsure", ""
        if dry_run:
            memory.pop(t, None)
            return "retry", reason(e)
        entry.update(s="pending", n=entry["n"] + 1)
        if entry["n"] >= MAX_TRIES:
            entry["s"] = "gave_up"
            return "gave_up", reason(e)
        return "retry", reason(e)
    finally:
        if form:
            try:
                form.close()
            except Exception:
                pass
