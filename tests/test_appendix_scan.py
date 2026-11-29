from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3

import pymupdf
import pytest

from facts import appendix, appendix_scan
from facts.core import Store
from facts.organize_fields import adapt_item


FIRST, SECOND = "001–0001–0–1–801", "001–0002–0–7–801"
COLUMNS = ["2025 actual", "2026 est.", "2027 est."]
STARTS = (208.5, 244.3, 277.3)
HEAD, BODY = 4.5, 5  # The built-in face is wider than the Appendix condensed face.
EDGES = [x + pymupdf.get_text_length(c, "helv", HEAD) for x, c in zip(STARTS, COLUMNS)]
FINANCING = "Program and Financing (in millions of dollars)"
OBJECTS = "Object Classification (in millions of dollars)"
LOANS = "Summary of Loan Levels (in millions of dollars)"
CHAPTER = appendix.CHAPTER_URL.format("2-3")


def schedules_pdf(leading_pages=0, fault=None):
    """Printed pages 7 and 8: two accounts, a wrapped label, and both kinds of continuation."""
    with pymupdf.open() as doc:
        for _ in range(leading_pages + 2):
            page = doc.new_page(width=612, height=792)
            page.insert_font(fontname="Fixture", fontbuffer=pymupdf.Font("helv").buffer)
            page.insert_font(fontname="FixtureBold", fontbuffer=pymupdf.Font("hebo").buffer)
        opening, following = doc[-2], doc[-1]

        def put(page, x, y, text, size=BODY, font="Fixture"):
            page.insert_text((x, y), text, fontsize=size, fontname=font)

        def header(page, dx, y, title, code, columns=COLUMNS):
            put(page, dx + 60, y - 16, title, 8, "FixtureBold")
            put(page, dx + 36, y, "Identification code " + code, HEAD)
            for x, column in zip(STARTS, columns):
                put(page, dx + x, y, column, HEAD)

        def cells(page, dx, y, values):
            for edge, value in zip(EDGES, values):
                put(page, dx + edge - pymupdf.get_text_length(value, "helv", BODY), y, value)

        def row(page, dx, y, code, label, values, indent=57.8):
            put(page, dx + 36, y, code)
            put(page, dx + indent, y, label)
            cells(page, dx, y, values)

        for page, number in ((opening, "7"), (following, "8")):
            if page is opening:
                put(page, 544, 775, number, 8)  # a chapter opens on a page numbered at the foot
            elif fault != "no_number":
                put(page, 36, 42, number, 11)
            put(page, 84, 38, "Example Bureau—Continued", 6, "FixtureBold")

        # Printed page 7, left panel: the first account's financing schedule.
        put(opening, 100, 60, "EXAMPLE BUREAU", 10, "tibo")
        put(opening, 120, 72, "Federal Funds", 8, "tibo")
        put(opening, 110, 84, "FIRST ACCOUNT", 8, "tiro")
        put(opening, 36, 96, "For necessary expenses of the first account.", 8, "tiro")
        header(
            opening,
            0,
            130,
            FINANCING,
            "001-0001" if fault == "account_code" else FIRST,
            [COLUMNS[0], COLUMNS[1], COLUMNS[1]] if fault == "repeated_column" else COLUMNS,
        )
        if fault == "caption":
            put(opening, 51.8, 138, "EXAMPLE PROGRAM")  # a caption at the indent of the heading below it
        put(opening, 51.8, 145, "Obligations by program activity:", font="FixtureBold")
        row(opening, 0, 153, "0001", "Direct program ..........", ["1", "........", "1,234"])
        put(opening, 51.8, 161, "Budgetary resources:", font="FixtureBold")
        put(opening, 57.8, 169, "Budget authority:")
        put(opening, 36, 177, "1100")
        for x, word in ((63.8, "Appropriation"), (110, "for"), (125, "a"), (135, "long")):
            put(opening, x, 177, word)  # a justified first line arrives word by word
        put(opening, 69.8, 185, "purpose ..........")
        cells(opening, 0, 185, ["5", "6", "7"] if fault != "short_row" else ["5", "6"])
        if fault == "interrupted":
            put(opening, 36, 189, "A note interrupts the table.", 8, "tiro")
        if fault == "restyled":
            for x, text in ((36, "1900"), (57.8, "Budget authority (total) ...."), *zip((230, 265, 298), "567")):
                put(opening, x, 193, text, BODY, "tiro")  # a row set in another face must not vanish
        else:
            row(
                opening,
                0,
                193,
                "1900",
                "Budget authority (total) ....",
                ["5", "6", "1.5" if fault == "decimal" else "7"],
            )

        # Right panel: another account whose rows share printed heights and codes with the left panel.
        put(opening, 276 + 120, 60, "Trust Funds", 8, "tibo")
        put(opening, 276 + 120, 72, "SECOND", 8, "tiro")
        put(opening, 276 + 118, 82, "ACCOUNT", 8, "tiro")
        header(opening, 276, 130, OBJECTS, SECOND)
        put(opening, 276 + 51.8, 145, "Direct obligations:")
        row(opening, 276, 153, "11.1", "Full-time permanent .....", ["10", "11", "13" if fault == "value" else "12"])
        put(opening, 276 + 51.8, 161, "Reimbursable obligations:")
        row(opening, 276, 169, "11.1", "Full-time permanent .....", ["1", "1", "1"])

        # Printed page 8, left panel: the object schedule continues without a header.
        if fault != "drop_row":
            row(following, 0, 60, "99.9", "Total new obligations ....", ["11", "12", "13"], indent=51.8)
        put(following, 36, 80, "Narrative text ends the table.", 8, "tiro")
        header(following, 0, 110, "Employment Summary", SECOND)
        row(following, 0, 125, "1001", "Direct civilian full-time equivalent employment", ["3", "3", "4"], indent=51.8)
        header(following, 0, 160, LOANS, SECOND)
        put(following, 51.8, 175, "Direct loan subsidy (in percent):")
        row(following, 0, 183, "132001", "Example loans ......", ["1.95", "-.61", "........"], indent=63.8)

        # Right panel: the first account's financing schedule repeats its header.
        put(following, 276 + 100, 60, "FIRST ACCOUNT—Continued", 8, "tiro")
        fewer = fault == "columns"
        header(following, 276, 96, "Program and Financing—Continued", FIRST, COLUMNS[:2] if fewer else COLUMNS)
        row(
            following,
            276,
            110,
            "4180",
            "Budget authority, net (total) ..",
            ["5", "6"] if fewer else ["5", "6", "7"],
            indent=51.8,
        )
        if fault == "extra":
            header(following, 276, 150, "Status of Funds (in millions of dollars)", FIRST)
            row(following, 276, 165, "0100", "Balance, start of year ....", ["1", "2", "3"], indent=51.8)
        return doc.tobytes()


