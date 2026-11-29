"""Editions: windowed search runs, selective re-fetch and changed-text extraction.
No network: searches, retrieval and the extraction model are replaced."""

import json

import pytest

from facts import cli, core, refresh, topic_config, triage

OLD, NEW = "2026-10-16", "2026-11-20"
QUERIES = [
    {
        "family": "overview",
        "objective": f"Collect sources; lane overview. Evidence cutoff {OLD}. Preserve allegations.",
        "search_queries": ["a b"],
    },
    {"family": "cases", "objective": f"Collect cases. Evidence cutoff {OLD}.", "search_queries": ["c d"]},
]
TOPIC = {
    "schema_version": "topic.v1",
    "slug": "topic",
    "title": "Title",
    "request": "Collect figures",
    "date_from": "2025-01-20",
    "date_to": OLD,
    "languages": ["en"],
    "searches": QUERIES,
}
TRACKER, ARTICLE = "https://example.org/spending-tracker", "https://example.org/news/one-article"
PAGE = "".join(f"Entry {i}: the agency reported a payment of {i} thousand dollars.\n" for i in range(700))


def write_topic(root, **changes):
    (root / "topics").mkdir(exist_ok=True)
    topic = {**TOPIC, **changes}
    (root / "topics/topic.json").write_text(json.dumps(topic))
    return topic


def result(url, excerpt="An excerpt.", published="2026-11-01"):
    return {"url": url, "title": "Result " + url[-9:], "publish_date": published, "excerpts": [excerpt]}


@pytest.fixture
def store(tmp_path, monkeypatch):
    """A topic collected through OLD: both searches run once, a tracker and an article captured."""
    write_topic(tmp_path)
    store = core.Store(tmp_path)
    first = {
        "search_id": "first",
        "results": [result(TRACKER, published="2026-09-01"), result(ARTICLE, published="2026-09-02")],
    }
    monkeypatch.setattr(core, "parallel_search", lambda payload: first)
    core.search(store, "topic")
    for url, text in ((TRACKER, PAGE), (ARTICLE, "An article that will not change. " * 30)):
        store.capture(
            core.ident("source", url),
            "direct_http",
            ("<html>" + text).encode(),
            text,
            {"format": "html", "status": 200, "url": url},
        )
    store.db.execute("UPDATE captures SET acquired='2026-10-17T02:00:00+00:00'")
    store.db.commit()
    monkeypatch.setattr(core, "parallel_search", lambda payload: pytest.fail("unexpected search request"))
    return store


def counts(store):
    tables = ("searches", "sources", "topic_sources", "captures", "items", "extraction_jobs", "search_runs", "editions")
    return {t: store.db.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in tables}


def serve(monkeypatch, pages):
    """Replace retrieval with fixed page texts per URL; returns the URLs requested."""
    calls = []

    def fake(url, pace=None):
        calls.append(url)
        text = pages[url]
        return ("<html>" + text).encode(), text, {"url": url, "mime": "text/html", "status": 200, "format": "html"}, 200

    monkeypatch.setattr(core, "retrieve", fake)
    return calls


def opened(store, date_to=NEW):
    write_topic(store.root, date_to=date_to)
    return refresh.open_edition(store, "topic", date_to)


def refetch(store, **options):
    return refresh.refetch_sources(store, "topic", pacer=core.HostPacer(delay=0, sleep=lambda s: None), **options)


