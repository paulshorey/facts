import fcntl
import json

import pytest

from facts import cli, core, triage

TOPIC = {
    "schema_version": "topic.v1",
    "slug": "topic",
    "title": "Title",
    "request": "Collect figures",
    "date_from": "2025-01-20",
    "date_to": "2026-10-16",
    "languages": ["en"],
    "searches": [{"family": "one", "objective": "o", "search_queries": ["q"]}],
}
TEXT = "".join(f"Line {i} reports a figure of {i} dollars.\n" for i in range(900))


def set_topic(store, **changes):
    topic = {**TOPIC, **changes}
    store.db.execute(
        "INSERT INTO topics VALUES ('topic',?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload",
        (core.dumps(topic),),
    )
    store.db.commit()
    return topic


def add_capture(store, url, text=TEXT):
    return store.capture(store.source("topic", url), "direct_http", url.encode(), text)


def legacy_catalog(tmp_path, states=("succeeded", "split", "deferred")):
    """Jobs as the previous queue wrote them: ID hashed from the whole topic payload, no identity row."""
    store = core.Store(tmp_path)
    set_topic(store)
    capture = add_capture(store, "https://example.com/a")
    payload = store.db.execute("SELECT payload FROM topics").fetchone()[0]
    for index, (_, _, chunk) in enumerate(core.chunks(TEXT)):
        artifact = store.put(chunk)
        job = core.ident("extract", "topic", payload, capture, index, artifact, core.PROMPT_VERSION, core.MODEL)
        store.db.execute(
            "INSERT INTO extraction_jobs(id,topic,capture,chunk,text_artifact,prompt_version,state) VALUES (?,?,?,?,?,?,?)",
            (job, "topic", capture, index, artifact, core.PROMPT_VERSION, states[index % len(states)]),
        )
    store.db.commit()
    return store


def jobs(store):
    return {tuple(r) for r in store.db.execute("SELECT id,state FROM extraction_jobs")}


def test_existing_jobs_are_recognized_and_search_or_window_edits_queue_nothing(tmp_path):
    store = legacy_catalog(tmp_path)
    before = jobs(store)
    assert len(before) > 2
    assert core.queue_extraction(store, "topic") == 0
    assert jobs(store) == before
    assert {r[0] for r in store.db.execute("SELECT basis FROM extraction_identities")} == {"adopted"}
    assert store.db.execute("SELECT count(*) FROM extraction_identities").fetchone()[0] == len(before)
    set_topic(store, searches=TOPIC["searches"] + [{"family": "two", "objective": "o2", "search_queries": ["q2"]}])
    assert core.queue_extraction(store, "topic") == 0
    set_topic(store, date_to="2026-12-31")
    assert core.queue_extraction(store, "topic") == 0
    assert jobs(store) == before


def test_new_jobs_keep_one_identity_until_the_request_context_changes(tmp_path):
    store = core.Store(tmp_path)
    set_topic(store)
    add_capture(store, "https://example.com/a")
    count = core.queue_extraction(store, "topic")
    assert count == len(list(core.chunks(TEXT))) == len(jobs(store))
    set_topic(store, date_to="2027-01-01", searches=[])
    assert core.queue_extraction(store, "topic") == 0
    # Only a capture without jobs adds work.
    add_capture(store, "https://example.com/b", "Another source. " * 100)
    assert core.queue_extraction(store, "topic") == 1
    # The request text is sent with every chunk, so changing it is new work for all of them.
    set_topic(store, request="Collect something else")
    assert core.queue_extraction(store, "topic") == count + 1
    assert core.queue_extraction(store, "topic") == 0
    assert store.db.execute("SELECT count(*) FROM extraction_contexts").fetchone()[0] == 2
    contexts = [json.loads(r[0]) for r in store.db.execute("SELECT context FROM extraction_contexts")]
    assert all("searches" not in c and "date_to" not in c for c in contexts)