def by_title(result):
    return {(s.account_code, s.schedule): s for s in result.schedules}


def test_scan_finds_schedules_panels_and_continuations():
    result = appendix_scan.scan(schedules_pdf())
    assert result.printed_pages == {7, 8}
    assert [(s.account_code, s.schedule) for s in result.schedules] == [
        (FIRST, FINANCING),
        (SECOND, OBJECTS),
        (SECOND, "Employment Summary"),
        (SECOND, LOANS),
    ]
    assert not any(s.problems for s in result.schedules)
    found = by_title(result)

    financing = found[FIRST, FINANCING]
    assert (financing.bureau, financing.fund, financing.account) == ("Example Bureau", "Federal Funds", "FIRST ACCOUNT")
    assert financing.columns == COLUMNS
    assert [(r["code"], r["label"], r["headings"]) for r in financing.rows] == [
        ("0001", "Direct program", ["Obligations by program activity:"]),
        ("1100", "Appropriation for a long purpose", ["Budgetary resources:", "Budget authority:"]),
        ("1900", "Budget authority (total)", ["Budgetary resources:"]),
        ("4180", "Budget authority, net (total)", ["Budgetary resources:"]),
    ]
    assert [c["value"] for c in financing.rows[0]["cells"]] == [1, None, 1234]
    assert financing.rows[0]["cells"][1]["expression"] == "........"
    assert financing.rows[1]["source_label"] == "Appropriation for a long purpose .........."
    assert [(s["printed_page"], s["panel"], s["own_header"], s["rows"]) for s in financing.segments] == [
        (7, 0, True, 3),
        (8, 1, True, 1),
    ]

    objects = found[SECOND, OBJECTS]
    assert (objects.fund, objects.account) == ("Trust Funds", "SECOND ACCOUNT")
    assert [(r["code"], r["occurrence"], r["headings"], r["cells"][2]["value"]) for r in objects.rows] == [
        ("11.1", 1, ["Direct obligations:"], 12),
        ("11.1", 2, ["Reimbursable obligations:"], 1),
        ("99.9", 1, ["Reimbursable obligations:"], 13),
    ]
    assert [(s["printed_page"], s["panel"], s["own_header"]) for s in objects.segments] == [(7, 1, True), (8, 0, False)]
    assert objects.segments[0]["bbox"][0] == 310 and objects.segments[1]["bbox"][0] == 34

    assert found[SECOND, "Employment Summary"].rows[0]["unit"] == "FTEs"
    loans = found[SECOND, LOANS].rows[0]
    assert (loans["code"], loans["unit"], [c["value"] for c in loans["cells"]]) == (
        "132001",
        "percent",
        ["1.95", "-0.61", None],
    )
    assert {r["unit"] for r in financing.rows + objects.rows} == {"millions of dollars"}


