"""
cluster.py - group headlines about the same event BEFORE the AI sees them. No AI.

Usage:
  python pipeline/cluster.py --site geo          # cluster the last 24 hours and print the biggest groups
  python pipeline/cluster.py --site geo --hours 48 --show 60

Why: asking the AI to find the stories in 1,000 headlines at once means it finds 10 or 20 and
misses the rest. Measured on one day of English headlines: 142 events reported by 2+ outlets,
68 by 3+, 25 by 5+, while the AI tracked about 30. So code does the grouping (cheap, complete,
repeatable) and the AI only checks each small group and writes the reports.

How two headlines are compared:
  - their rare words count, common words don't. "Abu Dhabi", "trilateral", "Hegseth" are rare
    in a day's news; "says", "new", "government" are everywhere. Rarity is measured on the
    batch itself (inverse document frequency, IDF).
  - a word that is common IN ITS OWN LANGUAGE never counts, however rare it looks across all
    languages: the little words of each language are listed below, and in a language with
    enough headlines, a word in more than 12% of them is treated as common too. Otherwise two
    unrelated Bulgarian headlines would "match" on the Bulgarian for "after" and "over".
  - two headlines are about the same event when they share at least 3 rare words worth at
    least 16 points together (or 20 points without a shared name) (the summary's words count half), and at least one of those words
    is a NAME (capitalised inside a headline). Without that, "Gunmen attack leaves one dead" and
    "Airstrike on hospital leaves six dead" would match on their common words alone.
  - if both name countries and none in common, they are never the same event.
Each new headline joins the most similar group, or starts its own.

Rarity is measured on a BACKGROUND of a site's latest headlines (narratives.py), not only on the
headlines being grouped: the thresholds below were tuned on a day of about 6,000, and on a site with
200 headlines a day no two of them could ever score enough.


WHICH TRACKED STORY A GROUP CONTINUES is a second question, with its own test (similarity, Stories).
A story is compared by its CORE: its wider-story name and the headlines it STARTED with, never its
newest ones. Until December 2026 the newest 12 headlines decided, and that is how stories drifted:
one misfiled article became a "newest headline" that attracted the next, until a US army bomb
disposal story held an ankle-monitor trial. The fit is how alike their rare words are (cosine
similarity) once the strongest shared word is taken away: one name in common, however rare, never
makes a match. Judged by hand on 884 cases (pipeline/evaluate_continuations.py):
    0.20 and up    93% right    accepted (FIT_SURE)
    0.07 to 0.20   56% right    the AI is asked; if it can't be, code accepts from 0.14 (FIT_MIN)
    under 0.07     10% right    refused

A site can name its EVERYDAY WORDS (everyday_words in site.yaml): words that say what kind of event it
is, not which one. Security headlines are written to a pattern ("Critical X Flaw Could Let Attackers
Execute Code Remotely"), and six such words together outweighed the one that matters, X: 27 different
vulnerabilities were filed under one Apache flaw. Here they count a quarter (EVERYDAY_WEIGHT), and are
never all that a group and a story share. On 334 judged Cyber cases, what the rule accepts by itself
went from 67% right to 97%. The Geopolitical site has none: the same idea changed nothing there. Within
one day the same words do belong together (44 of 45 groups they held together were one event), so
grouping counts them in full.
"""
from __future__ import annotations

import argparse
import copy
import math
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from functools import lru_cache

import countries as gazetteer
import guardrails
import tiers
from config import CONFIG, load_site