def test_preview_reads_a_catalog_without_edition_tables_and_writes_nothing(store):
    core.queue_extraction(store, "topic")
    for table in ("edition_members", "search_runs", "editions"):
        store.db.execute(f"DROP TABLE {table}")
    store.db.commit()
    store.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    store.db.close()
    catalog = store.root / "storage/catalog.sqlite"
    before = catalog.read_bytes()
    reader = triage.CatalogReader(store.root)
    report = refresh.plan(reader, "topic", NEW)
    reader.db.close()
    assert catalog.read_bytes() == before
    assert report["edition"] == {
        "id": None,
        "opened": None,
        "date_from": "2025-01-20",
        "date_to": NEW,
        "previous_date_to": OLD,
    }
    assert report["ready_to_open"] is False and report["topic_file_date_to"] == OLD
    assert report["searches"]["to_run"] == 2 and report["searches"]["after_date"] == OLD
    assert report["refetch"]["reasons"] == {"term:tracker": 1}
    assert report["refetch"]["sources"] == [{"url": TRACKER, "reason": "term:tracker"}]
    assert report["refetch"]["skipped"] == {"not_selected": 1}
    assert report["extraction"]["chunks"] > 2 and report["extraction"]["queued_by_moving_date_to"] == 0
    assert report["extraction"]["uncovered_now"] == report["extraction"]["uncovered_after_moving_date_to"] == 0
    # A topic file that also changes the request context would queue every chunk when opened.
    write_topic(store.root, request="Collect something else")
    reader = triage.CatalogReader(store.root)
    changed = refresh.plan(reader, "topic", NEW)["extraction"]
    reader.db.close()
    assert changed["queued_by_moving_date_to"] == changed["chunks"] > 0 and changed["uncovered_now"] == 0


def test_opening_needs_the_topic_file_cutoff_and_a_later_date(store):
    with pytest.raises(ValueError, match="set it to"):
        refresh.open_edition(store, "topic", NEW)
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        refresh.open_edition(store, "topic", "next week")
    with pytest.raises(ValueError, match="future"):
        refresh.open_edition(store, "topic", "2999-01-01")
    assert counts(store)["editions"] == 0
    opened(store)
    write_topic(store.root, date_to="2026-11-01")
    with pytest.raises(ValueError, match="must be later"):
        refresh.open_edition(store, "topic", "2026-11-01")


def test_opening_records_the_window_and_queues_runs_without_touching_earlier_searches(store):
    searches = store.db.execute("SELECT * FROM searches ORDER BY id").fetchall()
    before = counts(store)
    report = opened(store)
    assert report["previous_date_to"] == OLD and report["search_runs_queued"] == 2 and not report["already_open"]
    edition = store.db.execute("SELECT * FROM editions").fetchone()
    assert (edition["topic"], edition["date_from"], edition["date_to"], edition["previous_date_to"]) == (
        "topic",
        "2025-01-20",
        NEW,
        OLD,
    )
    assert [tuple(r) for r in store.db.execute("SELECT * FROM searches ORDER BY id")] == [tuple(r) for r in searches]
    assert counts(store) == {**before, "editions": 1, "search_runs": 2}
    run = json.loads(store.db.execute("SELECT payload FROM search_runs WHERE family='overview'").fetchone()[0])
    assert run["advanced_settings"] == {"source_policy": {"after_date": OLD}}
    assert OLD + "." not in run["objective"].replace(f"after {OLD}", "") and run["objective"].endswith(
        f"Evidence cutoff {NEW}."
    )
    assert "Preserve allegations." in run["objective"] and run["search_queries"] == ["a b"]
    again = refresh.open_edition(store, "topic", NEW)
    assert again["already_open"] and again["search_runs_queued"] == 0 and counts(store)["search_runs"] == 2
    # Moving the cutoff alone is not extraction work.
    assert core.queue_extraction(store, "topic") == len(list(core.chunks(PAGE))) + 1
    # An edition with unsent search runs is not left behind: its window would never be searched.
    write_topic(store.root, date_to="2026-11-25")
    with pytest.raises(ValueError, match="2 pending search runs"):
        refresh.open_edition(store, "topic", "2026-11-25")
    assert counts(store)["editions"] == 1
    assert (
        refresh.plan(store, "topic", check_extraction=False)["pending_runs_in_open_edition"] == 2
    )  # the open edition's own preview
    preview = refresh.plan(store, "topic", "2026-11-25", check_extraction=False)
    assert preview["ready_to_open"] is False and preview["pending_runs_in_open_edition"] == 2
    store.db.execute("UPDATE search_runs SET state='succeeded'")
    assert refresh.plan(store, "topic", "2026-11-25", check_extraction=False)["ready_to_open"] is True
    opened(store, "2026-11-25")
    assert core.queue_extraction(store, "topic") == 0
    write_topic(store.root, date_to=NEW)
    with pytest.raises(ValueError, match="later edition"):
        refresh.open_edition(store, "topic", NEW)
    assert refresh.plan(store, "topic", NEW, check_extraction=False)["ready_to_open"] is False
    assert refresh.plan(store, "topic", "2026-11-25", check_extraction=False)["ready_to_open"] is True
    write_topic(store.root, date_to="2026-11-25")
    assert store.db.execute("SELECT previous_date_to FROM editions WHERE date_to='2026-11-25'").fetchone()[0] == NEW


