"""
tiers.py - which outlet is quoted first, and what is written after an outlet's name.

Both come from config/source_tiers.yaml, set by hand; no AI is involved. Tiers only order things:
nothing is dropped or counted less because of its tier.
"""
from __future__ import annotations

import re
from datetime import datetime
from functools import lru_cache

import countries as gazetteer
from config import CONFIG, load_publishers, load_sources, load_yaml, sites

DEFAULT, LIMITED, STATE = 3, 4, 5
PUBLISHERS = load_publishers()
# "the Kremlin said", "Iran's foreign ministry": a government speaking (with the country named in the same sentence)
OFFICIAL = re.compile(r"\b(?:kremlin|presiden\w+|prime minister|minist\w+|government|army|military|armed forces|spokes\w+|parliament|"
                      r"officials?|authorities|embassy|central bank|security council)\b", re.I)
# A citation, written "[Outlet](https://...)", and the AI's description of the outlet after it, if any
LINK = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
DESCRIBED = re.compile(r"(\]\(https?://[^)\s]+\)|\[\d+(?:\s*,\s*\d+)*\])\s*,\s+(?:an?|the)\s[^,.]{0,70}?"
                       r"\b(?:outlets?|media|agenc(?:y|ies)|broadcasters?|newspapers?|reports?)\b[^,.]{0,30},(?=\s)", re.I)


@lru_cache(maxsize=1)
def cfg() -> dict:
    path = CONFIG / "source_tiers.yaml"
    data = load_yaml(path) if path.exists() else {}
    state = {PUBLISHERS.get(s["name"], s["name"]) for site in sites() for s in load_sources(site, include_disabled=True)
             if s.get("type") == "state-media"}
    return {"tier": {name: int(t) for t, names in (data.get("tiers") or {}).items() for name in names},
            "labels": {name: "state media" for name in state} | (data.get("labels") or {}), "state": state,
            "home": data.get("not_first_on") or {}, "own": data.get("own_government") or {},
            "hours": data.get("hours_per_tier", 12)}


def tier(outlet: str, text: str = "", own_statement: bool = False) -> int:
    """
    1 (quoted first) to 5. `text`: what is being reported; an outlet in not_first_on counts as tier 4 when
    it names that outlet's country. `own_statement`: a state outlet restating its own government counts as 3.
    """
    c, name = cfg(), PUBLISHERS.get(outlet, outlet)
    t = c["tier"].get(name, STATE if name in c["state"] else DEFAULT)
    if text and name in c["home"] and names_country(text, c["home"][name]):
        return max(t, LIMITED)
    if own_statement and t == STATE and name in c["own"] and OFFICIAL.search(text) and names_country(text, c["own"][name]):
        return DEFAULT
    return t


def names_country(text: str, country: str) -> bool:
    g = gazetteer.load("geo")
    return bool(g and country in g.find(text))


def of_article(a: dict) -> int:
    return tier(a.get("publisher") or a.get("outlet") or "", a.get("title") or "")


def label(outlet: str) -> str | None:
    return cfg()["labels"].get(PUBLISHERS.get(outlet, outlet))


def plain(text: str) -> str:
    """The sentence without its citations: the outlets' own names must not count as places."""
    return LINK.sub(" ", text or "")


def report_tier(r: dict) -> int:
    """The best tier among the outlets a report quotes (not those that only repeated it)."""
    said = plain(undescribed(r["text"]))
    return min((tier(o, said, own_statement=True) for o in r.get("outlets") or []), default=DEFAULT)


def in_order(reports: list[dict]) -> list[dict]:
    """
    A period's reports, the one to read first on top: the higher tier first, unless a lower one is newer
    by hours_per_tier for each tier between them. A state outlet's report leads only if there is no other
    (or it restates its own government: tier 3 then).
    """
    hours = cfg()["hours"]

    def key(r):
        t = report_tier(r)
        try:
            when = datetime.fromisoformat(r.get("published") or "").timestamp() / 3600
        except ValueError:
            when = 0.0
        return (t == STATE, t * hours - when)
    return sorted(reports, key=key)


def undescribed(text: str) -> str:
    """Without the AI's own words about an outlet: "[RT](...), a Russian state outlet, reported" -> "[RT](...) reported"."""
    return DESCRIBED.sub(r"\1", text or "")


def labelled(text: str) -> str:
    """A report's sentence with each outlet's label from the config after its name, in place of the AI's words about it."""
    def add(m):
        what = label(m[1])
        return m[0] + (f" ({what})" if what else "")
    out = LINK.sub(add, undescribed(text))
    # "( [TASS](...) (Russian state media) )": inside brackets, a comma reads better than brackets in brackets
    return re.sub(r"\(((?:\[[^\]]+\]\([^)]+\)(?: \([^)]*\))?(?:, )?)+)\)", lambda m: "(" + re.sub(r"\) \(([^)]*)\)", r"), \1", m[0][1:-1]) + ")", out)
