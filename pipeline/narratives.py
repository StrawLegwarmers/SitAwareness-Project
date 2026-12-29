"""
narratives.py - group the day's articles into stories, and collect what each outlet REPORTED.

Usage (from the repo folder):
  python pipeline/narratives.py                             # every site
  python pipeline/narratives.py --site geo                  # one site
  python pipeline/narratives.py --site geo --group europe   # only articles from one group (saves quota)
  python pipeline/narratives.py --site geo --dry-run        # build the prompts, don't call the AI
  python pipeline/narratives.py --site geo --show           # print what's being tracked
  python pipeline/narratives.py --site geo --audit          # what the guardrails removed

This is a COLLECTION tool, not an analysis tool. The work is split:
  - CODE groups the headlines first (cluster.py): which articles are about the same event,
    and which tracked story each group continues, judged by how that story started. Where code
    can't tell, the AI is asked one yes-or-no question per group (config/prompts/continues.md).
  - The AI checks each group and writes one-sentence REPORTS: "[12] reported that ..."
    (attributed, nothing added). It sees about 40 groups per call, so nothing gets crowded out.

Everything else is plain code, and the code checks the AI's work:
  1. Reports must cite real articles; the AI writes [12], the code inserts the real link and
     the date the article was published ("On 12 Nov 2026, Reuters reported that ...").
  2. Every report passes guardrails.py (attribution, numbers, names, no analysis words).
     Failures are removed and logged to state/<site>/audit.json.
  3. Story names are checked too: a bad one is replaced by a real headline. Each story has a
     wider-story name (set when it starts) and a title, the day's lead headline, picked by code.
  4. A report that repeats a fact already collected doesn't appear twice: the new outlet is
     added to the earlier report as "also reported by" (corroboration).
  5. Ranking is by how many different outlets (and regions) reported a story: counted, not judged.
  6. The website always shows the original headlines next to the AI's sentences.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import traceback
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from string import Template

import cluster
import content
import countries as gazetteer
import guardrails
import store
import tiers
from config import CONFIG, ROOT, load_ai, load_publishers, load_site, sites
from llm import LLMError, ask_json
from mentioned_dates import dates_in
from normalize import clean_text

STATE = ROOT / "state"
STATE_VERSION = 2     # 2: stories sorted out by what they started with (maintenance.split_drifted runs once)
KEEP_ARTICLES = 40    # listed per story: the newest, plus those it started with. The rest still count (see trim)
KEEP_REPORTS = 40     # per story, newest first (so earlier days' reporting stays visible)
KEEP_ARCHIVED = 100
AUDIT_DAYS = 7

SAME_REPORT = 0.8     # a report this similar to one already in the story is skipped
SAME_FACTS = 0.7      # ...or, from a new outlet, added to it as "also reported by" (see same_facts)
MORE_DAYS = 5         # how long a story remembers articles it no longer lists (longer than the Monday catch-up)
COVERAGE_DAYS = 14    # days of collection statistics kept in the state file
RETRY_MAX = 1500      # articles carried over to the next run when the AI call limit is reached
SUMMARY_CHARS = 200   # of an article's summary, what the AI sees (cut between words)
WINDOW_HOURS = 24     # each run groups the last 24 hours of headlines, so two outlets hours apart still meet
SEEN_HOURS = 48       # how long the database remembers which articles the AI already checked
BACKGROUND = 6000     # word rarity is measured on this many of the site's latest headlines (cluster.py)
ASK_PAIRS = 50        # yes-or-no questions in one AI call
MAX_ASK = 100         # at most this many "does this group continue that story?" questions a run
PAIR_DAYS = 7         # how long the answers are remembered
DUP_PAIRS = 60        # at most this many "same event?" questions in the duplicate check after the calls
DUP_CORE = 0.1        # two stories are worth asking about when their cores are this alike (cluster.alike)...
DUP_TODAY = 0.2       # ...or today's headlines are
DUP_COMMON = 6        # a name shared by more stories than this (Trump, Gaza) doesn't make two stories look alike
DUP_OVERLAP = 0.3     # ...or their core names overlap this much (shared / sqrt(a * b))

PUBLISHERS = load_publishers()


def publisher(outlet: str) -> str:
    """'BBC Africa' -> 'BBC'. Several feeds of one organisation count as ONE outlet (config/publishers.yaml)."""
    return PUBLISHERS.get(outlet, outlet)


def words(text: str) -> set[str]:
    """The meaningful words of a text, roughly stemmed: what two texts are compared on."""
    return {guardrails.stem(w) for w in guardrails.content_words(strip_links(text), set())}


def overlap(a: set[str], b: set[str]) -> float:
    """Share of the smaller set's words that are also in the other (0 = nothing in common, 1 = all)."""
    return len(a & b) / min(len(a), len(b)) if a and b else 0.0


# What a story is about. The AI must pick one for every story (rule 13 of the prompt); each site
# keeps only the topics listed in its site.yaml ("topics"), and code drops new stories with any other.
# Choosing a label is more reliable than remembering a list of things to skip.
TOPICS = [
    "conflict", "security", "diplomacy", "politics", "elections", "justice", "economy", "energy",
    "infrastructure", "migration", "humanitarian", "disaster", "health-emergency", "cyber",
    "technology-policy", "crime", "business-strategic", "markets-strategic",
    "business", "markets", "health", "science", "technology", "sport", "entertainment", "culture",
    "celebrity", "lifestyle", "weather", "other",
]

# The exact JSON shape we want back. The model is forced to follow it (structured output).
SCHEMA = {
    "type": "object",
    "properties": {
        "narratives": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "description": "existing story id, or empty string if new"},
                    "title": {"type": "string"},
                    "country": {"type": "string", "description": "country the story is mainly about, or empty"},
                    "topic": {"type": "string", "enum": TOPICS},
                    "articles": {"type": "array", "items": {"type": "integer"}},
                    "reports": {
                        "type": "array",
                        "maxItems": 3,
                        "items": {
                            "type": "object",
                            "properties": {"text": {"type": "string"},
                                           "articles": {"type": "array", "items": {"type": "integer"}}},
                            "required": ["text", "articles"],
                        },
                    },
                },
                "required": ["id", "title", "country", "topic", "articles", "reports"],
            },
        }
    },
    "required": ["narratives"],
}


# ── State: the stories we track (small JSON, committed to Git) ──────────────

def load_state(site: str) -> dict:
    path = STATE / site / "narratives.json"
    state = json.loads(path.read_text(encoding="utf-8")) if path.exists() else \
        {"site": site, "last_run": {}, "narratives": [], "archived": []}
    for n in state["narratives"]:
        # Early versions stored AI-written summaries that were never checked. Keep the story and its
        # articles, but drop that unverified text: only guardrail-checked reports from now on.
        n.setdefault("reports", [])
        for old in ("summary", "today", "importance", "countries", "history", "new_today"):
            n.pop(old, None)
        # Two names per story: "label", the wider story (set when it starts, stable), and "title",
        # the day's lead headline (finalize). Stories from before both existed: the first title they had.
        n.setdefault("label", (n.get("previous_titles") or [n["title"]])[0])
    return state


def save_state(site: str, state: dict):
    path = STATE / site / "narratives.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    state["updated"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    path.write_text(json.dumps(state, indent=1, ensure_ascii=False, sort_keys=True), encoding="utf-8")


# Every audit entry has a "kind", so the website can count what matters:
#   rejected    a sentence that failed a guardrail (the number shown as "sentences removed")
#   title       a story title replaced by a real headline
#   skipped     a story the AI proposed that code didn't create or extend
#   dropped     a group of 2+ outlets the AI returned no story for (judged off-topic or not news)
#   merged      a duplicate story merged into another
#   correction  your manual fix from corrections.yaml
#   commentary  a report removed because it rested only on opinion or analysis
#   info        anything else worth seeing in --audit
def note(audit: list[dict], kind: str, today: str, group: str, story: str, text: str, reason: str):
    audit.append({"date": today, "kind": kind, "group": group, "story": story, "text": text, "reason": reason})


def save_audit(site: str, entries: list[dict], today: str):
    """
    Everything the guardrails removed, kept for AUDIT_DAYS days. Read it with --audit. Entries are
    ADDED to the day's earlier ones: with eight runs a day, replacing them lost 71% of the log.
    """
    path = STATE / site / "audit.json"
    old = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    cutoff = (datetime.fromisoformat(today) - timedelta(days=AUDIT_DAYS)).date().isoformat()
    keep = [e for e in old if e["date"] >= cutoff] + entries
    path.write_text(json.dumps(keep, indent=1, ensure_ascii=False), encoding="utf-8")


# ── Step 1: pick articles ───────────────────────────────────────────────────

def group_of(a: dict, site_cfg: dict) -> str:
    """The group (site.yaml) an article's source belongs to: by section if groups have sections, else by region."""
    for g in site_cfg["groups"]:
        if g.get("sections") and a.get("section") in g["sections"]:
            return g["id"]
    ids = [g["id"] for g in site_cfg["groups"]]
    return a.get("region") if a.get("region") in ids else ids[-1]


