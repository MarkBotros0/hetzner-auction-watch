#!/usr/bin/env python3
"""Hetzner Server Auction watcher.

Goal: find a clear UPGRADE over the current server (see CURRENT SERVER below).
Exposed on Vercel by app.py (GET /api/check), called every minute by cron-job.org;
`python watch.py` runs one check locally.
Fetches the public auction feed, keeps servers that fit the upgrade rules below,
returns a report of the top upgrades every time, and sends a phone
notification (ntfy.sh) only when a NEW upgrade shows
up, or the same server as the current one is listed for less than you pay.
Once a day at 12:00 (TIMEZONE) it also sends a silent note (no sound or pop-up) with the
closest match. Tapping a notification opens the auction filtered to that server.

Read-only: it only reads the public feed. It never buys, reserves, cancels or
logs in - ordering, migrating and cancelling are always done by hand.
"""
import datetime as dt
import json
import os
import re
import socket
import sys
import time
import urllib.parse
import urllib.request
import zoneinfo

# ---------------------------------------------------------------- settings
FEED_URL = "https://www.hetzner.com/_resources/app/data/app/live_data_sb.json"
AUCTION_URL = "https://www.hetzner.com/sb/"
# Already-notified servers are kept in Redis: a local server at REDIS_ADDR
# ("host:port", the devbox's hetzner-watch-redis Docker container), else Upstash
# Redis over REST (KV_REST_API_*, used by the old Vercel deploy), else a local file.
STATE_FILE = "state.json"
STATE_KEY = "hetzner-auction-watch:state"
REDIS_ADDR = os.environ.get("REDIS_ADDR")
REDIS_URL = os.environ.get("KV_REST_API_URL") or os.environ.get("UPSTASH_REDIS_REST_URL")
REDIS_TOKEN = os.environ.get("KV_REST_API_TOKEN") or os.environ.get("UPSTASH_REDIS_REST_TOKEN")

# ---- CURRENT SERVER (Server Auction #3133036, bought 2026-12-14 from the Hetzner auction)
# Intel Core i5-13500 (14C/20T, PassMark ~31,500), 64 GB DDR4 (2× 32 GB, no ECC),
# 1× 2 TB + 2× 512 GB M.2 NVMe SSD, 1 Gbit RealTek NIC, HEL1-DC8.
# $73.90/mo excl. VAT incl. IPv4 (€65.70) = $87.94/mo incl. 19% VAT.
# About 22% faster than the laptop (i7-13700H, PassMark ~25,800).
# It replaced a Ryzen 9 3900 (64 GB ECC, 2× 512 GB NVMe, HEL1, $67.90/mo).
CURRENT_CPU = "Intel Core i5-13500"
CURRENT_SHORT = "i5-13500"
CURRENT_PASSMARK = 31500
CURRENT_CT = "14/20"       # cores/threads
CURRENT_RAM = "64 GB"
CURRENT_RAM_TYPE = "DDR4"
CURRENT_RAM_ECC = False
CURRENT_DISKS = "2 TB + 512 GB + 512 GB NVMe"
CURRENT_CITY = "Helsinki"  # HEL1
# Datacenter code prefix -> city, country (shown instead of e.g. "FSN1-DC10")
LOCATIONS = {"FSN": ("Falkenstein", "Germany"), "NBG": ("Nuremberg", "Germany"),
             "HEL": ("Helsinki", "Finland")}
CURRENT_USD = 73.90        # per month excl. VAT, incl. IPv4
# Also alert when the same server (i5-13500, not the 13500T/13500H, 64 GB+ RAM,
# 2+ NVMe SSDs of 512 GB+, no setup fee) is listed for less than CURRENT_USD.
# The extra 2 TB drive is not required.
SAME_CPU = re.compile(r"\bi5-13500(?![\w])")
SAME_MIN_RAM_GB = 64
SAME_MIN_SSD_GB = 512

# ---- Upgrade rules
# Prices: the auction list shows prices excl. VAT and already including IPv4
# (the feed has them as two fields, added up below); the order page adds VAT.
# All prices shown are USD excl. VAT, with EUR in brackets.
VAT_RATE = 0.19
LAPTOP_PASSMARK = 25800    # Intel i7-13700H
MIN_PASSMARK = CURRENT_PASSMARK + 1  # any CPU faster than the i5-13500
MIN_RAM_GB = 64            # no less than the current server
MIN_NVME_COUNT = 2         # NVMe SSDs of any size - SATA SSDs and HDDs don't count
MAX_TOTAL_USD = 84.00      # server + IPv4, per month, excl. VAT (current $73.90 + ~$10)
EUR_TO_USD = 1.115         # only used if the feed has no USD prices
RENOTIFY_DROP_USD = 3.00   # notify again if a known server got this much cheaper
TABLE_ROWS = 5
REPORT_HOUR = 12           # daily silent report: the first run at/after this hour (TIMEZONE)
TIMEZONE = "Africa/Cairo"  # for the daily report and showing when the next price drop happens
NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh")
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()

