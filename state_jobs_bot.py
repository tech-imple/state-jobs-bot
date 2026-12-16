#!/usr/bin/env python3
"""
State-wise Govt Jobs & Exam Lifecycle Bot  ->  Google Sheet
===========================================================
Tracks every recruitment from notification to final result. Later stages
(exam date, admit card, answer key, result ...) often arrive weeks or months
after the notification; the bot links them back to the same recruitment.

Google Sheet tabs
  Recruitments  one row per recruitment/exam. Stage columns fill in over time.
  Updates       append-only timeline: one row per stage the bot detects.
  Run Log       one row per source per run (health check).

Daily flow
  1. Load Recruitments + Updates from the sheet.
  2. Scrape: state job pages, admit-card/result/answer-key/exam-date pages,
     and RSS feeds of state job blogs.
  3. For each item: detect its stage, find the recruitment it belongs to
     (same organization + similar exam words), or create a new recruitment.
  4. Add an Updates row only for stages not seen before for that recruitment.
     Also detects "Last Date Extended" and "Vacancy Revised" automatically.
  5. Write back: Recruitments (only the bot's own columns A-R, so your own
     columns to the right are kept), append Updates and Run Log.

Env vars: GSHEET_ID, GOOGLE_CREDS_JSON (else writes output/*.csv for testing)
Run:      python state_jobs_bot.py [--only SOURCE] [--dry-run]
"""

import argparse
import csv
import hashlib
import json
import logging
import os
import random
import re
import time
from datetime import date, datetime, timedelta, timezone
from html import unescape
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

IST = timezone(timedelta(hours=5, minutes=30))
log = logging.getLogger("state_jobs_bot")

# ================================================================ SHEET LAYOUT
REC_TAB, UPD_TAB, LOG_TAB = "Recruitments", "Updates", "Run Log"
REC_COLS = ["Recruitment ID", "State", "Organization", "Exam / Post Name", "Vacancies",
            "Qualification", "Notification", "Last Date", "Exam Date", "Admit Card",
            "Answer Key", "Result", "Current Stage", "Last Update",
            "Notification Link", "Latest Update Link", "Sources", "Match Key"]
UPD_COLS = ["Update ID", "Detected On", "Recruitment ID", "Stage", "State",
            "Organization", "Title", "Event Date", "Link", "Source", "Match"]
LOG_COLS = ["Run At (IST)", "Source", "Pages", "Items Found", "New Updates", "Status"]

# Stage -> Recruitments column that stores the date the bot first saw it.
STAGE_COLUMN = {"Notification": "Notification", "Admit Card": "Admit Card",
                "Answer Key": "Answer Key", "Result": "Result"}
STAGE_ORDER = ["Notification", "Last Date Extended", "Vacancy Revised", "Exam Date",
               "Admit Card", "Answer Key", "Result", "Cut Off", "Marks",
               "Interview / DV", "Final Result"]