# Tuned on a labelled day (pipeline/evaluate_grouping.py, tests/data/grouping_day.json.gz):
# precision 0.968, recall 0.563 (the earlier 14/24 scored 0.957 and 0.561). Lower scores grouped
# more but mixed in unrelated look-alikes (separate drone strikes, two budgets); RARE between 1.5
# and 2.5 and MIN_SHARED 2 or 3 made no difference.
RARE = 2.0          # a word must be at least this rare (IDF) to count
MIN_SHARED = 3      # rare title words two headlines must share...
MIN_SCORE = 16.0    # ...worth at least this much together, one of them a name
STRONG = 20.0       # ...or this much, names or not (headlines in Title Case, scripts without capitals)
SUMMARY_WEIGHT = 0.5
EVERYDAY_WEIGHT = 0.25    # what an everyday word counts in a story's fit (a half separated right from wrong less well)
LANG_COMMON = 0.12  # in a language with LANG_MIN_DOCS+ headlines, a word in this share of them is common
LANG_MIN_DOCS = 150
# Does this headline back that one as a title? (lead_headline): looser than grouping, since outlets word things
# differently, but the shared name must be DISTINCTIVE: not a country or capital (countries.yaml), and not in
# more than 2% of the headlines (Trump, Gaza).
RELATED_SHARED, RELATED_SCORE = 2, 9.0
DISTINCT_SHARE = 0.02

# Does this group continue that story? (see "WHICH TRACKED STORY" above)
CORE_HEADS = 8      # headlines a story started with that make up its core (6 to 12 made no difference)
FIT_SURE = 0.20     # this similar to the core: it continues the story
FIT_MIN = 0.14      # without the AI's answer, this decides
FIT_ASK = 0.07      # less than this: a different story, not worth asking about
FIT_MERGE = 0.30    # two stories this similar are the same one (21 of 22 judged merges, the other arguable)

# Little words of the other languages in the feeds. Without them, "los" or "след" look "rare" on a
# day when most headlines are in English, and unrelated headlines in that language match.
# Words of one or two letters are ignored anyway. Written normally; accents are removed on loading.
_STOP_OTHER = """
los las del por para con una uno unos unas que mas sus sin sobre entre tras como desde hasta este esta estos
hoy año años día días vivo directo así fue ser son están tiene dice según ante pero muy contra durante cuando
donde porque aunque también solo todo todos toda todas otro otra otros nuevo nueva nuevos puede pueden hace
hacer tienen hay era será han esto eso ese esa aquí minuto última hora fotos foto video videos
dos das nos nas pelo pela com uma sem após até mais seu sua seus suas hoje diz dizem não são tem veja quando
onde também pode podem foi isso isto muito novo nova vai vão
des les une sur par pour avec dans aux ses est sont pas plus après avant selon comme cette ces leur leurs ont
fait faire tout tous toute nouveau nouvelle deux trois depuis sans sous chez aussi encore direct
der die das den dem des und mit von für auf aus bei nach nicht ist sind ein eine einen einem einer vor über wie
bis diese dieser dieses jetzt sie wir ihr auch noch nur schon wird werden wurde wurden hat haben hatte kann soll
muss gegen unter zwischen durch ohne neue neuer neues mehr alle beim zum zur vom ins seit wegen dass oder aber
als wenn was wer
gli della dello delle dei degli nel nella nei sul sulla che sono dopo tra fra anche più ancora senza sotto
sopra ecco
van het een met voor niet zijn naar ook dit bij dat moet maar uit als onder aan kan jij door nog wel meer geen
over tegen worden wordt werd heeft hebben deze nieuwe live
och att det som med för till har inte mot efter ett den var när från ska vill mer alla nya nytt blir blev hade
kommer
się nie jest dla jak przed chce oraz ale czy tak już jego jej ich przez pod nad bez który która które był była
było będą będzie może trzeba tylko nowy nowa nowe teraz kiedy gdzie jako albo lub tym tego temu
заявил заявила заявили рассказал рассказала сообщил сообщила сообщили который которые которая которого после
также может могут будет были было была этот этом этого эти чтобы когда где почему как так только уже еще ещё
все всех его ее её их них для при над под без про через против около между года году лет новый новые новая
стало стал стала назвал назвала время
та що які який яка після також буде цей ця ці щоб коли чому лише вже всі її їх під проти заявив повідомив розповів
след към срещу още вече само като това тази този тези които който която което най ще има няма беше били бил
била заради защото според каза заяви нов нова нови година години днес
ovo evo samo sta šta koji koja koje sam kako nije još već biti bio bila bilo bili zbog nakon prije posle poslije
tokom između ispred iza kod više novi novo danas sutra jučer juče ali ili kao što sve svi ima nema može treba
rekao rekla kazao kazala izjavio izjavila
ово ево само шта који која које сам како није још већ бити био била било били због након пре после током између
код више нови нова ново данас али или као што све сви има нема може треба рекао рекла изјавио
ile için gibi kadar sonra önce daha olan oldu olarak olacak yeni bir iki üç ve veya ama ancak çok her hem ise
dedi açıklama açıkladı son dakika bugün
على الى إلى بعد قبل في من عن مع هذا هذه التي الذي الذين كان كانت يكون حول خلال بين ضد منذ حتى لدى عند أن إن
لا ما لم لن قد كل بعض غير أكثر اليوم عاجل فيديو بالفيديو بالصور
мен және үшін бойынша туралы жаңа кейін дейін бұл осы сол деп болды болады
dhe për nga një që pas para mbi nën janë është ishte kanë këtë kjo këto ata ato por edhe vetëm tani sot
kun jos mutta myös nyt vain viela vielä kanssa jälkeen ennen mukaan uusi uuden ovat oli olivat
video videos photos watch breaking update updates exclusive latest
how why says said say tells told could would will may might must get gets got make makes made
"""
STOP_OTHER = {guardrails.plain(w) for w in _STOP_OTHER.split()}