def test_dispatch_context_is_the_topic_without_searches():
    assert core.extraction_context(TOPIC) == {k: v for k, v in TOPIC.items() if k != "searches"}
    assert core.context_identity(TOPIC)[0] == core.context_identity({**TOPIC, "searches": [], "date_to": None})[0]
    assert core.context_identity(TOPIC)[0] != core.context_identity({**TOPIC, "date_from": None})[0]


def test_legacy_job_reserved_under_another_model_is_not_this_models_work(tmp_path):
    store = legacy_catalog(tmp_path, states=("succeeded",))
    job = store.db.execute("SELECT id FROM extraction_jobs ORDER BY chunk LIMIT 1").fetchone()[0]
    store.attempt("normalize_reservation", job, "reserved", metadata={"model": "another/model"})
    store.db.commit()
    assert core.queue_extraction(store, "topic") == 1
    assert (
        store.db.execute("SELECT model FROM extraction_identities WHERE job=?", (job,)).fetchone()[0] == "another/model"
    )


def test_plan_reads_a_legacy_catalog_without_writing(tmp_path):
    store = legacy_catalog(tmp_path)
    store.db.execute("DROP TABLE extraction_identities")
    store.db.execute("DROP TABLE extraction_contexts")
    store.db.commit()
    store.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    store.db.close()
    catalog = tmp_path / "storage/catalog.sqlite"
    before = catalog.read_bytes()
    reader = triage.CatalogReader(tmp_path)
    planned = [e for e in core.plan_extraction(reader, "topic") if "job" in e]
    reader.db.close()
    assert planned and not any(e["new"] for e in planned)
    assert catalog.read_bytes() == before


@pytest.fixture
def busy_root(tmp_path, monkeypatch):
    """A catalog whose writer lock another open file description holds."""
    store = core.Store(tmp_path)
    set_topic(store)
    capture = add_capture(store, "https://example.com/a")
    store.item(
        "topic",
        store.db.execute("SELECT id FROM sources").fetchone()[0],
        capture,
        {"kind": "fact", "title": "Saved fact"},
        {"type": "fixture"},
    )
    store.db.commit()
    store.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    store.db.close()
    (tmp_path / "topics").mkdir()
    (tmp_path / "topics/new.json").write_text(json.dumps({**TOPIC, "slug": "new"}))
    (tmp_path / "storage/locks").mkdir()
    monkeypatch.setattr("facts.core.ROOT", tmp_path)
    with (tmp_path / "storage/locks/collector.lock").open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield tmp_path


def tree(root):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if not p.name.endswith(("-wal", "-shm")))


@pytest.mark.parametrize("command", ["status", "items", "sources"])
def test_read_commands_run_under_a_held_writer_lock_and_write_nothing(busy_root, monkeypatch, capsys, command):
    def forbidden(*args):
        raise AssertionError("read command constructed the writing Store")

    monkeypatch.setattr(cli, "Store", forbidden)
    catalog = busy_root / "storage/catalog.sqlite"
    before, files = catalog.read_bytes(), tree(busy_root)
    monkeypatch.setattr("sys.argv", ["facts", command])
    cli.main()
    output = capsys.readouterr().out
    assert catalog.read_bytes() == before and tree(busy_root) == files
    if command == "status":
        # The unloaded topic file is not applied by a status call.
        assert list(json.loads(output)["topics"]) == ["topic"]
    elif command == "items":
        assert json.loads(output)["title"] == "Saved fact"
    else:
        assert json.loads(output)["url"] == "https://example.com/a"


def test_writing_command_still_refuses_a_held_lock(busy_root, monkeypatch):
    monkeypatch.setattr("facts.runtime.ROOT", busy_root)
    monkeypatch.setattr("sys.argv", ["facts", "export"])
    with pytest.raises(RuntimeError, match="Another collector/backup writer"):
        cli.main()