# ===================================================================== SOURCES
# kind "state_pages": one page per state, every row is a job notification.
# kind "update_page": one page listing a single stage for all exams.
# kind "rss":         a state job blog; stage is detected from each post title.
SOURCES = {
    "linkingsky": {
        "kind": "state_pages",
        "index": "https://linkingsky.com/government-exams/government-jobs-by-states.html",
        "state_href_re": r"government-jobs-in-([a-z\-]+)\.html$",
        "posts_has_count": True,
    },
    "freejobalert": {
        "kind": "state_pages",
        "states": {s: f"https://www.freejobalert.com/{s}-government-jobs/" for s in [
            "ap", "assam", "bihar", "chhattisgarh", "delhi", "gujarat", "hp", "haryana",
            "jharkhand", "karnataka", "kerala", "maharashtra", "mp", "odisha", "punjab",
            "rajasthan", "tn", "telangana", "uttarakhand", "up", "wb"]},
    },
    "fja-admit-card":   {"kind": "update_page", "stage": "Admit Card",
                         "url": "https://www.freejobalert.com/admit-card/"},
    "fja-exam-dates":   {"kind": "update_page", "stage": "Exam Date",
                         "url": "https://www.freejobalert.com/exam-dates/"},
    "fja-answer-key":   {"kind": "update_page", "stage": "Answer Key",
                         "url": "https://www.freejobalert.com/answer-key/"},
    "fja-results":      {"kind": "update_page", "stage": "Result",
                         "url": "https://www.freejobalert.com/exam-results/"},
    "fja-cutoff":       {"kind": "update_page", "stage": "Cut Off",
                         "url": "https://www.freejobalert.com/cutoff-marks/"},
    "fja-interview":    {"kind": "update_page", "stage": "Interview / DV",
                         "url": "https://www.freejobalert.com/interview-results/"},
    "ls-admit-card":    {"kind": "update_page", "stage": "Admit Card",
                         "url": "https://linkingsky.com/government-exams/Admit_Cards.html"},
    "ls-exam-dates":    {"kind": "update_page", "stage": "Exam Date",
                         "url": "https://linkingsky.com/government-exams/Exam_Dates.html"},
    "ls-answer-key":    {"kind": "update_page", "stage": "Answer Key",
                         "url": "https://linkingsky.com/government-exams/Answer_Keys.html"},
    "ls-results":       {"kind": "update_page", "stage": "Result",
                         "url": "https://linkingsky.com/government-exams/Test_Results.html"},
    "biharjob":         {"kind": "rss", "home_state": "Bihar",
                         "feed": "https://biharjob.co.in/feed/"},
    "assamcareer":      {"kind": "rss", "home_state": "Assam",
                         "feed": "https://www.assamcareer.com/feeds/posts/default?alt=rss"},
    "marugujarat":      {"kind": "rss", "home_state": "Gujarat",
                         "feed": "https://www.marugujarat.in/feed/"},
    "mahabharti":       {"kind": "rss", "home_state": "Maharashtra",
                         "feed": "https://mahabharti.in/feed/"},
    "haryanajobalert":  {"kind": "rss", "home_state": "Haryana",
                         "feed": "https://haryanajobalert.in/feed/"},
    "odishajobsdesk":   {"kind": "rss", "home_state": "Odisha",
                         "feed": "https://odishajobsdesk.in/feed/"},
}

# ============================================================ STAGE DETECTION
STAGE_PATTERNS = [  # first match wins - order matters
    ("Final Result", r"final (result|selection)|selection list|final merit"),
    ("Answer Key", r"answer key|response sheet|objection"),
    ("Result", r"\bresult|merit list|score ?card"),
    ("Cut Off", r"cut ?off"),
    ("Marks", r"\bmarks\b"),
    ("Interview / DV", r"interview (date|schedule|call|letter)|document verification|\bdv\b"),
    ("Admit Card", r"admit card|hall ticket|call letter|exam city|city intimation|city slip"),
    ("Exam Date", r"exam (date|schedule|calendar|time ?table)|exam on\b|exam will be held"),
    ("Last Date Extended", r"last date extend|date extended|extended till|extension"),
    ("Vacancy Revised", r"vacanc(y|ies) (increase|revis|hike)|posts? increase"),
    ("Notification", r"recruitment|notification|vacanc|bharti|bharati|apply online|"
                     r"walk[- ]?in|\bposts?\b|\bjobs?\b|online form"),
]
SKIP_TITLES = re.compile(r"\b(syllabus|exam pattern|previous (year )?papers?|admission|"
                         r"scholarship|counselling|how to|salary|preparation|mock test|"
                         r"books?|study plan|current affairs)\b", re.I)


def detect_stage(title, default=None):
    if SKIP_TITLES.search(title) and not re.search(r"admit|result|answer key", title, re.I):
        return None
    for stage, rx in STAGE_PATTERNS:
        if re.search(rx, title, re.I):
            # a stage page row titled "XYZ Recruitment 2026" is still that page's stage
            if stage == "Notification" and default:
                return default
            return stage
    return default