def from_groups(site_cfg: dict, only_group: str | None = None) -> tuple[str, list[str]]:
    """SQL condition (and its values) for the articles whose sources belong to this site's groups."""
    groups = [g for g in site_cfg["groups"] if not only_group or g["id"] == only_group]
    sections = [x for g in groups for x in g.get("sections") or []]
    regions = [g["id"] for g in groups if not g.get("sections")]
    where = " OR ".join(([f"section IN ({','.join('?' * len(sections))})"] if sections else []) +
                        ([f"region IN ({','.join('?' * len(regions))})"] if regions else []))
    return f"({where}) AND COALESCE(kind, 'news') = 'news'", [*sections, *regions]


def background(conn, site: str, site_cfg: dict, articles: list[dict]) -> cluster.Index:
    """
    Word rarity for this run: measured on the site's latest BACKGROUND headlines, with this run's.
    The grouping thresholds were tuned on a day of about 6,000 headlines. Cyber collects about 230 a day:
    measured on those alone, the rarest word scores 5 points instead of 9, no pair of headlines reaches the
    16 it needs, and an attack that seven outlets reported was no story (December 2026).
    """
    where, values = from_groups(site_cfg)
    rows = [dict(r) for r in conn.execute(
        f"SELECT id, title, summary, lang FROM articles WHERE site = ? AND {where} ORDER BY published DESC LIMIT ?",
        (site, *values, BACKGROUND))]
    have = {r["id"] for r in rows}
    return cluster.index_for(rows + [a for a in articles if a["id"] not in have], site)


def select_articles(conn, site: str, site_cfg: dict, since: str, ai: dict, only_group: str | None = None,
                    retry: list[str] | None = None) -> list[dict]:
    """
    New NEWS articles from every group's sources since the last run, at most N per source,
    plus any left over from the last run (when it hit the AI call limit).

    Fair trimming: if there are more than max_per_run, we keep every source's newest article
    first, then every source's 2nd newest, and so on (ORDER BY rn). So the cap trims each source
    a little, instead of cutting off everything published before a certain hour.
    """
    # Only NEWS goes to the AI. Opinion and analysis (content.py) are never restated as fact.
    where, values = from_groups(site_cfg, only_group)
    rows = conn.execute(
        f"""SELECT * FROM (
                SELECT *, ROW_NUMBER() OVER (PARTITION BY source ORDER BY published DESC) AS rn
                FROM articles WHERE site = ? AND first_seen > ? AND {where}
            ) WHERE rn <= ? ORDER BY rn, published DESC LIMIT ?""",
        (site, since, *values, ai.get("max_per_source", 60), ai.get("max_per_run", 12000)),
    ).fetchall()
    out = {r["id"]: dict(r) for r in rows}
    for k in range(0, len(retry or []), 500):
        chunk = retry[k:k + 500]
        for r in conn.execute(f"SELECT * FROM articles WHERE id IN ({','.join('?' * len(chunk))})", chunk):
            out.setdefault(r["id"], dict(r))
    arts = sorted(out.values(), key=lambda a: a["published"], reverse=True)
    for a in arts:
        a["publisher"] = publisher(a["outlet"])
        a["group"] = group_of(a, site_cfg)
    return arts


# ── Step 2: group the headlines (code) and pack them into AI calls ─────────────

def pick_shown(items: list[dict], k: int) -> tuple[list[dict], list[dict]]:
    """
    Which of a group's articles the AI sees: one per outlet first (the higher source tiers, tiers.py,
    then English), then more. The rest are added to the story by code if they match closely.
    """
    order = sorted(items, key=lambda a: (tiers.of_article(a), (a.get("lang") or "en") != "en", a.get("published") or ""))
    first, seen = [], set()
    for a in order:
        if a["publisher"] not in seen:
            seen.add(a["publisher"])
            first.append(a)
    rest = [a for a in order if a not in first]
    shown = (first + rest)[:k]
    return shown, [a for a in items if a not in shown]


def is_promo(title: str, words: list[str], source: str = "") -> bool:
    """
    Product news and marketing from a vendor's blog ("Introducing...", "...acquires...", or a headline
    that starts with the vendor's own name, "CrowdStrike Extends..."): never a story on its own.
    """
    t = " " + re.sub(r"[^a-z0-9]+", " ", (title or "").lower()) + " "
    vendor = re.sub(r"[^a-z0-9]+", " ", source.lower()).split()[:1]
    return any(f" {w.lower()} " in t for w in words) or bool(vendor and t.startswith(f" {vendor[0]} "))


def make_batches(articles: list[dict], stories: list[dict], site: str, ai: dict,
                 solo: set[str] | frozenset = frozenset(), promo: list[str] | None = None,
                 seen: set[str] | frozenset = frozenset(), idx: cluster.Index | None = None, ask=None) -> tuple[list[dict], dict]:
    """
    Cluster the articles (cluster.py), find which tracked story each group continues, and pack the
    groups into AI calls. Returns (batches, coverage numbers).

    A group goes to the AI if two or more outlets reported it, if it continues a tracked story,
    or if it holds research from a source listed in site.yaml's single_source_stories (a major
    lab's report is news on its own). Biggest first. Groups that don't fit wait for the next run.

    Several runs a day group the same 24 hours: a group whose articles the AI has all checked
    already (`seen`) isn't sent again. One new article in it is enough to send it again, so a
    first outlet's headline at 09:00 and a second outlet's at 14:00 become a two-outlet story.

    ask: called with the groups that may or may not continue a story (confirm_continuations). It
    returns {position in that list: True or False}. Without an answer, code alone decides (FIT_MIN).
    """
    idx = idx or cluster.index_for(articles, site)
    groups = cluster.cluster(articles, site, idx)
    tracked = cluster.Stories(stories, idx, site)
    candidates, checked = [], 0
    for items in groups:
        if seen and all(a["id"] in seen for a in items):
            checked += 1                                   # nothing new since the AI saw it
            continue
        hint, how_well = tracked.match(items)
        candidates.append({"items": items, "outlets": len({a["publisher"] for a in items}), "hint": hint, "fit": how_well})
    unsure = [c for c in candidates if c["hint"] and c["fit"] < cluster.FIT_SURE]
    answers = (ask(unsure) if ask and unsure else None) or {}
    for k, c in enumerate(unsure):
        if not answers.get(k, c["fit"] >= cluster.FIT_MIN):
            c["hint"] = None                               # another story: it stands on its own, or waits for a second outlet
    for c in candidates:
        research = next((a for a in c["items"] if a.get("source") in solo and not is_promo(a["title"], promo or [], a["source"])),
                        None) if c["outlets"] < 2 and not c["hint"] else None
        c["research"] = research["outlet"] if research else None
    candidates = [c for c in candidates if c["outlets"] >= 2 or c["hint"] or c["research"]]
    candidates.sort(key=lambda c: (-c["outlets"], -len(c["items"])))
    per_group, per_call = ai.get("group_articles", 10), ai.get("batch_articles", 300)
    max_groups, max_calls = ai.get("batch_groups", 40), ai.get("max_calls", 8)
    batches, current, size = [], [], 0
    for c in candidates:
        c["shown"], c["extra"] = pick_shown(c["items"], per_group)
        if current and (size + len(c["shown"]) > per_call or len(current) >= max_groups):
            batches.append(current)
            current, size = [], 0
        current.append(c)
        size += len(c["shown"])
    if current:
        batches.append(current)
    sent, waiting = batches[:max_calls], batches[max_calls:]
    out = []
    for groups_in_call in sent:
        wanted = {id(c["hint"]): c["hint"] for c in groups_in_call if c["hint"]}
        out.append({"groups": groups_in_call, "stories": list(wanted.values()), "idx": idx, "tracked": tracked})
    coverage = {
        "articles": len(articles), "groups": len(groups),
        "reported_by_2": sum(1 for g in groups if len({a["publisher"] for a in g}) >= 2),
        "candidates": len(candidates), "continuing": sum(1 for c in candidates if c["hint"]), "asked": len(answers),
        "sent": sum(len(b) for b in sent), "calls": len(sent),
        "waiting": sum(len(b) for b in waiting), "already_checked": checked,
    }
    retry = [a["id"] for b in waiting for c in b for a in c["items"]][:RETRY_MAX]
    return out, coverage | {"retry": retry}


def strip_links(text: str) -> str:
    """'[Reuters](https://...) reported' -> 'Reuters reported'."""
    return re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text or "")


def build_prompt(site_cfg: dict, batch: dict, today: str):
    """
    The prompt for one AI call: the tracked stories its groups may continue (A), and the groups (B).
    Fills batch["refs"] ({number: article}) and each group's "nums" for apply_result.
    """
    template = (CONFIG / "prompts" / "narratives.md").read_text(encoding="utf-8")
    system_part, prompt_part = template.split("# PROMPT", 1)
    system_part = system_part.replace("# SYSTEM", "", 1).strip()

    names = {g["id"]: g["name"] for g in site_cfg["groups"]}
    existing_txt = "\n\n".join(
        f"id: {n['id']}\nsection: {names.get(n['group'], n['group'])}\ntitle: {n.get('label') or n['title']}\n"
        + (f"latest headline: {n['title']}\n" if n.get("label") and n["title"] != n["label"] else "")
        + f"last reported: {n['last_updated']}\n"
        + "".join(f"already reported (context only, don't copy this format): {strip_links(r['text'])}\n"
                  for r in n["reports"][:3])
        for n in batch["stories"]
    ) or "(none of the tracked stories matches these groups)"

    lines, refs, k = [], {}, 0
    for gi, c in enumerate(batch["groups"], start=1):
        lines.append(f"\n### Group {gi}" + (f" · continues: {c['hint']['id']}" if c["hint"] else "")
                     + (f" · research by {c['research']}: can be a story on its own" if c.get("research") else ""))
        c["nums"] = []
        for a in c["shown"]:
            k += 1
            refs[k] = a
            c["nums"].append(k)
            kind = a.get("type") or a.get("section") or ""
            summ = clean_text(a.get("summary"), limit=SUMMARY_CHARS)
            lines.append(f"[{k}] {a['outlet']} ({kind}, {a.get('lang') or 'en'}) | {a['title']}" + (f" | {summ}" if summ else ""))
    batch["refs"] = refs

    values = {
        "site_name": site_cfg["name"], "date": today,
        "focus": site_cfg.get("focus", ""), "ignore": site_cfg.get("ignore", ""), "topics": ", ".join(TOPICS),
        "existing": existing_txt, "articles": "\n".join(lines).strip(), "article_count": len(refs),
        "group_count": len(batch["groups"]),
    }
    return Template(system_part).safe_substitute(values), Template(prompt_part).safe_substitute(values).strip()


