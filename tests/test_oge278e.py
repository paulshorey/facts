from contextlib import closing
import json
import sqlite3

import pymupdf
import pytest

from facts import oge278e
from facts.core import Store
from facts.organize_fields import adapt_item


OFFICIAL, MIRROR = "https://ethics.example.gov/filing.pdf", "https://news.example.com/filing.pdf"
ASSET = ["***CARNIVAL CORP", "N/A", "$1,001 - $15,000", "Dividend", "None (or less than $201)"]
DEFAULT = {
    (1, None): [
        ["1.", "CIC Digital LLC", "Palm Beach, FL", "Limited Liability Company", "Manager", "03/2022", "Present"],
        ["2."],
    ],
    (2, None): [["1.", "See attached Schedule 1"]],
    (3, None): [["1.", "Screen Actors Guild", "Burbank, CA", "Pension plan", "1992"]],
    (4, None): [["1.", "N/A"]],
    (5, None): [["1.", "Melania LLC", "N/A", "None (or less than $1,001)", "", "None (or less than $201)"]],
    (6, None): [
        ["", "INVESTMENT ACCOUNT #1"],
        ["1", *ASSET],
        ["2", ["NETFLIX INC", "DUE 11/15/2029"], "Yes", "Over $50,000,000", "INTEREST", "Over $5,000,000"],
        ["", "INVESTMENT ACCOUNT #2"],
        ["1", *ASSET],
    ],
    (7, None): [
        ["", "INVESTMENT ACCOUNT #1"],
        ["1", "ISHARES SILVER SHARES", "purchase", "9/18/2025", "$250,001 - $500,000"],
        ["2", "APPLE INC", "Sale", "12/1/2025", "$1,001 - $15,000"],
    ],
    (8, None): [["1.", "Axos Bank", "Trump Tower (mortgage)", "Over $50,000,000", "2022", "4.25%", "Matures in 2032"]],
    (9, None): [["1.", "Rolex", "New York, New York", "Ten (10) US Open Tickets", "$25,000.00"]],
    (2, "Schedule 1"): [
        [
            "1",
            "40 Wall Street LLC",
            "Location: New York, NY",
            "N/A",
            "$1,000,001 to $5,000,000",
            "Rent",
            "$ 38,537,526",
            "DJT Holdings LLC: 100%",
        ],
        ["1.1", "U.S Bank Account", "", "N/A", "15,001 to 25,000 Euro", "Interest", "6,738,799 GBP", ""],
        ["1.1a", "Wallet", "", "N/A", "", "", "", ""],
    ],
}


