"""Issue hunts in sample mode: read part of the site, chosen where problems
are likely, instead of all of it.

The Content Integrity Reviewer is shown the site's map from discovery (each
help center's sections, how many pages each has, and example page paths, or
titles when Zendesk's API listed them) and predicts the sections most likely
to hold contradictions and other serious problems. Without the agent, or when
its answer is unusable, sections are ranked by what's at stake in their names
and by size. The sample takes pages from the chosen sections in turn, spread
across each section, with their translations in the other help centers.
"""

import dataclasses
from collections import Counter, defaultdict

import crawler
import hunt
import review
from analysis import record_stats
from models import AuditRun
from schemas.site import CrawlRules
from scope import relative_path

SECTIONS_SHOWN = 150  # the largest, when a site has more
EXAMPLES = 8  # page paths or titles per section
MAX_PICKS = 12
SPREAD = 0.6180339887  # golden ratio: evenly spread picks in any order

TASK = (
    "You're planning an issue hunt on a help center: a search for its most serious content problems, above "
    "all contradictions, and also outdated content, instructions that can't work and risky advice. Only a "
    "sample of pages will be read, so pick the sections where such problems are most likely and would matter "
    "most to customers: the same task or product documented in several places, versioned or per-product "
    "copies, pricing, billing, limits, security, data retention, account and administration, getting started, "
    "and release notes. Pass over sections that hold little customers act on (legal boilerplate, archives, "
    "marketing). Pick up to {picks} sections, best first, using the section names exactly as listed."
)
ANSWER = (
    "Answer with one JSON object and nothing else:\n"
    '{"sections": [{"section": "/billing", "why": "one sentence on what problems it likely holds"}]}'
)


def site_map(plan: crawler.Plan) -> str:
    """The help centers and their sections, with example pages, as the agent reads them."""
    by_section: dict[str, list[crawler.Target]] = defaultdict(list)
    for t in plan.targets:
        if t.depth > 0:
            by_section[t.section].append(t)
    lines = [f"Help centers: {', '.join(f'{r.name} ({r.language})' for r in plan.roots)}", ""]
    for section, targets in sorted(by_section.items(), key=lambda kv: -len(kv[1]))[:SECTIONS_SHOWN]:
        examples = list(dict.fromkeys(t.article.title if t.article else relative_path(t.url, t.root)
                                      for t in _spread(targets)))[:EXAMPLES]  # fmt: skip
        lines.append(f"{section} ({len(targets):,} pages): " + "; ".join(examples))
    if len(by_section) > SECTIONS_SHOWN:
        lines.append(f"(and {len(by_section) - SECTIONS_SHOWN:,} smaller sections)")
    return "\n".join(lines)


def heuristic(plan: crawler.Plan, picks: int = MAX_PICKS) -> list[str]:
    """Sections ranked without an agent: what's at stake in their names and pages, then size."""
    at_stake: Counter = Counter()
    for t in plan.targets:
        if t.depth > 0 and hunt.STAKES.search(f"{t.section} {t.url} {t.article.title if t.article else ''}"):
            at_stake[t.section] += 1
    sizes = plan.sections

    def rank(section: str) -> tuple[float, int]:
        named = 1 if hunt.STAKES.search(section) else 0
        return -(at_stake[section] / sizes[section] + named), -sizes[section]

    return sorted(sizes, key=rank)[:picks]


def parse(raw: dict | None, known: set[str]) -> list[tuple[str, str]]:
    """The agent's sections that exist, best first, each once."""
    out: dict[str, str] = {}
    for item in (raw or {}).get("sections") or []:
        if isinstance(item, dict) and isinstance(item.get("section"), str):
            section = item["section"].strip()
            if section in known and section not in out:
                out[section] = str(item.get("why", "")).strip()[:300]
    return list(out.items())[:MAX_PICKS]


def _spread(items: list) -> list:
    """The items reordered so any first n are spread across the list."""
    return [items[i] for i in sorted(range(len(items)), key=lambda i: (i * SPREAD) % 1)]


