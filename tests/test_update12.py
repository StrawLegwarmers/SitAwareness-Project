"""Tests for the December 2026 review: each guards against a mistake found on the site between 24 November and 23 December."""
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

import actors
import cluster
import content
import countries
import cyber_data
import evaluate_continuations as judged
import export
import indicators
import llm
import markets_data
import narratives
import normalize
import store
from industries import Industry, load_industries, load_topics

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)


# ── Which story do new articles belong to? ──

@pytest.mark.parametrize("site, least", [("geo", 0.88), ("cyber", 0.93), ("markets", 0.88)])
def test_what_code_accepts_by_itself_is_right_on_every_site(site, least):
    cases = [c for c in judged.load() if judged.SAMPLES[c["from"]] == site and c["verdict"] != "arguable"]
    fits = judged.fits(cases)
    sure = [c["verdict"] == "same" for c, f in zip(cases, fits) if f >= cluster.FIT_SURE]
    refused = [c["verdict"] == "same" for c, f in zip(cases, fits) if f < cluster.FIT_ASK]
    assert len(sure) >= 40 and sum(sure) / len(sure) >= least
    assert sum(refused) / max(1, len(refused)) <= 0.25


def test_two_flaws_with_the_same_kind_of_headline_are_two_stories(art):
    filler = [art(100 + i, t) for i, t in enumerate(["Critical Drupal Flaw Lets Attackers Execute Code", "Hackers Exploit Critical Router Flaw"] +
                                                    [f"Other news number {w}" for w in "alpha beta gamma delta epsilon zeta eta theta".split()] * 12)]
    apache = "Critical Apache Flaw Could Let Unauthenticated Attackers Execute Code Remotely"
    grafana = "Critical Grafana Flaw Could Let Unauthenticated Attackers Execute Code Remotely"
    story = {"id": "s", "title": apache, "label": apache, "first_seen": "2026-12-01", "articles": [art(1, apache, added="2026-12-01")]}
    idx = cluster.index_for(filler + [art(1, apache), art(2, grafana)], "cyber")
    assert cluster.fit(idx, [art(2, grafana)], story, "cyber") == 0
    assert cluster.fit(cluster.index_for(filler + [art(1, apache), art(2, grafana)]), [art(2, grafana)], story, "cyber") > cluster.FIT_SURE


def test_a_story_name_with_a_country_nobody_reported_today_is_not_shown(art):
    heads = [(f"Russia attacks Ukraine power grid, day {i}", "en") for i in range(6)]
    idx = cluster.index_for([art(i, t) for i, (t, _) in enumerate(heads)] + [art(50 + i, f"Something else {i}") for i in range(80)], "geo")
    assert not cluster.name_fits(idx, "Ukraine and Nigeria attacks on power grid", heads, "geo")
    assert cluster.name_fits(idx, "Russia attacks on Ukraine power grid", heads, "geo")


def test_a_long_story_keeps_counting_the_articles_it_no_longer_lists(art):
    n = {"id": "s", "title": "T", "first_seen": "2026-12-23", "reports": [], "articles": []}
    many = [art(i, f"Headline {i}", added="2026-12-23", published=f"2026-12-23T{i // 60:02d}:{i % 60:02d}:00+00:00") for i in range(90)]
    narratives.add_to_story(n, many, [], "2026-12-23")
    assert len(n["articles"]) == narratives.KEEP_ARTICLES and n["article_count"] == 90
    assert {a["id"] for a in n["articles"]} | set(n["more"]["2026-12-23"]["ids"]) == {a["id"] for a in many}
    assert {a["id"] for a in many} <= narratives.listed(n)
    assert {f"a{i}" for i in range(3)} <= {a["id"] for a in n["articles"]}             # what it started with stays


def test_every_run_of_a_day_adds_to_the_audit(tmp_path, monkeypatch):
    monkeypatch.setattr(narratives, "STATE_DIR", tmp_path, raising=False)
    monkeypatch.setattr(narratives, "STATE", tmp_path, raising=False)
    (tmp_path / "geo").mkdir()
    for text in ("first run", "second run"):
        narratives.save_audit("geo", [{"date": "2026-12-23", "kind": "rejected", "text": text, "reason": "x"}], "2026-12-23")
    assert [e["text"] for e in json.loads((tmp_path / "geo" / "audit.json").read_text())] == ["first run", "second run"]


# ── Reading the feeds ──