def filing(
    changes=None,
    *,
    second_part_seven_page=True,
    page_numbers=None,
    title="original",
    unruled_last_row=None,
    beside=None,
    untitled=None,
    schedule_part=2,
    with_schedule=True,
    page_filer=None,
    numbered_from_one=False,
    captions=None,
    leading_pages=0,
    schedule_page="Page 1 of 1",
):
    """A cover page, one ruled page per form part, a second transactions page and an attached schedule."""
    tables = {**DEFAULT, **(changes or {})}
    order = [key for key in DEFAULT if key[1] is None]
    pages = [(key, tables[key]) for key in order]
    if second_part_seven_page:
        index = order.index((7, None)) + 1
        pages.insert(
            index,
            (
                (7, None),
                [["", "INVESTMENT ACCOUNT #1"], ["3", "TESLA INC", "purchase", "1/6/2025", "$15,001 - $50,000"]],
            ),
        )
    total = len(pages) + 1
    with pymupdf.open() as doc:
        doc.set_metadata({"title": title})
        for _ in range(leading_pages):
            # A page a republisher puts in front of the filing: no form part, table or page number.
            doc.new_page(width=792, height=612).insert_text((100, 100), "Republished by a mirror", fontsize=8)
        doc.new_page(width=792, height=612).insert_text((100, 100), f"{oge278e.FILER} cover page", fontsize=8)
        schedule = [((2, "Schedule 1"), tables[(2, "Schedule 1")])] if with_schedule else []
        for position, (key, rows) in enumerate(pages + schedule, 2):
            layout = oge278e.LAYOUT[key]
            page = doc.new_page(width=792, height=612)

            def put(x, y, text, **options):
                page.insert_text((x, y), text, fontsize=5, **options)

            printed = (page_numbers or {}).get(position, position) - numbered_from_one
            put(20, 12, (captions or {}).get(position, "Filer's Name"))
            put(600, 12, "Page Number")
            put(20, 20, (page_filer or {}).get(position, oge278e.FILER))
            if key[1]:
                put(300, 30, f"{key[1]} for Part {schedule_part}")
                put(600, 20, schedule_page)
            else:
                put(600, 20, f"Page {printed} of {total - numbered_from_one}")
            if key != untitled:
                put(20, 44, f"Part {layout.part}: {layout.name}")
            if key == beside:
                put(775, 84, "x")
            width = 720 / (len(layout.columns) - 1)
            xs = [20, 50, *(50 + width * i for i in range(1, len(layout.columns)))]
            ys = [50 + 24 * i for i in range(len(rows) + 2)]
            for y in ys[:-1] if key == unruled_last_row else ys:
                # Sheets sometimes draws one rule as several segments.
                page.draw_line((xs[0], y), (300, y))
                page.draw_line((300, y), (xs[-1], y))
            for x in xs:
                page.draw_line((x, ys[0]), (x, ys[-1]))
            for x, name in zip(xs, layout.columns):
                put(x + 2, ys[0] + 10, name)
            for y, row in zip(ys[1:], rows):
                for x, cell in zip(xs, row):
                    for line, text in enumerate(cell if isinstance(cell, list) else [cell]):
                        if text.startswith("$ "):
                            # The transparent padding Google Sheets writes around accounting-format numbers.
                            put(x + 2, y + 10, "(", fill_opacity=0)
                            put(x + 8, y + 10, text)
                            put(x + 70, y + 10, ")", fill_opacity=0)
                        else:
                            put(x + 2, y + 10 + 7 * line, text)
            if key[1]:
                put(60, ys[-1] + 12, "*A note printed under the table.")
        return doc.tobytes()


def catalog(root, *copies):
    store = Store(root)
    with closing(store.db), store.db:
        for url, pdf in copies:
            store.capture(store.source(oge278e.TOPIC, url), "direct_http", pdf, "", {})
    return root


def run(root, **options):
    return oge278e.run(root, urls=(OFFICIAL, MIRROR), **options)


def items(root):
    with closing(sqlite3.connect(root / "storage/catalog.sqlite")) as db:
        return [json.loads(raw) for (raw,) in db.execute("SELECT payload FROM items ORDER BY id")]


