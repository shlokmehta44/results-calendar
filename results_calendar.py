#!/usr/bin/env python3
"""
NSE results calendar
====================

Each run:
  1. Gets the current list of NSE F&O stocks and adds the staples, paints and
     liquor names in WATCHLIST below.
  2. Reads board meeting notices from five sources: BSE's forthcoming results
     list, NSE's event calendar and board meetings list, and NSE's two feeds of
     today's filings (board meetings, and all company announcements). BSE and
     NSE's main website refuse GitHub's servers, so on GitHub the two NSE feeds
     do the work; they hold the day's filings, so the job runs every 3 hours.
  3. Keeps the meetings called for financial results, for those companies only.
  4. Writes three files next to this script:
       results.ics   the calendar your phone or computer subscribes to
       events.json   every results date found so far (the script's memory)
       last_run.txt  what happened on the latest run

It runs every night at 10 pm India time on GitHub Actions
(.github/workflows/results-calendar.yml). It needs Python 3.8 or later and no
extra packages, so it can also be run by hand:  python3 results_calendar.py
"""

import csv
import gzip
import html
import http.cookiejar
import io
import json
import re
import sys
import urllib.request
import zlib
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote

# ---------------------------------------------------------------------------
# EDIT HERE
# ---------------------------------------------------------------------------

# Staples, paints and liquor names tracked on top of the F&O list (NSE symbols).
# Names that are also in F&O can stay here; nothing is added twice.
WATCHLIST = """
HINDUNILVR ITC NESTLEIND BRITANNIA TATACONSUM DABUR MARICO GODREJCP COLPAL
EMAMILTD JYOTHYLAB PGHH GILLETTE BAJAJCON HONASA ZYDUSWELL VBL CCL KWIL AWL
GODFRYPHLP VSTIND HATSUN HERITGFOOD DODLA PARAGMILK MILKYMIST BIKAJI
PATANJALI KRBL LTFOODS BECTORFOOD
ASIANPAINT BERGEPAINT KANSAINER INDIGOPNTS SHALPAINTS JSWDULUX PIDILITIND
UNITDSPR UBL RADICO ABDL TI GLOBUSSPR SULA PICCADIL SDBL ASALCBR GMBREW
""".split()

# Companies tracked by name because they are not listed yet. Any NSE company
# whose name contains one of these is added once it appears on NSE.
WATCH_NAMES = ["ASPRI SPIRITS"]

# Dates announced before the checker could see them:
# (NSE symbol, board meeting date as YYYY-MM-DD, note shown in the calendar).
# If NSE later gives a date for the same company and quarter, NSE's date wins.
MANUAL = [
    ("ULTRACEMCO", "2027-01-18", "UltraTech Cement notice filed 1 December 2026"),
    ("COFORGE", "2027-01-22", "Coforge notice filed 5 December 2026"),
    ("INFY", "2027-01-13", "Infosys notice filed 15 December 2026: board meets on "
                           "12 and 13 January, results on 13 January"),
]

# ---------------------------------------------------------------------------

HERE = Path(__file__).resolve().parent
ICS_FILE = HERE / "results.ics"
STATE_FILE = HERE / "events.json"
LOG_FILE = HERE / "last_run.txt"

IST = timezone(timedelta(hours=5, minutes=30))
KEEP_DAYS = 400          # meetings older than this drop off the calendar
MIN_FNO_STOCKS = 100     # fewer than this means the F&O file did not load properly
BY_HAND = "Company notice (added by Claude)"
MANUAL_SOURCES = {BY_HAND, "Added by hand (MANUAL list in the script)"}  # old label too

NSE = "https://www.nseindia.com"
ARCHIVES = "https://nsearchives.nseindia.com"
FNO_URL = ARCHIVES + "/content/fo/fo_mktlots.csv"
COMPANIES_URL = ARCHIVES + "/content/equities/EQUITY_L.csv"
RSS_URL = ARCHIVES + "/content/RSS/Board_Meetings.xml"
ANNOUNCEMENTS_URL = ARCHIVES + "/content/RSS/Online_announcements.xml"
BSE = "https://www.bseindia.com"
BSE_RESULTS_URL = ("https://api.bseindia.com/BseIndiaAPI/api/Corpforthresults/w"
                   "?fromdate=&scripcode=&todate=")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

