"""Check career sites listed in sites.toml and send new junior-friendly jobs to Telegram.

Usage:
  python watcher.py               normal run (first run only records existing jobs, no messages)
  python watcher.py --dry-run     fetch + filter, print matches, send nothing, write nothing
  python watcher.py --notify-existing   on first run, send current matches instead of staying quiet
  python watcher.py --selftest    run filter checks
  python watcher.py --chat-id     print chat ids that messaged the bot (to fill TELEGRAM_CHAT_ID)

State (seen jobs, failure counts, recent matches, subscribers, per-chat settings) lives in seen.json.
Each chat toggles its own feed by sending "student" (default off) or "junior" (default on).
Site failure alerts go only to the owner (TELEGRAM_CHAT_ID), who toggles them by sending "admin" (default on).
The CHUD ALERT header is also owner-only, toggled by sending "chud" (default on).
DOU jobs go only to the owner, toggled by sending "dou" (default on).
today.json holds every job sent to the owner today (Israel date) with its full description, for an agent to review;
the first run of each new day wipes it. Its "other_jobs" are today's jobs the owner didn't want (e.g. student jobs);
together they are what a new subscriber gets as a catch-up.
"""
import email.utils
import html
import io
import json
import os
import re
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).parent
STATE = ROOT / "seen.json"
DAILY = ROOT / "today.json"
UA = {"User-Agent": "jobsearch-watcher/1.0"}


def http(url, data=None):
    """GET `url`, or POST `data` as JSON when given. Returns the response body as text.
    Retries twice on HTTP 429 (rate limit); any other error is raised."""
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
    """Strip HTML tags and decode entities. Accepts None (returns "")."""
    return html.unescape(re.sub(r"<[^>]+>", " ", s or ""))


def day(ts):
    """Unix timestamp (seconds) -> "YYYY-MM-DD"."""
    return time.strftime("%Y-%m-%d", time.gmtime(ts))


def job(site, id, title, location, url, desc="", posted=""):
    """Build the job dict every fetcher yields. `key` is unique across sites and is what seen.json stores.
    `posted` is the date posted as display text, "" when the site doesn't say.
    Optional keys set by some fetchers: `via` (aggregator name), `anywhere` (skip Israel check), `remote`,
    `student` (student position even if the title doesn't say so)."""
    return {"key": f"{site['name']}:{id}", "company": site["name"], "title": title.strip(),
            "location": location, "url": url, "desc": desc, "posted": posted}


# --- fetchers ---
# Each takes (site config from sites.toml, set of seen job keys) and yields job dicts.
# `seen` lets slow ones skip the extra per-job description request for jobs already known.
# Picked by the site's `type` via FETCHERS below.

def fetch_lever(site, seen):
    """Lever public postings API. One request returns every job with its description."""
    q = urllib.parse.urlencode({"mode": "json", **site.get("params", {})}, doseq=True)  # list value = repeated param = OR
    host = "api.eu.lever.co" if site.get("region") == "eu" else "api.lever.co"
    for p in json.loads(http(f"https://{host}/v0/postings/{site['company']}?{q}")):
        j = job(site, p["id"], p["text"], p["categories"].get("location", ""), p["hostedUrl"],
                p.get("descriptionPlain", "") + " " + " ".join(text(l.get("content")) for l in p.get("lists", [])),
                day(p["createdAt"] / 1000) if p.get("createdAt") else "")
        j["student"] = p["categories"].get("commitment") == "Student"
        yield j


def fetch_workday(site, seen):
    """Workday careers JSON API, 20 jobs per page. The list has no description, so each new job
    costs one extra request (which also gives the full location list and country)."""
    base = f"https://{site['host']}/wday/cxs/{site['tenant']}/{site['board']}"
    offset = 0
    while True:
        d = json.loads(http(f"{base}/jobs", {"appliedFacets": site.get("facets", {}),
                                              "limit": 20, "offset": offset, "searchText": ""}))
        for p in d["jobPostings"]:
            j = job(site, p["externalPath"].rsplit("_", 1)[-1], p["title"], p.get("locationsText", ""),
                    f"https://{site['host']}/{site['board']}{p['externalPath']}",
                    posted=p.get("postedOn", "").removeprefix("Posted "))  # relative: "Today", "3 Days Ago"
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
    """Eightfold careers API. Pages through newest jobs; fetches descriptions only for new Israel jobs."""
    base = f"https://{site['host']}/api/pcsx"
    start = 0
    for _ in range(site.get("max_pages", 5)):  # newest few pages is plenty when run every 15 min
        q = urllib.parse.urlencode({"domain": site["domain"], "start": start, **site.get("params", {})})
        positions = json.loads(http(f"{base}/search?{q}"))["data"]["positions"]
        if not positions:
            break
        new_on_page = False
        for p in positions:
            j = job(site, p["id"], p["name"], "; ".join(p.get("locations", [])),
                    f"https://{site['host']}{p['positionUrl']}", posted=day(p["postedTs"]) if p.get("postedTs") else "")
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
    """Scrape Infinidat's careers page, keeping only rows whose department is in site["departments"]."""
    page = http(site["url"])
    row = re.compile(r'field-location"><div class="field-content">([^<]*)</div>.*?'
                     r'<a href="([^"]+)"[^>]*>([^<]+)</a>.*?field-department-1"><div class="field-content">([^<]*)<',
                     re.S)
    for loc, url, title, dept in row.findall(page):
        if html.unescape(dept).strip() in site["departments"]:
            j = job(site, url.rstrip("/").rsplit("/", 1)[-1], html.unescape(title), html.unescape(loc).strip(), url)
            if j["key"] not in seen:  # Comeet page embeds description fields as JSON strings
                fields = re.findall(r'"value":\s*"((?:\\.|[^"\\])*)"', http(url))
                j["desc"] = " ".join(text(json.loads(f'"{v}"')) for v in fields)
            yield j


def fetch_radancy(site, seen):
    """Scrape a Radancy (TalentBrew) search results page for site["keyword"], all pages.
    Descriptions come from the job's HTML page, fetched only for new Israel jobs."""
    base, p, pages = site["base"], 1, 1
    row = re.compile(r'href="(/en/job/[^"]+)" data-job-id="(\d+)"[^>]*>([^<]+)</a>.*?'
                     r'job-info--location"><i class="icon"></i>\s*<span>([^<]*)</span>', re.S)
    while p <= pages:
        page = http(f"{base}/en/search-jobs?" + urllib.parse.urlencode({"k": site["keyword"], "p": p}))
        pages = int((re.search(r'data-total-pages="(\d+)"', page) or [0, 1])[1])
        for href, id, title, loc in row.findall(page):
            j = job(site, id, html.unescape(title), html.unescape(loc).strip(), base + href)
            if j["key"] not in seen and ISRAEL.search(j["location"]):
                j["desc"] = text(re.sub(r"(?s)<(script|style).*?</\1>", "", http(j["url"])))
            yield j
        p += 1