def test_window_start_survives_a_reload_of_the_edited_topic_file(store, monkeypatch):
    # Any collector command reloads every topic file, so the stored cutoff can already be the new one.
    write_topic(store.root, date_to=NEW)
    store.load_topics()
    assert json.loads(store.db.execute("SELECT payload FROM topics").fetchone()[0])["date_to"] == NEW
    reader = triage.CatalogReader(store.root)
    assert refresh.plan(reader, "topic", NEW, check_extraction=False)["edition"]["previous_date_to"] == OLD
    reader.db.close()
    # A follow-up promoted under a later cutoff does not move the window of the defined searches.
    later = {
        "family": "followup",
        "objective": "Find the report. Evidence cutoff 2026-11-10.",
        "search_queries": ["x y"],
    }
    store.db.execute(
        "INSERT INTO searches(id,topic,family,payload,state) VALUES (?,?,?,?,'succeeded')",
        (core.ident("search", "topic", later), "topic", "followup", core.dumps(later)),
    )
    report = refresh.open_edition(store, "topic", NEW)
    assert report["previous_date_to"] == OLD
    assert json.loads(store.db.execute("SELECT payload FROM search_runs").fetchone()[0])["advanced_settings"] == {
        "source_policy": {"after_date": OLD}
    }
    # Without a stated cutoff the day the searches last succeeded is all that is left.
    monkeypatch.setattr(refresh, "CUTOFF_SENTENCE", refresh.re.compile(r"no such sentence (\d{4})"))
    store.db.execute("UPDATE searches SET updated='2026-10-17T02:00:00+00:00'")
    assert refresh.previous_cutoff(store.db, "topic", "2026-11-25") == NEW  # the edition
    store.db.execute("DELETE FROM search_runs")
    store.db.execute("DELETE FROM editions")
    store.db.execute("UPDATE searches SET updated='2026-11-19T00:00:00+00:00' WHERE family='followup'")
    assert refresh.previous_cutoff(store.db, "topic", NEW, topic_config.definition(store, "topic")) == "2026-10-17"
    assert refresh.previous_cutoff(store.db, "topic", NEW) is None  # no defined search to go by
    # A search that states no cutoff counts by its run day beside one that does.
    monkeypatch.setattr(
        refresh, "CUTOFF_SENTENCE", refresh.re.compile(r"lane overview\. Evidence cutoff (\d{4}-\d{2}-\d{2})\.")
    )
    store.db.execute("UPDATE searches SET updated='2026-10-01T00:00:00+00:00' WHERE family='cases'")
    assert refresh.previous_cutoff(store.db, "topic", NEW, topic_config.definition(store, "topic")) == "2026-10-01"
    limited = refresh.windowed(
        {**QUERIES[0], "advanced_settings": {"max_results": 5, "source_policy": {"include_domains": ["gao.gov"]}}},
        OLD,
        NEW,
    )
    assert limited["advanced_settings"] == {
        "max_results": 5,
        "source_policy": {"include_domains": ["gao.gov"], "after_date": OLD},
    }
    store.db.rollback()


