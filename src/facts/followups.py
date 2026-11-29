"""Rank the follow-up queue: which model-suggested queries are worth a search.

Extraction suggests a few queries per chunk, so the queue grows by thousands of rows
that are mostly near-duplicates, questions only the source chunk could answer, or leads
a saved search or cataloged source already covers. ``rank`` is deterministic and reads
only; nothing is deleted. ``discovery followups`` promotes from the top and records
every row's disposition in ``followup_rankings``.
"""

from __future__ import annotations

import json
import math
import re
from collections import defaultdict

from .topic_config import GENERIC_STOPWORDS

VERSION = "followup-rank-v1"
# Near-duplicates: rarity-weighted share of the lighter query's words found in the other.
DUPLICATE_OVERLAP = 0.8
SEARCHED_OVERLAP = 0.8
CATALOGED_OVERLAP = 0.85
# A promotion batch takes at most this many queries suggested by the same source, so
# one long document cannot fill it.
PER_SOURCE = 2
# A batch also skips a query that shares a document identifier or this share of its
# words with one already taken: a second question about the same report waits for the
# next batch, by which time the first search may have answered it.
BATCH_OVERLAP = 0.5

DISPOSITIONS = (
    "candidate",
    "duplicate",
    "needs_source_context",
    "restates_topic",
    "already_searched",
    "cataloged_source",
)
# Share of a query's words that are the topic's own title/request words (periods and
# numbers aside) at which it only asks the topic's question again.
RESTATES_TOPIC = 0.6

# Request phrasing that says nothing about the subject.
FILLER = GENERIC_STOPWORDS | set(
    """find search identify obtain retrieve locate look get determine clarify confirm verify check
recover collect fetch provide list show need what which who whom whose when where why how much many do does did can could
would should if whether any all each other also more such about regarding concerning into than then there these those
details detail detailed information info full complete exact specific text contents content named referenced mentioned
related including include e g i etc vs via per not no""".split()
)

# The query points at the chunk it came from ("this table", "the truncated sentence",
# "blank in the excerpt"). A web search cannot resolve that; re-reading the source can.
SOURCE_CONTEXT = re.compile(
    r"""
    \b(?:truncat\w*|cut[ -]off|garbled|illegible|unreadable|redacted\ in)\b
  | \b(?:supplied|provided|given|present|current|above|preceding|following|previous|next)\ (?:text|fragment|chunk|excerpt|snippet|passage|page|pages|section|table|schedule)\b
  | \b(?:this|the)\ (?:excerpt|fragment|chunk|snippet|passage|supplied|source\ text)\b
  | \b(?:in|from|of|on)\ this\ (?:table|document|filing|report|schedule|page|form|submission|chart|article|list|section|account|letter|memo|release|statement|story|post|dataset|file)\b
  | \bthis\ [\w-]+(?:\ [\w-]+){0,3}\ (?:table|schedule|filing|document|excerpt)\ (?:is|was|are|were|comes|came)\b
  | \b(?:blank|missing|omitted|absent|incomplete|unlabeled|unlabelled|unclear)\ (?:in\ the\ |from\ the\ )?(?:label|labels|value|values|row|rows|column|columns|cell|cells|text|portion|header|headers|heading|sentence|table|figure|figures|excerpt)\b
  | \b(?:source|supplied)\ chunk\b | \bshown\ as\ blank\b | \bcolumn\ alignment\b | \bcomplete\ headline\b
  | \b(?:rest|remainder|continuation|beginning|start|end)\ of\ (?:the|this)\ (?:sentence|table|article|document|page|paragraph|list|schedule|fragment|excerpt)\b
  | \bfootnotes?\ [a-z0-9]\b
  | \bthis\ (?:[\w'-]+\ ){0,5}(?:account|heading|table|schedule|chart|list|section|program|entry|line|row|figure|form|filing|document|chunk|source|disclosure|report|statement)\b
  | \b(?:full|complete|source|original|underlying)\ (?:source\ )?(?:document|filing)\b | \bin\ (?:the\ )?source\b
  | \bthese\ (?:pages|rows|lines|entries|transactions|figures|columns|items|tables|accounts|values)\b
  | \b(?:confirm|clarify|verify|determine|identify)\ (?:the\ )?(?:units?|scale|fiscal\ years?|columns?)\b
  | \b(?:numeric|unlabeled|unlabelled)\ columns\b | \bin\ the\ table\b
  | \bpages?\ \d+ | \bno\ (?:content|line-item|relevant|topic)\b
""",
    re.I | re.X,
)
# Cell lookups in a schedule ("line 3050", "codes 3010 and 3020", "object class 21.0").
TABLE_CELL = re.compile(
    r"\b(?:lines?|line\ items?|codes?|rows?|columns?|items?|entry|entries|transactions?|accounts?|object\ class(?:es)?|object\ classification\ lines?)\ \(?\#?\d[\d.]*\b",
    re.I | re.X,
)

