"""Bounded paid extraction. Reservations survive interruption; retries are explicit."""

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from decimal import Decimal
import json
import os
import sqlite3
from uuid import uuid4

import httpx

from . import core


def amount(value, name, zero=False):
    try:
        value = Decimal(str(value))
    except Exception:
        raise ValueError("Configure " + name) from None
    if not value.is_finite() or value < 0 or (not zero and value == 0):
        raise ValueError("Invalid " + name)
    return value


def reservation(body, input_rate, output_rate):
    # UTF-8 byte count deliberately overestimates ordinary text tokenization;
    # extra framing and reasoning allowance is conservative, not a provider quote.
    prompt_bound = len(core.dumps(body).encode()) + 4096
    return Decimal(3) * (prompt_bound * input_rate + (body["max_tokens"] + 4096) * output_rate) / 1000000


def split_plan(records, jobs):
    """Recover the ordered child IDs; early split records may lack range offsets."""
    plan = ()
    for metadata in records:
        try:
            children = json.loads(metadata)["children"]
            ids = tuple(child["job_id"] for child in children)
            if not ids or any(job not in jobs for job in ids) or (plan and plan != ids):
                return ()
        except ValueError, KeyError, TypeError:
            return ()
        plan = ids
    return plan


def dispatch_plan(db, topic, preview=False):
    """Which jobs the current context, model and prompt can send. Reads only.

    Returns the context digest, the dispatchable job IDs, every job ID whose identity was
    examined, and split parents whose recorded children do not agree; None for an unknown topic.

    A `normalize` run stores identities for legacy jobs before it selects. `preview` counts
    those jobs as that run would after adopting them, without storing anything.
    """
    payload = db.execute("SELECT payload FROM topics WHERE id=?", (topic,)).fetchone()
    if payload is None:
        return None
    digest, _ = core.context_identity(json.loads(payload[0]))
    # A legacy catalog can have several IDs for the same paid work. Reconcile
    # their state at every split depth before choosing a dispatchable copy.
    groups = defaultdict(list)
    for job, capture, chunk, text in db.execute(
        """
            SELECT i.job,i.capture,i.chunk,i.text_artifact
            FROM extraction_identities i JOIN extraction_jobs j ON j.id=i.job
            WHERE i.topic=? AND i.context_digest=? AND i.prompt_version=? AND i.model=?
            ORDER BY j.rowid""",
        (topic, digest, core.PROMPT_VERSION, core.MODEL),
    ):
        groups[capture, chunk, text].append(job)
    if preview:
        legacy = [
            row for row in core.known_extractions(db, topic, digest)[1] if row[5:7] == (core.PROMPT_VERSION, core.MODEL)
        ]
        if legacy:
            for job, _, capture, chunk, text, *_ in legacy:
                groups[capture, chunk, text].append(job)
            # Stored identities are read in job order; keep it once the adopted ones join them.
            order = {
                job: position
                for position, (job,) in enumerate(
                    db.execute("SELECT id FROM extraction_jobs WHERE topic=? ORDER BY rowid", (topic,))
                )
            }
            for group in groups.values():
                group.sort(key=order.__getitem__)

    jobs = {
        row["id"]: row
        for row in db.execute(
            """
        SELECT id,state,attempts,text_artifact FROM extraction_jobs WHERE topic=?""",
            (topic,),
        )
    }
    splits = defaultdict(list)
    for parent, metadata in db.execute(
        """
            SELECT a.target,a.metadata FROM attempts a JOIN extraction_jobs j ON j.id=a.target
            WHERE j.topic=? AND j.state='split' AND a.stage='split_extraction' AND a.outcome='succeeded'""",
        (topic,),
    ):
        splits[parent].append(metadata)

    pending = list(groups.values())
    current = set()
    visited = set()
    incomplete = set()
    while pending:
        group = pending.pop()
        if visited.intersection(group):
            continue
        visited.update(group)
        copies = [jobs[job] for job in group]
        states = {row["state"] for row in copies}
        if states & {"succeeded", "recovered", "running", "deferred"}:
            continue
        if "split" in states:
            parents = [row["id"] for row in copies if row["state"] == "split"]
            plans = [split_plan(splits[parent], jobs) for parent in parents]
            # The parent and ordered child payloads identify the same requests
            # even for historical records that have only a child's ID.
            shapes = {tuple(jobs[child]["text_artifact"] for child in plan) for plan in plans}
            if plans[0] and len(shapes) == 1:
                pending.extend(zip(*plans, strict=True))
            else:
                incomplete.update(parents)
            continue
        if sum(row["attempts"] for row in copies) >= 2:
            continue
        # A queued alias cannot bypass explicit retry of a failed response.
        state = "failed" if "failed" in states else "queued"
        if state in states:
            current.add(next(row["id"] for row in copies if row["state"] == state))
    return digest, current, visited, incomplete