def test_a_search_never_run_is_left_to_the_first_search(store):
    write_topic(
        store.root, date_to=NEW, searches=QUERIES + [{"family": "added", "objective": "o", "search_queries": ["q"]}]
    )
    assert refresh.open_edition(store, "topic", NEW)["search_runs_queued"] == 2
    assert (
        refresh.search_plan(store.db, "topic", topic_config.definition(store, "topic"), store.edition("topic"))[
            "never_run"
        ]
        == 1
    )


def test_search_runs_are_new_records_and_a_repeated_result_adds_nothing(store, monkeypatch):
    opened(store)
    with pytest.raises(ValueError, match="positive limit"):
        refresh.run_searches(store, "topic", 0)
    sent = []
    fresh = "https://example.org/news/new-report"

    def provider(payload):
        sent.append(payload)
        return {
            "search_id": "second",
            "results": [result(TRACKER, published="2026-09-01"), result(fresh), {"url": "not a url"}],
        }

    monkeypatch.setattr(core, "parallel_search", provider)
    before, searches = counts(store), [tuple(r) for r in store.db.execute("SELECT * FROM searches ORDER BY id")]
    report = refresh.run_searches(store, "topic", 1)
    assert (report["ran"], report["results"], report["new_sources"]) == (1, 3, 1)
    assert len(sent) == 1 and sent[0]["advanced_settings"]["source_policy"]["after_date"] == OLD
    # One new source with its excerpt and headline; the tracker's identical excerpt is not saved twice.
    assert counts(store) == {
        **before,
        "sources": 3,
        "topic_sources": before["topic_sources"] + 1,
        "captures": before["captures"] + 1,
        "items": before["items"] + 1,
    }
    assert [tuple(r) for r in store.db.execute("SELECT * FROM searches ORDER BY id")] == searches
    assert dict(store.db.execute("SELECT state,count(*) FROM search_runs GROUP BY state").fetchall()) == {
        "succeeded": 1,
        "queued": 1,
    }
    edition = store.edition("topic")
    members = {
        (r[0], r[1]) for r in store.db.execute("SELECT kind,record FROM edition_members WHERE edition=?", (edition,))
    }
    sid = core.ident("source", fresh)
    item = json.loads(store.db.execute("SELECT payload FROM items WHERE source=?", (sid,)).fetchone()[0])
    context = item["collection_metadata"]["extraction_context"]
    assert (
        context["edition"] == edition
        and context["search_run"]
        == store.db.execute("SELECT id FROM search_runs WHERE state='succeeded'").fetchone()[0]
    )
    assert (
        {kind for kind, _ in members} == {"source", "capture", "item"}
        and ("source", sid) in members
        and ("item", item["id"]) in members
    )
    assert len(members) == 3
    assert refresh.trace(store.db, "topic")[0]["records"] == {"capture": 1, "item": 1, "source": 1}
    # The second run completes the edition; a third call has nothing to send.
    assert refresh.run_searches(store, "topic", 5)["ran"] == 1
    assert refresh.run_searches(store, "topic", 5)["ran"] == 0 and len(sent) == 2