# ===================================================================== STATES
STATE_ALIASES = {
    "andhra-pradesh": "Andhra Pradesh", "ap": "Andhra Pradesh",
    "arunachal-pradesh": "Arunachal Pradesh", "assam": "Assam", "bihar": "Bihar",
    "chhattisgarh": "Chhattisgarh", "delhi": "Delhi", "goa": "Goa", "gujarat": "Gujarat",
    "haryana": "Haryana", "himachal-pradesh": "Himachal Pradesh", "hp": "Himachal Pradesh",
    "jammu-and-kashmir": "Jammu and Kashmir", "jharkhand": "Jharkhand",
    "karnataka": "Karnataka", "kerala": "Kerala", "madhya-pradesh": "Madhya Pradesh",
    "mp": "Madhya Pradesh", "maharashtra": "Maharashtra", "manipur": "Manipur",
    "meghalaya": "Meghalaya", "mizoram": "Mizoram", "nagaland": "Nagaland",
    "orissa": "Odisha", "odisha": "Odisha", "punjab": "Punjab", "rajasthan": "Rajasthan",
    "sikkim": "Sikkim", "tamil-nadu": "Tamil Nadu", "tn": "Tamil Nadu",
    "telangana": "Telangana", "tripura": "Tripura", "union-territories": "Union Territories",
    "uttar-pradesh": "Uttar Pradesh", "up": "Uttar Pradesh", "uttaranchal": "Uttarakhand",
    "uttarakhand": "Uttarakhand", "west-bengal": "West Bengal", "wb": "West Bengal",
}
STATE_HINTS = {
    "Bihar": r"bihar|bpsc|bssc|csbc|bpssc|bsphcl|biada|patna",
    "Uttar Pradesh": r"\bup\b|uttar pradesh|upsssc|uppsc|uppbpb|lucknow",
    "Assam": r"assam|\bapsc\b|slprb|guwahati",
    "Gujarat": r"gujarat|gpsc|gsssb|ojas|gsrtc|ahmedabad|surat|vadodara",
    "Maharashtra": r"maharashtra|mpsc|mumbai|pune|nagpur|msrtc",
    "Haryana": r"haryana|hpsc|hssc|gurugram|faridabad",
    "Odisha": r"odisha|orissa|opsc|ossc|osssc|bhubaneswar",
    "Rajasthan": r"rajasthan|rpsc|rssb|rsmssb|jaipur",
    "Madhya Pradesh": r"madhya pradesh|\bmp\b|mppsc|mpesb|vyapam|bhopal|indore",
    "Jharkhand": r"jharkhand|jpsc|jssc|ranchi",
    "West Bengal": r"west bengal|\bwb\b|wbpsc|wbssc|kolkata",
    "Punjab": r"punjab|ppsc|psssb", "Himachal Pradesh": r"himachal|hppsc|hprca|shimla",
    "Uttarakhand": r"uttarakhand|ukpsc|uksssc|dehradun",
    "Tamil Nadu": r"tamil nadu|tnpsc|tnusrb|chennai", "Kerala": r"kerala",
    "Karnataka": r"karnataka|bengaluru|bangalore", "Telangana": r"telangana|tspsc|tgpsc|hyderabad",
    "Andhra Pradesh": r"andhra|appsc|vijayawada|visakhapatnam", "Delhi": r"\bdelhi\b|dsssb",
}
CENTRAL_HINTS = (r"\b(ssc|upsc|rrb|ibps|sbi|rbi|lic|nabard|sebi|drdo|isro|bsf|crpf|cisf|itbp|"
                 r"ssb|assam rifles|army|navy|air force|coast guard|india post|gds|kvs|nvs|"
                 r"aiims|esic|epfo|fci|ongc|ntpc|bhel|gail|iocl|hal|bel|coal india|nhpc|"
                 r"powergrid|ctet|ugc net|csir|icmr|nta|bank of)\b")


def detect_state(text, fallback):
    t = text.lower()
    if re.search(CENTRAL_HINTS, t):       # central bodies first: "Bank of Maharashtra", "AIIMS Patna"
        return "All India (Central)"
    for state, rx in STATE_HINTS.items():
        if re.search(rx, t):
            return state
    return fallback


# ==================================================================== HELPERS
session = requests.Session()
session.headers.update({
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
    "Accept-Language": "en-IN,en;q=0.9"})


def fetch(url, retries=3):
    for attempt in range(1, retries + 1):
        try:
            r = session.get(url, timeout=30)
            if r.status_code == 200:
                return r.text
            log.warning("HTTP %s on %s (try %d)", r.status_code, url, attempt)
        except requests.RequestException as e:
            log.warning("%s on %s (try %d)", e, url, attempt)
            if "NameResolution" in str(e) or "Name or service not known" in str(e):
                return None          # domain does not exist - retrying won't help
        time.sleep(4 * attempt)
    return None


def pause():
    time.sleep(random.uniform(2, 4))


def clean(text):
    return re.sub(r"\s+", " ", unescape(text or "")).strip()


DATE_RE = re.compile(r"(\d{1,2})[-/.](\d{1,2})[-/.](\d{2,4})")
WORD_DATE_RE = re.compile(r"(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]{3,9})\.?,?\s+(\d{4})")
MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def parse_date(text):
    text = text or ""
    m = DATE_RE.search(text)
    if m:
        d, mth, y = m.groups()
        y = int(y) + 2000 if len(y) == 2 else int(y)
        try:
            return date(y, int(mth), int(d)).isoformat()
        except ValueError:
            pass
    m = WORD_DATE_RE.search(text)
    if m and m.group(2)[:3].lower() in MONTHS:
        try:
            return date(int(m.group(3)), MONTHS[m.group(2)[:3].lower()], int(m.group(1))).isoformat()
        except ValueError:
            pass
    return ""


