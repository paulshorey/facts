"""Read the table parts of a saved OGE Form 278e disclosure, one item per printed row."""

import argparse
from collections import Counter
from contextlib import closing, nullcontext
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
import hashlib
from pathlib import Path
import re
import sqlite3

import pymupdf

from .appendix import saved_pdf
from .core import ROOT, Store, dumps, ident
from .runtime import writer_lock


FORM = "OGE Form 278e"
TOPIC = "trump-second-term"
FILER = "Donald J. Trump"
# The official copy comes first: it is the cited reference when it is saved.
URLS = (
    "https://extapps2.oge.gov/201/Presiden.nsf/PAS+Index/69AEAA9D7455ACD585258E27002DDEE1/$FILE/Donald-J-Trump-2026-278ANNUAL.pdf",
    "https://fm.cnbc.com/applications/cnbc.com/resources/editorialfiles/2026/06/30/Donald-J-Trump-2026-278ANNUAL.pdf",
    "https://www.citizensforethics.org/wp-content/uploads/2026/06/Donald-J-Trump-2026-278ANNUAL.pdf",
)


@dataclass(frozen=True)
class Layout:
    part: int
    schedule: str | None
    name: str
    kind: str
    columns: tuple[str, ...]
    fields: tuple[str, ...]
    required: tuple[str, ...]


ASSET_COLUMNS = ("#", "Description", "EIF", "Value", "Income Type", "Income Amount")
ASSET_FIELDS = ("description", "eif", "value", "income_type", "income_amount")
LAYOUTS = (
    Layout(
        1,
        None,
        "Filer's Positions Held Outside United States Government",
        "fact",
        ("#", "Organization Name", "City/State", "Organization Type", "Position Held", "From", "To"),
        ("organization", "location", "organization_type", "position", "from", "to"),
        ("organization", "position"),
    ),
    Layout(
        2,
        None,
        "Filer's Employment Assets & Income and Retirement Accounts",
        "fact",
        ASSET_COLUMNS,
        ASSET_FIELDS,
        ("description",),
    ),
    Layout(
        2,
        "Schedule 1",
        "Filer's Employment Assets & Income and Retirement Accounts",
        "fact",
        (
            "#",
            "Description",
            "Underlying Assets and Location",
            "EIF",
            "Value",
            "Income Type",
            "Income Amount",
            "Ownership %",
        ),
        ("description", "underlying_assets_and_location", "eif", "value", "income_type", "income_amount", "ownership"),
        ("description",),
    ),
    Layout(
        3,
        None,
        "Filer's Employment Agreements and Arrangements",
        "fact",
        ("#", "Employer or Party", "City/State", "Status and Terms", "Date"),
        ("employer_or_party", "location", "status_and_terms", "date"),
        ("employer_or_party", "status_and_terms"),
    ),
    Layout(
        4,
        None,
        "Filer's Sources of Compensation Exceeding $5,000 in a Year",
        "fact",
        ("#", "Source Name", "City/State", "Brief Description of Duties"),
        ("source", "location", "duties"),
        ("source",),
    ),
    Layout(
        5,
        None,
        "Spouse's Employment Assets & Income and Retirement Accounts",
        "fact",
        ASSET_COLUMNS,
        ASSET_FIELDS,
        ("description",),
    ),
    Layout(6, None, "Other Assets and Income", "fact", ASSET_COLUMNS, ASSET_FIELDS, ("description",)),
    Layout(
        7,
        None,
        "Transactions",
        "event",
        ("#", "Description", "Type", "Date", "Amount"),
        ("description", "type", "date", "amount"),
        ("description", "type", "date", "amount"),
    ),
    Layout(
        8,
        None,
        "Liabilities",
        "fact",
        ("#", "Creditor Name", "Type", "Amount", "Year Incurred", "Rate", "Term"),
        ("creditor", "type", "amount", "year_incurred", "rate", "term"),
        ("creditor", "amount"),
    ),
    Layout(
        9,
        None,
        "Gifts and Travel Reimbursements",
        "fact",
        ("#", "Source Name", "City/State", "Brief Description", "Value"),
        ("source", "location", "description", "value"),
        ("source", "description", "value"),
    ),
)
LAYOUT = {(layout.part, layout.schedule): layout for layout in LAYOUTS}
# Only these tables print account or section labels between their rows.
SECTIONED = {(2, "Schedule 1"), (5, None), (6, None), (7, None)}
AMOUNT_FIELDS = {"value", "income_amount", "amount"}
TRANSACTION_TYPES = {"purchase", "sale", "exchange"}
NUMBER = re.compile(r"(\d+)\.?|(\d+)\.(\d+)([a-z]?)")
MONEY = r"\$?\s?(\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?)"
CURRENCIES = {"EURO": "EUR", "GBP": "GBP"}
# A numbered row holding only one of these reports nothing itself.
EMPTY_ENTRY = re.compile(r"N/A|None", re.I)
ATTACHMENT_PREFIX = re.compile(r"See\s+attached\b", re.I)
SCHEDULE_REFERENCE = re.compile(r"See\s+attached\s+(Schedule\s+\w+)\.?", re.I)
# Where one copy prints a part or label; two copies of the same filing can differ in these.
PAGE_LOCATIONS = {"pdf_page", "first_pdf_page", "last_pdf_page", "pages"}