DOCUMENT_WORDS = re.compile(
    r"\b(?:reports?|datasets?|databases?|data\ sets?|tables?|appendix|appendices|letters?|memos?|memorandum|filings?|forms?|testimony|transcripts?|audits?|rules?|orders?|bills?|acts?|statutes?|justifications?|publications?|stud(?:y|ies)|surveys?|spreadsheets?|workbooks?|outlook|baseline|scorecards?|estimates?|disclosures?|complaints?|indictments?|contracts?|dockets?|rulings?|opinions?|registers?|registry|statements?|releases?|dashboards?|series|bulletins?)\b",
    re.I,
)
IDENTIFIER = re.compile(
    r"""
    \b[A-Z]{2,6}-\d{2,4}-\d{2,6}[A-Z]*\b            # GAO-25-107743
  | \bH\.?\ ?R\.?\ ?\d+\b | \bS\.\ ?\d{2,5}\b | \bP(?:ublic|ub)?\.?\ ?L(?:aw)?\.?\ ?\d+[-–]\d+\b
  | \b(?:Form|Schedule|Table|Exhibit|Release|Circular|Order|Publication|Report|Docket|Case)\ (?:No\.?\ )?[A-Z]?-?\d[\w.-]*\b
  | \b\d{3}-\d{4}(?:-\d)?\b                          # Treasury account 097-0803
  | \b\d+\ (?:U\.S\.C\.|CFR|F\.R\.|Fed\.\ Reg\.)\ ?§?\ ?\d+ | \bsec(?:tion|s)?\.?\ \d+[A-Za-z]?\b
  | \bExecutive\ Order\ \d+\b | \bNo\.\ ?\d[\w-]+\b | https?://\S+
""",
    re.X,
)
ACRONYM = re.compile(r"\b[A-Z][A-Z&]{1,6}\b")
GENERIC_ACRONYMS = {"US", "USA", "FY", "CEO", "II", "III", "IV", "PDF", "USD"}
PROPER = re.compile(r"(?<![.?!:]\s)(?<!^)\b[A-Z][a-z]+(?:\s+(?:of|the|and|for|on)\s+[A-Z][a-z]+|\s+[A-Z][a-z]+)+")
PERIOD = re.compile(r"\b(?:(?:19|20)\d{2}|FY\ ?\d{2,4}|Q[1-4])\b")
PERIOD_WORD = re.compile(r"(?:fy)?\d[\d.\-/]*|fy")
QUESTION = re.compile(r"^\s*(?:what|which|who|whom|when|where|why|how|is|are|was|were|did|does|do|can)\b|\?\s*$", re.I)


def words(text):
    """Distinguishing words of a query or title: case-folded, without request phrasing."""
    found = re.findall(r"[^\W_]+(?:[.\-/][^\W_]+)*", text.casefold().replace("’", "'").replace("'s ", " "))
    # Plurals fold together so "estimates by economists" repeats "economist estimate".
    found = (
        w[:-3] + "y"
        if len(w) > 4 and w.endswith("ies")
        else w[:-1]
        if len(w) > 3 and w.endswith("s") and not w.endswith("ss")
        else w
        for w in found
    )
    return frozenset(w for w in found if w not in FILLER and (len(w) > 1 or w.isdigit()))