# Approximate PassMark CPU Marks (multi-thread) and cores/threads.
# Keys are matched as whole words against the lower-cased CPU name, with "PRO" removed.
CPUS = {
    # AMD Ryzen 5
    "ryzen 5 5600": (21500, "6/12"), "ryzen 5 5600x": (21900, "6/12"),
    "ryzen 5 7600": (26800, "6/12"), "ryzen 5 7600x": (28700, "6/12"),
    "ryzen 5 9600": (29000, "6/12"), "ryzen 5 9600x": (30000, "6/12"),
    # AMD Ryzen 7
    "ryzen 7 3700x": (22700, "8/16"), "ryzen 7 3800x": (23700, "8/16"),
    "ryzen 7 5700g": (24500, "8/16"), "ryzen 7 5700x": (26600, "8/16"),
    "ryzen 7 5800x": (28000, "8/16"), "ryzen 7 5800x3d": (27900, "8/16"),
    "ryzen 7 7700": (34500, "8/16"), "ryzen 7 7700x": (36000, "8/16"),
    "ryzen 7 8700ge": (28500, "8/16"), "ryzen 7 8700g": (32000, "8/16"),
    "ryzen 7 9700x": (36500, "8/16"),
    # AMD Ryzen 9
    "ryzen 9 3900": (30500, "12/24"), "ryzen 9 3900x": (32800, "12/24"),
    "ryzen 9 3950x": (39000, "16/32"), "ryzen 9 5900": (36000, "12/24"),
    "ryzen 9 5900x": (39200, "12/24"), "ryzen 9 5950x": (46000, "16/32"),
    "ryzen 9 7900": (48500, "12/24"), "ryzen 9 7900x": (51500, "12/24"),
    "ryzen 9 7900x3d": (50000, "12/24"), "ryzen 9 7950x": (62800, "16/32"),
    "ryzen 9 7950x3d": (62000, "16/32"), "ryzen 9 9900x": (54000, "12/24"),
    "ryzen 9 9950x": (66000, "16/32"),
    # Intel Core
    "i5-12500": (20200, "6/12"), "i5-12600": (21000, "6/12"),
    "i5-12600k": (27600, "10/16"), "i5-13500": (31500, "14/20"),
    "i5-13600": (33000, "14/20"), "i5-13600k": (38000, "14/20"),
    "i5-14500": (33500, "14/20"), "i5-14600": (35000, "14/20"),
    "i7-12700": (31000, "12/20"), "i7-12700k": (34500, "12/20"),
    "i7-13700": (39000, "16/24"), "i7-13700k": (46500, "16/24"),
    "i7-14700": (44000, "20/28"), "i7-14700k": (53000, "20/28"),
    "i9-10900": (20000, "10/20"), "i9-10900k": (23000, "10/20"),
    "i9-11900": (21000, "8/16"), "i9-11900k": (25000, "8/16"),
    "i9-12900": (36500, "16/24"), "i9-12900k": (41500, "16/24"),
    "i9-13900": (47000, "24/32"), "i9-13900k": (59000, "24/32"),
    "i9-14900": (48500, "24/32"), "i9-14900k": (60000, "24/32"),
    # AMD EPYC
    "epyc 7281": (20000, "16/32"), "epyc 7351p": (21500, "16/32"),
    "epyc 7313p": (39000, "16/32"), "epyc 7401p": (29000, "24/48"),
    "epyc 7443p": (58000, "24/48"), "epyc 7502p": (51000, "32/64"),
    "epyc 7543p": (62000, "32/64"), "epyc 9254": (60000, "24/48"),
    "epyc 9354p": (75000, "32/64"), "epyc 4464p": (40000, "12/24"),
    "epyc 4564p": (55000, "16/32"),
    # Intel Xeon (only the fast ones; E3/E5/E-2xxx are excluded below)
    "xeon w-2295": (30000, "18/36"), "xeon gold 5412u": (42000, "24/48"),
}

