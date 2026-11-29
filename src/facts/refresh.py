"""Editions: bring a topic up to date without restarting it.

An edition records one evidence window of a topic (``date_to`` and the cutoff before it).
Opening one queues a new recorded run of each of the topic's searches for the new window
and makes selected, already captured sources eligible to be fetched again. Earlier search
results, captures, jobs and items stay as they are; records created afterwards are
attributed to the edition in ``edition_members``.

``plan`` and ``refetch_plan`` only read, and work on a catalog that has no edition tables
yet. ``open_edition`` writes locally without any network request. ``run_searches`` is the
paid step and needs an explicit limit.
"""

from __future__ import annotations

import concurrent.futures as futures
import json
import re
from datetime import date, datetime, timedelta, timezone

from . import core, topic_config
from .runtime import exclusive_writer

REFETCH_LIMIT = 25  # sources fetched again per run unless a limit is given
SEARCH_RUN_ATTEMPTS = 3  # tries of one search run before it is left failed
CUTOFF_SENTENCE = re.compile(r"\s*Evidence cutoff (\d{4}-\d{2}-\d{2})\.")


def has_table(db, name):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def editions(db, topic):
    """A topic's editions, oldest first. Empty before the first refresh."""
    if not has_table(db, "editions"):
        return []
    return [dict(row) for row in db.execute("SELECT * FROM editions WHERE topic=? ORDER BY date_to", (topic,))]


def checked_date(value):
    try:
        parsed = date.fromisoformat(value)
    except TypeError, ValueError:
        raise ValueError(f"Expected a cutoff date as YYYY-MM-DD, got {value!r}") from None
    if parsed > datetime.now(timezone.utc).date() + timedelta(days=1):
        raise ValueError(f"An evidence cutoff cannot be in the future: {value}")
    return parsed.isoformat()


def previous_cutoff(db, topic, date_to, definition=None):
    """The cutoff the new window starts from: the latest earlier edition, else the topic
    definition last loaded into the catalog, else the earliest start among the searches
    of ``definition`` that ran: the cutoff a search states, or the day it succeeded.

    Every collector command reloads every topic file, so the stored definition may already
    hold the new cutoff when the edition is opened; a search's saved request never changes."""
    earlier = [e["date_to"] for e in editions(db, topic) if e["date_to"] < date_to]
    if earlier:
        return earlier[-1]
    row = db.execute("SELECT payload FROM topics WHERE id=?", (topic,)).fetchone()
    stored = json.loads(row[0]).get("date_to") if row else None
    if stored and stored < date_to:
        return stored
    defined = {core.ident("search", topic, query) for query in (definition or {}).get("searches", [])}
    starts = set()  # of the searches an edition runs again, never a follow-up promoted later
    for sid, payload, updated in db.execute(
        "SELECT id,payload,updated FROM searches WHERE topic=? AND state='succeeded'", (topic,)
    ):
        if sid in defined:
            stated = CUTOFF_SENTENCE.findall(json.loads(payload).get("objective") or "")
            starts.add(max(stated) if stated else (updated or "")[:10])
    starts = {day for day in starts if day and day < date_to}
    return min(starts) if starts else None


def windowed(query, since, until):
    """The request an edition sends for one topic search.

    Parallel's Search API filters by publication date only from a start date
    (``advanced_settings.source_policy.after_date``, inclusive); it has no end date, so the
    end of the window is stated in the objective and each result's ``publish_date`` is kept.
    The definition's own "Evidence cutoff" sentence is replaced, never edited in place.
    """
    objective = CUTOFF_SENTENCE.sub("", query["objective"]).strip()
    window = f"on or after {since} and on or before {until}" if since else f"on or before {until}"
    payload = {
        **query,
        "objective": f"{objective} Return only material published or updated {window}. Evidence cutoff {until}.",
    }
    if since:  # beside any settings the search defines, such as a domain list
        settings = query.get("advanced_settings") or {}
        payload["advanced_settings"] = {
            **settings,
            "source_policy": {**(settings.get("source_policy") or {}), "after_date": since},
        }
    return payload


