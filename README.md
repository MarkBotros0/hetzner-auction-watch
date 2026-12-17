# Hetzner auction watch

Checks the Hetzner Server Auction every 10 seconds: a once-a-minute cron job on the devbox (the
Hetzner server itself) runs `watch.py` six times a minute, and it sends a phone
notification (via ntfy) only when a new upgrade over the current server shows
up, or the same server as the current one is listed for less than you pay.
Once a day at 12:00 Cairo time (`REPORT_HOUR`) it also sends a **silent** note (ntfy `min` priority: no sound,
vibration or pop-up) with the closest match: the top upgrade, or else the
cheapest near-miss and the rule it failed. Each run's report is appended to
`~/logs/hetzner-watch.log`. Tapping a notification opens the
auction filtered to that one server (`https://www.hetzner.com/sb/?freetext=<Id>`).

It is read-only: it never buys, reserves, cancels or logs in.

## Current server

Server Auction, bought 2026-12-17: Intel Core i5-13500
(14C/20T, PassMark ~31,500), 64 GB DDR4 (2× 32 GB, no ECC), 2× 512 GB
M.2 NVMe SSD, NBG1 (Nuremberg, Germany). $64.90/mo excl. VAT incl. IPv4 (€57.70)
= $77.23/mo incl. 19% VAT. About 22% faster than the laptop (i7-13700H, PassMark ~25,800).
It replaced another i5-13500 (#3133036, 64 GB, 2 TB + 2× 512 GB NVMe, HEL1-DC8, $73.90/mo),
which replaced a Ryzen 9 3900 (64 GB ECC, 2× 512 GB NVMe, HEL1, $67.90/mo), which
replaced a Ryzen 7 PRO 1700X (FSN1, $61.90/mo).

## What counts as an upgrade

The goal is any upgrade over the i5-13500, however small. A server matches when it has:

- a CPU faster than the i5-13500 (PassMark above ~31,500), by any margin; slower ones (old i7/Xeon E3/E-2xxx/Ryzen 5 3600/Ryzen 7 1700X etc.) are skipped
- 64 GB+ RAM, 2+ NVMe SSDs of any size (SATA SSDs and HDDs don't count)
- no setup fee, total ≤ $75/month excl. VAT including the IPv4 address

You're also alerted when the **same server as yours** (i5-13500, 64 GB+ RAM,
2+ NVMe SSDs of 512 GB+, no setup fee) is
listed for less than $64.90/mo.

**Prices:** the auction list shows prices excl. VAT and already including
IPv4; the order page adds 19% VAT. Everything the watcher shows is USD excl.
VAT (EUR in brackets), plus the difference vs. the current $64.90 (e.g. "+$6.40/mo").

Every run also returns a table of the top 5 compatible upgrades, with speed
vs. the i5-13500 and the price difference. When there is no upgrade, it shows the cheapest near-miss (a server
that fails just one rule) and why it failed.

## Setup

It ran on Vercel (`app.py`, called every minute by cron-job.org) until
2026-11-07, when that used up the Vercel free quota. It now runs from the
devbox's crontab; `app.py` and the Vercel project are kept but no longer called.

1. **Phone alerts.** Install the free **ntfy** app (iOS / Android), tap **+**
   and subscribe to a hard-to-guess topic, for example
   `hetzner-watch-7185a65316c3` (an example, not the real one). Anyone who knows
   the name can read it, so keep it private.

2. **Settings.** `~/.config/devbox-crons/hetzner-auction-watch.env` (mode 600):
   - `NTFY_TOPIC`: your ntfy topic name
   - `REDIS_ADDR=127.0.0.1:6390`: the local Redis that keeps already-notified
     servers, a Docker container started once with
     `docker run -d --name hetzner-watch-redis --restart unless-stopped -p 127.0.0.1:6390:6379 -v hetzner-watch-redis:/data redis:7-alpine redis-server --appendonly yes --save 60 1`.
     `watch.py` speaks the Redis protocol itself, so no pip package is needed.
   - `KV_REST_API_URL` / `KV_REST_API_TOKEN` (optional, used only when `REDIS_ADDR` is
     unset): the Upstash Redis store the Vercel deploy used until 2026-12-12; now commented out.
   - With neither, state lives in `state.json` (gitignored), and the first run may
     re-send alerts already sent.

3. **Runner.** `~/.config/devbox-crons/hetzner-check.sh` loads that file and runs
   `python3 -I watch.py` in this folder six times, 10 s apart (skipping a slot if the
   previous check is still running), and `crontab -e` calls it every minute:

   ```
   * * * * * /home/mark/.config/devbox-crons/hetzner-check.sh >> /home/mark/logs/hetzner-watch.log 2>&1
   ```

   A nightly crontab line trims the log to its last 120,000 lines (about a day).

To test by hand: `python3 watch.py` for one check (it only prints the
notification unless `NTFY_TOPIC` is set).

## Good to know

- If the auction feed can't be fetched, the run stays silent: it logs
  "Check failed" with the error and exits with status 1; the next check tries again.
- Already-notified servers are stored in Redis (key `hetzner-auction-watch:state`;
  `docker exec hetzner-watch-redis redis-cli GET hetzner-auction-watch:state` shows it);
  you get an alert again only if one gets $3+ cheaper. Delete the key to be
  alerted about everything again.
- The daily note is sent by the first successful run at or after 12:00 Cairo
  time, so a missed run only delays it by a few seconds. If ntfy refuses it (e.g.
  `429` when its rate limit is hit), the failure is logged and the day is marked
  done, so it isn't retried every minute.
- If a server with a CPU the script doesn't know fits the other rules, it's
  listed under "Unrecognised CPUs" in the report. Add it to `CPUS` in
  `watch.py` with its PassMark score to include it.
- Each notification shows the new upgrade(s) or cheaper i5-13500 with their details. When nothing
  fits, the report shows the cheapest near-miss and the rule it failed.
- Hetzner bills hourly, so when an upgrade shows up you can order the new one,
  migrate, then cancel the old one. Price drops are shown with their exact
  time in `TIMEZONE` (Africa/Cairo); the feed doesn't say how much a drop will be.
- To change the rules (budget, RAM, etc.) edit the settings at the top of `watch.py`
  and save; the next cron run (within a minute) uses it. Commit and push to keep it.
- To stop: comment out the `hetzner-check.sh` line with `crontab -e`.