def number(text):
    value = Decimal(text.replace(",", ""))
    return int(value) if value == value.to_integral_value() else float(value)


def parse_amount(text):
    """Return the printed category and only the bounds it states; None when the form is not recognized."""
    foreign = re.search(r"\.?\s+(Euro|EURO|GBP)$", text)
    body = text[: foreign.start()] if foreign else text
    result = {"expression": text, "currency": CURRENCIES[foreign[1].upper()] if foreign else "USD"}
    if bool(foreign) == ("$" in body):
        return None
    if match := re.fullmatch(rf"None \(or less than {MONEY}\)", body):
        return {**result, "form": "none_or_less_than", "below": number(match[1])}
    if match := re.fullmatch(rf"Over {MONEY}", body):
        return {**result, "form": "over", "above": number(match[1])}
    if match := re.fullmatch(rf"{MONEY} (?:-|to) {MONEY}", body):
        low, high = number(match[1]), number(match[2])
        return {**result, "form": "range", "low": low, "high": high} if low < high else None
    if match := re.fullmatch(MONEY, body):
        return {**result, "form": "exact", "amount": number(match[1])}
    return None


def merged(values, tolerance=1.5):
    groups = []
    for value in sorted(values):
        if groups and value - groups[-1][-1] <= tolerance:
            groups[-1].append(value)
        else:
            groups.append([value])
    return [sum(group) / len(group) for group in groups]


def text_lines(words):
    """Join words in reading order; baselines within two points form one printed line."""
    lines = []
    for word in sorted(words, key=lambda w: ((w[1] + w[3]) / 2, w[0])):
        middle = (word[1] + word[3]) / 2
        if lines and middle - lines[-1][0] <= 2:
            lines[-1][1].append(word)
        else:
            lines.append([middle, [word]])
    return [" ".join(w[4] for w in sorted(line, key=lambda w: w[0])) for _, line in lines]


def visible_words(page):
    # Google Sheets pads accounting-format numbers with transparent parentheses.
    # A reader that keeps them turns "$ 38,537,526" into "( $ 38,537,526 )".
    hidden = [
        pymupdf.Rect(span["bbox"])
        for block in page.get_text("dict")["blocks"]
        for line in block.get("lines", [])
        for span in line["spans"]
        if span.get("alpha", 255) == 0 and span["text"].strip()
    ]
    words = []
    for word in page.get_text("words"):
        center = pymupdf.Point((word[0] + word[2]) / 2, (word[1] + word[3]) / 2)
        if not any(center in box for box in hidden):
            words.append(word)
    return words


def rules(page):
    horizontal, vertical = [], []
    for path in page.get_drawings():
        if "s" not in path["type"]:
            continue
        for item in path["items"]:
            if item[0] != "l":
                continue
            a, b = item[1], item[2]
            if abs(a.y - b.y) < 0.5 and abs(a.x - b.x) > 1:
                horizontal.append((a.y, min(a.x, b.x), max(a.x, b.x)))
            elif abs(a.x - b.x) < 0.5 and abs(a.y - b.y) > 1:
                vertical.append((a.x, min(a.y, b.y), max(a.y, b.y)))
    return horizontal, vertical


def row_rules(horizontal, left, right):
    """Ruled lines that cross the whole table; a rule can be drawn as several segments."""
    found = []
    for y in merged({y for y, _, _ in horizontal}, 1.0):
        reach, covered = left, 0.0
        for _, start, end in sorted((s for s in horizontal if abs(s[0] - y) <= 1.0), key=lambda s: s[1]):
            start, end = max(start, reach, left), min(end, right)
            if end > start:
                covered += end - start
                reach = end
        if covered >= 0.98 * (right - left):
            found.append(y)
    return found