def search_plan(db, topic, definition, edition_id):
    """Which of the topic's defined searches an edition runs again, and which it leaves alone."""
    done = {}
    if edition_id and has_table(db, "search_runs"):
        done = {
            r[0]: (r[1], r[2])
            for r in db.execute("SELECT search,state,attempts FROM search_runs WHERE edition=?", (edition_id,))
        }
    states = dict(db.execute("SELECT id,state FROM searches WHERE topic=?", (topic,)).fetchall())
    defined, plan = set(), {"to_run": [], "succeeded": 0, "failed_out": 0, "never_run": 0}
    for query in definition.get("searches", []):
        sid = core.ident("search", topic, query)
        defined.add(sid)
        state, attempts = done.get(sid, ("queued", 0))
        if states.get(sid) != "succeeded":
            plan["never_run"] += 1  # its first run belongs to `facts search`, not to an edition
        elif state == "succeeded":
            plan["succeeded"] += 1
        elif attempts >= SEARCH_RUN_ATTEMPTS:
            plan["failed_out"] += 1
        else:
            plan["to_run"].append((sid, query))
    plan["not_in_definition"] = sum(1 for sid in states if sid not in defined)  # follow-ups and removed searches
    return plan


def refetch_plan(db, topic, rules, date_to, opened=None, max_attempts=core.CAPTURE_MAX_ATTEMPTS):
    """Which captured sources an edition fetches again, and why, in the shape of
    ``core.capture_plan`` so the same runner, pacing and summary apply.

    A source qualifies when it has a readable direct capture, that capture predates the
    new cutoff, ``rules`` (the topic's ``collection.refetch``) select it, and the edition has
    not settled it yet. Transient failures since ``opened`` are retried like first captures.
    """
    rows = db.execute(
        """SELECT s.*, group_concat(DISTINCT t.family) families FROM sources s JOIN topic_sources t ON t.source=s.id
                         WHERE t.topic=? GROUP BY s.id ORDER BY s.rowid""",
        (topic,),
    ).fetchall()
    latest, history = {}, {}
    for source, acquired in db.execute(
        "SELECT source,max(acquired) FROM captures WHERE level='direct_http' AND state='succeeded' AND text_artifact IS NOT NULL GROUP BY source"
    ):
        latest[source] = acquired
    for target, started, metadata in db.execute(
        "SELECT target,started,metadata FROM attempts WHERE stage='capture' ORDER BY started,rowid"
    ):
        history.setdefault(target, []).append((started, json.loads(metadata)))
    cooling = core.cooling_hosts({target: [entry for _, entry in entries] for target, entries in history.items()})
    fresh, retries, skipped = [], [], {}
    for row in rows:
        why = rules.reason(row["url"], row["title"], (row["families"] or "").split(","))
        tried = [entry for started, entry in history.get(row["id"], []) if opened and started >= opened]
        last = tried[-1] if tried else None
        if row["id"] not in latest:
            reason = "no_readable_capture"  # first captures and their retries belong to `facts capture`
        elif not why:
            reason = "not_selected"
        elif any("status" in entry and not core.transient_status(entry["status"]) for entry in tried):
            reason = "refetched"
        elif latest[row["id"]][:10] > date_to:
            reason = "captured_after_cutoff"
        elif cooling and core.host_key(row["url"]) in cooling:
            reason = "host_cooling_down"
        elif last is None:
            fresh.append((latest[row["id"]], row, why))
            continue
        elif "error" in last and not last.get("retryable", not last["error"].startswith("ValueError:")):
            reason = "permanent_error"
        elif len(tried) >= max_attempts:
            reason = "attempts_exhausted"
        else:
            retries.append((len(tried), row, "retry:" + why))
            continue
        skipped[reason] = skipped.get(reason, 0) + 1
    fresh.sort(key=lambda entry: entry[0])  # stable: the oldest capture first
    retries.sort(key=lambda entry: entry[0])
    return {
        "selected": [(row, why) for _, row, why in fresh + retries],
        "skipped": skipped,
        "cooling": cooling,
        "refetch": True,
    }


def extraction_check(reader, topic, definition):
    """How many chunks a queue run would add now, and how many more once ``definition``
    (the topic file with the new cutoff, as opening loads it) is in place. Reads every
    planned chunk; writes nothing.

    A job's identity includes the request context's digest, so the cutoff queues existing
    chunks only if it changes that digest, and then it queues all of them."""
    total = uncovered = 0
    stored = None
    for entry in core.plan_extraction(reader, topic):
        if "legacy" in entry:
            stored = entry["context_digest"]
        else:
            total += 1
            uncovered += entry["new"]
    moved = core.context_identity(definition)[0] != stored
    return {
        "chunks": total,
        "uncovered_now": uncovered,
        "uncovered_after_moving_date_to": total if moved else uncovered,
        "queued_by_moving_date_to": total if moved else 0,
    }