def tokens(text: str) -> set[str]:
    """Words of any language, lower case, accents removed, roughly stemmed. Short and common words dropped."""
    out = set()
    for w in re.findall(r"\w[\w'’\-]+", guardrails.plain(text or "")):
        w = re.sub(r"['’]s$", "", w).strip("-'’")
        if len(w) > 2 and w not in guardrails.STOPWORDS and w not in STOP_OTHER and not w.isdigit():
            out.add(guardrails.stem(w))
    return out


def names(text: str) -> set[str]:
    """
    Tokens of the words written with a capital inside a headline: places, people, organisations.
    The first word counts only if it is a known name (countries.yaml, entities.yaml), since every
    headline starts with a capital. In scripts without capitals (Arabic, Chinese...) every word counts.
    """
    out, first = set(), True
    g = gazetteer.load("geo")
    for m in re.finditer(r"\w[\w'’\-]+", text or ""):
        w = m.group(0)
        if not first and (w[0].isupper() or not w[0].isalpha() or w[0].lower() == w[0].upper()):
            out |= tokens(w)
        elif first and g and g.lookup(w):    # a first word that is a known place, person or company
            out |= tokens(w)
        first = False if w[0].isalpha() or w[0].isdigit() else first
        if text[max(0, m.start() - 2):m.start()].strip() in (":", "|", "-", "–"):
            out |= tokens(w)                 # "Spain: General strike": after a colon, still a name
    return out


