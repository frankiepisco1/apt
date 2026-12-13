# NYC Re-Rental Watcher

Checks ~35 affordable re-rental sites from HPD's list every 15 minutes and sends you a Telegram alert when something new shows up:

- 🔥 **Loud alert**: new listing text or a new PDF mentions a vision/hearing unit (outside the Bronx, Queens and Staten Island)
- 📍 **Silent alert**: new listing in Brooklyn or Manhattan without vision/hearing wording (the set-aside details are often only in the full listing)
- ⚠️ **Site broken**: a site fails 3 checks in a row (and ✅ when it recovers)
- 💓 **Daily check-in** after 9am NYC time: runs, checks, alerts and any failing sites. **If this stops arriving, something is wrong.**

Cost: $0 (public GitHub repo + Telegram).

---

## Setup (about 10 minutes)

### 1. Make a Telegram bot
1. In Telegram, open **@BotFather** and send `/newbot`.
2. Pick any name and username (for example `my_nyc_rerental_bot`).
3. BotFather replies with a **token** like `7412345678:AAH...`. Keep it private.
4. Open your new bot and tap **Start**. You must do this or it can't message you.

### 2. Put this code on GitHub
1. Create a **public** repository, for example `nyc-rerental-watcher`.
   Public repos get unlimited free Actions minutes. A private repo would use up the free 2,000 minutes in about a week at this schedule.
   The only things visible publicly are the code and a file of fingerprints of listing text. Your bot token stays secret.
2. Upload all of these files, including the `.github/workflows/watch.yml` folder.

### 3. Add the bot token as a secret
Repo → **Settings → Secrets and variables → Actions → New repository secret**
- Name: `TELEGRAM_BOT_TOKEN`
- Value: the token from BotFather

### 4. Start it
Repo → **Actions** tab → enable workflows if asked → **Re-rental watcher** → **Run workflow**.

On the first run you'll get:
1. "✅ Connected!"
2. "📋 First check done": every site with ✓ (working) or ❌ (failed), plus any vision/hearing units **already posted right now**. Check those today; they're live.

To see what an alert looks like, run the workflow again with mode **test**.

After that it runs on its own every 15 minutes. GitHub sometimes starts scheduled runs 5–15 minutes late.

---

## Changing things
- **Keywords, neighborhoods, alert loudness:** `config.yaml`
  (`area_alerts: loud | silent | digest`)
- **Add/remove sites:** `sites.yaml` (`enabled: false` to skip one; `js: true` for sites built with JavaScript)
- **Check frequency:** the `cron` line in `.github/workflows/watch.yml`

## Not covered (bot-protected, so use their own free alerts)
- **StreetEasy:** saved search → filter "Income-restricted", Brooklyn + Manhattan → instant alerts in the app
- **AffordableHousing.com:** saved search email alerts
- **Housing Connect:** lotteries (not first-come); turn on alerts in your profile and mark the vision/hearing disability in Household Members

## If something breaks
- GitHub emails you if a run fails outright.
- A site that fails over and over probably changed its layout or blocks bots. Try `js: true` for it, or set `enabled: false`.
- The watcher remembers what it has seen in `state/state.json`. Delete a site's entry there to re-baseline it.