def queue_counts(db, topic):
    """Split a topic's `queued` jobs by whether the next `normalize` run could send them.

    Reads only, and uses the selection `dispatch_rows` applies, so it also counts jobs that
    no run has examined yet, including legacy jobs the run would adopt first. None when the catalog predates the identity tables.
    """
    try:
        plan = dispatch_plan(db, topic, preview=True)
    except sqlite3.OperationalError as error:
        if "no such table" not in str(error):
            raise
        return None
    counts = {"dispatchable": 0, "excluded_by_identity": {}, "attempts_exhausted": 0}
    if plan is None:
        return counts
    _, current, visited, _ = plan
    for job, attempts in db.execute(
        "SELECT id,attempts FROM extraction_jobs WHERE topic=? AND state='queued'", (topic,)
    ):
        if attempts >= 2:
            counts["attempts_exhausted"] += 1
        elif job in current:
            counts["dispatchable"] += 1
        else:
            reason = "equivalent_job_history" if job in visited else "no_dispatchable_root"
            counts["excluded_by_identity"][reason] = counts["excluded_by_identity"].get(reason, 0) + 1
    return counts


def dispatch_rows(store, topic, limit, retry_failed):
    """Resolve split descendants to their root identity before applying the paid job limit."""
    db = store.db
    plan = dispatch_plan(db, topic)
    if plan is None:
        return []
    digest, current, visited, incomplete = plan
    states = "('queued','failed')" if retry_failed else "('queued')"
    candidates = db.execute(
        f"""SELECT j.*,t.payload topic_payload,c.source FROM extraction_jobs j
        JOIN topics t ON t.id=j.topic JOIN captures c ON c.id=j.capture
        WHERE j.topic=? AND j.state IN {states} AND j.attempts<2 ORDER BY j.chunk,j.rowid""",
        (topic,),
    )
    recorded = {
        r[0]
        for r in db.execute(
            """SELECT a.target FROM attempts a
        JOIN extraction_jobs j ON j.id=a.target WHERE a.stage='dispatch_identity' AND j.topic=?""",
            (topic,),
        )
    }
    selected = []
    with db:
        for parent in incomplete - recorded:
            store.attempt(
                "dispatch_identity",
                parent,
                "skipped",
                metadata={
                    "reason": "incomplete_or_divergent_split_plan",
                    "context_digest": digest,
                    "model": core.MODEL,
                    "prompt_version": core.PROMPT_VERSION,
                },
            )
        for row in candidates:
            if row["id"] in current:
                if len(selected) < limit:
                    selected.append(row)
            elif row["id"] not in recorded:
                reason = "equivalent_job_history" if row["id"] in visited else "no_dispatchable_root"
                store.attempt(
                    "dispatch_identity",
                    row["id"],
                    "skipped",
                    metadata={
                        "reason": reason,
                        "context_digest": digest,
                        "model": core.MODEL,
                        "prompt_version": core.PROMPT_VERSION,
                    },
                )
    return selected