@pytest.mark.parametrize(
    "fault,reason",
    [
        ("account_code", "unrecognized identification code"),
        ("short_row", "incomplete row"),
        ("decimal", "no stated unit"),
        ("interrupted", "coded row after the schedule ended"),
        ("caption", "section heading without a colon"),
        ("columns", "fiscal columns change at continuation"),
        ("repeated_column", "unrecognized fiscal columns"),
        ("restyled", "coded row after the schedule ended"),
    ],
)
def test_unreadable_schedule_is_reported_not_guessed(fault, reason):
    found = {s.schedule: s for s in appendix_scan.scan(schedules_pdf(fault=fault)).schedules}
    assert any(p.startswith(reason) for p in found[FINANCING].problems)
    assert not found[OBJECTS].problems


def collector(tmp_path, *, chapter_fault=None, save_chapter=True):
    store = Store(tmp_path)
    with closing(store.db), store.db:
        sid = store.source(appendix.TOPIC, appendix.VOLUME)
        store.capture(sid, "direct_http", schedules_pdf(3), "", {})
        if save_chapter:
            sid = store.source(appendix.TOPIC, CHAPTER)
            store.capture(sid, "direct_http", schedules_pdf(0, chapter_fault), "", {})
    return tmp_path


def saved_items(root):
    with closing(sqlite3.connect(root / "storage/catalog.sqlite")) as db:
        return {i: json.loads(raw) for i, raw in db.execute("SELECT id, payload FROM items")}


def test_collects_verified_cells_with_both_locators(tmp_path, monkeypatch):
    root = collector(tmp_path)
    monkeypatch.setattr(appendix, "retrieve", lambda _: pytest.fail("Saved copies requested the network"))
    preview = appendix.run_schedules(root, ["2-3"])
    assert not saved_items(root)
    result = appendix.run_schedules(root, ["2-3"], collect=True)
    assert result["summary"] == {**preview["summary"], "collected": True}
    assert result["summary"] == {
        "accounts": 2,
        "schedules": 4,
        "verified": 4,
        "unresolved": 0,
        "cells": 27,
        "cells_saved_before": 0,
        "cells_new": 27,
        "collected": True,
    }
    items = saved_items(root)
    assert len(items) == 27
    again = appendix.run_schedules(root, ["2-3"], collect=True)
    assert (again["summary"]["cells_saved_before"], again["summary"]["cells_new"]) == (27, 0)
    assert saved_items(root) == items

    by_cell = {appendix.cell_key(i["references"][0]["locator"]): i for i in items.values()}
    total = by_cell[SECOND, OBJECTS, 8, "99.9", 1, "2027 est."]
    volume, chapter = total["references"]
    assert (volume["url"], volume["locator"]["pdf_page"], chapter["url"], chapter["locator"]["pdf_page"]) == (
        appendix.VOLUME,
        5,
        CHAPTER,
        2,
    )
    assert (
        volume["locator"]["header_printed_page"] == 7 and volume["locator"]["bbox"] != volume["locator"]["header_bbox"]
    )
    assert total["data"] == {
        "account": "SECOND ACCOUNT",
        "fund": "Trust Funds",
        "chapter": "Legislative Branch",
        "hierarchy": ["Reimbursable obligations:"],
        "source_label": "Total new obligations ....",
        "fiscal_period": "FY2027",
        "source_column": "2027 est.",
        "unit": "millions of dollars",
    }
    assert total["entities"] == ["Example Bureau"]
    repeated = by_cell[SECOND, OBJECTS, 7, "11.1", 2, "2025 actual"]
    assert repeated["references"][0]["locator"]["row_occurrence"] == 2
    assert "row_occurrence" not in by_cell[SECOND, OBJECTS, 7, "11.1", 1, "2025 actual"]["references"][0]["locator"]
    measured = {key: [(m.unit, m.value) for m in adapt_item(item).measurements] for key, item in by_cell.items()}
    assert measured[SECOND, OBJECTS, 8, "99.9", 1, "2027 est."] == [("USD", "13000000")]
    assert measured[SECOND, LOANS, 8, "132001", 1, "2026 est."] == [("percent", "-0.61")]
    assert measured[SECOND, "Employment Summary", 8, "1001", 1, "2027 est."] == [("FTEs", "4")]
    assert measured[FIRST, FINANCING, 7, "0001", 1, "2026 est."] == []
    assert "| 2-3 Legislative Branch | 2 | 4 | 4 | 0 | 27 | compared |" in appendix.schedules_report(result)


