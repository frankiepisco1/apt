#!/usr/bin/env python3
"""
NYC affordable re-rental watcher.

Every run (GitHub Actions, every ~15 min):
  1. Reads each site in sites.yaml. Where a site has a data feed (JSON API,
     WordPress /wp-json/, inline data), it reads the feed with plain requests.
     Otherwise (or if the feed breaks) it reads the page HTML, and only uses a
     headless browser as a last resort.
  2. Compares with what it has seen before (state/state.json). Memory is kept
     per reading method, so when a site's method changes it re-baselines
     silently instead of reporting old listings as new.
  3. New listing in your boujee zones (Williamsburg/Greenpoint, Manhattan minus
     UWS/Harlem) with ANY boujee signal (new or tall building per NYC PLUTO,
     luxury developer, amenities, your building list) -> loud Telegram alert.
     Any other new Brooklyn/Manhattan listing                -> silent alert (configurable).
     New PDF links are downloaded and scanned the same way.
  4. Tracks failures per site and alerts if a site keeps failing.
  5. Sends a daily check-in so you know it's alive.
  6. Auto-apply (apply.py): watches the units on Reside's Airtable form every few
     seconds and applies to ones under config.yaml's apply.max_rent. Off unless APPLICANT_PROFILE is set.

Env vars:
  TELEGRAM_BOT_TOKEN  (required unless DRY_RUN=1)
  TELEGRAM_CHAT_ID    (optional; found automatically on first run)
  APPLICANT_PROFILE   (optional secret, YAML) your details for auto-apply. Never printed.
  MODE                normal | test | baseline-report | apply-test   (default normal)
                      apply-test = fill in the form for any live unit, DON'T submit,
                      and send you a picture of it on Telegram.
                      baseline-report = re-read every site, send one fresh
                      first-check report, count nothing as new.
  DRY_RUN=1           print messages instead of sending them; don't save state
  ONLY=a,b            only check sites whose name contains one of these (testing)
"""
from __future__ import annotations

import hashlib
import html as htmllib
import io
import json
import os
import re
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin, urlparse
from zoneinfo import ZoneInfo

import requests
import yaml
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

import apply as auto_apply

ROOT = Path(__file__).resolve().parent
STATE_FILE = Path(os.environ.get("STATE_FILE") or ROOT / "state" / "state.json")
PARSER_VERSION = "2"       # bump to silently re-baseline every site
MAX_SEEN = 8000            # remembered keys per site and method
MAX_PDFS_PER_SITE = 6      # new PDFs scanned per site per run
THIN_LINES = 10            # an HTML page with fewer lines is probably not showing listings
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
# Bot-check pages. Matched against VISIBLE text only (a normal page can load a
# reCAPTCHA script for its contact form; that's not a block).
BLOCK_SIGNS = re.compile(
    r"access denied|attention required|verify(ing)? you are (a )?human|are you a robot|"
    r"request blocked|performing security verification|just a moment\.\.\.|"
    r"enable javascript and cookies to continue|confirm you are human|"
    r"checking (if the site connection is secure|your browser)", re.I)
NOISE = re.compile(r"©|copyright|all rights reserved|cookie|privacy policy|skip to (main )?content", re.I)
CODEY = re.compile(r'":\s*["{\[]|\\[nrt"]|[{};]\s*$|^\s*[{\[]|function\s*\(|=>|</?[a-z]+[ >]')   # script/JSON leaking into text

DRY_RUN = os.environ.get("DRY_RUN") == "1"
MODE = os.environ.get("MODE", "normal").strip() or "normal"
ONLY = [x.strip().lower() for x in os.environ.get("ONLY", "").split(",") if x.strip()]
_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()


def redact(text):
    """Never let the bot token reach a log."""
    text = str(text)
    if _TOKEN:
        text = text.replace(_TOKEN, "***")
    return re.sub(r"bot\d+:[A-Za-z0-9_-]{20,}", "bot***", text)


# ----------------------------------------------------------------- helpers
def load_yaml(name):
    with open(ROOT / name, encoding="utf-8") as f:
        return yaml.safe_load(f)


def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {}


def save_state(state):
    if DRY_RUN and not os.environ.get("STATE_FILE"):
        return
    STATE_FILE.parent.mkdir(exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=1, sort_keys=True), encoding="utf-8")


def h(text):
    return hashlib.sha1(str(text).lower().encode()).hexdigest()[:14]


def esc(text):
    return htmllib.escape(str(text or ""), quote=False)


def a(url, label):
    return f'<a href="{htmllib.escape(url, quote=True)}">{esc(label)}</a>'


def clip(text, n=700):
    text = str(text or "")
    return text if len(text) <= n else text[:n].rsplit(" ", 1)[0] + " …"


def html_text(fragment):
    return " ".join(BeautifulSoup(fragment or "", "html.parser").get_text(" ").split())


def word_regex(words):
    parts = [re.escape(str(w).lower()) for w in words if str(w).strip()]
    if not parts:
        return re.compile(r"(?!x)x")
    return re.compile(r"(?<![a-z0-9])(" + "|".join(parts) + r")(?![a-z0-9])", re.I)


# ----------------------------------------------------------------- matching
class Matcher:
    """Is a listing in Brooklyn/Manhattan at all?"""
    def __init__(self, cfg):
        self.area = word_regex(cfg.get("boroughs", []) + cfg.get("neighborhoods", []))
        self.zip = re.compile(cfg.get("zip_regex") or r"(?!x)x")
        self.other = word_regex(cfg.get("other_boroughs", []))
        self.skip = word_regex(cfg.get("skip_words", []))

    def in_area(self, text):
        return bool(self.area.search(text) or self.zip.search(text))

    def classify(self, text):
        """Return 'area', 'other_borough', 'skip' (a room share, not an apartment) or None."""
        if self.skip.search(text):
            return "skip"
        in_area = self.in_area(text)
        if bool(self.other.search(text)) and not in_area:
            return "other_borough"
        return "area" if in_area else None


ZIP5 = re.compile(r"(?<!\d)(1[01]\d{3})(?!\d)")