def sample(targets: list[crawler.Target], sections: list[str], size: int) -> list[crawler.Target]:
    """Up to ``size`` pages from the sections, taken in turn (best first), each spread across its section;
    a page's versions in the other help centers come with it."""
    groups: dict[str, dict[str, list[crawler.Target]]] = {s: defaultdict(list) for s in sections}
    for t in targets:
        if t.section in groups:
            groups[t.section][relative_path(t.url, t.root)].append(t)
    lines = [_spread(list(groups[s].values())) for s in sections]
    picked: list[crawler.Target] = []
    while len(picked) < size and any(lines):
        for line in lines:
            if line and len(picked) < size:
                picked += line.pop(0)
    return picked


async def plan_sample(
    db, run: AuditRun, rec, plan: crawler.Plan, rules: CrawlRules, checkpoint
) -> tuple[crawler.Plan, CrawlRules]:
    """The ``sample`` stage: the plan cut to the sample (no links followed), or, for a site
    without a sitemap to choose from, the crawl capped at the sample size."""
    size = int(((run.hunt or {}).get("config") or {}).get("sample_size", 300))
    rec.stage("sample", status="running", done=0, total=1, detail="")
    if not plan.sections:
        message = f"No sitemap sections to choose from; following links from each help center, up to {size:,} pages."
        rec.log("sample", "warn", message)
        rec.stage("sample", status="done", done=1, total=1, detail=f"up to {size:,} pages by following links")
        return plan, rules.model_copy(update={"max_pages": min(rules.max_pages, size)})
    if len(plan.targets) <= size:
        rec.log("sample", "info", f"The site has {len(plan.targets):,} pages in scope, within the sample size; "
                                  "reading all of them.")  # fmt: skip
        rec.stage("sample", status="done", done=1, total=1, detail=f"all {len(plan.targets):,} pages")
        return plan, rules

    chosen: list[tuple[str, str]] = []
    method = "ranked by topic and size (no agent)"
    try:
        agent = review.load_agent(db, run.organization_id, (run.site.agent_assignments or {}).get(hunt.KEY))
    except review.AgentUnavailable as exc:
        rec.log("sample", "warn", f"No agent to plan the sample ({exc}); ranking sections by topic and size.")
    else:
        reviewer = review.Review(db, run, "sample", agent, rec.log, lambda d, t: None, checkpoint)
        focus = dict(site_focus=run.site.focus or "", run_focus=run.focus or "")
        task = review.instructions("sample", task=TASK.format(picks=MAX_PICKS), answer=ANSWER, **focus)
        raw = await reviewer.ask("the site map", site_map(plan), task, parse=review.parse_object)
        chosen = parse(raw, set(plan.sections))
        if chosen:
            method = agent.name
            record_stats(run, agent, reviewer.tally)
        else:
            rec.log("sample", "warn", f"{agent.name} didn't name usable sections; ranking them by topic and size.")
    if not chosen:
        chosen = [(s, "") for s in heuristic(plan)]

    sections = [s for s, _ in chosen]
    targets = sample(plan.targets, sections, size)
    for section, why in chosen:
        rec.log("sample", "info", f"{section} ({plan.sections[section]:,} pages)" + (f": {why}" if why else ""))
    rec.log("sample", "info", f"Sampling {len(targets):,} of {len(plan.targets):,} pages from {len(sections)} "
                              f"sections chosen by {method}.")  # fmt: skip
    run.hunt = {**(run.hunt or {}), "sample": {"method": method, "sections": [
        {"section": s, "why": why, "pages": plan.sections[s]} for s, why in chosen]}}  # fmt: skip
    rec.stage("sample", status="done", done=1, total=1,
              detail=f"{len(targets):,} pages from {len(sections)} sections · {method}")  # fmt: skip
    sampled = dataclasses.replace(
        plan,
        targets=targets,
        follow=False,
        per_root=Counter(t.root.id for t in targets),
        sections=Counter(t.section for t in targets),
    )
    return sampled, rules