def date_after(text, phrase_rx):
    """First date that follows one of the phrases, e.g. 'Last Date: 20/01/2027'."""
    for m in re.finditer(r"(?:" + phrase_rx + r")\b[^0-9a-z]{0,25}(.{0,40})", text or "", re.I):
        d = parse_date(m.group(1))
        if d:
            return d
    return ""


def find_vacancies(text):
    """'1,748 Posts' / '131 Lower Primary (LP) Teacher Posts' -> count (never a year)."""
    for m in re.finditer(r"(\d[\d,]*)\s*[A-Za-z()&/\- ]{0,40}?\b(?:posts?|vacanc\w*|पद)",
                         text or "", re.I):
        n = m.group(1).replace(",", "")
        if n.isdigit() and not 2000 <= int(n) <= 2100:
            return n
    return ""


def h(*parts):
    return hashlib.sha1("|".join(parts).encode()).hexdigest()[:10]


# =============================================================== MATCHING KEYS
STOP = set("""recruitment notification notice advertisement advt admit card hall ticket call
letter answer key keys result results exam exams date dates schedule out released release
download check link here apply online offline form for of the and in to a an by on at with
posts post vacancy vacancies various new pdf official live now city intimation slip final
merit list cut off marks score scorecard interview document verification dv last extended
extension increased revised walk walkin jobs job bharti bharati declared expected soon
announced time table calendar will be held through via get details""".split())
LEVEL_WORDS = set("prelims preliminary mains main tier phase stage cbt skill test pet pst "
                  "physical written typing".split())


def org_key(org, title=""):
    """'Bihar Industrial Area Development Authority (BIADA)' -> 'biada'."""
    for s in (org, title):
        m = re.search(r"\(([A-Za-z][A-Za-z&.\- ]{1,14})\)", s or "")
        if m:
            return re.sub(r"[^a-z0-9]", "", m.group(1).lower())
    for s in (org, title):
        for w in re.findall(r"[A-Za-z][A-Za-z&]+", s or ""):
            if w.isupper() and len(w) >= 2:
                return w.lower().replace("&", "")
    words = re.findall(r"[a-z]+", (org or title).lower())
    return "".join(w[0] for w in words[:6]) if len(words) > 2 else "".join(words)


def exam_tokens(post, org=""):
    """Distinctive words of the exam name - stage words, years, counts removed."""
    text = (post or "").lower()
    text = re.sub(r"\d{1,3}(?:,\d{2,3})+|\d+\s*(?:posts?|vacanc\w*)", " ", text)
    ok = org_key(org, post)
    toks = set()
    for t in re.findall(r"[a-z]+|\d+(?:\.\d+)?", text):
        if t in STOP or t in LEVEL_WORDS or t == ok:
            continue
        if t.isdigit() and (len(t) >= 3 or 2000 <= int(t) <= 2100):
            continue           # years and vacancy counts change between stages
        if len(t) == 1 and not t.isdigit():
            continue
        toks.add(t)
    return toks


def similarity(a, b):
    if not a or not b:
        return 0.0
    return len(a & b) / min(len(a), len(b))


# =================================================================== SCRAPING
HEADER_MAP = [
    ("posted", None), ("post date", None), ("added", None),
    ("organization", "org"), ("organisation", "org"), ("recruitment board", "org"),
    ("board", "org"), ("department", "org"),
    ("exam date", "event_date"),
    ("exam", "post"), ("post name", "post"), ("posts", "post"), ("details", "post"),
    ("notification", "post"),
    ("qualification", "qualification"), ("education", "qualification"),
    ("vacanc", "vacancies"),
    ("last date", "last_date"), ("deadline", "last_date"), ("closing", "last_date"),
    ("more info", "link"), ("get details", "link"),
]


def map_headers(cells):
    out = {}
    for i, txt in enumerate(cells):
        t = txt.lower()
        for key, field in HEADER_MAP:
            if key in t:
                if field and field not in out.values():
                    out[i] = field
                break
    return out


def item(**kw):
    base = dict(source="", stage=None, state="", org="", post="", title="", vacancies="",
                qualification="", last_date="", event_date="", notif_link="", link="",
                page="")
    base.update(kw)
    return base


