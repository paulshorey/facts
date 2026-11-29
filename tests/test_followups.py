import json
import sqlite3

from facts import core, discovery, followups

TOPIC = {
    "slug": "topic",
    "title": "Federal spending by category",
    "request": "Federal spending estimates by leading economists",
    "date_to": "2026-10-16",
}


def catalog(tmp_path, queries, searches=(), titles=()):
    """Follow-ups as extraction stores them: (query, source name) pairs, one job per pair."""
    store = core.Store(tmp_path)
    store.db.execute("INSERT INTO topics VALUES ('topic',?)", (core.dumps(TOPIC),))
    for index, (query, source) in enumerate(queries):
        sid = store.source("topic", f"https://example.com/{source}")
        cid = store.capture(sid, "direct_http", source.encode(), "text " * 40)
        job = f"extract_{index}"
        store.db.execute(
            "INSERT INTO extraction_jobs(id,topic,capture,chunk,text_artifact,prompt_version) VALUES (?,?,?,?,?,?)",
            (job, "topic", cid, index, "a", "v"),
        )
        store.db.execute("INSERT OR IGNORE INTO followups VALUES (?,?,?)", ("topic", query, job))
    for query in searches:
        payload = {"family": "seed", "objective": "o", "search_queries": [query]}
        store.db.execute(
            "INSERT INTO searches(id,topic,family,payload) VALUES (?,?,?,?)",
            (core.ident("search", "topic", payload), "topic", "seed", core.dumps(payload)),
        )
    for index, title in enumerate(titles):
        store.source("topic", f"https://example.org/cataloged/{index}", title)
    store.db.commit()
    return store


def dispositions(ranking):
    return {row["query"]: row["disposition"] for row in ranking["rows"]}


QUEUE = [
    ("What are the values in the truncated rows of this table?", "a"),
    ("Identify the fiscal years for the three unlabeled columns in the excerpt", "a"),
    ("Obtain values for codes 3010 and 3020 of the schedule", "a"),
    ("GAO-26-108694 improper payment estimates by program for FY 2025", "a"),
    ("GAO report GAO-26-108694 improper payment estimates by program FY 2025", "b"),
    ("Full text of the GAO-26-108694 improper payment estimates by program, FY 2025", "c"),
    ("CBO Long-Term Budget Outlook 2026 dataset tables", "a"),
    ("What did the senator say about the bill?", "b"),
    ("Federal spending estimates by category from leading economists", "b"),
    ("Monthly Treasury Statement Table 5 outlays by function September 2026", "c"),
    ("Joint Committee on Taxation tax expenditure estimates 2025-2029", "c"),
]


def test_rank_clusters_duplicates_and_sets_aside_unsearchable_or_answered_queries(tmp_path):
    store = catalog(
        tmp_path,
        QUEUE,
        searches=["Monthly Treasury Statement September 2026 Table 5 outlays by function"],
        titles=["Estimates of Federal Tax Expenditures for Fiscal Years 2025-2029 | Joint Committee on Taxation"],
    )
    ranking = followups.rank(store.db, "topic")
    found = dispositions(ranking)
    assert [found[q] for q, _ in QUEUE[:3]] == ["needs_source_context"] * 3
    gao = [found[q] for q, _ in QUEUE[3:6]]
    assert sorted(gao) == ["candidate", "duplicate", "duplicate"]
    assert found[QUEUE[8][0]] == "restates_topic"
    assert found[QUEUE[9][0]] == "already_searched"
    assert found[QUEUE[10][0]] == "cataloged_source"
    assert set(found.values()) <= set(followups.DISPOSITIONS) and len(found) == len(QUEUE)
    candidates = [c for c in ranking["clusters"] if c["disposition"] == "candidate"]
    # Three sources suggested the GAO report; a named dataset outranks an open question.
    assert [c["rank"] for c in candidates] == [1, 2, 3]
    assert "GAO-26-108694" in candidates[0]["query"] and candidates[0]["sources"] == 3 and candidates[0]["size"] == 3
    assert candidates[1]["query"].startswith("CBO Long-Term") and candidates[2]["query"].startswith(
        "What did the senator"
    )
    assert candidates[0]["score"] > candidates[1]["score"] > candidates[2]["score"]
    evidence = next(r["evidence"] for r in ranking["rows"] if r["disposition"] == "already_searched")
    assert evidence["family"] == "seed" and evidence["search_query"].startswith("Monthly Treasury")
    assert followups.rank(store.db, "topic") == ranking