class Boujee:
    """Phone buzzes when a listing is in your zones AND shows any boujee signal.
    Building facts come from NYC's free GeoSearch (address -> building ID,
    neighborhood) and PLUTO (year built, floors, community district)."""

    def __init__(self, cfg, session, cache):
        b = cfg.get("boujee") or {}
        z = b.get("zones") or {}
        ints = lambda xs: {int(x) for x in xs or []}
        strs = lambda xs: {str(x) for x in xs or []}
        self.bk_cds = ints(z.get("brooklyn_cds"))
        self.bk_zips = strs(z.get("brooklyn_zips"))
        self.bk_names = word_regex(z.get("brooklyn_names", []))
        self.mn_ex_cds = ints(z.get("manhattan_exclude_cds"))
        self.mn_ex_zips = strs(z.get("manhattan_exclude_zips"))
        self.mn_ex_names = word_regex(z.get("manhattan_exclude_names", []))
        self.built_since = int(b.get("built_since", 2005))
        self.min_floors = int(b.get("min_floors", 15))
        self.devs = word_regex(b.get("developers", []))
        self.amen = word_regex(b.get("amenities", []))
        self.buildings = [str(x).lower() for x in b.get("buildings") or [] if str(x).strip()]
        self.max_lookups = int(b.get("max_lookups_per_run", 150))
        self.max_rent = float(b.get("max_rent") or 0)
        self.s, self.cache, self.lookups = session, cache, 0

    # --- building facts
    def lookup(self, address, text=""):
        """Address -> {borough, nb, zip, cd, year, floors, units} or None. Cached in state."""
        address = " ".join(str(address or "").split())
        if not re.search(r"\d", address) or len(address) < 6 or re.match(r"\d{5}", address):
            return None                       # no address, or a ZIP code mistaken for a house number
        q = address
        if not re.search(r"brooklyn|manhattan|new york|\b1[01]\d{3}\b", q, re.I):
            boro = re.search(r"\b(brooklyn|manhattan)\b", text, re.I)
            q += ", " + (boro.group(1) if boro else "New York, NY")
        key = h(q)
        if key in self.cache:
            return self.cache[key] or None
        if self.lookups >= self.max_lookups:
            return None
        self.lookups += 1
        geo = None
        try:
            r = self.s.get("https://geosearch.planninglabs.nyc/v2/search",
                           params={"text": q, "size": 1}, timeout=(8, 20))
            feats = r.json().get("features") or []
            if feats:
                p = feats[0]["properties"]
                bbl = ((p.get("addendum") or {}).get("pad") or {}).get("bbl")
                geo = {"borough": p.get("borough", ""), "nb": p.get("neighbourhood", ""),
                       "zip": p.get("postalcode", ""), "label": p.get("label", "")}
                if bbl:
                    rows = self.s.get("https://data.cityofnewyork.us/resource/64uk-42ks.json",
                                      params={"bbl": bbl}, timeout=(8, 20)).json()
                    if rows:
                        row = rows[0]
                        num = lambda k: int(float(row.get(k) or 0))
                        geo.update(cd=num("cd"), year=num("yearbuilt"), floors=num("numfloors"),
                                   units=num("unitsres"), zip=row.get("zipcode") or geo["zip"])
        except Exception as e:
            print(f"[boujee] lookup failed for an address: {type(e).__name__}")
            return None                       # don't cache failures
        self.cache[key] = geo or {}
        if len(self.cache) > 4000:
            for k in list(self.cache)[:1000]:
                self.cache.pop(k)
        return geo

    # --- where
    def zone(self, text, geo, address=""):
        """(in_zone, label)"""
        named = {b.title() for b in re.findall(r"\b(brooklyn|manhattan|bronx|staten island)\b",
                                              address, re.I)}
        if geo and geo.get("borough") and named and geo["borough"] not in named:
            geo = None                        # lookup found a different building; trust the listing
        if geo and geo.get("borough") not in (None, "", "Brooklyn", "Manhattan"):
            return False, geo["borough"]      # the city's data says it's in another borough
        if geo and geo.get("borough") in ("Brooklyn", "Manhattan"):
            nb, zp, cd = geo.get("nb", ""), str(geo.get("zip", "")), int(geo.get("cd") or 0)
            if geo["borough"] == "Brooklyn":
                ok = cd in self.bk_cds or zp in self.bk_zips or bool(self.bk_names.search(nb))
            else:
                ok = not (cd in self.mn_ex_cds or zp in self.mn_ex_zips or self.mn_ex_names.search(nb))
            return ok, f"{nb}, {geo['borough']}" if nb else geo["borough"]
        # no building match: go by the text
        zips = set(ZIP5.findall(text))
        if self.bk_names.search(text) or zips & self.bk_zips:
            m = self.bk_names.search(text)
            return True, (m.group(0).title() if m else "Brooklyn")
        if re.search(r"\bbrooklyn\b", text, re.I) or any(z.startswith("112") for z in zips):
            return False, "Brooklyn"
        mn_zip = [z for z in zips if z.startswith(("100", "101", "102"))]
        if mn_zip or re.search(r"\bmanhattan\b|new york,? ny", text, re.I):
            if self.mn_ex_names.search(text) or set(mn_zip) & self.mn_ex_zips:
                return False, "Manhattan"
            return True, "Manhattan"
        return False, ""

    # --- why
    def signals(self, text, geo):
        why = []
        if geo:
            if geo.get("year", 0) >= self.built_since:
                why.append(f"built {geo['year']}")
            if geo.get("floors", 0) >= self.min_floors:
                why.append(f"{geo['floors']} floors")
        low = text.lower()
        for b in self.buildings:
            if b in low:
                why.append("on your building list")
                break
        devs = sorted({m.group(0).title() for m in self.devs.finditer(text)})
        if devs:
            why.append(", ".join(devs))
        amen = sorted({m.group(0).lower() for m in self.amen.finditer(text)})
        if amen:
            why.append(", ".join(amen[:5]))
        return why

    def check(self, rec, text, site=None):
        """-> (is_boujee, reasons, where). Call only for Brooklyn/Manhattan listings."""
        if site and site.get("developer"):
            text = f"{text} | {site['developer']}"
        address = rec.get("address") or find_address(text)
        geo = self.lookup(address, text)
        ok, where = self.zone(text, geo, address)
        if not ok:
            return False, [], where
        if self.max_rent:
            lo = lowest_rent(rec.get("rent") or find_rent(text))
            if lo is not None and lo >= self.max_rent:
                return False, [], where       # boujee, but over your rent limit
        why = self.signals(text, geo)
        if site and site.get("developer"):
            why = [w for w in why if w.lower() != site["developer"].lower()] + [site["developer"]]
            why = list(dict.fromkeys(why))
        if why and self.max_rent and lowest_rent(rec.get("rent") or find_rent(text)) is None:
            why.append("rent not listed")
        return bool(why), why, where


# ----------------------------------------------------------------- telegram
class Telegram:
    LIMIT = 3800

    def __init__(self, token, chat_id):
        self.token, self.chat_id = token, chat_id
        self.sent = 0

    @classmethod
    def chunks(cls, text):
        """Split on line boundaries so HTML tags are never cut in half."""
        out, cur = [], ""
        for line in text.split("\n"):
            while len(line) > cls.LIMIT:              # pathological single line
                cut = line[:cls.LIMIT].rsplit(" ", 1)[0] or line[:cls.LIMIT]
                out.append(cur + cut if not cur else cur)
                cur, line = ("" if not cur else cut), line[len(cut):]
            if len(cur) + len(line) + 1 > cls.LIMIT:
                out.append(cur.rstrip("\n"))
                cur = ""
            cur += line + "\n"
        if cur.strip():
            out.append(cur.rstrip("\n"))
        return out or [""]

    def _post(self, payload):
        try:
            r = requests.post(f"https://api.telegram.org/bot{self.token}/sendMessage",
                              json=payload, timeout=30)
        except requests.RequestException as e:
            raise RuntimeError(f"Telegram unreachable ({type(e).__name__})") from None
        if r.status_code == 429:
            time.sleep(int(r.json().get("parameters", {}).get("retry_after", 5)) + 1)
            return self._post(payload)
        return r

    def send(self, text, loud=True):
        for chunk in self.chunks(text):
            if DRY_RUN:
                print(("\n🔔 LOUD" if loud else "\n🔕 SILENT") + " ----------------\n" + chunk)
                continue
            payload = {"chat_id": self.chat_id, "text": chunk, "parse_mode": "HTML",
                       "disable_web_page_preview": True, "disable_notification": not loud}
            r = self._post(payload)
            if r.status_code == 400 and "parse" in r.text.lower():
                # Fallback: same message as plain text so it still arrives
                print("Telegram rejected the HTML; sent as plain text instead")
                payload.pop("parse_mode")
                payload["text"] = htmllib.unescape(re.sub(r"<[^>]+>", "", chunk))
                r = self._post(payload)
            if not r.ok:
                raise RuntimeError(f"Telegram send failed: {r.status_code} {redact(r.text[:300])}")
            self.sent += 1
            time.sleep(0.4)

    def send_photo(self, png, caption):
        try:
            r = requests.post(f"https://api.telegram.org/bot{self.token}/sendDocument",
                              data={"chat_id": self.chat_id, "caption": caption},
                              files={"document": ("form.png", png, "image/png")}, timeout=60)
        except requests.RequestException as e:
            raise RuntimeError(f"Telegram unreachable ({type(e).__name__})") from None
        if not r.ok:
            raise RuntimeError(f"Telegram photo failed: {r.status_code}")
        self.sent += 1


def find_chat_id(token):
    try:
        r = requests.get(f"https://api.telegram.org/bot{token}/getUpdates", timeout=30)
        r.raise_for_status()
    except requests.RequestException as e:
        raise RuntimeError(f"Telegram getUpdates failed ({type(e).__name__})") from None
    for upd in reversed(r.json().get("result", [])):
        msg = upd.get("message") or upd.get("edited_message") or {}
        chat = msg.get("chat") or {}
        if chat.get("id"):
            return chat["id"]
    return None


# ----------------------------------------------------------------- errors
class SiteError(Exception):
    """A failure with a short plain-English reason."""


def plain_error(e):
    if isinstance(e, SiteError):
        return str(e)
    name = type(e).__name__
    if isinstance(e, (requests.Timeout,)) or "Timeout" in name:
        return "timed out"
    if isinstance(e, requests.ConnectionError):
        if "Max retries" in str(e) and "timed out" in str(e).lower():
            return "timed out"
        return "couldn't connect"
    if isinstance(e, requests.HTTPError) and e.response is not None:
        return http_reason(e.response.status_code)
    if isinstance(e, (ValueError, KeyError, TypeError, IndexError)):
        return "feed format changed"
    return "error reading site"