def parse_table(html, page_url, source, stage, state=None, posts_has_count=False):
    soup = BeautifulSoup(html, "lxml")
    out, hmap = [], None
    for tr in soup.select("table tr"):
        ths, tds = tr.find_all("th"), tr.find_all("td")
        texts = [clean(c.get_text(" ")) for c in (ths or tds)]
        cand = map_headers(texts)
        if ths or (len(cand) >= 2 and not any(DATE_RE.search(t) for t in texts)):
            if len(cand) >= 2:
                hmap = cand
            continue
        if not hmap or len(tds) < 2:
            continue
        row = item(source=source, page=page_url)
        for i, td in enumerate(tds):
            f = hmap.get(i)
            if not f:
                continue
            a = td.find("a", href=True)
            if f == "link":
                row["link"] = urljoin(page_url, a["href"]) if a else ""
                continue
            row[f] = clean(td.get_text(" "))
            if f == "org" and a:
                row["notif_link"] = urljoin(page_url, a["href"])
            if f == "post" and a and not row["link"]:
                row["link"] = urljoin(page_url, a["href"])
        if not (row["org"] or row["post"]):
            continue
        row["last_date"] = parse_date(row["last_date"]) or row["last_date"]
        row["event_date"] = parse_date(row["event_date"])
        if posts_has_count:
            m = re.match(r"^\s*(\d[\d,]*)\s+(.*)$", row["post"])
            if m:
                row["vacancies"], row["post"] = m.group(1).replace(",", ""), m.group(2)
        row["vacancies"] = row["vacancies"] or find_vacancies(row["post"])
        row["title"] = f'{row["org"]} {row["post"]}'.strip()
        row["stage"] = detect_stage(row["title"], stage) if stage != "Notification" else "Notification"
        if row["stage"] is None:
            continue
        row["state"] = detect_state(row["title"], state or "All India (Central)")
        if row["stage"] == "Exam Date" and not row["event_date"]:
            row["event_date"] = date_after(row["title"], r"exam date|exam on|held on")
        out.append(row)
    return out


def scrape_state_pages(name, cfg):
    pages = {k: v for k, v in cfg.get("states", {}).items()}
    if cfg.get("index"):
        html = fetch(cfg["index"])
        if html:
            rx = re.compile(cfg["state_href_re"])
            for a in BeautifulSoup(html, "lxml").find_all("a", href=True):
                m = rx.search(a["href"])
                if m:
                    pages[m.group(1)] = urljoin(cfg["index"], a["href"])
    items = []
    for slug, url in pages.items():
        pause()
        html = fetch(url)
        if html:
            state = STATE_ALIASES.get(slug, slug.replace("-", " ").title())
            items += parse_table(html, url, name, "Notification", state,
                                 cfg.get("posts_has_count", False))
    return items, len(pages)


def scrape_update_page(name, cfg):
    html = fetch(cfg["url"])
    if not html:
        return None, 1
    return parse_table(html, cfg["url"], name, cfg["stage"]), 1


def blog_item(name, cfg, title, link, body_html=""):
    stage = detect_stage(title) if title else None
    if not stage:
        return None
    body_soup = BeautifulSoup(body_html, "lxml") if body_html else None
    body = clean(body_soup.get_text(" ")) if body_soup else ""
    pdf = body_soup.find("a", href=re.compile(r"\.pdf($|\?)", re.I)) if body_soup else None
    org = re.split(r"\s+(?:recruitment|bharti|vacancy|notification|admit|answer|result|"
                   r"exam|hall|cut|final|jobs?)\b", title, maxsplit=1, flags=re.I)[0]
    row = item(source=name, stage=stage, title=title, org=org.strip(" -–:|"),
               post=title, link=link, page=link,
               state=detect_state(title, cfg["home_state"]),
               vacancies=find_vacancies(title) or find_vacancies(body[:400]),
               last_date=date_after(title + " " + body,
                                    r"last date|closing date|apply (?:on|before|till|by)|अंतिम तिथि"),
               notif_link=pdf["href"] if pdf else "")
    if stage == "Exam Date":
        row["event_date"] = date_after(title + " " + body,
                                       r"exam date|exam on|held on|exam will be held on")
    return row


POST_URL = re.compile(r"/\d{4}/\d{2}/[^/]+|/[a-z0-9]+(?:-[a-z0-9]+){2,}/?$", re.I)


def html_post_links(html, base):
    """Fallback when a 'feed' returns a web page: read the post links on it."""
    host = re.sub(r"^https?://(www\.)?", "", base).split("/")[0]
    seen, out = set(), []
    for a in BeautifulSoup(html, "lxml").find_all("a", href=True):
        href = urljoin(base, a["href"]).split("#")[0]
        title = clean(a.get_text(" "))
        if host not in href or href in seen or len(title) < 25 or not POST_URL.search(href):
            continue
        seen.add(href)
        out.append((title, href))
    return out


