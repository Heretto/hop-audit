"""Issue hunts: the survey, clusters and scores, the review with follow-ups, sampling, and the run mode."""

import json
import re
import uuid
from collections import Counter
from types import SimpleNamespace

import httpx
import pytest
import respx
from hop_core.agents import AiProviderRegistry, GenerationResponse

import analysis
import crawler
import hunt
import review
import runner
import sampling
from integrity import Candidate
from models import AuditRun, IntegrityFinding
from scope import Root
from tests.fake_site import BASE, serve
from tests.fake_site import page as html_page
from tests.test_integrity import FILLER, integrity_site
from tests.test_runs import add_run, execute, fast_retries, make_site  # noqa: F401

EN = Root(uuid.uuid4(), "US English", BASE, "en", True)
DE = Root(uuid.uuid4(), "Deutsch", f"{BASE}de/", "de", False)
KEPT_30 = "Deleted files are kept for 30 days."
KEPT_90 = "Deleted files are kept for 90 days."
KEPT_DE = "Gelöschte Dateien werden 60 Tage aufbewahrt."


def page(path, text="", title="T", root=EN, links=(), content_hash=None):
    return SimpleNamespace(
        id=uuid.uuid4(),
        url=f"{root.url.rstrip('/')}/{path.strip('/')}",
        path=f"/{path.strip('/')}",
        title=title,
        help_center_id=root.id,
        content_hash=content_hash or uuid.uuid4().hex,
        content={"text": text, "links": [{"url": u, "text": "x"} for u in links]},
    )


# ── Survey ───────────────────────────────────────────────────────────────────


def test_facts_name_what_a_number_measures():
    found = hunt.facts(f"{KEPT_30} Plans cost $1,200 per year. It takes 5 minutes.")
    kept, price = found[0], found[-1]
    assert kept.kind == "time" and kept.value == 30 * 86400 and kept.key == frozenset({"delet", "file", "kept"})
    assert kept.sentence == KEPT_30
    assert price.kind == "money:$" and price.value == 1200 and price.key == frozenset({"plan", "cost"})
    assert len(found) == 2  # "takes 5 minutes" says too little about what it measures


def test_units_are_compared_in_one_base():
    day, hours = hunt.facts("Session tokens expire after 1 day."), hunt.facts("Session tokens expire after 24 hours.")
    assert day[0].value == hours[0].value and day[0].key == hours[0].key


def test_numbers_and_inbound_links():
    assert hunt.numbers("Use port 8,080 or 443; port 443.") == Counter({8080.0: 1, 443.0: 2})
    a = page("a", links=[f"{BASE}b#top", f"{BASE}b"])
    assert hunt.inbound([a])[f"{BASE}b"] == 2


# ── Clusters ─────────────────────────────────────────────────────────────────


def test_value_clusters_need_different_values_on_different_pages():
    a, b, c = page("a", KEPT_30), page("b", KEPT_90), page("c", KEPT_30)
    same = page("d", f"{KEPT_30} {KEPT_90}")
    [cluster] = hunt.value_clusters([a, b, c], Counter({c.url: 5}))
    assert cluster.kind == "values" and cluster.likelihood == 1.0
    assert cluster.pages[:2] == [c, b]  # one page per value, the most linked-to first
    assert "2 different values for the same thing on 3 pages" in cluster.signal and KEPT_90 in cluster.signal
    assert hunt.value_clusters([a, c], Counter()) == []  # one value
    assert hunt.value_clusters([same], Counter()) == []  # one page


def test_similar_clusters_skip_identical_copies():
    a, b = page("a", title="Reset a password"), page("b", title="Reset your password")
    [cluster] = hunt.similar_clusters([[a, b]], Counter())
    assert cluster.kind == "similar" and "2 pages cover the same topic" in cluster.signal
    twins = [page("x", content_hash="h"), page("y", content_hash="h")]
    assert hunt.similar_clusters([twins], Counter()) == []


def test_translation_clusters_compare_numbers():
    en, de = page("a", KEPT_30), page("a", KEPT_DE, root=DE)
    [cluster] = hunt.translation_clusters([(en, de)])
    assert cluster.pages == [en, de] and "only in the original 30; only in the translation 60" in cluster.signal
    assert hunt.translation_clusters([(en, page("a", "Dateien bleiben 30 Tage.", root=DE))]) == []