def read_page(page, pdf_page):
    """Return the ruled table on one page, or the reason the page holds none."""
    words = visible_words(page)
    result = {
        "pdf_page": pdf_page,
        "part": None,
        "schedule": None,
        "attachment": None,
        "printed_page": None,
        "printed_total": None,
        "header": None,
        "rows": [],
        "outside": [],
    }
    marks = sorted((w for w in words if w[4] == "#"), key=lambda w: w[1])
    top = "\n".join(text_lines([w for w in words if not marks or w[1] < marks[0][3] + 2]))
    if match := re.search(r"^Part (\d+): (.+)$", top, re.M):
        result["part"], result["part_title"] = int(match[1]), match[2].strip()
    if match := re.search(r"^((?:Schedule|Exhibit) \w+) for Part (\d+)$", top, re.M):
        result["attachment"], result["attachment_part"] = match[1], int(match[2])
        result["schedule"] = match[1] if match[1].startswith("Schedule") else None
    if match := re.search(r"(?<![\d/])(\d+) of (\d+)(?![\d/])", top):
        result["printed_page"], result["printed_total"] = int(match[1]), int(match[2])
    if not marks or result["part"] is None:
        return result
    # The name cell sits between the "Filer's Name" caption and the part title. Page furniture is removed.
    lines = top.split("\n")
    start = next((i for i, line in enumerate(lines) if "Filer's Name" in line), None)
    end = next(i for i, line in enumerate(lines) if re.match(r"Part \d+: ", line))
    result["filer_name"] = None
    if start is not None and start < end:
        name = re.sub(
            r"Filer's Name|(?:Schedule|Exhibit) \w+ for Part \d+|Page|Number|\d+ of \d+|\bI\b",
            " ",
            " ".join(lines[start:end]),
        )
        result["filer_name"] = " ".join(name.split())
    mark = marks[0]
    middle = (mark[1] + mark[3]) / 2
    horizontal, vertical = rules(page)
    xs = merged(x for x, top_y, bottom in vertical if top_y <= middle <= bottom)
    if len(xs) < 3:
        raise ValueError(f"PDF page {pdf_page}: the table header has no ruled columns")
    ys = row_rules(horizontal, xs[0], xs[-1])
    bands = list(zip(ys, ys[1:]))
    header = next((i for i, (a, b) in enumerate(bands) if a <= middle < b), None)
    if header is None:
        raise ValueError(f"PDF page {pdf_page}: the table header is not inside a ruled row")

    def cells(top_y, bottom):
        columns = [[] for _ in xs[:-1]]
        crossing = False
        for word in words:
            x, y = (word[0] + word[2]) / 2, (word[1] + word[3]) / 2
            if not (top_y <= y < bottom and xs[0] <= x < xs[-1]):
                continue
            index = sum(x >= edge for edge in xs[1:-1])
            columns[index].append(word)
            crossing = crossing or any(word[0] < edge - 1 and word[2] > edge + 1 for edge in xs[1:-1])
        return [" ".join(text_lines(column)) for column in columns], crossing

    result["header"] = cells(*bands[header])[0]
    result["bbox_x"] = [round(xs[0], 1), round(xs[-1], 1)]
    for top_y, bottom in bands[header + 1 :]:
        texts, crossing = cells(top_y, bottom)
        if any(texts):
            result["rows"].append(
                {
                    "cells": texts,
                    "crossing": crossing,
                    "bbox": [round(xs[0], 1), round(top_y, 1), round(xs[-1], 1), round(bottom, 1)],
                }
            )
    body = [w for w in words if (w[1] + w[3]) / 2 >= bands[header][1]]
    result["beside"] = text_lines(
        [w for w in body if (w[1] + w[3]) / 2 < ys[-1] and not xs[0] <= (w[0] + w[2]) / 2 < xs[-1]]
    )
    under = [w for w in body if (w[1] + w[3]) / 2 >= ys[-1]]
    result["outside"] = text_lines(under)
    # A printed note wraps inside one column; a row the rules lost spreads across several.
    result["outside_columns"] = len({sum((w[0] + w[2]) / 2 >= edge for edge in xs) for w in under})
    return result


def check_row(layout, row):
    """Validate one numbered row and add the parsed fields. Returns the reasons it cannot be trusted."""
    reasons = []
    fields = row["fields"]
    if row["crossing"]:
        reasons.append("text crosses a column rule")
    if not NUMBER.fullmatch(row["number"]):
        reasons.append("unrecognized row number")
    reasons += [f"missing {name}" for name in layout.required if not fields[name]]
    if "eif" in fields and fields["eif"] not in {"", "Yes", "No", "N/A"}:
        reasons.append("unrecognized EIF entry")
    amounts = {}
    for name in (name for name in layout.fields if name in AMOUNT_FIELDS):
        if fields[name] and fields[name] != "N/A":
            parsed = parse_amount(fields[name])
            if parsed is None:
                reasons.append(f"unrecognized {name.replace('_', ' ')} expression")
            else:
                amounts[name] = parsed
    if amounts:
        row["amounts"] = amounts
    if layout.part == 7:
        if fields["type"].casefold() not in TRANSACTION_TYPES:
            reasons.append("unrecognized transaction type")
        try:
            day = datetime.strptime(fields["date"], "%m/%d/%Y").date()
            row["date"] = day.isoformat()
        except ValueError:
            reasons.append("unrecognized transaction date")
    return reasons


def label_key(text):
    return re.sub(r"\W+", "", text).casefold()