def trace(db, topic):
    """What each edition of a topic collected: its search runs by state and its new records by kind."""
    report = []
    for edition in editions(db, topic):
        runs = dict(
            db.execute(
                "SELECT state,count(*) FROM search_runs WHERE edition=? GROUP BY state", (edition["id"],)
            ).fetchall()
        )
        records = dict(
            db.execute(
                "SELECT kind,count(*) FROM edition_members WHERE edition=? GROUP BY kind", (edition["id"],)
            ).fetchall()
        )
        report.append({**edition, "search_runs": runs, "records": records})
    return report


def plan(reader, topic, date_to=None, limit=REFETCH_LIMIT, check_extraction=True):
    """Read-only preview of refreshing a topic to ``date_to`` (default: its open edition)."""
    db = reader.db
    stored = db.execute("SELECT payload FROM topics WHERE id=?", (topic,)).fetchone()
    if not stored:
        raise ValueError(f"Unknown topic {topic!r}; run `facts init` after adding its definition")
    definition = topic_config.definition(reader, topic)
    known = editions(db, topic)
    if date_to is None:
        if not known:
            raise ValueError(f"{topic} has no edition; pass --date-to with the new evidence cutoff")
        current = known[-1]
    else:
        date_to = checked_date(date_to)
        current = next((e for e in known if e["date_to"] == date_to), None)
        if known and not current and date_to <= known[-1]["date_to"]:
            raise ValueError(
                f"{topic} already has an edition through {known[-1]['date_to']}; a new cutoff must be later"
            )
    if current:
        date_to, since = current["date_to"], current["previous_date_to"]
    else:
        since = previous_cutoff(db, topic, date_to, definition)
    unsent = len(pending_runs(db, topic)[1]) if known else 0  # `open_edition` refuses a later cutoff while these remain
    searches = search_plan(db, topic, definition, current and current["id"])
    refetch = refetch_plan(db, topic, topic_config.resolve(definition).refetch, date_to, current and current["opened"])
    report = {
        "topic": topic,
        "edition": {
            "id": current["id"] if current else None,
            "opened": current["opened"] if current else None,
            "date_from": definition.get("date_from"),
            "date_to": date_to,
            "previous_date_to": since,
        },
        "topic_file_date_to": definition.get("date_to"),
        "ready_to_open": current is known[-1] if current else definition.get("date_to") == date_to and not unsent,
        "pending_runs_in_open_edition": unsent,
        "searches": {
            "to_run": len(searches["to_run"]),
            "after_date": since,
            "families": [query["family"] for _, query in searches["to_run"]],
            **{k: v for k, v in searches.items() if k != "to_run"},
        },
        "refetch": {
            "limit": limit,
            **core.plan_summary(refetch, limit),
            "sources": [
                {"url": row["url"], "reason": why} for row, why in refetch["selected"][: limit if limit >= 0 else None]
            ],
        },
        "editions": trace(db, topic),
    }
    if check_extraction:
        report["extraction"] = extraction_check(reader, topic, {**definition, "date_to": date_to})
    return report