# Approximate PassMark single-thread ratings for the same CPUs (one core's speed:
# what builds, tests, Node and Python mostly feel). Shown next to the multi-core
# score; the upgrade rule still uses the multi-core score (MIN_PASSMARK).
CPU_SINGLE = {
    "ryzen 5 5600": 3270, "ryzen 5 5600x": 3360, "ryzen 5 7600": 3950, "ryzen 5 7600x": 4150,
    "ryzen 5 9600": 4400, "ryzen 5 9600x": 4500,
    "ryzen 7 3700x": 2650, "ryzen 7 3800x": 2730, "ryzen 7 5700g": 3240, "ryzen 7 5700x": 3330,
    "ryzen 7 5800x": 3450, "ryzen 7 5800x3d": 3220, "ryzen 7 7700": 4000, "ryzen 7 7700x": 4200,
    "ryzen 7 8700ge": 3700, "ryzen 7 8700g": 3900, "ryzen 7 9700x": 4600,
    "ryzen 9 3900": 2640, "ryzen 9 3900x": 2700, "ryzen 9 3950x": 2730, "ryzen 9 5900": 3300,
    "ryzen 9 5900x": 3480, "ryzen 9 5950x": 3480, "ryzen 9 7900": 4000, "ryzen 9 7900x": 4200,
    "ryzen 9 7900x3d": 4100, "ryzen 9 7950x": 4300, "ryzen 9 7950x3d": 4200,
    "ryzen 9 9900x": 4650, "ryzen 9 9950x": 4700,
    "i5-12500": 3500, "i5-12600": 3600, "i5-12600k": 3950, "i5-13500": 3750, "i5-13600": 3850,
    "i5-13600k": 4250, "i5-14500": 3850, "i5-14600": 3950,
    "i7-12700": 3800, "i7-12700k": 4000, "i7-13700": 4000, "i7-13700k": 4400,
    "i7-14700": 4150, "i7-14700k": 4500,
    "i9-10900": 2950, "i9-10900k": 3150, "i9-11900": 3500, "i9-11900k": 3700,
    "i9-12900": 3950, "i9-12900k": 4150, "i9-13900": 4100, "i9-13900k": 4650,
    "i9-14900": 4250, "i9-14900k": 4750,
    "epyc 7281": 1550, "epyc 7351p": 1750, "epyc 7313p": 2650, "epyc 7401p": 1900,
    "epyc 7443p": 2600, "epyc 7502p": 2350, "epyc 7543p": 2650, "epyc 9254": 2900,
    "epyc 9354p": 3100, "epyc 4464p": 3900, "epyc 4564p": 3950,
    "xeon w-2295": 2700, "xeon gold 5412u": 2900,
}
CURRENT_SINGLE = CPU_SINGLE["i5-13500"]

try:
    LOCAL_TZ = zoneinfo.ZoneInfo(TIMEZONE)
    LOCAL_TZ_LABEL = TIMEZONE.split("/")[-1].replace("_", " ")
except zoneinfo.ZoneInfoNotFoundError:  # e.g. Windows without the tzdata package
    LOCAL_TZ, LOCAL_TZ_LABEL = dt.timezone.utc, "UTC"

# CPUs the user explicitly does not want, however cheap (skipped silently).
EXCLUDE = re.compile(
    r"xeon e3|xeon e5|xeon e-2|xeon w-2145|i7-6700|i7-7700|i7-8700|i9-9900|ryzen 5 3600"
    r"|ryzen 7 1700x|ryzen 7 2700",
)


# ----------------------------------------------------------------- helpers
# Notifications contain emoji, which a Windows console code page can't print.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(errors="replace")


def log(msg):
    print(msg, flush=True)