def test_rows_keep_printed_cells_categories_and_locations():
    parsed = oge278e.parse_filing(filing())
    assert parsed["problems"] == []
    assert (parsed["rows_total"], parsed["rows_parsed"], parsed["rows_unresolved"]) == (14, 14, 0)
    assert (parsed["rows_blank"], parsed["rows_placeholder"]) == (1, 2)
    summary = {(part["part"], part["schedule"]): part for part in parsed["parts"]}
    assert summary[(1, None)]["blank_numbered_rows"] == 1
    assert summary[(4, None)]["placeholders"] == ["1. | N/A"]
    assert summary[(2, None)]["placeholders"] == ["1. | See attached Schedule 1"]
    assert (summary[(7, None)]["pages"], summary[(7, None)]["rows"], len(summary[(6, None)]["section_labels"])) == (
        2,
        3,
        2,
    )
    assert parsed["untabulated_pages"] == [{"first_pdf_page": 1, "last_pdf_page": 1, "label": "no table header"}]
    rows = {(row["part"], row["schedule"], row["section"], row["number"]): row for row in parsed["rows"]}
    asset = rows[(6, None, "INVESTMENT ACCOUNT #1", "2")]
    assert asset["cells"]["Description"] == "NETFLIX INC DUE 11/15/2029"
    assert asset["amounts"] == {
        "value": {"expression": "Over $50,000,000", "currency": "USD", "form": "over", "above": 50000000},
        "income_amount": {"expression": "Over $5,000,000", "currency": "USD", "form": "over", "above": 5000000},
    }
    assert rows[(6, None, "INVESTMENT ACCOUNT #2", "1")]["amounts"]["value"] == {
        "expression": "$1,001 - $15,000",
        "currency": "USD",
        "form": "range",
        "low": 1001,
        "high": 15000,
    }
    trade = rows[(7, None, "INVESTMENT ACCOUNT #1", "3")]
    assert (trade["pdf_page"], trade["printed_page"], trade["page_row"], trade["date"]) == (9, 9, 2, "2025-01-06")
    assert trade["fields"] == {
        "description": "TESLA INC",
        "type": "purchase",
        "date": "1/6/2025",
        "amount": "$15,001 - $50,000",
    }
    schedule = rows[(2, "Schedule 1", None, "1")]
    # The transparent parentheses are not part of the printed amount.
    assert schedule["cells"]["Income Amount"] == "$ 38,537,526"
    assert schedule["amounts"]["income_amount"]["amount"] == 38537526
    foreign = rows[(2, "Schedule 1", None, "1.1")]["amounts"]
    assert (foreign["value"]["currency"], foreign["value"]["low"], foreign["value"]["high"]) == ("EUR", 15001, 25000)
    assert (foreign["income_amount"]["currency"], foreign["income_amount"]["amount"]) == ("GBP", 6738799)
    assert [label for label in parsed["labels"] if label["kind"] == "outside_table"] == [
        {
            "part": 2,
            "schedule": "Schedule 1",
            "pdf_page": 12,
            "kind": "outside_table",
            "text": "*A note printed under the table.",
        }
    ]


@pytest.mark.parametrize(
    "expression,expected",
    [
        ("None (or less than $1,001)", {"form": "none_or_less_than", "below": 1001}),
        ("$250,000.00", {"form": "exact", "amount": 250000}),
        ("$ 10,361,458.68", {"form": "exact", "amount": 10361458.68}),
        ("14,151,905. EURO", {"form": "exact", "amount": 14151905, "currency": "EUR"}),
        ("$15,001 - $1,001", None),
        ("38,537,526", None),
        ("about $5", None),
        ("$5 Euro", None),
    ],
)
def test_amounts_state_only_printed_bounds(expression, expected):
    parsed = oge278e.parse_amount(expression)
    assert parsed is None if expected is None else expected.items() <= parsed.items()


def test_unnumbered_cell_outside_the_first_column_is_not_a_label():
    parsed = oge278e.parse_filing(filing({(6, None): [["1", *ASSET], ["", "", "", "$1,001 - $15,000"], ["2", *ASSET]]}))
    assert parsed["unresolved_reasons"] == {"no printed row number": 1}
    assert {row["section"] for row in parsed["rows"] if row["part"] == 6} == {None}


