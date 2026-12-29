"""The look from update 15: label font stored with the site, quiet sidebar, the new story card."""
import re

from config import ROOT

JS = (ROOT / "site" / "assets" / "app.js").read_text(encoding="utf-8")
CSS = (ROOT / "site" / "assets" / "style.css").read_text(encoding="utf-8")


def test_the_label_font_is_stored_with_the_site_and_licensed():
    fonts = ROOT / "site" / "assets" / "fonts"
    for f in re.findall(r'url\("fonts/([^"]+)"\)', CSS):
        assert (fonts / f).stat().st_size > 10_000, f
    assert (fonts / "IBM-Plex-Sans-OFL.txt").read_text().count("SIL Open Font License") >= 1
    assert "IBM Plex Sans" in (ROOT / "NOTICE.md").read_text()
    assert "fonts.googleapis" not in CSS and "fonts.gstatic" not in CSS        # the security policy allows our own fonts only


def test_the_sidebar_has_no_counts_and_normal_case_headings():
    side = JS.split("function renderSidebar()")[1].split("\nfunction ")[0]
    assert 'class="n"' not in side and "toUpperCase" not in side
    assert ">Yours<" in side and ">Reference<" in side
    assert "toUpperCase" not in JS.split("function renderPage(")[1].split("<h1>")[0]      # the page line too


def test_the_story_card_keeps_only_what_was_agreed():
    card = JS.split("function card(s, day, showGroup)")[1].split("\nfunction ")[0]
    for part in ('class="wider"', 'class="status', 'class="card-rule"', 'class="more-toggle"', 'aria-label="Copy with sources"'):
        assert part in card, part
    assert "countryLine(" not in card and "regions</span>" not in card and "<details" not in card
    assert "--status-updated: #1F6FB2" in CSS and "--status-updated: #6CB4EE" in CSS      # Updated in sky blue


def test_the_card_footer_stays_on_one_line_and_uses_region_codes():
    assert ".card-foot > span { flex: 1" not in CSS                      # squeezed "Middle / East &..." into a column
    assert ".card-foot .foot-text { flex: 1; min-width: 0;" in CSS          # the text wraps as one block, copy stays right
    assert ".card.compact .card-foot { position: absolute" not in CSS
    import yaml
    groups = yaml.safe_load((ROOT / "config" / "geo" / "site.yaml").read_text())["groups"]
    assert {g["id"]: g["short"] for g in groups} == {"namerica": "NA", "latam": "LATAM", "europe": "EU", "mena": "MENA",
                                                     "africa": "AFR", "asia": "APAC", "global": "GLOBAL"}
    assert "g.short || g.name" in JS


# ── Update 17: less repetition, shorter pages ──

def test_no_story_is_shown_twice_on_a_brief():
    top = JS.split("  top(day, P) {")[1].split("\n  },")[0]
    assert "day.bluf" in top and "!said.has(s.id)" in top                   # the BLUF's stories aren't repeated below it
    assert 'page.show.includes("stories") ? page.show.filter((b) => b !== "top")' in JS
    assert "today.slice(2).map" in JS                                       # an opened card doesn't repeat its first two reports


def test_text_uses_the_six_sizes_and_no_capitals():
    root, rules = CSS.split("* { box-sizing", 1)
    assert len(re.findall(r"--t-\w+: \d+px", root)) == 6
    assert not re.findall(r"font(?:-size)?:[^;}]*?\d+px", rules.replace("--t-2xl: 22px", "")), "use a --t-... size"
    assert "text-transform: uppercase" not in CSS
    assert not re.search(r'class="kicker">[A-Z]{3,}', JS)


def test_cards_are_never_faded():
    assert not re.search(r"\.card\.\w+ \{ opacity", CSS)                    # faded text fell below the contrast minimum


def test_wider_story_bar_is_not_orange_and_the_box_goes_when_the_headline_says_it():
    assert "border-left: 3px solid var(--quote)" in CSS.split(".wider {")[1].split("}")[0]
    assert "!sameAsTitle(s.label, s.title)" in JS