# When two notices disagree and were filed at the same time, the fuller source wins.
SOURCE_ORDER = {"BSE results calendar": 1, "NSE event calendar": 2,
                "NSE announcements feed": 3, "NSE board meetings feed": 3,
                "NSE board meetings": 4}

# Purposes that only say "board meeting" without saying what it is for.
GENERIC_PURPOSES = {"board meeting intimation", "board meeting", "intimation of board meeting",
                    "prior intimation of board meeting", "prior intimation"}

LOG = []


def log(message):
    print(message)
    LOG.append(message)


def write_log():
    LOG_FILE.write_text("\n".join(LOG) + "\n", encoding="utf-8")


def stop(reason):
    log("Stopped: " + reason)
    write_log()
    sys.exit(1)  # makes the GitHub run fail, so GitHub emails you


def short(error):
    return (str(error).strip() or type(error).__name__)[:160]


# ---------------------------------------------------------------------------
# Web access
# ---------------------------------------------------------------------------

class Web:
    """Small HTTP client that keeps cookies, which NSE's API needs."""

    def __init__(self):
        cookies = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cookies))
        self.nse_cookies = False
        self.nse_down = ""  # set once the NSE home page has failed

    def get(self, url, accept="*/*", referer=None, timeout=30, extra=None):
        headers = {"User-Agent": UA, "Accept": accept,
                   "Accept-Language": "en-US,en;q=0.9",
                   "Accept-Encoding": "gzip, deflate"}
        if referer:
            headers["Referer"] = referer
        headers.update(extra or {})
        request = urllib.request.Request(url, headers=headers)
        with self.opener.open(request, timeout=timeout) as response:
            body = response.read()
            encoding = (response.headers.get("Content-Encoding") or "").lower()
        if encoding == "gzip":
            body = gzip.decompress(body)
        elif encoding == "deflate":
            try:
                body = zlib.decompress(body)
            except zlib.error:
                body = zlib.decompress(body, -zlib.MAX_WBITS)
        return body.decode("utf-8-sig", errors="replace")

    def nse_api(self, path, page):
        """Calls an NSE API the way a browser on the NSE page would."""
        if self.nse_down:
            raise RuntimeError("skipped, NSE website not reachable: " + self.nse_down)
        if not self.nse_cookies:
            try:
                self.get(NSE + "/", accept="text/html", timeout=20)
                self.nse_cookies = True
            except Exception as e:
                self.nse_down = short(e)
                raise
        error = None
        for _attempt in range(2):
            try:
                self.get(NSE + page, accept="text/html", referer=NSE + "/", timeout=20)
                text = self.get(NSE + path, accept="application/json, text/plain, */*",
                                referer=NSE + page)
                return json.loads(text)
            except Exception as e:  # blocked, timed out or not JSON
                error = e
        raise error


# ---------------------------------------------------------------------------
# Which companies to track
# ---------------------------------------------------------------------------

def fno_stocks(web):
    """Stock symbols in NSE's F&O lot size file (index rows left out)."""
    text = web.get(FNO_URL, accept="text/csv, */*")
    stocks = set()
    for row in csv.reader(io.StringIO(text)):
        symbol = row[1].strip().upper() if len(row) > 1 else ""
        if re.fullmatch(r"[A-Z0-9&\-]+", symbol) and symbol != "SYMBOL" and "NIFTY" not in symbol:
            stocks.add(symbol)
    if len(stocks) < MIN_FNO_STOCKS:
        raise ValueError("only %d stocks found in the F&O file" % len(stocks))
    return stocks


def nse_companies(web):
    """Every NSE-listed company: symbol -> company name."""
    text = web.get(COMPANIES_URL, accept="text/csv, */*")
    rows = csv.reader(io.StringIO(text))
    header = [h.strip().upper() for h in next(rows, [])]
    if "SYMBOL" not in header or "NAME OF COMPANY" not in header:
        raise ValueError("unexpected file layout")
    s, n = header.index("SYMBOL"), header.index("NAME OF COMPANY")
    return {row[s].strip().upper(): row[n].strip() for row in rows if len(row) > max(s, n)}