def test_similar_queries_do_not_chain_unrelated_leads_into_one_cluster(tmp_path):
    chain = [
        "alpha bravo charlie delta echo report",
        "bravo charlie delta echo foxtrot report",
        "charlie delta echo foxtrot golf report",
        "delta echo foxtrot golf hotel report",
        "echo foxtrot golf hotel india report",
        "foxtrot golf hotel india juliet report",
    ]
    store = catalog(tmp_path, [(q, f"s{i}") for i, q in enumerate(chain)])
    clusters = followups.rank(store.db, "topic")["clusters"]
    assert max(c["size"] for c in clusters) <= 2 and len(clusters) >= 3


def test_queries_differing_in_their_rare_word_are_separate_leads(tmp_path):
    queries = [
        (f"{agency} budget justification FY 2027 appropriations request", f"s{i}")
        for i, agency in enumerate(("NIH", "CDC", "FDA", "NASA"))
    ]
    queries.append(("Appropriations request in the NIH budget justification, FY 2027", "s9"))
    ranking = followups.rank(catalog(tmp_path, queries).db, "topic")
    assert sorted(c["size"] for c in ranking["clusters"]) == [1, 1, 1, 2]
    assert next(c for c in ranking["clusters"] if c["size"] == 2)["sources"] == 2


def test_selection_spreads_a_batch_across_sources_and_subjects(tmp_path):
    subjects = ("NIH grants database", "Pentagon audit report", "Amtrak ridership dataset", "Medicare trustees report")
    queries = [(f"{subject} FY 2027", "long-document") for subject in subjects]
    queries += [
        ("GAO-26-108694 improper payments table 1 program names", "x"),
        ("GAO-26-108694 figure 2 percentages by agency", "y"),
        ("What happened next?", "other"),
    ]
    ranking = followups.rank(catalog(tmp_path, queries).db, "topic")
    assert sum(c["disposition"] == "candidate" for c in ranking["clusters"]) == 7
    chosen = followups.select(ranking["clusters"], 4)
    # One query per report identifier and two per source, even though five outrank the question.
    assert sum("GAO-26-108694" in c["query"] for c in chosen) == 1
    assert sum(c["query"].endswith("FY 2027") for c in chosen) == followups.PER_SOURCE
    assert chosen[-1]["query"] == "What happened next?"
    # Held-back candidates still fill a batch when nothing else is left.
    assert len(followups.select(ranking["clusters"], 7)) == 7


def test_promotion_takes_the_top_ranked_and_records_dispositions_without_deleting(tmp_path):
    store = catalog(tmp_path, QUEUE)
    before = store.db.execute("SELECT topic,query,origin FROM followups ORDER BY rowid").fetchall()
    preview = discovery.preview_followups(tmp_path, "topic", 2)
    assert [c["rank"] for c in preview["next"]] == [1, 2] and preview["followups"] == len(QUEUE)
    assert store.db.execute("SELECT count(*) FROM searches").fetchone()[0] == 0
    assert not store.db.execute("SELECT 1 FROM sqlite_master WHERE name='followup_rankings'").fetchone()
    chosen = discovery.expand_followups(store, "topic", 2)
    promoted = [
        json.loads(r[0])
        for r in store.db.execute("SELECT payload FROM searches WHERE family='followup' ORDER BY rowid")
    ]
    assert (
        [p["search_queries"][0] for p in promoted]
        == [c["query"] for c in chosen]
        == [c["query"] for c in preview["next"]]
    )
    assert promoted[0]["objective"].endswith("Evidence cutoff 2026-10-16.")
    assert store.db.execute("SELECT topic,query,origin FROM followups ORDER BY rowid").fetchall() == before
    stored = dict(store.db.execute("SELECT query,disposition FROM followup_rankings WHERE topic='topic'"))
    assert len(stored) == len(QUEUE) and stored[chosen[0]["query"]] == "already_searched"
    assert sum(d == "already_searched" for d in stored.values()) == 4  # two promoted leads and the GAO duplicates
    row = store.db.execute(
        "SELECT rank,evidence,version FROM followup_rankings WHERE disposition='candidate' ORDER BY rank"
    ).fetchone()
    assert row[0] == 1 and json.loads(row[1])["sources"] >= 1 and row[2] == followups.VERSION
    # The next batch moves on to the remaining candidates, then has nothing left.
    again = discovery.expand_followups(store, "topic", 5)
    assert again and not {c["query"] for c in again} & {c["query"] for c in chosen}
    assert discovery.expand_followups(store, "topic", 5) == []
    assert store.db.execute("SELECT count(*) FROM followup_rankings").fetchone()[0] == len(QUEUE)