def fetch_talentbrew(site, seen):
    """TalentBrew (Radancy) search-results AJAX endpoint filtered by one facet (e.g. a location), all jobs in one request.
    Descriptions come from the job's HTML page, fetched only for new jobs."""
    base = site["base"]
    q = urllib.parse.urlencode({"CurrentPage": 1, "RecordsPerPage": 500, "SearchType": 3,
                                "FacetFilters[0].ID": site["facet_id"], "FacetFilters[0].FacetType": site["facet_type"],
                                "FacetFilters[0].IsApplied": "true", "SearchResultsModuleName": site["module"]})
    row = re.compile(r'href="(/en/job/[^"]+)" data-job-id="(\d+)">.*?job-title">([^<]+)<.*?result-location[^>]*>([^<]*)<', re.S)
    for href, id, title, loc in row.findall(json.loads(http(f"{base}/en/search-jobs/results?{q}"))["results"]):
        j = job(site, id, html.unescape(title), html.unescape(loc).strip(), base + href)
        if j["key"] not in seen:
            j["desc"] = text(re.sub(r"(?s)<(script|style).*?</>", "", http(j["url"])))
        yield j


def fetch_yael_html(site, seen):
    """Scrape Yael's careers page, keeping jobs tagged with one of site["domains"]. Location is always Israel."""
    for c in http(site["url"]).split('class="job_item"')[1:]:  # every job + description is on one page
        domains = (re.search(r"data-domain='([^']*)'", c) or [0, ""])[1].split(",")
        url = re.search(r"data-copy='([^']+)'", c)
        if not url or not set(domains) & set(site["domains"]):
            continue
        desc = re.search(r'(?s)job_description">(.*?)</div>', c)
        yield job(site, url[1].rstrip("/").rsplit("/", 1)[-1], html.unescape(re.search(r'data-title="([^"]*)"', c)[1]),
                  "Israel", url[1], text(desc[1]) if desc else "")


def fetch_matrix_html(site, seen):
    """Scrape a Matrix careers listing page (all jobs + descriptions on one page). Location is always Israel."""
    for c in http(site["url"]).split('class="job-item"')[1:]:
        a = re.search(r'job-title"><a href="([^"]+)">([^<]+)</a>', c)
        # id from the URL slug: the page's job-item-N number changes between loads
        yield job(site, a[1].rstrip("/").rsplit("/", 1)[-1], html.unescape(a[2]), "Israel", a[1],
                  text(re.sub(r"(?s)<!--.*?-->", "", c)))


def fetch_elbit(site, seen):
    """Elbit's careers site JSON feed (every job), keeping jobs in category site["category"]. Location is always Israel."""
    for p in json.loads(http(site["url"])):
        if site["category"] in (p.get("categoryIds") or []):
            yield job(site, p["jobId"], p["jobTitle"], f"{p.get('area') or ''}, Israel".lstrip(", "),
                      f"https://elbitsystemscareer.com/jobs/?keyword={p['jobCode']}",  # no per-job page; keyword search finds it
                      text(text(" ".join(p.get(k) or "" for k in ("description", "requirements", "skills")))),  # HTML is entity-escaped
                      (p.get("openDate") or "")[:10])


def fetch_sap(site, seen):
    """SAP careers search page: job objects are embedded (JSON-escaped) in the Next.js payload. Descriptions come
    from the job page's JSON-LD, fetched only for new jobs.
    ponytail: first results page only; fine for small filtered searches, add paging if totalJobs exceeds it."""
    page, ids = http(site["url"]).replace('\\"', '"').replace("\\\\", "\\"), set()
    for o in re.findall(r'\{"id":"\d+","title":.*?\}', page):
        p = json.loads(o)
        if p["id"] in ids:  # each job appears more than once in the payload
            continue
        ids.add(p["id"])
        j = job(site, p["id"], p["title"], p.get("locations", ""), "https://jobs.sap.com" + p["url"],
                posted=(p.get("displayDate") or "")[:10])
        if j["key"] not in seen:
            ld = re.search(r'(?s)"@type":\s*"JobPosting".*?"description":\s*("(?:[^"\\]|\\.)*")', http(j["url"]))
            # JSON-LD, not page text; drop the "For over 50 years, organizations..." company blurb that YEARS would catch
            j["desc"] = re.sub(r"For over \d+ years", "", text(json.loads(ld[1]))) if ld else ""
        yield j