# ── Step 4: check and keep the books ────────────────────────────────────────

def cite(text: str, refs: dict[int, dict]) -> str:
    """
    Turn the AI's '[3]' into a real link: '[Outlet](https://...)'. The AI never writes
    a URL, so it can't invent one. One link per outlet; trailing citations go in brackets.
    """
    def repl(m):
        links = {}
        numbers = [int(n) for n in re.findall(r"\d+", m.group(0))]
        for n in sorted(numbers, key=lambda n: tiers.of_article(refs[n]) if n in refs else 9):
            a = refs.get(n)
            name = publisher(a["outlet"]) if a else None
            if a and name not in links:                     # one link per publisher
                links[name] = f"[{name}]({a['url']})"
        if not links:
            return ""
        joined = ", ".join(links.values())
        trailing = re.match(r"\s*([.;:,]|$)", m.string[m.end():])
        part_of_sentence = re.search(r"\b(by|to|from|per|via|in|of|with|and)\s*$", m.string[:m.start()], re.I)
        return f"({joined})" if trailing and m.start() > 0 and not part_of_sentence else joined

    pattern = re.compile(r"\[\d+(?:\s*,\s*\d+)*\](?:\s*\[\d+(?:\s*,\s*\d+)*\])*")
    out = pattern.sub(repl, text or "")
    return re.sub(r"\s{2,}", " ", re.sub(r"\s+([.,;:])(?=\s|$)", r"\1", out)).strip()     # not before a word: "in .NET"


def slugify(title: str, taken: set[str]) -> str:
    base = "-".join(re.sub(r"[^a-z0-9]+", " ", guardrails.plain(title)).split()[:6])[:50] or "story"
    slug, k = base, 2
    while slug in taken:
        slug, k = f"{base}-{k}", k + 1
    return slug


def checked_title(title: str, arts: list[dict]) -> tuple[str, str]:
    """
    A new story's title must be a neutral label built from the articles' own names.
    If it fails, use a real headline instead (from the highest source tier there is).
    Returns (title, reason it was replaced or "").
    """
    title = " ".join((title or "").split()[:10]).strip(" .")
    probe = f"[1] reported {title}"              # reuse the sentence checks on the title
    ok, why = guardrails.check(probe, arts)
    if title and ok:
        return title, ""
    best = sorted(arts, key=tiers.of_article)[0]
    return best["title"][:100], why or "empty title"


def repair_citation(text: str, candidates: list[int], refs: dict[int, dict]) -> tuple[str, list[int]]:
    """
    In practice the AI often wrote "Outlet X reported ..."
    instead of "[12] reported ...". If the sentence NAMES an outlet, and that outlet really is
    the source of one of the articles the AI pointed to, put the [number] in for it.
    If the named outlet isn't one of those articles' outlets, nothing is repaired and the
    sentence is still rejected as uncited. The guardrails then check it as usual.
    """
    for k in candidates:
        outlet = refs[k]["outlet"]
        short = re.sub(r"\s*\([^)]*\)$", "", outlet)               # "Dawn (Pakistan)" -> "Dawn"
        pub = publisher(outlet)                                      # "The Guardian World" -> "The Guardian"
        for name in dict.fromkeys([outlet, short, pub, re.sub(r"^The\s+", "", outlet),
                                   re.sub(r"^The\s+", "", short), re.sub(r"^The\s+", "", pub)]):
            flags = 0 if len(name) < 4 else re.I                    # "RT" must match exactly, in capitals
            m = re.search(rf"(?<!\w)(?:[Tt]he\s+)?{re.escape(name)}(?!\w)", text, flags)
            if m and len(name) >= 2:
                same = [j for j in candidates if publisher(refs[j]["outlet"]) == pub]   # all its articles here
                return text[:m.start()] + "".join(f"[{j}]" for j in same) + text[m.end():], same
    return text, []


def apply_corrections(state: dict, site: str, today: str, audit: list[dict]) -> list[str]:
    """
    Your manual fixes, from config/<site>/corrections.yaml, applied on every run.
    "remove_country"   takes everything about one country OUT of a story it was wrongly mixed into:
                       articles and reports that mention that country and none of the countries in the story's title.
    "remove_headline"  takes one headline (and any report resting only on it) out of a story. If the
                       story's title was that headline, the title goes back to the one before.
    "merge"            merges stories into the first one named.
    "hide"             takes a story off the site (it is archived, marked hidden).
    A story is named by its id, its title or its wider-story name.
    """
    path = CONFIG / site / "corrections.yaml"
    if not path.exists():
        return []
    from config import load_yaml
    rules = load_yaml(path) or {}
    g = gazetteer.load(site)
    done = []

    def find(want):
        want = str(want or "").strip().lower()
        return next((n for n in state["narratives"]
                     if want and want in (n["id"].lower(), n["title"].lower(), (n.get("label") or "").lower())), None)

    for rule in rules.get("remove_headline") or []:
        n, text = find(rule.get("story")), str(rule.get("headline") or "").strip().lower()
        if not n or not text:
            continue
        gone = {a["id"] for a in n["articles"] if text in a["title"].lower()}
        reps = [r for r in n["reports"] if not (r.get("articles") and set(r["articles"]) <= gone)]
        retitle = text in n["title"].lower()
        if not gone and not retitle:
            continue
        removed = len(gone)
        n["articles"] = [a for a in n["articles"] if a["id"] not in gone]
        n["article_count"] = max(len(n["articles"]), n.get("article_count", 0) - removed)
        dropped_reports, n["reports"] = len(n["reports"]) - len(reps), reps
        if retitle:
            earlier = [t for t in n.get("previous_titles") or [] if text not in t.lower()]
            n["title"] = earlier[-1] if earlier else n.get("label") or n["title"]
            n["previous_titles"] = earlier[:-1]
            n.pop("title_from", None)
        note(audit, "correction", today, n["group"], n["title"], rule.get("headline", ""),
             f"manual correction: headline removed ({removed} article(s), {dropped_reports} report(s))"
             + (", title restored" if retitle else ""))
        done.append(f"{n['title']}: removed '{rule.get('headline')}'")

    for rule in rules.get("merge") or []:
        names = rule.get("stories") or []
        keep = find(names[0]) if names else None
        for other in (find(x) for x in names[1:]):
            if keep and other and other is not keep:
                absorb(keep, other)
                state["narratives"].remove(other)
                note(audit, "correction", today, keep["group"], keep["title"], other["title"], "manual correction: merged")
                done.append(f"{other['title']} -> {keep['title']}")

    for rule in rules.get("hide") or []:
        n = find(rule.get("story") if isinstance(rule, dict) else rule)
        if n:
            state["narratives"].remove(n)
            state["archived"].insert(0, {k: n.get(k) for k in ("id", "group", "title", "first_seen", "last_updated", "article_count")}
                                     | {"hidden": True})
            note(audit, "correction", today, n["group"], n["title"], "", "manual correction: story hidden")
            done.append(f"{n['title']}: hidden")

    if not g:
        return done
    for rule in rules.get("remove_country") or []:
        want, country = str(rule.get("story", "")).strip().lower(), str(rule.get("country", "")).strip().lower()
        n = find(want)
        if not n or country not in g.countries:
            continue
        home = {c for c, w in g.find(f"{n.get('label') or ''} {n['title']}").items() if w >= 1} - {country}
        def about_it(text):
            found = {c for c, w in g.find(text).items() if w >= 1}
            return country in found and not found & home
        arts = [a for a in n["articles"] if not about_it(a["title"])]
        reps = [r for r in n["reports"] if not about_it(strip_links(r["text"]))]
        gone = len(n["articles"]) - len(arts) + len(n["reports"]) - len(reps)
        if gone:
            n["article_count"] = max(len(arts), n["article_count"] - (len(n["articles"]) - len(arts)))
            n["articles"], n["reports"] = arts, reps
            name = g.countries[country]["name"]
            note(audit, "correction", today, n["group"], n["title"], "", f"manual correction: removed {gone} items about {name}")
            done.append(f"{n['title']}: removed {gone} items about {name}")
    return done


def article_record(a: dict, today: str) -> dict:
    rec = {k: a.get(k) for k in ("id", "title", "outlet", "url", "published", "type", "lang", "section", "region")}
    rec["added"] = today
    rec["publisher"] = publisher(a["outlet"])
    found = dates_in(f"{a.get('title', '')} {(a.get('summary') or '')[:300]}", a.get("published") or "")
    if found:
        rec["dates"] = found                      # dates the article itself mentions (mentioned_dates.py)
    return rec