def http_reason(code):
    if code in (401, 403, 429):
        return "blocked bots"
    if code == 404:
        return "page not found (404)"
    if code >= 500:
        return f"site error (HTTP {code})"
    return f"HTTP {code}"


# ----------------------------------------------------------------- fetching
class Fetcher:
    def __init__(self):
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": UA,
                               "Accept-Language": "en-US,en;q=0.9",
                               "Accept": "text/html,application/xhtml+xml,application/json,*/*;q=0.8"})
        retry = Retry(total=2, connect=2, read=1, status=1, backoff_factor=1.5,
                      status_forcelist=[502, 503, 504], allowed_methods=None,
                      raise_on_status=False)
        self.s.mount("https://", HTTPAdapter(max_retries=retry))
        self.s.mount("http://", HTTPAdapter(max_retries=retry))
        self._pw = self._browser = None

    def get(self, url, **kw):
        kw.setdefault("timeout", (10, 40))
        r = self.s.get(url, **kw)
        r.raise_for_status()
        return r

    def post(self, url, **kw):
        kw.setdefault("timeout", (10, 40))
        r = self.s.post(url, **kw)
        r.raise_for_status()
        return r

    def playwright(self):
        if self._pw is None:
            from playwright.sync_api import sync_playwright
            self._pw = sync_playwright().start()
        return self._pw

    def _browser_get(self, url, timeout_s=60):
        if self._browser is None:
            self._browser = self.playwright().chromium.launch()
        ctx = self._browser.new_context(user_agent=UA, locale="en-US")
        page = ctx.new_page()
        try:
            # "commit" returns as soon as the server answers, so slow trackers
            # can't make the whole load time out; then give scripts time to run.
            page.goto(url, wait_until="commit", timeout=timeout_s * 1000)
            try:
                page.wait_for_load_state("domcontentloaded", timeout=timeout_s * 1000)
                page.wait_for_load_state("networkidle", timeout=15000)
            except Exception:
                pass
            page.wait_for_timeout(2500)
            return page.content()
        finally:
            ctx.close()

    def get_html(self, site):
        """Return (html, how). how = 'html' or 'browser'. Raises SiteError."""
        url = site["url"]
        err = None
        thin = False
        if not site.get("js"):
            try:
                r = self.s.get(url, timeout=(10, 40))
                if looks_blocked(r.text):
                    err = "blocked bots"
                elif not r.ok:
                    err = http_reason(r.status_code)
                elif len(page_lines(r.text)[0]) >= THIN_LINES:
                    return r.text, "html"
                else:
                    thin, err = True, "thin page"
                    plain_html = r.text
            except Exception as e:
                err = plain_error(e)
            # A browser won't get past a timeout, a dead link or a Cloudflare wall.
            if not thin or site.get("browser") is False or os.environ.get("NO_BROWSER") == "1":
                if thin:
                    return plain_html, "html"
                raise SiteError(err)
        if os.environ.get("NO_BROWSER") == "1":
            raise SiteError("needs a browser (disabled)")
        try:
            html = self._browser_get(url, int(site.get("timeout", 60)))
        except Exception as e:
            if thin:
                return plain_html, "html"
            raise SiteError("timed out" if "Timeout" in type(e).__name__ else "browser couldn't open it")
        if looks_blocked(html):
            raise SiteError("blocked bots")
        return html, "browser"

    def get_pdf_text(self, url):
        r = self.get(url, timeout=(10, 45))
        if len(r.content) > 15_000_000:
            return ""
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(r.content))
        return "\n".join((p.extract_text() or "") for p in reader.pages[:15])

    def close(self):
        try:
            if self._browser:
                self._browser.close()
            if self._pw:
                self._pw.stop()
        except Exception:
            pass


def looks_blocked(html):
    if len(html) > 200_000:
        return False
    lines = page_lines(html)[0]
    if len(lines) > 40:
        return False
    return bool(BLOCK_SIGNS.search("\n".join(lines[:40])))


def page_lines(html, base_url=""):
    """Visible text lines and links of a page."""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg", "iframe", "nav", "footer", "head"]):
        tag.decompose()
    links = {}
    for el in soup.find_all("a", href=True):
        href = urljoin(base_url, el["href"].strip())
        if href.startswith(("http://", "https://")):
            text = " ".join(el.get_text(" ").split())
            links[href] = text
    lines, seen = [], set()
    for raw in soup.get_text("\n").split("\n"):
        line = " ".join(raw.split())
        if len(line) < 3 or NOISE.search(line) or CODEY.search(line):
            continue
        key = line.lower()
        if key in seen:
            continue
        seen.add(key)
        lines.append(line)
    return lines, links


def is_pdf(url):
    return urlparse(url).path.lower().endswith(".pdf") or "FileHandler.ashx" in url


# ----------------------------------------------------------------- listing details
ADDRESS = re.compile(
    r"^\s*\d+[\-\d]*[a-z]?\s+([nsew]\.?\s+|east\s+|west\s+|north\s+|south\s+)?[\w.'\s]{1,40}?\b"
    r"(st|street|ave|avenue|pl|place|rd|road|blvd|boulevard|dr|drive|ct|court|ter|terrace|"
    r"pkwy|parkway|way|sq|square|broadway|concourse|lane|ln|plaza|walk|row)\b\.?", re.I)
ADDRESS_ANY = re.compile(
    r"\b\d+(?:-\d+)?[a-z]?\s+(?:[nsew]\.?\s+|east\s+|west\s+|north\s+|south\s+)?"
    r"[a-z0-9.'’ ]{1,40}?\b(?:st|street|ave|avenue|pl|place|rd|road|blvd|boulevard|dr|drive|"
    r"ct|court|ter|terrace|pkwy|parkway|way|sq|square|broadway|concourse|lane|ln|plaza|walk|row)"
    r"\b\.?(?:[,\s]+(?:apt\.?|unit|#)\s*[\w-]+)?(?:,\s*[a-z .]+)?(?:,?\s*ny)?(?:,?\s*\d{5})?",
    re.I)
MONEY = r"\$\s?\d{1,3}(?:,\d{3})*(?:\.\d{2})?"
RENT_LABELED = re.compile(r"\brents?\b[^$\n]{0,25}(" + MONEY + r"(?:\s*(?:-|–|to)\s*" + MONEY + r")?)", re.I)
MONEY_RE = re.compile(MONEY + r"(?:\s*(?:-|–|to)\s*" + MONEY + r")?")
SIZE_RE = re.compile(
    r"\b(studios?|sro|single room occupancy|\d\s*-?\s*(?:br|bd|bed(?:room)?s?)\b|"
    r"(?:one|two|three|four)[\s-]bed(?:room)?s?)\b", re.I)


def money_value(s):
    try:
        return float(re.sub(r"[^\d.]", "", s.split("–")[0].split("-")[0].split(" to ")[0]))
    except ValueError:
        return 0


def find_rent(text):
    m = RENT_LABELED.search(text)
    if m:
        return m.group(1)
    for m in MONEY_RE.finditer(text):
        if 300 <= money_value(m.group(0)) <= 9000:
            return m.group(0)
    return ""


def lowest_rent(s):
    """Lowest dollar amount in a rent string ('$1,077 - $1,782' -> 1077), or None."""
    vals = [float(v.replace(",", "")) for v in re.findall(r"\$\s?(\d[\d,]*(?:\.\d+)?)", str(s or ""))]
    vals = [v for v in vals if v >= 100]
    return min(vals) if vals else None


def find_size(text):
    m = SIZE_RE.search(text)
    if not m:
        return ""
    s = m.group(1).strip()
    s = re.sub(r"(?i)^(\d)\s*-?\s*(br|bd|bed(room)?s?)$", r"\1BR", s)
    return "Studio" if s.lower().startswith("studio") else s


def find_address(text):
    for line in str(text).split("\n"):
        m = ADDRESS_ANY.search(line)
        if m:
            return m.group(0).strip(" ,")
    return ""


def listing_from_text(text, links, matcher, title=None, link=None, key=None):
    """Turn a block of page text into a listing record."""
    lines = [l for l in str(text).split("\n") if l.strip()]
    addr = find_address(text)
    if not title:
        title = addr or (lines[0] if lines else "New listing text")
    return {
        "key": key or h(text),
        "title": clip(title, 90),
        "address": addr if addr and addr != title else "",
        "size": find_size(text),
        "rent": find_rent(text),
        "link": link or "",
        "text": text,
    }