@pytest.mark.parametrize(
    "row,reason",
    [
        (["1", "APPLE INC", "purchase", "13/40/2025", "$1,001 - $15,000"], "unrecognized transaction date"),
        (["1", "APPLE INC", "gift", "9/18/2025", "$1,001 - $15,000"], "unrecognized transaction type"),
        (["1", "APPLE INC", "purchase", "9/18/2025", "roughly $9,000"], "unrecognized amount expression"),
        (["1", "", "purchase", "9/18/2025", "$1,001 - $15,000"], "missing description"),
        (
            ["1", "A DESCRIPTION LONG ENOUGH TO RUN ACROSS THE RULE " * 3, "", "9/18/2025", "$1,001 - $15,000"],
            "text crosses a column rule",
        ),
    ],
)
def test_unreadable_rows_are_reported_and_never_saved(tmp_path, row, reason):
    pdf = filing(
        {(7, None): [["", "INVESTMENT ACCOUNT #1"], row, ["2", "APPLE INC", "Sale", "12/1/2025", "$1,001 - $15,000"]]}
    )
    result = run(catalog(tmp_path, (OFFICIAL, pdf)), collect=True)
    unresolved = [r for r in result["rows"] if r["status"] == "unresolved"]
    assert len(unresolved) == 1 and reason in unresolved[0]["reasons"]
    assert result["unresolved_reasons"][reason] == 1
    assert reason in oge278e.report(result)
    saved = items(tmp_path)
    assert len(saved) == result["rows_parsed"] == result["rows_total"] - 1
    assert not any(
        row[1] and row[1][:9] in item["original_text"]
        for item in saved
        if "Part 7" in item["title"] and "row 1 " in item["title"]
    )


@pytest.mark.parametrize(
    "options,problem",
    [
        (
            {
                "changes": {
                    (7, None): [
                        ["1", "APPLE INC", "Sale", "12/1/2025", "$1,001 - $15,000"],
                        ["3", "APPLE INC", "Sale", "12/2/2025", "$1,001 - $15,000"],
                    ]
                },
                "second_part_seven_page": False,
            },
            "row 3 follows row 1",
        ),
        (
            {"changes": {(2, "Schedule 1"): [["1", "40 Wall Street LLC"], ["1.2", "U.S Bank Account"]]}},
            "row 1.2 follows row 1",
        ),
        ({"page_numbers": {5: 6}}, "printed page 6 of 11 does not follow page 4 of 11"),
        ({"changes": {(8, None): []}, "page_numbers": {10: 9, 11: 10}}, "ends on printed page 10 of 11"),
        ({"unruled_last_row": (9, None)}, "numbered text under the table"),
        (
            {
                "changes": {(8, None): [["1.", "Axos Bank", "", "Over $50,000,000"], ["", "***CARNIVAL CORP"]]},
                "unruled_last_row": (8, None),
            },
            "text under the table is not a note",
        ),
        (
            {
                "changes": {
                    (8, None): [
                        ["1.", "Axos Bank", "", "Over $50,000,000"],
                        ["", "*Starred Bank", "", "Over $50,000,000"],
                    ]
                },
                "unruled_last_row": (8, None),
            },
            "text under the table is not a note",
        ),
        ({"changes": {(3, None): []}}, "PDF page 4: the Part 3 table has a header and no rows"),
        ({"changes": {(2, "Schedule 1"): []}}, "PDF page 12: the Part 2 table has a header and no rows"),
        (
            {
                "changes": {(9, None): [["", "Rolex", "New York, New York", "Ten (10) US Open Tickets", "$25,000.00"]]},
                "unruled_last_row": (9, None),
            },
            "text under the table is not a note",
        ),
        ({"beside": (9, None)}, "text beside the table"),
        ({"untitled": (2, "Schedule 1")}, "no table was read for Schedule 1"),
        ({"with_schedule": False}, "Part 2 points to Schedule 1, which was not read"),
        ({"schedule_part": 3}, "Schedule 1 is printed for Part 3"),
        (
            {
                "changes": {
                    (1, None): [
                        ["1.", "CIC Digital LLC", "", "", "Manager"],
                        ["2."],
                        ["4.", "Club", "", "", "President"],
                    ]
                }
            },
            "row 4. follows row 2",
        ),
    ],
)
def test_structural_disagreement_saves_nothing(tmp_path, options, problem):
    root = catalog(tmp_path, (OFFICIAL, filing(**options)))
    result = run(root)
    assert any(problem in entry for entry in result["problems"]), result["problems"]
    with pytest.raises(ValueError, match="nothing was saved"):
        run(root, collect=True)
    assert items(root) == []


