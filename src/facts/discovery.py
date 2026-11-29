"""Persistent link following and follow-up query expansion."""

import json
import re
from urllib.parse import urljoin

from .runtime import exclusive_writer
from .core import canonical_url, dumps, ident
from .topic_config import settings


@exclusive_writer
def follow_links(store, topic, limit=150):
    rows = store.db.execute(
        "SELECT DISTINCT s.id,s.url,c.artifact,c.text_artifact,c.metadata FROM sources s JOIN topic_sources t ON t.source=s.id JOIN captures c ON c.source=s.id WHERE t.topic=? AND c.level IN ('direct_http','provider_extract') AND c.state='succeeded'",
        (topic,),
    ).fetchall()
    found = 0
    rules = settings(store, topic)
    for row in rows:
        links = []
        metadata = json.loads(row["metadata"])
        if metadata.get("format") == "html":
            try:
                from lxml import html

                page = html.fromstring((store.root / row["artifact"]).read_bytes())
                links = [
                    (urljoin(row["url"], e.get("href")), " ".join(e.itertext()).strip())
                    for e in page.xpath("//a[@href]")
                ]
            except Exception:
                pass
        elif row["text_artifact"]:
            links = [
                (urljoin(row["url"], url), title)
                for title, url in re.findall(r"\[([^\]]+)\]\((https?://[^\s)]+)\)", store.read(row["text_artifact"]))
            ]
        for url, title in links:
            if found >= limit:
                break
            if len(title) < 12 or any(
                t in url.lower()
                for t in [
                    "/login",
                    "/subscribe",
                    "/privacy",
                    "/terms",
                    "/author/",
                    "/tag/",
                    "/category/",
                    "facebook.com",
                    "instagram.com",
                    "mailto:",
                ]
            ):
                continue
            useful = rules.follows(url)
            if not useful:
                continue
            try:
                canonical = canonical_url(url)
                exists = store.db.execute(
                    "SELECT 1 FROM topic_sources t JOIN sources s ON s.id=t.source WHERE t.topic=? AND s.url=?",
                    (topic, canonical),
                ).fetchone()
                sid = store.source(topic, canonical, title, family="linked-document")
                if not exists:
                    store.attempt(
                        "discover_link", sid, "succeeded", metadata={"parent_source": row["id"], "anchor": title}
                    )
                    found += 1
            except ValueError:
                continue
    store.db.commit()
    print(f"{topic}: queued {found} new linked sources")


def followup_objective(topic, query, cutoff):
    """Search objective for one follow-up; the cutoff is the topic's ``date_to`` when set."""
    return f"Collect concrete original sources, itemized examples and datasets for {topic}: {query}." + (
        f" Evidence cutoff {cutoff}." if cutoff else ""
    )


@exclusive_writer
def expand_followups(store, topic, limit=15):
    """Promote the best-ranked follow-ups to saved searches and record every row's disposition.

    ``followups.rank`` clusters near-duplicates and sets aside queries that need their
    source chunk, restate the topic, or are covered by a saved search or cataloged
    source. Promoted queries are searches afterwards, so the next run moves on.
    """
    from . import followups
    from .core import now

    ranking = followups.rank(store.db, topic)
    cutoff = settings(store, topic).date_to
    chosen = followups.select(ranking["clusters"], limit)
    for cluster in chosen:
        payload = {
            "family": "followup",
            "objective": followup_objective(topic, cluster["query"], cutoff),
            "search_queries": [cluster["query"]],
        }
        store.db.execute(
            "INSERT OR IGNORE INTO searches(id,topic,family,payload) VALUES (?,?,?,?)",
            (ident("search", topic, payload), topic, "followup", dumps(payload)),
        )
    # Stored after promotion so the table shows the queue as the next run will see it.
    followups.record(store.db, followups.rank(store.db, topic), now())
    store.attempt(
        "expand_followups",
        topic,
        "succeeded",
        metadata={"version": followups.VERSION, "promoted": [c["query"] for c in chosen], **followups.summary(ranking)},
    )
    store.db.commit()
    print(f"{topic}: prepared {len(chosen)} follow-up searches")
    return chosen


def preview_followups(root, topic, limit=25):
    """Read-only: the next follow-ups a promotion would take, and how the queue divides."""
    from . import followups
    from .triage import CatalogReader

    reader = CatalogReader(root)
    try:
        return followups.preview(reader.db, topic, limit)
    finally:
        reader.db.close()


def main():
    import argparse
    from .core import ROOT

    p = argparse.ArgumentParser()
    p.add_argument("mode", choices=["links", "followups", "preview"])
    p.add_argument("--topic", required=True)
    p.add_argument("--limit", type=int, default=100)
    p.add_argument("--json", action="store_true", help="preview: print the full report as JSON")
    a = p.parse_args()
    if a.mode == "preview":
        # No writer lock, Store, DDL or topic loading: safe during a collection run.
        report = preview_followups(ROOT, a.topic, a.limit)
        if a.json:
            print(json.dumps(report, indent=1, ensure_ascii=False))
            return
        print(json.dumps({k: v for k, v in report.items() if k != "next"}, ensure_ascii=False))
        for c in report["next"]:
            print(
                f"{c['rank']:>5}  score {c['score']:>6.2f}  sources {c['sources']:>2}  similar {c['size']:>3}  {c['query']}"
            )
        return
    write(a)


@exclusive_writer
def write(a):
    from .core import Store

    s = Store()
    (follow_links if a.mode == "links" else expand_followups)(s, a.topic, a.limit)


if __name__ == "__main__":
    main()
