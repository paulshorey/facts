"""Collect account-coded schedules from the FY2027 Budget Appendix.

``--chapters`` reads every identification-coded schedule in the named chapters
without per-account configuration. The other options read the first reviewed
Legislative Branch accounts from fixed page positions.
"""

import argparse
from collections import defaultdict
from contextlib import closing, nullcontext
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import sqlite3

import pymupdf

from . import appendix_scan
from .core import ROOT, Store, dumps, retrieve
from .runtime import writer_lock


TOPIC = "us-federal-spending"
VOLUME = "https://www.whitehouse.gov/wp-content/uploads/2026/04/appendix_fy2027.pdf"
CHAPTER = "https://www.govinfo.gov/content/pkg/BUDGET-2027-APP/pdf/BUDGET-2027-APP-2-3.pdf"
ACCOUNT = "008–0100–0–1–801"
SCHEDULE = "Program and Financing (in millions of dollars)"
COLUMNS = ["2025 actual", "2026 est.", "2027 est."]
AGENCY = "Congressional Budget Office"
# The bounding box and row inventory were checked against printed page 19.
TABLE = pymupdf.Rect(310, 335, 578, 696)
ROW_CODES = (
    "0001 1100 1930 3000 3010 3011 3020 3041 3050 3100 3200 4000 4010 4011 4020 4033 4052 4070 4080 4180 4190".split()
)


@dataclass(frozen=True)
class Panel:
    agency: str
    account: str
    code: str
    printed_page: int
    x_offset: int
    object_bounds: tuple[int, int]
    employment_bounds: tuple[int, int]
    object_rows: str


ARCHITECT = "Architect of the Capitol"
OBJECTS = "Object Classification (in millions of dollars)"
EMPLOYMENT = "Employment Summary"
# Each crop ends before the next schedule or decorative page furniture.
PANELS = (
    Panel(
        AGENCY,
        "Salaries and Expenses",
        ACCOUNT,
        20,
        0,
        (151, 316),
        (324, 369),
        "11.1 11.3 11.5 11.9 12.1 23.3 25.1 25.2 25.7 31.0 99.0 99.9",
    ),
    Panel(
        ARCHITECT,
        "Capital Construction and Operations",
        "001–0100–0–1–801",
        20,
        276,
        (335, 479),
        (483, 532),
        "11.1 11.5 11.9 12.1 23.2 25.1 25.4 26.0 31.0 99.9",
    ),
    Panel(
        ARCHITECT,
        "Capitol Building",
        "001–0105–0–1–801",
        21,
        0,
        (376, 522),
        (527, 573),
        "11.1 11.3 11.5 11.9 12.1 25.1 25.4 26.0 32.0 99.9",
    ),
    Panel(
        ARCHITECT,
        "Capitol Grounds",
        "001–0108–0–1–801",
        21,
        276,
        (322, 476),
        (480, 526),
        "11.1 11.5 11.9 12.1 23.2 25.1 25.4 26.0 31.0 32.0 99.9",
    ),
)


def panel_lines(page, box, offset):
    # Align both printed panels to the left panel's coordinate system before
    # associating any values. PDF text stream order can reverse the three years.
    lines = defaultdict(list)
    for block in page.get_text("dict", clip=box)["blocks"]:
        for line in block.get("lines", []):
            spans = line["spans"]
            x, y = spans[0]["origin"]
            lines[round(y, 1)].append((round(x - offset, 1), "".join(s["text"] for s in spans)))
    return [sorted(parts) for _, parts in sorted(lines.items())]