def redis(*command):
    """Run one Redis command, e.g. redis("GET", key): on the local server at REDIS_ADDR
    if set, else through the Upstash Redis REST API."""
    if REDIS_ADDR:
        return local_redis(*command)
    req = urllib.request.Request(
        REDIS_URL, data=json.dumps(command).encode(), method="POST",
        headers={"Authorization": f"Bearer {REDIS_TOKEN}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r)["result"]


def local_redis(*command):
    """Minimal RESP client (no redis-py needed): one command, one string/int/nil reply."""
    host, port = REDIS_ADDR.rsplit(":", 1)
    parts = [str(c).encode() for c in command]
    payload = b"*%d\r\n" % len(parts) + b"".join(b"$%d\r\n%s\r\n" % (len(p), p) for p in parts)
    with socket.create_connection((host, int(port)), timeout=5) as s:
        s.sendall(payload)
        f = s.makefile("rb")
        line = f.readline().rstrip(b"\r\n")
        kind, rest = line[:1], line[1:].decode()
        if kind == b"+":
            return rest
        if kind == b"-":
            raise RuntimeError(f"redis: {rest}")
        if kind == b":":
            return int(rest)
        if kind == b"$":
            n = int(rest)
            return None if n < 0 else f.read(n + 2)[:-2].decode()
        raise RuntimeError(f"redis: unexpected reply {line!r}")


def load_state():
    if REDIS_ADDR or REDIS_URL:
        raw = redis("GET", STATE_KEY)
        state = json.loads(raw) if raw else {}
    else:
        try:
            with open(STATE_FILE) as f:
                state = json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            state = {}
    state.setdefault("notified", {})
    return state


def save_state(state):
    if REDIS_ADDR or REDIS_URL:
        redis("SET", STATE_KEY, json.dumps(state, sort_keys=True))
        return
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2, sort_keys=True)
        f.write("\n")


class ipv4_only:
    """Resolve hosts to IPv4 only inside this block. ntfy.sh counts its free daily
    message quota per IPv6 block, which this server shares with other Hetzner
    hosts that use it up; its own IPv4 address has the quota to itself."""

    def __enter__(self):
        self.orig = socket.getaddrinfo
        socket.getaddrinfo = lambda host, port, family=0, *a, **k: self.orig(
            host, port, socket.AF_INET, *a, **k)

    def __exit__(self, *exc):
        socket.getaddrinfo = self.orig


def notify(title, body, click=AUCTION_URL, priority="high", buttons=()):
    """Tapping the notification opens `click`; `buttons` are (label, url) pairs (max 3)."""
    actions = "; ".join(f"view, {label.replace(',', '')}, {url}" for label, url in buttons[:3])
    if not NTFY_TOPIC:
        log(f"NTFY_TOPIC not set - would have sent:\n{title}\n{body}\n"
            f"[tap: {click}] [buttons: {actions or '-'}]")
        return
    # Title etc. go in the query string so non-ASCII characters (×, €) survive.
    params = {"title": title, "priority": priority, "tags": "computer", "click": click}
    if actions:
        params["actions"] = actions
    req = urllib.request.Request(
        f"{NTFY_SERVER.rstrip('/')}/{NTFY_TOPIC}?" + urllib.parse.urlencode(params),
        data=body.encode("utf-8"),
        method="POST",
    )
    with ipv4_only(), urllib.request.urlopen(req, timeout=20) as r:
        log(f"ntfy: HTTP {r.status}")


def fetch_feed():
    if os.environ.get("FEED_FILE"):  # for local testing
        with open(os.environ["FEED_FILE"]) as f:
            return json.load(f)["server"]
    last_err = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(
                FEED_URL, headers={"User-Agent": "hetzner-auction-watch/1.0"}
            )
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)["server"]
        except Exception as e:  # noqa: BLE001
            last_err = e
            time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"could not fetch feed: {last_err}")


def usd(price_obj):
    """Return a USD amount from {'EUR': x, 'USD': y}, converting if needed."""
    if not price_obj:
        return 0.0
    if price_obj.get("USD") is not None:
        return float(price_obj["USD"])
    return round(float(price_obj.get("EUR", 0)) * EUR_TO_USD, 2)


def eur(price_obj):
    return float((price_obj or {}).get("EUR", 0) or 0)


def norm_cpu(name):
    """Lower-case CPU name with "PRO" removed, e.g. 'amd ryzen 7 1700x'."""
    return re.sub(r"\s+", " ", re.sub(r"\bpro\b\s*", "", name.lower()))


def cpu_info(name):
    n = norm_cpu(name)
    if EXCLUDE.search(n):
        return "excluded", None, None, None
    best = None
    for key, (mark, ct) in CPUS.items():
        if re.search(r"(?<![\w-])" + re.escape(key) + r"(?![\w])", n):
            if best is None or len(key) > len(best[0]):
                best = (key, mark, ct)
    if best is None:
        return "unknown", None, None, None
    return "known", best[1], best[2], CPU_SINGLE.get(best[0])


def vs_laptop(mark):
    pct = round((mark / LAPTOP_PASSMARK - 1) * 100 / 5) * 5
    if abs(pct) < 5:
        return "about the same"
    return f"~{abs(pct)}% {'faster' if pct > 0 else 'slower'}"


def than(phrase, who):
    """'~3% faster' + 'your i5-13500' -> '3% faster than your i5-13500' ('the same as' when equal)."""
    phrase = phrase.lstrip("~")
    return f"{phrase} {'as' if phrase == 'about the same' else 'than'} {who}"


