"""
cyber_data.py - what official and open services say about vulnerabilities, breaches and ransomware. Code only, no AI.

Usage:
  python pipeline/cyber_data.py           # fetch, store, write data/cyber-data.json
  python pipeline/cyber_data.py --show    # also print what was fetched

What it collects. Each part stands alone: one failing service never stops the others, and what couldn't
be read is shown as missing, never guessed.

  cves      for every CVE number in the cyber news and in CISA's catalog of the last days: its title, vendor,
            product, CVSS score and CISA's exploitation status, from the CVE record itself (cve.org), and its
            EPSS score, FIRST's estimate of the chance it is exploited in the next 30 days
  breaches  personal-data breaches newly listed by Have I Been Pwned (CC BY 4.0)
  claims    how many posts each ransomware or extortion group put on its own site in the last 7 days, counted by
            RansomLook (CC BY 4.0). Only counts: the posts are unverified claims by criminals, and naming the
            organisations is part of the pressure on them, so the website links to RansomLook instead.

None of them needs a key. CISA's KEV catalog and the indicator sources are in indicators.py.
"""
from __future__ import annotations

import argparse
import json
import re
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import requests

import store
from config import ROOT
from feeds import USER_AGENT, short_error

OUT = ROOT / "data" / "cyber-data.json"
CVE_API = "https://cveawg.mitre.org/api/cve/"
EPSS_API = "https://api.first.org/data/v1/epss"
HIBP_API = "https://haveibeenpwned.com/api/v3/breaches"
CLAIMS_API = "https://www.ransomlook.io/api/last/"
CVE_RE = re.compile(r"\bCVE-\d{4}-\d{4,7}\b", re.I)
NEWS = ("news", "intel", "gov")      # sections where a CVE counts as "in the news" (vendor bulletins don't)
CVE_DAYS = 5              # look up the CVEs mentioned in the last N days
CVE_MAX = 150             # ...at most this many new ones per run
CVE_REFRESH_HOURS = 20    # a record is read again after this long: scores arrive days after the number
EPSS_BATCH = 80
BREACH_DAYS = 30
CLAIM_DAYS = 7


def get(url: str, **kw):
    r = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=40, **kw)
    r.raise_for_status()
    return r


def cves_in(text: str) -> list[str]:
    return list(dict.fromkeys(m.upper() for m in CVE_RE.findall(text or "")))


# ── Vulnerabilities ───────────────────────────────────────────────────────────

def best_score(containers: list[dict]) -> dict:
    """The CVSS score of a CVE record: the newest version of the standard that anyone scored it with, the CNA's first."""
    for key, version in (("cvssV4_0", "4.0"), ("cvssV3_1", "3.1"), ("cvssV3_0", "3.0")):
        for c in containers:
            for m in c.get("metrics") or []:
                s = m.get(key)
                if s and s.get("baseScore") is not None:
                    return {"cvss": float(s["baseScore"]), "severity": (s.get("baseSeverity") or "").capitalize(), "cvss_version": version}
    return {"cvss": None, "severity": None, "cvss_version": None}


def exploitation(containers: list[dict]) -> str | None:
    """CISA's SSVC decision point "Exploitation" in the record: none, poc (public proof of concept) or active."""
    for c in containers:
        for m in c.get("metrics") or []:
            other = m.get("other") or {}
            if other.get("type") == "ssvc":
                for option in (other.get("content") or {}).get("options") or []:
                    if "Exploitation" in option:
                        return str(option["Exploitation"]).lower()
    return None


def parse_cve(record: dict) -> dict:
    """The fields we keep of a CVE record (https://cveawg.mitre.org/api/cve/CVE-...)."""
    cna, adp = record["containers"].get("cna") or {}, record["containers"].get("adp") or []
    known = [a for a in cna.get("affected") or [] if (a.get("vendor") or "n/a").lower() not in ("n/a", "unknown", "")]
    what = known[0] if known else {}
    text = next((d.get("value") for d in cna.get("descriptions") or [] if (d.get("lang") or "en").startswith("en")), "") or ""
    title = " ".join((cna.get("title") or text).split())
    return {"cve": record["cveMetadata"]["cveId"], "title": title if len(title) <= 160 else title[:160].rsplit(" ", 1)[0] + "…",
            "vendor": what.get("vendor"), "product": what.get("product"), "published": (record["cveMetadata"].get("datePublished") or "")[:10] or None,
            "exploitation": exploitation(adp)} | best_score([cna, *adp])


def wanted_cves(conn, now: datetime) -> list[str]:
    """CVE numbers in the last days' news and KEV additions, the most mentioned first, that need (another) look."""
    since = (now - timedelta(days=CVE_DAYS)).isoformat()
    outlets: dict[str, set] = defaultdict(set)
    for r in conn.execute(f"""SELECT outlet, title, summary FROM articles WHERE site = 'cyber' AND published >= ?
                              AND section IN ({','.join('?' * len(NEWS))})""", (since, *NEWS)):
        for cve in cves_in(f"{r['title']} {r['summary'] or ''}"):
            outlets[cve].add(r["outlet"])
    for r in conn.execute("SELECT cve FROM kev WHERE date_added >= ?", (since[:10],)):
        outlets[r["cve"]].add("KEV")
    fresh = {r["cve"] for r in conn.execute("SELECT cve FROM cves WHERE checked_at >= ?", ((now - timedelta(hours=CVE_REFRESH_HOURS)).isoformat(),))}
    return [c for c in sorted(outlets, key=lambda c: (-len(outlets[c]), c)) if c not in fresh][:CVE_MAX]