@pytest.mark.parametrize(
    "fault,status",
    [("value", "copies disagree"), ("drop_row", "copies disagree"), ("short_row", "second copy unreadable")],
)
def test_disagreement_stops_only_that_schedule(tmp_path, fault, status):
    root = collector(tmp_path, chapter_fault=fault)
    result = appendix.run_schedules(root, ["2-3"], collect=True)
    stopped = FINANCING if fault == "short_row" else OBJECTS
    assert [(u["schedule"], u["status"]) for u in result["unresolved"]] == [(stopped, status)]
    schedules = {i["references"][0]["locator"]["schedule"] for i in saved_items(root).values()}
    assert stopped not in schedules and len(schedules) == 3


def test_saved_cells_keep_their_identity_and_block_conflicts(tmp_path):
    root = collector(tmp_path)
    # A cell saved by an earlier command: no panel bounds, an older hierarchy.
    locator = {
        "type": "pdf_schedule_cell",
        "printed_page": 7,
        "pdf_page": 4,
        "account_code": FIRST,
        "schedule": FINANCING,
        "row": "0001",
        "column": "2027 est.",
    }
    store = Store(root)
    with closing(store.db), store.db:
        sid, cid = store.db.execute(
            "SELECT c.source, c.id FROM captures c JOIN sources s ON s.id=c.source WHERE s.url=?", (appendix.VOLUME,)
        ).fetchone()
        earlier = store.item(appendix.TOPIC, sid, cid, {"kind": "statistic", "original_text": "1,234"}, locator)
        other = store.item(
            appendix.TOPIC,
            sid,
            cid,
            {"kind": "statistic", "original_text": "999"},
            {**locator, "account_code": SECOND, "schedule": OBJECTS, "row": "11.1"},
        )
    before = saved_items(root)
    result = appendix.run_schedules(root, ["2-3"], collect=True)
    assert result["summary"]["cells_saved_before"] == 1 and result["summary"]["cells_new"] == 26 - 9
    assert [(u["schedule"], u["status"]) for u in result["unresolved"]] == [(OBJECTS, "conflicts with saved cells")]
    assert "saved 999, read 12" in result["unresolved"][0]["reasons"][0]
    after = saved_items(root)
    assert after[earlier] == before[earlier] and after[other] == before[other]
    assert len(after) == 2 + 17


def test_saved_cell_the_reader_does_not_produce_stops_its_schedule(tmp_path):
    root = collector(tmp_path)
    store = Store(root)
    with closing(store.db), store.db:
        sid, cid = store.db.execute(
            "SELECT c.source, c.id FROM captures c JOIN sources s ON s.id=c.source WHERE s.url=?", (appendix.VOLUME,)
        ).fetchone()
        # Saved on another printed page than the one the general reader gives this row.
        store.item(
            appendix.TOPIC,
            sid,
            cid,
            {"kind": "statistic", "original_text": "3"},
            {
                "type": "pdf_schedule_cell",
                "printed_page": 7,
                "pdf_page": 4,
                "account_code": SECOND,
                "schedule": "Employment Summary",
                "row": "1001",
                "column": "2025 actual",
            },
        )
        # Saved under a title the general reader does not give any schedule of the account.
        store.item(
            appendix.TOPIC,
            sid,
            cid,
            {"kind": "statistic", "original_text": "1"},
            {
                "type": "pdf_schedule_cell",
                "printed_page": 7,
                "pdf_page": 4,
                "account_code": FIRST,
                "schedule": "Program and Financing",
                "row": "0001",
                "column": "2025 actual",
            },
        )
    result = appendix.run_schedules(root, ["2-3"], collect=True)
    assert [(u["schedule"], u["status"], u["reasons"]) for u in result["unresolved"]] == [
        (
            FINANCING,
            "conflicts with saved cells",
            ["saved cells under a schedule title not read for this account: Program and Financing"],
        ),
        (
            "Employment Summary",
            "conflicts with saved cells",
            ["saved cell not read: printed page 7, row 1001, 2025 actual"],
        ),
    ]
    assert len(saved_items(root)) == 2 + 12