def test_row_without_its_number_breaks_the_sequence(tmp_path):
    pdf = filing(
        {
            (7, None): [
                ["", "APPLE INC", "purchase", "9/18/2025", "$1,001 - $15,000"],
                ["2", "APPLE INC", "Sale", "12/1/2025", "$1,001 - $15,000"],
            ]
        }
    )
    result = run(catalog(tmp_path, (OFFICIAL, pdf)))
    assert result["unresolved_reasons"] == {"no printed row number": 1}
    assert any("row 2 follows row None" in entry for entry in result["problems"])
    with pytest.raises(ValueError, match="nothing was saved"):
        run(tmp_path, collect=True)


def test_changed_header_is_a_problem(monkeypatch):
    pdf = filing()
    layout = oge278e.LAYOUT[(9, None)]
    changed = oge278e.Layout(
        9, None, layout.name, "fact", (*layout.columns[:-1], "Amount"), layout.fields, layout.required
    )
    monkeypatch.setitem(oge278e.LAYOUT, (9, None), changed)
    assert any("differs from Part 9" in entry for entry in oge278e.parse_filing(pdf)["problems"])


def test_collection_replays_identities_and_cites_every_copy(tmp_path):
    pdf = filing()
    root = catalog(tmp_path, (MIRROR, pdf), (OFFICIAL, pdf))
    preview = run(root)
    assert items(root) == []
    assert preview["comparison"]["distinct_pdfs"] == 1 and not preview["comparison"]["independent_comparison"]
    first = run(root, collect=True)
    saved = items(root)
    assert first["collected_items"] == len(saved) == 14
    assert first["saved_items_before_this_run"] == {"model_itemized": 0, "table_rows": 0}
    assert run(root, collect=True)["saved_items_before_this_run"]["table_rows"] == 14
    assert items(root) == saved
    by_title = {item["title"]: item for item in saved}
    trade = by_title[f"{oge278e.FILER} · OGE Form 278e Part 7 · row 1 · ISHARES SILVER SHARES"]
    assert trade["kind"] == "event"
    assert trade["original_text"] == "1 | ISHARES SILVER SHARES | purchase | 9/18/2025 | $250,001 - $500,000"
    assert trade["data"]["amount"] == {
        "expression": "$250,001 - $500,000",
        "currency": "USD",
        "form": "range",
        "low": 250001,
        "high": 500000,
    }
    assert trade["measurements"] == [] and trade["data"]["transaction_type"] == "purchase"
    assert [ref["url"] for ref in trade["references"]] == [OFFICIAL, MIRROR]
    locator = trade["references"][0]["locator"]
    assert {
        key: locator[key] for key in ("type", "part", "row", "section", "pdf_page", "printed_page", "page_row")
    } == {
        "type": "pdf_table_row",
        "part": 7,
        "row": "1",
        "section": "INVESTMENT ACCOUNT #1",
        "pdf_page": 8,
        "printed_page": 8,
        "page_row": 2,
    }
    observed = adapt_item(trade)
    assert observed.content_role == "table_observation" and observed.measurements == []
    assert [(d.role, d.start) for d in observed.dates] == [("transaction", "2025-09-18")]
    gift = adapt_item(by_title[f"{oge278e.FILER} · OGE Form 278e Part 9 · row 1. · Rolex"])
    assert [(m.value, m.original_expression) for m in gift.measurements] == [("25000", "$25,000.00")]


def test_reading_change_updates_the_row_in_place(tmp_path, monkeypatch):
    root = catalog(tmp_path, (OFFICIAL, filing()))
    run(root, collect=True)
    before = {item["id"] for item in items(root)}
    monkeypatch.setattr(oge278e, "FORM", "OGE Form 278e (annual)")
    assert run(root, collect=True)["row_items_not_in_this_reading"] == []
    after = items(root)
    assert {item["id"] for item in after} == before
    assert all(item["data"]["form"] == "OGE Form 278e (annual)" for item in after)