def fetch_linkedin(site, seen):
    """Public guest search (no login), plus the guest job page for each new job's description.
    Results sorted newest first (sortBy=DD in params), so paging stops at the first page with nothing new.
    A 429 mid-run keeps the jobs already collected; only a 429 before any job counts as a failure."""
    card = re.compile(r'(?s)jobPosting:(\d+)".*?base-search-card__title">(.*?)</h3>.*?'
                      r'base-search-card__subtitle">(.*?)</h4>.*?job-search-card__location">(.*?)</span>'
                      r'(?:(?:(?!jobPosting:).)*?<time[^>]*datetime="([^"]*)")?')  # optional date, never the next card's
    ids = set()
    for kw in site["keywords"]:
        for page in range(site.get("max_pages", 2)):
            q = urllib.parse.urlencode({"keywords": kw, "start": page * 10, **site["params"]})
            try:
                cards = card.findall(http(f"https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search?{q}"))
            except urllib.error.HTTPError as e:
                if e.code != 429 or not ids:
                    raise
                print(f"[LinkedIn] rate-limited at '{kw}' page {page}, keeping {len(ids)} jobs")
                return
            new_on_page = any(f"{site['name']}:{c[0]}" not in seen for c in cards)
            for id, title, company, loc, posted in cards:
                if id in ids:  # same job found by two keywords
                    continue
                ids.add(id)
                j = job(site, id, text(title), text(loc).strip(), f"https://www.linkedin.com/jobs/view/{id}/", posted=posted)
                j["company"], j["via"] = " ".join(text(company).split()), "LinkedIn"
                if j["key"] not in seen:  # one detail call per new job, so the years filter sees the description
                    try:
                        page_ = http(f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{id}")
                        m = re.search(r'(?s)show-more-less-html__markup[^>]*>(.*?)</div>', page_)
                        j["desc"] = text(m[1]) if m else ""
                    except Exception as e:  # ponytail: rate-limited detail = no years check for that job
                        print(f"[LinkedIn] description {id} failed: {e!r}")
                    time.sleep(1)
                yield j
            time.sleep(3)  # ponytail: fixed pause, LinkedIn may still 429 from CI IPs; failure alert covers it
            if len(cards) < 10 or (seen and not new_on_page):  # newest first: rest of the pages are old too
                break


def fetch_dou(site, seen):
    """DOU.ua RSS feed. Item title is "<job> в <company>, [salary,] <cities>"; Ukraine/remote, so no Israel filter."""
    item = re.compile(r"(?s)<item><title>(.*?)</title><link>(.*?)</link><description>(.*?)</description>"
                      r"(?:<pubDate>(.*?)</pubDate>)?")
    for raw, url, desc, pub in item.findall(http(site["feed"])):
        full = text(html.unescape(raw))  # feed double-escapes: &amp;amp;
        m = re.match(r"(.*) в ([^,]+), (.*)", full) or re.match(r"(.*)()()", full)
        title, company, loc = m.groups()
        j = job(site, re.search(r"vacancies/(\d+)", url)[1], title, loc, url.split("?")[0], text(html.unescape(desc)),
                email.utils.parsedate_to_datetime(pub).strftime("%Y-%m-%d") if pub else "")
        j["company"], j["via"], j["anywhere"] = company or site["name"], "DOU", True
        j["remote"] = "віддалено" in loc.lower()
        yield j


def fetch_amazon(site, seen):
    """amazon.jobs search.json, 100 per page; list already has description + basic qualifications."""
    offset = 0
    while True:
        q = urllib.parse.urlencode({**site.get("params", {}), "result_limit": 100, "offset": offset,
                                    "sort": "recent"}, doseq=True)
        d = json.loads(http(f"https://www.amazon.jobs/en/search.json?{q}"))
        for p in d["jobs"]:
            # preferred_qualifications skipped: its "N+ years" is nice-to-have, would wrongly drop junior jobs
            yield job(site, p["id_icims"], p["title"], p["location"], "https://www.amazon.jobs" + p["job_path"],
                      text(p.get("description")) + " " + text(p.get("basic_qualifications")),
                      " ".join(p.get("posted_date", "").split()))  # "October 6, 2026"
        offset += 100
        if offset >= d["hits"] or not d["jobs"]:
            break


def fetch_greenhouse(site, seen):
    """Greenhouse public board API. One request returns every job with its description."""
    for p in json.loads(http(f"https://boards-api.greenhouse.io/v1/boards/{site['board']}/jobs?content=true"))["jobs"]:
        # content is HTML-escaped HTML: unescape first so text() can strip the tags
        yield job(site, p["id"], p["title"], p["location"]["name"], p["absolute_url"],
                  text(html.unescape(p.get("content") or "")), (p.get("first_published") or "")[:10])


# sites.toml `type` -> fetcher. Types not listed here (e.g. "manual") are shown in /sites but never fetched.
FETCHERS = {"lever": fetch_lever, "greenhouse": fetch_greenhouse, "workday": fetch_workday, "eightfold": fetch_eightfold,
            "infinidat_html": fetch_infinidat_html, "radancy": fetch_radancy, "talentbrew": fetch_talentbrew, "yael_html": fetch_yael_html, "matrix_html": fetch_matrix_html, "elbit": fetch_elbit, "sap": fetch_sap,
            "linkedin": fetch_linkedin, "dou": fetch_dou, "amazon": fetch_amazon}

# --- filters ---
# Job sites spell locations many ways ("IL", "Tel Aviv-Yafo", just a city), so match country or any known city.
ISRAEL = re.compile(r"israel|\bIL\b|tel aviv|herzliya|haifa|jerusalem|yokne|petah|ra'?anana|"
                    r"netanya|beer sheva|be'er sheva|rehovot|hod hasharon|kfar saba|caesarea|ramat gan|airport city|kinneret",
                    re.I)
# "3 years", "3+ years", "1-2 years", "0 to 3 years". Captures (low, high); high is empty for a single number.
YEARS = re.compile(r"(\d{1,2})\s*\+?\s*(?:[-–]|to)?\s*(\d{1,2})?\s*\+?\s*(?:years?|שנ)", re.I)  # שנים/שנות = years
# Required years written without a digit: "one year of experience", "ניסיון של שנה לפחות", "שנה+ ניסיון", "שנת ניסיון".
# Not when the range starts at 0 ("0-1 שנה ניסיון", "less than a year") or it's only an advantage (יתרון).
WORD_YEARS = re.compile(r"(?:(?<!zero to )(?<!less than )(?<!up to )\b(?:an?|one|two|three|four|five|six|seven|eight|ten)\+?\s+"
                        r"(?:\(\d+\)\s*)?years?['’]?\s+(?:of\s+)?(?:(?!stud|remain|left|until|graduat)[\w-]+\s+){0,3}experience"
                        r"|ניסיון של שנה|(?<!\w)(?<!\d )שנ[הת]\+?\s+(?:לפחות\s+)?(?:של\s+)?ניסיון)(?![^.\n]{0,30}יתרון)", re.I)
UP_TO = re.compile(r"(?:up to|less than|under|(?<!\w)עד)\s+$", re.I)  # before a number: 0 years is fine too
EXPERIENCE = re.compile(r"experience|ניסיון", re.I)
STUDIES = re.compile(r"graduat|remaining|\bleft\b|stud(?:y|ies)|לסיום|לימוד", re.I)
STUDENT = re.compile(r"student|סטודנט|студент", re.I)
# Title words that mark a job as open to beginners; these skip the title_exclude check.
JUNIOR = re.compile(r"\b(junior|jr\.?|graduate|grad|intern(?:s|ship)?\b|entry|ג'וניור)", re.I)
QA = re.compile(r"\b(qa|qc|tests?|testing|tester|validation|verification|quality)\b|בודק|בדיקות", re.I)


def is_student(j):
    """True for student positions; only chats that turned them on get these."""
    return bool(j.get("student") or STUDENT.search(j["title"]))


def about_experience(desc, m):
    """True if the years matched by `m` are years of experience, not e.g. the company's age or years until graduation."""
    before = re.split(r"[.;\n]", desc[max(0, m.start() - 25):m.start()])[-1]
    after = re.split(r"[.;\n]", desc[m.end():m.end() + 50])[0]
    exp = EXPERIENCE.search(after)
    if exp:
        return not STUDIES.search(after[:exp.start()])
    return bool(EXPERIENCE.search(before)) and not STUDIES.search(after)


def matches(j, f):
    """True if job `j` is worth sending to anyone, using the [filter] table `f` from sites.toml (wants() picks the chats).
    Order matters: location first, then excluded title words (a junior title overrides them),
    then every "N years" in the description must be below f["max_years"]."""
    title, desc = j["title"].lower(), j["desc"]
    if not j.get("anywhere") and not ISRAEL.search(j["location"]):
        return False
    junior = JUNIOR.search(title)
    if not junior and any(w in title for w in f["title_exclude"]):
        return False
    # ranges: "0-2 years" fits 0 experience (counts as 0), "1-2 years" doesn't (counts as 2); שנתיים = "two years"
    years = [(m, 0 if int(m[1]) == 0 else int(m[2] or m[1])) for m in YEARS.finditer(desc)]
    years += [(m, 2) for m in re.finditer("שנתיים", desc)]
    if junior or is_student(j):  # beginner titles: don't drop them over years that aren't about experience
        years = [(m, n) for m, n in years if about_experience(desc, m)]
    if f["max_years"] <= 1 and WORD_YEARS.search(desc):
        return False
    return all(n < f["max_years"] or UP_TO.search(desc[max(0, m.start() - 12):m.start()]) for m, n in years)


def is_qa(j):
    """True for testing/QA titles. Used as a sort key so R&D jobs are sent first."""
    return bool(QA.search(j["title"]))


def is_chud(j):
    """True for C++ jobs (also spelled with Cyrillic С, common on DOU) or remote DOU jobs; these get a loud header."""
    return bool(re.search(r"[cс]\+\+", (j["title"] + j["desc"]).lower())) or j.get("remote", False)


# --- notifications ---

HELP = ("student - turn student jobs on/off\njunior - turn junior jobs on/off\n"
        "/settings - show what's on and off\n"
        "/sites - tracked sites\n/seen - recent matching jobs")
WAIT = "(I reply on my next check, up to ~15 min. Send a word once: a second time switches it back.)"


def load_env():
    """Load KEY=value lines from .env into os.environ. Real environment variables win (used in CI)."""
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"\''))


def telegram(msg, chat=None):
    """Send to `chat` (default: owner). Network errors, rate limits and Telegram outages are retried twice.
    A message Telegram rejects exits loudly for the owner and raises for subscribers."""
    token, owner = os.environ["TELEGRAM_TOKEN"], os.environ["TELEGRAM_CHAT_ID"]
    chat = str(chat or owner)
    for i in range(0, len(msg), 4000):  # Telegram caps messages at 4096 chars
        data = urllib.parse.urlencode({"chat_id": chat, "text": msg[i:i + 4000],
                                       "disable_web_page_preview": "true"}).encode()
        for attempt in range(3):
            try:
                urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data, timeout=30).read()
                break
            except urllib.error.HTTPError as e:  # Telegram explains itself, e.g. "Unauthorized", "chat not found"
                why = e.read().decode("utf-8", "replace")
                if (e.code == 429 or e.code >= 500) and attempt < 2:
                    wait = re.search(r'"retry_after":\s*(\d+)', why)
                    time.sleep(min(int(wait[1]) if wait else 5, 60))
                    continue
                if chat != owner:
                    raise
                sys.exit(f"Telegram rejected the message ({e.code}): {why}")
            except OSError:  # connection reset, timeout, DNS
                if attempt == 2:
                    raise
                time.sleep(5)


