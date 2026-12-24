"""
maintenance.py - tidy the stories being tracked. Code decides; the AI is only asked to confirm or name.

Usage:
  python pipeline/maintenance.py clean            # show which stories mix unrelated events (changes nothing)
  python pipeline/maintenance.py clean --apply    # split them
  python pipeline/maintenance.py clean --no-ai    # code's suspicions only (no key needed; not for --apply)
  python pipeline/maintenance.py labels           # propose wider-story names for running stories (changes nothing)
  python pipeline/maintenance.py labels --apply   # use the proposals that pass code's checks
  python pipeline/maintenance.py compact          # how much smaller the older daily files would be (changes nothing)
  python pipeline/maintenance.py compact --apply  # rewrite them

On GitHub: Actions tab -> "Maintenance" -> Run workflow (tick "apply" to make the changes).

LABELS. Every story has a wider-story name (shown above the day's lead headline) set on its first
day. A story that has run for days can outgrow it: "Russia hits Ukrainian infrastructure ahead of
Abu Dhabi talks" became a story about the talks. "labels" asks the AI for a neutral topic name that
covers all of a story's headlines (config/prompts/labels.md), and code keeps it only if its words
come from the headlines (the title check) and it fits at least half of them (cluster.story_support).

WHY. Before code checked the AI's "this continues story X" (see narratives.py), the AI sometimes
filed unrelated news under an old story about the same country: a Greek minister's resignation
under "Greece: migrant boat sinks off Crete", hospital strikes under "Gaza: storms and floods".

COMPACT. Until December 2026 each daily file repeated the full history of every tracked story, up to
11 MB a day. "compact" rewrites those files the way export.py writes them now: the day's own reporting
in full, quiet stories as one line. The website then loads old days and date ranges as fast as new
ones, and the site shrinks well below GitHub Pages' 1 GB limit. The full versions stay in Git's history.

HOW "clean" decides, for each story:
  1. Its articles are grouped by event (cluster.py), and each group is compared with what the story
     is about: its wider-story name and the headlines it started with (cluster.Stories). A group that
     fits, or holds one of those first headlines, stays.
  2. The rest are suspects. Code can be wrong here: a headline in another script ("Орбан",
     "آيزنكوت") shares no letters with an English story. So the AI checks them
     (config/prompts/cleanup.md) and only the headlines BOTH consider unrelated are moved. When
     unsure, the AI keeps them.
  3. A moved group of two or more becomes its own story (titled with a real headline), taking its
     reports along. Single leftovers leave the story, with any report that rests only on them (they
     still appear under their country's headlines).
Everything moved is written to the audit log (kind "cleanup").

The daily run did this by itself once, by code alone (split_drifted), when stories started being
compared with how they began instead of with their newest headlines (December 2026).
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
from string import Template

import cluster
from config import CONFIG, load_site, sites
from llm import LLMError, ask_json
from narratives import (checked_title, home_group, load_state, note, publisher, save_audit, save_state, set_title, slugify,
                        strip_links)

MIN_ARTICLES = 4      # "labels" leaves smaller stories alone
REPORT_FIT = 0.05     # a report whose articles are no longer listed goes with the headlines its words fit this well
LABEL_SUPPORT = 0.5   # a new wider-story name must fit at least half of the story's English headlines


def site_index(state: dict):
    """Word rarity measured on every headline of every tracked story (no database needed)."""
    arts = [a for n in state["narratives"] for a in n["articles"]]
    filler = [{"title": n["title"], "lang": "en"} for n in state["narratives"]]
    return cluster.index_for(arts + filler, state.get("site"))


SCHEMA = {"type": "object", "properties": {"stories": {"type": "array", "items": {"type": "object", "properties": {
    "id": {"type": "string"}, "different": {"type": "array", "items": {"type": "integer"}}},
    "required": ["id", "different"]}}}, "required": ["stories"]}
PER_CALL = 25           # stories per AI call


def suspects(state: dict, idx, site: str) -> dict[str, list[list[dict]]]:
    """{story id: groups of its articles that don't fit what the story is about}, by code alone."""
    out, apart = {}, idx.across_days()
    for n in state["narratives"]:
        if len(n["articles"]) < 2:
            continue
        own, first = cluster.Stories([n], idx, site), {a["id"] for a in cluster.founding(n)}
        loose = [grp for grp in cluster.cluster(n["articles"], site, apart)
                 if not any(a["id"] in first for a in grp) and own.fit(grp, n["id"]) < cluster.FIT_MIN]
        if loose:
            out[n["id"]] = loose
    return out


def confirm(state: dict, found: dict[str, list[list[dict]]]) -> dict[str, set[str]]:
    """
    Ask the AI which suspects really are about something else. Returns {story id: article ids}.
    A story the AI doesn't answer for keeps all its articles.
    """
    template = (CONFIG / "prompts" / "cleanup.md").read_text(encoding="utf-8")
    system, prompt = (part.strip() for part in template.split("# PROMPT", 1))
    system = system.replace("# SYSTEM", "", 1).strip()
    stories = {n["id"]: n for n in state["narratives"]}
    out: dict[str, set[str]] = {}
    ids = list(found)
    for i in range(0, len(ids), PER_CALL):
        blocks, numbers, k = [], {}, 0
        for sid in ids[i:i + PER_CALL]:
            n = stories[sid]
            lines = [f"### Story {sid}", f"title: {n.get('label') or n['title']}", "(A) its headlines:"]
            lines += [f"  - {a['title']}" for a in cluster.founding(n)]
            lines.append("(B) suspected:")
            for a in (a for grp in found[sid] for a in grp):
                k += 1
                numbers[k] = (sid, a["id"])
                lines.append(f"  [{k}] {a['title']}")
            blocks.append("\n".join(lines))
        try:
            answer = ask_json(system, Template(prompt).safe_substitute(stories="\n\n".join(blocks)), SCHEMA)
        except LLMError as ex:
            print(f"  AI check failed ({ex}): these stories are left as they are")
            continue
        for item in answer.get("stories") or []:
            for num in item.get("different") or []:
                if numbers.get(num, (None,))[0] == item.get("id"):       # the number must belong to that story
                    out.setdefault(item["id"], set()).add(numbers[num][1])
    return out


def best_headline(arts: list[dict], idx, site: str) -> dict:
    """The headline that titles a split-off story: its lead headline, else a proper one, from a wire or international outlet if possible."""
    lead, _, _ = cluster.lead_headline(idx, arts, site)
    return lead or sorted(cluster.title_candidates(arts) or arts, key=lambda a: a.get("type") not in ("wire", "international"))[0]


def split_off(state: dict, site: str, found: dict[str, list[list[dict]]], today: str, audit: list[dict], idx) -> list[str]:
    """
    Take these groups of articles out of their stories. A group of two or more becomes its own story,
    single articles just leave. Each report follows the articles it cites; one whose articles are no
    longer listed goes where its words fit. Returns one line per change.
    """
    site_cfg, lines = load_site(site), []
    taken = {n["id"] for n in state["narratives"]} | {n["id"] for n in state["archived"]}
    for n in list(state["narratives"]):
        loose = found.get(n["id"])
        if not loose:
            continue
        ids = [{a["id"] for a in grp} for grp in loose]
        lines.append(f"{n['title']}  ({len(n['articles'])} articles): {sum(map(len, ids))} about something else")
        about = [cluster.vector(idx, [(a["title"], a.get("lang")) for a in grp]) for grp in loose]
        own, kept, moved = cluster.core(idx, n), [], [[] for _ in loose]
        here = {a["id"] for a in n["articles"]} - set().union(*ids)
        for r in n["reports"]:
            cited = set(r.get("articles") or [])
            k = max(range(len(ids)), key=lambda i: len(cited & ids[i]))
            if not cited & ids[k] and not cited & here:           # its articles are no longer listed: go by its words
                words = cluster.vector(idx, [(strip_links(r["text"]), "en")])
                fit, k = max((cluster.similarity(words, v), i) for i, v in enumerate(about))
                own_fit = cluster.similarity(words, own)
                if max(fit, own_fit) >= REPORT_FIT:
                    (moved[k] if fit > own_fit else kept).append(r)
            else:                                                 # (a report citing both sides stays)
                (kept if cited & here else moved[k]).append(r)
        for grp, reps in zip(loose, moved):
            if len(grp) >= 2:
                lead = best_headline(grp, idx, site)
                title = cluster.headline_text(lead)[:150]
                lines.append(f"    -> new story ({len(grp)} articles, {len(reps)} reports): {title[:90]}")
                s = {"id": slugify(title, taken), "title": title, "label": title, "split_from": n["id"],
                     "group": home_group(site, site_cfg, title, grp, None),
                     "first_seen": min(a.get("added") or today for a in grp), "last_updated": max(a.get("added") or today for a in grp),
                     "last_reported": max((r["date"] for r in reps), default=None),
                     "title_from": {"outlet": lead.get("publisher") or publisher(lead["outlet"]), "url": lead["url"],
                                    "date": lead.get("added") or today},
                     "articles": sorted(grp, key=lambda a: a["published"], reverse=True), "article_count": len(grp), "reports": reps}
                taken.add(s["id"])
                state["narratives"].append(s)
                note(audit, "cleanup", today, n["group"], n["title"], title,
                     f"split off as its own story ({len(grp)} articles, {len(reps)} reports): about something else")
            else:
                lines.append(f"    -> removed: {grp[0]['title'][:90]}" + (f" (and {len(reps)} report)" if reps else ""))
                note(audit, "cleanup", today, n["group"], n["title"], grp[0]["title"],
                     "removed: about something else" + (f", with {len(reps)} report(s) citing only it" if reps else ""))
        gone = set().union(*ids)
        n["articles"], n["reports"] = [a for a in n["articles"] if a["id"] not in gone], kept
        n["article_count"] = max(len(n["articles"]), n.get("article_count", 0) - len(gone))
        if n["articles"]:
            n["last_updated"] = max(a.get("added") or n["first_seen"] for a in n["articles"])
            n["last_reported"] = max((r["date"] for r in kept), default=None)
        if n["title"] not in {n.get("label")} | {t for a in n["articles"] for t in (a["title"], cluster.headline_text(a))}:
            set_title(n, None, today)                            # its headline has left: back to the wider-story name
    state["narratives"] = [n for n in state["narratives"] if n["articles"]]
    return lines


def split_drifted(state: dict, site: str, today: str, audit: list[dict], idx) -> list[str]:
    """Sort out every story by code alone. The daily run does this once (narratives.STATE_VERSION)."""
    before = len(state["narratives"])
    lines = split_off(state, site, suspects(state, idx, site), today, audit, idx)
    changed = sum(1 for line in lines if not line.startswith(" "))
    return [f"Stories sorted out by what they started with: {changed} of {before} held something else; "
            f"{len(state['narratives'])} stories now"]


def clean(site: str, apply: bool = False, today: str | None = None, use_ai: bool = True) -> list[str]:
    state = load_state(site)
    today = today or datetime.now(timezone.utc).date().isoformat()
    idx, audit = site_index(state), []
    found = suspects(state, idx, site)
    if use_ai and found:
        agreed = confirm(state, found)
        found = {sid: groups for sid, all_groups in found.items()
                 if (groups := [g for grp in all_groups if (g := [a for a in grp if a["id"] in agreed.get(sid, set())])])}
    lines = split_off(state, site, found, today, audit, idx)     # on the copy just loaded: only --apply saves it
    if apply and audit:
        save_state(site, state)
        save_audit(site, audit, today)
    return lines


LABEL_SCHEMA = {"type": "object", "properties": {"stories": {"type": "array", "items": {"type": "object", "properties": {
    "id": {"type": "string"}, "label": {"type": "string"}}, "required": ["id", "label"]}}}, "required": ["stories"]}


def labels(site: str, apply: bool = False, today: str | None = None) -> list[str]:
    """Wider-story names for stories running more than a day (see LABELS at the top)."""
    state = load_state(site)
    today = today or datetime.now(timezone.utc).date().isoformat()
    idx = site_index(state)
    running = [n for n in state["narratives"] if n["first_seen"] < today and len(n["articles"]) >= MIN_ARTICLES]
    if not running:
        return []
    template = (CONFIG / "prompts" / "labels.md").read_text(encoding="utf-8")
    system, prompt = (part.strip() for part in template.split("# PROMPT", 1))
    system = system.replace("# SYSTEM", "", 1).strip()
    stories = {n["id"]: n for n in running}
    proposals: dict[str, str] = {}
    for i in range(0, len(running), PER_CALL):
        blocks = []
        for n in running[i:i + PER_CALL]:
            heads = sorted(n["articles"], key=lambda a: (a.get("lang") or "en") != "en")[:12]
            blocks.append(f"### Story {n['id']}\nname now: {n.get('label') or n['title']}\nheadlines:\n"
                          + "\n".join(f"  - {a['title']}" for a in heads))
        try:
            answer = ask_json(system, Template(prompt).safe_substitute(stories="\n\n".join(blocks)), LABEL_SCHEMA)
        except LLMError as ex:
            print(f"  AI call failed ({ex}): these stories keep their names")
            continue
        for item in answer.get("stories") or []:
            if item.get("id") in stories and str(item.get("label") or "").strip():
                proposals[item["id"]] = " ".join(str(item["label"]).split())
    out, audit = [], []
    for sid, label in proposals.items():
        n = stories[sid]
        old = n.get("label") or n["title"]
        if label.lower() == old.lower():
            continue
        checked, why = checked_title(label, n["articles"])
        new_fit = cluster.story_support(idx, checked, n["articles"], site)
        old_fit = cluster.story_support(idx, old, n["articles"], site) or 0.0
        # The AI was told to keep a name that fits, so a proposal means it judged the old one stale.
        # Code only stops proposals that fit the story badly (an outlier headline) or worse than before.
        if why or new_fit is None or new_fit < LABEL_SUPPORT or new_fit < old_fit - 0.1:
            reason = why or (f"fits {new_fit:.0%} of the headlines" if new_fit is not None else "too few English headlines")
            out.append(f"  kept: {old}\n      (proposed '{label}' rejected: {reason})")
            continue
        out.append(f"{old}\n      -> {checked}  (fits {new_fit:.0%} of its headlines; the old name fit {old_fit:.0%})")
        if apply:
            note(audit, "title", today, n["group"], checked, old, "wider-story name replaced (maintenance)")
            n["label"] = checked
    if apply and audit:
        save_state(site, state)
        save_audit(site, audit, today)
    return out


def compact(site: str, apply: bool = False) -> list[str]:
    """Rewrite this site's older daily files in the present format (see COMPACT at the top)."""
    import export
    old = [p for p in sorted((export.DATA / site).glob("20*.json")) if b'"v":' not in p.read_bytes()[:20]]
    if not apply:
        return [f"{p.name}: {p.stat().st_size / 1e6:.1f} MB, in the old format" for p in old]
    out = []
    for p in old:
        if (sizes := export.compact(site, p)):
            out.append(f"{p.name}: {sizes[0] / 1e6:.1f} MB -> {sizes[1] / 1e6:.1f} MB")
    if out:
        export.write_search_index(site)
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Tidy the tracked stories and the older daily files.")
    ap.add_argument("action", choices=["clean", "labels", "compact"])
    ap.add_argument("--site", choices=sites())
    ap.add_argument("--apply", action="store_true", help="make the changes (default: only show them)")
    ap.add_argument("--no-ai", action="store_true", help="clean: code's suspicions only, without the AI check")
    a = ap.parse_args()
    if a.apply and a.no_ai:
        raise SystemExit("--apply needs the AI check: code alone can't read headlines in other scripts.")
    for s in [a.site] if a.site else sites():
        if a.action == "compact":
            lines = compact(s, a.apply)
            print(f"\n=== {load_site(s)['name']}: {'rewrote' if a.apply else 'would rewrite'} {len(lines)} daily files ===")
            print("\n".join("  " + line for line in lines) or "  (none)")
            continue
        lines = clean(s, a.apply, use_ai=not a.no_ai) if a.action == "clean" else labels(s, a.apply)
        verb = "Split" if a.apply else "Would split"
        renamed = sum(1 for l in lines if not l.startswith(" "))
        head = {"clean": f"{verb} or trim {renamed} stories",
                "labels": f"{'Renamed' if a.apply else 'Would rename'} {renamed} wider stories"}[a.action]
        print(f"\n=== {load_site(s)['name']}: {head} ===")
        print("\n".join(lines) or "  (none)")
    if not a.apply:
        print("\nNothing was changed. Run with --apply (or tick 'apply' in the Maintenance workflow) to make these changes.")