ATTRIBUTION = {"reported", "report", "said", "say", "says", "according", "stated", "cited", "citing", "quoted",
               "told", "announced", "claimed", "outlet", "state-run", "state", "wrote", "added", "that"}


def same_facts(new_text: str, old: dict, refs_outlets: set[str]) -> bool:
    """
    Does a new report only repeat an earlier one? Then it's corroboration, not news.
    The new sentence must add (almost) nothing: at least SAME_FACTS of its words are in the old one
    (outlet names and reporting verbs aside), and every number and name in it is already there.
    """
    new_plain, old_plain = guardrails.CITE.sub(" ", new_text), strip_links(old["text"])
    outlet_words = {w for o in refs_outlets | set(old.get("outlets", [])) for w in words(o)}
    a = {w for w in words(new_plain) if w not in ATTRIBUTION} - outlet_words
    b = {w for w in words(old_plain) if w not in ATTRIBUTION} - outlet_words
    if not a or len(a & b) / len(a) < SAME_FACTS:
        return False
    if not guardrails.numbers_in(new_plain) <= guardrails.numbers_in(old_plain):
        return False
    outlet_names = {w for o in refs_outlets | set(old.get("outlets", [])) for w in o.split()}
    return not (guardrails.names_in(new_plain) - guardrails.names_in(old_plain) - outlet_names)


def lead_with(old: dict, text: str, cited: list[int], refs: dict[int, dict], outlets: list[str], n: dict) -> bool:
    """
    Today's report `old` came from a lower source tier than the outlets now reporting the same facts: quote
    those instead and list the first ones under "also reported by". Only when nothing is lost: every number
    and name of the old sentence must be in the new one. True if they changed places.
    """
    new = {"text": cite(text, refs), "outlets": outlets}
    if tiers.report_tier(new) >= tiers.report_tier(old):
        return False
    was, now = strip_links(tiers.plain(old["text"])), guardrails.CITE.sub(" ", text)
    if guardrails.numbers_in(was) - guardrails.numbers_in(now) or guardrails.names_in(was) - guardrails.names_in(now):
        return False
    links = dict(tiers.LINK.findall(old["text"]))
    when = {a["id"]: a for a in n["articles"]} | {a["id"]: a for a in refs.values()}
    first = [{"outlet": o, "url": links[o], "published": min((when[i]["published"] for i in old["articles"] if i in when
              and publisher(when[i]["outlet"]) == o), default=old.get("published")), "date": old["date"]}
             for o in old.get("outlets", []) if o in links]
    also = [x for x in first + old.get("also", []) if x["outlet"] not in outlets]
    old.update(text=new["text"], outlets=outlets, articles=sorted({refs[k]["id"] for k in cited}),
               published=min(refs[k]["published"] for k in cited), also=also)
    return True


def subject_hint(site: str, name: str, arts: list[dict]) -> str | None:
    """
    The AI's "country" for a story, accepted only if it is a country we know AND the story's
    own headlines name it. Otherwise ignored (and nothing else depends on it).
    """
    g = gazetteer.load(site)
    if not g or not (name or "").strip():
        return None
    cid = g.lookup(name.strip()) or next((c for c, w in g.find(name).items() if w >= 1), None)
    if not cid:
        return None
    scores = g.score([f"{a['title']} {(a.get('summary') or '')[:300]}" for a in arts])
    return cid if scores.get(cid) else None


def home_group(site: str, site_cfg: dict, title: str, arts: list[dict], hint: str | None) -> str:
    """
    Which group a NEW story is filed under. Geo: the region it is about (countries.py), so a story
    found in several regions' feeds at once is filed once. Otherwise the group most of its articles came from.
    """
    groups = {g["id"] for g in site_cfg["groups"]}
    g = gazetteer.load(site)
    if g:
        p = g.place(g.score([a["title"] for a in arts], title), "global", title, hint,
                    Counter(a.get("region") for a in arts if a.get("region")))
        if p["region"] in groups:
            return p["region"]
    most = Counter(a.get("group") for a in arts).most_common(1)
    return most[0][0] if most and most[0][0] in groups else site_cfg["groups"][-1]["id"]