class Index:
    """Rarity (IDF) of every word in a batch of articles, the words common in each language, and the site's everyday words."""

    def __init__(self, docs: list[set[str]], langs: list[str | None] | None = None, everyday: set[str] | frozenset = frozenset()):
        n = max(len(docs), 1)
        self.everyday = everyday
        df = Counter(w for d in docs for w in d)
        self.idf = {w: math.log(n / (1 + k)) for w, k in df.items()}
        self.unknown = math.log(n)          # a word never seen in the batch is as rare as it gets
        # a distinctive name is in at most 2% of the headlines (or 2 headlines in a small run)
        self.distinct_idf = math.log(n / (1 + max(2, DISTINCT_SHARE * n)))
        self.common: dict[str, set[str]] = {}
        by_lang: dict[str, list[set[str]]] = defaultdict(list)
        for d, lang in zip(docs, langs or []):
            by_lang[lang or "en"].append(d)
        for lang, ds in by_lang.items():
            if len(ds) >= LANG_MIN_DOCS:
                dfl = Counter(w for d in ds for w in d)
                self.common[lang] = {w for w, k in dfl.items() if k >= LANG_COMMON * len(ds)}
        self.known: dict[tuple, tuple] = {}       # features() of headlines already read (each is compared many times)

    def worth(self, w: str) -> float:
        """What a word counts in a story's fit: its rarity, or a quarter of it for an everyday word."""
        return self.idf.get(w, self.unknown) * (EVERYDAY_WEIGHT if w in self.everyday else 1)

    def across_days(self) -> "Index":
        """The same index for grouping articles that are days or weeks apart, where everyday words tie flaws together."""
        other = copy.copy(self)
        other.idf = {w: self.worth(w) for w in self.idf} | {w: self.unknown * EVERYDAY_WEIGHT for w in self.everyday if w not in self.idf}
        other.known = {}
        return other

    def rare(self, words: set[str], lang: str | None = None) -> set[str]:
        common = self.common.get(lang or "en", set())
        return {w for w in words if self.idf.get(w, self.unknown) > RARE and w not in common}

    def score(self, a_title: set[str], b: set[str], a_summary: set[str] = frozenset()) -> tuple[float, int]:
        """(points, shared title words) between one article's words and a group's words."""
        shared = a_title & b
        pts = sum(self.idf.get(w, self.unknown) for w in shared)
        pts += SUMMARY_WEIGHT * sum(self.idf.get(w, self.unknown) for w in (a_summary - a_title) & b)
        return pts, len(shared)

    def passes(self, a: set[str], a_names: set[str], b: set[str], b_names: set[str],
               a_summary: set[str] = frozenset(), min_shared: int | None = None, min_score: float | None = None,
               distinct: bool = False) -> float:
        """
        The grouping test. Returns the points if it passes, else 0.
        distinct=True: the shared name must be distinctive (see DISTINCT_SHARE), for story continuations.
        """
        min_shared = MIN_SHARED if min_shared is None else min_shared     # read now, so the evaluation can tune them
        min_score = MIN_SCORE if min_score is None else min_score
        pts, shared = self.score(a, b, a_summary)
        if shared < min_shared or pts < min_score:
            return 0.0
        common_names = (a & b) & (a_names | b_names)
        if distinct:
            common_names = {w for w in common_names
                            if w not in place_tokens() and w not in self.everyday and self.idf.get(w, self.unknown) >= self.distinct_idf}
        if pts >= STRONG or common_names:
            return pts
        return 0.0


_PLACES: set[str] | None = None


def place_tokens() -> set[str]:
    """Word tokens of every country, demonym and capital in countries.yaml and country_names.yaml."""
    global _PLACES
    if _PLACES is None:
        g = gazetteer.load("geo")
        _PLACES = {w for t in (g.country_terms if g else ()) for w in tokens(t.rstrip("*"))}
    return _PLACES


def _countries(g, text: str) -> set[str]:
    return {c for c, w in g.find(text).items() if w >= 0.5} if g else set()


@lru_cache(maxsize=None)
def everyday_words(site: str | None) -> frozenset[str]:
    """The site's everyday words (site.yaml), as headlines are read."""
    words = load_site(site).get("everyday_words") if site and (CONFIG / site / "site.yaml").exists() else None
    return frozenset(w for x in words or [] for w in tokens(str(x)))


def index_for(articles: list[dict], site: str | None = None) -> Index:
    """Word rarity measured on these articles (headline and start of summary), for this site."""
    return Index([tokens(a["title"]) | tokens((a.get("summary") or "")[:300]) for a in articles],
                 [a.get("lang") for a in articles], everyday_words(site))


def features(idx: Index, title: str, lang: str | None = None) -> tuple[set[str], set[str]]:
    """(rare words, rare names) of one headline. Remembered: don't change the sets it returns."""
    hit = idx.known.get((title, lang))
    if hit is None:
        t = idx.rare(tokens(title), lang)
        hit = idx.known[(title, lang)] = (t, names(title) & t)
    return hit