def links_for(text, links):
    """Links whose anchor text appears in this block."""
    found = []
    low = text.lower()
    for href, anchor in links.items():
        if anchor and len(anchor) >= 4 and anchor.lower() in low and href not in found:
            found.append(href)
    return found[:3]


def best_link(urls):
    """Prefer a PDF/listing link over anything else."""
    pdfs = [u for u in urls if is_pdf(u)]
    return (pdfs or urls or [""])[0]


# ----------------------------------------------------------------- feeds
# Each parser returns either {"listings": [...]} (structured records) or
# {"html": "..."} (feed returns page content; diffed line by line like HTML).

def _rec(key, title, address="", size="", rent="", setaside="", link="", extra=""):
    text = " | ".join(str(x) for x in (title, address, size, rent, setaside, extra) if x)
    return {"key": str(key), "title": clip(title, 90), "address": address, "size": size,
            "rent": rent, "setaside": setaside, "link": link, "text": text}


def _money(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return str(v or "")
    return f"${v:,.0f}" if v == int(v) else f"${v:,.2f}"


def _range(lo, hi, fmt=_money):
    lo_s, hi_s = fmt(lo), fmt(hi)
    return lo_s if not hi or lo_s == hi_s else f"{lo_s}–{hi_s}"


def _beds(n):
    try:
        n = int(n)
    except (TypeError, ValueError):
        return ""
    return "Studio" if n == 0 else f"{n}BR"


def feed_hdc(f, site, feed):
    out, page, pages = [], 1, 1
    while page <= min(pages, 10):
        j = f.get(feed["url"], params={"current-page": page}).json()
        pages = int(j.get("pagination", {}).get("page-count") or 1)
        for i in j["json"]:
            pdf = urljoin(feed["url"], i["pdf"]) if i.get("pdf") else ""
            sa = " · ".join(x for x in (i.get("adaptation_copy"), i.get("age_restriction_copy")) if x)
            out.append(_rec(i["nid"], i.get("title") or i["address"], i.get("address", ""),
                            i.get("bedrooms_copy", ""), i.get("rent_range", ""), sa,
                            pdf or site["url"],
                            extra=f"{i.get('borough', '')} {html_text(i.get('description'))} "
                                  f"{Path(urlparse(pdf).path).name}"))
        page += 1
    return {"listings": out}


def feed_tfc(f, site, feed):
    out = []
    for i in f.get(feed["url"]).json()["Data"]:
        addr = (i.get("Property") or {}).get("Address", "")
        out.append(_rec(i["AffordableReRentalId"], addr, addr, i.get("UnitType", ""),
                        _money(i.get("MonthlyRent")) + "/mo" if i.get("MonthlyRent") else "",
                        i.get("SetAside", ""), site["url"],
                        extra=f"{i.get('AmiPercent', '')}% AMI"))
    return {"listings": out}


def feed_pronto(f, site, feed):
    out = []
    for i in f.get(feed["url"], timeout=(10, 90)).json()["listings"]:
        if i.get("state") != "NY":
            continue
        offs = i.get("availableOfferings") or []
        n = int(i.get("availableUnits") or 0)
        sizes = sorted({o.get("bedrooms") for o in offs if o.get("bedrooms") is not None})
        rents = [o.get("rentMin") for o in offs if o.get("rentMin")] + \
                [o.get("rentMax") for o in offs if o.get("rentMax")]
        if not n and not i.get("isWaitlist"):
            continue                      # nothing to apply for; shows up as new when it opens
        if str(i.get("source", "")).lower() == "padsplit":
            continue                      # PadSplit rents single rooms in shared houses
        status = f"{n} unit{'s' * (n != 1)} available" if n else "waitlist open"
        link = (i.get("learnMoreUrl") or i.get("websiteUrl") or i.get("applicationLink")
                or i.get("waitlistLink") or site["url"])
        out.append(_rec(f"{i['id']}:{'open' if n else 'wl'}",
                        f"{i.get('name') or i.get('address')} ({status})", i.get("address", ""),
                        ", ".join(_beds(b) for b in sizes),
                        _range(min(rents), max(rents)) if rents else "",
                        ", ".join(i.get("accessibilityFeatures") or []), link,
                        extra=" ".join(str(x) for x in (
                            i.get("city"), i.get("ownerName"),
                            "gym" if i.get("gymAvailable") else "",
                            "pool" if i.get("poolAvailable") else "",
                            "parking garage" if i.get("parkingAvailable") else "") if x)))
    return {"listings": out}


def feed_iafford(f, site, feed):
    out, page, size = [], 0, 50
    while page < 10:
        j = f.get(feed["url"], params={"page_size": size, "page": page}).json()
        recs = j["data"]["records"]
        for i in recs:
            out.append(_rec(i["id"], i.get("title") or i.get("address"), i.get("address", ""),
                            _range(i.get("bedrooms_min"), i.get("bedrooms_max"), _beds),
                            _range(i.get("rent_min"), i.get("rent_max")) if i.get("rent_min") else "",
                            "", site["url"], extra=i.get("borough_title", "")))
        if len(recs) < size:
            break
        page += 1
    return {"listings": out}


def feed_wp_page(f, site, feed):
    j = f.get(feed["url"]).json()
    if isinstance(j, list):
        j = j[0]
    return {"html": j["content"]["rendered"], "base": j.get("link") or site["url"]}


def feed_wp_posts(f, site, feed):
    """WordPress custom post type list (e.g. Reside's 'property' posts)."""
    out, page = [], 1
    while page <= feed.get("max_pages", 15):
        r = f.s.get(feed["url"], params={"per_page": 20, "page": page, "_embed": "wp:term"},
                    timeout=(10, 60))
        if r.status_code == 400 and page > 1:     # past the last page
            break
        r.raise_for_status()
        posts = r.json()
        for p in posts:
            title = htmllib.unescape(html_text(p["title"]["rendered"]))
            terms = [t.get("name", "") for grp in (p.get("_embedded", {}).get("wp:term") or [])
                     for t in grp if t.get("taxonomy") in ("property-city", "neighborhood")]
            body = html_text(p["content"]["rendered"])
            addr = re.split(r"\s+[–-]\s+(?:unit|apt|om\b)|\s+apartments?\b", title, maxsplit=1, flags=re.I)[0]
            soup = BeautifulSoup(p["content"]["rendered"], "html.parser")
            offer = auto_apply.parse_offer(soup)
            # The table's rent, not the first $ in the text (that can be a parking fee)
            rent = _range(min(offer["rents"]), max(offer["rents"])) if offer["rents"] else find_rent(body)
            rec = _rec(p["id"], title, addr, find_size(body), rent, "",
                       p.get("link") or site["url"],
                       extra=" ".join(terms) + " " + clip(body, 1500))
            rec["offer"] = offer
            out.append(rec)
        if len(posts) < 20 or int(r.headers.get("X-WP-TotalPages", page)) <= page:
            break
        page += 1
    return {"listings": out}


def feed_inline_json(f, site, feed):
    """Listings embedded in the page as `window.NAME = [...]` (e.g. Taxace)."""
    text = f.get(feed["url"]).text
    m = re.search(re.escape(feed["var"]) + r"\s*=\s*(\[.*?\])\s*;?\s*(?:</script>|\n\s*window\.)", text, re.S)
    if not m:
        raise SiteError("feed format changed")
    out = []
    for i in json.loads(m.group(1)):
        if i.get("hidden"):
            continue
        out.append(_rec(i.get("applyUrl") or i.get("title"), i.get("title", ""), i.get("title", ""),
                        i.get("size", ""), i.get("rent", ""), "", i.get("applyUrl") or site["url"],
                        extra=f"{i.get('borough', '')} income {i.get('income', '')}"))
    return {"listings": out}


def feed_html_rows(f, site, feed):
    """A POST endpoint that returns table rows (e.g. Wavecrest's list.php)."""
    r = f.post(feed["url"], data=feed.get("data") or {})
    soup = BeautifulSoup(r.text, "html.parser")
    if not soup.find("tr"):
        raise SiteError("feed format changed")    # even "none available" comes back as a row
    out = []
    for tr in soup.find_all("tr"):
        cells = [" ".join(td.get_text(" ").split()) for td in tr.find_all("td")]
        text = " | ".join(c for c in cells if c and c.lower() != "view")
        if not text or re.search(r"none available", text, re.I):
            continue
        link = tr.find("a", href=True)
        link = urljoin(feed.get("link_base") or feed["url"], link["href"]) if link else site["url"]
        out.append(_rec(link, cells[1] if len(cells) > 1 else text, "", find_size(text),
                        find_rent(text), "", link, extra=text))
    return {"listings": out}


FEEDS = {"hdc": feed_hdc, "tfc": feed_tfc, "pronto": feed_pronto, "iafford": feed_iafford,
         "wp_page": feed_wp_page, "wp_posts": feed_wp_posts, "inline_json": feed_inline_json,
         "html_rows": feed_html_rows}


def cards_from_html(html, base_url, selector, matcher):
    """One listing per card element (e.g. Fifth Avenue Committee's unit grid)."""
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for el in soup.select(selector):
        lines = [" ".join(x.split()) for x in el.get_text("\n").split("\n") if x.strip()]
        if not lines:
            continue
        text = "\n".join(lines)
        heads = [" ".join(x.get_text(" ").split()) for x in el.find_all(["h2", "h3", "h4", "h5"])]
        title = " · ".join(x for x in heads if x) or lines[0]
        hrefs = [urljoin(base_url, x["href"]) for x in el.find_all("a", href=True)]
        rec = listing_from_text(text, {}, matcher, title=title,
                                link=best_link([u for u in hrefs if u.startswith("http")]) or base_url,
                                key=h(title))
        out.append(rec)
    return out


# ----------------------------------------------------------------- reading a site
def method_of(site):
    """Fingerprint of a site's feed. Changing it -> silent re-baseline."""
    feed = site.get("feed") or {}
    return f"feed:{feed.get('type')}:{feed.get('url')}:v{PARSER_VERSION}"


def read_site(fetcher, site, matcher):
    """Read a site. Returns a dict:
       how      'feed' | 'html' | 'browser'
       method   fingerprint for memory
       listings structured records (feed / cards), or None
       lines, links   page text (HTML-style sites)
       note     why we fell back, if we did
    Raises SiteError if nothing works."""
    feed = site.get("feed")
    note = None
    if feed:
        try:
            res = FEEDS[feed["type"]](fetcher, site, feed)
            if "listings" in res:
                return {"how": "feed", "method": method_of(site), "listings": res["listings"],
                        "lines": [], "links": {}}
            lines, links = page_lines(res["html"], res.get("base") or site["url"])
            return {"how": "feed", "method": method_of(site), "listings": None,
                    "lines": lines, "links": links}
        except Exception as e:
            note = f"feed failed ({plain_error(e)}), used the page instead"
            print(f"[{site['name']}] feed failed: {type(e).__name__}: {redact(str(e))[:200]}")
            if feed.get("fallback") is False:
                raise SiteError(plain_error(e))
    html, how = fetcher.get_html(site)
    url = site["url"]
    lines, links = page_lines(html, url)
    method = f"{how}:{url}{':cards=' + site['cards'] if site.get('cards') else ''}:v{PARSER_VERSION}"
    listings = None
    if site.get("cards"):
        listings = cards_from_html(html, url, site["cards"], matcher)
        if not listings:
            listings = None       # layout changed: fall back to line diff
            method += ":lines"
    return {"how": how, "method": method, "listings": listings, "lines": lines,
            "links": links, "note": note}


RELIST_AFTER_DAYS = 7      # config.yaml relist_after_days overrides


def forget_gone(mem, present, prev_n, is_feed, now, days=None):
    """Forget listings that have been gone a while, so a relisting alerts again.
    A listing must be missing for `days` (default 7) before it's forgotten; if
    it comes back sooner it's treated as the same listing (no alert). A read
    that suddenly lost half its items is treated as a bad read and forgets nothing."""
    days = RELIST_AFTER_DAYS if days is None else days
    if not present or (prev_n and len(present) < 0.5 * prev_n):
        return
    missing = mem.setdefault("missing", {})
    past = mem.setdefault("past", [])
    keep = []
    for k in mem.get("seen", []):
        if k in present:
            missing.pop(k, None)
            keep.append(k)
            continue
        cnt, first = missing.get(k, [0, now.isoformat(timespec="minutes")])
        cnt += 1
        hours = (now - datetime.fromisoformat(first)).total_seconds() / 3600
        if cnt >= 2 and hours >= days * 24:
            missing.pop(k, None)
            past.append(k)
        else:
            missing[k] = [cnt, first]
            keep.append(k)
    for k in [k for k in missing if k in present]:
        missing.pop(k)
    mem["seen"] = keep[-MAX_SEEN:]
    mem["past"] = past[-1000:]


def group_records(lines):
    """Split page lines into rough per-listing records (a new record starts at a street address)."""
    records, rec = [], []
    for line in lines:
        if rec and ADDRESS.search(line):
            records.append(rec)
            rec = []
        rec.append(line)
    if rec:
        records.append(rec)
    return ["\n".join(r) for r in records]


def new_blocks(lines, seen_hashes):
    """Group consecutive new lines into blocks, with one line of context each side."""
    idx = [i for i, l in enumerate(lines) if h(l) not in seen_hashes]
    blocks, cur = [], []
    for i in idx:
        if cur and i - cur[-1] > 2:
            blocks.append(cur)
            cur = []
        cur.append(i)
    if cur:
        blocks.append(cur)
    out = []
    for b in blocks:
        records, rec = [], []
        for i in b:
            if rec and ADDRESS.search(lines[i]):
                records.append(rec)
                rec = []
            rec.append(i)
        records.append(rec)
        for r in records:
            new_text = "\n".join(lines[i] for i in r)
            if len(records) == 1:
                lo, hi = max(0, r[0] - 1), min(len(lines), r[-1] + 2)
                ctx_text = "\n".join(lines[lo:hi])
            else:
                ctx_text = new_text
            out.append((new_text, ctx_text))
    return out


def with_hints(site, text):
    """Append borough hints from sites.yaml (for feeds whose addresses lack a borough)."""
    extra = [b for k, b in (site.get("hints") or {}).items() if k.lower() in text.lower()]
    return text + (" | " + " ".join(extra) if extra else "")


def current_items(site, res, matcher):
    """Everything on the site right now as listing records (for the first-check report)."""
    if res["listings"] is not None:
        return res["listings"]
    items = []
    for rec in group_records(res["lines"]):
        urls = links_for(rec, res["links"])
        items.append(listing_from_text(rec, res["links"], matcher, link=best_link(urls)))
    return items


# ----------------------------------------------------------------- messages
def detail_line(rec):
    bits = [rec.get(k) for k in ("address", "size", "rent")]
    return " · ".join(esc(clip(b, 120)) for b in bits if b)


def why_line(rec):
    out = ""
    if rec.get("why"):
        out += "✨ " + esc(" · ".join(rec["why"])) + "\n"
    if rec.get("where"):
        out += "📍 " + esc(rec["where"]) + "\n"
    return out


def listing_message(kind, rec, site, now):
    head = {"boujee": "🏙 Boujee listing", "area": "📍 New listing",
            "boujee_pdf": "🏙 Boujee listing (new PDF)",
            "area_pdf": "📍 New PDF listing"}[kind]
    msg = f"{head}: {esc(site['name'])}\n"
    if rec.get("relisted"):
        msg += "🔁 <b>Back on the market</b> (gone for a week or more, now relisted)\n"
    msg += f"\n<b>{esc(rec['title'])}</b>\n"
    d = detail_line(rec)
    if d:
        msg += d + "\n"
    elif rec.get("snippet"):
        msg += f"<i>{esc(clip(rec['snippet'], 200))}</i>\n"
    if kind.startswith("boujee"):
        msg += why_line(rec)
    links = []
    if rec.get("link") and rec["link"] != site["url"]:
        links.append(a(rec["link"], "Open PDF" if is_pdf(rec["link"]) else "Open listing"))
    links.append(a(site["url"], "Site"))
    msg += "\n" + " · ".join(links) + f"\n⏰ {now:%a %b %d, %I:%M %p}"
    return msg


def report_line(rec, site):
    d = detail_line(rec)
    link = rec.get("link") if rec.get("link") and rec["link"] != site["url"] else None
    line = f"• <b>{esc(rec['title'])}</b>"
    if d:
        line += f"\n   {d}"
    w = why_line(rec).strip()
    if w:
        line += "\n   " + w.replace("\n", "\n   ")
    line += "\n   " + (a(link, "Open PDF" if is_pdf(link) else "Open listing") + " · " if link else "") \
        + a(site["url"], site["name"])
    return line


def build_report(results, title, intro):
    fancy, area, problems, quiet = [], [], [], []
    for r in results:
        site = r["site"]
        if r["status"] != "ok":
            problems.append(f"• {a(site['url'], site['name'])}: {esc(r['reason'])}")
            if r["status"] == "fail":
                continue
        for rec in r.get("boujee", [])[:6]:
            fancy.append(report_line(rec, site))
        if r["status"] == "ok":
            if r.get("area_n"):
                area.append(f"• {a(site['url'], site['name'])}: {r['area_n']} "
                            f"listing{'s' * (r['area_n'] != 1)} ({r['how']})")
            else:
                quiet.append(a(site["url"], site["name"]))
    ok = sum(1 for r in results if r["status"] == "ok")
    msg = f"📋 <b>{esc(title)}</b>\n{len(results)} sites checked: {ok} OK, " \
          f"{len(results) - ok} with problems. {esc(intro)}\n"
    msg += "\n🏙 <b>Boujee in your zones right now</b>\n"
    msg += "\n".join(fancy[:25]) if fancy else "None right now."
    if len(fancy) > 25:
        msg += f"\n…and {len(fancy) - 25} more"
    msg += "\n\n📍 <b>Sites with Brooklyn/Manhattan listings</b>\n"
    msg += "\n".join(area) if area else "None found."
    if problems:
        msg += "\n\n⚠️ <b>Problems</b>\n" + "\n".join(problems)
    if quiet:
        msg += "\n\n✅ <b>Read OK, nothing in your area now</b>\n" + ", ".join(quiet)
    return msg


# ----------------------------------------------------------------- auto-apply
class FormWatch:
    """Watches the unit list on Reside's application form every few seconds (between the
    other sites, then until the run's time is up) and applies the moment one fits."""
    def __init__(self, sites, cfg, state, bj, fetcher, tg):
        ac = cfg.get("apply") or {}
        self.site = next((s for s in sites if s.get("apply")), None)
        self.profile, self.problems = auto_apply.load_profile()
        self.on = bool(self.site and ac.get("enabled") and self.profile is not None and not DRY_RUN)
        self.max_rent, self.where = float(ac.get("max_rent", 0)), str(ac.get("where", "zones")).lower()
        self.block_names = word_regex(ac.get("block_names") or [])
        self.block_zips = {str(z) for z in ac.get("block_zips") or []}
        self.every, self.keep_going = float(ac.get("recheck_seconds", 5)), float(ac.get("keep_checking_seconds", 0))
        self.state, self.bj, self.fetcher, self.tg = state, bj, fetcher, tg
        self.memory = state.setdefault("applied", {})
        self.places = state.setdefault("places", {})
        self.version = auto_apply.tag(os.environ.get("APPLICANT_PROFILE", ""))   # changes when your answers do
        self.listings = []                    # Reside's website listings, for income limits
        self.form, self.last, self.checks, self.errors, self.n, self.geo_fails = None, 0, 0, 0, 0, {}

    # --- the loop
    def check(self):
        if not self.on or time.time() - self.last < min(self.every * 2 ** self.errors, 90):
            return
        try:
            if self.form is None:
                self.form = auto_apply.ResideForm(self.fetcher.playwright())
                self.form.open(auto_apply.FORM_URL)
            units = self.form.units()
            self.n = len(units)
            for key, text in units:
                self.consider(key, text)
            self.checks, self.errors = self.checks + 1, 0
        except FormUsed:
            self.errors = 0
            self.last = time.time()
            return
        except Exception as e:                # type only: this log is public
            print(f"[form] {type(e).__name__}")
            self.errors = min(self.errors + 1, 6)
            self.close()
        self.last = time.time()

    def finish(self, started):
        while self.on and time.time() - started < self.keep_going:
            self.check()
            time.sleep(0.5)
        self.close()

    def close(self):
        form, self.form = self.form, None
        if form:
            try:
                form.close()
            except Exception:
                pass

    # --- one unit
    def consider(self, key, text):
        unit, t = auto_apply.parse_unit(text), auto_apply.tag(key)
        if not unit or unit["rent"] >= self.max_rent:
            return
        old = self.memory.get(t, {})
        if old.get("s", "pending") != "pending" and not (old["s"] == "skipped" and old.get("p") != self.version):
            return
        zone, hood = self.locate(unit)
        if zone == "out" or zone == "later":
            return
        if zone == "unknown":
            known = self.listing_for(text)
            if known:
                zone, hood = self.locate(unit, known["text"])
                if zone == "out":
                    return
        info = self.info(unit, hood)
        res = auto_apply.reserved(unit["note"], self.profile) if not self.problems else None
        listing = None if self.problems or res else self.listing_for(text)
        no = "; ".join(self.problems) or (res and res[1]) or \
            (listing and auto_apply.eligible(listing["offer"], self.profile, self.max_rent))
        unsure = zone == "unknown" or (res and res[0] == "unsure")
        if no or unsure:
            self.memory[t] = {"s": "skipped", "n": 0, "p": self.version}
            save_state(self.state)
            if unsure and not self.problems and not (res and res[0] == "no"):
                why = no or "I couldn't tell which neighborhood it's in"
                self.tg.send(f"❓ <b>Do you want this one?</b> I didn't apply: {esc(why)}.\n"
                             f"If it's right for you, apply now.\n\n{info}")
            else:
                self.tg.send(f"✋ <b>Didn't apply</b>: {esc(no)}\n\n{info}", loud=bool(self.problems))
            return
        first = t not in self.memory
        status, detail = auto_apply.attempt({"key": key, "text": text}, self.profile, self.memory, self.form,
                                            lambda: save_state(self.state))
        save_state(self.state)
        self.close()                          # used up; the next check opens a fresh one
        if status == "done":
            self.tg.send(f"✅ <b>Applied for you!</b>\n\n{info}\n\n"
                         "📧 <b>Look out for an email from Reside New York</b> (check spam too).")
        elif status == "unsure":
            self.tg.send("⚠️ <b>Pressed Submit, but couldn't confirm it went through</b>\n"
                         f"I won't send it again. Watch for an email from Reside, or apply by hand to be safe.\n\n{info}")
        elif status == "gave_up":
            self.tg.send(f"❌ <b>Gave up applying</b>: {esc(detail)}. Try applying by hand.\n\n{info}")
        elif first:
            self.tg.send(f"⏳ <b>Couldn't apply yet</b>: {esc(detail)}\n"
                         f"I'm retrying. To be fastest, apply by hand now.\n\n{info}")
        raise FormUsed

    def info(self, unit, hood):
        apt = f", Apt {unit['unit']}" if unit["unit"] else ""
        return (f"📍 {esc(hood or 'Neighborhood unknown')}\n💵 ${unit['rent']:,.2f} a month\n"
                f"🏠 {esc(unit['address'] + apt)}\n\n{a(auto_apply.FORM_URL, 'Application form')}")

    def locate(self, unit, hint=""):
        """('in' | 'out' | 'unknown' | 'later', 'Neighborhood, Borough')
        hint = the website listing's text, to settle an address that exists in several boroughs."""
        address = unit["address"]
        key = h(address)
        if key not in self.places:
            def get(text):
                r = requests.get("https://geosearch.planninglabs.nyc/v2/search",
                                 params={"text": text, "size": 3}, timeout=(5, 10))
                r.raise_for_status()
                return r.json().get("features") or []
            try:
                self.places[key] = auto_apply.find_places(address, get)
            except Exception:                 # lookup is down: try again shortly, then ask you
                self.geo_fails[key] = self.geo_fails.get(key, 0) + 1
                if self.geo_fails[key] < 3:
                    return "later", ""
        places = dict(self.places.get(key) or {})
        if len(places) > 1:                   # the form says "Staten Island" when it means it
            places.pop("Staten Island", None)
        said = {x.title() for x in auto_apply.NAMED.findall(hint)} & set(places)
        if len(places) > 1 and len(said) == 1:
            places = {b: places[b] for b in said}
        verdicts, hoods = set(), []
        for boro, p in places.items():
            ok = self.bj.zone("", {"borough": boro, "nb": p["nb"], "zip": p["zip"], "cd": 0})[0]
            if self.where == "anywhere" or (self.where == "area" and boro in ("Brooklyn", "Manhattan")):
                ok = True
            if self.block_names.search(p["nb"]) or str(p["zip"]) in self.block_zips:
                ok = False
            verdicts.add(ok)
            hoods.append(", ".join(x for x in (p["nb"], boro) if x))
        hood = " or ".join(hoods)
        if len(verdicts) == 1:
            return ("in" if verdicts.pop() else "out"), hood
        if verdicts:
            return "unknown", hood
        if self.block_names.search(address):
            return "out", ""
        if self.where == "anywhere":
            return "in", ""
        named = self.bj.bk_names.search(address)            # e.g. "Williamsburg Apex"
        if named:
            return "in", f"{named.group(0).title()}, Brooklyn"
        if self.where == "zones" and self.bj.mn_ex_names.search(address) or \
                re.search(r"\b(bronx|queens|staten island)\b", " ".join(auto_apply.NAMED.findall(address)), re.I):
            return "out", ""
        return "unknown", ""

    def listing_for(self, text):
        """The website's listing for this unit, if it has one (it shows the income limits)."""
        def match(listings):
            return next((x for x in listings if auto_apply.pick_option(
                x["title"], x["offer"]["rents"], [text], float("inf"))), None)
        found = match(self.listings)
        if not found:
            try:
                feed = dict(self.site["feed"], max_pages=1)
                found = match(FEEDS[feed["type"]](self.fetcher, self.site, feed)["listings"])
            except Exception:
                pass                          # website is slow or down: speed matters more
        return found


class FormUsed(Exception):
    """An application was attempted, so the open form can't be reused."""


def apply_test(fetcher, tg):
    """Fill in the form for any live unit, never submit, and send a picture of it."""
    profile, problems = auto_apply.load_profile()
    if problems:
        tg.send("❌ <b>Auto-apply test</b>: fix the APPLICANT_PROFILE secret:\n• "
                + "\n• ".join(esc(x) for x in problems))
        sys.exit("apply-test: the profile secret has problems (details sent on Telegram)")
    sample = profile is None
    form = None
    try:
        form = auto_apply.ResideForm(fetcher.playwright())
        form.open(auto_apply.FORM_URL)
        text = next(t for _, t in form.units() if auto_apply.parse_unit(t))
        form.choose(form.find(text))
        form.fill(auto_apply.SAMPLE if sample else profile)
        png = form.screenshot()
    except Exception as e:
        tg.send(f"❌ <b>Auto-apply test failed</b>: {esc(auto_apply.reason(e))}")
        sys.exit("apply-test failed: " + auto_apply.reason(e))
    finally:
        if form:
            form.close()
    note = "sample details, because the APPLICANT_PROFILE secret isn't set" if sample else "your details"
    if not DRY_RUN:
        tg.send_photo(png, f"🧪 Auto-apply test: filled in with {note}. NOT submitted. "
                           "The unit is just an example. Check every field.")
    print("apply-test OK: form filled in, not submitted")


# ----------------------------------------------------------------- main
def migrate(st, site):
    """Drop old-format memory (the state file was converted once when this
    format arrived; anything old-format now is stale and must not be reused)."""
    for k in ("seen", "links", "last_line_count"):
        st.pop(k, None)


def main():
    started = time.time()
    cfg, sites_cfg = load_yaml("config.yaml"), load_yaml("sites.yaml")
    sites = [s for s in sites_cfg["sites"] if s.get("enabled", True)]
    if ONLY:
        sites = [s for s in sites if any(o in s["name"].lower() for o in ONLY)]
    m = Matcher(cfg)
    state = load_state()
    fresh_install = not state.get("sites")
    state.setdefault("sites", {})
    tz = ZoneInfo(cfg.get("timezone", "America/New_York"))
    now = datetime.now(tz)

    # --- Telegram setup
    token = _TOKEN
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip() or state.get("chat_id")
    if not DRY_RUN:
        if not token:
            sys.exit("Missing TELEGRAM_BOT_TOKEN secret.")
        if not chat_id:
            chat_id = find_chat_id(token)
            if not chat_id:
                try:
                    me = requests.get(f"https://api.telegram.org/bot{token}/getMe",
                                      timeout=30).json().get("result", {})
                    who = f"@{me.get('username')} (https://t.me/{me.get('username')})"
                except Exception:
                    who = "your bot"
                sys.exit(f"No chat found. Open {who} in Telegram, tap Start and send it "
                         "any message, then run this workflow again.")
            state["chat_id"] = chat_id
            save_state(state)
            Telegram(token, chat_id).send(
                "✅ <b>Connected!</b> Your NYC re-rental watcher will message you here.\n"
                "The first full check is running now; you'll get a report when it's done.")
    tg = Telegram(token, chat_id)

    if MODE == "test":
        tg.send(listing_message("boujee", {
            "title": "Example Tower, Unit 22B", "address": "123 Example St, Brooklyn, NY 11211",
            "size": "1BR", "rent": "$2,450/mo", "why": ["built 2019", "30 floors", "doorman, gym, roof deck"],
            "where": "Williamsburg, Brooklyn", "link": "https://example.com/listing.pdf"},
            {"name": "Example Management", "url": "https://example.com/"}, now)
            + "\n\n<i>This is a test of what a real alert looks like. Nothing to do.</i>")
        return

    if MODE == "apply-test":
        fetcher = Fetcher()
        try:
            apply_test(fetcher, tg)
        finally:
            fetcher.close()
        return

    sites.sort(key=lambda s: not s.get("apply"))     # auto-apply sites first: minutes count
    report_mode = MODE == "baseline-report" or fresh_install
    stats = state.setdefault("stats", {})
    stats.setdefault("since", now.isoformat(timespec="minutes"))
    stats.pop("hot", None)
    for k in ("runs", "checks_ok", "checks_failed", "boujee", "area", "pdfs_scanned"):
        stats.setdefault(k, 0)
    stats.setdefault("new_by_site", {})
    stats["runs"] += 1

    fetcher = Fetcher()
    bj = Boujee(cfg, fetcher.s, state.setdefault("geo", {}))
    results = []
    alerted = set()           # same listing on two sites (shared feed) -> one alert
    fail_after = int(cfg.get("failure_alert_after", 3))
    area_mode = str(cfg.get("area_alerts", "silent")).lower()
    relist_days = float(cfg.get("relist_after_days", RELIST_AFTER_DAYS))

    def judge(rec, text, site, extra_text=""):
        """'boujee' (with why/where filled in) or 'area'."""
        ok, why, where = bj.check(rec, text + (" | " + extra_text if extra_text else ""), site)
        rec["where"] = where
        if ok:
            rec["why"] = why
            return "boujee"
        return "area"

    def site_alert(kind, rec, site, pdf=False):
        if kind == "boujee":
            stats["boujee"] += 1
            tg.send(listing_message("boujee_pdf" if pdf else "boujee", rec, site, now), loud=True)
        elif kind == "area":
            stats["area"] += 1
            if area_mode != "digest":
                tg.send(listing_message("area_pdf" if pdf else "area", rec, site, now),
                        loud=area_mode == "loud")

    form = FormWatch([] if report_mode else sites, cfg, state, bj, fetcher, tg)
    try:
        for site in sites:
            form.check()
            name, url = site["name"], site["url"]
            st = state["sites"].setdefault(name, {})
            migrate(st, site)
            result = {"site": site, "status": "ok", "reason": "", "how": ""}
            results.append(result)
            try:
                res = read_site(fetcher, site, m)
            except Exception as e:
                res, err = None, plain_error(e)
                if not isinstance(e, SiteError):
                    print(f"[{name}] {type(e).__name__}: {redact(str(e))[:300]}")

            # --- health
            if res is not None:
                # Switched to a fallback (or back from one): its old memory is stale,
                # so forget it and re-learn silently. Feed memory is always kept.
                if res["method"] != st.get("method") and not res["method"].startswith("feed:"):
                    st.setdefault("m", {}).pop(res["method"], None)
                result["how"] = res["how"]
                n = len(res["listings"]) if res["listings"] is not None else len(res["lines"])
                mem = st.setdefault("m", {}).setdefault(res["method"], {})
                last_n = mem.get("n", 0)
                if res["how"] != "feed" and res["listings"] is None and len(res["lines"]) < THIN_LINES:
                    result.update(status="thin", reason="thin page: probably not reading listings")
                elif res["listings"] is None and last_n >= 20 and n < 0.25 * last_n \
                        and st.get("shrink_streak", 0) < 3:
                    st["shrink_streak"] = st.get("shrink_streak", 0) + 1
                    res, err = None, f"page shrank from {last_n} to {n} lines"
                else:
                    st["shrink_streak"] = 0
                if res is not None and res.get("note"):
                    result["reason"] = res["note"]

            if res is None:
                result.update(status="fail", reason=err)
                stats["checks_failed"] += 1
                st["fail_streak"] = st.get("fail_streak", 0) + 1
                st["last_error"] = err
                if st["fail_streak"] == fail_after and not report_mode:
                    tg.send(f"⚠️ {a(url, name)} has failed {fail_after} checks in a row\n"
                            f"Reason: {esc(err)}\n\nI'll keep retrying and tell you when it recovers.",
                            loud=False)
                save_state(state)
                continue

            stats["checks_ok"] += 1
            if st.get("fail_streak", 0) >= fail_after and not report_mode:
                tg.send(f"✅ {a(url, name)} is working again.", loud=False)
            st["fail_streak"] = 0
            st["last_error"] = None if result["status"] == "ok" else result["reason"]
            st["last_ok"] = now.isoformat(timespec="minutes")
            st["method"] = res["method"]
            mem = st["m"][res["method"]]
            first_time = "seen" not in mem
            lines, links, listings = res["lines"], res["links"], res["listings"]
            prev_n = mem.get("n", 0)
            past = set(mem.get("past", []))
            mem["n"] = len(listings) if listings is not None else len(lines)
            seen = set(mem.get("seen", []))
            seen_links = set(mem.get("links", []))

            if site.get("apply") and listings and res["how"] == "feed":
                form.listings = listings

            # --- what's live now (for the report)
            if report_mode:
                items = [dict(r, text=with_hints(site, r["text"])) for r in current_items(site, res, m)]
                in_area = [r for r in items if m.classify(r["text"]) == "area"]
                result["area_n"] = len(in_area)
                result["boujee"] = [r for r in in_area if judge(r, r["text"], site) == "boujee"]

            # --- new since last time
            if listings is not None:
                keys = [r["key"] for r in listings]
                if not first_time and not report_mode:
                    new = [r for r in listings if r["key"] not in seen]
                    if new:
                        stats["new_by_site"][name] = stats["new_by_site"].get(name, 0) + len(new)
                    pdfs_done = 0
                    for rec in new:
                        text = with_hints(site, rec["text"])
                        kind = m.classify(text)
                        if kind is None and site.get("hints") and text == rec["text"]:
                            kind = "area"     # new building not in hints: borough unknown, tell me anyway
                            rec = dict(rec, address=rec.get("address") or "borough unknown")
                        gkey = (site.get("feed") or {}).get("type", "") + ":" + rec["key"]
                        if kind in ("other_borough", "skip", None) or gkey in alerted:
                            continue
                        # Pronto: a building going from "units available" to "waitlist only" isn't news
                        if rec["key"].endswith(":wl") and rec["key"][:-3] + ":open" in seen | past:
                            continue
                        alerted.add(gkey)
                        rec = dict(rec, relisted=rec["key"] in past)
                        kind = judge(rec, text, site)
                        # Amenities are often only in the PDF ad
                        if kind == "area" and is_pdf(rec.get("link", "")) \
                                and pdfs_done < MAX_PDFS_PER_SITE:
                            pdfs_done += 1
                            try:
                                pt = fetcher.get_pdf_text(rec["link"])
                                stats["pdfs_scanned"] += 1
                                kind = judge(rec, text, site, pt[:6000])
                            except Exception as e:
                                print(f"[{name}] PDF failed: {type(e).__name__}")
                        site_alert(kind, rec, site)
                mem["seen"] = (mem.get("seen", []) + [k for k in keys if k not in seen])[-MAX_SEEN:]
                mem["links"] = []
                forget_gone(mem, set(keys), prev_n, True, now, relist_days)
            else:
                if not first_time and not report_mode:
                    new_pdfs = [u for u in links if is_pdf(u) and u not in seen_links][:MAX_PDFS_PER_SITE]
                    blocks = new_blocks(lines, seen)
                    if blocks:
                        stats["new_by_site"][name] = stats["new_by_site"].get(name, 0) + len(blocks)
                    for new_text, ctx in blocks:
                        kind = m.classify(new_text) or m.classify(ctx)
                        if kind in ("other_borough", "skip", None):
                            continue
                        own = links_for(new_text, links)
                        if own and all(u in new_pdfs for u in own):
                            continue      # just a new PDF link; the PDF scan below covers it
                        rec = listing_from_text(new_text if find_address(new_text) else ctx, links, m,
                                                link=best_link(links_for(ctx, links)))
                        if not (rec["address"] or rec["size"] or rec["rent"]):
                            rec["snippet"] = " ".join(ctx.split("\n"))
                        rec["relisted"] = any(h(l) in past for l in new_text.split("\n"))
                        kind = judge(rec, ctx, site)
                        site_alert(kind, rec, site)
                    for pdf in new_pdfs:
                        try:
                            text = fetcher.get_pdf_text(pdf)
                            stats["pdfs_scanned"] += 1
                        except Exception as e:
                            print(f"[{name}] PDF failed: {type(e).__name__}")
                            continue
                        if m.classify(text) != "area":
                            continue
                        label = links.get(pdf) or Path(urlparse(pdf).path).name
                        rec = listing_from_text(text[:3000], {}, m, title=label, link=pdf)
                        kind = judge(rec, text[:6000], site)
                        site_alert(kind, rec, site, pdf=True)
                mem["seen"] = (mem.get("seen", []) + [h(l) for l in lines if h(l) not in seen])[-MAX_SEEN:]
                mem["links"] = (mem.get("links", []) + [u for u in links if u not in seen_links])[-MAX_SEEN:]
                forget_gone(mem, {h(l) for l in lines}, prev_n, False, now, relist_days)
            # forget memories of methods this site no longer uses (keep current + one fallback)
            if len(st["m"]) > 2:
                for k in [k for k in st["m"] if k != res["method"]][:-1]:
                    st["m"].pop(k)
            save_state(state)   # save as we go, so a crash doesn't repeat alerts
        form.finish(started)
    finally:
        form.close()
        fetcher.close()

    if report_mode:
        tg.send(build_report(results, "First check: what's posted right now",
                             "From now on you only hear about NEW listings."), loud=False)
        state["last_report"] = now.isoformat(timespec="minutes")
        state["last_heartbeat"] = now.date().isoformat()   # the report is today's check-in

    # --- Daily check-in
    today = now.date().isoformat()
    if now.hour >= int(cfg.get("heartbeat_hour", 9)) and state.get("last_heartbeat") != today \
            and not report_mode:
        by_name = {s["name"]: s for s in sites}
        broken = [f"• {a(by_name[n]['url'], n)}: {esc(s.get('last_error'))}"
                  for n, s in state["sites"].items() if n in by_name and s.get("last_error")]
        busy = sorted(stats["new_by_site"].items(), key=lambda kv: -kv[1])[:6]
        msg = (f"💓 <b>Daily check-in: watcher is running</b>\n"
               f"Since {esc(stats['since'][:16].replace('T', ' '))}:\n"
               f"• {stats['runs']} runs, {stats['checks_ok']} site checks OK, "
               f"{stats['checks_failed']} failed\n"
               f"• 🏙 {stats['boujee']} boujee alerts · 📍 {stats['area']} other area alerts\n"
               f"• {stats['pdfs_scanned']} new PDFs scanned\n")
        if busy:
            msg += "• Most page changes: " + ", ".join(
                f"{a(by_name[n]['url'], n) if n in by_name else esc(n)} ({c})" for n, c in busy) + "\n"
        msg += ("\n⚠️ <b>Sites with problems</b>\n" + "\n".join(broken)) if broken \
            else "\nAll sites OK ✅"
        tg.send(msg, loud=False)
        state["last_heartbeat"] = today
        state["stats"] = {"since": now.isoformat(timespec="minutes")}

    save_state(state)
    print(f"Done. {len(sites)} sites, {tg.sent} Telegram messages sent, "
          f"{bj.lookups} building lookups, "
          f"{form.checks} form checks ({form.n} units on it).")
    for r in results:
        print(f"  {r['site']['name']:32} {r['status']:5} {r['how']:8} {r['reason']}")


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception:
        print(redact(traceback.format_exc()))
        sys.exit(1)