def parse_table(page, box, offset, schedule, account, codes, *, continuation=None, close_sections=False, inherited=()):
    ordered = panel_lines(page, box, offset)
    headers = [[t for _, t in line] for line in ordered[:2]]
    if headers != [[schedule], [f"Identification code {account}", *COLUMNS]]:
        raise ValueError(f"Unexpected schedule, account or fiscal columns for {account}: {schedule}")
    bands = ((205, 237), (238, 270), (271, 301))
    if any(not left <= x < right for (x, _), (left, right) in zip(ordered[1][1:], bands, strict=True)):
        raise ValueError("Fiscal column heading outside its expected position")

    rows = []
    headings = list(inherited)
    body = ordered[2:]
    if continuation is not None:
        # Only the first page carries the header. Check each side of the page
        # break separately so a row cannot migrate to a different citation.
        following_lines, following_codes = continuation
        if [line[0][1] for line in following_lines] != following_codes:
            raise ValueError("Continuation row inventory differs from the reviewed schedule")
        body += following_lines
        codes = [*codes, *following_codes]
    for parts in body:
        if len(parts) == 1 and parts[0][1].endswith(":"):
            x, title = parts[0]
            headings = [(indent, h) for indent, h in headings if indent < x]
            headings.append((x, title))
            continue
        if len(parts) != 5:
            raise ValueError(f"Incomplete schedule row: {parts}")
        (code_x, code), (x, raw_label), *cells = parts
        if abs(code_x - 36) > 1 or not 50 <= x < 205:
            raise ValueError(f"Unexpected row code or label position for {code}")
        # Removing the dot leaders leaves the printed row description intact.
        label = re.sub(r"\s*\.{2,}\s*$", "", raw_label)
        # Bold section headings apply to totals printed at the same indentation.
        if not headings and schedule != EMPLOYMENT:
            raise ValueError("Missing row section")
        if close_sections and headings:
            # Outdenting closes a nested section, including on a new page.
            headings = [headings[0], *(entry for entry in headings[1:] if entry[0] < x)]
        path = [h for indent, h in headings if indent < x or indent == headings[0][0]]
        values = []
        for (start, raw), column, (left, right) in zip(cells, COLUMNS, bands, strict=True):
            if not left <= start < right or not re.fullmatch(r"-?\d+(?:,\d{3})*|\.{2,}", raw):
                raise ValueError(f"Unexpected cell in {code}, {column}: {raw}")
            values.append(
                {
                    "column": column,
                    "expression": raw,
                    "value": None if raw.startswith(".") else int(raw.replace(",", "")),
                }
            )
        rows.append({"code": code, "label": label, "source_label": raw_label, "headings": path, "cells": values})
    if [r["code"] for r in rows] != codes:
        raise ValueError("Row inventory differs from the reviewed schedule")
    return rows


def parse_schedule(pdf, page_number):
    with pymupdf.open(stream=pdf, filetype="pdf") as document:
        page = document[page_number - 1]
        if not page.search_for("CONGRESSIONAL BUDGET OFFICE") or not page.search_for("SALARIES AND EXPENSES"):
            raise ValueError("Missing account title")
        rows = parse_table(page, TABLE, 276, SCHEDULE, ACCOUNT, ROW_CODES)
    # Preserve the original public page-19 JSON and item identities.
    for row in rows:
        for cell in row["cells"]:
            cell["millions_usd"] = cell.pop("value")
    return rows


def account_tables(pdf, page_offset):
    tables = []
    with pymupdf.open(stream=pdf, filetype="pdf") as document:
        for panel in PANELS:
            page = document[panel.printed_page + page_offset - 1]
            for schedule, bounds, codes, unit in (
                (OBJECTS, panel.object_bounds, panel.object_rows.split(), "millions of dollars"),
                (EMPLOYMENT, panel.employment_bounds, ["1001"], "FTEs"),
            ):
                box = pymupdf.Rect(34 + panel.x_offset, bounds[0], 302 + panel.x_offset, bounds[1])
                rows = parse_table(page, box, panel.x_offset, schedule, panel.code, codes)
                if schedule == EMPLOYMENT and rows[0]["label"] != "Direct civilian full-time equivalent employment":
                    raise ValueError("Unexpected employment metric")
                tables.append(
                    {
                        "agency": panel.agency,
                        "account": panel.account,
                        "account_code": panel.code,
                        "schedule": schedule,
                        "printed_page": panel.printed_page,
                        "unit": unit,
                        "columns": COLUMNS,
                        "bbox": list(box),
                        "rows": rows,
                    }
                )
    return tables


HOUSE_ACCOUNT = "001–0127–0–1–801"
HOUSE_FINANCING_ROWS = (
    "0001 1000 1001 1010 1021 1070 1100 1120 1121 1160 1900 1930 1941 "
    "3000 3010 3011 3020 3040 3041 3050 3100 3200 4000 4010 4011 4020 "
    "4033 4040 4052 4060 4070 4080 4180 4190"
).split()


def house_tables(pdf, page_offset):
    account = {
        "agency": ARCHITECT,
        "account": "House Office Buildings",
        "account_code": HOUSE_ACCOUNT,
        "columns": COLUMNS,
    }
    with pymupdf.open(stream=pdf, filetype="pdf") as document:
        opening = document[22 + page_offset - 1]
        following = document[23 + page_offset - 1]
        if not opening.search_for("HOUSE OFFICE BUILDINGS", clip=pymupdf.Rect(310, 58, 578, 77)):
            raise ValueError("Missing House Office Buildings account title")
        financing_box = pymupdf.Rect(310, 148, 578, 648)
        first_box = pymupdf.Rect(310, 680, 578, 758)
        next_box = pymupdf.Rect(34, 56, 302, 140)
        staffing_box = pymupdf.Rect(34, 146, 302, 192)
        financing = parse_table(
            opening, financing_box, 276, SCHEDULE, HOUSE_ACCOUNT, HOUSE_FINANCING_ROWS, close_sections=True
        )
        staffing = parse_table(following, staffing_box, 0, EMPLOYMENT, HOUSE_ACCOUNT, ["1001"])
        if staffing[0]["label"] != "Direct civilian full-time equivalent employment":
            raise ValueError("Unexpected employment metric")
        first_codes = ["11.1", "11.3", "11.5"]
        rest_codes = "11.9 12.1 25.1 25.4 26.0 32.0 99.0 99.9".split()
        objects = parse_table(
            opening,
            first_box,
            276,
            OBJECTS,
            HOUSE_ACCOUNT,
            first_codes,
            continuation=(panel_lines(following, next_box, 0), rest_codes),
            close_sections=True,
        )
        sections = [
            (SCHEDULE, 22, financing_box, financing),
            (OBJECTS, 22, first_box, objects[: len(first_codes)]),
            (OBJECTS, 23, next_box, objects[len(first_codes) :]),
            (EMPLOYMENT, 23, staffing_box, staffing),
        ]
        tables = [
            {
                **account,
                "schedule": name,
                "printed_page": page,
                "bbox": list(box),
                "rows": rows,
                "unit": "FTEs" if name == EMPLOYMENT else "millions of dollars",
            }
            for name, page, box, rows in sections
        ]
        tables[2]["header_printed_page"] = 22
        tables[2]["header_bbox"] = list(first_box)
        return tables