def wants(chat, j, state):
    """True if `chat` should get job `j`: student jobs are opt-in, all others opt-out. DOU jobs: owner only."""
    if j.get("via") == "DOU" and (chat != os.environ["TELEGRAM_CHAT_ID"] or state["dou_off"]):
        return False
    return chat in state["student_on"] if j.get("student") else chat not in state["junior_off"]


def unsubscribe(chat, state):
    """Forget a subscriber and their settings."""
    for k in ("subs", "student_on", "junior_off"):
        if chat in state[k]:
            state[k].remove(chat)


def broadcast(j, state):
    """Send job `j` to the owner and every subscriber who wants it; drop subscribers who blocked the bot."""
    msg, owner = alert_text(j), os.environ["TELEGRAM_CHAT_ID"]
    if wants(owner, j, state):
        telegram(alert_text(j, chud_on(owner, state)))
    for c in list(state["subs"]):
        if not wants(c, j, state):
            continue
        try:
            telegram(msg, c)
        except OSError as e:  # HTTPError included
            print(f"Subscriber {c} failed ({e!r})")
            if getattr(e, "code", None) in (400, 403):  # blocked the bot / deleted account
                unsubscribe(c, state)


def chud_on(chat, state):
    """True if `chat` gets the CHUD ALERT header: the owner only, unless they switched it off."""
    return chat == os.environ["TELEGRAM_CHAT_ID"] and not state["chud_off"]


def alert_text(j, chud=False):
    """The Telegram message for one matching job. `chud`: put the loud header on jobs that qualify."""
    alert = "‼‼CHUD ALERT‼‼\n" if chud and is_chud(j) else ""
    flag = "🇺🇦 " if j.get("via") == "DOU" else ""
    kind = "🎓 Student" if j.get("student") else "🧪 QA" if is_qa(j) else "🆕"
    src = f"🔗 via {j['via']}" if j.get("via") else "🏢 via company careers site"
    posted = f"\n🗓 Posted: {j['posted']}" if j.get("posted") else ""
    return f"{alert}{flag}{kind} {j['company']}: {j['title']}\n📍 {j['location']}\n{src}\n{j['url']}{posted}"


def catch_up(chat, jobs, chud=False):
    """Send `jobs` as one digest (`chud`: see alert_text), split between jobs when it would pass Telegram's message limit."""
    msgs = [f"📅 Today's jobs so far ({len(jobs)}):"]
    for t in (alert_text(j, chud) for j in jobs):
        if len(msgs[-1]) + len(t) > 3800:
            msgs.append(t)
        else:
            msgs[-1] += "\n\n" + t
    for msg in msgs if jobs else []:
        telegram(msg, chat)


def sites_report(state, cfg, admin):
    """Reply to /sites: every tracked site with its seen-job count, plus failure streak if `admin`."""
    counts = Counter(k.split(":", 1)[0] for k in state["seen"])
    lines = []
    for s in cfg["site"]:
        line = f"{'✋' if s['type'] == 'manual' else '✅'} {s['name']} ({s['type']}, {counts[s['name']]} jobs seen)"
        if admin and s["name"] in state["fails"]:
            line += f" ⚠️ failing {state['fails'][s['name']]}x"
        lines.append(f"{line}\n{s['page']}")
    return "Tracked sites:\n\n" + "\n\n".join(lines)


