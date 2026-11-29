"""Find and read account schedules in a Budget Appendix PDF without per-account configuration.

The scanner walks each page as two printed panels in reading order. A schedule
starts at a line holding ``Identification code <account>`` and the fiscal column
labels, with the schedule title directly above it. Rows follow until the table
typeface ends, across panels and page breaks. Anything the scanner cannot read
exactly marks that schedule unresolved with a reason; nothing is guessed.
"""

from dataclasses import dataclass, field
from decimal import Decimal
import re

import pymupdf


PAGE_MIDDLE = 303  # Text starting left of this belongs to the left panel.
PANEL_SHIFT = 276  # Horizontal distance between the two panels.
PANEL_LEFT, PANEL_RIGHT = 34, 302
FURNITURE_BOTTOM = 50  # Running heads and printed page numbers sit above this.
FOOTER_TOP = 765  # Chapter-opening pages print their number below this.
CONTINUED = "—Continued"
ACCOUNT_CODE = re.compile(r"\d{3}–\d{4,6}–\d–\d–\d{3}")
ROW_CODE = re.compile(r"\d{4}|\d{6}|\d\d\.\d")
COLUMN = re.compile(r"(\d{4}) (actual|est\.|enacted)")
WHOLE = re.compile(r"-?\d+(?:,\d{3})*")
DECIMAL = re.compile(r"-?\d*\.\d+")
PERCENT = re.compile(r"\(in percent\)", re.I)
DOTS = re.compile(r"\.{2,}")
LEADER = re.compile(r"\s*\.{2,}\s*$")
MILLIONS = " (in millions of dollars)"
EMPLOYMENT = "Employment Summary"
FUNDS = re.compile(
    r"(Federal|Trust|Public Enterprise|Intragovernmental|Credit|Special|Revolving|Management) "
    r"(Funds?|Accounts?)|General Fund Receipt Accounts?"
)


@dataclass
class Token:
    x0: float
    x1: float
    text: str


@dataclass
class Line:
    page: int  # zero-based PDF page index
    printed: int | None
    panel: int  # 0 left, 1 right
    y: float
    top: float
    bottom: float
    tokens: list
    font: str
    size: float
    bold: bool
    wide: bool

    @property
    def text(self):
        return " ".join(t.text for t in self.tokens)

    @property
    def family(self):
        return self.font.split("-")[0]


@dataclass
class Schedule:
    account_code: str
    schedule: str
    columns: list
    bureau: str | None
    fund: str | None
    account: str | None
    segments: list = field(default_factory=list)
    rows: list = field(default_factory=list)
    problems: list = field(default_factory=list)
    stack: list = field(default_factory=list)  # open section headings as (indent, text)

    @property
    def key(self):
        return self.account_code, self.schedule


@dataclass
class Scan:
    schedules: list
    printed_pages: set
    page_numbers: list  # printed number of each PDF page, None where none is printed
    openings: set  # indexes of pages numbered at the foot, as chapter openings are


def _page_lines(page, index):
    """Return (printed page, numbered at the foot, running heads, body lines) for one page."""
    raw = []
    for block in page.get_text("dict")["blocks"]:
        for line in block.get("lines", []):
            spans = [s for s in line["spans"] if s["text"].strip()]
            if not spans:
                continue
            x, y = spans[0]["origin"]
            # Brackets around deleted language are set in another face; skip them for the line's style.
            styled = [s for s in spans if s["text"].strip() not in ("[", "]")] or spans
            raw.append(
                (
                    x,
                    y,
                    line["bbox"],
                    "".join(s["text"] for s in line["spans"]).strip(),
                    styled[0]["font"],
                    max(s["size"] for s in styled),
                    bool(styled[0]["flags"] & 16),
                )
            )
    printed, footed, heads, panels = None, False, [], ([], [])
    for x, y, box, text, font, size, bold in raw:
        if y < FURNITURE_BOTTOM or y > FOOTER_TOP:
            if text.isdigit() and (x < 60 or x > 500):
                printed, footed = int(text), y > FOOTER_TOP
            else:
                heads.append(text)
            continue
        panels[x >= PAGE_MIDDLE].append((y, x, box, text, font, size, bold))
    lines = []
    for panel, parts in enumerate(panels):
        shift = PANEL_SHIFT * panel
        current = None
        for y, x, box, text, font, size, bold in sorted(parts, key=lambda p: (p[0], p[1])):
            token = Token(round(x - shift, 1), round(box[2] - shift, 1), text)
            wide = panel == 0 and box[2] > PAGE_MIDDLE + 9
            if current is not None and y - current.y <= 0.75:
                current.tokens.append(token)
                current.top, current.bottom = min(current.top, box[1]), max(current.bottom, box[3])
                current.wide = current.wide or wide
                continue
            current = Line(index, None, panel, y, box[1], box[3], [token], font, size, bold, wide)
            lines.append(current)
    for line in lines:
        line.tokens.sort(key=lambda t: t.x0)
    return printed, footed, heads, lines