def vs_current(mark, base=CURRENT_PASSMARK):
    """Speed vs the current server: '~3% faster' below 1.5x, '~2.5x faster' above."""
    if mark == base:
        return "about the same"
    fast, slow = max(mark, base), min(mark, base)
    word = "faster" if mark > base else "slower"
    if fast / slow >= 1.5:
        return f"~{round(fast / slow, 1):g}x {word}"
    return f"~{max(1, round((fast / slow - 1) * 100))}% {word}"


def speed(r):
    """Both scores vs the current server, e.g. '3% faster multi-core, 42% faster single-core'."""
    parts = [f"{vs_current(r['mark']).lstrip('~')} multi-core"]
    if r.get("single"):
        parts.append(f"{vs_current(r['single'], CURRENT_SINGLE).lstrip('~')} single-core")
    return ", ".join(parts)


def price_diff(usd_total):
    """Monthly price difference vs the current server, e.g. '+$12.40'."""
    d = round(usd_total - CURRENT_USD, 2)
    return f"{'-' if d < 0 else '+'}${abs(d):.2f}"


def disks_text(drives, kind="NVMe"):
    def size(gb):
        if gb >= 1000:
            return f"{gb // 1024} TB" if gb % 1024 == 0 else f"{gb / 1000:g} TB"
        return f"{gb} GB"
    sizes = sorted(drives, reverse=True)
    if not sizes:
        return ""
    if len(set(sizes)) == 1:
        return f"{len(sizes)}× {size(sizes[0])} {kind}"
    return " + ".join(size(s) for s in sizes) + f" {kind}"


def next_drop(s, now):
    """When the auction price drops next, e.g. 'in 8h 46m (Sun 10:15 Cairo)'."""
    if s.get("Prices", {}).get("fixed"):
        return "fixed price"
    t = s.get("Timer", {}) or {}
    ts = t.get("ReduceNextTimestamp") or (now + t["ReduceNext"] if t.get("ReduceNext") else None)
    if ts is None:
        return "?"
    mins = max(int(ts - now), 0) // 60
    when = dt.datetime.fromtimestamp(ts, LOCAL_TZ).strftime("%a %H:%M")
    return f"in {mins // 60}h {mins % 60:02d}m ({when} {LOCAL_TZ_LABEL})"