def test_search_run_keeps_a_saved_source_and_gives_each_topic_its_headline(store, monkeypatch):
    opened(store)
    sid = core.ident("source", TRACKER)
    source = tuple(store.db.execute("SELECT * FROM sources WHERE id=?", (sid,)).fetchone())
    retitled = {**result(TRACKER, published="2026-11-05"), "title": "Tracker, retitled"}
    monkeypatch.setattr(core, "parallel_search", lambda payload: {"search_id": "second", "results": [retitled]})
    before = counts(store)
    assert refresh.run_searches(store, "topic", 1)["new_sources"] == 0
    # The saved source row is not rewritten; the result as reported is kept in a new excerpt and headline.
    assert tuple(store.db.execute("SELECT * FROM sources WHERE id=?", (sid,)).fetchone()) == source
    assert counts(store) == {**before, "captures": before["captures"] + 1, "items": before["items"] + 1}
    headline = json.loads(
        store.db.execute("SELECT payload FROM items WHERE source=? ORDER BY rowid DESC", (sid,)).fetchone()[0]
    )
    assert (headline["title"], headline["published"]) == ("Tracker, retitled", "2026-11-05")
    # A result another topic already saved is still new to this topic: it gets its headline, once.
    store.db.execute("INSERT INTO editions VALUES ('edition_other','other',NULL,?,?,?)", (NEW, OLD, core.now()))
    run = {"id": "search-run_other", "edition": "edition_other"}
    data = {"search_id": "third", "results": [retitled]}
    assert core.save_search_results(store, "other", "overview", "search_other", data, run=run) == 1
    assert (
        core.save_search_results(
            store, "other", "overview", "search_other", data, run={**run, "id": "search-run_later"}
        )
        == 0
    )
    assert store.db.execute("SELECT count(*) FROM items WHERE topic='other'").fetchone()[0] == 1
    assert refresh.trace(store.db, "other")[0]["records"] == {
        "item": 1,
        "source": 1,
    }  # the capture is the first topic's
    assert counts(store)["captures"] == before["captures"] + 1


def test_failed_search_run_is_retried_a_bounded_number_of_times(store, monkeypatch):
    opened(store)

    def provider(payload):
        raise RuntimeError("provider down")

    monkeypatch.setattr(core, "parallel_search", provider)
    for _ in range(refresh.SEARCH_RUN_ATTEMPTS):
        assert refresh.run_searches(store, "topic", 5)["failed"] == 2
    assert refresh.run_searches(store, "topic", 5) == {
        "topic": "topic",
        "edition": store.edition("topic"),
        "ran": 0,
        "failed": 0,
        "results": 0,
        "new_sources": 0,
    }
    plan = refresh.search_plan(store.db, "topic", topic_config.definition(store, "topic"), store.edition("topic"))
    assert plan["failed_out"] == 2 and not plan["to_run"]


def test_refetch_needs_an_open_edition(store):
    with pytest.raises(ValueError, match="open edition"):
        refetch(store)


def test_unchanged_page_adds_no_capture_and_no_extraction_work(store, monkeypatch):
    core.queue_extraction(store, "topic")
    opened(store)
    calls = serve(monkeypatch, {TRACKER: PAGE})
    before = counts(store)
    assert refetch(store)["reasons"] == {"term:tracker": 1}
    assert calls == [TRACKER]  # the article is not selected
    assert counts(store) == before
    attempt = json.loads(store.db.execute("SELECT metadata FROM attempts WHERE stage='capture'").fetchone()[0])
    assert attempt["unchanged"] is True and attempt["refetch"] is True
    assert core.queue_extraction(store, "topic") == 0
    # Settled for this edition: another run fetches nothing.
    assert refetch(store) == {
        "selected": 0,
        "reasons": {},
        "beyond_limit": 0,
        "skipped": {"refetched": 1, "not_selected": 1},
    }
    assert calls == [TRACKER]


def test_same_text_in_a_different_body_is_kept_but_costs_no_extraction(store, monkeypatch):
    core.queue_extraction(store, "topic")
    opened(store)

    def fake(url, pace=None):
        return (
            ("<html><!-- served again -->" + PAGE).encode(),
            PAGE,
            {"url": url, "mime": "text/html", "status": 200, "format": "html"},
            200,
        )

    monkeypatch.setattr(core, "retrieve", fake)
    before = counts(store)
    refetch(store)
    assert counts(store) == {**before, "captures": before["captures"] + 1}
    assert core.queue_extraction(store, "topic") == 0