def scrape_rss(name, cfg):
    text = fetch(cfg["feed"])
    if not text:
        return None, 1
    out = []
    soup = BeautifulSoup(text, "xml")
    entries = soup.find_all(["item", "entry"])
    if entries:
        for it in entries:
            title = clean(it.title.get_text() if it.title else "")
            lt = it.find("link")
            link = (lt.get("href") or clean(lt.get_text())) if lt else ""
            body_tag = it.find("encoded") or it.find("description") or it.find("content") \
                or it.find("summary")
            row = blog_item(name, cfg, title, link, body_tag.get_text() if body_tag else "")
            if row:
                out.append(row)
    else:   # not a feed (site returned its web page) -> read post titles + links
        log.info("  [%s] no feed items - reading post links from the page", name)
        for title, link in html_post_links(text, cfg["feed"]):
            row = blog_item(name, cfg, title, link)
            if row:
                out.append(row)
    return out, 1


SCRAPERS = {"state_pages": scrape_state_pages, "update_page": scrape_update_page,
            "rss": scrape_rss}


# ================================================================ CORE LOGIC
class Tracker:
    def __init__(self, recs, upd_ids, today):
        self.recs = recs                      # list of dicts (sheet order kept)
        self.upd_ids = upd_ids
        self.today = today
        self.by_org = {}
        for r in recs:
            if r.get("Recruitment ID"):
                self._index(r)
        self.new_updates = []

    def _index(self, r):
        ok, _, toks = r["Match Key"].partition("|")
        r["_toks"] = set(toks.split()) if toks else set()
        self.by_org.setdefault(ok, []).append(r)

    def find(self, it):
        ok = org_key(it["org"], it["title"])
        toks = exam_tokens(it["post"] or it["title"], it["org"])
        cands = self.by_org.get(ok, [])
        best, score = None, 0.0
        for r in cands:
            s = similarity(toks, r["_toks"])
            if s > score:
                best, score = r, s
        if best and score >= 0.6:
            return best, f"auto ({score:.0%})", ok, toks
        open_cands = [r for r in cands if r["Current Stage"] != "Final Result"]
        if not toks and len(open_cands) == 1:
            return open_cands[0], "check - matched on organization only", ok, toks
        return None, "", ok, toks

    def add_update(self, rec, stage, it, match, event_date=""):
        uid = "U" + h(rec["Recruitment ID"], stage, event_date or "")
        if uid in self.upd_ids:
            return False
        self.upd_ids.add(uid)
        self.new_updates.append({
            "Update ID": uid, "Detected On": self.today, "Recruitment ID": rec["Recruitment ID"],
            "Stage": stage, "State": rec["State"], "Organization": rec["Organization"],
            "Title": it["title"][:250], "Event Date": event_date, "Link": it["link"] or it["notif_link"],
            "Source": it["source"], "Match": match})
        col = STAGE_COLUMN.get(stage)
        if col and not rec[col]:
            rec[col] = self.today
        if STAGE_ORDER.index(stage) >= STAGE_ORDER.index(rec["Current Stage"] or "Notification") \
                or not rec["Current Stage"]:
            rec["Current Stage"] = stage
        rec["Last Update"] = self.today
        rec["Latest Update Link"] = it["link"] or it["notif_link"] or rec["Latest Update Link"]
        if it["source"] not in rec["Sources"].split(", "):
            rec["Sources"] = ", ".join(x for x in [rec["Sources"], it["source"]] if x)
        return True

    def process(self, it):
        rec, match, ok, toks = self.find(it)
        stage = it["stage"]
        if rec is None:
            rec = {c: "" for c in REC_COLS}
            rec.update({
                "Recruitment ID": "R" + h(it["source"], it["title"], it["link"]),
                "State": it["state"], "Organization": it["org"] or it["title"][:60],
                "Exam / Post Name": it["post"] or it["title"],
                "Vacancies": it["vacancies"], "Qualification": it["qualification"],
                "Last Date": it["last_date"], "Notification Link": it["notif_link"] or it["link"],
                "Match Key": ok + "|" + " ".join(sorted(toks))})
            self.recs.append(rec)
            self._index(rec)
            match = "new" if stage == "Notification" else "new - notification not seen"
            return self.add_update(rec, stage, it, match, it["event_date"] or it["last_date"])

        added = False
        if stage == "Notification":
            # same notification again: look for changed last date / vacancies
            if it["last_date"] and rec["Last Date"] and it["last_date"] > rec["Last Date"]:
                added |= self.add_update(rec, "Last Date Extended", it, match, it["last_date"])
                rec["Last Date"] = it["last_date"]
            if it["vacancies"] and rec["Vacancies"] and it["vacancies"] != rec["Vacancies"]:
                added |= self.add_update(rec, "Vacancy Revised", it, match, it["vacancies"])
                rec["Vacancies"] = it["vacancies"]
            for f_rec, f_it in (("Last Date", "last_date"), ("Vacancies", "vacancies"),
                                ("Qualification", "qualification")):
                rec[f_rec] = rec[f_rec] or it[f_it]
            if it["notif_link"] and not rec["Notification Link"]:
                rec["Notification Link"] = it["notif_link"]
            return added
        if stage == "Last Date Extended" and it["last_date"]:
            rec["Last Date"] = max(rec["Last Date"], it["last_date"])
        if stage == "Exam Date" and it["event_date"]:
            rec["Exam Date"] = it["event_date"]
        elif stage == "Exam Date" and not rec["Exam Date"]:
            rec["Exam Date"] = "announced " + self.today
        return self.add_update(rec, stage, it, match, it["event_date"] or it["last_date"])


