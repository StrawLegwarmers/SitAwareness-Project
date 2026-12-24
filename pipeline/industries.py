"""
industries.py - pick out the items that concern one industry (aviation...), from every source.

Plain keyword matching, configured in config/cyber/industries.yaml. No AI.
  topic words   : "is this about the industry?"
  concern words : "is it a security / safety / disruption issue?"
  exclude       : phrases that look like a match but aren't ("aircraft carrier")
Cyber news/research only needs a topic word anywhere (it's already about security), or in the
headline for broad industries (cyber_headline: true).
Everything else needs a topic word IN THE HEADLINE plus a concern word: matching summaries too
pulls in stories that only mention the industry in passing.
"""
from __future__ import annotations

import re

from config import CONFIG, load_yaml


def load_industries(site: str) -> list[dict]:
    """The industries, each with the shared concern words, exclusions and cyber words added."""
    path = CONFIG / site / "industries.yaml"
    if not path.exists():
        return []
    data = load_yaml(path)
    shared = data.get("concern") or []
    out = []
    for ind in data.get("industries") or []:
        ind = dict(ind)
        ind["concern"] = list(ind.get("concern") or shared) + list(ind.get("also_concern") or [])
        ind["exclude"] = list(ind.get("exclude") or []) + list(data.get("exclude") or [])
        ind["cyber"], ind["not_cyber"] = data.get("cyber") or [], data.get("not_cyber") or []
        out.append(ind)
    return out


def matcher(words: list[str]):
    """
    One regex for a word list. ALL-CAPS words (FAA) match only in capitals; the rest ignore case.
    "hack*" matches every word that starts with it (hacker, hacked).
    """
    def group(some):
        some = sorted((str(w) for w in some), key=len, reverse=True)
        return "(?:" + "|".join(re.escape(w[:-1]) + r"[\w'’-]*" if w.endswith("*") else re.escape(w) for w in some) + ")"
    caps = [w for w in words if str(w).isupper()]
    other = [w for w in words if not str(w).isupper()]
    parts = []
    if other:
        parts.append(re.compile(r"(?i)(?<![\w-])" + group(other) + r"(?![\w-])"))
    if caps:
        parts.append(re.compile(r"(?<![\w-])" + group(caps) + r"(?![\w-])"))
    return lambda text: next((m.group(0) for p in parts for m in [p.search(text or "")] if m), None)


def load_topics(site: str) -> tuple[list[dict], list[str]]:
    """A site's topics (config/<site>/topics.yaml), and the words that make a headline a security one."""
    path = CONFIG / site / "topics.yaml"
    data = load_yaml(path) if path.exists() else {}
    return data.get("topics") or [], data.get("security") or []


class Industry:
    def __init__(self, cfg: dict):
        self.id, self.name = cfg["id"], cfg["name"]
        self.topic = matcher(cfg.get("topic", []))
        self.concern = matcher(cfg.get("concern", []))
        self.exclude, self.cyber, self.not_cyber = (
            matcher(cfg[k]) if cfg.get(k) else (lambda t: None) for k in ("exclude", "cyber", "not_cyber"))
        self.cyber_headline = bool(cfg.get("cyber_headline"))   # broad industries

    def matches(self, title: str, summary: str, already_security: bool) -> bool:
        """already_security = the item comes from a cyber news / research source."""
        head = self.exclude_phrases(title or "")
        text = f"{head} {self.exclude_phrases(summary or '')}"
        if already_security:
            return bool(self.topic(head if self.cyber_headline else text))
        return bool(self.topic(head)) and bool(self.concern(text))

    def is_cyber(self, title: str) -> bool:
        """Is this headline of a general outlet about a cyber incident?"""
        return bool(self.cyber(without(self.not_cyber, title or "")))

    def exclude_phrases(self, text: str) -> str:
        """Remove excluded phrases before matching, so 'aircraft carrier' doesn't count as 'aircraft'."""
        return without(self.exclude, text)


def without(phrases, text: str) -> str:
    """The text with every match of these phrases (a matcher) taken out."""
    while (m := phrases(text)):
        text = text.replace(m, " ")
    return text