def test_schedule_only_in_the_chapter_is_reported(tmp_path):
    root = collector(tmp_path, chapter_fault="extra")
    result = appendix.run_schedules(root, ["2-3"], collect=True)
    assert [(u["schedule"], u["status"]) for u in result["unresolved"]] == [
        ("Status of Funds (in millions of dollars)", "missing from full volume")
    ]
    assert (result["summary"]["schedules"], result["summary"]["verified"], len(saved_items(root))) == (5, 4, 27)


def test_page_without_a_number_in_the_chapter_leaves_its_schedules_unresolved(tmp_path):
    root = collector(tmp_path, chapter_fault="no_number")
    result = appendix.run_schedules(root, ["2-3"], collect=True)
    assert {(u["schedule"], u["printed_page"], u["status"]) for u in result["unresolved"]} == {
        (FINANCING, 7, "second copy unreadable"),
        (OBJECTS, 7, "second copy unreadable"),
        ("Employment Summary", None, "missing from full volume"),
        (LOANS, None, "missing from full volume"),
        # The full volume numbers that page, so its schedules there are listed from its side as well.
        ("Employment Summary", 8, "missing from second copy"),
        (LOANS, 8, "missing from second copy"),
    }
    assert not saved_items(root)


def test_unnumbered_page_in_place_of_the_last_still_lists_its_schedules(tmp_path, monkeypatch):
    # The page count matches and the stand-in has no number to compare, so the extent check passes.
    with pymupdf.open(stream=without_page(schedules_pdf(), 1), filetype="pdf") as doc:
        doc.new_page(width=612, height=792)
        copy = doc.tobytes()
    root = collector(tmp_path, save_chapter=False)
    monkeypatch.setattr(appendix, "retrieve", lambda url: (copy, "", {"format": "pdf"}, 200))
    result = appendix.run_schedules(root, ["2-3"], collect=True)
    assert result["chapters"][0]["status"] == "compared"
    assert {(u["schedule"], u["status"]) for u in result["unresolved"] if u["printed_page"] == 8} == {
        ("Employment Summary", "missing from second copy"),
        (LOANS, "missing from second copy"),
    }


def test_second_copy_is_fetched_only_when_collecting(tmp_path, monkeypatch):
    root = collector(tmp_path, save_chapter=False)
    monkeypatch.setattr(appendix, "retrieve", lambda _: pytest.fail("A preview requested the network"))
    preview = appendix.run_schedules(root, ["2-3"])
    assert preview["chapters"][0]["status"].startswith("second copy not saved")
    monkeypatch.setattr(appendix, "retrieve", lambda url: (b"not a pdf", "", {"format": "html"}, 200))
    assert "did not return a PDF" in appendix.run_schedules(root, ["2-3"], collect=True)["chapters"][0]["status"]
    assert not saved_items(root)
    monkeypatch.setattr(appendix, "retrieve", lambda url: (schedules_pdf(), "", {"format": "pdf"}, 200))
    result = appendix.run_schedules(root, ["2-3"], collect=True, account=SECOND)
    assert result["summary"]["cells"] == 15 and len(result["tables"]) == 3
    assert {i["references"][1]["locator"]["pdf_page"] for i in saved_items(root).values()} == {1, 2}
    with pytest.raises(ValueError, match="Unknown Appendix chapter"):
        appendix.run_schedules(root, ["9-9"])


def without_page(pdf, index):
    with pymupdf.open(stream=pdf, filetype="pdf") as doc:
        doc.delete_page(index)
        return doc.tobytes()