def test_read_command_on_a_root_without_catalog_creates_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr("facts.core.ROOT", tmp_path)
    monkeypatch.setattr("sys.argv", ["facts", "status"])
    with pytest.raises(SystemExit, match="facts init"):
        cli.main()
    assert list(tmp_path.iterdir()) == []


def test_adopt_uses_saved_topic_and_never_queues_uncovered_capture(tmp_path):
    store = legacy_catalog(tmp_path)
    add_capture(store, "https://example.com/uncovered")
    before = jobs(store)
    (tmp_path / "topics").mkdir()
    (tmp_path / "topics/topic.json").write_text(json.dumps({**TOPIC, "title": "New"}))
    assert core.adopt_extractions(store) == {"topic": len(before)}
    assert core.adopt_extractions(store) == {"topic": 0}
    assert jobs(store) == before
    assert {r[0] for r in store.db.execute("SELECT context_digest FROM extraction_identities")} == {
        core.context_identity(TOPIC)[0]
    }


@pytest.mark.parametrize("changed", ["request", "model", "prompt_version"])
def test_stale_roots_and_split_descendants_never_dispatch(tmp_path, monkeypatch, changed):
    from facts.extraction import dispatch_rows

    store = legacy_catalog(tmp_path, states=("queued",))
    parent = store.db.execute("SELECT * FROM extraction_jobs ORDER BY chunk LIMIT 1").fetchone()
    children = core.split_job(store, parent)
    store.db.execute("UPDATE extraction_jobs SET state='split' WHERE id=?", (parent["id"],))
    store.db.commit()
    # Loading a changed topic preserves the pre-edit baseline, even before the explicit migration.
    (tmp_path / "topics").mkdir()
    edit = {"request": "A new request"} if changed == "request" else {}
    (tmp_path / "topics/topic.json").write_text(json.dumps({**TOPIC, **edit}))
    if changed != "request":
        core.adopt_extractions(store)
        monkeypatch.setattr(core, "MODEL" if changed == "model" else "PROMPT_VERSION", "changed")
    store.load_topics()
    options = dict(maximum=0, input_rate=1, output_rate=1, existing_only=True)
    before = jobs(store)
    report = core.normalize(store, "topic", 1, 1, **options)
    assert report["scheduled"] == 0 and report["state"] == "finished"
    assert jobs(store) == before
    assert store.db.execute("SELECT count(*) FROM attempts WHERE stage='dispatch_identity'").fetchone()[0] >= len(
        children
    )
    assert core.queue_extraction(store, "topic") > 0
    choices = dispatch_rows(store, "topic", 1, retry_failed=True)
    assert len(choices) == 1 and choices[0]["id"] not in dict(before)
    if changed == "request":
        set_topic(store)
        assert children[0]["job_id"] in {r["id"] for r in dispatch_rows(store, "topic", 100, False)}


def test_existing_unopenable_catalog_reports_open_failure(tmp_path, monkeypatch):
    (tmp_path / "storage/catalog.sqlite").mkdir(parents=True)
    monkeypatch.setattr(core, "ROOT", tmp_path)
    monkeypatch.setattr("sys.argv", ["facts", "status"])
    with pytest.raises(SystemExit, match="Cannot open storage/catalog.sqlite for reading"):
        cli.main()


def test_equivalent_legacy_roots_prefer_completed_work_over_split_children(tmp_path):
    from facts.extraction import dispatch_rows

    store = legacy_catalog(tmp_path, states=("queued",))
    parent = store.db.execute("SELECT * FROM extraction_jobs ORDER BY chunk LIMIT 1").fetchone()
    core.split_job(store, parent)
    store.db.execute("UPDATE extraction_jobs SET state='split' WHERE id=?", (parent["id"],))
    store.db.execute(
        """INSERT INTO extraction_jobs(id, topic, capture, chunk, text_artifact, prompt_version, state)
        VALUES ('completed-copy','topic',?,?,?,?, 'succeeded')""",
        (parent["capture"], parent["chunk"], parent["text_artifact"], parent["prompt_version"]),
    )
    store.db.commit()
    core.adopt_extractions(store)
    assert all(row["chunk"] != parent["chunk"] for row in dispatch_rows(store, "topic", 10, True))