def test_flagged_clusters_find_dated_promises_and_risky_instructions():
    dated = page("a", "Single sign-on will be available in Q3 2023 for every plan.")
    risky = page("b", "If the upload fails, run chmod -R 777 /var/app and try again.")
    fresh = page("c", "Single sign-on will be available in Q3 2026.")
    found = hunt.flagged_clusters([dated, risky, fresh], 2026)
    assert [(c.kind, c.pages[0].path) for c in found] == [("stale", "/a"), ("risky", "/b")]
    assert "Q3 2023" in found[0].signal and "chmod -R 777" in found[1].signal


def test_scores_rank_stakes_and_reach_and_drop_repeated_page_sets():
    a, b, c = page("a", title="Billing"), page("b"), page("c")
    plain = hunt.Cluster("similar", "Same topic: “Setup”", "pages about setup", [b, c], 0.6)
    stake = hunt.Cluster("similar", "Same topic: “Billing”", "pages about billing", [a, b], 0.6)
    again = hunt.Cluster("stale", "Dated", "x", [b, c], 0.4)
    de_b = page("b", root=DE)
    out = hunt.ranked([plain, stake, again], Counter({c.url: 7}), {b.id: [de_b]})
    assert [x.title for x in out] == ["Same topic: “Billing”", "Same topic: “Setup”"]
    assert out[0].score == pytest.approx(0.6 * 1.5 * 1.1)
    assert out[1].score == pytest.approx(0.6 * (1 + 0.15 * 3 + 0.1))
    assert out[0].related == [de_b]  # a translation of a cluster's page joins its follow-up


def test_comparisons_outside_one_scope_go_to_review():
    raw = [{"tier": "firm", "same_scope": False}, {"tier": "firm", "same_scope": True}, {"tier": "firm"}]
    out = hunt.scoped(raw)
    assert [x["tier"] for x in out] == ["review", "firm", "firm"] and out[0]["tier_reason"] == hunt.NOT_SAME_SCOPE


def test_a_follow_up_that_finds_more_pages_replaces_the_finding():
    q = lambda s: {"slug": s, "text": KEPT_30}  # noqa: E731
    hit = Candidate("C", "High", "Two retention periods", [q("a"), q("b")], "", "firm", "")
    other = Candidate("U", "Low", "Unrelated", [q("z")], "", "firm", "")
    found = [hit, other]
    hunt.adopt(found, [Candidate("C", "High", "Three retention periods", [q("a"), q("b"), q("c")], "", "firm", "")])
    hunt.adopt(found, [Candidate("C", "Low", "New", [q("y")], "", "firm", "")])
    assert [c.title for c in found] == ["Three retention periods", "Unrelated", "New"]


# ── Sampling ─────────────────────────────────────────────────────────────────


def target(path, root=EN, section=None):
    return crawler.Target(f"{root.url}{path}", root, section or "/" + path.split("/")[0])


def a_plan(targets):
    return crawler.Plan(targets, [EN, DE], {}, {}, {}, len(targets), True,
                        sections=Counter(t.section for t in targets))  # fmt: skip


def test_the_sample_takes_sections_in_turn_with_translations():
    targets = [target(f"billing/{i}") for i in range(5)] + [target(f"guides/{i}") for i in range(5)]
    targets += [target("billing/0", DE, "/billing"), target("misc/x")]
    picked = sampling.sample(targets, ["/billing", "/guides"], 5)
    assert [t.section for t in picked].count("/misc") == 0
    assert target("billing/0", DE, "/billing").url in {t.url for t in picked}  # came with its English page
    assert len(picked) == 5 and {t.section for t in picked} == {"/billing", "/guides"}
    assert len(sampling.sample(targets, ["/billing"], 100)) == 6  # a section runs out


def test_spread_reorders_evenly():
    assert sorted(sampling._spread(list(range(10)))) == list(range(10))
    assert set(sampling._spread(list(range(10)))[:3]) != {0, 1, 2}


def test_the_agents_sections_are_checked_and_the_heuristic_ranks_stakes():
    known = {"/billing", "/guides"}
    raw = {"sections": [{"section": "/billing", "why": "Prices"}, {"section": "/nope"}, {"section": "/billing"},
                        "bad", {"section": "/guides"}]}  # fmt: skip
    assert sampling.parse(raw, known) == [("/billing", "Prices"), ("/guides", "")]
    assert sampling.parse(None, known) == []
    plan = a_plan([target(f"guides/{i}") for i in range(9)] + [target("security/keys")])
    assert sampling.heuristic(plan) == ["/security", "/guides"]