def norm(name):
    """Company name in a standard form, so "Berger Paints (I) Ltd." matches
    "Berger Paints India Limited" and "G.M. Breweries" matches "GM Breweries"."""
    text = (name or "").upper().replace("&", " AND ")
    text = re.sub(r"['’`.]", "", text)
    text = re.sub(r"[^A-Z0-9]+", " ", text)
    text = re.sub(r"\bLTD\b", "LIMITED", text)
    text = re.sub(r"\bI\b", "INDIA", text)
    text = re.sub(r"^\s*THE\s+", "", text)
    return " ".join(text.split())


# ---------------------------------------------------------------------------
# Board meeting notices from NSE
# ---------------------------------------------------------------------------

def notice(source, symbol=None, company=None, purpose=None, detail=None,
           meeting=None, filed=None, link=None):
    def clean(value):
        return " ".join(str(value).split()) if value is not None else ""
    return {"source": source, "symbol": clean(symbol).upper(), "company": clean(company),
            "purpose": clean(purpose), "detail": clean(detail), "meeting": clean(meeting),
            "filed": clean(filed), "link": clean(link)}


def rows_of(data):
    """NSE APIs return either a list or {"data": [...]}."""
    if isinstance(data, dict):
        data = data.get("data", [])
    return [d for d in data if isinstance(d, dict)] if isinstance(data, list) else []


def from_event_calendar(web):
    data = web.nse_api("/api/event-calendar?index=equities",
                       "/companies-listing/corporate-filings-event-calendar")
    return [notice("NSE event calendar", symbol=d.get("symbol"), company=d.get("company"),
                   purpose=d.get("purpose"), detail=d.get("bm_desc"), meeting=d.get("date"))
            for d in rows_of(data)]


def from_board_meetings(web):
    today = datetime.now(IST).date()
    start, end = today - timedelta(days=14), today + timedelta(days=120)
    path = ("/api/corporate-board-meetings?index=equities&from_date=%s&to_date=%s"
            % (start.strftime("%d-%m-%Y"), end.strftime("%d-%m-%Y")))
    data = web.nse_api(path, "/companies-listing/corporate-filings-board-meetings")
    return [notice("NSE board meetings", symbol=d.get("bm_symbol"), company=d.get("sm_name"),
                   purpose=d.get("bm_purpose"), detail=d.get("bm_desc"),
                   meeting=d.get("bm_date"), filed=d.get("bm_timestamp"),
                   link=d.get("attachment"))
            for d in rows_of(data)]


class Lookup:
    """Finds a company's NSE symbol from its name (and, failing that, its file name)."""

    def __init__(self, names):
        self.names = names
        self.by_name = {norm(n): s for s, n in names.items()}
        self.by_short = {self.short(norm(n)): s for s, n in names.items()}

    @staticmethod
    def short(normalised):
        return re.sub(r"\s+LIMITED$", "", normalised)

    def symbol(self, company, link=""):
        key = norm(company)
        if key and key in self.by_name:
            return self.by_name[key]
        if key and self.short(key) in self.by_short:
            return self.by_short[self.short(key)]
        # Some file names start with the symbol (COFORGE_05122026103053_...), but many start
        # with the name of the person who filed them, so only trust a real NSE symbol.
        match = re.search(r"/corporate/([^/_]+)_\d{14}_", link or "")
        if match:
            prefix = unquote(match.group(1)).upper()
            if prefix in self.names or not self.names:
                return prefix
        return ""


def rss_items(web, url):
    text = web.get(url, accept="application/rss+xml, application/xml, text/xml, */*")
    if "<rss" not in text.lower():
        raise ValueError("not an RSS feed (NSE may have blocked the request)")
    for item in re.findall(r"<item\b[^>]*>(.*?)</item>", text, flags=re.S | re.I):
        yield tuple(tag_text(item, t) for t in ("title", "link", "description", "pubDate"))