class _Weights:
    """Word weights from how rarely each word occurs in a topic's queue.

    Queries about different agencies share most of their words ("NIH budget
    justification FY 2027" / "CDC budget justification FY 2027"); the rare word is the
    lead. Weighting by rarity keeps those apart and still joins rewordings.
    """

    def __init__(self, word_sets):
        self.total = len(word_sets) + 1
        self.count = defaultdict(int)
        for tokens in word_sets:
            for token in tokens:
                self.count[token] += 1
        self.default = math.log(self.total) + 0.1
        self.weight = {t: math.log(self.total / n) + 0.1 for t, n in self.count.items()}

    def of(self, tokens):
        weight, default = self.weight, self.default
        return sum(weight.get(t, default) for t in tokens)

    def overlap(self, a, b):
        """Weight of the shared words as a share of the lighter query."""
        return self.of(a & b) / min(self.of(a), self.of(b)) if a and b else 0.0

    def near_duplicate(self, a, b):
        # Similar length as well as shared words: a short query inside a long one is
        # a narrower lead, not a duplicate.
        return self.overlap(a, b) if min(len(a), len(b)) / max(len(a), len(b)) >= 0.6 else 0.0

    def same_search(self, a, b):
        return self.overlap(a, b) if min(len(a), len(b)) >= 3 else float(a == b)

    def contained(self, tokens, title):
        return self.of(tokens & title) / self.of(tokens) if len(tokens) >= 4 else 0.0


def specificity(query):
    """How concretely a query names a findable document; (score, reasons)."""
    reasons = {}
    if DOCUMENT_WORDS.search(query):
        reasons["document_type"] = 1
    if IDENTIFIER.search(query):
        reasons["identifier"] = 2
    names = {m.group() for m in ACRONYM.finditer(query)} - GENERIC_ACRONYMS | {
        m.group() for m in PROPER.finditer(query)
    }
    if names:
        reasons["named"] = min(2, len(names))
    if PERIOD.search(query):
        reasons["period"] = 1
    if QUESTION.search(query):
        reasons["question"] = -1
    size = len(words(query))
    if size < 3 or len(query) > 240:
        reasons["length"] = -1
    return sum(reasons.values()), reasons


class _Index:
    """Word → entries, for finding every stored word set that could reach a threshold.

    A match keeps at least ``threshold`` of the lighter side's weight, so it shares one
    of that side's "key words": its heaviest words, taken until what is left weighs
    less than the threshold allows to be missing. Looking up the query's key words
    among all stored words, and all of its words among the stored key words, therefore
    finds every match without walking the long lists of common words.
    """

    def __init__(self, weights, threshold, either=True):
        self.weights, self.threshold, self.either = weights, threshold, either
        self.postings, self.keyed, self.entries = defaultdict(list), defaultdict(list), []

    def key_words(self, tokens):
        weight, default = self.weights.weight, self.weights.default
        ordered = sorted(((weight.get(t, default), t) for t in tokens), key=lambda x: (-x[0], x[1]))
        # The margin covers rounding in the running sum below, however long the query.
        spare = (1 - self.threshold) * sum(w for w, _ in ordered) * (1 + 1e-9) + 1e-9
        taken, held = [], 0.0
        for w, token in ordered:
            taken.append(token)
            held += w
            if held > spare:
                break
        return taken

    def add(self, key, tokens):
        if not tokens:
            return
        position = len(self.entries)
        self.entries.append((key, tokens))
        for token in tokens:
            self.postings[token].append(position)
        if self.either:
            for token in self.key_words(tokens):
                self.keyed[token].append(position)

    def best(self, tokens, measure):
        """Best entry scoring at least the threshold; the earliest added wins a tie.

        ``either=False`` is for measures relative to the query alone (a title that
        contains it), where the stored side's key words are not needed.
        """
        positions = set()
        for token in self.key_words(tokens):
            positions.update(self.postings.get(token, ()))
        if self.either:
            for token in tokens:
                positions.update(self.keyed.get(token, ()))
        best = (0.0, None)
        for position in sorted(positions):
            key, other = self.entries[position]
            score = measure(tokens, other)
            if score >= self.threshold and score > best[0]:
                best = (score, key)
        return best