def seen_report(state, chat):
    """Reply to /seen: the last 30 matching jobs this chat wants, newest first."""
    ms = [j for j in state["matches"] if wants(chat, j, state)][-30:]
    if not ms:
        return "No matching jobs recorded yet."
    return f"Last {len(ms)} matching jobs (of {len(state['seen'])} jobs seen):\n\n" + "\n\n".join(
        f"{j['company']}: {j['title']}\n📍 {j['location']}\n{j['url']}" for j in reversed(ms))


def toggle(chat, chats):
    """Add `chat` to the list, or remove it if already there."""
    chats.remove(chat) if chat in chats else chats.append(chat)


def settings_text(chat, state):
    """Reply to a feed toggle: what this chat gets from now on."""
    student, junior = chat in state["student_on"], chat not in state["junior_off"]
    return (f"🎓 Student jobs: {'ON' if student else 'OFF'}\n🆕 Junior jobs: {'ON' if junior else 'OFF'}"
            + ("" if student or junior else "\n⚠️ Both are off, so you'll get no jobs.")
            + "\nSend student or junior to switch.")


def admin_text(state):
    """Reply to the owner's admin toggle: alert setting and the sites failing right now."""
    fails = "\n".join(f"⚠️ {name}: {n} failed runs in a row" for name, n in state["fails"].items())
    return (f"🛠 Site failure messages: {'OFF' if state['admin_off'] else 'ON'}\n"
            + (f"Failing now:\n{fails}" if fails else "All sites are responding.") + "\nSend admin to switch.")


def answer_commands(state, cfg):
    """Handle messages sent since the last run (replies arrive with the next scheduled run).
    Anyone who messages the bot subscribes to job alerts; /stop unsubscribes.
    The words student / junior (any case and whitespace) toggle that chat's feed; admin, chud and dou work for the owner only.
    New subscribers also get today's jobs so far, and turning student on sends today's student jobs."""
    token, owner = os.environ["TELEGRAM_TOKEN"], os.environ["TELEGRAM_CHAT_ID"]
    behind = {}  # chat -> True: owed all of today's jobs, False: only the student ones
    q = urllib.parse.urlencode({"offset": state["tg_offset"], "timeout": 0})
    for u in json.loads(http(f"https://api.telegram.org/bot{token}/getUpdates?{q}"))["result"]:
        state["tg_offset"] = u["update_id"] + 1
        m = u.get("message") or {}
        chat = str(m.get("chat", {}).get("id", ""))
        if not chat:
            continue
        words = (m.get("text") or "").split()
        cmd = words[0].split("@")[0].lower() if words else ""
        word = "".join(words).lower()  # whole message, whitespace ignored
        if chat != owner and cmd == "/stop":
            unsubscribe(chat, state)
            behind.pop(chat, None)
            answer = "Unsubscribed. Send any message to subscribe again."
        else:
            new = chat != owner and chat not in state["subs"]
            if new:
                state["subs"].append(chat)
                behind[chat] = True
                who = m.get("from", {})
                telegram(f"👤 New subscriber: {who.get('first_name', '')} @{who.get('username', '-')} ({chat})")
            if word in ("student", "junior"):
                toggle(chat, state["student_on" if word == "student" else "junior_off"])
                if word == "student":
                    behind.setdefault(chat, False)
                answer = ("Subscribed.\n" if new else "") + settings_text(chat, state)
            elif new:
                answer = (f"Subscribed: you'll get new junior jobs (no experience needed) in Israel as they appear.\n"
                          f"{HELP}\n/stop - unsubscribe\n{WAIT}")
            elif word == "admin" and chat == owner:
                state["admin_off"] = not state["admin_off"]
                answer = admin_text(state)
            elif cmd == "/settings":                  
                answer = settings_text(chat, state)   
            elif word == "chud" and chat == owner:
                state["chud_off"] = not state["chud_off"]
                answer = f"‼ Chud alert: {'OFF' if state['chud_off'] else 'ON'}\nSend chud to switch."
            elif word == "dou" and chat == owner:
                state["dou_off"] = not state["dou_off"]
                answer = f"🇺🇦 DOU jobs: {'OFF' if state['dou_off'] else 'ON'}\nSend dou to switch."
            elif cmd == "/sites":
                answer = sites_report(state, cfg, chat == owner)
            elif cmd == "/seen":
                answer = seen_report(state, chat)
            else:
                extra = ("admin - turn site failure messages on/off\nchud - turn chud alert on/off\n"
                         "dou - turn DOU jobs on/off" if chat == owner else "/stop - unsubscribe")
                answer = f"Commands:\n{HELP}\n{extra}\n{WAIT}"
        try:
            telegram(answer, chat)
        except OSError as e:  # one broken chat shouldn't stall everyone else's replies
            print(f"Reply to {chat} failed ({e!r})")
    daily = json.loads(DAILY.read_text(encoding="utf-8")) if behind and DAILY.exists() else {}
    for chat, everything in behind.items():  # after all messages, so "/start" then "student" gives one digest
        jobs = daily.get("jobs", []) + daily.get("other_jobs", [])
        try:
            catch_up(chat, [j for j in jobs if wants(chat, j, state) and (everything or j.get("student"))],
                     chud_on(chat, state))
        except OSError as e:
            print(f"Catch-up for {chat} failed ({e!r})")


# --- main ---

def new_state(saved):
    """State dict with defaults under `saved`, so a seen.json from before a key existed still loads.
    seen: job keys already checked. fails: site name -> failed runs in a row. matches: recent hits for /seen.
    subs: subscriber chat ids. tg_offset: next Telegram update id, so old messages aren't answered twice.
    student_on / junior_off: chat ids that switched that feed from its default. admin_off: owner muted failure alerts.
    chud_off / dou_off: owner switched off the CHUD ALERT header / DOU jobs.
    fail_since / fail_alerted: site name -> unix time of first failure in the streak / last failure alert."""
    return {"seen": [], "fails": {}, "matches": [], "subs": [], "student_on": [], "junior_off": [], "admin_off": False,
            "chud_off": False, "dou_off": False, "tg_offset": 0, "fail_since": {}, "fail_alerted": {}, **saved}


