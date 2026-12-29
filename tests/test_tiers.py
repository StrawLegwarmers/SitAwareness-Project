"""Source tiers (config/source_tiers.yaml): who is quoted first, and the labels code writes after outlets' names."""
import export
import narratives as nar
import pytest
import tiers
import yaml
from config import CONFIG, load_sources, sites


def report(outlet, text="said X.", published="2026-12-28T10:00:00+00:00", **more):
    return {"date": "2026-12-28", "text": f"[{outlet}](https://x.example/{len(outlet)}) reported that {text}", "outlets": [outlet],
            "articles": [outlet], "published": published} | more


def test_every_name_in_the_file_is_an_outlet_we_know():
    raw = yaml.safe_load((CONFIG / "source_tiers.yaml").read_text(encoding="utf-8"))
    known = {tiers.PUBLISHERS.get(s["name"], s["name"]) for site in sites() for s in load_sources(site, include_disabled=True)}
    listed = [n for names in raw["tiers"].values() for n in names] + [n for k in ("labels", "not_first_on", "own_government") for n in raw[k]]
    assert not sorted({n for n in listed if n not in known} - {"AFP", "CNN"})             # those two have no feed yet
    names = [n for names in raw["tiers"].values() for n in names]
    assert len(names) == len(set(names))
    from countries import load
    countries = set(load("geo").countries)
    assert set(raw["not_first_on"].values()) | set(raw["own_government"].values()) <= countries


def test_tiers():
    assert [tiers.tier(o) for o in ("Reuters", "BBC Africa", "Kyiv Independent", "Yeni Şafak (English)", "TASS")] == [1, 2, 3, 4, 5]
    assert tiers.tier("Al Jazeera", "Israel and Lebanon agree a truce") == 2
    assert tiers.tier("Al Jazeera", "Qatar announces new gas deal") == 4                      # never first on its owner


def test_a_state_outlet_counts_as_tier_3_only_for_its_own_government():
    assert tiers.report_tier(report("TASS", "the Kremlin said Russia will attend the talks.")) == 3
    assert tiers.report_tier(report("TASS", "the Polish government collapsed.")) == 5
    assert tiers.report_tier(report("TASS", "Russia captured a village.")) == 5                # a claim, not a statement


def test_the_higher_tier_goes_first_unless_the_other_is_much_newer():
    order = lambda *rs: [r["outlets"][0] for r in tiers.in_order(list(rs))]
    assert order(report("Yeni Şafak (English)", published="2026-12-28T12:00:00+00:00"), report("BBC")) == ["BBC", "Yeni Şafak (English)"]
    assert order(report("BBC"), report("Punch", published="2026-12-28T23:00:00+00:00")) == ["Punch", "BBC"]       # 13 hours newer
    assert order(report("TASS", published="2026-12-28T23:00:00+00:00"), report("Punch", published="2026-12-25T10:00:00+00:00"))[0] == "Punch"
    assert order(report("TASS")) == ["TASS"]                                                                  # alone: still shown


def test_labels_come_from_the_config_never_from_the_ai():
    text = tiers.labelled("[Yeni Şafak (English)](https://y.example/a), a Russian state outlet, reported that X.")
    assert text == "[Yeni Şafak (English)](https://y.example/a) reported that X."
    assert tiers.labelled("[TASS](https://t.example/a), a state-media outlet, reported that X.") == \
        "[TASS](https://t.example/a) (Russian state media) reported that X."
    assert "(Qatari state-funded)" in tiers.labelled("[Al Jazeera](https://a.example/1), [BBC](https://b.example/1) reported X.")
    kept = "[BBC](https://b.example/1) reported that the mayor, a former army officer, resigned."
    assert tiers.labelled(kept) == kept
    assert nar.cite("[1], [2] reported X.", {1: {"outlet": "Punch", "url": "https://p.example"}, 2: {"outlet": "BBC World", "url": "https://b.example"}})