def equivalent_roots(store, copy_state="queued", attempts=0):
    parent = store.db.execute("SELECT * FROM extraction_jobs ORDER BY chunk LIMIT 1").fetchone()
    store.db.execute(
        """INSERT INTO extraction_jobs(id,topic,capture,chunk,text_artifact,prompt_version,state,attempts)
        VALUES ('other-copy','topic',?,?,?,?,?,?)""",
        (parent["capture"], parent["chunk"], parent["text_artifact"], parent["prompt_version"], copy_state, attempts),
    )
    other = store.db.execute("SELECT * FROM extraction_jobs WHERE id='other-copy'").fetchone()
    core.adopt_extractions(store)
    return parent, other


@pytest.mark.parametrize("attempts, retry, selected", [(1, False, []), (1, True, ["other-copy"]), (2, True, [])])
def test_legacy_alias_respects_paid_attempts_and_retry(tmp_path, attempts, retry, selected):
    from facts.extraction import dispatch_rows

    store = legacy_catalog(tmp_path, states=("queued",))
    parent, _ = equivalent_roots(store, "failed", attempts)
    assert [
        row["id"] for row in dispatch_rows(store, "topic", 100, retry) if row["chunk"] == parent["chunk"]
    ] == selected


def test_equivalent_split_roots_share_child_progress(tmp_path):
    from facts.extraction import dispatch_rows

    store = legacy_catalog(tmp_path, states=("queued",))
    parent, other = equivalent_roots(store)
    children = core.split_job(store, parent)
    equivalents = core.split_job(store, other)
    store.db.execute("UPDATE extraction_jobs SET state='split' WHERE id IN (?,?)", (parent["id"], other["id"]))
    store.db.execute("UPDATE extraction_jobs SET state='running',attempts=1 WHERE id=?", (equivalents[0]["job_id"],))
    store.db.execute("UPDATE extraction_jobs SET state='succeeded',attempts=1 WHERE id=?", (children[1]["job_id"],))
    store.db.commit()
    selected = [row["id"] for row in dispatch_rows(store, "topic", 100, True) if row["chunk"] == parent["chunk"]]
    assert len(selected) == len(children) - 2
    assert all(
        (a["job_id"] in selected) + (b["job_id"] in selected) == int(i >= 2)
        for i, (a, b) in enumerate(zip(children, equivalents, strict=True))
    )


def test_historical_and_incomplete_splits_leave_other_jobs_runnable(tmp_path):
    from facts.extraction import dispatch_rows

    store = legacy_catalog(tmp_path, states=("queued",))
    parents = store.db.execute("SELECT * FROM extraction_jobs ORDER BY chunk LIMIT 2").fetchall()
    first = core.split_job(store, parents[0])
    store.db.execute(
        "UPDATE attempts SET metadata=? WHERE stage='split_extraction' AND target=?",
        (core.dumps({"children": [{"job_id": c["job_id"]} for c in first]}), parents[0]["id"]),
    )
    store.attempt("split_extraction", parents[1]["id"], "succeeded", metadata={"children": [{"job_id": "missing"}]})
    store.db.executemany("UPDATE extraction_jobs SET state='split' WHERE id=?", [(p["id"],) for p in parents])
    store.db.commit()
    core.adopt_extractions(store)
    selected = dispatch_rows(store, "topic", 100, False)
    assert {r["id"] for r in selected if r["chunk"] == 0} == {c["job_id"] for c in first}
    assert any(r["chunk"] > 1 for r in selected)
    record = store.db.execute(
        "SELECT metadata FROM attempts WHERE stage='dispatch_identity' AND target=?", (parents[1]["id"],)
    ).fetchone()
    assert json.loads(record[0])["reason"] == "incomplete_or_divergent_split_plan"