def apply_result(state: dict, site_cfg: dict, batch: dict, result: dict, today: str,
                 run_touched: set[str], audit: list[dict]) -> Counter:
    site = state.get("site", "")
    refs = batch["refs"]
    index = {n["id"]: n for n in state["narratives"]}
    taken = set(index) | {n["id"] for n in state["archived"]}
    touched = set()
    counts = Counter()
    placed: dict[int, dict] = {}                     # article number -> story it went into
    started: list[dict] = []                         # stories this answer started

    story_group = ""

    def reject(story, text, reason):
        note(audit, "rejected", today, story_group, story, text, reason)
        counts["rejected"] += 1
        counts["why: " + reason.split(":")[0]] += 1

    def skip(story, reason):
        note(audit, "skipped", today, story_group, story, "", reason)
        counts["skipped"] += 1

    # Which tracked story code suggested for each article number ("continues: <id>" in the prompt)
    suggested = {k: c["hint"]["id"] for c in batch["groups"] if c.get("hint") for k in c.get("nums", [])}
    group_no = {k: gi for gi, c in enumerate(batch["groups"]) for k in c.get("nums", [])}
    idx = batch["idx"]
    tracked = batch.get("tracked") or cluster.Stories(state["narratives"], idx, site)
    considered: set[int] = set()                     # every article number the AI put in any story
    keep_topics = set(site_cfg.get("topics") or [])

    for item in result.get("narratives", []):
        if not isinstance(item, dict):
            continue
        nums = [k for k in dict.fromkeys(item.get("articles") or []) if isinstance(k, int) and k in refs]
        considered.update(nums)
        n = index.get(item.get("id") or "")
        hint = subject_hint(site, item.get("country", ""), [refs[k] for k in nums])
        story_group = n["group"] if n else home_group(site, site_cfg, item.get("title", ""), [refs[k] for k in nums], hint)
        not_here: set[int] = set()                   # articles code took out of this continuation

        # The AI says "this continues story X". Each code group in its answer is checked on its own:
        # a group suggested for X (make_batches) is fine; any other group must fit what X is about
        # (cluster.Stories). Checking the answer as a whole let one unrelated headline ride along
        # with a correct group ("FSB foils terror plot in Stavropol" filed under the RAF Fairford plot).
        if n is not None and nums:
            by_group: dict[int, list[int]] = {}
            for k in nums:
                by_group.setdefault(group_no.get(k, -1), []).append(k)
            for gi, ks in by_group.items():
                if any(suggested.get(k) == n["id"] for k in ks) or tracked.fit([refs[k] for k in ks], n["id"]) >= cluster.FIT_MIN:
                    continue
                not_here.update(ks)
            if not_here and len(not_here) < len(nums):
                for k in sorted(not_here):
                    skip(n["title"], f"not added to this story (headline doesn't match it): {refs[k]['title'][:80]}")
                nums = [k for k in nums if k not in not_here]
            elif not_here:
                skip(n["title"], f"continuation not supported by the headlines: {refs[nums[0]]['title'][:80]}")
                not_here = set()
                n = None
                item = dict(item, id="", title="")   # its title was the old story's: a new one comes from its headlines
                story_group = home_group(site, site_cfg, "", [refs[k] for k in nums], hint)

        # Rule 4, enforced in code: a new story needs two articles, unless its one article is
        # research from a source in single_source_stories (site.yaml).
        solo = (len(nums) == 1 and refs[nums[0]].get("source") in set(site_cfg.get("single_source_stories") or [])
                and not is_promo(refs[nums[0]]["title"], site_cfg.get("single_source_skip") or [], refs[nums[0]].get("source") or ""))
        if n is None and len(nums) < 2 and not solo:
            if nums:
                skip(item.get("title", ""), "new story with fewer than 2 articles")
            continue

        if n is None and content.offtopic_story(item.get("title", ""), [refs[k]["title"] for k in nums], site):
            skip(item.get("title", ""), "off-topic for this site (entertainment, sport...): not created")
            continue

        # The AI's topic (rule 13), checked against the site's list. A missing topic doesn't drop
        # a story: the other filters still apply, and losing real news is worse than one stray story.
        topic = str(item.get("topic") or "").strip().lower()
        if n is None and keep_topics and topic and topic not in keep_topics:
            skip(item.get("title", ""), f"off-topic for this site (topic: {topic}): not created")
            continue

        if n is None:   # the AI says "new story": first check it isn't one we already track
            same, how_well = tracked.match([refs[k] for k in nums])
            if same is not None and how_well >= cluster.FIT_MERGE and same["id"] in index:
                n = same
                counts["merged"] += 1
                note(audit, "merged", today, n["group"], n["title"], item.get("title", ""),
                     "duplicate story merged into an existing one")

        if n is None:                                          # brand-new story
            title, why = checked_title(item.get("title", ""), [refs[k] for k in nums])
            if why:
                note(audit, "title", today, story_group, title, item.get("title", ""), f"title replaced by a headline: {why}")
            # "label" names the wider story and stays; "title" becomes each day's lead headline (finalize)
            n = {"id": slugify(title, taken), "group": story_group, "title": title, "label": title,
                 "first_seen": today, "articles": [], "article_count": 0, "reports": []}
            if topic in TOPICS:
                n["topic"] = topic
            taken.add(n["id"])
            state["narratives"].append(n)
            index[n["id"]] = n
            started.append(n)
            counts["new"] += 1
        if hint and not n.get("subject"):
            n["subject"] = hint                                # checked: named in its own headlines

        new_reports, corroborated = [], False
        if not item.get("reports") and n["first_seen"] == today and not n["reports"]:
            note(audit, "info", today, n["group"], n["title"], "", "new story returned without any report (headlines still shown)")
        for r in item.get("reports") or []:
            if not isinstance(r, dict):
                continue
            text = tiers.undescribed((r.get("text") or "").strip())      # code labels the outlets, never the AI
            cited = [int(k) for k in re.findall(r"\d+", " ".join(guardrails.CITE.findall(text)))]
            if not cited:   # named the outlet instead of writing [n]? (see repair_citation)
                pointed = [k for k in r.get("articles") or [] if isinstance(k, int) and k in refs] or nums
                text, cited = repair_citation(text, pointed, refs)
                counts["repaired"] += bool(cited)
            if any(k not in refs for k in cited):
                reject(n["title"], text, "cites an article number that doesn't exist")
                continue
            if any(k in not_here for k in cited):
                reject(n["title"], text, "cites an article that doesn't belong to this story")
                continue
            ok, why = guardrails.check(text, [refs[k] for k in cited])
            if not ok:
                reject(n["title"], text, why)
                continue
            ids = sorted({refs[k]["id"] for k in cited})
            outlets = list(dict.fromkeys(publisher(refs[k]["outlet"]) for k in cited))
            mine = words(cite(text, refs))
            nums += [k for k in cited if k not in nums]        # a cited article belongs to the story
            # Same articles already cited today, or near-identical wording from the same outlets: nothing new.
            def known_outlets(old):
                return set(old.get("outlets", [])) | {x["outlet"] for x in old.get("also", [])}
            if any(((old["date"] == today and old["articles"] == ids) or overlap(mine, words(old["text"])) >= SAME_REPORT)
                   and set(outlets) <= known_outlets(old) for old in n["reports"] + new_reports):
                counts["duplicate reports"] += 1
                continue
            # The same facts from another outlet: corroboration ("also reported by"), not a new report.
            same = next((old for old in new_reports + n["reports"] if same_facts(text, old, set(outlets))), None)
            if same and same["date"] == today and lead_with(same, text, cited, refs, outlets, n):
                counts["corroborated"] += 1            # a higher tier reported it too: it is quoted, the first one is "also"
                corroborated = True
                continue
            if same:
                have = set(same.get("outlets", [])) | {x["outlet"] for x in same.get("also", [])}
                added_outlet = False
                for k in cited:
                    pub = publisher(refs[k]["outlet"])
                    if pub not in have:
                        have.add(pub)
                        same.setdefault("also", []).append({"outlet": pub, "url": refs[k]["url"],
                                                            "published": refs[k]["published"], "date": today})
                        added_outlet = corroborated = True
                counts["corroborated" if added_outlet else "duplicate reports"] += 1
                continue
            new_reports.append({"date": today, "group": n["group"], "text": cite(text, refs), "articles": ids,
                                "outlets": outlets, "published": min(refs[k]["published"] for k in cited)})
            counts["kept"] += 1

        for k in nums:
            placed[k] = n
        known = listed(n)
        added = [article_record(refs[k], today) for k in nums if refs[k]["id"] not in known]
        if not added and not new_reports and not corroborated:
            continue                     # nothing new for an existing story: leave it as it was
        add_to_story(n, added, new_reports, today)
        if new_reports:
            n["last_reported"] = today
        touched.add(n["id"])
        run_touched.add(n["id"])

    # Articles of a group the AI didn't see (only 10 per group are shown): added by code to the
    # story that got most of the group, if each one passes the grouping test with an article the
    # AI placed there. Never used for reports, only listed as coverage.
    for c in batch["groups"]:
        homes = Counter(id(placed[k]) for k in c.get("nums", []) if k in placed)
        if not homes or not c.get("extra"):
            continue
        top, hits = homes.most_common(1)[0]
        if hits * 2 < len(c["nums"]):
            continue
        n = next(placed[k] for k in c["nums"] if k in placed and id(placed[k]) == top)
        mates = [refs[k] for k in c["nums"] if placed.get(k) is n]
        known = listed(n)
        extra = [article_record(a, today) for a in c["extra"]
                 if a["id"] not in known and any(cluster.close(idx, a, m) for m in mates)]
        if extra:
            add_to_story(n, extra, [], today)
            counts["attached by code"] += len(extra)
            touched.add(n["id"])
            run_touched.add(n["id"])
    # Groups of 2+ outlets the AI said nothing about: logged, so "why isn't X on the site?" has an
    # answer in the audit (usually: the AI judged it off-topic for this site).
    for c in batch["groups"]:
        if c.get("outlets", 0) >= 2 and c.get("nums") and not considered & set(c["nums"]):
            note(audit, "dropped", today, c["items"][0].get("group", ""), "", refs[c["nums"][0]]["title"],
                 f"the AI returned no story for this group of {c['outlets']} outlets (judged off-topic or not news)")
            counts["dropped"] += 1
    for n in started:
        tracked.add(n)                                 # the next answer may hold more of the same event
    counts["in stories"] += len(placed)
    counts["updated"] = sum(1 for i in touched if index[i]["first_seen"] != today)
    counts["ids"] = touched
    return counts


def listed(n: dict) -> set[str]:
    """Ids of every article a story has, those no longer listed included (see trim)."""
    return {a["id"] for a in n["articles"]} | {i for day in (n.get("more") or {}).values() for i in day["ids"]}


def trim(n: dict, today: str):
    """
    Keep a story's list at KEEP_ARTICLES: the articles it started with (what later ones are compared
    with, cluster.core) and the newest. The others leave the list but still count: "more" keeps their
    ids, outlets and regions per day for as long as a brief can look back. Without it, a story that 90
    outlets reported showed "40 sources", and its older articles came back as new on the next run.
    """
    arts = sorted(n["articles"], key=lambda a: a["published"], reverse=True)
    if len(arts) > KEEP_ARTICLES:
        first = {id(a) for a in cluster.founding(n)}
        room = KEEP_ARTICLES - len(first)
        rest = [a for a in arts if id(a) not in first]
        keep = {id(a) for a in rest[:room]} | first
        for a in rest[room:]:
            day = n.setdefault("more", {}).setdefault(a.get("added") or today, {"ids": [], "outlets": [], "regions": []})
            day["ids"].append(a["id"])
            for key, value in (("outlets", a.get("publisher") or publisher(a["outlet"])), ("regions", a.get("region"))):
                if value and value not in day[key]:
                    day[key].append(value)
        arts = [a for a in arts if id(a) in keep]
    n["articles"] = arts
    oldest = (datetime.fromisoformat(today) - timedelta(days=MORE_DAYS)).date().isoformat()
    n["more"] = {d: v for d, v in (n.get("more") or {}).items() if d >= oldest}
    if not n["more"]:
        n.pop("more")


def add_to_story(n: dict, added: list[dict], new_reports: list[dict], today: str):
    n["articles"] = added + n["articles"]
    n["article_count"] = n.get("article_count", 0) + len(added)
    trim(n, today)
    n["reports"] = (new_reports + n["reports"])[:KEEP_REPORTS]
    n["last_updated"] = today


def merge_duplicates(state: dict, site: str, today: str, audit: list[dict], idx) -> list[str]:
    """
    After all calls: two tracked stories that are plainly the same one (the AI started a second one in
    another call) are merged into the older. Only when their cores are nearly the same words
    (cluster.FIT_MERGE), and never across countries; lesser likenesses are put to the AI below. Of 60
    merges that code used to make by itself on a looser test, 14 were wrong and 14 more arguable (a drone
    in Florida filed under Lula's complaint about Trump); of 60 that the AI confirmed, 4 and 5.
    """
    recent = (datetime.fromisoformat(today) - timedelta(days=2)).date().isoformat()
    live = {n["id"]: n for n in state["narratives"] if n["last_updated"] >= recent}
    tracked = cluster.Stories(list(live.values()), idx, site)
    done, home = [], {}
    for _, a, b in cluster.alike({i: v for i, (_, v, _) in tracked.items.items()}, cluster.FIT_MERGE):
        a, b = root(home, a), root(home, b)
        if a == b or tracked.clash(a, b) or today not in (live[a]["last_updated"], live[b]["last_updated"]):
            continue
        keep, other = older_first(live[a], live[b])
        absorb(keep, other)
        home[other["id"]] = keep["id"]
        note(audit, "merged", today, keep["group"], keep["title"], other["title"], "duplicate story merged into an existing one")
        done.append(f"{other['title']} -> {keep['title']}")
    state["narratives"] = [n for n in state["narratives"] if n["id"] not in home]
    return done


def older_first(a: dict, b: dict) -> list[dict]:
    """Two stories to merge: the older keeps its id and name (the bigger, when they started the same day)."""
    return sorted((a, b), key=lambda n: (n["first_seen"], -n.get("article_count", 0), n["id"]))


def root(home: dict[str, str], i: str) -> str:
    """Where a story ended up, after the merges so far ({merged story id: the story it went into})."""
    while i in home:
        i = home[i]
    return i