@pytest.mark.parametrize(
    "copy,reason",
    [
        (lambda: without_page(schedules_pdf(), 1), "it has 1 pages; the full volume prints 2"),
        (lambda: without_page(schedules_pdf(), 0), "does not start at a chapter opening"),
        (lambda: schedules_pdf(1), "does not start at a chapter opening"),
    ],
)
def test_chapter_copy_missing_a_page_saves_nothing(tmp_path, monkeypatch, copy, reason):
    # Without its last page the copy would still agree on every schedule that starts on the first.
    root = collector(tmp_path, save_chapter=False)
    monkeypatch.setattr(appendix, "retrieve", lambda url: (copy(), "", {"format": "pdf"}, 200))
    result = appendix.run_schedules(root, ["2-3"], collect=True)
    status = result["chapters"][0]["status"]
    assert status.startswith("second copy incomplete") and reason in status
    assert result["summary"]["schedules"] == 0 and not saved_items(root)
    with closing(sqlite3.connect(root / "storage/catalog.sqlite")) as db:
        assert db.execute("SELECT count(*) FROM captures").fetchone()[0] == 1


REAL_PDFS = pytest.mark.skipif(
    "FACTS_APPENDIX_ROOT" not in os.environ,
    reason="Set FACTS_APPENDIX_ROOT to a collector root holding the saved Appendix PDFs",
)


@REAL_PDFS
def test_fixed_position_commands_add_nothing_after_a_chapter_collect(tmp_path):
    """The order that once saved every reviewed cell twice, on copies of the real PDFs."""
    live = Path(os.environ["FACTS_APPENDIX_ROOT"]).resolve()
    with closing(sqlite3.connect((live / "storage/catalog.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
        copies = [(url, appendix.saved_pdf(db, live, url)[2]) for url in (appendix.VOLUME, appendix.CHAPTER)]
    store = Store(tmp_path)
    with closing(store.db), store.db:
        for url, pdf in copies:
            store.capture(store.source(appendix.TOPIC, url), "direct_http", pdf, "", {})
    assert appendix.run_schedules(tmp_path, ["2-3"], collect=True)["summary"]["cells_new"] == 4626
    before = saved_items(tmp_path)
    for options in ({}, {"neighboring": True}, {"house": True}, {"senate": True}):
        appendix.run(tmp_path, collect=True, **options)
    assert saved_items(tmp_path) == before
    assert appendix.run_schedules(tmp_path, ["2-3"], collect=True)["summary"]["cells_new"] == 0


@REAL_PDFS
def test_general_scan_matches_reviewed_legislative_accounts():
    """Read-only regression against the hand-configured readers and the real PDFs."""
    root = Path(os.environ["FACTS_APPENDIX_ROOT"]).resolve()
    with closing(sqlite3.connect((root / "storage/catalog.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
        chapter = appendix.saved_pdf(db, root, appendix.CHAPTER)[2]
        volume = appendix.saved_pdf(db, root, appendix.VOLUME)[2]
    for pdf, offset in ((chapter, -12), (volume, 6)):
        found = by_title(appendix_scan.scan(pdf))
        if offset == -12:
            assert len(found) == 134 and not any(s.problems for s in found.values())
        pilot = appendix.parse_schedule(pdf, 19 + offset)
        for row in pilot:
            for cell in row["cells"]:
                cell["value"] = cell.pop("millions_usd")
        reviewed = [
            {"account_code": appendix.ACCOUNT, "schedule": appendix.SCHEDULE, "printed_page": 19, "rows": pilot},
            *appendix.account_tables(pdf, offset),
            *appendix.house_tables(pdf, offset),
            *appendix.senate_tables(pdf, offset),
        ]
        assert len(reviewed) == 17
        for table in reviewed:
            schedule = found[table["account_code"], table["schedule"]]
            rows = [
                r for r in schedule.rows if schedule.segments[r["segment"]]["printed_page"] == table["printed_page"]
            ]
            fields = ("code", "label", "source_label", "cells")
            assert [[r[f] for f in fields] for r in rows] == [[r[f] for f in fields] for r in table["rows"]]
            for mine, theirs in zip(rows, table["rows"]):
                # The first readers kept a closed subsection open on later totals.
                assert mine["headings"] == theirs["headings"] or mine["headings"] == theirs["headings"][:1]