@exclusive_writer
def open_edition(store, topic, date_to):
    """Record an edition and queue its search runs. No network request.

    The topic file is the place the cutoff is chosen: its ``date_to`` must already be the
    date given here, so the window sent to the extraction model and the recorded edition
    cannot disagree. Opening the same edition again changes nothing.
    """
    date_to = checked_date(date_to)
    definition = topic_config.definition(store, topic)
    if (
        not (store.root / "topics" / f"{topic}.json").exists()
        and not store.db.execute("SELECT 1 FROM topics WHERE id=?", (topic,)).fetchone()
    ):
        raise ValueError(f"Unknown topic {topic!r}")
    if definition.get("date_to") != date_to:
        raise ValueError(
            f"topics/{topic}.json has date_to {definition.get('date_to')!r}; set it to {date_to} before opening that edition"
        )
    known = editions(store.db, topic)
    current = next((e for e in known if e["date_to"] == date_to), None)
    if known and not current and date_to <= known[-1]["date_to"]:
        raise ValueError(f"{topic} already has an edition through {known[-1]['date_to']}; a new cutoff must be later")
    if current and current is not known[-1]:
        raise ValueError(
            f"{topic} has a later edition through {known[-1]['date_to']}; an earlier one cannot be opened again"
        )
    if known and not current:
        unsent = len(pending_runs(store.db, topic)[1])
        if unsent:  # `--search` sends only the latest edition, so these would never cover their window
            raise ValueError(
                f"{topic}'s edition through {known[-1]['date_to']} still has {unsent} pending search runs; "
                f"send them with `facts refresh --topic {topic} --search --limit {unsent}` before opening the next"
            )
    since = (
        current["previous_date_to"] if current else previous_cutoff(store.db, topic, date_to, definition)
    )  # before the reload below
    store.load_topics()
    edition = core.ident("edition", topic, date_to)
    with store.db:
        store.db.execute(
            "INSERT OR IGNORE INTO editions VALUES (?,?,?,?,?,?)",
            (edition, topic, definition.get("date_from"), date_to, since, core.now()),
        )
        queued = 0
        for sid, query in search_plan(store.db, topic, definition, edition)["to_run"]:
            queued += store.db.execute(
                "INSERT OR IGNORE INTO search_runs(id,search,edition,topic,family,payload) VALUES (?,?,?,?,?,?)",
                (
                    core.ident("search-run", edition, sid),
                    sid,
                    edition,
                    topic,
                    query["family"],
                    core.dumps(windowed(query, since, date_to)),
                ),
            ).rowcount
    return {
        "topic": topic,
        "edition": edition,
        "date_to": date_to,
        "previous_date_to": since,
        "already_open": bool(current),
        "search_runs_queued": queued,
    }


def pending_runs(db, topic):
    edition = editions(db, topic)
    if not edition:
        raise ValueError(
            f"{topic} has no open edition; run `facts refresh --topic {topic} --date-to <date> --open` first"
        )
    return edition[-1], db.execute(
        """SELECT * FROM search_runs WHERE edition=? AND state IN ('queued','failed') AND attempts<?
                                      ORDER BY attempts,rowid""",
        (edition[-1]["id"], SEARCH_RUN_ATTEMPTS),
    ).fetchall()


@exclusive_writer
def run_searches(store, topic, limit, workers=4):
    """Paid: send up to ``limit`` of the open edition's pending search runs."""
    if topic == "all" or limit <= 0:
        raise ValueError("Edition searches require one topic and a positive limit")
    edition, rows = pending_runs(store.db, topic)
    rows = rows[:limit]
    report = {"topic": topic, "edition": edition["id"], "ran": 0, "failed": 0, "results": 0, "new_sources": 0}
    with futures.ThreadPoolExecutor(max_workers=workers) as pool:
        pending = {pool.submit(core.parallel_search, json.loads(row["payload"])): row for row in rows}
        for future in futures.as_completed(pending):
            row = pending[future]
            try:
                data = future.result()
            except Exception as error:
                message = f"{type(error).__name__}: {str(error)[:400]}"
                store.db.execute(
                    "UPDATE search_runs SET state='failed',attempts=attempts+1,error=?,updated=? WHERE id=?",
                    (message, core.now(), row["id"]),
                )
                report["failed"] += 1
                print(f"search run FAILED {row['family']}: {message}", flush=True)
            else:
                with store.db:  # a storage failure propagates and leaves this run queued
                    artifact = store.put(data)
                    fresh = core.save_search_results(store, topic, row["family"], row["search"], data, run=row)
                    store.db.execute(
                        "UPDATE search_runs SET state='succeeded',attempts=attempts+1,artifact=?,error=NULL,updated=? WHERE id=?",
                        (artifact, core.now(), row["id"]),
                    )
                report["ran"] += 1
                report["results"] += len(data.get("results", []))
                report["new_sources"] += fresh
                print(
                    f"search run {topic} {row['family']}: {len(data.get('results', []))} results, {fresh} new sources",
                    flush=True,
                )
            store.db.commit()
    return report


@exclusive_writer
def refetch_sources(store, topic, limit=REFETCH_LIMIT, workers=6, **options):
    """Fetch again up to ``limit`` of the open edition's selected sources (free, direct HTTP)."""
    known = editions(store.db, topic)
    if topic == "all" or not known:
        raise ValueError("Re-fetch requires one topic with an open edition")
    rules = topic_config.settings(store, topic).refetch
    selection = refetch_plan(store.db, topic, rules, known[-1]["date_to"], known[-1]["opened"])
    core.capture_sources(store, topic, limit, workers, plan=selection, **options)
    return core.plan_summary(selection, limit)