# -------------------------------------------------------------------- main
def main():
    """Run one check. Returns (ok, report): ok is False when the feed couldn't be fetched."""
    now = time.time()
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    state = load_state()

    try:
        servers = fetch_feed()
    except Exception as e:  # noqa: BLE001
        report = f"### Hetzner auction check - {stamp}\n\n**Check failed:** {e}\n"
        log(report)
        return False, report

    # near = known CPU that fails exactly one upgrade rule (shown with the reason
    # when there is no upgrade)
    # cheaper = the same server as the current one, listed for less
    matches, near, unknown, cheaper = [], [], [], []
    for s in servers:
        hw = s.get("Hardware", {})
        name = hw.get("CPU", {}).get("Name", "?")
        ram = hw.get("RAM", {}).get("Size", 0) or 0
        drives = hw.get("Storage", {}).get("Details", {})
        nvme = [d for d in drives.get("nvme", []) or []]
        sata = [d for d in drives.get("sata", []) or []]  # SATA SSDs (HDDs are listed separately)
        prices = s.get("Prices", {})
        setup = usd(prices.get("setup"))
        # server + IPv4 = the price on the auction list (excl. VAT)
        total_usd = usd(prices.get("monthly")) + usd(s.get("IPPrices", {}).get("monthly"))
        total_eur = eur(prices.get("monthly")) + eur(s.get("IPPrices", {}).get("monthly"))
        disks = " + ".join(t for t in (disks_text(nvme), disks_text(sata, "SATA SSD"),
                                       disks_text(drives.get("hdd") or [], "HDD")) if t) or "no disks"
        kind, mark, ct, single = cpu_info(name)
        # e.g. "GPU - GeForce GTX 1080" / "GPU -Nvidia RTX 4000 SFF Ada" in the details
        info = [str(x) for x in s.get("Details", {}).get("Information", [])]
        gpus = [re.sub(r"^GPU\s*-\s*", "", x).strip() for x in info if x.startswith("GPU")]
        # e.g. "2 x RAM 32768 MB DDR4" -> 2 sticks of 32 GB DDR4
        ram_m = next((m for m in (re.search(r"(\d+)\s*x\s*RAM\s+(\d+)\s*MB\s*(DDR\d)?", x, re.I)
                                  for x in info) if m), None)
        row = {
            "id": str(s["Id"]),
            "cpu": name,
            "ct": ct or "?",
            "mark": mark,
            "single": single,
            "ram": f"{ram} GB{' ECC' if hw.get('RAM', {}).get('ecc') else ''}",
            "ram_gb": ram,
            "ecc": bool(hw.get("RAM", {}).get("ecc")),
            "disks": disks,
            "gpu": ", ".join(gpus) or "none",
            "ram_sticks": int(ram_m.group(1)) if ram_m else None,
            "ram_stick_gb": int(ram_m.group(2)) // 1024 if ram_m else None,
            "ram_type": (ram_m.group(3) or "").upper() if ram_m else "",
            "dc_disks": any("datacenter" in d.lower() for d in drives_list(hw)),
            "usd": round(total_usd, 2),
            "eur": round(total_eur, 2),
            "dc": s.get("Details", {}).get("Datacenter", {}).get("Name", "?"),
            "drop": next_drop(s, now),
            "link": f"{AUCTION_URL}?freetext={s['Id']}",  # opens the auction filtered to this server
        }
        if SAME_CPU.search(norm_cpu(name)):
            if (ram >= SAME_MIN_RAM_GB and setup == 0 and round(total_usd, 2) < CURRENT_USD
                    and len([d for d in nvme if d >= SAME_MIN_SSD_GB]) >= MIN_NVME_COUNT):
                cheaper.append(dict(row, mark=CURRENT_PASSMARK, ct="12/24"))
            continue
        if kind == "excluded":
            continue
        fails = []
        if kind == "known" and mark < MIN_PASSMARK:
            fails.append(f"CPU too slow (~{mark:,} PassMark, needs ~{MIN_PASSMARK:,})")
        if ram < MIN_RAM_GB:
            fails.append(f"only {ram} GB RAM (needs {MIN_RAM_GB} GB)")
        if len(nvme) < MIN_NVME_COUNT:
            fails.append(f"{len(nvme) or 'no'} NVMe SSD(s) (needs {MIN_NVME_COUNT}; "
                         "SATA SSDs and HDDs don't count)")
        if setup > 0:
            fails.append(f"${setup:.2f} setup fee")
        if total_usd > MAX_TOTAL_USD + 1e-9:
            fails.append(f"${total_usd - MAX_TOTAL_USD:.2f} over the ${MAX_TOTAL_USD:.0f} budget")
        row["why"] = "; ".join(fails)
        if kind == "unknown":
            if not fails:
                unknown.append(row)
        elif not fails:
            matches.append(row)
        elif len(fails) == 1:
            near.append(row)

    # As-fast-or-faster than the laptop first, then best speed per dollar.
    matches.sort(key=lambda r: (r["mark"] < LAPTOP_PASSMARK, -r["mark"] / r["usd"]))
    # Cheapest near-miss first.
    near.sort(key=lambda r: r["usd"])
    cheaper.sort(key=lambda r: r["usd"])

    notified = state["notified"]
    for r in matches + cheaper:
        prev = notified.get(r["id"])
        r["new"] = prev is None or r["usd"] <= float(prev) - RENOTIFY_DROP_USD
    new = [r for r in matches if r["new"]]
    new_cheaper = [r for r in cheaper if r["new"]]

    # ---- run summary (always)
    md = [f"### Hetzner auction check - {stamp}",
          f"{len(servers)} servers in the feed, **{len(matches)} compatible upgrade(s)**, "
          f"{len(new)} new.",
          f"Current server: {CURRENT_CPU}, ${CURRENT_USD:.2f}/mo. Prices are per month excl. VAT "
          f"incl. IPv4, as on the auction list (the order page adds {VAT_RATE:.0%} VAT).\n"]
    if matches:
        md.append(f"| Id | CPU (c/t) | vs current {CURRENT_SHORT} | vs laptop | RAM | Disks "
                  f"| $/mo excl. VAT incl. IPv4 | vs ${CURRENT_USD:.2f} now | DC | Next drop | New? |")
        md.append("|---|---|---|---|---|---|---|---|---|---|---|")
        for r in matches[:TABLE_ROWS]:
            md.append(
                f"| [{r['id']}]({r['link']}) | {r['cpu']} ({r['ct']}) | {speed(r)} "
                f"| {vs_laptop(r['mark'])} | {r['ram']} | {r['disks']} "
                f"| ${r['usd']:.2f} (€{r['eur']:.2f}) | {price_diff(r['usd'])}/mo | {r['dc']} "
                f"| {r['drop']} | {'yes' if r['new'] else 'no'} |"
            )
        md.append(f"\n**My suggestion:** {suggestion(matches[0])}")
    else:
        md.append(f"No upgrade over your current {CURRENT_CPU} right now.")
        if near:
            c = near[0]
            md.append(f"\n**Cheapest near-miss** (failed: {c['why']}): {details(c)}")
        md.append(f"\n**My suggestion:** keep the {CURRENT_SHORT} for now.")
    if cheaper:
        md.append(f"\n**Same server as your {CURRENT_SHORT}, but cheaper than ${CURRENT_USD:.2f}/mo:**")
        for r in cheaper[:TABLE_ROWS]:
            md.append(f"- {'(new) ' if r['new'] else ''}{details(r)}")
    if unknown:
        md.append("\n**Unrecognised CPUs that pass RAM/SSD/budget (check by hand, "
                  "and add them to `CPUS` in watch.py):**")
        for r in unknown[:10]:
            md.append(f"- [{r['id']}]({r['link']}) {r['cpu']}, {r['ram']}, {r['disks']}, "
                      f"${r['usd']:.2f} (€{r['eur']:.2f}), {price_diff(r['usd'])}/mo vs now")
    report = "\n".join(md) + "\n"
    log(report)

    # ---- phone notification (only for NEW upgrades, or the same server for less)
    if new or new_cheaper:
        top = (new or new_cheaper)[0]
        title = (f"{'Upgrade' if new else f'Cheaper {CURRENT_SHORT}'}: "
                 f"{short_cpu(top['cpu'])}, "
                 f"{top['ram']}, {top['disks']} for ${top['usd']:.2f}/mo "
                 f"({price_diff(top['usd'])} vs your {CURRENT_SHORT}) (#{top['id']})")
        if new:
            r = new[0]
            advice = f"Best speed per dollar: #{r['id']} {short_cpu(r['cpu'])}."
        else:
            advice = f"Same hardware as yours for ${CURRENT_USD - top['usd']:.2f}/mo less."
        body = ("\n\n".join(card(r) for r in (new + new_cheaper)[:5])
                + f"\n\n👉 {advice}\n{HOURLY_NOTE}")
        notify(title, body, click=top["link"], buttons=auction_buttons(new + new_cheaper))
        for r in new + new_cheaper:
            notified[r["id"]] = r["usd"]
        # keep the 200 most recent entries
        state["notified"] = dict(list(notified.items())[-200:])
        save_state(state)

    # ---- silent daily report (the first run at/after REPORT_HOUR local time)
    local_now = dt.datetime.fromtimestamp(now, LOCAL_TZ)
    today = local_now.date().isoformat()
    if local_now.hour >= REPORT_HOUR and state.get("last_report") != today:
        # Mark the day done even if ntfy refuses (e.g. 429): a silent report isn't worth
        # retrying every minute, and the retries would keep ntfy's rate limit tripped.
        try:
            daily_report(matches, near)
        except Exception as e:
            log(f"daily report not sent: {e}")
        state["last_report"] = today
        save_state(state)

    log(f"{len(matches)} compatible upgrades, {len(new)} new, {len(cheaper)} cheaper {CURRENT_SHORT}, "
        f"{len(unknown)} unknown CPUs")
    return True, report