def senate_tables(pdf, page_offset):
    code = "001–0123–0–1–801"
    continued = "Program and Financing—Continued"
    layouts = (
        (21, 276, (631, 753), SCHEDULE, "0001 1000 1011 1021 1070"),
        (
            22,
            0,
            (73, 441),
            continued,
            "1100 1900 1930 1941 3000 3010 3011 3020 3040 3041 3050 3100 3200 "
            "4000 4010 4011 4020 4033 4040 4052 4070 4080 4180 4190",
        ),
        (22, 0, (472, 649), OBJECTS, "11.1 11.3 11.5 11.9 12.1 23.1 23.2 25.1 25.3 25.4 26.0 31.0 32.0 99.9"),
        (22, 0, (653, 700), EMPLOYMENT, "1001"),
    )
    tables = []
    with pymupdf.open(stream=pdf, filetype="pdf") as document:
        for page, offset, (top, bottom), title, codes in layouts:
            source = document[page + page_offset - 1]
            box = pymupdf.Rect(34 + offset, top, 302 + offset, bottom)
            inherited = ()
            if title == continued:
                # The account/fiscal header repeats; the Budgetary resources section does not.
                if tables[-1]["rows"][-1]["headings"] != ["Budgetary resources:"]:
                    raise ValueError("Unexpected section at Senate financing page break")
                inherited = ((51.8, "Budgetary resources:"),)
            rows = parse_table(
                source, box, offset, title, code, codes.split(), close_sections=True, inherited=inherited
            )
            if title == EMPLOYMENT and rows[0]["label"] != "Direct civilian full-time equivalent employment":
                raise ValueError("Unexpected employment metric")
            tables.append(
                {
                    "agency": ARCHITECT,
                    "account": "Senate Office Buildings",
                    "account_code": code,
                    "schedule": SCHEDULE if title == continued else title,
                    "printed_page": page,
                    "columns": COLUMNS,
                    "bbox": list(box),
                    "rows": rows,
                    "unit": "FTEs" if title == EMPLOYMENT else "millions of dollars",
                }
            )
    return tables


def saved_pdf(db, root, url):
    row = db.execute(
        """SELECT s.id,c.id,c.artifact FROM captures c JOIN sources s ON s.id=c.source
        WHERE s.url=? AND c.level='direct_http' AND c.state='succeeded'
        ORDER BY c.acquired DESC, c.id DESC LIMIT 1""",
        (url,),
    ).fetchone()
    if not row:
        return None
    artifact = Path(row[2])
    digest = artifact.name
    if not re.fullmatch(r"[0-9a-f]{64}", digest) or artifact != Path("storage/objects") / digest[:2] / digest:
        raise ValueError("Invalid PDF artifact path")
    path = (root / artifact).resolve()
    if not path.is_relative_to(root / "storage/objects"):
        raise ValueError("PDF artifact outside object store")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("PDF capture failed content-address verification")
    return row[0], row[1], data


