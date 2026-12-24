"""
evaluate_continuations.py - does code file follow-ups under the right story? No AI.

Usage:
  python pipeline/evaluate_continuations.py              # score the current rule on the judged sample
  python pipeline/evaluate_continuations.py --mistakes   # and list what it gets wrong

The judged sample (tests/data/continuations.json.gz) holds 884 cases from November and December 2026,
each read and judged by hand: is this group of new articles part of that story?
  site     240 times that articles joined a story from an earlier day on the published Geopolitical site.
           The rule then in use had accepted them all; 80 were clearly another story (a court case in
           California under a bomb threat in Illinois) and 43 were arguable.
  replay   200 decisions of a trial version of the present rule, on the month's geopolitical headlines
           replayed through it. It accepted anything that shared a rare name, and half of that was wrong.
  cyber    334 decisions of the present rule before it knew the site's everyday words (site.yaml), on six
           weeks of Cyber headlines. A third of what it accepted by itself was wrong.
  markets  110 the same way, on the Markets headlines.
Arguable cases aren't scored.

Word rarity: for the Geopolitical site, measured on the labelled day of evaluate_grouping.py, a day before
any case, so the thresholds aren't being tested on the headlines they came from. For the other two, the
file holds how many of the site's headlines have each word.
"""
from __future__ import annotations

import argparse
import gzip
import json
import math

import cluster
import evaluate_grouping
from config import ROOT

DATA = ROOT / "tests" / "data" / "continuations.json.gz"
SAMPLES = {"site": "geo", "replay": "geo", "cyber": "cyber", "markets": "markets"}      # which site a sample is from
BANDS = ((0, "under FIT_ASK: refused"), (cluster.FIT_ASK, "the AI is asked (code alone would refuse)"),
         (cluster.FIT_MIN, "the AI is asked (code alone would accept)"), (cluster.FIT_SURE, "accepted"))


def load(path=DATA) -> list[dict]:
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return json.load(f)["cases"]


def index_of(site: str, path=DATA) -> cluster.Index:
    """Word rarity on this site (see above)."""
    if site == "geo":
        return cluster.index_for(evaluate_grouping.load()[0])
    with gzip.open(path, "rt", encoding="utf-8") as f:
        words = json.load(f)["words"][site]
    idx = cluster.Index([], everyday=cluster.everyday_words(site))
    idx.unknown = math.log(words["headlines"])
    idx.idf = {w: math.log(words["headlines"] / (1 + k)) for w, k in words["in"].items()}
    return idx


def fits(cases: list[dict]) -> list[float]:
    """How well each case's articles fit its story, by the rule in cluster.py."""
    index = {site: index_of(site) for site in {SAMPLES[c["from"]] for c in cases}}
    out = []
    for c in cases:
        site = SAMPLES[c["from"]]
        story = {"id": "s", "title": c["name"], "label": c["name"], "first_seen": c["started"],
                 "articles": [a | {"added": c["started"]} for a in c["founding"]]}
        out.append(cluster.fit(index[site], c["group"], story, site))
    return out


def score(cases: list[dict], values: list[float], at: float) -> dict:
    """If everything that fits at least `at` were accepted: how much of the right and of the wrong gets in?"""
    right = [v >= at for c, v in zip(cases, values) if c["verdict"] == "same"]
    wrong = [v >= at for c, v in zip(cases, values) if c["verdict"] == "different"]
    kept, let_in = sum(right), sum(wrong)
    return {"keeps_right": round(kept / len(right), 2), "lets_wrong_in": round(let_in / len(wrong), 2),
            "precision": round(kept / max(kept + let_in, 1), 2)}


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Score how code files follow-ups under tracked stories.")
    ap.add_argument("--mistakes", action="store_true", help="list the cases code alone gets wrong")
    a = ap.parse_args()
    cases = load()
    values = fits(cases)
    for origin in SAMPLES:
        some = [(c, v) for c, v in zip(cases, values) if c["from"] == origin]
        cs, vs = [c for c, _ in some], [v for _, v in some]
        print(f"{origin}: {len(cs)} judged cases; accepting them all would be right {score(cs, vs, -1)['precision']:.0%} of the time")
        for name, at in (("code alone (FIT_MIN)", cluster.FIT_MIN), ("accepted without asking (FIT_SURE)", cluster.FIT_SURE)):
            print(f"  {name:<36} {at:.2f}  {score(cs, vs, at)}")
    print("all:")
    tops = [lo for lo, _ in BANDS[1:]] + [2]
    for (lo, label), hi in zip(BANDS, tops):
        band = [c["verdict"] for c, v in zip(cases, values) if lo <= v < hi]
        print(f"  fit {lo:.2f} to {min(hi, 1):.2f}: {band.count('same'):>3} right, {band.count('different'):>3} wrong, "
              f"{band.count('arguable'):>3} arguable  ({label})")
    if a.mistakes:
        for want, title in (("different", "Wrong, but accepted by code alone"), ("same", "Right, but refused by code alone")):
            print(f"\n{title}:")
            for c, v in sorted(zip(cases, values), key=lambda x: -x[1]):
                if c["verdict"] == want and (v >= cluster.FIT_MIN) == (want == "different"):
                    print(f"  {v:.2f}  {c['name'][:70]}\n        <- {c['group'][0]['title'][:100]}")