def read_lines(document):
    """Body lines in reading order, the running heads of each page, and (number, at the foot) per page."""
    lines, heads, numbers = [], {}, []
    for index, page in enumerate(document):
        printed, footed, page_heads, page_lines = _page_lines(page, index)
        numbers.append((printed, footed))
        heads[index] = [h.removesuffix(CONTINUED) for h in page_heads]
        for line in page_lines:
            line.printed = printed
        lines.extend(page_lines)
    return lines, heads, numbers


def _header(line):
    """Account code and fiscal columns when the line is a schedule header."""
    first = line.tokens[0]
    if not first.text.startswith("Identification code "):
        return None
    return first.text.removeprefix("Identification code ").strip(), line.tokens[1:]


def _title(lines, at):
    """Indices of the title line(s) directly above a header line."""
    header = lines[at]
    found = []
    i = at - 1
    while i >= 0:
        line = lines[i]
        above = lines[found[-1]] if found else header
        gap = above.y - line.y
        same_place = (line.page, line.panel) == (header.page, header.panel)
        if not same_place or len(line.tokens) != 1 or gap <= 0 or gap > (11 if found else 20):
            break
        if found and (line.font, line.size) != (lines[found[0]].font, lines[found[0]].size):
            break
        if not found and line.size <= header.size:
            break
        found.append(i)
        i -= 1
    return found[::-1]


def _caps(text):
    letters = [c for c in text if c.isalpha()]
    return len(letters) >= 3 and all(c.isupper() for c in letters)


class _Context:
    """Bureau, fund and account headings that precede a schedule."""

    def __init__(self, heads):
        self.heads = heads
        self.bureau = self.fund = self.account = None
        self.bureau_page = None
        self.last = None  # (kind, line) of the previous heading line, for wrapped titles

    def see(self, line):
        text = line.text
        kind = None
        if "✦" in text:
            # The ornament closes an account; it can trail the last line of narrative.
            self.account = None
        elif len(line.tokens) != 1 or text.startswith("("):
            pass
        elif line.bold and FUNDS.fullmatch(text.removesuffix(CONTINUED)):
            self.fund, self.account = text.removesuffix(CONTINUED), None
        elif line.bold and _caps(text) and 9.5 <= line.size < 11.5:
            kind = "bureau"
            if self._wraps(kind, line):
                self.bureau += " " + text
            else:
                self.bureau, self.fund, self.account = text, None, None
                self.bureau_page = line.page
        elif line.bold and _caps(text) and line.size >= 11.5:
            self.bureau = self.fund = self.account = None
        elif not line.bold and _caps(text) and 7.5 <= line.size <= 9 and not line.wide:
            kind = "account"
            if self._wraps(kind, line):
                self.account += " " + text
            elif self._wraps(kind, line, gap=40):
                # A caption such as the appropriating title sits directly above the account title.
                self.account += " · " + text
            elif self.account is None:
                self.account = text.removesuffix(CONTINUED)
            else:
                kind = None
        self.last = (kind, line) if kind else None

    def _wraps(self, kind, line, gap=12):
        if not self.last or self.last[0] != kind:
            return False
        previous = self.last[1]
        return (previous.page, previous.panel) == (line.page, line.panel) and 0 < line.y - previous.y <= gap

    def bureau_name(self):
        """The bureau as the nearby running head spells it, else as printed in capitals."""
        if self.bureau is None:
            return None
        for page in (self.bureau_page, self.bureau_page + 1, self.bureau_page + 2):
            for head in self.heads.get(page, []):
                if head.upper() == self.bureau:
                    return head
        return self.bureau