def reviewed_cells(rows, *, table=None):
    """Each cell of a fixed-position table as (locator, chapter reference without its capture, item value)."""
    agency, account, account_code = AGENCY, "Salaries and Expenses", ACCOUNT
    schedule, page, unit, field = SCHEDULE, 19, "millions of dollars", "millions_usd"
    if table is not None:
        agency, account, account_code = table["agency"], table["account"], table["account_code"]
        schedule, page, unit, field = table["schedule"], table["printed_page"], table["unit"], "value"
    for row in rows:
        for cell in row["cells"]:
            col = cell["column"]
            locator = {
                "type": "pdf_schedule_cell",
                "printed_page": page,
                "pdf_page": page + 6,
                "account_code": account_code,
                "schedule": schedule,
                "row": row["code"],
                "column": col,
            }
            period = "FY" + col[:4]
            measure = {
                "metric": row["label"],
                "period": period,
                "qualifier": col[5:],
                "unit": unit,
                "basis": row["label"],
                "original_expression": cell["expression"],
                "value": cell[field],
            }
            value = {
                "kind": "statistic",
                "title": f"{agency} · {row['label']} · {col}",
                "original_text": cell["expression"],
                "entities": [agency],
                "data": {
                    "account": account,
                    "fund": "Federal Funds",
                    "branch": "Legislative Branch",
                    "hierarchy": row["headings"],
                    "source_label": row["source_label"],
                    "fiscal_period": period,
                    "source_column": col,
                    "unit": unit,
                },
                "measurements": [] if cell[field] is None else [measure],
            }
            if table is not None:
                locator["bbox"] = table["bbox"]
                if "header_printed_page" in table:
                    locator["header_printed_page"] = table["header_printed_page"]
                    locator["header_bbox"] = table["header_bbox"]
                value["title"] = f"{agency} · {account} · {row['label']} · {col}"
            yield locator, {"url": CHAPTER, "locator": {**locator, "pdf_page": page - 12}}, value


def run(root, collect=False, *, neighboring=False, house=False, senate=False):
    root = Path(root).resolve()
    if sum((house, neighboring, senate)) > 1:
        raise ValueError("Select one schedule collection")
    reader = next(
        (
            fn
            for chosen, fn in ((house, house_tables), (senate, senate_tables), (neighboring, account_tables))
            if chosen
        ),
        None,
    )
    with writer_lock(root) if collect else nullcontext():
        return _process(root, collect, reader)


def _process(root, collect, reader):
    catalog = root / "storage/catalog.sqlite"
    with closing(sqlite3.connect(catalog.as_uri() + "?mode=ro", uri=True)) as db:
        volume = saved_pdf(db, root, VOLUME)
        chapter = saved_pdf(db, root, CHAPTER)
        saved = saved_cells(db, volume[0]) if volume else {}
    if not volume:
        raise ValueError("The saved FY2027 full Appendix capture is required")
    parsed = reader(volume[2], 6) if reader else parse_schedule(volume[2], 25)
    if not chapter and not collect:
        raise ValueError("Run --collect once to save the GovInfo chapter")
    if not chapter:
        pdf, text, metadata, status = retrieve(CHAPTER)
        if status != 200 or metadata.get("format") != "pdf":
            raise ValueError(f"GovInfo chapter download did not return a PDF (HTTP {status})")
    else:
        pdf = chapter[2]
    comparison = reader(pdf, -12) if reader else parse_schedule(pdf, 7)
    if parsed != comparison:
        raise ValueError("The full volume and chapter disagree")
    if collect:
        tables = [(t["rows"], t) for t in parsed] if reader else [(parsed, None)]
        cells = [c for rows, table in tables for c in reviewed_cells(rows, table=table)]
        # A cell saved at this locator by any command keeps its identity; --chapters may have saved it.
        changed = [
            f"{loc['account_code']} row {loc['row']}, {loc['column']}: saved {saved[cell_key(loc)]}, "
            f"read {value['original_text']}"
            for loc, _, value in cells
            if saved.get(cell_key(loc), value["original_text"]) != value["original_text"]
        ]
        if changed:
            # Before the store is opened, so a newly fetched chapter leaves no capture or object behind.
            raise ValueError("Saved cells differ from the schedule: " + "; ".join(changed[:5]))
        store = Store(root)
        with closing(store.db), store.db:
            if not chapter:
                sid = store.source(
                    TOPIC, CHAPTER, "FY2027 Budget Appendix · Legislative Branch", "2026-04-03", "budget-appendix"
                )
                cid = store.capture(sid, "direct_http", pdf, text, metadata, status)
                chapter = (sid, cid, pdf)
            for locator, reference, value in cells:
                if cell_key(locator) not in saved:
                    store.item(
                        TOPIC,
                        volume[0],
                        volume[1],
                        value,
                        locator,
                        additional_references=[{"source_id": chapter[0], "capture_id": chapter[1], **reference}],
                    )
    if reader:
        sources = [
            {
                "url": url,
                "capture_id": src[1],
                "source_id": src[0],
                "sha256": hashlib.sha256(src[2]).hexdigest(),
                "pdf_page_offset": offset,
            }
            for url, src, offset in [(VOLUME, volume, 6), (CHAPTER, chapter, -12)]
        ]
        return {"tables": parsed, "sources": sources}
    return {
        "agency": AGENCY,
        "account": "Salaries and Expenses",
        "account_code": ACCOUNT,
        "schedule": SCHEDULE,
        "printed_page": 19,
        "columns": COLUMNS,
        "rows": parsed,
        "sources": [
            {
                "url": url,
                "source_id": src[0],
                "capture_id": src[1],
                "pdf_page": page,
                "sha256": hashlib.sha256(src[2]).hexdigest(),
            }
            for url, src, page in [(VOLUME, volume, 25), (CHAPTER, chapter, 7)]
        ],
    }