def test_row_dropped_by_a_later_reading_is_kept_and_listed(tmp_path, monkeypatch):
    root = catalog(tmp_path, (OFFICIAL, filing()))
    run(root, collect=True)
    monkeypatch.setattr(oge278e, "TRANSACTION_TYPES", {"sale"})
    result = run(root, collect=True)
    assert result["rows_unresolved"] == 2 and len(result["row_items_not_in_this_reading"]) == 2
    assert len(items(root)) == 14


def test_distinct_copies_must_agree_row_for_row(tmp_path):
    root = catalog(tmp_path / "same", (OFFICIAL, filing()), (MIRROR, filing(title="republished")))
    result = run(root, collect=True)
    assert result["comparison"]["distinct_pdfs"] == 2 and result["comparison"]["independent_comparison"]
    saved = items(root)
    assert len(saved) == 14
    first, second = (ref["locator"] for ref in saved[0]["references"])
    assert first["sha256"] != second["sha256"] and first["bbox"] == second["bbox"]
    assert {source["sha256"] for source in result["sources"]} == {first["sha256"], second["sha256"]}
    altered = filing({(9, None): [["1.", "Rolex", "New York, New York", "Ten (10) US Open Tickets", "$52,000.00"]]})
    root = catalog(tmp_path / "differs", (OFFICIAL, filing()), (MIRROR, altered))
    with pytest.raises(ValueError, match="disagree"):
        run(root, collect=True)
    assert items(root) == []
    # A difference in a row that yields no item is still a disagreement.
    root = catalog(tmp_path / "placeholder", (OFFICIAL, filing()), (MIRROR, filing({(4, None): [["1.", "None"]]})))
    with pytest.raises(ValueError, match="disagree"):
        run(root, collect=True)
    assert items(root) == []


def test_copy_with_an_added_leading_page_agrees_and_is_cited_by_its_own_pages(tmp_path):
    shifted = oge278e.parse_filing(filing(leading_pages=1))
    assert shifted["problems"] == []
    assert shifted["untabulated_pages"][0] == {"first_pdf_page": 1, "last_pdf_page": 2, "label": "no table header"}
    assert oge278e.comparable(shifted) == oge278e.comparable(oge278e.parse_filing(filing()))
    root = catalog(tmp_path / "shifted", (OFFICIAL, filing()), (MIRROR, filing(leading_pages=1)))
    result = run(root, collect=True)
    assert result["comparison"]["distinct_pdfs"] == 2 and result["collected_items"] == 14
    trade = next(item for item in items(root) if "row 3 · TESLA INC" in item["title"])
    first, second = (ref["locator"] for ref in trade["references"])
    assert (first["pdf_page"], second["pdf_page"]) == (9, 10)
    assert (first["printed_page"], first["page_row"], first["bbox"]) == (
        second["printed_page"],
        second["page_row"],
        second["bbox"],
    )
    # The shifted copy can also be the cited one.
    root = catalog(tmp_path / "official-shifted", (OFFICIAL, filing(leading_pages=1)), (MIRROR, filing()))
    assert run(root, collect=True)["collected_items"] == 14
    # Page positions are not compared; what the rows say still is.
    altered = filing(
        {(9, None): [["1.", "Rolex", "New York, New York", "Ten (10) US Open Tickets", "$52,000.00"]]}, leading_pages=1
    )
    root = catalog(tmp_path / "differs", (OFFICIAL, filing()), (MIRROR, altered))
    with pytest.raises(ValueError, match="disagree"):
        run(root, collect=True)
    assert items(root) == []


def test_form_starting_after_its_first_printed_pages_is_a_problem():
    # Printed page 4 on PDF page 2: two pages of the form are missing in front of it.
    numbers = {position: position + 2 for position in range(2, 13)}
    problems = oge278e.parse_filing(filing(page_numbers=numbers))["problems"]
    assert "PDF page 2: printed page 4 does not start a sequence" in problems
    # Leading pages in front do not excuse them: three pages without a table are needed, two are there.
    problems = oge278e.parse_filing(filing(page_numbers=numbers, leading_pages=1))["problems"]
    assert "PDF page 3: printed page 4 does not start a sequence" in problems


