# Website

The website (`site/`) is plain HTML, CSS and JavaScript with no framework, no server and no
third-party resources. It reads the JSON that `export.py` writes into `site/data/` and never talks to
an AI. GitHub Pages publishes it; locally, `python -m http.server --directory site 8000` serves it.

## Layout

- **Sidebar** pinned to the left: every Geopolitical page, every Cyber page, every Markets page ([markets](markets.md)), your Watchlist, then the
  reference pages (Toolkit, Sources, OpenCTI), under coloured section headings. No counts: the pages
  themselves say what's new; a small red dot on Sources means some feeds are failing. At the foot:
  when the brief was built, sources read and sentences removed by the checks. On a phone the sidebar
  opens from the menu button.
- **On a phone** the search box opens from a button, the "on this page" buttons are one row to swipe,
  and each rate shows its date and source under its name.
- **Top bar**: the title (a radar that keeps sweeping, and letters that decode once when the site
  opens), the date or range, search, and light/dark mode.
- **Pages** come from `pages:` in each `site.yaml` ([configuration](configuration.md#siteyaml)).

## Stories

Each card shows, top to bottom:

- for a story running since before the period, its **wider story** in a small box, unless the headline
  already says the same; clicking it
  opens the earlier reporting (see [stories](stories.md#titles-the-latest-headline-under-its-wider-story));
- its **title**, the day's lead headline (hover to see whose), with the **status** in the corner:
  New (green), Updated with new facts (blue), More coverage (more outlets, no new facts) or Still tracked;
- a thin line, then up to two checked **reports**, each starting with the date its source
  published it ("On 12 Nov 2026, Reuters reported that…"), with links, and the outlets that **also
  reported** the same facts;
- one footer line: a button for the rest (more reports, **dates in the reporting**, every original
  headline, with wire and state-media labels), since when the story has run, any **flags**
  (*single source*, *state media only*, watchlist words), and **Copy with sources**: the title,
  wider story, reports and headlines as plain text, every sentence with its link, ready to paste.

Countries aren't repeated on the card: the page, the region and the headline already say where.
All text uses IBM Plex Sans, stored with the site, in six sizes set at the top of `style.css`. Scripts
it doesn't cover (Arabic, Cyrillic, Chinese) use the reader's own system font.

**No story twice.** The brief pages open with the five most reported stories as the BLUF. Below it the
Overview shows the next six ("Also widely reported"); the Cyber and Markets briefs go straight to all
their stories. A BLUF title opens its story, on the page of its region if it isn't on this one.

**Region pages** give a country its own section when a story about it has new reporting: the first six
cards (three on a phone, twelve lines in the list), the rest under "Show more". The other countries
share one list at the end, one line each, which opens their headlines and the stories still tracked.

Opinion and analysis pieces are listed separately with their outlet's label.

**Cards / List** at the top of each page switches to a list (one line per story: status, headline,
sources; click it for the reports). The choice is remembered.

**Collection and checks** (Overview, Cyber brief) shows the run's numbers: articles collected, events
reported by two or more outlets, groups checked by the AI, stories with new reports, reports kept and
removed, corroborations, and groups waiting for the next run.

## Yours: the watchlist

It lives in your browser only (local storage): nothing is sent anywhere, and another browser or
device starts empty.

- **Watchlist** (sidebar, Yours): add words you follow, such as a country, a person, a company or a
  place. The page collects every story and headline that mentions them, on both sites, and cards
  everywhere carry a marker. A word matches at the start of a word: "Iran" finds "Iranian" but not
  "Tirana".

## Sources page

Failing feeds are listed first and open; the long lists (quiet, working, disabled) start folded. A
filter finds sources by name, place or address, and a menu keeps one section only.

## Links to one story

Each line of the bottom line up front jumps to its story, and a story has an address of its own
(`#/geo/2026-12-23/europe/s-<id>`), so it can be sent to a colleague.

If the last run is late, or a past day's last run was early (GitHub sometimes skips runs), the page
says so at the top: a quiet page then isn't mistaken for a quiet day.

## Dates and ranges

The date button opens a calendar; days with a brief can be picked.

- **One day**: that day's brief exactly as it was published.
- **Several days**: pick the first and last day (up to 14). The browser downloads those days' files and
  merges them into one view with the same pages: every story active in the period with all its
  reports, outlet counts over the whole period, combined headline lists, vulnerabilities, indicators
  and country headlines. A banner names the days combined.
- **Shortcuts**: Latest, last 3, 5, 7 or 14 days.
- **‹ ›** move one day, or shift a range by its own length.

The address records the page and period, for example `#/geo/2026-11-07..2026-11-11/europe` or
`#/geo/europe/c-poland` (scrolled to Poland), so views can be bookmarked and shared. The 14-day limit
(`max_range_days` in `export.py`) keeps downloads reasonable: each geopolitical day is about 1.5
megabytes (0.3 compressed).

## Search and folding

- **Search** covers everything in the current view: stories, reports, headlines, industry matches,
  opinion pieces and per-country headlines. Matches are highlighted.
- **Search the last 30 days** (below the results) searches the stories of the last 30 briefs, from a
  small index file (`site/data/<site>/search-index.json`) downloaded only when you ask. Each result
  links to that day's page.
- **Every section heading folds** what's under it; click again to open. Your browser remembers what
  you folded (stored only in your browser).

## Security

The site displays text written by thousands of outside publishers, so it treats all of it as
untrusted:

- **Everything is escaped** before display, so a headline can never become HTML.
- **Only ordinary web links** (`http`, `https`) become clickable; anything else becomes a harmless `#`.
- **Content Security Policy**: the browser may only load scripts, styles and data from the site
  itself, and runs no inline scripts or inline styles at all (`style-src 'self'`, no
  `unsafe-inline`), so even injected markup couldn't load, run or restyle anything. Spacing that
  used to be written inline is in small classes at the end of `style.css`; the tests fail if a
  `style="..."` attribute comes back.
- **No referrer** is sent to news sites when you follow a link.
- **Indicators of compromise** are always shown defanged and never as links.

Tested with deliberately malicious headlines, names and addresses in every data file: nothing runs.

## Accessibility

- **Keyboard**: a "Skip to the brief" link comes first; every section heading holds a button that
  folds the section (Enter or Space), and says whether it's open; after moving to another page the
  focus goes to the top of the new page.
- **Screen readers**: headings stay headings; the browser tab's title names the page, site and
  date; "Copied" is announced; loading and error messages are announced too.
- **Colour**: links inside sentences are underlined; text and buttons meet WCAG AA contrast in both
  themes (checked with axe-core on every page).
- **Errors**: a file that fails to download shows a message and a "Try again" button instead of a
  blank page.

## Icons and appearance

Icons are inline SVG, so nothing is loaded from elsewhere. Most come from
[Tabler Icons](https://tabler.io/icons) (MIT licence); the continent outlines are drawn for this
project. Colours are variables at the top of `site/assets/style.css`, with a dark theme that follows
the system setting or the theme button. Animations stop for anyone whose system is set to reduce
motion.