CHAPTER_URL = "https://www.govinfo.gov/content/pkg/BUDGET-2027-APP/pdf/BUDGET-2027-APP-{}.pdf"
# GovInfo granules of the FY2027 Appendix that print account schedules.
CHAPTERS = {
    "2-3": "Legislative Branch",
    "2-4": "Judicial Branch",
    "2-5": "Department of Agriculture",
    "2-6": "Department of Commerce",
    "2-7": "Department of Education",
    "2-8": "Department of Energy",
    "2-9": "Department of Health and Human Services",
    "2-10": "Department of Homeland Security",
    "2-11": "Department of Housing and Urban Development",
    "2-12": "Department of the Interior",
    "2-13": "Department of Justice",
    "2-14": "Department of Labor",
    "2-15": "Department of State and Other International Programs",
    "2-16": "Department of Transportation",
    "2-17": "Department of the Treasury",
    "2-18": "Department of Veterans Affairs",
    "2-19": "Department of War",
    "2-20": "Corps of Engineers-Civil Works",
    "2-21": "Other Defense-Civil Programs",
    "2-22": "Environmental Protection Agency",
    "2-23": "Executive Office of the President",
    "2-24": "General Services Administration",
    "2-25": "National Aeronautics and Space Administration",
    "2-26": "National Science Foundation",
    "2-27": "Office of Personnel Management",
    "2-28": "Small Business Administration",
    "2-29": "Social Security Administration",
    "2-30": "Other Independent Agencies",
    "3-3": "Financing Vehicles and the Board of Governors of the Federal Reserve",
    "3-4": "Government-Sponsored Enterprises",
}


def cell_key(locator):
    return (
        locator["account_code"],
        locator["schedule"],
        locator["printed_page"],
        locator["row"],
        locator.get("row_occurrence", 1),
        locator["column"],
    )


def saved_cells(db, volume_source):
    """Expressions of the schedule cells already collected from the full volume, by locator."""
    rows = db.execute(
        """SELECT json_extract(payload,'$.references[0].locator'), json_extract(payload,'$.original_text')
        FROM items WHERE topic=? AND source=?
        AND json_extract(payload,'$.references[0].locator.type')='pdf_schedule_cell'""",
        (TOPIC, volume_source),
    )
    return {cell_key(json.loads(locator)): expression for locator, expression in rows}


def schedule_cells(schedule, other, chapter, title):
    """Each cell of a verified schedule as (volume locator, chapter reference locator, item value)."""
    schedule_name = schedule.schedule
    agency = schedule.bureau or title
    for row in schedule.rows:
        segment, other_segment = schedule.segments[row["segment"]], other.segments[row["segment"]]
        for cell in row["cells"]:
            column = cell["column"]
            locator = {
                "type": "pdf_schedule_cell",
                "printed_page": segment["printed_page"],
                "pdf_page": segment["page_index"] + 1,
                "account_code": schedule.account_code,
                "schedule": schedule_name,
                "row": row["code"],
                "column": column,
                "bbox": segment["bbox"],
            }
            if row["occurrence"] > 1:
                # Object classes and receipt lines repeat within a schedule; count them in printed order.
                locator["row_occurrence"] = row["occurrence"]
            if not segment["own_header"]:
                header = next(s for s in reversed(schedule.segments[: row["segment"]]) if s["own_header"])
                locator["header_printed_page"], locator["header_bbox"] = header["printed_page"], header["bbox"]
            period = "FY" + column[:4]
            measure = {
                "metric": row["label"],
                "period": period,
                "qualifier": column[5:],
                "unit": row["unit"],
                "basis": row["label"],
                "original_expression": cell["expression"],
                "value": cell["value"],
            }
            data = {
                "account": schedule.account,
                "fund": schedule.fund,
                "chapter": title,
                "hierarchy": row["headings"],
                "source_label": row["source_label"],
                "fiscal_period": period,
                "source_column": column,
                "unit": row["unit"],
            }
            value = {
                "kind": "statistic",
                "title": f"{agency} · {schedule.account} · {row['label']} · {column}",
                "original_text": cell["expression"],
                "entities": [agency],
                "data": {k: v for k, v in data.items() if v is not None},
                "measurements": [] if cell["value"] is None else [measure],
            }
            reference = {
                "url": CHAPTER_URL.format(chapter),
                "locator": {**locator, "pdf_page": other_segment["page_index"] + 1},
            }
            yield locator, reference, value