def test_schedule_starting_on_its_second_page_is_a_problem_whatever_precedes_it():
    # The form's own pages come before the schedule and cannot stand in for its missing first page.
    problems = oge278e.parse_filing(filing(schedule_page="Page 2 of 2"))["problems"]
    assert "PDF page 12: printed page 2 does not start a sequence" in problems
    # Neither can another attachment's page, even one that holds no table.
    with pymupdf.open(stream=filing(schedule_page="Page 2 of 2")) as doc:
        doc.new_page(pno=11, width=792, height=612).insert_text((300, 30), "Exhibit A for Part 2", fontsize=5)
        problems = oge278e.parse_filing(doc.tobytes())["problems"]
    assert "PDF page 13: printed page 2 does not start a sequence" in problems
    # Nor can an unnamed page that prints a page number of its own.
    with pymupdf.open(stream=filing(schedule_page="Page 2 of 2")) as doc:
        doc.new_page(pno=11, width=792, height=612).insert_text((600, 20), "Page 3 of 3", fontsize=5)
        problems = oge278e.parse_filing(doc.tobytes())["problems"]
    assert "PDF page 13: printed page 2 does not start a sequence" in problems
    # A cover numbered as the first page of the form's own sequence is that page.
    with pymupdf.open(stream=filing()) as doc:
        doc[0].insert_text((600, 20), "Page 1 of 11", fontsize=5)
        assert oge278e.parse_filing(doc.tobytes())["problems"] == []
    problems = oge278e.parse_filing(filing(schedule_page="Page 0 of 1"))["problems"]
    assert any("printed page 0 does not start a sequence" in problem for problem in problems)


def test_each_copy_is_cited_by_its_own_printed_page(tmp_path):
    root = catalog(tmp_path, (OFFICIAL, filing()), (MIRROR, filing(numbered_from_one=True)))
    run(root, collect=True)
    trade = next(item for item in items(root) if "row 3 · TESLA INC" in item["title"])
    first, second = (ref["locator"] for ref in trade["references"])
    assert (first["pdf_page"], first["printed_page"], first["printed_page_total"]) == (9, 9, 11)
    assert (second["pdf_page"], second["printed_page"], second["printed_page_total"]) == (9, 8, 10)
    assert first["sha256"] != second["sha256"]


def test_page_naming_another_filer_stops_collection(tmp_path):
    root = catalog(tmp_path, (OFFICIAL, filing(page_filer={9: "Jane Q. Public"})))
    assert "PDF page 9: the filer name cell reads 'Jane Q. Public'" in run(root)["problems"]
    with pytest.raises(ValueError, match="nothing was saved"):
        run(root, collect=True)
    assert items(root) == []
    assert oge278e.parse_filing(filing(page_filer={4: ""}))["problems"] == []


def test_page_without_a_located_name_cell_stops_collection(tmp_path):
    # A name under a caption the reader does not recognize is unchecked, not blank.
    root = catalog(tmp_path, (OFFICIAL, filing(captions={9: "Name of Filer"}, page_filer={9: "Jane Q. Public"})))
    assert "PDF page 9: the filer name cell was not found" in run(root)["problems"]
    with pytest.raises(ValueError, match="nothing was saved"):
        run(root, collect=True)
    assert items(root) == []


def test_lone_entry_outside_the_first_column_is_not_a_placeholder():
    parsed = oge278e.parse_filing(filing({(8, None): [["1.", "", "N/A"]]}))
    assert parsed["rows_placeholder"] == 2 and parsed["unresolved_reasons"] == {
        "missing amount": 1,
        "missing creditor": 1,
    }