def parse_filing(pdf, filer=FILER):
    """Parse every table page. Structural disagreements are listed in `problems`."""
    problems, rows, labels, other, part_pages = [], [], [], [], {}
    with pymupdf.open(stream=pdf, filetype="pdf") as document:
        pages = [read_page(page, index) for index, page in enumerate(document, 1)]
        page_count = len(document)
        filer_found = any(page.search_for(filer) for page in document)
    if not filer_found:
        problems.append(f"The filer name {filer!r} is not printed in the PDF")
    previous = {}
    schedule_references = []
    state = {}
    unnamed_before = []
    for page in pages:
        key = (page["part"], page["schedule"])
        layout = LAYOUT.get(key)
        if page["header"] is None or layout is None or page["attachment"] != page["schedule"]:
            label = (
                f"{page['attachment']} for Part {page['attachment_part']}" if page["attachment"] else "no table header"
            )
            other.append(
                (
                    page["pdf_page"],
                    label
                    if page["header"] is None or page["attachment"]
                    else f"Part {page['part']} has no known layout",
                )
            )
            if page["header"] is not None:
                problems.append(f"PDF page {page['pdf_page']}: unexpected table for part {page['part']}")
            elif page["part"] is not None or page["schedule"]:
                # A page that names a form part or schedule must yield its table.
                problems.append(
                    f"PDF page {page['pdf_page']}: no table was read for "
                    f"{page['schedule'] or 'Part ' + str(page['part'])}"
                )
            # A page that names a part, schedule or exhibit belongs to that, not to what follows.
            if page["part"] is not None or page["schedule"] or page["attachment"]:
                unnamed_before = []
            else:
                unnamed_before.append((page["printed_page"], page["printed_total"]))
            continue
        # The printed numbering of the unnamed pages directly before this one.
        leading, unnamed_before = unnamed_before, []
        number_ = page["pdf_page"]
        header = page["header"]
        while len(header) > len(layout.columns) and not header[-1]:
            header = header[:-1]
        if tuple(header) != layout.columns:
            problems.append(f"PDF page {number_}: header {header} differs from Part {layout.part}")
            continue
        if page["attachment"] and page["attachment_part"] != layout.part:
            problems.append(f"PDF page {number_}: {page['attachment']} is printed for Part {page['attachment_part']}")
        if page["filer_name"] is None:
            # A name cell the reader cannot locate is not a blank one: the page's filer is unchecked.
            problems.append(f"PDF page {number_}: the filer name cell was not found")
        elif page["filer_name"] not in {filer, ""}:
            # A blank name cell is tolerated; any other name means the page belongs to another filing.
            problems.append(f"PDF page {number_}: the filer name cell reads {page['filer_name']!r}")
        if page.get("part_title") != layout.name:
            problems.append(f"PDF page {number_}: part title {page.get('part_title')!r} differs from the form")
        # Page continuity is checked separately for the form and each attached schedule.
        group = previous.setdefault(layout.schedule, {"printed": None, "pdf": None, "part": 0, "total": None})
        if page["printed_page"] is None:
            problems.append(f"PDF page {number_}: no printed page number")
        elif group["printed"] is None:
            # A sequence opening on printed page N needs N-1 unnamed pages directly before it, each
            # unnumbered or numbered as that page of the same sequence; pages of the form, a schedule
            # or another numbering cannot stand in for its missing pages. More unnamed pages than
            # that is material in front, such as a mirror's cover page.
            needed = page["printed_page"] - 1
            own = leading[len(leading) - needed :] if 0 <= needed <= len(leading) else None
            if own is None or any(
                printed is not None and (printed, total) != (index, page["printed_total"])
                for index, (printed, total) in enumerate(own, 1)
            ):
                problems.append(f"PDF page {number_}: printed page {page['printed_page']} does not start a sequence")
        elif (
            page["printed_page"] != group["printed"] + 1
            or number_ != group["pdf"] + 1
            or page["printed_total"] != group["total"]
        ):
            problems.append(
                f"PDF page {number_}: printed page {page['printed_page']} of {page['printed_total']} "
                f"does not follow page {group['printed']} of {group['total']}"
            )
        if layout.part < group["part"]:
            problems.append(f"PDF page {number_}: Part {layout.part} follows Part {group['part']}")
        group.update(printed=page["printed_page"], pdf=number_, part=layout.part, total=page["printed_total"])
        part_pages.setdefault(key, []).append(number_)
        if not page["rows"]:
            # A header with nothing under it means the body rows or their rules were lost.
            problems.append(f"PDF page {number_}: the Part {layout.part} table has a header and no rows")
        if page["beside"]:
            problems.append(f"PDF page {number_}: text beside the table: {page['beside'][:2]}")
        if any(re.match(r"\d+(?:\.\d+[a-z]?)?\.?(?:\s|$)", line) for line in page["outside"]):
            # A numbered line under the last rule is a row the rules did not enclose.
            problems.append(f"PDF page {number_}: numbered text under the table: {page['outside'][:2]}")
        elif page["outside"] and not (re.match(r"\*[^*\s]", page["outside"][0]) and page["outside_columns"] == 1):
            # Only a printed note belongs under the table: one asterisk, then text, within one column.
            # Asset descriptions can open with asterisks too, such as "***CARNIVAL CORP".
            problems.append(f"PDF page {number_}: text under the table is not a note: {page['outside'][:2]}")
        if page["outside"]:
            labels.append(
                {
                    "part": layout.part,
                    "schedule": layout.schedule,
                    "pdf_page": number_,
                    "kind": "outside_table",
                    "text": " ".join(page["outside"]),
                }
            )

        run = state.setdefault(key, {"section": None, "whole": None, "sub": None, "fresh": True})
        for position, raw in enumerate(page["rows"], 1):
            texts = raw["cells"]
            extra = [text for text in texts[len(layout.columns) :] if text]
            texts = texts[: len(layout.columns)]
            row = {
                "part": layout.part,
                "schedule": layout.schedule,
                "pdf_page": number_,
                "printed_page": page["printed_page"],
                "printed_total": page["printed_total"],
                "page_row": position,
                "number": texts[0],
                "section": run["section"],
                "cells": dict(zip(layout.columns, texts)),
                "fields": dict(zip(layout.fields, texts[1:])),
                "bbox": raw["bbox"],
                "crossing": raw["crossing"],
            }
            filled = [text for text in texts[1:] if text]
            # A pointer can share its row with another value or appear without a printed number.
            attachments = [entry for entry in filled if ATTACHMENT_PREFIX.match(entry)]
            for entry in attachments:
                reference = SCHEDULE_REFERENCE.fullmatch(entry)
                if reference:
                    schedule_references.append((layout.part, " ".join(reference[1].split())))
                else:
                    problems.append(f"PDF page {number_}: unrecognized attachment reference {entry!r}")
            if (
                key in SECTIONED
                and not texts[0]
                and len(filled) == 1
                and texts[1]
                and not extra
                and not raw["crossing"]
                and not attachments
            ):
                # An unnumbered row holding only its first text cell is a printed account or section label.
                text = filled[0]
                note = text.startswith("*")
                labels.append(
                    {
                        "part": layout.part,
                        "schedule": layout.schedule,
                        "pdf_page": number_,
                        "kind": "note" if note else "section",
                        "text": text,
                    }
                )
                if not note and label_key(text) != label_key(run["section"] or ""):
                    run.update(section=text, fresh=True)
                continue
            blank = bool(texts[0]) and not filled and not extra
            # Only the first text cell can state that a part reports nothing.
            placeholder = bool(
                texts[0]
                and len(filled) == 1
                and texts[1]
                and not extra
                and (attachments or EMPTY_ENTRY.fullmatch(filled[0]))
            )
            reasons = (
                ["no printed row number"] if not texts[0] else [] if placeholder or blank else check_row(layout, row)
            )
            if extra:
                reasons.append("text outside the form's columns")
            match = NUMBER.fullmatch(texts[0])
            if (placeholder or blank) and not match:
                # A row that reports nothing still needs a readable printed number.
                reasons.append("unrecognized row number")
            if match and match[1]:
                whole = int(match[1])
                expected = None if run["whole"] is None else run["whole"] + 1
                if whole != expected and not (whole == 1 and run["fresh"]):
                    problems.append(
                        f"PDF page {number_}: row {texts[0]} follows row {run['whole']} "
                        f"in Part {layout.part} ({run['section'] or 'no section'})"
                    )
                run.update(whole=whole, sub=None, fresh=False)
            elif match:
                whole, sub = int(match[2]), (int(match[3]), match[4])
                follows = (
                    {(1, "")}
                    if run["sub"] is None
                    else {(run["sub"][0] + 1, ""), (run["sub"][0], chr(ord(run["sub"][1] or "`") + 1))}
                )
                if whole != run["whole"] or sub not in follows:
                    problems.append(
                        f"PDF page {number_}: row {texts[0]} follows row {run['whole']}"
                        f"{'' if run['sub'] is None else '.' + str(run['sub'][0]) + run['sub'][1]} "
                        f"in Part {layout.part}"
                    )
                run.update(sub=sub, fresh=False)
            row["status"] = (
                "unresolved" if reasons else "placeholder" if placeholder else "blank" if blank else "parsed"
            )
            if reasons:
                row["reasons"] = reasons
            rows.append(row)
    for part in range(1, 10):
        if (part, None) not in part_pages:
            problems.append(f"Part {part} is missing")
    read_schedules = {(part, schedule.casefold()) for part, schedule in part_pages if schedule}
    for part, schedule in schedule_references:
        if (part, schedule.casefold()) not in read_schedules:
            problems.append(f"Part {part} points to {schedule}, which was not read")
    for schedule, group in previous.items():
        if group["printed"] != group["total"]:
            problems.append(f"{schedule or 'The form'} ends on printed page {group['printed']} of {group['total']}")

    parts = []
    for layout in LAYOUTS:
        key = (layout.part, layout.schedule)
        mine = [row for row in rows if (row["part"], row["schedule"]) == key]
        if key not in part_pages:
            continue
        count = Counter(row["status"] for row in mine)
        parts.append(
            {
                "part": layout.part,
                "schedule": layout.schedule,
                "title": layout.name,
                "first_pdf_page": part_pages[key][0],
                "last_pdf_page": part_pages[key][-1],
                "pages": len(part_pages[key]),
                "rows": count["parsed"] + count["unresolved"],
                "parsed": count["parsed"],
                "unresolved": count["unresolved"],
                "blank_numbered_rows": count["blank"],
                "placeholders": [
                    " | ".join(text for text in row["cells"].values() if text)
                    for row in mine
                    if row["status"] == "placeholder"
                ],
                "section_labels": sorted(
                    {
                        label["text"]
                        for label in labels
                        if label["kind"] == "section" and (label["part"], label["schedule"]) == key
                    }
                ),
            }
        )
    untabulated = []
    for page, label in other:
        if untabulated and untabulated[-1]["label"] == label and untabulated[-1]["last_pdf_page"] == page - 1:
            untabulated[-1]["last_pdf_page"] = page
        else:
            untabulated.append({"first_pdf_page": page, "last_pdf_page": page, "label": label})
    filled = [row for row in rows if row["status"] in {"parsed", "unresolved"}]
    reasons = Counter(reason for row in filled for reason in row.get("reasons", ()))
    return {
        "form": FORM,
        "filer": filer,
        "sha256": hashlib.sha256(pdf).hexdigest(),
        "pdf_pages": page_count,
        "parts": parts,
        "rows_total": len(filled),
        # Numbered rows that report nothing are counted beside the filled rows, never among them.
        "rows_blank": sum(row["status"] == "blank" for row in rows),
        "rows_placeholder": sum(row["status"] == "placeholder" for row in rows),
        "rows_parsed": sum(row["status"] == "parsed" for row in filled),
        "rows_unresolved": sum(row["status"] == "unresolved" for row in filled),
        "unresolved_reasons": dict(sorted(reasons.items())),
        "untabulated_pages": untabulated,
        "problems": problems,
        "labels": labels,
        "rows": filled,
    }