def test_round_ups_and_kev_notices_are_never_part_of_a_story():
    kind = lambda t, site="cyber": content.classify("https://e.com/a", t, None, None, site)[0]
    assert kind("CISA Adds Two Known Exploited Vulnerabilities to Catalog") == "roundup"
    assert kind("ISC Stormcast For Monday, December 21st, 2026") == "roundup"
    assert kind("ServiceNow warns of zero-day exploited in attacks") == "news"
    assert kind("Bayer settles Roundup cancer lawsuits", "geo") == "news"


def test_a_source_can_leave_out_headlines_or_keep_only_one_subject():
    src = {"skip": ["security advisory (AV*"]}
    assert not normalize.wanted(src, "Adobe security advisory (AV26-1300)", "")
    assert normalize.wanted(src, "Alert: exploitation of ServiceNow", "")


def test_a_status_entry_is_kept_up_to_date():
    conn = store.connect()
    a = {"id": "st1", "site": "cyber", "section": "status", "source": "S", "outlet": "S", "url": "https://s/1", "title": "Outage", "summary": "Investigating",
         "published": NOW.isoformat(), "region": None, "type": None, "lang": "en", "fetched_at": NOW.isoformat(), "kind": "news", "title_key": "outage", "canonical_url": "https://s/1", "first_seen": NOW.isoformat()}
    conn.execute(f"INSERT OR REPLACE INTO articles ({','.join(k for k in a if k in columns(conn))}) VALUES ({','.join('?' for k in a if k in columns(conn))})",
                 [v for k, v in a.items() if k in columns(conn)])
    store.refresh(conn, a | {"summary": "Resolved - all fixed. Investigating"})
    row = conn.execute("SELECT title, summary FROM articles WHERE id='st1'").fetchone()
    assert export.stage_of(row["title"], row["summary"]) == "resolved" and export.stage_of("Outage", "") is None
    conn.rollback()
    conn.close()


def columns(conn):
    return {r["name"] for r in conn.execute("PRAGMA table_info(articles)")}


def test_an_outlet_given_as_an_address_gets_a_name():
    entry = {"title": "Something happened - https://explain.co.za/", "link": "https://news.google.com/rss/articles/x", "source": {"title": "https://explain.co.za/"},
             "published_parsed": NOW.timetuple()}
    a = normalize.normalize_entry(SimpleNamespace(**entry, get=entry.get), {"name": "G", "site": "geo", "region": "africa"}, "news.google.com", NOW)
    assert (a["outlet"], a["title"]) == ("explain.co.za", "Something happened")


def test_names_that_only_look_like_a_country():
    g = countries.load("geo")
    assert set(g.find("Niger Delta leaders demand equity")) == {"nigeria"} and set(g.find("Niger expels migrants")) == {"niger"}
    assert not g.find("UN's Francesca Albanese speaks out") and not g.find("Tom Holland and Zendaya marry")


# ── Cyber ──

def test_everyday_addresses_are_not_indicators():
    bad = {"github[.]com": "domain", "invoice[.]exe": "domain", "example[.]com": "domain", "10[.]20[.]30[.]0": "ip"}
    assert all(indicators.noise(kind, v) for v, kind in bad.items())
    assert indicators.noise("domain", "blog[.]vendor[.]com", "https://www.vendor.com/report")
    assert indicators.noise("domain", "evil-update[.]top") is None and indicators.noise("ip", "203[.]0[.]113[.]7") is None


def test_known_groups_are_found_and_everyday_words_are_not():
    found = lambda t: {x["name"] for x in actors.load().find(t)}
    assert "Scattered Spider" in found("British Scattered Spider hacker sentenced")
    assert not found("Children play in the snow as a lion escapes the zoo")


def test_topics_match_headlines():
    topics, _ = load_topics("cyber")
    assert len(topics) >= 12 and len({t["id"] for t in topics}) == len(topics)
    ransomware = next(t for t in topics if t["id"] == "ransomware")
    assert Industry(ransomware | {"topic": ransomware["words"]}).topic("Akira ransomware disrupted in global takedown")


def test_general_news_is_split_into_cyber_and_other():
    aviation = next(Industry(i) for i in load_industries("cyber") if i["id"] == "aviation")
    assert aviation.is_cyber("Airport data breach affects 1.7m passengers")
    assert not aviation.is_cyber("Finland shoots down drone after airspace breach")
    assert not aviation.matches("Loss of baggage not criminal breach of trust by airline", "", False)