class _Table:
    """One open schedule body: geometry from its header, rows as they arrive."""

    def __init__(self, schedule, header, column_tokens, title_top):
        self.schedule = schedule
        self.family, self.size = header.family, header.size
        self.code_x = header.tokens[0].x0
        self.edges = [t.x1 for t in column_tokens]
        # Labels and their dot leaders end left of the first fiscal column heading.
        self.label_end = column_tokens[0].x0 - 3 if column_tokens else None
        self.heading = None  # a section heading still wrapping onto the next line
        self.pending = None
        self.segment = None
        self.open_segment(header, title_top, own_header=True)

    def open_segment(self, line, top, own_header):
        left = PANEL_LEFT + PANEL_SHIFT * line.panel
        self.segment = {
            "printed_page": line.printed,
            "page_index": line.page,
            "panel": line.panel,
            "bbox": [left, round(top, 1), left + PANEL_RIGHT - PANEL_LEFT, round(line.bottom, 1)],
            "own_header": own_header,
            "rows": 0,
        }
        self.schedule.segments.append(self.segment)
        if line.printed is None:
            self.fail("no printed page number")

    def fail(self, reason):
        if reason not in self.schedule.problems:
            self.schedule.problems.append(reason)

    def accepts(self, line):
        return line.family == self.family and line.size <= self.size + 1 and not line.wide

    def coded(self, line):
        first = line.tokens[0]
        return abs(first.x0 - self.code_x) <= 1 and bool(ROW_CODE.fullmatch(first.text))

    def add(self, line):
        if (line.page, line.panel) != (self.segment["page_index"], self.segment["panel"]):
            self.open_segment(line, line.top, own_header=False)
        self.segment["bbox"][3] = round(max(self.segment["bbox"][3], line.bottom), 1)
        tokens = list(line.tokens)
        code = tokens.pop(0).text if self.coded(line) else None
        if self.label_end is None:
            return
        labels = [t for t in tokens if t.x1 <= self.label_end]
        values = [t for t in tokens if t.x1 > self.label_end]
        if labels and labels[0].x0 <= self.code_x + 5:
            return self.fail(f"unreadable row layout: {line.text[:60]}")
        # A justified first line of a wrapped label arrives as separate words.
        label = " ".join(t.text for t in labels) if labels else None
        if self.heading:
            if code is not None or values or label is None:
                return self.fail(f"label without values or code: {self.heading[1][:60]}")
            if labels[0].x0 <= self.heading[0]:
                # A wrapped heading continues at a deeper indent. A line without a colon followed by a
                # heading at its own indent is a separate caption, which this reader does not place.
                return self.fail(f"section heading without a colon: {self.heading[1][:60]}")
            self.heading = (self.heading[0], self.heading[1] + " " + label)
            if label.endswith(":"):
                self._section(*self.heading)
                self.heading = None
        elif code is not None:
            if self.pending:
                return self.fail(f"row without values: {self.pending['code']}")
            if label is None:
                return self.fail(f"unreadable row layout: {line.text[:60]}")
            self.pending = {"code": code, "x": labels[0].x0, "parts": [label], "values": values or None}
            if values:
                self._row()
        elif self.pending:
            # A wrapped label continues; its values sit on the last line or centered beside it.
            if values and self.pending["values"] is not None:
                return self.fail(f"two value lines in row {self.pending['code']}")
            if label is not None:
                self.pending["parts"].append(label)
            self.pending["values"] = values or self.pending["values"]
            if self.pending["values"] and label is not None and (values or LEADER.search(label)):
                self._row()
        elif values or label is None:
            self.fail(f"values without a row code: {line.text[:60]}")
        elif label.endswith(":"):
            self._section(labels[0].x0, label)
        else:
            self.heading = (labels[0].x0, label)

    def _row(self):
        code, x, parts, values = (self.pending[k] for k in ("code", "x", "parts", "values"))
        self.pending = None
        if not len(values) == len(self.edges) == len(self.schedule.columns):
            # A continuation header can print a different number of columns than the opening one.
            return self.fail("incomplete row")
        cells = []
        for token, edge, column in zip(values, self.edges, self.schedule.columns, strict=True):
            if abs(token.x1 - edge) > 8:
                return self.fail("cell outside its fiscal column")
            if DOTS.fullmatch(token.text):
                value = None
            elif WHOLE.fullmatch(token.text):
                value = int(token.text.replace(",", ""))
            elif DECIMAL.fullmatch(token.text):
                value = format(Decimal(token.text), "f")
            else:
                return self.fail(f"unsupported cell expression: {token.text[:20]}")
            cells.append({"column": column, "expression": token.text, "value": value})
        source_label = " ".join(parts)
        stack = self.schedule.stack
        if stack:
            # Outdenting closes a nested section; the top section also covers its own totals.
            stack[:] = [stack[0], *(h for h in stack[1:] if h[0] < x)]
        path = [h for indent, h in stack if indent < x or indent == stack[0][0]]
        self.schedule.rows.append(
            {
                "code": code,
                "label": LEADER.sub("", source_label),
                "source_label": source_label,
                "headings": path,
                "cells": cells,
                "segment": len(self.schedule.segments) - 1,
            }
        )
        self.segment["rows"] += 1

    def _section(self, x, text):
        self.schedule.stack = [h for h in self.schedule.stack if h[0] < x] + [(x, text)]

    def close(self):
        if self.pending:
            self.fail(f"row without values: {self.pending['code']}")
            self.pending = None
        if self.heading:
            self.fail(f"label without values or code: {self.heading[1][:60]}")
            self.heading = None


