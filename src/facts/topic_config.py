"""Per-topic collection settings, read from a topic definition's ``collection`` block.

``collection`` configures the collector's own stages (link following, grouping,
categories). It is never sent to a model and is not part of extraction job identity:
``core.extraction_context`` strips it. Topics without a block get the generic defaults.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# Grammatical and reporting words that never distinguish one occurrence from another.
GENERIC_STOPWORDS = frozenset(
    "the a an and or of for to in on by with at from as is was were are be has have had that this it its his her their said says reported report according".split()
)
# Prefixes of verbs/nouns naming what happened; two titles naming different ones are
# not the same occurrence.
GENERIC_ACTIONS = (
    "announc",
    "approv",
    "reject",
    "deni",
    "propos",
    "publish",
    "releas",
    "award",
    "adopt",
    "increas",
    "decreas",
    "invest",
    "contract",
    "purchas",
    "acqui",
    "sold",
    "appoint",
    "lawsuit",
    "settlement",
    "payment",
)
# Domain suffixes whose linked pages are followed for any topic: public agencies,
# universities and intergovernmental bodies.
GENERIC_LINK_HOSTS = ("gov", "edu", "mil", "int")
GENERIC_LINK_EXTENSIONS = (".pdf", ".xlsx", ".csv", ".json")
# Words in a source's URL or title that mark a page kept up to date in place, which a new
# edition fetches again. An article or a dated report is not expected to change.
GENERIC_REFETCH_TERMS = ("tracker", "tracking", "timeline", "dashboard", "live updates", "running list")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @field_validator("*")
    @classmethod
    def _no_blank_entries(cls, value):
        # A blank suffix, extension or term would match every URL or title.
        if isinstance(value, str) and not value.strip():
            raise ValueError("must not be blank")
        if isinstance(value, list) and any(isinstance(v, str) and not v.strip(".").strip() for v in value):
            raise ValueError("entries must not be blank")
        return value


class Discovery(_Strict):
    # Domain suffixes ("gao.gov" covers www.gao.gov; "gov" covers every .gov host).
    # When given, the list replaces the generic one.
    link_hosts: list[str] | None = None
    link_extensions: list[str] | None = None


class Grouping(_Strict):
    # Words so common in this topic's titles that sharing them says nothing; added to
    # the generic stopwords.
    stopwords: list[str] = Field(default_factory=list)
    # Action prefixes for this topic; when given, the list replaces the generic one.
    actions: list[str] | None = None


class Category(_Strict):
    id: str
    terms: list[str] = Field(default_factory=list)


class Refetch(_Strict):
    """Which already captured sources a new edition (``facts.refresh``) fetches again.
    A source qualifies by any one of these."""

    urls: list[str] = Field(default_factory=list)  # exact source URLs
    hosts: list[str] = Field(default_factory=list)  # domain suffixes, as in ``discovery.link_hosts``
    families: list[str] = Field(default_factory=list)  # search families / import origins
    # Words in the URL or title; when given, the list replaces the generic one ([] turns it off).
    terms: list[str] | None = None


class Collection(_Strict):
    discovery: Discovery = Field(default_factory=Discovery)
    refetch: Refetch = Field(default_factory=Refetch)
    grouping: Grouping = Field(default_factory=Grouping)
    # Ordered: an observation's categories are listed in this order.
    categories: list[Category] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_category_ids(self):
        ids = [c.id for c in self.categories]
        if len(ids) != len(set(ids)):
            raise ValueError("category ids must be unique")
        # Unmatched observations are filed under ``other``; the semantic stage accepts
        # only listed ids, so a taxonomy must offer it.
        if ids and (ids[-1] != "other" or self.categories[-1].terms):
            raise ValueError("categories must end with an 'other' entry that has no terms")
        return self


@dataclass(frozen=True)
class GroupingRules:
    stopwords: frozenset
    actions: tuple


@dataclass(frozen=True)
class RefetchRules:
    urls: frozenset
    hosts: tuple
    families: frozenset
    terms: tuple

    def reason(self, url, title="", families=()):
        """Why a source is fetched again in a new edition, or None when it is left alone."""
        import re
        from urllib.parse import urlsplit

        if url in self.urls:
            return "listed_url"
        host = (urlsplit(url).hostname or "").lower().rstrip(".")
        for suffix in self.hosts:
            if host == suffix or host.endswith("." + suffix):
                return "host:" + suffix
        for family in sorted(families):
            if family in self.families:
                return "family:" + family
        words = " ".join(re.split(r"[^a-z0-9]+", f"{url} {title or ''}".casefold()))
        for term in self.terms:
            if f" {term} " in f" {words} ":
                return "term:" + term
        return None


@dataclass(frozen=True)
class TopicSettings:
    slug: str
    date_to: str | None
    link_hosts: tuple
    link_extensions: tuple
    grouping: GroupingRules
    taxonomy: dict
    refetch: RefetchRules = RefetchRules(frozenset(), (), frozenset(), GENERIC_REFETCH_TERMS)

    def follows(self, url):
        """Whether a linked URL is worth queueing as a source for this topic."""
        from urllib.parse import urlsplit

        parts = urlsplit(url)
        host = (parts.hostname or "").lower().rstrip(".")
        if any(host == suffix or host.endswith("." + suffix) for suffix in self.link_hosts):
            return True
        return parts.path.lower().endswith(self.link_extensions) or url.lower().endswith(self.link_extensions)


GENERIC_GROUPING = GroupingRules(GENERIC_STOPWORDS, GENERIC_ACTIONS)


def resolve(definition):
    """Effective settings for one topic definition (a parsed topic file or stored payload)."""
    block = definition.get("collection", {})
    if not isinstance(block, dict):  # an explicit null is a mistake, not an absent block
        raise ValueError("collection must be an object")
    config = Collection.model_validate(block)
    hosts = GENERIC_LINK_HOSTS if config.discovery.link_hosts is None else config.discovery.link_hosts
    extensions = (
        GENERIC_LINK_EXTENSIONS if config.discovery.link_extensions is None else config.discovery.link_extensions
    )
    actions = GENERIC_ACTIONS if config.grouping.actions is None else config.grouping.actions
    return TopicSettings(
        slug=definition.get("slug", ""),
        date_to=definition.get("date_to"),
        link_hosts=tuple(h.lower().strip(".") for h in hosts if h.strip(".")),
        link_extensions=tuple(e.lower() for e in extensions),
        grouping=GroupingRules(
            GENERIC_STOPWORDS | {w.casefold() for w in config.grouping.stopwords}, tuple(a.casefold() for a in actions)
        ),
        taxonomy={c.id: list(c.terms) for c in config.categories},
        refetch=RefetchRules(
            frozenset(_canonical(u) for u in config.refetch.urls),
            tuple(h.lower().strip(".") for h in config.refetch.hosts),
            frozenset(config.refetch.families),
            tuple(
                " ".join(t.casefold().split())
                for t in (GENERIC_REFETCH_TERMS if config.refetch.terms is None else config.refetch.terms)
            ),
        ),
    )


def _canonical(url):
    from .core import canonical_url

    return canonical_url(url)


def definition(store, slug):
    """A topic's definition: its file under ``topics/`` when present, else the stored payload.

    The file is authoritative so settings always match the checked-out definitions, even
    before a collector command has reloaded them into the catalog. Reads only. A
    ``<slug>.json`` that cannot be parsed is an error, never a reason to use older settings.
    """
    folder = Path(store.root) / "topics"
    direct = folder / f"{slug}.json"
    for path in ([direct] if direct.exists() else []) + sorted(folder.glob("*.json")):
        try:
            value = json.loads(path.read_text())
        except (OSError, ValueError) as error:
            if path == direct:
                raise ValueError(f"cannot read topic definition {path}: {error}") from error
            continue
        if path == direct and not (isinstance(value, dict) and value.get("slug")):
            raise ValueError(f"topic definition {path} must be an object with a slug")
        if isinstance(value, dict) and value.get("slug") == slug:
            return value
    row = store.db.execute("SELECT payload FROM topics WHERE id=?", (slug,)).fetchone()
    return json.loads(row[0]) if row else {"slug": slug}


def settings(store, slug):
    return resolve(definition(store, slug))


def cached_settings(store, slug):
    """Settings resolved once per store object (one organization run)."""
    cache = vars(store).get("_topic_settings")
    if cache is None:
        cache = vars(store)["_topic_settings"] = SettingsCache(store)
    return cache[slug]


class SettingsCache(dict):
    """``cache[slug]`` resolves a topic's settings once per run."""

    def __init__(self, store):
        super().__init__()
        self.store = store

    def __missing__(self, slug):
        self[slug] = value = settings(self.store, slug)
        return value
