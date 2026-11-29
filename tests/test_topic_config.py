import json
from pathlib import Path

import pytest

from facts import core, discovery, topic_config
from facts.organize_fields import categories
from facts.organize_groups import compatible, tokens

TOPICS = Path(__file__).resolve().parents[1] / "topics"
ORIGINAL_TOPICS = ("trump-second-term", "us-federal-spending")

# Snapshot of the constants these stages hardcoded before topics carried their own
# settings. Cached grouping decisions and semantic jobs for the two original topics are
# keyed by inputs derived from them, so their effective values must never drift.
LEGACY_STOP = set(
    "the a an and or of for to in on by with at from as is was were are be has have had that this it its his her their said says reported report according trump donald president family us federal government million billion dollars".split()
)
LEGACY_ACTIONS = [
    "invest",
    "contract",
    "pardon",
    "lawsuit",
    "settlement",
    "deni",
    "purchas",
    "tariff",
    "announce",
    "dinner",
    "donat",
    "loan",
    "disclos",
    "appoint",
    "payment",
    "trade",
    "fundrais",
    "sold",
    "acqui",
]
LEGACY_HOSTS = [
    "reuters.com",
    "apnews.com",
    "nytimes.com",
    "washingtonpost.com",
    "propublica.org",
    "citizen.org",
    "citizensforethics.org",
    "gao.gov",
    "cbo.gov",
    "treasury.gov",
    "whitehouse.gov",
    "congress.gov",
    "house.gov",
    "senate.gov",
    "usaspending.gov",
]
LEGACY_CATEGORY_IDS = {
    "trump-second-term": [
        "crypto",
        "world-liberty",
        "trading",
        "business-deals",
        "access-payments",
        "contracts",
        "regulatory-actions",
        "disclosures",
        "appointments",
        "foreign-projects",
        "other",
    ],
    "us-federal-spending": [
        "social-security",
        "medicare",
        "medicaid",
        "health",
        "defense",
        "interest",
        "income-security",
        "veterans",
        "education",
        "transport",
        "energy-environment",
        "immigration",
        "foreign-aid",
        "agriculture",
        "justice-government",
        "tax-expenditures",
        "doge",
        "waste-fraud",
        "taxpayer-costs",
        "other",
    ],
}
# ident("taxonomy", <legacy FACETS[topic]>): the taxonomy is part of every semantic job's identity.
LEGACY_TAXONOMY_DIGEST = {
    "trump-second-term": "taxonomy_97fcc2ab9847a04bb79144d0",
    "us-federal-spending": "taxonomy_2e22c17a3ab5e0f297148837",
}
# context_identity digests of the topic files when extraction identity was introduced.
LEGACY_CONTEXT_DIGEST = {
    "trump-second-term": "extraction-context_c47b73f9d6beba2a47fd280e",
    "us-federal-spending": "extraction-context_32078738861aca7d5863cccc",
}


def load(slug):
    return json.loads((TOPICS / f"{slug}.json").read_text())


class FileStore:
    def __init__(self, root):
        self.root = root


def test_every_topic_file_has_valid_settings():
    for path in TOPICS.glob("*.json"):
        value = json.loads(path.read_text())
        assert path.stem == value["slug"]
        resolved = topic_config.resolve(value)
        assert resolved.link_hosts and resolved.grouping.actions
        if resolved.taxonomy:
            assert list(resolved.taxonomy)[-1] == "other"


@pytest.mark.parametrize("slug", ORIGINAL_TOPICS)
def test_original_topics_keep_their_exact_effective_settings(slug):
    resolved = topic_config.settings(FileStore(TOPICS.parent), slug)
    assert resolved.grouping.stopwords == LEGACY_STOP
    assert list(resolved.grouping.actions) == LEGACY_ACTIONS
    assert list(resolved.link_hosts) == LEGACY_HOSTS
    assert list(resolved.taxonomy) == LEGACY_CATEGORY_IDS[slug]
    assert core.ident("taxonomy", resolved.taxonomy) == LEGACY_TAXONOMY_DIGEST[slug]
    assert resolved.date_to == "2026-10-16"


@pytest.mark.parametrize("slug", ORIGINAL_TOPICS)
def test_collection_settings_reach_neither_prompt_nor_identity(slug):
    topic = load(slug)
    assert "collection" in topic
    context = core.extraction_context(topic)
    assert "collection" not in context and "searches" not in context
    digest, identity = core.context_identity(topic)
    assert "collection" not in identity
    assert digest == LEGACY_CONTEXT_DIGEST[slug]
    edited = {**topic, "collection": {"grouping": {"stopwords": ["other"]}}}
    assert core.context_identity(edited)[0] == digest
    # The request builder strips collector configuration itself, whatever the caller passes.
    sent = json.loads(core.extraction_body("text", edited)["messages"][1]["content"])["topic"]
    assert "collection" not in sent and "searches" not in sent
    assert core.extraction_body("text", edited) == core.extraction_body("text", core.extraction_context(topic))


