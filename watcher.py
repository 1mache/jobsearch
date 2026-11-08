"""Check career sites listed in sites.toml and send new junior-friendly jobs to Telegram.

Usage:
  python watcher.py               normal run (first run only records existing jobs, no messages)
  python watcher.py --dry-run     fetch + filter, print matches, send nothing, write nothing
  python watcher.py --notify-existing   on first run, send current matches instead of staying quiet
  python watcher.py --selftest    run filter checks
"""
import html
import json
import os
import re
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).parent
STATE = ROOT / "seen.json"
UA = {"User-Agent": "jobsearch-watcher/1.0"}


def http(url, data=None):
    body = json.dumps(data).encode() if data is not None else None
    headers = {**UA, "Accept": "application/json, text/html;q=0.9, */*;q=0.8"}
    if body:
        headers["Content-Type"] = "application/json"
    for attempt in range(3):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, body, headers), timeout=30) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code != 429 or attempt == 2:
                raise
            time.sleep(10 * (attempt + 1))  # rate limited: back off and retry


def text(s):
    return html.unescape(re.sub(r"<[^>]+>", " ", s or ""))


def job(site, id, title, location, url, desc=""):
    return {"key": f"{site['name']}:{id}", "company": site["name"], "title": title.strip(),
            "location": location, "url": url, "desc": desc}


# --- fetchers: each yields jobs; `seen` lets slow ones skip detail calls for known jobs ---

def fetch_lever(site, seen):
    q = urllib.parse.urlencode({"mode": "json", **site.get("params", {})})
    host = "api.eu.lever.co" if site.get("region") == "eu" else "api.lever.co"
    for p in json.loads(http(f"https://{host}/v0/postings/{site['company']}?{q}")):
        yield job(site, p["id"], p["text"], p["categories"].get("location", ""), p["hostedUrl"],
                  p.get("descriptionPlain", "") + " " + " ".join(text(l.get("content")) for l in p.get("lists", [])))


def fetch_workday(site, seen):
    base = f"https://{site['host']}/wday/cxs/{site['tenant']}/{site['board']}"
    offset = 0
    while True:
        d = json.loads(http(f"{base}/jobs", {"appliedFacets": site.get("facets", {}),
                                              "limit": 20, "offset": offset, "searchText": ""}))
        for p in d["jobPostings"]:
            j = job(site, p["externalPath"].rsplit("_", 1)[-1], p["title"], p.get("locationsText", ""),
                    f"https://{site['host']}/{site['board']}{p['externalPath']}")
            if j["key"] in seen:
                yield j
                continue
            info = json.loads(http(base + p["externalPath"]))["jobPostingInfo"]
            locs = [info.get("location", "")] + info.get("additionalLocations", [])
            j["location"] = ", ".join(l for l in locs if l) + " / " + (info.get("country") or {}).get("descriptor", "")
            j["desc"] = text(info.get("jobDescription"))
            yield j
        offset += 20
        if offset >= d["total"] or not d["jobPostings"]:
            break


def fetch_eightfold(site, seen):
    base = f"https://{site['host']}/api/pcsx"
    start = 0
    for _ in range(site.get("max_pages", 5)):  # newest ~50 jobs is plenty when run every 10 min
        q = urllib.parse.urlencode({"domain": site["domain"], "start": start, **site.get("params", {})})
        positions = json.loads(http(f"{base}/search?{q}"))["data"]["positions"]
        if not positions:
            break
        new_on_page = False
        for p in positions:
            j = job(site, p["id"], p["name"], "; ".join(p.get("locations", [])),
                    f"https://{site['host']}{p['positionUrl']}")
            if j["key"] not in seen:
                new_on_page = True
                if "israel" in j["location"].lower():  # only fetch details we might use
                    time.sleep(1)
                    q2 = urllib.parse.urlencode({"position_id": p["id"], "domain": site["domain"], "hl": "en"})
                    j["desc"] = text(json.loads(http(f"{base}/position_details?{q2}"))["data"].get("jobDescription"))
            yield j
        # sorted newest first: a page with nothing new means the rest is old too
        if seen and not new_on_page:
            break
        start += len(positions)
        time.sleep(1)


def fetch_infinidat_html(site, seen):
    page = http(site["url"])
    row = re.compile(r'field-location"><div class="field-content">([^<]*)</div>.*?'
                     r'<a href="([^"]+)"[^>]*>([^<]+)</a>.*?field-department-1"><div class="field-content">([^<]*)<',
                     re.S)
    for loc, url, title, dept in row.findall(page):
        if html.unescape(dept).strip() == site.get("department", html.unescape(dept).strip()):
            j = job(site, url.rstrip("/").rsplit("/", 1)[-1], html.unescape(title), html.unescape(loc).strip(), url)
            if j["key"] not in seen:  # Comeet page embeds description fields as JSON strings
                fields = re.findall(r'"value":\s*"((?:\\.|[^"\\])*)"', http(url))
                j["desc"] = " ".join(text(json.loads(f'"{v}"')) for v in fields)
            yield j


