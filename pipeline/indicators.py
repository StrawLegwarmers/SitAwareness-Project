"""
indicators.py - collect exploited vulnerabilities and indicators of compromise (IOCs).

Usage:
  python pipeline/indicators.py

Sources, all open:
  1. CISA KEV         vulnerabilities CISA has confirmed are exploited in the wild   (no key)
  2. Research reports IOCs that vendors publish at the end of their research posts   (no key)
                      (Talos, Unit 42, ESET, Check Point, DFIR Report... = the 'intel' sources)
  3. Feodo Tracker    botnet command-and-control servers currently online           (no key)
  4. ThreatFox        community IOC database from abuse.ch                           (OPTIONAL: free key
                      in the ABUSECH_AUTH_KEY secret; skipped if not set)

No AI is involved anywhere here: it's downloading and pattern matching. What looks like an indicator
but isn't one (github.com, "setup[.]exe", an example address, a commit's hash) is left out:
config/cyber/indicators.yaml and noise() below.

SAFETY: every indicator is stored and shown DEFANGED (hxxp://, example[.]com, 1.2.3[.]4), so
nothing on the site is a working malicious link. Analysts "refang" a value only on purpose.
"""
from __future__ import annotations

import html
import ipaddress
import os
import re
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from urllib.parse import urlsplit

import requests

import store
from config import CONFIG, load_yaml
from feeds import USER_AGENT, fetch, short_error

KEV_URL = "https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json"
FEODO_URL = "https://feodotracker.abuse.ch/downloads/ipblocklist.json"
THREATFOX_API = "https://threatfox-api.abuse.ch/api/v1/"
MAX_PAGES = 20          # research pages downloaded per run (be polite)
MAX_PER_REPORT = 500    # indicators kept per report
LOOKBACK_DAYS = 3       # scan research posts first seen in the last N days

# ── Patterns ────────────────────────────────────────────────────────────────
# Hashes are unambiguous. Network indicators are only taken when the report itself DEFANGED them
# ("[.]", "hxxp"): that's how researchers mark "this is an indicator", so ordinary links in the
# page (to the company's own site, social media...) are never mistaken for IOCs.
DOT = r"(?:\[\.\]|\(\.\)|\[dot\]|\.)"
DEF = r"(?:\[\.\]|\(\.\)|\[dot\])"
SHA256 = re.compile(r"(?<![a-fA-F0-9])[a-fA-F0-9]{64}(?![a-fA-F0-9])")
SHA1 = re.compile(r"(?<![a-fA-F0-9])[a-fA-F0-9]{40}(?![a-fA-F0-9])")
MD5 = re.compile(r"(?<![a-fA-F0-9])[a-fA-F0-9]{32}(?![a-fA-F0-9])")
IP_DEF = re.compile(rf"(?<![\d.])\d{{1,3}}{DOT}\d{{1,3}}{DOT}\d{{1,3}}{DOT}\d{{1,3}}(?!\d|/\d|{DOT}\d)")   # not a range (/24)
URL_DEF = re.compile(r"\b(?:hxxps?|hXXps?|fxp)(?:\[:\]|:)//[^\s<>\"']+")
AT = r"(?:@|\[@\]|\[at\]|\(at\))"
DOMAIN_DEF = re.compile(rf"(?<![\w@.\-])(?:[a-z0-9_-]+{DOT})*[a-z0-9-]+{DEF}[a-z]{{2,24}}\b(?![\w-]|{DOT}\w|\s*{AT})", re.I)
COMMIT = re.compile(r"(?:(?:commit|blob|tree|revision)s?\W{1,4}|(?:github|gitlab)\.com/\S*)$", re.I)     # what stands before a commit's hash