def test_status_separates_the_dispatchable_queue_from_identity_exclusions_without_writing(tmp_path):
    from facts.extraction import dispatch_rows

    store = legacy_catalog(tmp_path, states=("queued",))
    core.adopt_extractions(store)
    total = len(jobs(store))
    reader = triage.CatalogReader(tmp_path)

    def queue():
        topic = core.status(reader)["topics"]["topic"]
        assert topic["extraction_jobs"]["queued"] == sum(
            [
                topic["extraction_queue"]["dispatchable"],
                topic["extraction_queue"]["attempts_exhausted"],
                *topic["extraction_queue"]["excluded_by_identity"].values(),
            ]
        )
        return topic["extraction_queue"]

    assert queue() == {"dispatchable": total, "excluded_by_identity": {}, "attempts_exhausted": 0}
    store.db.execute(
        "UPDATE extraction_jobs SET attempts=2 WHERE id=(SELECT id FROM extraction_jobs ORDER BY chunk LIMIT 1)"
    )
    store.db.commit()
    assert queue() == {"dispatchable": total - 1, "excluded_by_identity": {}, "attempts_exhausted": 1}
    # A changed request leaves the old jobs queued; no run under the new request will send them.
    set_topic(store, request="A new request")
    written = store.db.execute("SELECT count(*) FROM attempts").fetchone()[0]
    assert queue() == {
        "dispatchable": 0,
        "excluded_by_identity": {"no_dispatchable_root": total - 1},
        "attempts_exhausted": 1,
    }
    assert store.db.execute("SELECT count(*) FROM attempts").fetchone()[0] == written
    assert dispatch_rows(store, "topic", 100, False) == []
    queued = core.queue_extraction(store, "topic")
    store.db.commit()
    report = queue()
    assert report["dispatchable"] == queued == len(dispatch_rows(store, "topic", 10**6, False))
    assert report["excluded_by_identity"] == {"no_dispatchable_root": total - 1}
    reader.db.close()


def test_status_counts_legacy_jobs_as_the_run_that_adopts_them_would(tmp_path):
    from facts.extraction import dispatch_rows

    store = legacy_catalog(tmp_path, states=("queued", "queued", "succeeded"))
    # Another ID for the first chunk's work, as a legacy catalog can hold; only one copy is sent.
    first = store.db.execute("SELECT * FROM extraction_jobs ORDER BY chunk LIMIT 1").fetchone()
    store.db.execute(
        "INSERT INTO extraction_jobs(id,topic,capture,chunk,text_artifact,prompt_version,state) VALUES (?,?,?,?,?,?,?)",
        (
            "extract_duplicate",
            "topic",
            first["capture"],
            first["chunk"],
            first["text_artifact"],
            first["prompt_version"],
            "queued",
        ),
    )
    store.db.commit()
    assert store.db.execute("SELECT count(*) FROM extraction_identities").fetchone()[0] == 0
    reader = triage.CatalogReader(tmp_path)
    before = core.status(reader)["topics"]["topic"]
    assert not reader.db.in_transaction
    assert store.db.execute("SELECT count(*) FROM extraction_identities").fetchone()[0] == 0
    assert before["extraction_queue"]["excluded_by_identity"] == {"equivalent_job_history": 1}
    core.adopt_extractions(store)
    selected = dispatch_rows(store, "topic", 10**6, False)
    assert before["extraction_queue"]["dispatchable"] == len(selected) > 0
    assert core.status(reader)["topics"]["topic"]["extraction_queue"] == before["extraction_queue"]
    reader.db.close()


def test_status_reports_no_queue_split_for_a_catalog_without_identity_tables(tmp_path):
    store = legacy_catalog(tmp_path, states=("queued",))
    store.db.execute("DROP TABLE extraction_identities")
    store.db.execute("DROP TABLE extraction_contexts")
    store.db.commit()
    topic = core.status(store)["topics"]["topic"]
    assert topic["extraction_queue"] is None and topic["extraction_jobs"]["queued"] > 0
