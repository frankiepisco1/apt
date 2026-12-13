#!/usr/bin/env python3
"""
NYC affordable re-rental watcher.

Every run (GitHub Actions, every ~15 min):
  1. Opens each site in sites.yaml and pulls out its text and links.
  2. Compares with what it has seen before (state/state.json).
  3. New text that mentions vision/hearing units  -> loud Telegram alert.
     New text in Brooklyn/Manhattan               -> silent alert (configurable).
     New PDF links are downloaded and scanned the same way.
  4. Tracks failures per site and alerts if a site keeps failing.
  5. Sends a daily heartbeat summary so you know it's alive.

Env vars:
  TELEGRAM_BOT_TOKEN  (required unless DRY_RUN=1)
  TELEGRAM_CHAT_ID    (optional; found automatically on first run)
  MODE                normal | test | baseline-report   (default normal)
  DRY_RUN=1           print messages instead of sending them
"""
from __future__ import annotations

import hashlib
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

ROOT = Path(__file__).resolve().parent
STATE_FILE = ROOT / "state" / "state.json"
MAX_SEEN = 8000            # remembered lines per site
MAX_PDFS_PER_SITE = 6      # new PDFs scanned per site per run
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
BLOCK_SIGNS = re.compile(r"access denied|attention required|verify you are (a )?human|"
                         r"captcha|are you a robot|request blocked|403 forbidden", re.I)
NOISE = re.compile(r"©|copyright|all rights reserved|cookie|privacy policy|skip to (main )?content", re.I)

DRY_RUN = os.environ.get("DRY_RUN") == "1"
MODE = os.environ.get("MODE", "normal").strip() or "normal"


# ----------------------------------------------------------------- helpers
def load_yaml(name):
    with open(ROOT / name, encoding="utf-8") as f:
        return yaml.safe_load(f)


def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {}


def save_state(state):
    STATE_FILE.parent.mkdir(exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=1, sort_keys=True), encoding="utf-8")


def h(text):
    return hashlib.sha1(text.lower().encode()).hexdigest()[:14]


def word_regex(words):
    parts = [re.escape(w.lower()) for w in words if str(w).strip()]
    if not parts:
        return re.compile(r"(?!x)x")
    return re.compile(r"(?<![a-z0-9])(" + "|".join(parts) + r")(?![a-z0-9])", re.I)


class Matcher:
    def __init__(self, cfg):
        self.hot = word_regex(cfg.get("hot_keywords", []))
        self.acc = word_regex(cfg.get("accessible_keywords", []))
        self.area = word_regex(cfg.get("boroughs", []) + cfg.get("neighborhoods", []))
        self.zip = re.compile(cfg.get("zip_regex") or r"(?!x)x")
        self.other = word_regex(cfg.get("other_boroughs", []))

    def classify(self, text):
        """Return 'hot', 'area', 'other_borough' or None."""
        in_area = bool(self.area.search(text) or self.zip.search(text))
        elsewhere = bool(self.other.search(text)) and not in_area
        if elsewhere:
            return "other_borough"
        if self.hot.search(text):
            return "hot"
        if in_area:
            return "area"
        return None

    def tags(self, text):
        found = {m.group(0).lower() for r in (self.hot, self.acc) for m in r.finditer(text)}
        return ", ".join(sorted(found))


# ----------------------------------------------------------------- telegram
class Telegram:
    def __init__(self, token, chat_id):
        self.token, self.chat_id = token, chat_id
        self.sent = 0

    def send(self, text, loud=True):
        chunks = [text[i:i + 3900] for i in range(0, len(text), 3900)] or [""]
        for chunk in chunks:
            if DRY_RUN:
                print(("\n🔔 LOUD" if loud else "\n🔕 SILENT") + " ----------------\n" + chunk)
                continue
            r = requests.post(
                f"https://api.telegram.org/bot{self.token}/sendMessage",
                json={"chat_id": self.chat_id, "text": chunk,
                      "disable_web_page_preview": True,
                      "disable_notification": not loud},
                timeout=30)
            if r.status_code == 429:
                time.sleep(int(r.json().get("parameters", {}).get("retry_after", 5)) + 1)
                r = requests.post(r.request.url, data=r.request.body,
                                  headers={"Content-Type": "application/json"}, timeout=30)
            if not r.ok:
                raise RuntimeError(f"Telegram send failed: {r.status_code} {r.text[:300]}")
            self.sent += 1
            time.sleep(0.4)