def collect(store, topic, limit, workers, *, maximum, input_rate, output_rate, retry_failed, existing_only):
    if topic == "all" or not topic or limit <= 0 or workers not in range(1, 9):
        raise ValueError("Extraction requires one topic, a positive limit and one through eight workers")
    ceiling = amount(maximum, "extraction dollar ceiling", zero=True)
    input_rate = amount(
        input_rate if input_rate is not None else os.getenv("FACTS_EXTRACT_INPUT_RATE"), "input USD per million tokens"
    )
    output_rate = amount(
        output_rate if output_rate is not None else os.getenv("FACTS_EXTRACT_OUTPUT_RATE"),
        "output USD per million tokens",
    )
    if ceiling > 0 and not os.getenv("FIREWORKS_API_KEY"):
        raise ValueError("Configure provider credentials before extraction")
    if existing_only:
        core.adopt_extractions(store, topic)
    else:
        core.queue_extraction(store, topic)
    rows = iter(dispatch_rows(store, topic, limit, retry_failed))
    report = {
        "id": uuid4().hex,
        "topic": topic,
        "model": core.MODEL,
        "maximum_usd": str(ceiling),
        "input_usd_per_million": str(input_rate),
        "output_usd_per_million": str(output_rate),
        "scheduled": 0,
        "completed": 0,
        "reserved_usd": "0",
        "state": "finished",
        "pricing_basis": "operator-configured rates; conservative reservation for up to three HTTP attempts",
    }
    reserved = Decimal(0)
    pending = {}
    stopped = False
    exhausted = False
    with ThreadPoolExecutor(max_workers=workers) as pool:
        try:
            while pending or not exhausted:
                while not stopped and not exhausted and len(pending) < workers:
                    row = next(rows, None)
                    if row is None:
                        exhausted = True
                        break
                    text = store.read(row["text_artifact"])
                    context = core.extraction_context(json.loads(row["topic_payload"]))
                    body = core.extraction_body(text, context)
                    charge = reservation(body, input_rate, output_rate)
                    if reserved + charge > ceiling:
                        report["state"] = "budget_limited"
                        stopped = True
                        break
                    # Commit cost + running state before the request can be sent.
                    # A crash/failed save leaves an uncertain running job, never an
                    # automatically resubmitted queued/failed job.
                    with store.db:
                        store.attempt(
                            "normalize_reservation",
                            row["id"],
                            "reserved",
                            metadata={
                                "run_id": report["id"],
                                "reserved_usd": str(charge),
                                "model": core.MODEL,
                                "input_usd_per_million": str(input_rate),
                                "output_usd_per_million": str(output_rate),
                                "request_digest": core.ident("extraction-request", body),
                            },
                        )
                        store.db.execute(
                            "UPDATE extraction_jobs SET state='running',attempts=attempts+1 WHERE id=?", (row["id"],)
                        )
                    reserved += charge
                    report["reserved_usd"] = str(reserved)
                    report["scheduled"] += 1
                    pending[pool.submit(core.llm_extract, text, context, body=body)] = row
                if not pending:
                    break
                done, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    row = pending.pop(future)
                    uncertain = False
                    try:
                        raw, parsed, error = future.result()
                    except Exception as failure:
                        # No response proves completion/rejection. Preserve the running
                        # reservation for manual recovery, including with --retry-failed.
                        raw = {"error_class": type(failure).__name__}
                        parsed = None
                        error = type(failure).__name__
                        response = getattr(failure, "response", None)
                        status = getattr(response, "status_code", None)
                        stopped = True
                        if status in {401, 403, 429}:
                            # A received auth/rate-limit rejection is a definitive refusal before
                            # inference, not an unknown outcome: requeue the job and stop dispatch.
                            # An unknown outcome elsewhere in this run keeps precedence.
                            if report["state"] != "provider_uncertain":
                                report["state"] = "provider_stopped"
                            raw.update(
                                status=status,
                                body=(response.text or "")[:2000],
                                rate_limit={
                                    k: v
                                    for k, v in response.headers.items()
                                    if "ratelimit" in k.lower() or k.lower() == "retry-after"
                                },
                            )
                            error = f"http_{status}"
                        elif isinstance(failure, (httpx.ConnectError, httpx.ConnectTimeout)):
                            # The connection never opened, so nothing was sent or billed.
                            if report["state"] != "provider_uncertain":
                                report["state"] = "provider_unreachable"
                            error = "connect_failed"
                        else:
                            uncertain = True
                            report["state"] = "provider_uncertain"
                    # Storage/transaction failures propagate out of the dispatcher.
                    # They must not be treated as another provider retry.
                    rejected = error in {"http_401", "http_403", "http_429", "connect_failed"}
                    with store.db:
                        artifact = store.put(raw)
                        if error:
                            split = core.split_job(store, row) if error == "output_truncated" else []
                            state = (
                                "running" if uncertain else ("queued" if rejected else ("split" if split else "failed"))
                            )
                        else:
                            for index, item in enumerate(parsed.items):
                                store.item(
                                    topic,
                                    row["source"],
                                    row["capture"],
                                    item.model_dump(),
                                    {
                                        "type": "extracted_chunk",
                                        "job_id": row["id"],
                                        "chunk": row["chunk"],
                                        "ordinal": index,
                                        "prompt_version": core.PROMPT_VERSION,
                                        "model": core.MODEL,
                                    },
                                )
                            for query in parsed.followup_queries:
                                store.db.execute(
                                    "INSERT OR IGNORE INTO followups VALUES (?,?,?)", (topic, query, row["id"])
                                )
                            state = "succeeded"
                        store.db.execute(
                            "UPDATE extraction_jobs SET state=?,artifact=?,error=? WHERE id=?",
                            (state, artifact, error, row["id"]),
                        )
                        if error and rejected:
                            # A pre-inference refusal is not a paid attempt; keep the job eligible.
                            store.db.execute(
                                "UPDATE extraction_jobs SET attempts=max(attempts-1,0) WHERE id=?", (row["id"],)
                            )
                        store.attempt(
                            "normalize",
                            row["id"],
                            state,
                            artifact,
                            {"usage": raw.get("usage"), "model": core.MODEL, "error": error, "run_id": report["id"]},
                        )
                    report["completed"] += 1
                    print(
                        f"normalize {report['completed']}/{limit} {topic}: {error or str(len(parsed.items)) + ' items'}",
                        flush=True,
                    )
        finally:
            for future in pending:
                future.cancel()
    artifact = store.put(report)
    store.attempt("normalize_run", report["id"], report["state"], artifact, report)
    store.db.commit()
    return report