def test_the_site_map_lists_sections_by_size_with_examples():
    text = sampling.site_map(a_plan([target("guides/a"), target("guides/b"), target("billing/a")]))
    assert text.splitlines()[0] == "Help centers: US English (en), Deutsch (de)"
    assert text.splitlines()[2].startswith("/guides (2 pages): ") and "guides/a" in text


# ── Runs ─────────────────────────────────────────────────────────────────────


class FakeHunter:
    """Plans a sample, and finds the retention contradiction (then a third page of it in a follow-up)."""

    def __init__(self):
        self.calls: list[str] = []

    async def __call__(self, api_key, model, request):
        prompt = request.user_prompt
        self.calls.append(prompt)
        if "Help centers:" in prompt:
            out = {"sections": [{"section": "/authoring", "why": "Overlapping topics."}]}
        else:
            blocks = dict(re.findall(r"### (P\d) · .*?\n(.*?)(?=\n### P|\Z)", prompt, re.S))
            quotes = [
                {"label": ref, "page": ref, "text": s}
                for s in (KEPT_30, KEPT_90, KEPT_DE)
                for ref, text in blocks.items()
                if s in text
            ]
            follow_up = "An earlier review" in prompt
            wanted = 3 if follow_up else 2
            out = []
            if "different values" in prompt or follow_up:
                if len(quotes) >= wanted:
                    out = [{"category": "C", "severity": "High", "title": f"{len(quotes)} retention periods",
                            "quotes": quotes, "why": "Customers can't plan.", "tier": "firm",
                            "same_scope": True}]  # fmt: skip
        return GenerationResponse(content=json.dumps(out), input_tokens=900, output_tokens=100)


@pytest.fixture
def mock():
    with respx.mock(assert_all_called=False) as m:
        yield m


@pytest.fixture
def hunter(monkeypatch):
    fake = FakeHunter()
    saved = AiProviderRegistry.get("anthropic")
    AiProviderRegistry.register("anthropic", fake)
    monkeypatch.setattr(review, "RETRY_DELAY", 0)
    yield fake
    if saved:
        AiProviderRegistry.register("anthropic", saved)


def serve_retention(mock):
    serve(
        mock,
        **{
            "authoring/a": httpx.Response(200, html=html_page("Topic A", f"{KEPT_30} {FILLER}")),
            "authoring/b": httpx.Response(200, html=html_page("Topic B", f"{KEPT_90} {FILLER}")),
            "de/authoring/a": httpx.Response(200, html=html_page("Thema A", f"{KEPT_DE} {FILLER}")),
        },
    )


def add_hunt(db, site, user, number=1, **config) -> AuditRun:
    sample = config.get("pages") == "sample"
    run = add_run(db, site, user, number=number, analyses=["content_integrity"], reuse_crawl=False, mode="hunt",
                  hunt={"config": {"clusters": 50, "pages": "crawl", "sample_size": 300, **config}})  # fmt: skip
    run.stages = runner.initial_stages(run.analyses, "hunt", sample)
    db.commit()
    return run


async def test_a_hunt_reviews_the_top_clusters_and_follows_up(client, user, db, mock, hunter):
    serve_retention(mock)
    site, _ = integrity_site(client, user)
    run = await execute(db, add_hunt(db, site, user))
    assert run.status == "completed", run.error
    assert [s["key"] for s in run.stages] == ["discover", "crawl", "survey", "content_integrity"]
    assert all(s["status"] == "done" for s in run.stages), run.stages

    clusters = run.hunt["clusters"]
    assert clusters[0]["kind"] == "values" and clusters[0]["status"] == "reviewed" and clusters[0]["findings"] == 1
    assert {c["kind"] for c in clusters} >= {"values", "translation"}  # the same-topic pair: the same two pages
    follow = next(c for c in clusters if c["follow_up"])
    assert follow["status"] == "reviewed" and {p["slug"] for p in follow["pages"]} == {
        "authoring/a", "authoring/b", "de/authoring/a"}  # fmt: skip
    assert sum("An earlier review" in c for c in hunter.calls) == 1

    [finding] = db.query(IntegrityFinding).filter(IntegrityFinding.run_id == run.id).all()
    assert finding.title == "3 retention periods" and finding.tier == "firm"  # the follow-up's, across languages
    assert finding.code == "C-01" and finding.locale == "US English, Deutsch"
    assert run.triage == {"status": "pending"}
    m = run.metrics
    assert m["hunt"]["findings"] == 1 and m["hunt"]["high"] == 1 and m["hunt"]["follow_ups"] == 1
    assert m["integrity"]["candidates"] == 1 and "score" not in m  # no site score from a hunt
    assert "from" in next(s for s in run.stages if s["key"] == "content_integrity")["detail"]