def test_labels_do_not_change_what_a_story_is_about():
    n = {"id": "s", "group": "g", "title": "Truce agreed", "first_seen": "2026-12-28", "last_updated": "2026-12-28", "last_reported": "2026-12-28",
         "articles": [], "reports": [report("Al Jazeera", "a truce was agreed.")]}
    out = export.story_for_site(n, "2026-12-28", {})
    assert "Qatari" not in out["reports"][0]["text"] and out["major"]


def test_cited_together_the_higher_tier_is_named_first():
    refs = {1: {"outlet": "Yeni Şafak (English)", "url": "https://y.example", "title": "a"}, 2: {"outlet": "Reuters", "url": "https://r.example", "title": "b"}}
    assert nar.cite("[1][2] reported X.", refs) == "[Reuters](https://r.example), [Yeni Şafak (English)](https://y.example) reported X."


def swap(new_text):
    old = {"date": "2026-12-28", "text": "[Yeni Şafak (English)](https://y.example) reported that 12 people died in Havana.",
           "outlets": ["Yeni Şafak (English)"], "articles": ["y"], "published": "2026-12-28T08:00:00+00:00"}
    refs = {1: {"id": "r", "outlet": "Reuters", "url": "https://r.example", "title": "t", "published": "2026-12-28T09:00:00+00:00"}}
    n = {"articles": [{"id": "y", "outlet": "Yeni Şafak (English)", "published": "2026-12-28T08:00:00+00:00"}]}
    return nar.lead_with(old, new_text, [1], refs, ["Reuters"], n), old


def test_reuters_replaces_a_lower_tier_that_reported_the_same_first():
    done, r = swap("[1] reported that 12 people died in Havana.")
    assert done and r["outlets"] == ["Reuters"] and r["text"].startswith("[Reuters]")
    assert r["also"] == [{"outlet": "Yeni Şafak (English)", "url": "https://y.example", "published": "2026-12-28T08:00:00+00:00", "date": "2026-12-28"}]


@pytest.mark.parametrize("text", ["[1] reported that people died in Havana.", "[1] reported that 12 people died."])
def test_but_not_when_a_number_or_a_name_would_be_lost(text):
    done, r = swap(text)
    assert not done and r["outlets"] == ["Yeni Şafak (English)"]


def test_the_bluf_prefers_stories_and_quotes_from_agencies_and_major_outlets():
    s = lambda i, *rs, major=False: {"id": i, "title": "Strike on Havana kills twelve", "major": major, "articles": [],
                                     "reports": [r | {"also": []} for r in rs]}
    local = s("local", report("Punch", "a strike on Havana killed twelve."))
    both = s("both", report("Felesteen", "a strike on Havana killed twelve."), report("BBC", "a strike killed people in Havana."), major=True)
    lines = export.bluf([local, both], "2026-12-28")
    assert [x["story"] for x in lines] == ["both", "local"] and "[BBC]" in lines[0]["text"]


def test_the_ai_is_told_not_to_describe_outlets():
    prompt = (CONFIG / "prompts" / "narratives.md").read_text(encoding="utf-8")
    assert "Never describe an outlet" in prompt and "a Russian state outlet" not in prompt and "a state-run outlet, reported" not in prompt


def test_a_major_headline_is_shown_rather_than_a_state_outlets_report():
    head = {"outlet": "AP News", "url": "https://ap.example", "title": "Strike on Havana kills twelve", "added": "2026-12-28", "lang": "en"}
    s = {"id": "s", "title": "Strike on Havana kills twelve", "major": True, "articles": [head],
         "reports": [report("TRT World", "a strike on Havana killed twelve.") | {"also": []}]}
    line = export.bluf([s], "2026-12-28")[0]
    assert line["kind"] == "headline" and line["text"] == "[Associated Press](https://ap.example): Strike on Havana kills twelve"
    assert "[TRT World]" in export.bluf([s | {"articles": []}], "2026-12-28")[0]["text"]