def rank(db, topic):
    """Every follow-up of a topic with its cluster, disposition and score, best first.

    Reads only. Returns ``{"rows": [...], "clusters": [...]}``; ``clusters`` holds one
    entry per group of near-duplicate queries, ordered for promotion, and ``rows`` one
    entry per stored follow-up.
    """
    stored = db.execute(
        """SELECT f.rowid, f.query, f.origin, c.source FROM followups f
        LEFT JOIN extraction_jobs j ON j.id=f.origin LEFT JOIN captures c ON c.id=j.capture
        WHERE f.topic=? ORDER BY f.rowid""",
        (topic,),
    ).fetchall()
    rows = [
        {"rowid": r[0], "query": r[1], "origin_source": r[3] or r[2] or f"row:{r[0]}", "words": words(r[1])}
        for r in stored
    ]

    weights = _Weights([row["words"] for row in rows])
    # Near-duplicate clusters. Each query joins the cluster whose first query it repeats
    # most closely (the earliest on a tie), or starts one: comparing with that anchor
    # only keeps a chain of pairwise-similar queries from merging unrelated leads.
    exact, anchors, members = {}, _Index(weights, DUPLICATE_OVERLAP), defaultdict(list)
    for i, row in enumerate(rows):
        key = row["words"] or frozenset([row["query"].casefold()])
        if key not in exact:
            _, anchor = anchors.best(row["words"], weights.near_duplicate) if len(row["words"]) >= 3 else (0, None)
            exact[key] = i if anchor is None else anchor
            if anchor is None and len(row["words"]) >= 3:
                anchors.add(i, row["words"])
        members[exact[key]].append(i)

    row = db.execute("SELECT payload FROM topics WHERE id=?", (topic,)).fetchone()
    definition = json.loads(row[0]) if row else {}
    vocabulary = words(f"{definition.get('title', '')} {definition.get('request', '')}")
    # Ordered, so equal matches always cite the same search or source.
    searched = _Index(weights, SEARCHED_OVERLAP)
    for sid, family, query in db.execute(
        "SELECT s.id, s.family, q.value FROM searches s, json_each(s.payload,'$.search_queries') q WHERE s.topic=? ORDER BY s.id, q.key",
        (topic,),
    ):
        if isinstance(query, str):
            searched.add((sid, family, query), words(query))
    cataloged = _Index(weights, CATALOGED_OVERLAP, either=False)
    for sid, title in db.execute(
        "SELECT s.id, s.title FROM sources s JOIN topic_sources t ON t.source=s.id WHERE t.topic=? AND s.title!='' GROUP BY s.id ORDER BY s.id",
        (topic,),
    ):
        cataloged.add(sid, words(title))

    clusters = []
    for anchor, indexes in members.items():
        scored = sorted(
            ((specificity(rows[i]["query"]), i) for i in indexes),
            key=lambda x: (-x[0][0], len(rows[x[1]]["query"]), x[1]),
        )
        (points, reasons), lead = scored[0]
        sources = sorted({rows[i]["origin_source"] for i in indexes})
        disposition, evidence = "candidate", {}
        for i in indexes:
            query, tokens = rows[i]["query"], rows[i]["words"]
            score, hit = searched.best(tokens, weights.same_search)
            if hit:
                disposition, evidence = (
                    "already_searched",
                    {
                        "search_id": hit[0],
                        "family": hit[1],
                        "search_query": hit[2],
                        "overlap": round(score, 2),
                        "followup": query,
                    },
                )
                break
        if disposition == "candidate":
            context = SOURCE_CONTEXT.search(rows[lead]["query"]) or TABLE_CELL.search(rows[lead]["query"])
            # A representative was chosen for specificity; the cluster needs context
            # only when even that query points back into its chunk.
            if context:
                disposition, evidence = "needs_source_context", {"matched": context.group().strip()}
        if disposition == "candidate" and not rows[lead]["words"]:
            # Only request phrasing ("Find more details", an empty string): nothing to
            # search for beyond the topic, and no words a saved search could match, so
            # as a candidate it would be promoted again on every run.
            disposition, evidence = "restates_topic", {"topic_word_share": 1.0, "subject_words": 0}
        if disposition == "candidate" and vocabulary:
            subject = {w for w in rows[lead]["words"] if not PERIOD_WORD.fullmatch(w)}
            share = len(subject & vocabulary) / len(subject) if subject else 0.0
            if share >= RESTATES_TOPIC:
                disposition, evidence = "restates_topic", {"topic_word_share": round(share, 2)}
        if disposition == "candidate":
            score, hit = cataloged.best(rows[lead]["words"], weights.contained)
            if hit:
                disposition, evidence = "cataloged_source", {"source_id": hit, "overlap": round(score, 2)}
        # Independent suggestions outweigh wording: two sources → +2, four → +4.
        value = round(2 * math.log2(len(sources)) + points, 3)
        clusters.append(
            {
                "cluster": f"{topic}:{rows[anchor]['rowid']}",
                "query": rows[lead]["query"],
                "rowid": rows[lead]["rowid"],
                "disposition": disposition,
                "score": value,
                "sources": len(sources),
                "size": len(indexes),
                "specificity": reasons,
                "evidence": evidence,
                "origin_sources": sources,
                "members": indexes,
                "lead": lead,
                "words": rows[lead]["words"],
                "identifiers": frozenset(m.group().casefold() for m in IDENTIFIER.finditer(rows[lead]["query"])),
            }
        )
    clusters.sort(key=lambda c: (c["disposition"] != "candidate", -c["score"], -c["sources"], -c["size"], c["rowid"]))
    position = 0
    for cluster in clusters:
        cluster["rank"] = None
        if cluster["disposition"] == "candidate":
            position += 1
            cluster["rank"] = position
    output = []
    for cluster in clusters:
        for i in cluster["members"]:
            representative = i == cluster["lead"]
            output.append(
                {
                    "rowid": rows[i]["rowid"],
                    "query": rows[i]["query"],
                    "cluster": cluster["cluster"],
                    "disposition": cluster["disposition"]
                    if representative or cluster["disposition"] != "candidate"
                    else "duplicate",
                    "representative": representative,
                    "score": cluster["score"],
                    "rank": cluster["rank"] if representative else None,
                    "evidence": {
                        **cluster["evidence"],
                        "sources": cluster["sources"],
                        "cluster_size": cluster["size"],
                        "specificity": cluster["specificity"],
                        "representative_query": cluster["query"],
                    },
                }
            )
    for cluster in clusters:
        del cluster["members"], cluster["lead"]
    return {"topic": topic, "version": VERSION, "rows": output, "clusters": clusters}


