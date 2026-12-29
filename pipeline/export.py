"""
export.py - write the small JSON files the website reads.

Usage:
  python pipeline/export.py            # today's files for every site
  python pipeline/export.py --site geo

This is the "contract" between the pipeline and the website. The website never touches the
database or the state files; it only reads what this script writes into site/data/:

  site/data/index.json              which sites and pages exist, and which dates are available
  site/data/<site>/<date>.json      one day's brief for one site: what was reported that day
  site/data/<site>/more/<date>.json the same stories' earlier reports and articles, downloaded only
                                    when a visitor opens a story (kept for MORE_DAYS days)
  site/data/toolkit.json            the Toolkit page links
  site/feeds/                       RSS and CSV for other tools such as OpenCTI (machine_feeds.py)

Each daily file is a snapshot: tomorrow's run writes a new file and leaves this one alone,
so the date picker on the site can show any previous day exactly as it was.

A daily file holds only its own day. Until December 2026 it repeated every tracked story with all of
its history, changed or not: 11 MB a day, downloaded on every page, and a website that would have
outgrown GitHub Pages' limit (1 GB) by February 2027. Now a day is about 1.3 MB.

Nothing in here is written by AI. BLUF lines are taken from reports that already passed
the guardrails, and ranking is by how many outlets reported a story.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
from collections import Counter
from datetime import datetime, timedelta, timezone

import actors
import cluster
import content
import countries as gazetteer
import store
import tiers
from config import CONFIG, ROOT, load_site, load_sources, load_yaml, sites
from cyber_data import NEWS as CYBER_NEWS
from cyber_data import OUT as CYBER_DATA
from cyber_data import cves_in
from industries import Industry, load_industries, load_topics, matcher
from machine_feeds import cell
from narratives import load_state, overlap, publisher, status_of, strip_links, words

LINK = re.compile(r"\[[^\]]+\]\([^)]+\)")

SITE = ROOT / "site"
DATA = SITE / "data"
TOP_N = 5          # "Most reported today"
BLUF_N = 5         # bullets in the BLUF
BLUF_NEAR = 0.5    # ...each quoting the highest tier whose report says at least this share of what the closest one says of the title
WORLDWIDE_N = 12   # Global page: stories reported in the most regions
WORLDWIDE_MIN = 3  # ...by outlets from at least this many regions
HEADLINES_N = 40   # per headline list on the cyber page
FORMAT = 2         # of the daily file: 2 = the day's own reporting, with the rest in more/
MORE_DAYS = 14     # daily "more" files kept (older days: the earlier reporting is in the earlier days' files)
SITE_MB = 800      # when all the website's data is bigger than this, the oldest days go (GitHub Pages allows 1 GB)

# Headline lists (Cyber page) are configured in config/<site>/site.yaml under "lists:".


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    # compact separators keep the files small; the site doesn't care about pretty printing
    path.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


def window_for(cfg: dict, date: str) -> tuple[int, str]:
    """
    How many days this brief covers, and the first day. Normally 1 (just today). On a catch-up
    day set in site.yaml (catch_up_days: {monday: 4}) it covers Friday to Monday, so nothing
    reported over the weekend is missed. Every report and article carries the date it arrived,
    so this is just counting over a longer window: nothing is re-run.
    """
    weekday = datetime.fromisoformat(date).strftime("%A").lower()
    days = max(1, int((cfg.get("catch_up_days") or {}).get(weekday, 1)))
    return days, (datetime.fromisoformat(date) - timedelta(days=days - 1)).date().isoformat()


MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


def short_date(iso: str | None) -> str:
    """'2026-11-12T08:30:00+00:00' -> '12 Nov 2026' (the same in every country, unlike 11/12/2026)."""
    try:
        d = datetime.fromisoformat(iso).date() if iso and "T" in iso else datetime.fromisoformat((iso or "")[:10]).date()
    except ValueError:
        return ""
    return f"{d.day} {MONTHS[d.month - 1]} {d.year}"


def dated(text: str, published: str | None) -> str:
    """'[Reuters](...) reported that ...' -> 'On 12 Nov 2026, [Reuters](...) reported that ...'. Code, not AI. What the AI wrote about the outlet itself is left out."""
    text = tiers.undescribed(text)
    when = short_date(published)
    if not when:
        return text
    if text.startswith("According to "):
        text = "according to " + text[len("According to "):]
    return f"On {when}, {text}"


def with_label(outlet: str) -> dict:
    """{"label": "Russian state media"} for an outlet that has one (config/source_tiers.yaml)."""
    what = tiers.label(outlet)
    return {"label": what} if what else {}


def story_for_site(n: dict, start: str, kinds: dict[str, str], info: dict[str, dict] | None = None) -> dict:
    """
    Only the fields the website needs, counted over the brief's window (start .. today).
    Opinion and analysis pieces are left out of the story, its counts and its reports
    (content.split_story); they're listed separately under "Opinion and analysis".
    info: {article id: {"region", "type"}} from the database, for articles stored before
    stories kept the source region.
    """
    info = info or {}
    news, comment, keep, _ = content.split_story(n, kinds)
    n = n | {"articles": news, "reports": keep,
             "article_count": max(len(news), n.get("article_count", 0) - len(comment))}
    for a in n["articles"]:
        a.setdefault("region", (info.get(a.get("id")) or {}).get("region"))
    arts = [a for a in n.get("articles", []) if (a.get("added") or "") >= start]
    reps = [r for r in n.get("reports", []) if r["date"] >= start]
    also = [x for r in n.get("reports", []) for x in r.get("also", []) if (x.get("date") or "") >= start]
    more = [day for d, day in (n.get("more") or {}).items() if d >= start]      # articles no longer listed (narratives.trim)
    outlets = {a.get("publisher") or publisher(a["outlet"]) for a in arts} | {o for r in reps for o in r.get("outlets", [])} \
        | {x["outlet"] for x in also} | {o for day in more for o in day["outlets"]}
    window = arts or n["articles"]
    regions = sorted({a["region"] for a in window if a.get("region")} | {r for day in more for r in day["regions"]})
    mix = Counter(a.get("type") if a.get("type") in ("wire", "state-media") else "other" for a in window)
    mentioned: dict[str, set] = {}
    for a in n["articles"]:
        for d in a.get("dates") or []:
            mentioned.setdefault(d, set()).add(a.get("publisher") or publisher(a["outlet"]))
    published = {a["id"]: a.get("published") for a in n["articles"] if a.get("id")}
    out = {k: n.get(k) for k in ("id", "group", "title", "first_seen", "last_updated", "article_count")}
    if n.get("label") and n["label"] != n["title"] and n.get("label_fits", True):
        out["label"] = n["label"]                # the wider story; "title" is the latest lead headline
    if n.get("title_from"):
        out["title_from"] = {k: n["title_from"].get(k) for k in ("outlet", "url", "date")}
    out.update(
        status=status_of(n, start),
        outlets_period=len(outlets),
        articles_period=len(arts) + sum(len(day["ids"]) for day in more),
        reach=len(regions),                  # how many source regions' outlets reported it (geo)
        regions=regions,
        mix={k: v for k, v in mix.items() if k != "other"},
        single_source=len(outlets) == 1,
        state_media_only=bool(arts) and all(a.get("type") == "state-media" for a in arts),
        dates=[{"date": d, "outlets": len(p)} for d, p in sorted(mentioned.items())][-4:],
    )
    out["reports"] = []
    # The window's reports by source tier and time (tiers.in_order), then the earlier ones, newest first.
    reports = [r if r.get("published") else r | {"published": min((published.get(i) or "" for i in r.get("articles", [])), default="")}
               for r in n.get("reports", [])]
    reports = tiers.in_order([r for r in reports if r["date"] >= start]) + [r for r in reports if r["date"] < start]
    out["major"] = any(tiers.tier(o) <= 2 for o in outlets)          # a news agency or major outlet reported it
    for r in reports:
        when = r.get("published") or min((published.get(i) or "" for i in r.get("articles", [])), default="") or r["date"]
        out["reports"].append({"date": r["date"], "published": when, "text": dated(r["text"], when),
                               "outlets": r.get("outlets", []),
                               "also": [{k: x.get(k) for k in ("outlet", "url", "published", "date")} | with_label(x["outlet"])
                                        for x in sorted(r.get("also", []), key=lambda x: tiers.tier(x["outlet"]))]})
    out["articles"] = [{k: a.get(k) for k in ("title", "outlet", "url", "published", "type", "lang", "added", "region")} | with_label(a["outlet"])
                       for a in n.get("articles", [])]
    if n.get("subject"):
        out["subject"] = n["subject"]
    return out


def article_info(conn, articles: list[dict]) -> dict[str, dict]:
    """{article id: {"region", "type"}} from the database (source region for reach)."""
    ids = [a["id"] for a in articles if a.get("id") and not a.get("region")]
    out = {}
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        out.update({r[0]: {"region": r[1], "type": r[2]} for r in conn.execute(
            f"SELECT id, region, type FROM articles WHERE id IN ({','.join('?' * len(chunk))})", chunk)})
    return out


def rank_key(s: dict):
    """Counted, not judged: most source regions first (geo), then most outlets, then most articles."""
    return (-s.get("reach", 0), -s["outlets_period"], -s["articles_period"], -s["article_count"])


def worldwide(stories: list[dict], site: str) -> list[str]:
    """Global page: stories reported by outlets in the most regions, whatever region they are about."""
    g = gazetteer.load(site)
    if not g:
        return []
    def tier(s):
        lead = (s.get("countries") or [None])[0]
        return g.tier(lead, "global") if lead in g.countries else 3
    wide = [s for s in stories if s["status"] != "unchanged" and s.get("reach", 0) >= WORLDWIDE_MIN]
    wide.sort(key=lambda s: (-s["reach"], -s["outlets_period"], tier(s)))
    return [s["id"] for s in wide[:WORLDWIDE_N]]


def coverage(state: dict, start: str, date: str) -> dict | None:
    """
    Collection statistics for the window (narratives.py save_coverage), summed over its days; "waiting"
    is how many groups the latest run left for the next one, which doesn't add up.
    """
    days = [d for d in state.get("coverage", []) if start <= d["date"] <= date]
    if not days:
        return None
    out = Counter()
    for d in days:
        out.update({k: v for k, v in d.items() if isinstance(v, (int, float))})
    out["waiting"] = max(days, key=lambda d: d["date"]).get("waiting", 0)
    errors = [e for d in days for e in d.get("errors", [])][-3:]       # why AI calls failed, if they did
    return dict(out) | ({"errors": errors} if errors else {})


def bluf(stories: list[dict], start: str) -> list[dict]:
    """
    Bottom line up front, assembled, not written: for the most reported stories today, take
    the report that passed the guardrails and says most of what the title says (then the one most
    outlets confirmed, then the newest: the newest alone was often a side detail). If a story has no
    checked report, use a real headline instead. No new AI text is created here.

    Stories that a news agency or major outlet reported come first (tiers 1 and 2), each part in its own
    order. The quote comes from the highest tier with a report close to the title (BLUF_NEAR, and two of its
    words at least); of that tier's reports, the closest to the title, then the newest. If only tiers 4 and 5
    have a report but an agency or major outlet has a headline that close, its headline is shown, marked as one.
    """
    lines = []
    for s in sorted(stories, key=lambda s: not s.get("major"))[:BLUF_N]:
        todays = [r for r in s["reports"] if r["date"] >= start]   # by tier and time
        if todays:
            title = words(s["title"])
            shared = {id(r): len(title & words(r["text"])) for r in todays}
            enough = min(max(shared.values()), max(2, max(shared.values()) * BLUF_NEAR))
            best = min((r for r in todays if shared[id(r)] >= enough),
                       key=lambda r: (tiers.report_tier(r), -shared[id(r)], todays.index(r)))
            # Only state media or a limited outlet has a report, but an agency or major outlet has a headline: use that.
            better = [a for a in s["articles"] if tiers.of_article(a) <= 2 and (a.get("added") or "") >= start
                      and (a.get("lang") or "en") == "en" and not cluster.NOT_A_TITLE.search(a["title"])
                      and len(title & words(a["title"])) >= max(2, len(title) * BLUF_NEAR)]
            if tiers.report_tier(best) >= tiers.LIMITED and better:
                a = min(better, key=lambda a: (tiers.of_article(a), -len(title & words(a["title"]))))
                lines.append({"story": s["id"], "title": s["title"], "kind": "headline",
                              "text": f"[{publisher(a['outlet'])}]({a['url']}): {a['title']}"})
                continue
            lines.append({"story": s["id"], "title": s["title"], "text": best["text"], "kind": "report"})
        elif s["articles"]:
            a = s["articles"][0]
            lines.append({"story": s["id"], "title": s["title"], "kind": "headline",
                          "text": f"[{a['outlet']}]({a['url']}): {a['title']}"})
    return lines


STAGE = re.compile(r"\b(resolved|completed|monitoring|identified|investigating|postmortem)\b", re.I)


def stage_of(title: str, summary: str) -> str | None:
    """How far a provider says an incident is: the first such word in its status entry (the latest update comes first)."""
    m = STAGE.search(title or "") or STAGE.search(summary or "")
    return m.group(1).lower() if m else None


def headline_lists(conn, site: str, cfg: dict, date: str, window: int = 1) -> list[dict]:
    """
    Plain headline lists per section, straight from the feeds (no AI at all). Set in site.yaml:
    "match: <industry>" keeps only what industries.yaml calls a security or disruption item of that
    industry, "hide: [words]" leaves out headlines with those words (product news).
    """
    out = []
    for lst in cfg.get("lists", []):
        days, limit = max(lst.get("days", 2), window), lst.get("limit", HEADLINES_N)
        since = (datetime.fromisoformat(date) - timedelta(days=days - 1)).isoformat()
        rows = [dict(r) for r in conn.execute(
            """SELECT title, summary, outlet, url, published, type, kind FROM articles
               WHERE site=? AND section=? AND published >= ? ORDER BY published DESC""", (site, lst["section"], since))]
        if lst.get("match"):
            ind = next(Industry(x) for x in load_industries(site) if x["id"] == lst["match"])
            rows = [r for r in rows if ind.matches(r["title"], r["summary"], False)]
        if lst.get("hide"):
            hide = matcher(lst["hide"])
            rows = [r for r in rows if not hide(r["title"])]
        if lst["section"] == "status":
            rows = [r | {"stage": stage_of(r["title"], r["summary"])} for r in rows]
        out.append({"id": lst["section"], "name": lst["name"], "days": days, "total": len(rows),
                    "items": [{k: v for k, v in r.items() if k != "summary"} for r in rows[:limit]]})
    return out


QUIET = ("id", "title", "status", "region", "group", "countries", "lead", "first_seen", "last_updated", "last_reported")


def for_day(s: dict, start: str) -> tuple[dict, dict | None]:
    """
    One story as (what the daily file says, what the "more" file adds). A story with no new reporting is
    one line in a list, so a few fields will do; its reporting is in the file of the day it was last
    reported. The others bring the window's reports and articles, and leave their earlier ones to "more".
    (A story that only got more coverage keeps its latest report: the card shows it.)
    """
    if s["status"] == "unchanged":
        return {k: s[k] for k in QUIET if s.get(k)}, None
    old_reports = [r for r in s["reports"] if r["date"] < start and not any((x.get("date") or "") >= start for x in r.get("also") or [])]
    if len(old_reports) == len(s["reports"]):
        old_reports = old_reports[1:]
    old_articles = [a for a in s["articles"] if (a.get("added") or "") < start]
    keep = {id(x) for x in old_reports} | {id(x) for x in old_articles}
    out = s | {"reports": [r for r in s["reports"] if id(r) not in keep], "articles": [a for a in s["articles"] if id(a) not in keep]}
    if not old_reports and not old_articles:
        return out, None
    return out | {"earlier": {"reports": len(old_reports), "articles": len(old_articles)}}, {"reports": old_reports, "articles": old_articles}


def export_site(site: str, conn, date: str) -> str:
    cfg, state = load_site(site), load_state(site)
    days, start = window_for(cfg, date)
    recent = (datetime.fromisoformat(start) - timedelta(days=1)).date().isoformat()
    all_articles = [a for n in state["narratives"] for a in n["articles"]]
    kinds = content.kinds_by_id(conn, all_articles, site)
    info = article_info(conn, all_articles)
    stories = [story_for_site(n, start, kinds, info) for n in state["narratives"]]
    place_stories(site, stories)
    if site == "cyber":
        for s in stories:
            s["names"] = named_in([a["title"] for a in s["articles"]] + [strip_links(r["text"]) for r in s["reports"]])
    stories.sort(key=rank_key)
    active = [s for s in stories if s["status"] in ("new", "updated")]      # new reporting, not just more coverage
    sources = load_sources(site)
    countries, headlines = country_summary(conn, site, stories, start, date)
    cov = coverage(state, start, date)
    split = [(s["id"], *for_day(s, start)) for s in stories]
    more = {sid: rest for sid, _, rest in split if rest}
    day = {
        "v": FORMAT,
        "site": site,
        "name": cfg["name"],
        "date": date,
        "window": {"days": days, "start": start},
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "groups": [{"id": g["id"], "name": g["name"]} | ({"short": g["short"]} if g.get("short") else {}) for g in cfg["groups"]],
        "pages": pages_for(cfg),
        "bluf": bluf(active if site != "cyber" else [s | {"major": False} for s in active], start),    # tiers are for news, not security research
        "top": [s["id"] for s in active[:TOP_N]],
        "worldwide": worldwide(stories, site),
        "stories": [s for _, s, _ in split],
        "more": f"data/{site}/more/{date}.json",
        "lists": headline_lists(conn, site, cfg, date, days),
        # Headline-type sections look back one extra day: the brief runs in the morning, so
        # "since midnight" would only be a few hours (and CISA usually adds to KEV in the US afternoon).
        "industries": industry_sections(conn, site, stories, start, recent),
        "topics": topic_sections(conn, site, stories, recent),
        "vulns": vulnerabilities(conn, recent) if site == "cyber" else None,
        "actors": named_actors(conn, recent) if site == "cyber" else None,
        "incidents": cyber_extras(date) if site == "cyber" else None,
        "iocs": indicators(conn, date, start) if site == "cyber" else None,
        "sec_incidents": sec_incidents() if site == "cyber" else None,
        "markets": markets_extras(cfg, date) if site == "markets" else None,
        "commentary": commentary(conn, site, cfg, state, kinds, recent),
        "countries": countries,
        "headlines": headlines,         # per-country headlines, in their own file
        "stats": {"sources": len(sources),
                  "reports": sum(1 for s in stories for r in s["reports"] if r["date"] >= start),
                  "corroborations": sum(1 for s in stories for r in s["reports"] for x in r["also"] if (x.get("date") or "") >= start),
                  "removed": (cov or {}).get("rejected", 0),        # AI sentences the guardrails rejected, all runs
                  "coverage": cov},
    }
    # The outlets' labels go in last: "(Qatari state-funded)" must not count when code looks for the countries,
    # names and words of a story.
    for s in [*day["stories"], *more.values(), {"reports": day["bluf"]}]:
        for r in s.get("reports") or []:
            r["text"] = tiers.labelled(r["text"])
    path = DATA / site / f"{date}.json"
    write_json(path, day)
    write_json(DATA / site / "more" / f"{date}.json", more)
    span = f" (catch-up: {days} days from {start})" if days > 1 else ""
    return f"{path.relative_to(ROOT)}: {len(stories)} stories, {len(day['bluf'])} BLUF lines{span}"



# ── Markets extras (markets_data.py) ──────────────────────────────────────────

MARKET_DATA = ROOT / "data" / "markets-data.json"
GEO_LINKS_N = 12


def market_data() -> dict | None:
    """What markets_data.py fetched this run (None if it didn't run)."""
    try:
        return json.loads(MARKET_DATA.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def geo_links(cfg: dict, date: str) -> list[dict]:
    """
    Today's Geopolitical stories about market topics (site.yaml "geo_links": oil, sanctions,
    tariffs...): wider-story name, title or newest headlines contain one of the words. Read from
    the Geopolitical file written just before (sites are exported in alphabetical order).
    """
    terms = [t.lower() for t in cfg.get("geo_links") or []]
    try:
        geo = json.loads((DATA / "geo" / f"{date}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not terms:
        return []
    pattern = re.compile(r"\b(" + "|".join(re.escape(t) for t in terms) + r")\b", re.I)
    out = []
    for s in geo.get("stories", []):
        if s.get("status") not in ("new", "updated", "covered"):
            continue
        text = " ".join([s.get("label") or "", s["title"]] + [a["title"] for a in s.get("articles", [])[:6]])
        found = sorted({m.lower() for m in pattern.findall(text)})
        if found:
            out.append({k: s.get(k) for k in ("id", "title", "label", "region", "status", "outlets_period")} | {"terms": found[:4]})
    out.sort(key=lambda s: -(s.get("outlets_period") or 0))
    return out[:GEO_LINKS_N]


def markets_extras(cfg: dict, date: str) -> dict:
    data = market_data() or {}
    return {"generated": data.get("generated"), "rates": data.get("rates") or [],
            "calendar": data.get("calendar") or {}, "filings": data.get("filings") or {"configured": False},
            "geo": geo_links(cfg, date)}


def sec_incidents() -> dict | None:
    """For the Cyber site: 8-K Item 1.05 (material cybersecurity incidents) filed in the last day."""
    f = (market_data() or {}).get("filings") or {}
    if not f.get("configured") or f.get("error"):
        return {"configured": bool(f.get("configured")), "error": f.get("error"), "filings": []}
    return {"configured": True, "filings": next((g["filings"] for g in f.get("groups", []) if g["item"] == "1.05"), [])}

# ── Pages and opinion ──────────────────────────────────────────────────────

# What a page can show, top to bottom (set per page in config/<site>/site.yaml under "pages:")
BLOCKS = {"bluf", "top", "worldwide", "stories", "regions", "countries", "commentary", "industries", "vulns", "iocs", "quality",
          "disclaimer", "rates", "calendar", "filings", "geolinks", "secincidents", "topics", "actors", "claims", "breaches", "bulletins"}
COMMENTARY_N = 30        # opinion and analysis pieces listed per group


def pages_for(cfg: dict) -> list[dict]:
    """The sidebar: which pages exist and what each one shows. Checked here so a typo fails loudly."""
    groups = [g["id"] for g in cfg["groups"]]
    lists = [lst["section"] for lst in cfg.get("lists", [])]
    pages = cfg.get("pages") or ([{"id": "brief", "name": "Brief", "show": ["bluf", "top", "stories", "commentary"]}]
                                 + [{"id": f"list-{x}", "name": x.title(), "show": [f"list:{x}"]} for x in lists])
    seen, out = set(), []
    for p in pages:
        pid, show = str(p.get("id", "")), list(p.get("show") or [])
        problem = ("needs an id" if not pid else
                   "id can't look like a date" if re.fullmatch(r"\d{4}-\d{2}-\d{2}", pid) else
                   "id is used twice" if pid in seen else
                   "id may only use a-z, 0-9 and -" if not re.fullmatch(r"[a-z0-9-]+", pid) else None)
        for b in show:
            kind, _, arg = b.partition(":")
            if not (b in BLOCKS or (kind == "group" and arg in groups) or (kind == "list" and arg in lists)):
                problem = f"unknown block '{b}' (use {sorted(BLOCKS)}, group:<id>, list:<section>)"
        if problem:
            raise SystemExit(f"config/{cfg['id']}/site.yaml, pages, '{pid or p}': {problem}")
        seen.add(pid)
        out.append({"id": pid, "name": p.get("name", pid), "show": show} | ({"icon": p["icon"]} if p.get("icon") else {}))
    return out


def commentary(conn, site: str, cfg: dict, state: dict, kinds: dict[str, str], since: str) -> list[dict]:
    """
    Opinion and analysis pieces (content.py), listed separately and labelled: never reports,
    never counted. Each is filed under a group: geo by its source's region, cyber by its section.
    """
    group_of_section = {sec: g["id"] for g in cfg["groups"] for sec in g.get("sections", [])}
    default = cfg["groups"][0]["id"]
    rows = [dict(r) for r in conn.execute(
        """SELECT title, outlet, url, published, type, kind, region, section FROM articles
           WHERE site=? AND kind IN ('opinion', 'analysis') AND first_seen >= ? ORDER BY published DESC""",
        (site, since))]
    # Pieces that sat inside a story from before opinion was separated
    for n in state["narratives"]:
        for a in n["articles"]:
            if kinds.get(a.get("id"), "news") in content.COMMENTARY and (a.get("added") or "") >= since:
                rows.append(a | {"kind": kinds[a["id"]], "region": n["group"]})
    out, seen, per_group = [], set(), {}
    for r in sorted(rows, key=lambda r: r.get("published") or "", reverse=True):
        g = (r.get("region") if site == "geo" else group_of_section.get(r.get("section"))) or default
        g, found = subject_region(site, r["title"], g)          # geo: filed by what it's about
        if r["url"] in seen or per_group.get(g, 0) >= COMMENTARY_N:
            continue
        seen.add(r["url"])
        per_group[g] = per_group.get(g, 0) + 1
        out.append({k: r.get(k) for k in ("title", "outlet", "url", "published", "type", "kind")} | {"group": g, "countries": found})
    return out


# ── Countries and tiers ───────────────────────────────────────────────────

HOT_MIN = 8          # a hotspot needs at least this many headlines in the last 24 hours...
HOT_RATIO = 2.0      # ...and twice its usual SHARE of all headlines over the 7 days before
HOT_DAYS = 3         # days of full collection needed before any hotspot is shown
HEADS_N = 25         # "other headlines" kept per country, newest first


def baseline(per_day: dict[int, Counter], totals: dict[int, int]) -> tuple[dict[str, float], int]:
    """
    Each country's usual share of headlines, from the days before the last 24 hours.
    Only "full" days count: a day with less than 60% of the busiest day's headlines was a
    partial download (first run, outage) and would make every country look unusually busy.
    Returns ({country: share}, number of full days).
    """
    if not totals:
        return {}, 0
    full = [d for d, n in totals.items() if n >= 0.6 * max(totals.values())]
    seen = sum(totals[d] for d in full) or 1
    shares = Counter()
    for d in full:
        shares.update(per_day.get(d, Counter()))
    return {c: n / seen for c, n in shares.items()}, len(full)


def place_stories(site: str, stories: list[dict]):
    """
    Add countries, lead country, region (by subject, not by outlet) and domestic/international
    to each story (countries.py). Then your manual placements from corrections.yaml ("place:").
    """
    g = gazetteer.load(site)
    if not g:
        return
    for s in stories:
        # What was reported, not who reported it: "[Dawn (Pakistan)](...) reported" placed Norwegian airline news in Pakistan
        texts = [LINK.sub(" ", r["text"]) for r in s["reports"][:10]] + [a["title"] for a in s["articles"]]
        sources = Counter(a["region"] for a in s["articles"] if a.get("region"))
        name = s.get("label") or s["title"]       # the wider story places it, so it doesn't move daily
        s.update(g.place(g.score(texts, name), s["group"], name, s.get("subject"), sources))
    path = CONFIG / site / "corrections.yaml"
    rules = (load_yaml(path).get("place") or []) if path.exists() else []
    regions = {c["region"] for c in g.countries.values()} | {"global"}
    for rule in rules:
        want = str(rule.get("story", "")).strip().lower()
        for s in stories:
            if want and want in (s["id"].lower(), s["title"].lower(), (s.get("label") or "").lower()):
                if rule.get("region") in regions:
                    s["region"] = rule["region"]
                cs = [c for c in rule.get("countries") or [] if c in g.countries]
                if cs:
                    s["countries"], s["lead"] = cs, cs[0]
                    s["scope"] = "domestic" if len(cs) == 1 else "international"
                s["why"] = "placed by hand (corrections.yaml)"


def country_summary(conn, site: str, stories: list[dict], start: str, date: str) -> tuple[dict | None, str | None]:
    """
    Per country: how many news headlines mention it, whether that's unusually many (hotspot),
    and the headlines that aren't part of any story yet. Counted from the feeds, no AI.

    Up to 25 headlines per country, from the last 24 hours (or the whole catch-up
    window on a Monday). They go in their OWN file, site/data/<site>/headlines/<date>.json,
    which the website only downloads when you open a region page or search. Each headline is
    stored once, and countries point at it by number, since one headline often names several.
    """
    g = gazetteer.load(site)
    if not g:
        return None, None
    now = datetime.now(timezone.utc)
    day_ago, week_ago = (now - timedelta(days=1)).isoformat(), (now - timedelta(days=8)).isoformat()
    since = min(day_ago, start)                       # 24 hours, or the catch-up window if longer
    in_story = {a["url"] for s in stories for a in s["articles"]}
    last24, heads = Counter(), {}
    per_day, totals, total24 = {}, Counter(), 0       # day 1..7 before the last 24 hours
    for r in conn.execute("""SELECT title, outlet, url, published, type FROM articles
                             WHERE site=? AND COALESCE(kind, 'news')='news' AND published >= ?
                             ORDER BY published DESC""", (site, week_ago)):
        hits = [c for c, w in g.find(r["title"]).items() if w >= 1]       # venues alone don't count
        try:
            ago = (now - datetime.fromisoformat(r["published"])).days      # 0 = last 24 hours
        except ValueError:
            continue
        if ago <= 0:
            total24 += 1
            last24.update(hits)
        elif ago <= 7:
            totals[ago] += 1
            per_day.setdefault(ago, Counter()).update(hits)
        for c in hits:
            if r["published"] >= since and r["url"] not in in_story:
                heads.setdefault(c, []).append(dict(r))
    shares, full_days = baseline(per_day, totals)
    history = full_days >= HOT_DAYS                   # enough full days to know what's "normal"
    wanted = set(last24) | set(heads) | {c for s in stories for c in s.get("countries", [])} \
        | {c for c in g.countries if g.tier(c, "regional") == 1}
    out, items, index, by_country = {}, [], {}, {}
    for c in wanted:
        info = g.countries[c]
        # "usual" = its normal share of today's volume, so adding sources doesn't make everything hot
        avg = shares.get(c, 0) * total24 if history else None
        mine, keys = [], set()
        for a in heads.get(c, []):                     # collapse the same headline from several feeds
            key = re.sub(r"[^a-z0-9]+", "", a["title"].lower())[:60]
            if key not in keys:
                keys.add(key)
                mine.append(a)
        for a in mine[:HEADS_N]:
            if a["url"] not in index:
                index[a["url"]] = len(items)
                items.append({k: a[k] for k in ("title", "outlet", "url", "published")} | ({"type": a["type"]} if a["type"] == "state-media" else {}))
            by_country.setdefault(c, []).append(index[a["url"]])
        out[c] = {"name": info["name"], "region": info["region"],
                  "global": g.tier(c, "global"), "regional": g.tier(c, "regional"),
                  "last24": last24[c], "avg7": round(avg, 1) if avg is not None else None,
                  "hotspot": bool(avg is not None and last24[c] >= HOT_MIN and last24[c] >= HOT_RATIO * max(avg, 1)),
                  "heads_total": len(mine), "heads_shown": min(len(mine), HEADS_N)}
    path = DATA / site / "headlines" / f"{date}.json"
    write_json(path, {"since": since, "items": items, "by_country": by_country})
    return out, f"data/{site}/headlines/{date}.json"


def subject_region(site: str, title: str, fallback: str) -> tuple[str, list[str]]:
    """Where an opinion piece belongs, by the countries in its headline (same idea as for stories)."""
    g = gazetteer.load(site)
    if not g:
        return fallback, []
    found = [c for c, w in g.find(title).items() if w >= 1]
    regions = {g.region(c) for c in found}
    return (regions.pop() if len(regions) == 1 else "global" if regions else fallback), found


# ── Cyber extras ───────────────────────────────────────────────────────────

IOC_ITEMS_SHOWN = 300     # per report on the page; the CSV download has all of them
SAME_HEADLINE = 0.6       # headlines that share this much of their words are listed once


def collapse(hits: list[dict], limit: int) -> list[dict]:
    """Newest first, with near-identical headlines (four outlets, one airspace incursion) on one line: "and 3 similar"."""
    groups = []
    for a in sorted(hits, key=lambda a: a["published"], reverse=True):
        w = words(a["title"])
        same = next((g for g in groups if overlap(w, g["w"]) >= SAME_HEADLINE), None)
        if same:
            same["similar"] += 1
        else:
            groups.append({"w": w, "item": a, "similar": 0})
    keep = ("title", "outlet", "url", "published", "type", "kind", "cyber")
    return [{k: g["item"][k] for k in keep if k in g["item"]} | {"similar": g["similar"]} for g in groups][:limit]


def industry_sections(conn, site: str, stories: list[dict], start: str, recent: str) -> list[dict]:
    """
    Items about each industry (config/<site>/industries.yaml) from EVERY source, matched by keywords.
    "cyber": the item comes from a cyber source or its headline is about a cyber incident; the page
    lists those first and folds the rest (strikes, fires, sanctions) under them.
    """
    industries = load_industries(site)
    if not industries:
        return []
    rows = [dict(r) for r in conn.execute(
        """SELECT site, section, outlet, title, summary, url, published, type, kind FROM articles
           WHERE published >= ? AND NOT (site = 'cyber' AND section IN ('advisories', 'status'))
             AND COALESCE(kind, 'news') != 'offtopic'""", (recent,))]   # bulletins have their own page
    out = []
    for cfg in industries:
        ind = Industry(cfg)
        hits = []
        for r in rows:
            ours = r["site"] == "cyber" and r["section"] in CYBER_NEWS
            if ind.matches(r["title"], r["summary"], ours):
                hits.append(r | {"cyber": ours or ind.is_cyber(r["title"])})
        ids = [s["id"] for s in stories if s["status"] != "unchanged" and ind.matches(
            s["title"], " ".join([strip_links(r["text"]) for r in s["reports"] if r["date"] >= start]
                                 + [a["title"] for a in s["articles"]]), True)]
        out.append({"id": ind.id, "name": ind.name, "stories": ids, "items": collapse([r for r in hits if r["cyber"]], 60)
                    + collapse([r for r in hits if not r["cyber"]], 40)})
    return out


def topic_sections(conn, site: str, stories: list[dict], recent: str) -> list[dict]:
    """The site's topics (config/<site>/topics.yaml): the stories and headlines whose HEADLINE has one of a topic's words."""
    topics, _ = load_topics(site)
    if not topics:
        return []
    rows = [dict(r) for r in conn.execute(
        f"""SELECT outlet, title, url, published, type, kind FROM articles WHERE site = ? AND published >= ?
            AND section IN ({','.join('?' * len(CYBER_NEWS))}) AND COALESCE(kind, 'news') != 'offtopic'""", (site, recent, *CYBER_NEWS))]
    out = []
    for cfg in topics:
        t = Industry({**cfg, "topic": cfg["words"]})
        hits = [r for r in rows if t.topic(t.exclude_phrases(r["title"]))]
        ids = [s["id"] for s in stories if s["status"] != "unchanged" and t.topic(t.exclude_phrases(s["title"]))]
        out.append({"id": t.id, "name": t.name, "stories": ids, "total": len(hits), "items": collapse(hits, 40)})
    return out


def named_in(texts: list[str]) -> list[dict]:
    """The threat groups, malware and CVEs a story's headlines and reports name (actors.py), for its card: found by code."""
    names, cves = {}, {}
    for t in texts:
        for e in actors.load().find(t):
            names.setdefault(e["name"], {"name": e["name"], "kind": actors.KINDS[e["kind"]], "url": actors.page_of(e)})
        for c in cves_in(t):
            cves.setdefault(c, {"name": c, "kind": "CVE", "url": f"https://nvd.nist.gov/vuln/detail/{c}"})
    return [*names.values(), *cves.values()][:8]


ACTORS_N = 60


def named_actors(conn, start: str) -> list[dict]:
    """
    Threat groups and malware named in the cyber news, research and government sources in this window:
    how many outlets named each, and their newest headlines. Counted by code, nothing concluded.
    """
    found: dict[str, dict] = {}
    for r in conn.execute(f"""SELECT title, summary, url, outlet, published FROM articles WHERE site='cyber' AND published >= ?
                              AND section IN ({','.join('?' * len(CYBER_NEWS))}) ORDER BY published DESC""", (start, *CYBER_NEWS)):
        for e in actors.load().find(f"{r['title']}. {r['summary'] or ''}"):
            f = found.setdefault(e["name"], {"name": e["name"], "kind": actors.KINDS[e["kind"]], "url": actors.page_of(e), "outlets": set(), "articles": []})
            f["outlets"].add(publisher(r["outlet"]))
            f["articles"].append({"title": r["title"], "url": r["url"], "outlet": r["outlet"]})
    ranked = sorted(found.values(), key=lambda f: (-len(f["outlets"]), -len(f["articles"]), f["name"]))[:ACTORS_N]
    return [f | {"outlets": len(f["outlets"]), "total": len(f["articles"]), "articles": f["articles"][:4]} for f in ranked]


def cyber_extras(date: str) -> dict:
    """Breaches and ransomware claims, as cyber_data.py fetched them in this run (None: not fetched, with the reason)."""
    try:
        data = json.loads(CYBER_DATA.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"breaches": None, "claims": None}
    return {k: data.get(k) for k in ("generated", "breaches", "breaches_error", "claims", "claims_error") if k in data}


VULNS_N = 60


def vulnerabilities(conn, start: str) -> dict:
    """
    Newly added to CISA KEV in this window, and CVE numbers in the cyber news, research and government
    sources. Not those in vendors' bulletins: on 22 December 2026 they were 37 of the 40 shown. "info" is
    what the CVE record and EPSS say (cyber_data.py).
    """
    cols = "cve, vendor, product, name, description, date_added, due_date, ransomware"

    def short(row):
        d = dict(row)
        if len(d.get("description") or "") > 280:
            d["description"] = d["description"][:280].rsplit(" ", 1)[0] + "…"
        return d
    kev_new = [short(r) for r in conn.execute(f"SELECT {cols} FROM kev WHERE date_added >= ? ORDER BY date_added DESC, cve", (start,))]
    mentions: dict[str, list[dict]] = {}
    bulletins = set()
    for r in conn.execute("SELECT title, summary, url, outlet, published, section FROM articles WHERE site='cyber' AND published >= ?", (start,)):
        for cve in cves_in(f"{r['title']} {r['summary'] or ''}"):
            if r["section"] in CYBER_NEWS:
                mentions.setdefault(cve, []).append(dict(r))
            else:
                bulletins.add(cve)
    known = list({*mentions, *(k["cve"] for k in kev_new)})
    kev, info = {}, {}
    for i in range(0, len(known), 500):
        some, marks = known[i:i + 500], ",".join("?" * len(known[i:i + 500]))
        kev.update({r["cve"]: short(r) for r in conn.execute(f"SELECT {cols} FROM kev WHERE cve IN ({marks})", some)})
        info.update({r["cve"]: {k: r[k] for k in r.keys() if k not in ("cve", "checked_at") and r[k] is not None}
                     for r in conn.execute(f"SELECT * FROM cves WHERE cve IN ({marks})", some)})
    for k in kev_new:
        k["info"] = info.get(k["cve"])
    in_news = [{"cve": cve, "outlets": len({publisher(a["outlet"]) for a in arts}),
                "articles": [{k: a[k] for k in ("title", "url", "outlet")} for a in sorted(arts, key=lambda a: a["published"], reverse=True)[:3]],
                "kev": kev.get(cve), "info": info.get(cve)} for cve, arts in mentions.items()]
    in_news.sort(key=lambda c: (-c["outlets"], c["kev"] is None, -((c["info"] or {}).get("epss") or 0), c["cve"]))
    return {"kev_new": kev_new, "in_news": in_news[:VULNS_N], "in_bulletins": len(bulletins - set(mentions))}


def indicators(conn, date: str, start: str) -> dict:
    """IOCs collected by indicators.py in this window. Values are already defanged."""
    rows = [dict(r) for r in conn.execute("SELECT * FROM iocs WHERE first_seen >= ? ORDER BY first_seen DESC", (start,))]
    groups: dict[tuple, dict] = {}
    for r in rows:
        g = groups.setdefault((r["source"], r["report_url"], r["report_title"]), {   # trackers: one card per threat type
            "source": r["source"], "url": r["report_url"], "title": r["report_title"],
            "first_seen": r["first_seen"], "counts": {}, "items": {}, "kind": "report" if r["report_url"] else "tracker"})
        g["counts"][r["type"]] = g["counts"].get(r["type"], 0) + 1
        lst = g["items"].setdefault(r["type"], [])
        if len(lst) < IOC_ITEMS_SHOWN:
            lst.append(r["value"] + (f"  ({r['malware']})" if r["malware"] else ""))
    path = DATA / "cyber" / f"iocs-{date}.csv"       # full download for analysts and tools
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["first_seen", "source", "report_title", "report_url", "type", "value_defanged", "malware"])
        w.writerows([r["first_seen"], cell(r["source"]), cell(r["report_title"]), cell(r["report_url"]), r["type"], r["value"],
                     cell(r["malware"])] for r in rows)
    ordered = sorted(groups.values(), key=lambda g: (g["kind"] != "report", -sum(g["counts"].values())))
    return {"groups": ordered, "total": len(rows), "csv": f"data/cyber/iocs-{date}.csv" if rows else None}


def prune_old(site: str, today: str) -> int:
    """
    Keep only the last keep_days of daily files on the website (site.yaml, default 365).
    Older briefs, their headlines files and IOC CSVs are deleted; "more" files go after MORE_DAYS. Git
    still remembers them (every commit is kept), so nothing is truly lost:
    "git log -- site/data/geo/2026-01-05.json" finds one.
    """
    def cutoff(days):
        return (datetime.fromisoformat(today) - timedelta(days=days)).date().isoformat()
    keep, gone = cutoff(int(load_site(site).get("keep_days", 365))), 0
    for path, oldest in [*((p, keep) for p in day_files(site)), *((p, cutoff(MORE_DAYS)) for p in (DATA / site / "more").glob("20*.json"))]:
        if DAY_IN_NAME.search(path.name).group(1) < oldest:
            path.unlink()
            gone += 1
    return gone


def compact(site: str, path) -> tuple[int, int] | None:
    """
    Rewrite a daily file from before FORMAT 2 the way they are written now (for_day). Returns its size
    before and after, or None if it is in today's format already. The full version stays in Git's history.
    """
    text = path.read_text(encoding="utf-8")
    day = json.loads(text)
    if day.get("v", 1) >= FORMAT:
        return None
    start = (day.get("window") or {}).get("start", day["date"])
    split = [(s["id"], *for_day(s, start)) for s in day["stories"]]
    day["v"], day["stories"] = FORMAT, [s for _, s, _ in split]
    more = {sid: rest for sid, _, rest in split if rest}
    recent = sorted((p.stem for p in (DATA / site).glob("20*.json")), reverse=True)[:MORE_DAYS]
    if path.stem in recent:                                       # older days: no "more" file is kept
        day["more"] = f"data/{site}/more/{path.stem}.json"
        write_json(DATA / site / "more" / path.name, more)
    write_json(path, day)
    return len(text.encode()), path.stat().st_size


DAY_IN_NAME = re.compile(r"(\d{4}-\d{2}-\d{2})")


def day_files(site: str) -> list:
    """Every file that belongs to one day of a site: the brief, its headlines, its IOC list."""
    return [p for pattern in ("20*.json", "headlines/20*.json", "iocs-20*.csv") for p in (DATA / site).glob(pattern)
            if DAY_IN_NAME.search(p.name)]


def fit_the_limit(limit_mb: int = SITE_MB) -> int:
    """
    GitHub Pages refuses a website over 1 GB: publishing would simply stop. So if the data outgrows
    limit_mb, whole days go, oldest first, whatever keep_days says. Returns how many files went.
    """
    size = sum(p.stat().st_size for p in DATA.rglob("*") if p.is_file())
    by_day: dict[str, list] = {}
    for site in sites():
        for p in day_files(site):
            by_day.setdefault(DAY_IN_NAME.search(p.name).group(1), []).append(p)
    gone = 0
    for day in sorted(by_day)[:-MORE_DAYS]:                # never the latest two weeks
        if size <= limit_mb * 1_000_000:
            break
        for p in by_day[day]:
            size -= p.stat().st_size
            p.unlink()
            gone += 1
    return gone


SEARCH_DAYS = 30
SEARCH_TEXT = 250      # characters of each story's reports in the index


def write_search_index(site: str):
    """
    site/data/<site>/search-index.json: the stories of the last 30 briefs, in a few fields each, so
    the website can search earlier days without downloading 30 full files. Read from the daily files.
    """
    files = sorted((DATA / site).glob("20*.json"), reverse=True)[:SEARCH_DAYS]
    out, dates = [], []
    for path in files:
        try:
            day = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        dates.append(day["date"])
        start = (day.get("window") or {}).get("start", day["date"])
        for s in day.get("stories", []):
            if s.get("status") == "unchanged":
                continue
            reps = [strip_links(r["text"]) for r in s.get("reports", []) if r["date"] >= start][:2]
            out.append({"d": day["date"], "id": s["id"], "t": s["title"], "s": s.get("status"),
                        "g": s.get("region") or s.get("group"), "o": s.get("outlets_period", 0),
                        "x": " ".join(reps)[:SEARCH_TEXT]} | ({"l": s["label"]} if s.get("label") else {}))
    write_json(DATA / site / "search-index.json", {"dates": dates, "stories": out})
    return len(out)


def write_index(extra: dict | None = None):
    """List every site and every date that has a file, newest first."""
    index = {"updated": datetime.now(timezone.utc).isoformat(timespec="seconds"), "sites": {},
             "max_range_days": 14,     # how many days the calendar may combine
             "repo": os.environ.get("GITHUB_REPOSITORY")}   # "owner/name" on GitHub, for the Sources page's links
    labels = {"geo": "Geopolitical", "cyber": "Cyber", "markets": "Markets"}
    for site in sites():
        dates = sorted((p.stem for p in (DATA / site).glob("20*.json")), reverse=True)
        if dates:
            cfg = load_site(site)
            # "pages" draws the sidebar, so a page downloads only its own site's brief, not all three
            index["sites"][site] = {"label": labels.get(site, cfg["name"]), "dates": dates, "pages": pages_for(cfg)}
    write_json(DATA / "index.json", index | (extra or {}))


def write_sources(conn):
    """
    site/data/sources.json, the website's Sources page. For every source in the config
    (enabled or not): where it belongs, and how it's doing according to the database:
    the last successful download, failures in a row, and articles in the last 7 days.
    """
    from config import load_sources
    week = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
    state = {r["feed"]: dict(r) for r in conn.execute("SELECT * FROM feed_state")}
    counts = {(r[0], r[1]): (r[2], r[3]) for r in conn.execute(
        "SELECT site, source, COUNT(*), MAX(published) FROM articles WHERE published >= ? GROUP BY site, source", (week,))}
    out = []
    for site in sites():
        for s in load_sources(site, include_disabled=True):
            st = state.get(s.get("feed") or "", {})
            n, newest = counts.get((site, s["name"]), (0, None))
            status = ("disabled" if not s.get("enabled", True) else "no feed" if not s.get("feed") else
                      "failing" if st.get("fails_in_row") else "new" if not st else "quiet" if n == 0 else "ok")
            out.append({"site": site, "name": s["name"], "feed": s.get("feed") or s.get("site"),
                        "where": s.get("region") or s.get("section"), "type": s.get("type"), "lang": s.get("lang"),
                        "kind": s.get("kind"), "tier": tiers.tier(s["name"]) if site != "cyber" else None, "status": status, "articles_7d": n, "newest": newest,
                        "last_ok": st.get("last_ok"), "fails": st.get("fails_in_row") or 0,
                        "error": st.get("last_error"), "note": s.get("note")})
    write_json(DATA / "sources.json", {"generated": datetime.now(timezone.utc).isoformat(timespec="seconds"), "sources": out})
    return out


def write_toolkit():
    path = CONFIG / "geo" / "toolkit.yaml"
    write_json(DATA / "toolkit.json", load_yaml(path) if path.exists() else {"groups": []})


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Write the website's JSON files.")
    ap.add_argument("--site", choices=sites())
    ap.add_argument("--date", help="label the export with this date (default: today, UTC)")
    a = ap.parse_args()
    date = a.date or datetime.now(timezone.utc).date().isoformat()
    conn = store.connect()
    for s in [a.site] if a.site else sites():
        print("Wrote", export_site(s, conn, date))
        write_search_index(s)
        if (n := prune_old(s, date)):
            print(f"Removed {n} files older than {load_site(s).get('keep_days', 365)} days from site/data/{s}/")
    srcs = write_sources(conn)
    conn.close()
    bad = sum(1 for x in srcs if x["status"] == "failing")
    if (n := fit_the_limit()):
        print(f"Removed the oldest days ({n} files): the website's data was over {SITE_MB} MB (GitHub Pages allows 1 GB)")
    write_index({"sources_failing": bad})
    write_toolkit()
    print(f"Wrote site/data/index.json, toolkit.json and sources.json ({len(srcs)} sources, {bad} failing)")
    try:                                   # RSS, CSV and STIX feeds for other tools (OpenCTI)
        import machine_feeds
        print(machine_feeds.run())
    except Exception as ex:                # a feed problem must never stop the website
        print(f"Machine feeds skipped: {ex}")