async def test_a_hunt_stops_at_its_goal_and_within_its_budget(client, user, db, mock, hunter):
    serve_retention(mock)
    site, _ = integrity_site(client, user)
    run = await execute(db, add_hunt(db, site, user, clusters=2, stop_after_high=1))
    assert run.status == "completed", run.error
    reviewed = [c for c in run.hunt["clusters"] if c["status"] == "reviewed"]
    assert len([c for c in reviewed if not c["follow_up"]]) <= 2
    assert "stopped early: 1 firm High findings" in run.hunt["stopped"]
    assert not any(c["follow_up"] for c in reviewed)  # the goal was met before the follow-up


async def test_a_hunt_without_an_agent_lists_the_clusters(client, user, db, mock):
    serve_retention(mock)
    site = make_site(client, user)
    run = await execute(db, add_hunt(db, site, user))
    assert run.status == "completed", run.error
    review_stage = next(s for s in run.stages if s["key"] == "content_integrity")
    assert review_stage["status"] == "skipped" and "Not reviewed" in review_stage["detail"]
    assert run.hunt["clusters"] and all(c["status"] == "pending" for c in run.hunt["clusters"])


async def test_sample_mode_lets_the_agent_choose_sections(client, user, db, mock, hunter):
    serve_retention(mock)
    site, _ = integrity_site(client, user)
    run = await execute(db, add_hunt(db, site, user, pages="sample", sample_size=2))
    assert run.status == "completed", run.error
    assert [s["key"] for s in run.stages][:3] == ["discover", "sample", "crawl"]
    assert run.hunt["sample"]["sections"] == [{"section": "/authoring", "why": "Overlapping topics.", "pages": 3}]
    assert run.hunt["sample"]["method"] == "Content Integrity Reviewer"
    assert run.page_count == 2  # authoring/a with its German version; no links followed
    assert "Help centers:" in hunter.calls[0]


async def test_sample_mode_falls_back_to_ranking_sections(client, user, db, mock, monkeypatch):
    serve_retention(mock)
    site = make_site(client, user)
    run = await execute(db, add_hunt(db, site, user, pages="sample", sample_size=2))
    assert run.status == "completed", run.error
    assert run.hunt["sample"]["method"] == "ranked by topic and size (no agent)"
    assert run.page_count == 2


async def test_hunts_are_not_compared_or_reused(client, user, db, mock, hunter):
    serve_retention(mock)
    site, _ = integrity_site(client, user)
    full = await execute(db, add_run(db, site, user, number=1, analyses=["readability"]))
    run = await execute(db, add_hunt(db, site, user, number=2))
    assert runner.last_completed(db, run.site_id).number == full.number
    later = add_run(db, site, user, number=3, analyses=["readability"])
    assert analysis.comparable_run(db, later).number == full.number


def test_start_and_analyze_rules_for_hunts(client, user, db, mock, monkeypatch):
    monkeypatch.setattr(runner, "start", lambda *a, **k: None)
    h = user["headers"]
    bare = make_site(client, user)
    r = client.post(f"/api/v1/sites/{bare['id']}/runs", json={"mode": "hunt"}, headers=h)
    assert r.status_code == 422 and "content integrity agent" in r.text

    site, _ = integrity_site(client, user)
    pages = {"mode": "hunt", "scope": {"mode": "pages", "pages": ["/a"]}}
    assert client.post(f"/api/v1/sites/{site['id']}/runs", json=pages, headers=h).status_code == 422
    body = {"mode": "hunt", "hunt": {"clusters": 20, "pages": "sample", "sample_size": 100}, "analyses": ["seo"]}
    r = client.post(f"/api/v1/sites/{site['id']}/runs", json=body, headers=h)
    assert r.status_code == 201, r.text
    run = r.json()
    assert run["mode"] == "hunt" and run["analyses"] == ["content_integrity"]
    assert run["hunt"]["config"] == {"clusters": 20, "pages": "sample", "sample_size": 100, "stop_after_high": None}
    assert [s["key"] for s in run["stages"]] == ["discover", "sample", "crawl", "survey", "content_integrity"]

    stored = db.get(AuditRun, uuid.UUID(run["id"]))
    stored.status = "completed"
    db.commit()
    r = client.post(f"/api/v1/runs/{run['id']}/analyze", headers=h)
    assert r.status_code == 409 and "start a new hunt" in r.text