def find_chat_id(token):
    r = requests.get(f"https://api.telegram.org/bot{token}/getUpdates", timeout=30)
    r.raise_for_status()
    for upd in reversed(r.json().get("result", [])):
        msg = upd.get("message") or upd.get("edited_message") or {}
        chat = msg.get("chat") or {}
        if chat.get("id"):
            return chat["id"]
    return None


# ----------------------------------------------------------------- fetching
class Fetcher:
    def __init__(self):
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": UA,
                               "Accept-Language": "en-US,en;q=0.9",
                               "Accept": "text/html,application/xhtml+xml,*/*;q=0.8"})
        self._pw = self._browser = None

    def _browser_get(self, url):
        if self._browser is None:
            from playwright.sync_api import sync_playwright
            self._pw = sync_playwright().start()
            self._browser = self._pw.chromium.launch()
        ctx = self._browser.new_context(user_agent=UA, locale="en-US")
        page = ctx.new_page()
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
            try:
                page.wait_for_load_state("networkidle", timeout=15000)
            except Exception:
                pass
            page.wait_for_timeout(2500)
            return page.content()
        finally:
            ctx.close()

    def get_html(self, site):
        """Return (html, error). Tries plain HTTP first, then a headless browser."""
        err = None
        if not site.get("js"):
            try:
                r = self.s.get(site["url"], timeout=30)
                if r.ok and not looks_blocked(r.text):
                    if len(page_lines(r.text)[0]) >= 8:
                        return r.text, None
                    err = "page had almost no text (may need JavaScript)"
                else:
                    err = f"HTTP {r.status_code}" + (" (blocked)" if looks_blocked(r.text) else "")
            except Exception as e:
                err = type(e).__name__ + ": " + str(e)[:120]
        if os.environ.get("NO_BROWSER") == "1":
            return None, err or "browser disabled"
        try:
            html = self._browser_get(site["url"])
            if looks_blocked(html) and len(page_lines(html)[0]) < 30:
                return None, "blocked by the site (bot check)"
            return html, None
        except Exception as e:
            return None, (err + "; " if err else "") + "browser: " + type(e).__name__ + ": " + str(e)[:120]

    def get_pdf_text(self, url):
        r = self.s.get(url, timeout=45)
        r.raise_for_status()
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
    head = html[:20000]
    return bool(BLOCK_SIGNS.search(head)) and len(html) < 60000


def page_lines(html, base_url=""):
    """Visible text lines and links of a page."""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg", "iframe", "nav", "footer", "head"]):
        tag.decompose()
    links = {}
    for a in soup.find_all("a", href=True):
        href = urljoin(base_url, a["href"].strip())
        if href.startswith(("http://", "https://")):
            text = " ".join(a.get_text(" ").split())
            links[href] = text
    lines, seen = [], set()
    for raw in soup.get_text("\n").split("\n"):
        line = " ".join(raw.split())
        if len(line) < 3 or NOISE.search(line):
            continue
        key = line.lower()
        if key in seen:
            continue
        seen.add(key)
        lines.append(line)
    return lines, links


def is_pdf(url):
    return urlparse(url).path.lower().endswith(".pdf")


# ----------------------------------------------------------------- diffing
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
        # Split a block into separate listings wherever a new street address starts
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


ADDRESS = re.compile(
    r"^\s*\d+[\-\d]*[a-z]?\s+([nsew]\.?\s+|east\s+|west\s+|north\s+|south\s+)?[\w.'\s]{1,40}?\b"
    r"(st|street|ave|avenue|pl|place|rd|road|blvd|boulevard|dr|drive|ct|court|ter|terrace|"
    r"pkwy|parkway|way|sq|square|broadway|concourse|lane|ln|plaza|walk|row)\b\.?", re.I)


def links_for(text, links):
    """Links whose anchor text appears in this block."""
    found = []
    low = text.lower()
    for href, anchor in links.items():
        if anchor and len(anchor) >= 4 and anchor.lower() in low and href not in found:
            found.append(href)
    return found[:3]


def clip(text, n=700):
    return text if len(text) <= n else text[:n].rsplit(" ", 1)[0] + " …"