# ==================================================================== STORAGE
class SheetStore:
    def __init__(self, sheet_id, creds_json):
        import gspread
        from google.oauth2.service_account import Credentials
        self.gspread = gspread
        creds = Credentials.from_service_account_info(
            json.loads(creds_json), scopes=["https://www.googleapis.com/auth/spreadsheets"])
        self.sh = gspread.authorize(creds).open_by_key(sheet_id)
        self.rec = self._tab(REC_TAB, REC_COLS)
        self.upd = self._tab(UPD_TAB, UPD_COLS)
        self.log = self._tab(LOG_TAB, LOG_COLS)

    def _tab(self, name, header):
        try:
            ws = self.sh.worksheet(name)
        except self.gspread.WorksheetNotFound:
            ws = self.sh.add_worksheet(name, rows=1000, cols=len(header))
        first = ws.row_values(1)[:len(header)]
        if not first:
            ws.update([header], "A1")
            ws.freeze(rows=1)
        elif first != header:
            raise SystemExit(f'Tab "{name}": first {len(header)} headers changed - restore them.')
        return ws

    def _rec_rows(self):
        vals = self.rec.get_all_values()[1:]
        return [dict(zip(REC_COLS, (v + [""] * len(REC_COLS))[:len(REC_COLS)])) for v in vals]

    def load(self):
        recs = self._rec_rows()
        self.loaded_rows = len(recs)
        backup(REC_TAB, self.rec.get_all_values())     # full copy, incl. your own columns
        backup(UPD_TAB, self.upd.get_all_values())
        upd_ids = set(self.upd.col_values(1)[1:])
        return recs, upd_ids

    def save(self, recs, updates, log_rows):
        """Never deletes or clears anything.
        - Updates / Run Log: append new rows at the bottom only.
        - Recruitments: existing rows -> only EMPTY cells are filled, plus the
          bot-owned status cells (Current Stage, Last Update, Latest Update Link,
          Sources) and Last Date / Vacancies when a change was detected.
          New recruitments -> appended at the bottom.
        - Values are written exactly as given (RAW), never re-interpreted."""
        if updates:   # timeline first: if anything fails later, nothing is lost
            self.upd.append_rows([[u[c] for c in UPD_COLS] for u in updates],
                                 value_input_option="RAW")
        if recs:
            current = self._rec_rows()     # re-read: keep anything edited during the run
            if len(current) < self.loaded_rows or len(recs) < len(current):
                raise SystemExit("Safety stop: Recruitments has fewer rows than expected - "
                                 "nothing written to Recruitments. Check the sheet.")
            last_col = chr(ord("A") + len(REC_COLS) - 1)
            changes = []
            for i, (old, new) in enumerate(zip(current, recs), start=2):
                if old["Recruitment ID"] != new["Recruitment ID"]:
                    raise SystemExit(f"Safety stop: row {i} changed while the bot ran "
                                     "(rows sorted/inserted?) - nothing written. Re-run.")
                row = [merge_cell(c, old[c], new[c]) for c in REC_COLS]
                if row != [old[c] for c in REC_COLS]:
                    changes.append({"range": f"A{i}:{last_col}{i}", "values": [row]})
            if changes:
                self.rec.batch_update(changes, value_input_option="RAW")
            extra = recs[len(current):]
            if extra:
                self.rec.append_rows([[r[c] for c in REC_COLS] for r in extra],
                                     value_input_option="RAW", table_range="A1")
        if log_rows:
            self.log.append_rows(log_rows, value_input_option="RAW")