FETCHERS = {"lever": fetch_lever, "workday": fetch_workday,
            "eightfold": fetch_eightfold, "infinidat_html": fetch_infinidat_html}

ISRAEL = re.compile(r"israel|\bIL\b|tel aviv|herzliya|haifa|jerusalem|yokne|petah|ra'?anana|"
                    r"netanya|beer sheva|be'er sheva|rehovot|hod hasharon|kfar saba|caesarea|ramat gan|airport city",
                    re.I)
YEARS = re.compile(r"(\d{1,2})\s*\+?\s*(?:[-–]|to)?\s*(?:\d{1,2})?\s*\+?\s*years?", re.I)
JUNIOR = re.compile(r"\b(junior|jr\.?|graduate|grad|student|intern|entry)\b", re.I)


def matches(j, f):
    title = j["title"].lower()
    if not ISRAEL.search(j["location"]):
        return False
    if JUNIOR.search(title):
        return True
    if any(w in title for w in f["title_exclude"]):
        return False
    return all(int(n) < f["max_years"] for n in YEARS.findall(j["desc"]))


# --- notifications ---

def load_env():
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"\''))


def telegram(msg):
    token, chat = os.environ.get("TELEGRAM_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        sys.exit("Set TELEGRAM_TOKEN and TELEGRAM_CHAT_ID (in .env or environment).")
    data = urllib.parse.urlencode({"chat_id": chat, "text": msg, "disable_web_page_preview": "true"}).encode()
    urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data, timeout=30).read()


def main():
    args = sys.argv[1:]
    if "--selftest" in args:
        return selftest()
    dry = "--dry-run" in args
    load_env()
    if "--chat-id" in args:  # message your bot first, then run this to find your chat id
        updates = json.loads(http(f"https://api.telegram.org/bot{os.environ['TELEGRAM_TOKEN']}/getUpdates"))
        chats = {u["message"]["chat"]["id"]: u["message"]["chat"].get("first_name", "")
                 for u in updates["result"] if "message" in u}
        return print(chats or "No messages yet: send any message to your bot in Telegram, then rerun.")
    cfg = tomllib.loads((ROOT / "sites.toml").read_text(encoding="utf-8"))
    first_run = not STATE.exists()
    state = json.loads(STATE.read_text()) if not first_run else {"seen": [], "fails": {}}
    seen = set(state["seen"])
    quiet = first_run and "--notify-existing" not in args

    for site in cfg["site"]:
        fetch = FETCHERS.get(site["type"])
        if not fetch:
            continue  # manual / unknown types are listed only
        try:
            jobs = list(fetch(site, seen))
            state["fails"].pop(site["name"], None)
        except Exception as e:
            n = state["fails"][site["name"]] = state["fails"].get(site["name"], 0) + 1
            print(f"[{site['name']}] FAILED ({n}x): {e!r}")
            if n == 3 and not dry:
                telegram(f"⚠️ Job watcher: {site['name']} failed 3 runs in a row. Check {site['page']}")
            continue
        new = [j for j in jobs if j["key"] not in seen]
        hits = [j for j in new if matches(j, cfg["filter"])]
        print(f"[{site['name']}] {len(jobs)} jobs, {len(new)} new, {len(hits)} match")
        for j in hits:
            print(f"   + {j['title']} | {j['location']} | {j['url']}")
            if not dry and not quiet:
                telegram(f"🆕 {j['company']}: {j['title']}\n📍 {j['location']}\n{j['url']}")
        seen.update(j["key"] for j in new)

    if not dry:
        state["seen"] = sorted(seen)
        STATE.write_text(json.dumps(state, indent=1))
        if quiet:
            print("First run: recorded existing jobs, no messages sent.")


def selftest():
    f = {"title_exclude": ["senior", "lead", "manager"], "max_years": 2}
    il = "Jerusalem, Israel"
    j = lambda t, d="", loc=il: {"title": t, "desc": d, "location": loc}
    assert matches(j("Software Engineer"), f)
    assert matches(j("Software Engineer", "B.Sc in CS, 0-1 years experience"), f)
    assert not matches(j("Software Engineer", "3+ years of experience in C++"), f)
    assert not matches(j("Software Engineer", "At least 5 years"), f)
    assert not matches(j("Senior Software Engineer"), f)
    assert not matches(j("Team Lead"), f)
    assert matches(j("Junior Developer", "2+ years nice to have"), f)
    assert matches(j("Algorithm Student"), f)
    assert not matches(j("Software Engineer", loc="Pune, India"), f)
    assert matches(j("Engineer", loc="Israel, Yokneam"), f)
    print("selftest ok")


if __name__ == "__main__":
    main()