# ----------------------------------------------------------------- main
def main():
    cfg, sites_cfg = load_yaml("config.yaml"), load_yaml("sites.yaml")
    sites = [s for s in sites_cfg["sites"] if s.get("enabled", True)]
    m = Matcher(cfg)
    state = load_state()
    state.setdefault("sites", {})
    tz = ZoneInfo(cfg.get("timezone", "America/New_York"))
    now = datetime.now(tz)

    # --- Telegram setup
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip() or state.get("chat_id")
    if not DRY_RUN:
        if not token:
            sys.exit("Missing TELEGRAM_BOT_TOKEN secret. See README step 2.")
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
                "✅ Connected! Your NYC re-rental watcher will message you here.\n"
                "The first full check is running now; you'll get a report when it's done.")
    tg = Telegram(token, chat_id)

    if MODE == "test":
        tg.send("🔥 TEST ALERT: VISION/HEARING match: Example Management\n\n"
                "123 Example St, Brooklyn, NY 11216\n1BR · Hearing/Vision set-aside · $1,450/mo\n\n"
                "🔗 https://example.com/listing\n\n"
                "This is what a real alert will look like. Nothing to do.")
        return

    stats = state.setdefault("stats", {})
    stats.setdefault("since", now.isoformat(timespec="minutes"))
    for k in ("runs", "checks_ok", "checks_failed", "hot", "area", "pdfs_scanned"):
        stats.setdefault(k, 0)
    stats.setdefault("new_by_site", {})
    stats["runs"] += 1

    fetcher = Fetcher()
    baseline_report = []
    fail_after = int(cfg.get("failure_alert_after", 3))
    area_mode = str(cfg.get("area_alerts", "silent")).lower()

    try:
        for site in sites:
            name, url = site["name"], site["url"]
            st = state["sites"].setdefault(name, {})
            first_time = "seen" not in st
            html, err = fetcher.get_html(site)
            lines, links = page_lines(html, url) if html else ([], {})

            # Page that suddenly lost most of its text = probably broken/redesigned
            last_n = st.get("last_line_count", 0)
            if html and last_n >= 20 and len(lines) < 0.25 * last_n:
                st["shrink_streak"] = st.get("shrink_streak", 0) + 1
                if st["shrink_streak"] < 4:
                    html, err = None, f"page shrank from {last_n} to {len(lines)} lines"
            else:
                st["shrink_streak"] = 0

            if not html:
                stats["checks_failed"] += 1
                st["fail_streak"] = st.get("fail_streak", 0) + 1
                st["last_error"] = err
                if first_time and st["fail_streak"] == 1:
                    baseline_report.append(f"❌ {name}: {err}")
                elif st["fail_streak"] == fail_after:
                    tg.send(f"⚠️ {name} check failing ({fail_after} times in a row)\n"
                            f"Reason: {err}\n{url}\n\n"
                            "I'll keep retrying and tell you when it recovers.", loud=False)
                continue

            stats["checks_ok"] += 1
            if st.get("fail_streak", 0) >= fail_after and not first_time:
                tg.send(f"✅ {name} is working again.", loud=False)
            st["fail_streak"] = 0
            st["last_error"] = None
            st["last_ok"] = now.isoformat(timespec="minutes")
            st["last_line_count"] = len(lines)

            seen = set(st.get("seen", []))
            seen_links = set(st.get("links", []))

            if first_time:
                # Baseline: remember everything, report what's live right now.
                hot_now = [l for l in lines if m.classify(l) == "hot"]
                area_now = [l for l in lines if m.classify(l) == "area"]
                line = f"✓ {name}: {len(lines)} lines read"
                if hot_now:
                    line += f", {len(hot_now)} vision/hearing mention(s)"
                if area_now:
                    line += f", {len(area_now)} Bklyn/Manh mention(s)"
                baseline_report.append(line)
                for l in hot_now[:3]:
                    baseline_report.append(f"     🔥 {clip(l, 160)}")
                st["seen"] = [h(l) for l in lines][-MAX_SEEN:]
                st["links"] = list(links)[-MAX_SEEN:]
                continue

            new_pdfs = [u for u in links if is_pdf(u) and u not in seen_links][:MAX_PDFS_PER_SITE]
            blocks = new_blocks(lines, seen)
            if blocks:
                stats["new_by_site"][name] = stats["new_by_site"].get(name, 0) + len(blocks)
            for new_text, ctx in blocks:
                kind = m.classify(ctx) if m.classify(new_text) is None else m.classify(new_text)
                if kind == "other_borough" or kind is None:
                    continue
                own = links_for(new_text, links)
                if own and all(u in new_pdfs for u in own):
                    continue          # it's just a new PDF link; the PDF scan below covers it
                urls = links_for(ctx, links)
                tags = m.tags(ctx)
                if kind == "hot":
                    stats["hot"] += 1
                    msg = f"🔥 VISION/HEARING match: {name}\n\n{clip(ctx)}\n"
                    loud = True
                else:
                    stats["area"] += 1
                    if area_mode == "digest":
                        continue
                    msg = f"📍 New listing text in your area: {name}\n\n{clip(ctx)}\n"
                    loud = area_mode == "loud"
                if tags:
                    msg += f"\nKeywords: {tags}"
                for u in urls:
                    msg += f"\n🔗 {u}"
                msg += f"\n\nPage: {url}\n⏰ Seen {now:%a %b %d, %I:%M %p}"
                tg.send(msg, loud=loud)

            # New PDF links: download and scan
            for pdf in new_pdfs:
                try:
                    text = fetcher.get_pdf_text(pdf)
                    stats["pdfs_scanned"] += 1
                except Exception as e:
                    print(f"[{name}] PDF failed {pdf}: {e}")
                    continue
                kind = m.classify(text)
                label = links.get(pdf) or Path(urlparse(pdf).path).name
                if kind == "hot":
                    stats["hot"] += 1
                    snippet = next((l for l in text.splitlines() if m.hot.search(l)), "")
                    tg.send(f"🔥 VISION/HEARING match in a new PDF: {name}\n\n"
                            f"{label}\n“{clip(snippet, 200)}”\n\n🔗 {pdf}", loud=True)
                elif kind == "area" and area_mode != "digest":
                    stats["area"] += 1
                    tg.send(f"📍 New PDF listing in your area: {name}\n\n{label}\n🔗 {pdf}",
                            loud=area_mode == "loud")

            st["seen"] = (st.get("seen", []) + [h(l) for l in lines if h(l) not in seen])[-MAX_SEEN:]
            st["links"] = (st.get("links", []) + [u for u in links if u not in seen_links])[-MAX_SEEN:]
            save_state(state)   # save as we go, so a crash doesn't repeat alerts
    finally:
        fetcher.close()

    if baseline_report:
        ok = sum(1 for l in baseline_report if l.startswith("✓"))
        bad = sum(1 for l in baseline_report if l.startswith("❌"))
        tg.send("📋 First check done: what's posted right now\n"
                f"{ok} sites read, {bad} failed. From now on you only hear about NEW listings.\n\n"
                + "\n".join(baseline_report), loud=False)

    # --- Daily heartbeat
    today = now.date().isoformat()
    if now.hour >= int(cfg.get("heartbeat_hour", 9)) and state.get("last_heartbeat") != today \
            and not baseline_report:
        broken = [f"   • {n}: {s.get('last_error')}" for n, s in state["sites"].items()
                  if s.get("fail_streak", 0) >= fail_after
                  and any(x["name"] == n for x in sites)]
        busy = sorted(stats["new_by_site"].items(), key=lambda kv: -kv[1])[:6]
        msg = (f"💓 Daily check-in: watcher is running\n"
               f"Since {stats['since'][:16].replace('T', ' ')}:\n"
               f"• {stats['runs']} runs, {stats['checks_ok']} site checks OK, "
               f"{stats['checks_failed']} failed\n"
               f"• 🔥 {stats['hot']} vision/hearing alerts · 📍 {stats['area']} area alerts\n"
               f"• {stats['pdfs_scanned']} new PDFs scanned\n")
        if busy:
            msg += "• Most page changes: " + ", ".join(f"{n} ({c})" for n, c in busy) + "\n"
        msg += ("\n⚠️ Sites currently failing:\n" + "\n".join(broken)) if broken \
            else "\nAll sites OK ✅"
        tg.send(msg, loud=False)
        state["last_heartbeat"] = today
        state["stats"] = {"since": now.isoformat(timespec="minutes")}

    save_state(state)
    print(f"Done. {len(sites)} sites, {tg.sent} Telegram messages sent.")


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception:
        traceback.print_exc()
        sys.exit(1)