HOURLY_NOTE = f"Hetzner bills hourly: order, migrate, then cancel the {CURRENT_SHORT}."


def details(r):
    return (f"#{r['id']} {r['cpu']} ({r['ct']}), {speed(r)} vs your {CURRENT_SHORT}, "
            f"{vs_laptop(r['mark'])} vs laptop; {r['ram']}; {r['disks']}; "
            f"GPU {r.get('gpu', 'none')}; ${r['usd']:.2f}/mo (€{r['eur']:.2f}) excl. VAT, {price_diff(r['usd'])} vs now; "
            f"{r['dc']}; next drop {r['drop']}\n{r['link']}")


def drives_list(hw):
    return [str(d) for d in hw.get("Storage", {}).get("Disks", []) or []]


def location(dc):
    """'FSN1-DC10' -> ('Falkenstein', 'Germany'); unknown codes come back as-is."""
    return LOCATIONS.get(dc[:3].upper(), (dc, ""))


def card(r):
    """One server for a phone notification, in short blocks:
    price, speed, hardware, where/when. Each line compares with your server."""
    def gain(new, old):
        return "same" if new == old else vs_current(new, old).lstrip("~")
    vat = 1 + VAT_RATE
    lines = [f"❌ {r['why']}"] if r.get("why") else []

    # price
    lines += [
        f"💻 #{r['id']} · {short_cpu(r['cpu'])}",
        f"💵 ${r['usd']:.2f}/mo · {price_diff(r['usd'])} vs yours",
        f"🧾 With VAT: ${r['usd'] * vat:.2f}/mo (yours ${CURRENT_USD * vat:.2f})",
        "",
    ]

    # speed
    lines.append(f"⚡ Multi-core: {gain(r['mark'], CURRENT_PASSMARK)} "
                 f"({r['mark']:,} vs {CURRENT_PASSMARK:,})")
    if r.get("single"):
        lines.append(f"🏃 Single-core: {gain(r['single'], CURRENT_SINGLE)} "
                     f"({r['single']:,} vs {CURRENT_SINGLE:,})")
    lines += [f"🧮 Cores: {r['ct']} (yours {CURRENT_CT})", ""]

    # hardware
    ram_type = r.get("ram_type") or ""
    ecc = "ECC" if r.get("ecc") else "no ECC"
    lines.append(f"🧠 RAM: {r.get('ram_gb', r['ram'])} GB{' ' + ram_type if ram_type else ''}, {ecc}"
                 f" (yours {CURRENT_RAM_TYPE}, {'ECC' if CURRENT_RAM_ECC else 'no ECC'})")
    sticks, size = r.get("ram_sticks"), r.get("ram_stick_gb")
    if sticks and size:
        room = " · likely room for more" if sticks < 4 else ""
        lines.append(f"🧩 {sticks}× {size} GB sticks{room}")
    grade = ", datacenter-grade" if r.get("dc_disks") else ""
    same = r["disks"] == CURRENT_DISKS and not grade
    lines.append(f"💾 Disks: {r['disks']}{grade} "
                 + ("(same as yours)" if same else f"(yours {CURRENT_DISKS})"))
    gpu = r.get("gpu", "none")
    lines += [f"🎮 GPU: {gpu}" + ("" if gpu == "none" else " (yours none)"), ""]

    # where / when
    city, country = location(r["dc"])
    where = f"{city}, {country}" if country else city
    lines.append(f"📍 {where} " + ("(same as yours)" if city == CURRENT_CITY
                                    else f"(yours {CURRENT_CITY})"))
    lines.append("🔒 Fixed price" if r["drop"] == "fixed price"
                 else f"⏳ Price drops in {r['drop'].removeprefix('in ')}")
    return "\n".join(lines)