def test_a_cve_record_is_read():
    record = {"cveMetadata": {"cveId": "CVE-2026-1", "datePublished": "2026-12-20T00:00:00Z"}, "containers": {
        "cna": {"title": "Bad bug", "affected": [{"vendor": "n/a"}, {"vendor": "Acme", "product": "Box"}],
                "metrics": [{"cvssV3_1": {"baseScore": 9.8, "baseSeverity": "CRITICAL"}}]},
        "adp": [{"metrics": [{"other": {"type": "ssvc", "content": {"options": [{"Exploitation": "active"}]}}}]}]}}
    c = cyber_data.parse_cve(record)
    assert (c["vendor"], c["product"], c["cvss"], c["severity"], c["exploitation"], c["published"]) == ("Acme", "Box", 9.8, "Critical", "active", "2026-12-20")


def test_leak_site_posts_are_counted_without_naming_anyone(monkeypatch):
    posts = [{"group_name": "akira", "post_title": "Secret Victim Ltd", "discovered": "2026-12-22 10:00"}, {"group_name": "akira", "post_title": "Other", "discovered": "2026-12-21"}]
    monkeypatch.setattr(cyber_data, "get", lambda url, **kw: SimpleNamespace(json=lambda: posts))
    out = cyber_data.claims(NOW)
    assert out["posts"] == 2 and out["groups"][0]["latest"] == "2026-12-22" and "Victim" not in json.dumps(out)


# ── Files, feeds and official numbers ──

def test_a_quiet_story_is_one_line_and_earlier_reporting_goes_to_the_other_file():
    base = {"id": "s", "title": "T", "group": "europe", "last_updated": "2026-12-20", "first_seen": "2026-12-01", "reach": 3,
            "reports": [{"date": "2026-12-23", "text": "new"}, {"date": "2026-12-20", "text": "old"}],
            "articles": [{"title": "new", "added": "2026-12-23"}, {"title": "old", "added": "2026-12-20"}]}
    day, rest = export.for_day(base | {"status": "updated"}, "2026-12-23")
    assert [r["text"] for r in day["reports"]] == ["new"] and day["earlier"] == {"reports": 1, "articles": 1}
    assert [a["title"] for a in rest["articles"]] == ["old"]
    quiet, rest = export.for_day(base | {"status": "unchanged"}, "2026-12-23")
    assert rest is None and "articles" not in quiet and quiet["title"] == "T"


def test_the_oldest_days_go_before_the_website_gets_too_big(tmp_path, monkeypatch):
    monkeypatch.setattr(export, "DATA", tmp_path)
    (tmp_path / "geo").mkdir()
    for d in range(1, 21):
        (tmp_path / "geo" / f"2026-12-{d:02d}.json").write_text("x" * 100_000)
    assert export.fit_the_limit(limit_mb=100) == 0
    gone = export.fit_the_limit(limit_mb=1)
    left = sorted(p.stem for p in (tmp_path / "geo").glob("20*.json"))
    assert gone == 20 - len(left) and left[-1] == "2026-12-20" and len(left) == export.MORE_DAYS


def test_treasury_and_ecb_have_a_second_official_address(monkeypatch):
    monkeypatch.setattr(markets_data, "treasury_csv", lambda: (_ for _ in ()).throw(ValueError("404")))
    monkeypatch.setattr(markets_data, "treasury_xml", lambda: {"2026-12-22": {"10 Yr": 5.02}, "2026-12-21": {"10 Yr": 5.0}})
    ten = next(r for r in markets_data.treasury_rows() if r["name"] == "10-year")
    assert ten["value"] == 5.02 and ten["change"] == 0.02
    monkeypatch.setattr(markets_data, "treasury_xml", lambda: {})
    assert all(r["value"] is None for r in markets_data.treasury_rows())             # never an old or invented number


def test_calendar_times_are_written_one_way():
    assert [markets_data.clock(t) for t in ("01:00 PM", "11:30 AM", "12:15 AM", "08:30")] == ["13:00", "11:30", "00:15", "08:30"]


def test_a_busy_model_gives_way_to_the_second_one(monkeypatch):
    asked = []

    def ask(system, prompt, schema, model, waits=None):
        asked.append(model)
        if len(asked) == 1:
            raise llm.LLMError("HTTP 503", busy=True)
        return {"ok": True}
    monkeypatch.setitem(llm.PROVIDERS, "mock", ask) if hasattr(llm, "PROVIDERS") else monkeypatch.setattr(llm, "_mock", ask)
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)
    assert llm.ask_json("s", "p", {}) == {"ok": True} and len(asked) == 2