def chapter_extent(whole, second):
    """The page numbers the full volume prints for the chapter a copy opens, and why the copy lacks them, if so.

    A chapter opens on a page numbered at the foot and runs to the next such page.
    """
    numbers = second.page_numbers
    if 0 not in second.openings:
        return [], "it does not start at a chapter opening"
    start = next((i for i in sorted(whole.openings) if whole.page_numbers[i] == numbers[0]), None)
    if start is None:
        return [], f"printed page {numbers[0]} does not open a chapter in the full volume"
    end = next((i for i in sorted(whole.openings) if i > start), len(whole.page_numbers))
    expected = whole.page_numbers[start:end]
    if len(numbers) != len(expected) or any(a != b for a, b in zip(numbers, expected) if None not in (a, b)):
        last = next((n for n in reversed(expected) if n is not None), None)
        return expected, (
            f"it has {len(numbers)} pages; the full volume prints {len(expected)} for this chapter, "
            f"printed pages {expected[0]}–{last}"
        )
    return expected, None


def run_schedules(root, chapters, collect=False, *, account=None):
    """Read every schedule in the chosen chapters; save the cells both official copies agree on."""
    root = Path(root).resolve()
    unknown = [c for c in chapters if c not in CHAPTERS]
    if unknown:
        raise ValueError(f"Unknown Appendix chapter: {', '.join(unknown)}")
    with writer_lock(root) if collect else nullcontext():
        return _process_schedules(root, list(dict.fromkeys(chapters)), collect, account)


def _process_schedules(root, chapters, collect, account):
    catalog = root / "storage/catalog.sqlite"
    with closing(sqlite3.connect(catalog.as_uri() + "?mode=ro", uri=True)) as db:
        volume = saved_pdf(db, root, VOLUME)
        if not volume:
            raise ValueError("The saved FY2027 full Appendix capture is required")
        copies = {c: saved_pdf(db, root, CHAPTER_URL.format(c)) for c in chapters}
        saved = saved_cells(db, volume[0])
    by_page, titles = defaultdict(list), set()
    whole = appendix_scan.scan(volume[2])
    for schedule in whole.schedules:
        by_page[schedule.segments[0]["printed_page"]].append(schedule)
        titles.add(schedule.key)
    saved_in, untitled = defaultdict(set), defaultdict(set)
    for key in saved:
        saved_in[key[:2]].add(key)
        if key[:2] not in titles:
            # Saved under a schedule title this reading does not find for the account.
            untitled[key[0]].add(key[1])
    downloads, reports, unresolved, tables, writes = {}, [], [], [], []
    for chapter in chapters:
        title, url = CHAPTERS[chapter], CHAPTER_URL.format(chapter)
        entry = {
            "chapter": chapter,
            "title": title,
            "url": url,
            "status": "compared",
            "accounts": 0,
            "schedules": 0,
            "verified": 0,
            "unresolved": 0,
            "cells": 0,
            "cells_saved_before": 0,
        }
        reports.append(entry)
        copy = copies[chapter]
        if not copy and not collect:
            entry["status"] = "second copy not saved; --collect fetches it"
            continue
        if not copy:
            pdf, text, metadata, status = retrieve(url)
            if status != 200 or metadata.get("format") != "pdf":
                entry["status"] = f"GovInfo chapter download did not return a PDF (HTTP {status})"
                continue
            downloads[chapter] = (pdf, text, metadata, status)
        else:
            pdf = copy[2]
        entry["sha256"] = hashlib.sha256(pdf).hexdigest()
        second = appendix_scan.scan(pdf)
        extent, shortfall = chapter_extent(whole, second)
        if shortfall:
            # Schedules on an absent page would otherwise go unlisted, so compare nothing.
            entry["status"] = "second copy incomplete: " + shortfall
            downloads.pop(chapter, None)
            continue
        others = {(s.key, s.segments[0]["printed_page"]): s for s in second.schedules}
        accounts, compared = set(), set()
        # Every page of the chapter's span in either copy, so a page whose number was not read in one of them
        # still has its schedules listed.
        pages = second.printed_pages | {n for n in extent if n is not None}
        for page in range(min(pages), max(pages) + 1) if pages else ():
            for schedule in by_page.get(page, []):
                compared.add((schedule.key, page))
                if account and schedule.account_code != account:
                    continue
                accounts.add(schedule.account_code)
                entry["schedules"] += 1
                other = others.get((schedule.key, page))
                cells = []
                if schedule.problems:
                    status, reasons = "unreadable", schedule.problems
                elif other is None:
                    status, reasons = "missing from second copy", []
                elif other.problems:
                    status, reasons = "second copy unreadable", other.problems
                else:
                    mine, theirs = appendix_scan.comparable(schedule), appendix_scan.comparable(other)
                    status, reasons = "copies disagree", [k for k in mine if mine[k] != theirs[k]]
                    if not reasons:
                        cells = list(schedule_cells(schedule, other, chapter, title))
                        reasons = [
                            f"row {loc['row']}, {loc['column']}: saved {saved[cell_key(loc)]}, read {v['original_text']}"
                            for loc, _, v in cells
                            if saved.get(cell_key(loc), v["original_text"]) != v["original_text"]
                        ]
                        # A saved cell this reading does not produce would be written again under another locator.
                        unread = saved_in[schedule.key] - {cell_key(loc) for loc, _, _ in cells}
                        reasons += [
                            f"saved cell not read: printed page {k[2]}, row {k[3]}, {k[5]}" for k in sorted(unread)
                        ]
                        reasons += [
                            f"saved cells under a schedule title not read for this account: {t}"
                            for t in sorted(untitled[schedule.account_code])
                        ]
                        status = "conflicts with saved cells" if reasons else "verified"
                if status != "verified":
                    entry["unresolved"] += 1
                    unresolved.append(
                        {
                            "chapter": chapter,
                            "account_code": schedule.account_code,
                            "schedule": schedule.schedule,
                            "printed_page": page,
                            "status": status,
                            "reasons": reasons[:5],
                        }
                    )
                    continue
                entry["verified"] += 1
                entry["cells"] += len(cells)
                fresh = [c for c in cells if cell_key(c[0]) not in saved]
                entry["cells_saved_before"] += len(cells) - len(fresh)
                writes.append((chapter, fresh))
                if account:
                    tables.append({**appendix_scan.comparable(schedule), "chapter": title})
        for (key, page), other in others.items():
            if (key, page) in compared or (account and other.account_code != account):
                continue
            accounts.add(other.account_code)
            entry["schedules"] += 1
            entry["unresolved"] += 1
            unresolved.append(
                {
                    "chapter": chapter,
                    "account_code": other.account_code,
                    "schedule": other.schedule,
                    "printed_page": page,
                    "status": "missing from full volume",
                    "reasons": [],
                }
            )
        entry["accounts"] = len(accounts)
    if collect:
        store = Store(root)
        with closing(store.db), store.db:
            references = {c: copy[:2] for c, copy in copies.items() if copy}
            for chapter, (pdf, text, metadata, status) in downloads.items():
                sid = store.source(
                    TOPIC,
                    CHAPTER_URL.format(chapter),
                    f"FY2027 Budget Appendix · {CHAPTERS[chapter]}",
                    "2026-04-03",
                    "budget-appendix",
                )
                references[chapter] = sid, store.capture(sid, "direct_http", pdf, text, metadata, status)
            for chapter, cells in writes:
                sid, cid = references[chapter]
                for locator, reference, value in cells:
                    store.item(
                        TOPIC,
                        volume[0],
                        volume[1],
                        value,
                        locator,
                        additional_references=[{"source_id": sid, "capture_id": cid, **reference}],
                    )
    totals = {
        k: sum(e[k] for e in reports)
        for k in ("accounts", "schedules", "verified", "unresolved", "cells", "cells_saved_before")
    }
    totals["cells_new"] = totals["cells"] - totals["cells_saved_before"]
    totals["collected"] = collect
    result = {
        "summary": totals,
        "chapters": reports,
        "unresolved": unresolved,
        "volume": {
            "url": VOLUME,
            "source_id": volume[0],
            "capture_id": volume[1],
            "sha256": hashlib.sha256(volume[2]).hexdigest(),
        },
    }
    if account:
        result["tables"] = tables
    return result