def save_daily(sent, path=None, today=None, other=()):
    """Append the jobs just sent to the owner (with descriptions) to today.json. A file from an earlier Israel date is wiped first,
    so the first run of each day starts a fresh list. Written every run, even with nothing sent.
    `other`: today's jobs the owner didn't want, kept under "other_jobs" for new subscribers."""
    path = path or DAILY
    today = today or datetime.now(ZoneInfo("Asia/Jerusalem")).strftime("%Y-%m-%d")
    daily = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    if daily.get("date") != today:
        daily = {"date": today, "jobs": []}
    for name, jobs in ("jobs", sent), ("other_jobs", other):
        daily[name] = daily.get(name, []) + [
            {**{k: j.get(k, "") for k in ("key", "company", "title", "location", "url", "posted", "via")},
             "student": j.get("student", False), "desc": " ".join(j.get("desc", "").split())} for j in jobs]
    path.write_text(json.dumps(daily, indent=1, ensure_ascii=False), encoding="utf-8")


def check_site(site, state, seen, f, dry):
    """Fetch one site, record its new jobs in `seen` and state["matches"], return the new matches.
    `f` is the [filter] table; `dry` suppresses Telegram alerts.
    Failures (including 0 jobs) are counted and alerted on (owner only) instead of raised, so the run continues."""
    name, alerts = site["name"], not dry and not state["admin_off"]
    try:
        jobs = list(FETCHERS[site["type"]](site, seen))
        if not jobs:  # blocks and changed page layouts usually parse to nothing instead of erroring
            raise RuntimeError("0 jobs returned: blocked, page layout changed, or really no openings")
    except Exception as e:
        n = state["fails"][name] = state["fails"].get(name, 0) + 1
        now = time.time()
        since = state["fail_since"].setdefault(name, now)
        print(f"[{name}] FAILED ({n}x): {e!r}")
        last = state["fail_alerted"].get(name)
        # by time, not run count: runs are irregular (GitHub delays, manual local runs)
        if now - since >= 2 * 3600 and (last is None or now - last >= 36 * 3600) and alerts:
            state["fail_alerted"][name] = now
            telegram(f"⚠️ Job watcher: {name} failing for {(now - since) / 3600:.0f}h ({n} runs).\n"
                     f"Error: {e!r:.300}\nCheck {site['page']}")
        return []
    state["fails"].pop(name, None)
    state["fail_since"].pop(name, None)
    # only announce recovery if we earlier sent a failure alert
    if state["fail_alerted"].pop(name, None) is not None and alerts:
        telegram(f"✅ Job watcher: {name} is working again.")
    new = [j for j in jobs if j["key"] not in seen]
    hits = [j for j in new if matches(j, f)]
    print(f"[{name}] {len(jobs)} jobs, {len(new)} new, {len(hits)} match")
    for j in hits:
        j["student"] = is_student(j)
        print(f"   + {j['title']} | {j['location']} | {j['url']}")
    state["matches"] += [{**{k: j[k] for k in ("company", "title", "location", "url", "student")},
                          "via": j.get("via", "")} for j in hits]
    seen.update(j["key"] for j in new)  # non-matching jobs too, so they are never rechecked
    return hits


def main():
    """One check: fetch every site, record new jobs, alert on matches, answer bot commands, save state."""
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
    if not dry and not (os.environ.get("TELEGRAM_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID")):
        # fail before doing any work: otherwise the run dies at the first message and never saves seen.json
        sys.exit("TELEGRAM_TOKEN / TELEGRAM_CHAT_ID missing. Locally: put them in .env. "
                 "GitHub: Settings > Secrets and variables > Actions > New repository secret.")
    cfg = tomllib.loads((ROOT / "sites.toml").read_text(encoding="utf-8"))
    first_run = not STATE.exists()
    state = new_state({} if first_run else json.loads(STATE.read_text()))
    seen = set(state["seen"])
    quiet = first_run and "--notify-existing" not in args  # first run: every open job is "new"; don't spam them all

    found = []
    for site in cfg["site"]:
        if site["type"] in FETCHERS:  # manual / unknown types are listed only
            found += check_site(site, state, seen, cfg["filter"], dry)

    if dry:
        return
    jobs, error = [] if quiet else sorted(found, key=is_qa), None  # R&D first, QA after
    for i, j in enumerate(jobs):
        try:
            broadcast(j, state)
        except (OSError, SystemExit) as e:  # still save state below, or the next run sends everything again
            error, unsent, jobs = e, {x["key"] for x in jobs[i:]}, jobs[:i]
            urls = {x["url"] for x in found if x["key"] in unsent}
            seen -= unsent  # next run finds and sends these
            state["matches"] = [m for m in state["matches"] if m["url"] not in urls]
            break
    owner = os.environ["TELEGRAM_CHAT_ID"]
    save_daily([j for j in jobs if wants(owner, j, state)], other=[j for j in jobs if not wants(owner, j, state)])
    state["seen"] = sorted(seen)  # ponytail: grows forever; prune old keys if seen.json gets too big
    state["matches"] = state["matches"][-200:]
    try:
        answer_commands(state, cfg)
    except (Exception, SystemExit) as e:
        print(f"Telegram commands failed: {e!r}")
    STATE.write_text(json.dumps(state, indent=1))
    if quiet:
        print("First run: recorded existing jobs, no messages sent.")
    if error:
        sys.exit(f"Telegram sending failed, the rest is retried next run: {error!r}")