def row_locator(row, digest):
    return {
        "type": "pdf_table_row",
        "form": FORM,
        "part": row["part"],
        "schedule": row["schedule"],
        "row": row["number"],
        "section": row["section"],
        "pdf_page": row["pdf_page"],
        "printed_page": row["printed_page"],
        "printed_page_total": row["printed_total"],
        "page_row": row["page_row"],
        "bbox": row["bbox"],
        "sha256": digest,
    }


def row_item(parsed, row, sources, topic=TOPIC, same_row=None):
    """Build the catalog item, its locator and a content-independent identity for one parsed row.

    `same_row` gives this row as read from each byte-different copy, keyed by digest.
    """
    layout = LAYOUT[(row["part"], row["schedule"])]
    where = f"Part {row['part']}" + (f" {row['schedule']}" if row["schedule"] else "")
    fields = row["fields"]
    subject = next(text for text in fields.values() if text)
    locator = row_locator(row, parsed["sha256"])
    data = {
        "form": FORM,
        "filer": parsed["filer"],
        "part": row["part"],
        "part_title": layout.name,
        "schedule": row["schedule"],
        "section": row["section"],
        "row": row["number"],
        "cells": row["cells"],
        **{name: text for name, text in fields.items() if name not in {"date"}},
    }
    measurements, dates = [], []
    for name, amount in row.get("amounts", {}).items():
        data[name] = amount
        if amount["form"] == "exact":
            # Printed categories and ranges stay expressions; only an exact printed amount is a value.
            measurements.append(
                {
                    "metric": layout.columns[layout.fields.index(name) + 1],
                    "unit": amount["currency"],
                    "value": amount["amount"],
                    "original_expression": amount["expression"],
                }
            )
    if layout.part == 7:
        data.update(transaction_type=fields["type"].casefold(), printed_date=fields["date"])
        dates.append({"iso": row["date"], "printed": fields["date"], "role": "transaction", "precision": "day"})
    elif "date" in fields:
        data["printed_date"] = fields["date"]
    original = " | ".join(text for text in row["cells"].values())
    value = {
        "kind": layout.kind,
        "title": f"{parsed['filer']} · {FORM} {where} · row {row['number']} · {subject}"[:300],
        "detail": f"{FORM} filed by {parsed['filer']}, {where} ({layout.name})"
        + (f", {row['section']}" if row["section"] else "")
        + f", row {row['number']}: "
        + "; ".join(f"{column}: {text}" for column, text in list(row["cells"].items())[1:] if text),
        "original_text": original,
        "entities": [parsed["filer"]],
        "tags": [FORM, "financial disclosure", layout.name],
        "data": data,
        "dates": dates,
        "measurements": measurements,
    }
    primary, *others = sources
    # A copy with different bytes is cited where it prints the row: its own page numbers and bounds.
    extra = [
        {
            "source_id": sid,
            "capture_id": cid,
            "url": url,
            "locator": locator if digest == parsed["sha256"] else row_locator(same_row[digest], digest),
        }
        for url, sid, cid, digest in others
    ]
    identity = ident(
        "item",
        topic,
        "oge278e",
        parsed["sha256"],
        row["part"],
        row["schedule"],
        row["pdf_page"],
        row["page_row"],
        row["number"],
    )
    return identity, value, locator, primary, extra


