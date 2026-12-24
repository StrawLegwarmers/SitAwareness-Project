import cluster


def heads(arts):
    return [[a["title"] for a in grp] for grp in cluster.cluster(arts, "geo")]


def test_little_words_of_other_languages_are_ignored():
    assert not cluster.tokens("los del para con según") and not cluster.tokens("след при над заради")


def test_same_event_is_grouped(art):
    arts = [art(1, "Russia and Ukraine agree prisoner exchange after Abu Dhabi talks", outlet="A"),
            art(2, "Russia, Ukraine strike prisoner exchange deal in Abu Dhabi talks", outlet="B"),
            art(3, "Hegseth reprimanded by guard at Tomb of the Unknown Soldier", outlet="C"),
            *[art(10 + i, f"Unrelated headline number {i} about farming yields", outlet=f"X{i}") for i in range(30)]]
    groups = heads(arts)
    big = [g for g in groups if len(g) > 1]
    assert len(big) == 1 and len(big[0]) == 2 and all("Abu Dhabi" in t for t in big[0])


def test_common_words_without_a_shared_name_dont_group(art):
    arts = [art(1, "Ataque armado en Mérida deja una persona muerta", lang="es", outlet="A"),
            art(2, "Ataque israelí a hospital del sur de Gaza deja 6 personas muertas", lang="es", outlet="B"),
            *[art(10 + i, f"Otra noticia {i} sobre agricultura", lang="es", outlet=f"X{i}") for i in range(30)]]
    assert all(len(g) == 1 for g in heads(arts)[:2])


def test_countries_must_not_clash(art):
    arts = [art(1, "Migrant boat sinks off Crete, Greece says 13 dead", outlet="A"),
            art(2, "Migrant boat sinks off Senegal coast, 13 dead", outlet="B"),
            *[art(10 + i, f"Unrelated headline number {i} about farming yields", outlet=f"X{i}") for i in range(30)]]
    assert all(len(g) == 1 for g in heads(arts)[:2])


DAY = [f"Unrelated headline number {i} about farming yields" for i in range(2000)] + \
      [f"Guerre en Ukraine: nouvelles du front {i}, la Russie avance" for i in range(150)]       # words a real day is full of


def tracked(art, *stories):
    """Stories as they are tracked, among a day's worth of other headlines: ([(name, [first headlines], [later ones])])."""
    out, n = [], 100
    for k, (name, first, later) in enumerate(stories):
        arts = []
        for added, heads in (("2026-11-10", first), ("2026-11-12", later)):
            for h in heads:
                n += 1
                arts.append(art(n, h, added=added, published=f"{added}T08:00:00+00:00"))
        out.append({"id": f"s{k}", "title": name, "label": name, "first_seen": "2026-11-10", "articles": arts})
    idx = cluster.index_for([{"title": t, "lang": "fr" if t.startswith("Guerre") else "en"} for t in DAY]
                            + [a for s in out for a in s["articles"]])
    return out, cluster.Stories(out, idx, "geo")


def test_a_story_is_known_by_how_it_started_not_by_its_latest_headlines(art):
    """How stories drifted until December 2026: one misfiled article attracted the next."""
    (bomb,), known = tracked(art, ("Iowa army chemical weapons detonation",
                                   ["US Army to detonate toxic explosives in Iowa", "Iowa braces for Army detonation of toxic explosives"],
                                   ["Thomas Markle ruled fit to face trial", "Thomas Markle trial: judge sets date"]))
    assert known.match([art(1, "Thomas Markle jailed after cutting off ankle monitor, trial judge says")])[0] is None
    story, fit = known.match([art(2, "Contamination fears after US Army detonates explosives in Iowa")])
    assert story is bomb and fit >= cluster.FIT_SURE


def test_one_name_in_common_is_not_a_story(art):
    (warning,), known = tracked(art, ("Jared Kushner warning on Israel Gaza policy",
                                      ["Jared Kushner warns Israel risks becoming a global pariah", "Kushner: Israel sliding toward pariah status"], []))
    assert known.match([art(1, "Witkoff and Kushner attend prisoner swap in Belarus")])[1] < cluster.FIT_MIN
    assert known.match([art(2, "Kushner warns Israel headed toward global pariah status")])[0] is warning


def test_common_words_of_a_running_war_are_not_a_story(art):
    (starshield,), known = tracked(art, ("Zelenskyy Starshield satellite restrictions",
                                         ["Zelenskyy says Starshield satellite speed caps helped Russian drones"], []))
    assert known.match([art(1, "Guerre en Ukraine: les émissaires américains vont rencontrer Poutine en Russie", lang="fr")])[0] is None
    assert known.match([art(2, "Starshield satellite caps: Zelenskyy asks Washington to lift limits")])[0] is starshield


def test_stories_about_different_countries_never_meet(art):
    _, known = tracked(art, ("Greece: migrant boat sinks off Crete", ["Migrant boat sinks off Crete, coast guard rescues survivors"], []))
    assert known.match([art(1, "Migrant boat sinks off Senegal, coast guard rescues survivors")])[0] is None


def test_alike_leaves_out_the_strongest_shared_word():
    v = {"a": {"kushner": 0.8, "israel": 0.6}, "b": {"kushner": 0.8, "belarus": 0.6}, "c": {"kushner": 0.8, "israel": 0.6}}
    assert cluster.similarity(v["a"], v["b"]) == 0
    assert [(a, b) for _, a, b in cluster.alike(v, 0.3)] == [("a", "c")]
    assert abs(cluster.alike(v, 0.3)[0][0] - cluster.similarity(v["a"], v["c"])) < 1e-9


def test_agency_tags_and_replays_make_no_titles(art):
    assert cluster.headline_text({"title": "(URGENT) N. Korea fires missile toward East Sea"}) == "N. Korea fires missile toward East Sea"
    assert cluster.headline_text({"title": "Breaking bad habits in the Senate"}) == "Breaking bad habits in the Senate"
    heads = ["REPLAY: Macron speaks on budget crisis in parliament", "Podcast: the French budget crisis", "Macron speaks on budget crisis"]
    assert [a["title"] for a in cluster.title_candidates([art(i, h) for i, h in enumerate(heads)])] == [heads[2]]


def test_index_treats_words_common_in_a_language_as_not_rare():
    docs = [{"commonword", f"w{i}"} for i in range(200)]
    idx = cluster.Index(docs, ["xx"] * 200)
    assert "commonword" not in idx.rare({"commonword", "w1"}, "xx")