def test_changed_page_queues_only_the_text_earlier_chunks_do_not_cover(store, monkeypatch):
    assert core.queue_extraction(store, "topic") == len(list(core.chunks(PAGE))) + 1
    old_jobs = {r[0] for r in store.db.execute("SELECT id FROM extraction_jobs")}
    old_capture = store.db.execute(
        "SELECT id FROM captures WHERE level='direct_http' AND source=?", (core.ident("source", TRACKER),)
    ).fetchone()[0]
    opened(store)
    added = "".join(f"New entry {i}: a contract of {i} million dollars was announced in November.\n" for i in range(40))
    serve(monkeypatch, {TRACKER: added + PAGE})
    before = counts(store)
    refetch(store)
    assert counts(store) == {**before, "captures": before["captures"] + 1}
    new_capture = store.db.execute(
        "SELECT * FROM captures WHERE level='direct_http' ORDER BY acquired DESC,rowid DESC"
    ).fetchone()
    assert json.loads(new_capture["metadata"])["refetch_of"] == old_capture
    planned = [e for e in core.plan_extraction(store, "topic") if e.get("capture") == new_capture["id"]]
    assert [e["new"] for e in planned] == [True] + [False] * len(list(core.chunks(PAGE)))
    assert planned[0]["text"] == added and "".join(e["text"] for e in planned[:2]).startswith(added + "Entry 0:")
    assert core.queue_extraction(store, "topic") == 1
    assert core.queue_extraction(store, "topic") == 0
    job = store.db.execute("SELECT * FROM extraction_jobs WHERE capture=?", (new_capture["id"],)).fetchone()
    assert store.read(job["text_artifact"]) == added
    assert old_jobs < {r[0] for r in store.db.execute("SELECT id FROM extraction_jobs")}  # earlier jobs are kept
    # Records are traced to the edition: the new capture, and the item later extracted from it.
    edition = store.edition("topic")
    iid = store.item(
        "topic",
        new_capture["source"],
        new_capture["id"],
        {"title": "A new contract"},
        {"type": "extracted_chunk", "job_id": job["id"]},
    )
    late = store.item(
        "topic",
        new_capture["source"],
        old_capture,
        {"title": "From the first capture"},
        {"type": "extracted_chunk", "job_id": "old"},
    )
    members = {
        tuple(r) for r in store.db.execute("SELECT kind,record FROM edition_members WHERE edition=?", (edition,))
    }
    assert ("capture", new_capture["id"]) in members and ("item", iid) in members
    assert ("item", late) not in members and ("capture", old_capture) not in members
    # A later edition aligns against the re-fetched capture in turn.
    store.db.execute("UPDATE captures SET acquired='2026-11-21T00:00:00+00:00' WHERE id=?", (new_capture["id"],))
    store.db.execute("UPDATE search_runs SET state='succeeded'")
    opened(store, "2026-11-25")
    serve(
        monkeypatch,
        {
            TRACKER: "Updated November 25 with one more entry of 9 million dollars.\n"
            + added
            + PAGE
            + "Closing note added at the end of the page, 2026.\n"
        },
    )
    refetch(store)
    assert core.queue_extraction(store, "topic") == 2


def test_aligned_chunks_keep_surviving_chunks_and_rechunk_edited_regions():
    earlier = [chunk for _, _, chunk in core.chunks(PAGE)]
    assert len(earlier) >= 3
    assert core.aligned_chunks(PAGE, earlier) == [(chunk, True) for chunk in earlier]
    edited = PAGE.replace("Entry 5:", "Entry 5 (revised):", 1)
    pieces = core.aligned_chunks(edited, earlier)
    assert [reused for _, reused in pieces] == [False] + [True] * (len(earlier) - 1)
    assert pieces[0][0].startswith("Entry 0:") and "Entry 5 (revised):" in pieces[0][0]
    assert [chunk for chunk, reused in pieces if reused] == earlier[1:]
    # A removed page start, and a few changed characters between surviving chunks, are not new work.
    assert core.aligned_chunks(PAGE[len(earlier[0]) - 400 :], earlier) == [(chunk, True) for chunk in earlier[1:]]
    assert core.aligned_chunks("v2\n" + PAGE, earlier) == [(chunk, True) for chunk in earlier]


