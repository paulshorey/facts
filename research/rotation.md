# Research rotation

Give each round a fixed number of questions. For a six-question round, assign
four slots to distinct subjects, one to replication or a conflicting source, and
one to an existing investigation. Treat that allocation as a starting experiment.
Move a question into the depth slot when a unit, denominator, fiscal period or
source discrepancy could materially change what a reader takes away.

## Choosing and closing a question

1. Run `.venv/bin/python -m facts.portfolio`. Inspect the least represented
   subjects and the originating URLs behind them. Give an unserved category a
   turn before giving a second slot to one already in the round. Alternate
   national and local questions, who benefits and who bears costs, and measures
   of improvement and deterioration. Apply the same evidentiary standard to all.
2. Choose a dated table, registry or original survey. Save its bytes, publication
   and observation dates, geography, population, denominator, units, revision,
   and exact row or page. Review at least one plausible alternate interpretation.
   Count releases or independent data producers alongside item counts. Separate
   a second host of a PDF from independent corroboration.
3. Search for the particular statistic and for paraphrases, using the same
   geography and period. Predeclare the outlet panel and time window. Include
   national outlets with different editorial traditions, a wire service, and
   local or specialist sources. Record the query, retrieval date, access gaps,
   candidate links, and whether coverage was an exact match, a related story or
   a syndicated copy. An unavailable archive is unknown. A search without a
   match supports only a bounded report about that search.
4. Export a short observation with source and method. Mark genuinely contested
   interpretations and unresolved checks. After the round, compare distinct
   categories and publishers, checked observations per staff hour, corrections,
   and prior reporting discovered. Retire a lead once its question is answered.
   Promote at most one follow-up into the next depth slot.

The first rotation added unpaid care, electricity reliability, and household
water supply. Each has a native topic definition and one discovery search for
a future refresh. The retained pilot and coverage receipts are in
`exports/research-rounds/senate-and-breadth/`. Next add a local education series
(e.g. chronic absenteeism by district with an enrollment denominator), an
environmental service measure (e.g. small-system drinking-water violations by
population served), and a civil justice measure (e.g. eviction filings versus
completed evictions). Rotate across these before revisiting another Capitol
appropriation. Keep each topic's evidence cutoff explicit when opening a new edition.

## Opening a new edition

A topic that has been collected is brought up to date as an edition, never by
restarting it or editing its searches. The README section "Refresh a topic
(editions)" has the commands; the order is:

1. Preview: `.venv/bin/facts refresh --topic <slug> --date-to <YYYY-MM-DD>`. Read
   the window, the searches to run, the sources to fetch again and their reasons.
   `extraction.queued_by_moving_date_to` must be 0.
2. Decide which pages are kept up to date in place (trackers, running lists,
   series pages) and list them under `collection.refetch` in the topic file. A
   dated article or report does not belong there.
3. Set `date_to` in the topic file to the new cutoff, merge that change, and open
   the edition with `--open`. The recorded edition, the search window and the
   cutoff sent to the extraction model then agree.
4. Run the paid search runs with an explicit `--limit`, capture new sources,
   re-fetch with `capture --refetch`, then extract within a dollar ceiling.
5. Report the round per edition: `facts refresh --topic <slug>` lists each
   edition's search runs and the sources, captures and items attributed to it.
   Compare new items against the previous edition before promoting a follow-up.

Record a prior-reporting assessment for each individual measure. Match the
unit, population and denominator before assigning an article to a statistic.
For example, the Guardian's private-well population figure can inform the
population observation. The share of withdrawal volume from groundwater
requires its own coverage check.