def test_blank_or_placeholder_row_needs_a_readable_number():
    parsed = oge278e.parse_filing(filing({(1, None): [DEFAULT[(1, None)][0], ["?."]], (4, None): [["I.", "N/A"]]}))
    assert parsed["unresolved_reasons"] == {"unrecognized row number": 2}
    assert (parsed["rows_blank"], parsed["rows_placeholder"]) == (0, 1)


def test_label_outside_a_sectioned_part_is_unresolved():
    parsed = oge278e.parse_filing(filing({(8, None): [["", "Axos Bank"]]}))
    assert parsed["unresolved_reasons"] == {"no printed row number": 1}


def test_topics_do_not_share_row_identities(tmp_path):
    root = catalog(tmp_path, (OFFICIAL, filing()))
    run(root, collect=True)
    run(root, collect=True, topic="another-topic")
    saved = items(root)
    assert len(saved) == 28 and len({item["id"] for item in saved}) == 28
    assert sorted({item["topic"] for item in saved}) == ["another-topic", oge278e.TOPIC]
    with closing(sqlite3.connect(root / "storage/catalog.sqlite")) as db:
        links = db.execute("SELECT topic, family, count(*) FROM topic_sources GROUP BY 1, 2 ORDER BY 1").fetchall()
    assert links == [("another-topic", "oge-278e", 1), (oge278e.TOPIC, "import", 1)]


def test_missing_capture_is_reported(tmp_path):
    with pytest.raises(ValueError, match="No saved capture"):
        run(catalog(tmp_path))


def test_attachment_reference_spelling(tmp_path):
    pointer = {(2, None): [["1.", "See attached SCHEDULE 1."]]}
    complete = catalog(tmp_path / "complete", (OFFICIAL, filing(pointer)))
    assert run(complete, collect=True)["collected_items"] == 14
    incomplete = catalog(tmp_path / "incomplete", (OFFICIAL, filing(pointer, with_schedule=False)))
    with pytest.raises(ValueError, match="which was not read"):
        run(incomplete, collect=True)
    assert items(incomplete) == []
    unknown = {(2, None): [["1.", "See attached addendum"]]}
    unrecognized = catalog(tmp_path / "unknown", (OFFICIAL, filing(unknown)))
    with pytest.raises(ValueError, match="unrecognized attachment reference"):
        run(unrecognized, collect=True)
    assert items(unrecognized) == []


@pytest.mark.parametrize(
    ("part", "pointer"),
    [
        (2, ["1.", "See attached Schedule 1.", "N/A"]),
        (2, ["1.", "Employer shares", "N/A", "", "See attached Schedule 1."]),
        (6, ["", "See attached Schedule 1."]),
    ],
)
def test_attachment_checked_before_row_classification(tmp_path, part, pointer):
    changes = {(2, None): [["1.", "N/A"]], (part, None): [pointer]}
    root = catalog(tmp_path, (OFFICIAL, filing(changes, with_schedule=False)))
    with pytest.raises(ValueError, match=f"Part {part} points to Schedule 1, which was not read"):
        run(root, collect=True)
    assert items(root) == []


def test_inventory_includes_earlier_editions(tmp_path):
    root = catalog(tmp_path, (OFFICIAL, filing()))
    run(root, collect=True)
    previous_items = items(root)
    catalog(root, (OFFICIAL, filing(title="refreshed")))
    assert run(root)["saved_items_before_this_run"]["table_rows"] == len(previous_items)
    refreshed = run(root, collect=True)
    assert refreshed["row_items_not_in_this_reading"] == sorted(item["id"] for item in previous_items)
    digest = previous_items[0]["collection_metadata"]["extraction_context"]["sha256"]
    assert refreshed["retained_rows_by_previous_pdf"] == {digest: 14}
    assert f"`{digest}` · 14 rows" in oge278e.report(refreshed)
    saved = items(root)
    assert len(saved) == len(previous_items) + refreshed["collected_items"] == 28
    assert all(item in saved for item in previous_items)
    assert run(root, collect=True)["row_items_not_in_this_reading"] == refreshed["row_items_not_in_this_reading"]