# Hashes that appear in reports but aren't indicators (e.g. the hash of an EMPTY file).
NOT_IOCS = {"d41d8cd98f00b204e9800998ecf8427e", "da39a3ee5e6b4b0d3255bfef95601890afd80709",
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"}


def plain(v: str) -> str:
    """'example[.]com' -> 'example.com' (only used for checks, never displayed)."""
    return re.sub(DEF, ".", v).replace("[:]", ":").replace("hxxp", "http").replace("hXXp", "http")


def defang(v: str, kind: str) -> str:
    """Make any indicator safe to display: example.com -> example[.]com, http -> hxxp."""
    v = plain(v)
    if kind in ("sha256", "sha1", "md5"):
        return v.lower()
    if kind in ("url",):
        v = v.replace("http", "hxxp", 1)
    if kind in ("ip", "ip:port"):
        head, _, last = v.rpartition(".")
        return f"{head}[.]{last}"
    return re.sub(r"\.", "[.]", v) if kind in ("domain", "url") else v


@lru_cache(maxsize=1)
def rules() -> dict:
    """config/cyber/indicators.yaml, ready for look-ups."""
    path = CONFIG / "cyber" / "indicators.yaml"
    cfg = load_yaml(path) if path.exists() else {}
    out = {k: {str(v).lower() for v in cfg.get(k) or []} for k in ("services", "platforms", "placeholders", "not_domains",
                                                                   "file_or_domain", "file_words")}
    return out | {"min_confidence": int(cfg.get("threatfox_min_confidence", 0))}


def under(name: str, listed: set[str]) -> bool:
    """Is this name one of the listed ones, or an address under one? (api.github.com: github.com)"""
    parts = name.split(".")
    return any(".".join(parts[i:]) in listed for i in range(len(parts) - 1))


def noise(kind: str, value: str, report_url: str = "") -> str | None:
    """
    Why a value isn't an indicator, or None if it may be one. Works on defanged values. Only addresses can
    be noise; a full URL on a well-known service is specific enough to keep.
    """
    if kind == "ip":
        return "a network, not an address" if plain(value).endswith(".0") else None
    if kind != "domain":
        return None
    r, name = rules(), plain(value).lower().strip(".")
    first, _, ending = name.rpartition(".")
    bare = name.removeprefix("www.")
    own = (urlsplit(report_url).hostname or "").removeprefix("www.")
    if under(name, r["services"]):
        return "a service everyone uses"
    if bare in r["platforms"]:
        return "a hosting platform, not one site on it"
    if ending in r["not_domains"]:
        return "a file name or a cut-off address"
    if ending in r["file_or_domain"] and "." not in first and first in r["file_words"]:
        return "a file name"
    if any(bare.startswith(p[:-1]) if p.endswith("*") else bare == p for p in r["placeholders"]):
        return "an example address"
    if own and (name == own or name.endswith("." + ".".join(own.split(".")[-2:])) or own.endswith("." + name)):
        return "the publisher's own site"
    return None


def extract(text: str, report_url: str = "") -> dict[str, set[str]]:
    """Pull indicators out of a research report's text."""
    commits = {m.group(0) for m in SHA1.finditer(text) if COMMIT.search(text[max(0, m.start() - 80):m.start()])}
    found = {"sha256": set(SHA256.findall(text)), "sha1": set(SHA1.findall(text)) - commits, "md5": set(MD5.findall(text))}
    found["url"] = {u.rstrip(".,;)]") for u in URL_DEF.findall(text)}
    ips = set()
    for m in IP_DEF.findall(text):
        if not re.search(DEF, m):
            continue                         # a plain 1.2.3.4 isn't marked as an IOC: skip
        try:
            ip = ipaddress.ip_address(plain(m))
            if ip.is_global:                 # skip private / example / reserved ranges
                ips.add(m)
        except ValueError:
            pass
    found["ip"] = ips
    found["domain"] = {d for d in DOMAIN_DEF.findall(text) if not re.fullmatch(rf"[\d{DOT}]+", d)}
    clean = {k: {defang(v, k) for v in vs} - NOT_IOCS for k, vs in found.items()}
    return {k: {v for v in vs if not noise(k, v, report_url)} for k, vs in clean.items()}


# Tags that a browser shows without any space around them: "evil<span>[.]</span>com" reads evil[.]com
INLINE = re.compile(r"</?(?:a|abbr|b|bdi|code|em|font|i|mark|s|small|span|strong|sub|sup|u|wbr)\b[^>]*>", re.I)


def text_of(page: str) -> str:
    """A web page's text, as a reader sees it (roughly)."""
    t = re.sub(r"<(script|style|noscript)\b.*?</\1>", " ", page, flags=re.S | re.I)
    t = html.unescape(re.sub(r"<[^>]+>", " ", INLINE.sub("", t)))
    return re.sub("[\u200b\u200c\u200d\u2060\u00ad\ufeff]", "", t)              # invisible characters that allow a line break


def page_text(url: str) -> str:
    r = fetch(url)                       # same User-Agent, timeout and size limit as the feeds
    r.raise_for_status()
    return text_of(r.text)


# ── Sources ─────────────────────────────────────────────────────────────────

def update_kev(conn) -> str:
    data = requests.get(KEV_URL, headers={"User-Agent": USER_AGENT}, timeout=60).json()
    rows = [(v["cveID"], v.get("vendorProject"), v.get("product"), v.get("vulnerabilityName"),
             v.get("shortDescription"), v.get("dateAdded"), v.get("dueDate"), v.get("knownRansomwareCampaignUse"))
            for v in data.get("vulnerabilities", [])]
    conn.executemany("INSERT OR REPLACE INTO kev VALUES (?,?,?,?,?,?,?,?)", rows)
    latest = max((r[5] for r in rows), default="?")
    return f"CISA KEV: {len(rows)} exploited vulnerabilities in the catalog (latest added {latest})"


def research_iocs(conn, now: datetime) -> str:
    since = (now - timedelta(days=LOOKBACK_DAYS)).isoformat()
    todo = conn.execute(
        """SELECT url, title, outlet FROM articles
           WHERE site='cyber' AND section='intel' AND first_seen >= ?
             AND url NOT IN (SELECT url FROM ioc_pages) ORDER BY published DESC LIMIT ?""",
        (since, MAX_PAGES)).fetchall()
    total, reports = 0, 0
    for row in todo:
        try:
            found = extract(page_text(row["url"]), row["url"])
        except Exception as ex:
            print(f"    could not read {row['url'][:70]}: {short_error(ex)}")
            conn.execute("INSERT OR REPLACE INTO ioc_pages VALUES (?,?,?)", (row["url"], now.isoformat(), -1))
            continue
        items = [(k, v) for k, vs in found.items() for v in sorted(vs)][:MAX_PER_REPORT]
        conn.executemany("INSERT OR IGNORE INTO iocs VALUES (?,?,?,?,?,?,?)",
                         [(row["outlet"], row["url"], row["title"], k, v, None, now.isoformat()) for k, v in items])
        conn.execute("INSERT OR REPLACE INTO ioc_pages VALUES (?,?,?)", (row["url"], now.isoformat(), len(items)))
        total += len(items)
        reports += bool(items)
    return f"Research reports: scanned {len(todo)} new pages, {reports} contained IOCs ({total} indicators)"


def feodo(conn, now: datetime) -> str:
    rows = requests.get(FEODO_URL, headers={"User-Agent": USER_AGENT}, timeout=30).json()
    online = [r for r in rows if r.get("status") == "online"]
    conn.executemany("INSERT OR IGNORE INTO iocs VALUES (?,?,?,?,?,?,?)",
                     [("Feodo Tracker", "", "Botnet C2 servers online", "ip:port",
                       defang(f"{r['ip_address']}", "ip") + f":{r.get('port')}", r.get("malware"), now.isoformat())
                      for r in online])
    return f"Feodo Tracker: {len(online)} botnet C2 servers online"


def threatfox(conn, now: datetime) -> str:
    key = os.environ.get("ABUSECH_AUTH_KEY")
    if not key:
        return "ThreatFox: skipped (no ABUSECH_AUTH_KEY secret; optional, see docs/cyber.md)"
    r = requests.post(THREATFOX_API, json={"query": "get_iocs", "days": 1},
                      headers={"Auth-Key": key, "User-Agent": USER_AGENT}, timeout=60)
    data = r.json() if r.ok else {}
    if data.get("query_status") != "ok":
        return f"ThreatFox: no data (HTTP {r.status_code}, {data.get('query_status')})"
    kinds = {"ip:port": "ip:port", "domain": "domain", "url": "url",
             "sha256_hash": "sha256", "md5_hash": "md5", "sha1_hash": "sha1"}
    rows, unsure = [], 0
    for i in data.get("data", []):
        kind = kinds.get(i.get("ioc_type"))
        if not kind:
            continue
        if int(i.get("confidence_level") or 0) < rules()["min_confidence"]:
            unsure += 1
            continue
        value = i["ioc"]
        if kind == "ip:port":
            ip, _, port = value.rpartition(":")
            value = defang(ip, "ip") + f":{port}"
        else:
            value = defang(value, kind)
        rows.append(("ThreatFox", "", f"{i.get('threat_type_desc') or i.get('threat_type') or ''}", kind,
                     value, i.get("malware_printable"), now.isoformat()))
    conn.executemany("INSERT OR IGNORE INTO iocs VALUES (?,?,?,?,?,?,?)", rows)
    return f"ThreatFox: {len(rows)} IOCs from the last 24 hours" + (f" ({unsure} of low confidence left out)" if unsure else "")


def drop_noise(conn) -> str:
    """Take stored values that today's rules no longer accept out of the database (and so out of every feed)."""
    bad = [(r["rowid"],) for r in conn.execute("SELECT rowid, type, value, report_url FROM iocs") if noise(r["type"], r["value"], r["report_url"] or "")]
    conn.executemany("DELETE FROM iocs WHERE rowid = ?", bad)
    return f"Not indicators after all (config/cyber/indicators.yaml): {len(bad)} stored values removed"


def run():
    now = datetime.now(timezone.utc).replace(microsecond=0)
    conn = store.connect()
    for step in (update_kev, lambda c: research_iocs(c, now), lambda c: feodo(c, now), lambda c: threatfox(c, now), drop_noise):
        try:
            print(step(conn))
        except Exception as ex:      # one source failing must not stop the others
            print(f"  a source failed: {short_error(ex)}")
        conn.commit()
    cutoff = (now - timedelta(days=store.KEEP_DAYS)).isoformat()
    conn.execute("DELETE FROM iocs WHERE first_seen < ?", (cutoff,))
    conn.commit()
    conn.close()


if __name__ == "__main__":
    run()