def saved_copies(root, urls=URLS):
    catalog = root / "storage/catalog.sqlite"
    copies = []
    with closing(sqlite3.connect(catalog.as_uri() + "?mode=ro", uri=True)) as db:
        for url in urls:
            saved = saved_pdf(db, root, url)
            if saved:
                copies.append((url, *saved))
    if not copies:
        raise ValueError("No saved capture of the disclosure PDF was found")
    return copies


def earlier_items(root, sources, topic):
    """Count the model-itemized entries and the rows already saved from all editions at these source URLs."""
    marks = ",".join("?" * len(sources))
    with closing(sqlite3.connect((root / "storage/catalog.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
        counts = dict(
            db.execute(
                f"""SELECT json_extract(payload, '$.collection_metadata.extraction_context.type'),
            count(*) FROM items WHERE topic=? AND source IN ({marks}) GROUP BY 1""",
                (topic, *sources),
            )
        )
    return {"model_itemized": counts.get("extracted_chunk", 0), "table_rows": counts.get("pdf_table_row", 0)}


def comparable(parsed):
    """What a copy says, wherever it prints it: the filled rows in order, and per part the blank
    row count, placeholder text and labels that yield no item.

    PDF page numbers and positions on the page belong to one copy (a mirror can add a cover page
    or break pages elsewhere), so they are cited per copy by `row_locator` and not compared here.
    """
    rows = [
        {key: row[key] for key in ("part", "schedule", "number", "section", "cells", "status")}
        for row in parsed["rows"]
    ]
    parts = [{key: value for key, value in part.items() if key not in PAGE_LOCATIONS} for part in parsed["parts"]]
    labels = [{key: value for key, value in label.items() if key not in PAGE_LOCATIONS} for label in parsed["labels"]]
    return rows, parts, labels


def run(root, collect=False, *, urls=URLS, filer=FILER, topic=TOPIC):
    root = Path(root).resolve()
    with writer_lock(root) if collect else nullcontext():
        copies = saved_copies(root, urls)
        digests = {}
        for url, sid, cid, data in copies:
            digests.setdefault(hashlib.sha256(data).hexdigest(), data)
        first, *rest = readings = [parse_filing(data, filer) for data in digests.values()]
        # Different bytes are parsed independently and must yield the same rows.
        for other in rest:
            if comparable(other) != comparable(first):
                raise ValueError("The saved copies of the disclosure disagree")
            if other["problems"]:
                raise ValueError(f"A saved copy failed its checks: {other['problems'][:3]}")
        hosts = sorted({url.split("/")[2] for url, *_ in copies})
        first["sources"] = [
            {"url": url, "source_id": sid, "capture_id": cid, "sha256": hashlib.sha256(data).hexdigest()}
            for url, sid, cid, data in copies
        ]
        first["comparison"] = {
            "saved_captures": len(copies),
            "hosts": hosts,
            "distinct_pdfs": len(digests),
            "independent_comparison": len(digests) > 1,
            "note": (
                "Distinct saved PDFs were parsed separately and agree row for row."
                if len(digests) > 1
                else "Every saved capture has the same bytes, so the copies confirm the file and cannot "
                "cross-check the reading of any row."
            ),
        }
        source_ids = [sid for _, sid, _, _ in copies]
        first["saved_items_before_this_run"] = earlier_items(root, source_ids, topic)
        if collect:
            if first["problems"]:
                raise ValueError(f"The filing failed its checks; nothing was saved: {first['problems'][:5]}")
            sources = [(url, sid, cid, hashlib.sha256(data).hexdigest()) for url, sid, cid, data in copies]
            store = Store(root)
            saved = set()
            with closing(store.db), store.db:
                for _, sid, _, _ in copies:
                    # Rows saved under a topic need the source listed for that topic.
                    if not store.db.execute(
                        "SELECT 1 FROM topic_sources WHERE topic=? AND source=?", (topic, sid)
                    ).fetchone():
                        store.db.execute("INSERT INTO topic_sources VALUES (?,?,?,?)", (topic, sid, "oge-278e", None))
                for index, row in enumerate(first["rows"]):
                    if row["status"] != "parsed":
                        continue
                    same_row = {reading["sha256"]: reading["rows"][index] for reading in readings}
                    identity, value, locator, (_, sid, cid, _), extra = row_item(first, row, sources, topic, same_row)
                    store.item(topic, sid, cid, value, locator, existing_id=identity, additional_references=extra)
                    saved.add(identity)
                # Rows saved by an earlier reading that this one no longer yields are kept and reported.
                marks = ",".join("?" * len(source_ids))
                retained = []
                previous_editions = Counter()
                for iid, digest in store.db.execute(
                    f"""SELECT id, json_extract(payload, '$.collection_metadata.extraction_context.sha256')
                        FROM items WHERE topic=? AND source IN ({marks}) AND json_extract(payload,
                        '$.collection_metadata.extraction_context.type')='pdf_table_row'""",
                    (topic, *source_ids),
                ):
                    if iid not in saved:
                        retained.append(iid)
                        if digest != first["sha256"]:
                            previous_editions[digest] += 1
                first["row_items_not_in_this_reading"] = sorted(retained)
                first["retained_rows_by_previous_pdf"] = dict(sorted(previous_editions.items()))
            first["collected_items"] = len(saved)
        return first


def selected(result, part=None, page=None, unresolved=False):
    return [
        row
        for row in result["rows"]
        if (part is None or row["part"] == part)
        and (page is None or row["pdf_page"] == page)
        and (not unresolved or row["status"] == "unresolved")
    ]


def report(result):
    lines = [
        f"# {result['form']} · {result['filer']}",
        "",
        f"{result['pdf_pages']} PDF pages · SHA-256 `{result['sha256']}`",
        "",
        f"{result['rows_total']} rows · {result['rows_parsed']} parsed · {result['rows_unresolved']} unresolved",
        "",
        "| Part | Title | PDF pages | Rows | Parsed | Unresolved | Blank numbered rows |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: |",
    ]
    for part in result["parts"]:
        name = f"{part['part']}" + (f" · {part['schedule']}" if part["schedule"] else "")
        lines.append(
            f"| {name} | {part['title']} | {part['first_pdf_page']}–{part['last_pdf_page']} | {part['rows']} "
            f"| {part['parsed']} | {part['unresolved']} | {part['blank_numbered_rows']} |"
        )
    if result["unresolved_reasons"]:
        lines += ["", "## Unresolved rows", ""]
        lines += [f"- {reason}: {count}" for reason, count in result["unresolved_reasons"].items()]
        lines += [
            f"- PDF page {row['pdf_page']}, Part {row['part']}, row {row['number'] or '(none)'}: "
            f"{'; '.join(row['reasons'])} · `{' | '.join(row['cells'].values())}`"
            for row in selected(result, unresolved=True)
        ]
    lines += ["", "## Checks", ""]
    lines += [f"- {problem}" for problem in result["problems"]] or ["- Headers, page sequence and row numbering agree."]
    lines += ["", "## Pages without a form table", ""]
    lines += [
        f"- PDF pages {entry['first_pdf_page']}–{entry['last_pdf_page']}: {entry['label']}"
        for entry in result["untabulated_pages"]
    ]
    if "comparison" in result:
        lines += ["", "## Source copies", "", result["comparison"]["note"], ""]
        lines += [
            f"- [{source['url'].split('/')[2]}]({source['url']}) · capture `{source['capture_id']}`"
            for source in result["sources"]
        ]
    if result.get("retained_rows_by_previous_pdf"):
        lines += ["", "## Retained rows from previous PDF editions", ""]
        lines += [f"- `{digest}` · {count} rows" for digest, count in result["retained_rows_by_previous_pdf"].items()]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--collect", action="store_true", help="Save one item per parsed row in one transaction")
    parser.add_argument("--format", choices=("json", "markdown"), default="json")
    parser.add_argument(
        "--rows", action="store_true", help="Include every row in the JSON instead of unresolved rows only"
    )
    parser.add_argument("--part", type=int, help="With --rows, keep one form part")
    parser.add_argument("--page", type=int, help="With --rows, keep one PDF page")
    args = parser.parse_args()
    result = run(args.root, collect=args.collect)
    if args.format == "markdown":
        print(report(result))
        return
    rows = selected(result, args.part, args.page, unresolved=not args.rows)
    labels = result["labels"] if args.rows else [label for label in result["labels"] if label["kind"] != "section"]
    print(dumps({**result, "rows": rows, "labels": labels}))


if __name__ == "__main__":
    main()