def selftest():
    """Assert-based checks for filters, message text, today.json, LinkedIn paging and chat settings. Network-free."""
    f = {"title_exclude": ["senior", "lead", "manager"], "max_years": 1}
    il = "Jerusalem, Israel"
    j = lambda t, d="", loc=il: {"title": t, "desc": d, "location": loc}
    assert matches(j("Software Engineer"), f)
    assert matches(j("Software Engineer", "B.Sc in CS, 0-1 years experience"), f)
    assert not matches(j("Software Engineer", "3+ years of experience in C++"), f)
    assert not matches(j("Software Engineer", "At least 5 years"), f)
    assert not matches(j("Software Engineer", "1-2 years experience as a SW developer"), f)
    assert not matches(j("Software Engineer", "1 – 2 years of experience"), f)
    assert matches(j("Software Engineer", "0-2 years of experience"), f)
    assert matches(j("Software Engineer", "0 to 3 years of experience"), f)
    assert not matches(j("Senior Software Engineer"), f)
    assert not matches(j("Team Lead"), f)
    assert matches(j("Junior Developer", "2+ years nice to have"), f)
    assert not matches(j("Algorithm Student"), {**f, "title_exclude": f["title_exclude"] + ["student"]})
    assert not matches(j("Software Engineer", loc="Pune, India"), f)
    assert matches(j("Engineer", loc="Israel, Yokneam"), f)
    assert matches({**j("Engineer", loc="Київ"), "anywhere": True}, f)
    assert is_chud(j("C++ Developer")) and is_chud(j("Dev", "Сучасний С++17"))  # second one: Cyrillic С
    assert is_chud({**j("Python Dev"), "remote": True}) and not is_chud(j("Python Dev"))
    f["title_exclude"].append("בכיר")
    assert not matches(j("מפתח/ת בכיר/ה"), f)
    assert not matches(j("מפתח/ת", "לפחות 3 שנות ניסיון"), f)
    assert not matches(j("מפתח/ת", "לפחות שנתיים ניסיון"), f)
    assert matches(j("מפתח/ת", "ניסיון של שנה - יתרון"), f)
    # strict 0 experience: one year is already too much, ranges and limits that include 0 are fine
    for d in ("1 year of experience", "1+ years of experience", "one year of experience", "two years of hands-on experience",
              "ניסיון של שנה לפחות בתפקיד – חובה", "שנה+ ניסיון מעשי בבדיקות", "שנת ניסיון בפיתוח", "1 שנה ניסיון"):
        assert not matches(j("Software Engineer", d), f), d
    for d in ("0-1 years of experience", "up to 1 year of experience", "less than a year of experience", "0-1 שנה ניסיון"):
        assert matches(j("Software Engineer", d), f), d
    # junior and student titles: only years tied to experience count
    for t in ("Junior DFT Engineer", "Software Student"):
        for d in ("At least 2 years of experience in DFT", "ניסיון של 2 שנים", "שנתיים ניסיון בפיתוח", "one year of experience"):
            assert not matches(j(t, d), f), (t, d)
        for d in ("We have spent more than 15 years developing the best systems", "At least 2 years left until graduation",
                  "2 years until graduation, experience in C is a plus", "לפחות שנתיים לסיום התואר",
                  "At least one year of studies remaining Experience with lasers"):
            assert matches(j(t, d), f), (t, d)
    assert not matches(j("Senior Student Coordinator"), f)
    assert is_student(j("Verification STUDENT")) and is_student(j("סטודנט/ית לפיתוח")) and is_student(j("Student Intern"))
    assert is_student({**j("NOC Analyst"), "student": True}) and not is_student(j("Junior Developer"))
    jobs = [j("QA Engineer"), j("Software Engineer"), j("בודק/ת תוכנה"), j("Algorithm Developer")]
    assert [x["title"] for x in sorted(jobs, key=is_qa)] == [
        "Software Engineer", "Algorithm Developer", "QA Engineer", "בודק/ת תוכנה"]
    a = {**j("Dev"), "company": "C", "url": "u"}
    assert alert_text({**a, "posted": "2026-11-13"}).endswith("u\n🗓 Posted: 2026-11-13") and alert_text(a).endswith("u")
    # today.json: same day appends, new day wipes, nothing sent still rolls the date
    import tempfile
    p = Path(tempfile.mkdtemp()) / "today.json"
    save_daily([{**a, "desc": " x\n y "}], p, "2026-01-01")
    save_daily([a], p, "2026-01-01")
    d = json.loads(p.read_text(encoding="utf-8"))
    assert d["date"] == "2026-01-01" and len(d["jobs"]) == 2 and d["jobs"][0]["desc"] == "x y"
    save_daily([], p, "2026-01-02")
    assert json.loads(p.read_text(encoding="utf-8")) == {"date": "2026-01-02", "jobs": [], "other_jobs": []}
    save_daily([a], p, "2026-01-02", [{**a, "title": "Pupil", "student": True}])  # not for the owner: kept apart from "jobs"
    d = json.loads(p.read_text(encoding="utf-8"))
    assert len(d["jobs"]) == 1 and [(x["title"], x["student"]) for x in d["other_jobs"]] == [("Pupil", True)]
    # LinkedIn: early stop on an all-seen page, keep partial results on 429, fail on 429 before any job
    global http
    real_http, calls = http, []
    card = lambda i: f'jobPosting:{i}" base-search-card__title">T{i}</h3> base-search-card__subtitle">C</h4> job-search-card__location">Israel</span>'
    def fake(url, data=None):
        calls.append(url)
        if "jobPosting/" in url:
            return ""
        if "keywords=b" in url:
            raise urllib.error.HTTPError(url, 429, "Too Many Requests", None, None)
        return "".join(card(i) for i in range(10))
    site, sleep = {"name": "LinkedIn", "keywords": ["a", "b"], "max_pages": 5, "params": {}}, time.sleep
    http, time.sleep = fake, lambda s: None
    try:
        got = list(fetch_linkedin(site, {f"LinkedIn:{i}" for i in range(10)}))
        assert len(got) == 10 and sum("search?" in u for u in calls) == 2  # 1 page of "a", then 429 on "b"
        site["keywords"] = ["b"]
        try:
            list(fetch_linkedin(site, set()))
            assert False, "429 before any job must raise"
        except urllib.error.HTTPError:
            pass
    finally:
        http, time.sleep = real_http, sleep
    selftest_chats()
    print("selftest ok")