def unit_for(schedule, row):
    """The printed unit of a row, or None when the source does not state one."""
    decimal = any(isinstance(c["value"], str) for c in row["cells"])
    if any(PERCENT.search(h) for h in row["headings"]):
        return "percent"
    if decimal:
        return None
    if schedule.schedule.endswith(MILLIONS):
        return "millions of dollars"
    if schedule.schedule == EMPLOYMENT and "full-time equivalent" in row["label"]:
        return "FTEs"
    if schedule.schedule == EMPLOYMENT and "average strength" in row["label"]:
        return "average strength"
    return None


def scan(pdf):
    """Read every identification-coded schedule in a PDF.

    Schedules come in reading order. A schedule with ``problems`` is unresolved
    and must not be saved.
    """
    with pymupdf.open(stream=pdf, filetype="pdf") as document:
        lines, heads, numbers = read_lines(document)
    headers = {i: _header(line) for i, line in enumerate(lines)}
    headers = {i: h for i, h in headers.items() if h}
    titles = {i: _title(lines, i) for i in headers}
    title_lines = {j for found in titles.values() for j in found}
    context = _Context(heads)
    schedules, by_key, table, ended = [], {}, None, None
    for i, line in enumerate(lines):
        if i in title_lines:
            if table:
                table.close()
            table = ended = None
            continue
        if i in headers:
            ended = None
            if table:
                table.close()
            code, column_tokens = headers[i]
            title = " ".join(lines[j].text for j in titles[i])
            top = lines[titles[i][0]].top if titles[i] else line.top
            columns = [t.text for t in column_tokens]
            continued = title.endswith(CONTINUED)
            name = title.removesuffix(CONTINUED)
            if continued:
                opening = next(
                    (
                        s
                        for s in reversed(schedules)
                        if s.account_code == code and s.schedule.removesuffix(MILLIONS) == name
                    ),
                    None,
                )
                if opening is None:
                    schedule = Schedule(code, title, columns, None, None, None)
                    schedules.append(schedule)
                    table = _Table(schedule, line, column_tokens, top)
                    table.fail("continuation without an opening schedule")
                    continue
                # The repeated header restates the account and columns; open sections carry over.
                schedule = opening
                table = _Table(schedule, line, column_tokens, top)
                if columns != schedule.columns:
                    table.fail("fiscal columns change at continuation")
            else:
                schedule = Schedule(code, title, columns, context.bureau_name(), context.fund, context.account)
                schedules.append(schedule)
                table = _Table(schedule, line, column_tokens, top)
                if schedule.key in by_key:
                    table.fail("duplicate schedule for this account")
                    by_key[schedule.key].problems.append("duplicate schedule for this account")
                by_key[schedule.key] = schedule
                if not title:
                    table.fail("no schedule title above the header")
            if not ACCOUNT_CODE.fullmatch(code):
                table.fail(f"unrecognized identification code: {code[:30]}")
            if not columns or len(set(columns)) != len(columns) or not all(COLUMN.fullmatch(c) for c in columns):
                table.fail("unrecognized fiscal columns: " + " | ".join(columns)[:60])
            if schedule.account is None:
                table.fail("no account title before the schedule")
            continue
        if table and table.accepts(line):
            table.add(line)
            continue
        if table:
            table.close()
            table, ended = None, table
        if ended and ended.coded(line) and (ended.accepts(line) or len(line.tokens) > 1):
            # Other text interrupted the table, or a row is set in another face; the rows from here
            # cannot be attributed safely.
            ended.fail("coded row after the schedule ended")
        context.see(line)
    if table:
        table.close()
    for schedule in schedules:
        _finish(schedule)
    return Scan(
        schedules,
        {line.printed for line in lines if line.printed is not None},
        [n for n, _ in numbers],
        {i for i, (_, footed) in enumerate(numbers) if footed},
    )


def _finish(schedule):
    if not schedule.rows and not schedule.problems:
        schedule.problems.append("no rows")
    seen = {}
    for row in schedule.rows:
        seen[row["code"]] = row["occurrence"] = seen.get(row["code"], 0) + 1
        row["unit"] = unit_for(schedule, row)
        if row["unit"] is None and "no stated unit" not in schedule.problems:
            schedule.problems.append("no stated unit")


def comparable(schedule):
    """Everything two official copies must agree on; PDF page indexes are excluded."""
    segments = [{k: v for k, v in s.items() if k != "page_index"} for s in schedule.segments]
    return {
        "account_code": schedule.account_code,
        "schedule": schedule.schedule,
        "columns": schedule.columns,
        "bureau": schedule.bureau,
        "fund": schedule.fund,
        "account": schedule.account,
        "segments": segments,
        "rows": schedule.rows,
    }