def from_board_meetings_feed(web, lookup):
    found = []
    for title, link, desc, filed in rss_items(web, RSS_URL):
        meeting = re.search(r"Meeting Date:\s*(\d{1,2}-[A-Za-z]{3}-\d{4})", desc)
        if meeting:
            found.append(notice("NSE board meetings feed", symbol=lookup.symbol(title, link),
                                company=title, purpose=desc.split("|")[0],
                                meeting=meeting.group(1), filed=filed, link=link))
    return found


def from_announcements_feed(web, lookup):
    """Board meeting notices in NSE's feed of all company announcements, e.g. "... has
    informed the Exchange about Board Meeting to be held on 13-Jan-2027 to consider ...".
    The meeting date is the first date in the text that falls after the filing date."""
    found = []
    for title, link, desc, filed in rss_items(web, ANNOUNCEMENTS_URL):
        if "board meeting" not in desc.lower():
            continue
        filed_on = parse_time(filed)
        for text in re.findall(r"\b(\d{1,2}-[A-Za-z]{3}-\d{4})\b", desc):
            day = parse_day(text)
            if day and (filed_on is None or day > filed_on.date()):
                found.append(notice("NSE announcements feed", symbol=lookup.symbol(title, link),
                                    company=title, purpose=desc, meeting=text,
                                    filed=filed, link=link))
                break
    return found


def pick(record, *keys):
    """Value of the first of these fields that is filled in (field names in any case)."""
    lower = {str(k).lower(): v for k, v in record.items()}
    for key in keys:
        value = lower.get(key.lower())
        if value not in (None, ""):
            return value
    return ""


def bse_to_nse(short_name, long_name, symbol_for_name, names):
    """BSE uses its own codes. Match on company name first, then on BSE's short
    name when it is also an NSE symbol for a company with the same first word."""
    symbol = symbol_for_name.get(norm(long_name))
    if symbol:
        return symbol
    short_name = str(short_name or "").strip().upper()
    if not names:
        return short_name  # NSE company list missing: best guess
    if short_name in names:
        nse_words, bse_words = norm(names[short_name]).split(), norm(long_name).split()
        if nse_words and bse_words and nse_words[0] == bse_words[0]:
            return short_name
    return ""


def from_bse_results(web, symbol_for_name, names):
    text = web.get(BSE_RESULTS_URL, accept="application/json, text/plain, */*",
                   referer=BSE + "/", extra={"Origin": BSE})
    found = []
    for d in rows_of(json.loads(text)):
        long_name = pick(d, "Long_Name", "LONG_NAME", "scrip_name", "company_name")
        symbol = bse_to_nse(pick(d, "short_name", "scrip_id", "nse_symbol"),
                            long_name, symbol_for_name, names)
        found.append(notice("BSE results calendar", symbol=symbol, company=long_name,
                            purpose="Financial Results",
                            meeting=pick(d, "meeting_date", "meetingdate", "date"),
                            link=pick(d, "URL")))
    return found


def tag_text(block, tag):
    match = re.search(r"<%s\b[^>]*>(.*?)</%s>" % (tag, tag), block, flags=re.S | re.I)
    if not match:
        return ""
    value = match.group(1).strip()
    if value.startswith("<![CDATA[") and value.endswith("]]>"):
        value = value[9:-3]
    return html.unescape(value).strip()


# ---------------------------------------------------------------------------
# Dates
# ---------------------------------------------------------------------------

def parse_day(text):
    text = (text or "").strip()
    for candidate in (text, text.split(" ")[0], text[:10]):
        for fmt in ("%d-%b-%Y", "%d-%B-%Y", "%d-%m-%Y", "%Y-%m-%d", "%d %b %Y",
                    "%d %B %Y", "%d/%m/%Y"):
            try:
                return datetime.strptime(candidate, fmt).date()
            except ValueError:
                pass
    return None


def parse_time(text):
    text = (text or "").strip()
    for fmt in ("%d-%b-%Y %H:%M:%S", "%d-%b-%Y %H:%M", "%a, %d %b %Y %H:%M:%S %z", "%d-%b-%Y"):
        try:
            t = datetime.strptime(text, fmt)
        except ValueError:
            continue
        return t.astimezone(IST).replace(tzinfo=None) if t.tzinfo else t
    return None