def selftest_chats():
    """Assert-based checks for per-chat toggles and who receives what. Network-free: http and telegram are faked."""
    global http, telegram, DAILY
    import tempfile
    real, sent = (http, telegram, DAILY), []
    DAILY = Path(tempfile.mkdtemp()) / "today.json"  # missing at first: no jobs to catch up on
    os.environ.update(TELEGRAM_TOKEN="x", TELEGRAM_CHAT_ID="1")
    state = new_state({"seen": [], "fails": {}, "matches": [], "subs": [], "tg_offset": 0})  # seen.json from before toggles
    cfg = {"site": [{"name": "S", "type": "fake", "page": "p"}]}

    def say(chat, msg):
        """One bot run in which `chat` sent `msg`; returns the reply."""
        global http
        u = {"update_id": state["tg_offset"], "message": {"chat": {"id": int(chat)}, "text": msg, "from": {}}}
        http = lambda url, data=None: json.dumps({"result": [u]})
        sent.clear()
        answer_commands(state, cfg)
        return [m for c, m in sent if c == chat][-1]

    def got(*jobs):
        """Chats reached when `jobs` are broadcast, as (chat, title) pairs."""
        sent.clear()
        for x in jobs:
            broadcast(x, state)
        return {(c, x["title"]) for c, m in sent for x in jobs if x["title"] in m}

    base = {"company": "C", "location": "Israel", "url": "u", "desc": ""}
    dev, stud = {**base, "title": "Dev", "student": False}, {**base, "title": "Pupil", "student": True}
    telegram = lambda msg, chat=None: sent.append((str(chat or "1"), msg))
    try:
        assert got(dev, stud) == {("1", "Dev")}  # owner default: no student jobs
        assert "Subscribed" in say("2", " StU dent\n") and state["subs"] == ["2"]  # works as the very first message
        assert got(dev, stud) == {("1", "Dev"), ("2", "Dev"), ("2", "Pupil")}
        say("2", "JUNIOR")
        assert got(dev, stud) == {("1", "Dev"), ("2", "Pupil")}
        assert "no jobs" in say("2", "student") and got(dev, stud) == {("1", "Dev")}
        say("2", "junior")
        assert got(dev, stud) == {("1", "Dev"), ("2", "Dev")}
        say("1", "student")  # the owner can toggle too, without affecting others
        assert got(stud) == {("1", "Pupil")}
        say("1", "student")
        state["matches"] = [dev, stud, {k: base[k] for k in ("company", "location", "url")} | {"title": "Old"}]
        say("2", "student")
        assert "Pupil" in say("2", "/seen") and "Pupil" not in say("1", "/seen") and "Old" in say("1", "/seen")
        # today's jobs go to new subscribers, and today's student jobs to whoever turns student on
        save_daily([dev], other=[stud])
        titles = lambda c: [t for t in ("Dev", "Pupil") for x, m in sent if x == c and f"C: {t}\n" in m]
        say("3", "/start")
        assert titles("3") == ["Dev"] and titles("1") == []
        say("3", "hi")
        assert titles("3") == []  # only once
        say("3", "student")
        assert titles("3") == ["Pupil"]
        say("3", "student")
        assert titles("3") == []
        say("3", "/stop")
        say("3", "student")  # first message
        assert titles("3") == ["Dev", "Pupil"]
        say("3", "/stop")
        assert titles("3") == []
        sent.clear()
        catch_up("3", [{**dev, "title": f"T{i}", "url": "u" * 300} for i in range(30)])
        assert len(sent) > 1 and all(len(m) <= 4000 for _, m in sent) and sum(m.count("C: T") for _, m in sent) == 30
        # chud header: owner only, and only while chud is on
        cpp = {**dev, "title": "C++ Dev"}
        loud = lambda: (got(cpp), {c for c, m in sent if "CHUD" in m})[1]
        assert "2" in state["subs"] and loud() == {"1"}
        say("2", "chud")  # friend can't touch it
        assert loud() == {"1"}
        assert "OFF" in say("1", " Chud ") and got(cpp) == {("1", "C++ Dev"), ("2", "C++ Dev")} and loud() == set()
        assert "ON" in say("1", "chud") and loud() == {"1"}
        # DOU jobs: owner only, and only while dou is on; same for /seen and catch-ups
        dou = {**base, "title": "Kyiv Dev", "via": "DOU"}
        assert got(dev, dou) == {("1", "Dev"), ("2", "Dev"), ("1", "Kyiv Dev")}
        say("2", "dou")  # friend can't touch it
        state["matches"].append(dou)
        assert "Kyiv" in say("1", "/seen") and "Kyiv" not in say("2", "/seen")
        save_daily([dou])
        say("4", "hi")
        assert titles("4") == ["Dev"] and not any("Kyiv" in m for _, m in sent)
        say("4", "/stop")
        assert "OFF" in say("1", "DOU") and got(dev, dou) == {("1", "Dev"), ("2", "Dev")}
        assert "ON" in say("1", "dou") and got(dou) == {("1", "Kyiv Dev")}
        # failures: owner only, and only while admin is on
        def fail():
            raise RuntimeError("429")
        FETCHERS["fake"] = lambda site, seen: fail()
        state["fails"]["S"], state["fail_since"]["S"] = 9, time.time() - 9 * 3600
        run = lambda: (sent.clear(), check_site(cfg["site"][0], state, set(), {}, False), [c for c, _ in sent])[2]
        assert "admin" not in say("2", "admin").lower() and not state["admin_off"]  # friend can't touch it
        assert "failing" in say("1", "/sites") and "failing" not in say("2", "/sites")
        assert "S" in say("1", " Admin ") and state["admin_off"] and run() == [] and not state["fail_alerted"]
        say("1", "admin")
        assert run() == ["1"] and run() == []  # alerted once, to the owner
        FETCHERS["fake"] = lambda site, seen: [{**stud, "key": "S:1", "title": "Dev Student"}]
        sent.clear()
        hits = check_site(cfg["site"][0], state, set(), {"title_exclude": [], "max_years": 1}, False)
        assert [c for c, _ in sent] == ["1"] and hits[0]["student"] and state["matches"][-1]["student"]  # recovery notice
        say("2", "/stop")
        assert not state["subs"] and not state["student_on"] and not state["junior_off"]
        say("2", "hi")
        assert got(dev, stud) == {("1", "Dev"), ("2", "Dev")}  # back to defaults
        # a subscriber who blocked the bot is removed along with their toggles
        say("2", "student")
        def blocked(msg, chat=None):
            if chat == "2":
                raise urllib.error.HTTPError("u", 403, "Forbidden", None, None)
        telegram = blocked
        broadcast(dev, state)
        assert not state["subs"] and not state["student_on"]
        # lever marks student positions by commitment, even when the title doesn't say so
        http = lambda url, data=None: json.dumps([{"id": "1", "text": "NOC Analyst", "hostedUrl": "u",
                                                   "categories": {"commitment": "Student", "location": "Israel"}}])
        assert is_student(next(fetch_lever({"name": "L", "company": "l"}, set())))
    finally:
        http, telegram, DAILY = real
        FETCHERS.pop("fake", None)
    # telegram(): a network blip or rate limit is retried, a real rejection isn't
    real_open, sleep, calls = urllib.request.urlopen, time.sleep, []
    def flaky(*errors):
        left = list(errors)
        calls.clear()
        def f(*a, **k):
            calls.append(1)
            if left:
                raise left.pop(0)
            return io.BytesIO(b"{}")
        urllib.request.urlopen = f
    err = lambda code: urllib.error.HTTPError("u", code, "x", None, io.BytesIO(b'{"parameters": {"retry_after": 1}}'))
    time.sleep = lambda s: None
    try:
        flaky(urllib.error.URLError("reset"), err(429))
        telegram("hi")
        assert len(calls) == 3
        flaky(err(403))
        try:
            telegram("hi", "2")
            assert False, "403 must raise"
        except urllib.error.HTTPError:
            assert len(calls) == 1
    finally:
        urllib.request.urlopen, time.sleep = real_open, sleep


if __name__ == "__main__":
    main()