def short_cpu(name):
    return name.replace("AMD ", "").replace("Intel Core ", "")


def daily_report(matches, near):
    """Silent (min priority: no sound or pop-up) note with the closest match right now."""
    if matches:
        r = matches[0]
        label = "top upgrade"
        n = len(matches)
        body = f"{n} upgrade{'s' if n > 1 else ''} right now. Best:\n{card(r)}"
    elif near:
        r = near[0]
        label = "closest"
        body = f"No upgrade yet. Closest:\n{card(r)}"
    else:
        notify("Daily Report: nothing close to an upgrade",
               f"Nothing comes close to an upgrade over your {CURRENT_CPU}.", priority="min")
        return
    title = (f"Daily Report: {label} #{r['id']} {short_cpu(r['cpu'])} "
             f"${r['usd']:.2f}/mo ({price_diff(r['usd'])})")
    notify(title, body, click=r["link"], priority="min")


def auction_buttons(rows):
    """Notification buttons: the top two servers, then the full auction list."""
    return [(f"#{r['id']} ${r['usd']:.0f}/mo", r["link"]) for r in rows[:2]] + [
        ("All auctions", AUCTION_URL)]


def suggestion(r):
    d = round(r["usd"] - CURRENT_USD, 2)
    cost = (f"for {price_diff(r['usd'])}/mo" if d > 0 else
            "at the same price" if d == 0 else f"while saving ${-d:.2f}/mo")
    return (f"Yes, switching from your {CURRENT_SHORT} is worth it now: #{r['id']} "
            f"({r['cpu']}, {r['ram']}, {r['disks']}) at ${r['usd']:.2f}/mo (€{r['eur']:.2f}) "
            f"is {speed(r)} {cost}, and the best speed per dollar among the "
            f"{'laptop-speed-or-faster' if r['mark'] >= LAPTOP_PASSMARK else 'available'} upgrades.")


if __name__ == "__main__":
    sys.exit(0 if main()[0] else 1)
