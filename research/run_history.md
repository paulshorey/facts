# Run history

What was run on the collector, when, and what each run found. The
[README](../README.md) describes how the code behaves now; dated results live
here so they do not have to be kept current. Entries are observations of a
particular catalog on a particular day and are not updated afterwards.

The sections after the first one hold passages that were in the README until
November 28, 2026. They were moved here unchanged, apart from an introductory
sentence where a passage needed one.

## Run logs and handoff documents

| Period | Document | Covers |
| --- | --- | --- |
| Through October 16, 2026 | [collection_handoff.md](collection_handoff.md), [collection_status.json](collection_status.json) | Initial collection of both topics; `collection_status.json` is the snapshot `facts export` writes |
| October 2026 | [normalization_handoff.md](normalization_handoff.md) | First organization (normalization) run and its recovery notes |
| October 17 – November 6, 2026 | [`_working/corpus_refresh_handoff.md`](../_working/corpus_refresh_handoff.md) | The November 6 refresh, cloud restore and development mirror results |
| November 4–5, 2026 | [`_working/research_cycle_2026-11-05.md`](../_working/research_cycle_2026-11-05.md) | Extraction, delivery and Postgres import cycle and its next steps. Supersedes [`_working/next_initiative_handoff.md`](../_working/next_initiative_handoff.md) |
| November 24, 2026 | [Budget Appendix](#budget-appendix) below | The Budget Appendix pilot collection and its private exports |
| November 28–29, 2026 | [run_log_2026-11-28.md](run_log_2026-11-28.md) | Capture passes, Legislative Branch Appendix cells, OGE Form 278e rows, adoption of legacy extraction jobs |

The original design is in
[`_working/initial_research_framework.md`](../_working/initial_research_framework.md)
and the organization specification in
[`_working/content_normalization_plan.md`](../_working/content_normalization_plan.md).
The method for choosing the next research batch is [rotation.md](rotation.md).

## Provider limits

Fireworks reported a 90,000 generated-token/minute limit for this account in
November 2026; four workers stayed under it, six did not. (From the README's
description of `facts normalize`.)

The full-corpus `facts organize` run used eight workers after measuring latency.

## Triage

The November 2026 triage deferred duplicate chunks from an OGE 278e disclosure
and 694 chunks of already-imported OMB workbooks.

## PostgreSQL read model

The full corpus rebuild of the `research` read model takes about two minutes and
roughly 560 MB.

## Bucket behavior

Railway Buckets run on Tigris. A November 28, 2026 test under a scratch prefix
observed the bucket refuse a conditional multipart completion over an existing
key with 412 and keep the original bytes, and reject a part whose MD5 did not
match. That is observed behavior, not a provider guarantee.

## Budget Appendix

### November 24 pilot

For the November 24 collection, the private pack under
`exports/us-federal-spending/fy2027-cbo-schedule/` includes the verified schedule,
a source comparison on printed page 20, and a six-chunk review in
`quality-review.md`. The review checks account codes and year headers against
page geometry in older model extractions from two-column PDFs. The 31-row OGE
feasibility sample is in `exports/trump-second-term/oge-part7-page159/`.
The November 24 local snapshot includes both export packs. The published
development mirror reflects the November 6 delivery.

The private pack in `exports/us-federal-spending/fy2027-neighboring-accounts/`
includes the tables, reviewed discrepancies and supporting cell IDs for the four
neighboring accounts on printed pages 20–21.

The private review, source comparisons and full schedules for House Office
Buildings are under `exports/us-federal-spending/fy2027-house-office-buildings/`.

### Every schedule, measured November 28

Measured read-only on November 28, 2026 against the saved volume and all thirty
GovInfo chapters: 4,259 schedules in 1,841 accounts, 4,253 matching in both
copies. Three of those are since left unresolved, which leaves 4,250 schedules
and 205,153 cells (recounted from the volume alone). The nine unresolved are two
State Department loan accounts whose identification codes are printed without a
fund type (`020–4618–0- -151`, `020–4617–0- -155`, three schedules each) and
three Federal student loan schedules (`091–4253`, `091–4251`, `091–0230`) that
repeat their rows under program captions such as `STAFFORD`. The Legislative Branch chapter gives
134 schedules and 4,626 cells, of which 474 were saved before.

### Comparison with OMB's object class workbook

OMB publishes object class amounts by account as `objclass_detail_fy2027.xlsx`.
In the November 28 check, rows were summed by Treasury account, transmittal
code, direct or reimbursable section and object class: 8,066 of the 8,068
printed object rows with a workbook counterpart equaled it, and 1,134 printed
rows had no counterpart under that key.

## OGE Form 278e

The catalog holds three captures of the filing, from OGE, CNBC and CREW. All
three have the same bytes, as did the official OGE copy fetched on November 28,
2026, so they confirm the file and cannot cross-check a reading.

Measured on November 28, 2026 (SHA-256 `84b5987e…977ca402`, 927 pages):

| Part | PDF pages | Rows | Parsed | Unresolved |
| --- | --- | ---: | ---: | ---: |
| 1 · Positions outside government | 2 | 4 | 4 | 0 |
| 2 · Employment assets and income, Schedule 1 | 848–870 | 501 | 500 | 1 |
| 3 · Employment agreements | 4 | 3 | 3 | 0 |
| 4 · Compensation sources | 5 | 0 | 0 | 0 |
| 5 · Spouse's employment assets | 6 | 11 | 11 | 0 |
| 6 · Other assets and income | 7–158 | 6,181 | 6,181 | 0 |
| 7 · Transactions | 159–845 | 21,285 | 21,285 | 0 |
| 8 · Liabilities | 846 | 11 | 11 | 0 |
| 9 · Gifts and travel reimbursements | 847 | 11 | 11 | 0 |
| Total | | 28,007 | 28,006 | 1 |

The unresolved row is Schedule 1 row 75 on PDF page 852, where the EIF cell
reads `NA`. Part 2 on page 3 only points to Schedule 1, and Part 4 states `N/A`.
The cover page, the 54-page Exhibit A trademark list (PDF pages 871–924) and
the three instruction pages are not form tables and are not read. Part 7
includes 83 transactions dated January 6–19, 2025, before the term began.

## Manual recoveries

`exports/research-rounds/senate-and-breadth/recovery-receipts.json` reconciles
the six inputs from the Senate and breadth round (`facts.recovery`).

For recovered Part B premiums, organized measurements retain dollars per month
and the early rows cite their printed month ranges. The raw items and earlier
organized versions preserve the original extraction.