BOT_OWNED = {"Current Stage", "Last Update", "Latest Update Link", "Sources"}
BOT_MAY_UPDATE = {"Last Date", "Vacancies", "Exam Date"}   # only when the bot saw a change


def merge_cell(col, old, new):
    """Decide what goes into one existing cell. Never blanks a filled cell."""
    if not new:
        return old                      # bot has nothing -> keep what's there
    if not old:
        return new                      # empty cell -> fill it
    if col in BOT_OWNED or col in BOT_MAY_UPDATE:
        return new                      # status / detected change
    return old                          # anything else you or the bot wrote stays


def backup(name, values):
    """Save a full copy of a tab before writing. GitHub keeps these 90 days."""
    os.makedirs("backups", exist_ok=True)
    stamp = datetime.now(IST).strftime("%Y-%m-%d_%H%M")
    with open(os.path.join("backups", f"{stamp}_{name}.csv"), "w", newline="",
              encoding="utf-8-sig") as f:
        csv.writer(f).writerows(values)


class CsvStore:
    def __init__(self, folder="output"):
        os.makedirs(folder, exist_ok=True)
        self.p = {n: os.path.join(folder, f"{n}.csv") for n in (REC_TAB, UPD_TAB, LOG_TAB)}
        for n, hdr in ((REC_TAB, REC_COLS), (UPD_TAB, UPD_COLS), (LOG_TAB, LOG_COLS)):
            if not os.path.exists(self.p[n]):
                with open(self.p[n], "w", newline="", encoding="utf-8-sig") as f:
                    csv.writer(f).writerow(hdr)

    def load(self):
        with open(self.p[REC_TAB], encoding="utf-8-sig") as f:
            recs = list(csv.DictReader(f))
        with open(self.p[UPD_TAB], encoding="utf-8-sig") as f:
            ids = {r["Update ID"] for r in csv.DictReader(f)}
        return recs, ids

    def save(self, recs, updates, log_rows):
        with open(self.p[REC_TAB], "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=REC_COLS, extrasaction="ignore")
            w.writeheader()
            w.writerows(recs)
        with open(self.p[UPD_TAB], "a", newline="", encoding="utf-8-sig") as f:
            csv.DictWriter(f, fieldnames=UPD_COLS).writerows(updates)
        with open(self.p[LOG_TAB], "a", newline="", encoding="utf-8-sig") as f:
            csv.writer(f).writerows(log_rows)


# ======================================================================= MAIN
def run(only=None, dry_run=False, today=None):
    sid, creds = os.getenv("GSHEET_ID"), os.getenv("GOOGLE_CREDS_JSON")
    store = SheetStore(sid, creds) if (sid and creds) else CsvStore()
    recs, upd_ids = store.load()
    now = datetime.now(IST)
    today = today or now.date().isoformat()
    tracker = Tracker(recs, upd_ids, today)
    log_rows = []

    # Notifications first, so later-stage pages can match into today's new recruitments.
    order = sorted(SOURCES.items(), key=lambda kv: kv[1]["kind"] != "state_pages")
    for name, cfg in order:
        if only and name != only:
            continue
        try:
            items, pages = SCRAPERS[cfg["kind"]](name, cfg)
        except Exception as e:
            log.exception("%s failed", name)
            log_rows.append([now.strftime("%Y-%m-%d %H:%M"), name, 0, 0, 0, f"error: {e}"[:200]])
            continue
        if items is None:
            log_rows.append([now.strftime("%Y-%m-%d %H:%M"), name, pages, 0, 0, "could not fetch"])
            continue
        before = len(tracker.new_updates)
        for it in items:
            tracker.process(it)
        added = len(tracker.new_updates) - before
        log.info("%-16s %4d items  %3d new updates", name, len(items), added)
        log_rows.append([now.strftime("%Y-%m-%d %H:%M"), name, pages, len(items), added,
                         "ok" if items else "no rows parsed - check page"])

    for r in tracker.recs:
        r.pop("_toks", None)
    log.info("New updates this run: %d", len(tracker.new_updates))
    if dry_run:
        for u in tracker.new_updates[:60]:
            print(f'{u["Stage"]:<18} {u["State"]:<20} {u["Title"][:60]:<60} [{u["Match"]}]')
        return tracker
    store.save(tracker.recs, tracker.new_updates, log_rows)
    return tracker


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", help="run one source, e.g. biharjob or fja-admit-card")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    run(a.only, a.dry_run)