def schedules_report(result):
    total = result["summary"]
    lines = [
        "# FY2027 Budget Appendix · account schedules",
        "",
        f"{total['verified']} of {total['schedules']} schedules in {total['accounts']} accounts match in both "
        f"official copies, giving {total['cells']} cells. {total['cells_saved_before']} were saved before; "
        f"{total['cells_new']} {'were added' if total['collected'] else 'are new'}.",
        "",
        "| Chapter | Accounts | Schedules | Verified | Unresolved | Cells | Status |",
        "| --- | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for e in result["chapters"]:
        lines.append(
            f"| {e['chapter']} {e['title']} | {e['accounts']} | {e['schedules']} | {e['verified']} | "
            f"{e['unresolved']} | {e['cells']} | {e['status']} |"
        )
    if result["unresolved"]:
        lines += ["", "## Unresolved schedules", "", "Nothing is saved for these.", ""]
        lines += [
            f"- {u['account_code']} · {u['schedule']} · printed page {u['printed_page']} · {u['status']}"
            + (": " + "; ".join(u["reasons"]) if u["reasons"] else "")
            for u in result["unresolved"]
        ]
    for table in result.get("tables", []):
        pages = ", ".join(str(s["printed_page"]) for s in table["segments"])
        lines += [
            "",
            f"## {table['bureau'] or table['chapter']} · {table['account']}",
            "",
            f"{table['schedule']} · {table['account_code']} · printed page {pages}",
            "",
            "| Row | Measure | " + " | ".join(table["columns"]) + " |",
            "| --- | --- |" + " ---: |" * len(table["columns"]),
        ]
        for row in table["rows"]:
            cells = [c["expression"] if c["value"] is not None else "···" for c in row["cells"]]
            lines.append("| " + " | ".join([row["code"], f"{row['label']} ({row['unit']})", *cells]) + " |")
    return "\n".join(lines)


def report(result):
    by_code = {r["code"]: r for r in result["rows"]}

    def table_row(row):
        values = [c["expression"] if c["millions_usd"] is not None else "···" for c in row["cells"]]
        return "| " + " | ".join([row["code"], row["label"], *values]) + " |"

    lines = [
        "# Congressional Budget Office · Salaries and Expenses",
        "",
        "FY2027 Budget Appendix · Legislative Branch · Federal Funds · Printed page 19",
        "",
        "The program and financing schedule reports amounts in millions of dollars. "
        "FY2025 is actual. FY2026 and FY2027 are the estimates printed in the April 2026 budget.",
        "",
        "| Row | Measure (USD millions) | FY2025 actual | FY2026 estimate | FY2027 estimate |",
        "| --- | --- | ---: | ---: | ---: |",
        table_row(by_code["4180"]),
        table_row(by_code["4190"]),
        "",
        "## Full account schedule",
        "",
        f"Account {ACCOUNT}. Rows include balances, movements, subtotals and memorandum entries. "
        "The dot symbol reproduces a printed leader in a value column and carries no numeric value "
        "in this extract.",
        "",
    ]
    section = None
    for row in result["rows"]:
        if row["headings"][0] != section:
            if section is not None:
                lines.append("")
            section = row["headings"][0]
            lines.extend(
                [
                    f"### {section.rstrip(':')}",
                    "",
                    "| Row | Measure (USD millions) | FY2025 actual | FY2026 estimate | FY2027 estimate |",
                    "| --- | --- | ---: | ---: | ---: |",
                ]
            )
        lines.append(table_row(row))
    lines.extend(["", "## Source copies", ""])
    for source in result["sources"]:
        lines.append(
            f"- [{source['url'].split('/')[2]} · PDF page {source['pdf_page']}]"
            f"({source['url']}#page={source['pdf_page']}) · capture `{source['capture_id']}`"
        )
    return "\n".join(lines)


def account_report(result):
    lines = [
        "# FY2027 Budget Appendix · account schedules",
        "",
        "The FY2025 column reports actuals. FY2026 and FY2027 are estimates from the April 2026 budget. "
        "Dots reproduce unvalued source cells.",
        "",
    ]
    for table in result["tables"]:
        page = table["printed_page"]
        location = f"printed page {page}"
        if "header_printed_page" in table:
            location += f" · continued from page {table['header_printed_page']}"
        lines.extend(
            [
                f"## {table['agency']} · {table['account']}",
                "",
                f"{table['schedule']} · {table['account_code']} · {location}",
                "",
                f"| Row | Measure ({table['unit']}) | FY2025 actual | FY2026 est. | FY2027 est. |",
                "| --- | --- | ---: | ---: | ---: |",
            ]
        )
        for row in table["rows"]:
            cells = [c["expression"] if c["value"] is not None else "···" for c in row["cells"]]
            lines.append("| " + " | ".join([row["code"], row["label"], *cells]) + " |")
        lines += [
            "",
            " · ".join(
                f"[{s['url'].split('/')[2]}]({s['url']}#page={page + s['pdf_page_offset']})" for s in result["sources"]
            ),
            "",
        ]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--collect", action="store_true", help="Save the chapter and verified cells in one transaction")
    parser.add_argument("--format", choices=("json", "markdown"), default="json")
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--senate-office-buildings", action="store_true", help="Read the Senate account on printed pages 21–22"
    )
    group.add_argument(
        "--house-office-buildings", action="store_true", help="Read the House account on printed pages 22–23"
    )
    group.add_argument(
        "--neighboring-accounts", action="store_true", help="Read the four account panels on printed pages 20–21"
    )
    group.add_argument("--chapters", help="Read every schedule in these GovInfo chapters, e.g. 2-3,2-4, or all")
    parser.add_argument("--account", help="With --chapters: limit to one identification code and print its tables")
    args = parser.parse_args()
    if args.chapters:
        chosen = list(CHAPTERS) if args.chapters == "all" else args.chapters.split(",")
        account = args.account.replace("-", "–") if args.account else None
        result = run_schedules(args.root, chosen, collect=args.collect, account=account)
        print(schedules_report(result) if args.format == "markdown" else dumps(result))
        return
    if args.account:
        parser.error("--account requires --chapters")
    result = run(
        args.root,
        collect=args.collect,
        neighboring=args.neighboring_accounts,
        house=args.house_office_buildings,
        senate=args.senate_office_buildings,
    )
    render = account_report if "tables" in result else report
    print(render(result) if args.format == "markdown" else dumps(result))


if __name__ == "__main__":
    main()