def quarter_end(day):
    """The quarter a results meeting is for: the last quarter end before the meeting."""
    for q in (date(day.year, 12, 31), date(day.year, 9, 30),
              date(day.year, 6, 30), date(day.year, 3, 31)):
        if q < day:
            return q
    return date(day.year - 1, 12, 31)


def show(iso_day):
    return date.fromisoformat(iso_day).strftime("%d-%b-%Y") if iso_day else "?"


def is_results(n):
    return "result" in (n["purpose"] + " " + n["detail"]).lower()


def is_generic(n):
    return n["purpose"].strip().lower() in GENERIC_PURPOSES and not is_results(n)


def in_results_season(day):
    """Within the legal results deadline after a quarter end (45 days, 60 for March), plus
    a few days' margin."""
    q = quarter_end(day)
    return (day - q).days <= (63 if q.month == 3 else 48)


def rank(n):
    """Later notices win (a later notice is a revised date)."""
    return (parse_time(n["filed"]) or datetime.min, SOURCE_ORDER.get(n["source"], 0))


# ---------------------------------------------------------------------------
# Calendar file
# ---------------------------------------------------------------------------

def esc(text):
    return (text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
            .replace("\r\n", "\n").replace("\n", "\\n"))


def fold(line):
    """Splits a calendar line into pieces of at most 75 bytes, as the format requires."""
    pieces, current, limit = [], b"", 75
    for ch in line:
        b = ch.encode("utf-8")
        if len(current) + len(b) > limit:
            pieces.append(current.decode("utf-8"))
            current, limit = b"", 74  # continuation lines begin with a space
        current += b
    pieces.append(current.decode("utf-8"))
    return "\r\n ".join(pieces)


def calendar_text(events):
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0",
             "PRODID:-//results-calendar//NSE board meetings//EN",
             "CALSCALE:GREGORIAN", "METHOD:PUBLISH",
             "X-WR-CALNAME:Results dates",
             "X-WR-CALDESC:" + esc("Results board meetings: NSE F&O stocks plus "
                                   "staples, paints and liquor names"),
             "X-WR-TIMEZONE:Asia/Kolkata",
             "REFRESH-INTERVAL;VALUE=DURATION:PT12H",
             "X-PUBLISHED-TTL:PT12H"]
    for key, e in sorted(events.items(), key=lambda kv: (kv[1]["date"], kv[1]["symbol"])):
        day = date.fromisoformat(e["date"])
        notes = [e.get("company") or e["symbol"], e.get("purpose") or "Financial Results"]
        if e.get("detail") and e["detail"] != notes[1]:
            notes.append(e["detail"])
        if e.get("filed"):
            notes.append("Notice filed: " + e["filed"])
        notes.append("Source: " + e.get("source", ""))
        if e.get("link"):
            notes.append(e["link"])
        uid = "%s-%s@results-calendar" % (re.sub(r"[^A-Za-z0-9]", "_", e["symbol"]),
                                          key.split("|")[1].replace("-", ""))
        lines += ["BEGIN:VEVENT",
                  "UID:" + uid,
                  "DTSTAMP:" + e["changed"],
                  "DTSTART;VALUE=DATE:" + day.strftime("%Y%m%d"),
                  "DTEND;VALUE=DATE:" + (day + timedelta(days=1)).strftime("%Y%m%d"),
                  "SUMMARY:" + esc("%s results" % e["symbol"]),
                  "DESCRIPTION:" + esc("\n".join(notes)),
                  "SEQUENCE:%d" % e.get("sequence", 0),
                  "TRANSP:TRANSPARENT"]
        if e.get("link", "").startswith("http"):
            lines.append("URL:" + e["link"].replace(" ", "%20"))
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "".join(fold(line) + "\r\n" for line in lines)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def load_state():
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(state, dict):
            state.setdefault("events", {})
            return state
    except FileNotFoundError:
        pass
    except ValueError as e:
        log("events.json could not be read (%s); starting a fresh one" % short(e))
    return {"events": {}, "fno": []}