def cluster(articles: list[dict], site: str = "geo", idx: Index | None = None) -> list[list[dict]]:
    """
    Groups of articles, biggest first. Every article ends up in exactly one group (often alone).
    Articles are dicts with at least 'title'; 'summary', 'published' and 'lang' are used when present.
    """
    g = gazetteer.load(site)
    arts = sorted(articles, key=lambda a: a.get("published") or "")
    idx = idx or index_for(arts, site)
    groups: list[dict] = []
    by_word: dict[str, set[int]] = {}         # word -> groups that match on it (so we only compare those)
    for a in arts:
        t, nm = features(idx, a["title"], a.get("lang"))
        s = idx.rare(tokens((a.get("summary") or "")[:300]), a.get("lang"))
        where = _countries(g, a["title"])
        best, best_pts = None, 0.0
        near = Counter(i for w in t for i in by_word.get(w, ()))
        for i, k in sorted(near.items()):          # in a fixed order, so a tie always goes the same way
            if k < MIN_SHARED:
                continue
            grp = groups[i]
            if where and grp["countries"] and not where & grp["countries"]:
                continue
            pts = idx.passes(t, nm, grp["match"], grp["names"], s)
            if pts > best_pts:
                best, best_pts = grp, pts
        if best is None:
            groups.append({"i": len(groups), "items": [a], "lead": t, "seen": Counter(t), "match": set(t),
                           "countries": set(where), "lead_countries": set(where), "where": Counter(where),
                           "names": set(nm)})
            for w in t:
                by_word.setdefault(w, set()).add(len(groups) - 1)
            continue
        best["items"].append(a)
        best["seen"].update(t)
        best["where"].update(where)
        best["names"] |= nm
        # A group is matched on its first headline's words plus words that several of its headlines
        # share (2, or 15% of a big group): it can't drift away from its event one loose match at a
        # time. Same for countries: the group's countries are those in its first headline or in a
        # quarter of its headlines.
        n = len(best["items"])
        best["match"] = best["lead"] | {w for w, k in best["seen"].items() if k >= max(2, math.ceil(0.15 * n))}
        best["countries"] = best["lead_countries"] | {c for c, k in best["where"].items() if k >= max(2, n / 4)}
        for w in best["match"]:
            by_word.setdefault(w, set()).add(best["i"])
    out = [grp["items"] for grp in groups]
    out.sort(key=lambda items: (-len({publisher_of(a) for a in items}), -len(items)))
    return out


def close(idx: Index, a: dict, b: dict) -> bool:
    """Do two articles pass the grouping test directly (not via a group)? Used before code adds an article to a story."""
    return idx.passes(*features(idx, a["title"], a.get("lang")), *features(idx, b["title"], b.get("lang"))) > 0


# ── Does this belong to that story? ───────────────────────────────────────────

def founding(story: dict) -> list[dict]:
    """The articles a story started with: the first CORE_HEADS of those collected on the day it was first seen."""
    first = [a for a in story.get("articles", []) if (a.get("added") or "") <= story.get("first_seen", "")]
    return sorted(first, key=lambda a: a.get("published") or "")[:CORE_HEADS]


def vector(idx: Index, texts: list[tuple[str, str | None]], name: str | None = None) -> dict[str, float]:
    """
    Headlines [(text, language)] as weighted words: how many of them use a word, times how rare it is,
    scaled so that two vectors can be compared whatever their size. A story's `name` counts as much as
    all of its headlines together: it says what the story is about.
    """
    seen = Counter(w for t, lang in texts for w in features(idx, t, lang)[0])
    for w in features(idx, name, "en")[0] if name else ():
        seen[w] += max(1, len(texts))
    v = {w: k * idx.worth(w) for w, k in seen.items()}
    size = math.sqrt(sum(x * x for x in v.values()))
    return {w: x / size for w, x in v.items()} if size else {}


def similarity(a: dict[str, float], b: dict[str, float]) -> float:
    """
    How alike two vectors are, 0 to 1, leaving out the strongest word they share. "Kushner" alone made
    his warning to Israel a chapter of a prisoner swap; a real follow-up shares more than one name.
    """
    if len(b) < len(a):
        a, b = b, a
    parts = [x * b[w] for w, x in a.items() if w in b]
    return sum(parts) - max(parts) if parts else 0.0