def absorb(keep: dict, other: dict):
    """Move another story's articles and reports into `keep` (the older story keeps its id and names)."""
    known = listed(keep)
    moved = [a for a in other["articles"] if a["id"] not in known]
    keep["articles"] = moved + keep["articles"]
    keep["article_count"] = keep.get("article_count", 0) + len(moved)
    for date, theirs in (other.get("more") or {}).items():
        day = keep.setdefault("more", {}).setdefault(date, {"ids": [], "outlets": [], "regions": []})
        new = [i for i in theirs["ids"] if i not in known]
        day["ids"] += new
        keep["article_count"] += len(new)
        for key in ("outlets", "regions"):
            day[key] += [x for x in theirs[key] if x not in day[key]]
    keep["reports"] = sorted(other["reports"] + keep["reports"], key=lambda r: r["date"], reverse=True)[:KEEP_REPORTS]
    keep["last_updated"] = max(keep["last_updated"], other["last_updated"])
    keep["last_reported"] = max(keep.get("last_reported") or "", other.get("last_reported") or "") or None
    keep.setdefault("merged", []).append(other["id"])
    trim(keep, keep["last_updated"])


# ── What code can't tell, the AI is asked: one yes-or-no question at a time ─────

PAIRS_SCHEMA = {"type": "object", "properties": {"pairs": {"type": "array", "items": {"type": "object", "properties": {
    "pair": {"type": "integer"}, "same": {"type": "boolean"}}, "required": ["pair", "same"]}}}, "required": ["pairs"]}


def ask_pairs(prompt_file: str, pairs: list[tuple[str, str]]) -> dict[int, bool]:
    """
    One AI call per ASK_PAIRS pairs: is B the same story as A? (config/prompts/<prompt_file>). Returns
    {position: answer} for the pairs it answered; none for a call that failed.
    """
    template = (CONFIG / "prompts" / prompt_file).read_text(encoding="utf-8")
    system, prompt = (part.strip() for part in template.split("# PROMPT", 1))
    system = system.replace("# SYSTEM", "", 1).strip()
    out: dict[int, bool] = {}
    for start in range(0, len(pairs), ASK_PAIRS):
        some = pairs[start:start + ASK_PAIRS]
        text = "\n".join(f"### Pair {i}\nA: {a}B: {b}" for i, (a, b) in enumerate(some, start=1))
        try:
            answer = ask_json(system, Template(prompt).safe_substitute(pairs=text, count=len(some)), PAIRS_SCHEMA)
        except LLMError as ex:
            print(f"  yes-or-no check failed ({ex}): code decides these {len(some)}")
            continue
        for p in answer.get("pairs") or []:
            if isinstance(p, dict) and isinstance(p.get("pair"), int) and 1 <= p["pair"] <= len(some) and isinstance(p.get("same"), bool):
                out[start + p["pair"] - 1] = p["same"]
    return out


def pair_block(name: str, headlines: list[str]) -> str:
    return f"{name}\n" + "".join(f"    - {h}\n" for h in headlines)


def confirm_continuations(groups: list[dict], conn, today: str) -> dict[int, bool]:
    """
    "Is this news part of that story?" for each group whose words fit a tracked story only partly
    (cluster.FIT_ASK to FIT_SURE), where code is right about half the time. The AI sees the story's name
    and the headlines it STARTED with. Biggest groups first, at most MAX_ASK a run. Answers are remembered
    per article, so a group isn't asked about again until something new joins it.
    """
    def key(c, a):
        return f"{c['hint']['id']}<{a['id']}"
    known = {r["pair"]: bool(r["same"]) for r in conn.execute("SELECT pair, same FROM ai_pairs WHERE pair LIKE '%<%'")}
    out, todo = {}, []
    for k, c in enumerate(groups):
        before = {known.get(key(c, a)) for a in c["items"]}
        if len(before) == 1 and None not in before:
            out[k] = before.pop()                      # every article in it was asked about before, with one answer
        else:
            todo.append(k)
    todo = sorted(todo, key=lambda k: (-groups[k]["outlets"], -len(groups[k]["items"])))[:MAX_ASK]
    pairs = []
    for k in todo:
        c, n = groups[k], groups[k]["hint"]
        shown, _ = pick_shown(c["items"], 4)
        pairs.append((pair_block(n.get("label") or n["title"], [a["title"] for a in cluster.founding(n)[:5]]),
                      pair_block(shown[0]["title"], [a["title"] for a in shown[1:]])))
    answers = ask_pairs("continues.md", pairs) if pairs else {}
    for i, same in answers.items():
        c = groups[todo[i]]
        out[todo[i]] = same
        conn.executemany("INSERT OR REPLACE INTO ai_pairs(pair, same, asked_at) VALUES (?, ?, ?)",
                         [(key(c, a), int(same), today) for a in c["items"]])
    conn.commit()
    if pairs:
        print(f"  asked the AI whether {len(pairs)} groups continue a tracked story: {sum(answers.values())} yes, "
              f"{len(answers) - sum(answers.values())} no, {len(pairs) - len(answers)} unanswered")
    return out


def duplicate_candidates(state: dict, site: str, today: str, idx) -> list[tuple[dict, dict]]:
    """
    Pairs of stories updated today, at least one of them started since yesterday, that may be the same
    event: their cores are somewhat alike, or today's headlines are, or their core names overlap. The
    names catch what words miss: when everyone writes "Microsoft", the word stops being rare, and a
    Spanish and a French headline share little else. Never when their countries clash. Most alike first.

    A story's core names: rare capitalised words (not countries) in its wider-story name, or in at
    least two of today's headlines. Names found in more than DUP_COMMON stories (Trump, Putin on a
    busy day) don't count. They are ranked by overlap relative to their size (shared / sqrt(a * b)),
    so a long-running story with dozens of names doesn't crowd out the real duplicates.
    """
    fresh = (datetime.fromisoformat(today) - timedelta(days=1)).date().isoformat()
    live = {n["id"]: n for n in state["narratives"] if n["last_updated"] == today}
    tracked = cluster.Stories(list(live.values()), idx, site)
    places = cluster.place_tokens()
    names, now = {}, {}
    for i, n in live.items():
        arts = [a for a in n["articles"] if a.get("added") == today][:10] or n["articles"][:8]
        now[i] = cluster.vector(idx, [(a["title"], a.get("lang")) for a in arts])
        seen = Counter(w for a in arts for w in cluster.features(idx, a["title"], a.get("lang"))[1] - places)
        label = cluster.features(idx, n.get("label") or n["title"], "en")[1] - places
        names[i] = label | {w for w, k in seen.items() if k >= 2 or len(arts) <= 2}
    common = {w for w, k in Counter(w for s in names.values() for w in s).items() if k > DUP_COMMON}
    of_name = {i: {w: 1 / math.sqrt(len(s - common)) for w in s - common} for i, s in names.items()}
    best: dict[tuple[str, str], float] = {}
    for vectors, least in (({i: v for i, (_, v, _) in tracked.items.items()}, DUP_CORE), (now, DUP_TODAY), (of_name, DUP_OVERLAP)):
        for f, a, b in cluster.alike(vectors, least):
            if max(live[a]["first_seen"], live[b]["first_seen"]) >= fresh and not tracked.clash(a, b):
                pair = tuple(sorted((a, b)))
                best[pair] = max(best.get(pair, 0), f)
    ranked = sorted(best, key=lambda p: (-best[p], p))[:DUP_PAIRS]
    return [(live[a], live[b]) for a, b in ranked]


def pair_key(a: dict, b: dict) -> str:
    return "|".join(sorted((a["id"], b["id"])))


def seen_ids(conn, site: str, now: datetime) -> set[str]:
    """Articles the AI has checked in the last SEEN_HOURS (older entries are forgotten)."""
    cutoff = (now - timedelta(hours=SEEN_HOURS)).isoformat()
    conn.execute("DELETE FROM ai_seen WHERE seen_at < ?", (cutoff,))
    conn.execute("DELETE FROM ai_pairs WHERE asked_at < ?", ((now - timedelta(days=PAIR_DAYS)).date().isoformat(),))
    conn.commit()
    return {r["id"] for r in conn.execute("SELECT id FROM ai_seen WHERE site = ?", (site,))}


def mark_seen(conn, site: str, ids: list[str], now: datetime):
    """After an AI answer was used: these articles were checked, whatever the AI decided about them."""
    conn.executemany("INSERT OR REPLACE INTO ai_seen(id, site, seen_at) VALUES (?, ?, ?)",
                     [(i, site, now.isoformat()) for i in ids])
    conn.commit()


def confirm_duplicates(state: dict, site: str, today: str, audit: list[dict], idx, conn=None) -> list[str]:
    """
    "Do these two stories report the same event?" for each suspected pair. Code merges only the pairs
    it asked about and the AI answered yes for, into the older story.
    """
    pairs = duplicate_candidates(state, site, today, idx)
    if conn is not None:          # several runs a day: don't ask about the same pair twice in a day
        asked = {r["pair"] for r in conn.execute("SELECT pair FROM ai_pairs WHERE asked_at >= ?", (today,))}
        pairs = [(a, b) for a, b in pairs if pair_key(a, b) not in asked]
    if not pairs:
        return []

    def block(n):
        return pair_block(n.get("label") or n["title"], [a["title"] for a in n["articles"][:4]])
    answers = ask_pairs("duplicates.md", [(block(a), block(b)) for a, b in pairs])
    if conn is not None:
        conn.executemany("INSERT OR REPLACE INTO ai_pairs(pair, same, asked_at) VALUES (?, ?, ?)",
                         [(pair_key(*pairs[k]), int(same), today) for k, same in answers.items()])
        conn.commit()
    stories = {n["id"]: n for n in state["narratives"]}
    home: dict[str, str] = {}                        # merged story id -> the story it went into
    done = []
    for k, (a, b) in enumerate(pairs):
        ra, rb = root(home, a["id"]), root(home, b["id"])
        if not answers.get(k) or ra == rb:
            continue
        keep, other = older_first(stories[ra], stories[rb])
        absorb(keep, other)
        home[other["id"]] = keep["id"]
        note(audit, "merged", today, keep["group"], keep["title"], other["title"],
             "same event, confirmed by the AI's duplicate check: merged into the older story")
        done.append(f"{other['title']} -> {keep['title']}")
    state["narratives"] = [n for n in state["narratives"] if n["id"] not in home]
    return done