def update_cves(conn, now: datetime) -> str:
    todo = wanted_cves(conn, now)

    def one(cve):
        try:
            return parse_cve(get(CVE_API + cve).json())
        except Exception as ex:                            # reserved, rejected or unreachable: try again another day
            return {"cve": cve, "failed": short_error(ex)}
    with ThreadPoolExecutor(max_workers=8) as pool:
        found = list(pool.map(one, todo))
    scores = {}
    for i in range(0, len(todo), EPSS_BATCH):
        try:
            for d in get(EPSS_API, params={"cve": ",".join(todo[i:i + EPSS_BATCH])}).json().get("data") or []:
                scores[d["cve"]] = (float(d["epss"]), float(d["percentile"]), d["date"])
        except Exception as ex:
            print(f"  EPSS: {short_error(ex)}")
            break
    known = 0
    for f in found:
        epss = scores.get(f["cve"], (None, None, None))
        if "failed" in f and epss[0] is None:
            continue
        known += "failed" not in f
        row = {"cve": f["cve"]} | {k: f.get(k) for k in ("title", "vendor", "product", "published", "cvss", "severity", "cvss_version", "exploitation")} \
            | {"epss": epss[0], "percentile": epss[1], "epss_date": epss[2], "checked_at": now.isoformat()}
        conn.execute(f"INSERT OR REPLACE INTO cves({','.join(row)}) VALUES ({','.join('?' * len(row))})", tuple(row.values()))
    conn.execute("DELETE FROM cves WHERE checked_at < ?", ((now - timedelta(days=60)).isoformat(),))
    conn.commit()
    return f"CVE records: {known} of {len(todo)} read, {len(scores)} EPSS scores"


# ── Breaches and ransomware claims ────────────────────────────────────────────

def breaches(now: datetime) -> list[dict]:
    """Breaches Have I Been Pwned listed in the last BREACH_DAYS days, newest first. Counts and facts, no personal data."""
    since = (now - timedelta(days=BREACH_DAYS)).isoformat()
    rows = [b for b in get(HIBP_API).json() if (b.get("AddedDate") or "") >= since and not b.get("IsSpamList") and not b.get("IsRetired")
            and not b.get("IsFabricated")]
    rows.sort(key=lambda b: b["AddedDate"], reverse=True)
    return [{"name": b["Title"], "domain": b.get("Domain") or None, "breached": b.get("BreachDate"), "added": b["AddedDate"][:10],
             "accounts": b.get("PwnCount"), "data": b.get("DataClasses") or [], "verified": bool(b.get("IsVerified")),
             "url": f"https://haveibeenpwned.com/Breach/{quote(b['Name'])}"} for b in rows]


def claims(now: datetime) -> dict:
    """Posts per ransomware or extortion group in the last CLAIM_DAYS days (RansomLook), most active first. No victims' names."""
    groups: dict[str, dict] = {}
    posts = get(f"{CLAIMS_API}{CLAIM_DAYS}").json()
    for p in posts:
        name = str(p.get("group_name") or "").strip()
        if not name:
            continue
        g = groups.setdefault(name, {"name": name, "posts": 0, "latest": "", "url": f"https://www.ransomlook.io/group/{quote(name)}"})
        g["posts"] += 1
        g["latest"] = max(g["latest"], str(p.get("discovered") or "")[:10])
    ranked = sorted(groups.values(), key=lambda g: (-g["posts"], g["name"]))
    return {"days": CLAIM_DAYS, "posts": sum(g["posts"] for g in ranked), "groups": ranked}


def run(show: bool = False) -> dict:
    now = datetime.now(timezone.utc).replace(microsecond=0)
    conn = store.connect()
    data: dict = {"generated": now.isoformat()}
    try:
        print(update_cves(conn, now))
    except Exception as ex:                                # one service failing must not stop the rest
        print(f"CVE records: {short_error(ex)}")
    conn.close()
    for name, part in (("breaches", breaches), ("claims", claims)):
        try:
            data[name] = part(now)
        except Exception as ex:
            data[name], data[f"{name}_error"] = None, short_error(ex)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    print(f"Have I Been Pwned: {len(data['breaches'])} breaches listed in {BREACH_DAYS} days" if data["breaches"] is not None
          else f"Have I Been Pwned: {data['breaches_error']}")
    print(f"RansomLook: {data['claims']['posts']} posts by {len(data['claims']['groups'])} groups in {CLAIM_DAYS} days" if data["claims"]
          else f"RansomLook: {data['claims_error']}")
    if show:
        print(json.dumps(data, indent=1, ensure_ascii=False)[:6000])
    return data


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="CVE details, EPSS scores, breaches and ransomware claims for the Cyber site.")
    ap.add_argument("--show", action="store_true", help="print what was fetched")
    run(ap.parse_args().show)