def select(clusters, limit, per_source=PER_SOURCE):
    """The next ``limit`` candidates: distinct subjects, at most ``per_source`` per suggesting source.

    Candidates held back by those two limits fill the batch, in rank order, only when
    nothing else is left.
    """
    used, chosen, held = defaultdict(int), [], []
    for cluster in clusters:
        if len(chosen) >= limit:
            break
        if cluster["disposition"] != "candidate":
            continue
        tokens = cluster["words"]
        # A lead suggested by several sources is limited only when all of them are spent.
        spent = all(used[s] >= per_source for s in cluster["origin_sources"])
        repeats = any(
            cluster["identifiers"] & other["identifiers"]
            or (
                min(len(tokens), len(other["words"])) >= 3
                and len(tokens & other["words"]) / min(len(tokens), len(other["words"])) >= BATCH_OVERLAP
            )
            for other in chosen
        )
        if spent or repeats:
            held.append(cluster)
            continue
        for source in cluster["origin_sources"]:
            used[source] += 1
        chosen.append(cluster)
    return chosen + held[: max(0, limit - len(chosen))]


def summary(ranking):
    counts = defaultdict(int)
    for row in ranking["rows"]:
        counts[row["disposition"]] += 1
    return {
        "topic": ranking["topic"],
        "version": ranking["version"],
        "followups": len(ranking["rows"]),
        "clusters": len(ranking["clusters"]),
        "rows_by_disposition": dict(sorted(counts.items())),
        "candidate_clusters": sum(c["disposition"] == "candidate" for c in ranking["clusters"]),
    }


def preview(db, topic, limit=25):
    """What the next promotion would take, without writing anything."""
    ranking = rank(db, topic)
    return {
        **summary(ranking),
        "next": [
            {k: c[k] for k in ("rank", "score", "sources", "size", "query", "specificity")}
            for c in select(ranking["clusters"], limit)
        ],
    }


def record(db, ranking, updated):
    """Store each follow-up's disposition beside the queue. The queue itself is not edited."""
    from .core import dumps

    db.execute("""CREATE TABLE IF NOT EXISTS followup_rankings (
        topic TEXT NOT NULL, query TEXT NOT NULL, cluster TEXT NOT NULL, representative INTEGER NOT NULL,
        disposition TEXT NOT NULL, score REAL NOT NULL, rank INTEGER, evidence TEXT NOT NULL,
        version TEXT NOT NULL, updated TEXT NOT NULL, PRIMARY KEY(topic,query))""")
    db.execute("DELETE FROM followup_rankings WHERE topic=?", (ranking["topic"],))
    db.executemany(
        "INSERT INTO followup_rankings VALUES (?,?,?,?,?,?,?,?,?,?)",
        [
            (
                ranking["topic"],
                r["query"],
                r["cluster"],
                int(r["representative"]),
                r["disposition"],
                r["score"],
                r["rank"],
                dumps(r["evidence"]),
                ranking["version"],
                updated,
            )
            for r in ranking["rows"]
        ],
    )