def drop_commentary(conn, state: dict, site: str, today: str, audit: list[dict]) -> int:
    """
    Take opinion and analysis pieces out of every story, and remove any report that
    rests only on them. Stories built before 7b can contain them (the AI used to see op-eds too).
    The pieces aren't lost: the website shows them, labelled, under "Opinion and analysis".
    """
    removed = 0
    for n in state["narratives"]:
        kinds = content.kinds_by_id(conn, n["articles"], site)
        news, comment, keep, drop = content.split_story(n, kinds)
        if len(news) == len(n["articles"]) and not drop:
            continue
        for r in drop:
            note(audit, "commentary", today, n["group"], n["title"], strip_links(r["text"]),
                 "cited only opinion, analysis or off-topic pieces (not news reporting)")
        n["articles"], n["reports"] = news, keep
        n["article_count"] = max(len(news), n["article_count"] - len(comment))
        removed += len(drop)
    return removed


def status_of(n: dict, start: str) -> str:
    """
    new        first seen in the window
    updated    a new report (new facts) in the window
    covered    only more coverage: new articles, or outlets corroborating earlier reports
    unchanged  nothing in the window
    """
    last_reported = n.get("last_reported") or max((r["date"] for r in n.get("reports", [])), default="")
    return ("new" if n["first_seen"] >= start else "updated" if last_reported >= start
            else "covered" if n["last_updated"] >= start else "unchanged")


def set_title(n: dict, a: dict | None, today: str, **extra):
    """Title a story with a real headline, or (None) with its wider-story name; the old title is remembered."""
    title = cluster.headline_text(a) if a else n.get("label") or n["title"]
    if n["title"] not in (title, n.get("label"), *(n.get("previous_titles") or [])):
        n["previous_titles"] = (n.get("previous_titles") or [])[-9:] + [n["title"]]
    n["title"] = title
    if a:
        n["title_from"] = {"outlet": a.get("publisher") or publisher(a["outlet"]), "url": a["url"], "date": today} | extra
    else:
        n.pop("title_from", None)


def lead_titles(state: dict, site: str, today: str, idx) -> int:
    """
    Each story's title becomes the day's lead headline: the real headline that matches the most
    other outlets' coverage of it today (cluster.lead_headline). Picked by code, never written by
    the AI, and never a one-off. The wider-story name ("label") doesn't change, so the website can
    show "part of: <wider story>" above it.

    A title is never older than the news under it. On a day too thin for a lead headline, a running
    story takes the day's headline that fits it best, or else its wider-story name: until December
    2026 the last lead headline stayed instead, and a quarter of updated stories were headed by news
    three or more days old.
    """
    changed = 0
    for n in state["narratives"]:
        todays = [a for a in n["articles"] if a.get("added") == today]
        if not todays:
            continue
        before = n["title"]
        best, backing, others = cluster.lead_headline(idx, todays, site)
        if best:
            set_title(n, best, today, backing=backing, of=others)
        elif n["first_seen"] < today and (n.get("title_from") or {}).get("date") != today:
            set_title(n, cluster.fitting_headline(idx, n, todays), today)
        # is the wider-story name worth showing above today's news? (export.py leaves it out if not)
        heads = [(n["title"], "en")] + [(a["title"], a.get("lang")) for a in todays]
        n["label_fits"] = cluster.name_fits(idx, n.get("label") or n["title"], heads, site)
        changed += n["title"] != before
    return changed


def finalize(state: dict, today: str):
    """Counted, not judged: how many outlets reported each story today, and sourcing flags."""
    # A story left with nothing to show (every article removed as commentary, say) is dropped.
    state["narratives"] = [n for n in state["narratives"] if n["articles"] or n["reports"]]
    for n in state["narratives"]:
        # Status comes from DATES, not from this run, so running twice in a day gives the same
        # result as running once (the second run used to mark the morning's stories "unchanged").
        n["status"] = status_of(n, today)
        todays = [a for a in n["articles"] if a.get("added") == today]
        outlets = {publisher(a["outlet"]) for a in todays}   # BBC World + BBC Africa = 1 outlet
        outlets |= {o for r in n["reports"] if r["date"] == today for o in r.get("outlets", [])}
        outlets |= {x["outlet"] for r in n["reports"] for x in r.get("also", []) if x.get("date") == today}
        more = (n.get("more") or {}).get(today) or {"ids": [], "outlets": []}      # today's articles no longer listed (trim)
        outlets |= set(more["outlets"])
        n["articles_today"] = len(todays) + len(more["ids"])
        n["outlets_today"] = len(outlets)
        n["single_source_today"] = len(outlets) == 1
        n["state_media_only_today"] = bool(todays) and all(a.get("type") == "state-media" for a in todays)


def save_coverage(state: dict, today: str, cov: dict, totals: Counter, failed: int, errors: list[str] | None = None):
    """
    Collection statistics per day (summed over runs), shown on the Overview's quality panel.
    errors: why AI calls failed (no keys or personal data can be in them: they come from the
    model's or the service's own error messages), so a failure can be diagnosed without the logs.
    """
    days = state.setdefault("coverage", [])
    day = next((d for d in days if d["date"] == today), None)
    if not day:
        day = {"date": today}
        days.insert(0, day)
    # Each run looks at the last 24 hours, so what it SAW overlaps with earlier runs: keep the day's
    # largest count. What it DID (groups sent, calls) adds up. "waiting" is the latest run's.
    for k in ("articles", "groups", "reported_by_2"):
        day[k] = max(day.get(k, 0), cov.get(k, 0))
    for k in ("candidates", "continuing", "asked", "sent", "calls"):
        day[k] = day.get(k, 0) + cov.get(k, 0)
    day["waiting"] = cov.get("waiting", 0)
    for k in ("new", "updated", "kept", "rejected", "corroborated", "attached by code", "in stories", "merged",
              "skipped", "dropped", "split calls"):
        day[k.replace(" ", "_")] = day.get(k.replace(" ", "_"), 0) + totals.get(k, 0)
    day["failed_calls"] = day.get("failed_calls", 0) + failed
    day["runs"] = day.get("runs", 0) + 1
    if errors:
        day["errors"] = (day.get("errors", []) + [e[:200] for e in errors])[-5:]
    state["coverage"] = days[:COVERAGE_DAYS]


def expire(state: dict, site_cfg: dict, today: str) -> list[str]:
    cutoff = (datetime.fromisoformat(today) - timedelta(days=site_cfg.get("expire_days", 6))).date().isoformat()
    gone = [n for n in state["narratives"] if n["last_updated"] < cutoff]
    for n in gone:
        state["narratives"].remove(n)
        state["archived"].insert(0, {k: n[k] for k in ("id", "group", "title", "first_seen", "last_updated", "article_count")})
    state["archived"] = state["archived"][:KEEP_ARCHIVED]
    return [n["title"] for n in gone]


# ── Putting it together ─────────────────────────────────────────────────────

def split(batch: dict) -> list[dict]:
    """A batch of groups cut in two halves, each with the tracked stories its own groups may continue."""
    mid = len(batch["groups"]) // 2
    halves = []
    for part in (batch["groups"][:mid], batch["groups"][mid:]):
        hints = {c["hint"]["id"]: c["hint"] for c in part if c.get("hint")}
        halves.append(batch | {"groups": part, "stories": list(hints.values())})
    return halves


def ask_batch(site_cfg: dict, batch: dict, today: str, label: str, depth: int = 0):
    """
    One AI call. If the answer was cut off, unreadable or blocked (LLMError.smaller), the groups are
    split in two and each half is tried once: a smaller answer usually fits.
    Returns ([(batch, answer)], [batches that failed], [why]).
    """
    system, prompt = build_prompt(site_cfg, batch, today)
    try:
        return [(batch, ask_json(system, prompt, SCHEMA))], [], []
    except LLMError as ex:
        why = f"{label}: {ex}"
        if getattr(ex, "smaller", False) and depth == 0 and len(batch["groups"]) >= 2:
            print(f"  {why} -> splitting it in two and trying each half")
            done, failed, errors = [], [], []
            for k, half in enumerate(split(batch)):
                d, f, e = ask_batch(site_cfg, half, today, label + "ab"[k], depth + 1)
                done, failed, errors = done + d, failed + f, errors + e
            return done, failed, errors
        print(f"  {why}")
        return [], [batch], [why]