def test_topics_without_settings_get_generic_defaults(tmp_path):
    store = core.Store(tmp_path)
    resolved = topic_config.settings(store, "unknown")
    assert resolved.grouping == topic_config.GENERIC_GROUPING
    assert "trump" not in resolved.grouping.stopwords and "federal" not in resolved.grouping.stopwords
    assert resolved.taxonomy == {} and categories(resolved.taxonomy, "anything") == ["other"]
    assert resolved.follows("https://www.eia.gov/electricity/data") and resolved.follows(
        "https://extension.psu.edu/wells"
    )
    assert resolved.follows("https://example.com/files/table.PDF") and resolved.follows("https://example.com/d.csv?x=1")
    assert not resolved.follows("https://www.reuters.com/world/story") and not resolved.follows(
        "https://notgov.example.com/gov"
    )


def test_settings_prefer_the_topic_file_and_fall_back_to_the_stored_payload(tmp_path):
    store = core.Store(tmp_path)
    stored = {"slug": "t", "date_to": "2027-01-31", "collection": {"discovery": {"link_hosts": ["stored.example"]}}}
    store.db.execute("INSERT INTO topics VALUES ('t',?)", (core.dumps(stored),))
    assert topic_config.settings(store, "t").link_hosts == ("stored.example",)
    (tmp_path / "topics").mkdir()
    (tmp_path / "topics/renamed.json").write_text(
        json.dumps({**stored, "collection": {"discovery": {"link_hosts": ["File.Example."]}}})
    )
    resolved = topic_config.settings(store, "t")
    assert resolved.link_hosts == ("file.example",) and resolved.date_to == "2027-01-31"
    assert resolved.follows("https://data.file.example/x") and not resolved.follows("https://notfile.example/x")


def test_an_unreadable_topic_file_is_an_error_not_a_fallback(tmp_path):
    store = core.Store(tmp_path)
    store.db.execute(
        "INSERT INTO topics VALUES ('t',?)",
        (core.dumps({"slug": "t", "collection": {"discovery": {"link_hosts": ["stored.example"]}}}),),
    )
    (tmp_path / "topics").mkdir()
    (tmp_path / "topics/t.json").write_text('{"slug": "t",}')
    (tmp_path / "topics/zz-other.json").write_text("not json")
    for broken in ('{"slug": "t",}', "null", "[]", '{"title": "no slug"}'):
        (tmp_path / "topics/t.json").write_text(broken)
        with pytest.raises(ValueError, match="t.json"):
            topic_config.settings(store, "t")
    (tmp_path / "topics/t.json").unlink()
    assert topic_config.settings(store, "t").link_hosts == ("stored.example",)


def test_malformed_settings_are_rejected_when_topics_load(tmp_path):
    (tmp_path / "topics").mkdir()
    (tmp_path / "topics/t.json").write_text(
        json.dumps({"slug": "t", "collection": {"grouping": {"stopword": ["typo"]}}})
    )
    store = core.Store(tmp_path)
    with pytest.raises(ValueError):
        store.load_topics()
    assert store.db.execute("SELECT count(*) FROM topics").fetchone()[0] == 0


@pytest.mark.parametrize(
    "block",
    [
        [],
        "gov",
        None,
        {"categories": [{"id": "duration", "terms": ["saidi"]}]},
        {"categories": [{"id": "other", "terms": []}, {"id": "duration", "terms": ["saidi"]}]},
        {"discovery": {"link_extensions": [""]}},
        {"discovery": {"link_hosts": ["."]}},
        {"grouping": {"actions": [" "]}},
        {"categories": [{"id": "a", "terms": ["x"]}, {"id": "a", "terms": ["y"]}, {"id": "other"}]},
        {"categories": [{"id": "a", "terms": [""]}, {"id": "other"}]},
    ],
)
def test_settings_that_would_silently_misbehave_are_rejected(block):
    with pytest.raises(ValueError):
        topic_config.resolve({"slug": "t", "collection": block})


def test_matching_ignores_case_in_configured_terms():
    resolved = topic_config.resolve(
        {
            "slug": "t",
            "collection": {
                "grouping": {"actions": ["Pardon"]},
                "categories": [{"id": "duration", "terms": ["SAIDI"]}, {"id": "other"}],
            },
        }
    )
    assert resolved.grouping.actions == ("pardon",)
    assert resolved.taxonomy == {"duration": ["SAIDI"], "other": []} and categories(
        resolved.taxonomy, "State saidi"
    ) == ["duration"]


def test_grouping_rules_come_from_the_topic():
    a = {"title": "Electric power outage duration for Maine utility customers"}
    b = {"title": "Electric power outage frequency for Ohio utility customers"}
    assert compatible(a, b)
    rules = topic_config.resolve(load("electric-reliability")).grouping
    assert not {"electric", "utility", "customers", "power"} & tokens(a, rules)
    assert not compatible(a, b, rules)
    legacy = topic_config.resolve(load("trump-second-term")).grouping
    pardon = {"title": "Acme founder received a pardon after the Acme filing"}
    dinner = {"title": "Acme founder attended a dinner after the Acme filing"}
    assert compatible(pardon, dinner) and not compatible(pardon, dinner, legacy)