def test_preview_reads_a_catalog_without_identity_or_ranking_tables(tmp_path):
    (tmp_path / "storage").mkdir()
    db = sqlite3.connect(tmp_path / "storage/catalog.sqlite")
    db.executescript("""CREATE TABLE topics (id TEXT PRIMARY KEY, payload TEXT NOT NULL);
        CREATE TABLE searches (id TEXT PRIMARY KEY, topic TEXT, family TEXT, payload TEXT);
        CREATE TABLE sources (id TEXT PRIMARY KEY, url TEXT, title TEXT);
        CREATE TABLE topic_sources (topic TEXT, source TEXT, family TEXT);
        CREATE TABLE captures (id TEXT PRIMARY KEY, source TEXT);
        CREATE TABLE extraction_jobs (id TEXT PRIMARY KEY, capture TEXT);
        CREATE TABLE followups (topic TEXT, query TEXT, origin TEXT);
        INSERT INTO followups VALUES ('topic','CBO publication 62044 dataset tables','packet.json');""")
    db.commit()
    db.close()
    report = discovery.preview_followups(tmp_path, "topic", 5)
    assert report["rows_by_disposition"] == {"candidate": 1} and report["next"][0]["sources"] == 1


def test_queries_without_distinguishing_words_are_never_promoted(tmp_path):
    # No saved search can match them by words, so as candidates they would be taken again on every run.
    store = catalog(
        tmp_path, [("Find more details", "a"), ("", "b"), ("???", "c"), ("NIH grants database FY 2027", "d")]
    )
    assert [c["query"] for c in discovery.expand_followups(store, "topic", 10)] == ["NIH grants database FY 2027"]
    assert discovery.expand_followups(store, "topic", 10) == []
    stored = dict(store.db.execute("SELECT query,disposition FROM followup_rankings"))
    assert [stored[q] for q in ("Find more details", "", "???")] == ["restates_topic"] * 3
    assert store.db.execute("SELECT count(*) FROM searches").fetchone()[0] == 1


def test_a_query_in_another_script_keeps_its_words_and_is_promoted_once(tmp_path):
    store = catalog(tmp_path, [("東京都 予算 2026", "a"), ("Presupuesto de México según Hacienda", "b")])
    assert len(discovery.expand_followups(store, "topic", 5)) == 2
    assert discovery.expand_followups(store, "topic", 5) == []
    assert set(dict(store.db.execute("SELECT query,disposition FROM followup_rankings")).values()) == {
        "already_searched"
    }


def test_a_saved_search_is_found_whatever_else_has_been_searched(tmp_path):
    # The saved query's words are the follow-up's commonest ones; unrelated searches hold its rarest.
    queue = [("rural hospital closure Mississippi Medicaid", "a")] + [
        (f"rural hospital closure county{i} audit", f"s{i}") for i in range(6)
    ]
    saved = [
        "rural hospital closure",
        "rural hospital closure statistics",
        "Mississippi river flooding damage",
        "Medicaid enrollment unwinding figures",
    ]
    found = dispositions(followups.rank(catalog(tmp_path, queue, searches=saved).db, "topic"))
    assert found[queue[0][0]] == "already_searched"


def test_lookup_does_not_compare_queries_that_share_only_common_words():
    sets = [frozenset((f"agency{i:05d}", "budget", "dataset")) for i in range(3000)]
    weights = followups._Weights(sets)
    index, compared = followups._Index(weights, followups.DUPLICATE_OVERLAP), 0

    def measure(a, b):
        nonlocal compared
        compared += 1
        return weights.near_duplicate(a, b)

    for position, tokens in enumerate(sets):
        assert index.best(tokens, measure) == (0.0, None)
        index.add(position, tokens)
    assert compared == 0
    assert index.best(frozenset(("agency00007", "budget", "dataset", "table")), measure)[1] == 7