def ask_all(site_cfg: dict, batches: list[dict], today: str, ai: dict) -> list[tuple]:
    """
    Every batch's answer, in the batches' order. A few calls run side by side (ai.yaml: parallel_calls):
    most of a call is waiting for the model. llm.py keeps them, together, inside the provider's limits.
    """
    with ThreadPoolExecutor(max_workers=max(1, int(ai.get("parallel_calls", 1)))) as pool:
        return list(pool.map(lambda x: ask_batch(site_cfg, x[1], today, f"call {x[0]}"), enumerate(batches, start=1)))


def run_site(site: str, only_group: str | None, dry_run: bool):
    site_cfg = load_site(site)
    ai = {**load_ai(), **(site_cfg.get("ai") or {})}     # a site may lower its own limits (site.yaml "ai")
    state = load_state(site)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    today = now.date().isoformat()
    conn = store.connect()
    if only_group and only_group not in {g["id"] for g in site_cfg["groups"]}:
        raise SystemExit(f"No group '{only_group}' in config/{site}/site.yaml")
    # The window: the last 24 hours (WINDOW_HOURS), or back to the last run if that was longer ago
    # (an outage), but never more than 2 days. Several runs a day see overlapping windows; articles
    # already in a story are left out, and groups the AI already checked aren't sent again.
    last = state["last_run"]
    previous = last.get("all") or min(last.values(), default=None)
    window = (now - timedelta(hours=WINDOW_HOURS)).isoformat()
    since = max(min(previous or window, window), (now - timedelta(hours=48)).isoformat())

    print(f"\n=== {site_cfg['name']} ({ai.get('provider')}: {ai.get('model')}) ===")
    run_touched: set[str] = set()
    audit: list[dict] = []
    totals = Counter()
    window_articles = select_articles(conn, site, site_cfg, since, ai, only_group, state.get("retry"))
    idx = background(conn, site, site_cfg, window_articles)
    if state.get("version", 1) < STATE_VERSION and not dry_run:
        from maintenance import split_drifted           # (it imports this module: only loaded when needed)
        for line in split_drifted(state, site, today, audit, idx):
            print(f"  {line}")
        state["version"] = STATE_VERSION
    placed = {i for n in state["narratives"] for i in listed(n)}
    articles = [a for a in window_articles if a["id"] not in placed]
    seen = seen_ids(conn, site, now)
    batches, cov = make_batches(articles, state["narratives"], site, ai, set(site_cfg.get("single_source_stories") or []),
                                site_cfg.get("single_source_skip") or [], seen, idx,
                                None if dry_run else lambda unsure: confirm_continuations(unsure, conn, today))
    cov["articles"] = len(window_articles)            # the panel counts everything collected in the window
    print(f"{len(window_articles)} articles in the last {WINDOW_HOURS}h, {len(articles)} not yet in a story -> {cov['groups']} groups "
          f"({cov['reported_by_2']} reported by 2+ outlets, {cov['already_checked']} already checked); "
          f"{cov['candidates']} go to the AI ({cov['continuing']} continue a tracked story) in {len(batches)} call(s)"
          + (f"; {cov['waiting']} wait for the next run (max_calls)" if cov["waiting"] else ""))
    if dry_run:
        for i, batch in enumerate(batches, start=1):
            system, prompt = build_prompt(site_cfg, batch, today)
            out = ROOT / "data" / "prompts" / f"{site}-{i}.txt"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(f"=== SYSTEM ===\n{system}\n\n=== PROMPT ===\n{prompt}", encoding="utf-8")
            print(f"  call {i}: {len(batch['groups'])} groups, {len(batch['refs'])} articles; prompt saved to "
                  f"{out.relative_to(ROOT)} (~{len(system + prompt) // 4:,} tokens)")
        conn.close()
        return

    failed, failed_calls, errors = [], 0, []
    for i, (batch, (done, bad, why)) in enumerate(zip(batches, ask_all(site_cfg, batches, today, ai)), start=1):
        totals["split calls"] += int(len(done) + len(bad) > 1)
        errors += why
        for b in bad:                                  # their articles are retried on the next run
            failed += [a["id"] for c in b["groups"] for a in c["items"]]
            failed_calls += 1
        for part, result in done:
            label = f"call {i}" + (f" ({len(part['groups'])} of its groups)" if part is not batch else "")
            try:
                counts = apply_result(state, site_cfg, part, result, today, run_touched, audit)
            except Exception as ex:                    # one strange answer (or a bug) must not lose the whole run
                traceback.print_exc()
                errors.append(f"{label}: the answer could not be used ({type(ex).__name__})")
                failed += [a["id"] for c in part["groups"] for a in c["items"]]
                failed_calls += 1
                continue
            mark_seen(conn, site, [a["id"] for c in part["groups"] for a in c["items"]], now)
            totals.update({k: v for k, v in counts.items() if k != "ids"})
            print(f"  {label}: {len(part['groups'])} groups, {len(part['refs'])} articles -> {counts['new']} new, "
                  f"{counts['updated']} updated stories; {counts['kept']} reports kept, {counts['rejected']} removed by guardrails"
                  + (f", {counts['corroborated']} corroborations" if counts["corroborated"] else "")
                  + (f", {counts['skipped']} proposals skipped" if counts["skipped"] else "")
                  + (f", {counts['dropped']} groups returned without a story" if counts["dropped"] else "")
                  + (f" ({counts['repaired']} citations added by code)" if counts["repaired"] else "")
                  + (f"; {counts['attached by code']} more articles added by code" if counts["attached by code"] else ""))

    merged = merge_duplicates(state, site, today, audit, idx) if batches else []
    if batches and len(failed) < sum(len(c["items"]) for b in batches for c in b["groups"]):
        merged += confirm_duplicates(state, site, today, audit, idx, conn)
    totals["merged"] += len(merged)
    for line in merged:
        print(f"\nMerged duplicate story: {line}")
    for line in apply_corrections(state, site, today, audit):
        print(f"\nCorrection (config/{site}/corrections.yaml): {line}")
    dropped = drop_commentary(conn, state, site, today, audit)
    if dropped:
        print(f"\nRemoved {dropped} report(s) that rested only on opinion or analysis pieces")
    if batches:
        print(f"\n{lead_titles(state, site, today, idx)} stories got a new title from today's headlines")
    finalize(state, today)
    gone = expire(state, site_cfg, today)
    if gone:
        print(f"\nArchived (no reporting for {site_cfg.get('expire_days', 6)} days): " + "; ".join(gone))
    if batches and len(failed) == sum(len(c["items"]) for b in batches for c in b["groups"]):
        print("\nEvery AI call failed: the clock isn't moved, so the same articles are tried next run.")
    else:
        state["last_run"] = {"all": now.isoformat()}
        state["retry"] = (cov["retry"] + failed)[:RETRY_MAX]
    save_coverage(state, today, cov, totals, failed_calls, errors)
    names = {g["id"]: g["name"] for g in site_cfg["groups"]}
    for n in (n for n in state["narratives"] if n["id"] in run_touched):
        print(f"   [{n['status']:<9}] {n['title']}  ({names.get(n['group'], n['group'])})")
    save_state(site, state)
    save_audit(site, audit, today)
    why = ", ".join(f"{v} {k[5:]}" for k, v in totals.most_common() if k.startswith("why: "))
    print(f"\nGuardrails: {totals['kept']} reports kept, {totals['rejected']} removed" + (f" ({why})" if why else ""))
    print(f"Saved state/{site}/narratives.json ({len(state['narratives'])} stories) and state/{site}/audit.json")
    conn.close()


def show(site: str):
    state, site_cfg = load_state(site), load_site(site)
    print(f"\n=== {site_cfg['name']}: {len(state['narratives'])} stories ===")
    for g in site_cfg["groups"]:
        ns = sorted((n for n in state["narratives"] if n["group"] == g["id"]),
                    key=lambda n: (-n.get("outlets_today", 0), -n["article_count"]))
        if not ns:
            continue
        print(f"\n{g['name']}")
        for n in ns:
            flags = (" · single source" if n.get("single_source_today") else "") + \
                    (" · state media only" if n.get("state_media_only_today") else "")
            k = n.get("outlets_today", 0)
            print(f"  [{n['status']:<9}] {n['title']}  ({k} outlet{'' if k == 1 else 's'} today{flags})")
            for r in n["reports"]:
                if r["date"] == n["last_updated"]:
                    print(f"      - {strip_links(r['text'])}")


def show_audit(site: str):
    path = STATE / site / "audit.json"
    entries = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    kinds = Counter(e.get("kind", "?") for e in entries)
    print(f"\n=== Audit ({site}, last {AUDIT_DAYS} days): {len(entries)} entries: "
          + ", ".join(f"{v} {k}" for k, v in kinds.most_common()) + " ===")
    for e in entries[-40:]:
        print(f"\n  {e['date']} · [{e.get('kind', '?')}] {e['story']}\n    \"{e['text']}\"\n    -> {e['reason']}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Group articles into stories and collect attributed reports.")
    ap.add_argument("--site", choices=sites())
    ap.add_argument("--group", help="only this group id (e.g. europe)")
    ap.add_argument("--dry-run", action="store_true", help="build and save prompts without calling the AI")
    ap.add_argument("--show", action="store_true", help="print the stories currently tracked")
    ap.add_argument("--audit", action="store_true", help="print what the guardrails removed")
    a = ap.parse_args()
    for s in [a.site] if a.site else sites():
        if a.show:
            show(s)
        elif a.audit:
            show_audit(s)
        else:
            run_site(s, a.group, a.dry_run)