def test_new_topics_have_their_own_categories():
    assert categories(
        topic_config.resolve(load("electric-reliability")).taxonomy, "State SAIDI excluding major event days"
    ) == ["duration", "major-events", "geography"]
    assert categories(topic_config.resolve(load("unpaid-care")).taxonomy, "ATUS eldercare providers by age group") == [
        "eldercare",
        "time-estimates",
        "demographics",
    ]
    water = topic_config.resolve(load("household-water")).taxonomy
    assert "self-supplied" in categories(water, "Population on private wells by county")
    # Terms match as word prefixes, so a short one must not be the start of a common word.
    assert categories(water, "Public supply withdrawals of 39 billion gallons per day, leading use") == [
        "public-supply",
        "use-estimates",
    ]
    assert categories(water, "Average monthly water bill and shutoffs") == ["affordability"]
    care = topic_config.resolve(load("unpaid-care")).taxonomy
    assert "demographics" not in categories(care, "Caregivers reporting mental strain")
    assert "demographics" not in categories(care, "Caregivers reported symptoms of mental strain")
    assert "demographics" in categories(care, "Men provided unpaid care") and "demographics" in categories(
        care, "Women provided unpaid care"
    )


def html_capture(store, topic, links):
    sid = store.source(topic, "https://example.com/page", "Page")
    body = (
        "<html><body>"
        + "".join(f'<a href="{url}">A sufficiently long anchor title</a>' for url in links)
        + "</body></html>"
    )
    store.capture(sid, "direct_http", body.encode(), "x" * 200, {"format": "html"})
    store.db.commit()


def followed(store, topic):
    return {
        r[0]
        for r in store.db.execute(
            "SELECT s.url FROM sources s JOIN topic_sources t ON t.source=s.id WHERE t.topic=? AND t.family='linked-document'",
            (topic,),
        )
    }


def test_link_following_uses_the_topic_hosts(tmp_path):
    (tmp_path / "topics").mkdir()
    (tmp_path / "topics/configured.json").write_text(
        json.dumps({"slug": "configured", "collection": {"discovery": {"link_hosts": ["nerc.com"]}}})
    )
    store = core.Store(tmp_path)
    links = [
        "https://www.nerc.com/pa/report",
        "https://www.eia.gov/electricity/annual",
        "https://www.reuters.com/business/energy/story",
        "https://example.org/data/table.xlsx",
        "https://www.nerc.com/login",
    ]
    for topic in ("configured", "generic"):
        html_capture(store, topic, links)
        discovery.follow_links.__wrapped__(store, topic, 50)
    assert followed(store, "configured") == {"https://www.nerc.com/pa/report", "https://example.org/data/table.xlsx"}
    assert followed(store, "generic") == {
        "https://www.eia.gov/electricity/annual",
        "https://example.org/data/table.xlsx",
    }


def test_followup_objective_uses_the_topic_cutoff(tmp_path):
    store = core.Store(tmp_path)
    for slug, cutoff in (("dated", "2027-03-31"), ("open", None), ("trump-second-term", "2026-10-16")):
        store.db.execute("INSERT INTO topics VALUES (?,?)", (slug, core.dumps({"slug": slug, "date_to": cutoff})))
        store.db.execute("INSERT INTO followups VALUES (?,?,?)", (slug, "GAO audit", "origin"))
        discovery.expand_followups.__wrapped__(store, slug, 5)
    objective = {r[0]: json.loads(r[1])["objective"] for r in store.db.execute("SELECT topic,payload FROM searches")}
    assert objective["dated"].endswith("for dated: GAO audit. Evidence cutoff 2027-03-31.")
    assert objective["open"].endswith("for open: GAO audit.")
    # Unchanged text keeps the IDs of follow-up searches promoted before this setting existed.
    legacy = {
        "family": "followup",
        "objective": "Collect concrete original sources, itemized examples and datasets for trump-second-term: GAO audit. Evidence cutoff 2026-10-16.",
        "search_queries": ["GAO audit"],
    }
    assert store.db.execute("SELECT id FROM searches WHERE topic='trump-second-term'").fetchone()[0] == core.ident(
        "search", "trump-second-term", legacy
    )


def test_organize_rejects_invalid_settings_before_any_work(tmp_path):
    from facts import organize

    (tmp_path / "topics").mkdir()
    (tmp_path / "topics/t.json").write_text(
        json.dumps({"slug": "t", "collection": {"categories": [{"id": "duration", "terms": ["saidi"]}]}})
    )
    store = core.Store(tmp_path)
    store.db.execute("INSERT INTO topics VALUES ('t',?)", (core.dumps({"slug": "t"}),))
    store.db.commit()
    store.db.close()
    with pytest.raises(ValueError, match="other"):
        organize.organize(tmp_path, "t", use_llm=False)
    assert not (tmp_path / "storage/backups").exists()