def test_refetch_selection_reasons_limit_and_age(store, monkeypatch):
    rules = topic_config.resolve(
        {
            "slug": "t",
            "collection": {
                "refetch": {
                    "urls": [ARTICLE + "?utm_source=x"],
                    "hosts": ["data.example.gov"],
                    "families": ["primary-series"],
                    "terms": ["Budget  Appendix"],
                }
            },
        }
    ).refetch
    assert rules.reason(ARTICLE) == "listed_url"
    assert rules.reason("https://api.data.example.gov/rows") == "host:data.example.gov"
    assert rules.reason("https://example.com/x", "", ["overview", "primary-series"]) == "family:primary-series"
    assert rules.reason("https://example.com/x", "FY2027 budget appendix") == "term:budget appendix"
    assert rules.reason(TRACKER) is None  # a given term list replaces the generic one
    generic = topic_config.resolve({"slug": "t"}).refetch
    assert (
        generic.reason("https://example.com/backtracker-story") is None
        and generic.reason("https://example.com/x", "Live Updates: hearing") == "term:live updates"
    )
    with pytest.raises(ValueError):
        topic_config.resolve({"slug": "t", "collection": {"refetch": {"urls": ["ftp://example.com/x"]}}})
    with pytest.raises(ValueError):
        topic_config.resolve({"slug": "t", "collection": {"refetch": {"pages": []}}})
    # Collector configuration never reaches the extraction request or its identity.
    assert core.context_identity(TOPIC) == core.context_identity(
        {**TOPIC, "collection": {"refetch": {"families": ["x"]}}}
    )

    write_topic(store.root, date_to=NEW, collection={"refetch": {"urls": [ARTICLE]}})
    refresh.open_edition(store, "topic", NEW)
    calls = serve(monkeypatch, {TRACKER: PAGE, ARTICLE: "An article that did change. " * 30})
    assert refetch(store, limit=1) == {"selected": 1, "reasons": {"term:tracker": 1}, "beyond_limit": 1, "skipped": {}}
    assert refetch(store, limit=1)["reasons"] == {"listed_url": 1}
    assert calls == [TRACKER, ARTICLE]
    # A page captured after a cutoff already reflects that window.
    edition = store.db.execute("SELECT * FROM editions").fetchone()
    plan = refresh.refetch_plan(
        store.db, "topic", topic_config.settings(store, "topic").refetch, OLD, edition["opened"]
    )
    assert plan["skipped"] == {"refetched": 2}
    assert refresh.refetch_plan(store.db, "topic", generic, "2020-01-01")["skipped"] == {
        "captured_after_cutoff": 1,
        "not_selected": 1,
    }


def test_transient_refetch_failure_is_retried_and_a_new_source_is_left_to_capture(store, monkeypatch):
    opened(store)
    store.source("topic", "https://example.org/new-tracker")
    store.db.commit()
    outcomes = [503, 200]

    def fake(url, pace=None):
        status = outcomes.pop(0)
        return (
            b"body %d" % status,
            PAGE if status == 200 else "",
            {"url": url, "mime": "text/html", "status": status},
            status,
        )

    monkeypatch.setattr(core, "retrieve", fake)
    assert refetch(store, tries=1)["skipped"] == {"no_readable_capture": 1, "not_selected": 1}
    again = refetch(store, tries=1)
    assert again["reasons"] == {"retry:term:tracker": 1}
    assert refetch(store)["skipped"]["refetched"] == 1
    # The failed response is saved, and never becomes the capture a later re-fetch is aligned to.
    states = [
        r[0]
        for r in store.db.execute(
            "SELECT state FROM captures WHERE level='direct_http' AND source=? ORDER BY rowid",
            (core.ident("source", TRACKER),),
        )
    ]
    assert states == ["succeeded", "failed", "succeeded"]


def run_cli(monkeypatch, capsys, root, *argv):
    monkeypatch.setattr(core, "ROOT", root)
    monkeypatch.setattr("facts.runtime.ROOT", root)
    monkeypatch.setattr("sys.argv", ["facts", *argv])
    cli.main()
    return capsys.readouterr().out


