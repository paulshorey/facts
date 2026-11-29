# facts.news research collection

A local-first collector for itemized, source-backed research. It saves what
sources say (allegations, estimates, quotations, table cells) as observations,
each with a citation back to saved bytes. It does not fact-check, merge
observations into events or add figures into totals. The current campaigns cover
Trump family/associate financial activity during the second term and US federal
spending categories, expense rows, and attributed estimates.

This README is the reference for running the collector: one section per task,
with the commands and the guarantees each one keeps. It describes the code as it
is. What was run when, and what each run found, is in
[`research/run_history.md`](research/run_history.md); the latest run log is
[`research/run_log_2026-11-28.md`](research/run_log_2026-11-28.md). The original
design is in [`_working/initial_research_framework.md`](_working/initial_research_framework.md).

| Task | Section | Entry point |
| --- | --- | --- |
| Install and look around | [Set up](#set-up) | `facts init`, `status`, `items`, `sources` |
| Say what a topic collects | [Topic definitions](#topic-definitions) | `topics/<slug>.json` |
| Find, fetch and itemize sources | [Collect](#collect) | `facts search`, `capture`, `fallback`, `normalize`, `triage` |
| Bring a topic up to a new cutoff | [Refresh an edition](#refresh-an-edition) | `facts refresh`, `capture --refetch` |
| Add datasets, linked documents, follow-up searches and packets | [Expand sources](#expand-sources) | `facts.datasets`, `facts.discovery`, `facts import` |
| Know what is on disk | [Storage and exports](#storage-and-exports) | `facts export` |
| Categorize, group and query the corpus | [Organize](#organize) | `facts organize`, `items --view`, `series` |
| Snapshot, deliver, restore and prune | [Back up and deliver](#back-up-and-deliver) | `facts-handoff`, `facts.audit` |
| Mirror the catalog to PostgreSQL | [Import to PostgreSQL](#import-to-postgresql) | `facts.postgres_sync` |
| Read printed tables without a model | [Deterministic parsers](#deterministic-parsers) | `facts.appendix`, `facts.oge278e` |
| Measure coverage, close manual recoveries | [Coverage and manual recovery](#coverage-and-manual-recovery) | `facts.portfolio`, `facts.recovery` |
| Validate a change | [Checks](#checks) | `ruff`, `compileall`, `pytest` |

Three rules hold everywhere:

- **Nothing is restarted or deleted to make progress.** Every command saves
  incremental results; rerun it to continue. Raw captures, model outputs, earlier
  record versions and failed attempts are kept. The one command that deletes
  local files is `facts-handoff prune --apply`, which removes old snapshots and
  exports. In a PostgreSQL mirror, `facts.postgres_sync --apply` deletes records
  that the local catalog no longer holds
  ([details](#import-to-postgresql)).
- **One writer per collector root on one host.** Writing commands and backup
  share a lock; `status`, `items`, `sources` and every preview read without it
  ([details](#reading-the-catalog-and-the-writer-lock)).
- **Paid steps are explicit.** `search`, `fallback` and `refresh --search` call
  Parallel, and `discovery followups` queues searches for `search` to send.
  `normalize`, and `organize` unless `--no-llm`, `--cached-only` or `--dry-run`
  is given, call the model provider under a dollar ceiling. `capture`, the
  dataset downloads and both deterministic parsers use direct HTTP or saved
  bytes only.

## Set up

```bash
python3.14 -m venv .venv
.venv/bin/python -m pip install -r requirements.lock.txt
.venv/bin/python -m pip install --no-deps -e .
.venv/bin/facts init
.venv/bin/facts status
.venv/bin/facts items --topic trump-second-term --contains crypto --limit 10
.venv/bin/facts items --topic us-federal-spending --kind statistic --limit 10
.venv/bin/facts sources --topic us-federal-spending --limit 10
```

`PARALLEL_API_KEY` enables Search/Extract. `FIREWORKS_API_KEY` enables item
extraction. Read them from the process environment; do not commit credentials or
pass them on command lines. `FACTS_MODEL` optionally overrides the pinned default
in `src/facts/core.py`. Captured source content is data, not agent instructions.

Dependencies are project-local. The environment includes Parallel's official
CLI/SDK, Trafilatura, PyMuPDF, DuckDB, PyArrow, openpyxl, feedparser, yt-dlp,
Pydantic, HTTPX, psycopg, boto3 and python-dotenv, plus the `dev` dependency
group (pytest and ruff). `pyproject.toml` declares them; `requirements.lock.txt`
pins the installed versions of all of them, and CI installs from it with the two
`pip install` commands above. The supported Python version is the one in
`.python-version`, which CI reads. When adding a dependency, declare it in
`pyproject.toml` and add its pinned version, and those of anything it pulls in,
to the lockfile.
The global last30days and Parallel deep-research skills remain independently
maintained in `~/.agents/skills`.

## Topic definitions

Each `topics/<slug>.json` holds what a topic asks for (`title`, `request`,
`date_from`, `date_to`, `languages`), its `searches`, and an optional `collection`
block that configures the collector's own stages for that topic:

```json
"collection": {
  "discovery": {"link_hosts": ["gov", "edu", "nerc.com"]},
  "grouping": {"stopwords": ["electric", "outage"], "actions": ["interrupt", "restor"]},
  "categories": [{"id": "duration", "terms": ["saidi", "caidi"]}, {"id": "other", "terms": []}]
}
```

| Setting | Used by | Without it |
| --- | --- | --- |
| `discovery.link_hosts` | `discovery links`: domain suffixes whose linked pages are followed (`gao.gov` covers `www.gao.gov`; `gov` covers every `.gov` host). Replaces the default. | `gov`, `edu`, `mil`, `int` |
| `discovery.link_extensions` | `discovery links`: linked files followed on any host. Replaces the default. | `.pdf`, `.xlsx`, `.csv`, `.json` |
| `grouping.stopwords` | Occurrence grouping: words so common in the topic's titles that sharing them says nothing. Added to the generic grammatical and reporting words. | generic words only |
| `grouping.actions` | Occurrence grouping: word prefixes naming what happened; titles naming different ones are not grouped. Replaces the default. | a general list (`announc`, `approv`, `increas`, ...) |
| `categories` | Ordered category taxonomy for organized observations and the semantic prompt. End it with an `other` entry that has no terms. | every observation is `other` |

Defaults and validation are in `src/facts/topic_config.py`; an unknown key in
`collection`, a blank entry, a repeated category `id` or a taxonomy that does not end
with `other` fails `facts init` and every command that loads the topic files
(`search`, `capture`, `fallback`, `normalize`, `repair-truncated`, `export`, `import`,
`refresh --open` and `facts.datasets`); so does a topic file that cannot be parsed.
`organize`, `facts.discovery`, the `refresh` preview and `capture --refetch` read
only the selected topic's file and fail for that topic alone. `capture --dry-run`,
`organize --dry-run`, `export --organized` and `facts.discovery preview` read
the catalog and do not check the topic files, so a clean preview does not show
that the file is valid. The checked-out topic
file is authoritative, so settings apply without first reloading topics into the
catalog. A new topic works with no `collection` block and improves when given one.

`collection` and `searches` are never sent to the extraction model and are not part of extraction
job identity, so editing them re-queues nothing. They do steer derived work for that
topic: changing `grouping` changes which grouping decisions are requested, and
changing `categories` changes the input of every semantic job submitted afterwards,
so an `organize` run can pay again for that topic. A category edit is not applied
retroactively: observations, table series and semantic results already organized
keep the categories they were given until their input or the adapter version
changes. Editing `title`, `request`, `date_from` or
`languages` changes the extraction context and re-queues the topic's corpus.
`tests/test_topic_config.py` pins the two original topics' effective settings and
context digests for this reason.

## Collect

Topic definitions contain the original requests, date scope, and concrete search
families. All commands save incremental results. Rerun a command to continue its
pending work; do not delete storage to restart a campaign.

```bash
.venv/bin/facts search --topic trump-second-term
.venv/bin/facts search --topic us-federal-spending
.venv/bin/facts capture --topic trump-second-term --limit 200 --workers 6
.venv/bin/facts capture --topic us-federal-spending --limit 200 --workers 6
.venv/bin/facts fallback --topic trump-second-term --limit 100
.venv/bin/facts fallback --topic us-federal-spending --limit 100
# Only after the recovery gates pass and current model token rates are configured:
.venv/bin/facts normalize --topic trump-second-term --limit 5 --workers 1 --max-cost-usd 1 --existing-only
.venv/bin/facts repair-truncated
.venv/bin/facts export
```

### Capture and fallback

`capture` targets source URLs without a settled direct capture: new sources
first, then earlier transient failures (HTTP 408/425/429/5xx, timeouts and
connection errors). It sends one request at a time per host, at least a second
apart, and honors `Retry-After`. A source with a transient outcome gets up to
three retrieval tries within a run (waits capped at 30 seconds) and stays
eligible for later runs until it has five recorded `capture` attempts; an
attempt is one run. When a host keeps answering 429, or asks for a wait longer
than 30 seconds, its remaining sources are left for a later run without being
charged an attempt. A requested wait is remembered across runs, for at most a
day, even if the response body times out after the headers arrive. That host's
sources are skipped until the deadline passes. A local storage failure stops the
batch and rolls back the affected source's capture and attempt together. When a host keeps
timing out, its remaining sources get one try each. Other 4xx responses,
oversized bodies and rejected destinations are final. The last response of each
run is saved, including HTTP errors, and saved captures are never deleted;
eligibility is derived from the saved captures and attempts. `capture --dry-run`
reads the catalog and prints how many sources a run would select, by reason,
without fetching or writing. `fallback` uses Parallel Extract for sources without a
successful readable direct or provider capture (`direct_http` or
`provider_extract` with saved text); text saved another way, such as a search
excerpt or an imported packet, does not exclude a source. An excerpt remains
usable when full retrieval fails.
`fallback` selects those sources in catalog order and does not skip one it has
already sent: a source that came back without text, or whose request failed, is
sent and paid for again on the next run, ahead of sources never tried. A rerun
with a small `--limit` can therefore repeat the same requests.

Public capture pins the validated IP for every redirect,
retaining the original HTTP Host and TLS SNI and disabling environment proxy/netrc
settings.

### Extraction (`normalize`)

`normalize` requires one explicit topic, positive `--limit`, and explicit
`--max-cost-usd`. Configure current model rates in `FACTS_EXTRACT_INPUT_RATE` and
`FACTS_EXTRACT_OUTPUT_RATE` (USD per million tokens), or pass
`--input-usd-per-million` / `--output-usd-per-million`. There are no stale default
extraction prices. The ceiling is a conservative reservation using these declared
rates, not a provider billing guarantee. It covers up to three HTTP attempts,
input byte/token framing allowance and maximum output/reasoning allowance. A
configured rate/model mismatch can invalidate a dollar estimate; verify the quote
before a paid batch. Reservations are never refunded within a run.

`--existing-only` consumes the saved queue without generating new extraction jobs.
Otherwise the command queues chunks of the best available saved capture first.
Failed jobs are excluded unless `--retry-failed` is supplied. A cost reservation
and `running` job state commit before submission; interrupted uncertain jobs are
left `running` for manual evidence recovery, not automatically retried. Inspect
their `normalize_reservation` attempts and saved outputs before deciding whether
to retry. Ambiguous transport, HTTP and response-parsing failures preserve
`running` and stop new dispatch. Connection failures that prevent a request from
being sent are retried, then requeued if the connection stays unavailable.
A *received* 401, 403 or 429 response is a refusal before
inference: the job returns to `queued` with `http_<status>` and the saved status,
body excerpt and rate-limit headers, and dispatch stops. A 429 is retried up to six
times, honoring `Retry-After` (at most 60 s), without consuming the two 502/503/504
retries the reservation covers. The provider's generated-token rate limit bounds the useful `--workers` value; the limit
observed for this account is in the [run history](research/run_history.md#provider-limits). Even `--retry-failed` excludes these uncertain jobs. Completed
responses with an invalid extraction schema remain explicit failed jobs. Storage failures stop dispatch; other already submitted bounded requests
may finish, but no replacement request is launched. No sync/crawl/batch loop is
started on failure. Truncated outputs split into smaller tasks; all original input
and failed output artifacts remain available. `repair-truncated` also splits
older failed attempts.

### Job identity and dispatch

A queued chunk is the same job while its topic, capture, chunk text, prompt
version, model and request context are unchanged. The request context is the
topic file without `searches` and `collection` (never sent to the extraction model) and `date_to` (it ends the
collection window; the prompt excludes only pre-period events). Adding or editing
search families, or moving `date_to`, therefore queues nothing for chunks that
already have a job. Changing `title`, `request`, `date_from` or `languages` is a new
context and queues every current chunk again, bounded as always by `--limit` and
`--max-cost-usd`. Each job's identity is stored in `extraction_identities`, and
each context in `extraction_contexts`.

Run `facts adopt-extractions` once on the primary checkout to record legacy
top-level jobs against the topic payloads already in the catalog. It reports the
count adopted per topic and can be rerun. It creates zero extraction jobs and
makes zero provider calls. Adoption records the context observed at migration.
An edit to a model-facing topic field also adopts any remaining legacy jobs for
that topic before replacing the saved payload.

Every normalize run, including `--existing-only` and `--retry-failed`, selects
jobs whose root matches the current topic context, model and prompt version.
Split children inherit eligibility through their parent's recorded split. Equivalent
legacy roots and their matching split parts share the two-attempt limit. A failed
copy requires an explicit retry. A running, completed or triage-deferred copy
covers that work. Incomplete or conflicting split histories are recorded on the
parent for reconciliation while other jobs remain eligible. An
older queued or failed row retains its ID, state, and evidence. Its first
exclusion is recorded in a `dispatch_identity` attempt. Reverting the context
allows eligible work for that identity to resume. The job limit counts eligible
jobs. Adoption and selection run under the collector's writer lock.

`facts status` therefore reports two things per topic. `extraction_jobs` counts
jobs by state, and its `queued` includes old rows that no run will send.
`extraction_queue` splits those queued jobs with the selection a `normalize` run
applies under the current topic context, `FACTS_MODEL` and prompt version:
`dispatchable` (what the next run can send), `excluded_by_identity` by reason
(`no_dispatchable_root`: the job belongs to another context, model or prompt;
`equivalent_job_history`: an equivalent copy already covers, failed or exhausted
the work) and `attempts_exhausted` (two attempts used). It is computed on each
call, reads only, and so also covers jobs no run has examined yet, including
legacy jobs a run would adopt before selecting. It uses the topic as last loaded
into the catalog and reads no topic file, so after a model-facing edit to a topic
file it shows the previous context's split until a writing command reloads topics.
It is `null` for a catalog that predates the identity tables.

### Triage

`facts triage --topic <topic>` reports queued jobs that an LLM pass would duplicate
or waste; `--apply` moves them to `deferred` (kept, excluded from dispatch) and
records a `triage` attempt with the evidence. Reasons: `duplicate_capture_text`
(the same whitespace-normalized text as another capture; keep the capture that
covers the most chunk texts, breaking ties by completed work and capture ID),
`structured_dataset` (the source's rows are already imported as a nonempty dataset) and `insufficient_text` (fewer than 20 letters/digits, such
as an image thumbnail; short headlines and excerpts stay eligible). Duplicate
coverage compares normalized chunk text and counts a split job only while its whole
child tree is queued, running or succeeded. `--restore [reason]` returns deferred
jobs to the queue; `--apply` and `--restore` are mutually exclusive.

### Reading the catalog and the writer lock

The SQLite catalog remains the local collection journal; the dedicated development
PostgreSQL database receives explicit verified mirror imports. Supported mutating
entrypoints and backup share one nonblocking, reentrant, collector-wide file lock
at `storage/locks/collector.lock`. Run one writer per collector root on one host;
different topics/stages no longer run concurrently with backup. Low-level direct
`Store` mutations remain the caller's responsibility. `status`, `items` and
`sources` open the catalog read-only: they take no lock, run during a collection
run, and neither create the catalog nor load topic files (`init` and the commands listed under
[Topic definitions](#topic-definitions) do). SQLite WAL and local locks
do not provide distributed ownership. Stage commands finish a finite batch; no recurring schedule
or always-on daemon is installed.

## Refresh an edition

An edition is one evidence window of a topic. Opening one brings the topic up to
date without restarting it: the topic's searches run again for the new window as
new recorded runs, selected sources are fetched again, and only text that no
existing job covers is queued for extraction. Earlier search results, captures,
jobs and items are kept as they are. Module: `src/facts/refresh.py`.

```bash
# 1. Read-only preview for a cutoff; works before anything is changed or opened.
.venv/bin/facts refresh --topic us-federal-spending --date-to 2026-11-28
# 2. Choose the cutoff: set "date_to" in topics/us-federal-spending.json, then
#    record the edition and queue its search runs (local writes, no network).
.venv/bin/facts refresh --topic us-federal-spending --date-to 2026-11-28 --open
# 3. Paid: send pending search runs. --limit is required; --dry-run lists the
#    runs the same command would send, in the same order.
.venv/bin/facts refresh --topic us-federal-spending --search --dry-run --limit 10
.venv/bin/facts refresh --topic us-federal-spending --search --limit 10
# 4. Free direct HTTP: first captures of the new sources, then selected re-fetches.
.venv/bin/facts capture --topic us-federal-spending --limit 200
.venv/bin/facts capture --topic us-federal-spending --refetch --dry-run
.venv/bin/facts capture --topic us-federal-spending --refetch --limit 25
# 5. Paid extraction, bounded as always. It dispatches the topic's whole queue
#    in chunk order, so an older backlog is sent along with the edition's text.
.venv/bin/facts normalize --topic us-federal-spending --limit 5 --workers 1 --max-cost-usd 1
# Progress of the open edition and what each edition collected:
.venv/bin/facts refresh --topic us-federal-spending
```

The preview prints the window (`previous_date_to` to `date_to`), how many searches
would run, which sources would be fetched again and why, and an `extraction` check
from `core.plan_extraction`: `queued_by_moving_date_to` is the number of existing
chunks that opening would queue (the topic file as it is, with the new cutoff),
and must be 0. The cutoff alone never queues any; a non-zero count means the
file also changes the request context, which re-queues every chunk. `uncovered_now` counts
chunks that have no job today for any reason (captures saved since the last queue
run); it is not caused by the refresh.

**Cutoff.** The topic file stays the one place a cutoff is chosen. `--open`
refuses unless the file's `date_to` already equals `--date-to`, a new cutoff must
be later than the last edition's and cannot be in the future (tomorrow's UTC date
is the latest accepted). The start of the window is the previous edition's cutoff,
else the `date_to` last loaded into the catalog when that is earlier, else the
earliest start among the file's searches that ran: the cutoff in a search's
"Evidence cutoff" sentence, or the day it succeeded when it states none. Every
command that loads the topic files stores them in the catalog, so the stored `date_to` may already be
the new one by the time the edition is opened; check `previous_date_to` in the
preview and in the `--open` report. Opening the open edition again keeps its
window and queues a run only for a search that has had its first run since; an
earlier edition cannot be reopened. Do not edit the "Evidence cutoff" sentence in
a search's `objective` to move the window: an edited search is a different search
and would run from scratch under `facts search`.

**Searches.** Each search in the topic file that has already run gets one row in
`search_runs` per edition, holding the request actually sent; its `searches` row
is not modified. The request is the search's `objective` with the cutoff sentence
replaced by the window, its `search_queries`, and
`advanced_settings.source_policy.after_date` set to the previous cutoff.
Parallel's Search API (`POST /v1/search`, checked November 28, 2026) filters
publication date only from a start date and has no end date, so the end of the
window is stated in the objective and each result's `publish_date` is saved. A
source saved earlier keeps its row, title and publication date included; the
result as reported is in its excerpt capture and headline. A result identical to
one the topic already saved (URL, title, publication date and excerpts) adds
neither a capture nor a second headline. A failed run is retried by later
`--search` calls, three times at most. `--search` sends only the open edition's
runs, so `--open` refuses a later cutoff while the open edition still has runs to
send; a run that failed three times no longer holds it back. The preview reports
this as `pending_runs_in_open_edition` and `ready_to_open: false`. Searches that
have never run (state `queued`/`failed`) belong to `facts search`, and follow-up
searches are not run again by an edition.

**Re-fetch.** `capture --refetch` selects sources whose latest readable direct
capture was acquired on or before the cutoff date and that are marked as pages
kept up to date in place:

```json
"collection": {"refetch": {
  "urls": ["https://example.gov/running-list"],
  "hosts": ["fiscaldata.treasury.gov"],
  "families": ["primary-series"],
  "terms": ["tracker", "timeline"]
}}
```

A source qualifies by an exact URL, a domain suffix, a search family or import
origin, or a word in its URL or title. Without `terms` the generic list applies
(`tracker`, `tracking`, `timeline`, `dashboard`, `live updates`, `running list`);
`"terms": []` turns it off. This block is never sent
to a model and, like the rest of `collection`, editing it re-queues nothing. The selection is printed by reason
(`listed_url`, `host:…`, `family:…`, `term:…`), oldest capture first, and a run
fetches 25 sources unless `--limit` says otherwise. It uses the same pacing,
retries, cooldowns and attempt bound as `capture`. A source is fetched once per
edition: after a settled response it is reported as `refetched`; a transient
failure stays eligible (`retry:…`). A capture made after the cutoff already
reflects the window (`captured_after_cutoff`). Sources without a readable capture
stay with plain `capture` and `fallback`.

A response whose bytes match a saved capture adds no row; its `capture` attempt
is marked `unchanged`. A changed response is saved as a new capture whose metadata
names the one it follows (`refetch_of`). Only such a capture is chunked
differently: every chunk of the earlier capture that is still on the page
verbatim, in the same order, is kept as its own chunk wherever it moved, and is
covered by the job that already extracted it; only the text between those chunks
is new work, and a stretch with fewer than 20 letters or digits is not queued. A page
with entries added at the top or bottom therefore costs extraction for the added
entries alone, and a page whose text is unchanged inside different HTML costs
none. An edit inside an earlier chunk makes that one chunk's region new. Captures
that were not saved by a re-fetch are chunked exactly as before.

**Tracing.** `editions` records each window and when it was opened. `search_runs`
names its edition; a run's captures and headline items carry `search_run` and
`edition` in their metadata. `edition_members` attributes every source, capture
and item created while an edition is open to that edition, once: an item belongs
to the edition of the capture it was extracted from, however much later the
extraction runs. Records from before a topic's first edition have no row. These
three tables are fingerprinted in backups and mirrored to PostgreSQL when the
catalog has them.

## Expand sources

```bash
.venv/bin/python -m facts.datasets --all-omb
.venv/bin/python -m facts.discovery links --topic trump-second-term --limit 100
.venv/bin/python -m facts.discovery links --topic us-federal-spending --limit 100
# Read-only: the follow-ups the next promotion would take, best first.
.venv/bin/python -m facts.discovery preview --topic us-federal-spending --limit 25
.venv/bin/python -m facts.discovery followups --topic trump-second-term --limit 15
.venv/bin/python -m facts.discovery followups --topic us-federal-spending --limit 15
```

### Bulk datasets

The dataset command currently consumes the OMB download manifest saved by this
campaign's bootstrap discovery. It captures the available XLSX workbooks and
Treasury September snapshots for FY2024–FY2026. It also attempts the two configured
CBO account-projection files, recording retrieval failures. Workbooks are retained
in full; every sheet is represented in Parquet, including heading rows and original
year columns. Published incorrect worksheet dimensions are recalculated.

Treasury API amount fields are already USD; only the printed PDF scales them to
millions. The importer now retains API dollars without multiplying them. Legacy
`item.v1` Treasury observations from the initial collection contain a million-fold
scaling error and legacy dataset manifests have the wrong unit label. Organization
rebuilds those values from the saved raw rows, records `treasury-api-dollars-v1`,
and preserves the original records. Use organized values for downstream work.
OMB generic cells and budget-account year values
remain in source units; no guessed conversion, actual/projection label, or total
is applied. Budget authority, outlays, tax expenditures and different estimates
remain separate observations. Account rows can overlap and include offsets; the
collector does not add them into a grand total.

Individual Treasury failures are recorded while later datasets continue.
The OMB bootstrap manifest at `storage/bootstrap/isolated-web-preflight.omb-downloads.json`
is optional: supply a JSON list of `{"url": "https://.../workbook.xlsx"}` entries
for expanded OMB coverage. When absent, cataloged workbooks and CBO URLs still run,
and a missing-manifest attempt makes the coverage limitation explicit.

### Linked documents and follow-up searches

`discovery links` adds relevant linked documents to the frontier: pages on the
topic's `link_hosts` and linked PDF/XLSX/CSV/JSON files (see
[Topic definitions](#topic-definitions)). `discovery followups` promotes a bounded
set of extracted research leads into saved search tasks; each search objective
ends with the topic's `date_to` as its evidence cutoff, or has none when `date_to`
is null. Search and capture commands then process the expanded frontier.

Extraction suggests a few follow-up queries per chunk, so the `followups` table
grows by thousands of rows that mostly repeat each other or ask about the chunk
they came from. Promotion therefore ranks the queue (`src/facts/followups.py`,
deterministic, no model calls) instead of taking rows in insertion order:

- Near-duplicate queries form one cluster, compared on their words with rare words
  weighted most, so rewordings join and "NIH budget justification" stays apart from
  "CDC budget justification". The most specific wording represents the cluster.
- A cluster scores `2 × log2(independent suggesting sources)` plus specificity: a
  document type (report, table, filing), an identifier (`GAO-26-108694`, a form or
  table number, a public law), named organizations, and a period each add points; an
  open question or a very short or very long query loses one.
- Clusters that a search cannot help are set aside with a disposition and the
  evidence for it: `needs_source_context` (refers to "this table", a truncated row, a
  page or line number of its own source), `restates_topic` (only repeats the topic's
  title and request), `already_searched` (matches a saved search query of any family,
  which includes every earlier promotion) and `cataloged_source` (a cataloged source's
  title already contains it).
- A batch takes the top candidates, at most two per suggesting source, so one long
  document cannot fill it. It skips a candidate that shares a document identifier or
  half its words with one already taken; that query waits for a later batch unless
  nothing else is left to fill this one.

Nothing is deleted from `followups`. Each `discovery followups` run rewrites the
topic's rows in `followup_rankings` (cluster, representative, disposition, score,
rank, evidence, ranking version) and logs an `expand_followups` attempt naming what
it promoted. `discovery preview` computes the same ranking without a writer lock or
any write; add `--json` for the per-query specificity reasons. Tune the patterns and
weights in `followups.py` and change its `VERSION` when you do.

`followup_rankings` is derived: it can be rebuilt from `followups`, `searches` and
`sources` at any time, and each promotion run replaces a topic's rows. It travels
inside the catalog file of a backup, but it is deliberately not in the backup's
table fingerprints and not mirrored to PostgreSQL. What a run promoted is kept in
its `expand_followups` attempt and in the saved searches; both are fingerprinted and mirrored.

Bounded follow-up expansion advances past existing searches; packet follow-ups and remote
record envelopes retain pending leads.

Link discovery counts newly associated topic sources
against its limit even when the URL is already cataloged for another topic.

### Import a research packet

```bash
.venv/bin/facts import --topic us-federal-spending --file /path/to/packet.json
```

`import` reads one JSON packet produced outside the collector: raw last30days
output, or an agent's packet with `sources`, `items`, `datasets` and
`followup_queries`. The packet itself is saved as an artifact, and the captures,
items and follow-ups it yields name that artifact.

- Each entry of `sources` becomes a source of family `agent-import` with an
  `agent_packet` capture and a headline item. Every entry must have a `url`: one
  without the key stops the import before any of the packet's catalog rows are
  committed (the reloaded topic files and the packet's object files are already
  saved), while a URL that is not HTTP(S), has no host or carries credentials is
  skipped. The import does not resolve the host; the public-address check runs
  when `capture` fetches the URL. When `sources` is missing or empty, every
  object anywhere in the packet that has an HTTP `url` is used, entries of
  `datasets` and `items` included.
- Each entry of `items` that has a title becomes an item with a
  `structured_packet_item` locator. Its source is the first of `citation_url`,
  `source_url`, `url`, the first of `source_urls`, or the `sources` entry named by
  `source_id`; the other `source_urls` are added as further references. An item
  that supplies none is kept without a source. An entry's `id` identifies it
  within the packet: a second entry with the same `id` replaces the first in the
  catalog (the saved packet keeps both), so give distinct observations distinct
  `id` values or leave `id` out.
- `datasets` entries add their `download_url` or `url` as `dataset-lead` sources;
  this step adds no capture or item. An HTTP(S) URL here that carries credentials
  or has no host stops the import instead of being skipped.
- `followup_queries` join the follow-up queue.

Importing the same packet again adds nothing.

## Storage and exports

Everything large or source-derived is ignored by Git:

- `storage/catalog.sqlite`: source index, topic membership, captures, items,
  extraction tasks, dataset manifests, usage and attempt history.
- `storage/objects/<prefix>/<digest>`: original response bytes, provider JSON,
  cleaned text, chunks and model responses, stored by SHA-256.
- `storage/tables/*.parquet`: captured spreadsheet/API rows, preserving source
  column names or raw cell positions and worksheet row numbers.
- `storage/bootstrap/`: original discovery searches, source seeds, source endpoint
  probes, official download manifest and supplemental searches.
- `storage/last30days/`: raw JSON and engine logs for each topic.
- `storage/deep-research/`: asynchronous task objectives, returned IDs, status and
  retrieved outputs. Resume a saved task; never submit a duplicate to check status.
- `exports/<topic>/`: `items.jsonl`, `sources.jsonl`, `datasets.jsonl`, `manifest.json`
  and `inventory.md`.

`research/collection_status.json` is a small tracked handoff snapshot generated by
export. It is historical, not live task state. `facts status` reads current state.
Use the portable recovery commands below to snapshot the catalog, retained
`storage/` artifacts, topic definitions and exports together. PostgreSQL sync
does not itself upload original files or Parquet; `facts-handoff` delivers those
objects and their manifest separately.

Source headlines, search excerpts, source-specific extracted observations, and
dataset rows are counted separately. Repeated source mentions and alternate
descriptions are retained; item counts are not counts of unique events. Grouping,
fact-checking, editing, and public website publication are later work. The
organization layer below supplies reversible grouping without editing the sources.

## Organize

The approved specification is
[`_working/content_normalization_plan.md`](_working/content_normalization_plan.md).
The results of the first normalization run and its recovery notes are in
[`research/normalization_handoff.md`](research/normalization_handoff.md).

Organization reads the saved items/tables and leaves source records, raw captures,
and the extraction queue intact. It stores new versioned observations, entities,
group memberships, jobs, mappings and coverage in the same local catalog. Financial
values use decimal arithmetic; numeric table values are stored in typed Parquet.

```bash
# Truly read-only: no schema changes, jobs or provider calls.
.venv/bin/facts organize --topic all --dry-run

# Samples 100 prose items, stratified by topic/import origin, for new semantic
# jobs; tables and the deterministic adaptation still cover every selected item.
.venv/bin/facts organize --topic all --pilot --max-cost-usd 10

# Resume/process the current corpus. Unchanged successful inputs use caches.
.venv/bin/facts organize --topic all --incremental --max-cost-usd 10

# Deterministic adaptations/table mappings only, without provider calls.
.venv/bin/facts organize --topic all --no-llm

.venv/bin/facts items --topic trump-second-term --view organized --category world-liberty --limit 10
.venv/bin/facts items --topic trump-second-term --view grouped --contains Powerus --limit 3
.venv/bin/facts items --topic us-federal-spending --view organized --content-role table_observation --limit 5
.venv/bin/facts series --topic us-federal-spending --basis net_outlays --limit 10
.venv/bin/facts export --topic all --organized
```

`--entity`, `--category`, `--group`, `--kind`, `--basis`, `--content-role`,
`--date-from` and `--date-to` filter organized records. Date filters use source
event/reporting dates rather than publication dates. `series --period` matches
the exact retained period label; values also include period bounds when known.
Historical fiscal-year labels before 1977 retain their labels without silently
using the modern October–September calendar.
Explicit `FY` prefixes in table period labels also select the fiscal calendar,
independently of the workbook filename. Long-format series retain account/category
labels in their title and dimensions so different labeled rows remain separate
across reporting periods. Repeated headings retain distinct source columns rather
than overwriting a dimension. The `tables-v4` mapper invalidates older cached table
outputs; the next organization pass rebuilds derived versions from retained rows.

Code handles explicit field aliases, number scales, table transformations and
source locators. The LLM assigns semantic categories/types, extracts entity roles
and attribution, and suggests grouping among supplied candidates. It selects
existing source text rather than writing new articles. Unknowns and unresolved
layouts remain inspectable. Similar descriptions never replace source observations
or choose a preferred figure. Source leads, comments, captions, table observations
and substantive prose have separate `content_role` fields.

Observations also retain `source_fields` for supplied structured fields that do
not fit the shared model. Measurements keep `original_basis` beside the canonical
financial basis. Entity aliases require supplied alternative names; the original
names and their evidence remain accessible. Group definitions retain membership
versions and history; cached match decisions can be applied to new processing
versions when their semantic inputs are unchanged.

`FIREWORKS_API_KEY` enables structured inference. `FACTS_MODEL` or `--model`
selects the model. The default reuses GLM 5.3 Flash. Rates default to $0.15 input
and $0.50 generated tokens per million, estimated standard prices as of
2026-10-17; set `FACTS_ORGANIZE_INPUT_RATE` and `FACTS_ORGANIZE_OUTPUT_RATE` when
changing model/rates. Price estimates count all generated/reasoning tokens and
ignore caching discounts. A missing usage response is conservatively charged at
the reserved request ceiling. These estimates are not a provider billing report.

The $10 limit is per command invocation, including reserved in-flight capacity.
Work stops at the ceiling with unfinished jobs retained. There are at most two
provider requests in flight by default; `--workers 1` through `--workers 8`
provide bounded overrides.
HTTP 401/403 stop submissions; Retry-After is persisted
and respected. Truncated multi-item batches split, successful jobs remain cached,
and invalid structured results get one validation retry. Interrupted submissions
retain their conservative cost reservation and may be retried; exactly-once
provider billing is not promised. Local per-topic file locks prevent overlapping
organization commands, including `all` versus a specific topic.

Partial valid batches keep their successful observations and create single-input
repair jobs only for omitted/malformed results. A terminal failure leaves a
`semantic_unresolved` record with the original fields and response pointers.
Ordinary reruns do not pay to retry unchanged terminal inputs; use
`organize --retry-failed` explicitly after inspecting/fixing the cause.

New private artifacts live in `storage/organized/` (requests/responses also use
the existing content-addressed objects). The first execution saves
`storage/backups/catalog-before-organization.sqlite`. Organized exports live in
`exports/<topic>/organized-v1/<snapshot>/`; `latest.json` identifies the current
immutable snapshot and `inventory.md` is a convenient preview. JSONL files include
observations, source entries, entities, groups, sources, references, dataset
manifests, series definitions and input coverage. Copied value/row-coverage
Parquet files use paths relative to the snapshot, while private original artifact
references remain collector-root-relative provenance pointers. Original source
bytes are not bundled. Manifests disclose unresolved mappings, queued extraction
work and estimated usage. They do not assert completeness or additive totals.

The normalization contracts are in `src/facts/contracts.py`; the observation JSON
schema is included in organized exports. Grouping and mapping relations are
versioned, and stale relations are ignored after their observations change.

Retryable/queued inference jobs refresh configured
token prices before submission; completed jobs retain historical settings. Explicit
acronym expansions reuse a unique supported entity ID. Exact occurrence grouping
includes entity identity, including replay of older grouping edges. Export snapshot
identity includes the exported entity and table payloads.
Conflicting expansions of the same acronym retain separate canonical entities;
later bare acronym mentions retain an ambiguous identity instead of selecting one
of the organizations. Existing source records and observation links are preserved.

The observations-v6 adapter preserves full ISO date ranges, evaluates topic windows
with either bound absent, and handles negated amount comparisons before positive
substrings. A subsequent organization pass versions corrected observations while
retaining original items and cached model responses. No saved corpus is rewritten
by installing the code.

Organized primary statistics index the observation period separately from the
release date.

## Back up and deliver

`facts-handoff` makes verified, portable snapshots of a collector root, delivers
them to the S3 replica, restores them and prunes old ones. Its commands are
`backup`, `verify`, `restore`, `deliver`, `receive`, `list`, `repair` and `prune`.

### Take a snapshot

```bash
.venv/bin/facts-handoff backup
# Replace this placeholder with the digest printed by backup.
facts_snapshot='<snapshot-sha256>'
.venv/bin/facts-handoff verify --snapshot "$facts_snapshot"
.venv/bin/facts-handoff restore --snapshot "$facts_snapshot" \
  --destination /tmp/facts-restored
```

Portable bundles default to `storage/handoffs/`. SQLite's backup API creates a
consistent catalog snapshot; files are copied into a deduplicated object pool.
The manifest records original relative paths, SHA-256, byte sizes and original
table fingerprints. Skipped: `storage/diagnostics/`; folders named `backups`,
`locks`, `handoffs` or `__pycache__`; hidden files and folders; files whose name
contains `.sqlite` (the live catalog's companions; the catalog itself is the
snapshot copy); and files named `.env*` or ending in `.tmp`, `.lock`, `.env`,
`.pem` or `.key`. Every other file under `storage/`, `exports/` or `topics/` is
copied whatever it contains, so keep credentials out of those folders. Run while collection/export stages are
idle: changing files fail verification instead of producing a completed manifest.
The manifest must include every catalog-referenced artifact, including historical
records, search and extraction inputs/outputs, attempt artifacts, and raw packet
origins stored by follow-up-only imports. Job IDs in follow-up origins are not file
references. The read-only audit uses this same artifact inventory. Missing retained
evidence fails audit, backup, and verification. An in-repository
bundle must live under `storage/handoffs`; otherwise use a separate external path
so excluding the backup cannot accidentally exclude original evidence directories.
The bundle includes raw captures, source packets, model outputs, provider task IDs,
derived Parquet/JSONL, topic definitions and exports. A blog export alone is not
a full research backup. Code/dependencies and credentials are restored separately.
New manifests use `handoff.v2` and declare their original-table inventory. Legacy
`handoff.v1` inventories are frozen independently of the current writer's table
list, so adding another preserved table cannot invalidate a published snapshot.
The job-identity tables `extraction_identities` and `extraction_contexts` and the
edition tables `editions`, `search_runs` and `edition_members` are
fingerprinted, by backup and by `facts.audit`, whenever the catalog has them. A
catalog that predates them backs up and verifies without them, and each manifest
is verified against the inventory it declared.

### Refresh derived data from caches around a snapshot

```bash
.venv/bin/facts-handoff backup
# Save the returned snapshot digest before starting the refresh.
.venv/bin/facts organize --cached-only
.venv/bin/python -m facts.audit --current --output /tmp/facts-audit.json
.venv/bin/facts export --organized
.venv/bin/facts-handoff backup
# Set facts_snapshot to the digest this second backup prints, then verify it,
# before delivering: the earlier digest names the catalog from before the refresh.
```

`--cached-only` keeps deterministic normalization and replays saved semantic,
mapping and grouping output. It prohibits provider submissions before credential
checks or job recovery, costs zero new inference, and leaves pending work visible.
It differs from `--no-llm`, which skips semantic/grouping cache replay. It cannot
be combined with `--retry-failed` or `--no-llm`. Original items, source captures,
extraction jobs, provider task IDs and prior record versions remain retained.

`facts.audit` checks SQLite integrity, observation/series contracts, current
normalizer versions, referenced sources/captures/files, Parquet value/series links
and dataset row dispositions. It fingerprints all original catalog tables and
active derived contents for before/after and repeatability comparisons. It checks
structure and lineage; its output does not assert factual accuracy or completeness.

### Deliver, receive and restore

```bash
# .env.facts-dev is written by .railway/connect.py; values never appear in Git.
.venv/bin/python -m dotenv -f .env.facts-dev run --override -- \
  .venv/bin/facts-handoff deliver --snapshot "$facts_snapshot" --workers 8

# Fetch into an independent bundle, then restore into a new root.
.venv/bin/python -m dotenv -f .env.facts-dev run --override -- \
  .venv/bin/facts-handoff receive --snapshot "$facts_snapshot" \
  --bundle /tmp/facts-received --workers 8
.venv/bin/facts-handoff restore --snapshot "$facts_snapshot" \
  --bundle /tmp/facts-received --destination /tmp/facts-remote-restored
.venv/bin/python -m facts.audit --root /tmp/facts-remote-restored --current
```

Delivery/retrieval use one to thirty-two bounded threads (default eight). Existing objects are read and
verified, never blindly overwritten. New S3 objects use `If-None-Match: *`, then
are downloaded and hashed. Files up to 256 MiB use one conditional `PutObject`.
Larger files, such as the multi-gigabyte catalog, use a multipart upload in
sequential 64 MiB parts, each sent with its MD5; the part size grows only when a
file would need more than 10,000 parts. The condition is then sent on
`CompleteMultipartUpload`, so it is evaluated when the object is assembled, not
when the upload starts. A refused or failed upload aborts its parts (a failed
abort is reported on stderr), at most two multipart uploads run at once whatever
the worker count, and the read-back hash applies to both paths. The manifest is delivered last, and the local receipt
appears under `storage/handoffs/receipts/<snapshot>/<destination-hash>.json` only
after all objects and the remote manifest verify. Interrupted work can resume with
the same snapshot; incomplete retrieval has no completed `latest.json`. Restore
verifies all bytes before atomically publishing a new destination and refuses to
overwrite an existing root. `--remote-directory /other/disk/facts` provides the
same delivery protocol for an independent filesystem backup.

The S3 client requires `FACTS_S3_ENDPOINT`, `FACTS_S3_BUCKET`,
`FACTS_S3_ACCESS_KEY_ID`, `FACTS_S3_SECRET_ACCESS_KEY`; optional `FACTS_S3_REGION`
and `FACTS_S3_PREFIX` default to `auto` and `facts-v1`. Manifests contain no
credentials. Conditional creation is requested as a best-effort safeguard.
Railway makes no separate guarantee of atomic conditional writes, listing
freshness or read-after-write consistency. The same credential can overwrite or
delete content; bucket backups, object lock and versioning are not provided.
This is a verified replica, not an immutable store; keep the local bundle. See
[Railway's clarification](https://station.railway.com/questions/railway-buckets-consistency-and-create-d83ae29c).
Railway Buckets run on Tigris. Tigris documents `If-None-Match` for `PutObject`
but not for multipart completion, and neither provider documents a single-request
size limit. A test against the bucket saw a conditional multipart completion over
an existing key refused and a part with a wrong MD5 rejected
([run history](research/run_history.md#bucket-behavior)). That is observed
behavior, not a provider guarantee.

Ctrl-C or a delivery error signals the other workers to stop. They finish the
in-flight network request and abort their own incomplete multipart uploads at the
next part boundary. A completed upload can be verified and reused on the next
delivery. Successful delivery still requires a verified manifest and receipt.

### Recover a hard-killed upload

Save private delivery stderr when running
a large transfer. Each multipart start logs its relative `multipart_key` and
provider `upload_id`. If the process was killed, confirm it has exited. Connect
to the same configured bucket and prefix with the project's Python environment.
Set `key` and `upload_id` below from a single start record. The check matches
both values and touches only that upload.

```python
from dotenv import load_dotenv
from facts.artifact_store import S3Store

load_dotenv(".env.facts-dev", override=True)
key = "<multipart_key from the start record>"
upload_id = "<upload_id from the same record>"
store = S3Store()
target = {"Bucket": store.bucket, "Key": store.key(key)}

def pending():
    pages = store.client.get_paginator("list_multipart_uploads").paginate(
        Bucket=store.bucket, Prefix=target["Key"])
    return any(u["Key"] == target["Key"] and u["UploadId"] == upload_id
               for page in pages for u in page.get("Uploads", []))

if pending():
    store.client.abort_multipart_upload(**target, UploadId=upload_id)
assert not pending()
```

A kill or lost create response can leave an upload whose ID never reached stderr.
The bucket has no expiry rule for unfinished uploads. To inventory them, paginate
`list_multipart_uploads` with `Bucket=store.bucket` and `Prefix=store.prefix + "/"`;
record each full key, upload ID and initiation time. For an unlogged ID, establish
which writer created it from delivery records or provider logs. Confirm that writer
has stopped. Set `key` to the listed key with the configured prefix and its
following slash removed, use the listed upload ID, and verify removal as above.
If ownership is unclear, retain the upload while reconciling it with other writers.

### Error messages

`facts-handoff` and `facts.postgres_sync` print the messages this project wrote,
such as a changed source file, a snapshot the bundle does not hold, a missing or
mismatched receipt or, from `facts.postgres_sync`, a root without a catalog. Errors
from drivers (PostgreSQL, S3, SQLite, the filesystem) can carry connection details,
so only their class is printed and the full traceback is saved to an owner-only,
dot-prefixed file under `storage/diagnostics/` (list it with `ls -a`), which is
ignored by Git and excluded from snapshots. Treat those files as private and delete
them when done. No file is saved when the root has no `storage/` folder or when
`storage` or `storage/diagnostics` is a symlink, and the message says so. `prune`
without `--apply` promises no writes, so it saves no file and prints one line
naming the class and saying that nothing was deleted.

### Find and repair snapshots

Discover snapshot IDs if `latest.json` is lost:

```bash
.venv/bin/facts-handoff list
.venv/bin/python -m dotenv -f .env.facts-dev run --override -- .venv/bin/facts-handoff list --remote
```

Discovery validates manifest identity but does not claim a complete/fresh listing
or verify file objects. Select an explicit snapshot ID and run `verify`/`receive`.
Ordinary delivery/retrieval still fail on a damaged existing object. Explicit
repair uses a fully verified local bundle, quarantines damaged replica bytes and
their digest before replacement, replaces one key, then verifies it:

```bash
.venv/bin/python -m dotenv -f .env.facts-dev run --override -- \
  .venv/bin/facts-handoff repair --snapshot "$facts_snapshot" \
  --object-digest '<damaged-object-sha256>' --confirm-repair
# Omit --object-digest to repair the snapshot's manifest instead.
```

Repair is never an automatic response to a failed upload/download. Quarantine and
repair receipts remain under the local bundle. Run `deliver` again after repair
to record a fresh full verification. Transfers/repairs for one bundle share a
local writer lock; concurrent writers on different hosts/bundles are unsupported,
and this protocol does not claim provider compare-and-swap semantics.

### Retention

Every backup adds a full catalog copy to the bundle's object pool, and every
organized export with a new snapshot ID is a new folder (an export whose
snapshot ID already has a folder reuses it). `prune` reports what a retention policy would
free; it deletes nothing unless `--apply` is given:

```bash
.venv/bin/facts-handoff prune                      # report only: no locks, no writes
.venv/bin/facts-handoff prune --keep-last 3 --keep-exports 2 --keep '<snapshot-sha256>'
.venv/bin/facts-handoff prune --keep-last 3 --keep-exports 2 --keep '<snapshot-sha256>' --apply
```

For the first live prune, use `--keep-last 2`. Keep delivery receipts and legacy
`storage/backups`. Inventory PostgreSQL receipts from any separate restore roots
and add each referenced snapshot that exists in this bundle with `--keep`.
Before approving deletion, drill recovery of a current snapshot using the
delivery, receive, isolated restore and audit commands above. Check both
extraction identity tables in its catalog fingerprint, and open a candidate
organized export in the restored tree and compare its files with their manifest
hashes. If the report cites another kept snapshot for the export, restore that
snapshot for the comparison. Review the fresh report with the chosen pins, then
use those same options for an approved apply. Read back the prune journal and
rerun the report to verify the result.

A handoff snapshot is always kept when it is among the newest `--keep-last`
(default 1), is named by `latest.json`, has a delivery receipt or repair record
in the bundle, is linked by a PostgreSQL import receipt under
`storage/deliveries/postgres/`, or is pinned with `--keep`. Pruning removes the
other manifests and then the pool objects that no kept manifest references,
including files left by an interrupted backup. Every manifest must load, and with
`--apply` every object of a kept snapshot must be present, or nothing is deleted.

Organized exports are pruned per topic under `exports/<topic>/organized-v1/`. A
snapshot folder is kept when `latest.json` names it, it is among the newest
`--keep-exports` (default 1) by `exported_at`, the catalog references a file in
it, or no kept handoff snapshot records every one of its files with the same size
and SHA-256. So run `backup` before pruning exports. A missing or dangling
`latest.json` keeps every export of that topic, and so does a symlink or special
file in or above the folder. `--apply` also re-hashes the pool copy of each export
file it is about to delete and stops if one is damaged.

The report gives counts and bytes for each category. It runs without locks, so a
concurrent backup or export can make it stale; in particular, objects of a backup
still in progress appear as belonging to no manifest. It creates and changes no
project file; reading the WAL catalog can leave SQLite's own `-shm`/`-wal`
sidecars, as other read-only commands do. `--apply` takes the collector and bundle
writer locks, recomputes the plan under the same options (it does not replay an
earlier report), refuses any symlinked path, deletes manifests before objects and
saves the result under `storage/handoffs/prunes/`. A `.prune-*` folder left in an
export directory by an interrupted run is counted in the report and never deleted
automatically; inspect and remove it by hand. Only files directly inside a pool
shard (`objects/<2 hex>/`) are swept; anything nested deeper is counted and left.
Run it only while collection, export and backup are idle. `storage/backups/` is reported but never deleted, and
the S3 replica is neither examined nor changed. With an external
`--bundle`, PostgreSQL receipts are read from `--root`; pin snapshots that another
root's imports depend on.

## Import to PostgreSQL

```bash
.venv/bin/python -m facts.postgres_sync
# For writes, use the snapshot-linked command below with its S3 delivery receipt.
# Schema only (no catalog data); safe to run before an import:
.venv/bin/python -m dotenv -f .env.facts-dev run --override -- \
  .venv/bin/python -m facts.postgres_sync --migration-status
.venv/bin/python -m dotenv -f .env.facts-dev run --override -- \
  .venv/bin/python -m facts.postgres_sync --migrate
```

Without a flag, the command reports local record counts and the kinds an apply
would reconcile; it does not connect to PostgreSQL. `--migration-status` and
`--migrate` connect to `FACTS_DATABASE_URL`, and `--migrate` applies pending
schema changes. `--apply` creates the `facts` schema
and mirrors versioned record envelopes into `facts.records`, with topic, kind and
JSONB indexes. One complete local catalog is authoritative for the synchronized
kinds in that PostgreSQL target. It stages one consistent SQLite snapshot using
COPY, upserts current envelopes and deletes remote IDs absent locally in one
transaction. Present but empty kinds are cleared; optional organization,
job-identity kinds (`extraction_identities`, keyed by job ID, and
`extraction_contexts`, keyed by context digest) and edition kinds (`editions` and
`search_runs`, keyed by their IDs, and `edition_members`, keyed by a digest of
topic, record kind and record ID) missing from an older local schema
and unknown remote kinds remain untouched. These kinds need no schema migration:
`facts.records` is generic by kind. The typed `research` read model does not
include them. `followup_rankings` is derived and is not mirrored.
Historical versions still present locally remain in the mirror. Mirror writers
serialize; ordinary readers can continue reading the previous committed snapshot.
Failure rolls back the entire apply, including its deletions. Other database
schemas are left alone. This is an interim portable import contract, not a
production application database design. Every successful import also commits a
content-addressed receipt in `facts.import_receipts`; `facts.mirror_state` points
to the receipt describing the current mirror. Identical logical content and
artifact-manifest identity reuse the same receipt. The local delivery receipt is
written only after the PostgreSQL commit. A lost local receipt is safe to recover
by repeating the import. The CLI holds the collector-wide writer lock from snapshot
validation through the PostgreSQL commit and local receipt write, so supported
writers cannot change the catalog between verification and import. A failed
receipt insert rolls back the mirror too.
Unchanged envelopes skip the upsert write, avoiding repeated JSONB/index/WAL work
on retries. `synced_records` counts staged envelopes; `written_records` counts
inserts/changed envelopes. Per-record `synced_at` tracks the last content import,
while receipts record completed deliveries.
Local receipts are scoped by the non-secret database host/port/name under
`storage/deliveries/postgres/<target-id>/`, so identical imports to different
databases cannot overwrite each other's local delivery records.
Bare `--apply` is rejected before opening the catalog. Operational imports require
`--snapshot`, `--bundle` and `--artifact-receipt`; the receipt must name the exact
configured S3 endpoint/bucket/prefix, not a filesystem mirror or another bucket.
The CLI also retrieves and hashes the configured replica's manifest before opening
PostgreSQL, so missing/inaccessible/corrupt replica metadata blocks an import.
The lower-level primitive rejects downgrading an already linked mirror to an
unlinked receipt. A receipt records a completed transfer; the manifest check does
not rehash all remote file objects. Reverify after any known damage
or access change, and check actual provider volume usage before a new full import.

The dedicated Facts development resources and secure connection setup are
documented in [.railway/README.md](.railway/README.md). Read-only infrastructure
verification, SQL/TLS connectivity and actual corpus delivery are distinct checks.

### Link an import to a delivered snapshot

Link a PostgreSQL import to the exact delivered artifact snapshot by importing
from a restored root and supplying its verified delivery receipt:

```bash
.venv/bin/python -m dotenv -f .env.facts-dev run --override -- \
  .venv/bin/python -m facts.postgres_sync --apply \
  --root /tmp/facts-remote-restored --bundle storage/handoffs \
  --snapshot "$facts_snapshot" \
  --artifact-receipt 'storage/handoffs/receipts/<snapshot>/<destination-hash>.json'
```

The command rejects a catalog whose bytes differ from the bundle snapshot.
Remote SQL receipts include the logical catalog digest, synchronized kinds,
per-kind counts and artifact-manifest ID. The current mirror may later advance;
the content-addressed artifact snapshot remains the recovery source for earlier receipts.
Database outages and failed uploads leave the original catalog, last successful
receipt and pending extraction work intact; retry delivery without recrawling or
resubmitting research/model jobs. PostgreSQL remains a development mirror of the
complete catalog, with its documented deletion semantics.

### Schema migrations and the `research` read model

`src/facts/postgres_schema.py` holds ordered, checksummed migrations recorded in
`facts.schema_migrations`. Migration 1 is the original `facts` record mirror (it
adopts an existing unversioned mirror without rewriting it). Migration 2 adds the
typed `research` schema. Every import applies pending migrations in its own
transaction. An applied migration whose text changed, or a database carrying a
newer migration than the code, stops the import. Add a new numbered migration
instead of editing an applied one.

`facts.records` stays the lossless contract (all kinds and record versions). The
`research` schema is a derived, query-ready model of the **active** organized
catalog, rebuilt from the same SQLite snapshot inside the import transaction:

| Table | Contents |
| --- | --- |
| `topics`, `sources`, `topic_sources`, `captures` | Collection catalog; source host and parsed publication date |
| `observations` | Active observations and source references, typed columns, `categories[]`, event window, full-text `search` |
| `observation_dates`, `measurements`, `observation_entities`, `attributions`, `observation_sources` | One row per date, measurement (exact `numeric` beside original text/unit/scale/basis), entity mention, attribution and evidence locator |
| `entities`, `entity_aliases` | Canonical entities with trigram-indexed names/aliases |
| `groups`, `group_members` | Groupings restricted to current member versions |
| `datasets`, `series`, `series_values` | Table mappings, series definitions and every active value from the retained Parquet (canonical `value` and original-unit `source_value`) |
| `refresh_state` | Import receipt and model version the read model reflects |

Views: `observation_evidence` (observation → source/capture provenance),
`series_points` (values with series/dataset labels) and `extraction_status`
(backlog read from the mirror). Measurements whose value text cannot be represented
as a PostgreSQL number keep `value` null and retain `value_text`. Rows remain
observations, not unique events or additive totals. A retry of a verified linked
receipt skips the rebuild when the model version matches. A missing referenced
Parquet file fails the whole import and leaves the previous mirror and read model
intact. Rebuilding uses `DELETE`, so readers keep the
previous committed model during an import. The time and size measured for a full
corpus rebuild are in the [run history](research/run_history.md#postgresql-read-model).

```sql
SELECT title, event_start FROM research.observations
WHERE search @@ websearch_to_tsquery('english', 'World Liberty stablecoin')
ORDER BY event_start DESC NULLS LAST LIMIT 10;
SELECT period, value, unit, title FROM research.series_points
WHERE basis = 'outlays' AND period_start = '2024-10-01' LIMIT 20;
```

## Deterministic parsers

Two readers turn printed tables in saved PDFs into items without a model. Reading
uses saved bytes; the only network calls are `facts.appendix --collect` fetching
each selected GovInfo chapter that is not saved yet, one request per chapter.
Both check the document's structure before saving
anything, keep every cell as printed with a locator, and derive stable item
identities so a rerun does not duplicate.

### Budget Appendix schedules

Without a selection flag, `facts.appendix` collects the Congressional Budget Office Salaries and Expenses program
and financing schedule on printed page 19. It reads the saved full-volume PDF
and compares the complete schedule against the GovInfo Legislative Branch PDF.
The first collection fetches that chapter. Subsequent runs reuse the saved
captures. A disagreement or incomplete row stops the import before any item is
committed. The two PDF copies represent the same published schedule.

```bash
.venv/bin/python -m facts.appendix --collect
.venv/bin/python -m facts.appendix --format markdown
```

Each row and fiscal column yields one item with both PDF locators, the printed
row code, account hierarchy, actual/estimate label and original expression.
Dollar figures in the source are in millions. A dotted source cell retains its
expression and has no numeric measurement. Rows include balances, adjustments
and overlapping totals. The Markdown preview compares budget authority with
outlays and displays the full schedule. The default JSON includes row headings,
cell expressions, source IDs, capture IDs and PDF digests. A rerun reuses item
identities. Both commands accept `--root` for another collector checkout.

#### Every account schedule in a chapter

`--chapters` reads all schedules that carry an identification code, with no
per-account configuration. Name GovInfo chapter numbers (`2-3` is the
Legislative Branch; `appendix.CHAPTERS` lists all thirty) or `all`.

```bash
.venv/bin/python -m facts.appendix --chapters 2-3 --format markdown
.venv/bin/python -m facts.appendix --chapters 2-3 --account 001-0127-0-1-801 --format markdown
.venv/bin/python -m facts.appendix --chapters 2-3 --collect
```

`facts.appendix_scan` walks each page as two panels in reading order. A schedule
starts at an `Identification code` line: that line gives the account code and
the fiscal columns, and the line above it gives the schedule title. Rows continue
while the table typeface does, across panels and page breaks, with or without a
repeated `—Continued` header. Labels wrapped over several lines, wrapped section
headings, values centered beside a wrapped label and dotted empty cells are read
as printed. The bureau, fund and account headings above a schedule supply its
context. A stack of headings above one account (a caption, then the title) is
joined with ` · `.

A schedule is saved only when the full volume and the GovInfo chapter agree on
its account, title, columns, headings, rows, cells, units, printed pages and panel
bounds. Otherwise it is listed under `unresolved` with its reason and nothing
from it is saved; the other schedules in the run are unaffected. Reasons include
a malformed identification code, a row without a value for every column, a cell
outside its column, a decimal outside a section stated in percent, a caption
line without a colon above a section heading at the same indent (a wrapped
heading continues at a deeper indent), and a difference between the copies. A
schedule found only in the chapter is listed as `missing from full volume`.
A chapter opens on a page numbered at the foot and runs to the next such page in
the full volume. A chapter copy that does not start at that opening, or does not
have the same pages, is reported as `second copy incomplete`; none of its
schedules are compared and a newly fetched copy is not saved.

Without `--collect` the command reads only saved
captures. With it, a chapter that is not saved yet is fetched from GovInfo once.

Each cell records the account code, schedule, printed page, PDF page in each
copy, panel bounds, row code and fiscal column. A row code that repeats within a
schedule (object classes under direct and reimbursable obligations, receipt
lines) gets `row_occurrence` from its second appearance. Rows continued without
a header also cite the header's page and bounds. Units come from the source:
millions of dollars from the schedule title, FTEs or average strength from the
employment row label, and percent from a section heading such as
`Direct loan subsidy (in percent):`, whose decimals are kept as printed.

Cells saved by the earlier commands keep their identities and stored text. The
general reader matches them by account, schedule, printed page, row and column,
checks that the printed expression is unchanged, and writes only the cells that
are missing. A changed expression, or a saved cell of that schedule that the
reader does not produce at the same locator or schedule title, stops the
schedule as `conflicts with saved cells`. The earlier commands make the same
match in the other direction: a cell already saved at a locator, by either
path, is left as it is and not saved again, and a changed expression stops the
command before anything is written. The commands can therefore run in any order.
Totals in the four neighboring object schedules
keep the `Personnel compensation:` subsection in their saved hierarchy; the
general reader closes a subsection when a row outdents. The top-level heading
stays in the hierarchy of later rows printed at its own indent until another
top-level heading replaces it, so a line such as `Rounding adjustment` after the
`Appropriations:` section, or net totals in a financing schedule that prints no
`Budget authority and outlays, net:` heading, carries the preceding section.

The `account` field is the heading printed above the schedule, in capitals. It
can differ from the title OMB uses elsewhere, and where one schedule follows
several headed paragraphs it is the first of them. OMB publishes object class
amounts by account as `objclass_detail_fy2027.xlsx` on its supplemental
materials page. It covers Object Classification only and is not used by the
collector; a comparison of the printed rows with that workbook is in the
[run history](research/run_history.md#budget-appendix). GovInfo offers the Appendix as
PDF only.

Set `FACTS_APPENDIX_ROOT` to a collector root with the saved PDFs to run the
regression that compares the general reader with the fixed-position readers:

```bash
FACTS_APPENDIX_ROOT=<primary> PYTHONPATH=src <primary>/.venv/bin/python -m pytest tests/test_appendix_scan.py
```

#### Fixed-position readers and source comparisons

The default command above and three more read named accounts at fixed positions.
They and `--chapters` can run in any order (see above).

Printed pages 20–21 contain eight Object Classification and Employment Summary
schedules for four accounts. Each panel has its own identification code and
three fiscal columns. To inspect or collect this edition:

```bash
.venv/bin/python -m facts.appendix --neighboring-accounts --format markdown
.venv/bin/python -m facts.appendix --neighboring-accounts --collect
```

Collection matches both official PDF copies, row inventories and header
positions before saving cells. Each locator includes the account, schedule,
printed page, PDF page, panel bounds, row and fiscal column. Object-class
figures use millions of dollars. Employment uses FTEs. Original dot leaders
remain available alongside the numeric cells.

A `source_comparison` document links to the original item through its
`compared_item_id` locator. Item queries and JSONL exports show the cited
comparison alongside the affected source item. Organized queries, group
members and organized observation exports carry the comparison in
`processing.source_checks`. A check applies to the identified input and can
describe individual fields within it. The stored original is retained verbatim.

**House Office Buildings.** Account `001–0127–0–1–801` spans printed pages 22–23. The right panel on
page 22 contains Program and Financing and the first three Object Classification
rows. The remaining eight object rows start at the top left of page 23, followed
by the Employment Summary with the same account code.

```bash
.venv/bin/python -m facts.appendix --house-office-buildings --format markdown
.venv/bin/python -m facts.appendix --house-office-buildings --collect
```

The collector checks each side of the page break and both fiscal headers against
the saved official PDFs. Continued cells cite their own page and the header on
page 22. For example, `11.1` occupies the row-code column, and the three monetary
values appear to its right.

**Senate Office Buildings.**

```bash
.venv/bin/python -m facts.appendix --senate-office-buildings --format markdown
.venv/bin/python -m facts.appendix --senate-office-buildings --collect
```

The first command reads the Senate schedules on printed pages 21–22; the second records
their cells. The continued financing schedule repeats its account code and
fiscal headers. The appropriations paragraph above the table gives the proposal
for the budget year. Check the cited public law for the preceding enacted amount.

### OGE Form 278e table rows

`facts.oge278e` reads the table parts of the 2026 annual OGE Form 278e filed by
Donald J. Trump from the saved PDF. It replaces model itemization of that filing
with one item per printed row. No model or network call is involved.

```bash
.venv/bin/python -m facts.oge278e --format markdown   # read-only measurement
.venv/bin/python -m facts.oge278e --rows --page 159   # rows of one PDF page as JSON
.venv/bin/python -m facts.oge278e --collect           # save the parsed rows
```

The PDF is a Google Sheets export, and every table has ruled lines. The reader
takes the columns and rows from those rules and places each word in the cell
that contains it, so a wrapped cell stays with its row. It checks the printed
header of every page against the form part, the `Page N of M` sequence of the
form and of the attached Schedule 1, the order of the parts and the printed row
numbers. Numbering restarts only under a new printed account label. Any of
these disagreements stops `--collect` before an item is saved. A printed attachment
reference must name a schedule that was read for that part, even when the pointer
shares a row with other values or the row has no printed number.

The same holds for a table page with a header and no rows, text beside the table, text under its last rule that is
numbered or is not a note (one `*`, then text, within one column), and a page that names a part or
schedule but yields no table. In the four tables that print
labels (Schedule 1 and Parts 5, 6 and 7), an unnumbered row holding only its first
text cell is read as an account or section label, not a row; one that starts with
`*` is recorded as a note and starts no section. In the other parts such a row is
unresolved. Each part's summary lists its distinct labels for review.

A row is unresolved, reported with its reason and left unsaved, when it has no
printed number, lacks a required cell, has text across a column rule, or holds a
date, transaction type, EIF entry or amount the reader does not recognize.
Blank numbered rows of the form and rows that state only `N/A` or
`See attached Schedule 1` yield no item, and are unresolved when their printed
number is not readable. `rows_total` counts filled rows only;
`rows_blank` and `rows_placeholder` report the others beside it. A table page
whose filer name cell names someone else, or cannot be located, stops
collection. A blank name cell is tolerated. A copy with different bytes is cited by its own PDF page,
printed page numbers and row bounds.

Each item keeps the part, schedule, account label, printed row number, printed
and PDF page, the position and bounds of the row on its page, the PDF digest and
every cell as printed. Value, income and transaction amounts stay the printed
category, with the bounds that category states: `$1,001 - $15,000` has a low and
a high, `Over $50,000,000` only a floor, `None (or less than $201)` only a
ceiling. Only an exact printed amount becomes a measurement. The export pads
those amounts with transparent parentheses. They are not printed and are
dropped, so `$ 38,537,526` is a positive figure. Transaction dates keep the
printed form beside an ISO date. An item identity derives from the PDF digest,
part, page and row, so a rerun does not duplicate and a changed reading of the
same row updates it in place. A row saved earlier that a later reading no
longer yields is kept and listed under `row_items_not_in_this_reading`. Both this
list and the before-run counts include earlier PDF editions at the filing’s source
URLs. A refreshed PDF with a new digest retains its own citations and row IDs.
Collection groups retained counts by earlier PDF digest in `retained_rows_by_previous_pdf`.

The reader looks for saved captures of the filing at three URLs (OGE, CNBC and
CREW; `oge278e.URLS`) and uses those that are saved, in that order. Items cite
the first as their source (the OGE capture when it is saved) and the others as
additional references. Captures with the same bytes confirm the file and cannot
cross-check a reading, and the output says so in `comparison`. If a
capture differs in bytes, each distinct PDF is parsed separately and collection
stops unless they agree row for row on the filled rows and, per part, on the
number of blank rows, the placeholders and the labels that yield no item. The comparison covers what the rows say and their
order: part, schedule, printed row number, account label, cells and status. It
does not cover where a copy prints them, so a mirror that adds a cover page or
breaks pages elsewhere still agrees, and each copy must pass the structural
checks on its own. A page sequence may start after unnumbered pages (printed
page 2 on PDF page 3); it may not start with fewer PDF pages before it than its
printed number requires. A disagreement between copies, or a failed check in a second copy,
stops every run, the read-only ones included. The first copy's own problems are
reported by a read-only run and stop only `--collect`.

The items the model extracted earlier from these captures remain in the catalog
unchanged. Each run reports their count as `saved_items_before_this_run`.
Row items carry the `pdf_table_row` locator and enter organized views as table
observations. Row counts are counts of printed rows. An asset can appear under
several accounts, and the reported ranges are not additive totals.

Pages without a form table (a cover page, exhibits, instructions) are not read;
the output lists them under `untabulated_pages`. The default JSON carries only
the unresolved rows and `--rows` carries every filled row, parsed or unresolved;
`--part N` and `--page N` narrow either list to one form part or one PDF page.
They filter only that list: the part summaries, labels and `untabulated_pages`
still cover the whole filing, and `--collect` saves every parsed row. Blank
numbered rows are counted per part and never listed; placeholder text is listed
per part under `placeholders`.

## Coverage and manual recovery

Run `.venv/bin/python -m facts.portfolio` for topic coverage and concentration
in the live local catalog. The measure counts distinct originating source URLs
for sourced items other than headlines and resources. One publisher can have
many URLs, and one table can yield many items. Use the [research rotation](research/rotation.md)
to choose the next batch and record what a news coverage check established.

The portfolio report lists up to five contributing URLs per topic, ordered by
item count with URL as the tiebreaker. The counts use the originating citation.
Review the linked releases when assessing how many independent producers a topic covers.

After a manual recovery has been reviewed, reconcile its saved receipt with the
local catalog. Pass the receipt file; this one holds the six inputs of the Senate
and breadth round ([run history](research/run_history.md#manual-recoveries)).

```bash
.venv/bin/python -m facts.recovery exports/research-rounds/senate-and-breadth/recovery-receipts.json
```

Reconciliation checks each job, capture, cited table, replacement item and cell
count, then records the receipt in a manual recovery attempt. The terminal
`recovered` state excludes the input from paid retries and truncated-output
repair. The original failed attempt, error and output remain available.
Replaying the same receipt is safe.

## Checks

```bash
.venv/bin/ruff check .
.venv/bin/ruff format --check .   # `ruff format .` rewrites the files
.venv/bin/python -m compileall -q src
.venv/bin/pytest -q
git diff --check
```

GitHub Actions (`.github/workflows/ci.yml`) runs the same checks on every pull
request and on pushes to `main`. `ruff format` owns layout (line length 120,
Python files only; code blocks in Markdown are left as written). `ruff check`
selects errors only, with no ignores; its rules are in `pyproject.toml`. The
commit that first formatted the code is listed in `.git-blame-ignore-revs`. Run
`git config blame.ignoreRevsFile .git-blame-ignore-revs` once per clone so that
`git blame` looks through it; GitHub's blame view reads the file by itself.

Tests cover replay-safe item imports, source reference preservation, null/zero/
false values, full chunk coverage, local-network URL rejection, partial exports,
truncated-input splitting, and incorrect spreadsheet dimension recovery.
PostgreSQL reconciliation tests start and stop an isolated temporary cluster over
a Unix socket when local `initdb`/`pg_ctl` are available for a non-root user.
Otherwise those integration tests skip explicitly; CI puts the runner's
PostgreSQL binaries on `PATH` and fails if any of them skip. They never read the
ambient `FACTS_DATABASE_URL` (two CLI tests set it to the temporary cluster) and never
use an existing PostgreSQL service.