def alike(vectors: dict[str, dict[str, float]], at_least: float) -> list[tuple[float, str, str]]:
    """
    Every pair of these vectors that is at least this similar, most alike first: [(similarity, id, id)].
    Only pairs that share a word are ever compared, so 1,500 stories take a second, not a minute.
    """
    by_word: dict[str, list[tuple[str, float]]] = defaultdict(list)
    for key, v in vectors.items():
        for w, x in v.items():
            by_word[w].append((key, x))
    total: dict[tuple[str, str], float] = defaultdict(float)
    strongest: dict[tuple[str, str], float] = defaultdict(float)
    for holders in by_word.values():
        for i, (a, x) in enumerate(holders):
            for b, y in holders[i + 1:]:
                part = x * y
                total[(a, b)] += part
                if part > strongest[(a, b)]:
                    strongest[(a, b)] = part
    found = ((f - strongest[pair], *pair) for pair, f in total.items() if f - strongest[pair] >= at_least)
    return sorted(found, key=lambda p: (-p[0], p[1], p[2]))


def core(idx: Index, story: dict) -> dict[str, float]:
    """What a story is about: its wider-story name and the headlines it started with."""
    return vector(idx, [(a["title"], a.get("lang")) for a in founding(story)], story.get("label") or story["title"])


class Stories:
    """
    Tracked stories, ready to be compared with today's groups by their cores. match() finds the best
    fit, fit() measures one story. Never a match when both name countries and none in common, or when all
    they share is a country or everyday words: every story about Poland "fits" every other.
    """

    def __init__(self, stories: list[dict], idx: Index, site: str = "geo"):
        self.idx, self.g = idx, gazetteer.load(site)
        self.items: dict[str, tuple[dict, dict, set]] = {}      # story id -> (story, core, its countries)
        self.by_word: dict[str, set[str]] = defaultdict(set)      # word -> ids of the stories whose core has it
        for n in stories:
            self.add(n)

    def add(self, n: dict):
        v = core(self.idx, n)
        where = set().union(*(_countries(self.g, t) for t in [n.get("label") or n["title"], *(a["title"] for a in founding(n))]))
        self.items[n["id"]] = (n, v, where)
        for w in v:
            self.by_word[w].add(n["id"])

    def clash(self, a: str, b: str) -> bool:
        """Do two tracked stories name countries, and none in common?"""
        ca, cb = self.items[a][2], self.items[b][2]
        return bool(ca and cb and not ca & cb)

    def _group(self, items: list[dict]) -> tuple[dict, set]:
        some = items[:CORE_HEADS]
        return (vector(self.idx, [(a["title"], a.get("lang")) for a in some]),
                set().union(*(_countries(self.g, a["title"]) for a in some)) if some else set())

    def _fit(self, group: dict, where: set, sid: str) -> float:
        _, story, countries = self.items[sid]
        if where and countries and not where & countries:
            return 0.0
        if not any(w in story for w in group if w not in place_tokens() and w not in self.idx.everyday):
            return 0.0
        return similarity(group, story)

    def fit(self, items: list[dict], sid: str) -> float:
        """How well these articles fit one tracked story, 0 to 1."""
        return self._fit(*self._group(items), sid) if sid in self.items else 0.0

    def match(self, items: list[dict]) -> tuple[dict | None, float]:
        """(the tracked story these articles fit best, how well), or (None, 0.0) when none reaches FIT_ASK."""
        group, where = self._group(items)
        best, best_fit = None, 0.0
        for sid in sorted({sid for w in group for sid in self.by_word.get(w, ())}):     # in a fixed order: ties are stable
            f = self._fit(group, where, sid)
            if f > best_fit:
                best, best_fit = sid, f
        return (self.items[best][0], best_fit) if best is not None and best_fit >= FIT_ASK else (None, 0.0)


def fit(idx: Index, articles: list[dict], story: dict, site: str = "geo") -> float:
    """How well these articles fit one story, 0 to 1 (for one-off questions; Stories is quicker for many)."""
    return Stories([story], idx, site).fit(articles, story["id"])


# ── Titles ────────────────────────────────────────────────────────────────────