def test_cli_previews_read_only_then_opens_and_bounds_the_paid_step(store, monkeypatch, capsys):
    store.db.close()
    catalog = store.root / "storage/catalog.sqlite"

    def checkpointed():
        import sqlite3

        with sqlite3.connect(catalog) as db:
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return catalog.read_bytes()

    before = checkpointed()
    monkeypatch.setattr(cli, "Store", lambda *a, **k: pytest.fail("a preview must not open a writing store"))
    report = json.loads(run_cli(monkeypatch, capsys, store.root, "refresh", "--topic", "topic", "--date-to", NEW))
    assert (
        report["searches"]["to_run"] == 2
        and report["refetch"]["selected"] == 1
        and report["extraction"]["queued_by_moving_date_to"] == 0
    )
    listing = json.loads(
        run_cli(
            monkeypatch, capsys, store.root, "capture", "--topic", "topic", "--refetch", "--dry-run", "--date-to", NEW
        )
    )
    assert listing["sources"] == [{"url": TRACKER, "reason": "term:tracker"}]
    assert catalog.read_bytes() == before
    for argv, message in (
        (["refresh"], "one --topic"),
        (["refresh", "--topic", "topic", "--open"], "--date-to"),
        (["refresh", "--topic", "topic", "--search"], "positive --limit"),
        (["search", "--open"], "require refresh"),
        (["capture", "--refetch"], "one --topic"),
        (["capture", "--topic", "topic", "--refetch", "--date-to", NEW], "omit --date-to"),
    ):
        with pytest.raises(SystemExit):
            run_cli(monkeypatch, capsys, store.root, *argv)
        assert message in capsys.readouterr().err
    with pytest.raises(SystemExit, match="no edition"):
        run_cli(monkeypatch, capsys, store.root, "refresh", "--topic", "topic")
    assert catalog.read_bytes() == before

    monkeypatch.undo()
    monkeypatch.setattr(cli, "Store", lambda: core.Store(store.root))
    with pytest.raises(SystemExit, match="set it to"):
        run_cli(monkeypatch, capsys, store.root, "refresh", "--topic", "topic", "--date-to", NEW, "--open")
    write_topic(store.root, date_to=NEW)
    assert (
        json.loads(run_cli(monkeypatch, capsys, store.root, "refresh", "--topic", "topic", "--date-to", NEW, "--open"))[
            "search_runs_queued"
        ]
        == 2
    )
    pending = json.loads(
        run_cli(monkeypatch, capsys, store.root, "refresh", "--topic", "topic", "--search", "--dry-run", "--limit", "1")
    )
    assert pending["would_run"] == ["overview"] and pending["searches"]["to_run"] == 2
    # The preview names the run the paid command would send: fewest attempts first.
    import sqlite3

    with sqlite3.connect(catalog) as db:
        db.execute("UPDATE search_runs SET state='failed',attempts=1 WHERE family='overview'")
    assert json.loads(
        run_cli(monkeypatch, capsys, store.root, "refresh", "--topic", "topic", "--search", "--dry-run", "--limit", "1")
    )["would_run"] == ["cases"]
    with sqlite3.connect(catalog) as db:
        db.execute("UPDATE search_runs SET state='queued',attempts=0 WHERE family='overview'")
    monkeypatch.setattr(core, "parallel_search", lambda payload: {"search_id": "s", "results": []})
    assert (
        json.loads(
            run_cli(monkeypatch, capsys, store.root, "refresh", "--topic", "topic", "--search", "--limit", "1").split(
                "\n", 1
            )[1]
        )["ran"]
        == 1
    )
    status = json.loads(run_cli(monkeypatch, capsys, store.root, "refresh", "--topic", "topic"))
    assert (
        status["edition"]["date_to"] == NEW
        and status["searches"]["to_run"] == 1
        and status["searches"]["succeeded"] == 1
    )
    assert status["editions"][0]["search_runs"] == {"queued": 1, "succeeded": 1}