def main():
    now = datetime.now(timezone.utc)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    today = now.astimezone(IST).date()
    log("Run at %s IST" % now.astimezone(IST).strftime("%d-%b-%Y %H:%M"))

    state = load_state()
    events = state["events"]
    web = Web()

    # 1. Which companies to track
    names = {}
    try:
        names = nse_companies(web)
        log("NSE company list: %d companies" % len(names))
    except Exception as e:
        log("NSE company list: failed (%s)" % short(e))

    try:
        fno = fno_stocks(web)
        state["fno"] = sorted(fno)
        log("F&O list: %d stocks" % len(fno))
    except Exception as e:
        fno = set(state.get("fno", []))
        log("F&O list: failed (%s); using the list saved on the last good run (%d stocks)"
            % (short(e), len(fno)))
    if not fno:
        stop("no F&O list available")

    watch = set(WATCHLIST)
    wanted = [norm(w) for w in WATCH_NAMES]
    for symbol, name in names.items():
        if any(w in norm(name) for w in wanted):
            watch.add(symbol)
    if names:
        missing = sorted(s for s in WATCHLIST if s not in names)
        if missing:
            log("Not found on NSE, check these symbols in WATCHLIST: " + ", ".join(missing))
    track = fno | watch
    lookup = Lookup(names)
    symbol_for_name = lookup.by_name

    # 2. Board meeting notices. On GitHub, BSE and NSE's main website refuse the
    # connection; the two NSE feeds (today's notices) are what get through.
    notices, worked = [], 0
    for label, fetch in (("BSE results calendar", lambda: from_bse_results(web, symbol_for_name, names)),
                         ("NSE event calendar", lambda: from_event_calendar(web)),
                         ("NSE board meetings", lambda: from_board_meetings(web)),
                         ("NSE board meetings feed", lambda: from_board_meetings_feed(web, lookup)),
                         ("NSE announcements feed", lambda: from_announcements_feed(web, lookup))):
        try:
            found = fetch()
            notices.extend(found)
            worked += 1
            log("%s: %d notices, %d matched to an NSE symbol"
                % (label, len(found), sum(1 for n in found if n["symbol"])))
        except Exception as e:
            log("%s: failed (%s)" % (label, short(e)))
    if not worked:
        stop("no NSE source could be read, so the calendar was left as it was")

    # 3. Results meetings of tracked companies, one per company and quarter.
    # A notice that only says "board meeting" counts as results when the meeting falls in
    # the results season, unless another notice for the same meeting says it is for
    # something else (fund raising, for example).
    tracked, stated = [], {}
    for n in notices:
        symbol = n["symbol"] or lookup.symbol(n["company"], n["link"])
        day = parse_day(n["meeting"])
        if symbol not in track or not day:
            continue
        n = dict(n, symbol=symbol, meeting=day.isoformat())
        tracked.append(n)
        if not is_generic(n):
            stated.setdefault((symbol, n["meeting"]), []).append(is_results(n))

    best, seen = {}, []
    for n in tracked:
        day = date.fromisoformat(n["meeting"])
        if is_results(n):
            ok, why = True, "results meeting"
        elif is_generic(n):
            others = stated.get((n["symbol"], n["meeting"]), [])
            if others and not any(others):
                ok, why = False, "same meeting is for something other than results"
            elif in_results_season(day):
                ok, why = True, "board meeting in results season"
            else:
                ok, why = False, "board meeting outside results season"
        else:
            ok, why = False, "not a results meeting (%s)" % n["purpose"][:60]
        seen.append((n, ok, why))
        if not ok:
            continue
        key = "%s|%s" % (n["symbol"], quarter_end(day).isoformat())
        if key not in best or rank(n) > rank(best[key]):
            best[key] = n

    # Keep a short record of every notice seen for tracked companies (for checking).
    recent = state.get("recent_notices", [])
    known = {(r["symbol"], r["date"], r["source"], r["purpose"]) for r in recent}
    for n, ok, why in seen:
        entry = {"symbol": n["symbol"], "date": n["meeting"], "source": n["source"],
                 "purpose": n["purpose"][:120], "accepted": ok, "why": why, "seen": stamp}
        if (entry["symbol"], entry["date"], entry["source"], entry["purpose"]) not in known:
            recent.append(entry)
            known.add((entry["symbol"], entry["date"], entry["source"], entry["purpose"]))
    state["recent_notices"] = recent[-300:]

    # 4. Merge with what earlier runs found
    added, moved = [], []
    for key, n in best.items():
        old = events.get(key)
        record = {"symbol": n["symbol"], "company": n["company"] or names.get(n["symbol"], ""),
                  "date": n["meeting"], "purpose": n["purpose"], "detail": n["detail"],
                  "filed": n["filed"], "link": n["link"], "source": n["source"],
                  "first_seen": stamp, "changed": stamp, "sequence": 0}
        if old is None:
            added.append(record)
        elif old.get("date") == record["date"]:
            for field in ("company", "purpose", "detail", "filed", "link"):
                record[field] = record[field] or old.get(field, "")
            record.update(first_seen=old.get("first_seen", stamp),
                          changed=old.get("changed", stamp), sequence=old.get("sequence", 0))
        else:
            old_time, new_time = parse_time(old.get("filed")), parse_time(record["filed"])
            if old_time and new_time and new_time < old_time:
                continue  # an older notice than the one already saved
            record.update(first_seen=old.get("first_seen", stamp),
                          sequence=old.get("sequence", 0) + 1)
            moved.append((old.get("date"), record))
        events[key] = record

    for entry in MANUAL:
        symbol, when = entry[0].strip().upper(), entry[1]
        note = entry[2] if len(entry) > 2 else ""
        day = parse_day(when)
        if not day:
            log("Manual entry skipped, date not understood: %s %s" % (symbol, when))
            continue
        key = "%s|%s" % (symbol, quarter_end(day).isoformat())
        old = events.get(key)
        if old and old.get("source") not in MANUAL_SOURCES:
            continue  # NSE already covers this company and quarter
        record = {"symbol": symbol, "company": names.get(symbol, "") or (old or {}).get("company", ""),
                  "date": day.isoformat(), "purpose": "Financial Results", "detail": note,
                  "filed": "", "link": "", "source": BY_HAND,
                  "first_seen": stamp, "changed": stamp, "sequence": 0}
        if old:
            if all(old.get(f) == record[f] for f in ("date", "detail", "source", "company")):
                continue  # nothing changed
            record.update(first_seen=old.get("first_seen", stamp),
                          sequence=old.get("sequence", 0))
            if old.get("date") != record["date"]:
                record["sequence"] += 1
                moved.append((old.get("date"), record))
        else:
            added.append(record)
        events[key] = record

    cutoff = (today - timedelta(days=KEEP_DAYS)).isoformat()
    for key in [k for k, e in events.items() if e["date"] < cutoff]:
        del events[key]

    # 5. Save
    state["updated"] = stamp
    STATE_FILE.write_text(json.dumps(state, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    ICS_FILE.write_bytes(calendar_text(events).encode("utf-8"))

    upcoming = sum(1 for e in events.values() if e["date"] >= today.isoformat())
    log("Calendar: %d results dates, %d of them upcoming; %d new and %d moved on this run"
        % (len(events), upcoming, len(added), len(moved)))
    for r in sorted(added, key=lambda r: (r["date"], r["symbol"])):
        log("  New:   %s %s" % (r["symbol"], show(r["date"])))
    for old_day, r in moved:
        log("  Moved: %s %s -> %s" % (r["symbol"], show(old_day), show(r["date"])))
    if seen:
        log("Notices seen for tracked companies on this run:")
        for n, ok, why in sorted(seen, key=lambda s: (s[0]["symbol"], s[0]["source"])):
            log("  %s, meeting %s (%s): %s" % (n["symbol"], show(n["meeting"]), n["source"],
                                               "added or kept" if ok else "skipped, " + why))
    write_log()


if __name__ == "__main__":
    main()
