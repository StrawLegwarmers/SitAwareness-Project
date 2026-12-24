"""
actors.py - find the names of threat groups and malware in cyber headlines. Code only, no AI.

Usage:
  python pipeline/actors.py "Akira ransomware hits a hospital; UNC6240 blamed"   # what is found in a text
  python pipeline/actors.py --update                                             # refresh the names from MITRE ATT&CK

The names: config/cyber/attack.json (every group and piece of malware in MITRE ATT&CK, with its aliases)
plus config/cyber/actors.yaml (newer names, codename schemes such as "Storm-1234", and which names are
also everyday words). An alias counts as its main name, so "Nobelium" and "Midnight Blizzard" are one
line. A name that is an everyday word ("Play", "Royal") counts only next to a word like "ransomware".

What the website shows is a count: how many outlets named it, and where. Who did what is for the
articles, and the analyst, to say.

ATT&CK is (c) The MITRE Corporation, reproduced and distributed with its permission (see NOTICE.md).
"""
from __future__ import annotations

import argparse
import json
import re
from functools import lru_cache

from config import CONFIG, load_yaml

ATTACK = CONFIG / "cyber" / "attack.json"
ATTACK_URL = "https://raw.githubusercontent.com/mitre-attack/attack-stix-data/master/enterprise-attack/enterprise-attack.json"
WHAT = re.compile(r" (?:Ransomware|Stealer|Malware|Backdoor|Botnet|Loader|Group|Gang|Trojan)$")
KINDS = {"group": "Group", "ransomware": "Ransomware", "malware": "Malware", "tool": "Tool", "service": "Criminal service"}


def update() -> str:
    """Write attack.json from MITRE's own data: names, aliases, kind and page of every current entry."""
    import requests
    objects = requests.get(ATTACK_URL, timeout=300).json()["objects"]
    version = next((o.get("x_mitre_version") for o in objects if o["type"] == "x-mitre-collection"), "?")
    kinds = {"intrusion-set": "group", "malware": "malware", "tool": "tool"}
    out = []
    for o in objects:
        if o["type"] not in kinds or o.get("revoked") or o.get("x_mitre_deprecated"):
            continue
        ref = next((r for r in o["external_references"] if r["source_name"] == "mitre-attack"), None)
        if ref:
            also = [a for a in o.get("aliases") or o.get("x_mitre_aliases") or [] if a != o["name"]]
            out.append({"id": ref["external_id"], "kind": kinds[o["type"]], "name": o["name"]} | ({"also": also} if also else {}))
    out.sort(key=lambda e: e["id"])
    head = json.dumps({"about": "Groups, malware and tools of MITRE ATT&CK Enterprise. Written by pipeline/actors.py --update; don't edit. "
                                "(c) The MITRE Corporation. Reproduced and distributed with the permission of The MITRE Corporation.",
                       "version": version}, ensure_ascii=False)[:-1]
    ATTACK.write_text(head + ', "entries": [\n' + ",\n".join(json.dumps(e, ensure_ascii=False) for e in out) + "\n]}\n", encoding="utf-8")
    return f"ATT&CK {version}: {len(out)} names written to {ATTACK.relative_to(CONFIG.parent)}"


class Names:
    """Every known name, ready to be found in a text."""

    def __init__(self, entries: list[dict], cfg: dict):
        self.everyday = {n.lower() for n in cfg.get("everyday") or []}
        ignore = {n.lower() for n in cfg.get("ignore") or []}
        self.patterns = [(re.compile(p["regex"]), p["kind"]) for p in cfg.get("patterns") or []]
        def any_of(key):
            return "(?:" + "|".join(re.escape(w) for w in cfg.get(key) or ["ransomware"]) + ")"
        self.after = re.compile(rf"(?:['’]s)?\W{{1,3}}(?:[\w-]+\W{{1,2}})?{any_of('context_after')}(?!\w)", re.I)
        self.before = re.compile(rf"(?<!\w){any_of('context_before')}\W{{1,3}}$", re.I)
        self.entry: dict[str, dict] = {}                         # a name as written -> its entry
        for e in [*entries, *(cfg.get("extra") or [])]:          # ATT&CK's name wins where both have one
            for name in [e["name"], *(e.get("also") or [])]:
                name = str(name)
                for form in (name, WHAT.sub(lambda m: m.group(0).lower(), name)):       # "Medusa Ransomware", "Medusa ransomware"
                    if name.lower() not in ignore and len(name) > 2 and form not in self.entry:
                        self.entry[form] = e
        names = sorted(self.entry, key=len, reverse=True)        # longest first: "Lazarus Group" before "Lazarus"
        self.pattern = re.compile(r"(?<![\w-])(?:" + "|".join(re.escape(n) for n in names) + r")(?![\w-])") if names else None

    def find(self, text: str) -> list[dict]:
        """The groups and malware a text names, each once, in the order they appear: [{"name", "kind", "id"?}]."""
        hits, taken = [], []
        for m in self.pattern.finditer(text or "") if self.pattern else ():
            name = m.group(0)
            if name.lower() in self.everyday or (len(name) <= 4 and not re.search(r"\d", name)):
                if not (self.after.match(text, m.end()) or self.before.search(text[max(0, m.start() - 20):m.start()])):
                    continue
            hits.append((m.start(), self.entry[name]))
            taken.append(m.span())
        for rx, kind in self.patterns:
            for m in rx.finditer(text or ""):
                if not any(a < m.end() and m.start() < b for a, b in taken):
                    hits.append((m.start(), {"name": m.group(0), "kind": kind}))
        out = {}
        for _, e in sorted(hits, key=lambda h: h[0]):
            out.setdefault(e["name"], {k: e[k] for k in ("name", "kind", "id") if e.get(k)})
        return list(out.values())


def page_of(entry: dict) -> str | None:
    """An entry's page on attack.mitre.org, if ATT&CK has one."""
    aid = entry.get("id")
    return f"https://attack.mitre.org/{'groups' if aid.startswith('G') else 'software'}/{aid}" if aid else None


@lru_cache(maxsize=1)
def load() -> Names:
    path = CONFIG / "cyber" / "actors.yaml"
    entries = json.loads(ATTACK.read_text(encoding="utf-8"))["entries"] if ATTACK.exists() else []
    return Names(entries, load_yaml(path) if path.exists() else {})


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Find the names of threat groups and malware in a text.")
    ap.add_argument("text", nargs="*")
    ap.add_argument("--update", action="store_true", help="refresh config/cyber/attack.json from MITRE ATT&CK")
    a = ap.parse_args()
    if a.update:
        print(update())
    for t in a.text:
        for e in load().find(t):
            print(f"  {e['name']}  ({KINDS[e['kind']]}{', ' + page_of(e) if page_of(e) else ''})")