# Headlines that make poor titles: live blogs, explainers, questions, replays, podcasts, video pages.
NOT_A_TITLE = re.compile(r"\b(live|live updates|as it happened|what we know|what to know|explained|explainer|"
                         r"podcast|newsletter|watch|replay|video|photos|in pictures|opinion|analysis|editorial|"
                         r"fact.?check|quiz|cartoon|recap|round-?up|at a glance)\b|\?\s*$", re.I)
# What an agency puts in front of a headline: "(URGENT) ...", "(2nd LEAD) ...", "BREAKING: ...", "UPDATE 2-..."
WIRE_TAG = re.compile(r"^\s*(?:\((?:urgent|lead|\d\w\w lead|yonhap[^)]*)\)|"
                      r"(?:breaking(?: news)?|exclusive|urgent|just in|alert|update(?:\s*\d+)?)\s*[:|–-])\s*", re.I)
LEAD_MIN_ARTICLES = 3   # a day needs this many articles in a story before a headline can become its title
LEAD_SUPPORT = 0.4      # ...and the headline must match this share of the day's other outlets (at least 2)
LEAD_NEAR = 0.8        # a higher tier's headline wins if it matches at least this share of what the best one matches
NAME_SUPPORT = 0.25     # a wider-story name is shown while it fits this share of the day's headlines
NAME_COUNTRIES = 5      # ...and from this many headlines on, while the countries it names are among theirs


def headline_text(a: dict) -> str:
    """A headline as a title: without the agency's tag in front ("(URGENT) ", "BREAKING: ")."""
    text = WIRE_TAG.sub("", a["title"]).strip()
    return text[:1].upper() + text[1:] if text else a["title"]


def title_candidates(articles: list[dict]) -> list[dict]:
    """English headlines that would make a proper title; state media's only when there is nothing else."""
    good = [a for a in articles if (a.get("lang") or "en") == "en" and not NOT_A_TITLE.search(a["title"])
            and 20 <= len(a["title"]) <= 150]
    return [a for a in good if a.get("type") != "state-media"] or good


def lead_headline(idx: Index, articles: list[dict], site: str = "geo") -> tuple[dict | None, int, int]:
    """
    The real headline that best represents these articles (one day of a story's coverage): the
    English headline that matches the most OTHER outlets' headlines (pair_related). Among those that
    match nearly as many (LEAD_NEAR), the highest source tier's (tiers.py), then the one that matches most,
    then the one closest to a normal headline length. A state
    outlet's headline is used only when no other outlet's headline qualifies.
    Returns (article or None, outlets backing it, outlets that could). None when the day has fewer
    than LEAD_MIN_ARTICLES articles, or no headline is backed by LEAD_SUPPORT of the other outlets:
    a one-off headline (an unrelated article filed under the story) can never become its title.
    """
    if len(articles) < LEAD_MIN_ARTICLES:
        return None, 0, 0
    g = gazetteer.load(site)
    pubs = {publisher_of(a) for a in articles}
    candidates = title_candidates(articles)
    scored = []
    for a in candidates:
        backing = {publisher_of(b) for b in articles if b is not a and publisher_of(b) != publisher_of(a)
                   and pair_related(idx, a, b, g)}
        scored.append((len(backing), a))
    others = len(pubs) - 1
    need = max(2, math.ceil(others * LEAD_SUPPORT))
    top = max((k for k, _ in scored), default=0)
    near = [(k, a) for k, a in scored if k >= max(min(need, top), top * LEAD_NEAR)]
    best_backing, best = max(near, key=lambda x: (-tiers.of_article(x[1]), x[0], -abs(len(x[1]["title"]) - 80), x[1]["title"]), default=(0, None))
    return (best if best is not None and best_backing >= need else None), best_backing, others


def story_support(idx: Index, text: str, articles: list[dict], site: str = "geo") -> float | None:
    """
    Share of a story's English headlines that `text` fits: they share a rare word that isn't a
    place ("Fairford", "talks", "outage"), and their countries don't clash. A shared country alone
    doesn't count: every name for a Polish story "fits" a Polish headline. Used to check a proposed
    wider-story name: it must fit most of the story, not one day of it. None with fewer than 3.
    """
    english = [a for a in articles if (a.get("lang") or "en") == "en"]
    if len(english) < 3:
        return None
    g = gazetteer.load(site)
    words = idx.rare(tokens(text), "en") - place_tokens() - idx.everyday
    where = _countries(g, text)

    def fits(a):
        theirs = _countries(g, a["title"])
        return not (where and theirs and not where & theirs) and bool(words & idx.rare(tokens(a["title"]), "en"))
    return sum(1 for a in english if fits(a)) / len(english)


def fitting_headline(idx: Index, story: dict, articles: list[dict]) -> dict | None:
    """
    For a day too thin for lead_headline: the headline closest to what the story is about and to the
    day's other headlines. None when no usable one shares anything with either.
    """
    aim = [core(idx, story), vector(idx, [(a["title"], a.get("lang")) for a in articles]) if len(articles) > 1 else {}]
    best, best_key = None, None
    for a in title_candidates(articles):
        v = vector(idx, [(a["title"], a.get("lang"))])
        key = (round(sum(similarity(v, x) for x in aim), 1), -tiers.of_article(a), a.get("published") or "", a["title"])
        if key[0] > 0 and (best_key is None or key > best_key):
            best, best_key = a, key
    return best


def name_fits(idx: Index, name: str, headlines: list[tuple[str, str | None]], site: str = "geo") -> bool:
    """
    Is this wider-story name still worth showing above these headlines? A NAME_SUPPORT share of them
    must have a rare word of it that isn't a place, and with NAME_COUNTRIES headlines or more, each country
    it names must be in one of them ("Ukraine and Nigeria armed attacks" stood above 33 headlines about
    Ukraine). A name that says nothing about today's news misleads more than it helps, so the website then
    shows the headline alone.
    """
    if len(headlines) >= NAME_COUNTRIES:
        g = gazetteer.load(site)
        if _countries(g, name) - set().union(*(_countries(g, t) for t, _ in headlines)):
            return False
    words = features(idx, name, "en")[0] - place_tokens() - idx.everyday
    return bool(headlines) and sum(1 for t, lang in headlines if words & features(idx, t, lang)[0]) >= NAME_SUPPORT * len(headlines)


def pair_related(idx: Index, a: dict, b: dict, g=None) -> bool:
    """Two articles plausibly about the same story: the loose test, a distinctive shared name, no country clash."""
    if g:
        ca, cb = _countries(g, a["title"]), _countries(g, b["title"])
        if ca and cb and not ca & cb:
            return False
    return idx.passes(*features(idx, a["title"], a.get("lang")), *features(idx, b["title"], b.get("lang")),
                      min_shared=RELATED_SHARED, min_score=RELATED_SCORE, distinct=True) > 0


def publisher_of(a: dict) -> str:
    return a.get("publisher") or a.get("outlet") or a.get("source") or ""


def _demo(site: str, hours: int, show: int):
    import store
    from narratives import publisher
    conn = store.connect()
    since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM articles WHERE site=? AND published >= ? AND COALESCE(kind, 'news')='news'", (site, since))]
    for r in rows:
        r["publisher"] = publisher(r["outlet"])
    groups = cluster(rows, site)
    pubs = [len({publisher_of(a) for a in grp}) for grp in groups]
    print(f"{len(rows)} news articles in {hours}h -> {len(groups)} groups: "
          f"{sum(p >= 2 for p in pubs)} reported by 2+ outlets, {sum(p >= 3 for p in pubs)} by 3+, {sum(p >= 5 for p in pubs)} by 5+")
    for grp, p in list(zip(groups, pubs))[:show]:
        regions = len({a.get("region") for a in grp})
        print(f"  {p:>3} outlets, {len(grp):>3} articles, {regions} regions | {grp[0]['title'][:95]}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Group headlines about the same event (no AI).")
    ap.add_argument("--site", default="geo")
    ap.add_argument("--hours", type=int, default=24)
    ap.add_argument("--show", type=int, default=40)
    a = ap.parse_args()
    _demo(a.site, a.hours, a.show)
